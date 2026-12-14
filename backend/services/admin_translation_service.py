"""Admin Translation Management service for CookMate (100% MySQL-backed)."""

from __future__ import annotations

import math
import re
from typing import Any

from backend.database.connection import fetch_all, fetch_one, transaction
from backend.services.cache_invalidation import invalidate_recipe_caches
from backend.services.translation_service import (
    LANGUAGE_EN,
    compute_source_hash,
    normalize_english_name,
    translate_single_retry,
    validate_translation_candidate,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_TYPES = {"recipe", "ingredient"}
_VALID_STATUSES = {"Pending", "Approved", "Rejected", "Inactive"}
_VALID_SOURCES = {"bansos", "gemini", "manual", "failed"}
_IMMUTABLE_SOURCE_KEYS = (
    "recipe_id",
    "recipeId",
    "ingredient_id",
    "ingredientId",
    "source_id",
    "sourceId",
)


class ConflictError(Exception):
    """Raised on HTTP 409 state-transition or uniqueness conflicts."""


def _validate_type(trans_type: str) -> str:
    norm = str(trans_type or "").strip().lower()
    if norm not in _VALID_TYPES:
        raise ValueError("Loại bản dịch phải là 'recipe' hoặc 'ingredient'.")
    return norm


def _table_meta(trans_type: str) -> tuple[str, str, str, str]:
    norm = _validate_type(trans_type)
    if norm == "recipe":
        return "recipe_translations", "recipe_id", "recipes", "title"
    return "ingredient_translations", "ingredient_id", "ingredients", "ingredient_name"


def _serialize_dt(val: Any) -> str:
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _format_translation_row(row: dict[str, Any], trans_type: str, fk_col: str) -> dict[str, Any]:
    source_id = int(row["source_id"]) if row.get("source_id") is not None else int(row.get(fk_col) or 0)
    return {
        "id": int(row["id"]),
        "type": trans_type,
        "trans_type": trans_type,
        "source_id": source_id,
        fk_col: source_id,
        "source_name": str(row.get("source_name") or ""),
        "language_code": str(row.get("language_code") or LANGUAGE_EN),
        "translated_name": str(row.get("translated_name") or ""),
        "normalized_name": str(row.get("normalized_name") or ""),
        "is_primary": int(row.get("is_primary") if row.get("is_primary") is not None else 1),
        "translation_source": str(row.get("translation_source") or "manual"),
        "verification_status": str(row.get("verification_status") or "Pending"),
        "rejection_reason": row.get("rejection_reason") or "",
        "error_message": row.get("error_message") or "",
        "source_text_hash": row.get("source_text_hash") or "",
        "reviewed_by": int(row["reviewed_by"]) if row.get("reviewed_by") is not None else None,
        "reviewed_by_name": str(row.get("reviewed_by_name") or ""),
        "reviewed_at": _serialize_dt(row.get("reviewed_at")),
        "created_at": _serialize_dt(row.get("created_at")),
        "updated_at": _serialize_dt(row.get("updated_at")),
    }


def _stats_for_type(trans_type: str) -> dict[str, int]:
    norm = _validate_type(trans_type)
    table_name, fk_col, src_table, _ = _table_meta(norm)
    counts = fetch_one(
        f"SELECT "
        f"COUNT(*) AS total, "
        f"SUM(CASE WHEN verification_status='Pending' THEN 1 ELSE 0 END) AS pending, "
        f"SUM(CASE WHEN verification_status='Approved' THEN 1 ELSE 0 END) AS approved, "
        f"SUM(CASE WHEN verification_status='Rejected' THEN 1 ELSE 0 END) AS rejected, "
        f"SUM(CASE WHEN verification_status='Inactive' THEN 1 ELSE 0 END) AS inactive "
        f"FROM {table_name} WHERE language_code = %s",
        (LANGUAGE_EN,),
    ) or {}
    eligible_clause = "WHERE s.status = 'APPROVED'" if norm == "recipe" else ""
    eligible_where = "WHERE s.status = 'APPROVED' AND " if norm == "recipe" else "WHERE "
    src_row = fetch_one(f"SELECT COUNT(*) AS cnt FROM {src_table} s {eligible_clause}") or {}
    all_src_row = fetch_one(f"SELECT COUNT(*) AS cnt FROM {src_table}") or {}
    miss_row = fetch_one(
        f"SELECT COUNT(*) AS cnt FROM {src_table} s "
        f"{eligible_where}NOT EXISTS ("
        f"  SELECT 1 FROM {table_name} t "
        f"  WHERE t.{fk_col} = s.{fk_col} AND t.language_code = %s "
        f"    AND t.verification_status <> 'Inactive'"
        f")",
        (LANGUAGE_EN,),
    ) or {}
    return {
        "total": int(counts.get("total") or 0),
        "pending": int(counts.get("pending") or 0),
        "approved": int(counts.get("approved") or 0),
        "rejected": int(counts.get("rejected") or 0),
        "inactive": int(counts.get("inactive") or 0),
        "sourceTotal": int(src_row.get("cnt") or 0),
        "sourceAllTotal": int(all_src_row.get("cnt") or 0),
        "missing": int(miss_row.get("cnt") or 0),
    }


def get_translation_stats() -> dict[str, dict[str, int]]:
    return {
        "recipe": _stats_for_type("recipe"),
        "ingredient": _stats_for_type("ingredient"),
    }


def list_translations(
    *,
    trans_type: str = "recipe",
    q: str = "",
    status: str = "all",
    source: str = "all",
    date_field: str = "created_at",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    limit: int = 20,
) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)

    safe_page = max(1, int(page or 1))
    safe_limit = max(1, min(100, int(limit or 20)))

    clauses: list[str] = []
    params: list[Any] = []

    clean_q = " ".join(str(q or "").split())[:150]
    if clean_q:
        like_q = f"%{clean_q.lower()}%"
        if clean_q.isdigit():
            clauses.append(
                f"(t.{fk_col} = %s OR t.id = %s OR LOWER(s.{src_col}) LIKE %s "
                f"OR LOWER(t.translated_name) LIKE %s OR LOWER(t.normalized_name) LIKE %s)"
            )
            num_id = int(clean_q)
            params.extend([num_id, num_id, like_q, like_q, like_q])
        else:
            clauses.append(
                f"(LOWER(s.{src_col}) LIKE %s OR LOWER(t.translated_name) LIKE %s "
                f"OR LOWER(t.normalized_name) LIKE %s)"
            )
            params.extend([like_q, like_q, like_q])

    clean_status = str(status or "all").strip()
    if clean_status and clean_status.lower() != "all":
        if clean_status not in _VALID_STATUSES:
            raise ValueError("Trạng thái lọc không hợp lệ.")
        clauses.append("t.verification_status = %s")
        params.append(clean_status)

    clean_source = str(source or "all").strip().lower()
    if clean_source and clean_source != "all":
        if clean_source not in _VALID_SOURCES:
            raise ValueError("Nguồn dịch lọc không hợp lệ.")
        clauses.append("LOWER(t.translation_source) = %s")
        params.append(clean_source)

    date_col = "reviewed_at" if str(date_field or "").strip() == "reviewed_at" else "created_at"
    clean_from = str(date_from or "").strip()
    clean_to = str(date_to or "").strip()
    if clean_from:
        if not _DATE_RE.fullmatch(clean_from):
            raise ValueError("Định dạng date_from phải là YYYY-MM-DD.")
        clauses.append(f"DATE(t.{date_col}) >= %s")
        params.append(clean_from)
    if clean_to:
        if not _DATE_RE.fullmatch(clean_to):
            raise ValueError("Định dạng date_to phải là YYYY-MM-DD.")
        clauses.append(f"DATE(t.{date_col}) <= %s")
        params.append(clean_to)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    count_row = fetch_one(
        f"SELECT COUNT(*) AS cnt "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"{where_sql}",
        tuple(params),
    ) or {}
    total = int(count_row.get("cnt") or 0)
    total_pages = math.ceil(total / safe_limit) if total else 0
    offset = (safe_page - 1) * safe_limit

    rows = fetch_all(
        f"SELECT t.*, t.{fk_col} AS source_id, s.{src_col} AS source_name, "
        f"u.full_name AS reviewed_by_name "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"LEFT JOIN users u ON u.user_id = t.reviewed_by "
        f"{where_sql} "
        f"ORDER BY FIELD(t.verification_status, 'Pending', 'Rejected', 'Approved', 'Inactive'), "
        f"t.updated_at DESC, t.id DESC "
        f"LIMIT %s OFFSET %s",
        tuple(params) + (safe_limit, offset),
    )
    items = [_format_translation_row(r, norm_type, fk_col) for r in rows]

    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "limit": safe_limit,
        "totalPages": total_pages,
        "stats": get_translation_stats(),
    }


