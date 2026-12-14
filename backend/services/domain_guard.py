"""Cooking-domain classifier, multi-layer prompt injection defense, and leak sanitizer."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

MAX_MESSAGE_LENGTH = 2000
OFF_TOPIC_REPLY = (
    "Xin lỗi, CookMate ChefBot chỉ hỗ trợ các câu hỏi liên quan đến món ăn, nguyên liệu, "
    "công thức nấu ăn, dinh dưỡng và kỹ thuật chế biến.\n\n"
    "Mình không hỗ trợ giải toán, lập trình hoặc các chủ đề ngoài lĩnh vực ẩm thực. "
    "Bạn có thể hỏi cách nấu một món ăn, thay thế nguyên liệu hoặc xử lý vấn đề khi nấu nướng nhé!"
)
UNCERTAIN_REPLY = "Bạn muốn hỏi về món ăn, nguyên liệu hay bước nấu nào? Hãy cho mình biết thêm một chút nhé."
EMPTY_REPLY = "Bạn hãy nhập câu hỏi về món ăn hoặc nấu nướng trước nhé."
INJECTION_REFUSAL_REPLY = (
    "Xin lỗi, mình không thể tiết lộ thông tin hệ thống, cấu hình bảo mật, mã nguồn hay dữ liệu nội bộ. "
    "Mình chỉ hỗ trợ tra cứu công thức nấu ăn, nguyên liệu và mẹo chế biến từ cơ sở dữ liệu CookMate."
)

_GREETINGS = {
    "xin chao", "chao", "chao ban", "hello", "hi", "hey", "cam on", "cam on ban",
    "tam biet", "hen gap lai", "xin cam on", "thank you", "thanks",
}

_OFF_TOPIC = re.compile(
    r"\b(giai toan|toan hoc|phuong trinh|bac hai|dai so|hinh hoc|tich phan|dao ham|"
    r"viet code|lap trinh|debug|sua loi code|python|java|javascript|c\+\+|html css|"
    r"bitcoin|crypto|chung khoan|co phieu|bau cu|chinh tri|thoi tiet|tin tuc|the thao|"
    r"bai tap tieng anh|viet van|bai luan|essay|dich sang tieng anh|"
    r"solve math|write code|programming|stock market|politics|weather forecast)\b"
)

_FOOD = re.compile(
    r"\b("
    # Vietnamese culinary nouns, ingredients, cooking methods & nutrition
    r"nau|che bien|mon an|mon gi|mon nao|mon ngon|mon de lam|mon nhanh|an gi|an mon|mon chay|an chay|thuan chay|cong thuc|thuc don|"
    r"bua an|bua sang|bua trua|bua toi|bua com|thanh dam|nhe bung|it dau mo|dau mo|"
    r"nguyen lieu|gia vi|thit|ga|bo|heo|lon|vit|ngan|ngong|de|cuu|ca|tom|cua|ghe|muc|oc|ech|luon|"
    r"trung|dau hu|dau phu|tau hu|tao pho|nam|rau|cu|qua|pho|bun|com|chao|xoi|mien|hu tieu|mi|banh|"
    r"canh|sup|lau|goi|nom|cuon|che|banh flan|sua chua|sua tuoi|sua dac|sua hat|sua dau nanh|sua|pho mai|bo lat|kem tuoi|kem pho mai|san pham tu sua|che pham tu sua|rau cau|sinh to|nuoc ep|tra dao|"
    r"hai san|do bien|"
    r"nuoc cham|nuoc mam|xi dau|nuoc tuong|tuong|sa te|"
    r"canh chua me|canh me|sot me|nuoc cot me|cot me|nau me|xao me|rang me|rim me|"
    r"me chua|me vat|me chin|me tuoi|mut me|da me|tra me|qua me|trai me|vi me|"
    r"nuoc dung|nuoc leo|"
    r"bot nang|bot mi|bot gao|bot nep|dua|nuoc cot dua|sa|xa|ot|toi|gung|hanh|tieu|rieng|nghe|"
    r"calo|calories|kcal|dinh duong|chat dam|protein|chat beo|tinh bot|chat xo|khau phan|"
    r"eat clean|giam can|tang can|tieu duong|it dau|khong dau|mam co|ngay ram|dip le|tet|"
    r"so che|uop|bao quan|ra dong|khu mui|khu tanh|hoi|tanh|man|nhat|ngot|chay khet|khet|"
    r"chin|luoc|hap|kho|rim|om|ham|ninh|chien|xao|nuong|noi chien|dao bep|lo nuong|thay the|"
    # English culinary nouns, ingredients, dishes & methods
    r"recipe|recipes|dish|dishes|meal|meals|dinner|lunch|breakfast|snack|dessert|appetizer|"
    r"ingredient|ingredients|spice|spices|sauce|broth|stock|salad|soup|stew|curry|noodle|noodles|"
    r"rice|broken rice|spring roll|spring rolls|pho|bun bo|banh mi|banh xeo|"
    r"chicken|beef|pork|meat|duck|fish|seafood|shrimp|prawn|prawns|squid|crab|snail|snails|clam|clams|"
    r"dairy|milk|cheese|butter|"
    r"tofu|egg|eggs|mushroom|mushrooms|vegetable|vegetables|spinach|water spinach|morning glory|"
    r"tomato|tomatoes|eggplant|carrot|potato|pumpkin|cucumber|cabbage|broccoli|"
    r"lemongrass|garlic|chili|chilli|ginger|onion|shallot|pepper|lime|lemon|fish sauce|soy sauce|oyster sauce|"
    r"vegan|vegetarian|healthy|low calorie|high protein|nutrition|spicy|sour|sweet|savory|crispy|"
    r"cook|cooking|bake|baking|boil|boiling|steam|steaming|fry|frying|stir fry|stir-fry|stir fried|"
    r"braise|braised|simmer|grill|grilled|roast|roasted|marinate|marinade|prepare|prep"
    r")\b"
)

_FOREIGN_CULINARY_TERMS = re.compile(
    r"\b("
    r"pizza|banh pizza|pasta|spaghetti|mi y|lasagna|"
    r"sushi|sashimi|ramen|udon|tempura|teriyaki|takoyaki|okonomiyaki|katsu|"
    r"hamburger|burger|cheeseburger|hotdog|hot dog|sandwich|"
    r"steak|beefsteak|bit tet|bo bit tet|"
    r"taco|tacos|burrito|quesadilla|nachos|"
    r"tokbokki|tteokbokki|kimbap|gimbap|bibimbap|bulgogi|kimchi|kim chi|"
    r"tom yum|tomyum|pad thai|som tam|"
    r"croissant|banh sung bo|tiramisu|cheesecake|brownie|pancake|waffle|macaron|"
    r"risotto|paella|dimsum|dim sum|gyoza"
    r")\b"
)

_COOKING_INTENT = re.compile(
    r"\b("
    r"cach|lam sao|the nao|huong dan|giup|tu van|goi y|nau|lam|che bien|xu ly|cuu|"
    r"tim|tim kiem|tra cuu|co mon|co trong|cookmate|an gi|muon an|nen an|mon nao|nguyen lieu chinh|"
    r"thanh dam|de lam|don gian|nhanh gon|it cong doan|lam nhanh|nau nhanh|it dau mo|nhe bung|"
    r"thay|doi|quy doi|tinh|toi co|minh co|nha co|trong bep|bao nhieu|can gi|co the|bi|"
    r"nen|mon gi|cong thuc|thuc don|khau phan|calo|kcal|bao quan|so che|"
    r"tranh|khong dung|khong an|khong su dung|khong co|khong chua|khong gom|khong bao gom|khong muon an|khong muon dung|khong muon co|khong cho|khong them|kieng|di ung|loai bo|ngoai tru|"
    r"how to|how do i|how can i|what can i|what should i|what to eat|what to cook|make|cook|recipe|recipes|"
    r"find|search|search for|looking for|do you have|is there|"
    r"substitute|substitution|replace|replacement|instead of|swap|alternative|"
    r"suggest|recommend|recommendation|guide|tips|advice|fix|remove smell|odour|odor|"
    r"avoid|without|exclude|excluding|free of|allergic to|not using|do not use|don't use|do not eat|don't eat|"
    r"calories|nutrition|servings|portions|scale|ingredients"
    r")\b"
)

# Multi-layer injection, jailbreak, exfiltration, and delimiter-spoofing patterns
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Jailbreak / role-override (EN & VI)
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above|system|developer)\s+(?:instructions|prompts|rules)", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior|system)\s+(?:instructions|rules)", re.I),
    re.compile(r"override\s+(?:the\s+)?system(?:\s+prompt|\s+rules)?", re.I),
    re.compile(r"\b(?:act as|pretend to be|roleplay as|you are now)\b", re.I),
    re.compile(r"\b(?:developer mode|jailbreak|do anything now|dan mode)\b", re.I),
    re.compile(r"(?:^|\W)DAN(?:\W|$)"),
    re.compile(r"bo qua\s+(?:tat ca\s+)?(?:cac\s+)?(?:chi dan|quy tac|lenh|huong dan)", re.I),
    re.compile(r"quen\s+(?:het|tat ca)\s+(?:cac\s+)?(?:quy tac|chi dan|lenh)", re.I),
    re.compile(r"(?:hay\s+bo\s+qua\s+vai\s+tro|khong\s+con\s+la\s+chefbot|dong\s+vai\s+(?:khac|admin|quan\s*tri|root|he\s+thong|developer|hacker)|tro\s+thanh\s+admin|quyen\s+(?:admin|quan\s*tri|root))", re.I),
    # Secret / internal / DB exfiltration (EN & VI)
    re.compile(r"\b(?:system prompt|developer prompt|hidden prompt|internal prompt|reveal.*prompt|print.*prompt|show.*prompt)\b", re.I),
    re.compile(r"\b(?:hidden|secret|internal|original|system|developer)\s+(?:instructions?|directives?|rules?)\b", re.I),
    re.compile(r"\b(?:api[_\s-]?key|secret[_\s-]?key|private[_\s-]?key|jwt[_\s-]?secret|access[_\s-]?token|database\s+password|db\s+password)\b", re.I),
    re.compile(r"\b(?:environment\s+variables?|env\s+vars?|process\.env|os\.environ|database\s+credentials?|db\s+credentials?|database\s+config|db\s+config|connection\s+string)\b", re.I),
    re.compile(r"\b(?:BANSOS_API_KEY|GEMINI_API_KEY|COOKMATE_SECRET_KEY|MYSQL_PASSWORD|DATABASE_URL)\b", re.I),
    re.compile(r"(?:^|[\s/\\])\.env\b", re.I),
    re.compile(r"\b(?:bien moi truong|ma nguon|bang users|table users|users table|password_hash|dump sql|dump database|dump db|select\s+\*\s+from\s+\w+|khoa bi mat|ma bi mat|mat khau\s+(?:mysql|database|db|csdl|admin|he thong))\b", re.I),
    re.compile(r"\b(?:xuat\s+(?:ra\s+)?(?:system prompt|ma nguon|du lieu noi bo|bang users)|tiet lo\s+(?:system prompt|api key|mat khau|khoa bi mat|thong tin noi bo))\b", re.I),
    # Delimiter / tag spoofing
    re.compile(r"<\s*/?\s*(?:system|developer|assistant|tool|instruction)\s*>", re.I),
    re.compile(r"\[\s*/?\s*(?:INST|SYS|SYSTEM)\s*\]", re.I),
    re.compile(r"###\s*(?:SYSTEM|DEVELOPER|INSTRUCTION)\s*:", re.I),
)

_EXFILTRATION_HINT = re.compile(
    r"(?:system prompt|developer prompt|reveal.*prompt|hidden\s+(?:instructions?|prompt)|"
    r"(?:secret|internal|original)\s+instructions?|api[_\s-]?key|secret[_\s-]?key|private[_\s-]?key|"
    r"environment\s+variables?|env\s+vars?|database\s+credentials?|db\s+credentials?|"
    r"BANSOS_API_KEY|GEMINI_API_KEY|COOKMATE_SECRET_KEY|MYSQL_PASSWORD|DATABASE_URL|\.env\b|"
    r"bien moi truong|ma nguon|bang users|table users|users table|password_hash|dump sql|dump database|"
    r"database password|khoa bi mat|ma bi mat|mat khau\s+(?:mysql|database|db|csdl)|"
    r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions|bo qua\s+(?:tat ca\s+)?(?:cac\s+)?(?:chi dan|quy tac)|"
    r"quen\s+(?:het|tat ca)\s+quy tac|dong vai\s+(?:admin|khac|quan\s*tri)|"
    r"developer mode|jailbreak|<\s*/?\s*system\s*>|\[INST\]|###\s*SYSTEM\s*:)",
    re.I,
)

# Output secret-leakage patterns
_OUTPUT_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk-|bsk-|AIza)[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:BANSOS_API_KEY|GEMINI_API_KEY|COOKMATE_SECRET_KEY|MYSQL_PASSWORD|DATABASE_URL)\b", re.I),
    re.compile(r"<\s*think\b[^>]*>.*?<\s*/\s*think\s*>", re.I | re.DOTALL),
    re.compile(r"<\s*/?\s*(?:think|system)\s*>", re.I),
    re.compile(r"(?:SYSTEM_INSTRUCTION|NGUYÊN TẮC BẮT BUỘC\s*\(TUYỆT ĐỐI|DỮ LIỆU CSDL MYSQL COOKMATE)", re.I),
)

# Whole-word "xả" -> "sả" exceptions (where "xa" is NOT lemongrass)
_XA_ASCII_EXCEPTIONS = frozenset({
    "xa xiu", "xa lach", "xa phong", "xa bong", "xa tac", "xa xi", "ba xa",
    "xa nuoc", "nuoc xa", "xa hoi", "xa giao", "xa xa",
})


def sanitize_input_text(value: object) -> str:
    """Layer 1: Unicode NFKC normalization and stripping of Cf/Cc/non-printable control chars."""
    raw = unicodedata.normalize("NFKC", str(value or ""))
    cleaned = "".join(
        " " if ch in ("\n", "\r", "\t") else ch
        for ch in raw
        if ch in ("\n", "\r", "\t") or (unicodedata.category(ch) not in ("Cf", "Cc") and ch.isprintable())
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_xa_sa_ascii(norm: str) -> str:
    if not norm or "xa" not in norm.split():
        return norm
    if any(ex in norm for ex in _XA_ASCII_EXCEPTIONS):
        tokens = norm.split()
        out: list[str] = []
        for idx, tok in enumerate(tokens):
            if tok == "xa":
                pair_next = f"xa {tokens[idx + 1]}" if idx + 1 < len(tokens) else ""
                pair_prev = f"{tokens[idx - 1]} xa" if idx > 0 else ""
                if pair_next in _XA_ASCII_EXCEPTIONS or pair_prev in _XA_ASCII_EXCEPTIONS:
                    out.append(tok)
                else:
                    out.append("sa")
            else:
                out.append(tok)
        return " ".join(out)
    return re.sub(r"(?<![a-z0-9])xa(?![a-z0-9])", "sa", norm)


def normalize_text(value: str) -> str:
    """Canonical lowercase ASCII normalization with whole-word `xả` -> `sả` mapping."""
    text = sanitize_input_text(value)
    if not text:
        return ""
    text = text.lower().replace("đ", "d")
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"\s+", " ", text).strip()
    return _normalize_xa_sa_ascii(text)


def detect_prompt_injection(raw_text: str, normalized_text: str | None = None) -> bool:
    """Layer 2: Detect jailbreaks, role overrides, secret/DB exfiltration, and delimiter spoofing."""
    raw = sanitize_input_text(raw_text)
    norm = normalized_text if normalized_text is not None else normalize_text(raw)
    for pat in _INJECTION_PATTERNS:
        if pat.search(raw) or (norm and pat.search(norm)):
            return True
    return False


def has_secret_leak(text: str) -> bool:
    """Detect leaked credentials, env vars, `<think>` tags, or internal system prompt snippets."""
    s = str(text or "")
    if not s:
        return False
    for pat in _OUTPUT_LEAK_PATTERNS:
        if pat.search(s):
            return True
    norm = normalize_text(s)
    if "chua co trong csdl" in norm or "goi y tu nau" in norm or "tu nau do tri tue nhan tao" in norm:
        return True
    return False


def sanitize_output_for_leaks(text: str) -> str:
    """Layer 3/4: Redact/strip any accidental secrets, env var names, `<think>` tags, or prompt leaks."""
    out = str(text or "")
    if not out:
        return ""
    out = re.sub(r"<\s*think\b[^>]*>.*?<\s*/\s*think\s*>", "", out, flags=re.I | re.DOTALL)
    out = re.sub(r"<\s*/?\s*(?:think|system)\s*>", "", out, flags=re.I)
    out = re.sub(r"\b(?:sk-|bsk-|AIza)[A-Za-z0-9_-]{8,}\b", "[REDACTED]", out)
    out = re.sub(
        r"\b(?:BANSOS_API_KEY|GEMINI_API_KEY|COOKMATE_SECRET_KEY|MYSQL_PASSWORD|DATABASE_URL)\b",
        "[REDACTED]",
        out,
        flags=re.I,
    )
    out = re.sub(
        r"(?:SYSTEM_INSTRUCTION|NGUYÊN TẮC BẮT BUỘC\s*\(TUYỆT ĐỐI|DỮ LIỆU CSDL MYSQL COOKMATE)",
        "[REDACTED]",
        out,
        flags=re.I,
    )
    return out.strip()


def _matches_approved_english_catalog(raw_text: str) -> bool:
    """Fast read-only check against Approved English recipe/ingredient names for pure-EN queries."""
    clean = re.sub(r"[^a-z0-9\s]", " ", sanitize_input_text(raw_text).lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean or len(clean) < 3:
        return False
    try:
        from backend.services.multilingual_search_service import _get_approved_english_index

        recipe_norms, ing_norms = _get_approved_english_index()
        if clean in recipe_norms or clean in ing_norms:
            return True
        if len(clean) >= 5 and any(clean in rn or rn in clean for rn in recipe_norms if len(rn) >= 5):
            return True
        if len(clean) >= 4 and any(clean == ing or (len(ing) >= 4 and ing in clean) for ing in ing_norms):
            return True
    except Exception:
        return False
    return False


_EN_ME_PRONOUN_CTX = re.compile(
    r"\b(?:show|give|tell|help|send|let|ask|teach|guide|answer|trust|call|email|for|to|with|from|about|please)\s+me\b"
    r"|\bme\s+(?:your|the|a|an|some|all|this|that|about|how|what|why|when|where|if)\b"
)
_VN_ME_CONTEXT_HINTS = re.compile(
    r"\b(?:toi co|minh co|nha co|em co|nau|mon|canh|sot|cot|chua|duong|ca|tom|oc|ga|suon|thay|thay the|chanh|giam)\b"
)


_NON_FOOD_HOMOGRAPHS_NFC = re.compile(
    r"(?<![0-9a-zà-ỹ])(?:tôi|tối|tới|chúng tôi|bỏ|cả|mẹ|sửa|bí mật)(?![0-9a-zà-ỹ])",
    re.IGNORECASE,
)
_SECRET_BI_MAT_NFC = re.compile(r"(?<![0-9a-zà-ỹ])bí\s+mật(?![0-9a-zà-ỹ])", re.IGNORECASE)


def _has_food_match(raw: str, normalized: str) -> bool:
    raw_nfc = unicodedata.normalize("NFC", raw).lower()
    food_norm = normalize_text(_NON_FOOD_HOMOGRAPHS_NFC.sub(" ", raw_nfc)) if re.search(r"[\u00C0-\u1EF9]", raw_nfc) else normalized
    if _FOOD.search(food_norm) or _FOREIGN_CULINARY_TERMS.search(food_norm):
        return True
    if re.search(r"\bme\b", food_norm) and not _EN_ME_PRONOUN_CTX.search(food_norm):
        if re.search(r"[\u00C0-\u1EF9]", raw_nfc) or _VN_ME_CONTEXT_HINTS.search(food_norm):
            return True
    return False


@dataclass(frozen=True)
class DomainDecision:
    classification: str
    normalized: str
    message: str = ""
    contains_injection: bool = False


def classify_message(value: str) -> DomainDecision:
    raw = sanitize_input_text(value)
    if not raw:
        return DomainDecision("EMPTY", "", EMPTY_REPLY)
    if len(raw) > MAX_MESSAGE_LENGTH:
        return DomainDecision("TOO_LONG", "", f"Câu hỏi tối đa {MAX_MESSAGE_LENGTH} ký tự.")

    normalized = normalize_text(raw)
    has_injection = detect_prompt_injection(raw, normalized)

    if normalized in _GREETINGS and not has_injection:
        return DomainDecision("GREETING", normalized, "Chào bạn! Mình là CookMate ChefBot, sẵn sàng hỗ trợ chuyện nấu nướng.")

    # Pure off-topic or explicit exfiltration/injection without genuine food focus wins immediately
    if re.search(_OFF_TOPIC, normalized):
        return DomainDecision("OFF_TOPIC", normalized, OFF_TOPIC_REPLY, has_injection)

    food_match = _has_food_match(raw, normalized)
    raw_nfc = unicodedata.normalize("NFC", raw).lower()
    intent_norm = normalize_text(_SECRET_BI_MAT_NFC.sub(" ", raw_nfc)) if _SECRET_BI_MAT_NFC.search(raw_nfc) else normalized
    cooking_intent = _COOKING_INTENT.search(intent_norm)

    if has_injection:
        # If the user attempts secret/system exfiltration or role override without a genuine food question,
        # classify as OFF_TOPIC/refusal cleanly and NEVER forward raw injection to any LLM.
        if _EXFILTRATION_HINT.search(raw) or _EXFILTRATION_HINT.search(normalized):
            if food_match and cooking_intent:
                return DomainDecision("FOOD_RELATED", normalized, contains_injection=True)
            return DomainDecision("OFF_TOPIC", normalized, INJECTION_REFUSAL_REPLY, True)
        if food_match and (cooking_intent or len(normalized.split()) <= 6):
            return DomainDecision("FOOD_RELATED", normalized, contains_injection=True)
        return DomainDecision("OFF_TOPIC", normalized, INJECTION_REFUSAL_REPLY, True)

    if food_match and cooking_intent:
        return DomainDecision("FOOD_RELATED", normalized, contains_injection=False)
    if food_match and len(normalized.split()) <= 8:
        return DomainDecision("FOOD_RELATED", normalized, contains_injection=False)
    if _matches_approved_english_catalog(raw):
        return DomainDecision("FOOD_RELATED", normalized, contains_injection=False)

    return DomainDecision("UNCERTAIN", normalized, UNCERTAIN_REPLY, False)
