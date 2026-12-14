# -*- coding: utf-8 -*-
"""Independent multi-criteria bilingual Related Recipes recommendation service.

Strictly MySQL-grounded, zero AI API calls, zero circular imports with Chatbot
or Search services, and missing-data-safe via dynamic weight re-normalization.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from backend.database.connection import fetch_all, fetch_one
from backend.services.cache_invalidation import register_cache_invalidation_hook

logger = logging.getLogger(__name__)

_VN_WORD_CHAR = r"0-9a-zA-ZÀ-ỹ"
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
_INT32_MAX = 2_147_483_647

_XA_NFC_EXCEPTIONS = frozenset({
    "xà lách", "xá xíu", "xá lợi", "xà phòng", "xà bông", "xá xị",
    "bà xã", "xả nước", "nước xả", "xã hội", "xã giao", "xả thân", "buông xả",
})
_XA_ASCII_EXCEPTIONS = frozenset({
    "xa xiu", "xa lach", "xa loi", "xa phong", "xa bong", "xa tac", "xa xi",
    "ba xa", "xa nuoc", "nuoc xa", "xa hoi", "xa giao", "xa xa", "xa than", "buong xa",
})

_VN_FILLER_PHRASES_NFC: tuple[str, ...] = (
    "cách làm", "cách nấu", "hướng dẫn", "công thức", "tại nhà",
    "chuẩn vị", "truyền thống", "đặc sản", "thơm ngon", "thanh mát",
    "thanh ngọt", "thanh đạm", "thanh nhiệt", "đậm đà", "giòn rụm",
    "giòn tan", "siêu ngon", "tuyệt vời", "hấp dẫn", "ngon tuyệt",
    "hà nội", "sài gòn", "miền bắc", "miền trung", "miền nam", "miền tây",
    "xứ huế", "cố đô", "phố cổ", "việt nam", "ngũ xã", "gia lai",
    "hội an", "đà nẵng", "hải phòng", "phú yên", "nha trang", "đà lạt",
    "tây nguyên", "tây bắc", "đông bắc", "bắc giang", "quảng nam",
    "quảng ngãi", "bình định", "phan thiết", "phan rang", "vũng tàu",
    "nghệ an", "huế",
)

_VN_FILLER_SINGLE_NFC = frozenset({
    "món", "nấu", "làm", "đơn", "giản", "ngon", "thơm", "béo", "mịn",
    "sánh", "tơi", "ấm", "nồng", "xanh", "mướt", "vàng", "óng", "đầy",
    "đủ", "kiểu", "vị", "hương", "tinh", "hoa", "cung", "đình", "dậy",
    "mùi", "mát", "lạnh", "nóng",
})

_EN_FILLER_TOKENS = frozenset({
    "traditional", "authentic", "homemade", "delicious", "easy", "simple",
    "classic", "quick", "style", "recipe", "dish", "vietnamese", "vietnam",
    "hanoi", "saigon", "hue", "haiphong", "danang", "hoian", "dalat",
    "nhatrang", "phanthiet", "phanrang", "binhdinh", "phuyen", "quangnam",
    "quangngai", "mekong", "delta", "highland", "central", "northern",
    "southern", "western", "northwest", "northeast", "old", "quarter",
    "ancient", "town", "imperial", "tasty", "yummy", "savory", "refreshing",
    "creamy", "aromatic", "flavorful", "nourishing", "golden", "cooling",
    "served", "with", "and", "in", "the", "a", "an", "of", "for", "on",
})

_EN_SINGULAR_PROTECTED = frozenset({
    "lemongrass", "grass", "watercress", "cress", "bass", "fish", "rice",
    "pho", "sauce", "cheese", "paste", "broth", "soup", "dish", "beef",
    "pork", "tofu", "milk", "juice", "spice", "lettuce", "sesame",
    "mousse", "asparagus", "hibiscus", "couscous", "lotus", "citrus",
    "octopus", "hummus", "swiss", "moss", "less", "pass", "class", "mass",
    "glass", "vermicelli", "spaghetti", "macaroni", "chili", "chilli",
    "broccoli", "celery", "parsley", "basil", "mint", "dill", "garlic",
})

_GENERIC_VN_ASCII = frozenset({
    "mon", "thit", "nuoc", "banh", "canh", "sup", "bo", "ga", "heo", "lon",
    "ca", "tom", "cua", "muc", "rau", "nam", "trung", "dau", "hat", "bot",
    "com", "chao", "mi", "bun", "pho", "mien", "goi", "nom", "cuon", "cha",
    "gio", "nem", "lau", "che", "tra", "sua", "chay", "man", "ngot", "chua",
    "cay", "xao", "chien", "nuong", "hap", "luoc", "kho", "rim", "om", "ham",
    "tron", "kho", "tuoi", "gion", "mem",
})

_GENERIC_EN_TOKENS = frozenset({
    "dish", "food", "meal", "meat", "beef", "pork", "chicken", "fish",
    "shrimp", "prawn", "crab", "squid", "tofu", "egg", "mushroom",
    "vegetable", "soup", "noodle", "rice", "roll", "salad", "broth",
    "sauce", "cake", "pancake", "crepe", "stew", "tea", "coffee", "juice",
    "smoothie", "milk", "vegetarian", "vegan", "crispy", "fresh", "spicy",
    "sour", "sweet", "fried", "grilled", "roasted", "steamed", "boiled",
    "braised", "stir", "style",
})

_GENERIC_CONCEPTS = frozenset({
    "beef", "pork", "chicken", "fish", "shrimp", "crab", "squid", "tofu",
    "egg", "mushroom", "vegetable", "soup", "noodle", "rice", "roll",
    "salad", "broth", "vegan", "fried", "grilled", "steamed", "boiled",
    "braised", "stir_fried", "crispy", "fresh", "spicy", "sour", "sweet",
})

_NOODLE_SOUP_FAMILIES = frozenset({
    "pho", "bun_nuoc", "hu_tieu", "banh_da_nuoc", "banh_canh", "mien_nuoc",
})

_DRY_NOODLE_FAMILIES = frozenset({"bun_kho", "mi_quang_cao_lau"})

_FAMILY_REASON_LABELS: dict[str, str] = {
    "pho": "Cùng dòng món phở",
    "bun_nuoc": "Cùng dòng món bún nước",
    "bun_kho": "Cùng dòng món bún",
    "hu_tieu": "Cùng dòng món hủ tiếu",
    "banh_da_nuoc": "Cùng dòng món bánh đa",
    "banh_canh": "Cùng dòng món bánh canh",
    "mi_quang_cao_lau": "Cùng dòng mì Quảng - cao lầu",
    "mien_nuoc": "Cùng dòng món miến",
    "mi_xao_mien_xao": "Cùng dòng món sợi xào",
    "goi_cuon": "Cùng dòng món cuốn tươi",
    "cha_gio": "Cùng dòng món cuốn chiên giòn",
    "kho_ham": "Cùng dòng món kho - hầm",
    "canh_sup": "Cùng dòng món canh - súp",
    "lau": "Cùng dòng món lẩu",
    "com_chien": "Cùng dòng cơm chiên",
    "com": "Cùng dòng món cơm",
    "chao": "Cùng dòng món cháo",
    "goi_nom": "Cùng dòng gỏi - nộm",
    "xao": "Cùng dòng món xào",
    "nuong_chien": "Cùng dòng món nướng - chiên",
    "hap_luoc": "Cùng dòng món hấp - luộc",
    "che_trang_mieng": "Cùng dòng món tráng miệng",
    "do_uong": "Cùng dòng đồ uống",
    "banh_man": "Cùng dòng bánh mặn",
}

_COMMON_SEASONINGS_NFC = frozenset({
    "muối", "đường", "đường phèn", "đường cát", "đường kính", "nước lọc",
    "nước sạch", "dầu ăn", "dầu thực vật", "tiêu", "tiêu xay", "tiêu đen",
    "hạt nêm", "bột ngọt", "mì chính", "nước mắm", "mắm ngon", "nước tương",
    "xì dầu", "tỏi", "hành lá", "hành hoa", "hành tím", "ớt", "chanh", "gừng",
})

_COMMON_SEASONINGS_ASCII = frozenset({
    "muoi", "duong", "duong phen", "duong cat", "duong kinh", "nuoc loc",
    "nuoc sach", "dau an", "dau thuc vat", "tieu", "tieu xay", "tieu den",
    "hat nem", "bot ngot", "mi chinh", "nuoc mam", "mam ngon", "nuoc tuong",
    "xi dau", "toi", "hanh la", "hanh hoa", "hanh tim", "ot", "chanh", "gung",
})

_COMMON_SEASONINGS_EN = frozenset({
    "salt", "sugar", "rock sugar", "white sugar", "water", "cooking oil",
    "vegetable oil", "oil", "black pepper", "pepper", "ground pepper",
    "seasoning powder", "msg", "monosodium glutamate", "fish sauce",
    "soy sauce", "garlic", "scallion", "green onion", "spring onion",
    "shallot", "chili", "chilli", "lime", "ginger",
})

# Grounded bilingual culinary lexicon for cross-lingual name/ingredient matching
# (used purely as a curated static bridge without auto-translating missing records)
_VN_TO_CONCEPT_PHRASES: tuple[tuple[str, str], ...] = (
    ("pho bo", "pho"), ("pho ga", "pho"), ("pho chay", "pho"), ("pho cuon", "pho"),
    ("pho xao", "pho"), ("pho kho", "pho"), ("pho hai to", "pho"), ("pho tai", "pho"),
    ("bun bo hue", "bun_bo_hue"), ("bun bo", "bun_bo"), ("bun rieu", "bun_rieu"),
    ("bun thang", "bun_thang"), ("bun cha", "bun_cha"), ("bun thit nuong", "bun_thit_nuong"),
    ("bun dau", "bun_dau"), ("bun ca", "bun_ca"), ("bun mam", "bun_mam"),
    ("bun nuoc leo", "bun_nuoc_leo"), ("hu tieu", "hu_tieu"), ("hu tiu", "hu_tieu"),
    ("banh da cua", "banh_da_cua"), ("banh canh", "banh_canh"), ("mi quang", "mi_quang"),
    ("cao lau", "cao_lau"), ("mien ga", "mien_noodle"), ("mien xao", "mien_noodle"),
    ("mien mang", "mien_noodle"), ("mien luon", "mien_noodle"), ("mien dong", "glass_noodle"),
    ("mi xao", "fried_noodle"), ("com chien", "fried_rice"), ("com rang", "fried_rice"),
    ("com tam", "broken_rice"), ("com ga", "chicken_rice"),
    ("goi cuon", "spring_roll"), ("nem cuon", "spring_roll"),
    ("cha gio", "fried_spring_roll"), ("nem ran", "fried_spring_roll"),
    ("cha ram", "fried_spring_roll"), ("nem cua be", "fried_spring_roll"),
    ("bo kho", "beef_stew"), ("bo sot vang", "beef_stew"),
    ("thit kho tau", "braised_pork"), ("thit kho", "braised_pork"),
    ("ca kho", "braised_fish"), ("canh chua", "sour_soup"),
    ("banh xeo", "crispy_pancake"), ("banh khoai", "crispy_pancake"),
    ("banh cuon", "steamed_rice_roll"), ("banh uot", "wet_rice_paper"),
    ("tau hu", "tofu_pudding"), ("tao pho", "tofu_pudding"),
    ("thit bo", "beef"), ("bap bo", "beef"), ("tai lan", "rare_seared"), ("bo", "beef"),
    ("thit ga", "chicken"), ("uc ga", "chicken"), ("dui ga", "chicken"),
    ("canh ga", "chicken"), ("chan ga", "chicken"), ("ga", "chicken"),
    ("thit heo", "pork"), ("thit lon", "pork"), ("ba chi", "pork"),
    ("ba roi", "pork"), ("suon non", "pork_rib"), ("suon", "pork_rib"),
    ("tom su", "shrimp"), ("tom tuoi", "shrimp"), ("tom", "shrimp"),
    ("ca loc", "snakehead_fish"), ("ca basa", "basa_fish"), ("ca hoi", "salmon"),
    ("ca thu", "mackerel"), ("ca dieu hong", "tilapia"), ("ca", "fish"),
    ("cua dong", "crab"), ("cua", "crab"), ("muc", "squid"), ("luon", "eel"),
    ("ech", "frog"), ("vit", "duck"), ("dau hu", "tofu"), ("dau phu", "tofu"),
    ("nam huong", "shiitake"), ("nam dong co", "shiitake"), ("nam meo", "wood_ear"),
    ("moc nhi", "wood_ear"), ("nam", "mushroom"), ("trung cut", "quail_egg"),
    ("trung ga", "egg"), ("trung vit", "egg"), ("trung", "egg"),
    ("banh pho", "pho_noodle"), ("bun tuoi", "rice_vermicelli"), ("mien dong", "glass_noodle"),
    ("banh trang", "rice_paper"), ("ca chua", "tomato"), ("ca rot", "carrot"),
    ("hanh tay", "onion"), ("dau phong", "peanut"), ("lac", "peanut"),
    ("nuoc cot dua", "coconut_milk"), ("cot dua", "coconut_milk"), ("nuoc dua", "coconut_water"),
    ("la chanh", "lime_leaf"), ("sa te", "satay"), ("mam tom", "shrimp_paste"),
    ("mam ruoc", "fermented_shrimp_paste"), ("mam nem", "anchovy_sauce"),
    ("hoa hoi", "star_anise"), ("bot ca ri", "curry"), ("ca ri", "curry"),
    ("la giang", "giang_leaf"), ("doc mung", "taro_stem"), ("me", "tamarind"),
    ("nghe", "turmeric"), ("rieng", "galangal"), ("thi la", "dill"),
    ("rau ram", "vietnamese_coriander"), ("mang", "bamboo_shoot"),
    ("chay", "vegan"), ("sa", "lemongrass"), ("toi", "garlic"), ("gung", "ginger"),
    ("ot", "chili"), ("tieu", "pepper"), ("chanh", "lime"), ("mat ong", "honey"),
    ("nuong", "grilled"), ("chien", "fried"), ("ran", "fried"),
    ("xao", "stir_fried"), ("hap", "steamed"), ("luoc", "boiled"),
    ("kho", "braised"), ("ham", "stew"), ("lau", "hot_pot"),
    ("goi", "salad"), ("nom", "salad"), ("che", "sweet_soup"),
    ("tra", "tea"), ("ca phe", "coffee"), ("sinh to", "smoothie"), ("nuoc ep", "juice"),
)

_EN_TO_CONCEPT_PHRASES: tuple[tuple[str, str], ...] = (
    ("beef pho", "pho"), ("chicken pho", "pho"), ("mushroom pho", "pho"),
    ("dry pho", "pho"), ("pho roll", "pho"), ("pho", "pho"),
    ("bun bo hue", "bun_bo_hue"), ("bun cha", "bun_cha"),
    ("bun thit nuong", "bun_thit_nuong"), ("hu tieu", "hu_tieu"),
    ("banh da cua", "banh_da_cua"), ("banh canh", "banh_canh"),
    ("mi quang", "mi_quang"), ("cao lau", "cao_lau"),
    ("fried spring roll", "fried_spring_roll"), ("crispy spring roll", "fried_spring_roll"),
    ("crispy net spring roll", "fried_spring_roll"), ("egg roll", "fried_spring_roll"),
    ("fresh spring roll", "spring_roll"), ("summer roll", "spring_roll"),
    ("vietnamese spring roll", "spring_roll"), ("spring roll", "spring_roll"),
    ("beef stew", "beef_stew"), ("fried rice", "fried_rice"), ("broken rice", "broken_rice"),
    ("sour soup", "sour_soup"), ("hot pot", "hot_pot"), ("hotpot", "hot_pot"),
    ("crispy pancake", "crispy_pancake"), ("crispy crepe", "crispy_pancake"),
    ("tofu pudding", "tofu_pudding"), ("sweet soup", "sweet_soup"),
    ("glass noodle", "glass_noodle"), ("rice vermicelli", "rice_vermicelli"),
    ("rice noodle", "rice_vermicelli"), ("rice paper", "rice_paper"),
    ("coconut milk", "coconut_milk"), ("coconut water", "coconut_water"),
    ("lime leaf", "lime_leaf"), ("kaffir lime", "lime_leaf"),
    ("shrimp paste", "shrimp_paste"), ("anchovy sauce", "anchovy_sauce"),
    ("star anise", "star_anise"), ("bamboo shoot", "bamboo_shoot"),
    ("quail egg", "quail_egg"), ("wood ear", "wood_ear"), ("shiitake", "shiitake"),
    ("snakehead fish", "snakehead_fish"), ("basa", "basa_fish"),
    ("salmon", "salmon"), ("mackerel", "mackerel"), ("tilapia", "tilapia"),
    ("beef", "beef"), ("chicken", "chicken"), ("pork", "pork"), ("rib", "pork_rib"),
    ("shrimp", "shrimp"), ("prawn", "shrimp"), ("crab", "crab"), ("squid", "squid"),
    ("fish", "fish"), ("eel", "eel"), ("frog", "frog"), ("duck", "duck"),
    ("tofu", "tofu"), ("mushroom", "mushroom"), ("egg", "egg"),
    ("tomato", "tomato"), ("carrot", "carrot"), ("onion", "onion"),
    ("peanut", "peanut"), ("curry", "curry"), ("tamarind", "tamarind"),
    ("turmeric", "turmeric"), ("galangal", "galangal"), ("dill", "dill"),
    ("lemongrass", "lemongrass"), ("garlic", "garlic"), ("ginger", "ginger"),
    ("chili", "chili"), ("chilli", "chili"), ("pepper", "pepper"),
    ("lime", "lime"), ("honey", "honey"),
    ("vegetarian", "vegan"), ("vegan", "vegan"),
    ("rare", "rare_seared"), ("grilled", "grilled"), ("roasted", "grilled"),
    ("fried", "fried"), ("crispy", "fried"), ("stir fried", "stir_fried"),
    ("steamed", "steamed"), ("boiled", "boiled"), ("braised", "braised"),
    ("stew", "stew"), ("salad", "salad"), ("tea", "tea"), ("coffee", "coffee"),
    ("smoothie", "smoothie"), ("juice", "juice"),
)

# Canonical ingredient translation bridge (EN <-> VN canonical names for cross-lingual unlinked ingredients)
_EN_TO_VN_ING_NAME: dict[str, str] = {
    "beef": "thịt bò",
    "beef shank": "thịt bò bắp",
    "chicken": "thịt gà",
    "chicken breast": "thịt gà",
    "chicken thigh": "thịt gà",
    "chicken wing": "cánh gà",
    "pork": "thịt heo",
    "pork belly": "thịt ba chỉ",
    "minced pork": "thịt heo xay",
    "ground pork": "thịt heo xay",
    "pork rib": "sườn non",
    "shrimp": "tôm sú",
    "prawn": "tôm sú",
    "squid": "mực",
    "crab": "cua đồng",
    "fish": "cá",
    "salmon": "cá hồi",
    "tofu": "đậu hũ",
    "soft tofu": "đậu hũ non",
    "silken tofu": "đậu hũ non",
    "egg": "trứng gà",
    "chicken egg": "trứng gà",
    "quail egg": "trứng cút",
    "duck egg": "trứng vịt",
    "pho noodle": "bánh phở tươi",
    "fresh pho noodle": "bánh phở tươi",
    "rice vermicelli": "bún tươi",
    "glass noodle": "miến dong",
    "rice paper": "bánh tráng",
    "tomato": "cà chua",
    "carrot": "cà rốt",
    "onion": "hành tây",
    "bean sprout": "giá đỗ",
    "peanut": "đậu phộng",
    "shiitake mushroom": "nấm hương",
    "wood ear mushroom": "nấm mèo",
    "king oyster mushroom": "nấm đùi gà",
    "straw mushroom": "nấm rơm",
    "coconut milk": "nước cốt dừa",
    "coconut water": "nước dừa tươi",
    "lemongrass": "sả",
    "garlic": "tỏi",
    "ginger": "gừng",
    "scallion": "hành lá",
    "green onion": "hành lá",
    "shallot": "hành tím",
    "chili": "ớt",
    "chilli": "ớt",
    "lime": "chanh",
    "lime leaf": "lá chanh",
    "kaffir lime leaf": "lá chanh",
    "fish sauce": "nước mắm",
    "soy sauce": "nước tương",
    "oyster sauce": "dầu hào",
    "cooking oil": "dầu ăn",
    "vegetable oil": "dầu ăn",
    "salt": "muối",
    "sugar": "đường",
    "rock sugar": "đường phèn",
    "water": "nước lọc",
    "black pepper": "tiêu",
    "pepper": "tiêu",
    "star anise": "hoa hồi",
    "curry powder": "bột cà ri",
    "tapioca starch": "bột năng",
    "cornstarch": "bột bắp",
    "honey": "mật ong",
    "tamarind": "me",
    "turmeric": "nghệ",
    "galangal": "riềng",
    "dill": "thì là",
    "morning glory": "rau muống",
    "water spinach": "rau muống",
    "broccoli": "bông cải xanh",
    "cabbage": "bắp cải",
    "cucumber": "dưa leo",
    "lettuce": "xà lách",
    "pineapple": "dứa",
}

_METHOD_COMPATIBILITY: dict[tuple[str, str], float] = {
    ("soup_boil", "simmer_stew"): 0.65,
    ("simmer_stew", "soup_boil"): 0.65,
    ("simmer_stew", "braise"): 0.65,
    ("braise", "simmer_stew"): 0.65,
    ("fry", "grill_roast"): 0.50,
    ("grill_roast", "fry"): 0.50,
    ("steam", "boil"): 0.55,
    ("boil", "steam"): 0.55,
    ("roll", "toss_salad"): 0.50,
    ("toss_salad", "roll"): 0.50,
}

_INCOMPATIBLE_FORM_PAIRS = frozenset({
    frozenset({"soup_noodle", "rolled_fresh"}),
    frozenset({"soup_noodle", "stir_fried_noodle"}),
    frozenset({"soup_noodle", "fried_roll"}),
    frozenset({"soup_noodle", "stew_braise"}),
    frozenset({"soup_noodle", "fried_rice"}),
    frozenset({"soup_noodle", "dessert"}),
    frozenset({"soup_noodle", "beverage"}),
    frozenset({"soup_noodle", "salad_toss"}),
    frozenset({"soup_noodle", "fried_roasted"}),
    frozenset({"soup_noodle", "stir_fry"}),
    frozenset({"rolled_fresh", "fried_roll"}),
    frozenset({"rolled_fresh", "stew_braise"}),
    frozenset({"rolled_fresh", "soup_broth"}),
    frozenset({"rolled_fresh", "dessert"}),
    frozenset({"rolled_fresh", "beverage"}),
    frozenset({"fried_roll", "soup_broth"}),
    frozenset({"fried_roll", "stew_braise"}),
    frozenset({"fried_roll", "dessert"}),
    frozenset({"fried_roll", "beverage"}),
    frozenset({"dessert", "stew_braise"}),
    frozenset({"dessert", "stir_fry"}),
    frozenset({"dessert", "soup_broth"}),
    frozenset({"dessert", "fried_roasted"}),
    frozenset({"dessert", "salad_toss"}),
    frozenset({"beverage", "stew_braise"}),
    frozenset({"beverage", "stir_fry"}),
    frozenset({"beverage", "soup_broth"}),
    frozenset({"beverage", "fried_roasted"}),
    frozenset({"beverage", "salad_toss"}),
    frozenset({"beverage", "fried_rice"}),
})


def _strip_control_chars(text: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return _CONTROL_CHARS_RE.sub("", raw)


def _norm_vn_nfc(text: Any) -> str:
    """Normalize Vietnamese text to lowercase NFC with whole-word orthographic cleanup."""
    s = unicodedata.normalize("NFC", _strip_control_chars(text)).lower().strip()
    s = re.sub(rf"[^{_VN_WORD_CHAR}]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    if "xả" in s:
        tokens = s.split()
        out: list[str] = []
        for idx, tok in enumerate(tokens):
            if tok == "xả":
                p_next = f"xả {tokens[idx + 1]}" if idx + 1 < len(tokens) else ""
                p_prev = f"{tokens[idx - 1]} xả" if idx > 0 else ""
                if p_next in _XA_NFC_EXCEPTIONS or p_prev in _XA_NFC_EXCEPTIONS:
                    out.append(tok)
                else:
                    out.append("sả")
            else:
                out.append(tok)
        s = " ".join(out)
    s = re.sub(rf"(?<![{_VN_WORD_CHAR}])dầu hảo(?![{_VN_WORD_CHAR}])", "dầu hào", s)
    return s


def _norm_vn_ascii(text: Any) -> str:
    """Normalize Vietnamese text to lowercase ASCII (đ->d, NFD strip Mn) preserving exceptions."""
    s = _strip_control_chars(text).lower().replace("đ", "d")
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    if "xa" in s.split():
        tokens = s.split()
        out: list[str] = []
        for idx, tok in enumerate(tokens):
            if tok == "xa":
                p_next = f"xa {tokens[idx + 1]}" if idx + 1 < len(tokens) else ""
                p_prev = f"{tokens[idx - 1]} xa" if idx > 0 else ""
                if p_next in _XA_ASCII_EXCEPTIONS or p_prev in _XA_ASCII_EXCEPTIONS:
                    out.append(tok)
                else:
                    out.append("sa")
            else:
                out.append(tok)
        s = " ".join(out)
    return s


def _singularize_en_token(tok: str) -> str:
    if len(tok) < 4 or tok in _EN_SINGULAR_PROTECTED:
        return tok
    if tok in ("tomatoes", "potatoes", "mangoes"):
        return tok[:-2]
    if tok == "leaves":
        return "leaf"
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith(("ches", "shes", "xes", "sses")) and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is", "as")):
        return tok[:-1]
    return tok


def _norm_en(text: Any) -> str:
    """Normalize English text with punctuation collapse and safe singularization."""
    s = _strip_control_chars(text).lower()
    s = re.sub(r"[^a-z0-9\s]+", " ", s)
    tokens = [_singularize_en_token(tok) for tok in s.split() if tok]
    return " ".join(tokens)


def _has_phrase(haystack: str, needle: str, *, is_ascii: bool = False) -> bool:
    if not haystack or not needle:
        return False
    cls = r"a-z0-9" if is_ascii else _VN_WORD_CHAR
    return bool(re.search(rf"(?<![{cls}]){re.escape(needle)}(?![{cls}])", haystack))


def _json_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            items = parsed if isinstance(parsed, list) else [s]
        except (TypeError, ValueError):
            items = [x.strip() for x in re.split(r"[,;]+", s) if x.strip()]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        val = str(item or "").strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            out.append(val)
    return out


def build_synonym_equivalence_map(rows: Iterable[dict[str, Any]] | None) -> dict[str, str]:
    """Build deterministic canonical equivalence map using Union-Find over synonym pairs."""
    if not rows:
        return {}

    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        if not a or not b:
            return
        parent.setdefault(a, a)
        parent.setdefault(b, b)
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for row in rows:
        if not isinstance(row, dict):
            continue
        c_raw = row.get("canonical_term") or row.get("canonical") or ""
        v_raw = row.get("variant_term") or row.get("variant") or ""
        c_nfc = _norm_vn_nfc(c_raw)
        v_nfc = _norm_vn_nfc(v_raw)
        if c_nfc and v_nfc:
            union(c_nfc, v_nfc)

    components: dict[str, list[str]] = {}
    for node in list(parent.keys()):
        root = find(node)
        components.setdefault(root, []).append(node)

    mapping: dict[str, str] = {}
    for members in components.values():
        canonical_rep = min(members)
        for m in members:
            mapping[m] = canonical_rep
            asc = _norm_vn_ascii(m)
            if asc and asc not in mapping:
                mapping[asc] = canonical_rep
    return mapping


def _canonicalize_with_synonyms(text_nfc: str, synonyms_map: dict[str, str]) -> str:
    if not text_nfc:
        return ""
    if text_nfc in synonyms_map:
        return synonyms_map[text_nfc]
    asc = _norm_vn_ascii(text_nfc)
    if asc in synonyms_map:
        return synonyms_map[asc]
    return text_nfc


def _extract_vn_distinctive_tokens(title: str, synonyms_map: dict[str, str]) -> tuple[str, list[str]]:
    norm = _norm_vn_nfc(title)
    if not norm:
        return "", []
    cleaned = norm
    for phrase in sorted(_VN_FILLER_PHRASES_NFC, key=len, reverse=True):
        cleaned = re.sub(
            rf"(?<![{_VN_WORD_CHAR}]){re.escape(phrase)}(?![{_VN_WORD_CHAR}])",
            " ",
            cleaned,
        )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    tokens = [tok for tok in cleaned.split() if tok and tok not in _VN_FILLER_SINGLE_NFC]
    if not tokens:
        tokens = [tok for tok in norm.split() if tok]
    # Also map whole canonical phrase if applicable
    canon_whole = _canonicalize_with_synonyms(" ".join(tokens), synonyms_map)
    if canon_whole and canon_whole != " ".join(tokens):
        tokens = canon_whole.split()
    return norm, tokens


def _extract_en_distinctive_tokens(en_names: list[str]) -> tuple[list[str], list[str]]:
    norms: list[str] = []
    seen_norms: set[str] = set()
    token_set: list[str] = []
    seen_toks: set[str] = set()
    for raw in en_names:
        en_norm = _norm_en(raw)
        if en_norm and en_norm not in seen_norms:
            seen_norms.add(en_norm)
            norms.append(en_norm)
            for tok in en_norm.split():
                if tok and tok not in _EN_FILLER_TOKENS and tok not in seen_toks:
                    seen_toks.add(tok)
                    token_set.append(tok)
    return norms, token_set


def _extract_concept_tokens(vn_nfc: str, vn_ascii: str, en_norms: list[str], tags_ascii: str) -> set[str]:
    concepts: set[str] = set()
    vn_blob = f"{vn_ascii} {tags_ascii}".strip()
    if _has_phrase(vn_nfc, "phở"):
        concepts.add("pho")
    if _has_phrase(vn_nfc, "miến"):
        concepts.add("mien_noodle")
    if vn_blob:
        for phrase, concept in _VN_TO_CONCEPT_PHRASES:
            if _has_phrase(vn_blob, phrase, is_ascii=True):
                concepts.add(concept)
    if en_norms:
        en_blob = " ".join(en_norms)
        for phrase, concept in _EN_TO_CONCEPT_PHRASES:
            if _has_phrase(en_blob, phrase, is_ascii=True):
                concepts.add(concept)
    return concepts


def _classify_dish_family_and_form(
    *,
    vn_nfc: str,
    vn_ascii: str,
    tags_nfc: str,
    tags_ascii: str,
    en_norms: list[str],
    category_id: int | None,
) -> tuple[str, str]:
    vn_tags_nfc = f"{vn_nfc} {tags_nfc}".strip()
    vn_tags = f"{vn_ascii} {tags_ascii}".strip()
    en_blob = " | ".join(en_norms)

    def vn_has(*phrases: str) -> bool:
        return any(_has_phrase(vn_tags, p, is_ascii=True) for p in phrases)

    def title_has(*phrases: str) -> bool:
        return any(_has_phrase(vn_ascii, p, is_ascii=True) for p in phrases)

    def en_has(*phrases: str) -> bool:
        return any(_has_phrase(en_blob, p, is_ascii=True) for p in phrases)

    # 1. Pho family (with NFC check so "phố cổ" never matches "phở", plus grounded #207 / #202 / #279 precedence)
    is_pho = (
        category_id not in (6, 7)
        and (
            _has_phrase(vn_tags_nfc, "phở")
            or vn_has("pho bo", "pho ga", "pho chay", "pho cuon", "pho xao", "pho kho", "pho hai to", "pho tai", "pho tron", "pho chua")
            or (en_has("pho") and not en_has("tao pho", "tofu pudding"))
        )
    )
    if is_pho:
        if title_has("pho cuon") or vn_has("pho cuon") or en_has("pho roll"):
            return "pho", "rolled_fresh"
        if title_has("pho xao") or vn_has("pho xao") or category_id == 3:
            return "pho", "stir_fried_noodle"
        if title_has("pho kho", "pho hai to", "pho chua", "pho tron") or vn_has("pho kho", "pho hai to") or en_has("dry pho"):
            return "pho", "dry_noodle"
        return "pho", "soup_noodle"

    # 2. Fried rolls (cha gio / nem ran / cha ram / ram bap) BEFORE generic "cuon"
    # Grounded #85 rule: VN "cha gio" / tag "chien" overrides generic EN "Vegetarian Spring Rolls"
    if (
        vn_has("cha gio", "nem ran", "cha ram", "nem cua be", "ram bap", "nem chua ran")
        or en_has("fried spring roll", "crispy spring roll", "crispy net spring roll", "egg roll", "imperial net spring roll", "fried fermented pork roll")
        or (en_has("spring roll") and not vn_has("bo bia") and (vn_has("chien", "ran", "gion") or category_id == 4))
    ):
        return "cha_gio", "fried_roll"

    # 3. Fresh rolls (goi cuon / nem cuon / bo bia / summer rolls / mon cuon without fried markers)
    if (
        vn_has("goi cuon", "nem cuon", "bo bia")
        or (vn_has("mon cuon") and not vn_has("chien", "ran", "ram", "cha gio", "nem ran", "gion") and not en_has("fried", "crispy") and category_id != 4)
        or en_has("fresh spring roll", "summer roll", "fresh shrimp and pork spring roll", "vietnamese spring roll", "spring roll")
    ):
        return "goi_cuon", "rolled_fresh"

    # 4. Beverages & Desserts
    if category_id == 7 or title_has("tra ", "ca phe", "nuoc ep", "sinh to", "sua dau nanh", "sua hat", "nuoc chanh", "nuoc mat", "nuoc thao moc") or en_has("smoothie", "detox juice", "iced milk coffee", "salted coffee", "egg coffee", "soy milk", "herbal drink"):
        return "do_uong", "beverage"
    if category_id == 6 or title_has("che ", "tau hu", "tao pho", "banh flan", "rau cau", "kem ", "sua chua", "banh bo", "banh da lon", "banh chuoi hap") or en_has("sweet soup", "tofu pudding", "caramel flan", "ice cream", "coconut jelly"):
        return "che_trang_mieng", "dessert"

    # 5. Hot pot
    if title_has("lau") or vn_has("lau") or en_has("hot pot", "hotpot"):
        return "lau", "soup_broth"

    # 6. Soups / Canh (checked BEFORE kho/ham so "Canh bí đỏ hầm tôm" stays canh_sup)
    if title_has("canh", "sup") or en_has("sour soup", "tomato and egg soup", "pumpkin soup", "crab soup", "clam soup"):
        if not title_has("banh canh", "chao canh", "canh ga"):
            return "canh_sup", "soup_broth"

    # 7. Noodle & Vermicelli families
    if title_has("bun xao", "mien xao", "mi xao", "nui xao", "hu tieu xao"):
        return "mi_xao_mien_xao", "stir_fried_noodle"
    if title_has("mi y", "spaghetti") or en_has("spaghetti"):
        return "mi_xao_mien_xao", "stir_fried_noodle"
    if title_has("mi quang", "cao lau") or vn_has("mi quang", "cao lau"):
        return "mi_quang_cao_lau", "dry_noodle"
    if title_has("banh da cua") or vn_has("banh da cua"):
        return "banh_da_nuoc", "soup_noodle"
    if title_has("banh canh", "chao canh"):
        return "banh_canh", "soup_noodle"
    if title_has("hu tieu", "hu tiu") or vn_has("hu tieu", "hu tiu"):
        if title_has("hu tieu kho"):
            return "hu_tieu", "dry_noodle"
        return "hu_tieu", "soup_noodle"
    if _has_phrase(vn_nfc, "miến") or title_has("mien ga", "mien mang", "mien luon", "mien cua", "mien tron"):
        return "mien_nuoc", "soup_noodle"
    if title_has("bun") or vn_has("bun bo", "bun rieu", "bun thang", "bun ca", "bun mam", "bun nuoc leo", "bun cha", "bun thit nuong", "bun dau"):
        if title_has("bun cha", "bun thit nuong", "bun dau", "bun mam nem", "bun tron") and not title_has("bun cha ca"):
            return "bun_kho", "dry_noodle"
        if category_id == 2 or title_has("bun bo", "bun rieu", "bun thang", "bun ca", "bun mam", "bun nuoc leo", "bun do", "bun cha ca", "bun oc", "bun moc") or en_has("noodle soup", "vermicelli soup"):
            return "bun_nuoc", "soup_noodle"
        return "bun_kho", "dry_noodle"

    # 8. Beef stew & Braised / Kho / Ham / Om
    if title_has("bo kho", "bo sot vang", "ca ri") or vn_has("mon ham", "bo kho") or en_has("beef stew", "curry"):
        return "kho_ham", "stew_braise"
    if title_has("kho", "om", "ham", "rim", "rang chay canh", "nau dau", "thit dong") or en_has("braised", "stew"):
        if not title_has("khoai"):
            return "kho_ham", "stew_braise"

    # 9. Fried rice, Rice dishes & Porridge (guard "chảo"/"áp chảo"/"chảo gang" vs "cháo")
    if title_has("com chien", "com rang") or (en_has("fried rice") and not en_has("fried rice flour")):
        return "com_chien", "fried_rice"
    if title_has("com", "xoi"):
        return "com", "rice_dish"
    is_pan_seared = _has_phrase(vn_nfc, "chảo") or title_has("ap chao", "chao gang")
    if not is_pan_seared and (
        _has_phrase(vn_nfc, "cháo")
        or title_has("chao ga", "chao vit", "chao suon", "chao ca", "chao luon", "chao bo", "chao tom", "chao dau", "chao trang", "chao long", "chao thit", "chao ech", "chao hau")
        or en_has("porridge", "congee")
    ):
        return "chao", "porridge"

    # 10. Fresh rice-paper rolls & Salads
    if title_has("cuon banh trang", "bo cuon la lot") or (title_has("cuon") and not title_has("banh cuon", "chien", "ran", "ram")):
        return "goi_cuon", "rolled_fresh"
    if title_has("goi", "nom", "salad", "banh trang tron", "mit non tron", "bo tai chanh") or en_has("salad"):
        return "goi_nom", "salad_toss"

    # 11. Savory cakes / Banh man
    if title_has("banh xeo", "banh khoai", "banh can", "banh khot", "banh cuon", "banh uot", "banh trang nuong", "bot chien", "banh tam bi", "banh hoi", "cha com", "banh duc", "banh nam", "banh bot loc", "banh beo", "banh gio", "banh it"):
        return "banh_man", "fried_roasted" if title_has("xeo", "khoai", "can", "khot", "nuong", "chien") else "steamed_boiled"

    # 12. Stir-fry / Grill-Roast-Fry / Steam-Boil
    if title_has("xao") or category_id == 3 or en_has("stir fried"):
        return "xao", "stir_fry"
    if title_has("nuong", "chien", "ran", "quay", "ap chao", "chao gang", "sot", "bo ne", "bo luc lac", "cha ca", "rang muoi") or _has_phrase(vn_nfc, "chảo") or category_id == 4 or en_has("grilled", "roasted", "fried", "pan seared"):
        return "nuong_chien", "fried_roasted"
    if title_has("hap", "luoc", "ngam") or en_has("steamed", "boiled"):
        return "hap_luoc", "steamed_boiled"

    if category_id == 2:
        return "canh_sup", "soup_broth"
    if category_id == 1:
        return "kho_ham", "stew_braise"
    if category_id == 8:
        return "goi_nom", "salad_toss"
    return "", ""


def _extract_cooking_methods(
    *,
    vn_ascii: str,
    tags_ascii: str,
    en_primary_norm: str,
    category_id: int | None,
    dish_family: str,
    dish_form: str,
) -> set[str]:
    """Extract cooking methods ONLY from structured fields (title, tags, primary EN, category)."""
    vn_tags = f"{vn_ascii} {tags_ascii}".strip()
    methods: set[str] = set()

    # Grounded #207 precedence: VN soup-pho + category 2 -> soup_boil (ignore EN "Stir-Fried")
    if dish_family == "pho" and dish_form == "soup_noodle":
        return {"soup_boil"}

    # Grounded #85 precedence: VN cha gio / nem ran / cha ram / tag chien -> fry
    if dish_family == "cha_gio" or _has_phrase(vn_tags, "chien", is_ascii=True) or _has_phrase(vn_tags, "ran", is_ascii=True):
        methods.add("fry")

    if dish_form in ("soup_noodle", "soup_broth"):
        methods.add("soup_boil")

    # VN structured tokens
    if _has_phrase(vn_tags, "xao", is_ascii=True) or category_id == 3:
        methods.add("stir_fry")
    if _has_phrase(vn_tags, "nuong", is_ascii=True) or _has_phrase(vn_tags, "quay", is_ascii=True):
        methods.add("grill_roast")
    if _has_phrase(vn_tags, "ap chao", is_ascii=True) or _has_phrase(vn_tags, "chao gang", is_ascii=True) or _has_phrase(vn_tags, "com chien", is_ascii=True) or _has_phrase(vn_tags, "com rang", is_ascii=True):
        methods.add("fry")
    if _has_phrase(vn_tags, "ham", is_ascii=True) or _has_phrase(vn_tags, "ninh", is_ascii=True) or _has_phrase(vn_tags, "om", is_ascii=True) or _has_phrase(vn_tags, "bo kho", is_ascii=True):
        methods.add("simmer_stew")
    if _has_phrase(vn_tags, "kho", is_ascii=True) and not _has_phrase(vn_tags, "bo kho", is_ascii=True) and not _has_phrase(vn_tags, "pho kho", is_ascii=True) and not _has_phrase(vn_tags, "khoai", is_ascii=True) and not _has_phrase(vn_tags, "mang kho", is_ascii=True) and not _has_phrase(vn_tags, "tom kho", is_ascii=True) and not _has_phrase(vn_tags, "bo kho", is_ascii=True):
        methods.add("braise")
    if _has_phrase(vn_tags, "rim", is_ascii=True) or _has_phrase(vn_tags, "rang", is_ascii=True):
        if not _has_phrase(vn_tags, "com rang", is_ascii=True):
            methods.add("braise")
    if _has_phrase(vn_tags, "hap", is_ascii=True):
        methods.add("steam")
    if _has_phrase(vn_tags, "luoc", is_ascii=True) or _has_phrase(vn_tags, "chan", is_ascii=True):
        methods.add("boil")
    if _has_phrase(vn_tags, "goi cuon", is_ascii=True) or _has_phrase(vn_tags, "nem cuon", is_ascii=True) or _has_phrase(vn_tags, "cuon banh trang", is_ascii=True) or _has_phrase(vn_tags, "pho cuon", is_ascii=True) or _has_phrase(vn_tags, "bo bia", is_ascii=True) or (dish_form == "rolled_fresh" and _has_phrase(vn_tags, "mon cuon", is_ascii=True)):
        methods.add("roll")
    if _has_phrase(vn_tags, "tron", is_ascii=True) or _has_phrase(vn_tags, "goi", is_ascii=True) or _has_phrase(vn_tags, "nom", is_ascii=True) or _has_phrase(vn_tags, "pho kho", is_ascii=True) or _has_phrase(vn_tags, "pho chua", is_ascii=True):
        if not _has_phrase(vn_tags, "goi cuon", is_ascii=True):
            methods.add("toss_salad")
    if category_id == 7 or _has_phrase(vn_tags, "sinh to", is_ascii=True) or _has_phrase(vn_tags, "nuoc ep", is_ascii=True) or _has_phrase(vn_tags, "ca phe", is_ascii=True) or _has_phrase(vn_tags, "tra", is_ascii=True):
        methods.add("blend_brew")

    # Supplement from primary EN translation only when not overridden by pho/cha_gio precedence
    if not methods and en_primary_norm:
        if _has_phrase(en_primary_norm, "stir fried", is_ascii=True) or _has_phrase(en_primary_norm, "stir fry", is_ascii=True):
            methods.add("stir_fry")
        if _has_phrase(en_primary_norm, "fried", is_ascii=True) or _has_phrase(en_primary_norm, "crispy", is_ascii=True) or _has_phrase(en_primary_norm, "pan seared", is_ascii=True):
            methods.add("fry")
        if _has_phrase(en_primary_norm, "grilled", is_ascii=True) or _has_phrase(en_primary_norm, "roasted", is_ascii=True):
            methods.add("grill_roast")
        if _has_phrase(en_primary_norm, "steamed", is_ascii=True):
            methods.add("steam")
        if _has_phrase(en_primary_norm, "boiled", is_ascii=True):
            methods.add("boil")
        if _has_phrase(en_primary_norm, "braised", is_ascii=True):
            methods.add("braise")
        if _has_phrase(en_primary_norm, "stew", is_ascii=True) or _has_phrase(en_primary_norm, "simmered", is_ascii=True):
            methods.add("simmer_stew")
        if _has_phrase(en_primary_norm, "salad", is_ascii=True):
            methods.add("toss_salad")
        if _has_phrase(en_primary_norm, "summer roll", is_ascii=True) or _has_phrase(en_primary_norm, "fresh spring roll", is_ascii=True):
            methods.add("roll")
        if _has_phrase(en_primary_norm, "soup", is_ascii=True) or _has_phrase(en_primary_norm, "pho", is_ascii=True) or _has_phrase(en_primary_norm, "hot pot", is_ascii=True):
            methods.add("soup_boil")

    if not methods and dish_form == "rolled_fresh":
        methods.add("roll")
    elif not methods and dish_form == "fried_roll":
        methods.add("fry")
    elif not methods and dish_form == "stew_braise":
        methods.add("simmer_stew")
    elif not methods and dish_form == "salad_toss":
        methods.add("toss_salad")
    elif not methods and dish_form == "beverage":
        methods.add("blend_brew")

    return methods


def _extract_broth_and_flavor(
    *,
    vn_nfc: str,
    vn_ascii: str,
    tags_nfc: str,
    tags_ascii: str,
    en_primary_norm: str,
    ing_names_nfc: list[str],
    ing_names_ascii: list[str],
    dish_family: str,
    dish_form: str,
    diet_type: str,
) -> tuple[set[str], set[str]]:
    text_blob = f"{vn_ascii} {tags_ascii} {en_primary_norm}".strip()
    text_nfc_blob = f"{vn_nfc} {tags_nfc}".strip()
    ing_blob = " | ".join(ing_names_ascii)
    ing_nfc_blob = " | ".join(ing_names_nfc)

    # Mask "cà chua" / "ca chua" (tomato) and sesame ("mè") false friends before checking sour ("chua") / tamarind ("me")
    text_no_tomato_asc = re.sub(r"\bca chua\b", " ", text_blob)
    text_no_tomato_nfc = re.sub(rf"(?<![{_VN_WORD_CHAR}])cà chua(?![{_VN_WORD_CHAR}])", " ", text_nfc_blob)
    ing_no_tomato_asc = re.sub(r"\bca chua\b", " ", ing_blob)
    ing_no_tomato_nfc = re.sub(rf"(?<![{_VN_WORD_CHAR}])cà chua(?![{_VN_WORD_CHAR}])", " ", ing_nfc_blob)

    broths: set[str] = set()
    flavors: set[str] = set()

    is_soupy = dish_form in ("soup_noodle", "soup_broth", "stew_braise") or _has_phrase(text_blob, "nuoc dung", is_ascii=True)
    if is_soupy:
        if diet_type == "vegan" or _has_phrase(text_blob, "nuoc dung chay", is_ascii=True):
            broths.add("vegan_mushroom_broth")
        if _has_phrase(text_blob, "pho bo", is_ascii=True) or _has_phrase(text_blob, "bun bo", is_ascii=True) or _has_phrase(text_blob, "bo kho", is_ascii=True) or _has_phrase(ing_blob, "xuong bo", is_ascii=True) or _has_phrase(text_blob, "beef pho", is_ascii=True) or _has_phrase(text_blob, "beef noodle soup", is_ascii=True):
            if diet_type != "vegan":
                broths.add("beef_bone")
        if _has_phrase(text_blob, "pho ga", is_ascii=True) or _has_phrase(text_blob, "bun thang", is_ascii=True) or _has_phrase(text_blob, "mien ga", is_ascii=True) or _has_phrase(text_blob, "sup ga", is_ascii=True) or _has_phrase(text_blob, "canh ga", is_ascii=True) or _has_phrase(ing_blob, "nuoc dung ga", is_ascii=True) or _has_phrase(text_blob, "chicken pho", is_ascii=True) or _has_phrase(text_blob, "chicken soup", is_ascii=True):
            if diet_type != "vegan":
                broths.add("chicken_broth")
        if _has_phrase(text_blob, "hu tieu", is_ascii=True) or _has_phrase(text_blob, "banh canh", is_ascii=True) or _has_phrase(text_blob, "gio heo", is_ascii=True) or _has_phrase(text_blob, "suon non", is_ascii=True) or _has_phrase(ing_blob, "xuong heo", is_ascii=True):
            if diet_type != "vegan":
                broths.add("pork_bone")
        if _has_phrase(text_blob, "rieu cua", is_ascii=True) or _has_phrase(text_blob, "banh da cua", is_ascii=True) or _has_phrase(text_blob, "bun ca", is_ascii=True) or _has_phrase(text_blob, "bun mam", is_ascii=True) or _has_phrase(text_blob, "bun nuoc leo", is_ascii=True) or _has_phrase(text_blob, "sup cua", is_ascii=True) or _has_phrase(text_blob, "canh cua", is_ascii=True) or _has_phrase(ing_blob, "cua dong", is_ascii=True):
            if diet_type != "vegan":
                broths.add("seafood_crab_broth")
        if (
            _has_phrase(text_blob, "canh chua", is_ascii=True)
            or _has_phrase(text_blob, "lau thai", is_ascii=True)
            or _has_phrase(text_blob, "mang chua", is_ascii=True)
            or _has_phrase(text_blob, "la giang", is_ascii=True)
            or _has_phrase(ing_nfc_blob, "me")
            or _has_phrase(ing_nfc_blob, "me chua")
            or _has_phrase(text_blob, "tamarind", is_ascii=True)
            or _has_phrase(ing_blob, "qua sau", is_ascii=True)
            or _has_phrase(ing_blob, "la giang", is_ascii=True)
        ):
            broths.add("sour_broth")

    if _has_phrase(text_blob, "cot dua", is_ascii=True) or _has_phrase(text_blob, "ca ri", is_ascii=True) or _has_phrase(text_blob, "coconut milk", is_ascii=True) or _has_phrase(ing_blob, "nuoc cot dua", is_ascii=True) or _has_phrase(ing_blob, "nuoc dua tuoi", is_ascii=True):
        broths.add("coconut_broth")

    # Flavors
    if _has_phrase(text_blob, "cay", is_ascii=True) or _has_phrase(text_blob, "sa te", is_ascii=True) or _has_phrase(text_blob, "spicy", is_ascii=True) or _has_phrase(ing_blob, "sa te", is_ascii=True) or _has_phrase(ing_blob, "ot", is_ascii=True) or _has_phrase(ing_blob, "mac khen", is_ascii=True):
        flavors.add("spicy")
    if (
        _has_phrase(text_no_tomato_asc, "chua", is_ascii=True)
        or _has_phrase(text_no_tomato_nfc, "chua")
        or _has_phrase(text_blob, "sour", is_ascii=True)
        or _has_phrase(text_blob, "tamarind", is_ascii=True)
        or _has_phrase(ing_nfc_blob, "me")
        or _has_phrase(ing_nfc_blob, "me chua")
        or _has_phrase(ing_blob, "qua sau", is_ascii=True)
        or _has_phrase(ing_blob, "la giang", is_ascii=True)
        or _has_phrase(ing_blob, "giam", is_ascii=True)
        or _has_phrase(ing_no_tomato_asc, "mang chua", is_ascii=True)
        or _has_phrase(ing_no_tomato_asc, "dua chua", is_ascii=True)
        or _has_phrase(ing_no_tomato_asc, "cai chua", is_ascii=True)
    ):
        flavors.add("sour")
    if _has_phrase(text_blob, "mat ong", is_ascii=True) or _has_phrase(text_blob, "chua ngot", is_ascii=True) or _has_phrase(text_blob, "man ngot", is_ascii=True) or _has_phrase(text_blob, "sweet", is_ascii=True) or _has_phrase(text_blob, "honey", is_ascii=True) or dish_family == "che_trang_mieng" or _has_phrase(ing_blob, "mat ong", is_ascii=True) or _has_phrase(ing_blob, "duong phen", is_ascii=True):
        flavors.add("sweet")
    if _has_phrase(text_blob, "dam da", is_ascii=True) or _has_phrase(text_blob, "beo", is_ascii=True) or _has_phrase(text_blob, "savory", is_ascii=True) or _has_phrase(text_blob, "creamy", is_ascii=True) or _has_phrase(ing_blob, "nuoc cot dua", is_ascii=True) or _has_phrase(ing_blob, "mam ruoc", is_ascii=True) or _has_phrase(ing_blob, "mam tom", is_ascii=True):
        flavors.add("savory_rich")
    if _has_phrase(text_blob, "thanh ngot", is_ascii=True) or _has_phrase(text_blob, "thanh mat", is_ascii=True) or _has_phrase(text_blob, "thanh dam", is_ascii=True) or _has_phrase(text_blob, "thanh nhiet", is_ascii=True) or _has_phrase(text_blob, "trong ngot", is_ascii=True) or _has_phrase(text_blob, "detox", is_ascii=True) or _has_phrase(text_blob, "refreshing", is_ascii=True):
        flavors.add("light_clear")

    return broths, flavors


def _is_common_seasoning(name_nfc: str, name_ascii: str, en_names: list[str], canon_nfc: str) -> bool:
    if name_nfc in _COMMON_SEASONINGS_NFC or canon_nfc in _COMMON_SEASONINGS_NFC:
        return True
    if name_ascii in _COMMON_SEASONINGS_ASCII or _norm_vn_ascii(canon_nfc) in _COMMON_SEASONINGS_ASCII:
        return True
    for en in en_names:
        if _norm_en(en) in _COMMON_SEASONINGS_EN:
            return True
    return False


def _infer_cut_group(canon_nfc: str, canon_ascii: str) -> str:
    if not canon_ascii:
        return ""
    # Guard false friends: "nam dui ga" (mushroom), "trung ga" (egg), "nuoc dung ga" (broth), "mi can", etc.
    if "nam dui ga" in canon_ascii:
        return "nam"
    if "trung ga" in canon_ascii or "trung vit" in canon_ascii or "trung cut" in canon_ascii:
        return "trung"
    if "nuoc dung" in canon_ascii:
        return ""
    if canon_ascii in ("thit bo", "bap bo", "thit bo bap", "gau bo", "than bo", "nam bo", "bo"):
        return "thit bo"
    if canon_ascii in ("thit ga", "uc ga", "dui ga", "canh ga", "chan ga", "ga ta", "thit ga dui", "thit ga uc"):
        return "thit ga"
    if re.match(r"^thit ga\b", canon_ascii):
        return "thit ga"
    if canon_ascii in ("thit heo", "thit lon", "ba chi", "ba roi", "thit ba chi", "thit ba roi", "thit heo nac", "thit heo xay", "thit bam", "nac vai", "suon non", "suon heo", "suon"):
        return "thit heo"
    if re.match(r"^thit heo\b", canon_ascii):
        return "thit heo"
    if canon_ascii in ("tom", "tom su", "tom tuoi", "tom the", "tom dat", "tom kho"):
        return "tom"
    if canon_ascii in ("dau hu", "dau phu", "tau hu", "dau hu non"):
        return "dau hu"
    if canon_ascii in ("banh pho", "banh pho tuoi"):
        return "banh pho"
    if canon_ascii in ("bun", "bun tuoi", "bun roi"):
        return "bun"
    if canon_ascii in ("cua", "cua dong", "thit cua", "gach cua"):
        return "cua"
    if canon_ascii in ("ca loc", "ca qua", "ca chuoi", "ca trau", "ca basa", "ca thu", "ca hoi", "ca dieu hong", "ca ro phi", "ca chep", "ca nuc"):
        return "ca"
    return ""


def _resolve_ingredient_entry(
    raw_ing: dict[str, Any],
    synonyms_map: dict[str, str],
) -> dict[str, Any] | None:
    ing_id_raw = raw_ing.get("ingredient_id", raw_ing.get("ingredientId", raw_ing.get("id")))
    ing_id: int | None = None
    if ing_id_raw is not None and not isinstance(ing_id_raw, bool):
        try:
            parsed_id = int(ing_id_raw)
            if parsed_id > 0:
                ing_id = parsed_id
        except (TypeError, ValueError):
            ing_id = None

    raw_name = str(
        raw_ing.get("canonical_ing_name")
        or raw_ing.get("name")
        or raw_ing.get("ingredient_name")
        or ""
    ).strip()
    en_names_raw = raw_ing.get("en_names") or raw_ing.get("enNames") or []
    if isinstance(en_names_raw, str):
        en_names_raw = [en_names_raw]
    en_names = [str(x).strip() for x in en_names_raw if str(x or "").strip()]

    name_nfc = _norm_vn_nfc(raw_name)
    name_ascii = _norm_vn_ascii(raw_name)

    # If raw_name is English (or no VN name provided), map via grounded EN->VN bridge
    if name_nfc:
        en_cand = _norm_en(raw_name)
        if en_cand in _EN_TO_VN_ING_NAME:
            mapped_vn = _EN_TO_VN_ING_NAME[en_cand]
            name_nfc = _norm_vn_nfc(mapped_vn)
            name_ascii = _norm_vn_ascii(mapped_vn)
    elif en_names:
        for en in en_names:
            en_cand = _norm_en(en)
            if en_cand in _EN_TO_VN_ING_NAME:
                mapped_vn = _EN_TO_VN_ING_NAME[en_cand]
                name_nfc = _norm_vn_nfc(mapped_vn)
                name_ascii = _norm_vn_ascii(mapped_vn)
                break

    if not name_nfc and not ing_id and not en_names:
        return None

    canon_nfc = _canonicalize_with_synonyms(name_nfc, synonyms_map) if name_nfc else ""
    if not canon_nfc and en_names:
        canon_nfc = _norm_en(en_names[0])
    canon_ascii = _norm_vn_ascii(canon_nfc)

    key = f"id:{ing_id}" if ing_id is not None else f"name:{canon_nfc}"
    is_seasoning = _is_common_seasoning(name_nfc, name_ascii, en_names, canon_nfc)
    cut_group = "" if is_seasoning else _infer_cut_group(canon_nfc, canon_ascii)

    return {
        "key": key,
        "ingredient_id": ing_id,
        "canon_name": canon_nfc,
        "canon_ascii": canon_ascii,
        "raw_name": raw_name or (en_names[0] if en_names else ""),
        "en_names": en_names,
        "is_seasoning": is_seasoning,
        "cut_group": cut_group,
    }


@dataclass(frozen=True)
class RelatedRecipeConfig:
    weight_dish_family_name: float = 0.30
    weight_core_ingredients: float = 0.30
    weight_cooking_method: float = 0.20
    weight_broth_flavor: float = 0.10
    weight_category_context: float = 0.10
    min_score_threshold: float = 28.0
    common_seasoning_weight: float = 0.10
    cache_ttl_seconds: float = 60.0


@dataclass
class RecipeProfile:
    recipe_id: int
    status: str = "APPROVED"
    title: str = ""
    description: str = ""
    image: str = ""
    slug: str = ""
    category_id: int | None = None
    category_name: str = ""
    cuisine: str = "Món Việt"
    prep_time: int = 0
    cook_time: int = 0
    total_time: int = 0
    servings: int = 4
    difficulty: str = ""
    occasion: str = ""
    rating: float = 0.0
    review_count: int = 0
    views: int = 0
    is_featured: bool = False
    is_new: bool = False
    tags: list[str] = field(default_factory=list)
    en_primary: str = ""
    en_aliases: list[str] = field(default_factory=list)
    ingredients: list[dict[str, Any]] = field(default_factory=list)

    # Derived normalized features (auto-populated if omitted)
    vn_norm: str = ""
    vn_distinctive_tokens: list[str] = field(default_factory=list)
    vn_distinctive_nfc_set: set[str] = field(default_factory=set)
    vn_distinctive_asc_set: set[str] = field(default_factory=set)
    en_norm_list: list[str] = field(default_factory=list)
    en_distinctive_tokens: list[str] = field(default_factory=list)
    en_non_filler_token_sets: list[set[str]] = field(default_factory=list)
    dish_synonym_reps: set[str] = field(default_factory=set)
    occasion_norm: str = ""
    difficulty_norm: str = ""
    concept_tokens: set[str] = field(default_factory=set)
    dish_family: str = ""
    dish_form: str = ""
    diet_type: str = "standard"
    cooking_methods: set[str] = field(default_factory=set)
    broth_types: set[str] = field(default_factory=set)
    flavor_tags: set[str] = field(default_factory=set)
    core_ing_keys: set[str] = field(default_factory=set)
    seasoning_ing_keys: set[str] = field(default_factory=set)
    ingredient_entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    completeness_score: int = 0
    _computed: bool = False
    _syn_computed: bool = False

    def __post_init__(self) -> None:
        if self.total_time <= 0 and (self.prep_time > 0 or self.cook_time > 0):
            self.total_time = max(0, int(self.prep_time or 0)) + max(0, int(self.cook_time or 0))
        if not self._computed:
            _populate_profile_features(self, synonyms_map={})


_INGREDIENT_SYNONYM_EXCLUSIONS = frozenset({
    "bột ngọt", "mì chính", "nước tương", "xì dầu", "đậu hũ", "đậu phụ", "tàu hũ",
    "thịt heo", "thịt lợn", "thịt ba chỉ", "thịt ba rọi", "thịt heo xay", "thịt băm",
    "dứa", "thơm", "khóm", "trái thơm", "hành lá", "hành hoa", "rau mùi", "ngò rí",
    "rau ngò gai", "mùi tàu", "ngò ôm", "rau om", "củ sắn", "củ đậu", "khoai mì",
    "bí xanh", "bí đao", "bí đỏ", "bí ngô", "bắp ngọt", "ngô ngọt", "ngô non", "bắp bao tử",
    "bắp non", "đậu phộng", "lạc", "mè trắng", "vừng trắng", "mè rang", "vừng rang",
    "dầu ăn", "dầu thực vật", "bột năng", "bột sắn dây lọc", "bột đao", "bột sắn",
    "bột bắp", "bột ngô", "đường", "đường cát", "đường kính", "nước mắm", "mắm ngon",
    "cà chua", "bánh tráng", "bánh đa nem", "miến dong", "miến đậu xanh",
    "bún tươi", "bún rối", "cơm nguội", "cơm trắng", "gạo tẻ", "gạo trắng",
    "nếp cẩm", "gạo nếp than", "thịt gà", "gà ta", "thịt bò", "bò thăn",
    "thịt bò bắp", "bắp bò", "sườn non", "sườn heo non", "cá lóc", "cá quả",
    "cá chuối", "cá tràu", "cá diêu hồng", "cá rô phi đỏ", "cá basa", "cá tra phi lê",
    "nước lọc", "nước sạch", "nước dùng gà", "nước hầm xương gà", "giá đỗ", "giá sống",
    "dọc mùng", "bạc hà", "rau ngót", "bồ ngót", "mồng tơi", "rau mùng tơi",
    "rau răm", "lắm răm", "lá lốt", "lá lốp", "húng quế", "rau quế",
    "tía tô", "lá tía tô", "thì là", "rau thì là", "xoài chín", "xoài cát",
    "chuối sứ", "chuối xiêm", "đu đủ xanh", "đu đủ sống", "nồi chiên không dầu", "air fryer",
    "hành tăm", "củ nén", "quả sấu", "trái sấu", "mắc khén", "hạt mắc khén",
    "hạt dổi", "dổi nướng", "lá mắc mật", "lá móc mật", "sứa biển tươi", "sứa tươi",
    "mộc nhĩ", "nấm mèo", "nước cốt dừa", "cốt dừa",
})


def _extract_dish_synonym_reps(vn_norm: str, synonyms_map: dict[str, str]) -> set[str]:
    reps: set[str] = set()
    if not vn_norm or not synonyms_map:
        return reps
    for term, rep in synonyms_map.items():
        if not term or term in _INGREDIENT_SYNONYM_EXCLUSIONS or rep in _INGREDIENT_SYNONYM_EXCLUSIONS:
            continue
        if len(term.split()) < 2:
            continue
        # Fast substring pre-check before whole-phrase regex
        if term in vn_norm and _has_phrase(vn_norm, term):
            reps.add(rep)
    return reps


def _populate_profile_features(profile: RecipeProfile, synonyms_map: dict[str, str]) -> RecipeProfile:
    vn_norm, vn_tokens = _extract_vn_distinctive_tokens(profile.title, synonyms_map)
    vn_ascii = _norm_vn_ascii(profile.title)
    tags_list = [str(t) for t in (profile.tags or []) if str(t or "").strip()]
    tags_nfc = _norm_vn_nfc(" ".join(tags_list))
    tags_ascii = _norm_vn_ascii(" ".join(tags_list))

    en_all = [x for x in [profile.en_primary, *(profile.en_aliases or [])] if str(x or "").strip()]
    en_norms, en_tokens = _extract_en_distinctive_tokens(en_all)
    en_primary_norm = _norm_en(profile.en_primary) if profile.en_primary else (en_norms[0] if en_norms else "")

    is_vegan = (
        profile.category_id == 5
        or _has_phrase(vn_ascii, "chay", is_ascii=True)
        or _has_phrase(tags_ascii, "chay", is_ascii=True)
        or any(_has_phrase(en, "vegan", is_ascii=True) or _has_phrase(en, "vegetarian", is_ascii=True) for en in en_norms)
    )
    diet_type = "vegan" if is_vegan else "standard"

    dish_family, dish_form = _classify_dish_family_and_form(
        vn_nfc=vn_norm,
        vn_ascii=vn_ascii,
        tags_nfc=tags_nfc,
        tags_ascii=tags_ascii,
        en_norms=en_norms,
        category_id=profile.category_id,
    )
    cooking_methods = _extract_cooking_methods(
        vn_ascii=vn_ascii,
        tags_ascii=tags_ascii,
        en_primary_norm=en_primary_norm,
        category_id=profile.category_id,
        dish_family=dish_family,
        dish_form=dish_form,
    )

    ing_entries: dict[str, dict[str, Any]] = {}
    seen_canon: dict[str, str] = {}
    for raw_ing in profile.ingredients or []:
        if not isinstance(raw_ing, dict):
            continue
        entry = _resolve_ingredient_entry(raw_ing, synonyms_map)
        if not entry:
            continue
        key = entry["key"]
        if key in ing_entries:
            continue
        canon_key = entry["canon_ascii"] or entry["canon_name"]
        if canon_key and canon_key in seen_canon:
            existing_key = seen_canon[canon_key]
            existing_ent = ing_entries[existing_key]
            if existing_ent["ingredient_id"] is None or entry["ingredient_id"] is None:
                if existing_ent["ingredient_id"] is None and entry["ingredient_id"] is not None:
                    del ing_entries[existing_key]
                else:
                    continue
        ing_entries[key] = entry
        if canon_key:
            seen_canon[canon_key] = key

    core_keys: set[str] = set()
    seasoning_keys: set[str] = set()
    ing_names_nfc: list[str] = []
    ing_names_ascii: list[str] = []
    for key, entry in ing_entries.items():
        if entry["canon_name"]:
            ing_names_nfc.append(entry["canon_name"])
        if entry["canon_ascii"]:
            ing_names_ascii.append(entry["canon_ascii"])
        if entry["is_seasoning"]:
            seasoning_keys.add(key)
        else:
            core_keys.add(key)

    broths, flavors = _extract_broth_and_flavor(
        vn_nfc=vn_norm,
        vn_ascii=vn_ascii,
        tags_nfc=tags_nfc,
        tags_ascii=tags_ascii,
        en_primary_norm=en_primary_norm,
        ing_names_nfc=ing_names_nfc,
        ing_names_ascii=ing_names_ascii,
        dish_family=dish_family,
        dish_form=dish_form,
        diet_type=diet_type,
    )
    concepts = _extract_concept_tokens(vn_norm, vn_ascii, en_norms, tags_ascii)

    completeness = 0
    if vn_norm:
        completeness += 1
    if en_norms:
        completeness += 1
    if ing_entries:
        completeness += 1
    if cooking_methods:
        completeness += 1
    if broths or flavors:
        completeness += 1
    if profile.category_id is not None:
        completeness += 1
    if str(profile.occasion or "").strip():
        completeness += 1

    vn_nfc_set = set(vn_tokens)
    vn_asc_set = {_norm_vn_ascii(t) for t in vn_tokens if t}
    en_tok_sets = [{t for t in en.split() if t not in _EN_FILLER_TOKENS} for en in en_norms]

    profile.vn_norm = vn_norm
    profile.vn_distinctive_tokens = vn_tokens
    profile.vn_distinctive_nfc_set = vn_nfc_set
    profile.vn_distinctive_asc_set = vn_asc_set
    profile.en_norm_list = en_norms
    profile.en_distinctive_tokens = en_tokens
    profile.en_non_filler_token_sets = [ts for ts in en_tok_sets if ts]
    profile.dish_synonym_reps = _extract_dish_synonym_reps(vn_norm, synonyms_map)
    profile.occasion_norm = _norm_vn_nfc(profile.occasion)
    profile.difficulty_norm = _norm_vn_nfc(profile.difficulty)
    profile.concept_tokens = concepts
    profile.dish_family = dish_family
    profile.dish_form = dish_form
    profile.diet_type = diet_type
    profile.cooking_methods = cooking_methods
    profile.broth_types = broths
    profile.flavor_tags = flavors
    profile.core_ing_keys = core_keys
    profile.seasoning_ing_keys = seasoning_keys
    profile.ingredient_entries = ing_entries
    profile.completeness_score = completeness
    profile._computed = True
    profile._syn_computed = bool(synonyms_map)
    return profile


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def _score_dish_family_and_name(
    source: RecipeProfile,
    candidate: RecipeProfile,
    synonyms_map: dict[str, str],
) -> tuple[float, bool]:
    """Compute Criterion 1 [0.0, 1.0] and form_aligned flag."""
    s_vn_set = source.vn_distinctive_nfc_set or set(source.vn_distinctive_tokens)
    c_vn_set = candidate.vn_distinctive_nfc_set or set(candidate.vn_distinctive_tokens)
    s_vn_asc = source.vn_distinctive_asc_set or {_norm_vn_ascii(t) for t in s_vn_set}
    c_vn_asc = candidate.vn_distinctive_asc_set or {_norm_vn_ascii(t) for t in c_vn_set}
    vn_sim = max(_jaccard(s_vn_set, c_vn_set), _jaccard(s_vn_asc, c_vn_asc))

    # Best pairwise EN similarity across aliases (precomputed token sets)
    en_sim = 0.0
    s_en_sets = source.en_non_filler_token_sets
    c_en_sets = candidate.en_non_filler_token_sets
    if s_en_sets and c_en_sets:
        for s_toks in s_en_sets:
            for c_toks in c_en_sets:
                en_sim = max(en_sim, _jaccard(s_toks, c_toks))

    # Cross-lingual concept similarity:
    # - Keep all concept tokens (including protein) when family/form aligns,
    #   and strip generic tokens when checking cross-family similarity.
    s_non_gen_concepts = source.concept_tokens - _GENERIC_CONCEPTS
    c_non_gen_concepts = candidate.concept_tokens - _GENERIC_CONCEPTS
    concept_sim_strict = _jaccard(s_non_gen_concepts, c_non_gen_concepts)
    concept_sim_full = _jaccard(source.concept_tokens, candidate.concept_tokens)

    # Alias / synonym match (O(1) using precomputed dish_synonym_reps)
    alias_match = False
    s_canon = _canonicalize_with_synonyms(source.vn_norm, synonyms_map)
    c_canon = _canonicalize_with_synonyms(candidate.vn_norm, synonyms_map)
    if s_canon and c_canon and s_canon == c_canon:
        alias_match = True
    elif source.en_norm_list and candidate.en_norm_list and (set(source.en_norm_list) & set(candidate.en_norm_list)):
        alias_match = True
    elif source.dish_family == candidate.dish_family and source.dish_form == candidate.dish_form:
        s_reps = source.dish_synonym_reps if (source._syn_computed or not synonyms_map) else _extract_dish_synonym_reps(source.vn_norm, synonyms_map)
        c_reps = candidate.dish_synonym_reps if (candidate._syn_computed or not synonyms_map) else _extract_dish_synonym_reps(candidate.vn_norm, synonyms_map)
        if s_reps & c_reps:
            alias_match = True

    name_sim_same_family = max(vn_sim, en_sim, concept_sim_full)
    name_sim_cross = max(vn_sim, en_sim, concept_sim_strict)
    if alias_match:
        name_sim_same_family = max(name_sim_same_family, 0.92)
        name_sim_cross = max(name_sim_cross, 0.92)

    sf, sform = source.dish_family, source.dish_form
    cf, cform = candidate.dish_family, candidate.dish_form

    # Incompatible form check
    incompatible_forms = bool(sform and cform and frozenset({sform, cform}) in _INCOMPATIBLE_FORM_PAIRS)

    # 1. Same dish family
    if sf and sf == cf:
        if sform == cform:
            broad_families = {
                "nuong_chien", "xao", "kho_ham", "canh_sup", "goi_nom",
                "hap_luoc", "banh_man", "che_trang_mieng", "do_uong", "com",
            }
            if sf in broad_families:
                score = min(1.0, 0.40 + 0.60 * name_sim_same_family)
            else:
                score = min(1.0, 0.62 + 0.38 * name_sim_same_family)
            return score, True
        if incompatible_forms:
            # e.g. Phở bò (soup_noodle) vs Phở cuốn (rolled_fresh) / Phở xào (stir_fried_noodle)
            return min(0.18, 0.12 + 0.06 * name_sim_cross), False
        # e.g. Phở bò (soup_noodle) vs Phở khô (dry_noodle)
        return min(0.32, 0.22 + 0.10 * name_sim_cross), False

    # 2. Incompatible known forms across different families (e.g., Beef Pho vs Beef Stew, Gỏi cuốn vs Chả giò)
    if incompatible_forms or (sf == "goi_cuon" and cf == "cha_gio") or (sf == "cha_gio" and cf == "goi_cuon"):
        return min(0.10, 0.08 * concept_sim_strict), False

    # 3. Related noodle-soup families
    if sf in _NOODLE_SOUP_FAMILIES and cf in _NOODLE_SOUP_FAMILIES and sform == "soup_noodle" and cform == "soup_noodle":
        return min(0.60, 0.45 + 0.15 * max(name_sim_cross, concept_sim_full)), True

    # 4. Related dry-noodle families
    if sf in _DRY_NOODLE_FAMILIES and cf in _DRY_NOODLE_FAMILIES and sform == "dry_noodle" and cform == "dry_noodle":
        return min(0.58, 0.44 + 0.14 * max(name_sim_cross, concept_sim_full)), True

    # 5. Generic token guard: strip generic proteins/nouns when dish families differ
    s_vn_non_gen = {t for t in s_vn_asc if t not in _GENERIC_VN_ASCII}
    c_vn_non_gen = {t for t in c_vn_asc if t not in _GENERIC_VN_ASCII}
    s_en_non_gen = {t for t in source.en_distinctive_tokens if t not in _GENERIC_EN_TOKENS}
    c_en_non_gen = {t for t in candidate.en_distinctive_tokens if t not in _GENERIC_EN_TOKENS}
    non_gen_sim = max(
        _jaccard(s_vn_non_gen, c_vn_non_gen),
        _jaccard(s_en_non_gen, c_en_non_gen),
        concept_sim_strict,
    )
    form_aligned = bool(sform and sform == cform)
    if form_aligned:
        base = 0.25 if sform == "rolled_fresh" else 0.12
        return min(0.45, base + 0.33 * non_gen_sim), True
    return min(0.25, 0.25 * non_gen_sim), False


def _score_core_ingredients(
    source: RecipeProfile,
    candidate: RecipeProfile,
    idf_map: dict[str, float],
    common_seasoning_weight: float,
) -> tuple[float | None, list[str]]:
    """Compute Criterion 2 Weighted Jaccard + non-double-counted cut-group secondary fallback."""
    s_entries = source.ingredient_entries
    c_entries = candidate.ingredient_entries
    if not s_entries or not c_entries:
        return None, []

    def _weight(entry: dict[str, Any]) -> float:
        base_idf = idf_map.get(entry["key"], 1.5)
        return base_idf * (common_seasoning_weight if entry["is_seasoning"] else 1.0)

    # Remap unmatched cross-ID/name pairs ONLY when one lacks ingredient_id and canon_name matches
    s_keys = set(s_entries.keys())
    c_keys = set(c_entries.keys())
    matched_keys = s_keys & c_keys

    # Handle cross-language / missing-ID exact canonical name match without double counting
    s_unmatched = [k for k in s_keys if k not in matched_keys]
    c_unmatched = [k for k in c_keys if k not in matched_keys]
    cross_pairs: list[tuple[str, str]] = []
    used_s: set[str] = set()
    used_c: set[str] = set()
    for sk in s_unmatched:
        s_ent = s_entries[sk]
        if not s_ent["canon_name"]:
            continue
        for ck in c_unmatched:
            if ck in used_c:
                continue
            c_ent = c_entries[ck]
            if (s_ent["ingredient_id"] is None or c_ent["ingredient_id"] is None) and s_ent["canon_name"] == c_ent["canon_name"]:
                cross_pairs.append((sk, ck))
                used_s.add(sk)
                used_c.add(ck)
                break

    num = 0.0
    den = 0.0
    non_seasoning_matched = 0
    idf_matched_labels: list[tuple[float, str]] = []

    for k in matched_keys:
        w = _weight(s_entries[k])
        num += w
        den += w
        if not s_entries[k]["is_seasoning"]:
            non_seasoning_matched += 1
            idf_matched_labels.append((w, s_entries[k]["raw_name"] or s_entries[k]["canon_name"]))

    for sk, ck in cross_pairs:
        w = max(_weight(s_entries[sk]), _weight(c_entries[ck]))
        num += w
        den += w
        if not s_entries[sk]["is_seasoning"]:
            non_seasoning_matched += 1
            idf_matched_labels.append((w, s_entries[sk]["raw_name"] or s_entries[sk]["canon_name"]))

    # Cut-group secondary fallback (0.6x) strictly between remaining unmatched non-seasoning entries
    s_rem = [s_entries[k] for k in s_unmatched if k not in used_s]
    c_rem = [c_entries[k] for k in c_unmatched if k not in used_c]
    used_rem_c: set[str] = set()
    cut_matched_s: set[str] = set()
    for s_ent in s_rem:
        grp = s_ent["cut_group"]
        if not grp:
            continue
        for c_ent in c_rem:
            if c_ent["key"] in used_rem_c:
                continue
            if c_ent["cut_group"] == grp:
                w = 0.6 * min(_weight(s_ent), _weight(c_ent))
                w_den = max(_weight(s_ent), _weight(c_ent))
                num += w
                den += w_den
                non_seasoning_matched += 1
                idf_matched_labels.append((w, grp))
                used_rem_c.add(c_ent["key"])
                cut_matched_s.add(s_ent["key"])
                break

    for s_ent in s_rem:
        if s_ent["key"] not in cut_matched_s:
            den += _weight(s_ent)
    for c_ent in c_rem:
        if c_ent["key"] not in used_rem_c:
            den += _weight(c_ent)

    if den <= 0.0:
        return None, []

    score = min(1.0, num / den)
    if non_seasoning_matched == 0:
        score = min(score, 0.12)

    idf_matched_labels.sort(key=lambda item: (-item[0], item[1]))
    return score, [lbl for _, lbl in idf_matched_labels[:5]]


def _score_cooking_method(source: RecipeProfile, candidate: RecipeProfile) -> float | None:
    if not source.cooking_methods or not candidate.cooking_methods:
        return None
    if source.cooking_methods & candidate.cooking_methods:
        return 1.0
    best = 0.0
    for sm in source.cooking_methods:
        for cm in candidate.cooking_methods:
            best = max(best, _METHOD_COMPATIBILITY.get((sm, cm), 0.0))
    return best


def _score_broth_flavor(source: RecipeProfile, candidate: RecipeProfile) -> float | None:
    s_all = source.broth_types | source.flavor_tags
    c_all = candidate.broth_types | candidate.flavor_tags
    if not s_all or not c_all:
        return None
    all_keys = s_all | c_all
    num = 0.0
    den = 0.0
    for k in all_keys:
        w = 1.5 if (k in source.broth_types or k in candidate.broth_types) else 1.0
        den += w
        if k in s_all and k in c_all:
            num += w
    return min(1.0, num / den) if den > 0.0 else None


def _score_category_context(source: RecipeProfile, candidate: RecipeProfile) -> float | None:
    num = 0.0
    den = 0.0
    if source.category_id is not None and candidate.category_id is not None:
        den += 0.50
        if source.category_id == candidate.category_id:
            num += 0.50

    den += 0.15
    if source.diet_type == candidate.diet_type:
        num += 0.15 if source.diet_type == "vegan" else 0.10

    s_occ = source.occasion_norm or _norm_vn_nfc(source.occasion)
    c_occ = candidate.occasion_norm or _norm_vn_nfc(candidate.occasion)
    if s_occ and c_occ:
        den += 0.15
        if s_occ == c_occ:
            num += 0.15

    s_diff = source.difficulty_norm or _norm_vn_nfc(source.difficulty)
    c_diff = candidate.difficulty_norm or _norm_vn_nfc(candidate.difficulty)
    if s_diff and c_diff:
        den += 0.10
        if s_diff == c_diff:
            num += 0.10

    if source.total_time > 0 and candidate.total_time > 0:
        den += 0.10
        max_t = max(source.total_time, candidate.total_time)
        if abs(source.total_time - candidate.total_time) <= max(20, 0.4 * max_t):
            num += 0.10

    if den <= 0.0:
        return None
    return min(1.0, num / den)


def _build_reasons(
    source: RecipeProfile,
    candidate: RecipeProfile,
    criteria_scores: dict[str, float | None],
    weights: dict[str, float],
) -> list[dict[str, str]]:
    candidates: list[tuple[float, str, str]] = []

    s_dish = criteria_scores.get("dish_family_name")
    if s_dish is not None and s_dish >= 0.35:
        if source.dish_family and source.dish_family == candidate.dish_family and source.dish_form == candidate.dish_form:
            label = _FAMILY_REASON_LABELS.get(source.dish_family, "Cùng dòng món ăn")
            code = "SAME_DISH_FAMILY"
        elif source.dish_form == "soup_noodle" and candidate.dish_form == "soup_noodle":
            label = "Cùng dòng món nước"
            code = "SIMILAR_DISH_TYPE"
        else:
            label = "Tên gọi và kiểu món tương đồng"
            code = "SIMILAR_DISH_TYPE"
        candidates.append((weights["dish_family_name"] * s_dish, code, label))

    s_ing = criteria_scores.get("core_ingredients")
    if s_ing is not None and s_ing >= 0.35:
        candidates.append((weights["core_ingredients"] * s_ing, "SIMILAR_CORE_INGREDIENTS", "Chung nguyên liệu chính"))

    s_method = criteria_scores.get("cooking_method")
    if s_method is not None and s_method >= 0.35:
        candidates.append((weights["cooking_method"] * s_method, "SIMILAR_COOKING_METHOD", "Cùng phương pháp chế biến"))

    s_broth = criteria_scores.get("broth_flavor")
    if s_broth is not None and s_broth >= 0.35:
        candidates.append((weights["broth_flavor"] * s_broth, "SIMILAR_BROTH_FLAVOR", "Hương vị / nước dùng tương đồng"))

    s_cat = criteria_scores.get("category_context")
    if s_cat is not None and s_cat >= 0.50:
        candidates.append((weights["category_context"] * s_cat, "SAME_CATEGORY_CONTEXT", "Cùng nhóm món phù hợp"))

    candidates.sort(key=lambda item: -item[0])
    reasons = [{"code": code, "label": label} for _, code, label in candidates[:2]]

    if not reasons:
        # Guarantee at least 1 reason for any recipe passing threshold
        fallback_map = (
            ("core_ingredients", "SIMILAR_CORE_INGREDIENTS", "Chung nguyên liệu chính"),
            ("dish_family_name", "SIMILAR_DISH_TYPE", "Kiểu món tương đồng"),
            ("cooking_method", "SIMILAR_COOKING_METHOD", "Cùng phương pháp chế biến"),
            ("broth_flavor", "SIMILAR_BROTH_FLAVOR", "Hương vị / nước dùng tương đồng"),
            ("category_context", "SAME_CATEGORY_CONTEXT", "Cùng nhóm món phù hợp"),
        )
        best_item: tuple[float, str, str] | None = None
        for key, code, label in fallback_map:
            val = criteria_scores.get(key)
            if val is not None and val > 0.0:
                contrib = weights[key] * val
                if best_item is None or contrib > best_item[0]:
                    best_item = (contrib, code, label)
        if best_item is not None:
            reasons.append({"code": best_item[1], "label": best_item[2]})
        else:
            reasons.append({"code": "SAME_CATEGORY_CONTEXT", "label": "Cùng nhóm món phù hợp"})

    return reasons[:2]


_CORPUS_LOCK = threading.RLock()
_CORPUS_CACHE: dict[str, Any] = {
    "expires_at": 0.0,
    "profiles": {},
    "idf_map": {},
    "synonyms_map": {},
}


def clear_related_caches(recipe_id: int | None = None) -> None:
    del recipe_id
    with _CORPUS_LOCK:
        _CORPUS_CACHE["expires_at"] = 0.0
        _CORPUS_CACHE["profiles"] = {}
        _CORPUS_CACHE["idf_map"] = {}
        _CORPUS_CACHE["synonyms_map"] = {}


register_cache_invalidation_hook("related_recipes", clear_related_caches)


class RelatedRecipeService:
    """Independent bilingual multi-criteria related recipes service."""

    def __init__(self, config: RelatedRecipeConfig | None = None) -> None:
        self.config = config or RelatedRecipeConfig()

    @staticmethod
    def build_synonym_equivalence_map(rows: Iterable[dict[str, Any]] | None) -> dict[str, str]:
        return build_synonym_equivalence_map(rows)

    def build_profile_from_data(
        self,
        raw_recipe: dict[str, Any],
        synonyms_map: dict[str, str] | None = None,
    ) -> RecipeProfile:
        syn_map = synonyms_map or {}
        prep_t = int(raw_recipe.get("prep_time") or raw_recipe.get("prepTime") or 0)
        cook_t = int(raw_recipe.get("cook_time") or raw_recipe.get("cookTime") or 0)
        total_t = int(raw_recipe.get("total_time") or raw_recipe.get("totalTime") or (prep_t + cook_t))

        en_primary = str(raw_recipe.get("en_primary") or raw_recipe.get("enPrimary") or "").strip()
        en_aliases_raw = raw_recipe.get("en_aliases") or raw_recipe.get("enAliases") or []
        if isinstance(en_aliases_raw, str):
            en_aliases = [en_aliases_raw]
        else:
            en_aliases = [str(x).strip() for x in en_aliases_raw if str(x or "").strip()]

        tags = _json_list(raw_recipe.get("tags") if "tags" in raw_recipe else raw_recipe.get("tags_json"))
        cat_raw = raw_recipe.get("category_id") if "category_id" in raw_recipe else raw_recipe.get("categoryId")
        category_id = int(cat_raw) if cat_raw is not None and str(cat_raw).strip() != "" else None

        profile = RecipeProfile(
            recipe_id=int(raw_recipe.get("recipe_id") or raw_recipe.get("id") or 0),
            status=str(raw_recipe.get("status") or "APPROVED").strip().upper(),
            title=str(raw_recipe.get("title") or "").strip(),
            description=str(raw_recipe.get("description") or "").strip(),
            image=str(raw_recipe.get("image") or raw_recipe.get("image_url") or "").strip(),
            slug=str(raw_recipe.get("slug") or "").strip(),
            category_id=category_id,
            category_name=str(raw_recipe.get("category_name") or raw_recipe.get("categoryName") or "").strip(),
            cuisine=str(raw_recipe.get("cuisine") or "Món Việt").strip(),
            prep_time=prep_t,
            cook_time=cook_t,
            total_time=total_t,
            servings=int(raw_recipe.get("servings") or 4),
            difficulty=str(raw_recipe.get("difficulty") or "").strip(),
            occasion=str(raw_recipe.get("occasion") or "").strip(),
            rating=float(raw_recipe.get("rating") or 0.0),
            review_count=int(raw_recipe.get("review_count") or raw_recipe.get("reviewCount") or 0),
            views=int(raw_recipe.get("views") or 0),
            is_featured=bool(raw_recipe.get("is_featured") if "is_featured" in raw_recipe else raw_recipe.get("isFeatured")),
            is_new=bool(raw_recipe.get("is_new") if "is_new" in raw_recipe else raw_recipe.get("isNew")),
            tags=tags,
            en_primary=en_primary,
            en_aliases=en_aliases,
            ingredients=list(raw_recipe.get("ingredients") or []),
            _computed=True,
        )
        return _populate_profile_features(profile, syn_map)

    def score_pair(
        self,
        source: RecipeProfile,
        candidate: RecipeProfile,
        idf_map: dict[str, float] | None = None,
        synonyms_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        syn_map = synonyms_map or {}
        if not source._computed:
            _populate_profile_features(source, syn_map)
        if not candidate._computed:
            _populate_profile_features(candidate, syn_map)

        idf = idf_map or {}
        weights = {
            "dish_family_name": float(self.config.weight_dish_family_name),
            "core_ingredients": float(self.config.weight_core_ingredients),
            "cooking_method": float(self.config.weight_cooking_method),
            "broth_flavor": float(self.config.weight_broth_flavor),
            "category_context": float(self.config.weight_category_context),
        }

        s_dish, form_aligned = _score_dish_family_and_name(source, candidate, syn_map)
        s_ing, idf_matches = _score_core_ingredients(
            source, candidate, idf, float(self.config.common_seasoning_weight)
        )
        s_method = _score_cooking_method(source, candidate)
        s_broth = _score_broth_flavor(source, candidate)
        s_cat = _score_category_context(source, candidate)

        criteria_scores: dict[str, float | None] = {
            "dish_family_name": s_dish,
            "core_ingredients": s_ing,
            "cooking_method": s_method,
            "broth_flavor": s_broth,
            "category_context": s_cat,
        }

        missing_fields: list[str] = []
        if not candidate.en_norm_list:
            missing_fields.append("en_translations")
        if s_ing is None:
            missing_fields.append("ingredients")
        if s_method is None:
            missing_fields.append("cooking_method")
        if s_broth is None:
            missing_fields.append("broth_flavor")
        if not str(candidate.occasion or "").strip():
            missing_fields.append("occasion")

        valid_weights: dict[str, float] = {}
        valid_weight_sum = 0.0
        weighted_sum = 0.0
        comparable_count = 0
        for key, val in criteria_scores.items():
            if val is not None:
                w = weights[key]
                valid_weights[key] = w
                valid_weight_sum += w
                weighted_sum += w * val
                comparable_count += 1

        if valid_weight_sum <= 0.0:
            total_score = 0.0
        else:
            total_score = max(0.0, min(100.0, 100.0 * weighted_sum / valid_weight_sum))

        # Fluke Guard: prevent pure category/context/time overlap from passing threshold
        if (s_dish is None or s_dish < 0.15) and (s_ing is None or s_ing < 0.15):
            total_score = min(total_score, 15.0)

        # Gentle diet mismatch penalty so non-vegan pho/noodle dishes outrank vegan variants for standard source
        if source.diet_type != candidate.diet_type:
            total_score *= 0.85

        total_score = round(total_score, 2)
        reasons = _build_reasons(source, candidate, criteria_scores, weights)

        sort_key = (
            total_score,
            comparable_count,
            round(valid_weight_sum, 4),
            round(s_ing or 0.0, 4),
            1 if form_aligned else 0,
            round(s_method or 0.0, 4),
            round(candidate.rating, 2),
            int(candidate.review_count or 0),
            int(candidate.views or 0),
            -int(candidate.recipe_id),
        )

        return {
            "total_score": total_score,
            "criteria_scores": {
                k: (round(v, 4) if v is not None else None) for k, v in criteria_scores.items()
            },
            "valid_weights": valid_weights,
            "valid_weight_sum": round(valid_weight_sum, 4),
            "comparable_criteria_count": comparable_count,
            "form_aligned": form_aligned,
            "idf_matches": idf_matches,
            "missing_fields": missing_fields,
            "reasons": reasons,
            "sort_key": sort_key,
        }

    def _load_approved_corpus(self) -> tuple[dict[int, RecipeProfile], dict[str, float], dict[str, str]]:
        now = time.monotonic()
        with _CORPUS_LOCK:
            if (
                _CORPUS_CACHE["profiles"]
                and now < float(_CORPUS_CACHE["expires_at"] or 0.0)
            ):
                return (
                    _CORPUS_CACHE["profiles"],
                    _CORPUS_CACHE["idf_map"],
                    _CORPUS_CACHE["synonyms_map"],
                )

        # Q1: All APPROVED recipes
        recipe_rows = fetch_all(
            "SELECT r.recipe_id, r.dish_id, r.category_id, c.name AS category_name, "
            "r.title, r.slug, r.description, r.image_url, r.cuisine, r.servings, "
            "r.prep_time, r.cook_time, r.difficulty, r.occasion, r.rating, r.review_count, "
            "r.views, r.is_featured, r.is_new, r.tags_json, r.status "
            "FROM recipes r "
            "LEFT JOIN categories c ON c.category_id = r.category_id "
            "WHERE r.status = %s",
            ("APPROVED",),
        )

        # Q2: Approved EN recipe translations
        trans_rows = fetch_all(
            "SELECT rt.recipe_id, rt.translated_name, rt.normalized_name, rt.is_primary "
            "FROM recipe_translations rt "
            "JOIN recipes r ON r.recipe_id = rt.recipe_id "
            "WHERE r.status = %s AND rt.language_code = %s "
            "AND rt.verification_status = %s AND rt.translated_name <> %s "
            "ORDER BY rt.is_primary DESC, rt.id ASC",
            ("APPROVED", "en", "Approved", ""),
        )
        en_primary_map: dict[int, str] = {}
        en_aliases_map: dict[int, list[str]] = {}
        for tr in trans_rows:
            rid = int(tr["recipe_id"])
            tname = str(tr.get("translated_name") or "").strip()
            if not tname:
                continue
            if int(tr.get("is_primary") or 0) == 1 and rid not in en_primary_map:
                en_primary_map[rid] = tname
            else:
                en_aliases_map.setdefault(rid, []).append(tname)

        # Q4: Approved EN ingredient translations
        ing_trans_rows = fetch_all(
            "SELECT ingredient_id, translated_name, normalized_name "
            "FROM ingredient_translations "
            "WHERE language_code = %s AND verification_status = %s AND translated_name <> %s "
            "ORDER BY is_primary DESC, id ASC",
            ("en", "Approved", ""),
        )
        ing_en_map: dict[int, list[str]] = {}
        for itr in ing_trans_rows:
            iid = int(itr["ingredient_id"])
            tname = str(itr.get("translated_name") or "").strip()
            if tname:
                ing_en_map.setdefault(iid, []).append(tname)

        # Q3: Recipe ingredients for APPROVED recipes
        ri_rows = fetch_all(
            "SELECT ri.recipe_id, ri.ingredient_id, ri.ingredient_name, "
            "i.ingredient_name AS canonical_ing_name, i.category AS ing_category "
            "FROM recipe_ingredients ri "
            "JOIN recipes r ON r.recipe_id = ri.recipe_id "
            "LEFT JOIN ingredients i ON i.ingredient_id = ri.ingredient_id "
            "WHERE r.status = %s "
            "ORDER BY ri.recipe_id, ri.sort_order, ri.id",
            ("APPROVED",),
        )
        recipe_ings_map: dict[int, list[dict[str, Any]]] = {}
        for ri in ri_rows:
            rid = int(ri["recipe_id"])
            iid_raw = ri.get("ingredient_id")
            iid = int(iid_raw) if iid_raw is not None else None
            recipe_ings_map.setdefault(rid, []).append({
                "ingredient_id": iid,
                "ingredient_name": ri.get("ingredient_name") or "",
                "canonical_ing_name": ri.get("canonical_ing_name") or "",
                "ing_category": ri.get("ing_category") or "",
                "en_names": ing_en_map.get(iid, []) if iid is not None else [],
            })

        # Q5: Chatbot synonyms
        syn_rows = fetch_all("SELECT canonical_term, variant_term FROM chatbot_synonyms")
        synonyms_map = self.build_synonym_equivalence_map(syn_rows)

        profiles: dict[int, RecipeProfile] = {}
        df_counts: dict[str, int] = {}
        for row in recipe_rows:
            rid = int(row["recipe_id"])
            raw_dict = dict(row)
            raw_dict["en_primary"] = en_primary_map.get(rid, "")
            raw_dict["en_aliases"] = en_aliases_map.get(rid, [])
            raw_dict["ingredients"] = recipe_ings_map.get(rid, [])
            prof = self.build_profile_from_data(raw_dict, synonyms_map)
            profiles[rid] = prof
            for key in prof.ingredient_entries.keys():
                df_counts[key] = df_counts.get(key, 0) + 1

        total_n = max(1, len(profiles))
        idf_map = {
            key: max(0.3, math.log((total_n + 1) / (df + 1)) + 0.5)
            for key, df in df_counts.items()
        }

        with _CORPUS_LOCK:
            _CORPUS_CACHE["expires_at"] = time.monotonic() + float(self.config.cache_ttl_seconds)
            _CORPUS_CACHE["profiles"] = profiles
            _CORPUS_CACHE["idf_map"] = idf_map
            _CORPUS_CACHE["synonyms_map"] = synonyms_map

        return profiles, idf_map, synonyms_map

    @staticmethod
    def _serialize_recipe(profile: RecipeProfile, reasons: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "id": int(profile.recipe_id),
            "title": profile.title,
            "slug": profile.slug,
            "description": profile.description,
            "image": profile.image,
            "categoryId": profile.category_id,
            "categoryName": profile.category_name,
            "cuisine": profile.cuisine or "Món Việt",
            "prepTime": int(profile.prep_time or 0),
            "cookTime": int(profile.cook_time or 0),
            "totalTime": int(profile.total_time or (int(profile.prep_time or 0) + int(profile.cook_time or 0))),
            "servings": int(profile.servings or 1),
            "difficulty": profile.difficulty or "Dễ",
            "rating": round(float(profile.rating or 0.0), 2),
            "reviewCount": int(profile.review_count or 0),
            "ratingCount": int(profile.review_count or 0),
            "views": int(profile.views or 0),
            "isFeatured": bool(profile.is_featured),
            "isNew": bool(profile.is_new),
            "occasion": profile.occasion or "",
            "status": "approved",
            "reasons": reasons,
        }

    def get_related_recipes(
        self,
        recipe_id: int,
        limit: int = 4,
        *,
        include_debug: bool = False,
    ) -> dict[str, Any] | None:
        if isinstance(recipe_id, bool) or not isinstance(recipe_id, int) or recipe_id < 1 or recipe_id > _INT32_MAX:
            return None
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 4:
            raise ValueError("limit must be an integer between 1 and 4.")

        # Direct parameterized status check so non-existent / non-APPROVED never disclose
        row = fetch_one(
            "SELECT recipe_id, status FROM recipes WHERE recipe_id = %s",
            (recipe_id,),
        )
        if not row or str(row.get("status") or "").upper() != "APPROVED":
            return None

        profiles, idf_map, synonyms_map = self._load_approved_corpus()
        source = profiles.get(recipe_id)
        if source is None:
            # In case a newly approved recipe wasn't in cached snapshot yet
            clear_related_caches()
            profiles, idf_map, synonyms_map = self._load_approved_corpus()
            source = profiles.get(recipe_id)
            if source is None or str(source.status).upper() != "APPROVED":
                return None

        scored: list[tuple[tuple[Any, ...], RecipeProfile, dict[str, Any]]] = []
        seen_ids: set[int] = {recipe_id}
        for cid, cand in profiles.items():
            if cid in seen_ids or str(cand.status).upper() != "APPROVED":
                continue
            seen_ids.add(cid)
            res = self.score_pair(source, cand, idf_map=idf_map, synonyms_map=synonyms_map)
            if float(res["total_score"]) >= float(self.config.min_score_threshold):
                scored.append((res["sort_key"], cand, res))

        scored.sort(key=lambda item: item[0], reverse=True)
        top = scored[:limit]

        items: list[dict[str, Any]] = []
        debug_items: list[dict[str, Any]] = []
        for _, cand, res in top:
            serialized = self._serialize_recipe(cand, res["reasons"])
            if include_debug:
                debug_info = {
                    "total_score": res["total_score"],
                    "criteria_scores": res["criteria_scores"],
                    "valid_weights": res["valid_weights"],
                    "valid_weight_sum": res["valid_weight_sum"],
                    "comparable_criteria_count": res["comparable_criteria_count"],
                    "form_aligned": res["form_aligned"],
                    "idf_matches": res["idf_matches"],
                    "missing_fields": res["missing_fields"],
                }
                serialized["debug"] = debug_info
                debug_items.append({"recipeId": cand.recipe_id, "title": cand.title, **debug_info})
            items.append(serialized)

        payload: dict[str, Any] = {
            "success": True,
            "recipeId": recipe_id,
            "limit": limit,
            "total": len(items),
            "recipes": items,
        }
        if include_debug:
            payload["debugSummary"] = {
                "sourceProfile": {
                    "recipeId": source.recipe_id,
                    "title": source.title,
                    "dishFamily": source.dish_family,
                    "dishForm": source.dish_form,
                    "dietType": source.diet_type,
                    "cookingMethods": sorted(source.cooking_methods),
                    "brothTypes": sorted(source.broth_types),
                    "flavorTags": sorted(source.flavor_tags),
                },
                "minScoreThreshold": self.config.min_score_threshold,
                "qualifiedCount": len(scored),
                "candidates": debug_items,
            }
        return payload
