"""Parameterized MySQL repository for 2-layer comment moderation & immutable audit logs."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from backend.config import Config
from backend.database.connection import fetch_all, fetch_one, transaction
from backend.services.cache_invalidation import register_cache_invalidation_hook
from backend.services.comment_moderation_service import (
    EDITABLE_USER_STATUSES,
    VALID_STATUSES,
    CommentStateTransitionError,
    build_admin_comment_view,
    build_my_comment_view,
    build_public_comment_view,
    resolve_admin_transition,
    validate_bulk_admin_action,
)
from backend.services.comment_policy import SEVERITY_RANK, VALID_CATEGORIES
from backend.services.domain_guard import sanitize_output_for_leaks

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_AI_DECISIONS = frozenset(
    {"ALLOW_TO_REVIEW", "FLAG_FOR_REVIEW", "BLOCK", "MODERATION_UNAVAILABLE"}
)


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


def _format_comment_dates(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["created_at"] = _format_utc_iso(out.get("created_at"))
    out["updated_at"] = _format_utc_iso(out.get("updated_at"))
    out["edited_at"] = _format_utc_iso(out.get("edited_at")) or None
    out["approved_at"] = _format_utc_iso(out.get("approved_at")) or None
    out["reviewed_at"] = _format_utc_iso(out.get("reviewed_at")) or None
    return out


def _safe_json_dumps(value: Any, *, max_len: int | None = None) -> str:
    dumped = json.dumps(value, ensure_ascii=False)
    cleaned = sanitize_output_for_leaks(dumped)
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _safe_metadata_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


_COMMENTS_STATUS_COL_DBS: set[str] = set()
_COMMENT_MOD_SCHEMA_READY_DBS: set[str] = set()


def clear_comment_schema_cache(recipe_id: int | None = None) -> None:
    del recipe_id
    _COMMENTS_STATUS_COL_DBS.clear()
    _COMMENT_MOD_SCHEMA_READY_DBS.clear()


register_cache_invalidation_hook("comment_repository", clear_comment_schema_cache)


def _active_db_name() -> str:
    return str(getattr(Config, "MYSQL_DATABASE", "") or "cookmate")


def comments_has_status_column(*, force_refresh: bool = False) -> bool:
    """Pure read-only check whether `comments.status` exists on the active database.

    Caches ONLY True results per database name and clears on cache invalidation.
    Never executes DDL or nutrition backfills.
    """
    db_name = _active_db_name()
    if not force_refresh and db_name in _COMMENTS_STATUS_COL_DBS:
        return True
    try:
        row = fetch_one(
            "SELECT 1 AS ok FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'comments' AND COLUMN_NAME = 'status' LIMIT 1"
        )
        if row:
            _COMMENTS_STATUS_COL_DBS.add(db_name)
            return True
    except Exception:
        pass
    return False


def ensure_comment_moderation_schema_if_needed() -> None:
    """Run ONLY `ensure_comment_moderation_schema()` when comment moderation columns/table are missing."""
    db_name = _active_db_name()
    if db_name in _COMMENT_MOD_SCHEMA_READY_DBS:
        return
    try:
        has_col = comments_has_status_column()
        has_logs = bool(
            fetch_one(
                "SELECT 1 AS ok FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'comment_moderation_logs' LIMIT 1"
            )
        )
        if has_col and has_logs:
            _COMMENT_MOD_SCHEMA_READY_DBS.add(db_name)
            return
        from backend.database.schema_upgrade import ensure_comment_moderation_schema

        ensure_comment_moderation_schema()
        _COMMENTS_STATUS_COL_DBS.add(db_name)
        _COMMENT_MOD_SCHEMA_READY_DBS.add(db_name)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Immutable Audit Trail (append-only + read-only queries; ZERO UPDATE/DELETE)
# ---------------------------------------------------------------------------


def append_moderation_log(
    *,
    comment_id: int | None,
    comment_ref_id: int,
    recipe_id: int | None,
    actor_user_id: int | None,
    actor_role: str,
    action_type: str,
    before_status: str | None,
    after_status: str,
    reason: str = "",
    metadata: dict[str, Any] | None = None,
    cur: Any | None = None,
) -> int:
    """Append an immutable row to `comment_moderation_logs`. Never updates or deletes logs."""
    clean_role = str(actor_role or "system").strip().lower()[:32] or "system"
    clean_action = str(action_type or "UNKNOWN").strip().upper()[:48] or "UNKNOWN"
    clean_before = str(before_status).strip().upper()[:32] if before_status else None
    clean_after = str(after_status or "PENDING_REVIEW").strip().upper()[:32]
    clean_reason = sanitize_output_for_leaks(str(reason or "").strip())[:500]
    meta_json = _safe_json_dumps(metadata) if metadata is not None else None

    sql = (
        "INSERT INTO comment_moderation_logs ("
        "comment_id, comment_ref_id, recipe_id, actor_user_id, actor_role, "
        "action_type, before_status, after_status, reason, metadata_json, created_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP())"
    )
    params = (
        int(comment_id) if comment_id is not None else None,
        int(comment_ref_id),
        int(recipe_id) if recipe_id is not None else None,
        int(actor_user_id) if actor_user_id is not None else None,
        clean_role,
        clean_action,
        clean_before,
        clean_after,
        clean_reason,
        meta_json,
    )
    if cur is not None:
        cur.execute(sql, params)
        return int(cur.lastrowid)
    with transaction() as (_, own_cur):
        own_cur.execute(sql, params)
        return int(own_cur.lastrowid)


def get_comment_moderation_history(comment_id: int) -> list[dict[str, Any]]:
    """Read-only audit history for a comment (survives comment deletion via `comment_ref_id`)."""
    ensure_comment_moderation_schema_if_needed()
    cid = int(comment_id)
    rows = fetch_all(
        "SELECT l.log_id, l.comment_id, l.comment_ref_id, l.recipe_id, "
        "l.actor_user_id, l.actor_role, l.action_type, l.before_status, l.after_status, "
        "l.reason, l.metadata_json, l.created_at, "
        "u.full_name AS actor_name "
        "FROM comment_moderation_logs l "
        "LEFT JOIN users u ON u.user_id = l.actor_user_id "
        "WHERE l.comment_id = %s OR l.comment_ref_id = %s "
        "ORDER BY l.created_at DESC, l.log_id DESC",
        (cid, cid),
    )
    history: list[dict[str, Any]] = []
    for row in rows:
        history.append(
            {
                "logId": int(row["log_id"]),
                "commentId": int(row["comment_id"]) if row.get("comment_id") is not None else None,
                "commentRefId": int(row["comment_ref_id"]),
                "recipeId": int(row["recipe_id"]) if row.get("recipe_id") is not None else None,
                "actorUserId": int(row["actor_user_id"]) if row.get("actor_user_id") is not None else None,
                "actorRole": str(row.get("actor_role") or "system"),
                "actorName": str(row.get("actor_name") or ("Hệ thống" if row.get("actor_role") == "system" else "")),
                "actionType": str(row.get("action_type") or ""),
                "beforeStatus": row.get("before_status"),
                "afterStatus": str(row.get("after_status") or ""),
                "reason": sanitize_output_for_leaks(str(row.get("reason") or "")),
                "metadata": _safe_metadata_loads(row.get("metadata_json")),
                "createdAt": _format_utc_iso(row.get("created_at")),
            }
        )
    return history


def log_recipe_comments_deleted(
    cur: Any,
    recipe_id: int,
    actor_user_id: int | None,
    *,
    is_admin: bool = False,
) -> int:
    """Append immutable RECIPE_DELETED audit entries before removing comments during recipe deletion."""
    rid = int(recipe_id)
    cur.execute(
        "SELECT comment_id, user_id, status FROM comments WHERE recipe_id = %s",
        (rid,),
    )
    rows = list(cur.fetchall() or [])
    role = "admin" if is_admin else "member"
    for row in rows:
        cid = int(row["comment_id"])
        append_moderation_log(
            comment_id=cid,
            comment_ref_id=cid,
            recipe_id=rid,
            actor_user_id=actor_user_id,
            actor_role=role,
            action_type="RECIPE_DELETED",
            before_status=str(row.get("status") or "PENDING_REVIEW"),
            after_status="DELETED",
            reason="Công thức chứa bình luận đã bị xóa.",
            metadata={"comment_owner_id": row.get("user_id")},
            cur=cur,
        )
    return len(rows)


# ---------------------------------------------------------------------------
# Rate-limit & Duplicate Helpers
# ---------------------------------------------------------------------------


def count_recent_user_comments(user_id: int, *, window_seconds: int = 60) -> tuple[int, float | None]:
    """Return (recent_count, seconds_since_last_activity) for a user's recent submissions/edits."""
    ensure_comment_moderation_schema_if_needed()
    uid = int(user_id)
    win = max(1, int(window_seconds))
    row = fetch_one(
        "SELECT COUNT(*) AS cnt, "
        "TIMESTAMPDIFF(SECOND, MAX(GREATEST(created_at, COALESCE(edited_at, created_at))), UTC_TIMESTAMP()) AS secs_ago "
        "FROM comments "
        "WHERE user_id = %s "
        "AND GREATEST(created_at, COALESCE(edited_at, created_at)) >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)",
        (uid, win),
    ) or {}
    cnt = int(row.get("cnt") or 0)
    secs_raw = row.get("secs_ago")
    secs = float(secs_raw) if secs_raw is not None else None
    if secs is not None and secs < 0:
        secs = 0.0
    return cnt, secs


