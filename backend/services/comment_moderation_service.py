"""2-Layer Comment Moderation Service: Layer-1 hybrid pre-moderation & Layer-2 workflow state machine."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import defaultdict
from typing import Any

from backend.config import Config
from backend.services.comment_ai_adapter import ModerationAIProvider, run_ai_moderation
from backend.services.comment_normalizer import normalize_comment_text
from backend.services.comment_policy import (
    DECISION_TO_STATUS,
    POLICY_VERSION,
    SEVERITY_RANK,
    evaluate_rule_based_moderation,
    mask_pii_preview,
)
from backend.services.domain_guard import sanitize_output_for_leaks

logger = logging.getLogger(__name__)

VALID_STATUSES = frozenset(
    {
        "PENDING_REVIEW",
        "FLAGGED_REVIEW",
        "BLOCKED",
        "APPROVED",
        "REJECTED",
        "HIDDEN",
        "EDIT_REQUESTED",
    }
)

VALID_ADMIN_ACTIONS = frozenset({"approve", "reject", "request_edit", "hide", "restore"})
EDITABLE_USER_STATUSES = frozenset({"PENDING_REVIEW", "FLAGGED_REVIEW", "EDIT_REQUESTED", "APPROVED"})

TAMPER_FORBIDDEN_FIELDS = frozenset(
    {
        "status",
        "moderation_result",
        "moderationResult",
        "ai_decision",
        "aiDecision",
        "reviewed_by",
        "reviewedBy",
        "moderation_severity",
        "moderationSeverity",
    }
)

USER_STATUS_META: dict[str, dict[str, str]] = {
    "PENDING_REVIEW": {
        "label": "Đang chờ duyệt",
        "message": "Bình luận của bạn đã được gửi và đang chờ quản trị viên phê duyệt. Cảm ơn bạn đã đóng góp cho CookMate.",
        "tone": "pending",
    },
    "FLAGGED_REVIEW": {
        "label": "Đang kiểm tra thêm",
        "message": "Bình luận của bạn đang được kiểm tra thêm trước khi hiển thị.",
        "tone": "warning",
    },
    "BLOCKED": {
        "label": "Chưa đạt tiêu chuẩn cộng đồng",
        "message": "Bình luận chưa thể được gửi vì có nội dung không phù hợp với quy định cộng đồng CookMate. Vui lòng chỉnh sửa và thử lại.",
        "tone": "danger",
    },
    "EDIT_REQUESTED": {
        "label": "Cần chỉnh sửa",
        "message": "Bình luận cần được chỉnh sửa trước khi có thể tiếp tục xét duyệt.",
        "tone": "info",
    },
    "REJECTED": {
        "label": "Không được duyệt",
        "message": "Bình luận của bạn chưa được phê duyệt hiển thị công khai.",
        "tone": "danger",
    },
    "HIDDEN": {
        "label": "Đã tạm ẩn",
        "message": "Bình luận này hiện đang được tạm ẩn khỏi hiển thị công khai.",
        "tone": "muted",
    },
    "APPROVED": {
        "label": "Đã duyệt hiển thị",
        "message": "Bình luận của bạn đã được duyệt và hiển thị công khai.",
        "tone": "success",
    },
}


class CommentValidationError(ValueError):
    """Raised when comment content fails length or non-empty validation."""


class CommentRateLimitError(RuntimeError):
    """Raised when user comment submission exceeds cooldown or per-minute burst limits."""

    def __init__(self, message: str, *, retry_after_seconds: int = 3) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class CommentStateTransitionError(ValueError):
    """Raised when an invalid Layer-2 moderation status transition or missing reason occurs."""


class CommentRateLimiter:
    """Thread-safe sliding-window per-user rate limiter for comment submissions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._user_hits: dict[int, list[float]] = defaultdict(list)

    def reset(self) -> None:
        with self._lock:
            self._user_hits.clear()

    def check_and_record(
        self,
        user_id: int,
        *,
        max_per_minute: int | None = None,
        cooldown_seconds: int | None = None,
        db_recent_count: int = 0,
        db_seconds_since_last: float | None = None,
    ) -> None:
        uid = int(user_id)
        limit = (
            max_per_minute
            if max_per_minute is not None
            else int(getattr(Config, "COMMENT_RATE_LIMIT_MAX_PER_MINUTE", 5))
        )
        cooldown = (
            cooldown_seconds
            if cooldown_seconds is not None
            else int(getattr(Config, "COMMENT_RATE_LIMIT_COOLDOWN_SECONDS", 3))
        )
        now = time.monotonic()

        with self._lock:
            cutoff = now - 60.0
            history = [ts for ts in self._user_hits.get(uid, []) if ts > cutoff]

            if cooldown > 0:
                if history and (now - history[-1]) < cooldown:
                    wait_s = max(1, int(round(cooldown - (now - history[-1]))))
                    raise CommentRateLimitError(
                        f"Bạn bình luận quá nhanh. Vui lòng đợi {wait_s} giây rồi thử lại.",
                        retry_after_seconds=wait_s,
                    )
                if db_seconds_since_last is not None and db_seconds_since_last < cooldown:
                    wait_s = max(1, int(round(cooldown - db_seconds_since_last)))
                    raise CommentRateLimitError(
                        f"Bạn bình luận quá nhanh. Vui lòng đợi {wait_s} giây rồi thử lại.",
                        retry_after_seconds=wait_s,
                    )

            effective_count = max(len(history), int(db_recent_count or 0))
            if limit > 0 and effective_count >= limit:
                raise CommentRateLimitError(
                    "Bạn đã gửi quá nhiều bình luận trong thời gian ngắn. Vui lòng thử lại sau ít phút.",
                    retry_after_seconds=30,
                )

            history.append(now)
            self._user_hits[uid] = history


