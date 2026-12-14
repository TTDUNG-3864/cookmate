# -*- coding: utf-8 -*-
"""AI and external grounded nutrition lookup service with caching, deadline control, and error fallback."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import re
import socket
import time
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from flask import current_app, has_app_context

from backend.config import Config
from backend.database import nutrition_repository as nutrition_repo
from backend.gemini_manager import (
    GeminiConfigurationError,
    GeminiInputError,
    GeminiManagerError,
    GeminiPolicyError,
    GeminiRequestError,
    GeminiServiceUnavailable,
    generate_grounded_response,
)
from backend.security.validators import clean_text
from backend.services.cache_invalidation import invalidate_recipe_caches
from backend.services.nutrition_service import (
    NUTRIENT_FIELDS,
    infer_base_unit,
    normalize_ascii,
    normalize_nfc,
    normalize_unit,
    parse_aliases,
)

logger = logging.getLogger(__name__)

_SECRET_SCRUB_RE = re.compile(r"(AIza[0-9A-Za-z_-]{15,}|sk-[0-9A-Za-z]{16,}|(?:api_key|key)=[^&\s]+)", re.I)
_HTTP_URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.I)


class NutritionLookupProvider(Protocol):
    """Protocol for injectable external/AI nutrition lookup providers."""

    def lookup_ingredient_nutrition(self, name: str, base_unit_hint: str | None = None) -> dict[str, Any]:
        ...


class _InvalidJsonResponseError(ValueError):
    pass


class _NoReliableSourceError(ValueError):
    pass


def _grounded_sources(response: Any) -> list[dict[str, Any]]:
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return []
    metadata = getattr(candidates[0], "grounding_metadata", None) or getattr(candidates[0], "groundingMetadata", None)
    chunks = getattr(metadata, "grounding_chunks", None) or getattr(metadata, "groundingChunks", None) or []
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chunk in chunks:
        web = (
            getattr(chunk, "web", None)
            or getattr(chunk, "retrieved_context", None)
            or getattr(chunk, "retrievedContext", None)
        )
        if not web:
            continue
        url = str(getattr(web, "uri", None) or getattr(web, "url", None) or "")
        title = str(getattr(web, "title", None) or url)
        if url.startswith(("https://", "http://")) and url not in seen:
            seen.add(url)
            sources.append({"name": title[:255], "url": url, "relevance": 0.7})
    return sources


def _cfg_int(key: str, default: int) -> int:
    if has_app_context() and key in current_app.config:
        try:
            return int(current_app.config[key])
        except (TypeError, ValueError):
            pass
    try:
        return int(getattr(Config, key, default))
    except (TypeError, ValueError):
        return default


def _cfg_str(key: str, default: str = "") -> str:
    if has_app_context() and key in current_app.config:
        return str(current_app.config[key] or "")
    return str(getattr(Config, key, default) or "")


def _scrub_secrets(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    for secret in (_cfg_str("GEMINI_API_KEY"), _cfg_str("USDA_API_KEY")):
        if secret and secret in raw:
            raw = raw.replace(secret, "[REDACTED]")
    return _SECRET_SCRUB_RE.sub("[REDACTED]", raw)[:500]


def _parse_iso_utc(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _base_unit_from_hint(preferred_unit: str | None) -> str:
    if not preferred_unit:
        return "g"
    norm = normalize_unit(preferred_unit)
    if norm:
        return "ml" if norm["dimension"] == "volume" else "g"
    return infer_base_unit(preferred_unit)


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise _InvalidJsonResponseError("Phản hồi AI rỗng.")
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        parsed = json.loads(cleaned)
    except ValueError:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            raise _InvalidJsonResponseError("Không tìm thấy JSON hợp lệ trong phản hồi AI.") from None
        try:
            parsed = json.loads(match.group(0))
        except ValueError as exc:
            raise _InvalidJsonResponseError("JSON phản hồi từ AI bị lỗi cú pháp.") from exc
    if not isinstance(parsed, dict):
        raise _InvalidJsonResponseError("Dữ liệu phản hồi không phải JSON object.")
    return parsed


def _parse_nullable_bound(value: Any, field: str, *, maximum: float) -> float | None:
    if value is None or isinstance(value, bool):
        if isinstance(value, bool):
            raise _InvalidJsonResponseError(f"Giá trị {field} không hợp lệ.")
        return None
    if isinstance(value, str):
        stripped = value.strip().lower()
        if not stripped or stripped in ("null", "none", "n/a", "-"):
            return None
        if "," in stripped and "." not in stripped:
            stripped = stripped.replace(",", ".", 1)
        try:
            num = float(stripped)
        except ValueError as exc:
            raise _InvalidJsonResponseError(f"Giá trị {field} không phải số hợp lệ.") from exc
    else:
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise _InvalidJsonResponseError(f"Giá trị {field} không phải số hợp lệ.") from exc
    if not math.isfinite(num) or num < 0 or num > maximum:
        raise _InvalidJsonResponseError(f"Giá trị {field} nằm ngoài ngưỡng hợp lệ (0..{maximum}).")
    return round(float(num), 2)


def _validate_and_normalize_payload(
    raw_result: Any,
    query_name: str,
    base_unit_hint: str,
) -> dict[str, Any]:
    if isinstance(raw_result, str):
        payload = _extract_json_object(raw_result)
    elif isinstance(raw_result, dict):
        payload = dict(raw_result)
    else:
        raise _InvalidJsonResponseError("Kết quả tra cứu không đúng định dạng.")

    # Support nested raw text payload if provider returned {"text": "..."}
    if "text" in payload and not any(k in payload for k in NUTRIENT_FIELDS):
        text_obj = _extract_json_object(str(payload.get("text") or ""))
        for k, v in text_obj.items():
            payload.setdefault(k, v)

    # Extract and validate real HTTP(S) source
    source_name = str(payload.get("sourceName") or payload.get("source_name") or "").strip()
    source_url = str(payload.get("sourceUrl") or payload.get("source_url") or "").strip()
    if not (source_url and _HTTP_URL_RE.match(source_url)):
        sources_list = payload.get("sources")
        if isinstance(sources_list, list):
            for src in sources_list:
                if not isinstance(src, dict):
                    continue
                cand_url = str(src.get("url") or src.get("source_url") or "").strip()
                cand_name = str(src.get("name") or src.get("source_name") or "").strip()
                if cand_url and _HTTP_URL_RE.match(cand_url):
                    source_url = cand_url
                    if not source_name:
                        source_name = cand_name or cand_url
                    break

    if not source_url or not _HTTP_URL_RE.match(source_url):
        raise _NoReliableSourceError("Không tìm thấy nguồn dữ liệu dinh dưỡng xác minh được.")
    if not source_name:
        source_name = source_url[:255]

    calories = _parse_nullable_bound(payload.get("calories"), "calories", maximum=1000.0)
    protein = _parse_nullable_bound(payload.get("protein"), "protein", maximum=100.0)
    fat = _parse_nullable_bound(payload.get("fat"), "fat", maximum=100.0)
    carbs = _parse_nullable_bound(payload.get("carbs"), "carbs", maximum=100.0)
    fiber = _parse_nullable_bound(payload.get("fiber"), "fiber", maximum=100.0)

    if all(v is None for v in (calories, protein, fat, carbs, fiber)):
        raise _NoReliableSourceError("Nguồn tham khảo không cung cấp được chỉ số dinh dưỡng.")

    p_val = protein or 0.0
    f_val = fat or 0.0
    c_val = carbs or 0.0
    fib_val = fiber or 0.0
    # Note: In USDA/food tables, total carbs generally includes dietary fiber; guard against physical impossibility (>105g per 100g/ml)
    if (p_val + f_val + max(c_val, fib_val) > 105.0) or (fib_val > c_val and (p_val + f_val + c_val + fib_val) > 105.0):
        raise _InvalidJsonResponseError("Tổng thành phần dinh dưỡng vượt quá ngưỡng hợp lý trên 100g/100ml.")

    raw_base = str(payload.get("baseUnit") or payload.get("base_unit") or "").strip().lower()
    base_unit = raw_base if raw_base in ("g", "ml") else (base_unit_hint if base_unit_hint in ("g", "ml") else "g")
    category = clean_text(payload.get("category") or "Khác", maximum=100) or "Khác"
    aliases = parse_aliases(payload.get("aliases"))
    # Remove self-name from aliases
    norm_self = normalize_ascii(query_name)
    aliases = [a for a in aliases if normalize_ascii(a) != norm_self]

    return {
        "name": query_name,
        "baseUnit": base_unit,
        "unit": f"100{base_unit}",
        "category": category,
        "aliases": aliases,
        "calories": calories,
        "protein": protein,
        "fat": fat,
        "carbs": carbs,
        "fiber": fiber,
        "sourceName": source_name[:255],
        "sourceUrl": source_url[:1000],
        "nutritionStatus": "pending_verification",
        "provider": str(payload.get("provider") or "gemini_grounded")[:80],
        "rawPayload": payload,
    }


def _usda_fdc_lookup(name: str, base_unit_hint: str, *, timeout_seconds: float) -> dict[str, Any] | None:
    api_key = _cfg_str("USDA_API_KEY").strip()
    if not api_key:
        return None
    url = f"https://api.nal.usda.gov/fdc/v1/foods/search?query={quote_plus(name)}&pageSize=3&api_key={quote_plus(api_key)}"
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "CookMate/1.0"})
    with urlopen(req, timeout=max(2.0, min(float(timeout_seconds), 10.0))) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    foods = data.get("foods") if isinstance(data, dict) else None
    if not foods or not isinstance(foods, list):
        return None
    food = foods[0]
    fdc_id = food.get("fdcId")
    if not fdc_id:
        return None
    nutrients_map: dict[str, float | None] = {k: None for k in NUTRIENT_FIELDS}
    for item in food.get("foodNutrients") or []:
        if not isinstance(item, dict):
            continue
        num = item.get("value")
        if num is None:
            continue
        n_name = str(item.get("nutrientName") or "").lower()
        n_id = item.get("nutrientId")
        unit_name = str(item.get("unitName") or "").lower()
        if n_id == 1008 or ("energy" in n_name and unit_name == "kcal"):
            nutrients_map["calories"] = float(num)
        elif n_id == 1003 or n_name.startswith("protein"):
            nutrients_map["protein"] = float(num)
        elif n_id == 1004 or "total lipid" in n_name:
            nutrients_map["fat"] = float(num)
        elif n_id == 1005 or "carbohydrate, by difference" in n_name:
            nutrients_map["carbs"] = float(num)
        elif n_id == 1079 or "fiber, total dietary" in n_name:
            nutrients_map["fiber"] = float(num)

    if all(v is None for v in nutrients_map.values()):
        return None

    desc = str(food.get("description") or name).strip()
    return {
        "name": name,
        "base_unit": base_unit_hint if base_unit_hint in ("g", "ml") else "g",
        "category": "Khác",
        "aliases": [],
        **nutrients_map,
        "sourceName": f"USDA FoodData Central - {desc}"[:255],
        "sourceUrl": f"https://fdc.nal.usda.gov/fdc-app.html#/food-details/{int(fdc_id)}/nutrients",
        "provider": "usda_fdc",
    }


def _default_provider_call(name: str, base_unit_hint: str | None = None) -> dict[str, Any]:
    """Default grounded AI nutrition lookup provider (Gemini Search Grounding + optional USDA fallback)."""
    unit_hint = base_unit_hint if base_unit_hint in ("g", "ml") else "g"
    timeout_s = max(2, _cfg_int("NUTRITION_LOOKUP_TIMEOUT", 15))
    unit_label = "100ml" if unit_hint == "ml" else "100g"

    prompt = (
        f"Tra cứu thành phần dinh dưỡng chuẩn trên {unit_label} của nguyên liệu '{name}', "
        "ưu tiên theo Bảng thành phần thực phẩm Việt Nam (Viện Dinh Dưỡng Quốc Gia), FAO/INFOODS hoặc USDA FoodData Central. "
        "Chỉ trả về duy nhất một JSON object hợp lệ với cấu trúc: "
        '{"name": string, "base_unit": "g"|"ml", "category": string, "aliases": [string], '
        '"calories": number|null, "protein": number|null, "fat": number|null, "carbs": number|null, "fiber": number|null}. '
        "Không tự bịa số liệu hoặc URL nguồn; chỉ số nào không có trong nguồn hãy để null (không thay bằng 0). "
        "calories tính theo kcal; protein, fat, carbs, fiber tính theo gam (g)."
    )
    sys_inst = (
        "You are a nutrition data extraction assistant. Use Google Search grounding to find authoritative "
        "food composition data (Vietnamese Food Composition Table, FAO/INFOODS, USDA FoodData Central). "
        "Return strict JSON only. Never invent numbers or URLs."
    )

    try:
        try:
            generated = generate_grounded_response(
                prompt,
                system_instruction=sys_inst,
                timeout_seconds=float(timeout_s),
            )
        except TypeError:
            generated = generate_grounded_response(
                prompt,
                system_instruction=sys_inst,
            )
        raw_response = generated.get("_raw_response")
        sources = _grounded_sources(raw_response) if raw_response is not None else []
        raw_text = str(generated.get("response") or getattr(raw_response, "text", "") or "")
        parsed = _extract_json_object(raw_text)
        if not sources:
            usda_fallback = _usda_fdc_lookup(name, unit_hint, timeout_seconds=min(8.0, float(timeout_s)))
            if usda_fallback:
                return usda_fallback
            raise _NoReliableSourceError("Không tìm thấy nguồn dữ liệu dinh dưỡng có thể kiểm chứng.")
        parsed["sourceName"] = sources[0]["name"]
        parsed["sourceUrl"] = sources[0]["url"]
        parsed["sources"] = sources
        parsed["provider"] = "gemini_grounded"
        return parsed
    except (GeminiConfigurationError, RuntimeError):
        usda_fallback = _usda_fdc_lookup(name, unit_hint, timeout_seconds=min(8.0, float(timeout_s)))
        if usda_fallback:
            return usda_fallback
        raise
    except _NoReliableSourceError:
        raise
    except _InvalidJsonResponseError:
        raise


def _extract_http_status(error: BaseException) -> int | None:
    if isinstance(error, HTTPError):
        return int(error.code)
    for attr in ("http_status", "status_code", "code"):
        val = getattr(error, attr, None)
        try:
            code = int(val)
            if 100 <= code <= 599:
                return code
        except (TypeError, ValueError):
            continue
    resp = getattr(error, "response", None)
    if resp is not None:
        try:
            code = int(getattr(resp, "status_code", None))
            if 100 <= code <= 599:
                return code
        except (TypeError, ValueError):
            pass
    return None


def _classify_exception(error: BaseException) -> tuple[str, str, str, int | None, str]:
    """Return (log_status, error_code, ingredient_status, http_status, safe_vi_message)."""
    http_status = _extract_http_status(error)
    err_mro = {cls.__name__ for cls in type(error).__mro__}

    if isinstance(error, _NoReliableSourceError):
        return (
            "no_source",
            "NO_RELIABLE_SOURCE",
            "lookup_failed",
            http_status,
            "Chưa tìm thấy nguồn dữ liệu dinh dưỡng đáng tin cậy. Nguyên liệu đã được lưu để Admin cập nhật.",
        )
    if isinstance(error, (_InvalidJsonResponseError, json.JSONDecodeError)):
        return (
            "invalid_json",
            "AI_INVALID_JSON",
            "lookup_failed",
            http_status,
            "Dữ liệu AI trả về chưa đúng định dạng chuẩn. Nguyên liệu đã được lưu để tiếp tục gửi công thức.",
        )
    if isinstance(error, GeminiConfigurationError):
        if error.reason == "MISSING_API_KEY":
            return (
                "auth_error",
                "AI_AUTH_ERROR",
                "pending_lookup",
                http_status,
                "Máy chủ chưa cấu hình API key tra cứu AI. Nguyên liệu được lưu ở trạng thái chờ tra cứu.",
            )
        return (
            "auth_error",
            "AI_AUTH_ERROR",
            "lookup_failed",
            http_status or 401,
            "Cấu hình xác thực dịch vụ tra cứu AI chưa hợp lệ. Bạn vẫn có thể tiếp tục gửi công thức.",
        )
    if isinstance(error, GeminiServiceUnavailable):
        reason = str(getattr(error, "reason", "") or "").lower()
        if reason == "timeout" or http_status in (408, 504):
            return (
                "timeout",
                "AI_TIMEOUT",
                "lookup_failed",
                http_status or 504,
                "Tra cứu dinh dưỡng quá thời gian chờ. Bạn vẫn có thể tiếp tục gửi công thức.",
            )
        if reason == "offline":
            return (
                "offline",
                "AI_OFFLINE",
                "pending_lookup",
                http_status,
                "Không có kết nối tới dịch vụ tra cứu ngoài. Nguyên liệu được lưu ở trạng thái chờ tra cứu.",
            )
        if reason in ("rate_limit", "quota_exceeded", "rate_limit_or_quota") or http_status == 429:
            return (
                "rate_limited",
                "AI_RATE_LIMITED",
                "lookup_failed",
                429,
                "Dịch vụ tra cứu AI đang chạm giới hạn lượt gọi (429). Bạn vẫn có thể tiếp tục gửi công thức.",
            )
        return (
            "api_error",
            "AI_SERVICE_UNAVAILABLE",
            "lookup_failed",
            http_status or 503,
            "Dịch vụ tra cứu AI tạm thời gián đoạn. Nguyên liệu đã được lưu để tiếp tục gửi công thức.",
        )
    if isinstance(error, (GeminiInputError, GeminiRequestError, GeminiPolicyError)):
        return (
            "api_error",
            error.error_code,
            "lookup_failed",
            http_status or 400,
            "Không thể tra cứu tự động nguyên liệu này lúc này. Bạn vẫn có thể tiếp tục gửi công thức.",
        )

    # Direct exceptions (test stubs or urllib/httpx errors)
    if isinstance(error, (TimeoutError, socket.timeout)) or err_mro.intersection({
        "TimeoutException", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    }) or http_status in (408, 504):
        return (
            "timeout",
            "AI_TIMEOUT",
            "lookup_failed",
            http_status or 504,
            "Tra cứu dinh dưỡng quá thời gian chờ. Bạn vẫn có thể tiếp tục gửi công thức.",
        )
    if isinstance(error, HTTPError):
        if http_status in (401, 403):
            return (
                "auth_error",
                "AI_AUTH_ERROR",
                "lookup_failed",
                http_status,
                "Xác thực dịch vụ tra cứu AI thất bại. Bạn vẫn có thể tiếp tục gửi công thức.",
            )
        if http_status == 429:
            return (
                "rate_limited",
                "AI_RATE_LIMITED",
                "lookup_failed",
                429,
                "Dịch vụ tra cứu AI đang quá tải (429). Bạn vẫn có thể tiếp tục gửi công thức.",
            )
        return (
            "api_error",
            "AI_SERVICE_UNAVAILABLE",
            "lookup_failed",
            http_status or 503,
            "Dịch vụ tra cứu AI tạm thời không khả dụng. Bạn vẫn có thể tiếp tục gửi công thức.",
        )
    if isinstance(error, URLError):
        reason_obj = getattr(error, "reason", None)
        if isinstance(reason_obj, (TimeoutError, socket.timeout)):
            return (
                "timeout",
                "AI_TIMEOUT",
                "lookup_failed",
                504,
                "Tra cứu dinh dưỡng quá thời gian chờ. Bạn vẫn có thể tiếp tục gửi công thức.",
            )
        return (
            "offline",
            "AI_OFFLINE",
            "pending_lookup",
            None,
            "Không thể kết nối tới dịch vụ tra cứu dinh dưỡng ngoài. Nguyên liệu được lưu ở trạng thái chờ tra cứu.",
        )
    if isinstance(error, (ConnectionError, OSError)) or err_mro.intersection({
        "ConnectError", "NetworkError", "RemoteProtocolError",
    }):
        return (
            "offline",
            "AI_OFFLINE",
            "pending_lookup",
            None,
            "Không có kết nối mạng tới dịch vụ tra cứu ngoài. Nguyên liệu được lưu ở trạng thái chờ tra cứu.",
        )
    if http_status in (401, 403):
        return (
            "auth_error",
            "AI_AUTH_ERROR",
            "lookup_failed",
            http_status,
            "Xác thực dịch vụ tra cứu AI thất bại. Bạn vẫn có thể tiếp tục gửi công thức.",
        )
    if http_status == 429:
        return (
            "rate_limited",
            "AI_RATE_LIMITED",
            "lookup_failed",
            429,
            "Dịch vụ tra cứu AI đang quá tải (429). Bạn vẫn có thể tiếp tục gửi công thức.",
        )
    if http_status in (500, 502, 503):
        return (
            "api_error",
            "AI_SERVICE_UNAVAILABLE",
            "lookup_failed",
            http_status,
            "Dịch vụ tra cứu AI tạm thời không khả dụng. Bạn vẫn có thể tiếp tục gửi công thức.",
        )

    return (
        "api_error",
        "AI_SERVICE_UNAVAILABLE",
        "lookup_failed",
        http_status,
        "Chưa thể tra cứu dinh dưỡng tự động lúc này. Bạn vẫn có thể tiếp tục gửi công thức.",
    )


def _invoke_provider(provider_obj: Any, name: str, base_unit_hint: str) -> Any:
    if hasattr(provider_obj, "lookup_ingredient_nutrition"):
        return provider_obj.lookup_ingredient_nutrition(name, base_unit_hint=base_unit_hint)
    try:
        return provider_obj(name, base_unit_hint=base_unit_hint)
    except TypeError:
        return provider_obj(name)


def lookup_or_create_ingredient(
    name: str,
    preferred_unit: str | None = None,
    allow_external: bool = True,
    force_retry: bool = False,
    *,
    target_ingredient_id: int | None = None,
) -> dict[str, Any]:
    """
    Resolve an ingredient from CookMate DB/aliases first, then 24h lookup cache,
    then grounded AI/external lookup with strict validation, logging, and non-throwing error fallback.
    """
    cleaned_name = clean_text(name, maximum=200, required=True)
    norm_query = normalize_ascii(cleaned_name) or normalize_nfc(cleaned_name)
    base_unit_hint = _base_unit_from_hint(preferred_unit)
    cooldown_seconds = max(0, _cfg_int("NUTRITION_LOOKUP_FAILURE_COOLDOWN_SECONDS", 300))
    cache_ttl_hours = max(1, _cfg_int("NUTRITION_LOOKUP_CACHE_TTL_HOURS", 24))

    existing: dict[str, Any] | None = None
    if target_ingredient_id is not None:
        existing = nutrition_repo.get_ingredient_by_id(int(target_ingredient_id))
    if existing is None:
        existing = nutrition_repo.find_exact_or_alias_ingredient(cleaned_name)

    if existing and not force_retry:
        st = existing["nutritionStatus"]
        if st in ("verified", "pending_verification"):
            return {
                "ok": True,
                "success": True,
                "lookupStatus": st,
                "cacheStatus": "db_hit",
                "ingredient": existing,
                "errorCode": None,
                "message": "Đã tìm thấy nguyên liệu trong cơ sở dữ liệu CookMate.",
            }
        if st == "rejected":
            return {
                "ok": False,
                "success": True,
                "lookupStatus": st,
                "cacheStatus": "db_hit",
                "ingredient": existing,
                "errorCode": "INGREDIENT_REJECTED",
                "message": existing.get("lookupError") or "Dữ liệu dinh dưỡng nguyên liệu này đang bị từ chối.",
            }
        if st in ("pending_lookup", "lookup_failed") and cooldown_seconds > 0:
            last_dt = _parse_iso_utc(existing.get("lastLookupAt"))
            if last_dt is not None:
                elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                if elapsed < cooldown_seconds:
                    return {
                        "ok": False,
                        "success": True,
                        "lookupStatus": st,
                        "cacheStatus": "cooldown_cached",
                        "ingredient": existing,
                        "errorCode": "LOOKUP_COOLDOWN",
                        "message": existing.get("lookupError") or "Nguyên liệu đang trong thời gian chờ trước khi thử lại.",
                    }

    if not force_retry:
        cached = nutrition_repo.get_recent_lookup_cache(norm_query, ttl_hours=cache_ttl_hours)
        if cached and cached.get("ingredient"):
            cached_ing = cached["ingredient"]
            nutrition_repo.log_nutrition_lookup(
                ingredient_id=cached_ing["id"],
                query_text=cleaned_name,
                normalized_query=norm_query,
                provider=str(cached["log"].get("provider") or "gemini_grounded"),
                status="cache_hit",
                source_name=cached["log"].get("source_name"),
                source_url=cached["log"].get("source_url"),
                duration_ms=0,
            )
            return {
                "ok": True,
                "success": True,
                "lookupStatus": cached_ing["nutritionStatus"],
                "cacheStatus": "cache_hit",
                "ingredient": cached_ing,
                "errorCode": None,
                "message": "Đã lấy dữ liệu dinh dưỡng từ bộ nhớ đệm tra cứu.",
            }

    if not allow_external:
        ing = existing or nutrition_repo.create_or_get_ingredient_safe({
            "name": cleaned_name,
            "baseUnit": base_unit_hint,
            "unit": f"100{base_unit_hint}",
            "nutritionStatus": "pending_lookup",
        })
        return {
            "ok": False,
            "success": True,
            "lookupStatus": ing["nutritionStatus"],
            "cacheStatus": "fallback",
            "ingredient": ing,
            "errorCode": "EXTERNAL_LOOKUP_DISABLED",
            "message": "Nguyên liệu đã được lưu ở trạng thái chờ tra cứu.",
        }

    custom_provider = current_app.config.get("NUTRITION_LOOKUP_PROVIDER") if has_app_context() else None
    is_custom = custom_provider is not None
    provider_obj = custom_provider if is_custom else _default_provider_call

    timeout_s = max(2, _cfg_int("NUTRITION_LOOKUP_TIMEOUT", 15))
    max_retries = max(0, min(3, _cfg_int("NUTRITION_LOOKUP_MAX_RETRIES", 1))) if is_custom else 0
    started = time.monotonic()
    deadline = started + float(timeout_s)

    last_error: BaseException | None = None
    validated: dict[str, Any] | None = None
    attempts = 0
    while True:
        attempts += 1
        try:
            raw_res = _invoke_provider(provider_obj, cleaned_name, base_unit_hint)
            validated = _validate_and_normalize_payload(raw_res, cleaned_name, base_unit_hint)
            break
        except StopIteration:
            if last_error is None:
                last_error = RuntimeError("Provider exhausted.")
            break
        except Exception as exc:
            last_error = exc
            log_status, _, _, _, _ = _classify_exception(exc)
            retryable = log_status in ("api_error", "rate_limited", "timeout")
            remaining = deadline - time.monotonic()
            if is_custom and retryable and attempts <= max_retries and remaining > 0.5:
                time.sleep(min(0.2, max(0.0, remaining - 0.3)))
                continue
            break

    duration_ms = max(0, int(round((time.monotonic() - started) * 1000)))

    if validated is not None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        recalc_needed = False
        if existing is not None:
            ing = nutrition_repo.update_ingredient_lookup_result(
                existing["id"],
                {
                    "category": validated["category"],
                    "baseUnit": validated["baseUnit"],
                    "aliases": validated["aliases"] or existing.get("aliases") or [],
                    "calories": validated["calories"],
                    "protein": validated["protein"],
                    "fat": validated["fat"],
                    "carbs": validated["carbs"],
                    "fiber": validated["fiber"],
                    "nutritionStatus": "pending_verification",
                    "dataSource": validated["sourceName"],
                    "sourceUrl": validated["sourceUrl"],
                    "lookupError": None,
                },
            ) or existing
            recalc_needed = True
        else:
            ing = nutrition_repo.create_or_get_ingredient_safe({
                "name": cleaned_name,
                "aliases": validated["aliases"],
                "category": validated["category"],
                "baseUnit": validated["baseUnit"],
                "unit": validated["unit"],
                "calories": validated["calories"],
                "protein": validated["protein"],
                "fat": validated["fat"],
                "carbs": validated["carbs"],
                "fiber": validated["fiber"],
                "nutritionStatus": "pending_verification",
                "dataSource": validated["sourceName"],
                "sourceUrl": validated["sourceUrl"],
                "lastLookupAt": now_str,
                "lookupError": None,
            })
            # If errno 1062 returned an existing pending_lookup/lookup_failed row, populate it cleanly
            if ing["nutritionStatus"] in ("pending_lookup", "lookup_failed"):
                ing = nutrition_repo.update_ingredient_lookup_result(
                    ing["id"],
                    {
                        "category": validated["category"],
                        "baseUnit": validated["baseUnit"],
                        "aliases": validated["aliases"] or ing.get("aliases") or [],
                        "calories": validated["calories"],
                        "protein": validated["protein"],
                        "fat": validated["fat"],
                        "carbs": validated["carbs"],
                        "fiber": validated["fiber"],
                        "nutritionStatus": "pending_verification",
                        "dataSource": validated["sourceName"],
                        "sourceUrl": validated["sourceUrl"],
                        "lookupError": None,
                    },
                ) or ing
                recalc_needed = True

        if recalc_needed:
            nutrition_repo.recalculate_recipes_for_ingredient(int(ing["id"]))

        nutrition_repo.log_nutrition_lookup(
            ingredient_id=ing["id"],
            query_text=cleaned_name,
            normalized_query=norm_query,
            provider=validated["provider"],
            status="success",
            http_status=200,
            source_name=validated["sourceName"],
            source_url=validated["sourceUrl"],
            raw_payload=validated["rawPayload"],
            duration_ms=duration_ms,
        )
        return {
            "ok": True,
            "success": True,
            "lookupStatus": ing["nutritionStatus"],
            "cacheStatus": "live_lookup",
            "ingredient": ing,
            "errorCode": None,
            "message": "Đã tra cứu dữ liệu dinh dưỡng từ nguồn tham khảo (chờ Admin xác thực).",
        }

    # Failure fallback: never block or crash, store NULL nutrition and log safely
    assert last_error is not None
    log_status, error_code, ing_status, http_status, safe_vi_msg = _classify_exception(last_error)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    provider_name = "custom_provider" if is_custom else "gemini_grounded"
    recalc_needed = False

    if existing is not None:
        if existing["nutritionStatus"] == "verified":
            ing = existing
        else:
            ing = nutrition_repo.update_ingredient_lookup_result(
                existing["id"],
                {
                    "calories": None,
                    "protein": None,
                    "fat": None,
                    "carbs": None,
                    "fiber": None,
                    "nutritionStatus": ing_status,
                    "lookupError": safe_vi_msg,
                },
            ) or existing
            recalc_needed = True
    else:
        ing = nutrition_repo.create_or_get_ingredient_safe({
            "name": cleaned_name,
            "baseUnit": base_unit_hint,
            "unit": f"100{base_unit_hint}",
            "calories": None,
            "protein": None,
            "fat": None,
            "carbs": None,
            "fiber": None,
            "nutritionStatus": ing_status,
            "lookupError": safe_vi_msg,
            "lastLookupAt": now_str,
        })

    if recalc_needed:
        nutrition_repo.recalculate_recipes_for_ingredient(int(ing["id"]))

    nutrition_repo.log_nutrition_lookup(
        ingredient_id=ing["id"],
        query_text=cleaned_name,
        normalized_query=norm_query,
        provider=provider_name,
        status=log_status,
        http_status=http_status,
        error_code=error_code,
        error_message=_scrub_secrets(safe_vi_msg),
        duration_ms=duration_ms,
    )
    logger.warning(
        "[NUTRITION LOOKUP] Fallback for query=%r status=%s code=%s duration_ms=%d",
        cleaned_name,
        log_status,
        error_code,
        duration_ms,
    )
    return {
        "ok": False,
        "success": True,
        "lookupStatus": ing["nutritionStatus"],
        "cacheStatus": "fallback",
        "ingredient": ing,
        "errorCode": error_code,
        "message": safe_vi_msg,
    }


def retry_ingredient_lookup(ingredient_id: int) -> dict[str, Any] | None:
    """Admin helper to force a fresh lookup for an ingredient and recalculate affected recipes."""
    existing = nutrition_repo.get_ingredient_by_id(int(ingredient_id))
    if not existing:
        return None
    result = lookup_or_create_ingredient(
        existing["name"],
        preferred_unit=existing.get("baseUnit") or existing.get("unit"),
        allow_external=True,
        force_retry=True,
        target_ingredient_id=int(ingredient_id),
    )
    recalc_ids = nutrition_repo.recalculate_recipes_for_ingredient(int(ingredient_id))
    try:
        invalidate_recipe_caches(None)
    except Exception:
        pass
    refreshed = nutrition_repo.get_ingredient_by_id(int(ingredient_id)) or result.get("ingredient")
    return {
        **result,
        "ingredient": refreshed,
        "recalculatedRecipesCount": len(recalc_ids),
        "recalculatedRecipeIds": recalc_ids,
    }
