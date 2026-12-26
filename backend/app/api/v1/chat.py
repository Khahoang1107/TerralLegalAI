"""
TerraLegalAI — Chat API Endpoints
POST /api/v1/chat           — Gửi câu hỏi, nhận câu trả lời RAG
POST /api/v1/messages/{id}/feedback — Gửi feedback 👍/👎
"""
import logging
import json
import re
from datetime import datetime
from typing import Callable, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import StreamingResponse
import asyncio

from backend.app.core.config import settings
from backend.app.core.cache import get_cached_response, set_cached_response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from backend.app.core.database import get_db
from backend.app.core.security import get_current_user
from backend.app.models.user import User
from backend.app.models.conversation import Conversation, Message
from backend.app.models.form_schema import FormSchema
from backend.app.core.form_flow import (
    apply_flow_rules,
    apply_calculated_fields,
    get_missing_fields,
    order_fields,
    get_one_of_members,
    build_one_of_choice_question,
    is_valid_next_question,
    prepend_group_introduction,
    get_composite_group_members,
    build_composite_group_question,
    extract_composite_address_deterministic,
    finalize_composite_group_turn,
    is_real_value,
    parse_edit_request,
    build_edit_disambiguation_question,
    resolve_pending_edit_choice,
    is_cancel_edit_reply,
    format_field_display_name,
)
import uuid

router = APIRouter()
logger = logging.getLogger(__name__)


# ─── Request / Response schemas ───────────────────────────────────

class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000, description="Câu hỏi của người dùng")
    conversation_id: Optional[str] = Field(None, description="ID cuộc hội thoại (để giữ context)")
    procedure_filter: Optional[str] = Field(
        None,
        description="Filter theo thủ tục: chuyen_nhuong | cap_doi | tang_cho | all",
        pattern="^(chuyen_nhuong|cap_doi|tang_cho|all)$",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "question": "Sang tên sổ đỏ cần giấy tờ gì?",
                "procedure_filter": "chuyen_nhuong",
            }
        }
    }


class CitationSchema(BaseModel):
    source_name: str
    article: str = ""
    clause: str = ""
    text_snippet: str = ""
    relevance_score: float = 0.0


class ChatResponse(BaseModel):
    answer: str
    citations: list[CitationSchema]
    confidence: float
    intent: str
    procedure_type: str
    conversation_id: Optional[str]
    message_id: Optional[str]
    latency_ms: int
    is_fallback: bool = False
    form_completed: bool = False
    form_id: Optional[str] = None
    collected_data: Optional[dict] = None


class FeedbackRequest(BaseModel):
    value: int = Field(..., description="1 = thumbs up, -1 = thumbs down", ge=-1, le=1)


# ─── Dependency: RAG Pipeline ─────────────────────────────────────

def get_rag_pipeline(request: Request):
    """
    Dependency injection cho RAG pipeline.
    Lấy pipeline singleton đã được khởi tạo từ app.state trong lifespan.
    """
    if not hasattr(request.app.state, "rag_pipeline"):
        raise HTTPException(status_code=500, detail="RAG Pipeline is not initialized")
    return request.app.state.rag_pipeline

def get_form_agent(request: Request):
    if not hasattr(request.app.state, "form_agent"):
        raise HTTPException(status_code=500, detail="Form Agent is not initialized")
    return request.app.state.form_agent


# ─── Helper ───────────────────────────────────────────────────────

async def _load_chat_history(
    db: AsyncSession, conversation_id: str, max_messages: int = 20
) -> list[dict]:
    """
    Load lịch sử chat gần nhất của một conversation để đưa vào LLM.
    Load từ cuối lên (ORDER BY DESC, LIMIT n) rồi đảo lại để đảm bảo lấy đúng n tin nhắn MỚI NHẤT.
    """
    stmt = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(max_messages)
    )
    result = await db.execute(stmt)
    messages = result.scalars().all()
    # Đảo lại để có thứ tự tăng dần (cũ → mới)
    return [{"role": m.role, "content": m.content} for m in reversed(messages)]


_NON_BOOL_FIELD_TYPES = {"digit_group", "number", "date", "choice"}
_NON_BOOL_NAME_MARKERS = (
    "lần thứ", "lan thu", "số ", "mã ", "cccd", "cmnd", "hộ chiếu",
    "mã số thuế", "mst", "tên ", "địa chỉ", "ngày", "tháng", "năm",
    "diện tích", "số tiền", "tỷ lệ", "hệ số", "lý do", "nội dung",
    "chi tiết", "ghi chú", "căn cứ", "thông tin",
)
_LEGACY_BOOL_NAME_MARKERS = (
    "duy nhất", "duy nhat", "lần đầu", "lan dau",
    "đồng sở hữu", "dong so huu",
    "đã có giấy", "da co giay", "chưa có giấy", "chua co giay",
    "đã có sổ", "da co so", "chưa có sổ", "chua co so",
)


def is_boolean_like_field(field: dict) -> bool:
    """Nhận diện trường Có/Không mà không nhận nhầm trường số/chữ (VD: 'Bổ sung lần thứ', 'CCCD (trường hợp chưa có MST)')."""
    from backend.app.rag.agent import get_friendly_name

    field_type = str(field.get("type", "string")).strip().lower()
    if field_type in ("boolean", "checkbox"):
        return True
    if field_type in _NON_BOOL_FIELD_TYPES:
        return False

    raw_name = get_friendly_name(field).strip().lower()
    cleaned_name = re.sub(r"\([^)]*\)", " ", raw_name)
    cleaned_name = re.sub(r"\s+", " ", cleaned_name).strip()
    if any(marker in cleaned_name for marker in _NON_BOOL_NAME_MARKERS):
        return False
    return any(marker in cleaned_name for marker in _LEGACY_BOOL_NAME_MARKERS)


_EXACT_SKIP_TOKENS = {
    "k", "ko", "kh", "khg", "hk", "kg", "kô", "khoog", "khôg", "hông", "hong",
    "khong", "không", "chua", "chưa", "no", "none", "skip",
}
_MULTIWORD_SKIP_RE = re.compile(
    r"\b(?:"
    r"chua\s+biet|chưa\s+biết|khong\s+biet|không\s+biết|ko\s+biet|ko\s+biết|k\s+biet|k\s+biết|"
    r"chua\s+ro|chưa\s+rõ|khong\s+ro|không\s+rõ|ko\s+ro|ko\s+rõ|k\s+ro|k\s+rõ|"
    r"bo\s+qua|bỏ\s+qua|de\s+trong|để\s+trống|chua\s+co|chưa\s+có|"
    r"khong\s+co|không\s+có|ko\s+co|ko\s+có|k\s+co|k\s+có|khg\s+co|khg\s+có|"
    r"khong\s+can|không\s+cần|ko\s+can|ko\s+cần|"
    r"de\s+sau|để\s+sau|chua\s+tinh|chưa\s+tính|chua\s+xac\s+dinh|chưa\s+xác\s+định"
    r")\b",
    re.IGNORECASE | re.UNICODE,
)
_POST_COMPLETION_EDIT_RE = re.compile(
    r"\b(sửa|sua|đổi\s*lại|doi\s*lai|cập\s*nhật|cap\s*nhat|thay\s*đổi|thay\s*doi|chỉnh\s*sửa|chinh\s*sua|điền\s*lại|dien\s*lai|xóa\s*(?:bỏ)?|xoa\s*(?:bo)?)\b",
    re.IGNORECASE | re.UNICODE,
)


