"""Bilingual (Vietnamese -> English) culinary translation & sync service for CookMate."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any

from backend.bansos_client import (
    generate_bansos_response,
    validate_bansos_configuration,
)
from backend.config import validate_gemini_configuration
from backend.database.connection import fetch_all, fetch_one, transaction
from backend.gemini_manager import generate_ai_response
from backend.services.cache_invalidation import invalidate_recipe_caches

logger = logging.getLogger(__name__)

LANGUAGE_EN = "en"
SYNC_CHANGED_NOTICE = "Tên gốc đã thay đổi, cần kiểm tra lại bản dịch"

_VN_OR_NON_ASCII_LETTER_RE = re.compile(r"[\u00C0-\u1EF9]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

_REFUSAL_SUBSTRINGS = (
    "i cannot",
    "i can't",
    "i am unable",
    "unable to translate",
    "cannot translate",
    "sorry,",
    "i'm sorry",
    "as an ai",
    "khong the",
    "không thể",
    "xin loi",
    "xin lỗi",
)

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk-|bsk-|AIza)[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:BANSOS_API_KEY|GEMINI_API_KEY|COOKMATE_SECRET_KEY|MYSQL_PASSWORD)\b", re.IGNORECASE),
)

_BATCH_SYSTEM_PROMPT = (
    "You are a professional Vietnamese-to-English culinary translator for the CookMate recipe database.\n"
    "Translate each Vietnamese item into natural, accurate culinary English.\n"
    "STRICT OUTPUT RULES:\n"
    "1. Return ONLY valid JSON matching exactly:\n"
    '{"translations":[{"id":123,"english_name":"Primary English Name","variants":["Optional 1 Alias"]}]}\n'
    "2. Do NOT output markdown fences, explanations, or <think> tags.\n"
    "3. Use ONLY standard ASCII English characters (A-Z, a-z, 0-9, spaces, hyphens, apostrophes, '&'). "
    "NEVER include Vietnamese tone diacritics or French/foreign accents (e.g. write 'Pho', 'Banh Mi', 'Sauteed', 'Puree', 'Creme', NOT 'Phở', 'Sautéed', 'Purée').\n"
    "4. Preserve the exact numeric 'id' from input for every item. Never skip or invent items.\n"
    "5. 'english_name' must be concise (2-180 chars) and natural in English culinary usage. "
    "For 'variants', include at most 1 distinct natural English culinary alias if genuinely common (else [])."
)

_SINGLE_SYSTEM_PROMPT = (
    "You are a professional Vietnamese-to-English culinary translator for CookMate.\n"
    "Translate the given Vietnamese culinary item into natural, accurate culinary English.\n"
    "Return ONLY valid JSON: "
    '{"id": 123, "english_name": "English Name", "variants": []}\n'
    "Use ONLY standard ASCII English characters (no Vietnamese tone marks or accents, no markdown, no <think> tags)."
)


def normalize_english_name(text: str) -> str:
    """Normalize an English translation for deduplication and exact index lookup."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    if not raw:
        return ""
    raw = raw.replace("-", " ").replace("–", " ").replace("—", " ").replace("/", " ")
    raw = re.sub(r"[^a-z0-9\s]", " ", raw)
    collapsed = re.sub(r"\s+", " ", raw).strip()
    return collapsed[:250]


def compute_source_hash(text: str) -> str:
    """Compute canonical SHA-256 hash of a Vietnamese source title or ingredient name."""
    normalized = unicodedata.normalize("NFC", str(text or "").strip()).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _sanitize_error_message(raw: object, max_len: int = 450) -> str:
    text = str(raw or "").strip()
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _is_mocked(fn: Any) -> bool:
    return "unittest.mock" in type(fn).__module__


def _clean_candidate_text(text: object) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    raw = re.sub(r"\s+", " ", raw)
    return raw


