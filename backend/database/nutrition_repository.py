# -*- coding: utf-8 -*-
"""MySQL repository functions for ingredient search, AI lookup logging, admin nutrition management, recalculation, and notifications."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any

from backend.database.connection import cursor as db_cursor_ctx, fetch_all, fetch_one, transaction
from backend.config import Config
from backend.security.validators import clean_text
from backend.services.cache_invalidation import invalidate_recipe_caches
from backend.services.nutrition_service import (
    NUTRIENT_FIELDS,
    calculate_recipe_nutrition,
    convert_quantity_to_base,
    find_exact_or_alias_match,
    format_ingredient_record,
    infer_base_unit,
    normalize_ascii,
    parse_aliases,
    sanitize_nutrient_value,
    search_ingredients_in_db,
)

_SECRET_SCRUB_RE = re.compile(r"(AIza[0-9A-Za-z_-]{15,}|sk-[0-9A-Za-z]{16,}|(?:api_key|key)=[^&\s]+)", re.I)


def _format_utc_iso(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = str(value).strip()
    if not raw:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?", raw):
        return raw.replace(" ", "T", 1) + "Z"
    return raw


def _scrub_text(value: Any, *, max_len: int = 500) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    for secret in (getattr(Config, "GEMINI_API_KEY", ""), getattr(Config, "USDA_API_KEY", "")):
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    return _SECRET_SCRUB_RE.sub("[REDACTED]", text)[:max_len]


def _scrub_error_message(message: Any) -> str:
    return _scrub_text(message, max_len=500)


def _format_admin_ingredient(row: dict[str, Any]) -> dict[str, Any]:
    base = format_ingredient_record(row)
    base.update({
        "usageCount": int(row.get("usage_count") or 0),
        "verifiedBy": row.get("verified_by"),
        "verifiedByName": row.get("verified_by_name") or "",
        "verifiedAt": _format_utc_iso(row.get("verified_at")),
        "lastLookupAt": _format_utc_iso(row.get("last_lookup_at")),
        "lookupError": row.get("lookup_error") or "",
        "createdAt": _format_utc_iso(row.get("created_at")),
    })
    return base


def _load_all_ingredients_and_synonyms() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ingredients = fetch_all(
        "SELECT ingredient_id, ingredient_name, aliases_json, category, unit, base_unit, "
        "calories, protein, fat, carbs, fiber, is_popular, nutrition_status, data_source, source_url "
        "FROM ingredients ORDER BY is_popular DESC, ingredient_id ASC"
    )
    synonyms = fetch_all("SELECT canonical_term, variant_term FROM chatbot_synonyms")
    return ingredients, synonyms


def search_ingredients_with_synonyms(query: str, limit: int = 15) -> list[dict[str, Any]]:
    cleaned = str(query or "").strip()
    if not cleaned:
        return []
    ingredients, synonyms = _load_all_ingredients_and_synonyms()
    return search_ingredients_in_db(cleaned, ingredients, synonyms=synonyms, limit=limit)


def get_ingredient_by_id(ingredient_id: int) -> dict[str, Any] | None:
    row = fetch_one(
        "SELECT i.*, u.full_name AS verified_by_name, "
        "(SELECT COUNT(DISTINCT ri.recipe_id) FROM recipe_ingredients ri WHERE ri.ingredient_id = i.ingredient_id) AS usage_count "
        "FROM ingredients i "
        "LEFT JOIN users u ON u.user_id = i.verified_by "
        "WHERE i.ingredient_id = %s",
        (int(ingredient_id),),
    )
    return _format_admin_ingredient(row) if row else None


def find_exact_or_alias_ingredient(name: str) -> dict[str, Any] | None:
    cleaned = str(name or "").strip()
    if not cleaned:
        return None
    ingredients, synonyms = _load_all_ingredients_and_synonyms()
    matched = find_exact_or_alias_match(cleaned, ingredients, synonyms=synonyms)
    if matched:
        return get_ingredient_by_id(int(matched["id"])) or matched
    return None


def _select_conflicting_ingredient(cur: Any, name: str) -> dict[str, Any] | None:
    cur.execute(
        "SELECT i.*, u.full_name AS verified_by_name, 0 AS usage_count "
        "FROM ingredients i LEFT JOIN users u ON u.user_id = i.verified_by "
        "WHERE i.ingredient_name = %s LIMIT 1",
        (name,),
    )
    row = cur.fetchone()
    if row:
        return row
    target_asc = normalize_ascii(name)
    cur.execute(
        "SELECT i.*, u.full_name AS verified_by_name, 0 AS usage_count "
        "FROM ingredients i LEFT JOIN users u ON u.user_id = i.verified_by"
    )
    for cand in cur.fetchall():
        if normalize_ascii(cand.get("ingredient_name")) == target_asc:
            return cand
    return None


def _select_conflicting_ingredient_fresh(name: str) -> dict[str, Any] | None:
    """Query outside an active transaction's REPEATABLE READ snapshot to find a concurrently committed row."""
    with db_cursor_ctx() as (_, fresh_cur):
        return _select_conflicting_ingredient(fresh_cur, name)


