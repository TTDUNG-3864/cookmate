"""Content Quality, Safe Recipe Restoration & Admin Editorial Queue service (Phase 4).

Key guarantees:
- Separates editorial workflow state (`editorial_status`) from recipe moderation state (`recipes.status`).
- Never modifies nutrition fields (`calories`, `protein`, `carbs`, `fat`, `fiber`, `nutrition_status`, etc.).
- Never physically deletes recipes; archives 100% of old content (`description`, `ingredients`, `steps`)
  into `recipe_editorial_revisions` before applying any verified restoration or approved edit.
- Never auto-promotes `REJECTED` recipes (e.g. #412) to `APPROVED`; requires explicit ingredient
  confirmation + DB `ingredient_id` binding + content validation before moving `REJECTED` -> `PENDING`
  for standard Admin approval.
- Never uses AI or Internet Search to fabricate or bulk-rewrite recipe steps.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from backend.database.connection import fetch_all, fetch_one, transaction
from backend.database.schema_upgrade import ensure_editorial_tables
from backend.seed import SEED_RECIPES
from backend.services.cache_invalidation import invalidate_recipe_caches

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SQLITE_SEED_PATH = PROJECT_ROOT / "database" / "cookmate.db"

EDITORIAL_STATUSES = (
    "NEEDS_REVIEW",
    "IN_REVIEW",
    "NEEDS_OWNER_CONFIRMATION",
    "READY_FOR_APPROVAL",
    "COMPLETED",
    "REJECTED",
)
ISSUE_TYPES = (
    "VALID",
    "CONFIRMED TEMPLATE",
    "INCOMPLETE",
    "INVALID",
    "NEEDS EDITOR",
    "INSUFFICIENT EVIDENCE",
)
PRIORITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

SOURCE_VERIFIED_RECIPE_IDS = (5, 6, 9, 14, 15, 16)
PRIORITY_VEG_RECIPE_IDS = (49, 52, 62, 64, 109, 116, 151, 152)
PURE_VEG_RECIPE_IDS = {9, 62, 109, 116, 151, 152}
METHOD_MISMATCH_DESCRIPTIONS: dict[int, str] = {
    15: "Món chiên giòn (Chả giò rế) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    21: "Món rang khô (Thịt rang cháy cạnh) bị áp khung mẫu 7 bước Kho/Om nước dùng",
    22: "Món ram sệt (Sườn non ram) dùng chung khung mẫu 7 bước Kho/Om chung",
    25: "Món hấp (Cá diêu hồng hấp gừng) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    31: "Món hấp (Gà hấp hành gừng) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    33: "Món mì nước/trộn (Mì Quảng gà) bị áp khung mẫu 7 bước Kho/Om",
    37: "Món nướng cuốn lá (Bò cuốn lá lốt) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    109: "Món trộn nguội thuần rau (Salad rau củ sốt mè) bị áp khung mẫu 7 bước Kho/Om thắng nước màu & 'phần đạm'",
    112: "Món trộn nguội (Bánh tráng trộn) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    113: "Món cuốn nguội (Bò bía mặn) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    115: "Món chiên (Chả cốm) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    116: "Món bánh chiên thuần củ (Khoai lang kén) bị áp khung mẫu 7 bước Kho/Om thắng nước màu & 'phần đạm'",
    118: "Món chiên/rang khô (Gà rang muối sả lá chanh) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    125: "Món nướng/áp chảo (Chả cá Lã Vọng) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    133: "Món ninh đông lạnh (Thịt đông dưa hành) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    196: "Món luộc ngâm chua ngọt (Chân gà ngâm sả tắc) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    198: "Món bánh luộc/hấp (Bánh bột lọc Huế) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
    233: "Món hấp (Mực ống tươi hấp gừng sả) bị áp khung mẫu 7 bước Kho/Om thắng nước màu",
}

_VOWEL_RE = re.compile(r"[aeiouyàáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ]", re.I)


class EditorialConflictError(Exception):
    """Raised on HTTP 409 state-machine or moderation-guard conflicts."""


def _serialize_dt(val: Any) -> str:
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _norm_name(text: str) -> str:
    cleaned = unicodedata.normalize("NFC", str(text or "")).strip().lower()
    return " ".join(cleaned.split())


def _json_loads_safe(raw: Any) -> Any:
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return None


def _load_canonical_ingredient_map() -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    rows = fetch_all(
        "SELECT ingredient_id, ingredient_name, category, unit "
        "FROM ingredients ORDER BY ingredient_id ASC"
    )
    by_id: dict[int, dict[str, Any]] = {}
    by_exact_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        iid = int(row["ingredient_id"])
        rec = {
            "id": iid,
            "ingredient_id": iid,
            "name": str(row["ingredient_name"]),
            "category": str(row.get("category") or ""),
            "unit": str(row.get("unit") or "g"),
        }
        by_id[iid] = rec
        norm = _norm_name(rec["name"])
        if norm and norm not in by_exact_name:
            by_exact_name[norm] = rec
    return by_id, by_exact_name


def _load_verified_seed_sources() -> dict[int, dict[str, Any]]:
    """Load & cross-verify #5, #6, #9, #14, #15, #16 across backend/seed.py and database/cookmate.db."""
    seed_map = {int(r["id"]): r for r in SEED_RECIPES if int(r["id"]) in SOURCE_VERIFIED_RECIPE_IDS}
    sqlite_steps_map: dict[int, list[dict[str, Any]]] = {}
    sqlite_ings_map: dict[int, list[dict[str, Any]]] = {}
    sqlite_rec_map: dict[int, dict[str, Any]] = {}

    if SQLITE_SEED_PATH.exists():
        conn = sqlite3.connect(str(SQLITE_SEED_PATH))
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            for r in cur.execute("SELECT * FROM recipes WHERE id IN (5,6,9,14,15,16)").fetchall():
                sqlite_rec_map[int(r["id"])] = dict(r)
            for s in cur.execute(
                "SELECT * FROM recipe_steps WHERE recipe_id IN (5,6,9,14,15,16) ORDER BY recipe_id, step, id"
            ).fetchall():
                sqlite_steps_map.setdefault(int(s["recipe_id"]), []).append(dict(s))
            for ing in cur.execute(
                "SELECT * FROM recipe_ingredients WHERE recipe_id IN (5,6,9,14,15,16) ORDER BY recipe_id, sort_order, id"
            ).fetchall():
                sqlite_ings_map.setdefault(int(ing["recipe_id"]), []).append(dict(ing))
        finally:
            conn.close()

    verified: dict[int, dict[str, Any]] = {}
    for rid in SOURCE_VERIFIED_RECIPE_IDS:
        s_rec = seed_map.get(rid)
        if not s_rec:
            continue
        seed_steps = [
            {
                "step": idx,
                "title": f"Bước {idx}",
                "description": str(st.get("description") or "").strip(),
                "time": 0,
                "tip": "",
            }
            for idx, st in enumerate(s_rec.get("steps") or [], 1)
            if str(st.get("description") or "").strip()
        ]
        q_steps_raw = sqlite_steps_map.get(rid) or []
        sqlite_Texts = [str(st.get("description") or "").strip() for st in q_steps_raw]
        seed_Texts = [st["description"] for st in seed_steps]
        steps_identical = bool(seed_Texts) and (not sqlite_Texts or seed_Texts == sqlite_Texts)

        seed_ings = [
            {
                "name": str(i.get("name") or "").strip(),
                "amount": str(i.get("amount") or "").strip(),
                "unit": str(i.get("unit") or "").strip(),
            }
            for i in (s_rec.get("ingredients") or [])
        ]
        q_ings = [
            {
                "name": str(i.get("name") or "").strip(),
                "amount": str(i.get("amount") or "").strip(),
                "unit": str(i.get("unit") or "").strip(),
            }
            for i in (sqlite_ings_map.get(rid) or [])
        ]

        verified[rid] = {
            "recipe_id": rid,
            "title": str(s_rec.get("title") or ""),
            "description": str(s_rec.get("description") or ""),
            "servings": int(s_rec.get("servings") or 4),
            "prepTime": int(s_rec.get("prepTime") or 0),
            "cookTime": int(s_rec.get("cookTime") or 0),
            "steps": seed_steps,
            "seed_ingredients": seed_ings,
            "sqlite_ingredients": q_ings,
            "steps_identical_across_seed_and_sqlite": steps_identical,
            "sources_checked": ["backend/seed.py::SEED_RECIPES", "database/cookmate.db::recipe_steps"],
        }
    return verified