def find_recent_duplicate_comment(
    user_id: int,
    recipe_id: int,
    content_hash: str,
    *,
    window_seconds: int = 300,
    exclude_comment_id: int | None = None,
) -> int:
    """Count identical/normalized-equivalent comments by the same user on the same recipe within window."""
    ensure_comment_moderation_schema_if_needed()
    if not content_hash:
        return 0
    win = max(1, int(window_seconds))
    sql = (
        "SELECT COUNT(*) AS cnt FROM comments "
        "WHERE user_id = %s AND recipe_id = %s AND content_hash = %s "
        "AND created_at >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)"
    )
    params: list[Any] = [int(user_id), int(recipe_id), str(content_hash), win]
    if exclude_comment_id is not None:
        sql += " AND comment_id <> %s"
        params.append(int(exclude_comment_id))
    row = fetch_one(sql, tuple(params)) or {}
    return int(row.get("cnt") or 0)


def count_cross_recipe_duplicates(
    user_id: int,
    recipe_id: int,
    content_hash: str,
    *,
    window_seconds: int = 3600,
    exclude_comment_id: int | None = None,
) -> int:
    """Count distinct other recipes where the same user recently posted the same normalized content (MOD-09)."""
    ensure_comment_moderation_schema_if_needed()
    if not content_hash:
        return 0
    win = max(1, int(window_seconds))
    sql = (
        "SELECT COUNT(DISTINCT recipe_id) AS cnt FROM comments "
        "WHERE user_id = %s AND recipe_id <> %s AND content_hash = %s "
        "AND created_at >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)"
    )
    params: list[Any] = [int(user_id), int(recipe_id), str(content_hash), win]
    if exclude_comment_id is not None:
        sql += " AND comment_id <> %s"
        params.append(int(exclude_comment_id))
    row = fetch_one(sql, tuple(params)) or {}
    return int(row.get("cnt") or 0)