def create_or_get_ingredient_safe(payload: dict[str, Any], *, cur: Any | None = None) -> dict[str, Any]:
    """Insert a new ingredient cleanly, handling MySQL errno 1062 collation/race duplicates."""
    name = clean_text(payload.get("name") or payload.get("ingredient_name"), maximum=200, required=True)
    category = clean_text(payload.get("category") or "Khác", maximum=100) or "Khác"
    raw_base_unit = str(payload.get("baseUnit") or payload.get("base_unit") or "").strip().lower()
    raw_unit = str(payload.get("unit") or "").strip()
    base_unit = raw_base_unit if raw_base_unit in ("g", "ml") else infer_base_unit(raw_unit)
    unit = clean_text(raw_unit or f"100{base_unit}", maximum=30)
    aliases = parse_aliases(payload.get("aliases") if "aliases" in payload else payload.get("aliases_json"))
    aliases_json = json.dumps(aliases, ensure_ascii=False) if aliases else None

    nutrition_status = str(
        payload.get("nutritionStatus") or payload.get("nutrition_status") or "pending_lookup"
    ).strip().lower()
    if nutrition_status not in ("pending_lookup", "lookup_failed", "pending_verification", "verified", "rejected"):
        nutrition_status = "pending_lookup"

    nutrients = {
        field: sanitize_nutrient_value(payload.get(field), field, allow_none=True)
        for field in NUTRIENT_FIELDS
    }
    data_source = clean_text(payload.get("dataSource") or payload.get("data_source"), maximum=255) or None
    source_url = clean_text(payload.get("sourceUrl") or payload.get("source_url"), maximum=1000) or None
    lookup_error = _scrub_error_message(payload.get("lookupError") or payload.get("lookup_error")) or None
    last_lookup_at = payload.get("lastLookupAt") or payload.get("last_lookup_at")
    is_popular = bool(payload.get("popular", payload.get("is_popular", False)))

    def _run(db_cur: Any) -> dict[str, Any]:
        try:
            db_cur.execute(
                "INSERT INTO ingredients("
                "ingredient_name, aliases_json, category, unit, base_unit, "
                "calories, protein, fat, carbs, fiber, is_popular, nutrition_status, "
                "data_source, source_url, last_lookup_at, lookup_error"
                ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    name,
                    aliases_json,
                    category,
                    unit,
                    base_unit,
                    nutrients["calories"],
                    nutrients["protein"],
                    nutrients["fat"],
                    nutrients["carbs"],
                    nutrients["fiber"],
                    int(is_popular),
                    nutrition_status,
                    data_source,
                    source_url,
                    last_lookup_at,
                    lookup_error,
                ),
            )
            saved_id = int(db_cur.lastrowid)
            db_cur.execute(
                "SELECT i.*, u.full_name AS verified_by_name, 0 AS usage_count "
                "FROM ingredients i LEFT JOIN users u ON u.user_id = i.verified_by "
                "WHERE i.ingredient_id = %s",
                (saved_id,),
            )
            return _format_admin_ingredient(db_cur.fetchone())
        except Exception as exc:
            if getattr(exc, "errno", None) == 1062:
                existing = _select_conflicting_ingredient(db_cur, name)
                if not existing:
                    existing = _select_conflicting_ingredient_fresh(name)
                if existing:
                    return _format_admin_ingredient(existing)
            raise

    if cur is not None:
        return _run(cur)
    with transaction() as (_, own_cur):
        return _run(own_cur)


def update_ingredient_lookup_result(
    ingredient_id: int,
    fields: dict[str, Any],
    *,
    cur: Any | None = None,
) -> dict[str, Any] | None:
    """Update lookup nutrition/status/provenance fields on an existing ingredient row."""
    updates: list[str] = []
    params: list[Any] = []

    if "category" in fields and fields["category"]:
        updates.append("category = %s")
        params.append(clean_text(fields["category"], maximum=100))
    if "baseUnit" in fields or "base_unit" in fields:
        bu = str(fields.get("baseUnit") or fields.get("base_unit") or "g").strip().lower()
        if bu in ("g", "ml"):
            updates.append("base_unit = %s")
            params.append(bu)
            updates.append("unit = %s")
            params.append(f"100{bu}")
    if "aliases" in fields or "aliases_json" in fields:
        aliases = parse_aliases(fields.get("aliases") if "aliases" in fields else fields.get("aliases_json"))
        updates.append("aliases_json = %s")
        params.append(json.dumps(aliases, ensure_ascii=False) if aliases else None)
    for nutrient in NUTRIENT_FIELDS:
        if nutrient in fields:
            updates.append(f"{nutrient} = %s")
            params.append(sanitize_nutrient_value(fields.get(nutrient), nutrient, allow_none=True))
    if "nutritionStatus" in fields or "nutrition_status" in fields:
        st = str(fields.get("nutritionStatus") or fields.get("nutrition_status") or "").strip().lower()
        if st in ("pending_lookup", "lookup_failed", "pending_verification", "verified", "rejected"):
            updates.append("nutrition_status = %s")
            params.append(st)
    if "dataSource" in fields or "data_source" in fields:
        updates.append("data_source = %s")
        params.append(clean_text(fields.get("dataSource") or fields.get("data_source"), maximum=255) or None)
    if "sourceUrl" in fields or "source_url" in fields:
        updates.append("source_url = %s")
        params.append(clean_text(fields.get("sourceUrl") or fields.get("source_url"), maximum=1000) or None)
    if "lookupError" in fields or "lookup_error" in fields:
        updates.append("lookup_error = %s")
        params.append(_scrub_error_message(fields.get("lookupError") or fields.get("lookup_error")) or None)
    if fields.get("touchLastLookupAt", True):
        updates.append("last_lookup_at = UTC_TIMESTAMP()")

    if not updates:
        return get_ingredient_by_id(ingredient_id)

    def _run(db_cur: Any) -> None:
        db_cur.execute(
            f"UPDATE ingredients SET {', '.join(updates)} WHERE ingredient_id = %s",
            (*params, int(ingredient_id)),
        )

    if cur is not None:
        _run(cur)
    else:
        with transaction() as (_, own_cur):
            _run(own_cur)
    return get_ingredient_by_id(ingredient_id)


