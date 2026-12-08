# -*- coding: utf-8 -*-
"""Isolated test harness binding exclusively to `cookmate_test` (never `cookmate`)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import uuid
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Force test database BEFORE importing backend.config / backend.extensions
os.environ["MYSQL_DATABASE"] = "cookmate_test"
os.environ.setdefault("APP_ENV", "development")

from werkzeug.security import generate_password_hash  # noqa: E402

from backend.config import Config  # noqa: E402

# Override class attribute in case .env set MYSQL_DATABASE=cookmate via load_dotenv
Config.MYSQL_DATABASE = "cookmate_test"

from backend.extensions import reset_pool_for_tests  # noqa: E402

reset_pool_for_tests()

from app import create_app  # noqa: E402
from backend.database.connection import check_database, fetch_all, fetch_one, transaction  # noqa: E402
from backend.database.schema_upgrade import ensure_runtime_schema  # noqa: E402

TEST_DB_NAME = "cookmate_test"
SEEDED_MAX_RECIPE_ID = 300
SEEDED_MAX_INGREDIENT_ID = 278
SEEDED_MAX_USER_ID = 5
SEEDED_MAX_CATEGORY_ID = 8

_SCHEMA_INITIALIZED = False


def assert_test_database_only() -> None:
    """Fail loudly if the active MySQL connection pool ever points anywhere except `cookmate_test`."""
    Config.MYSQL_DATABASE = TEST_DB_NAME
    os.environ["MYSQL_DATABASE"] = TEST_DB_NAME
    assert Config.MYSQL_DATABASE == TEST_DB_NAME, (
        f"Config.MYSQL_DATABASE must be '{TEST_DB_NAME}', got '{Config.MYSQL_DATABASE}'"
    )
    row = fetch_one("SELECT DATABASE() AS db_name")
    active_db = str((row or {}).get("db_name") or "").strip().lower()
    if active_db != TEST_DB_NAME:
        raise RuntimeError(
            f"SAFETY ABORT: Expected active MySQL database '{TEST_DB_NAME}', got '{active_db}'."
        )


def ensure_test_db_ready() -> None:
    """Verify `cookmate_test` connectivity and apply idempotent runtime schema upgrade once."""
    global _SCHEMA_INITIALIZED
    Config.MYSQL_DATABASE = TEST_DB_NAME
    os.environ["MYSQL_DATABASE"] = TEST_DB_NAME
    if not _SCHEMA_INITIALIZED:
        reset_pool_for_tests()
    assert_test_database_only()
    if not check_database():
        raise RuntimeError("cookmate_test database ping failed.")
    if not _SCHEMA_INITIALIZED:
        result = ensure_runtime_schema()
        if not isinstance(result, dict) or not result.get("ok"):
            raise RuntimeError(f"ensure_runtime_schema() failed on {TEST_DB_NAME}: {result}")
        assert_test_database_only()
        _SCHEMA_INITIALIZED = True


def get_test_app(config_overrides: dict[str, Any] | None = None):
    """Return a Flask app bound strictly to `cookmate_test`."""
    ensure_test_db_ready()
    overrides: dict[str, Any] = {
        "TESTING": True,
        "MYSQL_DATABASE": TEST_DB_NAME,
        "NUTRITION_LOOKUP_PROVIDER": None,
    }
    if config_overrides:
        overrides.update(config_overrides)
    flask_app = create_app(overrides)
    Config.MYSQL_DATABASE = TEST_DB_NAME
    assert_test_database_only()
    return flask_app


def create_temp_user(
    *,
    role: str = "member",
    prefix: str = "test",
    password: str = "CookMateTest#2026",
) -> dict[str, Any]:
    """Create an isolated temporary user in `cookmate_test` for HTTP session tests."""
    ensure_test_db_ready()
    clean_prefix = prefix.lstrip("_") or "test"
    suffix = uuid.uuid4().hex[:10]
    email = f"{clean_prefix}_{role}_{suffix}@cookmate.vn"
    full_name = f"Test {role.title()} {suffix}"
    pw_hash = generate_password_hash(password)
    with transaction() as (_, cur):
        cur.execute(
            "INSERT INTO users (full_name, email, password_hash, role, status, must_change_password, created_at) "
            "VALUES (%s, %s, %s, %s, 'active', 0, UTC_TIMESTAMP())",
            (full_name, email, pw_hash, role),
        )
        user_id = int(cur.lastrowid)
    return {
        "id": user_id,
        "email": email,
        "password": password,
        "role": role,
        "name": full_name,
    }


def login_client(flask_app, email: str, password: str) -> tuple[Any, str]:
    """Log into Flask test_client via POST /api/auth/login and return (client, csrf_token)."""
    client = flask_app.test_client()
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    if resp.status_code != 200:
        raise AssertionError(f"Login failed for {email}: {resp.status_code} {resp.get_data(as_text=True)}")
    data = resp.get_json() or {}
    csrf_token = str(data.get("csrfToken") or "")
    if not csrf_token:
        csrf_resp = client.get("/api/auth/csrf")
        csrf_token = str((csrf_resp.get_json() or {}).get("csrfToken") or "")
    return client, csrf_token


def auth_headers(csrf_token: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf_token, "Content-Type": "application/json"}


class CleanupTracker:
    """Tracks temporary DB records created during a test and cleans them up safely in `cookmate_test`."""

    def __init__(self) -> None:
        self.recipe_ids: list[int] = []
        self.ingredient_ids: list[int] = []
        self.user_ids: list[int] = []
        self.notification_ids: list[int] = []
        self.lookup_log_ids: list[int] = []
        self.cache_queries: list[str] = []
        self._ingredient_snapshots: dict[int, dict[str, Any]] = {}

    def track_recipe(self, recipe_id: int | None) -> int | None:
        if recipe_id is not None and int(recipe_id) > SEEDED_MAX_RECIPE_ID:
            rid = int(recipe_id)
            if rid not in self.recipe_ids:
                self.recipe_ids.append(rid)
        return recipe_id

    def track_ingredient(self, ingredient_id: int | None) -> int | None:
        if ingredient_id is not None and int(ingredient_id) > SEEDED_MAX_INGREDIENT_ID:
            iid = int(ingredient_id)
            if iid not in self.ingredient_ids:
                self.ingredient_ids.append(iid)
        return ingredient_id

    def track_user(self, user_id: int | None) -> int | None:
        if user_id is not None and int(user_id) > SEEDED_MAX_USER_ID:
            uid = int(user_id)
            if uid not in self.user_ids:
                self.user_ids.append(uid)
        return user_id

    def track_cache_query(self, query_dish: str) -> None:
        if query_dish and query_dish not in self.cache_queries:
            self.cache_queries.append(query_dish)

    def snapshot_ingredient(self, ingredient_id: int) -> None:
        iid = int(ingredient_id)
        if iid in self._ingredient_snapshots:
            return
        row = fetch_one("SELECT * FROM ingredients WHERE ingredient_id = %s", (iid,))
        if row:
            self._ingredient_snapshots[iid] = dict(row)

    def cleanup(self) -> None:
        assert_test_database_only()
        with transaction() as (_, cur):
            for rid in list(self.recipe_ids):
                if rid <= SEEDED_MAX_RECIPE_ID:
                    continue
                cur.execute("DELETE FROM user_notifications WHERE recipe_id = %s", (rid,))
                cur.execute("DELETE FROM favorites WHERE recipe_id = %s", (rid,))
                cur.execute("DELETE FROM comments WHERE recipe_id = %s", (rid,))
                cur.execute("UPDATE chat_sessions SET context_recipe_id = NULL WHERE context_recipe_id = %s", (rid,))
                cur.execute("DELETE FROM recipe_sources WHERE recipe_id = %s", (rid,))
                cur.execute("DELETE FROM recipe_steps WHERE recipe_id = %s", (rid,))
                cur.execute("DELETE FROM recipe_ingredients WHERE recipe_id = %s", (rid,))
                cur.execute("DELETE FROM recipes WHERE recipe_id = %s", (rid,))

            for iid in list(self.ingredient_ids):
                if iid <= SEEDED_MAX_INGREDIENT_ID:
                    continue
                cur.execute("DELETE FROM nutrition_lookup_log WHERE ingredient_id = %s", (iid,))
                cur.execute("DELETE FROM user_notifications WHERE ingredient_id = %s", (iid,))
                cur.execute("UPDATE recipe_ingredients SET ingredient_id = NULL WHERE ingredient_id = %s", (iid,))
                cur.execute("DELETE FROM ingredients WHERE ingredient_id = %s", (iid,))

            for iid, snap in self._ingredient_snapshots.items():
                cur.execute(
                    "UPDATE ingredients SET ingredient_name=%s, aliases_json=%s, category=%s, unit=%s, "
                    "base_unit=%s, calories=%s, protein=%s, fat=%s, carbs=%s, fiber=%s, "
                    "nutrition_status=%s, data_source=%s, source_url=%s, verified_by=%s, "
                    "verified_at=%s, last_lookup_at=%s, lookup_error=%s WHERE ingredient_id=%s",
                    (
                        snap["ingredient_name"], snap.get("aliases_json"), snap["category"], snap["unit"],
                        snap.get("base_unit", "g"), snap["calories"], snap["protein"], snap["fat"],
                        snap["carbs"], snap["fiber"], snap.get("nutrition_status", "verified"),
                        snap.get("data_source"), snap.get("source_url"), snap.get("verified_by"),
                        snap.get("verified_at"), snap.get("last_lookup_at"), snap.get("lookup_error"),
                        iid,
                    ),
                )

            for nid in list(self.notification_ids):
                cur.execute("DELETE FROM user_notifications WHERE notification_id = %s", (nid,))

            for lid in list(self.lookup_log_ids):
                cur.execute("DELETE FROM nutrition_lookup_log WHERE log_id = %s", (lid,))

            for q in list(self.cache_queries):
                cur.execute("DELETE FROM ai_search_cache WHERE query_dish = %s", (q,))

            for uid in list(self.user_ids):
                if uid <= SEEDED_MAX_USER_ID:
                    continue
                cur.execute("DELETE FROM user_notifications WHERE user_id = %s OR created_by = %s", (uid, uid))
                cur.execute("DELETE FROM recipes WHERE created_by = %s", (uid,))
                cur.execute("DELETE FROM users WHERE user_id = %s", (uid,))

            cur.execute(
                "UPDATE categories c SET recipe_count = ("
                "SELECT COUNT(*) FROM recipes r WHERE r.category_id = c.category_id AND r.status = 'APPROVED'"
                ")"
            )

        self.recipe_ids.clear()
        self.ingredient_ids.clear()
        self.user_ids.clear()
        self.notification_ids.clear()
        self.lookup_log_ids.clear()
        self.cache_queries.clear()
        self._ingredient_snapshots.clear()


def table_exists(table_name: str) -> bool:
    row = fetch_one(
        "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return bool(row)


def table_columns(table_name: str) -> set[str]:
    rows = fetch_all(
        "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return {str(r["name"]).lower() for r in rows}
