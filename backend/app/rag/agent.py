"""
TerraLegalAI — Form Filling Agent
Handles extracting form fields from conversation history using LLM structured outputs.
"""
import logging
import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

from backend.app.core.config import settings
from backend.app.core.form_flow import (
    get_missing_fields,
    order_fields,
    get_composite_group_members,
    build_composite_group_question,
    is_internal_group_label,
)
from backend.app.core.intent_router import detect_digression

logger = logging.getLogger(__name__)


# ─── Patterns nhận diện trường TỰ ĐỘNG ĐIỀN (không hỏi người dùng) ────────────
import unicodedata


# ─── Patterns nhận diện trường TỰ ĐỘNG ĐIỀN (không hỏi người dùng) ────────────
# Patterns dùng ký tự không dấu để tương thích với mọi cách nhập tên trường
# Sử dụng normalized (NFD stripped) tên trường trước khi match
_AUTO_FILL_NAME_PATTERNS_NORMALIZED: List[str] = [
    r"noi\s*nhan",          # Nơi nhận
    r"tinh.*noi\s*viet",    # Tỉnh (Nơi viết)
    r"noi\s*viet",          # Nơi viết
    r"^ngay$",              # Ngày
    r"^thang$",             # Tháng
    r"^nam$",               # Năm
    r"thoi\s*han",          # Thời hạn
    r"le\s*phi",            # Lệ phí
    r"co\s*quan\s*tiep\s*nhan",          # Cơ quan tiếp nhận
    r"co\s*quan\s*co\s*tham\s*quyen",   # Cơ quan có thẩm quyền
    r"can\s*cu\s*phap\s*ly",            # Căn cứ pháp lý
]

_AUTO_FILL_RE = re.compile(
    "|".join(f"(?:{p})" for p in _AUTO_FILL_NAME_PATTERNS_NORMALIZED),
    re.IGNORECASE,
)


def _normalize_no_diacritic(text: str) -> str:
    """Chuyển chuỗi Unicode có dấu thành không dấu, lowercase (gồm cả đ → d)."""
    nfd = unicodedata.normalize("NFD", text)
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").replace("đ", "d").replace("Đ", "d").lower()


def is_auto_fill_field(field: Dict[str, Any]) -> bool:
    """
    Trả về True nếu trường này nên được tự động điền (không hỏi người dùng).
    Kiểm tra theo 2 cách:
      1. Có cờ is_auto_fill=True
      2. Mô tả chứa tag [TU_DONG_DIEN]
      3. Tên trường (sau khi normalize bỏ dấu) khớp với danh sách pattern
    """
    # Form mới luôn lưu value_source. Giá trị explicit này phải ưu tiên hơn
    # heuristic cũ theo tên (ví dụ "Ngày cấp" không được tự nhiên bị coi là
    # ngày tự động nếu admin đã chọn "Người dùng nhập").
    source = field.get("value_source")
    if source in {"ai_document", "current_date", "formula"}:
        return True
    if source == "user_input":
        return False
    if field.get("is_auto_fill"):
        return True
    description = field.get("description", "")
    if "[TU_DONG_DIEN]" in description:
        return True
    field_name = field.get("name", field.get("key", ""))
    normalized = _normalize_no_diacritic(field_name)
    return bool(_AUTO_FILL_RE.search(normalized))


# ─── Validator chất lượng dữ liệu inline ──────────────────────────────────────

# Từ khóa gợi ý người dùng đã nhầm — nhập tên tài liệu thay vì thông tin cá nhân
_DOC_KEYWORDS = re.compile(
    r"\b(bản\s*sao|cccd|cmnd|sổ\s*đỏ|giấy\s*chứng\s*nhận|hộ\s*khẩu|hợp\s*đồng|biên\s*lai|chứng\s*từ|tờ\s*khai)\b",
    re.IGNORECASE | re.UNICODE,
)

_PHONE_RE = re.compile(r"^(0|\+84)[0-9]{8,10}$")

_CCCD_RE = re.compile(r"^\d{12}$")

