# -*- coding: utf-8 -*-
"""Deterministic Vietnamese ingredient matching, unit conversion, and recipe nutrition calculation."""

from __future__ import annotations

import difflib
import json
import math
import re
import unicodedata
from typing import Any, Iterable

NUTRIENT_FIELDS: tuple[str, ...] = ("calories", "protein", "fat", "carbs", "fiber")

SUPPORTED_UNITS: dict[str, tuple[str, str, float]] = {
    "g": ("g", "mass", 1.0),
    "kg": ("kg", "mass", 1000.0),
    "ml": ("ml", "volume", 1.0),
    "l": ("l", "volume", 1000.0),
    "lít": ("l", "volume", 1000.0),
    "lit": ("l", "volume", 1000.0),
}

_SEARCH_WORD_CHAR = r"0-9a-zA-ZÀ-ỹ"


def normalize_nfc(text: Any) -> str:
    """Normalize text to lowercase Unicode NFC with collapsed whitespace."""
    raw = unicodedata.normalize("NFC", str(text or "")).lower()
    return " ".join(raw.split())


def normalize_ascii(text: Any) -> str:
    """Normalize Vietnamese text to lowercase ASCII (đ->d, strip combining marks, collapse punctuation)."""
    raw = unicodedata.normalize("NFKC", str(text or "")).lower().replace("đ", "d")
    stripped = "".join(ch for ch in unicodedata.normalize("NFD", raw) if unicodedata.category(ch) != "Mn")
    collapsed = re.sub(r"[^a-z0-9]+", " ", stripped)
    return re.sub(r"\s+", " ", collapsed).strip()


def _has_whole_phrase(haystack: str, needle: str, *, is_ascii: bool = False) -> bool:
    if not haystack or not needle:
        return False
    cls = r"a-z0-9" if is_ascii else _SEARCH_WORD_CHAR
    return bool(re.search(rf"(?<![{cls}]){re.escape(needle)}(?![{cls}])", haystack))


def parse_aliases(raw_aliases: Any) -> list[str]:
    """Parse aliases from list, JSON array string, or delimited text without duplicates."""
    if raw_aliases is None:
        return []
    items: list[Any]
    if isinstance(raw_aliases, (list, tuple, set)):
        items = list(raw_aliases)
    elif isinstance(raw_aliases, str):
        stripped = raw_aliases.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                items = parsed if isinstance(parsed, list) else [stripped]
            except (TypeError, ValueError):
                items = re.split(r"[,;]+", stripped)
        else:
            items = re.split(r"[,;]+", stripped)
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = " ".join(unicodedata.normalize("NFC", str(item or "")).split())
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def build_synonym_map(synonym_rows: Iterable[dict[str, Any]] | None) -> dict[str, set[str]]:
    """Build a bidirectional synonym map keyed by both normalized NFC and ASCII forms."""
    mapping: dict[str, set[str]] = {}
    if not synonym_rows:
        return mapping
    for row in synonym_rows:
        if not isinstance(row, dict):
            continue
        canonical = str(row.get("canonical_term") or row.get("canonical") or "").strip()
        variant = str(row.get("variant_term") or row.get("variant") or "").strip()
        if not canonical or not variant:
            continue
        c_nfc, c_asc = normalize_nfc(canonical), normalize_ascii(canonical)
        v_nfc, v_asc = normalize_nfc(variant), normalize_ascii(variant)
        for src in (c_nfc, c_asc):
            if src:
                bucket = mapping.setdefault(src, set())
                if v_nfc:
                    bucket.add(v_nfc)
                if v_asc:
                    bucket.add(v_asc)
        for src in (v_nfc, v_asc):
            if src:
                bucket = mapping.setdefault(src, set())
                if c_nfc:
                    bucket.add(c_nfc)
                if c_asc:
                    bucket.add(c_asc)
    return mapping


def _to_nullable_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def infer_base_unit(unit_text: Any) -> str:
    low = normalize_nfc(unit_text)
    if "ml" in low or re.search(r"(?<![a-z])l(?:it|ít)?(?![a-z])", low):
        return "ml"
    return "g"