_COMMENT_RATE_LIMITER = CommentRateLimiter()


def get_comment_rate_limiter() -> CommentRateLimiter:
    return _COMMENT_RATE_LIMITER


def reset_comment_rate_limiter_for_tests() -> None:
    _COMMENT_RATE_LIMITER.reset()


def has_tamper_fields(payload: Any) -> list[str]:
    """Return any client-supplied moderation/status fields that must be rejected with HTTP 400."""
    if not isinstance(payload, dict):
        return []
    return sorted(key for key in payload.keys() if key in TAMPER_FORBIDDEN_FIELDS)


def get_user_status_meta(status: str) -> dict[str, str]:
    key = str(status or "PENDING_REVIEW").strip().upper()
    return dict(USER_STATUS_META.get(key, USER_STATUS_META["PENDING_REVIEW"]))


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return default


def _merge_rule_and_ai(
    rule_result: dict[str, Any],
    ai_result: dict[str, Any] | None,
    *,
    policy_version: str,
) -> dict[str, Any]:
    """Combine deterministic rules and AI classification while preserving safety invariants."""
    rule_decision = str(rule_result.get("decision") or "ALLOW_TO_REVIEW")
    rule_categories = list(rule_result.get("categories") or [])
    rule_severity = str(rule_result.get("severity") or "none")
    rule_codes = list(rule_result.get("reason_codes") or [])
    safe_exemptions = list(rule_result.get("safe_exemptions") or [])
    rule_block = bool(rule_result.get("rule_block"))

    ai_available = bool(ai_result and ai_result.get("available"))
    ai_decision = str((ai_result or {}).get("decision") or "MODERATION_UNAVAILABLE")
    ai_categories = list((ai_result or {}).get("categories") or [])
    ai_severity = str((ai_result or {}).get("severity") or "none")
    ai_confidence = float((ai_result or {}).get("confidence") or 0.0)
    ai_codes = list((ai_result or {}).get("reason_codes") or [])
    ai_summary = sanitize_output_for_leaks(str((ai_result or {}).get("reason_summary") or ""))

    # Guard against AI false-positive BLOCK/FLAG on exempted culinary, anti-violence, food-warning, or peaceful civic phrases
    if ai_available and not rule_block and not rule_categories:
        if "SAFE_CULINARY_VOCABULARY" in safe_exemptions and set(ai_categories).issubset({"MOD-02"}):
            ai_decision = "ALLOW_TO_REVIEW"
            ai_severity = "low"
            ai_categories = []
            ai_codes = [c for c in ai_codes if "BLOCK" not in c.upper()] + ["SAFE_CULINARY_CONTEXT_GUARD"]
        elif "SAFE_ANTI_VIOLENCE_CONTEXT" in safe_exemptions and set(ai_categories).issubset({"MOD-02", "MOD-03", "MOD-04"}):
            ai_decision = "ALLOW_TO_REVIEW"
            ai_severity = "low"
            ai_categories = []
            ai_codes = [c for c in ai_codes if "BLOCK" not in c.upper()] + ["SAFE_ANTI_VIOLENCE_GUARD"]
        elif "SAFE_FOOD_SAFETY_WARNING" in safe_exemptions and set(ai_categories).issubset({"MOD-11"}):
            ai_decision = "ALLOW_TO_REVIEW"
            ai_severity = "low"
            ai_categories = []
            ai_codes = [c for c in ai_codes if "BLOCK" not in c.upper()] + ["SAFE_FOOD_WARNING_GUARD"]
        elif "SAFE_PEACEFUL_CIVIC_DISCOURSE" in safe_exemptions and set(ai_categories).issubset({"MOD-01"}):
            ai_decision = "ALLOW_TO_REVIEW"
            ai_severity = "low"
            ai_categories = []
            ai_codes = [c for c in ai_codes if "BLOCK" not in c.upper()] + ["SAFE_PEACEFUL_DISCOURSE_GUARD"]

    merged_categories = sorted(set(rule_categories) | set(ai_categories))
    merged_codes: list[str] = []
    for code in rule_codes + ai_codes:
        clean_code = sanitize_output_for_leaks(str(code or "").strip())[:64]
        if clean_code and clean_code not in merged_codes:
            merged_codes.append(clean_code)

    # MOD-01 alone must never auto-block
    if ai_decision == "BLOCK" and merged_categories == ["MOD-01"] and not rule_block:
        ai_decision = "FLAG_FOR_REVIEW"
        if ai_severity in ("high", "critical"):
            ai_severity = "medium"

    if rule_block or rule_decision == "BLOCK" or ai_decision == "BLOCK":
        final_decision = "BLOCK"
        final_status = "BLOCKED"
    elif rule_decision == "FLAG_FOR_REVIEW" or ai_decision == "FLAG_FOR_REVIEW":
        final_decision = "FLAG_FOR_REVIEW"
        final_status = "FLAGGED_REVIEW"
    elif not ai_available:
        final_decision = "MODERATION_UNAVAILABLE"
        final_status = "PENDING_REVIEW"
    else:
        final_decision = "ALLOW_TO_REVIEW"
        final_status = "PENDING_REVIEW"

    # Never auto-publish
    if final_status not in ("PENDING_REVIEW", "FLAGGED_REVIEW", "BLOCKED"):
        final_status = "PENDING_REVIEW"
        final_decision = "ALLOW_TO_REVIEW"

    final_severity = rule_severity
    if SEVERITY_RANK.get(ai_severity, 0) > SEVERITY_RANK.get(final_severity, 0):
        final_severity = ai_severity
    if final_status == "BLOCKED" and SEVERITY_RANK.get(final_severity, 0) < SEVERITY_RANK["high"]:
        final_severity = "high"

    if not ai_available:
        moderation_source = "rule_based" if rule_block else "fallback_unavailable"
        final_confidence = float(rule_result.get("confidence") or 0.0)
    else:
        moderation_source = "hybrid"
        final_confidence = round(max(float(rule_result.get("confidence") or 0.0), ai_confidence), 3)

    if ai_summary:
        reason_summary = mask_pii_preview(ai_summary)
    elif final_status == "BLOCKED":
        reason_summary = "Nội dung vi phạm tiêu chuẩn cộng đồng CookMate."
    elif final_status == "FLAGGED_REVIEW":
        reason_summary = "Nội dung có dấu hiệu cần quản trị viên kiểm tra trước khi hiển thị."
    elif not ai_available:
        reason_summary = "Hệ thống AI kiểm duyệt tạm gián đoạn; bình luận được chuyển sang hàng chờ duyệt."
    else:
        reason_summary = "Nội dung hợp lệ sơ bộ, chuyển quản trị viên duyệt hiển thị."

    return {
        "decision": final_decision,
        "status": final_status,
        "ai_decision": ai_decision if ai_available else "MODERATION_UNAVAILABLE",
        "moderation_source": moderation_source,
        "categories": merged_categories,
        "severity": final_severity,
        "confidence": round(max(0.0, min(1.0, final_confidence)), 3),
        "reason_codes": merged_codes[:16],
        "reason_summary": sanitize_output_for_leaks(reason_summary)[:480],
        "requires_human_review": True,
        "policy_version": policy_version,
        "safe_exemptions": safe_exemptions,
        "rule_result": {
            "decision": rule_decision,
            "categories": rule_categories,
            "severity": rule_severity,
            "confidence": rule_result.get("confidence"),
            "reason_codes": rule_codes,
            "safe_exemptions": safe_exemptions,
            "rule_block": rule_block,
        },
        "ai_result": {
            "available": ai_available,
            "decision": (ai_result or {}).get("decision", "MODERATION_UNAVAILABLE"),
            "provider": (ai_result or {}).get("provider", "unavailable"),
            "model_used": (ai_result or {}).get("model_used", ""),
            "categories": ai_categories,
            "severity": ai_severity,
            "confidence": ai_confidence,
            "reason_codes": ai_codes,
            "reason_summary": mask_pii_preview(ai_summary),
        },
    }