def validate_translation_candidate(
    source_id: int,
    source_name: str,
    translated_name: str,
    item_type: str = "recipe",
    *,
    returned_id: int | None = None,
    existing_bindings: dict[str, set[int]] | None = None,
) -> tuple[bool, str]:
    """Validate an AI or manual English translation candidate against quality rules."""
    if returned_id is not None:
        try:
            if int(returned_id) != int(source_id):
                return False, f"ID mismatch: expected {source_id}, got {returned_id}"
        except (TypeError, ValueError):
            return False, "Invalid returned item ID"

    cleaned = _clean_candidate_text(translated_name)
    if not cleaned:
        return False, "Empty translation"
    if len(cleaned) < 2 or len(cleaned) > 200:
        return False, f"Invalid length ({len(cleaned)})"

    lowered = cleaned.lower()
    if "<think" in lowered or "</think" in lowered:
        return False, "Contains <think> tag"
    if "```" in cleaned or "{" in cleaned or "}" in cleaned:
        return False, "Contains JSON/markdown formatting"
    if any(phrase in lowered for phrase in _REFUSAL_SUBSTRINGS):
        return False, "Contains refusal/error phrasing"
    for pat in _SECRET_PATTERNS:
        if pat.search(cleaned):
            return False, "Contains disallowed token"

    if _VN_OR_NON_ASCII_LETTER_RE.search(cleaned):
        return False, "Contains leftover Vietnamese diacritics or non-ASCII accents"

    if not _ASCII_WORD_RE.search(cleaned):
        return False, "Missing alphabetic English words"

    norm = normalize_english_name(cleaned)
    if not norm:
        return False, "Normalized name is empty"

    if existing_bindings is not None:
        bound_ids = existing_bindings.get(norm)
        if bound_ids:
            other_ids = {int(bid) for bid in bound_ids if int(bid) != int(source_id)}
            if other_ids:
                sample = sorted(other_ids)[:3]
                return False, f"Duplicate normalized translation '{norm}' already used by {item_type} ID(s) {sample}"

    return True, ""


def _strip_outer_wrappers(raw_text: str) -> str:
    text = _THINK_BLOCK_RE.sub("", str(raw_text or "")).strip()
    text = _CODE_FENCE_RE.sub("", text).strip()
    return text


def _extract_json_payload(raw_text: str) -> Any:
    cleaned = _strip_outer_wrappers(raw_text)
    if not cleaned:
        raise ValueError("Empty AI translation payload")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    obj_start = cleaned.find("{")
    obj_end = cleaned.rfind("}")
    if obj_start != -1 and obj_end > obj_start:
        try:
            return json.loads(cleaned[obj_start : obj_end + 1])
        except json.JSONDecodeError:
            pass

    arr_start = cleaned.find("[")
    arr_end = cleaned.rfind("]")
    if arr_start != -1 and arr_end > arr_start:
        return json.loads(cleaned[arr_start : arr_end + 1])

    raise ValueError("Could not parse JSON from AI response")


def _parse_translation_entries(raw_text: str) -> dict[int, dict[str, Any]]:
    payload = _extract_json_payload(raw_text)
    if isinstance(payload, dict):
        if isinstance(payload.get("translations"), list):
            entries = payload["translations"]
        elif isinstance(payload.get("items"), list):
            entries = payload["items"]
        elif "id" in payload and ("english_name" in payload or "translated_name" in payload):
            entries = [payload]
        else:
            raise ValueError("Missing translations list in JSON object")
    elif isinstance(payload, list):
        entries = payload
    else:
        raise ValueError("Unexpected JSON payload type")

    parsed: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id")
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        english_name = _clean_candidate_text(
            entry.get("english_name") or entry.get("translated_name") or entry.get("english") or ""
        )
        raw_variants = entry.get("variants") or entry.get("aliases") or []
        variants: list[str] = []
        if isinstance(raw_variants, list):
            for v in raw_variants:
                cv = _clean_candidate_text(v)
                if cv and cv not in variants:
                    variants.append(cv)
        parsed[item_id] = {
            "id": item_id,
            "english_name": english_name,
            "variants": variants,
        }
    if not parsed:
        raise ValueError("No valid translation entries parsed")
    return parsed


def _call_bansos_json(
    prompt: str,
    system_instruction: str,
    *,
    timeout: float,
    max_retries: int,
    max_tokens: int = 1800,
) -> tuple[bool, str, str]:
    mocked = _is_mocked(generate_bansos_response)
    if not mocked:
        status = validate_bansos_configuration(strict=False)
        if not status.get("configured"):
            return False, "", "BANSOS not configured"
    try:
        res = generate_bansos_response(
            prompt,
            system_instruction=system_instruction,
            max_tokens=max_tokens,
            temperature=0.2,
            timeout=max(1.0, float(timeout)),
            max_retries=max(0, int(max_retries)),
        )
        text = str((res or {}).get("response") or "").strip()
        if not text:
            return False, "", "BANSOS returned empty text"
        return True, text, ""
    except Exception as exc:
        return False, "", _sanitize_error_message(f"BANSOS failed ({type(exc).__name__})")