def count_previously_rejected_duplicates(
    user_id: int,
    content_hash: str,
    *,
    exclude_comment_id: int | None = None,
) -> int:
    """Count previously REJECTED or BLOCKED comments by the same user with the same content hash (MOD-14)."""
    ensure_comment_moderation_schema_if_needed()
    if not content_hash:
        return 0
    sql = (
        "SELECT COUNT(*) AS cnt FROM comments "
        "WHERE user_id = %s AND content_hash = %s AND status IN ('REJECTED', 'BLOCKED')"
    )
    params: list[Any] = [int(user_id), str(content_hash)]
    if exclude_comment_id is not None:
        sql += " AND comment_id <> %s"
        params.append(int(exclude_comment_id))
    row = fetch_one(sql, tuple(params)) or {}
    return int(row.get("cnt") or 0)


# ---------------------------------------------------------------------------
# Public & User Comment Queries / Mutations
# ---------------------------------------------------------------------------


def list_public_recipe_comments(recipe_id: int | None = None) -> list[dict[str, Any]]:
    """Return strictly APPROVED public comments (ordered newest first). Pure read-only: never runs DDL."""
    has_status = comments_has_status_column()
    if has_status:
        if recipe_id is not None:
            rows = fetch_all(
                "SELECT comment_id, recipe_id, user_id, user_name, user_avatar, "
                "rating, comment, is_edited, edited_at, created_at "
                "FROM comments WHERE recipe_id = %s AND status = 'APPROVED' "
                "ORDER BY created_at DESC, comment_id DESC",
                (int(recipe_id),),
            )
        else:
            rows = fetch_all(
                "SELECT comment_id, recipe_id, user_id, user_name, user_avatar, "
                "rating, comment, is_edited, edited_at, created_at "
                "FROM comments WHERE status = 'APPROVED' "
                "ORDER BY created_at DESC, comment_id DESC"
            )
    else:
        if recipe_id is not None:
            rows = fetch_all(
                "SELECT comment_id, recipe_id, user_id, user_name, user_avatar, "
                "rating, comment, created_at "
                "FROM comments WHERE recipe_id = %s "
                "ORDER BY created_at DESC, comment_id DESC",
                (int(recipe_id),),
            )
        else:
            rows = fetch_all(
                "SELECT comment_id, recipe_id, user_id, user_name, user_avatar, "
                "rating, comment, created_at "
                "FROM comments "
                "ORDER BY created_at DESC, comment_id DESC"
            )
    return [build_public_comment_view(_format_comment_dates(r)) for r in rows]


def list_user_comments(user_id: int, *, recipe_id: int | None = None) -> list[dict[str, Any]]:
    """Return authenticated user's own comments (pure read-only; supports legacy pre-migration tables)."""
    has_status = comments_has_status_column()
    cols = (
        "c.*, r.title AS recipe_title"
        if has_status
        else "c.comment_id, c.recipe_id, c.user_id, c.user_name, c.user_avatar, "
        "c.rating, c.comment, c.created_at, 'APPROVED' AS status, r.title AS recipe_title"
    )
    sql = (
        f"SELECT {cols} "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "WHERE c.user_id = %s"
    )
    params: list[Any] = [int(user_id)]
    if recipe_id is not None:
        sql += " AND c.recipe_id = %s"
        params.append(int(recipe_id))
    sql += " ORDER BY c.created_at DESC, c.comment_id DESC"
    rows = fetch_all(sql, tuple(params))
    return [build_my_comment_view(_format_comment_dates(r)) for r in rows]


def get_comment_by_id(comment_id: int) -> dict[str, Any] | None:
    """Fetch raw comment record joined with recipe and user metadata."""
    ensure_comment_moderation_schema_if_needed()
    return fetch_one(
        "SELECT c.*, r.title AS recipe_title, r.status AS recipe_status, "
        "u.email AS user_email, u.status AS user_account_status, "
        "rv.full_name AS reviewer_name "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "LEFT JOIN users u ON u.user_id = c.user_id "
        "LEFT JOIN users rv ON rv.user_id = c.reviewed_by "
        "WHERE c.comment_id = %s",
        (int(comment_id),),
    )