def moderate_comment_submission(
    raw_text: str,
    *,
    user_id: int | None = None,
    recipe_id: int | None = None,
    recipe_title: str = "",
    is_edit: bool = False,
    duplicate_count: int = 0,
    cross_recipe_duplicate_count: int = 0,
    previously_rejected_count: int = 0,
    recent_post_count: int = 0,
    seconds_since_last_post: float | None = None,
    enforce_rate_limit: bool = True,
    ai_provider: ModerationAIProvider | Any | None = None,
) -> dict[str, Any]:
    """Run Layer-1 hybrid pre-moderation on a new or edited comment submission."""
    max_len = int(getattr(Config, "COMMENT_MAX_LENGTH", 2000))
    policy_version = str(getattr(Config, "COMMENT_MODERATION_POLICY_VERSION", POLICY_VERSION) or POLICY_VERSION)

    if not isinstance(raw_text, str):
        raise CommentValidationError("Nội dung bình luận không hợp lệ.")

    normalized = normalize_comment_text(raw_text)
    sanitized = str(normalized.get("sanitized") or "")
    if not sanitized:
        raise CommentValidationError("Nội dung bình luận không được để trống.")
    if len(raw_text) > max_len or len(sanitized) > max_len:
        raise CommentValidationError(f"Bình luận tối đa {max_len} ký tự.")

    if enforce_rate_limit and user_id is not None:
        _COMMENT_RATE_LIMITER.check_and_record(
            int(user_id),
            db_recent_count=recent_post_count,
            db_seconds_since_last=seconds_since_last_post,
        )

    rule_result = evaluate_rule_based_moderation(
        raw_text,
        normalized=normalized,
        duplicate_count=duplicate_count,
        cross_recipe_duplicate_count=cross_recipe_duplicate_count,
        previously_rejected_count=previously_rejected_count,
        recent_post_count=recent_post_count,
    )

    moderation_enabled = bool(getattr(Config, "COMMENT_MODERATION_ENABLED", True))
    if moderation_enabled:
        ai_result = run_ai_moderation(
            sanitized,
            normalized=normalized,
            rule_result=rule_result,
            context={
                "recipe_id": recipe_id,
                "recipe_title": recipe_title,
                "is_edit": is_edit,
            },
            ai_provider=ai_provider,
        )
    else:
        ai_result = None

    merged = _merge_rule_and_ai(rule_result, ai_result, policy_version=policy_version)
    user_meta = get_user_status_meta(merged["status"])

    return {
        **merged,
        "original_comment": raw_text,
        "normalized_comment": str(normalized.get("deobfuscated") or normalized.get("ascii_folded") or ""),
        "content_hash": str(normalized.get("content_hash") or ""),
        "normalization_stats": dict(normalized.get("stats") or {}),
        "user_status_label": user_meta["label"],
        "user_status_message": user_meta["message"],
        "user_status_tone": user_meta["tone"],
    }


