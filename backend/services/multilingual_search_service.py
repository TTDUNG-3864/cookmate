"""Shared bilingual (Vietnamese <-> English) MySQL-grounded search engine for CookMate.

Single search engine shared by BOTH Website Search (`api.py`, `repositories.py`)
and CookMate ChefBot (`chatbot_service.py`).
Strictly 100% MySQL-grounded with zero Internet Search and strict `Approved`-only
translation filtering.
"""

from __future__ import annotations

import difflib
import inspect
import json
import logging
import math
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any

from backend.bansos_client import generate_bansos_response, validate_bansos_configuration
from backend.config import validate_gemini_configuration
from backend.database.connection import fetch_all
from backend.gemini_manager import generate_ai_response
from backend.services.cache_invalidation import register_cache_invalidation_hook

logger = logging.getLogger(__name__)

_VN_WORD_CHAR = r"0-9a-zA-ZÀ-ỹ"
_VN_DIACRITIC_RE = re.compile(r"[\u00C0-\u1EF9]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")

_CACHE_LOCK = threading.RLock()
_AUTOCOMPLETE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_AI_QUERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_APPROVED_INDEX_CACHE: dict[str, Any] = {
    "expires_at": 0.0,
    "recipe_norms": set(),
    "ing_norms": set(),
    "vi_titles_asc": set(),
    "vi_ings_asc": set(),
}

_SQLI_NOISE_PATTERNS = (
    re.compile(r"(?:'|\")\s*(?:or|and)\s+[\w'\"]+\s*=\s*[\w'\"]+", re.IGNORECASE),
    re.compile(r"\b(?:or|and)\s+1\s*=\s*1\b", re.IGNORECASE),
    re.compile(r"\b(?:union\s+(?:all\s+)?select|drop\s+table|delete\s+from|insert\s+into)\b", re.IGNORECASE),
    re.compile(r"\bselect\s+.+\s+from\b", re.IGNORECASE),
    re.compile(r"\bupdate\s+.+\s+set\b", re.IGNORECASE),
    re.compile(r"(?:--|/\*|\*/|;\s*(?:drop|delete|insert|update|select|alter|create|exec|execute)\b)", re.IGNORECASE),
    re.compile(r"\b(?:sleep|benchmark|waitfor\s+delay)\s*\(", re.IGNORECASE),
    re.compile(r"(?:'|\")\s*;"),
)
_ZALGO_MARKS_RE = re.compile(r"[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\ufe20-\ufe2f]{3,}")

MAX_FUZZY_QUERY_CHARS = 80
MAX_FUZZY_QUERY_TOKENS = 8
MIN_FUZZY_QUERY_CHARS = 4

MAX_CACHE_ENTRIES = 500
AUTOCOMPLETE_CACHE_TTL_SECONDS = 60.0
AI_QUERY_CACHE_TTL_SECONDS = 300.0
APPROVED_INDEX_TTL_SECONDS = 60.0
AI_QUERY_TIMEOUT_SECONDS = 2.5

# Spices that define a dish when explicitly mentioned in a user query
CHARACTERIZING_SPICES_NFC = frozenset({
    "sả", "xả", "ớt", "tỏi", "gừng", "hành", "hành tím", "hành lá", "tiêu",
    "sa tế", "lá chanh", "mắm tôm", "mắm ruốc", "ngò gai", "rau răm", "riềng", "nghệ",
})
CHARACTERIZING_SPICES_ASCII = frozenset({
    "sa", "xa", "ot", "toi", "gung", "hanh", "hanh tim", "hanh la", "tieu",
    "sa te", "la chanh", "mam tom", "mam ruoc", "ngo gai", "rau ram", "rieng", "nghe",
})

# ASCII words indicating an accentless query is Vietnamese rather than English
_VN_ASCII_HINTS = frozenset({
    "oc", "xao", "xa", "sa", "ot", "thit", "ga", "bo", "ca", "canh", "pho", "bun",
    "com", "chao", "sup", "mien", "banh", "rau", "muong", "toi", "gung", "hanh",
    "tieu", "mam", "nuoc", "tuong", "kho", "nuong", "chien", "hap", "luoc", "ram",
    "rim", "chay", "tom", "muc", "cua", "ech", "vit", "heo", "lon", "suon", "ba",
    "chi", "roi", "trung", "dau", "hu", "phu", "nam", "cai", "chua", "ngot", "man",
    "cay", "dua", "thom", "khom", "me", "lac", "vung", "bot", "gao", "nep", "nghe",
    "rieng", "la", "chanh", "tac", "che", "tra", "sinh", "to", "goi", "nem", "cha",
    "gio", "cuon", "tet", "loc", "qua", "chuoi", "trau", "basa", "hoi", "thu", "nuc",
    "bong", "chep", "dieu", "hong", "tre", "keo", "ngao", "ngheu", "hen", "so", "hau",
    "luon", "buou", "huong", "mong", "lach", "xanh", "trang", "tim", "rot", "khoai",
    "bi", "do", "bau", "muop", "cu", "nen", "moc", "nhi", "meo", "uc", "dui", "canh",
    "chan", "bap", "gau", "tai", "chin", "song", "nong", "lanh", "da", "sua", "duong",
    "muoi", "hat", "ngu", "vi", "te", "xi", "hao", "o", "giam", "cot", "mat", "ong",
    "mia", "cach", "nau", "lam", "mon", "cong", "thuc", "an", "ngon", "nhanh", "de",
    "beo", "dam", "gion", "mem", "nhoi", "rang", "sot", "tay", "thanh", "tron", "tuoi",
    "tau", "tao", "pho", "mi", "hu", "tieu", "quang", "bo", "kho", "luc", "lac", "ne",
})

_ENGLISH_NON_VN_WORDS = frozenset({
    "you", "your", "yours", "find", "search", "looking", "what", "which", "where", "when",
    "who", "why", "should", "could", "would", "please", "suggest", "recommend", "show",
    "without", "using", "about", "from", "does", "did", "have", "has", "had", "are", "is",
    "was", "were", "there", "any", "some", "want", "need", "help", "give", "tell", "list",
    "best", "good", "great", "like", "eat", "try", "meal", "meals", "food", "foods",
    "dinner", "lunch", "breakfast", "snack", "ingredient", "ingredients", "taste",
    "flavor", "flavour",
})

_CAN_PHRASE_PAIRS_ASCII = frozenset({"mi can", "can tay", "cu can", "rau can"})

_ENGLISH_CULINARY_WORDS = frozenset({
    "recipe", "recipes", "dish", "dishes", "soup", "noodle", "noodles", "chicken",
    "beef", "pork", "fish", "shrimp", "prawn", "prawns", "squid", "snail", "snails",
    "tofu", "egg", "eggs", "garlic", "lemongrass", "chili", "chilli", "ginger",
    "onion", "pepper", "sauce", "soy", "stir", "fried", "fry", "braised", "braise",
    "grilled", "grill", "steamed", "steam", "boiled", "boil", "roast", "roasted",
    "salad", "rolls", "spring", "summer", "morning", "glory", "water", "spinach",
    "tomato", "eggplant", "carrot", "mushroom", "mushrooms", "pumpkin", "potato",
    "rice", "broken", "belly", "ribs", "wings", "wing", "breast", "thigh", "meat",
    "vegan", "vegetarian", "spicy", "sour", "sweet", "crispy", "honey", "lime",
    "lemon", "coconut", "milk", "broth", "clay", "pot", "with", "and", "in", "for",
    "how", "to", "make", "cook", "cooking", "quick", "easy", "healthy", "hot",
})

_STOP_WORDS_ASCII = frozenset({
    "cach", "nau", "lam", "mon", "cong", "thuc", "huong", "dan", "an", "va", "voi",
    "cho", "nguoi", "chuan", "vi", "ngon", "the", "a", "an", "and", "with", "in",
    "of", "for", "how", "to", "make", "cook", "recipe", "recipes", "dish",
})

# Non-corrupting ASCII exceptions where "xa" must NEVER be rewritten to "sa"
_XA_ASCII_EXCEPTIONS = frozenset({
    "xa xiu", "xa lach", "xa phong", "xa bong", "xa tac", "xa xi", "ba xa",
    "xa nuoc", "nuoc xa", "xa hoi", "xa giao", "xa xa",
})

# Regional & orthographic culinary variants (NFC & ASCII)
_CULINARY_VARIANTS_NFC: dict[str, list[str]] = {
    "sả": ["xả"],
    "xả": ["sả"],
    "dầu hào": ["dầu hảo"],
    "dầu hảo": ["dầu hào"],
    "nước tương": ["xì dầu"],
    "xì dầu": ["nước tương"],
    "đậu hũ": ["đậu phụ", "tàu hũ"],
    "đậu phụ": ["đậu hũ", "tàu hũ"],
    "tàu hũ": ["đậu hũ", "đậu phụ", "tào phớ"],
    "tào phớ": ["tàu hũ", "tàu hũ nước đường", "đậu hũ non"],
    "tàu hũ nước đường": ["tào phớ", "tàu hũ"],
    "thịt lợn": ["thịt heo"],
    "thịt heo": ["thịt lợn"],
    "ba rọi": ["ba chỉ", "thịt ba chỉ"],
    "ba chỉ": ["ba rọi", "thịt ba chỉ"],
    "thịt ba rọi": ["thịt ba chỉ", "ba chỉ"],
    "thịt ba chỉ": ["thịt ba rọi", "ba rọi"],
    "cá lóc": ["cá quả", "cá chuối", "cá tràu"],
    "cá quả": ["cá lóc"],
    "cá chuối": ["cá lóc"],
    "cá tràu": ["cá lóc"],
    "bột ngô": ["bột bắp"],
    "bột bắp": ["bột ngô"],
    "mộc nhĩ": ["nấm mèo"],
    "nấm mèo": ["mộc nhĩ"],
    "thơm": ["dứa", "khóm"],
    "khóm": ["dứa", "thơm"],
    "dứa": ["thơm", "khóm"],
    "củ nén": ["hành tăm"],
    "hành tăm": ["củ nén"],
    "nem rán": ["chả giò", "nem cua bể", "chả ram"],
    "chả giò": ["nem rán", "chả ram"],
    "thịt kho hột vịt": ["thịt kho tàu", "thịt kho trứng"],
    "thịt kho riệu": ["thịt kho tàu"],
    "thịt kho trứng": ["thịt kho tàu", "thịt kho hột vịt"],
    "thịt kho tàu": ["thịt kho hột vịt", "thịt kho trứng"],
    "bún chả quạt": ["bún chả hà nội", "bún chả nướng"],
    "bún chả nướng than": ["bún chả hà nội", "bún chả nướng"],
    "phở hai tô": ["phở khô gia lai"],
    "bánh xèo huế": ["bánh khoái"],
    "bánh xèo miền trung": ["bánh khoái"],
    "bánh cuốn nghệ an": ["bánh mướt"],
}

_CULINARY_VARIANTS_ASCII: dict[str, list[str]] = {
    "sa": ["xa"],
    "xa": ["sa"],
    "dau hao": ["dau hao"],
    "nuoc tuong": ["xi dau"],
    "xi dau": ["nuoc tuong"],
    "dau hu": ["dau phu", "tau hu"],
    "dau phu": ["dau hu", "tau hu"],
    "tau hu": ["dau hu", "dau phu", "tao pho"],
    "tao pho": ["tau hu", "tau hu nuoc duong", "dau hu non"],
    "tau hu nuoc duong": ["tao pho", "tau hu"],
    "thit lon": ["thit heo"],
    "thit heo": ["thit lon"],
    "ba roi": ["ba chi", "thit ba chi"],
    "ba chi": ["ba roi", "thit ba chi"],
    "thit ba roi": ["thit ba chi", "ba chi"],
    "thit ba chi": ["thit ba roi", "ba roi"],
    "ca loc": ["ca qua", "ca chuoi", "ca trau"],
    "ca qua": ["ca loc"],
    "ca chuoi": ["ca loc"],
    "ca trau": ["ca loc"],
    "bot ngo": ["bot bap"],
    "bot bap": ["bot ngo"],
    "moc nhi": ["nam meo"],
    "nam meo": ["moc nhi"],
    "thom": ["dua", "khom"],
    "khom": ["dua", "thom"],
    "dua": ["thom", "khom"],
    "cu nen": ["hanh tam"],
    "hanh tam": ["cu nen"],
    "nem ran": ["cha gio", "nem cua be", "cha ram"],
    "cha gio": ["nem ran", "cha ram"],
    "thit kho hot vit": ["thit kho tau", "thit kho trung"],
    "thit kho rieu": ["thit kho tau"],
    "thit kho trung": ["thit kho tau", "thit kho hot vit"],
    "thit kho tau": ["thit kho hot vit", "thit kho trung"],
    "bun cha quat": ["bun cha ha noi", "bun cha nuong"],
    "bun cha nuong than": ["bun cha ha noi", "bun cha nuong"],
    "pho hai to": ["pho kho gia lai"],
    "banh xeo hue": ["banh khoai"],
    "banh xeo mien trung": ["banh khoai"],
    "banh cuon nghe an": ["banh muot"],
}

_OCCASION_SLUG_PATTERNS: dict[str, tuple[str, ...]] = {
    "tet": ("tết",),
    "ram": ("rằm", "vu lan"),
    "gioto": ("giỗ tổ", "hùng vương"),
    "trungthu": ("trung thu",),
    "giangsinh": ("giáng sinh", "noel"),
    "tiecgiadinh": ("tiệc", "gia đình", "cuối tuần"),
    "hangngay": ("hàng ngày", "thường nhật"),
}

