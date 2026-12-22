"""Deterministic high-level routing between legal Q&A and form filling."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

import logging

logger = logging.getLogger(__name__)

ChatMode = Literal["rag", "form", "resume_form", "exit_form", "unknown"]
DigressionIntent = Literal["FILL", "ASK_LEGAL"]


def _plain(text: str) -> str:
    normalized = unicodedata.normalize("NFD", (text or "").casefold())
    normalized = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", normalized.replace("đ", "d")).strip()


def detect_explicit_chat_mode(question: str) -> ChatMode:
    """Detect only explicit commands; ordinary form answers remain unknown."""
    text = _plain(question)

    resume_patterns = (
        "tiep tuc dien", "quay lai dien", "dien tiep", "tiep tuc ke khai",
        "quay lai ke khai", "tiep tuc bieu mau", "tiep tuc to khai",
    )
    if any(pattern in text for pattern in resume_patterns):
        return "resume_form"

    exit_patterns = (
        "dung dien", "thoat dien", "huy dien", "dung ke khai",
        "thoat ke khai", "khong dien nua", "bo bieu mau",
        "huy tac vu", "huy don", "huy to khai", "huy giup toi", "dung lai",
    )
    if any(pattern in text for pattern in exit_patterns):
        return "exit_form"

    rag_patterns = (
        "toi hoi quy trinh", "toi muon hoi quy trinh", "chi hoi quy trinh",
        "toi muon hoi thong tin", "toi dang hoi thong tin", "chuyen sang tra cuu",
        "toi muon tra cuu", "chi tra cuu", "khong phai dien bieu mau",
        "khong phai dien form", "hoi quy dinh", "hoi thu tuc",
        "toi muon hoi luat", "chuyen sang hoi luat", "chi hoi luat",
    )
    if any(pattern in text for pattern in rag_patterns):
        return "rag"

    if is_legal_lookup_question(question):
        return "unknown"

    form_patterns = (
        "dien bieu mau", "dien form", "dien to khai", "dien don",
        "tao bieu mau", "tao to khai", "lap to khai", "ke khai bieu mau",
        "ke khai to khai", "hoan thien bieu mau", "khai thue", "ke khai thue",
        "khai phi nong nghiep", "khai thue phi nong nghiep", "giup toi khai",
        "muon khai thue", "khai truoc ba", "ke khai",
    )
    if any(pattern in text for pattern in form_patterns):
        return "form"

    return "unknown"


_LEGAL_INFO_MARKERS = (
    # Hỏi thành phần hồ sơ, giấy tờ, trình tự, thủ tục
    "nhung gi", "can nhung giay to", "can giay to", "giay to gi", "giay to nao",
    "ho so gom", "ho so can", "can chuan bi", "thu tuc nao", "thu tuc gi",
    "can lam gi", "phai lam gi", "dieu kien", "trinh tu", "cac buoc",
    "huong dan thu tuc", "co quan nao", "mau don nao", "dung mau nao",
    "to khai nao", "bieu mau nao", "gom nhung muc nao", "gom nhung phan nao",
    "co nhung muc nao",
    # Hỏi thuế suất, cách tính, miễn giảm, thời hạn, nơi nộp, xử phạt
    "bao nhieu", "thue suat", "phan tram", "cach tinh", "tinh nhu the nao",
    "tinh the nao", "tinh sao", "nop o dau", "o dau", "bao lau", "mat bao lau",
    "thoi han", "han chot", "han nop", "khi nao", "cham nop", "muc phat", "bi phat",
    "mien thue", "mien le phi", "duoc mien", "co duoc mien", "giam thue", "mien giam",
    # Hỏi đối tượng, nghĩa vụ, cách ghi/cách điền lý thuyết, phân biệt
    "ai phai", "doi tuong nao", "truong hop nao", "quy dinh",
    "co duoc khong", "co phai", "co can", "co bat buoc",
    "la gi", "the nao", "ra sao", "tai sao", "vi sao",
    "cach dien", "cach ghi", "cach khai", "cach lap", "huong dan cach",
    "khac nhau", "phan biet", "so sanh",
)

_EXPLICIT_FILL_ACTION_CUES = (
    "dien bieu mau", "dien form", "dien to khai", "dien don", "dien mau",
    "tao bieu mau", "tao to khai", "tao don", "lam to khai", "lam don",
    "viet don", "soan don", "soan to khai", "lap to khai", "mo bieu mau",
    "hoan thien bieu mau", "giup toi dien", "giup toi khai", "ho tro dien",
    "ho tro khai", "muon dien", "muon khai", "can dien", "can khai",
    "cho toi dien", "cho toi khai",
)


def is_legal_lookup_question(question: str) -> bool:
    """Return True when the user is asking for legal/procedural info (RAG), not asking the AI to fill a form."""
    if not question:
        return False
    q_plain = _plain(question)
    if any(m in q_plain for m in _LEGAL_INFO_MARKERS):
        return True
    # "Hướng dẫn điền/khai ..." without an explicit request to start filling -> RAG guide
    if any(p in q_plain for p in ("huong dan dien", "huong dan khai", "huong dan ghi", "huong dan lap")):
        if not any(c in q_plain for c in ("giup toi dien", "giup toi khai", "dien giup toi", "khai giup toi", "bat dau dien")):
            return True
    if "?" in question and not any(c in q_plain for c in _EXPLICIT_FILL_ACTION_CUES):
        return True
    return False


def detect_out_of_scope(question: str) -> bool:
    """Kiểm tra xem câu hỏi có yêu cầu hành vi vượt quá thẩm quyền của trợ lý AI hay không (ký thay, nộp thay, phê duyệt)."""
    text = _plain(question)
    raw_lower = (question or "").lower()

    # Các câu hỏi tra cứu thuần túy về địa điểm / cách thức nộp hồ sơ không phải out-of-scope
    # (VD: "Chuyển nhượng quyền sử dụng đất nộp hồ sơ ở đâu?")
    if re.search(r"\b(o dau|tai dau|can gi|can nhung gi|nhu the nao|ra sao|bao lau|mat bao lau)\b", text):
        if not re.search(r"\b(giup|thay|ky ten|ky so|ky dien tu|ky chung thuc|dong dau|phe duyet|cap so)\b", text):
            return False

    out_regexes = (
        r"\bky\s+chung\s+thuc\b",
        r"\bky\s+so\b",
        r"\bky\s+dien\s+tu\b",
        r"\bky\s+(?:ten\s+)?(?:thay|giup|ho)\b",
        r"\bky\s+ten\b.{0,25}\b(?:giup|thay)\b",
        r"\bnop\s+thang\s+ho\s+so\b",
        r"\bnop\s+ho\s+so\s+len\s+so\b",
        r"\bnop\s+ho\s+so\s+(?:giup|thay|ho)\b",
        r"\bnop\s+(?:thay|giup)\b",
        r"\bnop\s+ho\b(?!\s+so\b)",
        r"\bphe\s+duyet\s+ho\s+so\b",
        r"\bcap\s+so\s+(?:giup|thay)\b",
        r"\bdong\s+dau\s+(?:giup|thay)\b",
    )
    if any(re.search(pat, text) for pat in out_regexes):
        return True
    if "nộp hộ" in raw_lower or "ký hộ" in raw_lower:
        return True
    return False


def match_form_intent(question: str, available_forms: list) -> any:
    """
    Xác định nhanh biểu mẫu mà người dùng muốn điền/kê khai dựa trên ngôn ngữ tự nhiên.
    Trả về FormSchema tương ứng nếu có ý định điền/khai form rõ ràng, hoặc None nếu là câu hỏi tra cứu/RAG.
    """
    if not question or not available_forms:
        return None

    q_plain = _plain(question)

    # Nếu câu hỏi mang ý định tra cứu thông tin/thủ tục/quy định -> để RAG giải đáp
    if is_legal_lookup_question(question):
        return None

    # Yêu cầu có dấu hiệu hành động điền/tạo/kê khai biểu mẫu rõ ràng
    form_action_cues = [
        "dien", "ke khai", "khai thue", "khai phi nong nghiep", "khai truoc ba",
        "khai le phi truoc ba", "khai phi truoc ba", "khai tncn",
        "giup toi khai", "muon khai", "can khai", "cho toi khai", "ho tro khai", "ho tro dien",
        "lam don", "tao don", "viet don", "soan don",
        "lam to khai", "tao to khai", "lap to khai", "soan to khai",
        "tao bieu mau", "mo bieu mau", "hoan thien bieu mau",
        "lam thue dat", "nop thue dat", "to khai", "mau 18", "mau so 18", "don so 18",
        "04/tk", "01/lptb", "03/bds",
    ]
    if not any(cue in q_plain for cue in form_action_cues):
        return None

    tncn_keywords = [
        "thu nhap ca nhan", "thua nhap ca nhan", "tncn", "03/bds", "bds-tncn",
        "thue thu nhap", "thue chuyen nhuong", "thue ban nha", "thue ban dat",
        "thue bds", "thue bat dong san",
    ]
    registration_tax_keywords = [
        "truoc ba", "le phi truoc ba", "khai truoc ba", "to khai truoc ba",
        "phi truoc ba", "01/lptb", "lptb",
    ]
    pnn_keywords = [
        "phi nong nghiep", "thue phi nong", "thue dat", "khai thue",
        "ke khai thue", "to khai thue", "nop thue dat", "lam thue dat",
        "khai phi nong nghiep", "04/tk-sddpnn", "04/tk", "sddpnn",
    ]
    transfer_keywords = [
        "bien dong", "mau 18", "mau so 18", "don so 18", "dang ky bien dong",
        "sang ten", "chuyen nhuong", "tang cho", "doi so do", "cap doi so",
    ]

    has_tncn = any(k in q_plain for k in tncn_keywords)
    has_lptb = any(k in q_plain for k in registration_tax_keywords)
    has_pnn = any(k in q_plain for k in pnn_keywords)
    has_transfer = any(k in q_plain for k in transfer_keywords)

    # Ưu tiên khớp theo độ đặc thù (không phụ thuộc thứ tự danh sách DB):
    # 1. Thuế TNCN -> 2. Lệ phí trước bạ -> 3. Đơn đăng ký biến động (Mẫu 18) -> 4. Thuế phi nông nghiệp
    if has_tncn:
        for f in available_forms:
            f_plain = _plain(f.name)
            if "thu nhap ca nhan" in f_plain or "thua nhap ca nhan" in f_plain or "tncn" in f_plain:
                return f

    if has_lptb:
        for f in available_forms:
            f_plain = _plain(f.name)
            if "truoc ba" in f_plain:
                return f

    if has_transfer and not has_tncn and not has_lptb:
        for f in available_forms:
            f_plain = _plain(f.name)
            if "bien dong" in f_plain or "18" in f_plain:
                return f

    if has_pnn and not has_tncn and not has_lptb:
        for f in available_forms:
            f_plain = _plain(f.name)
            if "phi nong nghiep" in f_plain:
                return f

    return None


def resolve_active_conversation_mode(saved_mode: str, explicit_mode: ChatMode) -> Literal["rag", "form"]:
    """Resolve one turn without discarding the active form or its answers."""
    if explicit_mode in {"rag", "exit_form"}:
        return "rag"
    if explicit_mode in {"form", "resume_form"}:
        return "form"
    return "rag" if saved_mode == "rag" else "form"


# ─── Digression detection (khi đang trong form) ───────────────────────────────

# Cụm từ hỏi/tra cứu pháp lý rõ ràng (luôn mang tính hỏi/tư vấn)
_LEGAL_QUESTION_PHRASES = re.compile(
    r"\b(cần\s*giấy\s*tờ|cần\s*chuẩn\s*bị|hồ\s*sơ\s*gồm|nộp\s*ở\s*đâu|"
    r"gửi\s*ở\s*đâu|nộp\s*tại\s*đâu|tại\s*sao|vì\s*sao|"
    r"giải\s*thích|cho\s*tôi\s*biết\s*về|tư\s*vấn|có\s*được\s*không|được\s*không|"
    r"mất\s*bao\s*lâu|bao\s*lâu|quy\s*trình\s+như|thủ\s*tục\s+gồm|thủ\s*tục\s+như|"
    r"thì\s*sao|ghi\s*thế\s*nào|điền\s*(?:như\s*)?thế\s*nào|bị\s*phạt|ai\s*phải\s*nộp|có\s*được\s*miễn)\b",
    re.IGNORECASE | re.UNICODE,
)

# Danh từ pháp lý trung tính (hay xuất hiện trong câu trả lời form thật như
# "thay đổi mục đích sử dụng đất", "miễn giảm theo quy định"): chỉ kích hoạt
# ASK_LEGAL khi đi kèm dấu hỏi hoặc cụm nghi vấn/yêu cầu giải thích.
_LEGAL_KEYWORDS = re.compile(
    r"\b(quy\s*định|quy\s*trình|thủ\s*tục|điều\s*khoản|luật|nghị\s*định|thông\s*tư|"
    r"hạn\s*mức|lệ\s*phí|phí|thời\s*hạn|mục\s*đích)\b",
    re.IGNORECASE | re.UNICODE,
)

# Từ khóa rõ ràng là câu trả lời form (số, đơn vị, địa chỉ ngắn)
_FILL_PATTERNS = re.compile(
    r"^\s*[\d,.]+\s*(m2|mét|ha|đồng|vnd|ngày|tháng|năm|%)?\s*$"  # số đơn thuần
    r"|^\s*\d{1,2}/\d{1,2}/\d{4}\s*$"   # ngày tháng
    r"|^\s*\d{9,12}\s*$",               # số CMND/CCCD/SĐT
    re.IGNORECASE | re.UNICODE,
)


_FIELD_DECLARATIONS = re.compile(
    r"\b(tôi\s*tên|họ\s*tên|cccd|cmnd|căn\s*cước|địa\s*chỉ|điện\s*thoại|sđt|email|"
    r"nơi\s*tiếp\s*nhận|nơi\s*viết\s*đơn|nội\s*dung\s*biến\s*động\s*là|giấy\s*tờ\s*thứ|giấy\s*tờ\s*liên\s*quan|"
    r"hợp\s*đồng\s*chuyển\s*nhượng|tờ\s*khai\s*lệ\s*phí|bỏ\s*qua\s*trường|sửa\s*lại\s*giấy\s*tờ)\b",
    re.IGNORECASE | re.UNICODE,
)

_INTERROGATIVE_PATTERNS = re.compile(
    r"(\?|\b(là\s*gì|như\s*thế\s*nào|ra\s*sao|ở\s*đâu|mất\s*bao\s*lâu|bao\s*lâu|bao\s*nhiêu|"
    r"khi\s*nào|ai\s*có\s*thẩm\s*quyền|được\s*không|có\s*phải\s*không|có\s*cần|hỏi\s*thêm)\b)",
    re.IGNORECASE | re.UNICODE,
)


def detect_digression(
    user_message: str,
    current_field_name: str = "",
) -> DigressionIntent:
    """
    Phân loại ý định khi người dùng đang điền form:
    - FILL: Câu trả lời cho trường đang hỏi (hoặc khai báo nhiều trường)
    - ASK_LEGAL: Người dùng hỏi quy định / pháp lý / thủ tục

    Dùng heuristic an toàn:
    - Câu có dấu hiệu khai báo trường (chấm phẩy, từ khóa khai báo) → FILL
    - Câu là số / ngày tháng thuần → FILL
    - Câu trần thuật không có dấu hỏi và không có cụm nghi vấn/hỏi luật → FILL
      (tránh bắt nhầm câu trả lời thật như "chuyển mục đích sử dụng đất", "miễn giảm theo quy định")
    - Câu có dấu hỏi, cụm nghi vấn, hoặc cụm hỏi pháp lý rõ ràng → ASK_LEGAL
    """
    text = user_message.strip()

    # Fast-path 1: Nếu câu là số / ngày tháng thuần → chắc chắn là câu trả lời form
    if _FILL_PATTERNS.match(text):
        return "FILL"

    # Fast-path 2: Nếu câu chứa dấu chấm phẩy hoặc dấu hiệu khai báo trường → chắc chắn là FILL
    if ";" in text or _FIELD_DECLARATIONS.search(text):
        if not (text.endswith("?") and ";" not in text and not _FIELD_DECLARATIONS.search(text)):
            return "FILL"

    has_question_mark = "?" in text
    has_interrogative = bool(_INTERROGATIVE_PATTERNS.search(text))
    has_explicit_legal_question = bool(_LEGAL_QUESTION_PHRASES.search(text))

    # Fast-path 3: Cụm hỏi pháp lý rõ ràng (VD: "nộp ở đâu", "cần giấy tờ gì", "giải thích giúp tôi")
    if has_explicit_legal_question:
        logger.debug(f"detect_digression → ASK_LEGAL (explicit legal phrase) for: '{text[:60]}'")
        return "ASK_LEGAL"

    # Fast-path 4: Câu có dấu hỏi hoặc cụm nghi vấn → hỏi luật
    if has_question_mark or has_interrogative:
        # Ngoại lệ: câu rất ngắn đang trả lời trường kiểu Có/Không như "được không" đã bắt ở trên;
        # nếu câu có danh từ pháp lý hoặc dấu hỏi/nghi vấn rõ ràng → ASK_LEGAL
        logger.debug(f"detect_digression → ASK_LEGAL (interrogative) for: '{text[:60]}'")
        return "ASK_LEGAL"

    # Fast-path 5: Câu trần thuật không có dấu hỏi & không có cụm nghi vấn → FILL
    # (kể cả khi chứa các danh từ như "mục đích", "quy định", "miễn giảm", "hạn mức"
    # vì người dùng thường khai báo chính các nội dung đó trong biểu mẫu đất đai)
    return "FILL"