def resolve_admin_transition(
    current_status: str,
    action: str,
    *,
    reason: str = "",
    moderation_severity: str = "none",
    approved_at: Any = None,
) -> dict[str, Any]:
    """Validate and resolve Layer-2 Admin state transitions and immutable audit metadata."""
    curr = str(current_status or "").strip().upper()
    act = str(action or "").strip().lower()
    sev = str(moderation_severity or "none").strip().lower()
    clean_reason = sanitize_output_for_leaks(str(reason or "").strip())[:500]

    if curr not in VALID_STATUSES:
        raise CommentStateTransitionError(f"Trạng thái bình luận hiện tại không hợp lệ: {curr}")
    if act not in VALID_ADMIN_ACTIONS:
        raise CommentStateTransitionError(f"Hành động kiểm duyệt không hợp lệ: {act}")

    if act == "approve":
        needs_exception_reason = (curr == "BLOCKED") or (sev in ("high", "critical"))
        if needs_exception_reason and len(clean_reason) < 5:
            raise CommentStateTransitionError(
                "Bình luận bị chặn hoặc có mức độ rủi ro cao/nghiêm trọng bắt buộc phải có lý do ngoại lệ (tối thiểu 5 ký tự)."
            )
        return {
            "before_status": curr,
            "after_status": "APPROVED",
            "action_type": "EXCEPTION_APPROVE" if needs_exception_reason else "APPROVE",
            "reason": clean_reason or "Quản trị viên phê duyệt hiển thị bình luận.",
            "moderation_note": clean_reason if needs_exception_reason else None,
            "set_approved_at": True,
            "requires_human_review": 0,
        }

    if act == "reject":
        if len(clean_reason) < 3:
            raise CommentStateTransitionError("Vui lòng nhập lý do từ chối bình luận (tối thiểu 3 ký tự).")
        return {
            "before_status": curr,
            "after_status": "REJECTED",
            "action_type": "REJECT",
            "reason": clean_reason,
            "moderation_note": clean_reason,
            "set_approved_at": False,
            "requires_human_review": 0,
        }

    if act == "request_edit":
        if len(clean_reason) < 3:
            raise CommentStateTransitionError("Vui lòng nhập yêu cầu chỉnh sửa gửi tới người dùng (tối thiểu 3 ký tự).")
        return {
            "before_status": curr,
            "after_status": "EDIT_REQUESTED",
            "action_type": "REQUEST_EDIT",
            "reason": clean_reason,
            "moderation_note": clean_reason,
            "set_approved_at": False,
            "requires_human_review": 1,
        }

    if act == "hide":
        if curr == "HIDDEN":
            raise CommentStateTransitionError("Bình luận đã ở trạng thái tạm ẩn.")
        if curr == "BLOCKED":
            raise CommentStateTransitionError("Bình luận đang bị chặn không thể chuyển sang tạm ẩn.")
        return {
            "before_status": curr,
            "after_status": "HIDDEN",
            "action_type": "HIDE",
            "reason": clean_reason or "Quản trị viên tạm ẩn bình luận.",
            "moderation_note": clean_reason or None,
            "set_approved_at": False,
            "requires_human_review": 0,
        }

    # act == "restore"
    if curr == "BLOCKED":
        raise CommentStateTransitionError(
            "Không thể khôi phục trực tiếp bình luận BLOCKED bằng Khôi phục; hãy dùng Duyệt ngoại lệ kèm lý do."
        )
    if curr == "HIDDEN":
        target = "APPROVED" if approved_at is not None else "PENDING_REVIEW"
        return {
            "before_status": curr,
            "after_status": target,
            "action_type": "RESTORE",
            "reason": clean_reason or (
                "Khôi phục bình luận đã từng được duyệt." if target == "APPROVED" else "Khôi phục bình luận về hàng chờ duyệt."
            ),
            "moderation_note": clean_reason or None,
            "set_approved_at": target == "APPROVED",
            "requires_human_review": 0 if target == "APPROVED" else 1,
        }
    if curr == "REJECTED":
        return {
            "before_status": curr,
            "after_status": "PENDING_REVIEW",
            "action_type": "RESTORE",
            "reason": clean_reason or "Khôi phục bình luận từ chối về hàng chờ duyệt.",
            "moderation_note": clean_reason or None,
            "set_approved_at": False,
            "requires_human_review": 1,
        }

    raise CommentStateTransitionError(f"Không thể khôi phục bình luận từ trạng thái '{curr}'.")