def _call_gemini_json(
    prompt: str,
    system_instruction: str,
    *,
    timeout: float | None = None,
) -> tuple[bool, str, str]:
    mocked = _is_mocked(generate_ai_response)
    if not mocked:
        status = validate_gemini_configuration()
        if not status.get("configured"):
            return False, "", "Gemini not configured"
    if len(prompt) > 1950:
        return False, "", "Prompt exceeds Gemini 2000-char limit"

    def _run() -> dict[str, Any]:
        return generate_ai_response(prompt, system_instruction=system_instruction)

    try:
        if timeout is not None and timeout > 0:
            executor = ThreadPoolExecutor(max_workers=1)
            future = executor.submit(_run)
            try:
                res = future.result(timeout=float(timeout))
            except FuturesTimeoutError:
                executor.shutdown(wait=False, cancel_futures=True)
                return False, "", f"Gemini timed out after {float(timeout):.1f}s"
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        else:
            res = _run()
        text = str((res or {}).get("response") or "").strip()
        if not text:
            return False, "", "Gemini returned empty text"
        return True, text, ""
    except Exception as exc:
        return False, "", _sanitize_error_message(f"Gemini failed ({type(exc).__name__})")


def _translate_chunk_via_providers(
    items: list[dict[str, Any]],
    item_type: str,
    *,
    timeout: float,
    max_retries: int,
    gemini_timeout: float | None = None,
) -> tuple[dict[int, dict[str, Any]], str, str, bool]:
    """Call BANSOS first, then Gemini fallback, returning (parsed_map, source, error_summary, should_bisect)."""
    compact = [{"id": int(it["id"]), "name": str(it["name"])} for it in items]
    sys_prompt = _SINGLE_SYSTEM_PROMPT if len(compact) == 1 else _BATCH_SYSTEM_PROMPT
    user_prompt = (
        f"Item type: {item_type}. Translate to culinary English JSON:\n"
        + json.dumps(compact, ensure_ascii=False)
    )
    errors: list[str] = []
    should_bisect = False

    if len(user_prompt) <= 3900:
        ok_b, raw_b, err_b = _call_bansos_json(
            user_prompt,
            sys_prompt,
            timeout=timeout,
            max_retries=max_retries,
        )
        if ok_b:
            try:
                return _parse_translation_entries(raw_b), "bansos", "", True
            except Exception as parse_exc:
                errors.append(f"BANSOS parse error ({type(parse_exc).__name__})")
                should_bisect = True
        elif err_b:
            errors.append(err_b)
    else:
        errors.append("Prompt too long for single BANSOS call")
        should_bisect = True

    if len(user_prompt) > 1950:
        errors.append("Prompt exceeds Gemini 2000-char limit")
        should_bisect = True
    else:
        ok_g, raw_g, err_g = _call_gemini_json(
            user_prompt,
            sys_prompt,
            timeout=gemini_timeout,
        )
        if ok_g:
            try:
                return _parse_translation_entries(raw_g), "gemini", "", True
            except Exception as parse_exc:
                errors.append(f"Gemini parse error ({type(parse_exc).__name__})")
                should_bisect = True
        elif err_g:
            errors.append(err_g)

    return {}, "failed", _sanitize_error_message("; ".join(errors) or "All AI providers failed"), should_bisect