def _fetch_translation_row(trans_type: str, trans_id: int) -> dict[str, Any] | None:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)
    return fetch_one(
        f"SELECT t.*, t.{fk_col} AS source_id, s.{src_col} AS source_name, "
        f"u.full_name AS reviewed_by_name "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"LEFT JOIN users u ON u.user_id = t.reviewed_by "
        f"WHERE t.id = %s",
        (int(trans_id),),
    )


def get_translation_detail(trans_type: str, trans_id: int) -> dict[str, Any] | None:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)
    row = _fetch_translation_row(norm_type, trans_id)
    if not row:
        return None

    item = _format_translation_row(row, norm_type, fk_col)
    source_id = item["source_id"]

    if norm_type == "recipe":
        src = fetch_one(
            "SELECT r.*, c.name AS category_name "
            "FROM recipes r LEFT JOIN categories c ON c.category_id = r.category_id "
            "WHERE r.recipe_id = %s",
            (source_id,),
        ) or {}
        ings = fetch_all(
            "SELECT ri.ingredient_id AS id, ri.ingredient_name AS name, ri.amount, ri.unit "
            "FROM recipe_ingredients ri WHERE ri.recipe_id = %s ORDER BY ri.sort_order, ri.id",
            (source_id,),
        )
        steps = fetch_all(
            "SELECT step_order AS step, title, instruction AS description, duration_mins AS duration "
            "FROM recipe_steps WHERE recipe_id = %s ORDER BY step_order",
            (source_id,),
        )
        source_record = {
            "id": int(src.get("recipe_id") or source_id),
            "recipe_id": int(src.get("recipe_id") or source_id),
            "title": str(src.get("title") or ""),
            "description": str(src.get("description") or ""),
            "categoryName": str(src.get("category_name") or ""),
            "status": str(src.get("status") or ""),
            "prepTime": int(src.get("prep_time") or 0),
            "cookTime": int(src.get("cook_time") or 0),
            "difficulty": str(src.get("difficulty") or ""),
            "servings": int(src.get("servings") or 1),
            "calories": int(src.get("calories") or 0),
            "ingredients": ings,
            "steps": steps,
        }
    else:
        src = fetch_one(
            "SELECT * FROM ingredients WHERE ingredient_id = %s",
            (source_id,),
        ) or {}
        source_record = {
            "id": int(src.get("ingredient_id") or source_id),
            "ingredient_id": int(src.get("ingredient_id") or source_id),
            "name": str(src.get("ingredient_name") or ""),
            "ingredient_name": str(src.get("ingredient_name") or ""),
            "category": str(src.get("category") or ""),
            "unit": str(src.get("unit") or "g"),
            "calories": float(src.get("calories") or 0),
            "protein": float(src.get("protein") or 0),
            "carbs": float(src.get("carbs") or 0),
            "fat": float(src.get("fat") or 0),
            "fiber": float(src.get("fiber") or 0),
        }

    sibling_rows = fetch_all(
        f"SELECT t.*, t.{fk_col} AS source_id, s.{src_col} AS source_name, "
        f"u.full_name AS reviewed_by_name "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"LEFT JOIN users u ON u.user_id = t.reviewed_by "
        f"WHERE t.{fk_col} = %s AND t.id <> %s "
        f"ORDER BY t.is_primary DESC, t.id ASC",
        (source_id, int(trans_id)),
    )
    variants = [_format_translation_row(r, norm_type, fk_col) for r in sibling_rows]

    return {
        "translation": item,
        "item": item,
        "source": source_record,
        "variants": variants,
    }