def validate_bulk_admin_action(
    action: str,
    rows: list[dict[str, Any]],
    *,
    reason: str = "",
) -> list[dict[str, Any]]:
    """Validate bulk admin actions; strictly forbids blind bulk approval of BLOCKED or high/critical comments."""
    act = str(action or "").strip().lower()
    if act not in {"approve", "reject", "hide"}:
        raise CommentStateTransitionError("Hành động hàng loạt chỉ hỗ trợ approve, reject, hide.")
    if not rows:
        raise CommentStateTransitionError("Vui lòng chọn ít nhất một bình luận.")

    if act == "approve":
        blocked_or_severe = [
            int(r.get("comment_id") or r.get("id") or 0)
            for r in rows
            if str(r.get("status") or "").upper() == "BLOCKED"
            or str(r.get("moderation_severity") or r.get("severity") or "none").lower() in ("high", "critical")
        ]
        if blocked_or_severe:
            raise CommentStateTransitionError(
                "Không được phép duyệt hàng loạt bình luận BLOCKED hoặc có rủi ro cao/nghiêm trọng. Vui lòng xem xét và duyệt ngoại lệ từng mục kèm lý do."
            )

    plans: list[dict[str, Any]] = []
    for row in rows:
        cid = int(row.get("comment_id") or row.get("id"))
        curr_status = str(row.get("status") or "PENDING_REVIEW").upper()
        sev = str(row.get("moderation_severity") or row.get("severity") or "none").lower()
        plan = resolve_admin_transition(
            curr_status,
            act,
            reason=reason,
            moderation_severity=sev,
            approved_at=row.get("approved_at"),
        )
        plans.append({"comment_id": cid, "recipe_id": row.get("recipe_id"), **plan})
    return plans