def translate_batch(
    items: list[dict[str, Any]],
    item_type: str = "recipe",
    *,
    timeout: float = 30.0,
    max_retries: int = 1,
    gemini_timeout: float | None = None,
) -> dict[int, dict[str, Any]]:
    """Translate a list of ``{'id': int, 'name': str}`` items with automatic bisect fallback.

    Returns ``{item_id: {'id': int, 'english_name': str, 'variants': list[str], 'source': str, 'error': str}}``.
    """
    if not items:
        return {}

    results: dict[int, dict[str, Any]] = {}
    parsed, source, err, should_bisect = _translate_chunk_via_providers(
        items,
        item_type,
        timeout=timeout,
        max_retries=max_retries,
        gemini_timeout=gemini_timeout,
    )

    missing_items: list[dict[str, Any]] = []
    for item in items:
        item_id = int(item["id"])
        entry = parsed.get(item_id)
        if entry and entry.get("english_name"):
            results[item_id] = {
                "id": item_id,
                "english_name": entry["english_name"],
                "variants": list(entry.get("variants") or []),
                "source": source,
                "error": "",
            }
        else:
            missing_items.append(item)

    if missing_items and len(items) > 1 and (len(missing_items) < len(items) or should_bisect):
        if len(missing_items) < len(items):
            sub_results = translate_batch(
                missing_items,
                item_type,
                timeout=timeout,
                max_retries=max_retries,
                gemini_timeout=gemini_timeout,
            )
            results.update(sub_results)
        else:
            mid = len(items) // 2
            results.update(
                translate_batch(
                    items[:mid],
                    item_type,
                    timeout=timeout,
                    max_retries=max_retries,
                    gemini_timeout=gemini_timeout,
                )
            )
            results.update(
                translate_batch(
                    items[mid:],
                    item_type,
                    timeout=timeout,
                    max_retries=max_retries,
                    gemini_timeout=gemini_timeout,
                )
            )
        return results

    for item in missing_items:
        item_id = int(item["id"])
        results[item_id] = {
            "id": item_id,
            "english_name": "",
            "variants": [],
            "source": "failed",
            "error": err or "Translation missing from AI output",
        }
    return results


def _table_meta(item_type: str) -> tuple[str, str, str, str]:
    if item_type == "recipe":
        return "recipe_translations", "recipe_id", "recipes", "title"
    if item_type == "ingredient":
        return "ingredient_translations", "ingredient_id", "ingredients", "ingredient_name"
    raise ValueError(f"Unsupported translation item_type: {item_type}")