def format_ingredient_record(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize an ingredient DB row into the canonical API/service dictionary."""
    aliases = parse_aliases(row.get("aliases") if "aliases" in row else row.get("aliases_json"))
    raw_unit = str(row.get("unit") or "").strip()
    base_unit = str(row.get("base_unit") or row.get("baseUnit") or "").strip().lower()
    if base_unit not in ("g", "ml"):
        base_unit = infer_base_unit(raw_unit)
    if not raw_unit:
        raw_unit = f"100{base_unit}"

    return {
        "id": int(row["ingredient_id"]) if "ingredient_id" in row else int(row["id"]),
        "name": str(row.get("ingredient_name") if "ingredient_name" in row else row.get("name") or ""),
        "aliases": aliases,
        "category": str(row.get("category") or "Khác"),
        "unit": raw_unit,
        "baseUnit": base_unit,
        "calories": _to_nullable_float(row.get("calories")),
        "protein": _to_nullable_float(row.get("protein")),
        "fat": _to_nullable_float(row.get("fat")),
        "carbs": _to_nullable_float(row.get("carbs")),
        "fiber": _to_nullable_float(row.get("fiber")),
        "popular": bool(row.get("is_popular", row.get("popular", False))),
        "nutritionStatus": str(row.get("nutrition_status") or row.get("nutritionStatus") or "verified"),
        "dataSource": row.get("data_source") if "data_source" in row else row.get("dataSource"),
        "sourceUrl": row.get("source_url") if "source_url" in row else row.get("sourceUrl"),
    }


def _expand_parenthesized_variants(name_nfc: str) -> list[str]:
    m = re.match(r"^(.+?)\s*\(\s*([^)]+)\s*\)$", name_nfc)
    if not m:
        return []
    base = " ".join(m.group(1).split())
    cut = " ".join(m.group(2).split())
    if not base or not cut:
        return []
    variants = [f"{base} {cut}"]
    base_parts = base.split()
    if len(base_parts) >= 2 and base_parts[0] == "thịt":
        species = " ".join(base_parts[1:])
        variants.append(f"{cut} {species}")
        variants.append(f"thịt {cut} {species}")
    if cut in ("nạc", "ức"):
        variants.append(base)
    else:
        variants.append(cut)
    return variants


def _candidate_alias_sets(
    name_nfc: str,
    name_ascii: str,
    aliases: list[str],
    syn_map: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    alias_nfc: set[str] = set()
    alias_ascii: set[str] = set()
    all_seed_aliases = [*aliases, *_expand_parenthesized_variants(name_nfc)]
    for alias in all_seed_aliases:
        a_nfc = normalize_nfc(alias)
        a_asc = normalize_ascii(alias)
        if a_nfc and a_nfc != name_nfc:
            alias_nfc.add(a_nfc)
        if a_asc and a_asc != name_ascii:
            alias_ascii.add(a_asc)

    # Expand bidirectional synonyms from the ingredient name and its explicit/parenthesized aliases
    lookup_keys = {k for k in (name_nfc, name_ascii, *alias_nfc, *alias_ascii) if k}
    for key in lookup_keys:
        for mapped in syn_map.get(key, ()):
            m_nfc = normalize_nfc(mapped)
            m_asc = normalize_ascii(mapped)
            if m_nfc and m_nfc != name_nfc:
                alias_nfc.add(m_nfc)
            if m_asc and m_asc != name_ascii:
                alias_ascii.add(m_asc)
    return alias_nfc, alias_ascii


def search_ingredients_in_db(
    query: str,
    candidates: Iterable[dict[str, Any]],
    synonyms: dict[str, set[str]] | Iterable[dict[str, Any]] | None = None,
    limit: int = 15,
    *,
    min_score: int = 500,
) -> list[dict[str, Any]]:
    """
    Search candidate ingredients by:
      1. Exact NFC match on ingredient_name -> 1000 ('exact')
      2. Exact ASCII (unaccented) match -> 950 ('unaccented')
      3. Exact synonym / alias match -> 900 ('alias')
      4. Prefix / whole-word phrase match -> 750..850 ('prefix' | 'phrase')
      5. Substring / token overlap -> 600..740 ('partial')
      6. Fuzzy match (SequenceMatcher >= 0.72) -> 500..599 ('fuzzy')
    """
    q_nfc = normalize_nfc(query)
    q_ascii = normalize_ascii(query)
    if not q_nfc and not q_ascii:
        return []

    if isinstance(synonyms, dict):
        syn_map = synonyms
    else:
        syn_map = build_synonym_map(synonyms)

    q_tokens_asc = set(q_ascii.split()) if q_ascii else set()
    scored_results: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []

    for raw in candidates:
        item = format_ingredient_record(raw)
        name_nfc = normalize_nfc(item["name"])
        name_ascii = normalize_ascii(item["name"])
        if not name_nfc and not name_ascii:
            continue
        alias_nfc_set, alias_ascii_set = _candidate_alias_sets(name_nfc, name_ascii, item["aliases"], syn_map)

        score = 0
        match_type = ""

        # 1. Exact NFC match
        if q_nfc and q_nfc == name_nfc:
            score, match_type = 1000, "exact"
        # 2. Exact ASCII (unaccented) match
        elif q_ascii and q_ascii == name_ascii:
            score, match_type = 950, "unaccented"
        # 3. Exact synonym / alias match
        elif (q_nfc and q_nfc in alias_nfc_set) or (q_ascii and q_ascii in alias_ascii_set):
            score, match_type = 900, "alias"
        else:
            # 4. Prefix / whole-word phrase match (750..850)
            if (q_nfc and name_nfc.startswith(q_nfc)) or (q_ascii and name_ascii.startswith(q_ascii)):
                len_diff = max(0, len(name_ascii) - len(q_ascii))
                score = max(810, 850 - min(40, len_diff))
                match_type = "prefix"
            elif any(
                (q_nfc and a.startswith(q_nfc)) or (q_ascii and a.startswith(q_ascii))
                for a in (*alias_nfc_set, *alias_ascii_set)
            ):
                score = 805
                match_type = "prefix"
            elif (q_nfc and _has_whole_phrase(name_nfc, q_nfc)) or (
                q_ascii and _has_whole_phrase(name_ascii, q_ascii, is_ascii=True)
            ):
                score = 785
                match_type = "phrase"
            elif any(
                (q_nfc and _has_whole_phrase(a, q_nfc))
                for a in alias_nfc_set
            ) or any(
                (q_ascii and _has_whole_phrase(a, q_ascii, is_ascii=True))
                for a in alias_ascii_set
            ):
                score = 765
                match_type = "phrase"
            else:
                # 5. Substring / token overlap (600..740)
                best_partial = 0
                if q_ascii and len(q_ascii) >= 2:
                    all_targets_asc = [name_ascii, *alias_ascii_set]
                    for target in all_targets_asc:
                        if not target:
                            continue
                        if q_ascii in target or (len(target) >= 3 and _has_whole_phrase(q_ascii, target, is_ascii=True)):
                            overlap_ratio = min(len(q_ascii), len(target)) / max(len(q_ascii), len(target))
                            best_partial = max(best_partial, 640 + int(round(overlap_ratio * 100)))
                        if q_tokens_asc:
                            t_tokens = set(target.split())
                            inter = len(q_tokens_asc & t_tokens)
                            if inter > 0:
                                union = len(q_tokens_asc | t_tokens)
                                coverage = inter / len(q_tokens_asc)
                                jaccard = inter / union if union else 0.0
                                if coverage == 1.0 or (len(q_tokens_asc) >= 3 and coverage >= 0.6):
                                    seq_ratio = difflib.SequenceMatcher(None, q_ascii, target).ratio()
                                    token_score = 600 + int(
                                        round((coverage * 0.55 + jaccard * 0.20 + seq_ratio * 0.25) * 135)
                                    )
                                    best_partial = max(best_partial, min(740, token_score))
                if best_partial >= 600:
                    score = min(740, best_partial)
                    match_type = "partial"
                elif q_ascii and len(q_ascii) >= 3:
                    # 6. Fuzzy match (difflib.SequenceMatcher >= 0.72 on normalized ASCII, bounded by token length)
                    best_ratio = 0.0
                    q_tok_count = len(q_tokens_asc)
                    for target in (name_ascii, *alias_ascii_set):
                        if not target:
                            continue
                        t_tok_count = len(target.split())
                        if abs(q_tok_count - t_tok_count) > 2:
                            continue
                        if min(len(q_ascii), len(target)) / max(len(q_ascii), len(target)) < 0.5:
                            continue
                        ratio = difflib.SequenceMatcher(None, q_ascii, target).ratio()
                        if ratio > best_ratio:
                            best_ratio = ratio
                    if best_ratio >= 0.72:
                        score = min(599, 500 + int(round(((best_ratio - 0.72) / 0.28) * 99)))
                        match_type = "fuzzy"

        if score >= min_score:
            is_verified = 1 if item["nutritionStatus"] == "verified" else 0
            is_popular = 1 if item["popular"] else 0
            sort_key = (-score, -is_verified, -is_popular, name_nfc)
            scored_results.append((sort_key, {**item, "matchType": match_type, "score": score}))

    scored_results.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in scored_results[: max(1, int(limit or 15))]]


def find_exact_or_alias_match(
    query: str,
    candidates: Iterable[dict[str, Any]],
    synonyms: dict[str, set[str]] | Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Strict DB/alias lookup for lookup_or_create_ingredient (score >= 900 only; never fuzzy)."""
    matches = search_ingredients_in_db(query, candidates, synonyms=synonyms, limit=5, min_score=900)
    return matches[0] if matches else None


def sanitize_positive_quantity(value: Any) -> float | None:
    """Parse a positive finite quantity within DECIMAL(10,3) bounds [0.001, 1_000_000], else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if "," in cleaned and "." not in cleaned:
            cleaned = cleaned.replace(",", ".", 1)
        try:
            num = float(cleaned)
        except ValueError:
            return None
    else:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(num) or num < 0.001 or num > 1000000.0:
        return None
    return float(num)


def sanitize_nutrient_value(value: Any, field_name: str = "nutrient", *, allow_none: bool = True) -> float | None:
    """Validate non-negative finite nutrient values (preserving None when missing)."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"Thiếu giá trị {field_name}.")
    if isinstance(value, bool):
        raise ValueError(f"Giá trị {field_name} không hợp lệ.")
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            if allow_none:
                return None
            raise ValueError(f"Thiếu giá trị {field_name}.")
        if "," in cleaned and "." not in cleaned:
            cleaned = cleaned.replace(",", ".", 1)
        try:
            num = float(cleaned)
        except ValueError as exc:
            raise ValueError(f"Giá trị {field_name} phải là số hợp lệ.") from exc
    else:
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Giá trị {field_name} phải là số hợp lệ.") from exc
    if not math.isfinite(num) or num < 0:
        raise ValueError(f"Giá trị {field_name} phải là số không âm hợp lệ.")
    return round(float(num), 2)


def normalize_unit(unit: Any) -> dict[str, Any] | None:
    """Return canonical unit, dimension ('mass'|'volume'), and base multiplier, or None if unsupported."""
    cleaned = normalize_nfc(unit)
    if not cleaned:
        return None
    spec = SUPPORTED_UNITS.get(cleaned)
    if not spec:
        return None
    canonical, dimension, multiplier = spec
    return {"unit": canonical, "dimension": dimension, "multiplier": multiplier}


def convert_quantity_to_base(quantity: Any, unit: Any, base_unit: str | None = None) -> dict[str, Any]:
    """Deterministically convert a recipe ingredient quantity+unit into base_unit (g or ml)."""
    qty = sanitize_positive_quantity(quantity)
    raw_unit = str(unit or "").strip()
    if qty is None:
        return {
            "ok": False,
            "quantity": None,
            "baseQuantity": None,
            "unit": raw_unit,
            "dimension": None,
            "unitStatus": "missing",
            "reason": "invalid_quantity",
        }

    norm = normalize_unit(raw_unit)
    if norm is None:
        return {
            "ok": False,
            "quantity": qty,
            "baseQuantity": None,
            "unit": raw_unit,
            "dimension": None,
            "unitStatus": "unsupported",
            "reason": "unsupported_unit",
        }

    if base_unit in ("g", "ml"):
        expected_dim = "mass" if base_unit == "g" else "volume"
        if norm["dimension"] != expected_dim:
            return {
                "ok": False,
                "quantity": qty,
                "baseQuantity": None,
                "unit": norm["unit"],
                "dimension": norm["dimension"],
                "unitStatus": "unsupported",
                "reason": "unit_dimension_mismatch",
            }

    return {
        "ok": True,
        "quantity": qty,
        "baseQuantity": qty * norm["multiplier"],
        "unit": norm["unit"],
        "dimension": norm["dimension"],
        "unitStatus": "valid",
        "reason": None,
    }


def _round_nutrient(field: str, value: float) -> int | float:
    return int(round(value)) if field == "calories" else round(value, 2)


def _extract_row_ingredient_info(row: dict[str, Any]) -> dict[str, Any]:
    nested = row.get("ingredient") if isinstance(row.get("ingredient"), dict) else {}
    per100 = row.get("per100") if isinstance(row.get("per100"), dict) else {}

    ingredient_id = row.get("ingredientId") if "ingredientId" in row else row.get("ingredient_id")
    if ingredient_id is not None:
        try:
            ingredient_id = int(ingredient_id)
            if ingredient_id <= 0:
                ingredient_id = None
        except (TypeError, ValueError):
            ingredient_id = None

    name = str(
        row.get("name")
        or row.get("ingredient_name")
        or nested.get("name")
        or nested.get("ingredient_name")
        or ""
    ).strip()

    status = str(
        nested.get("nutritionStatus")
        or nested.get("nutrition_status")
        or row.get("ingredientNutritionStatus")
        or row.get("ingredient_nutrition_status")
        or row.get("nutritionStatus")
        or row.get("nutrition_status")
        or ("verified" if ingredient_id is not None else "pending_lookup")
    ).strip().lower()

    base_unit = str(
        nested.get("baseUnit")
        or nested.get("base_unit")
        or row.get("baseUnit")
        or row.get("base_unit")
        or ""
    ).strip().lower()
    if base_unit not in ("g", "ml"):
        ing_unit = nested.get("unit") or row.get("ingredientUnit") or row.get("ingredient_unit")
        base_unit = infer_base_unit(ing_unit) if ing_unit else None

    nutrients: dict[str, float | None] = {}
    for field in NUTRIENT_FIELDS:
        if field in per100:
            raw_val = per100.get(field)
        elif field in nested:
            raw_val = nested.get(field)
        elif f"ingredient_{field}" in row:
            raw_val = row.get(f"ingredient_{field}")
        else:
            raw_val = row.get(field)
        nutrients[field] = _to_nullable_float(raw_val)

    return {
        "ingredient_id": ingredient_id,
        "name": name,
        "nutrition_status": status,
        "base_unit": base_unit,
        "nutrients": nutrients,
    }


def calculate_recipe_nutrition(rows: Iterable[dict[str, Any]], servings: Any = 1) -> dict[str, Any]:
    """
    Deterministically calculate recipe totals, per-serving nutrition, partial sums,
    missing fields, and completeness status without ever coercing NULL to 0.
    """
    try:
        servings_float = float(servings or 1)
        servings_int = max(1, int(servings_float)) if math.isfinite(servings_float) and servings_float >= 1 else 1
    except (TypeError, ValueError):
        servings_int = 1

    partial_sums: dict[str, float] = {k: 0.0 for k in NUTRIENT_FIELDS}
    partial_counts: dict[str, int] = {k: 0 for k in NUTRIENT_FIELDS}
    null_nutrient_seen: dict[str, bool] = {k: False for k in NUTRIENT_FIELDS}

    unlinked_ingredients: list[dict[str, Any]] = []
    unverified_ingredients: list[dict[str, Any]] = []
    failed_or_missing_ingredients: list[dict[str, Any]] = []
    unsupported_units: list[dict[str, Any]] = []
    row_results: list[dict[str, Any]] = []

    for idx, raw_row in enumerate(rows):
        if not isinstance(raw_row, dict):
            continue
        info = _extract_row_ingredient_info(raw_row)
        raw_qty = raw_row.get("quantity") if raw_row.get("quantity") is not None else raw_row.get("amount")
        raw_unit = raw_row.get("unit")
        conv = convert_quantity_to_base(raw_qty, raw_unit, base_unit=info["base_unit"])

        row_nutrients: dict[str, float | None] = {k: None for k in NUTRIENT_FIELDS}
        row_reason: str | None = None

        if info["ingredient_id"] is None:
            row_reason = "unlinked_ingredient"
            unlinked_ingredients.append({
                "index": idx,
                "name": info["name"],
                "amount": str(raw_row.get("amount") if raw_row.get("amount") not in (None, "") else (raw_qty if raw_qty is not None else "")),
                "unit": str(raw_unit or ""),
            })
        elif info["nutrition_status"] in ("pending_lookup", "lookup_failed", "rejected"):
            row_reason = f"ingredient_{info['nutrition_status']}"
            failed_or_missing_ingredients.append({
                "index": idx,
                "ingredientId": info["ingredient_id"],
                "name": info["name"],
                "nutritionStatus": info["nutrition_status"],
            })
        else:
            if info["nutrition_status"] == "pending_verification":
                unverified_ingredients.append({
                    "index": idx,
                    "ingredientId": info["ingredient_id"],
                    "name": info["name"],
                    "nutritionStatus": info["nutrition_status"],
                })

            if not conv["ok"]:
                row_reason = str(conv["reason"] or "unsupported_unit")
                unsupported_units.append({
                    "index": idx,
                    "ingredientId": info["ingredient_id"],
                    "name": info["name"],
                    "amount": str(raw_row.get("amount") if raw_row.get("amount") not in (None, "") else (raw_qty if raw_qty is not None else "")),
                    "unit": str(raw_unit or ""),
                    "baseUnit": info["base_unit"],
                    "reason": row_reason,
                })
            else:
                q_base = float(conv["baseQuantity"])
                for field in NUTRIENT_FIELDS:
                    n100 = info["nutrients"][field]
                    if n100 is None:
                        null_nutrient_seen[field] = True
                        row_nutrients[field] = None
                    else:
                        contrib = (q_base / 100.0) * float(n100)
                        partial_sums[field] += contrib
                        partial_counts[field] += 1
                        row_nutrients[field] = _round_nutrient(field, contrib)

        row_results.append({
            "index": idx,
            "ingredientId": info["ingredient_id"],
            "name": info["name"],
            "quantity": conv["quantity"],
            "unit": conv["unit"],
            "baseUnit": info["base_unit"],
            "baseQuantity": conv["baseQuantity"],
            "unitStatus": conv["unitStatus"],
            "nutritionStatus": info["nutrition_status"] if info["ingredient_id"] is not None else "unlinked",
            "reason": row_reason,
            "nutrients": row_nutrients,
        })

    partial_totals: dict[str, int | float | None] = {}
    partial_per_serving: dict[str, int | float | None] = {}
    for field in NUTRIENT_FIELDS:
        if partial_counts[field] > 0:
            partial_totals[field] = _round_nutrient(field, partial_sums[field])
            partial_per_serving[field] = _round_nutrient(field, partial_sums[field] / servings_int)
        else:
            partial_totals[field] = None
            partial_per_serving[field] = None

    has_blocking_row_issue = bool(unlinked_ingredients or unsupported_units or failed_or_missing_ingredients)
    totals: dict[str, int | float | None] = {}
    per_serving: dict[str, int | float | None] = {}
    missing_fields: list[str] = []

    if not row_results:
        missing_fields = list(NUTRIENT_FIELDS)
        for field in NUTRIENT_FIELDS:
            totals[field] = None
            per_serving[field] = None
    else:
        for field in NUTRIENT_FIELDS:
            if has_blocking_row_issue or null_nutrient_seen[field] or partial_counts[field] == 0:
                missing_fields.append(field)
                totals[field] = None
                per_serving[field] = None
            else:
                totals[field] = _round_nutrient(field, partial_sums[field])
                per_serving[field] = _round_nutrient(field, partial_sums[field] / servings_int)

    if all(v is None for v in partial_totals.values()):
        nutrition_status = "missing"
    elif missing_fields or has_blocking_row_issue:
        nutrition_status = "partial"
    elif unverified_ingredients:
        nutrition_status = "unverified"
    else:
        nutrition_status = "complete"

    nutrition_missing = {
        "missingFields": missing_fields,
        "unverifiedIngredients": unverified_ingredients,
        "unsupportedUnits": unsupported_units,
        "unlinkedIngredients": unlinked_ingredients,
        "failedIngredients": failed_or_missing_ingredients,
        "partialPerServing": partial_per_serving,
    }

    return {
        "servings": servings_int,
        "totals": totals,
        "perServing": per_serving,
        "partialTotals": partial_totals,
        "partialPerServing": partial_per_serving,
        "missingFields": missing_fields,
        "insufficientFields": list(missing_fields),
        "unlinkedIngredients": unlinked_ingredients,
        "unverifiedIngredients": unverified_ingredients,
        "failedIngredients": failed_or_missing_ingredients,
        "unsupportedUnits": unsupported_units,
        "nutritionStatus": nutrition_status,
        "nutritionMissing": nutrition_missing,
        "rows": row_results,
    }
