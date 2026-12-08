# -*- coding: utf-8 -*-
"""Suite E: Deterministic unit conversion, independent nutrition math, and completeness states."""

from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tests.conftest_db as conftest_db  # noqa: E402
from backend.services.nutrition_service import (  # noqa: E402
    calculate_recipe_nutrition,
    convert_quantity_to_base,
    sanitize_nutrient_value,
    sanitize_positive_quantity,
)


def _independent_expected(rows: list[dict], servings: int) -> dict[str, int | float | None]:
    """Independent reference arithmetic: D = (Q_base / 100.0) * N100 summed and divided by servings."""
    multipliers = {"g": 1.0, "kg": 1000.0, "ml": 1.0, "l": 1000.0, "lít": 1000.0, "lit": 1000.0}
    fields = ("calories", "protein", "fat", "carbs", "fiber")
    totals = {f: 0.0 for f in fields}
    for row in rows:
        unit_norm = str(row["unit"]).strip().lower()
        q_base = float(row["amount"]) * multipliers[unit_norm]
        for f in fields:
            totals[f] += (q_base / 100.0) * float(row["per100"][f])
    out: dict[str, int | float | None] = {}
    for f in fields:
        avg = totals[f] / servings
        out[f] = int(round(avg)) if f == "calories" else round(avg, 2)
    return out