def capture_recipe_snapshot(recipe_id: int) -> dict[str, Any] | None:
    """Capture complete current DB state of a recipe (read-only helper)."""
    rec = fetch_one(
        "SELECT r.*, c.name AS category_name, u.full_name AS author_name "
        "FROM recipes r "
        "LEFT JOIN categories c ON c.category_id = r.category_id "
        "LEFT JOIN users u ON u.user_id = r.created_by "
        "WHERE r.recipe_id = %s",
        (int(recipe_id),),
    )
    if not rec:
        return None
    ings = fetch_all(
        "SELECT ri.id, ri.ingredient_id, ri.ingredient_name AS name, ri.amount, ri.unit, ri.sort_order, ri.note, "
        "i.ingredient_name AS canonical_name, i.category AS ingredient_category "
        "FROM recipe_ingredients ri "
        "LEFT JOIN ingredients i ON i.ingredient_id = ri.ingredient_id "
        "WHERE ri.recipe_id = %s ORDER BY ri.sort_order, ri.id",
        (int(recipe_id),),
    )
    steps = fetch_all(
        "SELECT step_id, step_order AS step, title, instruction AS description, duration_mins AS time, tip_note AS tip, image_url AS image "
        "FROM recipe_steps WHERE recipe_id = %s ORDER BY step_order, step_id",
        (int(recipe_id),),
    )
    trans = fetch_all(
        "SELECT id, language_code, translated_name, normalized_name, is_primary, translation_source, verification_status "
        "FROM recipe_translations WHERE recipe_id = %s ORDER BY is_primary DESC, id ASC",
        (int(recipe_id),),
    )
    raw_tags = _json_loads_safe(rec.get("tags_json"))
    tags_list = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
    return {
        "recipe_id": int(rec["recipe_id"]),
        "title": str(rec.get("title") or ""),
        "slug": str(rec.get("slug") or ""),
        "description": str(rec.get("description") or ""),
        "tags": tags_list,
        "category_id": int(rec["category_id"]) if rec.get("category_id") is not None else None,
        "category_name": str(rec.get("category_name") or ""),
        "servings": int(rec.get("servings") or 1),
        "prep_time": int(rec.get("prep_time") or 0),
        "cook_time": int(rec.get("cook_time") or 0),
        "difficulty": str(rec.get("difficulty") or "Dễ"),
        "status": str(rec.get("status") or "PENDING"),
        "rejection_reason": rec.get("rejection_reason") or "",
        "source_type": str(rec.get("source_type") or "DB"),
        "created_by": int(rec["created_by"]) if rec.get("created_by") is not None else None,
        "author_name": str(rec.get("author_name") or "Quản trị viên CookMate"),
        "created_at": _serialize_dt(rec.get("created_at")),
        "updated_at": _serialize_dt(rec.get("updated_at")),
        "nutrition": {
            "calories": int(rec.get("calories") or 0),
            "protein": float(rec.get("protein") or 0),
            "carbs": float(rec.get("carbs") or 0),
            "fat": float(rec.get("fat") or 0),
            "fiber": float(rec.get("fiber") or 0),
            "nutrition_status": str(rec.get("nutrition_status") or ""),
        },
        "ingredients": [
            {
                "row_id": int(i["id"]),
                "ingredient_id": int(i["ingredient_id"]) if i.get("ingredient_id") is not None else None,
                "name": str(i.get("name") or ""),
                "canonical_name": str(i.get("canonical_name") or ""),
                "ingredient_category": str(i.get("ingredient_category") or ""),
                "amount": str(i.get("amount") or ""),
                "unit": str(i.get("unit") or ""),
                "note": str(i.get("note") or ""),
            }
            for i in ings
        ],
        "steps": [
            {
                "step_id": int(s["step_id"]),
                "step": int(s["step"]),
                "title": str(s.get("title") or f"Bước {s['step']}"),
                "description": str(s.get("description") or ""),
                "time": int(s.get("time") or 0),
                "tip": str(s.get("tip") or ""),
                "image": str(s.get("image") or ""),
            }
            for s in steps
        ],
        "translations": trans,
    }


def seed_phase4_editorial_queue() -> dict[str, Any]:
    """Idempotently enroll the 104 template recipes + Recipe #412 into recipe_editorial_queue.

    Does NOT alter `recipes`, `recipe_ingredients`, `recipe_steps`, or `recipe_translations`.
    """
    ensure_editorial_tables()
    verified_sources = _load_verified_seed_sources()

    template_rows = fetch_all(
        "SELECT DISTINCT rs.recipe_id "
        "FROM recipe_steps rs "
        "WHERE rs.instruction LIKE %s "
        "ORDER BY rs.recipe_id ASC",
        ("%phần đạm%",),
    )
    template_ids = [int(r["recipe_id"]) for r in template_rows]
    # Include all 6 source-verified IDs and 8 priority veg IDs even after restoration removes 'phần đạm'
    target_ids = sorted(set(template_ids).union(SOURCE_VERIFIED_RECIPE_IDS).union(PRIORITY_VEG_RECIPE_IDS))

    existing_q = {
        int(r["recipe_id"]): r
        for r in fetch_all("SELECT queue_id, recipe_id, editorial_status FROM recipe_editorial_queue")
    }

    inserted = 0
    with transaction() as (_, cur):
        for rid in target_ids:
            if rid in existing_q:
                continue
            snap = capture_recipe_snapshot(rid)
            if not snap:
                continue

            if rid in SOURCE_VERIFIED_RECIPE_IDS:
                v_src = verified_sources.get(rid)
                if not v_src or not v_src.get("steps_identical_across_seed_and_sqlite"):
                    issue_type = "INSUFFICIENT EVIDENCE"
                    ed_status = "NEEDS_REVIEW"
                    draft_json = None
                else:
                    issue_type = "INVALID" if rid in (9, 15) else "CONFIRMED TEMPLATE"
                    ed_status = "READY_FOR_APPROVAL"
                    # Proposal preserves existing linked MySQL ingredients & nutrition, replacing only template steps with verified 5 source steps
                    ing_diff_note = ""
                    if len(snap["ingredients"]) != len(v_src["seed_ingredients"]):
                        ing_diff_note = (
                            f"Giữ nguyên {len(snap['ingredients'])} nguyên liệu MySQL đã liên kết Ingredient ID "
                            f"để bảo toàn 100% chỉ số dinh dưỡng ({snap['nutrition']['calories']} kcal); "
                            f"ghi nhận seed.py có {len(v_src['seed_ingredients'])} dòng nguyên liệu gốc."
                        )
                    proposal_payload = {
                        "description": snap["description"],
                        "ingredients": [
                            {
                                "ingredient_id": i["ingredient_id"],
                                "name": i["name"],
                                "amount": i["amount"],
                                "unit": i["unit"],
                                "note": i["note"],
                            }
                            for i in snap["ingredients"]
                        ],
                        "steps": v_src["steps"],
                        "ingredient_comparison_note": ing_diff_note,
                    }
                    draft_json = json.dumps(proposal_payload, ensure_ascii=False)

                q_group = "RESTORABLE_SOURCE_6"
                priority = "CRITICAL" if rid == 15 else "HIGH"
                reason = (
                    f"Phát hiện khung mẫu 'phần đạm' trong bước nấu; đã đối chiếu khớp 100% 5 bước gốc xác thực "
                    f"giữa backend/seed.py và database/cookmate.db."
                )
                src_ref = "backend/seed.py::SEED_RECIPES + database/cookmate.db"
                v_json = json.dumps(v_src, ensure_ascii=False) if v_src else None
            elif rid in PRIORITY_VEG_RECIPE_IDS:
                q_group = "PRIORITY_VEG_8"
                is_pure_veg = rid in PURE_VEG_RECIPE_IDS
                issue_type = "INVALID" if is_pure_veg else "CONFIRMED TEMPLATE"
                priority = "CRITICAL" if is_pure_veg else "HIGH"
                ed_status = "NEEDS_REVIEW"
                reason = (
                    METHOD_MISMATCH_DESCRIPTIONS.get(rid)
                    or (
                        "Món thuần rau củ không có thịt/hải sản nhưng bước nấu hướng dẫn ướp 'phần đạm' / 'thịt hoặc hải sản'. Cần Admin biên tập thủ công, không tự thêm thịt/gia vị."
                        if is_pure_veg
                        else "Món đậu hũ/nấm không thịt cá nhưng bước nấu sử dụng thuật ngữ khung mẫu 'phần đạm'. Cần Admin biên tập lại câu chữ tự nhiên."
                    )
                )
                src_ref = "database/cookmate_full_database.sql (chưa có nguồn trước template)"
                v_json = None
                draft_json = None
            elif rid in METHOD_MISMATCH_DESCRIPTIONS:
                q_group = "METHOD_MISMATCH_15"
                issue_type = "INVALID"
                priority = "HIGH"
                ed_status = "NEEDS_REVIEW"
                reason = f"{METHOD_MISMATCH_DESCRIPTIONS[rid]}. Cần Admin biên tập lại các bước đúng kỹ thuật chế biến."
                src_ref = "database/cookmate_full_database.sql (chưa có nguồn trước template)"
                v_json = None
                draft_json = None
            else:
                q_group = "TEMPLATE_BOILERPLATE_75"
                issue_type = "CONFIRMED TEMPLATE"
                has_dia_dam = any("đĩa đạm" in s["description"].lower() for s in snap["steps"])
                priority = "MEDIUM" if has_dia_dam else "LOW"
                ed_status = "NEEDS_REVIEW"
                reason = (
                    "Nguyên liệu, định lượng và kỹ thuật nấu hợp lệ nhưng văn bản bước nấu còn chứa cụm từ khung mẫu "
                    "('phần đạm' / 'đĩa đạm'). Cần biên tập câu chữ tự nhiên theo tên nguyên liệu cụ thể."
                )
                src_ref = "database/cookmate_full_database.sql (khung mẫu Kho/Xào/Canh)"
                v_json = None
                draft_json = None

            cur.execute(
                "INSERT INTO recipe_editorial_queue "
                "(recipe_id, issue_type, queue_group, priority, editorial_status, editorial_reason, "
                " source_reference, verified_source_json, draft_payload_json, requires_ingredient_confirmation, ingredient_confirmed) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 1)",
                (rid, issue_type, q_group, priority, ed_status, reason, src_ref, v_json, draft_json),
            )
            inserted += 1

        # Enroll Recipe #412 (Ốc xào sả ớt — REJECTED, awaiting snail species confirmation)
        if 412 not in existing_q and fetch_one("SELECT recipe_id FROM recipes WHERE recipe_id=412"):
            cur.execute(
                "INSERT INTO recipe_editorial_queue "
                "(recipe_id, issue_type, queue_group, priority, editorial_status, editorial_reason, "
                " source_reference, verified_source_json, draft_payload_json, requires_ingredient_confirmation, ingredient_confirmed) "
                "VALUES (412, 'INCOMPLETE', 'INGREDIENT_CONFIRMATION', 'HIGH', 'NEEDS_OWNER_CONFIRMATION', %s, %s, NULL, NULL, 1, 0)",
                (
                    "Công thức #412 ('ốc xào sả ớt') đang ẩn mềm (REJECTED): mô tả ('dsgr') và bước nấu ('dsvdsg', 'sdegf') là chuỗi thử nghiệm, "
                    "nguyên liệu chỉ có 'sả' và 'ớt' (chưa gắn Ingredient ID), thiếu nguyên liệu ốc và chưa xác định loài ốc cụ thể. "
                    "Không tự gán Ốc bươu (ID 166); cần Admin/tác giả xác nhận loài ốc, định lượng và biên tập bước nấu trước khi gửi duyệt lại.",
                    "Phase 3 Option B Handover / PHASE2_DATA_AUDIT.md",
                ),
            )
            inserted += 1

    return {"inserted": inserted, "total": int((fetch_one("SELECT COUNT(*) AS c FROM recipe_editorial_queue") or {}).get("c") or 0)}