def _moderation_storage_fields(moderation: dict[str, Any]) -> dict[str, Any]:
    mod_status = str(moderation.get("status") or "PENDING_REVIEW").upper()
    if mod_status not in ("PENDING_REVIEW", "FLAGGED_REVIEW", "BLOCKED"):
        mod_status = "PENDING_REVIEW"

    categories = list(moderation.get("categories") or [])
    reason_codes = list(moderation.get("reason_codes") or [])
    mod_result_payload = {
        "decision": moderation.get("decision"),
        "status": mod_status,
        "ai_decision": moderation.get("ai_decision"),
        "moderation_source": moderation.get("moderation_source"),
        "categories": categories,
        "severity": moderation.get("severity"),
        "confidence": moderation.get("confidence"),
        "reason_codes": reason_codes,
        "reason_summary": moderation.get("reason_summary"),
        "policy_version": moderation.get("policy_version"),
        "safe_exemptions": moderation.get("safe_exemptions") or [],
        "normalization_stats": moderation.get("normalization_stats") or {},
        "rule_result": moderation.get("rule_result") or {},
        "ai_result": moderation.get("ai_result") or {},
    }
    raw_conf = moderation.get("confidence")
    conf_val = round(max(0.0, min(1.0, float(raw_conf))), 3) if raw_conf is not None else None
    return {
        "status": mod_status,
        "original_comment": str(moderation.get("original_comment") or ""),
        "normalized_comment": str(moderation.get("normalized_comment") or "")[:5000] or None,
        "content_hash": str(moderation.get("content_hash") or "")[:64] or None,
        "ai_decision": str(moderation.get("ai_decision") or "MODERATION_UNAVAILABLE")[:32],
        "moderation_source": str(moderation.get("moderation_source") or "hybrid")[:32],
        "categories_json": _safe_json_dumps(categories),
        "severity": str(moderation.get("severity") or "none")[:16],
        "confidence": conf_val,
        "reason_codes_json": _safe_json_dumps(reason_codes),
        "reason_summary": sanitize_output_for_leaks(str(moderation.get("reason_summary") or ""))[:500],
        "moderation_result_json": _safe_json_dumps(mod_result_payload),
        "policy_version": str(moderation.get("policy_version") or "MOD-v1.0")[:32],
    }


def create_moderated_comment(
    recipe_id: int,
    user: dict[str, Any],
    moderation: dict[str, Any],
) -> dict[str, Any]:
    """Insert a newly moderated comment (never APPROVED) and append SUBMIT_MODERATION audit log."""
    ensure_comment_moderation_schema_if_needed()
    rid = int(recipe_id)
    uid = int(user["id"])
    fields = _moderation_storage_fields(moderation)

    with transaction() as (_, cur):
        cur.execute(
            "SELECT recipe_id, title, status FROM recipes WHERE recipe_id = %s FOR UPDATE",
            (rid,),
        )
        recipe_row = cur.fetchone()
        if not recipe_row or str(recipe_row.get("status") or "").upper() != "APPROVED":
            raise LookupError("Không tìm thấy công thức công khai.")

        cur.execute(
            "INSERT INTO comments ("
            "recipe_id, user_id, user_name, user_avatar, rating, comment, status, "
            "normalized_comment, content_hash, ai_decision, moderation_source, "
            "moderation_categories_json, moderation_severity, moderation_confidence, "
            "moderation_reason_codes_json, moderation_reason_summary, moderation_result_json, "
            "policy_version, requires_human_review, is_edited, edited_at, approved_at, "
            "reviewed_by, reviewed_at, moderation_note, created_at, updated_at"
            ") VALUES ("
            "%s, %s, %s, %s, 0, %s, %s, "
            "%s, %s, %s, %s, "
            "%s, %s, %s, "
            "%s, %s, %s, "
            "%s, 1, 0, NULL, NULL, "
            "NULL, NULL, NULL, UTC_TIMESTAMP(), UTC_TIMESTAMP()"
            ")",
            (
                rid,
                uid,
                str(user.get("name") or ""),
                str(user.get("avatar") or ""),
                fields["original_comment"],
                fields["status"],
                fields["normalized_comment"],
                fields["content_hash"],
                fields["ai_decision"],
                fields["moderation_source"],
                fields["categories_json"],
                fields["severity"],
                fields["confidence"],
                fields["reason_codes_json"],
                fields["reason_summary"],
                fields["moderation_result_json"],
                fields["policy_version"],
            ),
        )
        comment_id = int(cur.lastrowid)

        append_moderation_log(
            comment_id=comment_id,
            comment_ref_id=comment_id,
            recipe_id=rid,
            actor_user_id=uid,
            actor_role=str(user.get("role") or "member"),
            action_type="SUBMIT_MODERATION",
            before_status=None,
            after_status=fields["status"],
            reason=fields["reason_summary"],
            metadata={
                "decision": moderation.get("decision"),
                "ai_decision": fields["ai_decision"],
                "moderation_source": fields["moderation_source"],
                "categories": moderation.get("categories") or [],
                "severity": fields["severity"],
                "confidence": fields["confidence"],
                "policy_version": fields["policy_version"],
            },
            cur=cur,
        )

    created = get_comment_by_id(comment_id)
    return build_my_comment_view(_format_comment_dates(created)) if created else {"id": comment_id}


