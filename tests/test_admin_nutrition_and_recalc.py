# -*- coding: utf-8 -*-
"""Suite F: Admin nutrition RBAC, filters, CRUD, verify/reject/retry, clarification, and recalculation."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
import uuid

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tests.conftest_db as conftest_db  # noqa: E402
from backend.database.connection import fetch_all, fetch_one, transaction  # noqa: E402


class TestAdminNutritionAndRecalc(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = conftest_db.get_test_app()

    def setUp(self) -> None:
        self.tracker = conftest_db.CleanupTracker()
        self.addCleanup(self.tracker.cleanup)
        self.member = conftest_db.create_temp_user(role="member", prefix="suitef_m1")
        self.tracker.track_user(self.member["id"])
        self.other_member = conftest_db.create_temp_user(role="member", prefix="__suite_f_m2")
        self.tracker.track_user(self.other_member["id"])
        self.admin = conftest_db.create_temp_user(role="admin", prefix="__suite_f_a")
        self.tracker.track_user(self.admin["id"])

        self.anon_client = self.app.test_client()
        self.member_client, self.member_csrf = conftest_db.login_client(
            self.app, self.member["email"], self.member["password"]
        )
        self.other_client, self.other_csrf = conftest_db.login_client(
            self.app, self.other_member["email"], self.other_member["password"]
        )
        self.admin_client, self.admin_csrf = conftest_db.login_client(
            self.app, self.admin["email"], self.admin["password"]
        )
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = None

    def tearDown(self) -> None:
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = None
        self.tracker.cleanup()

    def test_suite_f_rbac_enforced_for_anonymous_and_member_across_all_admin_endpoints(self) -> None:
        # Anonymous -> 401
        anon_checks = [
            ("GET", "/api/admin/ingredients"),
            ("GET", "/api/admin/ingredients/1"),
            ("POST", "/api/admin/ingredients"),
            ("PUT", "/api/admin/ingredients/1"),
            ("POST", "/api/admin/ingredients/1/verify"),
            ("POST", "/api/admin/ingredients/1/reject"),
            ("POST", "/api/admin/ingredients/1/retry-lookup"),
            ("POST", "/api/admin/recipes/1/clarify"),
            ("POST", "/api/ingredients/lookup"),
            ("GET", "/api/notifications"),
            ("POST", "/api/notifications/1/read"),
        ]
        for method, path in anon_checks:
            with self.subTest(role="anon", method=method, path=path):
                resp = self.anon_client.open(path, method=method, json={})
                self.assertEqual(resp.status_code, 401, f"{method} {path}: {resp.get_data(as_text=True)}")

        # Member -> 403 on all admin endpoints
        member_checks = [
            ("GET", "/api/admin/ingredients"),
            ("GET", "/api/admin/ingredients/1"),
            ("POST", "/api/admin/ingredients"),
            ("PUT", "/api/admin/ingredients/1"),
            ("POST", "/api/admin/ingredients/1/verify"),
            ("POST", "/api/admin/ingredients/1/reject"),
            ("POST", "/api/admin/ingredients/1/retry-lookup"),
            ("POST", "/api/admin/recipes/1/clarify"),
        ]
        for method, path in member_checks:
            with self.subTest(role="member", method=method, path=path):
                resp = self.member_client.open(
                    path,
                    method=method,
                    json={"name": "test", "message": "test"},
                    headers=conftest_db.auth_headers(self.member_csrf),
                )
                self.assertEqual(resp.status_code, 403, f"{method} {path}: {resp.get_data(as_text=True)}")

    def test_suite_f_filters_manual_crud_verify_allow_partial_reject_and_delete_conflict(self) -> None:
        # 1. Manual Add with partial nutrition (fiber=None) -> missing_data filter matches, verified 0-cal does NOT
        partial_name = f"Hạt lanh {uuid.uuid4().hex[:6]}"
        add_resp = self.admin_client.post(
            "/api/admin/ingredients",
            json={
                "name": partial_name,
                "aliases": [f"{partial_name} vàng"],
                "category": "Hạt",
                "baseUnit": "g",
                "calories": 534.0,
                "protein": 18.3,
                "fat": 42.2,
                "carbs": 28.9,
                "fiber": None,
                "dataSource": "USDA FoodData Central",
                "sourceUrl": "https://fdc.nal.usda.gov/food-details/169414/nutrients",
                "nutritionStatus": "pending_verification",
            },
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(add_resp.status_code, 201, add_resp.get_data(as_text=True))
        add_data = add_resp.get_json()
        partial_ing = add_data["ingredient"]
        partial_id = int(partial_ing["id"])
        self.tracker.track_ingredient(partial_id)
        self.assertIsNone(partial_ing["fiber"])
        self.assertEqual(partial_ing["nutritionStatus"], "pending_verification")

        # Negative / NaN nutrient rejected with 400
        bad_add = self.admin_client.post(
            "/api/admin/ingredients",
            json={"name": f"Bad {uuid.uuid4().hex[:6]}", "calories": -10, "baseUnit": "g"},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(bad_add.status_code, 400)

        # Create a second ingredient with calories=None for verify-rejection + missing_data test
        missing_cal_name = f"Lá gia vị {uuid.uuid4().hex[:6]}"
        add2_resp = self.admin_client.post(
            "/api/admin/ingredients",
            json={
                "name": missing_cal_name,
                "category": "Rau",
                "baseUnit": "g",
                "calories": None,
                "protein": 2.0,
                "fat": 0.5,
                "carbs": 5.0,
                "fiber": 1.5,
                "nutritionStatus": "pending_lookup",
            },
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(add2_resp.status_code, 201)
        missing_cal_id = int(add2_resp.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(missing_cal_id)

        # Verify without calories & without allowPartial -> 400
        v_reject = self.admin_client.post(
            f"/api/admin/ingredients/{missing_cal_id}/verify",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(v_reject.status_code, 400)

        # Verify with allowPartial=True -> 200
        v_partial = self.admin_client.post(
            f"/api/admin/ingredients/{missing_cal_id}/verify",
            json={"allowPartial": True},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(v_partial.status_code, 200)
        self.assertEqual(v_partial.get_json()["ingredient"]["nutritionStatus"], "verified")

        # Verify explicit calories=0 is allowed without allowPartial
        zero_ing_resp = self.admin_client.post(
            "/api/admin/ingredients",
            json={
                "name": f"Nước suối {uuid.uuid4().hex[:6]}",
                "category": "Đồ uống",
                "baseUnit": "ml",
                "calories": 0,
                "protein": 0,
                "fat": 0,
                "carbs": 0,
                "fiber": 0,
                "nutritionStatus": "pending_verification",
            },
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(zero_ing_resp.status_code, 201)
        zero_ing_id = int(zero_ing_resp.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(zero_ing_id)

        v_zero = self.admin_client.post(
            f"/api/admin/ingredients/{zero_ing_id}/verify",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(v_zero.status_code, 200)
        self.assertEqual(v_zero.get_json()["ingredient"]["nutritionStatus"], "verified")
        self.assertEqual(v_zero.get_json()["ingredient"]["calories"], 0.0)

        # Reject partial_id
        rej_resp = self.admin_client.post(
            f"/api/admin/ingredients/{partial_id}/reject",
            json={"reason": "Nguồn chưa khớp"},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(rej_resp.status_code, 200)
        self.assertEqual(rej_resp.get_json()["ingredient"]["nutritionStatus"], "rejected")

        # Check filters: all, verified, rejected, missing_data
        all_resp = self.admin_client.get("/api/admin/ingredients?filter=all")
        self.assertEqual(all_resp.status_code, 200)
        self.assertIn("counts", all_resp.get_json())

        rej_list = self.admin_client.get(f"/api/admin/ingredients?filter=rejected&q={partial_name}").get_json()
        self.assertTrue(any(int(x["id"]) == partial_id for x in rej_list["ingredients"]))

        miss_list = self.admin_client.get("/api/admin/ingredients?filter=missing_data").get_json()
        miss_ids = {int(x["id"]) for x in miss_list["ingredients"]}
        self.assertIn(partial_id, miss_ids)
        self.assertIn(missing_cal_id, miss_ids)
        # Explicit 0-calorie ingredients (Muối=34, Nước lọc=45, zero_ing_id) must NOT be in missing_data
        self.assertNotIn(34, miss_ids)
        self.assertNotIn(45, miss_ids)
        self.assertNotIn(zero_ing_id, miss_ids)

        # Delete Conflict (409) when referenced by dish_ingredients (seeded id=221)
        del_conflict = self.admin_client.delete(
            "/api/ingredients/221",
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(del_conflict.status_code, 409)

    def test_suite_f_recalculation_across_affected_recipes_and_cache_invalidation_and_retry(self) -> None:
        # 1. Create a pending_lookup ingredient (NULL nutrition)
        ing_name = f"Măng tây xanh {uuid.uuid4().hex[:6]}"
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = lambda _n, _h=None: (_ for _ in ()).throw(
            TimeoutError("Initial lookup timeout")
        )
        lookup_resp = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": ing_name, "unit": "g"},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(lookup_resp.status_code, 200)
        ing_id = int(lookup_resp.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(ing_id)

        # 2. Submit 2 recipes using this ingredient (200g, servings=2) + Thịt bò (200g, id=3)
        #    Approve recipe A; keep recipe B PENDING.
        def make_recipe_payload(title: str) -> dict:
            return {
                "title": title,
                "description": "Công thức chờ cập nhật dinh dưỡng nguyên liệu.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 200, "unit": "g"},
                    {"ingredientId": ing_id, "name": ing_name, "amount": 200, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Áp chảo.", "time": 10}],
            }

        t_a = f"Recalc Approved {uuid.uuid4().hex[:6]}"
        t_b = f"Recalc Pending {uuid.uuid4().hex[:6]}"
        r_a = self.member_client.post(
            "/api/recipes", json=make_recipe_payload(t_a), headers=conftest_db.auth_headers(self.member_csrf)
        ).get_json()["recipe"]
        r_b = self.member_client.post(
            "/api/recipes", json=make_recipe_payload(t_b), headers=conftest_db.auth_headers(self.member_csrf)
        ).get_json()["recipe"]
        id_a, id_b = int(r_a["id"]), int(r_b["id"])
        self.tracker.track_recipe(id_a)
        self.tracker.track_recipe(id_b)

        # Approve recipe A (status APPROVED, nutritionStatus still 'partial' because ing_id failed lookup)
        app_resp = self.admin_client.post(
            f"/api/admin/recipes/{id_a}/approve",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(app_resp.status_code, 200)
        self.assertEqual(str(app_resp.get_json()["recipe"]["status"]).upper(), "APPROVED")
        self.assertEqual(app_resp.get_json()["recipe"]["nutritionStatus"], "partial")
        self.assertIsNone(app_resp.get_json()["recipe"]["nutrition"]["calories"])

        # Inspect admin ingredient detail -> usageCount=2, usingRecipes includes both, lookupLogs has timeout
        det_resp = self.admin_client.get(f"/api/admin/ingredients/{ing_id}")
        self.assertEqual(det_resp.status_code, 200)
        det = det_resp.get_json()
        self.assertEqual(int(det["ingredient"]["usageCount"]), 2)
        using_ids = {int(u["id"]) for u in det["usingRecipes"]}
        self.assertEqual(using_ids, {id_a, id_b})
        self.assertGreaterEqual(len(det["lookupLogs"]), 1)
        self.assertEqual(det["lookupLogs"][0]["status"], "timeout")

        # Insert stale ai_search_cache row referencing t_a
        cache_key = f"__test_cache_{uuid.uuid4().hex[:8]}"
        self.tracker.track_cache_query(cache_key)
        with transaction() as (_, cur):
            cur.execute(
                "INSERT INTO ai_search_cache (query_dish, normalized_json, expires_at) "
                "VALUES (%s, %s, DATE_ADD(UTC_TIMESTAMP(), INTERVAL 1 DAY))",
                (cache_key, json.dumps({"title": t_a, "recipeId": id_a, "calories": 0})),
            )

        # 3. Retry lookup with mocked success -> sets pending_verification & recalculates BOTH recipes
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = lambda _n, _h=None: {
            "calories": 20.0,
            "protein": 2.2,
            "fat": 0.1,
            "carbs": 3.9,
            "fiber": 2.1,
            "base_unit": "g",
            "source_name": "USDA FoodData Central",
            "source_url": "https://fdc.nal.usda.gov/food-details/168389/nutrients",
        }
        retry_resp = self.admin_client.post(
            f"/api/admin/ingredients/{ing_id}/retry-lookup",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(retry_resp.status_code, 200, retry_resp.get_data(as_text=True))
        retry_data = retry_resp.get_json()
        self.assertEqual(retry_data["ingredient"]["nutritionStatus"], "pending_verification")
        self.assertGreaterEqual(int(retry_data["recalculatedRecipesCount"]), 2)
        self.assertIn(id_a, retry_data["recalculatedRecipeIds"])
        self.assertIn(id_b, retry_data["recalculatedRecipeIds"])

        # Expected per-serving:
        # Thịt bò 200g (500, 52.2, 30, 0, 0) + Măng tây 200g (40, 4.4, 0.2, 7.8, 4.2) / 2
        # => Cal=270, P=28.3, F=15.1, C=3.9, Fiber=2.1, status='unverified'
        pub_a = self.anon_client.get(f"/api/recipes/{id_a}").get_json()
        self.assertEqual(pub_a["nutritionStatus"], "unverified")
        self.assertEqual(pub_a["nutrition"]["calories"], 270)
        self.assertAlmostEqual(pub_a["nutrition"]["fiber"], 2.1, places=2)

        # 4. Admin verifies ingredient -> BOTH recipes transition to 'complete' & ai_search_cache purged
        verify_resp = self.admin_client.post(
            f"/api/admin/ingredients/{ing_id}/verify",
            json={},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(verify_resp.status_code, 200)
        v_data = verify_resp.get_json()
        self.assertEqual(v_data["ingredient"]["nutritionStatus"], "verified")
        self.assertIn(id_a, v_data["recalculatedRecipeIds"])
        self.assertIn(id_b, v_data["recalculatedRecipeIds"])

        pub_a_after = self.anon_client.get(f"/api/recipes/{id_a}").get_json()
        self.assertEqual(pub_a_after["nutritionStatus"], "complete")
        self.assertEqual(pub_a_after["nutrition"]["calories"], 270)

        db_b_after = fetch_one(
            "SELECT calories, nutrition_status FROM recipes WHERE recipe_id = %s",
            (id_b,),
        )
        self.assertEqual(int(db_b_after["calories"]), 270)
        self.assertEqual(db_b_after["nutrition_status"], "complete")

        stale_cache = fetch_one("SELECT cache_id FROM ai_search_cache WHERE query_dish = %s", (cache_key,))
        self.assertIsNone(stale_cache)

        # 5. Deleting test ingredient sets recipe_ingredients.ingredient_id = NULL & recalculates affected recipes
        del_resp = self.admin_client.delete(
            f"/api/ingredients/{ing_id}",
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(del_resp.status_code, 200)
        self.tracker.ingredient_ids = [i for i in self.tracker.ingredient_ids if i != ing_id]
        pub_a_deleted = self.anon_client.get(f"/api/recipes/{id_a}").get_json()
        self.assertEqual(pub_a_deleted["nutritionStatus"], "partial")
        self.assertIsNone(pub_a_deleted["nutrition"]["calories"])

    def test_suite_f_author_clarification_notifications_and_resubmission_clearing(self) -> None:
        # Create a member recipe
        create_resp = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Clarify Target {uuid.uuid4().hex[:6]}",
                "description": "Công thức cần tác giả làm rõ định lượng.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 2, "unit": "miếng"}
                ],
                "steps": [{"title": "Bước 1", "description": "Chế biến.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(create_resp.status_code, 201)
        rec = create_resp.get_json()["recipe"]
        recipe_id = int(rec["id"])
        self.tracker.track_recipe(recipe_id)
        self.assertEqual(rec["nutritionStatus"], "missing")

        # Admin requests clarification
        note_msg = "Vui lòng quy đổi '2 miếng' thịt bò sang gram (g) giúp hệ thống tính dinh dưỡng."
        clarify_resp = self.admin_client.post(
            f"/api/admin/recipes/{recipe_id}/clarify",
            json={"message": note_msg, "ingredientId": 3},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(clarify_resp.status_code, 200, clarify_resp.get_data(as_text=True))

        # Author reads notifications via GET /api/notifications
        notif_resp = self.member_client.get("/api/notifications")
        self.assertEqual(notif_resp.status_code, 200)
        notifs = notif_resp.get_json()["notifications"]
        matching = [n for n in notifs if int(n.get("recipeId") or 0) == recipe_id]
        self.assertEqual(len(matching), 1)
        nid = int(matching[0]["id"])
        self.assertFalse(bool(matching[0]["isRead"]))
        self.assertIn(note_msg, matching[0]["message"])

        # Another member CANNOT mark author's notification as read
        other_mark = self.other_client.post(
            f"/api/notifications/{nid}/read",
            json={},
            headers=conftest_db.auth_headers(self.other_csrf),
        )
        self.assertIn(other_mark.status_code, (403, 404))

        # Recipe carries clarificationNote in API hydration
        mine_resp = self.member_client.get(f"/api/recipes/{recipe_id}")
        self.assertEqual(mine_resp.status_code, 200)
        self.assertEqual(mine_resp.get_json()["clarificationNote"], note_msg)

        # Author updates & resubmits with metric unit 'g' -> clears clarificationNote & marks notification read
        resubmit_resp = self.member_client.put(
            f"/api/recipes/{recipe_id}",
            json={
                "title": rec["title"],
                "description": rec["description"],
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 200, "unit": "g"}
                ],
                "steps": [{"title": "Bước 1", "description": "Chế biến.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resubmit_resp.status_code, 200, resubmit_resp.get_data(as_text=True))
        resubmitted = resubmit_resp.get_json()["recipe"]
        self.assertFalse(resubmitted.get("clarificationNote"))
        self.assertEqual(resubmitted["nutritionStatus"], "complete")
        self.assertEqual(resubmitted["nutrition"]["calories"], 250)

        notif_after = fetch_one(
            "SELECT is_read FROM user_notifications WHERE notification_id = %s",
            (nid,),
        )
        self.assertEqual(int(notif_after["is_read"]), 1)

        # Recipe with created_by IS NULL returns 400 when /clarify is called
        null_author_row = fetch_one("SELECT recipe_id FROM recipes WHERE created_by IS NULL LIMIT 1")
        if null_author_row:
            bad_clarify = self.admin_client.post(
                f"/api/admin/recipes/{int(null_author_row['recipe_id'])}/clarify",
                json={"message": "Kiểm tra không có tác giả"},
                headers=conftest_db.auth_headers(self.admin_csrf),
            )
            self.assertEqual(bad_clarify.status_code, 400)

    def test_gate2_partial_put_admin_ingredient_preserves_omitted_fields(self) -> None:
        name = f"Partial PUT Ing {uuid.uuid4().hex[:6]}"
        aliases = [f"{name} alias1", f"{name} alias2"]
        src_url = "https://fdc.nal.usda.gov/food-details/170001/nutrients"
        create_resp = self.admin_client.post(
            "/api/admin/ingredients",
            json={
                "name": name,
                "aliases": aliases,
                "category": "Hạt",
                "baseUnit": "g",
                "calories": 200.0,
                "protein": 10.0,
                "fat": 5.0,
                "carbs": 20.0,
                "fiber": 3.0,
                "dataSource": "USDA FoodData Central",
                "sourceUrl": src_url,
                "nutritionStatus": "verified",
            },
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.get_data(as_text=True))
        ing_id = int(create_resp.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(ing_id)

        # Partial PUT omitting name, aliases, dataSource, sourceUrl, calories, fat, carbs, fiber
        put_resp = self.admin_client.put(
            f"/api/admin/ingredients/{ing_id}",
            json={"protein": 15.0},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(put_resp.status_code, 200, put_resp.get_data(as_text=True))
        updated = put_resp.get_json()["ingredient"]
        self.assertAlmostEqual(float(updated["protein"]), 15.0, places=2)
        self.assertEqual(updated["name"], name)
        self.assertEqual(updated["aliases"], aliases)
        self.assertEqual(updated["dataSource"], "USDA FoodData Central")
        self.assertEqual(updated["sourceUrl"], src_url)
        self.assertAlmostEqual(float(updated["calories"]), 200.0, places=2)
        self.assertAlmostEqual(float(updated["fat"]), 5.0, places=2)
        self.assertAlmostEqual(float(updated["carbs"]), 20.0, places=2)
        self.assertAlmostEqual(float(updated["fiber"]), 3.0, places=2)

    def test_gate2_sync_ingredients_without_id_uppercase_status_and_bounded_post(self) -> None:
        # 1. POST /api/ingredients rejects extreme out-of-bounds calories=1e9 with 400
        bad_post = self.admin_client.post(
            "/api/ingredients",
            json={"name": f"TooBig {uuid.uuid4().hex[:6]}", "calories": 1e9, "baseUnit": "g"},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(bad_post.status_code, 400)

        # 2. Create ingredient & recipe using it, then sync WITHOUT "id" and WITH uppercase "PENDING_VERIFICATION"
        sync_name = f"SyncNoId {uuid.uuid4().hex[:6]}"
        c_resp = self.admin_client.post(
            "/api/admin/ingredients",
            json={"name": sync_name, "baseUnit": "g", "nutritionStatus": "pending_lookup"},
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(c_resp.status_code, 201)
        ing_id = int(c_resp.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(ing_id)

        rec_resp = self.member_client.post(
            "/api/recipes",
            json={
                "title": f"Sync Recalc Recipe {uuid.uuid4().hex[:6]}",
                "description": "Kiểm tra sync_ingredients kích hoạt tính lại dinh dưỡng.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 1,
                "ingredients": [{"ingredientId": ing_id, "name": sync_name, "amount": 100, "unit": "g"}],
                "steps": [{"title": "Bước 1", "description": "Nấu.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(rec_resp.status_code, 201)
        rec_id = int(rec_resp.get_json()["recipe"]["id"])
        self.tracker.track_recipe(rec_id)
        self.assertEqual(rec_resp.get_json()["recipe"]["nutritionStatus"], "missing")

        sync_resp = self.admin_client.put(
            "/api/ingredients/sync",
            json={
                "ingredients": [
                    {
                        "name": sync_name,
                        "category": "Khác",
                        "baseUnit": "g",
                        "calories": 120.0,
                        "protein": 6.0,
                        "fat": 2.0,
                        "carbs": 18.0,
                        "fiber": 3.0,
                        "nutritionStatus": "PENDING_VERIFICATION",
                    }
                ]
            },
            headers=conftest_db.auth_headers(self.admin_csrf),
        )
        self.assertEqual(sync_resp.status_code, 200, sync_resp.get_data(as_text=True))

        # Verify no duplicate row created and recipe recalculated cleanly
        matching_rows = fetch_all(
            "SELECT ingredient_id, nutrition_status FROM ingredients WHERE ingredient_name = %s",
            (sync_name,),
        )
        self.assertEqual(len(matching_rows), 1)
        self.assertEqual(int(matching_rows[0]["ingredient_id"]), ing_id)
        self.assertEqual(matching_rows[0]["nutrition_status"], "pending_verification")

        rec_after = fetch_one(
            "SELECT calories, protein, nutrition_status FROM recipes WHERE recipe_id = %s",
            (rec_id,),
        )
        self.assertEqual(int(rec_after["calories"]), 120)
        self.assertAlmostEqual(float(rec_after["protein"]), 6.0, places=2)
        self.assertEqual(rec_after["nutrition_status"], "unverified")


if __name__ == "__main__":
    unittest.main()