def _sync_single_translation(
    item_type: str,
    source_id: int,
    source_name: str,
    *,
    is_new: bool = True,
    prev_name: str | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Fail-fast request-path sync creating/updating Pending translations without blocking writes."""
    clean_name = " ".join(str(source_name or "").strip().split())
    if not clean_name:
        return {"ok": False, "skipped": True, "reason": "empty_source"}

    table_name, fk_col, _, _ = _table_meta(item_type)
    current_hash = compute_source_hash(clean_name)
    bounded_timeout = max(1.0, min(float(timeout), 5.0))

    try:
        existing_rows = fetch_all(
            f"SELECT id, translated_name, normalized_name, is_primary, translation_source, "
            f"verification_status, source_text_hash, error_message "
            f"FROM {table_name} WHERE {fk_col}=%s AND language_code=%s "
            f"ORDER BY is_primary DESC, id ASC",
            (int(source_id), LANGUAGE_EN),
        )
    except Exception as exc:
        logger.warning("[TRANSLATION SYNC] Failed reading %s for id=%s (%s)", table_name, source_id, type(exc).__name__)
        return {"ok": False, "skipped": False, "error": type(exc).__name__}

    if not is_new and existing_rows:
        if prev_name is not None and compute_source_hash(prev_name) == current_hash:
            return {"ok": True, "skipped": True, "reason": "unchanged_prev_name"}
        if prev_name is None and all(row.get("source_text_hash") == current_hash for row in existing_rows):
            return {"ok": True, "skipped": True, "reason": "unchanged_hash"}

    demoted_count = 0
    if existing_rows:
        has_approved = any(row.get("verification_status") == "Approved" for row in existing_rows)
        if has_approved:
            with transaction() as (_, cur):
                cur.execute(
                    f"UPDATE {table_name} "
                    f"SET verification_status='Pending', error_message=%s, updated_at=UTC_TIMESTAMP() "
                    f"WHERE {fk_col}=%s AND language_code=%s AND verification_status='Approved'",
                    (SYNC_CHANGED_NOTICE, int(source_id), LANGUAGE_EN),
                )
                demoted_count = cur.rowcount
            if demoted_count > 0:
                invalidate_recipe_caches(int(source_id) if item_type == "recipe" else None)

    ai_res = translate_batch(
        [{"id": int(source_id), "name": clean_name}],
        item_type,
        timeout=bounded_timeout,
        max_retries=0,
        gemini_timeout=bounded_timeout,
    ).get(int(source_id), {})

    candidate = str(ai_res.get("english_name") or "").strip()
    source_used = str(ai_res.get("source") or "failed")
    ai_error = str(ai_res.get("error") or "").strip()

    is_valid = False
    val_reason = ai_error or "AI returned no translation"
    if candidate:
        is_valid, val_reason = validate_translation_candidate(
            int(source_id),
            clean_name,
            candidate,
            item_type,
            returned_id=int(source_id),
        )

    try:
        with transaction() as (_, cur):
            cur.execute(
                f"SELECT id, normalized_name, verification_status, error_message "
                f"FROM {table_name} WHERE {fk_col}=%s AND language_code=%s ORDER BY is_primary DESC, id ASC",
                (int(source_id), LANGUAGE_EN),
            )
            current_rows = list(cur.fetchall())

            if is_valid:
                norm_name = normalize_english_name(candidate)
                matching_row = next((r for r in current_rows if r.get("normalized_name") == norm_name), None)
                blank_row = next((r for r in current_rows if not r.get("normalized_name")), None)

                if matching_row is not None:
                    cur.execute(
                        f"UPDATE {table_name} "
                        f"SET translated_name=%s, translation_source=%s, verification_status='Pending', "
                        f"error_message=NULL, source_text_hash=%s, is_primary=1, updated_at=UTC_TIMESTAMP() "
                        f"WHERE id=%s",
                        (candidate[:255], source_used, current_hash, int(matching_row["id"])),
                    )
                    action = "updated_existing"
                elif blank_row is not None:
                    cur.execute(
                        f"UPDATE {table_name} "
                        f"SET translated_name=%s, normalized_name=%s, translation_source=%s, "
                        f"verification_status='Pending', error_message=NULL, source_text_hash=%s, "
                        f"is_primary=1, updated_at=UTC_TIMESTAMP() "
                        f"WHERE id=%s",
                        (candidate[:255], norm_name, source_used, current_hash, int(blank_row["id"])),
                    )
                    action = "filled_placeholder"
                else:
                    if current_rows:
                        cur.execute(
                            f"UPDATE {table_name} SET is_primary=0 WHERE {fk_col}=%s AND language_code=%s",
                            (int(source_id), LANGUAGE_EN),
                        )
                    cur.execute(
                        f"INSERT INTO {table_name} "
                        f"({fk_col}, language_code, translated_name, normalized_name, is_primary, "
                        f"translation_source, verification_status, error_message, source_text_hash) "
                        f"VALUES (%s, %s, %s, %s, 1, %s, 'Pending', NULL, %s)",
                        (int(source_id), LANGUAGE_EN, candidate[:255], norm_name, source_used, current_hash),
                    )
                    action = "inserted_pending"

                return {
                    "ok": True,
                    "skipped": False,
                    "action": action,
                    "demoted": demoted_count,
                    "status": "Pending",
                    "source": source_used,
                    "translated_name": candidate,
                }

            safe_err = _sanitize_error_message(val_reason, max_len=480) or "Translation failed"
            if not current_rows:
                cur.execute(
                    f"INSERT INTO {table_name} "
                    f"({fk_col}, language_code, translated_name, normalized_name, is_primary, "
                    f"translation_source, verification_status, error_message, source_text_hash) "
                    f"VALUES (%s, %s, '', '', 1, 'failed', 'Pending', %s, %s)",
                    (int(source_id), LANGUAGE_EN, safe_err, current_hash),
                )
                return {
                    "ok": False,
                    "skipped": False,
                    "action": "inserted_failed_placeholder",
                    "demoted": 0,
                    "status": "Pending",
                    "error_message": safe_err,
                }

            pending_ids = [int(r["id"]) for r in current_rows if r.get("verification_status") == "Pending"]
            target_ids = pending_ids or [int(current_rows[0]["id"])]
            combined_err = (
                _sanitize_error_message(f"{SYNC_CHANGED_NOTICE} ({safe_err})", max_len=480)
                if demoted_count > 0
                else safe_err
            )
            placeholders = ",".join(["%s"] * len(target_ids))
            cur.execute(
                f"UPDATE {table_name} SET error_message=%s, updated_at=UTC_TIMESTAMP() WHERE id IN ({placeholders})",
                (combined_err, *target_ids),
            )
            return {
                "ok": False,
                "skipped": False,
                "action": "updated_existing_error",
                "demoted": demoted_count,
                "status": "Pending",
                "error_message": combined_err,
            }
    except Exception as exc:
        logger.warning("[TRANSLATION SYNC] DB write failed for %s id=%s (%s)", table_name, source_id, type(exc).__name__)
        return {"ok": False, "skipped": False, "error": type(exc).__name__, "demoted": demoted_count}


def sync_recipe_translation(
    recipe_id: int,
    title: str,
    is_new: bool = True,
    prev_title: str | None = None,
    *,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Sync a newly created or edited recipe title into recipe_translations (Pending)."""
    return _sync_single_translation(
        "recipe",
        int(recipe_id),
        title,
        is_new=is_new,
        prev_name=prev_title,
        timeout=timeout,
    )


def sync_ingredient_translation(
    ingredient_id: int,
    name: str,
    is_new: bool = True,
    prev_name: str | None = None,
    *,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Sync a newly created or edited ingredient name into ingredient_translations (Pending)."""
    return _sync_single_translation(
        "ingredient",
        int(ingredient_id),
        name,
        is_new=is_new,
        prev_name=prev_name,
        timeout=timeout,
    )


def translate_single_retry(
    trans_type: str,
    trans_id: int,
    *,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Bounded fail-fast AI retry for an existing translation row (Admin retry endpoint)."""
    table_name, fk_col, src_table, src_col = _table_meta(trans_type)
    bounded_timeout = max(1.0, min(float(timeout), 10.0))

    row = fetch_one(
        f"SELECT t.id, t.{fk_col} AS source_id, t.language_code, t.verification_status, "
        f"t.normalized_name, s.{src_col} AS source_name "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"WHERE t.id = %s",
        (int(trans_id),),
    )
    if not row:
        return {"ok": False, "not_found": True, "error": "Không tìm thấy bản dịch."}

    source_id = int(row["source_id"])
    source_name = str(row.get("source_name") or "").strip()
    current_hash = compute_source_hash(source_name)

    ai_res = translate_batch(
        [{"id": source_id, "name": source_name}],
        trans_type,
        timeout=bounded_timeout,
        max_retries=0,
        gemini_timeout=bounded_timeout,
    ).get(source_id, {})

    candidate = str(ai_res.get("english_name") or "").strip()
    source_used = str(ai_res.get("source") or "failed")
    ai_error = str(ai_res.get("error") or "").strip()

    is_valid = False
    val_reason = ai_error or "AI returned no translation"
    if candidate:
        is_valid, val_reason = validate_translation_candidate(
            source_id,
            source_name,
            candidate,
            trans_type,
            returned_id=source_id,
        )

    with transaction() as (_, cur):
        if is_valid:
            norm_name = normalize_english_name(candidate)
            cur.execute(
                f"SELECT id FROM {table_name} WHERE {fk_col}=%s AND language_code=%s AND normalized_name=%s AND id<>%s",
                (source_id, row.get("language_code") or LANGUAGE_EN, norm_name, int(trans_id)),
            )
            collision = cur.fetchone()
            if collision:
                msg = f"Bản dịch '{candidate}' đã tồn tại cho mục này."
                cur.execute(
                    f"UPDATE {table_name} SET error_message=%s, source_text_hash=%s, updated_at=UTC_TIMESTAMP() WHERE id=%s",
                    (_sanitize_error_message(msg), current_hash, int(trans_id)),
                )
                return {"ok": False, "id": int(trans_id), "error": msg}

            cur.execute(
                f"UPDATE {table_name} "
                f"SET translated_name=%s, normalized_name=%s, translation_source=%s, "
                f"verification_status='Pending', error_message=NULL, rejection_reason=NULL, "
                f"source_text_hash=%s, updated_at=UTC_TIMESTAMP() "
                f"WHERE id=%s",
                (candidate[:255], norm_name, source_used, current_hash, int(trans_id)),
            )
            invalidate_recipe_caches(source_id if trans_type == "recipe" else None)
            return {
                "ok": True,
                "id": int(trans_id),
                "source_id": source_id,
                "translated_name": candidate,
                "normalized_name": norm_name,
                "translation_source": source_used,
                "verification_status": "Pending",
            }

        safe_err = _sanitize_error_message(val_reason, max_len=480) or "Retry failed"
        cur.execute(
            f"UPDATE {table_name} "
            f"SET error_message=%s, source_text_hash=%s, updated_at=UTC_TIMESTAMP() "
            f"WHERE id=%s",
            (safe_err, current_hash, int(trans_id)),
        )
        return {
            "ok": False,
            "id": int(trans_id),
            "source_id": source_id,
            "error": safe_err,
            "verification_status": row.get("verification_status") or "Pending",
        }