def create_translation(payload: dict[str, Any], reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(str(payload.get("type") or payload.get("trans_type") or ""))
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)

    raw_src_id = payload.get("source_id") or payload.get("sourceId") or payload.get(fk_col)
    try:
        source_id = int(raw_src_id)
    except (TypeError, ValueError):
        raise ValueError("source_id phải là số nguyên dương.")
    if source_id < 1:
        raise ValueError("source_id phải là số nguyên dương.")

    lang = str(payload.get("language_code") or payload.get("languageCode") or LANGUAGE_EN).strip().lower() or LANGUAGE_EN
    if lang != LANGUAGE_EN:
        raise ValueError("Hiện chỉ hỗ trợ language_code='en'.")

    req_status = str(payload.get("verification_status") or payload.get("status") or "Pending").strip()
    if req_status not in ("Pending", "Approved"):
        raise ValueError("Trạng thái khởi tạo chỉ chấp nhận 'Pending' hoặc 'Approved'.")

    src_row = fetch_one(f"SELECT {fk_col} AS source_id, {src_col} AS source_name FROM {src_table} WHERE {fk_col}=%s", (source_id,))
    if not src_row:
        raise LookupError("Không tìm thấy bản ghi gốc trong cơ sở dữ liệu.")
    source_name = str(src_row.get("source_name") or "").strip()

    raw_en = str(payload.get("translated_name") or payload.get("translatedName") or "").strip()
    ok_val, reason = validate_translation_candidate(source_id, source_name, raw_en, norm_type, returned_id=source_id)
    if not ok_val:
        raise ValueError(f"Tên tiếng Anh không hợp lệ: {reason}")

    norm_en = normalize_english_name(raw_en)
    src_hash = compute_source_hash(source_name)

    with transaction() as (_, cur):
        cur.execute(
            f"SELECT id FROM {table_name} WHERE {fk_col}=%s AND language_code=%s AND normalized_name=%s LIMIT 1",
            (source_id, lang, norm_en),
        )
        if cur.fetchone():
            raise ConflictError("Bản dịch tiếng Anh này đã tồn tại cho ID gốc.")

        cur.execute(
            f"SELECT id FROM {table_name} WHERE {fk_col}=%s AND language_code=%s AND is_primary=1 LIMIT 1",
            (source_id, lang),
        )
        is_primary = 0 if cur.fetchone() else 1

        rev_by = int(reviewer_id) if req_status == "Approved" else None
        rev_sql = "UTC_TIMESTAMP()" if req_status == "Approved" else "NULL"

        cur.execute(
            f"INSERT INTO {table_name} "
            f"({fk_col}, language_code, translated_name, normalized_name, is_primary, "
            f"translation_source, verification_status, source_text_hash, reviewed_by, reviewed_at) "
            f"VALUES (%s, %s, %s, %s, %s, 'manual', %s, %s, %s, {rev_sql})",
            (source_id, lang, raw_en[:255], norm_en, is_primary, req_status, src_hash, rev_by),
        )
        new_id = int(cur.lastrowid)

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    created = _fetch_translation_row(norm_type, new_id)
    return _format_translation_row(created, norm_type, fk_col) if created else {"id": new_id}