def log_nutrition_lookup(
    *,
    ingredient_id: int | None,
    query_text: str,
    normalized_query: str,
    provider: str = "gemini_grounded",
    status: str,
    http_status: int | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    source_name: str | None = None,
    source_url: str | None = None,
    raw_payload: Any = None,
    duration_ms: int = 0,
) -> int:
    valid_statuses = {
        "success",
        "cache_hit",
        "no_source",
        "api_error",
        "auth_error",
        "rate_limited",
        "timeout",
        "invalid_json",
        "offline",
    }
    safe_status = status if status in valid_statuses else "api_error"
    raw_json: str | None = None
    if raw_payload is not None:
        if isinstance(raw_payload, str):
            raw_json = _scrub_text(raw_payload, max_len=20000) or None
        else:
            try:
                serialized = json.dumps(raw_payload, ensure_ascii=False)
                raw_json = _scrub_text(serialized, max_len=20000) or None
            except (TypeError, ValueError):
                raw_json = None

    with transaction() as (_, cur):
        cur.execute(
            "INSERT INTO nutrition_lookup_log("
            "ingredient_id, query_text, normalized_query, provider, status, http_status, "
            "error_code, error_message, source_name, source_url, raw_payload_json, duration_ms, created_at"
            ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP())",
            (
                int(ingredient_id) if ingredient_id else None,
                str(query_text or "")[:255],
                str(normalized_query or "")[:255],
                str(provider or "gemini_grounded")[:80],
                safe_status,
                int(http_status) if http_status is not None else None,
                str(error_code)[:80] if error_code else None,
                _scrub_error_message(error_message) or None,
                str(source_name)[:255] if source_name else None,
                str(source_url)[:1000] if source_url else None,
                raw_json,
                max(0, int(duration_ms or 0)),
            ),
        )
        return int(cur.lastrowid)


def get_recent_lookup_cache(normalized_query: str, ttl_hours: int = 24) -> dict[str, Any] | None:
    norm = str(normalized_query or "").strip()
    if not norm:
        return None
    row = fetch_one(
        "SELECT log_id, ingredient_id, query_text, normalized_query, provider, status, "
        "source_name, source_url, created_at "
        "FROM nutrition_lookup_log "
        "WHERE normalized_query = %s AND status = 'success' AND ingredient_id IS NOT NULL "
        "AND created_at >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s HOUR) "
        "ORDER BY log_id DESC LIMIT 1",
        (norm[:255], max(1, int(ttl_hours))),
    )
    if not row or not row.get("ingredient_id"):
        return None
    ingredient = get_ingredient_by_id(int(row["ingredient_id"]))
    if not ingredient or ingredient["nutritionStatus"] not in ("verified", "pending_verification"):
        return None
    return {"log": row, "ingredient": ingredient}