def build_public_comment_view(row: dict[str, Any]) -> dict[str, Any]:
    """Return safe public representation (only called for APPROVED comments)."""
    return {
        "id": int(row.get("id") or row.get("comment_id")),
        "recipeId": int(row.get("recipeId") or row.get("recipe_id")),
        "userId": int(row.get("userId") or row.get("user_id")),
        "userName": str(row.get("userName") or row.get("user_name") or ""),
        "userAvatar": str(row.get("userAvatar") or row.get("user_avatar") or ""),
        "rating": int(row.get("rating") or 0),
        "content": str(row.get("content") or row.get("comment") or ""),
        "isEdited": bool(row.get("isEdited") if "isEdited" in row else row.get("is_edited", False)),
        "editedAt": row.get("editedAt") if "editedAt" in row else row.get("edited_at"),
        "createdAt": row.get("createdAt") if "createdAt" in row else row.get("created_at"),
    }


def build_my_comment_view(row: dict[str, Any]) -> dict[str, Any]:
    """Return sender-facing comment payload with polite non-leaking status notice."""
    status = str(row.get("status") or "PENDING_REVIEW").upper()
    meta = get_user_status_meta(status)
    note = ""
    if status in ("REJECTED", "EDIT_REQUESTED"):
        note = sanitize_output_for_leaks(str(row.get("moderationNote") or row.get("moderation_note") or ""))
    base = build_public_comment_view(row)
    base.update(
        {
            "recipeTitle": str(row.get("recipeTitle") or row.get("recipe_title") or ""),
            "status": status,
            "userStatusLabel": meta["label"],
            "userStatusMessage": meta["message"],
            "userStatusTone": meta["tone"],
            "moderationNote": note,
            "canEdit": status in EDITABLE_USER_STATUSES,
            "canDelete": True,
        }
    )
    return base