def handle_targeted_edit_turn(
    question: str,
    form_fields: list[dict],
    collected_data: dict,
    flow_state: dict,
    *,
    is_form_complete: bool,
    last_asked_field: dict | None = None,
) -> dict | None:
    """Handle single-field edits deterministically, asking to clarify when >= 2 matching fields exist.

    Returns None when the message is not a targeted edit (or should fall through to the LLM),
    otherwise returns {"reply": str, "is_complete": bool, "keep_last_asked": bool}.
    """
    from backend.app.rag.agent import (
        get_validation_error_message,
        is_auto_fill_field,
        normalize_field_value,
        quick_validate_value,
    )

    field_map = {str(f.get("key") or ""): f for f in (form_fields or []) if isinstance(f, dict)}
    personal_fields = order_fields([f for f in (form_fields or []) if not is_auto_fill_field(f)])

    def _resume_suffix() -> tuple[str, bool]:
        missing = get_missing_fields(personal_fields, collected_data)
        if not missing:
            return (
                " Bạn có thể nhấn nút **\"Xem & Chỉnh sửa biểu mẫu\"** để kiểm tra và tải xuống.",
                True,
            )
        next_f = (
            field_map.get(str(last_asked_field.get("key") or ""))
            if last_asked_field and str(last_asked_field.get("key") or "") in {str(m.get("key") or "") for m in missing}
            else missing[0]
        ) or missing[0]
        next_q = build_polished_question(next_f, is_first=False, all_fields=personal_fields)
        return f"\n\n---\n💬 **Quay lại biểu mẫu:** {next_q}", False

    def _apply_candidate_value(candidate: dict, raw_val: str) -> dict | None:
        if candidate.get("kind") == "composite":
            comp_id = str(candidate.get("composite_group_id") or "")
            members = get_composite_group_members(form_fields, candidate.get("key") or "")
            det_comp = extract_composite_address_deterministic(raw_val, members)
            if not det_comp:
                return None  # Let LLM split unusual non-standard address
            for m in members:
                mk = str(m.get("key") or "")
                if mk in det_comp:
                    norm_cv = normalize_field_value(field_map[mk], det_comp[mk])
                    if is_auto_fill_field(field_map[mk]) or quick_validate_value(field_map[mk], norm_cv):
                        collected_data[mk] = norm_cv
                elif mk:
                    collected_data[mk] = "__SKIPPED__"
            finalize_composite_group_turn(form_fields, comp_id, collected_data)
            flow_state.pop("pending_edit", None)
            new_flow = apply_flow_rules(form_fields, collected_data, flow_state)
            flow_state["branch_skipped_keys"] = new_flow["branch_skipped_keys"]
            flow_state["group_skipped_keys"] = new_flow["group_skipped_keys"]
            apply_calculated_fields(form_fields, collected_data)
            suffix, done_flag = _resume_suffix()
            return {
                "reply": f"Dạ, tôi đã cập nhật {candidate['display_name']} thành **{raw_val.strip()}** vào biểu mẫu.{suffix}",
                "is_complete": done_flag,
                "keep_last_asked": True,
            }

        target_key = str(candidate.get("key") or "")
        fdef = field_map.get(target_key)
        if not fdef or fdef.get("value_source") == "formula":
            return None

        if not fdef.get("required") and not is_boolean_like_field(fdef) and is_explicit_skip_reply(raw_val):
            collected_data[target_key] = "__SKIPPED__"
            flow_state.pop("pending_edit", None)
            new_flow = apply_flow_rules(form_fields, collected_data, flow_state)
            flow_state["branch_skipped_keys"] = new_flow["branch_skipped_keys"]
            flow_state["group_skipped_keys"] = new_flow["group_skipped_keys"]
            apply_calculated_fields(form_fields, collected_data)
            suffix, done_flag = _resume_suffix()
            return {
                "reply": f"Dạ, tôi đã để trống {candidate['display_name']} trên biểu mẫu.{suffix}",
                "is_complete": done_flag,
                "keep_last_asked": True,
            }

        norm_val = normalize_field_value(fdef, raw_val)
        if not is_auto_fill_field(fdef) and not quick_validate_value(fdef, norm_val):
            err_msg = get_validation_error_message(fdef, norm_val) or "Giá trị vừa nhập chưa hợp lệ, bạn vui lòng nhập lại nhé!"
            flow_state["pending_edit"] = {
                "mode": "awaiting_value",
                "candidate": candidate,
            }
            return {
                "reply": err_msg,
                "is_complete": is_form_complete,
                "keep_last_asked": True,
            }

        collected_data[target_key] = norm_val
        flow_state.pop("pending_edit", None)
        new_flow = apply_flow_rules(form_fields, collected_data, flow_state)
        flow_state["branch_skipped_keys"] = new_flow["branch_skipped_keys"]
        flow_state["group_skipped_keys"] = new_flow["group_skipped_keys"]
        apply_calculated_fields(form_fields, collected_data)
        suffix, done_flag = _resume_suffix()
        return {
            "reply": f"Dạ, tôi đã cập nhật {candidate['display_name']} thành **{norm_val}** vào biểu mẫu.{suffix}",
            "is_complete": done_flag,
            "keep_last_asked": True,
        }

    # 1. Đang chờ người dùng chọn mục hoặc nhập giá trị sửa ở lượt trước
    pending = flow_state.get("pending_edit")
    if isinstance(pending, dict):
        if is_cancel_edit_reply(question):
            flow_state.pop("pending_edit", None)
            suffix, done_flag = _resume_suffix()
            return {
                "reply": f"Dạ, tôi đã hủy thao tác chỉnh sửa và giữ nguyên dữ liệu cũ.{suffix}",
                "is_complete": done_flag,
                "keep_last_asked": True,
            }

        if pending.get("mode") == "awaiting_choice":
            candidates = pending.get("candidates") or []
            chosen = resolve_pending_edit_choice(question, candidates)
            if not chosen:
                return {
                    "reply": "Tôi chưa rõ bạn chọn mục nào. " + build_edit_disambiguation_question(
                        pending.get("category_label") or "thông tin",
                        candidates,
                        pending.get("new_value"),
                    ),
                    "is_complete": is_form_complete,
                    "keep_last_asked": True,
                }
            pending_val = pending.get("new_value")
            if pending_val:
                return _apply_candidate_value(chosen, str(pending_val))
            flow_state["pending_edit"] = {"mode": "awaiting_value", "candidate": chosen}
            cur = f" (hiện tại: `{chosen['current_value']}`)" if chosen.get("current_value") else ""
            return {
                "reply": f"Bạn muốn đổi {chosen['display_name']}{cur} thành giá trị nào ạ?",
                "is_complete": is_form_complete,
                "keep_last_asked": True,
            }

        if pending.get("mode") == "awaiting_value":
            candidate = pending.get("candidate")
            if isinstance(candidate, dict):
                return _apply_candidate_value(candidate, question)

    # 2. Yêu cầu sửa mới (cả khi đang điền dở lẫn sau khi hoàn thành)
    parsed = parse_edit_request(question, form_fields, collected_data)
    if not parsed:
        return None

    if parsed["status"] == "ambiguous":
        flow_state["pending_edit"] = {
            "mode": "awaiting_choice",
            "category_label": parsed["category_label"],
            "candidates": parsed["candidates"],
            "new_value": parsed.get("new_value"),
        }
        return {
            "reply": build_edit_disambiguation_question(
                parsed["category_label"],
                parsed["candidates"],
                parsed.get("new_value"),
            ),
            "is_complete": is_form_complete,
            "keep_last_asked": True,
        }

    # status == "resolved"
    candidate = parsed["candidate"]
    new_val = parsed.get("new_value")
    if not new_val:
        flow_state["pending_edit"] = {"mode": "awaiting_value", "candidate": candidate}
        cur = f" (hiện tại: `{candidate['current_value']}`)" if candidate.get("current_value") else ""
        return {
            "reply": f"Bạn muốn đổi {candidate['display_name']}{cur} thành giá trị nào ạ?",
            "is_complete": is_form_complete,
            "keep_last_asked": True,
        }

    return _apply_candidate_value(candidate, str(new_val))