def update_edited_comment(
    comment_id: int,
    user_id: int,
    moderation: dict[str, Any],
) -> dict[str, Any]:
    """Update an editable user comment after Layer-1 re-moderation and log EDIT_RESUBMIT."""
    ensure_comment_moderation_schema_if_needed()
    cid = int(comment_id)
    uid = int(user_id)
    fields = _moderation_storage_fields(moderation)

    with transaction() as (_, cur):
        cur.execute(
            "SELECT c.*, r.status AS recipe_status, r.title AS recipe_title "
            "FROM comments c "
            "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
            "WHERE c.comment_id = %s FOR UPDATE",
            (cid,),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("Không tìm thấy bình luận.")
        if str(row.get("recipe_status") or "").upper() != "APPROVED":
            raise LookupError("Không tìm thấy công thức công khai.")
        if int(row["user_id"]) != uid:
            raise PermissionError("Bạn chỉ được chỉnh sửa bình luận của chính mình.")
        before_status = str(row.get("status") or "PENDING_REVIEW").upper()
        if before_status not in EDITABLE_USER_STATUSES:
            raise CommentStateTransitionError(
                f"Không thể chỉnh sửa bình luận ở trạng thái '{before_status}'."
            )

        cur.execute(
            "UPDATE comments SET "
            "comment = %s, "
            "status = %s, "
            "normalized_comment = %s, "
            "content_hash = %s, "
            "ai_decision = %s, "
            "moderation_source = %s, "
            "moderation_categories_json = %s, "
            "moderation_severity = %s, "
            "moderation_confidence = %s, "
            "moderation_reason_codes_json = %s, "
            "moderation_reason_summary = %s, "
            "moderation_result_json = %s, "
            "policy_version = %s, "
            "requires_human_review = 1, "
            "is_edited = 1, "
            "edited_at = UTC_TIMESTAMP(), "
            "approved_at = NULL, "
            "reviewed_by = NULL, "
            "reviewed_at = NULL, "
            "moderation_note = NULL, "
            "updated_at = UTC_TIMESTAMP() "
            "WHERE comment_id = %s",
            (
                fields["original_comment"],
                fields["status"],
                fields["normalized_comment"],
                fields["content_hash"],
                fields["ai_decision"],
                fields["moderation_source"],
                fields["categories_json"],
                fields["severity"],
                fields["confidence"],
                fields["reason_codes_json"],
                fields["reason_summary"],
                fields["moderation_result_json"],
                fields["policy_version"],
                cid,
            ),
        )

        append_moderation_log(
            comment_id=cid,
            comment_ref_id=cid,
            recipe_id=int(row["recipe_id"]),
            actor_user_id=uid,
            actor_role="member",
            action_type="EDIT_RESUBMIT",
            before_status=before_status,
            after_status=fields["status"],
            reason=fields["reason_summary"],
            metadata={
                "decision": moderation.get("decision"),
                "ai_decision": fields["ai_decision"],
                "moderation_source": fields["moderation_source"],
                "categories": moderation.get("categories") or [],
                "severity": fields["severity"],
                "confidence": fields["confidence"],
                "policy_version": fields["policy_version"],
            },
            cur=cur,
        )

    updated = get_comment_by_id(cid)
    return build_my_comment_view(_format_comment_dates(updated)) if updated else {"id": cid}


def delete_comment_with_audit(
    comment_id: int,
    actor_user_id: int | None = None,
    *,
    is_admin: bool = False,
) -> bool:
    """Log DELETE immutably before deleting the comment row (FK sets comment_id=NULL while keeping comment_ref_id)."""
    ensure_comment_moderation_schema_if_needed()
    cid = int(comment_id)
    with transaction() as (_, cur):
        cur.execute(
            "SELECT comment_id, recipe_id, user_id, status FROM comments WHERE comment_id = %s FOR UPDATE",
            (cid,),
        )
        row = cur.fetchone()
        if not row:
            return False
        if not is_admin and (actor_user_id is None or int(row["user_id"]) != int(actor_user_id)):
            raise PermissionError("Bạn chỉ được xóa bình luận của chính mình.")

        append_moderation_log(
            comment_id=cid,
            comment_ref_id=cid,
            recipe_id=int(row["recipe_id"]),
            actor_user_id=int(actor_user_id) if actor_user_id is not None else None,
            actor_role="admin" if is_admin else "member",
            action_type="DELETE",
            before_status=str(row.get("status") or "PENDING_REVIEW"),
            after_status="DELETED",
            reason="Quản trị viên xóa bình luận." if is_admin else "Người dùng tự xóa bình luận.",
            metadata={"comment_owner_id": int(row["user_id"])},
            cur=cur,
        )
        cur.execute("DELETE FROM comments WHERE comment_id = %s", (cid,))
        return True


# ---------------------------------------------------------------------------
# Admin Comment Moderation Center Queries & Actions
# ---------------------------------------------------------------------------


def get_admin_comment_stats() -> dict[str, int]:
    ensure_comment_moderation_schema_if_needed()
    row = fetch_one(
        "SELECT "
        "COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'PENDING_REVIEW' THEN 1 ELSE 0 END) AS pending_review, "
        "SUM(CASE WHEN status = 'FLAGGED_REVIEW' THEN 1 ELSE 0 END) AS flagged_review, "
        "SUM(CASE WHEN status = 'BLOCKED' THEN 1 ELSE 0 END) AS blocked, "
        "SUM(CASE WHEN status = 'EDIT_REQUESTED' THEN 1 ELSE 0 END) AS edit_requested, "
        "SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved, "
        "SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected, "
        "SUM(CASE WHEN status = 'HIDDEN' THEN 1 ELSE 0 END) AS hidden, "
        "SUM(CASE WHEN ai_decision = 'MODERATION_UNAVAILABLE' THEN 1 ELSE 0 END) AS moderation_unavailable "
        "FROM comments"
    ) or {}
    pending = int(row.get("pending_review") or 0)
    flagged = int(row.get("flagged_review") or 0)
    edit_req = int(row.get("edit_requested") or 0)
    return {
        "total": int(row.get("total") or 0),
        "PENDING_REVIEW": pending,
        "FLAGGED_REVIEW": flagged,
        "BLOCKED": int(row.get("blocked") or 0),
        "EDIT_REQUESTED": edit_req,
        "APPROVED": int(row.get("approved") or 0),
        "REJECTED": int(row.get("rejected") or 0),
        "HIDDEN": int(row.get("hidden") or 0),
        "MODERATION_UNAVAILABLE": int(row.get("moderation_unavailable") or 0),
        "needsReview": pending + flagged + edit_req,
    }


def list_all_comments_admin(recipe_id: int | None = None) -> list[dict[str, Any]]:
    """Return full admin view of comments (unfiltered by APPROVED status)."""
    ensure_comment_moderation_schema_if_needed()
    sql = (
        "SELECT c.*, r.title AS recipe_title, r.status AS recipe_status, "
        "u.email AS user_email, u.status AS user_account_status, "
        "rv.full_name AS reviewer_name "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "LEFT JOIN users u ON u.user_id = c.user_id "
        "LEFT JOIN users rv ON rv.user_id = c.reviewed_by "
    )
    params: tuple[Any, ...] = ()
    if recipe_id is not None:
        sql += "WHERE c.recipe_id = %s "
        params = (int(recipe_id),)
    sql += "ORDER BY c.created_at DESC, c.comment_id DESC"
    rows = fetch_all(sql, params)
    return [build_admin_comment_view(_format_comment_dates(r)) for r in rows]


def list_admin_comments(
    *,
    status: str = "all",
    category: str = "all",
    severity: str = "all",
    ai_decision: str = "all",
    user_id: int | None = None,
    recipe_id: int | None = None,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    limit: int = 20,
) -> dict[str, Any]:
    """Multi-criteria filtered & paginated admin comment queue."""
    ensure_comment_moderation_schema_if_needed()
    safe_page = max(1, int(page or 1))
    safe_limit = max(1, min(100, int(limit or 20)))

    clauses: list[str] = []
    params: list[Any] = []

    clean_status = str(status or "all").strip().upper()
    if clean_status and clean_status != "ALL":
        if clean_status == "NEEDS_REVIEW":
            clauses.append("c.status IN ('PENDING_REVIEW', 'FLAGGED_REVIEW', 'EDIT_REQUESTED')")
        elif clean_status == "MODERATION_UNAVAILABLE":
            clauses.append("c.ai_decision = 'MODERATION_UNAVAILABLE'")
        elif clean_status in VALID_STATUSES:
            clauses.append("c.status = %s")
            params.append(clean_status)
        else:
            raise ValueError("Trạng thái bình luận không hợp lệ.")

    clean_cat = str(category or "all").strip().upper()
    if clean_cat and clean_cat != "ALL":
        if clean_cat not in VALID_CATEGORIES:
            raise ValueError("Nhóm chính sách kiểm duyệt không hợp lệ.")
        clauses.append("c.moderation_categories_json LIKE %s")
        params.append(f'%"{clean_cat}"%')

    clean_sev = str(severity or "all").strip().lower()
    if clean_sev and clean_sev != "all":
        if clean_sev not in SEVERITY_RANK:
            raise ValueError("Mức độ rủi ro không hợp lệ.")
        clauses.append("c.moderation_severity = %s")
        params.append(clean_sev)

    clean_ai = str(ai_decision or "all").strip().upper()
    if clean_ai and clean_ai != "ALL":
        if clean_ai not in _VALID_AI_DECISIONS:
            raise ValueError("Quyết định AI không hợp lệ.")
        clauses.append("c.ai_decision = %s")
        params.append(clean_ai)

    if user_id is not None:
        clauses.append("c.user_id = %s")
        params.append(int(user_id))

    if recipe_id is not None:
        clauses.append("c.recipe_id = %s")
        params.append(int(recipe_id))

    clean_q = " ".join(str(q or "").split())[:150]
    if clean_q:
        like_q = f"%{clean_q.lower()}%"
        if clean_q.isdigit():
            num_id = int(clean_q)
            clauses.append(
                "(c.comment_id = %s OR c.recipe_id = %s OR c.user_id = %s "
                "OR LOWER(c.comment) LIKE %s OR LOWER(COALESCE(c.normalized_comment,'')) LIKE %s "
                "OR LOWER(c.user_name) LIKE %s OR LOWER(COALESCE(r.title,'')) LIKE %s "
                "OR LOWER(COALESCE(u.email,'')) LIKE %s)"
            )
            params.extend([num_id, num_id, num_id, like_q, like_q, like_q, like_q, like_q])
        else:
            clauses.append(
                "(LOWER(c.comment) LIKE %s OR LOWER(COALESCE(c.normalized_comment,'')) LIKE %s "
                "OR LOWER(c.user_name) LIKE %s OR LOWER(COALESCE(r.title,'')) LIKE %s "
                "OR LOWER(COALESCE(u.email,'')) LIKE %s)"
            )
            params.extend([like_q, like_q, like_q, like_q, like_q])

    clean_from = str(date_from or "").strip()
    clean_to = str(date_to or "").strip()
    if clean_from:
        if not _DATE_RE.fullmatch(clean_from):
            raise ValueError("Định dạng date_from phải là YYYY-MM-DD.")
        clauses.append("DATE(c.created_at) >= %s")
        params.append(clean_from)
    if clean_to:
        if not _DATE_RE.fullmatch(clean_to):
            raise ValueError("Định dạng date_to phải là YYYY-MM-DD.")
        clauses.append("DATE(c.created_at) <= %s")
        params.append(clean_to)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    count_row = fetch_one(
        "SELECT COUNT(*) AS cnt "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "LEFT JOIN users u ON u.user_id = c.user_id "
        f"{where_sql}",
        tuple(params),
    ) or {}
    total = int(count_row.get("cnt") or 0)
    total_pages = math.ceil(total / safe_limit) if total else 0
    offset = (safe_page - 1) * safe_limit

    rows = fetch_all(
        "SELECT c.*, r.title AS recipe_title, r.status AS recipe_status, "
        "u.email AS user_email, u.status AS user_account_status, "
        "rv.full_name AS reviewer_name "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "LEFT JOIN users u ON u.user_id = c.user_id "
        "LEFT JOIN users rv ON rv.user_id = c.reviewed_by "
        f"{where_sql} "
        "ORDER BY FIELD(c.status, 'FLAGGED_REVIEW', 'PENDING_REVIEW', 'EDIT_REQUESTED', 'BLOCKED', 'APPROVED', 'HIDDEN', 'REJECTED'), "
        "c.created_at DESC, c.comment_id DESC "
        "LIMIT %s OFFSET %s",
        tuple(params) + (safe_limit, offset),
    )
    items = [build_admin_comment_view(_format_comment_dates(r)) for r in rows]
    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "limit": safe_limit,
        "totalPages": total_pages,
        "stats": get_admin_comment_stats(),
    }