def build_admin_comment_view(row: dict[str, Any]) -> dict[str, Any]:
    """Return full inspection payload for the Admin Comment Moderation Center."""
    status = str(row.get("status") or "PENDING_REVIEW").upper()
    meta = get_user_status_meta(status)
    categories = _safe_json_loads(
        row.get("categories") if "categories" in row else row.get("moderation_categories_json"),
        [],
    )
    reason_codes = _safe_json_loads(
        row.get("reasonCodes") if "reasonCodes" in row else row.get("moderation_reason_codes_json"),
        [],
    )
    mod_result = _safe_json_loads(
        row.get("moderationResult") if "moderationResult" in row else row.get("moderation_result_json"),
        {},
    )
    raw_conf = row.get("confidence") if "confidence" in row else row.get("moderation_confidence")
    confidence = float(raw_conf) if raw_conf is not None else None

    base = build_public_comment_view(row)
    base.update(
        {
            "recipeTitle": str(row.get("recipeTitle") or row.get("recipe_title") or ""),
            "userEmail": str(row.get("userEmail") or row.get("user_email") or ""),
            "userStatus": str(row.get("userAccountStatus") or row.get("user_account_status") or ""),
            "status": status,
            "userStatusLabel": meta["label"],
            "normalizedComment": str(row.get("normalizedComment") or row.get("normalized_comment") or ""),
            "contentHash": str(row.get("contentHash") or row.get("content_hash") or ""),
            "aiDecision": str(row.get("aiDecision") or row.get("ai_decision") or ""),
            "moderationSource": str(row.get("moderationSource") or row.get("moderation_source") or "hybrid"),
            "categories": categories if isinstance(categories, list) else [],
            "severity": str(row.get("severity") or row.get("moderation_severity") or "none"),
            "confidence": confidence,
            "reasonCodes": reason_codes if isinstance(reason_codes, list) else [],
            "reasonSummary": sanitize_output_for_leaks(
                str(row.get("reasonSummary") or row.get("moderation_reason_summary") or "")
            ),
            "moderationResult": mod_result if isinstance(mod_result, dict) else {},
            "policyVersion": str(row.get("policyVersion") or row.get("policy_version") or POLICY_VERSION),
            "requiresHumanReview": bool(
                row.get("requiresHumanReview")
                if "requiresHumanReview" in row
                else row.get("requires_human_review", True)
            ),
            "approvedAt": row.get("approvedAt") if "approvedAt" in row else row.get("approved_at"),
            "reviewedBy": row.get("reviewedBy") if "reviewedBy" in row else row.get("reviewed_by"),
            "reviewerName": str(row.get("reviewerName") or row.get("reviewer_name") or ""),
            "reviewedAt": row.get("reviewedAt") if "reviewedAt" in row else row.get("reviewed_at"),
            "moderationNote": sanitize_output_for_leaks(
                str(row.get("moderationNote") or row.get("moderation_note") or "")
            ),
            "updatedAt": row.get("updatedAt") if "updatedAt" in row else row.get("updated_at"),
        }
    )
    return base