def is_explicit_skip_reply(text: str) -> bool:
    """Detect genuine skip answers without colliding with normal Vietnamese words containing 'k'."""
    raw = (text or "").strip()
    if not raw:
        return False
    # Concrete numbers or emails are real answers, never skips.
    if re.search(r"[\d@]", raw):
        return False
    cleaned = re.sub(r"[^\w\s]", " ", raw.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return False
    if cleaned in _EXACT_SKIP_TOKENS:
        return True
    words = cleaned.split()
    if len(words) <= 6 and _MULTIWORD_SKIP_RE.search(cleaned):
        return True
    return False


_AMBIGUOUS_REPEATED_FIELD_NAMES = {
    "họ và tên", "họ tên", "tên", "ngày cấp", "nơi cấp", "địa chỉ",
    "điện thoại", "số điện thoại", "email", "mã số thuế", "ngày", "tháng", "năm",
    "diện tích", "số nhà", "đường/phố", "tổ/thôn", "phường/xã", "phường/xã/thị trấn",
    "quận/huyện", "tỉnh/thành phố",
}


def _clean_question_label(raw_name: str, is_opt: bool = False) -> tuple[str, str]:
    """Clean raw field label for natural conversational questions.

    Returns (core_label, trailing_note) without trailing spaces, numbering prefixes
    like '[01]' / '1.1.' / '+ ', or redundant '(nếu có)' when already optional.
    """
    text = " ".join((raw_name or "").split()).strip()
    # Strip mechanical numbering prefixes: "[01] ", "1.2.3. ", "a) ", "+ ", "; "
    text = re.sub(r"^(?:\[\d+(?:\.\d+)*\]|\d+(?:\.\d+)+\.?|[a-z]\)|[+;])\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"\s*:\s*$", "", text).strip()

    note = ""
    m_paren = re.search(r"\s*\(([^()]{2,120})\)\s*$", text)
    if m_paren:
        paren_inner = m_paren.group(1).strip()
        core_candidate = text[: m_paren.start()].strip(" :-")
        if core_candidate:
            text = core_candidate
            if not (is_opt and paren_inner.lower() in {"nếu có", "neu co", "tùy chọn", "tuy chon"}):
                note = paren_inner
    return text or raw_name.strip(), note


def _format_choice_options_list(options: list[str]) -> str:
    """Format choice options cleanly as numbered items so citizens can reply by number or name."""
    lines = [f"{idx}. **{opt}**" for idx, opt in enumerate(options, start=1)]
    return "\n" + "\n".join(lines) + "\n*(Bạn chỉ cần gõ số thứ tự hoặc tên phương án phù hợp nhé)*"


def build_polished_question(
    field: dict,
    is_first: bool = False,
    all_fields: list[dict] | None = None,
) -> str:
    from backend.app.rag.agent import get_friendly_name
    from backend.app.core.form_flow import is_internal_group_label

    raw_field_name = get_friendly_name(field).strip()
    is_opt = not field.get("required")
    core_label, paren_note = _clean_question_label(raw_field_name, is_opt=is_opt)
    fn_lower = core_label.lower()

    if field.get("is_virtual") or str(field.get("key", "")).startswith("section_condition_"):
        reply = str(field.get("name") or field.get("description") or "bạn vui lòng cho biết phương án phù hợp nhé?").strip()
        reply = re.sub(r"\s+", " ", reply)
        if re.fullmatch(r"bạn có\s+không\??", reply.lower()):
            reply = "Bạn có thông tin cho phần này không ạ?"
        if not reply.endswith("?") and not reply.endswith(":"):
            reply += "?"
        vtype = str(field.get("type") or "").lower()
        if vtype in ("boolean", "checkbox") and "có / không" not in reply.lower() and "có/không" not in reply.lower():
            reply = f"{reply} *(Có / Không)*"
        elif vtype == "choice":
            opts = [str(o).strip() for o in (field.get("options") or []) if str(o).strip()]
            if opts:
                reply_cf = reply.casefold()
                mentioned = sum(1 for o in opts if o.casefold() in reply_cf)
                if mentioned < len(opts):
                    reply = f"{reply}{_format_choice_options_list(opts)}"
        if is_first:
            return reply[0].lower() + reply[1:] if len(reply) > 1 else reply
        return reply[0].upper() + reply[1:] if len(reply) > 1 else reply

    # 1. Các trường kiểu Checkbox / Boolean hoặc mang tính xác nhận Có-Không
    if is_boolean_like_field(field):
        if any(k in fn_lower for k in ["thửa duy nhất", "đất duy nhất", "duy nhất"]):
            q = "đây có phải là **thửa đất duy nhất** của bạn không ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["đã có giấy", "có giấy"]):
            q = "thửa đất của bạn **đã có Giấy chứng nhận (Sổ đỏ)** chưa ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["chưa có giấy"]):
            q = "thửa đất của bạn là trường hợp **chưa có Giấy chứng nhận** phải không ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["miễn", "giảm"]):
            q = "trường hợp của bạn có thuộc diện được **miễn hoặc giảm thuế** không ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["đồng sở hữu"]):
            q = "thửa đất này có thuộc diện **đồng sở hữu (nhiều người đứng tên)** không ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["lần đầu"]):
            q = "tờ khai này là **kê khai lần đầu** (không phải khai bổ sung) có phải không ạ? *(Có / Không)*"
        elif any(k in fn_lower for k in ["bổ sung"]):
            q = "đây là **hồ sơ kê khai bổ sung** có phải không ạ? *(Có / Không)*"
        elif fn_lower.startswith(("có", "phải", "được", "đồng ý")):
            q = f"bạn cho biết: **{core_label}**? *(Có / Không)*"
        else:
            q = f"trường hợp của bạn có phải là **{core_label}** không ạ? *(Có / Không)*"

        if not is_first:
            q = q[0].upper() + q[1:]
        return q

    # 2. Các trường thông thường — ưu tiên đúng loại dữ liệu, có ngữ cảnh nhóm logic tự nhiên (không lộ tên nội bộ)
    raw_sec = str(field.get("section_name") or field.get("condition_group_name") or "").strip()
    sec_context = ""
    if raw_sec and not is_internal_group_label(raw_sec):
        norm_core = re.sub(r"\s+", " ", fn_lower)
        # Chỉ gắn thêm *(mục ...)* khi tên trường dễ trùng lặp và thực sự lặp lại trong biểu mẫu
        # (hoặc khi caller không truyền danh sách all_fields để tương thích ngược).
        is_repeated_in_form = True
        if all_fields is not None:
            same_label_count = sum(
                1
                for other in all_fields
                if isinstance(other, dict)
                and not other.get("is_virtual")
                and re.sub(
                    r"\s+",
                    " ",
                    _clean_question_label(get_friendly_name(other).strip(), is_opt=not other.get("required"))[0].lower(),
                ) == norm_core
            )
            is_repeated_in_form = same_label_count > 1
        if is_repeated_in_form and norm_core in _AMBIGUOUS_REPEATED_FIELD_NAMES and raw_sec.lower() not in fn_lower:
            sec_context = f" *(mục {raw_sec})*"

    note_suffix = f" *({paren_note})*" if paren_note else ""
    bold_label = f"**{core_label}**{note_suffix}{sec_context}"
    opt_suffix = " *(nếu không có hoặc chưa rõ, bạn có thể bỏ qua)*" if is_opt else ""

    # Thứ tự kiểm tra chặt chẽ để tránh khớp nhầm (VD: MST trước Người nộp thuế; Ngày sinh trước Năm; ranh giới từ cho tổ/thôn)
    if any(k in fn_lower for k in ["lần thứ", "lan thu"]):
        q = f"hồ sơ này là **{core_label}** mấy ạ? *(ví dụ: 1, 2...)*{opt_suffix}"
    elif any(k in fn_lower for k in ["mã số thuế", "mst"]):
        q = f"bạn vui lòng cho biết {bold_label} là bao nhiêu ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["cccd", "cmnd", "căn cước", "giấy tờ nhân thân", "số định danh", "hộ chiếu"]):
        cccd_hint = " *(số CCCD gồm đúng 12 chữ số)*" if ("cccd" in fn_lower or "giấy tờ nhân thân" in fn_lower) and "hộ chiếu" not in fn_lower else ""
        q = f"bạn vui lòng cung cấp {bold_label} nhé?{cccd_hint}{opt_suffix}"
    elif any(k in fn_lower for k in ["điện thoại", "sđt", "phone", "fax"]):
        has_so_prefix = fn_lower.startswith(("số ", "so ", "sđt"))
        phone_prefix = "" if has_so_prefix else "số "
        q = f"bạn vui lòng cho biết {phone_prefix}{bold_label} nhé?{opt_suffix}"
    elif any(k in fn_lower for k in ["email", "hộp thư", "thư điện tử"]):
        q = f"bạn có **{core_label}**{sec_context} không ạ? *(ví dụ: ten@gmail.com; nếu không có có thể bỏ qua)*"
    elif any(k in fn_lower for k in ["ngày", "thời điểm", "tháng"]) and not fn_lower.startswith("kỳ tính thuế"):
        q = f"{bold_label} là ngày nào *(ngày/tháng/năm)* ạ?{opt_suffix}"
    elif fn_lower.startswith("kỳ tính thuế") or "năm" in fn_lower:
        q = f"{bold_label} là năm nào ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["họ và tên", "họ tên", "tên người", "tên tổ chức", "người nộp thuế", "người sử dụng", "đại lý thuế", "chủ dự án"]) and not any(ex in fn_lower for ex in ["hợp đồng", "địa chỉ"]):
        if any(k in fn_lower for k in ["tổ chức", "đại lý", "chủ dự án", "cơ quan", "đơn vị"]):
            q = f"bạn vui lòng cho biết {bold_label} (cá nhân hoặc tổ chức) nhé?{opt_suffix}"
        else:
            q = f"bạn vui lòng cho biết {bold_label} đầy đủ nhé?{opt_suffix}"
    elif any(k in fn_lower for k in ["diện tích"]):
        unit_hint = "" if ("m2" in fn_lower or "m²" in fn_lower) else " *(m²)*"
        q = f"{bold_label} là bao nhiêu{unit_hint} ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["giá trị", "giá chuyển nhượng", "số tiền", "đơn giá", "thu nhập", "chi phí"]):
        money_hint = "" if any(u in fn_lower for u in ("đồng", "vnđ", "vnd")) else " *(VNĐ)*"
        q = f"{bold_label} là bao nhiêu{money_hint} ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["hạn mức", "tỷ lệ", "hệ số"]):
        q = f"{bold_label} là bao nhiêu ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["thửa đất số", "số thửa", "tờ bản đồ"]):
        q = f"{bold_label} là số mấy ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["số tầng"]):
        q = f"{bold_label} là bao nhiêu tầng ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["số giấy chứng nhận", "số hợp đồng", "hợp đồng đại lý thuế"]):
        q = f"bạn cho biết {bold_label} nhé?{opt_suffix}"
    elif re.search(r"(?:^|[\s/,])(?:số\s*nhà|tòa\s*nhà|toà\s*nhà|ngõ|hẻm|đường|phố|tổ|thôn|ấp|xóm|khóm)(?:$|[\s/,])", fn_lower) and "địa chỉ" not in fn_lower and "thành phố" not in fn_lower:
        q = f"bạn cho biết {bold_label} là gì ạ? *(nếu không có bạn có thể bỏ qua)*"
    elif any(k in fn_lower for k in ["địa điểm", "nơi lập tờ khai", "nơi viết"]) or (
        any(k in fn_lower for k in ["phường", "xã", "quận", "huyện", "tỉnh", "thành phố", "địa chỉ"])
        and not any(k in fn_lower for k in ["cơ quan", "nơi tiếp nhận", "nơi cấp"])
    ):
        q = f"{bold_label} là ở đâu ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["nơi cấp", "nơi lập", "cơ quan", "nơi tiếp nhận"]):
        q = f"{bold_label} là cơ quan / đơn vị nào ạ?{opt_suffix}"
    elif any(k in fn_lower for k in ["loại đất", "mục đích", "nguồn gốc", "kết cấu", "cấp nhà", "loại nhà", "hạng nhà", "nội dung biến động"]):
        q = f"bạn cho biết {bold_label} là gì ạ?{opt_suffix}"
    else:
        q = f"bạn vui lòng cho biết {bold_label} nhé?{opt_suffix}"

    if not is_first:
        q = q[0].upper() + q[1:]
    return q


# ─── Endpoints ────────────────────────────────────────────────────

async def _execute_chat(
    request: ChatRequest,
    req: Request,
    db: AsyncSession,
    current_user: User,
    on_token: Optional[Callable[[str], None]] = None,
) -> ChatResponse:
    """
    Gửi câu hỏi và nhận câu trả lời từ RAG pipeline.

    - Câu hỏi được tìm kiếm trong kho tài liệu đất đai Vĩnh Long
    - Trả lời kèm trích dẫn nguồn cụ thể (điều, khoản, văn bản)
    - Hỗ trợ filter theo loại thủ tục
    - Giữ context hội thoại (multi-turn conversation)
    """
    logger.info(f"Chat request from user {current_user.id}: '{request.question[:80]}'")

    try:
        # 1. Manage Conversation
        conv_record = None
        conversation_id = request.conversation_id
        if not conversation_id:
            conversation_id = str(uuid.uuid4())
            title = request.question[:50] + "..." if len(request.question) > 50 else request.question
            new_conv = Conversation(
                id=conversation_id,
                user_id=current_user.id,
                title=title,
                procedure_type=request.procedure_filter,
            )
            db.add(new_conv)
            await db.flush()  # flush để lấy ID trước khi add message
            conv_record = new_conv
        else:
            # Verify ownership
            stmt = select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.user_id == current_user.id
            )
            existing_conv = await db.scalar(stmt)
            if not existing_conv:
                raise HTTPException(status_code=404, detail="Không tìm thấy cuộc trò chuyện")
            conv_record = existing_conv

        from backend.app.core.intent_router import (
            detect_digression,
            detect_explicit_chat_mode,
            detect_out_of_scope,
            is_legal_lookup_question,
            match_form_intent,
        )
        if detect_out_of_scope(request.question):
            user_msg = Message(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                role="user",
                content=request.question,
            )
            db.add(user_msg)
            answer_text = (
                "Rất tiếc, tôi là Trợ lý AI hỗ trợ tra cứu thông tin và chuẩn bị dự thảo biểu mẫu hành chính đất đai. "
                "Hệ thống không có thẩm quyền pháp lý để ký chứng thực điện tử hay nộp hồ sơ trực tiếp thay cho công dân. "
                "Sau khi hoàn thiện biểu mẫu, bạn vui lòng tải về, kiểm tra lại, ký tên và nộp trực tiếp tại Bộ phận Một cửa "
                "hoặc Cổng Dịch vụ công theo đúng quy định."
            )
            assistant_msg = Message(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                role="assistant",
                content=answer_text,
                intent="out_of_scope",
            )
            db.add(assistant_msg)
            conv_record.updated_at = datetime.utcnow()
            await db.commit()
            return ChatResponse(
                answer=answer_text,
                citations=[],
                confidence=1.0,
                intent="out_of_scope",
                procedure_type="",
                conversation_id=conversation_id,
                message_id=assistant_msg.id,
                latency_ms=15,
                is_fallback=False,
                form_completed=False,
                form_id=None,
                collected_data={},
            )

        if detect_explicit_chat_mode(request.question) == "exit_form":
            prev_data = conv_record.state.get("collected_data", {}) if conv_record.state else {}
            conv_record.state = {"active_form_id": None, "collected_data": prev_data, "flow_state": {}, "is_cancelled": True}
            flag_modified(conv_record, "state")
            user_msg = Message(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                role="user",
                content=request.question,
            )
            db.add(user_msg)
            answer_text = "Dạ, tôi đã hủy tác vụ điền biểu mẫu theo yêu cầu của bạn. Nếu cần hỗ trợ tra cứu quy định pháp luật đất đai hoặc thủ tục khác, bạn cứ hỏi tôi nhé!"
            assistant_msg = Message(
                id=str(uuid.uuid4()),
                conversation_id=conversation_id,
                role="assistant",
                content=answer_text,
                intent="cancel_task",
            )
            db.add(assistant_msg)
            conv_record.updated_at = datetime.utcnow()
            await db.commit()
            return ChatResponse(
                answer=answer_text,
                citations=[],
                confidence=1.0,
                intent="cancel_task",
                procedure_type="",
                conversation_id=conversation_id,
                message_id=assistant_msg.id,
                latency_ms=10,
                is_fallback=False,
                form_completed=False,
                form_id=None,
                collected_data=prev_data,
            )

        # Detect form intent
        is_form_intent = False
        active_form = None
        collected_data = {}
        flow_state: dict = {}
        last_asked_field = None  # {"key": ..., "name": ...} — field asked in previous turn
        invalid_fields: list = []  # field keys where collected value is invalid
        result = None  # FormExtractionResult — only set in form path

        post_completion_edit = False
        if conv_record.state and conv_record.state.get("active_form_id"):
            is_form_intent = True
            form_id = conv_record.state["active_form_id"]
            collected_data = conv_record.state.get("collected_data", {})
            flow_state = conv_record.state.get("flow_state", {})
            last_asked_field = conv_record.state.get("last_asked_field")  # may be None
            invalid_fields = conv_record.state.get("invalid_fields", [])  # persisted from prev turn
            active_form = await db.scalar(select(FormSchema).where(FormSchema.id == form_id))

            # ── Nếu form đã hoàn thành trước đó:
            #    - Đang chờ chọn mục / nhập giá trị sửa (pending_edit) → tiếp tục luồng sửa
            #    - Yêu cầu mở biểu mẫu KHÁC → chuyển sang biểu mẫu mới
            #    - Yêu cầu sửa/đổi thông tin → cho vào luồng form để cập nhật lại collected_data
            #    - Hỏi pháp lý/thủ tục → cho qua RAG (vẫn giữ nguyên biểu mẫu đã hoàn thành)
            #    - Tin nhắn thông thường → nhắc mở & tải biểu mẫu
            if conv_record.state.get("is_complete") and active_form:
                if flow_state.get("pending_edit") or _POST_COMPLETION_EDIT_RE.search(request.question):
                    post_completion_edit = True
                    last_asked_field = None
                else:
                    forms_result = await db.execute(select(FormSchema).where(FormSchema.is_active == True))
                    all_active_forms = forms_result.scalars().all()
                    new_form_match = match_form_intent(request.question, all_active_forms) if all_active_forms else None
                    if new_form_match and str(new_form_match.id) != str(active_form.id):
                        logger.info(f"Switching completed form '{active_form.name}' -> new form '{new_form_match.name}'")
                        active_form = new_form_match
                        collected_data = {}
                        flow_state = {}
                        last_asked_field = None
                        invalid_fields = []
                        conv_record.state = {"active_form_id": str(active_form.id), "collected_data": {}, "flow_state": {}}
                        flag_modified(conv_record, "state")
                        await db.flush()
                    elif (
                        detect_explicit_chat_mode(request.question) == "rag"
                        or detect_digression(request.question) == "ASK_LEGAL"
                    ):
                        is_form_intent = False
                    else:
                        user_msg = Message(
                            id=str(uuid.uuid4()),
                            conversation_id=conversation_id,
                            role="user",
                            content=request.question,
                        )
                        db.add(user_msg)

                        answer_text = "Biểu mẫu của bạn đã hoàn thành! Bạn có thể nhấn nút **\"Xem & Chỉnh sửa biểu mẫu\"** phía trên để xem lại và tải xuống. Nếu cần sửa trường nào hoặc hỏi thêm quy định pháp luật, bạn cứ nhắn trực tiếp cho tôi nhé."
                        assistant_msg = Message(
                            id=str(uuid.uuid4()),
                            conversation_id=conversation_id,
                            role="assistant",
                            content=answer_text,
                            intent="form_filling",
                        )
                        db.add(assistant_msg)
                        conv_record.updated_at = datetime.utcnow()
                        await db.commit()

                        return ChatResponse(
                            answer=answer_text,
                            citations=[],
                            confidence=1.0,
                            intent="form_filling",
                            procedure_type=active_form.procedure_type,
                            conversation_id=conversation_id,
                            message_id=assistant_msg.id,
                            latency_ms=0,
                            is_fallback=False,
                            form_completed=True,
                            form_id=str(active_form.id),
                            collected_data=collected_data,
                        )
            # ─────────────────────────────────────────────────────────────────────
        else:
            # Chỉ gọi Gemini để định tuyến khi người dùng thực sự có ý định
            # điền/tạo biểu mẫu. Trước đây mọi câu hỏi pháp lý đều phải chờ thêm
            # một lượt gọi Gemini này rồi mới tới RAG, làm tăng đáng kể độ trễ.
            forms_result = await db.execute(select(FormSchema).where(FormSchema.is_active == True))
            available_forms = forms_result.scalars().all()
            normalized_question = " ".join(request.question.casefold().split())

            # ── TẦNG 1: KHỚP TRỰC TIẾP Ý ĐỊNH VÀ BIỂU MẪU (DETERMINISTIC FAST MATCH - 0ms) ──
            matched_direct_form = match_form_intent(request.question, available_forms) if available_forms else None

            if matched_direct_form:
                logger.info(f"Direct deterministic form match: {matched_direct_form.name} for question '{request.question}'")
                active_form = matched_direct_form
                is_form_intent = True
                conv_record.state = {"active_form_id": str(active_form.id), "collected_data": {}, "flow_state": {}}
                flag_modified(conv_record, "state")
                await db.flush()
            elif available_forms and not is_legal_lookup_question(request.question):
                # ── TẦNG 2: MỞ RỘNG TỪ KHÓA ĐỜI THƯỜNG VÀ DÙNG GEMINI ROUTER THÔNG MINH ──
                form_intent_markers = (
                    "điền mẫu", "điền biểu mẫu", "điền đơn", "kê khai", "tạo đơn",
                    "làm đơn", "xuất đơn", "điền form", "tạo biểu mẫu", "mở biểu mẫu",
                    "điền tờ khai", "làm tờ khai", "tạo tờ khai", "tờ khai", "khai trước bạ",
                    "khai thuế", "làm thuế", "nộp thuế", "tự khai", "khai báo",
                    "giúp tôi khai", "muốn khai", "cần khai", "cho tôi khai",
                    "giúp tôi điền", "muốn điền", "cần điền", "cho tôi điền",
                    "hỗ trợ khai", "hỗ trợ điền",
                    "viết đơn", "soạn đơn", "soạn tờ khai", "lập tờ khai", "nhập tờ khai",
                )
                has_form_title_keyword = any(
                    any(part in normalized_question for part in f.name.lower().split() if len(part) >= 4)
                    for f in available_forms
                )
                needs_form_router = any(marker in normalized_question for marker in form_intent_markers) or has_form_title_keyword

                if needs_form_router:
                    from google import genai
                    from google.genai import types
                    from backend.app.core.config import settings
                    import json
                    
                    form_list_str = "\n".join([f"- ID: {f.id} | Tên: {f.name} | Loại thủ tục: {f.procedure_type}" for f in available_forms])
                    router_prompt = f"""Bạn là bộ định tuyến ý định cho hệ thống thủ tục đất đai.
Nhiệm vụ: Phân biệt rõ người dùng muốn **BẮT ĐẦU ĐIỀN / LẬP BIỂU MẪU** (`form`) hay chỉ muốn **TRA CỨU QUY ĐỊNH / HỎI THÔNG TIN** (`rag`).

Danh sách các biểu mẫu hiện có trong hệ thống:
{form_list_str}

Bảng đối chiếu ngôn ngữ đời thường và 4 biểu mẫu:
- "đăng ký biến động", "mẫu 18", "sang tên", "đổi sổ đỏ", "cấp đổi sổ", "chuyển nhượng đất", "tặng cho đất" (yêu cầu làm/điền đơn) -> Đơn đăng ký biến động, mẫu số 18
- "khai thuế phi nông nghiệp", "khai thuế đất", "nộp thuế đất", "04/TK-SDDPNN" -> Tờ khai thuế phi nông nghiệp
- "khai trước bạ", "lệ phí trước bạ", "01/LPTB" -> Tờ khai lệ phí trước bạ
- "khai thuế thu nhập cá nhân", "thuế TNCN", "thuế bán nhà", "thuế chuyển nhượng bất động sản", "03/BĐS-TNCN" -> Tờ khai thuế thu nhập cá nhân

Câu hỏi người dùng: "{request.question}"

Quy tắc phân biệt chặt chẽ:
1. Trả về `{{"intent": "form", "form_id": "<id_của_biểu_mẫu>"}}` CHỈ KHI người dùng yêu cầu trực tiếp điền, kê khai, tạo, lập, soạn một biểu mẫu cụ thể trong danh sách.
2. Trả về `{{"intent": "rag", "form_id": null}}` trong TẤT CẢ các trường hợp hỏi thông tin, gồm:
   - Hỏi thành phần hồ sơ, giấy tờ cần chuẩn bị, quy trình/các bước thực hiện.
   - Hỏi thuế suất, lệ phí, cách tính thuế, đối tượng miễn/giảm thuế.
   - Hỏi thời hạn nộp, địa điểm nộp, cơ quan giải quyết, mức phạt chậm nộp.
   - Hỏi hướng dẫn cách ghi/cách điền lý thuyết, hỏi mẫu đơn nào phù hợp, hoặc hỏi có bắt buộc/có cần làm biểu mẫu đó không.
"""
                    try:
                        router_client = genai.Client(api_key=settings.gemini_api_key)
                        router_resp = await router_client.aio.models.generate_content(
                            model='gemini-2.5-flash',
                            contents=router_prompt,
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                temperature=0.0
                            )
                        )
                        router_data = json.loads(router_resp.text)
                        if router_data.get("intent") == "form" and router_data.get("form_id"):
                            selected_id = router_data.get("form_id")
                            active_form = next((f for f in available_forms if str(f.id) == str(selected_id)), None)
                            if active_form:
                                is_form_intent = True
                                conv_record.state = {"active_form_id": str(active_form.id), "collected_data": {}, "flow_state": {}}
                                flag_modified(conv_record, "state")
                                await db.flush()
                    except Exception as e:
                        import logging
                        logging.getLogger(__name__).error(f"Lỗi khi route intent: {e}")

        # 2. Load lịch sử hội thoại (cho multi-turn context)
        chat_history = await _load_chat_history(db, conversation_id)

        # 3. Save User Message
        user_msg = Message(
            id=str(uuid.uuid4()),
            conversation_id=conversation_id,
            role="user",
            content=request.question,
        )
        db.add(user_msg)
        await db.commit()

        # 4. Route intent
        answer_text = ""
        citations = []
        retrieved_chunks = []
        confidence = 1.0
        intent_val = ""
        procedure_val = request.procedure_filter or ""
        latency_ms = 0
        is_fallback = False

        if is_form_intent and active_form:
            form_intro_shown = bool(flow_state.get("form_intro_shown") or last_asked_field)
            import time
            start_time = time.time()
            
            # Tích hợp RAG Context lấy kiến thức luật để tự điền biểu mẫu
            rag_context = ""
            pipeline = None
            try:
                pipeline = get_rag_pipeline(req)
                
                def get_rag_context_sync():
                    query_vector = pipeline.embedding_model.encode_single(active_form.name + " " + active_form.procedure_type)
                    search_proc_type = active_form.procedure_type
                    if search_proc_type in ["chuyen_nhuong", "tang_cho"]:
                        search_proc_type = [search_proc_type, "dang_ky_bien_dong"]
                        
                    raw_results = pipeline.vector_store.search(
                        query_vector=query_vector,
                        top_k=3,
                        procedure_type=search_proc_type,
                        score_threshold=0.6,
                    )
                    return "\n\n".join([r["text"] for r in (raw_results or [])])
                
                rag_context = await asyncio.to_thread(get_rag_context_sync)
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Lỗi khi lấy RAG context cho biểu mẫu: {e}")

            agent = get_form_agent(req)
            from backend.app.core.form_flow import extract_multi_fields_deterministic
            from backend.app.rag.agent import (
                get_friendly_name,
                get_validation_error_message,
                is_auto_fill_field,
                normalize_field_value,
                quick_validate_value,
            )

            field_map: dict = {f.get("key", ""): f for f in (active_form.fields or [])}
            before_edit_snapshot: dict = dict(collected_data)

            # ── SMART EDIT DISAMBIGUATION (tránh sửa nhầm khi biểu mẫu có nhiều trường cùng loại) ──
            targeted_edit = handle_targeted_edit_turn(
                request.question,
                active_form.fields or [],
                collected_data,
                flow_state,
                is_form_complete=bool(conv_record.state and conv_record.state.get("is_complete")),
                last_asked_field=last_asked_field,
            )
            if targeted_edit is not None:
                from backend.app.rag.agent import FormExtractionResult
                flow_state["form_intro_shown"] = form_intro_shown
                conv_record.state = {
                    "active_form_id": str(active_form.id),
                    "collected_data": collected_data,
                    "is_complete": targeted_edit["is_complete"],
                    "last_asked_field": last_asked_field if targeted_edit.get("keep_last_asked") else None,
                    "invalid_fields": invalid_fields,
                    "flow_state": flow_state,
                }
                flag_modified(conv_record, "state")
                await db.commit()
                result = FormExtractionResult(
                    extracted_fields=[],
                    is_complete=targeted_edit["is_complete"],
                    assistant_reply=targeted_edit["reply"],
                    next_field_key=None,
                    next_field_name=None,
                )
                answer_text = targeted_edit["reply"]
                intent_val = "form_filling"
                procedure_val = active_form.procedure_type
                latency_ms = int((time.time() - start_time) * 1000)
                assistant_msg = Message(
                    id=str(uuid.uuid4()),
                    conversation_id=conversation_id,
                    role="assistant",
                    content=answer_text,
                    intent=intent_val,
                    retrieved_chunks=[],
                    citations=[],
                    confidence=1.0,
                    latency_ms=latency_ms,
                    is_fallback=False,
                )
                db.add(assistant_msg)
                conv_record.updated_at = datetime.utcnow()
                await db.commit()
                return ChatResponse(
                    answer=answer_text,
                    citations=[],
                    confidence=1.0,
                    intent=intent_val,
                    procedure_type=procedure_val,
                    conversation_id=conversation_id,
                    message_id=assistant_msg.id,
                    latency_ms=latency_ms,
                    is_fallback=False,
                    form_completed=targeted_edit["is_complete"],
                    form_id=str(active_form.id),
                    collected_data=collected_data,
                )

            raw_det_fields = extract_multi_fields_deterministic(request.question, active_form.fields or [])
            det_fields: dict = {}
            for det_k, det_v in raw_det_fields.items():
                fdef = field_map.get(det_k)
                if not fdef or fdef.get("value_source") == "formula":
                    continue
                if det_v == "__SKIPPED__":
                    det_fields[det_k] = "__SKIPPED__"
                    continue
                norm_det = normalize_field_value(fdef, det_v)
                if is_auto_fill_field(fdef) or quick_validate_value(fdef, norm_det):
                    det_fields[det_k] = norm_det
            if det_fields:
                logger.info(f"Deterministic extraction pre-run captured {len(det_fields)} fields: {list(det_fields.keys())}")
                collected_data.update(det_fields)

            # ── DETERMINISTIC SKIP DETECTION FOR LAST ASKED FIELD ────────────────
            if last_asked_field and last_asked_field.get("key") and not last_asked_field.get("composite_group_id"):
                l_key = last_asked_field["key"]
                l_field = field_map.get(l_key)
                if l_field:
                    is_bool_field = (
                        is_boolean_like_field(l_field)
                        or bool(l_field.get("is_virtual"))
                        or l_key.startswith("section_condition_")
                    )
                    if not is_bool_field:
                        is_optional = not l_field.get("required")
                        l_name_lower = str(l_field.get("name", "")).lower()
                        is_address_subfield = any(sub in l_name_lower for sub in ["số nhà", "đường", "tổ", "thôn", "ngõ", "hẻm", "tòa nhà"])
                        is_skippable_name = any(sub in l_name_lower for sub in ["tỷ lệ", "hệ số", "phân bổ", "email", "đại lý", "hạn mức", "ghi chú"])

                        if (is_optional or is_address_subfield or is_skippable_name) and is_explicit_skip_reply(request.question):
                            logger.info(f"Deterministic skip triggered for field {l_key} ({l_field.get('name')}): user said '{request.question}'")
                            collected_data[l_key] = "__SKIPPED__"
                            det_fields[l_key] = "__SKIPPED__"

            asked_composite_groups = list(flow_state.get("asked_composite_groups", []))
            result = await agent.run_extraction(
                form_name=active_form.name,
                form_fields=active_form.fields,
                collected_data=collected_data,
                chat_history=chat_history,
                user_message=request.question,
                rag_context=rag_context,
                last_asked_field=last_asked_field,
                invalid_fields=invalid_fields,
                rag_pipeline=pipeline,
                asked_composite_groups=asked_composite_groups,
            )
            
            # ── UPDATE collected_data + DATA QUALITY VALIDATION ────────────────
            new_invalid_fields: list = []
            invalid_reasons: dict[str, str] = {}

            for extracted in result.extracted_fields:
                if extracted.key not in field_map or field_map[extracted.key].get("value_source") == "formula":
                    continue
                if not extracted.value:
                    continue
                if extracted.value == "__SKIPPED__":
                    collected_data[extracted.key] = "__SKIPPED__"
                    continue

                field_def = field_map.get(extracted.key, {})
                # Không bao giờ để LLM ghi nguyên văn "bỏ qua" / "không có" / "ko có" vào trường chữ trên biểu mẫu
                if (
                    not is_boolean_like_field(field_def)
                    and field_def.get("type") != "choice"
                    and not field_def.get("is_virtual")
                    and is_explicit_skip_reply(str(extracted.value))
                ):
                    f_name_low = str(field_def.get("name") or "").lower()
                    is_soft_skippable = (
                        not field_def.get("required")
                        or any(
                            sub in f_name_low
                            for sub in (
                                "số nhà", "đường", "tổ", "thôn", "ngõ", "hẻm", "tòa nhà",
                                "tỷ lệ", "hệ số", "phân bổ", "email", "đại lý", "hạn mức",
                                "ghi chú", "miễn", "loại 2", "cấp nhà ở", "diện tích sàn",
                            )
                        )
                    )
                    if is_soft_skippable:
                        collected_data[extracted.key] = "__SKIPPED__"
                    else:
                        new_invalid_fields.append(extracted.key)
                    continue
                # Chuẩn hóa giá trị trước khi validate (boolean → có/không, digit → chỉ số)
                normalized_value = normalize_field_value(field_def, extracted.value)
                # Chỉ validate trường cá nhân (không validate trường tự điền)
                if not is_auto_fill_field(field_def):
                    if not quick_validate_value(field_def, normalized_value):
                        # Giá trị sai kiểu → KHÔNG lưu, đánh dấu invalid kèm lý do rõ ràng để hỏi lại
                        logger.warning(
                            f"Invalid value for '{extracted.key}' ({field_def.get('name', '?')}): "
                            f"'{extracted.value}' (normalized: '{normalized_value}') — removing from collected_data"
                        )
                        collected_data.pop(extracted.key, None)
                        new_invalid_fields.append(extracted.key)
                        reason = get_validation_error_message(field_def, normalized_value)
                        if reason:
                            invalid_reasons[extracted.key] = reason
                        continue

                collected_data[extracted.key] = normalized_value

            # Re-apply deterministic fields to ensure they are never clobbered
            for det_k, det_v in det_fields.items():
                collected_data[det_k] = det_v

            # ── COMPOSITE GROUP POST-EXTRACTION (1 Big Input -> Sub-fields) ──────
            if last_asked_field and last_asked_field.get("composite_group_id"):
                comp_id = str(last_asked_field["composite_group_id"])
                comp_members = get_composite_group_members(active_form.fields or [], last_asked_field.get("key") or "")
                det_comp = extract_composite_address_deterministic(request.question, comp_members)
                for ck, cv in det_comp.items():
                    if ck in field_map and not is_real_value(collected_data.get(ck)):
                        norm_cv = normalize_field_value(field_map[ck], cv)
                        if is_auto_fill_field(field_map[ck]) or quick_validate_value(field_map[ck], norm_cv):
                            collected_data[ck] = norm_cv
                has_any_comp_val = any(
                    is_real_value(collected_data.get(str(m.get("key") or "")))
                    for m in comp_members
                )
                if has_any_comp_val:
                    if comp_id not in asked_composite_groups:
                        asked_composite_groups.append(comp_id)
                    auto_skipped_comp = finalize_composite_group_turn(active_form.fields or [], comp_id, collected_data)
                    if auto_skipped_comp:
                        logger.info(f"Composite group '{comp_id}': auto-skipped optional sub-fields {auto_skipped_comp}")
                elif is_explicit_skip_reply(request.question):
                    unfilled_members = [
                        m for m in comp_members
                        if str(m.get("key") or "")
                        and not is_real_value(collected_data.get(str(m.get("key") or "")))
                        and collected_data.get(str(m.get("key") or "")) != "__SKIPPED__"
                    ]
                    if unfilled_members and all(not m.get("required") for m in unfilled_members):
                        for m in unfilled_members:
                            collected_data[str(m["key"])] = "__SKIPPED__"
                        if comp_id not in asked_composite_groups:
                            asked_composite_groups.append(comp_id)
                        logger.info(f"Composite group '{comp_id}': user skipped all-optional group")

            # Deterministic flow: applies/reopens dependent branches and settles
            # one-of groups.  The provenance lets a later parent answer reopen
            # only values skipped automatically, never a user's explicit skip.
            introduced_groups = flow_state.get("introduced_groups", [])
            flow_state = apply_flow_rules(active_form.fields or [], collected_data, flow_state)
            flow_state["introduced_groups"] = introduced_groups
            flow_state["asked_composite_groups"] = asked_composite_groups
            apply_calculated_fields(active_form.fields or [], collected_data)

            # Kết hợp invalid_fields cũ (chưa được hỏi lại) với mới phát hiện
            # Loại bỏ khỏi invalid_fields những key vừa được điền thành công
            successfully_filled = {e.key for e in result.extracted_fields if e.key in collected_data and collected_data[e.key] != "__SKIPPED__"}
            persisted_invalid = [k for k in invalid_fields if k not in successfully_filled]
            invalid_fields = list(set(persisted_invalid + new_invalid_fields))
            # ─────────────────────────────────────────────────────────────────────

            # ── GROUND-TRUTH COMPLETION CHECK (không tin hoàn toàn vào LLM) ──────
            # Dùng is_auto_fill_field() thay vì check chuỗi [TU_DONG_DIEN] — chính xác hơn
            personal_fields = order_fields([
                f for f in (active_form.fields or [])
                if not is_auto_fill_field(f)
            ])
            
            # 1. Tính toán missing_fields thực sự (sau khi đã chạy cascade logic)
            missing_fields = get_missing_fields(personal_fields, collected_data)
            missing_keys = {f.get("key") for f in missing_fields}
            invalid_fields = [key for key in invalid_fields if key in missing_keys]
            
            invalid_missing = [f for f in missing_fields if f.get("key") in invalid_fields]

            # 2. Đánh giá lại is_complete
            # Form hoàn thành khi không còn field nào trong missing_fields VÀ không có invalid_fields
            all_personal_filled = len(missing_fields) == 0 and not invalid_fields

            if all_personal_filled:
                logger.info("Ground-truth check: all personal fields filled → forcing is_complete=True")
                from backend.app.rag.agent import FormExtractionResult
                if post_completion_edit:
                    changed_items = [
                        (field_map[k], collected_data[k])
                        for k in collected_data
                        if k in field_map
                        and not field_map[k].get("is_virtual")
                        and before_edit_snapshot.get(k) != collected_data.get(k)
                        and collected_data.get(k) != "__SKIPPED__"
                    ]
                    if changed_items:
                        summary = ", ".join(
                            f"**{format_field_display_name(f)}** → **{v}**"
                            for f, v in changed_items[:4]
                        )
                        complete_msg = (
                            f"Dạ, tôi đã cập nhật {summary} vào biểu mẫu. "
                            "Bạn có thể nhấn nút **\"Xem & Chỉnh sửa biểu mẫu\"** để kiểm tra và tải xuống."
                        )
                    else:
                        complete_msg = (
                            "Bạn muốn sửa mục nào và đổi thành giá trị gì ạ? "
                            "(Hoặc bạn có thể nhấn nút **\"Xem & Chỉnh sửa biểu mẫu\"** phía trên để chỉnh trực tiếp từng ô trên biểu mẫu nhé.)"
                        )
                else:
                    complete_msg = "Dạ, tôi đã thu thập đủ thông tin cần thiết để hoàn thiện biểu mẫu. Biểu mẫu của bạn đã sẵn sàng để xem và tải xuống."
                result = FormExtractionResult(
                    extracted_fields=result.extracted_fields,
                    is_complete=True,
                    assistant_reply=complete_msg,
                    next_field_key=None,
                    next_field_name=None,
                )
            else:
                # LLM nói xong nhưng thực tế chưa đủ, HOẶC LLM chưa xong nhưng hỏi sai trường
                next_field = (invalid_missing or missing_fields)[0] if missing_fields else None
                missing_names = [get_friendly_name(f) for f in missing_fields]
                
                # Kiểm tra xem LLM có đang hỏi đúng trường không (tránh trường hợp LLM hỏi vào trường đã bị SKIP bởi logic ở trên)
                llm_asked_valid_field = is_valid_next_question(
                    personal_fields, next_field, result.next_field_key, collected_data
                )
                
                if result.is_complete or not llm_asked_valid_field:
                    if result.is_complete:
                        logger.warning(f"LLM claimed complete but missing: {missing_names} → forcing is_complete=False")
                    else:
                        logger.warning(f"LLM asked for invalid/skipped field {result.next_field_key}, overriding...")
                        
                    from backend.app.rag.agent import FormExtractionResult
                    next_reply = result.assistant_reply
                    if next_field:
                        next_key = str(next_field.get("key") or "")
                        comp_id = str(next_field.get("composite_group_id") or "")
                        if next_key in invalid_reasons:
                            next_reply = invalid_reasons[next_key]
                        elif comp_id and comp_id not in asked_composite_groups and next_key not in invalid_fields:
                            comp_members = [m for m in get_composite_group_members(personal_fields, next_field) if m.get("key") in missing_keys]
                            next_reply = build_composite_group_question(comp_members, is_first=False)
                        else:
                            members = get_one_of_members(personal_fields, next_field)
                            if members and not next_field.get("depends_on"):
                                next_reply = build_one_of_choice_question(members)
                            else:
                                next_reply = build_polished_question(next_field, is_first=False, all_fields=personal_fields)

                    result = FormExtractionResult(
                        extracted_fields=result.extracted_fields,
                        is_complete=False,
                        assistant_reply=next_reply,
                        next_field_key=next_field.get("key") if next_field else None,
                        next_field_name=next_field.get("name") if next_field else None,
                    )
                elif (
                    next_field
                    and last_asked_field
                    and last_asked_field.get("key") == next_field.get("key")
                    and "Quay lại biểu mẫu:" not in result.assistant_reply
                ):
                    # Trường hợp LLM tự từ chối nhưng lặp lại câu hỏi chung chung mà không giải thích rõ lý do
                    next_key = str(next_field.get("key") or "")
                    reason = invalid_reasons.get(next_key) or (
                        get_validation_error_message(
                            next_field,
                            normalize_field_value(next_field, request.question),
                        )
                        if not is_auto_fill_field(next_field)
                        else None
                    )
                    if reason and not any(
                        kw in result.assistant_reply.lower()
                        for kw in ("chữ số", "định dạng", "không hợp lệ", "chưa hợp lệ", "chưa đúng", "sai", "thiếu", "thừa")
                    ):
                        result.assistant_reply = reason
            # ─────────────────────────────────────────────────────────────────────

            # Lưu last_asked_field để lượt sau biết trường nào vừa được hỏi
            new_last_asked = None
            if not result.is_complete and result.next_field_key:
                asked_field = field_map.get(result.next_field_key, {})
                fn_lower = str(asked_field.get("name", "")).lower()
                is_bool_like = is_boolean_like_field(asked_field)
                is_digression_reply = "Quay lại biểu mẫu:" in result.assistant_reply
                is_retry_reply = (
                    result.next_field_key in invalid_fields
                    or bool(last_asked_field and last_asked_field.get("key") == result.next_field_key)
                )
                asked_comp_id = str(asked_field.get("composite_group_id") or "")
                is_new_composite_turn = bool(
                    asked_comp_id
                    and asked_comp_id not in asked_composite_groups
                    and result.next_field_key not in invalid_fields
                    and not is_digression_reply
                )
                comp_members_missing = (
                    [m for m in get_composite_group_members(personal_fields, asked_field) if m.get("key") in missing_keys]
                    if is_new_composite_turn
                    else []
                )

                if is_new_composite_turn and comp_members_missing:
                    if not form_intro_shown:
                        result.assistant_reply = f"Để bắt đầu, {build_composite_group_question(comp_members_missing, is_first=True)}"
                    else:
                        result.assistant_reply = build_composite_group_question(comp_members_missing, is_first=False)
                elif not form_intro_shown:
                    members = get_one_of_members(personal_fields, asked_field)
                    if members and not asked_field.get("depends_on"):
                        result.assistant_reply = build_one_of_choice_question(members)
                    else:
                        result.assistant_reply = f"Để bắt đầu, {build_polished_question(asked_field, is_first=True, all_fields=personal_fields)}"
                elif not is_digression_reply and not is_retry_reply and (
                    is_bool_like
                    or ("là gì" in result.assistant_reply.lower() and not any(k in fn_lower for k in ["số nhà", "đường", "tổ", "thôn", "ngõ", "hẻm"]))
                    or (
                        any(k in fn_lower for k in ["cccd", "căn cước", "giấy tờ nhân thân", "số định danh"])
                        and not any(ex in fn_lower for ex in ["ngày cấp", "nơi cấp", "cơ quan cấp", "hộ chiếu"])
                        and "12" not in result.assistant_reply
                    )
                ):
                    # Chuẩn hóa ngay câu hỏi Có/Không, câu hỏi ngô nghê do LLM sinh ra, hoặc trường CCCD thiếu gợi ý 12 số
                    result.assistant_reply = build_polished_question(asked_field, is_first=False, all_fields=personal_fields)
                elif not is_digression_reply and str(asked_field.get("type") or "").lower() == "choice":
                    opts = [str(o).strip() for o in (asked_field.get("options") or []) if str(o).strip()]
                    if opts and sum(1 for o in opts if o.casefold() in result.assistant_reply.casefold()) < len(opts):
                        result.assistant_reply = f"{result.assistant_reply}{_format_choice_options_list(opts)}"
                result.assistant_reply, flow_state["introduced_groups"] = prepend_group_introduction(
                    active_form.fields or [], result.next_field_key,
                    result.assistant_reply, flow_state.get("introduced_groups", []),
                )
                if not form_intro_shown:
                    result.assistant_reply = (
                        f"Vâng, tôi sẽ hỗ trợ bạn điền **{active_form.name}**. "
                        "Tôi sẽ lần lượt hỏi các thông tin cần thiết để hoàn thiện biểu mẫu."
                        f"\n\n{result.assistant_reply}"
                    )
                    form_intro_shown = True

                if is_new_composite_turn and comp_members_missing:
                    new_last_asked = {
                        "key": result.next_field_key,
                        "name": str(
                            asked_field.get("composite_group_name")
                            or asked_field.get("section_name")
                            or result.next_field_name
                            or result.next_field_key
                        ),
                        "composite_group_id": asked_comp_id,
                        "composite_members": [
                            {
                                "key": m.get("key"),
                                "name": get_friendly_name(m),
                                "required": bool(m.get("required")),
                            }
                            for m in comp_members_missing
                        ],
                    }
                elif is_digression_reply and last_asked_field and last_asked_field.get("composite_group_id"):
                    new_last_asked = last_asked_field
                else:
                    new_last_asked = {
                        "key": result.next_field_key,
                        "name": result.next_field_name or result.next_field_key,
                    }

            flow_state["form_intro_shown"] = form_intro_shown
            # save state — bao gồm invalid_fields để lượt sau biết trường nào cần hỏi lại
            conv_record.state = {
                "active_form_id": str(active_form.id),
                "collected_data": collected_data,
                "is_complete": result.is_complete,
                "last_asked_field": new_last_asked,
                "invalid_fields": invalid_fields,  # MỚI: trường có dữ liệu không hợp lệ
                "flow_state": flow_state,
            }
            flag_modified(conv_record, "state")
            await db.commit()

            answer_text = result.assistant_reply
            intent_val = "form_filling"
            procedure_val = active_form.procedure_type
            latency_ms = int((time.time() - start_time) * 1000)
        else:
            # 4. Call RAG Pipeline — check cache trước
            pipeline = get_rag_pipeline(req)

            # ── Cache lookup ─────────────────────────────────────────────────────
            # A response is only cacheable for the opening turn. Follow-up
            # questions rely on conversation history and must remain unique.
            cached = (
                await get_cached_response(request.question, request.procedure_filter)
                if not request.conversation_id
                else None
            )
            if cached:
                answer_text = cached["answer"]
                intent_val = cached.get("intent", "general")
                procedure_val = cached.get("procedure_type", request.procedure_filter or "")
                confidence = cached.get("confidence", 0.9)
                latency_ms = cached.get("latency_ms", 0)
                is_fallback = cached.get("is_fallback", False)
                citations = [
                    CitationSchema(**c) for c in cached.get("citations", [])
                ]
                retrieved_chunks = cached.get("retrieved_chunks", [])
                logger.info("🎯 Cache HIT — skip RAG pipeline for: %s", request.question[:60])
            else:
                # ── Cache MISS: chạy pipeline ─────────────────────────────────────
                rag_response = await asyncio.to_thread(
                    pipeline.query,
                    question=request.question,
                    procedure_filter=request.procedure_filter,
                    chat_history=chat_history,
                    on_token=on_token,
                )
                answer_text = rag_response.answer
                intent_val = rag_response.intent
                procedure_val = rag_response.procedure_type
                confidence = rag_response.confidence
                latency_ms = rag_response.latency_ms
                is_fallback = rag_response.is_fallback
                retrieved_chunks = [
                    # Qdrant / reranker can return numpy.float32. PostgreSQL JSONB
                    # only accepts native JSON values, so normalise before persisting.
                    {"text": c.text[:200], "score": float(c.score), "source_name": c.source_name}
                    for c in rag_response.retrieved_chunks
                ]
                citations = [
                    CitationSchema(
                        source_name=c.source_name,
                        article=c.article,
                        clause=c.clause,
                        text_snippet=c.text_snippet,
                        relevance_score=c.relevance_score,
                    )
                    for c in rag_response.citations
                ]
                # ── Lưu vào cache (non-blocking, không ảnh hưởng latency) ──────
                if not request.conversation_id:
                    await set_cached_response(
                        question=request.question,
                        procedure_filter=request.procedure_filter,
                        response_data={
                            "answer": answer_text,
                            "intent": intent_val,
                            "procedure_type": procedure_val,
                            "confidence": confidence,
                            "latency_ms": latency_ms,
                            "is_fallback": is_fallback,
                            "citations": [c.model_dump(mode="json") for c in citations],
                            "retrieved_chunks": retrieved_chunks,
                        },
                    )

        # 5. Save Assistant Message (đầy đủ metadata)
        assistant_msg = Message(
            id=str(uuid.uuid4()),
            conversation_id=conversation_id,
            role="assistant",
            content=answer_text,
            intent=intent_val,
            retrieved_chunks=retrieved_chunks,
            citations=[c.model_dump(mode="json") for c in citations],
            confidence=confidence,
            latency_ms=latency_ms,
            is_fallback=is_fallback,
        )
        db.add(assistant_msg)
        conv_record.updated_at = datetime.utcnow()
        await db.commit()

        return ChatResponse(
            answer=answer_text,
            citations=citations,
            confidence=confidence,
            intent=intent_val,
            procedure_type=procedure_val,
            conversation_id=conversation_id,
            message_id=assistant_msg.id,
            latency_ms=latency_ms,
            is_fallback=is_fallback,
            form_completed=(result.is_complete if result is not None else False) if is_form_intent else False,
            form_id=str(active_form.id) if (is_form_intent and active_form) else None,
            collected_data=conv_record.state.get("collected_data") if is_form_intent else None
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Chat error: {e}", exc_info=True)
        
        # Xử lý riêng lỗi hết credits từ Gemini API
        if "429" in str(e) and "RESOURCE_EXHAUSTED" in str(e):
            raise HTTPException(
                status_code=429,
                detail="Hệ thống AI đang tạm hết hạn mức (credits). Vui lòng cấu hình lại API Key hoặc liên hệ quản trị viên."
            )
            
        raise HTTPException(
            status_code=500,
            detail=f"Lỗi xử lý câu hỏi: {str(e)}",
        )


@router.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Compatibility endpoint that returns the complete response as JSON."""
    return await _execute_chat(request, req, db, current_user)


@router.post("/chat/stream")
async def chat_stream(
    request: ChatRequest,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stream answer deltas as NDJSON, followed by one final metadata event."""

    async def event_stream():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

        def on_token(text: str) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, ("delta", text))

        async def run_chat() -> None:
            try:
                response = await _execute_chat(
                    request, req, db, current_user, on_token=on_token
                )
                await queue.put(("done", response.model_dump(mode="json")))
            except HTTPException as exc:
                await queue.put(("error", {"status": exc.status_code, "detail": exc.detail}))
            except Exception:
                logger.exception("Unexpected streaming chat error")
                await queue.put(("error", {"status": 500, "detail": "Lỗi xử lý câu hỏi"}))

        task = asyncio.create_task(run_chat())
        try:
            while True:
                event_type, payload = await queue.get()
                yield json.dumps(
                    {"type": event_type, "data": payload}, ensure_ascii=False
                ) + "\n"
                if event_type in {"done", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/messages/{message_id}/feedback", status_code=200)
async def submit_feedback(
    message_id: str,
    payload: FeedbackRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Gửi feedback 👍 (value=1) hoặc 👎 (value=-1) cho một tin nhắn.
    Chỉ có thể feedback tin nhắn của assistant trong conversation của mình.
    """
    stmt = (
        select(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Message.id == message_id,
            Message.role == "assistant",
            Conversation.user_id == current_user.id,
        )
    )
    message = await db.scalar(stmt)
    if not message:
        raise HTTPException(status_code=404, detail="Không tìm thấy tin nhắn")

    message.feedback = payload.value
    await db.commit()
    return {"message_id": message_id, "feedback": payload.value, "status": "saved"}


@router.get("/chat/suggestions")
async def get_suggestions(procedure: Optional[str] = None):
    """Gợi ý câu hỏi phổ biến theo loại thủ tục."""
    suggestions = {
        "chuyen_nhuong": [
            "Hồ sơ chuyển nhượng quyền sử dụng đất gồm những gì?",
            "Chuyển nhượng đất mất bao lâu?",
            "Nộp hồ sơ chuyển nhượng ở đâu?",
            "Điều kiện để chuyển nhượng quyền sử dụng đất là gì?",
            "Tôi bán đất cho người khác thì thủ tục thế nào?",
        ],
        "cap_doi": [
            "Cấp đổi Giấy chứng nhận cần giấy tờ gì?",
            "Sổ đỏ bị rách thì làm thủ tục gì?",
            "Cấp đổi sổ đỏ mất bao lâu?",
            "Nộp hồ sơ cấp đổi GCN ở đâu?",
            "Lệ phí cấp đổi Giấy chứng nhận là bao nhiêu?",
        ],
        "all": [
            "Sang tên sổ đỏ cần giấy tờ gì?",
            "Ba mẹ cho tôi đất thì cần làm thủ tục gì?",
            "Sổ đỏ bị hỏng thì xin cấp đổi thế nào?",
            "Chuyển nhượng đất mất bao lâu?",
            "Nộp hồ sơ đất đai ở đâu tại Vĩnh Long?",
        ],
    }
    key = procedure if procedure in suggestions else "all"
    return {"suggestions": suggestions[key]}