def update_translation(trans_type: str, trans_id: int, payload: dict[str, Any], reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)

    existing = fetch_one(
        f"SELECT t.*, t.{fk_col} AS source_id, s.{src_col} AS source_name "
        f"FROM {table_name} t "
        f"JOIN {src_table} s ON s.{fk_col} = t.{fk_col} "
        f"WHERE t.id = %s",
        (int(trans_id),),
    )
    if not existing:
        raise LookupError("Không tìm thấy bản dịch.")

    source_id = int(existing["source_id"])
    source_name = str(existing.get("source_name") or "").strip()

    # Strict immutability guard on recipe_id / ingredient_id / source_id
    for key in _IMMUTABLE_SOURCE_KEYS:
        if key in payload and payload[key] is not None and str(payload[key]).strip() != "":
            try:
                supplied_id = int(payload[key])
            except (TypeError, ValueError):
                raise ValueError("Không được phép thay đổi ID gốc của bản dịch.")
            if supplied_id != source_id:
                raise ValueError("Không được phép thay đổi ID gốc của bản dịch.")

    raw_en = str(payload.get("translated_name") or payload.get("translatedName") or "").strip()
    ok_val, reason = validate_translation_candidate(source_id, source_name, raw_en, norm_type, returned_id=source_id)
    if not ok_val:
        raise ValueError(f"Tên tiếng Anh không hợp lệ: {reason}")

    norm_en = normalize_english_name(raw_en)
    src_hash = compute_source_hash(source_name)
    lang = str(existing.get("language_code") or LANGUAGE_EN)
    current_status = str(existing.get("verification_status") or "Pending")

    with transaction() as (_, cur):
        cur.execute(
            f"SELECT id FROM {table_name} "
            f"WHERE {fk_col}=%s AND language_code=%s AND normalized_name=%s AND id<>%s LIMIT 1",
            (source_id, lang, norm_en, int(trans_id)),
        )
        if cur.fetchone():
            raise ConflictError("Bản dịch tiếng Anh này đã tồn tại cho ID gốc.")

        if current_status == "Approved":
            cur.execute(
                f"UPDATE {table_name} "
                f"SET translated_name=%s, normalized_name=%s, translation_source='manual', "
                f"source_text_hash=%s, error_message=NULL, reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), "
                f"updated_at=UTC_TIMESTAMP() "
                f"WHERE id=%s",
                (raw_en[:255], norm_en, src_hash, int(reviewer_id), int(trans_id)),
            )
        else:
            cur.execute(
                f"UPDATE {table_name} "
                f"SET translated_name=%s, normalized_name=%s, translation_source='manual', "
                f"source_text_hash=%s, error_message=NULL, updated_at=UTC_TIMESTAMP() "
                f"WHERE id=%s",
                (raw_en[:255], norm_en, src_hash, int(trans_id)),
            )

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    updated = _fetch_translation_row(norm_type, int(trans_id))
    return _format_translation_row(updated, norm_type, fk_col)