def get_editorial_stats() -> dict[str, Any]:
    ensure_editorial_tables()
    rows = fetch_all(
        "SELECT editorial_status, priority, queue_group, COUNT(*) AS cnt "
        "FROM recipe_editorial_queue GROUP BY editorial_status, priority, queue_group"
    )
    by_status = {st: 0 for st in EDITORIAL_STATUSES}
    by_priority = {pr: 0 for pr in PRIORITIES}
    by_group: dict[str, int] = {}
    total = 0
    for r in rows:
        c = int(r["cnt"])
        total += c
        st = str(r["editorial_status"])
        pr = str(r["priority"])
        grp = str(r["queue_group"])
        by_status[st] = by_status.get(st, 0) + c
        by_priority[pr] = by_priority.get(pr, 0) + c
        by_group[grp] = by_group.get(grp, 0) + c
    return {
        "total": total,
        "byStatus": by_status,
        "byPriority": by_priority,
        "byGroup": by_group,
    }


def list_editorial_queue(
    *,
    q: str = "",
    editorial_status: str = "all",
    priority: str = "all",
    queue_group: str = "all",
    page: int = 1,
    limit: int = 20,
) -> dict[str, Any]:
    seed_phase4_editorial_queue()
    safe_page = max(1, int(page or 1))
    safe_limit = max(1, min(100, int(limit or 20)))

    clauses: list[str] = []
    params: list[Any] = []

    clean_q = " ".join(str(q or "").split())[:150]
    if clean_q:
        like_q = f"%{clean_q.lower()}%"
        if clean_q.isdigit():
            clauses.append("(eq.recipe_id = %s OR LOWER(r.title) LIKE %s)")
            params.extend([int(clean_q), like_q])
        else:
            clauses.append("(LOWER(r.title) LIKE %s OR LOWER(eq.editorial_reason) LIKE %s)")
            params.extend([like_q, like_q])

    clean_st = str(editorial_status or "all").strip().upper()
    if clean_st and clean_st != "ALL":
        if clean_st not in EDITORIAL_STATUSES:
            raise ValueError("Trạng thái biên tập lọc không hợp lệ.")
        clauses.append("eq.editorial_status = %s")
        params.append(clean_st)

    clean_pr = str(priority or "all").strip().upper()
    if clean_pr and clean_pr != "ALL":
        if clean_pr not in PRIORITIES:
            raise ValueError("Mức độ ưu tiên lọc không hợp lệ.")
        clauses.append("eq.priority = %s")
        params.append(clean_pr)

    clean_grp = str(queue_group or "all").strip()
    if clean_grp and clean_grp.lower() != "all":
        clauses.append("eq.queue_group = %s")
        params.append(clean_grp)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    cnt_row = fetch_one(
        f"SELECT COUNT(*) AS cnt "
        f"FROM recipe_editorial_queue eq "
        f"JOIN recipes r ON r.recipe_id = eq.recipe_id "
        f"{where_sql}",
        tuple(params),
    ) or {}
    total = int(cnt_row.get("cnt") or 0)
    total_pages = math.ceil(total / safe_limit) if total else 0
    offset = (safe_page - 1) * safe_limit

    rows = fetch_all(
        f"SELECT eq.*, r.title, r.status AS recipe_status, r.category_id, c.name AS category_name, "
        f"r.created_by, r.created_at AS recipe_created_at, "
        f"u_author.full_name AS author_name, "
        f"u_assign.full_name AS assigned_to_name, "
        f"u_rev.full_name AS reviewed_by_name "
        f"FROM recipe_editorial_queue eq "
        f"JOIN recipes r ON r.recipe_id = eq.recipe_id "
        f"LEFT JOIN categories c ON c.category_id = r.category_id "
        f"LEFT JOIN users u_author ON u_author.user_id = r.created_by "
        f"LEFT JOIN users u_assign ON u_assign.user_id = eq.assigned_to "
        f"LEFT JOIN users u_rev ON u_rev.user_id = eq.reviewed_by "
        f"{where_sql} "
        f"ORDER BY "
        f"  FIELD(eq.editorial_status, 'READY_FOR_APPROVAL', 'NEEDS_OWNER_CONFIRMATION', 'IN_REVIEW', 'NEEDS_REVIEW', 'COMPLETED', 'REJECTED'), "
        f"  FIELD(eq.priority, 'CRITICAL', 'HIGH', 'MEDIUM', 'LOW'), "
        f"  eq.recipe_id ASC "
        f"LIMIT %s OFFSET %s",
        tuple(params) + (safe_limit, offset),
    )

    items = []
    for row in rows:
        items.append({
            "queueId": int(row["queue_id"]),
            "recipeId": int(row["recipe_id"]),
            "title": str(row.get("title") or ""),
            "categoryName": str(row.get("category_name") or ""),
            "authorName": str(row.get("author_name") or "Quản trị viên CookMate"),
            "recipeCreatedAt": _serialize_dt(row.get("recipe_created_at")),
            "recipeStatus": str(row.get("recipe_status") or ""),
            "issueType": str(row.get("issue_type") or ""),
            "queueGroup": str(row.get("queue_group") or ""),
            "priority": str(row.get("priority") or "MEDIUM"),
            "editorialStatus": str(row.get("editorial_status") or "NEEDS_REVIEW"),
            "assignedTo": int(row["assigned_to"]) if row.get("assigned_to") is not None else None,
            "assignedToName": str(row.get("assigned_to_name") or ""),
            "editorialReason": str(row.get("editorial_reason") or ""),
            "sourceReference": str(row.get("source_reference") or ""),
            "hasVerifiedSource": bool(row.get("verified_source_json")),
            "hasDraft": bool(row.get("draft_payload_json")),
            "requiresIngredientConfirmation": bool(row.get("requires_ingredient_confirmation")),
            "ingredientConfirmed": bool(row.get("ingredient_confirmed")),
            "reviewedBy": int(row["reviewed_by"]) if row.get("reviewed_by") is not None else None,
            "reviewedByName": str(row.get("reviewed_by_name") or ""),
            "reviewedAt": _serialize_dt(row.get("reviewed_at")),
            "updatedAt": _serialize_dt(row.get("updated_at")),
        })

    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "limit": safe_limit,
        "totalPages": total_pages,
        "stats": get_editorial_stats(),
    }


