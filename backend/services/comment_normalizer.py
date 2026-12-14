"""Pure Vietnamese & evasion-aware text normalizer for comment moderation.

Never mutates or overwrites the user's original stored comment text; produces
normalized representations and evasion telemetry for Layer-1 policy & AI checks.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

# Invisible formatting / control characters commonly used for filter evasion
_INVISIBLE_CATEGORIES = frozenset({"Cf"})
_PRESERVED_WHITESPACE_CC = frozenset({"\n", "\r", "\t"})

# Emoji ranges (standard Unicode emoji blocks + variation/modifier helpers)
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FA6F"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "]",
    flags=re.UNICODE,
)

_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"']+|"
    r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|net|org|vn|io|co|me|info|biz|xyz|top|vip|club|shop|online|site|click|link|tk|ml|ga|cf|gq|ru|cn|cc)(?:/[^\s<>\"']*)?",
    re.IGNORECASE,
)

# Pure numbers or culinary quantity / unit / temperature / time tokens that MUST NOT
# undergo digit-to-letter leetspeak substitution.
_NUMERIC_OR_UNIT_TOKEN_RE = re.compile(
    r"^[+-]?\d+(?:[.,:/\-]\d+)*(?:%|g|gr|gram|grams|kg|mg|mcg|ug|ul|μg|μl|µg|µl|ml|cc|dl|l|lit|p|ph|phut|min|mins|"
    r"m|h|hr|hrs|gio|s|sec|giay|c|f|do|k|cal|kcal|cm|mm|oz|lb|lbs|cup|cups|tbsp|tsp|x|d|vnd|usd|"
    r"st|nd|rd|th)?$",
    re.IGNORECASE,
)

# Scientific micro-unit tokens (e.g. 10µg, 10μg, 50µl) that legitimately use micro/mu and must not be flagged as homoglyph evasion
_MICRO_UNIT_RE = re.compile(
    r"(?<![a-z0-9])\d+(?:[.,]\d+)?\s*[\u03bc\u00b5](?:g|gr|gram|grams|l|lit|m)\b",
    re.IGNORECASE,
)

# Cyrillic and Greek visual homoglyphs commonly substituted for Latin letters to evade filters.
_CONFUSABLE_HOMOGLYPH_MAP = str.maketrans(
    {
        # Cyrillic lowercase & uppercase
        "\u0430": "a",  # а
        "\u0410": "a",  # А
        "\u0432": "b",  # в
        "\u0412": "b",  # В
        "\u0435": "e",  # е
        "\u0415": "e",  # Е
        "\u0451": "e",  # ё
        "\u0401": "e",  # Ё
        "\u0456": "i",  # і
        "\u0406": "i",  # І
        "\u0457": "i",  # ї
        "\u0407": "i",  # Ї
        "\u043a": "k",  # к
        "\u041a": "k",  # К
        "\u043c": "m",  # м
        "\u041c": "m",  # М
        "\u043d": "h",  # н
        "\u041d": "h",  # Н
        "\u043e": "o",  # о
        "\u041e": "o",  # О
        "\u0440": "p",  # р
        "\u0420": "p",  # Р
        "\u0441": "c",  # с
        "\u0421": "c",  # С
        "\u0442": "t",  # т
        "\u0422": "t",  # Т
        "\u0443": "y",  # у
        "\u0423": "y",  # У
        "\u0445": "x",  # х
        "\u0425": "x",  # Х
        "\u0455": "s",  # ѕ
        "\u0405": "s",  # Ѕ
        "\u0458": "j",  # ј
        "\u0408": "j",  # Ј
        "\u04bb": "h",  # һ
        "\u04ba": "h",  # Һ
        "\u0501": "d",  # ԁ
        "\u0500": "d",  # Ԁ
        "\u051d": "w",  # ԝ
        "\u051c": "w",  # Ԝ
        "\u0475": "v",  # ѵ
        "\u0474": "v",  # Ѵ
        "\u04cf": "l",  # ӏ
        "\u04c0": "l",  # Ӏ
        # Greek lowercase & uppercase
        "\u03b1": "a",  # α
        "\u0391": "a",  # Α
        "\u03b2": "b",  # β
        "\u0392": "b",  # Β
        "\u03b5": "e",  # ε
        "\u0395": "e",  # Ε
        "\u03b6": "z",  # ζ
        "\u0396": "z",  # Ζ
        "\u03b7": "n",  # η
        "\u0397": "h",  # Η
        "\u03b9": "i",  # ι
        "\u0399": "i",  # Ι
        "\u03ba": "k",  # κ
        "\u039a": "k",  # Κ
        "\u03bc": "u",  # μ
        "\u039c": "m",  # Μ
        "\u03bd": "v",  # ν
        "\u039d": "n",  # Ν
        "\u03bf": "o",  # ο
        "\u039f": "o",  # Ο
        "\u03c1": "p",  # ρ
        "\u03a1": "p",  # Ρ
        "\u03c2": "c",  # ς
        "\u03c3": "o",  # σ
        "\u03c4": "t",  # τ
        "\u03a4": "t",  # Τ
        "\u03c5": "u",  # υ
        "\u03a5": "y",  # Υ
        "\u03c7": "x",  # χ
        "\u03a7": "x",  # Χ
    }
)

_LEETSPEAK_CHAR_MAP = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "@": "a",
        "$": "s",
        "!": "i",
        "|": "i",
    }
)
_LEETSPEAK_TRIGGER_RE = re.compile(r"[013457@$!|]")
_HAS_ALPHA_OR_OBFUSCATION_SYM_RE = re.compile(r"[a-z@$!|]")

# Separator-split tokens like c.h.e.t, g-i-e-t, d_m, c*h*e*t (excluding decimals/URLs)
_SEPARATED_TOKEN_RE = re.compile(
    r"(?<![a-z0-9.])([a-z0-9@$!|]{1,2}(?:[.\-_*~|/\\]+[a-z0-9@$!|]{1,2}){2,})(?![a-z0-9.])",
    re.IGNORECASE,
)
# Two-letter separated evasion like d.m, v.l, c.c, d-m, v_l
_SEPARATED_BIGRAM_RE = re.compile(
    r"(?<![a-z0-9.])([a-z][.\-_*~|/\\][a-z])(?![a-z0-9.])",
    re.IGNORECASE,
)
# Space-separated 3+ single letters: "c h e t", "g i e t", "d c m"
_SPACED_LETTERS_RE = re.compile(r"(?<![a-z0-9])([a-z](?:\s+[a-z]){2,})(?![a-z0-9])")
_REPEAT_3PLUS_RE = re.compile(r"([a-z])\1{2,}")

# Whole-token teencode expansions (applied on ascii-folded deobfuscated tokens).
# Vulgar/flagged tokens (dm, dcm, vcl, vl, cl, ml, cc) are preserved intact.
_TEENCODE_MAP: dict[str, str] = {
    "ko": "khong",
    "k0": "khong",
    "khg": "khong",
    "khongg": "khong",
    "dc": "duoc",
    "duocj": "duoc",
    "ib": "inbox",
    "lh": "lien he",
    "sdt": "so dien thoai",
    "tele": "telegram",
    "zl": "zalo",
    "ntn": "nhu the nao",
}

_PRESERVED_FLAGGED_TOKENS = frozenset({"dm", "dcm", "vcl", "vl", "cl", "ml", "cc"})

_K_NON_NEGATION_PREV_TOKENS = frozenset(
    {
        "vitamin",
        "nhom",
        "do",
        "nhiet",
        "chu",
        "hang",
        "loai",
        "muc",
        "bac",
        "lop",
        "khu",
        "diem",
        "kali",
        "potassium",
    }
)


def _strip_invisible_and_control(raw_text: str) -> tuple[str, int]:
    """NFKC-normalize and strip Cf/Cc characters while counting invisible evasion chars."""
    nfkc = unicodedata.normalize("NFKC", raw_text)
    invisible_count = 0
    chars: list[str] = []
    for ch in nfkc:
        cat = unicodedata.category(ch)
        if cat in _INVISIBLE_CATEGORIES:
            invisible_count += 1
            continue
        if cat == "Cc":
            if ch in _PRESERVED_WHITESPACE_CC:
                chars.append(" ")
            else:
                invisible_count += 1
            continue
        if not ch.isprintable() and ch != " ":
            invisible_count += 1
            continue
        chars.append(ch)
    sanitized = re.sub(r"\s+", " ", "".join(chars)).strip()
    return sanitized, invisible_count


def _fold_to_ascii(text: str) -> str:
    """Convert Vietnamese NFC text to lowercase ASCII (folding đ->d and removing tone marks)."""
    if not text:
        return ""
    lowered = text.lower().replace("đ", "d")
    nfd = unicodedata.normalize("NFD", lowered)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip()


def _deobfuscate_token(token: str) -> tuple[str, bool]:
    """Context-guarded leetspeak & repeat normalization for a single ASCII token."""
    if not token:
        return "", False
    # Never corrupt URLs or emails
    if "://" in token or "@" in token and "." in token.split("@", 1)[-1]:
        return token, False

    # Preserve pure numbers and culinary quantities/units/temperatures/times
    if _NUMERIC_OR_UNIT_TOKEN_RE.match(token):
        return token, False

    changed = False
    out = token

    # Apply leetspeak ONLY when token mixes alpha/obfuscation symbol with leetspeak chars
    if _LEETSPEAK_TRIGGER_RE.search(out) and _HAS_ALPHA_OR_OBFUSCATION_SYM_RE.search(out):
        # Protect trailing punctuation while mapping inner obfuscated symbols
        candidate = out.translate(_LEETSPEAK_CHAR_MAP)
        if candidate != out and re.search(r"[a-z]{2,}", candidate):
            out = candidate
            changed = True

    compressed = _REPEAT_3PLUS_RE.sub(r"\1", out)
    if compressed != out:
        out = compressed
        changed = True

    return out, changed


def _deobfuscate_ascii(ascii_folded: str) -> tuple[str, list[str]]:
    """Apply homoglyph mapping, separator collapse, context-guarded leetspeak, and repeat compression."""
    if not ascii_folded:
        return "", []

    evasion_signals: list[str] = []
    working = ascii_folded

    # Protect URLs and scientific micro-units (e.g. 10µg) before homoglyph & separator collapsing
    url_placeholders: dict[str, str] = {}

    def _stash_url(match: re.Match[str]) -> str:
        key = f"__url_{len(url_placeholders)}__"
        url_placeholders[key] = match.group(0)
        return key

    working = _URL_RE.sub(_stash_url, working)
    working = _MICRO_UNIT_RE.sub(_stash_url, working)

    mapped_homoglyphs = working.translate(_CONFUSABLE_HOMOGLYPH_MAP)
    if mapped_homoglyphs != working:
        working = mapped_homoglyphs
        evasion_signals.append("homoglyph")

    def _join_separated(match: re.Match[str]) -> str:
        raw_seg = match.group(1)
        # Do not collapse numeric dates, versions, or dotted phone numbers (e.g. 12.05.26)
        if re.fullmatch(r"[\d.\-_*~|/\\]+", raw_seg):
            return raw_seg
        joined = re.sub(r"[.\-_*~|/\\]+", "", raw_seg)
        if joined and joined != raw_seg:
            if "separator_split" not in evasion_signals:
                evasion_signals.append("separator_split")
        return joined

    working = _SEPARATED_TOKEN_RE.sub(_join_separated, working)
    working = _SEPARATED_BIGRAM_RE.sub(_join_separated, working)

    def _join_spaced_letters(match: re.Match[str]) -> str:
        raw_seg = match.group(1)
        joined = re.sub(r"\s+", "", raw_seg)
        if len(joined) >= 3 and "spaced_letters" not in evasion_signals:
            evasion_signals.append("spaced_letters")
        return joined

    working = _SPACED_LETTERS_RE.sub(_join_spaced_letters, working)

    tokens = working.split()
    normalized_tokens: list[str] = []
    for tok in tokens:
        # Strip outer non-obfuscation punctuation before checking placeholders or deobfuscating
        m_wrap = re.match(r"^([(\[{'\"`.,;:?!]*)(.*?)([)\]}'\"`.,;:?!]*)$", tok)
        prefix, core, suffix = m_wrap.groups() if m_wrap else ("", tok, "")
        if not core:
            normalized_tokens.append(tok)
            continue
        if core in url_placeholders:
            normalized_tokens.append(f"{prefix}{url_placeholders[core]}{suffix}")
            continue
        if url_placeholders and "__url_" in core:
            parts = re.split(r"(__url_\d+__)", core)
            rebuilt: list[str] = []
            for part in parts:
                if part in url_placeholders:
                    rebuilt.append(url_placeholders[part])
                elif part:
                    norm_part, part_changed = _deobfuscate_token(part)
                    if part_changed:
                        if _LEETSPEAK_TRIGGER_RE.search(part) and not _LEETSPEAK_TRIGGER_RE.search(norm_part):
                            if "leetspeak" not in evasion_signals:
                                evasion_signals.append("leetspeak")
                        if _REPEAT_3PLUS_RE.search(part) and "repeated_chars" not in evasion_signals:
                            evasion_signals.append("repeated_chars")
                    rebuilt.append(norm_part)
            normalized_tokens.append(f"{prefix}{''.join(rebuilt)}{suffix}")
            continue
        norm_core, was_changed = _deobfuscate_token(core)
        if was_changed:
            if _LEETSPEAK_TRIGGER_RE.search(core) and not _LEETSPEAK_TRIGGER_RE.search(norm_core):
                if "leetspeak" not in evasion_signals:
                    evasion_signals.append("leetspeak")
            if _REPEAT_3PLUS_RE.search(core) and "repeated_chars" not in evasion_signals:
                evasion_signals.append("repeated_chars")
        normalized_tokens.append(f"{prefix}{norm_core}{suffix}")

    result = re.sub(r"\s+", " ", " ".join(normalized_tokens)).strip()
    return result, evasion_signals


def _expand_teencode(deobfuscated_ascii: str) -> str:
    """Expand common Vietnamese teencode tokens without corrupting numbers, units, or flagged tokens."""
    if not deobfuscated_ascii:
        return ""
    raw_tokens = deobfuscated_ascii.split()
    out: list[str] = []
    for idx, tok in enumerate(raw_tokens):
        m_wrap = re.match(r"^([^a-z0-9]*)(.*?)([^a-z0-9]*)$", tok)
        prefix, core, suffix = m_wrap.groups() if m_wrap else ("", tok, "")
        if not core:
            out.append(tok)
            continue
        if core in _PRESERVED_FLAGGED_TOKENS:
            out.append(tok)
            continue
        if core == "k":
            prev_core = re.sub(r"[^a-z0-9]", "", raw_tokens[idx - 1]) if idx > 0 else ""
            next_core = re.sub(r"[^a-z0-9]", "", raw_tokens[idx + 1]) if idx + 1 < len(raw_tokens) else ""
            # Standalone "k" -> "khong" ONLY in non-numeric / non-unit / non-vitamin contexts
            if (
                prev_core
                and (
                    re.fullmatch(r"\d+(?:[.,]\d+)?", prev_core)
                    or prev_core in _K_NON_NEGATION_PREV_TOKENS
                )
            ) or (
                next_core and re.fullmatch(r"\d+(?:[.,]\d+)?", next_core)
            ):
                out.append(tok)
            else:
                out.append(f"{prefix}khong{suffix}")
            continue
        expanded = _TEENCODE_MAP.get(core)
        if expanded:
            out.append(f"{prefix}{expanded}{suffix}")
        else:
            out.append(tok)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _collapse_no_space(deobfuscated_ascii: str) -> str:
    """Join alphanumeric tokens without spaces/separators while keeping URLs stripped from spam collapse."""
    if not deobfuscated_ascii:
        return ""
    without_urls = _URL_RE.sub(" ", deobfuscated_ascii)
    return re.sub(r"[^a-z0-9]+", "", without_urls)


def normalize_comment_text(raw_text: str) -> dict[str, Any]:
    """Pure normalization function returning original, folded, deobfuscated, teencode, hash, and stats."""
    original = "" if raw_text is None else str(raw_text)
    sanitized, invisible_char_count = _strip_invisible_and_control(original)
    unicode_nfc = unicodedata.normalize("NFC", sanitized).lower() if sanitized else ""
    ascii_folded = _fold_to_ascii(unicode_nfc)
    deobfuscated, evasion_signals = _deobfuscate_ascii(ascii_folded)
    if invisible_char_count > 0 and "invisible_chars" not in evasion_signals:
        evasion_signals.append("invisible_chars")

    teencode_expanded = _expand_teencode(deobfuscated)
    collapsed_no_space = _collapse_no_space(deobfuscated)

    urls = [m.group(0) for m in _URL_RE.finditer(sanitized)] if sanitized else []
    emoji_count = len(_EMOJI_RE.findall(sanitized)) if sanitized else 0
    alpha_chars = [ch for ch in sanitized if ch.isalpha()]
    upper_chars = [ch for ch in alpha_chars if ch.isupper()]
    uppercase_ratio = round(len(upper_chars) / len(alpha_chars), 3) if alpha_chars else 0.0

    hash_basis = re.sub(r"\s+", " ", ascii_folded).strip()
    content_hash = hashlib.sha256(hash_basis.encode("utf-8")).hexdigest() if hash_basis else ""

    return {
        "original": original,
        "sanitized": sanitized,
        "unicode_nfc": unicode_nfc,
        "ascii_folded": ascii_folded,
        "deobfuscated": deobfuscated,
        "collapsed_no_space": collapsed_no_space,
        "teencode_expanded": teencode_expanded,
        "urls": urls,
        "stats": {
            "char_count": len(sanitized),
            "invisible_char_count": invisible_char_count,
            "evasion_signals": evasion_signals,
            "emoji_count": emoji_count,
            "url_count": len(urls),
            "uppercase_ratio": uppercase_ratio,
        },
        "content_hash": content_hash,
    }