def admin_list_ingredients(
    status_filter: str = "all",
    query: str = "",
    category: str = "",
) -> dict[str, Any]:
    rows = fetch_all(
        "SELECT i.*, u.full_name AS verified_by_name, "
        "(SELECT COUNT(DISTINCT ri.recipe_id) FROM recipe_ingredients ri WHERE ri.ingredient_id = i.ingredient_id) AS usage_count "
        "FROM ingredients i "
        "LEFT JOIN users u ON u.user_id = i.verified_by "
        "ORDER BY CASE i.nutrition_status "
        "  WHEN 'pending_verification' THEN 0 "
        "  WHEN 'lookup_failed' THEN 1 "
        "  WHEN 'pending_lookup' THEN 2 "
        "  WHEN 'rejected' THEN 3 "
        "  ELSE 4 END, i.is_popular DESC, i.ingredient_id ASC"
    )
    all_items = [_format_admin_ingredient(r) for r in rows]

    def _is_missing_data(item: dict[str, Any]) -> bool:
        return any(item.get(field) is None for field in NUTRIENT_FIELDS)

    counts = {
        "all": len(all_items),
        "verified": sum(1 for it in all_items if it["nutritionStatus"] == "verified"),
        "pending_verification": sum(1 for it in all_items if it["nutritionStatus"] == "pending_verification"),
        "lookup_failed": sum(1 for it in all_items if it["nutritionStatus"] == "lookup_failed"),
        "missing_data": sum(1 for it in all_items if _is_missing_data(it)),
        "pending_lookup": sum(1 for it in all_items if it["nutritionStatus"] == "pending_lookup"),
        "rejected": sum(1 for it in all_items if it["nutritionStatus"] == "rejected"),
    }

    norm_filter = str(status_filter or "all").strip().lower()
    if norm_filter == "missing_data":
        filtered = [it for it in all_items if _is_missing_data(it)]
    elif norm_filter in ("verified", "pending_verification", "lookup_failed", "pending_lookup", "rejected"):
        filtered = [it for it in all_items if it["nutritionStatus"] == norm_filter]
    else:
        filtered = list(all_items)

    cat_clean = str(category or "").strip()
    if cat_clean and cat_clean.lower() not in ("all", "tất cả"):
        cat_asc = normalize_ascii(cat_clean)
        filtered = [it for it in filtered if normalize_ascii(it.get("category")) == cat_asc]

    q_clean = str(query or "").strip()
    if q_clean:
        q_asc = normalize_ascii(q_clean)
        q_low = q_clean.lower()
        filtered = [
            it
            for it in filtered
            if q_low in it["name"].lower()
            or q_asc in normalize_ascii(it["name"])
            or any(q_asc in normalize_ascii(alias) for alias in it.get("aliases") or [])
            or q_asc in normalize_ascii(it.get("dataSource") or "")
        ]

    return {"ingredients": filtered, "counts": counts, "total": len(filtered)}


def admin_get_ingredient_detail(ingredient_id: int) -> dict[str, Any] | None:
    ingredient = get_ingredient_by_id(ingredient_id)
    if not ingredient:
        return None
    using_recipes = fetch_all(
        "SELECT ri.recipe_id AS id, r.title, r.status, ri.amount, ri.unit, "
        "r.created_by AS authorId, COALESCE(u.full_name, 'CookMate') AS authorName, "
        "r.nutrition_status AS nutritionStatus "
        "FROM recipe_ingredients ri "
        "JOIN recipes r ON r.recipe_id = ri.recipe_id "
        "LEFT JOIN users u ON u.user_id = r.created_by "
        "WHERE ri.ingredient_id = %s "
        "ORDER BY r.recipe_id DESC",
        (int(ingredient_id),),
    )
    for rec in using_recipes:
        rec["id"] = int(rec["id"])
        rec["status"] = str(rec.get("status") or "PENDING").lower()

    logs = fetch_all(
        "SELECT log_id AS id, ingredient_id AS ingredientId, query_text AS queryText, "
        "normalized_query AS normalizedQuery, provider, status, http_status AS httpStatus, "
        "error_code AS errorCode, error_message AS errorMessage, source_name AS sourceName, "
        "source_url AS sourceUrl, duration_ms AS durationMs, created_at AS createdAt "
        "FROM nutrition_lookup_log WHERE ingredient_id = %s ORDER BY log_id DESC LIMIT 20",
        (int(ingredient_id),),
    )
    for log_row in logs:
        log_row["id"] = int(log_row["id"])
        log_row["createdAt"] = _format_utc_iso(log_row.get("createdAt"))

    return {
        "ingredient": ingredient,
        "usingRecipes": using_recipes,
        "lookupLogs": logs,
    }


def invalidate_ai_search_cache_for_recipes(recipe_ids: list[int], cur: Any | None = None) -> int:
    if not recipe_ids:
        return 0
    id_set = {int(rid) for rid in recipe_ids}

    def _run(db_cur: Any) -> int:
        try:
            placeholders = ",".join(["%s"] * len(id_set))
            db_cur.execute(
                f"SELECT recipe_id, title FROM recipes WHERE recipe_id IN ({placeholders})",
                tuple(id_set),
            )
            titles = {str(r.get("title") or "").strip().lower() for r in db_cur.fetchall() if r.get("title")}
            db_cur.execute("SELECT cache_id, query_dish, normalized_json FROM ai_search_cache")
            to_delete: list[int] = []
            for row in db_cur.fetchall():
                cid = int(row["cache_id"])
                raw = str(row.get("normalized_json") or "")
                q_dish = str(row.get("query_dish") or "").strip().lower()
                matched = any(re.search(rf'"id"\s*:\s*{rid}\b', raw) for rid in id_set)
                if not matched and titles:
                    raw_low = raw.lower()
                    matched = any(title in raw_low or title in q_dish for title in titles)
                if matched:
                    to_delete.append(cid)
            if not to_delete:
                return 0
            del_placeholders = ",".join(["%s"] * len(to_delete))
            db_cur.execute(f"DELETE FROM ai_search_cache WHERE cache_id IN ({del_placeholders})", tuple(to_delete))
            return int(db_cur.rowcount or 0)
        except Exception:
            return 0

    if cur is not None:
        deleted = _run(cur)
    else:
        with transaction() as (_, own_cur):
            deleted = _run(own_cur)

    try:
        invalidate_recipe_caches(None)
    except Exception:
        pass
    return deleted


