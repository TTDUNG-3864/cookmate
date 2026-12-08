# -*- coding: utf-8 -*-
"""Suites A & B: Root cause reproduction/fix, recipe lifecycle, search, aliases, fuzzy, and binding."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import unittest
import uuid

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tests.conftest_db as conftest_db  # noqa: E402
from backend.database.connection import fetch_all, fetch_one  # noqa: E402
from backend.database.schema_upgrade import ensure_runtime_schema  # noqa: E402
from backend.services.nutrition_service import sanitize_positive_quantity  # noqa: E402


def _independent_recipe_per_serving(items: list[dict], servings: int) -> dict[str, int | float]:
    """Independent reference arithmetic without calling app nutrition_service."""
    mult = {"g": 1.0, "kg": 1000.0, "ml": 1.0, "l": 1000.0}
    totals = {"calories": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0, "fiber": 0.0}
    for it in items:
        q_base = float(it["amount"]) * mult[it["unit"].lower()]
        for k in totals:
            totals[k] += (q_base / 100.0) * float(it["per100"][k])
    return {
        "calories": int(round(totals["calories"] / servings)),
        "protein": round(totals["protein"] / servings, 2),
        "fat": round(totals["fat"] / servings, 2),
        "carbs": round(totals["carbs"] / servings, 2),
        "fiber": round(totals["fiber"] / servings, 2),
    }


class TestIngredientSearchAndRecipeFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = conftest_db.get_test_app()

    def setUp(self) -> None:
        self.tracker = conftest_db.CleanupTracker()
        self.addCleanup(self.tracker.cleanup)
        self.member = conftest_db.create_temp_user(role="member", prefix="suiteab_m")
        self.tracker.track_user(self.member["id"])
        self.admin = conftest_db.create_temp_user(role="admin", prefix="__suite_ab_a")
        self.tracker.track_user(self.admin["id"])
        self.member_client, self.member_csrf = conftest_db.login_client(
            self.app, self.member["email"], self.member["password"]
        )
        self.admin_client, self.admin_csrf = conftest_db.login_client(
            self.app, self.admin["email"], self.admin["password"]
        )
        self.anon_client = self.app.test_client()

    def tearDown(self) -> None:
        self.tracker.cleanup()

    # ------------------------------------------------------------------
    # Suite A: Root Cause Reproduction & End-to-End Fix
    # ------------------------------------------------------------------

    def test_suite_a_submit_without_nutrition_payload_computes_pending_and_approved_accurately(self) -> None:
        # Ground truth from cookmate_test seeded ingredients (ids 3, 8, 13, 26, 45)
        ing_rows = fetch_all(
            "SELECT ingredient_id, ingredient_name, unit, calories, protein, fat, carbs, fiber "
            "FROM ingredients WHERE ingredient_id IN (3, 8, 13, 26, 45)"
        )
        by_id = {int(r["ingredient_id"]): r for r in ing_rows}
        servings = 4
        spec_items = [
            {"ingredientId": 3, "name": "Thịt bò", "amount": 200, "unit": "g", "per100": by_id[3]},
            {"ingredientId": 8, "name": "Cà chua", "amount": 500, "unit": "g", "per100": by_id[8]},
            {"ingredientId": 13, "name": "Nước mắm", "amount": 100, "unit": "ml", "per100": by_id[13]},
            {"ingredientId": 26, "name": "Nước cốt dừa", "amount": 250, "unit": "ml", "per100": by_id[26]},
            {"ingredientId": 45, "name": "Nước lọc", "amount": 1, "unit": "l", "per100": by_id[45]},
        ]
        expected = _independent_recipe_per_serving(spec_items, servings)

        # Reproduce original root cause: form submits NO `nutrition`, `calories`, `protein`, `carbs`, `fat`, `fiber`
        payload = {
            "title": f"Món Test Root Cause {uuid.uuid4().hex[:8]}",
            "description": "Kiểm tra tự động tính dinh dưỡng khi không gửi nutrition payload.",
            "categoryId": 1,
            "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
            "servings": servings,
            "prepTime": 10,
            "cookTime": 20,
            "difficulty": "Dễ",
            "ingredients": [
                {"ingredientId": x["ingredientId"], "name": x["name"], "amount": x["amount"], "unit": x["unit"]}
                for x in spec_items
            ],
            "steps": [{"title": "Bước 1", "description": "Chế biến nguyên liệu chuẩn.", "time": 10}],
        }

        create_resp = self.member_client.post(
            "/api/recipes",
            json=payload,
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.get_data(as_text=True))
        created = create_resp.get_json()["recipe"]
        recipe_id = int(created["id"])
        self.tracker.track_recipe(recipe_id)

        # Immediately on PENDING submission, nutrition is calculated (not 0!)
        self.assertEqual(str(created["status"]).upper(), "PENDING")
        self.assertEqual(created["nutritionStatus"], "complete")
        self.assertEqual(created["nutrition"]["calories"], expected["calories"])
        self.assertGreater(created["nutrition"]["calories"], 0)
        for macro in ("protein", "fat", "carbs", "fiber"):
            self.assertAlmostEqual(created["nutrition"][macro], expected[macro], places=2)

        # Verify DB persistence of recipe_ingredients linking + quantity + unit_status
        db_ings = fetch_all(
            "SELECT ingredient_id, quantity, unit_status FROM recipe_ingredients WHERE recipe_id = %s ORDER BY sort_order",
            (recipe_id,),
        )
        self.assertEqual(len(db_ings), len(spec_items))
        for db_row, exp_item in zip(db_ings, spec_items):
            self.assertEqual(int(db_row["ingredient_id"]), exp_item["ingredientId"])
            self.assertAlmostEqual(float(db_row["quantity"]), float(exp_item["amount"]), places=3)
            self.assertEqual(db_row["unit_status"], "valid")

        # Approve via Admin endpoint
        approve_resp = self.admin_client.post(
            f"/api/admin/recipes/{recipe_id}/approve",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(approve_resp.status_code, 200, approve_resp.get_data(as_text=True))
        approved = approve_resp.get_json()["recipe"]
        self.assertEqual(str(approved["status"]).upper(), "APPROVED")
        self.assertEqual(approved["nutrition"]["calories"], expected["calories"])

        # Public GET /api/recipes/<id> returns exact calculated nutrition
        pub_resp = self.anon_client.get(f"/api/recipes/{recipe_id}")
        self.assertEqual(pub_resp.status_code, 200)
        pub_recipe = pub_resp.get_json()
        self.assertEqual(pub_recipe["nutritionStatus"], "complete")
        self.assertEqual(pub_recipe["nutrition"]["calories"], expected["calories"])
        for macro in ("protein", "fat", "carbs", "fiber"):
            self.assertAlmostEqual(pub_recipe["nutrition"][macro], expected[macro], places=2)

        # Portion scaling GET /api/recipes/<id>/scale
        scale_resp = self.anon_client.get(f"/api/recipes/{recipe_id}/scale?servings=8")
        self.assertEqual(scale_resp.status_code, 200)
        scaled = scale_resp.get_json()
        self.assertEqual(scaled["originalServings"], 4)
        self.assertEqual(scaled["targetServings"], 8)
        self.assertAlmostEqual(scaled["nutrition"]["calories"], round(expected["calories"] * 2, 1), places=1)

    def test_suite_a_seeded_recipes_1_to_300_intact_and_zero_calorie_recipe_preserved(self) -> None:
        # 1. Verify all 300 seeded recipes remain intact with nutrition_status='complete' and unchanged macros
        row_cnt = fetch_one(
            "SELECT COUNT(*) AS n FROM recipes WHERE recipe_id BETWEEN 1 AND 300 AND status = 'APPROVED'"
        )
        self.assertEqual(int(row_cnt["n"]), 300)

        seeded_1 = fetch_one(
            "SELECT recipe_id, calories, protein, carbs, fat, fiber, nutrition_status "
            "FROM recipes WHERE recipe_id = 1"
        )
        self.assertIsNotNone(seeded_1)
        self.assertEqual(int(seeded_1["calories"]), 446)
        self.assertAlmostEqual(float(seeded_1["protein"]), 30.80, places=2)
        self.assertAlmostEqual(float(seeded_1["carbs"]), 44.10, places=2)
        self.assertAlmostEqual(float(seeded_1["fat"]), 15.60, places=2)
        self.assertAlmostEqual(float(seeded_1["fiber"]), 2.20, places=2)
        self.assertEqual(seeded_1["nutrition_status"], "complete")

        # Pre-upgrade unlinked fake-0 recipe (id=301 if present) should no longer expose fake 0s
        legacy_301 = fetch_one(
            "SELECT recipe_id, calories, nutrition_status FROM recipes WHERE recipe_id = 301"
        )
        if legacy_301:
            self.assertIsNone(legacy_301["calories"])
            self.assertEqual(legacy_301["nutrition_status"], "missing")

        # 2. Explicit 0-calorie recipe (Muối + Nước lọc) stays 0 (not NULL) even after re-running schema_upgrade
        zero_payload = {
            "title": f"Nước muối loãng {uuid.uuid4().hex[:8]}",
            "description": "Công thức có giá trị 0 kcal hợp lệ.",
            "categoryId": 1,
            "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
            "servings": 1,
            "ingredients": [
                {"ingredientId": 34, "name": "Muối", "amount": 5, "unit": "g"},
                {"ingredientId": 45, "name": "Nước lọc", "amount": 250, "unit": "ml"},
            ],
            "steps": [{"title": "Bước 1", "description": "Hòa tan muối vào nước.", "time": 1}],
        }
        resp = self.member_client.post(
            "/api/recipes",
            json=zero_payload,
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        zero_recipe = resp.get_json()["recipe"]
        zero_id = int(zero_recipe["id"])
        self.tracker.track_recipe(zero_id)

        self.assertEqual(zero_recipe["nutritionStatus"], "complete")
        self.assertEqual(zero_recipe["nutrition"]["calories"], 0)
        self.assertEqual(zero_recipe["nutrition"]["protein"], 0.0)

        # Re-running idempotent ensure_runtime_schema() MUST NOT turn legitimate 0 into NULL
        ensure_runtime_schema()
        after_upgrade = fetch_one(
            "SELECT calories, protein, nutrition_status FROM recipes WHERE recipe_id = %s",
            (zero_id,),
        )
        self.assertEqual(int(after_upgrade["calories"]), 0)
        self.assertEqual(float(after_upgrade["protein"]), 0.0)
        self.assertEqual(after_upgrade["nutrition_status"], "complete")

    # ------------------------------------------------------------------
    # Suite B: Ingredient Search, Aliases, Fuzzy, Binding & Replacement
    # ------------------------------------------------------------------

    def test_suite_b_ingredient_search_exact_unaccented_alias_fuzzy_and_nonexistent(self) -> None:
        # 1. Exact
        r_exact = self.anon_client.get("/api/ingredients/search?q=Th%E1%BB%8Bt%20b%C3%B2")
        self.assertEqual(r_exact.status_code, 200)
        d_exact = r_exact.get_json()
        self.assertTrue(d_exact["success"])
        self.assertGreaterEqual(len(d_exact["ingredients"]), 1)
        self.assertEqual(d_exact["ingredients"][0]["id"], 3)
        self.assertEqual(d_exact["ingredients"][0]["matchType"], "exact")
        self.assertEqual(d_exact["ingredients"][0]["score"], 1000)

        # 2. Unaccented
        r_unacc = self.anon_client.get("/api/ingredients/search?q=thit%20bo")
        self.assertEqual(r_unacc.status_code, 200)
        d_unacc = r_unacc.get_json()
        self.assertEqual(d_unacc["ingredients"][0]["id"], 3)
        self.assertEqual(d_unacc["ingredients"][0]["matchType"], "unaccented")
        self.assertEqual(d_unacc["ingredients"][0]["score"], 950)

        # 3. Synonym / Alias from chatbot_synonyms ("đậu phụ" -> "Đậu hũ" id=6, "thịt ba rọi" -> "Thịt ba chỉ" id=44)
        r_syn1 = self.anon_client.get("/api/ingredients/search?q=%C4%91%E1%BA%ADu%20ph%E1%BB%A5")
        self.assertEqual(r_syn1.status_code, 200)
        ids_syn1 = [item["id"] for item in r_syn1.get_json()["ingredients"]]
        self.assertIn(6, ids_syn1)
        top_syn1 = next(item for item in r_syn1.get_json()["ingredients"] if item["id"] == 6)
        self.assertEqual(top_syn1["matchType"], "alias")

        r_syn2 = self.anon_client.get("/api/ingredients/search?q=ba%20r%E1%BB%8Di")
        self.assertEqual(r_syn2.status_code, 200)
        ids_syn2 = [item["id"] for item in r_syn2.get_json()["ingredients"]]
        self.assertIn(44, ids_syn2)

        # 4. Fuzzy (>= 0.72): "ca rots" AND "carots" -> "Cà rốt" (id=17) as "fuzzy"
        for fuzzy_q in ("ca%20rots", "carots"):
            r_fuzzy = self.anon_client.get(f"/api/ingredients/search?q={fuzzy_q}")
            self.assertEqual(r_fuzzy.status_code, 200)
            d_fuzzy = r_fuzzy.get_json()
            self.assertTrue(
                any(item["id"] == 17 and item["matchType"] == "fuzzy" for item in d_fuzzy["ingredients"]),
                f"Expected fuzzy match for id=17 on q={fuzzy_q}, got: {d_fuzzy['ingredients'][:3]}",
            )

        # 5. Non-existent returns empty without calling external AI
        r_none = self.anon_client.get("/api/ingredients/search?q=zzznonexistentxyz123")
        self.assertEqual(r_none.status_code, 200)
        self.assertEqual(r_none.get_json()["ingredients"], [])
        self.assertEqual(r_none.get_json()["total"], 0)

    def test_suite_b_binding_stale_id_replacement_collation_duplicate_and_invalid_qty(self) -> None:
        unique_unknown = f"Gia vị hiếm {uuid.uuid4().hex[:6]}"
        # 1. Create recipe with:
        #    - omitted ingredientId for exact DB match ("thit bo" -> resolves to id=3)
        #    - stale/non-existent ingredientId (999999999) for "Cà chua" -> safely clears stale ID & resolves to id=8
        #    - unknown ingredient -> creates single pending_lookup ingredient row
        resp1 = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Binding Test {uuid.uuid4().hex[:6]}",
                "description": "Kiểm tra liên kết nguyên liệu.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"name": "thit bo", "amount": 200, "unit": "g"},
                    {"ingredientId": 999999999, "name": "Cà chua", "amount": 100, "unit": "g"},
                    {"name": unique_unknown, "amount": 10, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Nấu chín.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp1.status_code, 201, resp1.get_data(as_text=True))
        r1 = resp1.get_json()["recipe"]
        r1_id = int(r1["id"])
        self.tracker.track_recipe(r1_id)

        ing_map = {item["name"]: item for item in r1["ingredients"]}
        self.assertEqual(ing_map["thit bo"]["ingredientId"], 3)
        self.assertEqual(ing_map["Cà chua"]["ingredientId"], 8)
        unknown_ing_id = int(ing_map[unique_unknown]["ingredientId"])
        self.tracker.track_ingredient(unknown_ing_id)
        self.assertGreater(unknown_ing_id, conftest_db.SEEDED_MAX_INGREDIENT_ID)
        # Because unique_unknown is pending_lookup, complete nutrition is None and status is partial
        self.assertEqual(r1["nutritionStatus"], "partial")
        self.assertIsNone(r1["nutrition"]["calories"])

        # 2. Collation-safe duplicate unknown name (uppercase/accent variation) reuses same ingredient_id (no 1062 crash)
        resp2 = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Collation Dup Test {uuid.uuid4().hex[:6]}",
                "description": "Kiểm tra không lỗi 1062 khi trùng tên nguyên liệu.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"name": unique_unknown.upper(), "amount": 20, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Trộn đều.", "time": 2}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp2.status_code, 201, resp2.get_data(as_text=True))
        r2 = resp2.get_json()["recipe"]
        self.tracker.track_recipe(int(r2["id"]))
        self.assertEqual(int(r2["ingredients"][0]["ingredientId"]), unknown_ing_id)

        # 3. PUT /api/recipes/<id> replaces ingredients cleanly & recalculates nutrition
        # Replace all ingredients on r1 with Thịt bò 200g + Cà chua 100g (servings=2) -> complete 259 kcal
        put_resp = self.member_client.put(
            f"/api/recipes/{r1_id}",
            json={
                "title": r1["title"],
                "description": r1["description"],
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 200, "unit": "g"},
                    {"ingredientId": 8, "name": "Cà chua", "amount": 100, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Xào nhanh.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(put_resp.status_code, 200, put_resp.get_data(as_text=True))
        updated = put_resp.get_json()["recipe"]
        self.assertEqual(len(updated["ingredients"]), 2)
        self.assertEqual(updated["nutritionStatus"], "complete")
        self.assertEqual(updated["nutrition"]["calories"], 259)

        # 4. Invalid / <=0 / NaN quantity does not crash DECIMAL column and marks row missing/insufficient
        bad_qty_resp = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Invalid Qty Test {uuid.uuid4().hex[:6]}",
                "description": "Kiểm tra số lượng không hợp lệ.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": "NaN", "unit": "g"},
                    {"ingredientId": 8, "name": "Cà chua", "amount": -5, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Thử nghiệm.", "time": 2}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(bad_qty_resp.status_code, 201, bad_qty_resp.get_data(as_text=True))
        bad_rec = bad_qty_resp.get_json()["recipe"]
        self.tracker.track_recipe(int(bad_rec["id"]))
        self.assertEqual(bad_rec["nutritionStatus"], "missing")
        self.assertIsNone(bad_rec["nutrition"]["calories"])

        # 5. Extreme quantity bounds 1e-9 / 1e9 handled consistently (never MySQL 1264 crash)
        self.assertIsNone(sanitize_positive_quantity(1e-9))
        self.assertIsNone(sanitize_positive_quantity(1e9))
        extreme_qty_resp = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Extreme Qty Test {uuid.uuid4().hex[:6]}",
                "description": "Kiểm tra giới hạn 1e-9 và 1e9.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 1e-9, "unit": "g"},
                    {"ingredientId": 8, "name": "Cà chua", "amount": 1e9, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Thử nghiệm.", "time": 2}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(extreme_qty_resp.status_code, 201, extreme_qty_resp.get_data(as_text=True))
        ext_rec = extreme_qty_resp.get_json()["recipe"]
        self.tracker.track_recipe(int(ext_rec["id"]))
        self.assertEqual(ext_rec["nutritionStatus"], "missing")
        self.assertIsNone(ext_rec["nutrition"]["calories"])

    def test_gate2_concurrent_recipe_creation_with_colliding_unknown_ingredient(self) -> None:
        colliding_name = f"Gia vị đồng thời {uuid.uuid4().hex[:6]}"
        variants = [
            colliding_name,
            colliding_name.upper(),
            f"  {colliding_name.lower()}  ",
            colliding_name.title(),
        ]

        def submit_one(idx: int) -> tuple[int, dict]:
            client, csrf = conftest_db.login_client(
                self.app, self.member["email"], self.member["password"]
            )
            resp = client.post(
                "/api/recipes",
                json={
                    "title": f"Concurrent Recipe {idx} {uuid.uuid4().hex[:6]}",
                    "description": "Kiểm tra đồng thời tạo nguyên liệu mới không lỗi 1062/1213.",
                    "categoryId": 1,
                    "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                    "servings": 2,
                    "ingredients": [{"name": variants[idx], "amount": 25, "unit": "g"}],
                    "steps": [{"title": "Bước 1", "description": "Trộn.", "time": 2}],
                },
                headers=conftest_db.auth_headers(csrf),
            )
            return resp.status_code, (resp.get_json() or {})

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit_one, range(4)))

        bound_ing_ids: set[int] = set()
        for status_code, body in results:
            self.assertEqual(status_code, 201, body)
            rec = body["recipe"]
            self.tracker.track_recipe(int(rec["id"]))
            iid = int(rec["ingredients"][0]["ingredientId"])
            self.tracker.track_ingredient(iid)
            bound_ing_ids.add(iid)

        self.assertEqual(len(bound_ing_ids), 1)


if __name__ == "__main__":
    unittest.main()
