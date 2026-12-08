# -*- coding: utf-8 -*-
"""Suites C & D: Grounded AI nutrition lookup, caching, error classification, and resilient fallbacks."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from urllib.error import HTTPError
import uuid

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tests.conftest_db as conftest_db  # noqa: E402
from backend.database import nutrition_repository as nutrition_repo  # noqa: E402
from backend.database.connection import fetch_all, fetch_one, transaction  # noqa: E402
from backend.gemini_manager import (  # noqa: E402
    GeminiConfigurationError,
    GeminiServiceUnavailable,
)


class TestAILookupAndFallbacks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = conftest_db.get_test_app()

    def setUp(self) -> None:
        self.tracker = conftest_db.CleanupTracker()
        self.addCleanup(self.tracker.cleanup)
        self.member = conftest_db.create_temp_user(role="member", prefix="suitecd_m")
        self.tracker.track_user(self.member["id"])
        self.admin = conftest_db.create_temp_user(role="admin", prefix="__suite_cd_a")
        self.tracker.track_user(self.admin["id"])
        self.member_client, self.member_csrf = conftest_db.login_client(
            self.app, self.member["email"], self.member["password"]
        )
        self.admin_client, self.admin_csrf = conftest_db.login_client(
            self.app, self.admin["email"], self.admin["password"]
        )
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = None

    def tearDown(self) -> None:
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = None
        self.tracker.cleanup()

    # ------------------------------------------------------------------
    # Suite C: Grounded Lookup, Pending Verification, Caching & Bounds
    # ------------------------------------------------------------------

    def test_suite_c_grounded_lookup_persists_pending_verification_and_caches(self) -> None:
        unique_name = f"Hạt chia hữu cơ {uuid.uuid4().hex[:6]}"
        calls: list[tuple[str, str | None]] = []

        def mock_provider(name: str, base_unit_hint: str | None = None) -> dict:
            calls.append((name, base_unit_hint))
            return {
                "calories": 486.0,
                "protein": 16.5,
                "fat": 30.7,
                "carbs": 42.1,
                "fiber": None,  # Missing fiber must stay NULL, never 0!
                "base_unit": "g",
                "category": "Hạt & Ngũ cốc",
                "aliases": [f"{unique_name} đen"],
                "source_name": "USDA FoodData Central",
                "source_url": "https://fdc.nal.usda.gov/food-details/170554/nutrients",
                "sources": [
                    {
                        "source_name": "USDA FoodData Central",
                        "source_url": "https://fdc.nal.usda.gov/food-details/170554/nutrients",
                    }
                ],
            }

        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = mock_provider

        # 1. First lookup invokes provider once
        resp1 = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": unique_name, "unit": "g", "forceRetry": False},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp1.status_code, 200, resp1.get_data(as_text=True))
        d1 = resp1.get_json()
        self.assertTrue(d1["success"])
        self.assertEqual(d1["lookupStatus"], "pending_verification")
        self.assertEqual(d1["cacheStatus"], "live_lookup")
        self.assertIsNone(d1.get("errorCode"))

        ing = d1["ingredient"]
        ing_id = int(ing["id"])
        self.tracker.track_ingredient(ing_id)

        # Must NEVER auto-promote AI result to 'verified'
        self.assertEqual(ing["nutritionStatus"], "pending_verification")
        self.assertEqual(ing["dataSource"], "USDA FoodData Central")
        self.assertEqual(ing["sourceUrl"], "https://fdc.nal.usda.gov/food-details/170554/nutrients")
        self.assertAlmostEqual(float(ing["calories"]), 486.0, places=2)
        self.assertIsNone(ing["fiber"])
        self.assertEqual(len(calls), 1)

        # Verify DB columns & nutrition_lookup_log
        db_ing = fetch_one(
            "SELECT nutrition_status, data_source, source_url, last_lookup_at, fiber, verified_by "
            "FROM ingredients WHERE ingredient_id = %s",
            (ing_id,),
        )
        self.assertEqual(db_ing["nutrition_status"], "pending_verification")
        self.assertIsNone(db_ing["verified_by"])
        self.assertIsNotNone(db_ing["last_lookup_at"])
        self.assertIsNone(db_ing["fiber"])

        log_row = fetch_one(
            "SELECT status, source_url FROM nutrition_lookup_log "
            "WHERE ingredient_id = %s ORDER BY log_id DESC LIMIT 1",
            (ing_id,),
        )
        self.assertIsNotNone(log_row)
        self.assertEqual(log_row["status"], "success")
        self.assertEqual(log_row["source_url"], "https://fdc.nal.usda.gov/food-details/170554/nutrients")

        # 2. Subsequent lookup hits DB/cache without calling provider again
        resp2 = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": unique_name.lower(), "unit": "g", "forceRetry": False},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp2.status_code, 200)
        d2 = resp2.get_json()
        self.assertIn(d2["cacheStatus"], ("db_hit", "cache_hit"))
        self.assertEqual(d2["ingredient"]["id"], ing_id)
        self.assertEqual(len(calls), 1)

        # 3. Existing verified seeded ingredient ("thit bo") hits DB immediately without calling provider
        resp3 = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": "thit bo", "unit": "g", "forceRetry": False},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp3.status_code, 200)
        d3 = resp3.get_json()
        self.assertEqual(d3["cacheStatus"], "db_hit")
        self.assertEqual(d3["ingredient"]["id"], 3)
        self.assertEqual(d3["lookupStatus"], "verified")
        self.assertEqual(len(calls), 1)

    def test_suite_c_fuzzy_neighbor_does_not_auto_hit_and_empty_name_returns_400(self) -> None:
        # Empty name -> 400
        bad = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": "   ", "unit": "g"},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(bad.status_code, 400)

        # Fuzzy neighbor "cà rô" vs seeded "Cà rốt" (id=17): MUST NOT auto-hit id=17!
        called = []

        def mock_caro(name: str, base_unit_hint: str | None = None) -> dict:
            called.append(name)
            return {
                "calories": 97.0,
                "protein": 19.0,
                "fat": 2.1,
                "carbs": 0.0,
                "fiber": 0.0,
                "base_unit": "g",
                "source_name": "Viện Dinh Dưỡng Việt Nam",
                "source_url": "https://viendinhduong.vn/food/ca-ro",
            }

        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = mock_caro
        fuzzy_name = f"Cá rô đồng {uuid.uuid4().hex[:5]}"
        # Specifically test "ca ro" (ratio ~0.91 against "Cà rốt" if "ca ro" not in DB)
        # First verify if "ca ro" is already in DB; if not, lookup must invoke provider
        existing = fetch_one("SELECT ingredient_id FROM ingredients WHERE ingredient_name = 'Cá rô'")
        target_name = fuzzy_name if existing else "Cá rô"
        resp = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": target_name, "unit": "g"},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.tracker.track_ingredient(int(data["ingredient"]["id"]))
        self.assertNotEqual(int(data["ingredient"]["id"]), 17)
        self.assertEqual(len(called), 1)

    def test_suite_c_rejects_out_of_bounds_ai_nutrition_numbers(self) -> None:
        unique_name = f"Nguyên liệu lỗi số {uuid.uuid4().hex[:6]}"

        def mock_impossible(_name: str, _hint: str | None = None) -> dict:
            return {
                "calories": 5000.0,  # Impossible (>1000 per 100g)
                "protein": 60.0,
                "fat": 60.0,
                "carbs": 60.0,  # Sum > 105 per 100g
                "fiber": 10.0,
                "base_unit": "g",
                "source_name": "Example Source",
                "source_url": "https://example.org/food",
            }

        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = mock_impossible
        resp = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": unique_name, "unit": "g"},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        ing = data["ingredient"]
        self.tracker.track_ingredient(int(ing["id"]))
        self.assertEqual(ing["nutritionStatus"], "lookup_failed")
        self.assertIsNone(ing["calories"])
        self.assertIsNone(ing["protein"])

    # ------------------------------------------------------------------
    # Suite D: All 8+ Simulated AI / API Error Conditions & Fallbacks
    # ------------------------------------------------------------------

    def test_suite_d_all_error_conditions_fallback_persist_null_log_and_allow_recipe_submit(self) -> None:
        scenarios = [
            (
                "401_invalid_key",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    GeminiConfigurationError(401, reason="INVALID_API_KEY")
                ),
                "auth_error",
                "AI_AUTH_ERROR",
                ("lookup_failed",),
            ),
            (
                "missing_api_key",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    GeminiConfigurationError(None, reason="MISSING_API_KEY")
                ),
                "auth_error",
                "AI_AUTH_ERROR",
                ("pending_lookup", "lookup_failed"),
            ),
            (
                "403_permission_denied",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    GeminiConfigurationError(403, reason="PERMISSION_DENIED")
                ),
                "auth_error",
                "AI_AUTH_ERROR",
                ("lookup_failed",),
            ),
            (
                "429_rate_limited",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    GeminiServiceUnavailable(429, reason="rate_limit")
                ),
                "rate_limited",
                "AI_RATE_LIMITED",
                ("lookup_failed",),
            ),
            (
                "503_service_unavailable",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    GeminiServiceUnavailable(503, reason="service_unavailable")
                ),
                "api_error",
                "AI_SERVICE_UNAVAILABLE",
                ("lookup_failed",),
            ),
            (
                "timeout_error",
                lambda _n, _h=None: (_ for _ in ()).throw(TimeoutError("Request timed out")),
                "timeout",
                "AI_TIMEOUT",
                ("lookup_failed",),
            ),
            (
                "offline_connection_error",
                lambda _n, _h=None: (_ for _ in ()).throw(ConnectionError("Network unreachable")),
                "offline",
                "AI_OFFLINE",
                ("pending_lookup", "lookup_failed"),
            ),
            (
                "malformed_json",
                lambda _n, _h=None: (_ for _ in ()).throw(
                    json.JSONDecodeError("Expecting value", "{bad-json", 0)
                ),
                "invalid_json",
                "AI_INVALID_JSON",
                ("lookup_failed",),
            ),
            (
                "no_reliable_source",
                lambda _n, _h=None: {
                    "calories": 120.0,
                    "protein": 5.0,
                    "fat": 2.0,
                    "carbs": 20.0,
                    "fiber": 1.0,
                    "base_unit": "g",
                    "source_name": "",
                    "source_url": "",
                },
                "no_source",
                "NO_RELIABLE_SOURCE",
                ("lookup_failed",),
            ),
        ]

        for label, provider_fn, expected_log_status, expected_err_code, allowed_ing_statuses in scenarios:
            with self.subTest(scenario=label):
                ing_name = f"Nguyên liệu lỗi {label} {uuid.uuid4().hex[:5]}"
                self.app.config["NUTRITION_LOOKUP_PROVIDER"] = provider_fn

                # 1. Lookup never crashes: returns HTTP 200 fallback
                lookup_resp = self.member_client.post(
                    "/api/ingredients/lookup",
                    json={"name": ing_name, "unit": "g", "forceRetry": False},
                    headers=conftest_db.auth_headers(self.member_csrf),
                )
                self.assertEqual(lookup_resp.status_code, 200, lookup_resp.get_data(as_text=True))
                data = lookup_resp.get_json()
                self.assertTrue(data["success"])
                self.assertIn(data["lookupStatus"], allowed_ing_statuses)
                self.assertEqual(data["errorCode"], expected_err_code)
                self.assertNotIn("AIza", str(data.get("message") or ""))

                ing = data["ingredient"]
                ing_id = int(ing["id"])
                self.tracker.track_ingredient(ing_id)

                # DB stores NULL nutrition (NEVER 0)
                db_ing = fetch_one(
                    "SELECT calories, protein, fat, carbs, fiber, nutrition_status "
                    "FROM ingredients WHERE ingredient_id = %s",
                    (ing_id,),
                )
                self.assertIn(db_ing["nutrition_status"], allowed_ing_statuses)
                for col in ("calories", "protein", "fat", "carbs", "fiber"):
                    self.assertIsNone(db_ing[col], f"{label}: {col} must be NULL, not 0")

                # nutrition_lookup_log records exact status
                logs = fetch_all(
                    "SELECT status, error_code FROM nutrition_lookup_log "
                    "WHERE ingredient_id = %s ORDER BY log_id DESC LIMIT 1",
                    (ing_id,),
                )
                self.assertEqual(len(logs), 1)
                self.assertEqual(logs[0]["status"], expected_log_status)

                # Recipe submission succeeds with this fallback ingredient and persists NULL nutrition
                rec_resp = self.member_client.post(
                    "/api/recipes",
                    json={
                        "title": f"Fallback Recipe {label} {uuid.uuid4().hex[:5]}",
                        "description": "Công thức vẫn gửi được khi tra cứu AI lỗi.",
                        "categoryId": 1,
                        "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                        "servings": 2,
                        "ingredients": [
                            {"ingredientId": ing_id, "name": ing_name, "amount": 100, "unit": "g"}
                        ],
                        "steps": [{"title": "Bước 1", "description": "Trộn nguyên liệu.", "time": 5}],
                    },
                    headers=conftest_db.auth_headers(self.member_csrf),
                )
                self.assertEqual(rec_resp.status_code, 201, rec_resp.get_data(as_text=True))
                rec = rec_resp.get_json()["recipe"]
                self.tracker.track_recipe(int(rec["id"]))
                self.assertEqual(rec["nutritionStatus"], "missing")
                for col in ("calories", "protein", "fat", "carbs", "fiber"):
                    self.assertIsNone(rec["nutrition"][col])

                # Ingredient surfaces in Admin filter (lookup_failed / pending_lookup & missing_data)
                admin_filter = db_ing["nutrition_status"]
                adm_resp = self.admin_client.get(f"/api/admin/ingredients?filter={admin_filter}")
                self.assertEqual(adm_resp.status_code, 200)
                adm_ids = {int(item["id"]) for item in adm_resp.get_json()["ingredients"]}
                self.assertIn(ing_id, adm_ids)

    def test_suite_d_failure_cooldown_prevents_hammering_external_provider(self) -> None:
        calls = 0

        def failing_provider(_name: str, _hint: str | None = None) -> dict:
            nonlocal calls
            calls += 1
            raise GeminiServiceUnavailable(503, reason="service_unavailable")

        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = failing_provider
        ing_name = f"Cooldown Test {uuid.uuid4().hex[:6]}"

        r1 = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": ing_name, "unit": "g", "forceRetry": False},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(r1.status_code, 200)
        ing_id = int(r1.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(ing_id)
        calls_after_first = calls
        self.assertGreaterEqual(calls_after_first, 1)
        self.assertLessEqual(calls_after_first, 2)

        # Second call within cooldown with forceRetry=False does NOT re-call provider
        r2 = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": ing_name, "unit": "g", "forceRetry": False},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["cacheStatus"], "cooldown_cached")
        self.assertEqual(calls, calls_after_first)

    def test_gate2_lookup_force_retry_recalculates_affected_recipes_and_invalidates_cache(self) -> None:
        ing_name = f"Củ cải đỏ {uuid.uuid4().hex[:6]}"
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = lambda _n, _h=None: (_ for _ in ()).throw(
            TimeoutError("Lookup timeout")
        )
        r_fail = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": ing_name, "unit": "g"},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(r_fail.status_code, 200)
        ing_id = int(r_fail.get_json()["ingredient"]["id"])
        self.tracker.track_ingredient(ing_id)

        recipe_title = f"ForceRetry Recalc {uuid.uuid4().hex[:6]}"
        rec_resp = self.member_client.post(
            "/api/recipes",
            json={
                "title": recipe_title,
                "description": "Công thức chờ forceRetry cập nhật dinh dưỡng.",
                "categoryId": 1,
                "image": "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=800",
                "servings": 2,
                "ingredients": [
                    {"ingredientId": ing_id, "name": ing_name, "amount": 200, "unit": "g"},
                ],
                "steps": [{"title": "Bước 1", "description": "Luộc.", "time": 5}],
            },
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(rec_resp.status_code, 201)
        rec_id = int(rec_resp.get_json()["recipe"]["id"])
        self.tracker.track_recipe(rec_id)
        self.assertEqual(rec_resp.get_json()["recipe"]["nutritionStatus"], "missing")

        cache_key = f"__gate2_cache_{uuid.uuid4().hex[:8]}"
        self.tracker.track_cache_query(cache_key)
        with transaction() as (_, cur):
            cur.execute(
                "INSERT INTO ai_search_cache (query_dish, normalized_json, expires_at) "
                "VALUES (%s, %s, DATE_ADD(UTC_TIMESTAMP(), INTERVAL 1 DAY))",
                (cache_key, json.dumps({"title": recipe_title, "recipeId": rec_id})),
            )

        # Now forceRetry=True succeeds -> must recalculate rec_id & invalidate cache_key
        self.app.config["NUTRITION_LOOKUP_PROVIDER"] = lambda _n, _h=None: {
            "calories": 43.0,
            "protein": 1.6,
            "fat": 0.2,
            "carbs": 9.6,
            "fiber": 2.8,
            "base_unit": "g",
            "source_name": "USDA FoodData Central",
            "source_url": "https://fdc.nal.usda.gov/food-details/170393/nutrients",
        }
        r_ok = self.member_client.post(
            "/api/ingredients/lookup",
            json={"name": ing_name, "unit": "g", "forceRetry": True},
            headers=conftest_db.auth_headers(self.member_csrf),
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
        self.assertEqual(r_ok.get_json()["lookupStatus"], "pending_verification")

        rec_after = self.member_client.get(f"/api/recipes/{rec_id}").get_json()
        self.assertEqual(rec_after["nutritionStatus"], "unverified")
        self.assertEqual(rec_after["nutrition"]["calories"], 43)
        self.assertAlmostEqual(rec_after["nutrition"]["fiber"], 2.8, places=2)
        self.assertIsNone(
            fetch_one("SELECT cache_id FROM ai_search_cache WHERE query_dish = %s", (cache_key,))
        )

    def test_gate2_http_error_classification_and_dict_raw_payload_secret_scrubbing(self) -> None:
        http_cases = [
            (503, "api_error", "AI_SERVICE_UNAVAILABLE"),
            (429, "rate_limited", "AI_RATE_LIMITED"),
            (401, "auth_error", "AI_AUTH_ERROR"),
        ]
        for code, expected_log_status, expected_err_code in http_cases:
            with self.subTest(http_code=code):
                ing_name = f"HTTP {code} {uuid.uuid4().hex[:6]}"

                def raise_http_err(_n: str, _h: str | None = None, _code: int = code):
                    raise HTTPError(
                        "https://example.org/api",
                        _code,
                        f"HTTP {_code}",
                        {},
                        io.BytesIO(b"error"),
                    )

                self.app.config["NUTRITION_LOOKUP_PROVIDER"] = raise_http_err
                resp = self.member_client.post(
                    "/api/ingredients/lookup",
                    json={"name": ing_name, "unit": "g"},
                    headers=conftest_db.auth_headers(self.member_csrf),
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.get_json()
                ing_id = int(data["ingredient"]["id"])
                self.tracker.track_ingredient(ing_id)
                self.assertEqual(data["errorCode"], expected_err_code)
                log_row = fetch_one(
                    "SELECT status, http_status FROM nutrition_lookup_log "
                    "WHERE ingredient_id = %s ORDER BY log_id DESC LIMIT 1",
                    (ing_id,),
                )
                self.assertEqual(log_row["status"], expected_log_status)
                self.assertEqual(int(log_row["http_status"]), code)

        # Verify dict raw_payload and error_message scrub Google/Gemini API keys (AIza...)
        fake_secret = "AIzaSyFakeTestSecretKey1234567890ABCD"
        log_id = nutrition_repo.log_nutrition_lookup(
            ingredient_id=None,
            query_text=f"scrub_test_{uuid.uuid4().hex[:6]}",
            normalized_query=f"scrub test {uuid.uuid4().hex[:6]}",
            provider="test_provider",
            status="auth_error",
            http_status=401,
            error_code="AI_AUTH_ERROR",
            error_message=f"Rejected key={fake_secret}",
            raw_payload={"nested": {"apiKey": fake_secret, "url": f"https://x.test?key={fake_secret}"}},
            duration_ms=1,
        )
        self.tracker.lookup_log_ids.append(int(log_id))
        saved_log = fetch_one(
            "SELECT error_message, raw_payload_json FROM nutrition_lookup_log WHERE log_id = %s",
            (log_id,),
        )
        self.assertNotIn("AIza", saved_log["error_message"] or "")
        self.assertNotIn("AIza", saved_log["raw_payload_json"] or "")
        self.assertIn("[REDACTED]", saved_log["raw_payload_json"] or "")


if __name__ == "__main__":
    unittest.main()