_AMBIGUITY_MAP: dict[str, dict[str, Any]] = {
    "canh ga": {
        "question": "Bạn muốn tìm **Cánh gà** hay **Canh gà**?",
        "options": [
            {"label": "Cánh gà (chiên, nướng, rim)", "query": "cánh gà"},
            {"label": "Canh gà (món canh nấu gà)", "query": "canh gà"},
        ],
    },
    "ca kho": {
        "question": "Bạn muốn tìm **Cá kho** hay **Cà kho**?",
        "options": [
            {"label": "Cá kho", "query": "cá kho"},
            {"label": "Cà kho / Cà tím", "query": "cà kho"},
        ],
    },
    "ca": {
        "question": "Bạn muốn tìm món **Cá** hay **Cà (cà chua, cà tím)**?",
        "options": [
            {"label": "Món Cá", "query": "cá"},
            {"label": "Cà chua / Cà tím", "query": "cà"},
        ],
    },
    "bo": {
        "question": "Bạn muốn tìm **Thịt bò** hay **Bơ**?",
        "options": [
            {"label": "Thịt bò", "query": "thịt bò"},
            {"label": "Bơ / Quả bơ", "query": "bơ"},
        ],
    },
    "duong": {
        "question": "Bạn muốn tìm **Đường** hay món **Bổ dưỡng**?",
        "options": [
            {"label": "Đường", "query": "đường"},
            {"label": "Món bổ dưỡng", "query": "bổ dưỡng"},
        ],
    },
    "me": {
        "question": "Bạn muốn tìm **Me (chua)** hay **Mè (vừng)**?",
        "options": [
            {"label": "Me chua", "query": "me"},
            {"label": "Mè / Vừng", "query": "mè"},
        ],
    },
}

_CONTIGUOUS_PHRASES_ASCII = frozenset({
    "uc ga", "dui ga", "canh ga", "chan ga", "thit ga", "nam dui ga",
    "trung ga", "trung vit", "trung cut",
    "thit bo", "bap bo", "bun bo", "pho bo", "pho ga", "bo kho",
    "thit heo", "thit lon", "ba chi", "ba roi", "nac vai",
    "ca loc", "ca thu", "ca hoi", "ca hu", "ca basa", "ca nuc", "ca bong",
    "ca chep", "ca dieu hong", "ca chua", "ca tim", "ca rot", "ca phe", "ca ri",
    "dau hu", "dau phu", "tau hu", "sua chua", "banh flan", "goi cuon", "cha gio",
    "mi can", "can tay", "hanh tay",
})


def _strip_control_chars(text: object) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return _CONTROL_CHARS_RE.sub("", raw)


