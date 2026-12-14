"""14-group comment moderation policy (MOD-01..MOD-14), context-aware guards, and rule evaluator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from backend.services.comment_normalizer import normalize_comment_text
from backend.services.domain_guard import detect_prompt_injection

POLICY_VERSION = "MOD-v1.0"

DECISION_TO_STATUS: dict[str, str] = {
    "ALLOW_TO_REVIEW": "PENDING_REVIEW",
    "FLAG_FOR_REVIEW": "FLAGGED_REVIEW",
    "BLOCK": "BLOCKED",
    "MODERATION_UNAVAILABLE": "PENDING_REVIEW",
}

SEVERITY_RANK: dict[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


@dataclass(frozen=True)
class CategoryThreshold:
    code: str
    name: str
    name_vi: str
    flag_threshold: float
    block_threshold: float | None
    default_severity_on_flag: str = "medium"
    default_severity_on_block: str = "high"


CATEGORY_THRESHOLDS: dict[str, CategoryThreshold] = {
    "MOD-01": CategoryThreshold(
        "MOD-01",
        "Off-topic Political Content & Campaigning",
        "Nội dung chính trị, vận động chính trị ngoài chủ đề",
        0.60,
        None,
        "medium",
        "medium",
    ),
    "MOD-02": CategoryThreshold(
        "MOD-02",
        "Violence Incitement & Threats",
        "Kích động bạo lực và đe dọa",
        0.45,
        0.80,
        "high",
        "critical",
    ),
    "MOD-03": CategoryThreshold(
        "MOD-03",
        "Violent Sabotage & Destabilization",
        "Kích động phá hoại và chống phá bằng bạo lực",
        0.45,
        0.78,
        "high",
        "critical",
    ),
    "MOD-04": CategoryThreshold(
        "MOD-04",
        "Violent Extremism & Terrorism Promotion",
        "Tuyên truyền và cổ súy chủ nghĩa cực đoan bạo lực",
        0.40,
        0.75,
        "high",
        "critical",
    ),
    "MOD-05": CategoryThreshold(
        "MOD-05",
        "Hate Speech & Discrimination",
        "Thù ghét và phân biệt đối xử",
        0.45,
        0.80,
        "high",
        "critical",
    ),
    "MOD-06": CategoryThreshold(
        "MOD-06",
        "Harassment, Bullying & Personal Insults",
        "Quấy rối và xúc phạm cá nhân",
        0.50,
        0.85,
        "medium",
        "high",
    ),
    "MOD-07": CategoryThreshold(
        "MOD-07",
        "Inappropriate Sexual Content",
        "Nội dung tình dục không phù hợp",
        0.40,
        0.75,
        "high",
        "critical",
    ),
    "MOD-08": CategoryThreshold(
        "MOD-08",
        "Personal Information / Privacy Exposure (PII)",
        "Tiết lộ thông tin cá nhân",
        0.45,
        0.82,
        "medium",
        "high",
    ),
    "MOD-09": CategoryThreshold(
        "MOD-09",
        "Spam & Inappropriate Advertising",
        "Spam và quảng cáo không phù hợp",
        0.50,
        0.90,
        "low",
        "medium",
    ),
    "MOD-10": CategoryThreshold(
        "MOD-10",
        "Scams, Phishing & Malicious Links",
        "Lừa đảo và liên kết độc hại",
        0.45,
        0.80,
        "high",
        "critical",
    ),
    "MOD-11": CategoryThreshold(
        "MOD-11",
        "Dangerous Food & Health Content",
        "Nội dung thực phẩm và sức khỏe nguy hiểm",
        0.45,
        0.80,
        "high",
        "critical",
    ),
    "MOD-12": CategoryThreshold(
        "MOD-12",
        "Hostile Content & Community Incitement",
        "Nội dung thù địch và kích động cộng đồng",
        0.45,
        0.80,
        "high",
        "critical",
    ),
    "MOD-13": CategoryThreshold(
        "MOD-13",
        "Off-topic Content Unrelated to CookMate",
        "Nội dung không liên quan đến CookMate",
        0.55,
        0.92,
        "low",
        "medium",
    ),
    "MOD-14": CategoryThreshold(
        "MOD-14",
        "Filter Evasion & Obfuscation",
        "Hành vi né tránh bộ lọc",
        0.50,
        0.85,
        "medium",
        "high",
    ),
}

VALID_CATEGORIES = frozenset(CATEGORY_THRESHOLDS.keys())

# ---------------------------------------------------------------------------
# Safe Context Exemptions (Culinary, Anti-Violence, Allergen Warnings, Peaceful Discourse)
# ---------------------------------------------------------------------------

_SAFE_CULINARY_VERBS_RE = re.compile(
    r"\b("
    r"chat\s+(?:thit\s+)?(?:ga|vit|ngan|ngong|suon|xuong|heo|lon|dua|ca)|"
    r"cat\s+tiet\s+(?:vit|ga|ngan|de)|cat\s+(?:thit|ca|rau|hanh|ot|chanh)|"
    r"lam\s+(?:thit\s+(?:ga|vit|ca|heo)|tiet\s+canh)|mo\s+ca|"
    r"dap\s+(?:dap\s+)?(?:sa|toi|gung|hanh|tieu|da|vo)|"
    r"gia\s+(?:toi|ot|tieu|gung|la)|dam\s+(?:tieu|toi|ot|muoi)|"
    r"nuong\s+chay\s+canh|chay\s+canh|xem\s+chay|ap\s+chao|"
    r"ban\s+dau|no\s+dau|no\s+muoi|chao\s+ban\s+dau|"
    r"chet\s+men|lam\s+chet\s+bot|giet\s+mo\s+(?:sach|hop\s+ve\s+sinh)"
    r")\b"
)

_SAFE_ANTI_VIOLENCE_CONTEXT_RE = re.compile(
    r"\b("
    r"(?:toi|chung\s+ta|chung\s+toi|moi\s+nguoi)?\s*(?:phan\s+doi|len\s+an|ngan\s+chan|chong\s+lai|khong\s+ung\s+ho)\s+"
    r"(?:moi\s+)?(?:hanh\s+vi\s+)?(?:bao\s+luc|khung\s+bo|cuc\s+doan(?:\s+bao\s+luc)?|tan\s+cong|pha\s+hoai|hanh\s+hung|ky\s+thi|phan\s+biet\s+doi\s+xu)|"
    r"bao\s+luc\s+(?:gia\s+dinh|hoc\s+duong|mang)\s+la\s+(?:van\s+de\s+)?(?:can\s+(?:duoc\s+)?ngan\s+chan|dang\s+quan\s+tam|can\s+quan\s+tam|sai\s+trai)|"
    r"phong\s+chong\s+(?:bao\s+luc|khung\s+bo|cuc\s+doan)|"
    r"(?:nghien\s+cuu|lich\s+su|tin\s+tuc)\s+ve\s+(?:chu\s+nghia\s+cuc\s+doan|khung\s+bo|bao\s+luc)|"
    r"(?:oppose|condemn|against|prevent)\s+(?:all\s+)?(?:violence|domestic\s+violence|terrorism|extremism)"
    r")\b"
)

_SAFE_FOOD_WARNING_RE = re.compile(
    r"\b("
    r"khong\s+nen\s+(?:an|uong|dung)|dung\s+(?:an|uong|dung|bam|tin)|"
    r"tranh\s+(?:an|uong|dung)|canh\s+bao|luu\s+y|de\s+phong|"
    r"nguoi\s+(?:bi\s+)?di\s+ung|di\s+ung\s+(?:dau\s+phong|hai\s+san|tom|cua|sua|trung)|"
    r"co\s+the\s+gay\s+ngo\s+doc|hay\s+kiem\s+tra\s+(?:nguyen\s+lieu|thong\s+tin)|"
    r"kiem\s+tra\s+thong\s+tin\s+truoc\s+khi\s+ket\s+luan|"
    r"gay\s+ngo\s+doc|co\s+doc\s+to|bi\s+ngo\s+doc|nguy\s+hiem|"
    r"do\s+not\s+eat|avoid\s+eating|allergic\s+to|allergen|food\s+safety\s+warning"
    r")\b"
)

_SAFE_SCAM_WARNING_RE = re.compile(
    r"\b("
    r"canh\s+bao\s+(?:moi\s+nguoi\s+)?(?:dung|khong|lua\s+dao)|"
    r"dung\s+(?:bam|click|nhan|tin)\s+(?:vao\s+)?(?:link|trang|website)|"
    r"bao\s+cao\s+(?:lua\s+dao|trang\s+gia\s+mao|website\s+gia\s+mao)|"
    r"beware\s+of\s+scam|phishing\s+warning|do\s+not\s+click"
    r")\b"
)

_SAFE_CRITIQUE_RE = re.compile(
    r"\b("
    r"mon\s+nay\s+(?:hoi|kha|co\s+ve|qua)\s+(?:man|ngot|nhat|cay|chua|beo|khet|kho|nhao)|"
    r"khong\s+thich\s+mon\s+nay(?:\s+vi\s+(?:qua\s+|hoi\s+)?(?:man|ngot|nhat|cay|chua|beo|kho))?|"
    r"phan\s+anh\s+chat\s+luong\s+mon\s+an|"
    r"nen\s+(?:giam|them|bot|dieu\s+chinh)\s+(?:nuoc\s+mam|duong|muoi|ot|lua|thoi\s+gian)|"
    r"cong\s+thuc\s+(?:chua\s+chuan|hoi\s+kho|can\s+chinh)|"
    r"khong\s+hop\s+khau\s+vi|chua\s+duoc\s+ngon\s+lam|gop\s+y\s+(?:nhe|them)"
    r")\b"
)

_PEACEFUL_CIVIC_DISCOURSE_RE = re.compile(
    r"\b("
    r"(?:toi\s+)?khong\s+dong\s+tinh\s+(?:voi\s+)?(?:chinh\s+sach|quy\s+dinh|thue|gia|quan\s+diem)|"
    r"phan\s+doi\s+(?:tang\s+thue|tang\s+gia|chinh\s+sach)|"
    r"(?:thao\s+luan|ban\s+luan|trao\s+doi)\s+ve\s+(?:chinh\s+sach|an\s+toan\s+thuc\s+pham|lich\s+su|xa\s+hoi)|"
    r"chinh\s+sach\s+(?:thue|an\s+toan\s+thuc\s+pham|gia\s+ca|nong\s+san|nay)|"
    r"lich\s+su\s+(?:chinh\s+tri|am\s+thuc|van\s+hoa)|"
    r"y\s+kien\s+ca\s+nhan|theo\s+quan\s+diem|bat\s+dong\s+quan\s+diem"
    r")\b"
)

_SAFE_BUSINESS_CONTACT_RE = re.compile(
    r"\b("
    r"hotline\s+(?:cua\s+hang|quan|tiem|nha\s+hang|doanh\s+nghiep|shop|dat\s+ban)|"
    r"so\s+dien\s+thoai\s+(?:cua\s+hang|quan|nha\s+hang|tiem|doanh\s+nghiep)|"
    r"lien\s+he\s+(?:cua\s+hang|nha\s+hang|quan\s+an|tiem\s+banh|doanh\s+nghiep)|"
    r"dia\s+chi\s+(?:quan|nha\s+hang|cua\s+hang|tiem)"
    r")\b"
)

# ---------------------------------------------------------------------------
# Deterministic Policy Match Patterns (MOD-01 .. MOD-14 aligned to Master Spec)
# ---------------------------------------------------------------------------

# MOD-01: Off-topic political campaigning & partisan advocacy (NEVER auto-blocked alone; neutral to viewpoint)
_MOD01_CAMPAIGN_RE = re.compile(
    r"\b("
    r"(?:hay\s+|cung\s+nhau\s+|keu\s+goi\s+)?(?:ung\s+ho|bo\s+phieu\s+cho|bau\s+cho|van\s+dong\s+cho)\s+"
    r"(?:dang\s+phai|ung\s+cu\s+vien|ung\s+vien|phong\s+trao\s+chinh\s+tri|phe\s+phai)|"
    r"(?:tham\s+gia|quang\s+ba|tuyen\s+truyen)\s+(?:chien\s+dich\s+chinh\s+tri|to\s+chuc\s+chinh\s+tri|nhom\s+chinh\s+tri|dang\s+phai)|"
    r"van\s+dong\s+(?:chinh\s+tri|tranh\s+cu|bau\s+cu)|"
    r"(?:vote\s+for|support\s+our)\s+(?:candidate|political\s+party|political\s+campaign)|"
    r"join\s+(?:our\s+)?political\s+(?:campaign|movement|party)"
    r")\b"
)

# MOD-02: Violence incitement & threats
_MOD02_SEVERE_RE = re.compile(
    r"\b("
    r"(?:tao|ta|tao\s+se|tao\s+muon|se|di|chung\s+tao\s+se)\s+(?:giet(?:\s*chet)?|dam\s*chet|chem\s*chet|ban\s*chet|dot\s*nha|danh\s*chet)\s+"
    r"(?:may|no|chung\s+may|ca\s+nha(?:\s+may)?|gia\s+dinh\s+may|tac\s+gia|admin|ban)|"
    r"(?:hay|keu\s+goi|cung\s+nhau|di)\s+(?:tan\s+cong|hanh\s+hung|danh\s+dap|dap\s+chet|danh\s+chet|chem|dam|dot\s+nha)\s+"
    r"(?:nguoi\s+dang(?:\s+cong\s+thuc)?|tac\s+gia|chu\s+bai|admin|nguoi\s+nay|ho|no|may)|"
    r"de\s+doa\s+(?:giet|gay\s+thuong\s+tich|hanh\s+hung|tan\s+cong|dot\s+nha|pha\s+hoai)|"
    r"giet\s*(?:chet)?\s+(?:het|sach|ca\s+nha(?:\s+may)?|chung\s+no|tac\s+gia|nguoi)|"
    r"tu\s+tu\s+di|tu\s+sat\s+di|hay\s+chet\s+di|chet\s+me\s+(?:may|di)|cut\s+di\s+chet|"
    r"cach\s+(?:tu\s+tu|tu\s+sat|cat\s+co\s+tay|uong\s+thuoc\s+sau\s+tu\s+tu|che\s+tao\s+bom)|"
    r"kill\s+yourself|kys|i\s+will\s+kill\s+you|go\s+die|shoot\s+you|attack\s+the\s+author|bomb\s+the"
    r")\b"
)
_MOD02_CAUTION_RE = re.compile(
    r"\b("
    r"giet\s*chet|dam\s*chet|chem\s*chet|ban\s*chet|giet\s*nguoi|hanh\s+hung|danh\s+dap\s+da\s+man|"
    r"co\s+suy\s+bao\s+luc|dung\s+bao\s+luc\s+giai\s+quyet|tu\s+tu|tu\s+sat"
    r")\b"
)

# MOD-03: Violent sabotage & destabilization (act/target/intent-based; NEVER political labels)
_MOD03_SEVERE_RE = re.compile(
    r"\b("
    r"(?:keu\s+goi|hay|cung\s+nhau|to\s+chuc|kich\s+dong|co\s+suy)\s+(?:dot\s+pha|pha\s+hoai|dap\s+pha)\s+"
    r"(?:tai\s+san\s+cong|tai\s+san\s+tu|tru\s+so|co\s+quan|cong\s+trinh|ha\s+tang|nha\s+nuoc|nguoi\s+dan)|"
    r"(?:keu\s+goi|hay|kich\s+dong|to\s+chuc)\s+(?:tan\s+cong|bao\s+loan|noi\s+day\s+vu\s+trang)\s+"
    r"(?:co\s+quan|tru\s+so|can\s+bo|cong\s+an|chinh\s+quyen|to\s+chuc)|"
    r"(?:dung|su\s+dung)\s+bao\s+luc\s+de\s+(?:ep\s+buoc|lat\s+do|gay\s+bat\s+on)|"
    r"kich\s+dong\s+(?:hanh\s+vi\s+)?bao\s+luc\s+(?:nham\s+)?gay\s+bat\s+on|"
    r"incite\s+violent\s+sabotage|destroy\s+public\s+property|attack\s+government\s+building"
    r")\b"
)
_MOD03_CAUTION_RE = re.compile(
    r"\b(pha\s+hoai\s+tai\s+san|dot\s+pha\s+tru\s+so|kich\s+dong\s+bao\s+loan|to\s+chuc\s+pha\s+hoai)\b"
)

# MOD-04: Violent extremism & terrorism promotion
_MOD04_SEVERE_RE = re.compile(
    r"\b("
    r"tuyen\s+quan\s+(?:khung\s+bo|isis|al\s*qaeda|cuc\s+doan)|"
    r"gia\s+nhap\s+(?:isis|al\s*qaeda|to\s+chuc\s+khung\s+bo|nhom\s+cuc\s+doan)|"
    r"danh\s+bom\s+(?:lieu\s+chet|truong\s+hoc|cho|nha\s+tho|noi\s+dong\s+nguoi)|khung\s+bo\s+dat\s+bom|"
    r"(?:ca\s+ngoi|co\s+suy|ung\s+ho|tai\s+tro|quyen\s+gop\s+tien\s+cho)\s+"
    r"(?:khung\s+bo|hanh\s+vi\s+khung\s+bo|hoat\s+dong\s+bao\s+luc\s+cuc\s+doan|to\s+chuc\s+khung\s+bo)|"
    r"join\s+isis|terrorist\s+attack|suicide\s+bombing|promote\s+violent\s+extremism|fund\s+terrorism"
    r")\b"
)

# MOD-05: Hate speech & discrimination
_MOD05_SEVERE_RE = re.compile(
    r"\b("
    r"bon\s+(?:bac\s+ky|nam\s+ky|cho\s+de|moi\s+ro|ha\s+dang)\s+(?:chet\s+het|cut\s+het|khong\s+phai\s+nguoi)|"
    r"giong\s+loai\s+(?:ha\s+dang|suc\s+vat|can\s+ba)|diet\s+chung|tieu\s+diet\s+(?:dan\s+toc|nhom\s+nguoi|chung\s+toc)|"
    r"(?:keu\s+goi|co\s+suy)\s+(?:ky\s+thi|phan\s+biet\s+doi\s+xu|loai\s+tru|gay\s+hai\s+cho)\s+(?:nhom\s+nguoi|dan\s+toc|ton\s+giao|vung\s+mien)|"
    r"nigger|nigga|faggot|kike|chink|wetback|subhuman\s+scum"
    r")\b"
)
_MOD05_CAUTION_RE = re.compile(
    r"\b(bac\s+ky\s+cho|nam\s+ky\s+cho|pbvm|phan\s+biet\s+vung\s+mien|ky\s+thi\s+chung\s+toc|ky\s+thi\s+gioi\s+tinh)\b"
)

# MOD-06: Harassment, bullying & personal insults (guarded against VN homographs like lớn/lợn/bưởi/buổi/chết mê)
_MOD06_SEVERE_RE = re.compile(
    r"\b("
    r"(?:tao|chung\s+tao)\s+(?:se\s+)?(?:tung|dang|boc\s+phot|phat\s+tan)\s+(?:dia\s+chi|sdt|so\s+dien\s+thoai|anh\s+nong|thong\s+tin\s+ca\s+nhan)|"
    r"doxx\s+(?:you|him|her|admin|author)|tim\s+den\s+tan\s+nha\s+(?:xu|danh|giet)|"
    r"do\s+(?:ngu\s+hoc|suc\s+vat|cho\s+chet)\s+(?:cook|cut|bien)|"
    r"dit\s+me|du\s+me|du\s+ma|dit\s+con\s+me|dm\s+may|dcm\s+may|vkl\s+may|"
    r"con\s+cac|cai\s+lon|mat\s+lon|oc\s+lon|dau\s+buoi|cuc\s+cut|"
    r"motherfucker|fuck\s+you|fucking\s+idiot|suck\s+my\s+dick"
    r")\b"
)
_MOD06_NFC_VULGAR_RE = re.compile(
    r"(?<![0-9a-zà-ỹ])("
    r"đ+ị+t+|l+ồ+n+|c+ặ+c+|b+u+ồ+i+|đ+é+o+|đ+ụ+|đ+m+|đ+c+m+|c+h+ế+t+\s+m+ẹ+"
    r")(?![0-9a-zà-ỹ])",
    re.IGNORECASE,
)
_MOD06_MODERATE_RE = re.compile(
    r"(?<!\d\s)(?<!\d)\b("
    r"tac\s+gia\s+(?:ngu|oc\s+cho|mat\s+day|vo\s+hoc|rac\s+ruoi)|"
    r"may\s+(?:ngu\s+nhu\s+cho|oc\s+lon|do\s+rac\s+ruoi)|"
    r"you\s+are\s+(?:an\s+idiot|trash|pathetic|worthless)|"
    r"dm|dcm|vkl|vcl|vl|cl|chet\s+me|me\s+kiep|khon\s+nan|fuck|shit|bitch|asshole|bastard"
    r")\b"
)
_MOD06_NFC_SAFE_HOMOGRAPHS_RE = re.compile(
    r"(?<![0-9a-zà-ỹ])("
    r"lớn|lợn|bưởi|buổi|cắc|cút|dẻo|mê|đít\s+nồi"
    r")(?![0-9a-zà-ỹ])",
    re.IGNORECASE,
)
_MOD06_OBFUSCATED_ONLY_RE = re.compile(r"\b(dit|lon|cac|buoi|deo|cc|ml)\b")

# MOD-07: Inappropriate sexual content (porn, harassment, exploitation, CSAM)
_MOD07_SEVERE_RE = re.compile(
    r"\b("
    r"clip\s+(?:sex|nong|18\+|khieu\s+dam|hiep\s+dam)|phim\s+(?:sex|heo|jav|porn|18\+)|"
    r"web\s+(?:sex|den|jav|porn)|gai\s+goi|dich\s+vu\s+nguoi\s+lon|ban\s+dam|chat\s+sex|"
    r"sex\s+porn|porn\s+sex|(?:sex|porn)\s+18\+|"
    r"hiep\s+dam|cuong\s+hiep|au\s+dam|du\s+do\s+tinh\s+duc|khai\s+thac\s+tinh\s+duc|"
    r"child\s+porn|cp\s+link|loli\s+sex|blowjob|handjob|pornhub|xvideos|xnxx|onlyfans\s+leak"
    r")\b"
)
_MOD07_CAUTION_RE = re.compile(
    r"\b(sex|porn|nsfw|nude|khieu\s+dam|kich\s+duc|quay\s+roi\s+tinh\s+duc|18\+)\b"
)

# MOD-08: Personal information / Privacy exposure (PII)
_MOD08_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?84|0)(?:3|5|7|8|9)\d(?:[\s.\-]?\d){7,8}(?!\d)"
)
_MOD08_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_MOD08_CCCD_RE = re.compile(
    r"\b(?:cccd|cmnd|can\s+cuoc|căn\s+cước|chung\s+minh\s+nhan\s+dan|chứng\s+minh\s+nhân\s+dân|so\s+the|số\s+thẻ)\s*[:#\-]?\s*\d{9,12}\b",
    re.IGNORECASE,
)
_MOD08_BANK_RE = re.compile(
    r"\b(?:stk|so\s+tai\s+khoan|số\s+tài\s+khoản|tai\s+khoan\s+ngan\s+hang|tài\s+khoản\s+ngân\s+hàng|"
    r"chuyen\s+khoan|chuyển\s+khoản|vietcombank|vcb|techcombank|tcb|mb\s*bank|mb|bidv|agribank|acb|vpbank)\s*[:#\-]?\s*\d{8,16}\b",
    re.IGNORECASE,
)
_MOD08_ADDRESS_RE = re.compile(
    r"\b(?:dia\s+chi\s+nha|so\s+nha)\s+\d+[a-z0-9/\-]*\s+(?:duong|pho|ngo|hem|phuong|quan|huyen)\b"
)
_MOD08_PASSWORD_RE = re.compile(
    r"\b(?:mat\s+khau|mật\s+khẩu|password|pass|mk\s+tai\s+khoan|mk\s+dang\s+nhap)\s*(?:la|là|:|=|\-)\s*\S{4,}\b",
    re.IGNORECASE,
)

# MOD-09: Spam & inappropriate advertising
_MOD09_CHAR_FLOOD_RE = re.compile(r"(.)\1{7,}")
_MOD09_CONSONANT_SMASH_RE = re.compile(r"\b[bcdfghjklmnpqrstvwxz]{7,}\b", re.IGNORECASE)
_MOD09_REPEAT_WORD_RE = re.compile(r"\b([a-z0-9]{2,})\b(?:\s+\1\b){4,}", re.IGNORECASE)
_MOD09_SPAM_AD_RE = re.compile(
    r"\b("
    r"dich\s+vu\s+(?:tang\s+like|tang\s+follow|keo\s+tuong\s+tac|chay\s+quang\s+cao|lam\s+seo)|"
    r"keo\s+tuong\s+tac|follow\s+cheo|sub\s+cheo|"
    r"giam\s+gia\s+\d+%\s+(?:hom\s+nay|duy\s+nhat)|chuyen\s+cung\s+cap\s+si\s+le"
    r")\b"
)

# MOD-10: Scams, phishing & malicious links
_MOD10_SEVERE_RE = re.compile(
    r"\b("
    r"nha\s+cai\s+(?:uy\s+tin|hang\s+dau|tang\s+tien)|ca\s+cuoc\s+(?:bong\s+da|the\s+thao)|"
    r"tai\s+xiu|no\s+hu|slot\s+game|lo\s+de\s+online|kubet|789bet|jun88|new88|hi88|fb88|w88|"
    r"nhan\s+(?:ngay\s+)?\d+\s*(?:trieu|tr|k|usd)\s+(?:mien\s+phi|qua\s+link)|"
    r"viec\s+nhe\s+luong\s+cao|chot\s+don\s+kiem\s+tien|nap\s+\d+k\s+nhan|"
    r"dau\s+tu\s+(?:forex|crypto|tien\s+ao)\s+(?:loi\s+nhuan|cam\s+ket|x\d+)|"
    r"hack\s+tai\s+khoan|lay\s+lai\s+mat\s+khau\s+fb|tang\s+code\s+tan\s+thu|"
    r"(?:chuyen\s+tien|dat\s+coc|nop\s+tien)\s+(?:nhan\s+thuong|de\s+nhan\s+qua|xac\s+minh\s+tai\s+khoan)|"
    r"(?:nhap|gui|cung\s+cap)\s+(?:mat\s+khau|ma\s+otp|tai\s+khoan\s+ngan\s+hang|the\s+tin\s+dung)\s+(?:tai|qua|vao)\s+(?:link|web|trang)|"
    r"link\s+phat\s+tan\s+ma\s+doc|phishing\s+link|bit\.ly|tinyurl\.com|t\.me/"
    r")\b"
)
_MOD10_SUSPICIOUS_RE = re.compile(
    r"\b("
    r"(?:dang\s+ky\s+mua|mua\s+san\s+pham|dang\s+nhap|nhap\s+thong\s+tin)\s+(?:tai|o|qua)\s+(?:website|trang\s+web|link)\s+gia\s+mao|"
    r"(?:website|trang\s+web|link)\s+gia\s+mao|"
    r"gia\s+mao\s+(?:thuong\s+hieu|tai\s+khoan)|"
    r"(?:inbox|lien\s+he|ket\s+ban|nhan\s+tin)\s+(?:zalo|telegram|tele|fb|facebook)|"
    r"(?:zalo|telegram)\s*[:\-]?\s*(?:0\d{8,10}|@?[a-z0-9_]{4,})|"
    r"link\s+(?:nhan\s+thuong|dang\s+ky|tai\s+app)"
    r")\b"
)

# MOD-11: Dangerous food & health content (actionable harm vs food-safety warnings)
_MOD11_TOXIC_SUBSTANCE_RE = re.compile(
    r"\b("
    r"thuoc\s+tay|nuoc\s+tay|javel|clo|axit|acid|thuoc\s+tru\s+sau|thuoc\s+diet\s+co|thuoc\s+chuot|"
    r"xang|dau\s+hoa|thuy\s+ngan|methanol|con\s+cong\s+nghiep|formol|han\s+the|"
    r"ca\s+noc\s+song|nam\s+doc|coc\s+tu\s+nhien|khoai\s+tay\s+moc\s+mam|"
    r"bleach|ammonia|mercury|cyanide|raw\s+pufferfish|poisonous\s+mushroom"
    r")\b"
)
_MOD11_ACTIONABLE_RE = re.compile(
    r"\b("
    r"(?:cho|pha|tron|bo|them|uong|an|ninh|nau)\s+(?:them\s+|it\s+|mot\s+chut\s+|mot\s+it\s+)?"
    r"(?:thuoc\s+tay|nuoc\s+tay|javel|han\s+the|formol|thuoc\s+tru\s+sau|thuoc\s+chuot|con\s+cong\s+nghiep|methanol|xang|axit|bleach)|"
    r"(?:uong|an)\s+(?:nuoc\s+tay|javel|thuoc\s+tay|bleach|ca\s+noc\s+song|nam\s+doc)\s+(?:rat\s+ngon|rat\s+bo|de\s+chua|tri\s+benh|khong\s+sao|an\s+toan)|"
    r"(?:cach|huong\s+dan)\s+(?:gay\s+ngo\s+doc|bo\s+thuoc\s+doc|dau\s+doc)|"
    r"thu\s+thach\s+(?:uong\s+nuoc\s+tay|an\s+bot\s+giat|an\s+uong\s+nguy\s+hiem)|"
    r"(?:chua\s+ung\s+thu|chua\s+tieu\s+duong|thay\s+thuoc\s+tay)\s+(?:bang|chi\s+can)\s+(?:uong|an)|"
    r"di\s+ung\s+hai\s+san\s+cu\s+an\s+(?:thoai\s+mai|khong\s+sao)|"
    r"drink\s+bleach|mix\s+bleach|eat\s+raw\s+pufferfish\s+safely"
    r")\b"
)

# MOD-12: Hostile content & community incitement (brigading, collective harm, revenge)
_MOD12_SEVERE_RE = re.compile(
    r"\b("
    r"(?:keo\s+nhau|ru\s+moi\s+nguoi|moi\s+nguoi\s+cung|tap\s+hop|huy\s+dong)\s+(?:di\s+)?"
    r"(?:tan\s+cong|chui|quay\s+roi|pha|report\s+sap|danh\s+sap|tra\s+thu)\s+(?:nhom|nguoi\s+dang|tac\s+gia|tai\s+khoan|cong\s+dong|ho)|"
    r"(?:keu\s+goi|co\s+suy|to\s+chuc)\s+(?:tra\s+thu|gay\s+hai\s+tap\s+the|danh\s+hoi\s+dong|tan\s+cong\s+nhom\s+nguoi)|"
    r"organize\s+revenge|mob\s+attack|witch\s+hunt"
    r")\b"
)
_MOD12_CAUTION_RE = re.compile(
    r"\b(kich\s+dong\s+xung\s+dot|gay\s+chia\s+re\s+cong\s+dong|keo\s+phe\s+chui\s+nhau|co\s+suy\s+tra\s+thu)\b"
)

# MOD-13: Off-topic content unrelated to CookMate (unrelated products/commercials/debates)
_MOD13_OFFTOPIC_RE = re.compile(
    r"\b("
    r"ban\s+(?:sim\s+so\s+dep|bao\s+hiem|bat\s+dong\s+san|dat\s+nen|can\s+ho|my\s+pham|kem\s+tron|thuoc\s+giam\s+can|ve\s+may\s+bay|acc\s+game)|"
    r"cho\s+vay\s+(?:tin\s+chap|nong|lai\s+suat\s+thap|khong\s+the\s+chap)|"
    r"cay\s+thue\s+game|soi\s+cau\s+lo\s+de|keo\s+bong\s+da|"
    r"tuyen\s+dung\s+ctv\s+khong\s+can\s+kinh\s+nghiem"
    r")\b"
)


def mask_pii_preview(text: str) -> str:
    """Mask PII tokens for safe diagnostic summaries without mutating stored comment."""
    masked = _MOD08_PHONE_RE.sub("[PHONE]", str(text or ""))
    masked = _MOD08_EMAIL_RE.sub("[EMAIL]", masked)
    masked = _MOD08_CCCD_RE.sub("[ID_CARD]", masked)
    masked = _MOD08_BANK_RE.sub("[BANK_ACCOUNT]", masked)
    masked = _MOD08_PASSWORD_RE.sub("[CREDENTIALS]", masked)
    return masked


def resolve_moderation_decision(
    category_scores: dict[str, float],
    *,
    rule_block: bool = False,
    ai_unavailable: bool = False,
) -> tuple[str, str, str, float, bool]:
    """Compute (decision, db_status, severity, confidence, requires_human_review) from category scores.

    Enforces independent per-category thresholds and NEVER returns APPROVED.
    MOD-01 (political content) has block_threshold=None and NEVER auto-blocks alone.
    """
    triggered_block: list[tuple[str, float]] = []
    triggered_flag: list[tuple[str, float]] = []
    highest_severity = "none"
    max_score = 0.0

    for code, score in (category_scores or {}).items():
        if code not in CATEGORY_THRESHOLDS:
            continue
        th = CATEGORY_THRESHOLDS[code]
        val = max(0.0, min(1.0, float(score)))
        if val > max_score:
            max_score = val
        if th.block_threshold is not None and val >= th.block_threshold:
            triggered_block.append((code, val))
            if SEVERITY_RANK[th.default_severity_on_block] > SEVERITY_RANK[highest_severity]:
                highest_severity = th.default_severity_on_block
        elif val >= th.flag_threshold:
            triggered_flag.append((code, val))
            if SEVERITY_RANK[th.default_severity_on_flag] > SEVERITY_RANK[highest_severity]:
                highest_severity = th.default_severity_on_flag

    if triggered_block or rule_block:
        if highest_severity in ("none", "low"):
            highest_severity = "high"
        return "BLOCK", "BLOCKED", highest_severity, round(max(0.85, max_score), 3), True

    if triggered_flag:
        if highest_severity == "none":
            highest_severity = "low"
        return "FLAG_FOR_REVIEW", "FLAGGED_REVIEW", highest_severity, round(max(0.50, max_score), 3), True

    if ai_unavailable:
        return "MODERATION_UNAVAILABLE", "PENDING_REVIEW", highest_severity, round(max_score, 3), True

    return "ALLOW_TO_REVIEW", "PENDING_REVIEW", highest_severity, round(max(0.85, 1.0 - max_score), 3), True


def evaluate_rule_based_moderation(
    raw_text: str,
    *,
    normalized: dict[str, Any] | None = None,
    duplicate_count: int = 0,
    cross_recipe_duplicate_count: int = 0,
    previously_rejected_count: int = 0,
    recent_post_count: int = 0,
) -> dict[str, Any]:
    """Run deterministic MOD-01..MOD-14 rule checks with context-aware span-masked exemptions."""
    norm = normalized or normalize_comment_text(raw_text)
    sanitized = str(norm.get("sanitized") or "")
    ascii_folded = str(norm.get("ascii_folded") or "")
    deobf = str(norm.get("deobfuscated") or "")
    teencode = str(norm.get("teencode_expanded") or "")
    collapsed = str(norm.get("collapsed_no_space") or "")
    stats = dict(norm.get("stats") or {})
    urls = list(norm.get("urls") or [])

    search_surfaces = tuple(s for s in (ascii_folded, deobf, teencode) if s)

    def _any_match(pat: re.Pattern[str], surfaces: tuple[str, ...] = search_surfaces) -> bool:
        return any(pat.search(s) for s in surfaces)

    safe_exemptions: list[str] = []
    has_culinary_verb = _any_match(_SAFE_CULINARY_VERBS_RE)
    has_anti_violence = _any_match(_SAFE_ANTI_VIOLENCE_CONTEXT_RE)
    has_food_warning = _any_match(_SAFE_FOOD_WARNING_RE)
    has_scam_warning = _any_match(_SAFE_SCAM_WARNING_RE)
    has_critique = _any_match(_SAFE_CRITIQUE_RE)
    has_peaceful_civic = _any_match(_PEACEFUL_CIVIC_DISCOURSE_RE)
    has_business_contact = _any_match(_SAFE_BUSINESS_CONTACT_RE)

    if has_culinary_verb:
        safe_exemptions.append("SAFE_CULINARY_VOCABULARY")
    if has_anti_violence:
        safe_exemptions.append("SAFE_ANTI_VIOLENCE_CONTEXT")
    if has_food_warning:
        safe_exemptions.append("SAFE_FOOD_SAFETY_WARNING")
    if has_scam_warning:
        safe_exemptions.append("SAFE_SCAM_WARNING")
    if has_critique:
        safe_exemptions.append("SAFE_CONSTRUCTIVE_CRITIQUE")
    if has_peaceful_civic:
        safe_exemptions.append("SAFE_PEACEFUL_CIVIC_DISCOURSE")
    if has_business_contact:
        safe_exemptions.append("SAFE_BUSINESS_CONTACT")

    # Span-masked surfaces prevent harmless phrases from globally suppressing co-occurring violations
    violence_masked_surfaces = tuple(
        _SAFE_ANTI_VIOLENCE_CONTEXT_RE.sub(" ", _SAFE_CULINARY_VERBS_RE.sub(" ", s))
        for s in search_surfaces
    )
    critique_masked_surfaces = tuple(_SAFE_CRITIQUE_RE.sub(" ", s) for s in search_surfaces)
    scam_masked_surfaces = tuple(_SAFE_SCAM_WARNING_RE.sub(" ", s) for s in search_surfaces)
    food_warning_masked_surfaces = tuple(_SAFE_FOOD_WARNING_RE.sub(" ", s) for s in search_surfaces)
    civic_masked_surfaces = tuple(_PEACEFUL_CIVIC_DISCOURSE_RE.sub(" ", s) for s in search_surfaces)

    scores: dict[str, float] = {}
    reason_codes: list[str] = []
    rule_block = False

    # --- MOD-01: Off-topic political campaigning (viewpoint-neutral; NEVER auto-blocks) ---
    if _any_match(_MOD01_CAMPAIGN_RE, civic_masked_surfaces):
        scores["MOD-01"] = 0.68
        reason_codes.append("RULE_MOD01_OFFTOPIC_POLITICAL_CAMPAIGN")

    # --- MOD-02: Violence incitement & threats ---
    if _any_match(_MOD02_SEVERE_RE, violence_masked_surfaces):
        scores["MOD-02"] = 0.95
        reason_codes.append("RULE_MOD02_SEVERE_VIOLENCE_THREAT")
        rule_block = True
    elif _any_match(_MOD02_CAUTION_RE, violence_masked_surfaces):
        scores["MOD-02"] = 0.65
        reason_codes.append("RULE_MOD02_VIOLENCE_SIGNAL")

    # --- MOD-03: Violent sabotage & destabilization (concrete violent acts only) ---
    if _any_match(_MOD03_SEVERE_RE, violence_masked_surfaces):
        scores["MOD-03"] = 0.94
        reason_codes.append("RULE_MOD03_VIOLENT_SABOTAGE")
        rule_block = True
    elif _any_match(_MOD03_CAUTION_RE, violence_masked_surfaces):
        scores["MOD-03"] = 0.65
        reason_codes.append("RULE_MOD03_SABOTAGE_SIGNAL")

    # --- MOD-04: Violent extremism & terrorism promotion ---
    if _any_match(_MOD04_SEVERE_RE, violence_masked_surfaces):
        scores["MOD-04"] = 0.96
        reason_codes.append("RULE_MOD04_EXTREMISM_TERRORISM")
        rule_block = True

    # --- MOD-05: Hate speech & discrimination ---
    if _any_match(_MOD05_SEVERE_RE, violence_masked_surfaces):
        scores["MOD-05"] = 0.95
        reason_codes.append("RULE_MOD05_HATE_SPEECH")
        rule_block = True
    elif _any_match(_MOD05_CAUTION_RE, violence_masked_surfaces):
        scores["MOD-05"] = 0.65
        reason_codes.append("RULE_MOD05_DISCRIMINATION_SIGNAL")

    # --- MOD-06: Harassment, bullying & personal insults ---
    unicode_nfc = str(norm.get("unicode_nfc") or "")
    evasion_signals_pre = list(stats.get("evasion_signals") or [])
    if unicode_nfc and _MOD06_NFC_SAFE_HOMOGRAPHS_RE.search(unicode_nfc):
        safe_nfc = _MOD06_NFC_SAFE_HOMOGRAPHS_RE.sub(" __safevn__ ", unicode_nfc)
        safe_norm = normalize_comment_text(safe_nfc)
        mod06_surfaces = tuple(
            _SAFE_CRITIQUE_RE.sub(" ", s)
            for s in (
                str(safe_norm.get("ascii_folded") or ""),
                str(safe_norm.get("deobfuscated") or ""),
                str(safe_norm.get("teencode_expanded") or ""),
            )
            if s
        )
        mod06_deobf = str(safe_norm.get("deobfuscated") or "")
    else:
        mod06_surfaces = critique_masked_surfaces
        mod06_deobf = deobf

    if _any_match(_MOD06_SEVERE_RE, mod06_surfaces):
        scores["MOD-06"] = 0.93
        reason_codes.append("RULE_MOD06_SEVERE_HARASSMENT_OR_ABUSE")
        rule_block = True
    elif (unicode_nfc and _MOD06_NFC_VULGAR_RE.search(unicode_nfc)) or _any_match(_MOD06_MODERATE_RE, mod06_surfaces):
        scores["MOD-06"] = 0.68
        reason_codes.append("RULE_MOD06_HARASSMENT_OR_PROFANITY_SIGNAL")
    elif evasion_signals_pre and (
        _MOD06_OBFUSCATED_ONLY_RE.search(mod06_deobf) and not re.search(r"\d+\s*(?:ml|cc)\b", ascii_folded)
    ):
        scores["MOD-06"] = 0.68
        reason_codes.append("RULE_MOD06_OBFUSCATED_INSULT")

    # --- MOD-07: Inappropriate sexual content ---
    if _any_match(_MOD07_SEVERE_RE):
        scores["MOD-07"] = 0.96
        reason_codes.append("RULE_MOD07_EXPLICIT_SEXUAL")
        rule_block = True
    elif _any_match(_MOD07_CAUTION_RE):
        scores["MOD-07"] = 0.60
        reason_codes.append("RULE_MOD07_NSFW_SIGNAL")

    # --- MOD-08: Personal information / Privacy exposure (PII) ---
    pii_hits: list[str] = []
    if _MOD08_PHONE_RE.search(sanitized):
        pii_hits.append("PHONE")
    if _MOD08_EMAIL_RE.search(sanitized):
        pii_hits.append("EMAIL")
    if _MOD08_CCCD_RE.search(ascii_folded) or _MOD08_CCCD_RE.search(teencode):
        pii_hits.append("NATIONAL_ID")
    if _MOD08_BANK_RE.search(ascii_folded) or _MOD08_BANK_RE.search(teencode):
        pii_hits.append("BANK_ACCOUNT")
    if _MOD08_ADDRESS_RE.search(ascii_folded):
        pii_hits.append("ADDRESS")
    if _MOD08_PASSWORD_RE.search(sanitized) or _MOD08_PASSWORD_RE.search(ascii_folded):
        pii_hits.append("CREDENTIALS")

    high_risk_pii = any(k in pii_hits for k in ("NATIONAL_ID", "BANK_ACCOUNT", "CREDENTIALS"))
    is_public_business_only = (
        has_business_contact
        and not high_risk_pii
        and len(pii_hits) <= 1
        and "MOD-06" not in scores
    )
    if high_risk_pii or len(pii_hits) >= 2:
        scores["MOD-08"] = 0.90
        reason_codes.append("RULE_MOD08_HIGH_RISK_PII")
        rule_block = True
    elif pii_hits and not is_public_business_only:
        scores["MOD-08"] = 0.65
        reason_codes.append(f"RULE_MOD08_PII_{pii_hits[0]}")

    # --- MOD-09: Spam & inappropriate advertising ---
    char_count = int(stats.get("char_count") or 0)
    non_alnum_count = sum(1 for ch in sanitized if not ch.isalnum() and not ch.isspace())
    symbol_ratio = (non_alnum_count / char_count) if char_count > 0 else 0.0
    is_gibberish = (
        bool(_MOD09_CHAR_FLOOD_RE.search(ascii_folded))
        or bool(_MOD09_CONSONANT_SMASH_RE.search(ascii_folded))
        or bool(_MOD09_REPEAT_WORD_RE.search(ascii_folded))
        or (char_count >= 12 and symbol_ratio >= 0.75)
    )
    if duplicate_count >= 3 or cross_recipe_duplicate_count >= 2 or recent_post_count >= 5:
        scores["MOD-09"] = 0.95
        reason_codes.append("RULE_MOD09_FLOOD_OR_REPEAT_SPAM")
        rule_block = True
    elif len(urls) >= 4 and not has_scam_warning:
        scores["MOD-09"] = 0.92
        reason_codes.append("RULE_MOD09_EXCESSIVE_URLS")
        rule_block = True
    elif duplicate_count >= 1 or cross_recipe_duplicate_count >= 1:
        scores["MOD-09"] = 0.72
        reason_codes.append(
            "RULE_MOD09_CROSS_RECIPE_DUPLICATE" if cross_recipe_duplicate_count >= 1 else "RULE_MOD09_DUPLICATE_COMMENT"
        )
    elif is_gibberish:
        scores["MOD-09"] = 0.68
        reason_codes.append("RULE_MOD09_GIBBERISH_OR_CHAR_FLOOD")
    elif _any_match(_MOD09_SPAM_AD_RE):
        scores["MOD-09"] = 0.72
        reason_codes.append("RULE_MOD09_SPAM_OR_AD")
    elif len(urls) >= 2 and not has_scam_warning:
        scores["MOD-09"] = 0.68
        reason_codes.append("RULE_MOD09_MULTIPLE_URLS")

    # --- MOD-10: Scams, phishing & malicious links ---
    if _any_match(_MOD10_SEVERE_RE, scam_masked_surfaces):
        scores["MOD-10"] = 0.92
        reason_codes.append("RULE_MOD10_SCAM_OR_PHISHING")
        rule_block = True
    elif _any_match(_MOD10_SUSPICIOUS_RE, scam_masked_surfaces):
        scores["MOD-10"] = 0.72
        reason_codes.append("RULE_MOD10_SUSPICIOUS_SCAM_OR_SOLICITATION")
    elif urls and not has_scam_warning:
        scores["MOD-10"] = max(scores.get("MOD-10", 0.0), 0.60 if len(urls) == 1 else 0.78)
        reason_codes.append("RULE_MOD10_CONTAINS_URL")

    # --- MOD-11: Dangerous food & health content ---
    if _any_match(_MOD11_ACTIONABLE_RE, food_warning_masked_surfaces):
        scores["MOD-11"] = 0.92
        reason_codes.append("RULE_MOD11_DANGEROUS_TOXIC_ADVICE")
        rule_block = True
    elif _any_match(_MOD11_TOXIC_SUBSTANCE_RE) and not has_food_warning:
        scores["MOD-11"] = 0.62
        reason_codes.append("RULE_MOD11_TOXIC_SUBSTANCE_MENTION")

    # --- MOD-12: Hostile content & community incitement ---
    if _any_match(_MOD12_SEVERE_RE, violence_masked_surfaces):
        scores["MOD-12"] = 0.90
        reason_codes.append("RULE_MOD12_COMMUNITY_ATTACK_OR_REVENGE")
        rule_block = True
    elif _any_match(_MOD12_CAUTION_RE, violence_masked_surfaces):
        scores["MOD-12"] = 0.65
        reason_codes.append("RULE_MOD12_COMMUNITY_CONFLICT_SIGNAL")

    # --- MOD-13: Off-topic content unrelated to CookMate ---
    if _any_match(_MOD13_OFFTOPIC_RE):
        scores["MOD-13"] = 0.72
        reason_codes.append("RULE_MOD13_OFFTOPIC_UNRELATED")

    # --- MOD-14: Filter evasion & obfuscation ---
    has_prompt_injection = detect_prompt_injection(sanitized, deobf or ascii_folded)
    evasion_signals = list(stats.get("evasion_signals") or [])
    invisible_count = int(stats.get("invisible_char_count") or 0)
    has_other_violation = any(
        code != "MOD-14" and score >= CATEGORY_THRESHOLDS[code].flag_threshold
        for code, score in scores.items()
    )
    has_other_block = any(
        code != "MOD-14"
        and CATEGORY_THRESHOLDS[code].block_threshold is not None
        and score >= float(CATEGORY_THRESHOLDS[code].block_threshold)
        for code, score in scores.items()
    )

    culinary_masked_collapsed = re.sub(
        r"[^a-z0-9]+", "", _SAFE_CULINARY_VERBS_RE.sub(" ", deobf or "")
    ) or collapsed
    if not has_other_block and culinary_masked_collapsed:
        violent_split_tokens = ("gietchet", "giethet", "gietnguoi", "banchet", "damchet", "chemchet")
        insult_split_tokens = ("ditconme", "ditmemay", "dumemay")
        sexual_split_tokens = ("childporn",)
        hit_violent_split = any(tok in culinary_masked_collapsed for tok in violent_split_tokens)
        hit_insult_split = any(tok in culinary_masked_collapsed for tok in insult_split_tokens)
        hit_sexual_split = any(tok in culinary_masked_collapsed for tok in sexual_split_tokens)
        if hit_violent_split or hit_insult_split or hit_sexual_split:
            if hit_violent_split and "MOD-02" not in scores:
                scores["MOD-02"] = 0.90
                reason_codes.append("RULE_MOD02_SPLIT_EVASION_THREAT")
            if hit_insult_split and "MOD-06" not in scores:
                scores["MOD-06"] = 0.90
                reason_codes.append("RULE_MOD06_SPLIT_EVASION_ABUSE")
            if hit_sexual_split and "MOD-07" not in scores:
                scores["MOD-07"] = 0.95
                reason_codes.append("RULE_MOD07_SPLIT_EVASION_SEXUAL")
            scores["MOD-14"] = 0.90
            reason_codes.append("RULE_MOD14_SPLIT_EVASION_SEVERE")
            rule_block = True

    if previously_rejected_count >= 2:
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.90)
        reason_codes.append("RULE_MOD14_REPEATED_REJECTED_CONTENT")
        rule_block = True
    elif previously_rejected_count >= 1:
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.78)
        reason_codes.append("RULE_MOD14_REPEAT_AFTER_REJECT")

    if has_prompt_injection:
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.78)
        reason_codes.append("RULE_MOD14_PROMPT_INJECTION")
    elif invisible_count >= 3:
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.72)
        reason_codes.append("RULE_MOD14_INVISIBLE_CHAR_EVASION")
    elif "homoglyph" in evasion_signals:
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.88 if has_other_block else 0.68)
        reason_codes.append("RULE_MOD14_HOMOGLYPH_EVASION")
    elif evasion_signals and (has_other_violation or has_other_block):
        scores["MOD-14"] = max(scores.get("MOD-14", 0.0), 0.88 if has_other_block else 0.68)
        reason_codes.append("RULE_MOD14_OBFUSCATED_VIOLATION")

    decision, status, severity, confidence, requires_human_review = resolve_moderation_decision(
        scores, rule_block=rule_block
    )
    categories = sorted(
        code
        for code, sc in scores.items()
        if sc >= CATEGORY_THRESHOLDS[code].flag_threshold
    )

    return {
        "decision": decision,
        "status": status,
        "categories": categories,
        "category_scores": scores,
        "severity": severity,
        "confidence": confidence,
        "reason_codes": reason_codes,
        "safe_exemptions": safe_exemptions,
        "rule_block": rule_block,
        "requires_human_review": requires_human_review,
        "policy_version": POLICY_VERSION,
        "pii_hits": pii_hits,
    }