def approve_translation(trans_type: str, trans_id: int, reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, src_table, src_col = _table_meta(norm_type)

    existing = fetch_one(
        f"SELECT t.*, t.{fk_col} AS source_id, s.{src_col} AS source_name "
        f"FROM {table_name} t JOIN {src_table} s ON s.{fk_col} = t.{fk_col} WHERE t.id=%s",
        (int(trans_id),),
    )
    if not existing:
        raise LookupError("Không tìm thấy bản dịch.")

    if existing.get("verification_status") == "Inactive":
        raise ConflictError("Bản dịch đang vô hiệu hóa. Hãy khôi phục trước khi duyệt.")

    source_id = int(existing["source_id"])
    source_name = str(existing.get("source_name") or "").strip()
    trans_name = str(existing.get("translated_name") or "").strip()
    if not trans_name:
        raise ValueError("Bản dịch chưa có tên tiếng Anh. Vui lòng chỉnh sửa trước khi duyệt.")

    ok_val, reason = validate_translation_candidate(source_id, source_name, trans_name, norm_type, returned_id=source_id)
    if not ok_val:
        raise ValueError(f"Tên tiếng Anh không đạt chuẩn để duyệt: {reason}")

    norm_en = normalize_english_name(trans_name)
    src_hash = compute_source_hash(source_name)

    with transaction() as (_, cur):
        cur.execute(
            f"UPDATE {table_name} "
            f"SET verification_status='Approved', normalized_name=%s, source_text_hash=%s, "
            f"reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), rejection_reason=NULL, error_message=NULL, "
            f"updated_at=UTC_TIMESTAMP() "
            f"WHERE id=%s",
            (norm_en, src_hash, int(reviewer_id), int(trans_id)),
        )

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    updated = _fetch_translation_row(norm_type, int(trans_id))
    return _format_translation_row(updated, norm_type, fk_col)


def reject_translation(trans_type: str, trans_id: int, reason: str, reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, _, _ = _table_meta(norm_type)

    existing = fetch_one(f"SELECT id, {fk_col} AS source_id, verification_status FROM {table_name} WHERE id=%s", (int(trans_id),))
    if not existing:
        raise LookupError("Không tìm thấy bản dịch.")

    if existing.get("verification_status") == "Inactive":
        raise ConflictError("Không thể từ chối bản dịch đang ở trạng thái vô hiệu hóa.")

    clean_reason = " ".join(str(reason or "").split())[:500] or None
    source_id = int(existing["source_id"])

    with transaction() as (_, cur):
        cur.execute(
            f"UPDATE {table_name} "
            f"SET verification_status='Rejected', rejection_reason=%s, "
            f"reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
            f"WHERE id=%s",
            (clean_reason, int(reviewer_id), int(trans_id)),
        )

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    updated = _fetch_translation_row(norm_type, int(trans_id))
    return _format_translation_row(updated, norm_type, fk_col)


def deactivate_translation(trans_type: str, trans_id: int, reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, _, _ = _table_meta(norm_type)

    existing = fetch_one(f"SELECT id, {fk_col} AS source_id, verification_status FROM {table_name} WHERE id=%s", (int(trans_id),))
    if not existing:
        raise LookupError("Không tìm thấy bản dịch.")

    if existing.get("verification_status") == "Inactive":
        raise ConflictError("Bản dịch đã ở trạng thái vô hiệu hóa.")

    source_id = int(existing["source_id"])
    with transaction() as (_, cur):
        cur.execute(
            f"UPDATE {table_name} "
            f"SET verification_status='Inactive', reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), "
            f"updated_at=UTC_TIMESTAMP() "
            f"WHERE id=%s",
            (int(reviewer_id), int(trans_id)),
        )

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    updated = _fetch_translation_row(norm_type, int(trans_id))
    return _format_translation_row(updated, norm_type, fk_col)


def restore_translation(trans_type: str, trans_id: int, reviewer_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, _, _ = _table_meta(norm_type)

    existing = fetch_one(f"SELECT id, {fk_col} AS source_id, verification_status FROM {table_name} WHERE id=%s", (int(trans_id),))
    if not existing:
        raise LookupError("Không tìm thấy bản dịch.")

    if existing.get("verification_status") not in ("Rejected", "Inactive"):
        raise ConflictError("Chỉ có thể khôi phục bản dịch đang ở trạng thái Từ chối hoặc Vô hiệu hóa.")

    source_id = int(existing["source_id"])
    with transaction() as (_, cur):
        cur.execute(
            f"UPDATE {table_name} "
            f"SET verification_status='Pending', rejection_reason=NULL, "
            f"reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
            f"WHERE id=%s",
            (int(reviewer_id), int(trans_id)),
        )

    invalidate_recipe_caches(source_id if norm_type == "recipe" else None)
    updated = _fetch_translation_row(norm_type, int(trans_id))
    return _format_translation_row(updated, norm_type, fk_col)


def retry_translation(trans_type: str, trans_id: int) -> dict[str, Any]:
    norm_type = _validate_type(trans_type)
    table_name, fk_col, _, _ = _table_meta(norm_type)
    res = translate_single_retry(norm_type, int(trans_id), timeout=8.0)
    if res.get("not_found"):
        raise LookupError(res.get("error") or "Không tìm thấy bản dịch.")
    updated = _fetch_translation_row(norm_type, int(trans_id))
    item = _format_translation_row(updated, norm_type, fk_col) if updated else None
    return {
        "ok": bool(res.get("ok")),
        "item": item,
        "error": res.get("error") or "",
    }