def get_admin_comment_detail(comment_id: int) -> dict[str, Any] | None:
    """Return full admin inspection payload + immutable audit history for a single comment."""
    row = get_comment_by_id(int(comment_id))
    if not row:
        return None
    formatted = build_admin_comment_view(_format_comment_dates(row))
    formatted["history"] = get_comment_moderation_history(int(comment_id))
    formatted["recipe"] = {
        "id": int(row["recipe_id"]),
        "title": str(row.get("recipe_title") or ""),
        "status": str(row.get("recipe_status") or "").upper(),
    }
    return formatted


def apply_admin_action(
    comment_id: int,
    action: str,
    admin_user: dict[str, Any],
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Execute a Layer-2 admin state transition and record an immutable audit log entry."""
    ensure_comment_moderation_schema_if_needed()
    cid = int(comment_id)
    admin_id = int(admin_user["id"])

    with transaction() as (_, cur):
        cur.execute(
            "SELECT comment_id, recipe_id, user_id, status, moderation_severity, approved_at "
            "FROM comments WHERE comment_id = %s FOR UPDATE",
            (cid,),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("Không tìm thấy bình luận.")

        transition = resolve_admin_transition(
            str(row.get("status") or "PENDING_REVIEW"),
            action,
            reason=reason,
            moderation_severity=str(row.get("moderation_severity") or "none"),
            approved_at=row.get("approved_at"),
        )

        if transition["set_approved_at"]:
            cur.execute(
                "UPDATE comments SET "
                "status = %s, "
                "approved_at = COALESCE(approved_at, UTC_TIMESTAMP()), "
                "reviewed_by = %s, "
                "reviewed_at = UTC_TIMESTAMP(), "
                "moderation_note = %s, "
                "requires_human_review = %s, "
                "updated_at = UTC_TIMESTAMP() "
                "WHERE comment_id = %s",
                (
                    transition["after_status"],
                    admin_id,
                    transition["moderation_note"],
                    int(transition["requires_human_review"]),
                    cid,
                ),
            )
        else:
            cur.execute(
                "UPDATE comments SET "
                "status = %s, "
                "reviewed_by = %s, "
                "reviewed_at = UTC_TIMESTAMP(), "
                "moderation_note = %s, "
                "requires_human_review = %s, "
                "updated_at = UTC_TIMESTAMP() "
                "WHERE comment_id = %s",
                (
                    transition["after_status"],
                    admin_id,
                    transition["moderation_note"],
                    int(transition["requires_human_review"]),
                    cid,
                ),
            )

        append_moderation_log(
            comment_id=cid,
            comment_ref_id=cid,
            recipe_id=int(row["recipe_id"]),
            actor_user_id=admin_id,
            actor_role=str(admin_user.get("role") or "admin"),
            action_type=transition["action_type"],
            before_status=transition["before_status"],
            after_status=transition["after_status"],
            reason=transition["reason"],
            metadata={
                "moderation_severity": str(row.get("moderation_severity") or "none"),
                "comment_owner_id": int(row["user_id"]),
            },
            cur=cur,
        )

    detail = get_admin_comment_detail(cid)
    if not detail:
        raise LookupError("Không tìm thấy bình luận.")
    return detail


def apply_bulk_admin_action(
    comment_ids: list[int],
    action: str,
    admin_user: dict[str, Any],
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Validate and atomically apply bulk admin moderation actions with zero blind BLOCKED approval."""
    ensure_comment_moderation_schema_if_needed()
    clean_ids: list[int] = []
    for raw_id in comment_ids or []:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            raise CommentStateTransitionError("Danh sách commentIds không hợp lệ.")
        if cid > 0 and cid not in clean_ids:
            clean_ids.append(cid)

    if not clean_ids:
        raise CommentStateTransitionError("Vui lòng chọn ít nhất một bình luận.")
    if len(clean_ids) > 100:
        raise CommentStateTransitionError("Chỉ hỗ trợ thao tác hàng loạt tối đa 100 bình luận mỗi lần.")

    admin_id = int(admin_user["id"])
    placeholders = ",".join(["%s"] * len(clean_ids))

    with transaction() as (_, cur):
        cur.execute(
            f"SELECT comment_id, recipe_id, user_id, status, moderation_severity, approved_at "
            f"FROM comments WHERE comment_id IN ({placeholders}) FOR UPDATE",
            tuple(clean_ids),
        )
        rows = list(cur.fetchall() or [])
        found_ids = {int(r["comment_id"]) for r in rows}
        missing = [cid for cid in clean_ids if cid not in found_ids]
        if missing:
            raise LookupError(f"Không tìm thấy bình luận #{missing[0]}.")

        plans = validate_bulk_admin_action(action, rows, reason=reason)
        row_by_id = {int(r["comment_id"]): r for r in rows}

        for plan in plans:
            cid = int(plan["comment_id"])
            row = row_by_id[cid]
            if plan["set_approved_at"]:
                cur.execute(
                    "UPDATE comments SET "
                    "status = %s, "
                    "approved_at = COALESCE(approved_at, UTC_TIMESTAMP()), "
                    "reviewed_by = %s, "
                    "reviewed_at = UTC_TIMESTAMP(), "
                    "moderation_note = %s, "
                    "requires_human_review = %s, "
                    "updated_at = UTC_TIMESTAMP() "
                    "WHERE comment_id = %s",
                    (
                        plan["after_status"],
                        admin_id,
                        plan["moderation_note"],
                        int(plan["requires_human_review"]),
                        cid,
                    ),
                )
            else:
                cur.execute(
                    "UPDATE comments SET "
                    "status = %s, "
                    "reviewed_by = %s, "
                    "reviewed_at = UTC_TIMESTAMP(), "
                    "moderation_note = %s, "
                    "requires_human_review = %s, "
                    "updated_at = UTC_TIMESTAMP() "
                    "WHERE comment_id = %s",
                    (
                        plan["after_status"],
                        admin_id,
                        plan["moderation_note"],
                        int(plan["requires_human_review"]),
                        cid,
                    ),
                )

            append_moderation_log(
                comment_id=cid,
                comment_ref_id=cid,
                recipe_id=int(row["recipe_id"]),
                actor_user_id=admin_id,
                actor_role=str(admin_user.get("role") or "admin"),
                action_type=f"BULK_{plan['action_type']}",
                before_status=plan["before_status"],
                after_status=plan["after_status"],
                reason=plan["reason"],
                metadata={
                    "bulk_count": len(plans),
                    "moderation_severity": str(row.get("moderation_severity") or "none"),
                    "comment_owner_id": int(row["user_id"]),
                },
                cur=cur,
            )

    return {
        "updatedIds": [int(p["comment_id"]) for p in plans],
        "count": len(plans),
        "action": str(action).strip().lower(),
        "stats": get_admin_comment_stats(),
    }


def get_admin_user_summary(user_id: int) -> dict[str, Any] | None:
    """Return non-sensitive user profile & moderation counts for Admin inspection (never secrets/hashes)."""
    ensure_comment_moderation_schema_if_needed()
    uid = int(user_id)
    user_row = fetch_one(
        "SELECT u.user_id, u.full_name, u.email, u.role, u.status, "
        "u.avatar_url, u.bio, u.created_at, "
        "(SELECT COUNT(*) FROM recipes r WHERE r.created_by = u.user_id) AS recipe_count "
        "FROM users u WHERE u.user_id = %s",
        (uid,),
    )
    if not user_row:
        return None

    stats_row = fetch_one(
        "SELECT "
        "COUNT(*) AS total_comments, "
        "SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved_comments, "
        "SUM(CASE WHEN status = 'PENDING_REVIEW' THEN 1 ELSE 0 END) AS pending_comments, "
        "SUM(CASE WHEN status = 'FLAGGED_REVIEW' THEN 1 ELSE 0 END) AS flagged_comments, "
        "SUM(CASE WHEN status = 'BLOCKED' THEN 1 ELSE 0 END) AS blocked_comments, "
        "SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected_comments, "
        "SUM(CASE WHEN status = 'EDIT_REQUESTED' THEN 1 ELSE 0 END) AS edit_requested_comments, "
        "SUM(CASE WHEN status = 'HIDDEN' THEN 1 ELSE 0 END) AS hidden_comments "
        "FROM comments WHERE user_id = %s",
        (uid,),
    ) or {}

    recent_rows = fetch_all(
        "SELECT c.comment_id, c.recipe_id, r.title AS recipe_title, c.comment, "
        "c.status, c.moderation_severity, c.created_at "
        "FROM comments c "
        "LEFT JOIN recipes r ON r.recipe_id = c.recipe_id "
        "WHERE c.user_id = %s "
        "ORDER BY c.created_at DESC, c.comment_id DESC LIMIT 8",
        (uid,),
    )

    return {
        "id": int(user_row["user_id"]),
        "name": str(user_row.get("full_name") or ""),
        "email": str(user_row.get("email") or ""),
        "role": str(user_row.get("role") or "member"),
        "status": str(user_row.get("status") or "active"),
        "avatar": str(user_row.get("avatar_url") or ""),
        "bio": str(user_row.get("bio") or ""),
        "joinDate": _format_utc_iso(user_row.get("created_at"))[:10],
        "createdAt": _format_utc_iso(user_row.get("created_at")),
        "recipeCount": int(user_row.get("recipe_count") or 0),
        "commentStats": {
            "total": int(stats_row.get("total_comments") or 0),
            "APPROVED": int(stats_row.get("approved_comments") or 0),
            "PENDING_REVIEW": int(stats_row.get("pending_comments") or 0),
            "FLAGGED_REVIEW": int(stats_row.get("flagged_comments") or 0),
            "BLOCKED": int(stats_row.get("blocked_comments") or 0),
            "REJECTED": int(stats_row.get("rejected_comments") or 0),
            "EDIT_REQUESTED": int(stats_row.get("edit_requested_comments") or 0),
            "HIDDEN": int(stats_row.get("hidden_comments") or 0),
        },
        "recentComments": [
            {
                "id": int(r["comment_id"]),
                "recipeId": int(r["recipe_id"]),
                "recipeTitle": str(r.get("recipe_title") or ""),
                "content": str(r.get("comment") or "")[:200],
                "status": str(r.get("status") or "PENDING_REVIEW"),
                "severity": str(r.get("moderation_severity") or "none"),
                "createdAt": _format_utc_iso(r.get("created_at")),
            }
            for r in recent_rows
        ],
    }