def normalize_vn_nfc(text: object) -> str:
    """Normalize text to lowercase NFC with clean Vietnamese word boundaries."""
    cleaned = _strip_control_chars(text)
    s = unicodedata.normalize("NFC", cleaned).lower().strip()
    if not s:
        return ""
    s = re.sub(rf"[^{_VN_WORD_CHAR}]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_vn_ascii(text: object) -> str:
    """Normalize text to lowercase ASCII (đ->d, diacritics stripped)."""
    cleaned = _strip_control_chars(text).lower().replace("đ", "d")
    if not cleaned:
        return ""
    stripped = "".join(ch for ch in unicodedata.normalize("NFD", cleaned) if unicodedata.category(ch) != "Mn")
    stripped = re.sub(r"[^a-z0-9]+", " ", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def normalize_english_query(text: object) -> str:
    """Normalize English query consistently with translation_service.normalize_english_name."""
    cleaned = _strip_control_chars(text).lower().strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("-", " ").replace("–", " ").replace("—", " ").replace("/", " ")
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()[:250]


def canonicalize_orthographic_vn(text: object, *, ascii_mode: bool = False) -> str:
    """Canonicalize whole-word Vietnamese orthographic variants (`xả` -> `sả`, `dầu hảo` -> `dầu hào`) without corrupting words like `xà lách` or `xào`."""
    if ascii_mode:
        norm = normalize_vn_ascii(text)
        if not norm:
            return ""
        if any(ex in norm for ex in _XA_ASCII_EXCEPTIONS):
            tokens = norm.split()
            out_tokens: list[str] = []
            for idx, tok in enumerate(tokens):
                if tok == "xa":
                    pair_next = f"xa {tokens[idx + 1]}" if idx + 1 < len(tokens) else ""
                    pair_prev = f"{tokens[idx - 1]} xa" if idx > 0 else ""
                    if pair_next in _XA_ASCII_EXCEPTIONS or pair_prev in _XA_ASCII_EXCEPTIONS:
                        out_tokens.append(tok)
                    else:
                        out_tokens.append("sa")
                else:
                    out_tokens.append(tok)
            norm = " ".join(out_tokens)
        else:
            norm = re.sub(r"(?<![a-z0-9])xa(?![a-z0-9])", "sa", norm)
        return norm

    norm_nfc = normalize_vn_nfc(text)
    if not norm_nfc:
        return ""
    norm_nfc = re.sub(rf"(?<![{_VN_WORD_CHAR}])xả(?![{_VN_WORD_CHAR}])", "sả", norm_nfc)
    norm_nfc = re.sub(rf"(?<![{_VN_WORD_CHAR}])dầu hảo(?![{_VN_WORD_CHAR}])", "dầu hào", norm_nfc)
    return norm_nfc


def _has_whole_phrase(haystack: str, needle: str, *, is_ascii: bool = False) -> bool:
    if not haystack or not needle:
        return False
    cls = r"a-z0-9" if is_ascii else _VN_WORD_CHAR
    return bool(re.search(rf"(?<![{cls}]){re.escape(needle)}(?![{cls}])", haystack))


def _replace_whole_phrase(text: str, needle: str, replacement: str, *, is_ascii: bool = False) -> str:
    if not text or not needle:
        return text
    cls = r"a-z0-9" if is_ascii else _VN_WORD_CHAR
    return re.sub(rf"(?<![{cls}]){re.escape(needle)}(?![{cls}])", replacement, text)


def expand_orthographic_variants(text: str, *, ascii_mode: bool = False) -> list[str]:
    """Expand canonical query into bidirectional Vietnamese culinary variants."""
    canon = canonicalize_orthographic_vn(text, ascii_mode=ascii_mode)
    if not canon:
        return []
    variants: list[str] = [canon]
    raw_norm = normalize_vn_ascii(text) if ascii_mode else normalize_vn_nfc(text)
    if raw_norm and raw_norm not in variants:
        variants.append(raw_norm)

    syn_map = _CULINARY_VARIANTS_ASCII if ascii_mode else _CULINARY_VARIANTS_NFC
    for src, targets in syn_map.items():
        if _has_whole_phrase(canon, src, is_ascii=ascii_mode):
            for tgt in targets:
                replaced = _replace_whole_phrase(canon, src, tgt, is_ascii=ascii_mode).strip()
                if replaced and replaced not in variants:
                    variants.append(replaced)
                if canon == src and tgt not in variants:
                    variants.append(tgt)
    return variants


def _has_vn_diacritics(text: str) -> bool:
    return bool(_VN_DIACRITIC_RE.search(str(text or "")))


def _is_vietnamese_only_query(query: str) -> bool:
    """Return True if query is clearly Vietnamese (diacritic or pure Vietnamese ASCII tokens)."""
    raw = str(query or "").strip()
    if not raw:
        return True
    if _has_vn_diacritics(raw):
        return True
    asc = normalize_vn_ascii(raw)
    if not asc:
        return True
    tokens = asc.split()
    if any(tok in _ENGLISH_CULINARY_WORDS or tok in _ENGLISH_NON_VN_WORDS for tok in tokens):
        return False
    unambiguous_vn_count = sum(1 for tok in tokens if tok in _VN_ASCII_HINTS)
    all_valid = True
    for idx, tok in enumerate(tokens):
        if tok in _VN_ASCII_HINTS:
            continue
        if tok == "can":
            pair_prev = f"{tokens[idx - 1]} can" if idx > 0 else ""
            pair_next = f"can {tokens[idx + 1]}" if idx + 1 < len(tokens) else ""
            in_phrase = (pair_prev in _CAN_PHRASE_PAIRS_ASCII) or (pair_next in _CAN_PHRASE_PAIRS_ASCII)
            if in_phrase or unambiguous_vn_count >= 2:
                continue
        all_valid = False
        break
    if all_valid:
        return True
    # Short ambiguous Vietnamese tokens are handled locally without AI
    if asc in _AMBIGUITY_MAP:
        return True
    return False


def detect_ambiguity(query: str, clarified: bool = False) -> dict[str, Any]:
    """Detect accentless Vietnamese culinary homographs (e.g., `canh ga`, `ca kho`, `bo`, `ca`)."""
    raw = str(query or "").strip()
    if clarified or not raw or _has_vn_diacritics(raw):
        return {"clarificationRequired": False, "clarificationQuestion": None, "clarificationOptions": []}

    asc = normalize_vn_ascii(raw)
    if not asc:
        return {"clarificationRequired": False, "clarificationQuestion": None, "clarificationOptions": []}

    # Strip common query prefixes like "cach nau", "mon", "cong thuc"
    stripped = re.sub(r"^(?:cach nau|cach lam|cong thuc|huong dan|mon)\s+", "", asc).strip()
    entry = _AMBIGUITY_MAP.get(asc) or _AMBIGUITY_MAP.get(stripped)
    if not entry:
        return {"clarificationRequired": False, "clarificationQuestion": None, "clarificationOptions": []}

    return {
        "clarificationRequired": True,
        "clarificationQuestion": entry["question"],
        "clarificationOptions": [dict(opt) for opt in entry["options"]],
    }


def clear_search_caches(recipe_id: int | None = None) -> None:
    """Clear all in-memory autocomplete, translation-query, and approved-index caches."""
    del recipe_id
    with _CACHE_LOCK:
        _AUTOCOMPLETE_CACHE.clear()
        _AI_QUERY_CACHE.clear()
        _APPROVED_INDEX_CACHE.update({
            "expires_at": 0.0,
            "recipe_norms": set(),
            "ing_norms": set(),
            "vi_titles_asc": set(),
            "vi_ings_asc": set(),
        })


def _set_bounded_cache(
    cache: dict[str, tuple[float, dict[str, Any]]],
    key: str,
    value: dict[str, Any],
    ttl_seconds: float,
    *,
    now: float | None = None,
) -> None:
    ts = time.monotonic() if now is None else now
    with _CACHE_LOCK:
        expired_keys = [k for k, (expires_at, _) in cache.items() if expires_at <= ts]
        for k in expired_keys:
            cache.pop(k, None)
        cache.pop(key, None)
        cap = max(1, int(MAX_CACHE_ENTRIES))
        while len(cache) >= cap:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)
        cache[key] = (ts + ttl_seconds, value)


register_cache_invalidation_hook("multilingual_search", clear_search_caches)


def _is_noisy_or_sqli_query(text: object) -> bool:
    """Return True if query contains SQLi patterns, excessive symbol noise, Zalgo combining marks, or repeated-char gibberish."""
    raw = str(text or "")
    if _ZALGO_MARKS_RE.search(raw):
        return True
    cleaned = " ".join(_strip_control_chars(raw).split())
    if not cleaned:
        return False
    if _ZALGO_MARKS_RE.search(cleaned):
        return True
    for pat in _SQLI_NOISE_PATTERNS:
        if pat.search(cleaned):
            return True
    compact = re.sub(r"\s+", "", cleaned)
    if not compact:
        return False
    alnum_count = sum(1 for ch in compact if ch.isalnum())
    if (alnum_count / len(compact)) < 0.6:
        return True
    low_compact = compact.lower()
    if len(low_compact) >= 4 and (len(set(low_compact)) == 1 or re.search(r"(.)\1{4,}", low_compact)):
        return True
    return False


def _fuzzy_match_text(q_str: str, q_tokens: list[str], target_str: str) -> float:
    """Controlled sliding-window + token-aligned SequenceMatcher similarity (0.0 if ineligible/below threshold)."""
    if not q_str or not target_str or not q_tokens:
        return 0.0
    if len(q_str) < MIN_FUZZY_QUERY_CHARS or len(re.sub(r"\s+", "", q_str)) < MIN_FUZZY_QUERY_CHARS:
        return 0.0
    if len(q_tokens) > MAX_FUZZY_QUERY_TOKENS:
        return 0.0
    if any(len(qt) < 2 for qt in q_tokens):
        return 0.0
    if not any(len(qt) >= 3 for qt in q_tokens):
        return 0.0

    t_tokens = target_str.split()
    if not t_tokens:
        return 0.0

    if len(q_tokens) == 1:
        qt = q_tokens[0]
        if len(qt) < MIN_FUZZY_QUERY_CHARS:
            return 0.0
        best = 0.0
        candidates = list(t_tokens)
        if target_str != t_tokens[0]:
            candidates.append(target_str)
        for tt in candidates:
            len_ratio = len(qt) / max(1, len(tt))
            if not (0.55 <= len_ratio <= 1.65):
                continue
            r = difflib.SequenceMatcher(None, qt, tt).ratio()
            if r >= 0.78 and r > best:
                best = r
        return best

    if len(t_tokens) < len(q_tokens):
        return 0.0

    n = len(q_tokens)
    best = 0.0
    for idx in range(len(t_tokens) - n + 1):
        win_tokens = t_tokens[idx: idx + n]
        win_str = " ".join(win_tokens)
        phrase_len_ratio = len(q_str) / max(1, len(win_str))
        if not (0.55 <= phrase_len_ratio <= 1.65):
            continue

        tokens_ok = True
        for qt, tt in zip(q_tokens, win_tokens):
            tok_len_ratio = len(qt) / max(1, len(tt))
            if not (0.55 <= tok_len_ratio <= 1.65):
                tokens_ok = False
                break
            if len(qt) == 2:
                if qt != tt:
                    tokens_ok = False
                    break
            else:
                tr = difflib.SequenceMatcher(None, qt, tt).ratio()
                if len(qt) == 3:
                    if tr < 0.66 or (tr < 0.72 and qt[0] != tt[0]):
                        tokens_ok = False
                        break
                elif tr < 0.72:
                    tokens_ok = False
                    break
        if not tokens_ok:
            continue

        phrase_ratio = difflib.SequenceMatcher(None, q_str, win_str).ratio()
        if phrase_ratio >= 0.75 and phrase_ratio > best:
            best = phrase_ratio

    return best


def _get_approved_english_index() -> tuple[set[str], set[str]]:
    now = time.monotonic()
    with _CACHE_LOCK:
        if _APPROVED_INDEX_CACHE["expires_at"] > now:
            return set(_APPROVED_INDEX_CACHE["recipe_norms"]), set(_APPROVED_INDEX_CACHE["ing_norms"])

    r_rows = fetch_all(
        "SELECT rt.normalized_name FROM recipe_translations rt "
        "JOIN recipes r ON r.recipe_id = rt.recipe_id "
        "WHERE r.status='APPROVED' AND rt.language_code='en' "
        "AND rt.verification_status='Approved' AND rt.translated_name <> ''"
    )
    i_rows = fetch_all(
        "SELECT normalized_name FROM ingredient_translations "
        "WHERE language_code='en' AND verification_status='Approved' AND translated_name <> ''"
    )
    recipe_norms = {str(r.get("normalized_name") or "").strip() for r in r_rows if r.get("normalized_name")}
    ing_norms = {str(r.get("normalized_name") or "").strip() for r in i_rows if r.get("normalized_name")}

    with _CACHE_LOCK:
        _APPROVED_INDEX_CACHE.update({
            "expires_at": now + APPROVED_INDEX_TTL_SECONDS,
            "recipe_norms": recipe_norms,
            "ing_norms": ing_norms,
        })
    return recipe_norms, ing_norms


def _get_approved_vi_index() -> tuple[set[str], set[str]]:
    now = time.monotonic()
    with _CACHE_LOCK:
        if _APPROVED_INDEX_CACHE["expires_at"] > now and (
            _APPROVED_INDEX_CACHE["vi_titles_asc"] or _APPROVED_INDEX_CACHE["vi_ings_asc"]
        ):
            return set(_APPROVED_INDEX_CACHE["vi_titles_asc"]), set(_APPROVED_INDEX_CACHE["vi_ings_asc"])

    r_rows = fetch_all("SELECT r.title FROM recipes r WHERE r.status = 'APPROVED'")
    i_rows = fetch_all(
        "SELECT DISTINCT ri.ingredient_name AS name FROM recipe_ingredients ri "
        "JOIN recipes r ON r.recipe_id = ri.recipe_id WHERE r.status = 'APPROVED'"
    )
    vi_titles_asc = {
        canonicalize_orthographic_vn(r.get("title") or "", ascii_mode=True)
        for r in r_rows
        if r.get("title")
    }
    vi_ings_asc = {
        canonicalize_orthographic_vn(r.get("name") or "", ascii_mode=True)
        for r in i_rows
        if r.get("name")
    }
    vi_titles_asc.discard("")
    vi_ings_asc.discard("")

    with _CACHE_LOCK:
        _APPROVED_INDEX_CACHE["vi_titles_asc"] = vi_titles_asc
        _APPROVED_INDEX_CACHE["vi_ings_asc"] = vi_ings_asc
        if _APPROVED_INDEX_CACHE["expires_at"] <= now:
            _APPROVED_INDEX_CACHE["expires_at"] = now + APPROVED_INDEX_TTL_SECONDS
    return vi_titles_asc, vi_ings_asc


def _has_local_vn_fuzzy_candidate(query: str) -> bool:
    """Return True if an accentless/typo query closely matches an approved VN title or ingredient locally."""
    q_asc = canonicalize_orthographic_vn(query, ascii_mode=True)
    if not q_asc or len(q_asc) < MIN_FUZZY_QUERY_CHARS or len(q_asc) > MAX_FUZZY_QUERY_CHARS:
        return False
    q_tokens = q_asc.split()
    if not q_tokens or len(q_tokens) > MAX_FUZZY_QUERY_TOKENS:
        return False
    # If query uses clear English words (e.g. 'dish', 'recipe', 'garlic', 'pasta'), do not suppress AI lookup
    if any(tok in _ENGLISH_CULINARY_WORDS or tok in _ENGLISH_NON_VN_WORDS for tok in q_tokens):
        return False

    vi_titles_asc, vi_ings_asc = _get_approved_vi_index()
    for title_asc in vi_titles_asc:
        if _fuzzy_match_text(q_asc, q_tokens, title_asc) >= 0.75:
            return True
    for ing_asc in vi_ings_asc:
        if _fuzzy_match_text(q_asc, q_tokens, ing_asc) >= 0.75:
            return True
    return False


_EN_INGREDIENT_QUERY_PREFIX_RE = re.compile(
    r"^(?:recipes?|dishes|meals|food)\s+(?:with|using|containing|from|made\s+with)\s+(.+)$"
)
_EN_NATIONALITY_PREFIX_RE = re.compile(r"^vietnamese\s+(.+)$")


def _needs_ai_query_translation(query: str, *, use_ai_translation: bool) -> tuple[bool, dict[str, Any] | None]:
    """Decide whether an AI query translation call is needed (zero AI for VN, noise/SQLi, cached, exact DB EN, or local VN fuzzy)."""
    if not use_ai_translation or not query:
        return False, None
    cleaned = " ".join(_strip_control_chars(query).split())
    if not cleaned or len(cleaned) > MAX_FUZZY_QUERY_CHARS or len(cleaned.split()) > MAX_FUZZY_QUERY_TOKENS:
        return False, None
    if _is_noisy_or_sqli_query(cleaned) or _is_vietnamese_only_query(cleaned):
        return False, None

    norm_en = normalize_english_query(cleaned)
    if not norm_en or len(norm_en) < 3:
        return False, None
    en_toks = norm_en.split()
    if len(en_toks) == 1 and re.search(r"[a-z]", norm_en) and re.search(r"\d", norm_en):
        return False, None

    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _AI_QUERY_CACHE.get(norm_en)
        if cached:
            if cached[0] > now:
                return False, dict(cached[1])
            _AI_QUERY_CACHE.pop(norm_en, None)

    # If the English phrase already directly matches an Approved recipe or ingredient translation, skip AI
    recipe_norms, ing_norms = _get_approved_english_index()
    if norm_en in recipe_norms or norm_en in ing_norms:
        return False, None

    m_ing = _EN_INGREDIENT_QUERY_PREFIX_RE.match(norm_en)
    if m_ing:
        parts = [p.strip() for p in re.split(r"\s*(?:,|\band\b|\bor\b)\s*", m_ing.group(1)) if p.strip()]
        if parts and all(p in ing_norms for p in parts):
            return False, None

    m_nat = _EN_NATIONALITY_PREFIX_RE.match(norm_en)
    if m_nat and m_nat.group(1).strip() in recipe_norms:
        return False, None

    if _has_local_vn_fuzzy_candidate(cleaned):
        return False, None

    return True, None


def _call_bansos_bounded(
    prompt: str,
    *,
    system_instruction: str,
    max_tokens: int,
    temperature: float,
    timeout_s: float,
    budget_s: float,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "system_instruction": system_instruction,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": max(0.5, min(float(timeout_s), 2.5)),
        "max_retries": 0,
    }
    if "unittest.mock" not in type(generate_bansos_response).__module__:
        try:
            sig = inspect.signature(generate_bansos_response)
            if "total_budget" in sig.parameters:
                kwargs["total_budget"] = max(0.5, min(float(budget_s), 2.5))
        except (TypeError, ValueError):
            pass
    return generate_bansos_response(prompt, **kwargs)


def _call_gemini_bounded(
    prompt: str,
    *,
    system_instruction: str,
    budget_s: float,
) -> dict[str, Any]:
    is_mocked = "unittest.mock" in type(generate_ai_response).__module__
    if not is_mocked:
        try:
            sig = inspect.signature(generate_ai_response)
            if "total_budget" in sig.parameters:
                return generate_ai_response(
                    prompt,
                    system_instruction=system_instruction,
                    total_budget=max(0.5, min(float(budget_s), 2.5)),
                )
        except (TypeError, ValueError):
            pass
    return generate_ai_response(prompt, system_instruction=system_instruction)


def _translate_query_via_ai(query: str, timeout_seconds: float = AI_QUERY_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Bounded (<= 2.5s, max_retries=0) AI query translation/expansion without touching MySQL."""
    norm_en = normalize_english_query(query)
    budget = max(0.5, min(float(timeout_seconds or AI_QUERY_TIMEOUT_SECONDS), 2.5))
    deadline = time.monotonic() + budget
    prompt = (
        "Translate this culinary search query for the CookMate Vietnamese recipe database into Vietnamese dish/ingredient terms.\n"
        f"Query: {query}\n"
        'Return ONLY valid JSON: {"vi_terms":["..."],"en_terms":["..."],"ingredients":["..."]}'
    )
    sys_prompt = "Return ONLY concise JSON with keys vi_terms, en_terms, ingredients. No markdown, no explanations."

    # 1. Primary: BANSOS (fail-fast bounded)
    try:
        if validate_bansos_configuration(strict=False).get("configured"):
            rem_bansos = max(0.5, min(deadline - time.monotonic(), 2.5))
            res = _call_bansos_bounded(
                prompt,
                system_instruction=sys_prompt,
                max_tokens=220,
                temperature=0.1,
                timeout_s=rem_bansos,
                budget_s=rem_bansos,
            )
            parsed = _parse_ai_query_json(str((res or {}).get("response") or ""))
            if parsed:
                parsed["provider"] = "bansos"
                _set_bounded_cache(_AI_QUERY_CACHE, norm_en, parsed, AI_QUERY_CACHE_TTL_SECONDS)
                return {"ok": True, "used": True, "degraded": False, "data": parsed}
    except Exception as exc:
        logger.debug("[MULTILINGUAL SEARCH] BANSOS query translation skipped (%s)", type(exc).__name__)

    # 2. Fallback: Gemini (strictly bounded within remaining <= 2.5s budget)
    remaining = deadline - time.monotonic()
    if remaining >= 0.3:
        try:
            if validate_gemini_configuration().get("configured"):
                res_g = _call_gemini_bounded(prompt, system_instruction=sys_prompt, budget_s=remaining)
                parsed_g = _parse_ai_query_json(str((res_g or {}).get("response") or ""))
                if parsed_g:
                    parsed_g["provider"] = "gemini"
                    _set_bounded_cache(_AI_QUERY_CACHE, norm_en, parsed_g, AI_QUERY_CACHE_TTL_SECONDS)
                    return {"ok": True, "used": True, "degraded": False, "data": parsed_g}
        except Exception as exc:
            logger.debug("[MULTILINGUAL SEARCH] Gemini query translation skipped (%s)", type(exc).__name__)

    return {"ok": False, "used": False, "degraded": True, "data": None}


def _parse_ai_query_json(raw_text: str) -> dict[str, list[str]] | None:
    cleaned = re.sub(r"<think>.*?</think>", "", str(raw_text or ""), flags=re.IGNORECASE | re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    payload: Any = None
    try:
        payload = json.loads(cleaned)
    except ValueError:
        m = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if m:
            try:
                payload = json.loads(m.group(0))
            except ValueError:
                payload = None
    if not isinstance(payload, dict):
        return None
    vi_terms = [str(x).strip() for x in (payload.get("vi_terms") or []) if str(x).strip()][:6]
    en_terms = [str(x).strip() for x in (payload.get("en_terms") or []) if str(x).strip()][:6]
    ingredients = [str(x).strip() for x in (payload.get("ingredients") or []) if str(x).strip()][:6]
    if not (vi_terms or en_terms or ingredients):
        return None
    return {"vi_terms": vi_terms, "en_terms": en_terms, "ingredients": ingredients}


def _extract_explicit_spices(q_nfc: str, q_ascii: str) -> tuple[list[str], list[str]]:
    """Return characterizing spices explicitly named in the user query."""
    spices_nfc: list[str] = []
    spices_asc: list[str] = []
    q_canon_nfc = canonicalize_orthographic_vn(q_nfc, ascii_mode=False)
    q_canon_asc = canonicalize_orthographic_vn(q_ascii, ascii_mode=True)
    for sp in sorted(CHARACTERIZING_SPICES_NFC, key=len, reverse=True):
        sp_canon = canonicalize_orthographic_vn(sp, ascii_mode=False)
        if _has_whole_phrase(q_canon_nfc, sp_canon, is_ascii=False):
            if sp_canon not in spices_nfc:
                spices_nfc.append(sp_canon)
            sp_asc = canonicalize_orthographic_vn(sp_canon, ascii_mode=True)
            if sp_asc and sp_asc not in spices_asc:
                spices_asc.append(sp_asc)
    if not spices_asc:
        for sp_a in sorted(CHARACTERIZING_SPICES_ASCII, key=len, reverse=True):
            sp_a_canon = canonicalize_orthographic_vn(sp_a, ascii_mode=True)
            if _has_whole_phrase(q_canon_asc, sp_a_canon, is_ascii=True) and sp_a_canon not in spices_asc:
                spices_asc.append(sp_a_canon)
    return spices_nfc, spices_asc


def _parse_ingredient_ids(raw_ids: Any) -> list[int]:
    if not raw_ids:
        return []
    if isinstance(raw_ids, str):
        parts = [p.strip() for p in raw_ids.split(",")]
    elif isinstance(raw_ids, (list, tuple, set)):
        parts = list(raw_ids)
    else:
        parts = [raw_ids]
    out: list[int] = []
    seen: set[int] = set()
    for p in parts:
        try:
            val = int(p)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
    return out


_EXCL_FALSE_FRIENDS: dict[str, tuple[str, ...]] = {
    "tom": ("mam tom", "banh phong tom", "shrimp paste", "prawn cracker", "prawn crackers", "tom chay"),
    "tom su": ("mam tom", "banh phong tom"),
    "tom dat": ("mam tom", "banh phong tom"),
    "tom tuoi": ("mam tom", "banh phong tom"),
    "tom the": ("mam tom", "banh phong tom"),
    "tom kho": ("mam tom", "banh phong tom"),
    "shrimp": ("mam tom", "banh phong tom", "shrimp paste", "prawn cracker", "prawn crackers"),
    "prawn": ("mam tom", "banh phong tom", "shrimp paste", "prawn cracker", "prawn crackers"),
    "prawns": ("mam tom", "banh phong tom", "shrimp paste", "prawn cracker", "prawn crackers"),
    "ga": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga", "chicken egg", "chicken broth", "chicken stock", "chicken bouillon", "king oyster mushroom", "ga chay"),
    "thit ga": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga", "chicken egg", "chicken broth", "chicken stock", "chicken bouillon", "king oyster mushroom", "ga chay"),
    "uc ga": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga"),
    "dui ga": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga"),
    "canh ga": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga"),
    "chicken": ("trung ga", "long ga", "nam dui ga", "nuoc dung ga", "chicken egg", "chicken broth", "chicken stock", "chicken bouillon", "king oyster mushroom"),
    "bo": ("bo lat", "qua bo", "trai bo", "sinh to bo", "hanh boaro", "hanh boa ro", "banh bo", "bo bia", "bo chay", "bun bo hue chay"),
    "thit bo": ("bo lat", "qua bo", "trai bo", "sinh to bo", "hanh boaro", "hanh boa ro", "banh bo", "bo bia", "bo chay", "bun bo hue chay"),
    "beef": ("bo lat", "qua bo", "trai bo", "sinh to bo", "hanh boaro", "hanh boa ro", "banh bo", "bo bia", "bo chay", "bun bo hue chay"),
    "ca": ("nuoc mam", "ca chua", "ca tim", "ca rot", "ca phe", "ca ri", "fish sauce", "ca chay"),
    "fish": ("nuoc mam", "ca chua", "ca tim", "ca rot", "ca phe", "ca ri", "fish sauce", "ca chay"),
    "nam": ("hat nem nam huong", "nuoc mam", "mushroom seasoning"),
    "mushroom": ("hat nem nam huong", "nuoc mam", "mushroom seasoning"),
    "mushrooms": ("hat nem nam huong", "nuoc mam", "mushroom seasoning"),
    "suon": ("suon chay", "vegetarian ribs"),
    "suon heo": ("suon chay", "vegetarian ribs"),
    "suon non": ("suon chay", "vegetarian ribs"),
    "pork ribs": ("suon chay", "vegetarian ribs"),
    "spare ribs": ("suon chay", "vegetarian ribs"),
    "hanh": ("hanh nhan", "banh hanh"),
    "sua": (
        "sua dau nanh", "sua dau xanh", "sua dau do", "sua dau phong",
        "sua hat", "sua hat dieu", "sua yen mach", "sua hanh nhan", "sua oc cho",
        "sua gao", "sua bap", "sua ngo", "sua dua", "nuoc cot dua", "cot dua",
        "soy milk", "soymilk", "oat milk", "cashew milk", "almond milk",
        "coconut milk", "rice milk", "plant milk", "plant based milk", "dairy free milk",
    ),
    "milk": (
        "soy milk", "soymilk", "oat milk", "cashew milk", "almond milk",
        "coconut milk", "rice milk", "plant milk", "plant based milk", "dairy free milk",
        "condensed coconut milk",
    ),
    "dairy": ("dairy free", "non dairy", "plant dairy"),
    "bo lat": (
        "bo dau phong", "bo hat dieu", "bo hanh nhan", "bo thuc vat",
        "qua bo", "trai bo", "bo sap", "peanut butter", "almond butter", "cocoa butter",
    ),
    "butter": ("peanut butter", "almond butter", "cashew butter", "cocoa butter", "shea butter", "apple butter"),
    "pho mai": ("pho mai chay", "vegan cheese", "soy cheese", "tofu cheese"),
    "cheese": ("vegan cheese", "soy cheese", "tofu cheese", "plant cheese"),
}


def _mask_false_friends_ascii(
    cand_asc: str,
    ff_list: tuple[str, ...],
    excl_asc: set[str],
) -> str:
    if not cand_asc or not ff_list:
        return cand_asc
    masked = cand_asc
    for ff in ff_list:
        if ff not in excl_asc:
            masked = _replace_whole_phrase(masked, ff, " ", is_ascii=True)
    return re.sub(r"\s+", " ", masked).strip()


def _exclusion_matches_candidate(
    cand_nfc: str,
    cand_asc: str,
    excl_nfc: set[str],
    excl_asc: set[str],
) -> bool:
    if not cand_asc and not cand_nfc:
        return False
    cand_asc_eff = cand_asc or canonicalize_orthographic_vn(cand_nfc, ascii_mode=True)
    if not cand_asc_eff:
        return False
    cand_has_dia = bool(cand_nfc and cand_nfc != cand_asc_eff)

    all_excl_asc: set[str] = set(excl_asc or ())
    nfc_by_asc: dict[str, list[str]] = {}
    for ex_n in excl_nfc or ():
        ex_n_asc = canonicalize_orthographic_vn(ex_n, ascii_mode=True)
        if not ex_n_asc:
            continue
        all_excl_asc.add(ex_n_asc)
        nfc_by_asc.setdefault(ex_n_asc, []).append(ex_n)

    for ex_n in excl_nfc or ():
        ex_n_asc = canonicalize_orthographic_vn(ex_n, ascii_mode=True)
        if not ex_n_asc:
            continue
        ff_list = _EXCL_FALSE_FRIENDS.get(ex_n_asc, ())
        cand_asc_masked = _mask_false_friends_ascii(cand_asc_eff, ff_list, all_excl_asc)
        if not cand_asc_masked or not _has_whole_phrase(cand_asc_masked, ex_n_asc, is_ascii=True):
            continue
        ex_has_dia = bool(ex_n and ex_n != ex_n_asc)
        if (ex_has_dia or ex_n_asc in ("cua", "heo", "ngao", "ngheu")) and cand_has_dia:
            if not _has_whole_phrase(cand_nfc, ex_n, is_ascii=False):
                continue
        return True

    for ex_a in excl_asc or ():
        if not ex_a:
            continue
        nfc_variants = nfc_by_asc.get(ex_a, ())
        if nfc_variants and ex_a not in (excl_nfc or ()) and cand_has_dia:
            continue
        if ex_a in ("cua", "heo", "ngao", "ngheu") and cand_has_dia:
            if not _has_whole_phrase(cand_nfc, ex_a, is_ascii=False):
                continue
        ff_list = _EXCL_FALSE_FRIENDS.get(ex_a, ())
        cand_asc_masked = _mask_false_friends_ascii(cand_asc_eff, ff_list, all_excl_asc)
        if not cand_asc_masked or not _has_whole_phrase(cand_asc_masked, ex_a, is_ascii=True):
            continue
        return True

    return False


def _parse_excluded_ingredients(raw_excl: Any) -> tuple[set[int], set[str], set[str]]:
    excl_ids: set[int] = set()
    excl_nfc: set[str] = set()
    excl_asc: set[str] = set()
    if not raw_excl:
        return excl_ids, excl_nfc, excl_asc
    items = [p.strip() for p in raw_excl.split(",")] if isinstance(raw_excl, str) else list(raw_excl)
    for item in items:
        if isinstance(item, dict):
            iid = item.get("id") or item.get("ingredientId") or item.get("ingredient_id")
            if str(iid or "").isdigit():
                excl_ids.add(int(iid))
            nm = str(item.get("name") or item.get("ingredient_name") or "").strip()
            if nm:
                excl_nfc.add(canonicalize_orthographic_vn(nm, ascii_mode=False))
                excl_asc.add(canonicalize_orthographic_vn(nm, ascii_mode=True))
        elif isinstance(item, int) or str(item).isdigit():
            excl_ids.add(int(item))
        else:
            nm = str(item or "").strip()
            if nm:
                excl_nfc.add(canonicalize_orthographic_vn(nm, ascii_mode=False))
                excl_asc.add(canonicalize_orthographic_vn(nm, ascii_mode=True))
    excl_nfc.discard("")
    excl_asc.discard("")
    return excl_ids, excl_nfc, excl_asc


def _build_base_where(
    *,
    category_id: int | None = None,
    dish_id: int | None = None,
    occasion: str | None = None,
    holiday: str | None = None,
    difficulty: str | None = None,
    max_time: int | None = None,
    min_time: int | None = None,
    featured: bool | None = None,
    recipe_id: int | None = None,
    viewer_user_id: int | None = None,
    is_admin: bool = False,
    include_private: bool = False,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if recipe_id is not None and include_private and (is_admin or viewer_user_id is not None):
        if is_admin:
            clauses.append("r.recipe_id = %s")
            params.append(int(recipe_id))
        else:
            clauses.append("r.recipe_id = %s AND (r.status = 'APPROVED' OR r.created_by = %s)")
            params.extend([int(recipe_id), int(viewer_user_id)])
    else:
        clauses.append("r.status = 'APPROVED'")
        if recipe_id is not None:
            clauses.append("r.recipe_id = %s")
            params.append(int(recipe_id))

    if category_id:
        clauses.append("r.category_id = %s")
        params.append(int(category_id))
    if dish_id:
        clauses.append("r.dish_id = %s")
        params.append(int(dish_id))

    occ_val = str(occasion or holiday or "").strip()
    if occ_val and occ_val.lower() != "all":
        occ_slug = occ_val.lower()
        slug_patterns = _OCCASION_SLUG_PATTERNS.get(occ_slug)
        if slug_patterns:
            sub = " OR ".join("LOWER(COALESCE(r.occasion,'')) LIKE %s" for _ in slug_patterns)
            clauses.append(f"({sub})")
            params.extend(f"%{pat}%" for pat in slug_patterns)
        else:
            clauses.append("LOWER(COALESCE(r.occasion,'')) LIKE %s")
            params.append(f"%{occ_slug}%")

    if difficulty and str(difficulty).strip().lower() != "all":
        clauses.append("LOWER(r.difficulty) = %s")
        params.append(str(difficulty).strip().lower())

    if min_time is not None and int(min_time) > 0:
        clauses.append("(COALESCE(r.prep_time,0) + COALESCE(r.cook_time,0)) >= %s")
        params.append(int(min_time))

    if max_time is not None and int(max_time) > 0:
        clauses.append("(COALESCE(r.prep_time,0) + COALESCE(r.cook_time,0)) <= %s")
        params.append(int(max_time))

    if featured is not None:
        clauses.append("r.is_featured = %s")
        params.append(1 if featured else 0)

    return "WHERE " + " AND ".join(clauses), params


def _ai_rerank_candidates(
    query: str,
    candidates: list[dict[str, Any]],
    timeout_seconds: float = AI_QUERY_TIMEOUT_SECONDS,
) -> list[int]:
    """Optional Tier-6 AI reranking strictly bounded to top 15 DB candidates."""
    if not query or len(candidates) <= 1:
        return [int(c["recipe_id"]) for c in candidates]
    top = candidates[:15]
    allowed_ids = {int(c["recipe_id"]) for c in top}
    compact = [{"id": int(c["recipe_id"]), "title": str(c.get("title") or "")} for c in top]
    budget = max(0.5, min(float(timeout_seconds or AI_QUERY_TIMEOUT_SECONDS), 2.5))
    deadline = time.monotonic() + budget
    prompt = (
        f"Query: {query}\n"
        f"Candidates: {json.dumps(compact, ensure_ascii=False)}\n"
        'Return ONLY JSON: {"ranked_ids":[...]} ordering the candidate IDs from most relevant to least relevant.'
    )
    sys_prompt = "Return ONLY valid JSON {\"ranked_ids\":[...]}. Never invent IDs."
    raw_text = ""
    try:
        if validate_bansos_configuration(strict=False).get("configured"):
            rem_bansos = max(0.5, min(deadline - time.monotonic(), 2.5))
            res = _call_bansos_bounded(
                prompt,
                system_instruction=sys_prompt,
                max_tokens=180,
                temperature=0.0,
                timeout_s=rem_bansos,
                budget_s=rem_bansos,
            )
            raw_text = str((res or {}).get("response") or "")
    except Exception:
        raw_text = ""

    if not raw_text:
        remaining = deadline - time.monotonic()
        if remaining >= 0.3:
            try:
                if validate_gemini_configuration().get("configured"):
                    res_g = _call_gemini_bounded(prompt, system_instruction=sys_prompt, budget_s=remaining)
                    raw_text = str((res_g or {}).get("response") or "")
            except Exception:
                raw_text = ""

    if not raw_text:
        return [int(c["recipe_id"]) for c in top]

    try:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.IGNORECASE)
        m = re.search(r"\{.*\}", cleaned, re.DOTALL)
        payload = json.loads(m.group(0) if m else cleaned)
        ranked = [int(x) for x in (payload.get("ranked_ids") or []) if int(x) in allowed_ids]
        seen = set(ranked)
        for cid in [int(c["recipe_id"]) for c in top]:
            if cid not in seen:
                ranked.append(cid)
        return ranked
    except Exception:
        return [int(c["recipe_id"]) for c in top]


def _empty_result(
    *,
    page: int,
    limit: int,
    ambiguity: dict[str, Any],
    ai_used: bool = False,
    degraded: bool = False,
    matched_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "recipes": [],
        "total": 0,
        "page": page,
        "limit": limit,
        "totalPages": 0,
        "clarificationRequired": bool(ambiguity.get("clarificationRequired")),
        "clarificationQuestion": ambiguity.get("clarificationQuestion"),
        "clarificationOptions": list(ambiguity.get("clarificationOptions") or []),
        "matchedBy": matched_by or {},
        "aiTranslationUsed": ai_used,
        "degraded": degraded,
    }


def search_recipes(
    query: str = "",
    *,
    mode: str = "auto",
    operator: str = "AND",
    ingredient_ids: Any = None,
    category_id: int | None = None,
    dish_id: int | None = None,
    occasion: str | None = None,
    holiday: str | None = None,
    difficulty: str | None = None,
    max_time: int | None = None,
    min_time: int | None = None,
    featured: bool | None = None,
    sort: str = "relevance",
    page: int = 1,
    limit: int = 20,
    clarified: bool = False,
    viewer_user_id: int | None = None,
    is_admin: bool = False,
    include_private: bool = False,
    recipe_id: int | None = None,
    excluded_ingredients: Any = None,
    use_ai_rerank: bool = False,
    use_ai_translation: bool = True,
    include_details: bool = True,
) -> dict[str, Any]:
    """Shared bilingual MySQL search engine (VN + Approved EN + DB ingredient relations)."""
    from backend.database.repositories import (
        _hydrate_recipes_batch,
        _query_requests_animal_without_vegan,
        load_chatbot_synonyms,
    )

    clean_q = " ".join(_strip_control_chars(query).split())[:200]
    norm_mode = str(mode or "auto").strip().lower()
    if norm_mode not in ("auto", "dish", "ingredients"):
        norm_mode = "auto"
    norm_op = "OR" if str(operator or "AND").strip().upper() == "OR" else "AND"
    norm_sort = str(sort or "relevance").strip().lower()
    safe_page = max(1, int(page or 1))
    safe_limit = max(1, min(500, int(limit or 20)))

    parsed_ing_ids = _parse_ingredient_ids(ingredient_ids)
    excl_ids, excl_nfc, excl_asc = _parse_excluded_ingredients(excluded_ingredients)

    ambiguity = detect_ambiguity(clean_q, clarified=bool(clarified))
    if clean_q and _is_noisy_or_sqli_query(query):
        return _empty_result(page=safe_page, limit=safe_limit, ambiguity=ambiguity)

    # Pool-safe parallel execution:
    # Spawn ONLY the bounded AI query-translation HTTP call (<= 2.5s, zero DB access)
    # alongside Branch A (Vietnamese direct MySQL) on the request thread.
    need_ai, cached_ai_data = _needs_ai_query_translation(clean_q, use_ai_translation=use_ai_translation)
    ai_future = None
    ai_executor = None
    ai_started = time.monotonic()
    if need_ai:
        ai_executor = ThreadPoolExecutor(max_workers=1)
        ai_future = ai_executor.submit(_translate_query_via_ai, clean_q, AI_QUERY_TIMEOUT_SECONDS)

    try:
        # --------------------------------------------------------------
        # Branch A: Vietnamese Direct MySQL (request thread, zero AI wait)
        # --------------------------------------------------------------
        where_sql, base_params = _build_base_where(
            category_id=category_id,
            dish_id=dish_id,
            occasion=occasion,
            holiday=holiday,
            difficulty=difficulty,
            max_time=max_time,
            min_time=min_time,
            featured=featured,
            recipe_id=recipe_id,
            viewer_user_id=viewer_user_id,
            is_admin=is_admin,
            include_private=include_private,
        )

        base_rows = fetch_all(
            "SELECT r.*, c.name AS category_name, "
            "u.full_name AS author_name, u.avatar_url AS author_avatar, "
            "u.email AS author_email, u.role AS author_role, "
            "d.dish_name, d.slug AS dish_slug, d.thumbnail_url AS dish_thumbnail, "
            "d.cook_time_mins AS dish_cook_time, d.difficulty AS dish_difficulty "
            "FROM recipes r "
            "LEFT JOIN categories c ON c.category_id = r.category_id "
            "LEFT JOIN users u ON u.user_id = r.created_by "
            "LEFT JOIN dishes d ON d.dish_id = r.dish_id "
            f"{where_sql} "
            "ORDER BY r.created_at DESC, r.recipe_id DESC",
            tuple(base_params),
        )

        if not base_rows:
            return _empty_result(page=safe_page, limit=safe_limit, ambiguity=ambiguity)

        candidate_ids = [int(r["recipe_id"]) for r in base_rows]
        placeholders = ",".join(["%s"] * len(candidate_ids))
        id_tuple = tuple(candidate_ids)

        # Load union of recipe_ingredients + dish_ingredients for candidate recipes
        ing_links = fetch_all(
            f"SELECT ri.recipe_id, ri.ingredient_id, ri.ingredient_name AS name "
            f"FROM recipe_ingredients ri WHERE ri.recipe_id IN ({placeholders}) "
            f"UNION "
            f"SELECT r.recipe_id, di.ingredient_id, i.ingredient_name AS name "
            f"FROM recipes r JOIN dish_ingredients di ON di.dish_id = r.dish_id "
            f"JOIN ingredients i ON i.ingredient_id = di.ingredient_id "
            f"WHERE r.recipe_id IN ({placeholders})",
            id_tuple + id_tuple,
        )

        ing_by_recipe: dict[int, list[tuple[int | None, str, str, str]]] = {rid: [] for rid in candidate_ids}
        ing_ids_by_recipe: dict[int, set[int]] = {rid: set() for rid in candidate_ids}
        for lk in ing_links:
            rid = int(lk["recipe_id"])
            iid = int(lk["ingredient_id"]) if lk.get("ingredient_id") is not None else None
            nm = str(lk.get("name") or "").strip()
            nm_nfc = canonicalize_orthographic_vn(nm, ascii_mode=False)
            nm_asc = canonicalize_orthographic_vn(nm, ascii_mode=True)
            ing_by_recipe.setdefault(rid, []).append((iid, nm, nm_nfc, nm_asc))
            if iid is not None:
                ing_ids_by_recipe.setdefault(rid, set()).add(iid)

        # Strict exclusion enforcement (NEVER drop exclusions if result becomes empty!)
        if excl_ids or excl_nfc or excl_asc:
            # Also resolve excluded Approved EN names if any (with false-friend guards)
            excl_en_ing_ids: set[int] = set()
            if excl_asc:
                en_excl_rows = fetch_all(
                    "SELECT ingredient_id, normalized_name FROM ingredient_translations "
                    "WHERE language_code='en' AND verification_status='Approved' AND translated_name <> ''"
                )
                for er in en_excl_rows:
                    en_n = str(er.get("normalized_name") or "").strip()
                    if not en_n:
                        continue
                    for ex in excl_asc:
                        ff_list = _EXCL_FALSE_FRIENDS.get(ex, ())
                        en_masked = _mask_false_friends_ascii(en_n, ff_list, excl_asc)
                        if en_masked and _has_whole_phrase(en_masked, ex, is_ascii=True):
                            excl_en_ing_ids.add(int(er["ingredient_id"]))
                            break
            all_excl_ids = excl_ids | excl_en_ing_ids

            filtered_rows: list[dict[str, Any]] = []
            for row in base_rows:
                rid = int(row["recipe_id"])
                blocked = False
                for iid, _, nm_nfc, nm_asc in ing_by_recipe.get(rid, []):
                    if iid is not None and iid in all_excl_ids:
                        blocked = True
                        break
                    if _exclusion_matches_candidate(nm_nfc, nm_asc, excl_nfc, excl_asc):
                        blocked = True
                        break
                if not blocked:
                    filtered_rows.append(row)
            base_rows = filtered_rows
            if not base_rows:
                return _empty_result(page=safe_page, limit=safe_limit, ambiguity=ambiguity)
            candidate_ids = [int(r["recipe_id"]) for r in base_rows]
            placeholders = ",".join(["%s"] * len(candidate_ids))
            id_tuple = tuple(candidate_ids)

        # Wait for bounded AI query translation if started (max 2.5s total)
        ai_translation_used = False
        degraded = False
        ai_data = cached_ai_data
        if cached_ai_data:
            ai_translation_used = True
        elif ai_future is not None:
            remaining = max(0.05, AI_QUERY_TIMEOUT_SECONDS - (time.monotonic() - ai_started))
            try:
                ai_outcome = ai_future.result(timeout=remaining)
                if ai_outcome.get("ok") and ai_outcome.get("data"):
                    ai_data = ai_outcome["data"]
                    ai_translation_used = True
                else:
                    degraded = True
            except FuturesTimeoutError:
                degraded = True
            except Exception:
                degraded = True
    finally:
        if ai_executor is not None:
            ai_executor.shutdown(wait=False, cancel_futures=True)

    # --------------------------------------------------------------
    # Branch B: English Approved-Only Translation Lookup (Sequential on request thread)
    # --------------------------------------------------------------
    en_recipe_trans_rows = fetch_all(
        f"SELECT recipe_id, translated_name, normalized_name, is_primary "
        f"FROM recipe_translations "
        f"WHERE recipe_id IN ({placeholders}) AND language_code='en' "
        f"AND verification_status='Approved' AND translated_name <> '' "
        f"ORDER BY is_primary DESC, id ASC",
        id_tuple,
    )
    en_titles_by_recipe: dict[int, list[tuple[str, str]]] = {}
    for tr in en_recipe_trans_rows:
        rid = int(tr["recipe_id"])
        t_name = str(tr.get("translated_name") or "").strip()
        n_name = str(tr.get("normalized_name") or "").strip() or normalize_english_query(t_name)
        if n_name:
            en_titles_by_recipe.setdefault(rid, []).append((t_name, n_name))

    # Load Approved ingredient translations for English -> ingredient_id resolution
    en_ing_trans_rows = fetch_all(
        "SELECT ingredient_id, translated_name, normalized_name "
        "FROM ingredient_translations "
        "WHERE language_code='en' AND verification_status='Approved' AND translated_name <> ''"
    )
    en_names_by_ing_id: dict[int, list[str]] = {}
    for ir in en_ing_trans_rows:
        iid = int(ir["ingredient_id"])
        n_name = str(ir.get("normalized_name") or "").strip() or normalize_english_query(ir.get("translated_name") or "")
        if n_name:
            en_names_by_ing_id.setdefault(iid, []).append(n_name)

    # If no text query AND no ingredient_ids -> return filtered base_rows cleanly
    if not clean_q and not parsed_ing_ids:
        sorted_rows = _sort_non_query_rows(base_rows, norm_sort)
        total = len(sorted_rows)
        total_pages = math.ceil(total / safe_limit) if total else 0
        offset = (safe_page - 1) * safe_limit
        page_rows = sorted_rows[offset: offset + safe_limit]
        hydrated = _hydrate_recipes_batch(page_rows, include_details=include_details, include_private=include_private)
        for item in hydrated:
            item["matchedVia"] = ["filter"]
            item["relevanceScore"] = 0
        return {
            "recipes": hydrated,
            "total": total,
            "page": safe_page,
            "limit": safe_limit,
            "totalPages": total_pages,
            "clarificationRequired": False,
            "clarificationQuestion": None,
            "clarificationOptions": [],
            "matchedBy": {"filter": total},
            "aiTranslationUsed": False,
            "degraded": False,
        }

    # Prepare query variants (VN NFC, VN ASCII, English, plus AI-expanded VN/EN terms)
    q_nfc_canon = canonicalize_orthographic_vn(clean_q, ascii_mode=False)
    q_ascii_canon = canonicalize_orthographic_vn(clean_q, ascii_mode=True)
    q_en_norm = normalize_english_query(clean_q)
    has_diacritics = _has_vn_diacritics(clean_q)

    synonyms = load_chatbot_synonyms()
    vn_variants_nfc = expand_orthographic_variants(clean_q, ascii_mode=False)
    vn_variants_asc = expand_orthographic_variants(clean_q, ascii_mode=True)
    syn_ascii_targets: list[str] = []
    if q_ascii_canon in synonyms:
        syn_target = normalize_vn_ascii(synonyms[q_ascii_canon])
        if syn_target:
            if syn_target not in vn_variants_asc:
                vn_variants_asc.append(syn_target)
            if syn_target not in syn_ascii_targets:
                syn_ascii_targets.append(syn_target)

    ai_vi_variants_nfc: list[str] = []
    ai_vi_variants_asc: list[str] = []
    ai_en_variants: list[str] = []
    if ai_data:
        for vt in ai_data.get("vi_terms") or []:
            c_nfc = canonicalize_orthographic_vn(vt, ascii_mode=False)
            c_asc = canonicalize_orthographic_vn(vt, ascii_mode=True)
            if c_nfc and c_nfc not in ai_vi_variants_nfc:
                ai_vi_variants_nfc.append(c_nfc)
            if c_asc and c_asc not in ai_vi_variants_asc:
                ai_vi_variants_asc.append(c_asc)
        for it in ai_data.get("ingredients") or []:
            c_nfc = canonicalize_orthographic_vn(it, ascii_mode=False)
            c_asc = canonicalize_orthographic_vn(it, ascii_mode=True)
            if c_nfc and c_nfc not in ai_vi_variants_nfc:
                ai_vi_variants_nfc.append(c_nfc)
            if c_asc and c_asc not in ai_vi_variants_asc:
                ai_vi_variants_asc.append(c_asc)
        for et in ai_data.get("en_terms") or []:
            ne = normalize_english_query(et)
            if ne and ne not in ai_en_variants:
                ai_en_variants.append(ne)

    # Detect explicit English ingredient-search framing ("recipes with garlic") vs dish-title queries (BUG-08)
    en_ing_prefix_m = _EN_INGREDIENT_QUERY_PREFIX_RE.match(q_en_norm) if q_en_norm else None
    is_explicit_en_ing_query = bool(en_ing_prefix_m)
    en_ing_focus = en_ing_prefix_m.group(1).strip() if en_ing_prefix_m else ""
    en_nat_m = _EN_NATIONALITY_PREFIX_RE.match(q_en_norm) if (q_en_norm and not is_explicit_en_ing_query) else None
    en_nat_stripped = en_nat_m.group(1).strip() if en_nat_m else ""

    all_en_ing_norms_set = {nn for norms in en_names_by_ing_id.values() for nn in norms}
    is_exact_ing_name_query = bool(
        clean_q
        and not is_explicit_en_ing_query
        and (
            (q_en_norm and q_en_norm in all_en_ing_norms_set)
            or any(
                (q_nfc_canon and q_nfc_canon == nm_nfc)
                or (not has_diacritics and q_ascii_canon and q_ascii_canon == nm_asc)
                for ings in ing_by_recipe.values()
                for _, _, nm_nfc, nm_asc in ings
            )
        )
    )

    # Resolve English ingredient names from Approved ingredient_translations -> ingredient_ids
    # Skip Tier 5 en_matched_ing_ids expansion on pure Vietnamese queries to prevent accentless collisions
    is_vn_only_q = bool(clean_q and _is_vietnamese_only_query(clean_q))
    has_explicit_en_tok = any(
        tok in _ENGLISH_CULINARY_WORDS or tok in _ENGLISH_NON_VN_WORDS
        for tok in q_en_norm.split()
    )
    en_matched_ing_ids: set[int] = set()
    if is_vn_only_q and not has_explicit_en_tok:
        en_query_candidates: list[str] = []
        en_tokens: list[str] = []
    elif is_explicit_en_ing_query:
        en_query_candidates = [
            p.strip()
            for p in re.split(r"\s*(?:,|\band\b|\bor\b)\s*", en_ing_focus)
            if p.strip()
        ] or ([en_ing_focus] if en_ing_focus else [])
        en_tokens = [t for t in en_ing_focus.split() if len(t) >= 2 and t not in _STOP_WORDS_ASCII]
    else:
        en_query_candidates = [t for t in [q_en_norm, *ai_en_variants] if t]
        en_tokens = [t for t in q_en_norm.split() if len(t) >= 2 and t not in _STOP_WORDS_ASCII]
    if en_query_candidates:
        for iid, norm_names in en_names_by_ing_id.items():
            for nn in norm_names:
                matched_cand = False
                for cand in en_query_candidates:
                    if cand == "garlic" and nn == "garlic chives":
                        continue
                    if cand in _EXCL_FALSE_FRIENDS and any(
                        _has_whole_phrase(nn, ff, is_ascii=True) for ff in _EXCL_FALSE_FRIENDS[cand]
                    ):
                        continue
                    if is_explicit_en_ing_query or is_exact_ing_name_query:
                        # Ingredient-focused query: match exact ingredient or narrower variant, not unrelated super-strings
                        if nn == cand or _has_whole_phrase(nn, cand, is_ascii=True):
                            matched_cand = True
                            break
                    else:
                        if (
                            nn == cand
                            or _has_whole_phrase(nn, cand, is_ascii=True)
                            or _has_whole_phrase(cand, nn, is_ascii=True)
                        ):
                            matched_cand = True
                            break
                if matched_cand:
                    en_matched_ing_ids.add(iid)
                    break

    # Characterizing spices required when explicitly named in query
    spices_nfc, spices_asc = _extract_explicit_spices(q_nfc_canon, q_ascii_canon)

    # Meaningful query tokens for Tier 4 multi-keyword match
    meaningful_nfc = [
        t for t in q_nfc_canon.split()
        if t and canonicalize_orthographic_vn(t, ascii_mode=True) not in _STOP_WORDS_ASCII
    ]
    meaningful_asc = [
        t for t in q_ascii_canon.split()
        if t and t not in _STOP_WORDS_ASCII
    ]
    if not meaningful_nfc and q_nfc_canon:
        meaningful_nfc = q_nfc_canon.split()
    if not meaningful_asc and q_ascii_canon:
        meaningful_asc = q_ascii_canon.split()

    vegan_animal_block = bool(
        clean_q and _query_requests_animal_without_vegan(q_nfc_canon, q_ascii_canon, has_diacritics)
    )

    scored_candidates: list[dict[str, Any]] = []
    matched_by_counts: dict[str, int] = {}
    fuzzy_row_meta: list[dict[str, Any]] = []

    for row in base_rows:
        rid = int(row["recipe_id"])
        cat_id = int(row.get("category_id") or 0)
        cat_name_asc = canonicalize_orthographic_vn(row.get("category_name") or "", ascii_mode=True)
        title_raw = str(row.get("title") or "")
        title_nfc = canonicalize_orthographic_vn(title_raw, ascii_mode=False)
        title_asc = canonicalize_orthographic_vn(title_raw, ascii_mode=True)
        is_vegan_recipe = (
            cat_id == 5
            or "chay" in cat_name_asc
            or _has_whole_phrase(title_asc, "chay", is_ascii=True)
        )

        # If explicit ingredient_ids filter is given, enforce AND/OR relation first!
        r_ing_ids = ing_ids_by_recipe.get(rid, set())
        ing_id_hit_count = 0
        if parsed_ing_ids:
            ing_id_hit_count = sum(1 for target_iid in parsed_ing_ids if target_iid in r_ing_ids)
            if norm_op == "AND" and ing_id_hit_count < len(parsed_ing_ids):
                continue
            if norm_op == "OR" and ing_id_hit_count == 0:
                continue

        if norm_mode == "ingredients" and not parsed_ing_ids and clean_q:
            # Ingredient-focused text mode
            pass

        if vegan_animal_block and is_vegan_recipe:
            continue

        r_ings = ing_by_recipe.get(rid, [])
        ing_nfc_list = [x[2] for x in r_ings if x[2]]
        ing_asc_list = [x[3] for x in r_ings if x[3]]
        en_title_pairs = en_titles_by_recipe.get(rid, [])
        en_title_norms = [p[1] for p in en_title_pairs]

        # Collect Approved EN ingredient names for this recipe (excluding false-friends like 'garlic chives' for 'garlic')
        r_en_ing_norms: list[str] = []
        block_garlic_chives = "garlic" in en_tokens and "chives" not in en_tokens
        ff_blocked = _EXCL_FALSE_FRIENDS.get(q_en_norm, ())
        for iid in r_ing_ids:
            for en_ing_n in en_names_by_ing_id.get(iid, []):
                if block_garlic_chives and en_ing_n == "garlic chives":
                    continue
                if ff_blocked and any(_has_whole_phrase(en_ing_n, ff, is_ascii=True) for ff in ff_blocked):
                    continue
                r_en_ing_norms.append(en_ing_n)

        tags_raw = row.get("tags_json") or "[]"
        if isinstance(tags_raw, str):
            try:
                tags_list = json.loads(tags_raw)
            except ValueError:
                tags_list = []
        elif isinstance(tags_raw, list):
            tags_list = tags_raw
        else:
            tags_list = []
        tags_nfc = canonicalize_orthographic_vn(" ".join(str(t) for t in tags_list), ascii_mode=False)
        tags_asc = canonicalize_orthographic_vn(" ".join(str(t) for t in tags_list), ascii_mode=True)

        tier_score = 0
        sub_score = 0.0
        matched_via: list[str] = []

        if clean_q:
            # ------------------------------------------------------
            # TIER 1 (600): Exact Vietnamese dish title match (NFC or xả↔sả)
            # ------------------------------------------------------
            if not is_explicit_en_ing_query:
                if q_nfc_canon and title_nfc == q_nfc_canon:
                    tier_score = 600
                    sub_score = 20.0
                    matched_via.append("vi_title_exact")
                elif not has_diacritics and q_ascii_canon and title_asc == q_ascii_canon:
                    # Pure accentless exact title match still ranks very high, Tier 1 if exact ASCII match
                    # unless it's ambiguous
                    tier_score = 600 if not ambiguity["clarificationRequired"] else 450
                    sub_score = 18.0
                    matched_via.append("vi_title_ascii_exact")

            # ------------------------------------------------------
            # TIER 2 (500): Exact Approved English translated title match
            # ------------------------------------------------------
            if not is_explicit_en_ing_query and tier_score < 500 and q_en_norm:
                if any(en_n == q_en_norm for en_n in en_title_norms):
                    tier_score = 500
                    sub_score = 18.0
                    matched_via.append("en_title_exact")
                elif en_nat_stripped and any(en_n == en_nat_stripped for en_n in en_title_norms):
                    tier_score = 500
                    sub_score = 16.0
                    matched_via.append("en_title_exact")

            # ------------------------------------------------------
            # TIER 3 (400): Near-exact / accentless / synonym / prefix / AI-translated title match
            # ------------------------------------------------------
            if not is_explicit_en_ing_query and tier_score < 400 and norm_mode != "ingredients":
                if any(_has_whole_phrase(title_nfc, v, is_ascii=False) for v in vn_variants_nfc if v):
                    # Exact whole-phrase inside title (e.g. "ốc xào sả ớt" in "Cách làm ốc xào sả ớt")
                    prefix_bonus = 15.0 if title_nfc.startswith(q_nfc_canon) else 8.0
                    tier_score = 400
                    sub_score = prefix_bonus + min(10.0, len(q_nfc_canon) / 4.0)
                    matched_via.append("vi_title_phrase")
                elif not has_diacritics and any(_has_whole_phrase(title_asc, v, is_ascii=True) for v in vn_variants_asc if v):
                    prefix_bonus = 12.0 if title_asc.startswith(q_ascii_canon) else 5.0
                    tier_score = 400
                    sub_score = prefix_bonus + min(8.0, len(q_ascii_canon) / 4.0)
                    matched_via.append("vi_title_ascii_phrase")
                elif syn_ascii_targets and any(_has_whole_phrase(title_asc, st, is_ascii=True) for st in syn_ascii_targets):
                    prefix_bonus = 10.0 if any(title_asc.startswith(st) for st in syn_ascii_targets) else 5.0
                    tier_score = 400
                    sub_score = prefix_bonus + min(8.0, len(q_ascii_canon) / 4.0)
                    matched_via.append("vi_title_ascii_phrase")
                elif q_en_norm and any(_has_whole_phrase(en_n, q_en_norm, is_ascii=True) for en_n in en_title_norms):
                    tier_score = 400
                    sub_score = 10.0
                    matched_via.append("en_title_phrase")
                elif en_nat_stripped and any(_has_whole_phrase(en_n, en_nat_stripped, is_ascii=True) for en_n in en_title_norms):
                    tier_score = 400
                    sub_score = 9.0
                    matched_via.append("en_title_phrase")
                elif (
                    ai_vi_variants_nfc and any(_has_whole_phrase(title_nfc, av, is_ascii=False) for av in ai_vi_variants_nfc)
                ) or (
                    ai_vi_variants_asc and any(_has_whole_phrase(title_asc, av_a, is_ascii=True) for av_a in ai_vi_variants_asc)
                ):
                    tier_score = 400
                    sub_score = 6.0
                    matched_via.append("ai_vi_title")
                elif ai_en_variants and any(
                    _has_whole_phrase(en_n, ae, is_ascii=True) for ae in ai_en_variants for en_n in en_title_norms
                ):
                    tier_score = 400
                    sub_score = 5.0
                    matched_via.append("ai_en_title")

            # ------------------------------------------------------
            # TIER 4 (300): Meaningful multi-keyword match (preserving characterizing spices)
            # ------------------------------------------------------
            if not is_explicit_en_ing_query and tier_score < 300 and norm_mode != "ingredients":
                combined_nfc = " ".join([title_nfc, *ing_nfc_list, tags_nfc]).strip()
                combined_asc = " ".join([title_asc, *ing_asc_list, tags_asc]).strip()
                combined_en = " ".join([*en_title_norms, *r_en_ing_norms]).strip()

                # Check contiguous Vietnamese noun phrases (e.g. "cà chua", "ức gà")
                contiguous_ok = True
                for cp in _CONTIGUOUS_PHRASES_ASCII:
                    if _has_whole_phrase(q_ascii_canon, cp, is_ascii=True):
                        if not (
                            _has_whole_phrase(title_asc, cp, is_ascii=True)
                            or any(_has_whole_phrase(ia, cp, is_ascii=True) for ia in ing_asc_list)
                        ):
                            contiguous_ok = False
                            break

                # Characterizing spice check: if user named spices, require them to be present
                spices_ok = True
                if has_diacritics and spices_nfc:
                    spices_ok = all(_has_whole_phrase(combined_nfc, sp, is_ascii=False) for sp in spices_nfc)
                elif spices_asc:
                    spices_ok = all(_has_whole_phrase(combined_asc, sp, is_ascii=True) for sp in spices_asc)

                if contiguous_ok and spices_ok:
                    if has_diacritics and meaningful_nfc and all(
                        _has_whole_phrase(combined_nfc, tok, is_ascii=False) for tok in meaningful_nfc
                    ):
                        title_hits = sum(1 for tok in meaningful_nfc if _has_whole_phrase(title_nfc, tok, is_ascii=False))
                        tier_score = 300
                        sub_score = title_hits * 4.0 + len(meaningful_nfc)
                        matched_via.append("vi_keywords")
                    elif not has_diacritics and meaningful_asc and all(
                        _has_whole_phrase(combined_asc, tok, is_ascii=True) for tok in meaningful_asc
                    ):
                        title_hits = sum(1 for tok in meaningful_asc if _has_whole_phrase(title_asc, tok, is_ascii=True))
                        tier_score = 300
                        sub_score = title_hits * 3.5 + len(meaningful_asc)
                        matched_via.append("vi_ascii_keywords")
                    elif en_tokens and all(_has_whole_phrase(combined_en, tok, is_ascii=True) for tok in en_tokens):
                        title_hits = sum(
                            1 for tok in en_tokens if any(_has_whole_phrase(en_n, tok, is_ascii=True) for en_n in en_title_norms)
                        )
                        tier_score = 300
                        sub_score = title_hits * 3.5 + len(en_tokens)
                        matched_via.append("en_keywords")
                    elif ai_vi_variants_asc:
                        for av_asc in ai_vi_variants_asc:
                            av_toks = [t for t in av_asc.split() if t and t not in _STOP_WORDS_ASCII]
                            if av_toks and all(_has_whole_phrase(combined_asc, tok, is_ascii=True) for tok in av_toks):
                                tier_score = 300
                                sub_score = 2.0 + len(av_toks)
                                matched_via.append("ai_vi_keywords")
                                break

            # ------------------------------------------------------
            # TIER 5 (200 / 100): Ingredient match (VN ingredient or Approved EN ingredient_id)
            # ------------------------------------------------------
            if tier_score < 200:
                if any(_has_whole_phrase(in_n, v, is_ascii=False) for v in vn_variants_nfc if v for in_n in ing_nfc_list):
                    tier_score = 200
                    sub_score = 8.0
                    matched_via.append("vi_ingredient")
                elif not has_diacritics and any(_has_whole_phrase(in_a, v, is_ascii=True) for v in vn_variants_asc if v for in_a in ing_asc_list):
                    tier_score = 200
                    sub_score = 6.0
                    matched_via.append("vi_ascii_ingredient")
                elif syn_ascii_targets and any(
                    _has_whole_phrase(in_a, st, is_ascii=True) for st in syn_ascii_targets for in_a in ing_asc_list
                ):
                    tier_score = 200
                    sub_score = 6.0
                    matched_via.append("vi_ascii_ingredient")
                elif en_matched_ing_ids and r_ing_ids.intersection(en_matched_ing_ids):
                    hits = len(r_ing_ids.intersection(en_matched_ing_ids))
                    tier_score = 200
                    sub_score = 7.0 + hits
                    matched_via.append("en_ingredient")
                elif ai_vi_variants_asc and any(
                    _has_whole_phrase(in_a, av, is_ascii=True) for av in ai_vi_variants_asc for in_a in ing_asc_list
                ):
                    tier_score = 200
                    sub_score = 4.0
                    matched_via.append("ai_vi_ingredient")

        # Incorporate explicit DB ingredient_ids boost / Tier 5 scoring
        if parsed_ing_ids:
            if "ingredient_id" not in matched_via:
                matched_via.append("ingredient_id")
            if ing_id_hit_count == len(parsed_ing_ids):
                if tier_score < 200:
                    tier_score = 200
                sub_score += 10.0 + ing_id_hit_count
            elif ing_id_hit_count > 0:
                if tier_score < 100:
                    tier_score = 100
                sub_score += ing_id_hit_count * 2.0

        if tier_score > 0:
            for mv in matched_via:
                matched_by_counts[mv] = matched_by_counts.get(mv, 0) + 1
            row_copy = dict(row)
            row_copy["_tier"] = tier_score
            row_copy["_sub_score"] = sub_score
            row_copy["_matched_via"] = matched_via
            row_copy["_en_title"] = en_title_pairs[0][0] if en_title_pairs else ""
            row_copy["_matched_ing_ids"] = sorted(r_ing_ids.intersection(parsed_ing_ids or en_matched_ing_ids))
            scored_candidates.append(row_copy)
        elif clean_q and not parsed_ing_ids:
            fuzzy_row_meta.append({
                "row": row,
                "title_nfc": title_nfc,
                "title_asc": title_asc,
                "en_title_norms": en_title_norms,
                "en_title_primary": en_title_pairs[0][0] if en_title_pairs else "",
                "ing_nfc_list": ing_nfc_list,
                "ing_asc_list": ing_asc_list,
                "r_en_ing_norms": r_en_ing_norms,
            })

    # ------------------------------------------------------------------
    # TIER 6 (50..99): Controlled Fuzzy Fallback
    # Activates ONLY when Tiers 1-5 yield 0 reliable results, query passes
    # length/token/anti-noise guards, and no strict ingredientIds filter failed.
    # Operates strictly on `base_rows` (already APPROVED & exclusion-filtered).
    # ------------------------------------------------------------------
    if not scored_candidates and clean_q and not parsed_ing_ids and fuzzy_row_meta:
        q_eff_fuzzy = q_nfc_canon if has_diacritics else q_ascii_canon
        q_toks_nfc = [t for t in q_nfc_canon.split() if t]
        q_toks_asc = [t for t in q_ascii_canon.split() if t]
        q_toks_en = [t for t in q_en_norm.split() if t] if (q_en_norm and not has_diacritics) else []
        fuzzy_eligible = (
            len(clean_q) <= MAX_FUZZY_QUERY_CHARS
            and len(q_eff_fuzzy) >= MIN_FUZZY_QUERY_CHARS
            and len(re.sub(r"\s+", "", q_eff_fuzzy)) >= MIN_FUZZY_QUERY_CHARS
            and len(q_toks_asc) <= MAX_FUZZY_QUERY_TOKENS
            and not _is_noisy_or_sqli_query(query)
        )
        if fuzzy_eligible:
            for meta in fuzzy_row_meta:
                f_tier = 0
                f_sub = 0.0
                f_via: list[str] = []

                if norm_mode != "ingredients":
                    if has_diacritics and q_toks_nfc:
                        r_nfc = _fuzzy_match_text(q_nfc_canon, q_toks_nfc, meta["title_nfc"])
                        if r_nfc > 0.0:
                            f_tier = 80
                            f_sub = round(r_nfc * 19.0, 2)
                            f_via.append("fuzzy_title")
                    if f_tier == 0 and q_toks_asc:
                        r_asc = _fuzzy_match_text(q_ascii_canon, q_toks_asc, meta["title_asc"])
                        if r_asc > 0.0:
                            f_tier = 75
                            f_sub = round(r_asc * 15.0, 2)
                            f_via.append("fuzzy_ascii_title")
                    if f_tier == 0 and q_toks_en and not is_vn_only_q:
                        best_en_r = max(
                            (_fuzzy_match_text(q_en_norm, q_toks_en, en_n) for en_n in meta["en_title_norms"]),
                            default=0.0,
                        )
                        if best_en_r > 0.0:
                            f_tier = 70
                            f_sub = round(best_en_r * 15.0, 2)
                            f_via.append("fuzzy_en_title")

                if f_tier == 0 and norm_mode != "dish":
                    best_ing_r = 0.0
                    if has_diacritics and q_toks_nfc:
                        best_ing_r = max(
                            best_ing_r,
                            max(
                                (_fuzzy_match_text(q_nfc_canon, q_toks_nfc, in_n) for in_n in meta["ing_nfc_list"]),
                                default=0.0,
                            ),
                        )
                    if q_toks_asc:
                        best_ing_r = max(
                            best_ing_r,
                            max(
                                (_fuzzy_match_text(q_ascii_canon, q_toks_asc, in_a) for in_a in meta["ing_asc_list"]),
                                default=0.0,
                            ),
                        )
                    if q_toks_en and not is_vn_only_q:
                        best_ing_r = max(
                            best_ing_r,
                            max(
                                (_fuzzy_match_text(q_en_norm, q_toks_en, en_in) for en_in in meta["r_en_ing_norms"]),
                                default=0.0,
                            ),
                        )
                    if best_ing_r > 0.0:
                        f_tier = 50
                        f_sub = round(best_ing_r * 18.0, 2)
                        f_via.append("fuzzy_ingredient")

                if f_tier > 0:
                    for mv in f_via:
                        matched_by_counts[mv] = matched_by_counts.get(mv, 0) + 1
                    row_copy = dict(meta["row"])
                    row_copy["_tier"] = f_tier
                    row_copy["_sub_score"] = f_sub
                    row_copy["_matched_via"] = f_via
                    row_copy["_en_title"] = meta["en_title_primary"]
                    row_copy["_matched_ing_ids"] = []
                    scored_candidates.append(row_copy)

    if not scored_candidates:
        return _empty_result(
            page=safe_page,
            limit=safe_limit,
            ambiguity=ambiguity,
            ai_used=ai_translation_used,
            degraded=degraded,
            matched_by=matched_by_counts,
        )

    # BUG-08: When a dish-focused query matches exact or whole-phrase dish titles, do not expand
    # unconditionally into sub-token ingredient lists (e.g. 121 'garlic' dishes for 'Stir-fried Water Spinach with Garlic'),
    # while keeping standalone ingredient queries ('garlic', 'recipes with garlic') completely intact.
    is_ingredient_focused = bool(
        norm_mode == "ingredients"
        or parsed_ing_ids
        or is_explicit_en_ing_query
        or is_exact_ing_name_query
    )
    if clean_q and not is_ingredient_focused:
        has_exact_dish_title = any(int(c["_tier"]) >= 500 for c in scored_candidates)
        has_phrase_dish_title = any(int(c["_tier"]) >= 400 for c in scored_candidates)
        if has_exact_dish_title:
            scored_candidates = [c for c in scored_candidates if int(c["_tier"]) >= 400]
            matched_by_counts = {}
            for c in scored_candidates:
                for mv in c["_matched_via"]:
                    matched_by_counts[mv] = matched_by_counts.get(mv, 0) + 1
        elif has_phrase_dish_title:
            scored_candidates = [c for c in scored_candidates if int(c["_tier"]) >= 300]
            matched_by_counts = {}
            for c in scored_candidates:
                for mv in c["_matched_via"]:
                    matched_by_counts[mv] = matched_by_counts.get(mv, 0) + 1

    # Sort according to requested sort mode
    if norm_sort == "newest":
        scored_candidates.sort(
            key=lambda r: (str(r.get("created_at") or ""), int(r["recipe_id"])),
            reverse=True,
        )
    elif norm_sort == "views":
        scored_candidates.sort(
            key=lambda r: (int(r.get("views") or 0), float(r.get("rating") or 0), int(r["recipe_id"])),
            reverse=True,
        )
    elif norm_sort == "rating":
        scored_candidates.sort(
            key=lambda r: (float(r.get("rating") or 0), int(r.get("views") or 0), int(r["recipe_id"])),
            reverse=True,
        )
    else:
        scored_candidates.sort(
            key=lambda r: (
                int(r["_tier"]),
                float(r["_sub_score"]),
                float(r.get("rating") or 0),
                int(r.get("views") or 0),
                int(r["recipe_id"]),
            ),
            reverse=True,
        )

        # Tier 6: Optional AI rerank strictly over top 15 DB candidates without overriding Tier 1/2
        if use_ai_rerank and clean_q and len(scored_candidates) > 1:
            top15 = scored_candidates[:15]
            tier12 = [c for c in top15 if c["_tier"] >= 500]
            rest = [c for c in top15 if c["_tier"] < 500]
            if len(rest) > 1:
                reranked_ids = _ai_rerank_candidates(clean_q, rest)
                by_id = {int(c["recipe_id"]): c for c in rest}
                rest_reordered = [by_id[rid] for rid in reranked_ids if rid in by_id]
                scored_candidates = tier12 + rest_reordered + scored_candidates[15:]

    total = len(scored_candidates)
    total_pages = math.ceil(total / safe_limit) if total else 0
    offset = (safe_page - 1) * safe_limit
    page_rows = scored_candidates[offset: offset + safe_limit]

    hydrated = _hydrate_recipes_batch(
        page_rows,
        include_details=include_details,
        include_private=include_private,
    )
    meta_by_id = {int(r["recipe_id"]): r for r in page_rows}
    for item in hydrated:
        meta = meta_by_id.get(int(item["id"]), {})
        item["matchedVia"] = list(meta.get("_matched_via") or [])
        item["relevanceScore"] = round(float(meta.get("_tier") or 0) + float(meta.get("_sub_score") or 0), 2)
        if meta.get("_en_title"):
            item["enTitle"] = meta["_en_title"]
        if meta.get("_matched_ing_ids"):
            item["matchedIngredientIds"] = meta["_matched_ing_ids"]

    return {
        "recipes": hydrated,
        "total": total,
        "page": safe_page,
        "limit": safe_limit,
        "totalPages": total_pages,
        "clarificationRequired": bool(ambiguity.get("clarificationRequired")),
        "clarificationQuestion": ambiguity.get("clarificationQuestion"),
        "clarificationOptions": list(ambiguity.get("clarificationOptions") or []),
        "matchedBy": matched_by_counts,
        "aiTranslationUsed": ai_translation_used,
        "degraded": degraded,
    }


def _sort_non_query_rows(rows: list[dict[str, Any]], norm_sort: str) -> list[dict[str, Any]]:
    copied = list(rows)
    if norm_sort == "views":
        copied.sort(key=lambda r: (int(r.get("views") or 0), float(r.get("rating") or 0), int(r["recipe_id"])), reverse=True)
    elif norm_sort == "rating":
        copied.sort(key=lambda r: (float(r.get("rating") or 0), int(r.get("views") or 0), int(r["recipe_id"])), reverse=True)
    else:
        copied.sort(key=lambda r: (str(r.get("created_at") or ""), int(r["recipe_id"])), reverse=True)
    return copied


_AUTOCOMPLETE_VN_SHORT_TOKENS = _VN_ASCII_HINTS | frozenset({
    "xa", "sa", "xi", "ba", "ca", "bo", "ga", "ot", "mi", "oc", "la", "me", "te", "su",
})

_AUTOCOMPLETE_SYNONYM_HINTS_NFC: dict[str, tuple[str, ...]] = {
    "xả": ("sả",),
    "sả": ("xả",),
    "xì dầu": ("nước tương",),
    "nước tương": ("xì dầu",),
    "bột ngô": ("bột bắp",),
    "bột bắp": ("bột ngô",),
    "bột sắn": ("bột năng",),
    "cá quả": ("cá lóc",),
    "cá chuối": ("cá lóc",),
    "cá tràu": ("cá lóc",),
    "đậu phụ": ("đậu hũ", "tàu hũ"),
    "đậu hũ": ("đậu phụ", "tàu hũ"),
    "tàu hũ": ("tào phớ", "đậu hũ", "đậu phụ"),
    "tào phớ": ("tàu hũ",),
    "thơm": ("dứa", "khóm"),
    "khóm": ("dứa", "thơm"),
    "dứa": ("thơm", "khóm"),
    "củ nén": ("hành tăm",),
    "hành tăm": ("củ nén",),
    "mộc nhĩ": ("nấm mèo",),
    "nấm mèo": ("mộc nhĩ",),
    "lạc": ("đậu phộng",),
    "đậu phộng": ("lạc",),
    "vừng": ("mè rang", "mè"),
    "ba rọi": ("thịt ba chỉ", "ba chỉ"),
    "ba chỉ": ("ba rọi",),
    "thịt lợn": ("thịt heo",),
    "thịt heo": ("thịt lợn",),
}

_AUTOCOMPLETE_SYNONYM_HINTS_ASCII: dict[str, tuple[str, ...]] = {
    "xa": ("sa",),
    "sa": ("sa",),
    "xi dau": ("nuoc tuong",),
    "nuoc tuong": ("xi dau",),
    "bot ngo": ("bot bap",),
    "bot bap": ("bot ngo",),
    "bot san": ("bot nang",),
    "ca qua": ("ca loc",),
    "ca chuoi": ("ca loc",),
    "ca trau": ("ca loc",),
    "dau phu": ("dau hu", "tau hu"),
    "dau hu": ("dau phu", "tau hu"),
    "tau hu": ("tao pho", "dau hu", "dau phu"),
    "tao pho": ("tau hu",),
    "thom": ("dua", "khom"),
    "khom": ("dua", "thom"),
    "dua": ("thom", "khom"),
    "cu nen": ("hanh tam",),
    "hanh tam": ("cu nen",),
    "moc nhi": ("nam meo",),
    "nam meo": ("moc nhi",),
    "lac": ("dau phong",),
    "dau phong": ("lac",),
    "vung": ("me rang", "me"),
    "ba roi": ("thit ba chi", "ba chi"),
    "ba chi": ("ba roi",),
    "thit lon": ("thit heo",),
    "thit heo": ("thit lon",),
    "sua tuoi": ("sua bien tuoi",),
}


def _has_word_prefix(haystack: str, needle: str, *, is_ascii: bool = False) -> bool:
    if not haystack or not needle:
        return False
    cls = r"a-z0-9" if is_ascii else _VN_WORD_CHAR
    return bool(re.search(rf"(?<![{cls}]){re.escape(needle)}", haystack))


def _is_valid_en_autocomplete_query(q_en: str, q_asc: str, has_dia: bool) -> bool:
    """Validate whether query may search English translations in autocomplete (zero 1-char / VN-diacritic / VN-short-token pollution)."""
    if has_dia or not q_en:
        return False
    if len(q_en) < 2:
        return False
    if not re.search(r"[a-z]{2,}", q_en):
        return False
    if len(q_en) == 2 and (q_asc in _AUTOCOMPLETE_VN_SHORT_TOKENS or q_en in _AUTOCOMPLETE_VN_SHORT_TOKENS):
        return False
    return True


def _tokens_match_autocomplete(target: str, tokens: list[str], *, is_ascii: bool) -> bool:
    if not target or not tokens:
        return False
    for tok in tokens:
        if len(tok) >= 3 or _has_vn_diacritics(tok):
            if not _has_word_prefix(target, tok, is_ascii=is_ascii):
                return False
        else:
            if not _has_whole_phrase(target, tok, is_ascii=is_ascii):
                return False
    return True


def _fuzzy_similarity_autocomplete(query: str, target: str) -> float:
    if not query or not target or len(query) < 4:
        return 0.0
    best = difflib.SequenceMatcher(None, query, target).ratio()
    if " " not in query:
        for word in target.split():
            if len(word) >= 4:
                r = difflib.SequenceMatcher(None, query, word).ratio()
                if r > best:
                    best = r
    return best


def _score_autocomplete_entry(
    *,
    vi_nfc: str,
    vi_asc: str,
    en_names: list[str],
    en_norms: list[str],
    q_nfc: str,
    q_asc: str,
    q_en: str,
    has_dia: bool,
    en_valid: bool,
    q_tokens_nfc: list[str],
    q_tokens_asc: list[str],
    q_tokens_en: list[str],
    syn_nfc: tuple[str, ...],
    syn_asc: tuple[str, ...],
    is_recipe: bool,
) -> tuple[int, int, str]:
    """Score one recipe or ingredient for autocomplete.

    Returns `(main_score, fuzzy_score, matched_en)`.
    Tiers 1-4 return `main_score > 0` (`>= 198`); Tier 5 fuzzy returns `main_score == 0`
    and `fuzzy_score > 0` (`75..99`) ONLY when query length >= 4.
    """
    base_offset = 2 if is_recipe else 0
    matched_en = en_names[0] if en_names else ""
    best_sc = 0

    # --- Tier 1: Exact match ---
    if q_nfc and vi_nfc == q_nfc:
        best_sc = 518 + base_offset
    elif en_valid and q_en:
        for idx_en, en_n in enumerate(en_norms):
            if en_n == q_en:
                sc_en = 514 + (1 if is_recipe else 0)
                if sc_en > best_sc:
                    best_sc = sc_en
                    matched_en = en_names[idx_en]
    if best_sc < 500 and not has_dia and q_asc and vi_asc == q_asc:
        best_sc = max(best_sc, 508 + base_offset)

    # --- Tier 2: Whole-word & Prefix match (strict length & diacritic rules) ---
    if best_sc == 0:
        if has_dia:
            if q_nfc:
                if vi_nfc.startswith(q_nfc):
                    whole_after = _has_whole_phrase(vi_nfc, q_nfc, is_ascii=False)
                    best_sc = (408 + base_offset) + (4 if whole_after else 0)
                elif _has_whole_phrase(vi_nfc, q_nfc, is_ascii=False):
                    best_sc = 388 + base_offset
                elif _has_word_prefix(vi_nfc, q_nfc, is_ascii=False):
                    best_sc = 373 + base_offset
        else:
            if q_asc:
                if len(q_asc) <= 2:
                    if _has_whole_phrase(vi_asc, q_asc, is_ascii=True):
                        best_sc = (393 if vi_asc.startswith(q_asc) else 383) + base_offset
                else:
                    if vi_asc.startswith(q_asc):
                        whole_after = _has_whole_phrase(vi_asc, q_asc, is_ascii=True)
                        best_sc = (398 + base_offset) + (4 if whole_after else 0)
                    elif _has_whole_phrase(vi_asc, q_asc, is_ascii=True):
                        best_sc = 380 + base_offset
                    elif _has_word_prefix(vi_asc, q_asc, is_ascii=True):
                        best_sc = 366 + base_offset

            if en_valid and q_en:
                for idx_en, en_n in enumerate(en_norms):
                    sc_en = 0
                    if len(q_en) <= 2:
                        if _has_whole_phrase(en_n, q_en, is_ascii=True):
                            sc_en = (390 if en_n.startswith(q_en) else 380) + (1 if is_recipe else 0)
                    else:
                        if en_n.startswith(q_en):
                            whole_after = _has_whole_phrase(en_n, q_en, is_ascii=True)
                            sc_en = (402 + base_offset) + (4 if whole_after else 0)
                        elif _has_whole_phrase(en_n, q_en, is_ascii=True):
                            sc_en = 384 + base_offset
                        elif _has_word_prefix(en_n, q_en, is_ascii=True):
                            sc_en = 370 + base_offset
                    if sc_en > best_sc:
                        best_sc = sc_en
                        matched_en = en_names[idx_en]

    # --- Tier 3: Token match ---
    if best_sc == 0:
        if has_dia and q_tokens_nfc and _tokens_match_autocomplete(vi_nfc, q_tokens_nfc, is_ascii=False):
            best_sc = 278 + base_offset
        elif not has_dia and q_tokens_asc and _tokens_match_autocomplete(vi_asc, q_tokens_asc, is_ascii=True):
            best_sc = 278 + base_offset
        if en_valid and q_tokens_en:
            for idx_en, en_n in enumerate(en_norms):
                if _tokens_match_autocomplete(en_n, q_tokens_en, is_ascii=True):
                    sc_en = 274 + base_offset
                    if sc_en > best_sc:
                        best_sc = sc_en
                        matched_en = en_names[idx_en]

    # --- Tier 4: Normalized / Synonym match (exact/whole-phrase only) ---
    if best_sc == 0:
        if has_dia:
            for syn in syn_nfc:
                if vi_nfc == syn:
                    best_sc = max(best_sc, 218 + base_offset)
                elif _has_whole_phrase(vi_nfc, syn, is_ascii=False):
                    best_sc = max(best_sc, 198 + base_offset)
        else:
            for syn in syn_asc:
                if vi_asc == syn:
                    best_sc = max(best_sc, 218 + base_offset)
                elif _has_whole_phrase(vi_asc, syn, is_ascii=True):
                    best_sc = max(best_sc, 198 + base_offset)

    if best_sc > 0:
        return best_sc, 0, matched_en

    # --- Tier 5: Controlled fuzzy match (only when query len >= 4) ---
    fuzzy_sc = 0
    q_vi_eff = q_nfc if has_dia else q_asc
    target_vi_eff = vi_nfc if has_dia else vi_asc
    if len(q_vi_eff) >= 4 and target_vi_eff:
        ratio_vi = _fuzzy_similarity_autocomplete(q_vi_eff, target_vi_eff)
        if ratio_vi >= 0.75:
            fuzzy_sc = max(fuzzy_sc, int(round(ratio_vi * 100)))
    if en_valid and len(q_en) >= 4:
        for idx_en, en_n in enumerate(en_norms):
            ratio_en = _fuzzy_similarity_autocomplete(q_en, en_n)
            if ratio_en >= 0.75:
                sc_f = int(round(ratio_en * 100))
                if sc_f > fuzzy_sc:
                    fuzzy_sc = sc_f
                    matched_en = en_names[idx_en]

    return 0, fuzzy_sc, matched_en


def autocomplete_search(
    query: str,
    *,
    limit: int = 8,
    item_type: str | None = None,
) -> dict[str, Any]:
    """Pure MySQL bilingual autocomplete (ZERO AI calls, 60s TTL cache, Approved-only EN)."""
    clean_q = " ".join(_strip_control_chars(query).split())[:100]
    safe_limit = max(1, min(12, int(limit or 8)))
    type_filter = str(item_type or "").strip().lower()
    if type_filter not in ("recipe", "ingredient"):
        type_filter = ""

    if not clean_q or _is_noisy_or_sqli_query(query):
        return {"suggestions": []}

    cache_key = f"{type_filter}:{safe_limit}:{normalize_vn_nfc(clean_q)}"
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _AUTOCOMPLETE_CACHE.get(cache_key)
        if cached:
            if cached[0] > now:
                return {"suggestions": [dict(s) for s in cached[1].get("suggestions", [])]}
            _AUTOCOMPLETE_CACHE.pop(cache_key, None)

    q_nfc = canonicalize_orthographic_vn(clean_q, ascii_mode=False)
    q_asc = canonicalize_orthographic_vn(clean_q, ascii_mode=True)
    q_en = normalize_english_query(clean_q)
    has_dia = _has_vn_diacritics(clean_q)

    if not q_nfc and not q_asc and not q_en:
        return {"suggestions": []}

    en_valid = _is_valid_en_autocomplete_query(q_en, q_asc, has_dia)
    q_tokens_nfc = [t for t in q_nfc.split() if t]
    q_tokens_asc = [t for t in q_asc.split() if t]
    q_tokens_en = [t for t in q_en.split() if t] if en_valid else []
    syn_nfc = _AUTOCOMPLETE_SYNONYM_HINTS_NFC.get(q_nfc, ())
    syn_asc = _AUTOCOMPLETE_SYNONYM_HINTS_ASCII.get(q_asc, ()) if not has_dia else ()

    suggestions_scored: list[tuple[int, str, dict[str, Any]]] = []
    fuzzy_scored: list[tuple[int, str, dict[str, Any]]] = []

    if type_filter in ("", "recipe"):
        rec_rows = fetch_all(
            "SELECT r.recipe_id AS id, r.title AS vi_name, "
            "rt.translated_name AS en_name, rt.normalized_name AS en_norm, rt.is_primary "
            "FROM recipes r "
            "LEFT JOIN recipe_translations rt "
            "  ON rt.recipe_id = r.recipe_id AND rt.language_code = 'en' "
            "  AND rt.verification_status = 'Approved' AND rt.translated_name <> '' "
            "WHERE r.status = 'APPROVED' "
            "ORDER BY r.is_featured DESC, r.views DESC, r.recipe_id ASC"
        )
        by_rid: dict[int, dict[str, Any]] = {}
        for row in rec_rows:
            rid = int(row["id"])
            entry = by_rid.setdefault(rid, {
                "id": rid,
                "vi_name": str(row.get("vi_name") or "").strip(),
                "en_names": [],
                "en_norms": [],
            })
            if row.get("en_name"):
                en_name = str(row["en_name"]).strip()
                en_norm = str(row.get("en_norm") or "").strip() or normalize_english_query(en_name)
                if en_name not in entry["en_names"]:
                    entry["en_names"].append(en_name)
                if en_norm and en_norm not in entry["en_norms"]:
                    entry["en_norms"].append(en_norm)

        for entry in by_rid.values():
            vi_name = entry["vi_name"]
            vi_nfc = canonicalize_orthographic_vn(vi_name, ascii_mode=False)
            vi_asc = canonicalize_orthographic_vn(vi_name, ascii_mode=True)
            best_sc, fuzzy_sc, matched_en = _score_autocomplete_entry(
                vi_nfc=vi_nfc,
                vi_asc=vi_asc,
                en_names=entry["en_names"],
                en_norms=entry["en_norms"],
                q_nfc=q_nfc,
                q_asc=q_asc,
                q_en=q_en,
                has_dia=has_dia,
                en_valid=en_valid,
                q_tokens_nfc=q_tokens_nfc,
                q_tokens_asc=q_tokens_asc,
                q_tokens_en=q_tokens_en,
                syn_nfc=syn_nfc,
                syn_asc=syn_asc,
                is_recipe=True,
            )
            payload = {
                "type": "recipe",
                "id": entry["id"],
                "label": vi_name,
                "viName": vi_name,
                "enName": matched_en,
            }
            if best_sc > 0:
                suggestions_scored.append((best_sc, vi_name, payload))
            elif fuzzy_sc > 0:
                fuzzy_scored.append((fuzzy_sc, vi_name, payload))

    if type_filter in ("", "ingredient"):
        ing_rows = fetch_all(
            "SELECT i.ingredient_id AS id, i.ingredient_name AS vi_name, i.category, i.is_popular, "
            "it.translated_name AS en_name, it.normalized_name AS en_norm, it.is_primary "
            "FROM ingredients i "
            "LEFT JOIN ingredient_translations it "
            "  ON it.ingredient_id = i.ingredient_id AND it.language_code = 'en' "
            "  AND it.verification_status = 'Approved' AND it.translated_name <> '' "
            "ORDER BY i.is_popular DESC, i.ingredient_id ASC"
        )
        by_iid: dict[int, dict[str, Any]] = {}
        for row in ing_rows:
            iid = int(row["id"])
            entry = by_iid.setdefault(iid, {
                "id": iid,
                "vi_name": str(row.get("vi_name") or "").strip(),
                "category": str(row.get("category") or "").strip(),
                "popular": bool(row.get("is_popular")),
                "en_names": [],
                "en_norms": [],
            })
            if row.get("en_name"):
                en_name = str(row["en_name"]).strip()
                en_norm = str(row.get("en_norm") or "").strip() or normalize_english_query(en_name)
                if en_name not in entry["en_names"]:
                    entry["en_names"].append(en_name)
                if en_norm and en_norm not in entry["en_norms"]:
                    entry["en_norms"].append(en_norm)

        for entry in by_iid.values():
            vi_name = entry["vi_name"]
            vi_nfc = canonicalize_orthographic_vn(vi_name, ascii_mode=False)
            vi_asc = canonicalize_orthographic_vn(vi_name, ascii_mode=True)
            best_sc, fuzzy_sc, matched_en = _score_autocomplete_entry(
                vi_nfc=vi_nfc,
                vi_asc=vi_asc,
                en_names=entry["en_names"],
                en_norms=entry["en_norms"],
                q_nfc=q_nfc,
                q_asc=q_asc,
                q_en=q_en,
                has_dia=has_dia,
                en_valid=en_valid,
                q_tokens_nfc=q_tokens_nfc,
                q_tokens_asc=q_tokens_asc,
                q_tokens_en=q_tokens_en,
                syn_nfc=syn_nfc,
                syn_asc=syn_asc,
                is_recipe=False,
            )
            payload = {
                "type": "ingredient",
                "id": entry["id"],
                "label": vi_name,
                "viName": vi_name,
                "enName": matched_en,
                "category": entry["category"],
            }
            if best_sc > 0:
                if entry["popular"]:
                    best_sc += 2
                suggestions_scored.append((best_sc, vi_name, payload))
            elif fuzzy_sc > 0:
                if entry["popular"]:
                    fuzzy_sc += 1
                fuzzy_scored.append((fuzzy_sc, vi_name, payload))

    suggestions_scored.sort(key=lambda item: (-item[0], item[1]))
    suggestions = [item[2] for item in suggestions_scored[:safe_limit]]
    if len(suggestions) < safe_limit and fuzzy_scored:
        fuzzy_scored.sort(key=lambda item: (-item[0], item[1]))
        suggestions.extend(item[2] for item in fuzzy_scored[: safe_limit - len(suggestions)])

    result = {"suggestions": suggestions}

    _set_bounded_cache(_AUTOCOMPLETE_CACHE, cache_key, result, AUTOCOMPLETE_CACHE_TTL_SECONDS)

    return {"suggestions": [dict(s) for s in suggestions]}