_CCCD_PREFIX_RE = re.compile(
    r"^(?:căn\s*cước(?:\s*công\s*dân)?|cccd|cmnd|số\s*định\s*danh)\s*(?:số)?\s*[:=]?\s*",
    re.IGNORECASE | re.UNICODE,
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_cccd_field(field_name: str) -> bool:
    """Nhận diện trường nhập số CCCD / giấy tờ nhân thân (loại trừ ngày cấp, nơi cấp)."""
    name = (field_name or "").lower()
    if any(ex in name for ex in ("ngày cấp", "nơi cấp", "cơ quan cấp", "loại giấy tờ")):
        return False
    return any(kw in name for kw in ("cccd", "căn cước", "giấy tờ nhân thân", "số định danh", "cmnd"))


def _clean_cccd_value(value: str) -> str:
    stripped = _CCCD_PREFIX_RE.sub("", (value or "").strip())
    return re.sub(r"[\s.\-]", "", stripped)


_CHOICE_SYNONYMS = {
    "cccd": "can cuoc cong dan cccd cmnd",
    "cmnd": "chung minh nhan dan cmnd cccd",
    "can cuoc": "can cuoc cong dan cccd",
    "mst": "ma so thue mst",
    "gcn": "giay chung nhan so do gcn",
    "so do": "giay chung nhan so do gcn",
    "sdt": "so dien thoai sdt",
}


def _resolve_choice_option(field: Dict[str, Any], value: str) -> Optional[str]:
    """Match a natural user answer to a unique canonical option for choice fields."""
    raw_options = [str(opt).strip() for opt in (field.get("options") or []) if str(opt).strip()]
    if not raw_options or not value:
        return None

    val_cf = value.strip().casefold()
    # 1. Exact casefold match
    for opt in raw_options:
        if opt.casefold() == val_cf:
            return opt

    val_plain = re.sub(r"\s+", " ", _normalize_no_diacritic(value).replace("đ", "d")).strip()
    opt_plains = [
        (opt, re.sub(r"\s+", " ", _normalize_no_diacritic(opt).replace("đ", "d")).strip())
        for opt in raw_options
    ]

    # 2. Accent-insensitive exact match
    for opt, opt_p in opt_plains:
        if opt_p == val_plain:
            return opt

    # 3. Numeric choice ("1", "phương án 1", "chọn 2", "cách 1")
    m_idx = re.fullmatch(r"(?:phuong\s*an|lua\s*chon|chon|cach|so|muc)?\s*(\d+)", val_plain)
    if m_idx:
        idx = int(m_idx.group(1))
        if 1 <= idx <= len(raw_options):
            return raw_options[idx - 1]

    # 4. Unique substring / abbreviation / token-overlap match
    # Strip parenthetical hints like "(trường hợp cá nhân chưa có MST)" from the
    # primary option label so "MST" matches "Mã số thuế..." instead of CCCD!
    expanded = val_plain
    for abbr, expansion in _CHOICE_SYNONYMS.items():
        if re.search(rf"\b{re.escape(abbr)}\b", val_plain):
            expanded = f"{expanded} {expansion}"

    stop_words = {
        "toi", "dung", "chon", "la", "co", "khai", "bao", "cung", "cap",
        "thong", "tin", "so", "loai", "phuong", "an", "cua", "va", "hoac",
        "ca", "gi", "khong", "chua", "nguoi", "truong", "hop", "nhan",
    }
    val_tokens = {tok for tok in re.findall(r"[a-z0-9]+", expanded) if len(tok) >= 2 and tok not in stop_words}

    opt_cores = [
        (opt, re.sub(r"\s+", " ", re.sub(r"\([^)]*\)", " ", opt_p)).strip() or opt_p)
        for opt, opt_p in opt_plains
    ]

    # Check direct substring containment on primary (non-parenthetical) label first
    sub_matches = [
        opt for opt, opt_core in opt_cores
        if (len(val_plain) >= 2 and (val_plain in opt_core or opt_core in val_plain))
    ]
    if len(sub_matches) == 1:
        return sub_matches[0]

    if val_tokens:
        scored = []
        for opt, opt_core in opt_cores:
            opt_tokens = {tok for tok in re.findall(r"[a-z0-9]+", opt_core) if len(tok) >= 2 and tok not in stop_words}
            overlap = len(val_tokens & opt_tokens)
            if overlap > 0:
                scored.append((overlap, opt))
        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            if len(scored) == 1 or scored[0][0] > scored[1][0]:
                return scored[0][1]

    return None


def quick_validate_value(field: Dict[str, Any], value: str) -> bool:
    """
    Kiểm tra nhanh xem `value` có phù hợp với loại trường `field` không.
    Trả về True = hợp lệ, False = có vẻ sai.
    Chỉ validate các trường cá nhân rõ ràng, không validate trường auto-fill.
    """
    if not value or value == "__SKIPPED__":
        return True  # rỗng/bỏ qua → để flow xử lý riêng

    name = field.get("name", "").lower()
    field_type = field.get("type", "string")

    # Trường "địa chỉ": không được là tên tài liệu
    if "địa chỉ" in name:
        if _DOC_KEYWORDS.search(value):
            return False

    # Trường "CCCD" / "giấy tờ nhân thân": bắt buộc đúng 12 chữ số
    if _is_cccd_field(name):
        cleaned = _clean_cccd_value(value)
        if not _CCCD_RE.match(cleaned):
            return False

    # Trường "số điện thoại": phải là dãy số đúng định dạng (cho phép dấu chấm/gạch/khoảng trắng)
    if "điện thoại" in name or "phone" in name:
        cleaned = re.sub(r"[\s.\-]", "", value)
        if not _PHONE_RE.match(cleaned):
            return False

    # Trường "email" / "hộp điện tử"
    if "email" in name or "hộp điện tử" in name or "thư điện tử" in name:
        if "@" in value and not _EMAIL_RE.match(value):
            return False

    # Trường "họ và tên": không được là tên tài liệu
    if "họ" in name and "tên" in name:
        if _DOC_KEYWORDS.search(value):
            return False

    # Trường kiểu boolean / checkbox: chỉ chấp nhận các giá trị có/không tương đương
    if field_type in ("boolean", "checkbox"):
        normalized = value.lower().strip()
        BOOL_OK = {
            "có", "co", "yes", "true", "1", "x", "☑", "đúng", "dung", "đúng rồi", "dung roi",
            "rồi", "roi", "r", "được", "duoc", "đc", "dc", "ok", "vâng", "vang",
            "dạ", "da", "dạ có", "da co", "phải", "phai", "đồng ý", "dong y", "uh", "ừ",
            "không", "khong", "no", "false", "0", "☐", "sai", "chưa", "chua", "ko", "k",
            "kh", "khg", "hk", "kg", "kô", "khoog", "khôg", "hông", "hong",
            "không có", "khong co", "ko có", "ko co", "k có", "k co", "chưa có", "chua co",
        }
        if normalized not in BOOL_OK:
            return False

    # Trường kiểu digit_group: chỉ chấp nhận chuỗi số (có thể có dấu chấm, gạch ngang)
    if field_type == "digit_group":
        cleaned = re.sub(r"[\s.\-/]", "", value)
        if cleaned and not cleaned.isdigit():
            return False

    if field_type == "choice":
        options = [str(option).strip() for option in field.get("options", []) if str(option).strip()]
        if options and _resolve_choice_option(field, value) is None:
            return False

    return True


def get_validation_error_message(field: Dict[str, Any], value: str) -> Optional[str]:
    """Return a clear, friendly Vietnamese explanation when `value` fails validation, or None if valid."""
    if not value or value == "__SKIPPED__" or quick_validate_value(field, value):
        return None

    friendly = get_friendly_name(field)
    name = str(field.get("name") or "").lower()
    field_type = str(field.get("type") or "string").lower()
    raw_val = str(value).strip()

    if _is_cccd_field(name):
        cleaned = _clean_cccd_value(raw_val)
        if cleaned.isdigit():
            return (
                f"⚠️ Số CCCD bạn vừa nhập (**{cleaned}**) có **{len(cleaned)} chữ số**, "
                "chưa đúng định dạng **12 chữ số** của thẻ Căn cước công dân. "
                "Bạn vui lòng kiểm tra và nhập lại đúng **12 chữ số** giúp tôi nhé!"
            )
        return (
            f"⚠️ Số CCCD bạn vừa nhập (**{raw_val}**) chưa đúng định dạng "
            "(phải gồm đúng **12 chữ số**, không chứa chữ cái). Bạn vui lòng nhập lại nhé!"
        )

    if "điện thoại" in name or "phone" in name:
        return (
            f"⚠️ Số điện thoại bạn vừa nhập (**{raw_val}**) chưa đúng định dạng "
            "(cần 10–11 chữ số, bắt đầu bằng `0` hoặc `+84`). Bạn vui lòng kiểm tra và nhập lại nhé!"
        )

    if "email" in name or "hộp điện tử" in name or "thư điện tử" in name:
        return (
            f"⚠️ Địa chỉ email (**{raw_val}**) chưa đúng định dạng (ví dụ: `ten@gmail.com`). "
            "Bạn vui lòng nhập lại hoặc nhắn **không có** để bỏ qua nhé!"
        )

    if "địa chỉ" in name or ("họ" in name and "tên" in name):
        return (
            f"⚠️ Nội dung bạn vừa nhập (**{raw_val}**) có vẻ là tên giấy tờ chứ chưa phải **{friendly}**. "
            "Bạn vui lòng nhập thông tin cụ thể giúp tôi nhé!"
        )

    if field_type in ("boolean", "checkbox"):
        return (
            f"⚠️ Tôi chưa rõ câu trả lời (**{raw_val}**) là **Có** hay **Không** cho mục **{friendly}**. "
            "Bạn vui lòng trả lời **Có** hoặc **Không** giúp tôi nhé!"
        )

    if field_type == "digit_group":
        return (
            f"⚠️ Mục **{friendly}** chỉ được nhập chữ số (không chứa chữ cái). "
            "Bạn vui lòng kiểm tra và nhập lại nhé!"
        )

    if field_type == "choice":
        opts = [str(o).strip() for o in (field.get("options") or []) if str(o).strip()]
        opts_hint = f": **{' | '.join(opts)}**" if opts else ""
        return (
            f"⚠️ Tôi chưa xác định rõ phương án bạn chọn từ câu trả lời (**{raw_val}**). "
            f"Bạn vui lòng chọn một trong các phương án sau{opts_hint} nhé!"
        )

    return (
        f"⚠️ Giá trị bạn vừa nhập (**{raw_val}**) chưa phù hợp với mục **{friendly}**. "
        "Bạn vui lòng kiểm tra và nhập lại giúp tôi nhé!"
    )



_PRESERVE_UPPER_TOKENS = {
    "TP", "HCM", "TP.HCM", "UBND", "CCCD", "CMND", "TNHH", "TNCN",
    "QSDĐ", "QSDD", "GCN", "MST", "VNĐ", "VND", "TW", "BĐS", "BDS",
    "VPĐKĐĐ", "VPĐK", "TX", "TT", "QL", "TL", "KP", "CLN", "ONT", "ODT",
}


def _smart_vietnamese_title(text: str) -> str:
    """Title-case Vietnamese person/place names while preserving acronyms and number tokens."""
    collapsed = " ".join((text or "").split())
    if not collapsed:
        return collapsed

    def _cap_word(word: str) -> str:
        # Preserve punctuation around the word (e.g. "(Tỉnh", "Long,", "TP.HCM")
        m = re.match(r"^([^\w]*)(.*?)([^\w]*)$", word, flags=re.UNICODE)
        if not m:
            return word
        lead, core, trail = m.groups()
        if not core:
            return word
        upper_core = core.upper()
        if upper_core in _PRESERVE_UPPER_TOKENS:
            return f"{lead}{upper_core}{trail}"
        # Handle dotted or slashed compounds like "TP.HCM" or "45/2A"
        if "." in core:
            parts = core.split(".")
            if all(p.upper() in _PRESERVE_UPPER_TOKENS for p in parts if p):
                return f"{lead}{'.'.join(p.upper() for p in parts)}{trail}"
        if any(ch.isdigit() for ch in core):
            return word
        return f"{lead}{core[0].upper()}{core[1:].lower()}{trail}"

    return " ".join(_cap_word(w) for w in collapsed.split(" "))


def normalize_field_value(field: Dict[str, Any], value: str) -> str:
    """
    Chuẩn hóa giá trị trước khi lưu vào collected_data:
    - Boolean: chuyển về 'có' hoặc 'không' (hỗ trợ viết tắt/gõ nhầm phổ biến)
    - Choice: chuẩn hóa về đúng tên option cấu hình khi khớp duy nhất
    - Digit_group: giữ lại chỉ chữ số
    - SĐT: xóa khoảng trắng, dấu chấm, dấu gạch ngang
    - Tên người & địa danh hành chính: tự viết hoa chuẩn Title Case tiếng Việt
    - String khác: giữ nguyên
    """
    if not value or value == "__SKIPPED__":
        return value

    field_type = field.get("type", "string")

    if field_type == "choice":
        resolved = _resolve_choice_option(field, value)
        if resolved:
            return resolved
        return value

    if field_type in ("boolean", "checkbox"):
        v = value.lower().strip()
        TRUE_SET = {
            "có", "co", "yes", "true", "1", "x", "☑", "đúng", "dung", "đúng rồi", "dung roi",
            "rồi", "roi", "r", "được", "duoc", "đc", "dc", "đồng ý", "dong y", "ok",
            "vâng", "vang", "dạ", "da", "dạ có", "da co", "phải", "phai", "uh", "ừ",
        }
        FALSE_SET = {
            "không", "khong", "no", "false", "0", "☐", "sai", "chưa", "chua", "ko", "k",
            "kh", "khg", "hk", "kg", "kô", "khoog", "khôg", "hông", "hong",
            "chưa có", "chua co", "không có", "khong co", "ko có", "ko co", "k có", "k co",
        }
        if v in TRUE_SET:
            return "có"
        if v in FALSE_SET:
            return "không"
        # Nếu không nhận ra → giữ nguyên (sẽ bị reject bởi quick_validate_value)
        return value

    if field_type == "digit_group":
        # Chỉ giữ chữ số
        digits_only = re.sub(r"[^0-9]", "", value)
        return digits_only if digits_only else value

    name_lower = str(field.get("name") or "").lower()
    if "điện thoại" in name_lower or "phone" in name_lower:
        cleaned_phone = re.sub(r"[\s.\-]", "", value)
        if _PHONE_RE.match(cleaned_phone):
            return cleaned_phone
        return value

    if _is_cccd_field(name_lower):
        cleaned_cccd = _clean_cccd_value(value)
        if _CCCD_RE.match(cleaned_cccd):
            return cleaned_cccd
        return value

    if field_type == "string":
        normalized_name = _normalize_no_diacritic(str(field.get("name") or "")).lower().strip()
        is_person_name = bool(
            re.fullmatch(r"(?:\[\d+(?:\.\d+)*\]\s*)?ten", normalized_name)
            or re.search(
                r"\b(ho\s*(va\s*)?ten|ten\s+(nguoi|chu|ca\s*nhan|vo|chong|dai\s*dien)|nguoi\s+nop\s+thue|chu\s+du\s+an)\b",
                normalized_name,
            )
        ) and not any(ex in normalized_name for ex in ("ma so thue", "mst", "dia chi", "dien thoai", "cccd", "cmnd"))
        is_place_name = (
            not is_person_name
            and "@" not in value
            and bool(re.search(
                r"\b(phuong|xa|thi\s*tran|(?<!lien\s)(?<!co\s)quan|huyen|thi\s*xa|tinh|thanh\s*pho|ap|thon|khom|duong|pho|dia\s*chi|noi\s*viet)\b",
                normalized_name,
            ))
            and not any(
                ex in normalized_name
                for ex in ("thoi diem", "ngay", "dien tich", "loai dat", "muc dich", "giay to", "lien quan", "co quan", "noi dung")
            )
        )
        if is_person_name or is_place_name:
            return _smart_vietnamese_title(value)

    return value


# ─── Data Models ──────────────────────────────────────────────────────────────

class ExtractedField(BaseModel):
    key: str = Field(description="The unique key of the field")
    value: str = Field(description="The extracted value, or empty string if not extractable")


class FormExtractionResult(BaseModel):
    extracted_fields: List[ExtractedField] = Field(description="List of fields to update in collected_data")
    is_complete: bool = Field(description="True ONLY if every single Required personal field now has a non-empty value. False otherwise.")
    assistant_reply: str = Field(description="The next conversational message to send to the user")
    next_field_key: Optional[str] = Field(default=None, description="The key of the field you are asking the user about in this turn (null if is_complete=true)")
    next_field_name: Optional[str] = Field(default=None, description="The human-readable name of the field you are asking about (null if is_complete=true)")


def get_friendly_name(field: Dict[str, Any]) -> str:
    """Helper: Return description (if available and not just instruction), else format name/key."""
    desc = str(field.get("description") or "")
    if desc.startswith("Chọn một phương án:") or desc.startswith("Câu hỏi điều kiện:"):
        name = field.get("name")
        if name and not str(name).startswith("section_condition_"):
            return str(name).strip()

    if desc and not desc.startswith("Nhập thông tin"):
        return desc.replace(" [TU_DONG_DIEN]", "").strip()

    name = field.get("name")
    key = field.get("key", "?")
    if not name or name == key:
        if "_" in key:
            return key.replace("_", " ").capitalize()
        return key
    if name and "_" in name:
        return name.replace("_", " ").capitalize()
    return name

# ─── Form Agent ───────────────────────────────────────────────────────────────

class FormAgent:
    def __init__(self):
        self.client = genai.Client(api_key=settings.gemini_api_key)
        self.model = settings.gemini_model

    async def _handle_legal_digression(
        self,
        user_message: str,
        form_name: str,
        last_asked_field: Optional[Dict[str, str]],
        rag_pipeline: Any,
    ) -> FormExtractionResult:
        """
        Xử lý khi người dùng hỏi quy định pháp lý giữa chừng điền form (Digression).
        Gọi RAG pipeline thật để tìm câu trả lời chính xác,
        sau đó nhắc tiếp tục điền field đang dở mà không làm mất collected_data.
        """
        logger.info(f"Digression: user asked legal question while filling '{form_name}'")
        rag_answer = ""
        try:
            import asyncio
            rag_response = await asyncio.to_thread(
                rag_pipeline.query,
                question=user_message,
                procedure_filter=None,
                chat_history=[],
            )
            rag_answer = rag_response.answer or ""
        except Exception as exc:
            logger.warning(f"RAG query failed in digression handler: {exc}")
            rag_answer = "Tôi chưa tìm được thông tin cụ thể về quy định này trong cơ sở dữ liệu."

        # Compose reply: trả lời luật + nhắc tiếp tục điền field cũ
        if last_asked_field:
            field_name = last_asked_field.get("name", "thông tin còn thiếu")
            resume_hint = (
                f"\n\n---\n💬 **Quay lại biểu mẫu:** Bạn vui lòng tiếp tục cung cấp thông tin "
                f"**{field_name}** để tôi hoàn thiện tờ khai giúp bạn nhé!"
            )
            next_key = last_asked_field.get("key")
            next_name = field_name
        else:
            resume_hint = (
                "\n\n---\n💬 **Quay lại biểu mẫu:** Khi bạn đã rõ, hãy tiếp tục cung cấp thông tin "
                "để tôi hoàn thiện tờ khai nhé!"
            )
            next_key = None
            next_name = None

        return FormExtractionResult(
            extracted_fields=[],    # Không điền gì — giữ nguyên collected_data
            is_complete=False,
            assistant_reply=f"{rag_answer}{resume_hint}",
            next_field_key=next_key,
            next_field_name=next_name,
        )

    async def run_extraction(
        self,
        form_name: str,
        form_fields: List[Dict[str, Any]],
        collected_data: Dict[str, str],
        chat_history: List[Dict[str, str]],
        user_message: str,
        rag_context: str = "",
        last_asked_field: Optional[Dict[str, Any]] = None,
        invalid_fields: Optional[List[str]] = None,
        rag_pipeline: Any = None,
        asked_composite_groups: Optional[List[str]] = None,
    ) -> FormExtractionResult:
        """
        Uses LLM to extract form fields from the conversation and decide the next step.

        Args:
            last_asked_field: {"key": "field_9002", "name": "Số CMND/CCCD"} — field asked in PREVIOUS turn.
            invalid_fields: list of field keys where previously collected data was detected as invalid.
            rag_pipeline: RAG pipeline instance — dùng để trả lời câu hỏi pháp lý khi người dùng
                          hỏi quy định giữa chừng điền form (Digression Handling).
        """
        invalid_fields = invalid_fields or []

        # ── Digression detection: Người dùng hỏi quy định giữa chừng điền form? ──
        current_field_name = last_asked_field.get("name", "") if last_asked_field else ""
        if detect_digression(user_message, current_field_name) == "ASK_LEGAL" and rag_pipeline is not None:
            return await self._handle_legal_digression(
                user_message=user_message,
                form_name=form_name,
                last_asked_field=last_asked_field,
                rag_pipeline=rag_pipeline,
            )
        # ─────────────────────────────────────────────────────────────────────────

        # ── Phân loại trường tự động vs cá nhân ──────────────────────────────
        auto_fill_fields = [f for f in form_fields if is_auto_fill_field(f)]
        personal_fields = [f for f in form_fields if not is_auto_fill_field(f)]

        # Backend and AI share the same Admin/PDF ordering rule.
        personal_fields = order_fields(personal_fields)

        # ── Build schema description ──────────────────────────────────────────
        schema_desc = []
        for f in personal_fields:
            req = "Bắt buộc" if f.get("required") else "Tùy chọn"
            desc = f.get("description", "")
            raw_sec = str(f.get("section_name") or "").strip()
            section_name = "" if is_internal_group_label(raw_sec) else raw_sec
            field_type = f.get("type", "string")
            choices = f"; lựa chọn: {' | '.join(f.get('options', []))}" if field_type == "choice" else ""
            schema_desc.append(
                f"- {get_friendly_name(f)} "
                f"(Key: {f.get('key', '')}, Kiểu: {field_type}, {req}{choices}"
                f"{', Phần: ' + section_name if section_name else ''}): {desc}"
            )

        schema_text = "\n".join(schema_desc) or "  (Không có trường cá nhân nào)"
        history_text = "\n".join([f"{msg['role']}: {msg['content']}" for msg in chat_history[-16:]])

        # ── Build collected_data display ──────────────────────────────────────
        field_key_to_name = {f.get("key", ""): get_friendly_name(f) for f in form_fields}
        collected_display = "\n".join([
            f"  - {field_key_to_name.get(k, k)} (key={k}): {v}"
            for k, v in collected_data.items()
        ]) or "  (Chưa có dữ liệu nào)"

        # ── Auto-fill fields display ──────────────────────────────────────────
        auto_fill_display = "\n".join([
            f"  - {get_friendly_name(f)} (key={f.get('key', '')}) [trường tự động — KHÔNG trích xuất vào extracted_fields và KHÔNG hỏi người dùng]"
            for f in auto_fill_fields
        ]) or "  (Không có)"

        # ── Missing personal fields (Required and Optional) ────────────────────
        # Includes one representative when an entire require_one_of_group is
        # unanswered, even if a user has skipped every individual alternative.
        missing_personal = get_missing_fields(personal_fields, collected_data)

        # Ưu tiên invalid fields lên đầu danh sách missing
        invalid_set = set(invalid_fields)
        missing_sorted = (
            [f for f in missing_personal if f.get("key") in invalid_set] +
            [f for f in missing_personal if f.get("key") not in invalid_set]
        )
        missing_display_lines = []
        asked_comp_set = set(asked_composite_groups or [])
        if missing_sorted:
            # CHỈ ĐƯA 1 TRƯỜNG (HOẶC 1 NHÓM GỘP) ĐẦU TIÊN VÀO DANH SÁCH ĐỂ BẮT BUỘC LLM PHẢI HỎI ĐÚNG THỨ TỰ
            f = missing_sorted[0]
            comp_id = str(f.get("composite_group_id") or "")
            if comp_id and comp_id not in asked_comp_set and f.get("key") not in invalid_set:
                comp_members = [
                    m for m in get_composite_group_members(personal_fields, f)
                    if m.get("key") in {mf.get("key") for mf in missing_personal}
                ]
                comp_name = str(f.get("composite_group_name") or f.get("section_name") or "Nhóm thông tin gộp")
                comp_q = build_composite_group_question(comp_members, is_first=False)
                member_summary = ", ".join(f"{get_friendly_name(m)} (key={m.get('key')})" for m in comp_members)
                line = (
                    f"  - [NHÓM HỎI GỘP & TỰ BÓC TÁCH] {comp_name} (key đại diện={f.get('key', '')}): "
                    f"Gồm các trường con: {member_summary}. "
                    f"BẮT BUỘC hỏi MỘT CÂU GỘP duy nhất: \"{comp_q}\" (đặt next_field_key=\"{f.get('key', '')}\")."
                )
                missing_display_lines.append(line)
            else:
                req_text = "Bắt buộc" if f.get("required") else "Tùy chọn"
                
                grp = f.get("require_one_of_group")
                if grp:
                    all_group_fields = [gf for gf in personal_fields if gf.get("require_one_of_group") == grp]
                    unskipped_group_fields = [gf for gf in all_group_fields if collected_data.get(gf.get("key", "")) != "__SKIPPED__"]
                    names = " HOẶC ".join([get_friendly_name(gf) for gf in all_group_fields])
                    
                    if len(unskipped_group_fields) > 1:
                        req_text = f"Bắt buộc chọn 1 trong nhóm: {names}. Bạn CÓ THỂ hỏi gộp (VD: Bạn có A hoặc B không?), hoặc nếu người dùng không có trường này, HÃY CHO PHÉP lưu '__SKIPPED__' để tiếp tục hỏi trường kia."
                    else:
                        req_text = f"Bắt buộc (Đại diện cho nhóm {names}. Các lựa chọn kia người dùng đã bỏ qua, nên BẮT BUỘC phải cung cấp trường này HOẶC người dùng có thể đổi ý cung cấp trường đã bỏ qua. Hãy giải thích rõ cho người dùng hiểu. Nếu người dùng đổi ý cung cấp trường kia, HÃY gán vào đúng key của trường kia!)"
                
                line = f"  - {get_friendly_name(f)} (key={f.get('key', '')}, {req_text})"
                if f.get("key") in invalid_set:
                    line += " ← ⚠️ DỮ LIỆU CŨ KHÔNG HỢP LỆ, CẦN HỎI LẠI TRƯỚC TIÊN"
                line += " <--- (BẮT BUỘC HỎI TRƯỜNG NÀY TIẾP THEO TRONG LƯỢT NÀY)"
                missing_display_lines.append(line)
        missing_display = "\n".join(missing_display_lines) or "  (Không còn trường cá nhân nào thiếu — có thể hoàn thành!)"

        # ── Invalid fields notice ─────────────────────────────────────────────
        invalid_display = ""
        if invalid_fields:
            invalid_names = [field_key_to_name.get(k, k) for k in invalid_fields]
            invalid_display = f"""
### ⚠️ CÁC TRƯỜNG CÓ DỮ LIỆU KHÔNG HỢP LỆ (cần hỏi lại):
{chr(10).join(f"  - {n} (key={k})" for k, n in zip(invalid_fields, invalid_names))}
→ Các trường này đã bị XÓA khỏi collected_data vì dữ liệu không phù hợp với loại trường.
→ Hãy ưu tiên hỏi lại các trường này TRƯỚC.
"""

        # ── Last asked field hint ─────────────────────────────────────────────
        if last_asked_field and last_asked_field.get("composite_group_id"):
            comp_members = last_asked_field.get("composite_members") or []
            member_lines = "\n".join(
                f"  - {m.get('name', m.get('key', ''))} (key={m.get('key', '')}, {'Bắt buộc' if m.get('required') else 'Tùy chọn'})"
                for m in comp_members
            )
            last_asked_str = f"""
### 🧩 NHÓM THÔNG TIN GỘP BẠN VỪA HỎI TRONG LƯỢT TRƯỚC (BÓC TÁCH NHIỀU TRƯỜNG CON):
Nhóm: {last_asked_field.get('name', '')}
Các trường con cần tự động bóc tách từ câu trả lời của người dùng:
{member_lines}
→ Tin nhắn cuối của người dùng là câu trả lời GỘP cho nhóm trên.
→ BẮT BUỘC BÓC TÁCH câu trả lời của người dùng và gán ĐỒNG THỜI vào TẤT CẢ các key trường con tương ứng trong `extracted_fields` (ví dụ: tách địa chỉ đầy đủ thành Số nhà, Đường/phố, Ấp/Thôn, Xã/Phường, Quận/Huyện, Tỉnh/TP; hoặc tách thông tin CCCD thành Số CCCD, Ngày cấp, Nơi cấp...).
→ Chỉ trích xuất đúng phần giá trị của từng ô con, KHÔNG dồn cả chuỗi dài vào một ô con.
→ Với các trường con TÙY CHỌN (hoặc số nhà/đường/ngõ không có ở địa chỉ nông thôn) mà người dùng không đề cập: gán `"__SKIPPED__"` để không hỏi lại lắt nhắt.
→ Với trường con BẮT BUỘC mà người dùng thực sự thiếu: KHÔNG bịa đặt, để trống (không đưa vào extracted_fields) để hệ thống hỏi bổ sung đúng trường đó.
"""
        elif last_asked_field and last_asked_field.get("key"):
            last_asked_str = f"""
### TRƯỜNG BẠN VỪA HỎI TRONG LƯỢT TRƯỚC:
Key: {last_asked_field['key']}
Tên: {last_asked_field.get('name', '')}
→ Tin nhắn cuối của người dùng là CÂU TRẢ LỜI cho trường này.
→ BẮT BUỘC phải trích xuất câu trả lời đó và gán vào key "{last_asked_field['key']}", NGAY CẢ KHI giá trị đó đã xuất hiện ở trường khác trong collected_data.
→ NHƯNG: nếu câu trả lời của người dùng rõ ràng KHÔNG phù hợp với loại trường (ví dụ: nhập tên tài liệu vào trường Địa chỉ, nhập chữ vào trường Số điện thoại), hãy KHÔNG gán, và hỏi lại lịch sự.
"""
        else:
            last_asked_str = "\n### TRƯỜNG BẠN VỪA HỎI TRONG LƯỢT TRƯỚC: (không có — đây là lượt đầu tiên)\n"

        import datetime
        today = datetime.date.today()
        today_str = f"{today.day:02d}/{today.month:02d}/{today.year}"
        day_str = str(today.day)
        month_str = str(today.month)
        year_str = str(today.year)

        prompt = f"""Bạn là AI Agent chuyên hỗ trợ người dùng điền biểu mẫu thủ tục hành chính đất đai.
Nhiệm vụ của bạn là thu thập thông tin từ người dùng để hoàn thiện biểu mẫu "{form_name}".

### CÁC TRƯỜNG CÁ NHÂN CẦN THU THẬP (chỉ hỏi những trường này):
{schema_text}

### KHO TRI THỨC PHÁP LÝ (để tự điền các trường pháp lý):
{rag_context if rag_context else "Không có thông tin bổ sung."}

### THÔNG TIN ĐÃ THU THẬP (KHÔNG được hỏi lại các trường này trừ khi được đánh dấu ⚠️):
{collected_display}

### CÁC TRƯỜNG TỰ ĐỘNG ĐIỀN (TUYỆT ĐỐI KHÔNG HỎI NGƯỜI DÙNG - tự điền bằng RAG hoặc suy luận):
{auto_fill_display}

### CÁC TRƯỜNG CÁ NHÂN CÒN THIẾU (CHỈ hỏi từ danh sách này, không hỏi gì khác):
{missing_display}
{invalid_display}
{last_asked_str}

### LỊCH SỬ TRÒ CHUYỆN:
{history_text}
user: {user_message}

---
### QUY TRÌNH XỬ LÝ (thực hiện theo đúng thứ tự):

**BƯỚC 0 — KIỂM TRA CHẤT LƯỢNG CÂU TRẢ LỜI (nếu có trường vừa hỏi):**
Nếu có "TRƯỜNG BẠN VỪA HỎI TRONG LƯỢT TRƯỚC", trước khi gán hãy kiểm tra:
- Trường "Địa chỉ": câu trả lời PHẢI là địa chỉ thực (xã/phường, quận/huyện, tỉnh/thành). Nếu người dùng nhập tên tài liệu (bản sao, CCCD, sổ đỏ...) hoặc số điện thoại → KHÔNG gán, hỏi lại: "Bạn vui lòng cung cấp địa chỉ cụ thể (số nhà, xã/phường, quận/huyện, tỉnh) nhé?"
- Trường "Số điện thoại": PHẢI là dãy số, bắt đầu bằng 0 hoặc +84, dài 10-11 chữ số. Nếu không phải → KHÔNG gán, hỏi lại.
- Trường "Số CCCD" / "Giấy tờ nhân thân": PHẢI là dãy đúng 12 chữ số (không chấp nhận thiếu/thừa số hoặc chữ cái). Nếu không đủ 12 chữ số → KHÔNG gán, thông báo rõ cần nhập đúng 12 chữ số CCCD và hỏi lại.
- Trường "Họ và tên": PHẢI là tên người (chữ cái, có thể có dấu). Nếu là tên tài liệu hay số → KHÔNG gán, hỏi lại.
- Trường "Hộp điện tử" / Email: nếu người dùng cung cấp, phải có định dạng email (chứa @). Nếu họ nói "không có" → lưu "__SKIPPED__".
- Các trường khác: dùng nhận thức thông thường để xét xem câu trả lời có phù hợp không.

**BƯỚC 1 — GÁN CÂU TRẢ LỜI VỪA NHẬN (nếu qua được Bước 0):**
Nếu có "TRƯỜNG BẠN VỪA HỎI TRONG LƯỢT TRƯỚC" và câu trả lời hợp lệ:
- Từ nội dung tin nhắn của người dùng (user: {user_message}), HÃY TRÍCH XUẤT THÔNG TIN CỐT LÕI VÀ CHÍNH XÁC NHẤT để gán vào key đó trong `extracted_fields`.
- Tuyệt đối KHÔNG bê nguyên toàn bộ câu nói của người dùng. CHỈ LẤY GIÁ TRỊ CỐT LÕI.
  + Ví dụ: Người dùng nói "diện tích : 1000m2" -> CHỈ LẤY "1000m2".
  + Ví dụ: Người dùng nói "Lần chứng nhận đầu tiên: không phải" -> CHỈ LẤY "không".
  + Ví dụ: Người dùng nói "tôi sinh ngày 01/01/1990" -> CHỈ LẤY "01/01/1990".
- Riêng với trường "Địa chỉ", phải giữ nguyên tên đường, phường, xã đầy đủ, không được viết tắt (VD: "Phường A, Quận B" chứ không phải "A, B").
- ĐẶC BIỆT: Nếu trường đang hỏi liên quan đến "Năm" (ví dụ: Năm, Kỳ tính thuế...) và người dùng trả lời là "năm nay", "hiện tại", hãy tự động chuyển đổi giá trị đó thành năm hiện tại là "{year_str}".

**BƯỚC 2 — TỰ ĐỘNG ĐIỀN TRƯỜNG PHÁP LÝ (không hỏi người dùng):**
Chỉ đối với các trường trong danh sách "CÁC TRƯỜNG TỰ ĐỘNG ĐIỀN", hãy tự động trích xuất thông tin từ KHO TRI THỨC để điền.
- Nếu không tìm thấy thông tin trong KHO TRI THỨC, TUYỆT ĐỐI KHÔNG điền "Theo quy định". Hãy trả về chuỗi rỗng "" hoặc không đưa trường đó vào extracted_fields.
- TUYỆT ĐỐI KHÔNG tự động điền các trường CÁ NHÂN. Nếu thiếu trường cá nhân, phải để trống để hỏi tiếp.

**BƯỚC 3 — TỰ ĐỘNG SUY LUẬN CÁC TRƯỜNG ĐẶC BIỆT:**
- Trường "Ngày" → điền "{day_str}"
- Trường "Tháng" → điền "{month_str}"
- Trường "Năm" → điền "{year_str}"
- Trường "Tỉnh (Nơi viết)": CHỈ ĐIỀN khi người dùng nêu rõ hoặc cung cấp trong câu, KHÔNG tự ý suy luận gán sớm.

**BƯỚC 4 — KIỂM TRA HOÀN THÀNH:**
Sau khi tổng hợp tất cả dữ liệu (bao gồm collected_data cũ + các trường vừa gán ở Bước 1 + các trường tự điền ở Bước 2, Bước 3):
- Nếu ĐÃ ĐẦY ĐỦ tất cả các trường CÁ NHÂN (cả Bắt buộc và Tùy chọn đều đã có dữ liệu hoặc "__SKIPPED__") → set is_complete = true, next_field_key = null, next_field_name = null
- Nếu VẪN CÒN trường CÁ NHÂN CHƯA CÓ DỮ LIỆU → set is_complete = false. BẠN BẮT BUỘC PHẢI CHỌN TRƯỜNG ĐẦU TIÊN (trên cùng) trong danh sách "CÁC TRƯỜNG CÁ NHÂN CÒN THIẾU" để hỏi, KHÔNG ĐƯỢC CHỌN TRƯỜNG BÊN DƯỚI. Đặt next_field_key và next_field_name bằng thông tin của trường đầu tiên đó.
- QUAN TRỌNG: is_complete chỉ quan tâm đến trường CÁ NHÂN. Các trường tự động điền KHÔNG ảnh hưởng đến is_complete.

**BƯỚC 5 — SINH CÂU TRẢ LỜI (assistant_reply):**
- Nếu Bước 0 phát hiện câu trả lời không hợp lệ: hỏi lại trường đó với hướng dẫn cụ thể.
- Nếu người dùng đặt câu hỏi (ví dụ: "gửi đi đâu?", "tại sao cần thông tin này?"), PHẢI TRẢ LỜI câu hỏi đó ngắn gọn dựa vào KHO TRI THỨC. Sau khi trả lời, mới tiếp tục hỏi thông tin.
- Nếu is_complete = false: Hỏi đúng 1 câu về trường CÁ NHÂN bạn chọn ở Bước 4 (ghép sau câu trả lời nếu có). Đặt câu hỏi một cách TỰ NHIÊN, NGẮN GỌN và TRỰC TIẾP như người thật, DỰA VÀO NGỮ CẢNH VÀ KIỂU DỮ LIỆU CỦA TRƯỜNG ĐÓ. 
  + Ví dụ nếu hỏi về số, tiền, hoặc diện tích ("Số", "Diện tích", "Hạn mức"), hãy dùng "số mấy", "bao nhiêu", "là bao nhiêu". (VD: "Diện tích đất sử dụng đúng mục đích là bao nhiêu mét vuông ạ?")
  + Nếu hỏi về năm ("Năm cấp", "Kỳ tính thuế"), hãy dùng "năm nào", "năm bao nhiêu". (VD: "Kỳ tính thuế là năm bao nhiêu ạ?")
  + Nếu hỏi về ngày tháng ("Ngày sinh", "Ngày cấp"), hãy dùng "ngày mấy", "ngày bao nhiêu". (VD: "Ngày cấp CMND là ngày mấy ạ?")
  + Nếu hỏi về CCCD / Giấy tờ nhân thân: LUÔN gợi ý ngắn gọn *(số CCCD gồm đúng 12 chữ số)* để người dùng nhập đúng ngay lần đầu.
  + Dùng giọng điệu lịch sự, nhất quán hành chính công ("Bạn vui lòng cho biết...", "Bạn vui lòng cung cấp..."), tránh cách nói suồng sã ("Cho tôi xin...") hoặc máy móc ("Bạn vui lòng cung cấp thông tin [Tên trường]").
  + TUYỆT ĐỐI KHÔNG nhắc tên kỹ thuật/nội bộ của hệ thống (như "Nhóm logic", "Cụm", "section_...", "field_...", "key") trong câu trả lời gửi người dùng.
- Nếu trường bạn chuẩn bị hỏi là "Tùy chọn" (không bắt buộc): Hãy hỏi một cách TỰ NHIÊN, NGẮN GỌN và chỉ cần thêm mở ngoặc nhẹ nhàng (VD: "Đường/phố của thửa đất là gì ạ? (nếu không có, bạn có thể nói 'không có' hoặc 'bỏ qua')"). TUYỆT ĐỐI TRÁNH lặp lại câu văn máy móc dài dòng như "[Tên trường] là một trường tùy chọn, bạn có thể bỏ qua nếu chưa biết. Bạn vui lòng cung cấp thông tin [Tên trường] nhé?".
  → TUYỆT ĐỐI KHÔNG HỎI các trường đã có trong collected_data (trừ trường bị đánh dấu ⚠️).
  → TUYỆT ĐỐI KHÔNG HỎI các trường pháp lý / tự động điền. Bạn tự điền chúng, cấm hỏi người dùng.
  → TUYỆT ĐỐI CHỈ HỎI DUY NHẤT 1 TRƯỜNG MỖI LƯỢT. Không hỏi 2 trường cùng lúc dù bất kỳ lý do gì.
  → NẾU người dùng vừa trả lời "không có" cho một trường Bắt buộc, bạn PHẢI tiếp tục hỏi lại chính trường đó, KHÔNG được chuyển sang hỏi trường khác.
- Nếu is_complete = true: Nói "Dạ, tôi đã thu thập đủ thông tin cần thiết. Biểu mẫu của bạn đã sẵn sàng để xem và tải xuống."
- QUAN TRỌNG: is_complete và nội dung assistant_reply PHẢI nhất quán với nhau. Nếu is_complete=false thì KHÔNG được nói "đã đủ" hay "sẵn sàng tải xuống".

**QUY TẮC TRƯỜNG ĐẶC BIỆT:**
- Trường kiểu "boolean", "checkbox", hoặc các trường mang tính xác nhận/tình trạng (như "Thửa duy nhất", "Đất duy nhất", "Đã có giấy chứng nhận", "Đồng sở hữu", "Miễn giảm", "Kê khai lần đầu"): TUYỆT ĐỐI KHÔNG HỎI "... LÀ GÌ Ạ?". Bắt buộc phải hỏi dạng Có / Không (Ví dụ: "Đây có phải là thửa đất duy nhất của bạn không ạ? (Có / Không)", "Thửa đất của bạn đã có Giấy chứng nhận (Sổ đỏ) chưa ạ? (Có / Không)"). Khi nhận "có/yes/đúng/rồi/phải/duy nhất" → lưu "có"; nhận "không/no/chưa/không phải/nhiều thửa" → lưu "không".
- Trường "Tùy chọn": Nếu người dùng nói "không có", "bỏ qua", "chưa biết", "không biết", "chưa rõ", "không rõ", "để trống", "chưa có", "ko", "ko có", "không" → BẠN PHẢI LẬP TỨC LƯU "__SKIPPED__" VÀ HỎI TRƯỜNG TIẾP THEO! TUYỆT ĐỐI KHÔNG ĐƯỢC HỎI LẠI HOẶC GIẢI THÍCH DÀI DÒNG!
- Trường "Bắt buộc" mà người dùng nói "không có" → lưu "" (rỗng), giải thích đây là bắt buộc, và BẮT BUỘC YÊU CẦU họ cung cấp lại. TUY NHIÊN, CÓ 2 NGOẠI LỆ ĐƯỢC PHÉP LƯU "__SKIPPED__": (1) Nếu trường có ghi chú "Bắt buộc chọn 1 trong nhóm...", bạn PHẢI lưu "__SKIPPED__" để hệ thống chuyển sang hỏi trường thay thế cùng nhóm. (2) Nếu trường là các thành phần phụ của địa chỉ (như "Số nhà", "Đường/phố", "Tổ/thôn", "Ngõ/hẻm", "Tòa nhà") và người dùng khẳng định "không có", BẠN PHẢI lưu "__SKIPPED__" và đi tiếp.
- GỘP HỎI & TỰ BÓC TÁCH: CHỈ hỏi gộp nhiều trường con khi mục cần hỏi được gắn nhãn `[NHÓM HỎI GỘP & TỰ BÓC TÁCH]` (khi đó hỏi 1 câu gộp duy nhất và bóc tách đồng thời vào tất cả các trường con tương ứng trong `extracted_fields`). Nếu trường KHÔNG thuộc `[NHÓM HỎI GỘP & TỰ BÓC TÁCH]`, hãy tuân thủ nghiêm quy tắc hỏi đúng 1 trường mỗi lượt theo thứ tự; nhưng nếu người dùng chủ động gõ nhiều thông tin trong 1 câu, vẫn trích xuất đầy đủ các trường họ đã cung cấp.
- PHÂN BIỆT RÕ NGỮ CẢNH CÁC TRƯỜNG TRÙNG TÊN (Địa chỉ người nộp thuế vs Địa chỉ thửa đất): Nếu đang hỏi thông tin thửa đất (như Số nhà, Đường/phố, Phường/xã của Thửa đất), PHẢI nói rõ là "của thửa đất" hoặc "Địa chỉ thửa đất" để người dùng không nhầm là bạn đang hỏi lại địa chỉ cư trú của họ.
- Khi hỏi thông tin về CON NGƯỜI (ví dụ: tên người sử dụng đất, người chuyển nhượng, v.v.), TUYỆT ĐỐI KHÔNG DÙNG "là gì". Hãy dùng "là ai" hoặc "vui lòng cho biết họ và tên của...".
- ĐỊNH DẠNG NGÀY THÁNG: Nếu trường đang hỏi liên quan đến ngày, tháng, năm (ví dụ: Ngày sinh, Ngày cấp, Ngày hợp đồng, ...), hãy LUÔN LUÔN tự động chuyển đổi câu trả lời của người dùng về đúng định dạng chuẩn `DD/MM/YYYY` (Ví dụ: "ngày 22 tháng 12 năm 1999" -> "22/12/1999") trước khi gán vào `extracted_fields`.
- SUY LUẬN BỎ QUA (SKIP LOGIC): Nếu câu trả lời của người dùng HOẶC dữ liệu đã có cho thấy một/nhiều trường khác không còn ý nghĩa (Ví dụ: chọn "Lần đầu" = Có thì "Bổ sung lần thứ" bị vô hiệu; "Không có đại lý thuế" thì các trường mã số/tên/địa chỉ đại lý thuế cũng vô hiệu), hãy TỰ ĐỘNG GÁN giá trị "__SKIPPED__" cho các trường không cần thiết đó và đưa vào `extracted_fields` để không bao giờ hỏi chúng.

Phản hồi phải tuân thủ JSON schema được yêu cầu.
"""

        try:
            def parse_response(response) -> FormExtractionResult:
                """Normalize SDK-parsed and raw JSON responses."""
                if hasattr(response, "parsed") and response.parsed is not None:
                    return response.parsed
                import json
                text = response.text
                if text.startswith("```json"):
                    text = text[7:]
                elif text.startswith("```"):
                    text = text[3:]
                if text.endswith("```"):
                    text = text[:-3]
                return FormExtractionResult.model_validate(json.loads(text.strip()))

            async def extract(*, use_thinking: bool) -> FormExtractionResult:
                config = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=FormExtractionResult,
                    temperature=0.1,
                    # Common form answers use the fast path. Omitting this
                    # option on retry restores Gemini's normal reasoning.
                    thinking_config=None if use_thinking else types.ThinkingConfig(thinking_budget=0),
                )
                response = await self.client.aio.models.generate_content(
                    model=self.model, contents=prompt, config=config
                )
                return parse_response(response)

            result = await extract(use_thinking=False)
            field_by_key = {str(field.get("key", "")): field for field in form_fields}
            invalid_extraction = any(
                extracted.key not in field_by_key or (
                    extracted.value not in ("", "__SKIPPED__")
                    and not is_auto_fill_field(field_by_key[extracted.key])
                    and not quick_validate_value(
                        field_by_key[extracted.key],
                        normalize_field_value(field_by_key[extracted.key], extracted.value),
                    )
                )
                for extracted in result.extracted_fields
            )
            # A direct answer that yields nothing, an unknown field, or an
            # invalid typed value is treated as difficult and retried once.
            if last_asked_field and (not result.extracted_fields or invalid_extraction):
                logger.info("Form extraction fast path was ambiguous; retrying with model reasoning")
                result = await extract(use_thinking=True)

            # ── Post-process: sanitize leaked prompt instructions & auto-fill keys ──
            _LEAKED_PROMPT_PHRASES = (
                "tự động điền bằng rag",
                "không hỏi người dùng",
                "trường tự động",
                "không trích xuất vào extracted_fields",
                "nhập thông tin cho ",
            )
            sanitized_extracted = []
            for item in result.extracted_fields:
                f_meta = field_by_key.get(item.key)
                val_low = str(item.value or "").strip().lower()
                if f_meta is not None and is_auto_fill_field(f_meta):
                    logger.warning(f"Dropping LLM extraction for auto-fill field key='{item.key}'")
                    continue
                if any(phrase in val_low for phrase in _LEAKED_PROMPT_PHRASES):
                    logger.warning(f"Dropping leaked internal prompt value for key='{item.key}': {item.value!r}")
                    continue
                sanitized_extracted.append(item)
            if len(sanitized_extracted) != len(result.extracted_fields):
                result = FormExtractionResult(
                    extracted_fields=sanitized_extracted,
                    is_complete=result.is_complete,
                    assistant_reply=result.assistant_reply,
                    next_field_key=result.next_field_key,
                    next_field_name=result.next_field_name,
                )

            # ── Post-process: fix logical inconsistencies ─────────────────────
            # Rule 1: is_complete=True 但 next_field_key không null → fix
            if result.is_complete and result.next_field_key:
                logger.warning(
                    f"LLM returned is_complete=True but next_field_key='{result.next_field_key}' — fixing"
                )
                result = FormExtractionResult(
                    extracted_fields=result.extracted_fields,
                    is_complete=True,
                    assistant_reply=result.assistant_reply,
                    next_field_key=None,
                    next_field_name=None,
                )

            # Rule 2: is_complete=False nhưng assistant_reply chứa "sẵn sàng tải xuống" → fix reply
            if not result.is_complete and (
                "sẵn sàng tải xuống" in result.assistant_reply
                or "đã đủ thông tin" in result.assistant_reply
            ):
                logger.warning("LLM reply inconsistent with is_complete=False — truncating misleading text")
                # Giữ reply nhưng xóa phần misleading
                cleaned = result.assistant_reply
                for phrase in ["Biểu mẫu của bạn đã sẵn sàng", "sẵn sàng để xem và tải xuống", "đã đủ thông tin"]:
                    cleaned = cleaned.replace(phrase, "")
                result = FormExtractionResult(
                    extracted_fields=result.extracted_fields,
                    is_complete=False,
                    assistant_reply=cleaned.strip() or "Xin lỗi, tôi cần thu thập thêm thông tin.",
                    next_field_key=result.next_field_key,
                    next_field_name=result.next_field_name,
                )

            return result

        except Exception as e:
            logger.error(f"Error in FormAgent extraction: {e}", exc_info=True)
            return FormExtractionResult(
                extracted_fields=[],
                is_complete=False,
                assistant_reply="Xin lỗi, tôi đang gặp khó khăn trong việc xử lý thông tin. Bạn có thể cung cấp lại được không?",
                next_field_key=None,
                next_field_name=None,
            )