def recalculate_recipe_nutrition(recipe_id: int, cur: Any | None = None) -> dict[str, Any] | None:
    """Recompute deterministic recipe nutrition and persist to recipes + recipe_ingredients."""
    def _run(db_cur: Any) -> dict[str, Any] | None:
        db_cur.execute(
            "SELECT recipe_id, servings FROM recipes WHERE recipe_id = %s FOR UPDATE",
            (int(recipe_id),),
        )
        recipe_row = db_cur.fetchone()
        if not recipe_row:
            return None

        db_cur.execute(
            "SELECT ri.id, ri.ingredient_id, ri.ingredient_name, ri.amount, ri.quantity, ri.unit, ri.sort_order, "
            "i.unit AS ingredient_unit, i.base_unit, i.calories AS ingredient_calories, "
            "i.protein AS ingredient_protein, i.fat AS ingredient_fat, i.carbs AS ingredient_carbs, "
            "i.fiber AS ingredient_fiber, i.nutrition_status AS ingredient_nutrition_status "
            "FROM recipe_ingredients ri "
            "LEFT JOIN ingredients i ON i.ingredient_id = ri.ingredient_id "
            "WHERE ri.recipe_id = %s ORDER BY ri.sort_order, ri.id",
            (int(recipe_id),),
        )
        ing_rows = list(db_cur.fetchall())
        calc = calculate_recipe_nutrition(ing_rows, servings=recipe_row.get("servings") or 1)

        for idx, row_data in enumerate(ing_rows):
            conv = convert_quantity_to_base(
                row_data.get("quantity") if row_data.get("quantity") is not None else row_data.get("amount"),
                row_data.get("unit"),
                base_unit=row_data.get("base_unit"),
            )
            db_cur.execute(
                "UPDATE recipe_ingredients SET quantity = %s, unit_status = %s WHERE id = %s",
                (conv["quantity"], conv["unitStatus"], int(row_data["id"])),
            )

        per_serving = calc["perServing"]
        missing_json = json.dumps(calc["nutritionMissing"], ensure_ascii=False)
        db_cur.execute(
            "UPDATE recipes SET "
            "calories = %s, protein = %s, carbs = %s, fat = %s, fiber = %s, "
            "nutrition_status = %s, nutrition_missing_json = %s, "
            "nutrition_calculated_at = UTC_TIMESTAMP(), updated_at = UTC_TIMESTAMP() "
            "WHERE recipe_id = %s",
            (
                per_serving["calories"],
                per_serving["protein"],
                per_serving["carbs"],
                per_serving["fat"],
                per_serving["fiber"],
                calc["nutritionStatus"],
                missing_json,
                int(recipe_id),
            ),
        )
        return calc

    if cur is not None:
        return _run(cur)
    with transaction() as (_, own_cur):
        return _run(own_cur)


def recalculate_recipes_for_ingredient(ingredient_id: int, cur: Any | None = None) -> list[int]:
    """Recalculate all recipes referencing ingredient_id and invalidate stale ai_search_cache."""
    def _run(db_cur: Any) -> list[int]:
        db_cur.execute(
            "SELECT DISTINCT recipe_id FROM recipe_ingredients WHERE ingredient_id = %s ORDER BY recipe_id",
            (int(ingredient_id),),
        )
        recipe_ids = [int(r["recipe_id"]) for r in db_cur.fetchall()]
        for rid in recipe_ids:
            recalculate_recipe_nutrition(rid, cur=db_cur)
        if recipe_ids:
            invalidate_ai_search_cache_for_recipes(recipe_ids, cur=db_cur)
        return recipe_ids

    if cur is not None:
        return _run(cur)
    with transaction() as (_, own_cur):
        return _run(own_cur)


