# -*- coding: utf-8 -*-
"""Suite G: Frontend UI contracts, AdminShell SPA invariants, responsive CSS, and static serving E2E."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tests.conftest_db as conftest_db  # noqa: E402


def _read_text(rel_path: str) -> str:
    return (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")


def _extract_inline_scripts(html: str) -> list[str]:
    return [
        m.group(1)
        for m in re.finditer(
            r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]


def _has_top_level_let_or_const(script_body: str) -> list[str]:
    """Detect top-level `let`/`const` outside function/IIFE blocks (which breaks AdminShell SPA re-exec)."""
    hits: list[str] = []
    depth = 0
    for raw_line in script_body.splitlines():
        # Strip single-line comments naively for brace tracking
        line = re.sub(r"//.*$", "", raw_line).strip()
        if depth == 0 and re.match(r"^(let|const)\s+[A-Za-z_$]", line):
            hits.append(raw_line.strip())
        depth += line.count("{") - line.count("}")
        if depth < 0:
            depth = 0
    return hits


class TestUIContractsAndE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = conftest_db.get_test_app()
        cls.client = cls.app.test_client()

    def test_suite_g_flask_serves_all_upgraded_pages_and_assets_200(self) -> None:
        paths = [
            "/",
            "/pages/account/recipe-form.html",
            "/pages/admin/recipe-form.html",
            "/pages/recipe-detail.html",
            "/pages/account/my-recipes.html",
            "/pages/admin/ingredients.html",
            "/pages/admin/review-recipe.html",
            "/assets/js/storage.js",
            "/assets/js/nutrition-form.js",
            "/assets/css/variables.css",
            "/assets/css/pages.css",
            "/assets/css/admin.css",
            "/assets/css/responsive.css",
        ]
        for path in paths:
            with self.subTest(path=path):
                with self.client.get(path) as resp:
                    self.assertEqual(resp.status_code, 200, f"GET {path} returned {resp.status_code}")

    def test_suite_g_no_exposed_api_keys_in_frontend_or_html(self) -> None:
        patterns = (
            re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
            re.compile(r"GEMINI_API_KEY\s*[:=]\s*['\"][^'\"]+['\"]"),
            re.compile(r"USDA_API_KEY\s*[:=]\s*['\"][^'\"]+['\"]"),
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
        )
        scan_files = [PROJECT_ROOT / "index.html"]
        for folder in ("pages", "assets", "templates"):
            base = PROJECT_ROOT / folder
            if base.exists():
                for ext in ("*.html", "*.js", "*.css"):
                    scan_files.extend(base.rglob(ext))

        for fp in scan_files:
            if not fp.is_file():
                continue
            text = fp.read_text(encoding="utf-8", errors="ignore")
            for pat in patterns:
                match = pat.search(text)
                self.assertIsNone(
                    match,
                    f"Potential secret exposed in {fp.relative_to(PROJECT_ROOT)}: {match.group(0) if match else ''}",
                )

    def test_suite_g_storage_js_implements_options_and_all_spec_6_0_methods(self) -> None:
        storage_js = _read_text("assets/js/storage.js")
        self.assertIn("timeoutMs", storage_js)
        self.assertIn("suppressOfflineNotice", storage_js)

        required_methods = (
            "searchIngredients",
            "lookupIngredient",
            "getAdminIngredients",
            "getAdminIngredientDetail",
            "saveAdminIngredient",
            "deleteAdminIngredient",
            "verifyAdminIngredient",
            "rejectAdminIngredient",
            "retryIngredientLookup",
            "requestRecipeClarification",
            "getNotifications",
            "markNotificationRead",
            "refreshCatalogAndRecipes",
        )
        for method in required_methods:
            with self.subTest(method=method):
                self.assertIn(method, storage_js)

    def test_suite_g_recipe_forms_and_nutrition_form_js_contracts(self) -> None:
        nutrition_js = _read_text("assets/js/nutrition-form.js")
        user_form = _read_text("pages/account/recipe-form.html")
        admin_form = _read_text("pages/admin/recipe-form.html")

        # Shared nutrition-form.js contracts
        self.assertIn("CookMateNutritionForm", nutrition_js)
        self.assertIn("searchIngredients", nutrition_js)
        self.assertIn("lookupIngredient", nutrition_js)
        self.assertIn("data-ingredient-id", nutrition_js)
        for state_token in ("found", "loading", "pending_verification"):
            self.assertIn(state_token, nutrition_js)
        self.assertTrue(
            "NO_RELIABLE_SOURCE" in nutrition_js or "no_source" in nutrition_js or "nosource" in nutrition_js,
            "nutrition-form.js must handle NO_RELIABLE_SOURCE/no_source state",
        )
        self.assertTrue(
            "lookup_failed" in nutrition_js or "api_error" in nutrition_js,
            "nutrition-form.js must handle lookup_failed/api_error states",
        )
        # Supported metric units & unsupported prompt
        for unit in ("'g'", "'kg'", "'ml'", "'l'"):
            self.assertTrue(
                unit in nutrition_js or unit.replace("'", '"') in nutrition_js,
                f"Expected unit {unit} in nutrition-form.js",
            )

        # User recipe form loads nutrition-form.js and binds ingredientId
        self.assertIn("nutrition-form.js", user_form)
        self.assertIn("CookMateNutritionForm", user_form)
        self.assertIn("ingredientId", user_form)

        # Admin recipe form loads nutrition-form.js safely (including SPA fallback), binds ingredientId,
        # and does NOT coerce blank amount to 0 via `parseFloat(...) || 0`
        self.assertIn("nutrition-form.js", admin_form)
        self.assertIn("CookMateNutritionForm", admin_form)
        self.assertIn("ingredientId", admin_form)
        self.assertNotRegex(
            admin_form,
            re.compile(r"parseFloat\s*\(\s*amtEl\.value\s*\)\s*\|\|\s*0"),
            "admin/recipe-form.html must not coerce blank amount to 0",
        )

    def test_suite_g_recipe_detail_and_my_recipes_null_safe_and_clarification_contracts(self) -> None:
        detail_html = _read_text("pages/recipe-detail.html")
        my_recipes_html = _read_text("pages/account/my-recipes.html")

        # recipe-detail.html must explicitly distinguish null/undefined from numeric 0
        self.assertNotIn("${r.nutrition ? r.nutrition.calories : 0}", detail_html)
        self.assertNotIn("${r.nutrition ? r.nutrition.fiber : 0}", detail_html)
        self.assertTrue(
            "Chưa có dữ liệu" in detail_html or "Chưa cập nhật" in detail_html or "Thiếu" in detail_html,
            "recipe-detail.html must display missing-data text instead of fake 0",
        )
        for status in ("missing", "partial", "unverified"):
            self.assertIn(status, detail_html)
        self.assertIn("adjustServings", detail_html)

        # my-recipes.html fetches notifications & renders clarification edit link
        self.assertIn("getNotifications", my_recipes_html)
        self.assertIn("clarificationNote", my_recipes_html)
        self.assertIn("recipe-form.html?id=", my_recipes_html)

    def test_suite_g_admin_pages_and_admin_shell_spa_invariants(self) -> None:
        ing_html = _read_text("pages/admin/ingredients.html")
        rev_html = _read_text("pages/admin/review-recipe.html")
        adm_form_html = _read_text("pages/admin/recipe-form.html")

        # 1. AdminShell SPA invariant: NO top-level let/const in inline scripts
        for name, html in (
            ("pages/admin/ingredients.html", ing_html),
            ("pages/admin/review-recipe.html", rev_html),
            ("pages/admin/recipe-form.html", adm_form_html),
        ):
            for idx, script_body in enumerate(_extract_inline_scripts(html)):
                bad_decls = _has_top_level_let_or_const(script_body)
                self.assertEqual(
                    bad_decls,
                    [],
                    f"{name} inline script #{idx} has top-level let/const (breaks AdminShell SPA): {bad_decls}",
                )

        # 2. ingredients.html replaces legacy sync_ingredients & Date.now() pattern
        self.assertNotIn("sync_ingredients", ing_html)
        self.assertNotIn("syncIngredients", ing_html)
        self.assertNotIn("Date.now()", ing_html)
        for method in (
            "getAdminIngredients",
            "getAdminIngredientDetail",
            "saveAdminIngredient",
            "verifyAdminIngredient",
            "rejectAdminIngredient",
            "retryIngredientLookup",
            "deleteAdminIngredient",
            "requestRecipeClarification",
        ):
            self.assertIn(method, ing_html)

        for status_tab in (
            "all",
            "verified",
            "pending_verification",
            "lookup_failed",
            "missing_data",
            "pending_lookup",
            "rejected",
        ):
            self.assertIn(status_tab, ing_html)

        # Modals must use CookMateUI.showModal or .modal-overlay (not .admin-modal-overlay outside .admin-content)
        self.assertTrue(
            "CookMateUI.showModal" in ing_html or "modal-overlay" in ing_html,
            "admin/ingredients.html must use CookMateUI.showModal or .modal-overlay",
        )

        # 3. review-recipe.html null-safe nutrition checks & clarification support
        self.assertIn("requestRecipeClarification", rev_html)
        self.assertIn("nutritionStatus", rev_html)
        self.assertTrue(
            "!== null" in rev_html or "!= null" in rev_html,
            "review-recipe.html must check !== null / != null instead of > 0",
        )
        # Ensure Section D does not gate `0 g` behind `> 0`
        self.assertNotRegex(
            rev_html,
            re.compile(r"nutrition\.protein\s*>\s*0"),
            "review-recipe.html must not hide 0g protein behind > 0",
        )

    def test_suite_g_design_tokens_and_responsive_breakpoints_preserved(self) -> None:
        variables_css = _read_text("assets/css/variables.css")
        components_css = _read_text("assets/css/components.css")
        pages_css = _read_text("assets/css/pages.css")
        admin_css = _read_text("assets/css/admin.css")
        responsive_css = _read_text("assets/css/responsive.css")

        # Preserve CookMate brand colors
        for token in ("#E85D2A", "#2E7D4F", "#FFF9F2", "#292524"):
            self.assertIn(token, variables_css)

        # Responsive breakpoints across mobile (600px/640px), tablet (768px), desktop (1024px)
        combined_css = "\n".join((components_css, pages_css, admin_css, responsive_css))
        self.assertRegex(combined_css, re.compile(r"@media[^{]*(600px|640px)"))
        self.assertRegex(combined_css, re.compile(r"@media[^{]*768px"))
        self.assertRegex(combined_css, re.compile(r"@media[^{]*1024px"))
        self.assertIn("table-responsive", combined_css)


if __name__ == "__main__":
    unittest.main()