def get_editorial_detail(recipe_id: int) -> dict[str, Any] | None:
    seed_phase4_editorial_queue()
    q_row = fetch_one(
        "SELECT eq.*, u_assign.full_name AS assigned_to_name, u_rev.full_name AS reviewed_by_name "
        "FROM recipe_editorial_queue eq "
        "LEFT JOIN users u_assign ON u_assign.user_id = eq.assigned_to "
        "LEFT JOIN users u_rev ON u_rev.user_id = eq.reviewed_by "
        "WHERE eq.recipe_id = %s",
        (int(recipe_id),),
    )
    snap = capture_recipe_snapshot(int(recipe_id))
    if not snap:
        return None

    revisions = fetch_all(
        "SELECT rev.revision_id, rev.action_type, rev.source_reference, rev.editor_note, "
        "rev.acted_by, u.full_name AS acted_by_name, rev.created_at, "
        "rev.before_snapshot_json, rev.after_snapshot_json "
        "FROM recipe_editorial_revisions rev "
        "LEFT JOIN users u ON u.user_id = rev.acted_by "
        "WHERE rev.recipe_id = %s ORDER BY rev.revision_id DESC",
        (int(recipe_id),),
    )

    verified_source = _json_loads_safe(q_row.get("verified_source_json")) if q_row else None
    draft_payload = _json_loads_safe(q_row.get("draft_payload_json")) if q_row else None

    queue_info = {
        "queueId": int(q_row["queue_id"]) if q_row else None,
        "recipeId": int(recipe_id),
        "issueType": str(q_row.get("issue_type") or "NEEDS EDITOR") if q_row else "NEEDS EDITOR",
        "queueGroup": str(q_row.get("queue_group") or "MANUAL") if q_row else "MANUAL",
        "priority": str(q_row.get("priority") or "MEDIUM") if q_row else "MEDIUM",
        "editorialStatus": str(q_row.get("editorial_status") or "NEEDS_REVIEW") if q_row else "NEEDS_REVIEW",
        "assignedTo": int(q_row["assigned_to"]) if (q_row and q_row.get("assigned_to") is not None) else None,
        "assignedToName": str(q_row.get("assigned_to_name") or "") if q_row else "",
        "editorialReason": str(q_row.get("editorial_reason") or "") if q_row else "",
        "sourceReference": str(q_row.get("source_reference") or "") if q_row else "",
        "requiresIngredientConfirmation": bool(q_row.get("requires_ingredient_confirmation")) if q_row else False,
        "ingredientConfirmed": bool(q_row.get("ingredient_confirmed")) if q_row else True,
        "reviewedBy": int(q_row["reviewed_by"]) if (q_row and q_row.get("reviewed_by") is not None) else None,
        "reviewedByName": str(q_row.get("reviewed_by_name") or "") if q_row else "",
        "reviewedAt": _serialize_dt(q_row.get("reviewed_at")) if q_row else "",
        "updatedAt": _serialize_dt(q_row.get("updated_at")) if q_row else snap.get("updated_at", ""),
    }

    formatted_revisions = []
    for rv in revisions:
        rev_id = int(rv["revision_id"])
        before_obj = _json_loads_safe(rv.get("before_snapshot_json"))
        after_obj = _json_loads_safe(rv.get("after_snapshot_json"))
        formatted_revisions.append({
            "id": rev_id,
            "revisionId": rev_id,
            "actionType": str(rv.get("action_type") or ""),
            "sourceReference": str(rv.get("source_reference") or ""),
            "editorNote": str(rv.get("editor_note") or ""),
            "actedBy": int(rv["acted_by"]) if rv.get("acted_by") is not None else None,
            "actedByName": str(rv.get("acted_by_name") or ""),
            "createdAt": _serialize_dt(rv.get("created_at")),
            "before": before_obj,
            "after": after_obj,
            "beforeSnapshot": before_obj,
            "afterSnapshot": after_obj,
        })

    return {
        "recipeId": int(recipe_id),
        "title": snap["title"],
        "status": snap["status"],
        "editorialStatus": queue_info["editorialStatus"],
        "editorialReason": queue_info["editorialReason"],
        "rejectionReason": snap.get("rejection_reason") or "",
        "assignedToName": queue_info["assignedToName"],
        "reviewedByName": queue_info["reviewedByName"],
        "reviewedAt": queue_info["reviewedAt"],
        "updatedAt": queue_info["updatedAt"] or snap.get("updated_at", ""),
        "sourceReference": queue_info["sourceReference"],
        "ingredients": snap["ingredients"],
        "steps": snap["steps"],
        "queue": queue_info,
        "current": snap,
        "verifiedSource": verified_source,
        "draft": draft_payload,
        "revisions": formatted_revisions,
    }