def admin_save_ingredient(
    payload: dict[str, Any],
    ingredient_id: int | None = None,
    *,
    admin_id: int | None = None,
) -> dict[str, Any] | None:
    raw_status = payload.get("nutritionStatus") or payload.get("nutrition_status")
    valid_statuses = {"pending_lookup", "lookup_failed", "pending_verification", "verified", "rejected"}

    with transaction() as (_, cur):
        if ingredient_id is not None:
            cur.execute("SELECT * FROM ingredients WHERE ingredient_id = %s FOR UPDATE", (int(ingredient_id),))
            existing = cur.fetchone()
            if not existing:
                return None

            if "name" in payload or "ingredient_name" in payload:
                name = clean_text(
                    payload.get("name") if "name" in payload else payload.get("ingredient_name"),
                    maximum=200,
                    required=True,
                )
            else:
                name = str(existing.get("ingredient_name") or "")

            if "category" in payload:
                category = clean_text(payload.get("category") or "Khác", maximum=100) or "Khác"
            else:
                category = str(existing.get("category") or "Khác")

            if "baseUnit" in payload or "base_unit" in payload or "unit" in payload:
                raw_base_unit = str(
                    (payload.get("baseUnit") if "baseUnit" in payload else payload.get("base_unit")) or ""
                ).strip().lower()
                raw_unit = str(payload.get("unit") or "").strip() if "unit" in payload else ""
                if raw_base_unit in ("g", "ml"):
                    base_unit = raw_base_unit
                elif raw_unit:
                    base_unit = infer_base_unit(raw_unit)
                else:
                    base_unit = str(existing.get("base_unit") or "g")
                unit = clean_text(raw_unit or f"100{base_unit}", maximum=30)
            else:
                base_unit = str(existing.get("base_unit") or "g")
                unit = str(existing.get("unit") or f"100{base_unit}")

            if "aliases" in payload or "aliases_json" in payload:
                aliases = parse_aliases(
                    payload.get("aliases") if "aliases" in payload else payload.get("aliases_json")
                )
                aliases_json = json.dumps(aliases, ensure_ascii=False) if aliases else None
            else:
                aliases_json = existing.get("aliases_json")

            nutrients: dict[str, float | None] = {}
            for field in NUTRIENT_FIELDS:
                if field in payload:
                    nutrients[field] = sanitize_nutrient_value(payload.get(field), field, allow_none=True)
                else:
                    nutrients[field] = existing.get(field)

            if "popular" in payload or "is_popular" in payload:
                is_popular = bool(payload.get("popular", payload.get("is_popular", False)))
            else:
                is_popular = bool(existing.get("is_popular", False))

            if "dataSource" in payload or "data_source" in payload:
                data_source = clean_text(
                    payload.get("dataSource") if "dataSource" in payload else payload.get("data_source"),
                    maximum=255,
                ) or None
            else:
                data_source = existing.get("data_source")

            if "sourceUrl" in payload or "source_url" in payload:
                source_url = clean_text(
                    payload.get("sourceUrl") if "sourceUrl" in payload else payload.get("source_url"),
                    maximum=1000,
                ) or None
            else:
                source_url = existing.get("source_url")

            status = str(raw_status).strip().lower() if raw_status else str(existing.get("nutrition_status") or "verified")
            if status not in valid_statuses:
                status = str(existing.get("nutrition_status") or "verified")

            try:
                cur.execute(
                    "UPDATE ingredients SET "
                    "ingredient_name = %s, aliases_json = %s, category = %s, unit = %s, base_unit = %s, "
                    "calories = %s, protein = %s, fat = %s, carbs = %s, fiber = %s, is_popular = %s, "
                    "nutrition_status = %s, data_source = %s, source_url = %s, "
                    "verified_by = CASE WHEN %s = 'verified' AND %s IS NOT NULL THEN %s ELSE verified_by END, "
                    "verified_at = CASE WHEN %s = 'verified' THEN COALESCE(verified_at, UTC_TIMESTAMP()) ELSE verified_at END, "
                    "lookup_error = CASE WHEN %s IN ('verified','pending_verification') THEN NULL ELSE lookup_error END "
                    "WHERE ingredient_id = %s",
                    (
                        name,
                        aliases_json,
                        category,
                        unit,
                        base_unit,
                        nutrients["calories"],
                        nutrients["protein"],
                        nutrients["fat"],
                        nutrients["carbs"],
                        nutrients["fiber"],
                        int(is_popular),
                        status,
                        data_source,
                        source_url,
                        status,
                        admin_id,
                        admin_id,
                        status,
                        status,
                        int(ingredient_id),
                    ),
                )
            except Exception as exc:
                if getattr(exc, "errno", None) == 1062:
                    raise ValueError("Tên nguyên liệu đã tồn tại.") from exc
                raise
            saved_id = int(ingredient_id)
        else:
            name = clean_text(payload.get("name") or payload.get("ingredient_name"), maximum=200, required=True)
            category = clean_text(payload.get("category") or "Khác", maximum=100) or "Khác"
            raw_base_unit = str(payload.get("baseUnit") or payload.get("base_unit") or "").strip().lower()
            raw_unit = str(payload.get("unit") or "").strip()
            base_unit = raw_base_unit if raw_base_unit in ("g", "ml") else infer_base_unit(raw_unit)
            unit = clean_text(raw_unit or f"100{base_unit}", maximum=30)
            aliases = parse_aliases(payload.get("aliases") if "aliases" in payload else payload.get("aliases_json"))
            aliases_json = json.dumps(aliases, ensure_ascii=False) if aliases else None
            nutrients = {
                field: sanitize_nutrient_value(payload.get(field), field, allow_none=True)
                for field in NUTRIENT_FIELDS
            }
            data_source = clean_text(payload.get("dataSource") or payload.get("data_source"), maximum=255) or None
            source_url = clean_text(payload.get("sourceUrl") or payload.get("source_url"), maximum=1000) or None
            is_popular = bool(payload.get("popular", payload.get("is_popular", False)))

            status = str(raw_status).strip().lower() if raw_status else (
                "verified" if nutrients["calories"] is not None else "pending_lookup"
            )
            if status not in valid_statuses:
                status = "verified"
            try:
                cur.execute(
                    "INSERT INTO ingredients("
                    "ingredient_name, aliases_json, category, unit, base_unit, "
                    "calories, protein, fat, carbs, fiber, is_popular, nutrition_status, "
                    "data_source, source_url, verified_by, verified_at"
                    ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        name,
                        aliases_json,
                        category,
                        unit,
                        base_unit,
                        nutrients["calories"],
                        nutrients["protein"],
                        nutrients["fat"],
                        nutrients["carbs"],
                        nutrients["fiber"],
                        int(is_popular),
                        status,
                        data_source or ("CookMate Admin" if status == "verified" else None),
                        source_url,
                        admin_id if status == "verified" else None,
                        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if status == "verified" else None,
                    ),
                )
            except Exception as exc:
                if getattr(exc, "errno", None) == 1062:
                    raise ValueError("Tên nguyên liệu đã tồn tại.") from exc
                raise
            saved_id = int(cur.lastrowid)

        recalc_ids = recalculate_recipes_for_ingredient(saved_id, cur=cur)

    try:
        invalidate_recipe_caches(None)
    except Exception:
        pass

    ingredient = get_ingredient_by_id(saved_id)
    return {
        "ingredient": ingredient,
        "recalculatedRecipesCount": len(recalc_ids),
        "recalculatedRecipeIds": recalc_ids,
    }


