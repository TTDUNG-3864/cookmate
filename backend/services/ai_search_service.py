"""MySQL-only bilingual recipe search adapter (Zero Internet Search policy).

All external web / Google Search Grounding and AI-generated recipe insertion
into `recipes` have been removed per CookMate R1 & R4 policy.
"""

from __future__ import annotations

from typing import Any

from backend.services.multilingual_search_service import search_recipes


def search_online(query: str) -> dict[str, Any]:
    """Delegate recipe search 100% to CookMate's MySQL bilingual search engine."""
    clean_q = " ".join(str(query or "").split())[:200]
    if not clean_q:
        raise ValueError("Hãy nhập tên món ăn cần tìm.")

    result = search_recipes(clean_q, limit=10)
    recipes = list(result.get("recipes") or [])
    return {
        "success": True,
        "cached": False,
        "provider": "mysql",
        "status": "mysql_bilingual",
        "fallback_used": False,
        "message": (
            f"Đã tìm thấy {len(recipes)} công thức trong cơ sở dữ liệu CookMate."
            if recipes
            else "Chưa tìm thấy công thức phù hợp trong cơ sở dữ liệu CookMate."
        ),
        "internalRecipes": recipes,
        "recipes": recipes,
        "sources": [],
        "total": int(result.get("total") or len(recipes)),
        "clarificationRequired": bool(result.get("clarificationRequired")),
        "clarificationQuestion": result.get("clarificationQuestion"),
        "clarificationOptions": list(result.get("clarificationOptions") or []),
        "matchedBy": dict(result.get("matchedBy") or {}),
        "aiTranslationUsed": bool(result.get("aiTranslationUsed")),
        "degraded": bool(result.get("degraded")),
    }