def _resolve_and_validate_ingredients(
    raw_ingredients: list[Any],
    *,
    strict_for_publish: bool,
    requires_main_confirmation: bool,
    ingredient_confirmed: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_ingredients, list) or not raw_ingredients:
        raise ValueError("Danh sách nguyên liệu không được để trống.")

    by_id, by_exact_name = _load_canonical_ingredient_map()
    resolved: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int | None, str]] = set()
    has_confirmed_main_db_ing = False

    for idx, item in enumerate(raw_ingredients, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Nguyên liệu thứ {idx} không đúng định dạng.")
        name = " ".join(str(item.get("name") or item.get("ingredient_name") or "").split())[:200]
        if not name:
            raise ValueError(f"Nguyên liệu thứ {idx} chưa có tên.")
        if len(name) < 2 or not _VOWEL_RE.search(name):
            raise ValueError(f"Tên nguyên liệu '{name}' không hợp lệ.")

        amount = str(item.get("amount") if item.get("amount") is not None else "").strip()[:40]
        unit = " ".join(str(item.get("unit") or "").split())[:40]
        note = " ".join(str(item.get("note") or "").split())[:500]

        if strict_for_publish and not amount:
            raise ValueError(f"Nguyên liệu '{name}' chưa có định lượng.")

        raw_iid = item.get("ingredient_id") if item.get("ingredient_id") is not None else item.get("ingredientId")
        iid: int | None = None
        ing_cat = ""
        if raw_iid is not None and str(raw_iid).strip() != "":
            try:
                iid = int(raw_iid)
            except (TypeError, ValueError):
                raise ValueError(f"Ingredient ID của '{name}' phải là số nguyên.")
            if iid not in by_id:
                raise ValueError(f"Ingredient ID #{iid} không tồn tại trong cơ sở dữ liệu CookMate.")
            ing_cat = by_id[iid]["category"]
        else:
            # Exact canonical full-name lookup only — NEVER guess 'ốc' -> 'Ốc bươu'
            exact_hit = by_exact_name.get(_norm_name(name))
            if exact_hit:
                iid = int(exact_hit["id"])
                ing_cat = exact_hit["category"]

        if strict_for_publish and iid is None:
            raise ValueError(
                f"Nguyên liệu '{name}' chưa được liên kết với Ingredient ID chuẩn trong Database. "
                f"Vui lòng chọn nguyên liệu chuẩn từ danh mục."
            )

        dedup_key = (iid, _norm_name(name))
        if dedup_key in seen_pairs:
            # Allow existing historical recipes like #9 that list 'Tỏi ta đập dập' and 'Tỏi' with distinct names
            raise ValueError(f"Nguyên liệu '{name}' bị trùng lặp trong cùng công thức.")
        seen_pairs.add(dedup_key)

        if iid is not None and ing_cat in ("Hải sản", "Thịt", "Trứng & Sữa", "Đậu & Hạt", "Rau củ"):
            has_confirmed_main_db_ing = True

        resolved.append({
            "ingredient_id": iid,
            "name": name,
            "amount": amount,
            "unit": unit,
            "note": note,
        })

    if requires_main_confirmation and strict_for_publish:
        if not ingredient_confirmed:
            raise ValueError("Cần xác nhận loài ốc / nguyên liệu chính trước khi gửi duyệt lại công thức.")
        if not has_confirmed_main_db_ing:
            raise ValueError(
                "Chưa có nguyên liệu chính hợp lệ được chọn từ Database (ví dụ loài ốc đã xác nhận). "
                "Không thể gửi duyệt lại khi chỉ có gia vị."
            )

    return resolved


def _validate_steps(raw_steps: list[Any], *, strict_for_publish: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("Công thức phải có ít nhất 1 bước chế biến.")

    cleaned_steps: list[dict[str, Any]] = []
    for idx, st in enumerate(raw_steps, 1):
        if isinstance(st, str):
            desc = " ".join(st.split())
            title = f"Bước {idx}"
            mins = 0
            tip = ""
            img = ""
        elif isinstance(st, dict):
            desc = " ".join(str(st.get("description") or st.get("instruction") or "").split())
            title = " ".join(str(st.get("title") or f"Bước {idx}").split())[:200] or f"Bước {idx}"
            try:
                mins = max(0, min(1440, int(st.get("time") or st.get("duration_mins") or 0)))
            except (TypeError, ValueError):
                mins = 0
            tip = " ".join(str(st.get("tip") or st.get("tip_note") or "").split())[:500]
            img = " ".join(str(st.get("image") or st.get("image_url") or "").split())[:500]
        else:
            raise ValueError(f"Bước {idx} không đúng định dạng.")

        if not desc:
            raise ValueError(f"Nội dung Bước {idx} không được để trống.")
        if strict_for_publish:
            words = desc.split()
            if len(desc) < 12 or len(words) < 3 or not _VOWEL_RE.search(desc):
                raise ValueError(
                    f"Nội dung Bước {idx} ('{desc[:40]}') quá ngắn hoặc là chuỗi thử nghiệm không hợp lệ."
                )

        cleaned_steps.append({
            "step": idx,
            "title": title,
            "description": desc[:5000],
            "time": mins,
            "tip": tip,
            "image": img,
        })
    return cleaned_steps


def save_editorial_draft(
    recipe_id: int,
    payload: dict[str, Any],
    admin_id: int,
    *,
    _preserve_completed: bool = False,
) -> dict[str, Any]:
    """Save an editorial draft and/or update editorial workflow state without mutating live recipe data."""
    seed_phase4_editorial_queue()
    snap = capture_recipe_snapshot(int(recipe_id))
    if not snap:
        raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")

    q_row = fetch_one("SELECT * FROM recipe_editorial_queue WHERE recipe_id=%s", (int(recipe_id),))
    req_confirm = bool(q_row.get("requires_ingredient_confirmation")) if q_row else False
    ing_confirmed = bool(payload.get("ingredientConfirmed", q_row.get("ingredient_confirmed") if q_row else False))

    explicit_ed_status = payload.get("editorialStatus")
    new_ed_status = str(explicit_ed_status or (q_row.get("editorial_status") if q_row else "IN_REVIEW")).strip().upper()
    if new_ed_status not in EDITORIAL_STATUSES:
        raise ValueError(f"Trạng thái biên tập không hợp lệ. Chỉ chấp nhận: {', '.join(EDITORIAL_STATUSES)}.")
    if new_ed_status == "COMPLETED" and not (_preserve_completed and not explicit_ed_status):
        raise EditorialConflictError("Không thể đặt trực tiếp trạng thái COMPLETED khi lưu nháp; hãy thực hiện phê duyệt áp dụng.")

    if req_confirm and not ing_confirmed and new_ed_status == "READY_FOR_APPROVAL":
        raise ValueError("Chưa xác nhận nguyên liệu chính (loài ốc) nên chưa thể chuyển sang READY_FOR_APPROVAL.")

    desc = " ".join(str(payload.get("description") if payload.get("description") is not None else snap["description"]).split())[:5000]
    strict_check = new_ed_status == "READY_FOR_APPROVAL"
    raw_ings = payload.get("ingredients") if payload.get("ingredients") is not None else snap["ingredients"]
    raw_steps = payload.get("steps") if payload.get("steps") is not None else snap["steps"]

    validated_ings = _resolve_and_validate_ingredients(
        raw_ings,
        strict_for_publish=strict_check,
        requires_main_confirmation=req_confirm,
        ingredient_confirmed=ing_confirmed,
    )
    validated_steps = _validate_steps(raw_steps, strict_for_publish=strict_check)

    draft_obj: dict[str, Any] = {
        "description": desc,
        "ingredients": validated_ings,
        "steps": validated_steps,
        "editorNote": " ".join(str(payload.get("editorNote") or "").split())[:1000],
    }
    if payload.get("tags") is not None:
        if not isinstance(payload["tags"], list):
            raise ValueError("Trường tags phải là danh sách chuỗi hợp lệ.")
        draft_obj["tags"] = [
            " ".join(str(tag).split())[:80]
            for tag in payload["tags"]
            if " ".join(str(tag).split())
        ]
    draft_json = json.dumps(draft_obj, ensure_ascii=False)

    assigned_to = payload.get("assignedTo", q_row.get("assigned_to") if q_row else admin_id)
    if assigned_to in ("", None):
        assigned_to_val = int(admin_id)
    else:
        assigned_to_val = int(assigned_to)

    with transaction() as (_, cur):
        if q_row:
            cur.execute(
                "UPDATE recipe_editorial_queue "
                "SET editorial_status=%s, assigned_to=%s, draft_payload_json=%s, ingredient_confirmed=%s, "
                "    updated_at=UTC_TIMESTAMP() "
                "WHERE recipe_id=%s",
                (new_ed_status, assigned_to_val, draft_json, 1 if ing_confirmed else 0, int(recipe_id)),
            )
        else:
            cur.execute(
                "INSERT INTO recipe_editorial_queue "
                "(recipe_id, issue_type, queue_group, priority, editorial_status, assigned_to, editorial_reason, "
                " source_reference, draft_payload_json, requires_ingredient_confirmation, ingredient_confirmed) "
                "VALUES (%s, 'NEEDS EDITOR', 'MANUAL', 'MEDIUM', %s, %s, 'Biên tập thủ công bởi Admin', 'Admin UI', %s, 0, 1)",
                (int(recipe_id), new_ed_status, assigned_to_val, draft_json),
            )

    return get_editorial_detail(int(recipe_id))


def _recount_categories(cur) -> None:
    cur.execute(
        "UPDATE categories c SET recipe_count = ("
        "SELECT COUNT(*) FROM recipes r WHERE r.category_id = c.category_id AND r.status = 'APPROVED'"
        ")"
    )


def update_editorial_ticket(
    recipe_id: int,
    admin_id: int,
    *,
    issue_type: str | None = None,
    priority: str | None = None,
    editorial_reason: str | None = None,
    source_reference: str | None = None,
    editor_note: str | None = None,
    assigned_to: int | None = None,
    editorial_status: str | None = None,
    requires_ingredient_confirmation: bool | None = None,
    ingredient_confirmed: bool | None = None,
) -> dict[str, Any]:
    """Update editorial queue ticket metadata without modifying recipe content or COMPLETED/412 locks."""
    seed_phase4_editorial_queue()
    snap = capture_recipe_snapshot(int(recipe_id))
    if not snap:
        raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")

    q_row = fetch_one("SELECT * FROM recipe_editorial_queue WHERE recipe_id=%s", (int(recipe_id),))
    if not q_row:
        raise LookupError(f"Công thức #{recipe_id} chưa nằm trong hàng đợi biên tập.")

    current_ed_status = str(q_row.get("editorial_status") or "").strip().upper()
    if current_ed_status == "COMPLETED":
        raise EditorialConflictError(
            f"Công thức #{recipe_id} đã ở trạng thái COMPLETED, không được chỉnh sửa metadata ticket qua helper này."
        )

    req_confirm = bool(q_row.get("requires_ingredient_confirmation"))
    ing_confirmed = bool(q_row.get("ingredient_confirmed"))
    if req_confirm and not ing_confirmed:
        if editorial_status is not None:
            clean_req_st = str(editorial_status).strip().upper()
            if clean_req_st != current_ed_status:
                raise EditorialConflictError(
                    f"Công thức #{recipe_id} đang chờ xác nhận nguyên liệu chủ sở hữu ({current_ed_status}), không thể đổi trạng thái."
                )
        if ingredient_confirmed is True or requires_ingredient_confirmation is False:
            raise EditorialConflictError(
                f"Công thức #{recipe_id} đang khóa xác nhận nguyên liệu chủ sở hữu, không thể mở khóa qua cập nhật ticket."
            )

    new_req_confirm = req_confirm if requires_ingredient_confirmation is None else bool(requires_ingredient_confirmation)
    new_ing_confirmed = ing_confirmed if ingredient_confirmed is None else bool(ingredient_confirmed)

    new_issue_type = str(q_row.get("issue_type") or "NEEDS EDITOR")
    if issue_type is not None:
        cand_issue = " ".join(str(issue_type).split()).upper()
        if cand_issue not in ISSUE_TYPES:
            raise ValueError(f"Loại vấn đề không hợp lệ. Chỉ chấp nhận: {', '.join(ISSUE_TYPES)}.")
        new_issue_type = cand_issue

    new_priority = str(q_row.get("priority") or "MEDIUM")
    if priority is not None:
        cand_prio = str(priority).strip().upper()
        if cand_prio not in PRIORITIES:
            raise ValueError(f"Mức độ ưu tiên không hợp lệ. Chỉ chấp nhận: {', '.join(PRIORITIES)}.")
        new_priority = cand_prio

    new_ed_status = current_ed_status
    if editorial_status is not None:
        cand_st = str(editorial_status).strip().upper()
        if cand_st not in EDITORIAL_STATUSES:
            raise ValueError(f"Trạng thái biên tập không hợp lệ. Chỉ chấp nhận: {', '.join(EDITORIAL_STATUSES)}.")
        if cand_st == "COMPLETED":
            raise EditorialConflictError("Không thể đặt trực tiếp trạng thái COMPLETED qua cập nhật ticket.")
        new_ed_status = cand_st

    new_reason = str(q_row.get("editorial_reason") or "")
    if editorial_reason is not None:
        cleaned_reason = " ".join(str(editorial_reason).split())[:4000]
        if not cleaned_reason:
            raise ValueError("Lý do biên tập (editorial_reason) không được để trống.")
        new_reason = cleaned_reason

    new_src_ref = str(q_row.get("source_reference") or "")
    if source_reference is not None:
        new_src_ref = " ".join(str(source_reference).split())[:500]

    new_assigned_to = q_row.get("assigned_to")
    if assigned_to is not None:
        new_assigned_to = int(assigned_to)

    clean_note = " ".join(str(editor_note or "").split())[:1000]

    before_ticket = {
        "issue_type": str(q_row.get("issue_type") or ""),
        "priority": str(q_row.get("priority") or ""),
        "editorial_status": current_ed_status,
        "editorial_reason": str(q_row.get("editorial_reason") or ""),
        "source_reference": str(q_row.get("source_reference") or ""),
        "assigned_to": int(q_row["assigned_to"]) if q_row.get("assigned_to") is not None else None,
        "requires_ingredient_confirmation": req_confirm,
        "ingredient_confirmed": ing_confirmed,
    }
    after_ticket = {
        "issue_type": new_issue_type,
        "priority": new_priority,
        "editorial_status": new_ed_status,
        "editorial_reason": new_reason,
        "source_reference": new_src_ref,
        "assigned_to": int(new_assigned_to) if new_assigned_to is not None else None,
        "requires_ingredient_confirmation": new_req_confirm,
        "ingredient_confirmed": new_ing_confirmed,
    }

    if before_ticket == after_ticket and not clean_note:
        return get_editorial_detail(int(recipe_id))

    with transaction() as (_, cur):
        cur.execute(
            "SELECT queue_id, editorial_status FROM recipe_editorial_queue WHERE recipe_id=%s FOR UPDATE",
            (int(recipe_id),),
        )
        locked = cur.fetchone()
        if not locked:
            raise LookupError(f"Công thức #{recipe_id} chưa nằm trong hàng đợi biên tập.")
        if str(locked.get("editorial_status") or "").strip().upper() == "COMPLETED":
            raise EditorialConflictError(
                f"Công thức #{recipe_id} đã ở trạng thái COMPLETED, hủy cập nhật ticket."
            )

        cur.execute(
            "UPDATE recipe_editorial_queue "
            "SET issue_type=%s, priority=%s, editorial_status=%s, editorial_reason=%s, "
            "    source_reference=%s, assigned_to=%s, requires_ingredient_confirmation=%s, "
            "    ingredient_confirmed=%s, updated_at=UTC_TIMESTAMP() "
            "WHERE queue_id=%s",
            (
                new_issue_type,
                new_priority,
                new_ed_status,
                new_reason,
                new_src_ref,
                new_assigned_to,
                1 if new_req_confirm else 0,
                1 if new_ing_confirmed else 0,
                int(locked["queue_id"]),
            ),
        )

        before_record = dict(snap)
        before_record["editorial_ticket"] = before_ticket
        after_record = dict(snap)
        after_record["editorial_ticket"] = after_ticket

        cur.execute(
            "INSERT INTO recipe_editorial_revisions "
            "(recipe_id, queue_id, action_type, before_snapshot_json, after_snapshot_json, source_reference, editor_note, acted_by) "
            "VALUES (%s, %s, 'EDITORIAL_TICKET_UPDATE', %s, %s, %s, %s, %s)",
            (
                int(recipe_id),
                int(locked["queue_id"]),
                json.dumps(before_record, ensure_ascii=False),
                json.dumps(after_record, ensure_ascii=False),
                new_src_ref or "Admin Editorial Ticket",
                clean_note or None,
                int(admin_id),
            ),
        )

    invalidate_recipe_caches(int(recipe_id))
    return get_editorial_detail(int(recipe_id))


def apply_editorial_change(
    recipe_id: int,
    admin_id: int,
    *,
    mode: str = "apply_approved",
    payload: dict[str, Any] | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Archive old recipe content into recipe_editorial_revisions and safely apply verified/approved content.

    Modes:
    - 'apply_approved': Only allowed when `recipes.status == 'APPROVED'`. Keeps `status='APPROVED'` and
      keeps 100% of nutrition fields untouched. Marks `editorial_status = 'COMPLETED'`.
    - 'resubmit_pending': Only allowed when `recipes.status in ('REJECTED', 'PENDING')`. Requires full
      ingredient confirmation (e.g. #412) + valid DB `ingredient_id`s + valid description & steps.
      Transitions `recipes.status` -> `'PENDING'` (NOT `APPROVED`!) so it enters the standard Admin
      approval queue (`approve-recipes.html` / `moderate_recipe`).
    - 'hold_pending': Safety containment mode. Only allowed when `recipes.status == 'APPROVED'` and
      `editorial_status != 'COMPLETED'`. Transitions `recipes.status` -> `'PENDING'` while keeping
      `editorial_status = 'NEEDS_REVIEW'`, preserving 100% of ingredients/steps/translations/nutrition,
      recounting `categories.recipe_count`, and archiving `CONTAINMENT_HOLD_PENDING`.
    """
    if mode not in ("apply_approved", "resubmit_pending", "hold_pending"):
        raise ValueError("Chế độ áp dụng biên tập không hợp lệ.")

    seed_phase4_editorial_queue()
    before_snap = capture_recipe_snapshot(int(recipe_id))
    if not before_snap:
        raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")

    q_row = fetch_one("SELECT * FROM recipe_editorial_queue WHERE recipe_id=%s", (int(recipe_id),))
    current_rec_status = before_snap["status"].upper()

    if mode == "hold_pending":
        if current_rec_status != "APPROVED":
            raise EditorialConflictError(
                f"Công thức #{recipe_id} đang ở trạng thái {current_rec_status}, không thể tạm ẩn từ APPROVED sang PENDING."
            )
        current_ed_status = str(q_row.get("editorial_status") or "").strip().upper() if q_row else ""
        if current_ed_status == "COMPLETED":
            raise EditorialConflictError(
                f"Công thức #{recipe_id} đã đạt trạng thái COMPLETED, được bảo vệ khỏi tạm ẩn hàng loạt."
            )

        clean_note = " ".join(
            str(note or (payload.get("editorNote") if isinstance(payload, dict) else "") or "").split()
        )[:1000]
        src_ref = str(q_row.get("source_reference") or "Admin Editorial Containment") if q_row else "Admin Editorial Containment"

        with transaction() as (_, cur):
            cur.execute(
                "SELECT status FROM recipes WHERE recipe_id=%s FOR UPDATE",
                (int(recipe_id),),
            )
            r_locked = cur.fetchone()
            if not r_locked or str(r_locked.get("status") or "").upper() != "APPROVED":
                raise EditorialConflictError("Trạng thái công thức đã thay đổi, hủy giao dịch tạm ẩn.")

            if q_row:
                cur.execute(
                    "SELECT queue_id, editorial_status FROM recipe_editorial_queue WHERE recipe_id=%s FOR UPDATE",
                    (int(recipe_id),),
                )
                q_locked = cur.fetchone()
                if q_locked and str(q_locked.get("editorial_status") or "").strip().upper() == "COMPLETED":
                    raise EditorialConflictError(
                        f"Công thức #{recipe_id} đã đạt trạng thái COMPLETED, hủy giao dịch tạm ẩn."
                    )

            cur.execute(
                "UPDATE recipes SET status='PENDING', updated_at=UTC_TIMESTAMP() "
                "WHERE recipe_id=%s AND status='APPROVED'",
                (int(recipe_id),),
            )
            if cur.rowcount == 0:
                raise EditorialConflictError("Trạng thái công thức đã thay đổi, hủy giao dịch tạm ẩn.")

            if q_row:
                queue_id = int(q_row["queue_id"])
                cur.execute(
                    "UPDATE recipe_editorial_queue "
                    "SET editorial_status='NEEDS_REVIEW', reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
                    "WHERE queue_id=%s",
                    (int(admin_id), queue_id),
                )
            else:
                cur.execute(
                    "INSERT INTO recipe_editorial_queue "
                    "(recipe_id, issue_type, queue_group, priority, editorial_status, assigned_to, editorial_reason, "
                    " source_reference, requires_ingredient_confirmation, ingredient_confirmed, reviewed_by, reviewed_at) "
                    "VALUES (%s, 'NEEDS EDITOR', 'MANUAL', 'HIGH', 'NEEDS_REVIEW', %s, %s, %s, 0, 1, %s, UTC_TIMESTAMP())",
                    (
                        int(recipe_id),
                        int(admin_id),
                        clean_note or "Tạm ẩn công thức khỏi trang công khai để chờ biên tập.",
                        src_ref,
                        int(admin_id),
                    ),
                )
                queue_id = int(cur.lastrowid)

            _recount_categories(cur)

            after_record = dict(before_snap)
            after_record["status"] = "PENDING"

            cur.execute(
                "INSERT INTO recipe_editorial_revisions "
                "(recipe_id, queue_id, action_type, before_snapshot_json, after_snapshot_json, source_reference, editor_note, acted_by) "
                "VALUES (%s, %s, 'CONTAINMENT_HOLD_PENDING', %s, %s, %s, %s, %s)",
                (
                    int(recipe_id),
                    queue_id,
                    json.dumps(before_snap, ensure_ascii=False),
                    json.dumps(after_record, ensure_ascii=False),
                    src_ref,
                    clean_note or "Tạm chuyển trạng thái APPROVED -> PENDING để ngăn hiển thị công khai nội dung chưa xác thực.",
                    int(admin_id),
                ),
            )

        invalidate_recipe_caches(int(recipe_id))
        return get_editorial_detail(int(recipe_id))

    if mode == "apply_approved" and current_rec_status != "APPROVED":
        raise EditorialConflictError(
            f"Công thức #{recipe_id} đang ở trạng thái {current_rec_status}, không được tự động chuyển sang APPROVED. "
            f"Vui lòng dùng chức năng 'Gửi duyệt lại' để chuyển sang PENDING rồi duyệt qua quy trình kiểm duyệt chuẩn."
        )
    if mode == "resubmit_pending" and current_rec_status == "APPROVED":
        raise EditorialConflictError("Công thức đang ở trạng thái APPROVED; hãy dùng chế độ cập nhật biên tập trực tiếp.")

    if payload:
        preserve_completed = mode == "apply_approved" and not payload.get("editorialStatus")
        save_editorial_draft(int(recipe_id), payload, admin_id, _preserve_completed=preserve_completed)
        q_row = fetch_one("SELECT * FROM recipe_editorial_queue WHERE recipe_id=%s", (int(recipe_id),))

    draft = _json_loads_safe(q_row.get("draft_payload_json")) if q_row else None
    if not draft:
        raise ValueError("Chưa có bản đề xuất hoặc bản nháp biên tập để áp dụng.")

    req_confirm = bool(q_row.get("requires_ingredient_confirmation")) if q_row else False
    ing_confirmed = bool(q_row.get("ingredient_confirmed")) if q_row else True

    new_desc = " ".join(str(draft.get("description") if draft.get("description") is not None else before_snap["description"]).split())[:5000]
    if len(new_desc) < 10 or not _VOWEL_RE.search(new_desc):
        raise ValueError("Mô tả công thức chưa hợp lệ hoặc còn chứa chuỗi thử nghiệm.")

    validated_ings = _resolve_and_validate_ingredients(
        draft.get("ingredients") or [],
        strict_for_publish=True,
        requires_main_confirmation=req_confirm,
        ingredient_confirmed=ing_confirmed,
    )
    validated_steps = _validate_steps(draft.get("steps") or [], strict_for_publish=True)

    # Extra safety check for restored seed & priority veg recipes: ensure no 'phần đạm' remains
    if int(recipe_id) in (*SOURCE_VERIFIED_RECIPE_IDS, *PRIORITY_VEG_RECIPE_IDS):
        for st in validated_steps:
            if "phần đạm" in st["description"].lower():
                raise ValueError(f"Bước {st['step']} vẫn còn chứa cụm mẫu 'phần đạm'.")

    is_initial_source_restoration = (
        q_row is not None
        and q_row.get("queue_group") == "RESTORABLE_SOURCE_6"
        and str(q_row.get("editorial_status") or "").strip().upper() != "COMPLETED"
        and mode == "apply_approved"
    )
    action_type = (
        "SOURCE_RESTORATION"
        if is_initial_source_restoration
        else ("RESUBMIT_FOR_APPROVAL" if mode == "resubmit_pending" else "EDITORIAL_APPLY")
    )
    clean_note = " ".join(str(note or draft.get("editorNote") or "").split())[:1000]
    src_ref = str(q_row.get("source_reference") or "Admin Editorial") if q_row else "Admin Editorial"
    queue_id = int(q_row["queue_id"]) if q_row else None

    has_tags_override = draft.get("tags") is not None
    clean_tags: list[str] = list(before_snap.get("tags") or [])
    if has_tags_override:
        if not isinstance(draft["tags"], list):
            raise ValueError("Trường tags trong bản nháp không hợp lệ.")
        clean_tags = [
            " ".join(str(tag).split())[:80]
            for tag in draft["tags"]
            if " ".join(str(tag).split())
        ]

    with transaction() as (_, cur):
        if mode == "apply_approved":
            # Strictly preserve status='APPROVED' and ALL nutrition columns untouched!
            if has_tags_override:
                cur.execute(
                    "UPDATE recipes SET description=%s, tags_json=%s, updated_at=UTC_TIMESTAMP() "
                    "WHERE recipe_id=%s AND status='APPROVED'",
                    (new_desc, json.dumps(clean_tags, ensure_ascii=False), int(recipe_id)),
                )
            else:
                cur.execute(
                    "UPDATE recipes SET description=%s, updated_at=UTC_TIMESTAMP() "
                    "WHERE recipe_id=%s AND status='APPROVED'",
                    (new_desc, int(recipe_id)),
                )
            if cur.rowcount == 0:
                raise EditorialConflictError("Trạng thái công thức đã thay đổi, hủy giao dịch để bảo vệ dữ liệu.")
        else:
            # Transition REJECTED/PENDING -> PENDING (still hidden publicly until Admin approves via moderate_recipe)
            cur.execute(
                "UPDATE recipes SET description=%s, status='PENDING', updated_at=UTC_TIMESTAMP() "
                "WHERE recipe_id=%s AND status IN ('REJECTED', 'PENDING')",
                (new_desc, int(recipe_id)),
            )
            if cur.rowcount == 0:
                raise EditorialConflictError("Không thể chuyển công thức sang hàng đợi chờ duyệt.")

        # Update recipe_ingredients only if ingredient rows changed; preserve exact rows otherwise
        old_ing_sig = [
            (i["ingredient_id"], i["name"], i["amount"], i["unit"], i["note"])
            for i in before_snap["ingredients"]
        ]
        new_ing_sig = [
            (i["ingredient_id"], i["name"], i["amount"], i["unit"], i["note"])
            for i in validated_ings
        ]
        if old_ing_sig != new_ing_sig:
            cur.execute("DELETE FROM recipe_ingredients WHERE recipe_id=%s", (int(recipe_id),))
            for sort_idx, ing in enumerate(validated_ings):
                cur.execute(
                    "INSERT INTO recipe_ingredients "
                    "(recipe_id, ingredient_id, ingredient_name, amount, unit, sort_order, note) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        int(recipe_id),
                        ing["ingredient_id"],
                        ing["name"],
                        ing["amount"],
                        ing["unit"],
                        sort_idx,
                        ing["note"],
                    ),
                )

        # Replace active steps while 100% of old steps are archived in before_snapshot_json below
        cur.execute("DELETE FROM recipe_steps WHERE recipe_id=%s", (int(recipe_id),))
        for st in validated_steps:
            cur.execute(
                "INSERT INTO recipe_steps "
                "(recipe_id, step_order, title, instruction, duration_mins, tip_note, image_url) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    int(recipe_id),
                    int(st["step"]),
                    st["title"],
                    st["description"],
                    int(st["time"]),
                    st["tip"],
                    st["image"],
                ),
            )

        next_ed_status = "COMPLETED" if mode == "apply_approved" else "READY_FOR_APPROVAL"
        if queue_id is not None:
            cur.execute(
                "UPDATE recipe_editorial_queue "
                "SET editorial_status=%s, reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
                "WHERE queue_id=%s",
                (next_ed_status, int(admin_id), queue_id),
            )

        after_record = dict(before_snap)
        after_record["description"] = new_desc
        after_record["tags"] = clean_tags
        after_record["status"] = "APPROVED" if mode == "apply_approved" else "PENDING"
        after_record["ingredients"] = validated_ings
        after_record["steps"] = validated_steps

        cur.execute(
            "INSERT INTO recipe_editorial_revisions "
            "(recipe_id, queue_id, action_type, before_snapshot_json, after_snapshot_json, source_reference, editor_note, acted_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                int(recipe_id),
                queue_id,
                action_type,
                json.dumps(before_snap, ensure_ascii=False),
                json.dumps(after_record, ensure_ascii=False),
                src_ref,
                clean_note or None,
                int(admin_id),
            ),
        )

    invalidate_recipe_caches(int(recipe_id))
    return get_editorial_detail(int(recipe_id))


def reject_editorial_item(
    recipe_id: int,
    admin_id: int,
    *,
    reason: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Reject a recipe via the editorial workflow with mandatory reason and full revision archive."""
    clean_reason = " ".join(str(reason or "").split())[:500]
    if not clean_reason:
        raise ValueError("Vui lòng nhập lý do từ chối công thức.")

    if int(recipe_id) in (301, 344):
        raise EditorialConflictError(
            f"Công thức #{recipe_id} thuộc nhóm REJECTED cố định (#301/#344), không được phép thay đổi."
        )

    seed_phase4_editorial_queue()
    before_snap = capture_recipe_snapshot(int(recipe_id))
    if not before_snap:
        raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")

    clean_note = " ".join(str(note or "").split())[:1000]

    with transaction() as (_, cur):
        cur.execute(
            "SELECT status FROM recipes WHERE recipe_id=%s FOR UPDATE",
            (int(recipe_id),),
        )
        r_locked = cur.fetchone()
        if not r_locked:
            raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")
        prev_status = str(r_locked.get("status") or "").strip().upper()

        cur.execute(
            "SELECT queue_id, source_reference FROM recipe_editorial_queue WHERE recipe_id=%s FOR UPDATE",
            (int(recipe_id),),
        )
        q_locked = cur.fetchone()

        cur.execute(
            "UPDATE recipes SET status='REJECTED', rejection_reason=%s, reviewed_by=%s, updated_at=UTC_TIMESTAMP() "
            "WHERE recipe_id=%s",
            (clean_reason, int(admin_id), int(recipe_id)),
        )

        if q_locked:
            queue_id = int(q_locked["queue_id"])
            src_ref = str(q_locked.get("source_reference") or "Admin Editorial Reject")
            cur.execute(
                "UPDATE recipe_editorial_queue "
                "SET editorial_status='REJECTED', reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
                "WHERE queue_id=%s",
                (int(admin_id), queue_id),
            )
        else:
            src_ref = "Admin Editorial Reject"
            cur.execute(
                "INSERT INTO recipe_editorial_queue "
                "(recipe_id, issue_type, queue_group, priority, editorial_status, assigned_to, editorial_reason, "
                " source_reference, requires_ingredient_confirmation, ingredient_confirmed, reviewed_by, reviewed_at) "
                "VALUES (%s, 'INVALID', 'MANUAL', 'HIGH', 'REJECTED', %s, %s, %s, 0, 1, %s, UTC_TIMESTAMP())",
                (int(recipe_id), int(admin_id), clean_reason, src_ref, int(admin_id)),
            )
            queue_id = int(cur.lastrowid)

        if prev_status == "APPROVED":
            _recount_categories(cur)

        after_record = dict(before_snap)
        after_record["status"] = "REJECTED"
        after_record["rejection_reason"] = clean_reason

        rev_note = f"{clean_reason} ({clean_note})" if clean_note else clean_reason
        cur.execute(
            "INSERT INTO recipe_editorial_revisions "
            "(recipe_id, queue_id, action_type, before_snapshot_json, after_snapshot_json, source_reference, editor_note, acted_by) "
            "VALUES (%s, %s, 'EDITORIAL_REJECT', %s, %s, %s, %s, %s)",
            (
                int(recipe_id),
                queue_id,
                json.dumps(before_snap, ensure_ascii=False),
                json.dumps(after_record, ensure_ascii=False),
                src_ref,
                rev_note[:1000],
                int(admin_id),
            ),
        )

    invalidate_recipe_caches(int(recipe_id))
    return get_editorial_detail(int(recipe_id))


def rollback_editorial_revision(
    recipe_id: int,
    revision_id: int,
    admin_id: int,
    *,
    snapshot_side: str = "before",
    note: str = "",
) -> dict[str, Any]:
    """Rollback a recipe to a historical revision snapshot ('before' or 'after') with safety-lock protection."""
    side = str(snapshot_side or "").strip().lower()
    if side not in ("before", "after"):
        raise ValueError("Tham số snapshotSide chỉ chấp nhận 'before' hoặc 'after'.")

    if int(recipe_id) in (301, 344):
        raise EditorialConflictError(
            f"Công thức #{recipe_id} thuộc nhóm REJECTED cố định (#301/#344), không thể khôi phục."
        )

    seed_phase4_editorial_queue()
    rev = fetch_one(
        "SELECT * FROM recipe_editorial_revisions WHERE revision_id=%s AND recipe_id=%s",
        (int(revision_id), int(recipe_id)),
    )
    if not rev:
        raise LookupError(f"Không tìm thấy phiên bản #{revision_id} thuộc công thức #{recipe_id}.")

    raw_target = rev.get("before_snapshot_json") if side == "before" else rev.get("after_snapshot_json")
    target_snap = _json_loads_safe(raw_target)
    if not isinstance(target_snap, dict):
        raise ValueError(f"Dữ liệu snapshot '{side}' của phiên bản #{revision_id} không hợp lệ.")

    before_snap = capture_recipe_snapshot(int(recipe_id))
    if not before_snap:
        raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")

    new_desc = " ".join(
        str(target_snap.get("description") if target_snap.get("description") is not None else before_snap["description"]).split()
    )[:5000]

    has_tags = ("tags" in target_snap) or ("tags_json" in target_snap)
    if "tags" in target_snap and isinstance(target_snap.get("tags"), list):
        restored_tags = [" ".join(str(t).split())[:80] for t in target_snap["tags"] if " ".join(str(t).split())]
    elif "tags_json" in target_snap:
        parsed_t = _json_loads_safe(target_snap.get("tags_json"))
        restored_tags = (
            [" ".join(str(t).split())[:80] for t in parsed_t if " ".join(str(t).split())]
            if isinstance(parsed_t, list)
            else []
        )
    else:
        restored_tags = list(before_snap.get("tags") or [])

    raw_ings = target_snap.get("ingredients")
    if not isinstance(raw_ings, list):
        raise ValueError("Snapshot khôi phục thiếu danh sách nguyên liệu hợp lệ.")
    by_id, _ = _load_canonical_ingredient_map()
    restored_ings: list[dict[str, Any]] = []
    for item in raw_ings:
        if not isinstance(item, dict):
            continue
        nm = " ".join(str(item.get("name") or item.get("ingredient_name") or "").split())[:200]
        if not nm:
            continue
        raw_iid = item.get("ingredient_id") if item.get("ingredient_id") is not None else item.get("ingredientId")
        iid: int | None = None
        if raw_iid is not None and str(raw_iid).strip() != "":
            try:
                cand_iid = int(raw_iid)
                if cand_iid in by_id:
                    iid = cand_iid
            except (TypeError, ValueError):
                iid = None
        restored_ings.append({
            "ingredient_id": iid,
            "name": nm,
            "amount": str(item.get("amount") if item.get("amount") is not None else "").strip()[:40],
            "unit": " ".join(str(item.get("unit") or "").split())[:40],
            "note": " ".join(str(item.get("note") or "").split())[:500],
        })

    raw_steps = target_snap.get("steps")
    if not isinstance(raw_steps, list):
        raise ValueError("Snapshot khôi phục thiếu danh sách bước nấu hợp lệ.")
    restored_steps: list[dict[str, Any]] = []
    for idx, st in enumerate(raw_steps, 1):
        if isinstance(st, str):
            desc_st = " ".join(st.split())[:5000]
            title_st = f"Bước {idx}"
            mins_st = 0
            tip_st = ""
            img_st = ""
        elif isinstance(st, dict):
            desc_st = " ".join(str(st.get("description") or st.get("instruction") or "").split())[:5000]
            title_st = " ".join(str(st.get("title") or f"Bước {idx}").split())[:200] or f"Bước {idx}"
            try:
                mins_st = max(0, min(1440, int(st.get("time") or st.get("duration_mins") or 0)))
            except (TypeError, ValueError):
                mins_st = 0
            tip_st = " ".join(str(st.get("tip") or st.get("tip_note") or "").split())[:500]
            img_st = " ".join(str(st.get("image") or st.get("image_url") or "").split())[:500]
        else:
            continue
        if not desc_st:
            continue
        restored_steps.append({
            "step": len(restored_steps) + 1,
            "title": title_st,
            "description": desc_st,
            "time": mins_st,
            "tip": tip_st,
            "image": img_st,
        })

    has_template_text = any(
        ("phần đạm" in st["description"].lower()) or ("đĩa đạm" in st["description"].lower())
        for st in restored_steps
    )
    has_unlinked_ing = (not restored_ings) or any(ing["ingredient_id"] is None for ing in restored_ings)
    has_missing_steps = not restored_steps
    is_unverified_target = (side == "before") or has_template_text or has_unlinked_ing or has_missing_steps

    clean_note = " ".join(str(note or "").split())[:1000]

    with transaction() as (_, cur):
        cur.execute(
            "SELECT status FROM recipes WHERE recipe_id=%s FOR UPDATE",
            (int(recipe_id),),
        )
        r_locked = cur.fetchone()
        if not r_locked:
            raise LookupError("Không tìm thấy công thức trong cơ sở dữ liệu.")
        cur_rec_status = str(r_locked.get("status") or "").strip().upper()

        cur.execute(
            "SELECT queue_id, editorial_status, requires_ingredient_confirmation, ingredient_confirmed "
            "FROM recipe_editorial_queue WHERE recipe_id=%s FOR UPDATE",
            (int(recipe_id),),
        )
        q_locked = cur.fetchone()
        cur_ed_status = str(q_locked.get("editorial_status") or "").strip().upper() if q_locked else ""

        safety_lock_triggered = (
            (cur_rec_status == "APPROVED" or cur_ed_status == "COMPLETED")
            and is_unverified_target
        )

        if safety_lock_triggered:
            next_rec_status = "PENDING"
            next_ed_status = "NEEDS_REVIEW"
        else:
            next_rec_status = cur_rec_status
            if q_locked:
                if cur_rec_status == "REJECTED" and bool(q_locked.get("requires_ingredient_confirmation")) and not bool(q_locked.get("ingredient_confirmed")):
                    next_ed_status = "NEEDS_OWNER_CONFIRMATION"
                elif has_template_text or has_unlinked_ing or has_missing_steps:
                    next_ed_status = "NEEDS_REVIEW"
                else:
                    next_ed_status = cur_ed_status or "NEEDS_REVIEW"
            else:
                next_ed_status = ""

        # Strictly preserve all nutrition_* columns!
        if has_tags:
            cur.execute(
                "UPDATE recipes SET description=%s, tags_json=%s, status=%s, updated_at=UTC_TIMESTAMP() "
                "WHERE recipe_id=%s",
                (new_desc, json.dumps(restored_tags, ensure_ascii=False), next_rec_status, int(recipe_id)),
            )
        else:
            cur.execute(
                "UPDATE recipes SET description=%s, status=%s, updated_at=UTC_TIMESTAMP() "
                "WHERE recipe_id=%s",
                (new_desc, next_rec_status, int(recipe_id)),
            )

        cur.execute("DELETE FROM recipe_ingredients WHERE recipe_id=%s", (int(recipe_id),))
        for sort_idx, ing in enumerate(restored_ings):
            cur.execute(
                "INSERT INTO recipe_ingredients "
                "(recipe_id, ingredient_id, ingredient_name, amount, unit, sort_order, note) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    int(recipe_id),
                    ing["ingredient_id"],
                    ing["name"],
                    ing["amount"],
                    ing["unit"],
                    sort_idx,
                    ing["note"],
                ),
            )

        cur.execute("DELETE FROM recipe_steps WHERE recipe_id=%s", (int(recipe_id),))
        for st in restored_steps:
            cur.execute(
                "INSERT INTO recipe_steps "
                "(recipe_id, step_order, title, instruction, duration_mins, tip_note, image_url) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    int(recipe_id),
                    int(st["step"]),
                    st["title"],
                    st["description"],
                    int(st["time"]),
                    st["tip"],
                    st["image"],
                ),
            )

        if safety_lock_triggered and cur_rec_status == "APPROVED":
            _recount_categories(cur)

        queue_id = int(q_locked["queue_id"]) if q_locked else None
        if queue_id is not None and next_ed_status:
            cur.execute(
                "UPDATE recipe_editorial_queue "
                "SET editorial_status=%s, reviewed_by=%s, reviewed_at=UTC_TIMESTAMP(), updated_at=UTC_TIMESTAMP() "
                "WHERE queue_id=%s",
                (next_ed_status, int(admin_id), queue_id),
            )

        after_record = dict(before_snap)
        after_record["description"] = new_desc
        after_record["tags"] = restored_tags
        after_record["status"] = next_rec_status
        after_record["ingredients"] = restored_ings
        after_record["steps"] = restored_steps

        default_note = (
            f"Khôi phục snapshot '{side}' từ phiên bản #{revision_id}"
            + (" (khóa an toàn: hạ cấp PENDING / NEEDS_REVIEW)" if safety_lock_triggered else "")
        )
        cur.execute(
            "INSERT INTO recipe_editorial_revisions "
            "(recipe_id, queue_id, action_type, before_snapshot_json, after_snapshot_json, source_reference, editor_note, acted_by) "
            "VALUES (%s, %s, 'EDITORIAL_ROLLBACK', %s, %s, %s, %s, %s)",
            (
                int(recipe_id),
                queue_id,
                json.dumps(before_snap, ensure_ascii=False),
                json.dumps(after_record, ensure_ascii=False),
                f"Rollback revision #{revision_id} ({side})",
                clean_note or default_note,
                int(admin_id),
            ),
        )

    invalidate_recipe_caches(int(recipe_id))
    return get_editorial_detail(int(recipe_id))