def admin_verify_ingredient(
    ingredient_id: int,
    admin_id: int,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    body = payload or {}
    allow_partial = bool(body.get("allowPartial", False))

    with transaction() as (_, cur):
        cur.execute("SELECT * FROM ingredients WHERE ingredient_id = %s FOR UPDATE", (int(ingredient_id),))
        row = cur.fetchone()
        if not row:
            return None

        updated_nutrients: dict[str, float | None] = {}
        for field in NUTRIENT_FIELDS:
            if field in body:
                updated_nutrients[field] = sanitize_nutrient_value(body.get(field), field, allow_none=True)
            else:
                updated_nutrients[field] = (
                    float(row[field]) if row.get(field) is not None else None
                )

        if updated_nutrients["calories"] is None and not allow_partial:
            raise ValueError("Cần có giá trị Calories hợp lệ trước khi xác thực nguyên liệu.")

        raw_base = str(body.get("baseUnit") or body.get("base_unit") or row.get("base_unit") or "g").strip().lower()
        base_unit = raw_base if raw_base in ("g", "ml") else "g"
        unit = clean_text(body.get("unit") or row.get("unit") or f"100{base_unit}", maximum=30)
        aliases = (
            parse_aliases(body.get("aliases"))
            if "aliases" in body
            else parse_aliases(row.get("aliases_json"))
        )
        aliases_json = json.dumps(aliases, ensure_ascii=False) if aliases else None
        data_source = (
            clean_text(body.get("dataSource") or body.get("data_source"), maximum=255)
            if ("dataSource" in body or "data_source" in body)
            else (row.get("data_source") or "CookMate Admin Verified")
        )
        source_url = (
            clean_text(body.get("sourceUrl") or body.get("source_url"), maximum=1000) or None
            if ("sourceUrl" in body or "source_url" in body)
            else row.get("source_url")
        )
        category = clean_text(body.get("category") or row.get("category") or "Khác", maximum=100)

        cur.execute(
            "UPDATE ingredients SET "
            "category = %s, unit = %s, base_unit = %s, aliases_json = %s, "
            "calories = %s, protein = %s, fat = %s, carbs = %s, fiber = %s, "
            "data_source = %s, source_url = %s, "
            "nutrition_status = 'verified', verified_by = %s, verified_at = UTC_TIMESTAMP(), lookup_error = NULL "
            "WHERE ingredient_id = %s",
            (
                category,
                unit,
                base_unit,
                aliases_json,
                updated_nutrients["calories"],
                updated_nutrients["protein"],
                updated_nutrients["fat"],
                updated_nutrients["carbs"],
                updated_nutrients["fiber"],
                data_source,
                source_url,
                int(admin_id),
                int(ingredient_id),
            ),
        )
        recalc_ids = recalculate_recipes_for_ingredient(int(ingredient_id), cur=cur)

    try:
        invalidate_recipe_caches(None)
    except Exception:
        pass

    return {
        "ingredient": get_ingredient_by_id(int(ingredient_id)),
        "recalculatedRecipesCount": len(recalc_ids),
        "recalculatedRecipeIds": recalc_ids,
    }


def admin_reject_ingredient(
    ingredient_id: int,
    admin_id: int,
    reason: str = "",
) -> dict[str, Any] | None:
    clean_reason = clean_text(reason, maximum=500) or "Dữ liệu dinh dưỡng chưa đạt yêu cầu xác thực."
    with transaction() as (_, cur):
        cur.execute("SELECT ingredient_id FROM ingredients WHERE ingredient_id = %s FOR UPDATE", (int(ingredient_id),))
        if not cur.fetchone():
            return None
        cur.execute(
            "UPDATE ingredients SET "
            "nutrition_status = 'rejected', lookup_error = %s, verified_by = %s, verified_at = UTC_TIMESTAMP() "
            "WHERE ingredient_id = %s",
            (clean_reason, int(admin_id), int(ingredient_id)),
        )
        recalc_ids = recalculate_recipes_for_ingredient(int(ingredient_id), cur=cur)

    try:
        invalidate_recipe_caches(None)
    except Exception:
        pass

    return {
        "ingredient": get_ingredient_by_id(int(ingredient_id)),
        "recalculatedRecipesCount": len(recalc_ids),
        "recalculatedRecipeIds": recalc_ids,
    }


def create_clarification_notification(
    recipe_id: int,
    admin_id: int,
    message: str,
    ingredient_id: int | None = None,
) -> dict[str, Any]:
    note = clean_text(message, maximum=500, required=True)
    with transaction() as (_, cur):
        cur.execute(
            "SELECT recipe_id, title, created_by FROM recipes WHERE recipe_id = %s FOR UPDATE",
            (int(recipe_id),),
        )
        recipe = cur.fetchone()
        if not recipe:
            raise LookupError("Không tìm thấy công thức.")
        author_id = recipe.get("created_by")
        if not author_id:
            raise ValueError("Công thức hệ thống không có tác giả để gửi yêu cầu làm rõ.")

        valid_ing_id: int | None = None
        if ingredient_id is not None:
            cur.execute("SELECT ingredient_id FROM ingredients WHERE ingredient_id = %s", (int(ingredient_id),))
            if cur.fetchone():
                valid_ing_id = int(ingredient_id)

        cur.execute(
            "UPDATE recipes SET "
            "clarification_note = %s, clarification_requested_at = UTC_TIMESTAMP(), "
            "clarification_requested_by = %s, updated_at = UTC_TIMESTAMP() "
            "WHERE recipe_id = %s",
            (note, int(admin_id), int(recipe_id)),
        )
        title = f"Yêu cầu làm rõ nguyên liệu cho món \"{recipe['title']}\""[:255]
        cur.execute(
            "INSERT INTO user_notifications("
            "user_id, recipe_id, ingredient_id, type, title, message, is_read, created_by, created_at"
            ") VALUES (%s,%s,%s,'clarification_requested',%s,%s,0,%s,UTC_TIMESTAMP())",
            (int(author_id), int(recipe_id), valid_ing_id, title, note, int(admin_id)),
        )
        notif_id = int(cur.lastrowid)

    return {
        "notificationId": notif_id,
        "userId": int(author_id),
        "recipeId": int(recipe_id),
        "ingredientId": valid_ing_id,
        "type": "clarification_requested",
        "title": title,
        "message": note,
        "isRead": False,
    }


def mark_recipe_clarifications_read(recipe_id: int, cur: Any | None = None) -> int:
    def _run(db_cur: Any) -> int:
        db_cur.execute(
            "UPDATE user_notifications SET is_read = 1 "
            "WHERE recipe_id = %s AND type = 'clarification_requested' AND is_read = 0",
            (int(recipe_id),),
        )
        return int(db_cur.rowcount or 0)

    if cur is not None:
        return _run(cur)
    with transaction() as (_, own_cur):
        return _run(own_cur)


def get_user_notifications(user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    rows = fetch_all(
        "SELECT n.notification_id AS id, n.user_id AS userId, n.recipe_id AS recipeId, "
        "n.ingredient_id AS ingredientId, n.type, n.title, n.message, n.is_read AS isRead, "
        "n.created_by AS createdBy, n.created_at AS createdAt, r.title AS recipeTitle "
        "FROM user_notifications n "
        "LEFT JOIN recipes r ON r.recipe_id = n.recipe_id "
        "WHERE n.user_id = %s "
        "ORDER BY n.is_read ASC, n.created_at DESC, n.notification_id DESC LIMIT %s",
        (int(user_id), max(1, min(200, int(limit or 50)))),
    )
    for row in rows:
        row["id"] = int(row["id"])
        row["isRead"] = bool(row.get("isRead"))
        row["createdAt"] = _format_utc_iso(row.get("createdAt"))
    return rows


def mark_notification_read(notification_id: int, user_id: int) -> bool:
    with transaction() as (_, cur):
        cur.execute(
            "SELECT notification_id FROM user_notifications WHERE notification_id = %s AND user_id = %s",
            (int(notification_id), int(user_id)),
        )
        if not cur.fetchone():
            return False
        cur.execute(
            "UPDATE user_notifications SET is_read = 1 WHERE notification_id = %s AND user_id = %s",
            (int(notification_id), int(user_id)),
        )
        return True