class TestNutritionUnitConversionAndCalc(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = conftest_db.get_test_app()
        cls.client = cls.app.test_client()

    def test_supported_mass_and_volume_conversions(self) -> None:
        cases = [
            (100, "g", "g", 100.0, "g", "mass"),
            (200, "G", "g", 200.0, "g", "mass"),
            (500, " g ", "g", 500.0, "g", "mass"),
            (1, "kg", "g", 1000.0, "kg", "mass"),
            ("1,5", "KG", "g", 1500.0, "kg", "mass"),
            (100, "ml", "ml", 100.0, "ml", "volume"),
            (250, "ML", "ml", 250.0, "ml", "volume"),
            (1, "l", "ml", 1000.0, "l", "volume"),
            (1, "lít", "ml", 1000.0, "l", "volume"),
            (0.25, "lit", "ml", 250.0, "l", "volume"),
        ]
        for qty, unit, base_unit, expected_base_qty, expected_unit, expected_dim in cases:
            with self.subTest(qty=qty, unit=unit, base_unit=base_unit):
                res = convert_quantity_to_base(qty, unit, base_unit=base_unit)
                self.assertTrue(res["ok"], res)
                self.assertAlmostEqual(res["baseQuantity"], expected_base_qty, places=6)
                self.assertEqual(res["unit"], expected_unit)
                self.assertEqual(res["dimension"], expected_dim)
                self.assertEqual(res["unitStatus"], "valid")

    def test_unsupported_units_and_dimension_mismatch_never_guess(self) -> None:
        for bad_unit in ("quả", "muỗng", "thìa", "cái", "chén", "cup", "", "tô"):
            with self.subTest(unit=bad_unit):
                res = convert_quantity_to_base(2, bad_unit, base_unit="g")
                self.assertFalse(res["ok"])
                self.assertIsNone(res["baseQuantity"])
                self.assertEqual(res["unitStatus"], "unsupported")
                self.assertEqual(res["reason"], "unsupported_unit")

        # Dimension mismatch: ml ingredient measured in g, or g ingredient measured in ml
        mismatch_1 = convert_quantity_to_base(100, "g", base_unit="ml")
        self.assertFalse(mismatch_1["ok"])
        self.assertEqual(mismatch_1["reason"], "unit_dimension_mismatch")

        mismatch_2 = convert_quantity_to_base(100, "ml", base_unit="g")
        self.assertFalse(mismatch_2["ok"])
        self.assertEqual(mismatch_2["reason"], "unit_dimension_mismatch")

    def test_numeric_sanitization_rejects_nan_inf_negative_and_zero_quantities(self) -> None:
        for bad_qty in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), "NaN", "Inf", "", None, "abc", True):
            with self.subTest(qty=bad_qty):
                self.assertIsNone(sanitize_positive_quantity(bad_qty))
                conv = convert_quantity_to_base(bad_qty, "g", base_unit="g")
                self.assertFalse(conv["ok"])
                self.assertEqual(conv["unitStatus"], "missing")
                self.assertEqual(conv["reason"], "invalid_quantity")

        # Nutrient bounds: allows None and explicit 0, rejects negative/non-finite
        self.assertIsNone(sanitize_nutrient_value(None, "fiber", allow_none=True))
        self.assertIsNone(sanitize_nutrient_value("  ", "fiber", allow_none=True))
        self.assertEqual(sanitize_nutrient_value(0, "fiber", allow_none=True), 0.0)
        for bad_nut in (-0.01, -5, float("nan"), float("inf"), "abc", True):
            with self.subTest(nutrient=bad_nut):
                with self.assertRaises(ValueError):
                    sanitize_nutrient_value(bad_nut, "calories", allow_none=True)

    def test_multi_ingredient_multi_serving_exact_math_100g_200g_500g_1kg_ml_l(self) -> None:
        rows = [
            {
                "ingredientId": 3,
                "name": "Thịt bò",
                "amount": 200,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 250.0, "protein": 26.1, "fat": 15.0, "carbs": 0.0, "fiber": 0.0},
            },
            {
                "ingredientId": 8,
                "name": "Cà chua",
                "amount": 500,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 18.0, "protein": 0.9, "fat": 0.2, "carbs": 3.9, "fiber": 1.2},
            },
            {
                "ingredientId": 1,
                "name": "Thịt heo (nạc)",
                "amount": 1,
                "unit": "kg",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 143.0, "protein": 26.2, "fat": 3.5, "carbs": 0.0, "fiber": 0.0},
            },
            {
                "ingredientId": 13,
                "name": "Nước mắm",
                "amount": 100,
                "unit": "ml",
                "baseUnit": "ml",
                "nutritionStatus": "verified",
                "per100": {"calories": 52.0, "protein": 10.0, "fat": 0.0, "carbs": 3.0, "fiber": 0.0},
            },
            {
                "ingredientId": 26,
                "name": "Nước cốt dừa",
                "amount": 250,
                "unit": "ml",
                "baseUnit": "ml",
                "nutritionStatus": "verified",
                "per100": {"calories": 230.0, "protein": 2.3, "fat": 23.8, "carbs": 5.5, "fiber": 2.2},
            },
            {
                "ingredientId": 45,
                "name": "Nước lọc",
                "amount": 1,
                "unit": "l",
                "baseUnit": "ml",
                "nutritionStatus": "verified",
                "per100": {"calories": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0, "fiber": 0.0},
            },
        ]

        for servings in (1, 3, 4):
            with self.subTest(servings=servings):
                expected = _independent_expected(rows, servings)
                calc = calculate_recipe_nutrition(rows, servings=servings)
                self.assertEqual(calc["nutritionStatus"], "complete")
                self.assertEqual(calc["missingFields"], [])
                self.assertEqual(calc["perServing"]["calories"], expected["calories"])
                for macro in ("protein", "fat", "carbs", "fiber"):
                    self.assertAlmostEqual(calc["perServing"][macro], expected[macro], places=2)

    def test_missing_calories_only_keeps_calories_null_and_computes_macros(self) -> None:
        rows = [
            {
                "ingredientId": 5001,
                "name": "Nguyên liệu thiếu calo",
                "amount": 200,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": None, "protein": 12.5, "fat": 3.0, "carbs": 20.0, "fiber": 4.0},
            }
        ]
        calc = calculate_recipe_nutrition(rows, servings=2)
        self.assertEqual(calc["nutritionStatus"], "partial")
        self.assertEqual(calc["missingFields"], ["calories"])
        self.assertIsNone(calc["perServing"]["calories"])
        self.assertIsNone(calc["totals"]["calories"])
        self.assertAlmostEqual(calc["perServing"]["protein"], 12.5, places=2)
        self.assertAlmostEqual(calc["perServing"]["fat"], 3.0, places=2)
        self.assertAlmostEqual(calc["perServing"]["carbs"], 20.0, places=2)
        self.assertAlmostEqual(calc["perServing"]["fiber"], 4.0, places=2)

    def test_missing_fiber_only_computes_other_macros_and_marks_fiber_insufficient(self) -> None:
        rows = [
            {
                "ingredientId": 3,
                "name": "Thịt bò",
                "amount": 200,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 250.0, "protein": 26.1, "fat": 15.0, "carbs": 0.0, "fiber": 0.0},
            },
            {
                "ingredientId": 5002,
                "name": "Hạt chia",
                "amount": 20,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 486.0, "protein": 16.5, "fat": 30.7, "carbs": 42.1, "fiber": None},
            },
        ]
        calc = calculate_recipe_nutrition(rows, servings=2)
        # Expected: calories = (500 + 97.2)/2 = 298.6 -> 299
        # protein = (52.2 + 3.3)/2 = 27.75
        # fat = (30.0 + 6.14)/2 = 18.07
        # carbs = (0 + 8.42)/2 = 4.21
        self.assertEqual(calc["nutritionStatus"], "partial")
        self.assertEqual(calc["missingFields"], ["fiber"])
        self.assertEqual(calc["perServing"]["calories"], 299)
        self.assertAlmostEqual(calc["perServing"]["protein"], 27.75, places=2)
        self.assertAlmostEqual(calc["perServing"]["fat"], 18.07, places=2)
        self.assertAlmostEqual(calc["perServing"]["carbs"], 4.21, places=2)
        self.assertIsNone(calc["perServing"]["fiber"])
        self.assertIsNone(calc["totals"]["fiber"])

    def test_mixed_valid_and_unsupported_unit_preserves_partial_and_nullifies_complete_totals(self) -> None:
        rows = [
            {
                "ingredientId": 3,
                "name": "Thịt bò",
                "amount": 200,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 250.0, "protein": 26.1, "fat": 15.0, "carbs": 0.0, "fiber": 0.0},
            },
            {
                "ingredientId": 15,
                "name": "Hành lá",
                "amount": 2,
                "unit": "cây",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 32.0, "protein": 1.8, "fat": 0.2, "carbs": 7.3, "fiber": 2.6},
            },
        ]
        calc = calculate_recipe_nutrition(rows, servings=2)
        self.assertEqual(calc["nutritionStatus"], "partial")
        self.assertEqual(len(calc["unsupportedUnits"]), 1)
        self.assertEqual(calc["unsupportedUnits"][0]["reason"], "unsupported_unit")
        for f in ("calories", "protein", "fat", "carbs", "fiber"):
            self.assertIsNone(calc["perServing"][f])
        # Partial contribution from Thị bò (200g / 2 servings = 100g per serving) is preserved
        self.assertEqual(calc["partialPerServing"]["calories"], 250)
        self.assertAlmostEqual(calc["partialPerServing"]["protein"], 26.1, places=2)

    def test_unverified_ingredient_marks_status_unverified(self) -> None:
        rows = [
            {
                "ingredientId": 5003,
                "name": "Hạt diêm mạch",
                "amount": 100,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "pending_verification",
                "per100": {"calories": 368.0, "protein": 14.1, "fat": 6.1, "carbs": 64.2, "fiber": 7.0},
            }
        ]
        calc = calculate_recipe_nutrition(rows, servings=2)
        self.assertEqual(calc["nutritionStatus"], "unverified")
        self.assertEqual(calc["missingFields"], [])
        self.assertEqual(len(calc["unverifiedIngredients"]), 1)
        self.assertEqual(calc["perServing"]["calories"], 184)
        self.assertAlmostEqual(calc["perServing"]["protein"], 7.05, places=2)

    def test_explicit_zero_calorie_ingredients_stay_zero_not_null(self) -> None:
        rows = [
            {
                "ingredientId": 34,
                "name": "Muối",
                "amount": 10,
                "unit": "g",
                "baseUnit": "g",
                "nutritionStatus": "verified",
                "per100": {"calories": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0, "fiber": 0.0},
            },
            {
                "ingredientId": 45,
                "name": "Nước lọc",
                "amount": 250,
                "unit": "ml",
                "baseUnit": "ml",
                "nutritionStatus": "verified",
                "per100": {"calories": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0, "fiber": 0.0},
            },
        ]
        calc = calculate_recipe_nutrition(rows, servings=1)
        self.assertEqual(calc["nutritionStatus"], "complete")
        self.assertEqual(calc["missingFields"], [])
        self.assertEqual(calc["perServing"]["calories"], 0)
        for macro in ("protein", "fat", "carbs", "fiber"):
            self.assertIsNotNone(calc["perServing"][macro])
            self.assertEqual(calc["perServing"][macro], 0.0)

    def test_failed_and_pending_lookup_ingredients_yield_missing_status(self) -> None:
        for st in ("pending_lookup", "lookup_failed", "rejected"):
            with self.subTest(nutrition_status=st):
                rows = [
                    {
                        "ingredientId": 5004,
                        "name": "Gia vị lạ",
                        "amount": 100,
                        "unit": "g",
                        "baseUnit": "g",
                        "nutritionStatus": st,
                        "per100": {"calories": 100.0, "protein": 5.0, "fat": 1.0, "carbs": 10.0, "fiber": 1.0},
                    }
                ]
                calc = calculate_recipe_nutrition(rows, servings=1)
                self.assertEqual(calc["nutritionStatus"], "missing")
                for f in ("calories", "protein", "fat", "carbs", "fiber"):
                    self.assertIsNone(calc["perServing"][f])

    def test_api_nutrition_estimate_endpoint_returns_deterministic_result(self) -> None:
        # POST /api/nutrition/estimate with Thịt bò (id=3) 200g + Cà chua (id=8) 100g, servings=2
        resp = self.client.post(
            "/api/nutrition/estimate",
            json={
                "servings": 2,
                "ingredients": [
                    {"ingredientId": 3, "name": "Thịt bò", "amount": 200, "unit": "g"},
                    {"ingredientId": 8, "name": "Cà chua", "amount": 100, "unit": "g"},
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["nutritionStatus"], "complete")
        self.assertEqual(data["missingFields"], [])
        # Thịt bò 200g: 500 kcal, P=52.2, F=30.0, C=0, Fiber=0
        # Cà chua 100g: 18 kcal, P=0.9, F=0.2, C=3.9, Fiber=1.2
        # Total / 2 servings: Cal=259, P=26.55, F=15.1, C=1.95, Fiber=0.6
        self.assertEqual(data["nutrition"]["calories"], 259)
        self.assertAlmostEqual(data["nutrition"]["protein"], 26.55, places=2)
        self.assertAlmostEqual(data["nutrition"]["fat"], 15.1, places=2)
        self.assertAlmostEqual(data["nutrition"]["carbs"], 1.95, places=2)
        self.assertAlmostEqual(data["nutrition"]["fiber"], 0.6, places=2)
        self.assertIn("rows", data)
        self.assertEqual(len(data["rows"]), 2)


if __name__ == "__main__":
    unittest.main()
