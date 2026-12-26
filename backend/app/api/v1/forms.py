from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from typing import List, Dict, Any, Optional
import json
import io
import logging
import asyncio
import os
import uuid
import re
import subprocess
import zipfile
import unicodedata
from urllib.parse import quote
from datetime import datetime
from fastapi.responses import FileResponse, StreamingResponse
from backend.app.core.database import get_db
from backend.app.models.form_schema import FormSchema
from backend.app.models.form_submission import FormSubmission
from backend.app.core.security import get_current_user
from backend.app.models.user import User
from pydantic import BaseModel
import mammoth
import docx
from docx.oxml.ns import qn
from docx.oxml.ns import qn
from docx.enum.text import WD_ALIGN_PARAGRAPH
from lxml import etree
from docxtpl import DocxTemplate
from google import genai
from google.genai import types
from backend.app.core.config import settings
from backend.app.core.form_templates import resolve_template_path, writable_template_path
from backend.app.core.form_template_bindings import bound_template_stream, current_date_rule, normalize_docx_symbols

router = APIRouter(prefix="/forms", tags=["Forms"])
logger = logging.getLogger(__name__)


def _validate_logic_groups(fields: List[Dict[str, Any]]) -> None:
    groups: Dict[str, list] = {}
    for field in fields:
        group = field.get("require_one_of_group")
        if group:
            groups.setdefault(str(group), []).append(field)
    for members in groups.values():
        if len(members) < 2 or any(field.get("type") in ("boolean", "checkbox") for field in members):
            raise HTTPException(status_code=422, detail="Nhóm chọn một cần ít nhất hai trường thông tin, không dùng ô tick.")

class FormSchemaCreate(BaseModel):
    name: str
    procedure_type: str
    fields: List[Dict[str, Any]]
    html_template: str | None = None
    description: str | None = None
    legal_basis: str | None = None

class FormVisualField(BaseModel):
    name: str
    description: str = ""
    required: bool = True
    type: str = "string"
    key: str | None = None  # alias for name
    group_key: str | None = None
    digit_index: int | None = None
    display_order: int | None = None
    is_auto_fill: bool = False
    value_source: str = "user_input"
    auto_rule: str | None = None
    is_virtual: bool = False
    options: List[str] = []
    section_name: str | None = None
    question_group: str | None = None
    composite_group_id: str | None = None
    composite_group_name: str | None = None
    composite_question: str | None = None
    group_depends_on: Any | None = None
    depends_on: Any | None = None
    require_one_of_group: str | None = None
    # Tọa độ vùng trên bản xem trước.  Chúng được lưu cùng field để Admin có
    # thể tiếp tục chỉnh vùng sau khi đã tạo biểu mẫu.
    visual_zones: List[Dict[str, Any]] = []

class FormVisualCreate(BaseModel):
    name: str
    procedure_type: str
    description: str = ""
    html_template: str = ""
    temp_id: str = ""
    mapping: Dict[str, str] = {}
    fields: List[FormVisualField]

class SaveMappingRequest(BaseModel):
    """Lưu ánh xạ số thứ tự vùng trống trên UI -> field key."""
    mapping: Dict[str, str]  # VD: { "1": "ho_ten", "2": "cmnd" }


@router.get("/")
async def get_all_forms(
    procedure_type: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """L y danh s ch bi u m u  ang ho t   ng. C  th  l c theo procedure_type."""
    stmt = select(FormSchema).where(FormSchema.is_active == True)
    if procedure_type:
        stmt = stmt.where(FormSchema.procedure_type == procedure_type)
    result = await db.execute(stmt)
    forms = result.scalars().all()
    return forms

@router.post("/upload")
async def upload_form(
    json_file: UploadFile = File(...),
    docx_file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload bi u m u m i: JSON schema + file DOCX m u.
    N u JSON c  tr  ng 'mapping', backend s  t    ng b m tag Jinja2 v o DOCX.
    """
    try:
        content = await json_file.read()
        data = json.loads(content)

        # Ki m tra validation c  b n
        required_keys = {"name", "procedure_type", "fields"}
        if not required_keys.issubset(data.keys()):
            raise HTTPException(
                status_code=400,
                detail=f"Thi u c c tr  ng b t bu c: {required_keys - data.keys()}"
            )

        form = FormSchema(
            name=data["name"],
            procedure_type=data["procedure_type"],
            fields=data["fields"],
            html_template=data.get("html_template"),
            description=data.get("description"),
            legal_basis=data.get("legal_basis"),
            mapping=data.get("mapping"),
            created_by=str(current_user.id),
        )
        db.add(form)
        await db.commit()
        await db.refresh(form)

        # L u file DOCX g c v o th  m c templates
        template_path = writable_template_path(str(form.id))
        docx_bytes = await docx_file.read()
        with open(template_path, "wb") as f:
            f.write(docx_bytes)

        # N u JSON    k m s n mapping   t    ng b m tag Jinja2 v o DOCX ngay
        if data.get("mapping"):
            _inject_jinja_tags(template_path, data["mapping"])

        return {
            "message": "T i l n bi u m u th nh c ng",
            "form_id": str(form.id),
            "has_mapping": bool(data.get("mapping")),
        }
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="File JSON kh ng h p l ")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


#     Helper: B m tag Jinja2 v o DOCX                              

def _inject_jinja_tags(template_path: str, mapping: Dict[str, str]) -> None:
    stream = bound_template_stream(template_path, mapping)
    with open(template_path, "wb") as template_file:
        template_file.write(stream.getvalue())




def _predict_labels(full_text: str, manual_zone_ids: Optional[List[str]] = None) -> Dict[str, Dict[str, str]]:
    """Gọi Gemini API để suy luận nhãn cho các trường, kèm confidence và section."""
    try:
        client = genai.Client(api_key=settings.gemini_api_key)
        prompt = f"""
Bạn là chuyên gia số hóa biểu mẫu hành chính Việt Nam.
Dưới đây là nội dung của một biểu mẫu có chứa các chỗ trống cần điền. Mỗi chỗ trống đã được tôi thay thế bằng một đánh dấu có dạng [[1]], [[2]], [[3]], v.v. (trong đó số bên trong là ID của chỗ trống).
Nhiệm vụ của bạn là dựa vào ngữ cảnh xung quanh mỗi chỗ trống, đoán xem người dùng cần điền thông tin gì cho chỗ trống đó.

Trả về kết quả dạng mảng JSON gồm các object có cấu trúc:
[
  {{
    "idx": 1,
    "label": "Kỳ khai năm",
    "description": "Năm kê khai thuế",
    "confidence": 0.95,
    "section": "nguoi_nop_thue"
  }}
]

Lưu ý:
- "label": tiếng Việt có dấu, viết hoa chữ cái đầu, tuyệt đối KHÔNG dùng snake_case (VD: Họ và tên, Ngày sinh, Nơi cấp, Trường hợp miễn giảm). Nhãn này sẽ hiển thị trực tiếp cho người dùng cuối.
- "description": mô tả ngắn gọn, dễ hiểu để hướng dẫn người dùng nhập liệu (tiếng Việt có dấu)
- "confidence": float từ 0.0 đến 1.0 — mức độ chắc chắn của bạn về nhãn này
  + 0.9–1.0: rất chắc (có số hiệu rõ ràng, ngữ cảnh rõ)
  + 0.6–0.9: khá chắc
  + 0.0–0.6: không chắc (trường mơ hồ, bị lặp lại, thiếu ngữ cảnh)
- "section": phân loại phần của biểu mẫu:
  + "nguoi_nop_thue": phần người nộp thuế / người kê khai tự điền
  + "thong_tin_dat": thông tin thửa đất, tài sản
  + "tinh_thue": căn cứ tính thuế, diện tích tính thuế
  + "co_quan": phần CƠ QUAN CHỨC NĂNG hoặc CƠ QUAN THUẾ điền (KHÔNG phải người dùng)
  + "khac": các trường khác
- Phải trả về ĐÚNG định dạng JSON mảng, không thêm bất kỳ text nào khác.
- Nếu một trường là phần "II. PHẦN XÁC ĐỊNH CỦA CƠ QUAN CHỨC NĂNG" thì section = "co_quan"
- BẮT BUỘC trả về một object cho MỖI ID trong danh sách vùng vẽ tay bên dưới. Nếu ngữ cảnh chưa đủ rõ, vẫn đặt nhãn ngắn gần đúng (ví dụ "Ngày ký", "Chữ ký người nộp thuế", "Thông tin bổ sung") và confidence dưới 0.6; không được bỏ qua ID.

--- NỘI DUNG BIỂU MẪU ---
{full_text}

--- ID VÙNG VẼ TAY PHẢI ĐẶT NHÃN ---
{", ".join(manual_zone_ids or []) or "Không có"}
"""
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
            ),
        )
        data = json.loads(response.text)
        result = {}
        for item in data:
            result[str(item["idx"])] = {
                "label": item.get("label", ""),
                "description": item.get("description", ""),
                "confidence": float(item.get("confidence", 0.5)),
                "section": item.get("section", "khac"),
            }
        return result
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Lỗi khi dự đoán nhãn bằng Gemini: {e}")
        return {}


def _deduplicate_docx_zip(path: str) -> None:
    """Remove duplicate ZIP entries (e.g. duplicate docProps/core.xml from docxtpl)
    that cause LibreOffice Writer to fail with 'Error: source file could not be loaded'.
    """
    try:
        with zipfile.ZipFile(path, "r") as zin:
            names = zin.namelist()
            if len(names) == len(set(names)):
                return
            entries: Dict[str, bytes] = {}
            for item in zin.infolist():
                entries[item.filename] = zin.read(item.filename)
        tmp_path = f"{path}.dedup.tmp"
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for fname, data in entries.items():
                zout.writestr(fname, data)
        os.replace(tmp_path, path)
    except Exception as exc:
        logger.warning(f"Failed to deduplicate DOCX zip {path}: {exc}")


def _deduplicate_docx_stream(stream: io.BytesIO) -> io.BytesIO:
    """In-memory variant of _deduplicate_docx_zip for StreamingResponse DOCX exports."""
    try:
        stream.seek(0)
        with zipfile.ZipFile(stream, "r") as zin:
            names = zin.namelist()
            if len(names) == len(set(names)):
                stream.seek(0)
                return stream
            entries: Dict[str, bytes] = {}
            for item in zin.infolist():
                entries[item.filename] = zin.read(item.filename)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for fname, data in entries.items():
                zout.writestr(fname, data)
        out.seek(0)
        return out
    except Exception as exc:
        logger.warning(f"Failed to deduplicate DOCX stream: {exc}")
        stream.seek(0)
        return stream


def _cleanup_export_file(path: str) -> None:
    """Xóa file export tạm sau khi đã trả về cho người dùng."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        logger.error(f"Error cleaning up file {path}: {e}")

def _is_checkbox_field(field: Dict[str, Any]) -> bool:
    """Return True if a physical schema field represents a checkbox on the form.

    Recognizes explicit boolean/checkbox types, derived PDF tickboxes (from
    Có/Không + Tự tick X groups), and manually drawn small square visual zones.
    """
    if not isinstance(field, dict):
        return False
    if field.get("is_virtual") or str(field.get("key") or "").startswith("section_condition_"):
        return False
    ftype = str(field.get("type") or "").lower()
    if ftype in ("boolean", "checkbox"):
        return True
    if ftype == "digit_group":
        return False
    if isinstance(field.get("derived_from"), dict) and field["derived_from"].get("field"):
        return True
    zones = field.get("visual_zones") or []
    if zones and all(
        isinstance(z, dict)
        and str(z.get("field_type") or "").lower() != "text"
        and (
            str(z.get("field_type") or "").lower() in ("checkbox", "boolean")
            or int(z.get("idx") or 0) > 10**11
        )
        and 0 < float(z.get("width") or 0) <= 26
        and 0 < float(z.get("height") or 0) <= 26
        and abs(float(z.get("width") or 0) - float(z.get("height") or 0)) <= 8
        for z in zones
    ):
        return True
    return False


def _evaluate_checkbox_value(field: Dict[str, Any], payload: dict) -> bool:
    """Evaluate whether a physical checkbox field should be ticked (X)."""
    true_values = {"có", "co", "yes", "true", "1", "x", "☑", "rồi", "đúng"}
    value = payload.get(field.get("key"))
    if value in (None, "", "__SKIPPED__"):
        value = payload.get(field.get("name"))
    had_explicit_value = value not in (None, "", "__SKIPPED__")
    if not had_explicit_value:
        derived = field.get("derived_from")
        if isinstance(derived, dict) and derived.get("field"):
            parent_val = payload.get(derived["field"])
            if parent_val not in (None, "", "__SKIPPED__"):
                parent_true = (
                    parent_val.strip().casefold() in true_values
                    if isinstance(parent_val, str)
                    else bool(parent_val)
                )
                expected_bool = derived.get("value", True)
                value = (parent_true == bool(expected_bool)) if isinstance(expected_bool, bool) else (
                    str(parent_val).strip().casefold() == str(expected_bool).strip().casefold()
                )
                had_explicit_value = True
    if value in (None, "", "__SKIPPED__"):
        value = False
    if isinstance(value, str):
        is_true = value.strip().casefold() in true_values
    else:
        is_true = bool(value)
    if not is_true and not had_explicit_value:
        dep = field.get("depends_on")
        if dep and isinstance(dep, dict) and dep.get("field"):
            parent_val = payload.get(dep["field"])
            expected_val = dep.get("value")
            # Only infer checked state for legacy string choice-option checkboxes,
            # never for boolean section visibility conditions.
            if (
                parent_val not in (None, "", "__SKIPPED__")
                and isinstance(expected_val, str)
                and expected_val.strip()
            ):
                if str(parent_val).strip().casefold() == expected_val.strip().casefold():
                    is_true = True
    return is_true


def _extract_docx_bound_keys(stream) -> set[str]:
    """Return all field keys bound as {{ key }} or {% if key %} inside a DOCX stream."""
    pos = stream.tell()
    try:
        d = docx.Document(stream)
        texts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for r in t.rows:
                for c in r.cells:
                    texts.extend(p.text for p in c.paragraphs)
        full = "\n".join(texts)
        keys = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", full))
        keys.update(re.findall(r"\{%\s*if\s+(\w+)\s*%\}", full))
        return keys
    except Exception:
        return set()
    finally:
        stream.seek(pos)


def _find_vietnamese_font_path() -> Optional[str]:
    """Locate a Unicode TTF font inside the container/OS for Vietnamese PDF text overlay."""
    candidates = [
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        r"C:\Windows\Fonts\times.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _format_vietnamese_currency_if_applicable(field: dict | None, value: Any) -> Any:
    """Format pure numeric currency fields with Vietnamese thousand dots (e.g. 1.500.000.000)."""
    if not field or not isinstance(value, str):
        return value
    if field.get("type") in ("digit_group", "boolean", "checkbox", "choice"):
        return value
    name_low = str(field.get("name") or "").lower()
    is_money = any(
        kw in name_low
        for kw in ("giá trị", "thu nhập", "thuế tncn", "thuế thu nhập", "số thuế", "số tiền", "đơn giá", "đồng")
    ) and not any(ex in name_low for ex in ("tỷ lệ", "mã số thuế", "mst", "cccd", "cmnd", "điện thoại", "ngày", "tháng", "năm"))
    if not is_money:
        return value
    raw = value.strip().replace(" ", "")
    if re.fullmatch(r"-?\d{4,}", raw):
        sign = "-" if raw.startswith("-") else ""
        digits = raw[1:] if sign else raw
        grouped = f"{int(digits):,}".replace(",", ".")
        return f"{sign}{grouped}"
    return value


def prepare_render_payload(form: FormSchema, payload_dict: dict) -> dict:
    """Chuẩn hóa giá trị boolean, tự tính trường công thức và tách chuỗi cho digit_group."""
    from backend.app.core.form_flow import apply_calculated_fields

    print("DEBUG PAYLOAD_DICT:", payload_dict)
    TRUE_VALUES = {"có", "co", "yes", "true", "1", "x", "☑", "rồi", "đúng"}
    SKIP_LITERALS = {"__skipped__", "bỏ qua", "bo qua", "skip"}
    LEAKED_INTERNAL_PHRASES = (
        "tự động điền bằng rag",
        "không hỏi người dùng",
        "trường tự động",
    )

    working_payload = {}
    for _pk, _pv in dict(payload_dict or {}).items():
        if isinstance(_pv, str) and any(p in _pv.lower() for p in LEAKED_INTERNAL_PHRASES):
            working_payload[_pk] = ""
        else:
            working_payload[_pk] = _pv
    if form and isinstance(form.fields, list):
        apply_calculated_fields(form.fields, working_payload)

    field_types = {}
    field_meta_by_key: dict[str, dict] = {}
    checkbox_keys: set[str] = set()
    if form and isinstance(form.fields, list):
        for f in form.fields:
            if isinstance(f, dict):
                field_types[f.get("name")] = f.get("type")
                if f.get("key"):
                    field_types[f.get("key")] = f.get("type")
                    field_meta_by_key[f["key"]] = f
                if f.get("name"):
                    field_meta_by_key.setdefault(f["name"], f)
                if _is_checkbox_field(f):
                    if f.get("key"):
                        checkbox_keys.add(f["key"])
                    if f.get("name"):
                        checkbox_keys.add(f["name"])
                    
    normalized = {}
    for k, v in working_payload.items():
        is_boolean = field_types.get(k) in ("boolean", "checkbox") or k in checkbox_keys
        
        if isinstance(v, str) and v.strip().lower() in SKIP_LITERALS:
            normalized[k] = ""
        elif is_boolean and isinstance(v, str) and v.strip().lower() in TRUE_VALUES:
            # Times New Roman trên LibreOffice không luôn có glyph ✓; dùng X để
            # ký tự hiển thị chắc chắn ngay bên trong ô vuông của mẫu Word.
            normalized[k] = "X"
        elif is_boolean and isinstance(v, str) and v.strip().lower() in {"không", "khong", "no", "false", "0", "☐"}:
            normalized[k] = ""
        elif isinstance(v, bool):
            normalized[k] = "X" if v else ""
        else:
            normalized[k] = _format_vietnamese_currency_if_applicable(field_meta_by_key.get(k), v)

    # Các ô ngày lập đơn không lấy từ AI hoặc người dùng; luôn dùng ngày xuất
    # biểu mẫu để bảo đảm ngày/tháng/năm đồng nhất.
    if form and isinstance(form.fields, list):
        today = datetime.now()
        date_values = {
            "current_date_day": str(today.day),
            "current_date_month": str(today.month),
            "current_date_year": str(today.year),
        }
        for field in form.fields:
            if isinstance(field, dict) and current_date_rule(field) in date_values:
                normalized[field.get("key", "")] = date_values[current_date_rule(field)]

    mst_nnt_value = ""
    mst_agent_value = ""
    if form and isinstance(form.fields, list):
        digit_groups_counter = {}
        
        for field in form.fields:
            if field.get("type") == "digit_group":
                gk = field.get("group_key") or field.get("name")
                fkey = field.get("key")
                idx = field.get("digit_index")
                
                # Giá trị người dùng nhập có thể nằm trong normalized[gk], normalized[fkey]
                val = normalized.get(gk, "")
                if not val:
                    val = normalized.get(fkey, "")
                if not val:
                    # Hoặc nằm trong normalized[field["name"]] nếu fallback
                    val = normalized.get(field.get("name", ""), "")
                
                if isinstance(val, str) and val:
                    clean_digits = re.sub(r"\D", "", val)
                    if idx is not None:
                        # Trích xuất ký tự số tại vị trí idx (bỏ qua dấu chấm, gạch ngang)
                        if idx < len(clean_digits):
                            normalized[fkey] = clean_digits[idx]
                        else:
                            normalized[fkey] = " "
                    else:
                        normalized[fkey] = clean_digits
                        
                    # Không phụ thuộc vào tên key do AI sinh ra (có thể là
                    # "Mã số thuế" hoặc group_key bị gõ sai). Xác định nguồn
                    # MST trực tiếp từ trường digit_group để điền từng ô.
                    field_name = str(field.get("name") or "").lower()
                    is_agent_mst = "đại lý" in field_name or "dai ly" in field_name
                    if is_agent_mst:
                        mst_agent_value = mst_agent_value or clean_digits
                    else:
                        mst_nnt_value = mst_nnt_value or clean_digits

    # ── Fill mst_N_I variables for templates with digit-box MST fields ──────────
    # Group 1,3 = ma_so_thue (người nộp thuế)
    # Group 2,4 = mst_dai_ly / ma_so_thue_dai_ly_thue (đại lý thuế)
    # Some templates use all 6 groups for both, so we fill all permutations.

    def _fill_mst_groups(mst_str: str, *group_nums):
        clean_str = re.sub(r"\D", "", (mst_str or ""))
        digits = clean_str.strip().ljust(13)
        # Các textbox của mẫu 04/TK-SDDPNN được Word ghi trong XML theo thứ
        # tự khác với vị trí trái→phải trên trang. Đây chỉ là ánh xạ trình bày
        # cho các tag mst_N_I, không ảnh hưởng dữ liệu/AI.
        visual_slot_order = [12, 11, 7, 8, 10, 9, 1, 0, 6, 5, 4, 3, 2]
        for g in group_nums:
            for visual_index, template_index in enumerate(visual_slot_order):
                ch = digits[visual_index] if visual_index < len(digits) else " "
                normalized[f"mst_{g}_{template_index}"] = ch.strip()

    def _field_value_by_name(*needles: str) -> str:
        """Resolve a value even when the admin-labelled field is type string.

        Older labelled forms store digit-box values as a normal text field
        (for example field_9065), so relying on ``type == digit_group`` loses
        the value during Word/PDF rendering.
        """
        for field in form.fields or []:
            if not isinstance(field, dict):
                continue
            label = str(field.get("name") or "").casefold()
            if all(needle.casefold() in label for needle in needles):
                value = normalized.get(field.get("key"))
                if value not in (None, "", "__SKIPPED__"):
                    return str(value)
        return ""

    # In 01/LPTB each visual row is split across two sets of Word textboxes:
    # groups 1+3 are the taxpayer MST, groups 2+4 are the agent MST.
    mst_nnt = (mst_nnt_value or normalized.get("ma_so_thue") or
               normalized.get("mst_nnt") or
               _field_value_by_name("mã số thuế", "người nộp thuế"))
    mst_agent = (mst_agent_value or normalized.get("mst_dai_ly") or
                 normalized.get("ma_so_thue_dai_ly_thue") or
                 normalized.get("mst_dl") or
                 _field_value_by_name("mã số thuế", "đại lý"))
    if mst_nnt:
        _fill_mst_groups(mst_nnt, 1, 3)
    if mst_agent:
        _fill_mst_groups(mst_agent, 2, 4)

    # These aliases are only data sources; the visible output is the digit row.
    for k in ("ma_so_thue", "mst_nnt", "mst_dai_ly",
              "ma_so_thue_dai_ly_thue", "mst_dl"):
        if k in normalized:
            normalized[k] = ""

    # Propagate values of merged visual_zones (ô gộp) to every old mapped DOCX
    # template tag belonging to any zone merged into this field (e.g. zone idx 62
    # -> field_9049 merged into field_9006), so both DOCX and PDF render all merged copies.
    if form and isinstance(form.fields, list) and isinstance(getattr(form, "mapping", None), dict):
        active_field_keys = {
            str(f.get("key") or "")
            for f in form.fields
            if isinstance(f, dict) and f.get("key")
        }
        label_counts: dict[str, int] = {}
        for field in form.fields:
            if isinstance(field, dict) and not field.get("is_virtual") and field.get("name"):
                lbl = str(field["name"])
                label_counts[lbl] = label_counts.get(lbl, 0) + 1
        duplicate_labels = {lbl for lbl, cnt in label_counts.items() if cnt > 1}
        mapping_dict = form.mapping or {}
        for field in form.fields:
            if not isinstance(field, dict):
                continue
            fkey = str(field.get("key") or "")
            if not fkey:
                continue
            val = normalized.get(fkey)
            fname = field.get("name")
            if val in (None, "") and fname and fname not in duplicate_labels:
                val = normalized.get(fname)
            if val in (None, ""):
                continue
            for z in (field.get("visual_zones") or []):
                if not isinstance(z, dict):
                    continue
                z_idx = z.get("idx")
                if z_idx is None:
                    continue
                mapped_key = mapping_dict.get(str(z_idx))
                if mapped_key and mapped_key != fkey and mapped_key not in active_field_keys:
                    normalized[mapped_key] = val

    print("DEBUG NORMALIZED:", normalized)
    return normalized


def _build_render_context(
    form: FormSchema,
    payload: dict,
    template_path: str,
    mode: str = "user",
    is_docx_export: bool = False,
) -> dict:
    """Tạo context đầy đủ cho docxtpl render, ánh xạ hai chiều giữa key và friendly name."""
    import re as _re
    from zipfile import ZipFile as _ZipFile

    normalized = prepare_render_payload(form, payload)

    _var_pat = _re.compile(r'\{\{\s*(\w+)\s*\}\}')
    _tc_pat = _re.compile(r'<w:tc\b[^>]*>.*?</w:tc>', _re.DOTALL)
    _xml_tag_pat = _re.compile(r'<[^>]+>')
    _SKIP = {'True', 'False', 'None', 'loop', 'range', 'lipsum'}
    template_vars: set = set()
    pure_table_cell_vars: set = set()
    try:
        with _ZipFile(bound_template_stream(template_path, form.mapping or {}, form.fields or [])) as _zf:
            for _zname in _zf.namelist():
                if _zname.endswith('.xml'):
                    _xml = _zf.read(_zname).decode('utf-8', errors='ignore')
                    for _m in _var_pat.finditer(_xml):
                        _v = _m.group(1)
                        if not _v.startswith('_') and _v not in _SKIP:
                            template_vars.add(_v)
                    if _zname == 'word/document.xml':
                        for _tc_m in _tc_pat.finditer(_xml):
                            _plain = _xml_tag_pat.sub('', _tc_m.group(0)).strip()
                            _full_m = _re.fullmatch(r'\{\{\s*(\w+)\s*\}\}', _plain)
                            if _full_m:
                                pure_table_cell_vars.add(_full_m.group(1))
    except Exception:
        pass

    fields_list = form.fields or []
    _tvar_to_label: dict = {}
    _tvar_to_field: dict = {}
    _friendly_to_tvar: dict = {}
    _label_counts: dict[str, int] = {}
    for _f in fields_list:
        _fkey = _f.get('key', '') if isinstance(_f, dict) else getattr(_f, 'key', '')
        _fname = _f.get('name', '') if isinstance(_f, dict) else getattr(_f, 'name', '')
        _is_virt = _f.get('is_virtual', False) if isinstance(_f, dict) else getattr(_f, 'is_virtual', False)
        if _fname and not _is_virt:
            _label_counts[_fname] = _label_counts.get(_fname, 0) + 1
        if _fkey:
            _tvar_to_label[_fkey] = _fname or _fkey
            if isinstance(_f, dict):
                _tvar_to_field[_fkey] = _f
        if _fname and _fkey and _fkey != _fname:
            _friendly_to_tvar[_fname] = _fkey
    _duplicate_labels = {lbl for lbl, cnt in _label_counts.items() if cnt > 1}

    context_data: dict = {}

    for _tvar in template_vars:
        _label = _tvar_to_label.get(_tvar, _tvar)
        _fmeta = _tvar_to_field.get(_tvar)
        if _tvar in normalized:
            _val = normalized.get(_tvar) or ''
        elif _label not in _duplicate_labels:
            _val = normalized.get(_label) or ''
        else:
            _val = ''

        has_explicit_digit_groups = any(
            isinstance(_f, dict) and _f.get("type") == "digit_group"
            for _f in fields_list
        )
        is_digit_box = False
        for _f in fields_list:
            if isinstance(_f, dict):
                fkey = _f.get("key", "")
                fname = (_f.get("name", "") or "").lower()
                ftype = _f.get("type", "")
                is_cccd_note = any(ex in fname for ex in ("cmnd", "cccd", "hộ chiếu", "chưa có mã số thuế", "chưa có mst"))
                is_legacy_mst_box = (
                    not has_explicit_digit_groups
                    and "mã số thuế" in fname
                    and not is_cccd_note
                    and any(k in fname for k in ("người nộp thuế", "đại lý"))
                )
                key_matches = (_tvar == fkey) if _tvar in _tvar_to_field else (_label == _f.get("name"))
                if key_matches and (
                    ftype == "digit_group" or is_legacy_mst_box
                ):
                    is_digit_box = True
                    break

        if is_digit_box and not is_docx_export and mode != "template":
            context_data[_tvar] = " "
        elif _fmeta and _fmeta.get("type") == "boolean" and mode != "template":
            if _tvar in pure_table_cell_vars:
                context_data[_tvar] = "☒" if _evaluate_checkbox_value(_fmeta, normalized) else "☐"
            else:
                context_data[_tvar] = "X" if _evaluate_checkbox_value(_fmeta, normalized) else "□"
        elif _val not in ('', None, False):
            context_data[_tvar] = _val
        else:
            if mode == "template":
                context_data[_tvar] = f"[[ {_label} ]]"
            elif _tvar in pure_table_cell_vars:
                context_data[_tvar] = ""
            else:
                context_data[_tvar] = "............"

    for _k, _v in normalized.items():
        _tk = _friendly_to_tvar.get(_k, _k)
        if _tk not in context_data and _k not in context_data:
            context_data[_k] = _v

    return context_data


def _get_live_rendered_docx(doc: Any) -> Any:
    """Return the underlying python-docx Document with a live _body pointer.

    docxtpl.DocxTemplate.render() replaces doc.docx._element.body via map_tree(),
    leaving python-docx's cached _Document__body pointing to the detached pre-render
    body whenever tables/paragraphs were inspected before render() (e.g.
    _find_jinja_table_indices). Never call doc.get_docx() after render() because
    init_docx(reload=True) reloads the unrendered template from disk.
    """
    docx_obj = getattr(doc, "docx", doc)
    if docx_obj is None:
        return doc
    cached_body = getattr(docx_obj, "_Document__body", None)
    live_body = getattr(getattr(docx_obj, "_element", None), "body", None)
    if (
        cached_body is not None
        and live_body is not None
        and getattr(cached_body, "_body", None) is not live_body
    ):
        setattr(docx_obj, "_Document__body", None)
    return docx_obj


def _polish_rendered_tables(doc) -> None:
    """Format dense tax summary tables (such as Table [51] on 03/BĐS-TNCN) for clean printing.

    Prevents mid-number line wrapping in narrow MST/tax columns ([51.3], [51.5], [51.6])
    and centers boxed checkboxes (☒/☐) in [51.7] using DejaVu Sans so LibreOffice renders
    crisp squares matching the rest of the official form.
    """
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Pt

    def _set_run_font(run, font_name: str, size_pt: float) -> None:
        run.font.name = font_name
        run.font.size = Pt(size_pt)
        rPr = run._r.get_or_add_rPr()
        rFonts = rPr.find(qn("w:rFonts"))
        if rFonts is None:
            rFonts = OxmlElement("w:rFonts")
            rPr.insert(0, rFonts)
        for attr in ("ascii", "hAnsi", "cs", "eastAsia"):
            rFonts.set(qn(f"w:{attr}"), font_name)

    docx_obj = _get_live_rendered_docx(doc)
    for table in getattr(docx_obj, "tables", []):
        # Format 2-column official checkbox tables (e.g. [37]-[40], [44.1]-[44.2])
        if len(table.rows) >= 2 and all(len(r.cells) == 2 for r in table.rows):
            col1_vals = [r.cells[1].text.strip() for r in table.rows]
            if col1_vals and all(v in ("☒", "☐", "□", "☑", "X", "x") for v in col1_vals):
                for r in table.rows:
                    cell = r.cells[1]
                    for p in cell.paragraphs:
                        txt = p.text.strip()
                        if txt in ("☒", "☐", "□", "☑", "X", "x"):
                            sym = "☒" if txt in ("X", "x", "☑", "☒") else "☐"
                            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                            if p.runs:
                                p.runs[0].text = sym
                                for run in p.runs[1:]:
                                    run.text = ""
                            else:
                                p.add_run(sym)
                            for run in p.runs:
                                _set_run_font(run, "DejaVu Sans", 12.0)
                continue

        # Format PNN Table [16] (co-owner list: STT | Họ và tên | MST | CMND/CCCD | Tỷ lệ)
        # so 10-digit MST values fit cleanly on 1 line without wrapping the last digit.
        if len(table.rows) >= 2 and len(table.rows[0].cells) == 5:
            hdr_txt = " ".join(c.text.strip().lower() for c in table.rows[0].cells)
            if "stt" in hdr_txt and "mst" in hdr_txt and "tỷ lệ" in hdr_txt:
                for row in table.rows[1:]:
                    for ci, cell in enumerate(row.cells):
                        tcPr = cell._tc.get_or_add_tcPr()
                        old_mar = tcPr.find(qn("w:tcMar"))
                        if old_mar is not None:
                            tcPr.remove(old_mar)
                        tcMar = OxmlElement("w:tcMar")
                        for side, val in (("top", 35), ("bottom", 35), ("left", 20), ("right", 20)):
                            el = OxmlElement(f"w:{side}")
                            el.set(qn("w:w"), str(val))
                            el.set(qn("w:type"), "dxa")
                            tcMar.append(el)
                        tcPr.append(tcMar)
                        for p in cell.paragraphs:
                            p.paragraph_format.left_indent = Pt(0)
                            p.paragraph_format.right_indent = Pt(0)
                            p.paragraph_format.first_line_indent = Pt(0)
                            if ci in (0, 2, 4):
                                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                            for run in p.runs:
                                _set_run_font(run, "Times New Roman", 9.0 if ci in (2, 3) else 10.0)
                continue

        if len(table.rows) < 3:
            continue
        code_row_idx = None
        for r_idx in range(min(4, len(table.rows))):
            row_txt = " ".join(c.text.strip() for c in table.rows[r_idx].cells)
            if "51.1" in row_txt and "51.7" in row_txt:
                code_row_idx = r_idx
                break
        if code_row_idx is None:
            continue

        # Map each column index to its [51.x] code from the code row
        col_codes = [c.text.strip() for c in table.rows[code_row_idx].cells]
        for row in table.rows[code_row_idx + 1:]:
            for ci, cell in enumerate(row.cells):
                code = col_codes[ci] if ci < len(col_codes) else ""
                # Tighten horizontal cell padding so 10-digit MST & 8-figure amounts fit on 1 line
                tcPr = cell._tc.get_or_add_tcPr()
                old_mar = tcPr.find(qn("w:tcMar"))
                if old_mar is not None:
                    tcPr.remove(old_mar)
                tcMar = OxmlElement("w:tcMar")
                for side, val in (("top", 40), ("bottom", 40), ("left", 25), ("right", 25)):
                    el = OxmlElement(f"w:{side}")
                    el.set(qn("w:w"), str(val))
                    el.set(qn("w:type"), "dxa")
                    tcMar.append(el)
                tcPr.append(tcMar)

                # Vertical center for clean tabular alignment
                old_va = tcPr.find(qn("w:vAlign"))
                if old_va is not None:
                    tcPr.remove(old_va)
                tcPr.append(parse_xml(f'<w:vAlign {nsdecls("w")} w:val="center"/>'))

                for p in cell.paragraphs:
                    p.paragraph_format.left_indent = Pt(0)
                    p.paragraph_format.right_indent = Pt(0)
                    p.paragraph_format.first_line_indent = Pt(0)
                    p.paragraph_format.space_before = Pt(0)
                    p.paragraph_format.space_after = Pt(0)

                    txt = p.text.strip()
                    if "51.1" in code or "51.3" in code or "51.4" in code or "51.7" in code:
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    elif "51.5" in code or "51.6" in code:
                        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT

                    # Ensure [51.7] renders a crisp centered boxed checkbox (☒ or ☐)
                    if "51.7" in code and txt in ("X", "x", "☑", "☒", "□", "☐"):
                        sym = "☒" if txt in ("X", "x", "☑", "☒") else "☐"
                        if p.runs:
                            p.runs[0].text = sym
                            for r in p.runs[1:]:
                                r.text = ""
                        else:
                            p.add_run(sym)
                        for r in p.runs:
                            _set_run_font(r, "DejaVu Sans", 12.0)
                    else:
                        for r in p.runs:
                            if "51.3" in code or "51.5" in code or "51.6" in code:
                                _set_run_font(r, "Times New Roman", 9.0)
                            elif "51.8" in code:
                                _set_run_font(r, "Times New Roman", 9.5)
                            else:
                                _set_run_font(r, "Times New Roman", 10.0)


def _render_checkbox_inside_first_visual_box(docx_path: str, checked: bool) -> None:
    """Đặt ký tự X vào textbox của ô checkbox đầu tiên trên file xuất.

    Mẫu 04/TK-SDDPNN vẽ checkbox bằng VML/WPS đè lên text trong dòng, vì thế
    biến Jinja ở dòng chữ bị che khi LibreOffice tạo PDF. Chỉ xử lý file xuất
    tạm; không sửa schema, mapping hay dữ liệu AI.
    """
    marker = (
        '<w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
        '<w:r><w:rPr><w:b/><w:sz w:val="18"/><w:szCs w:val="18"/>'
        f'</w:rPr><w:t>{"X" if checked else ""}</w:t></w:r></w:p>'
    )
    temp_path = f"{docx_path}.checkbox.tmp"
    with zipfile.ZipFile(docx_path, "r") as source, zipfile.ZipFile(temp_path, "w") as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "word/document.xml":
                xml = content.decode("utf-8")
                patched = {"done": False}

                def patch_checkbox(match: re.Match) -> str:
                    block = match.group(0)
                    if patched["done"] or 'cx="144145"' not in block:
                        return block
                    patched["done"] = True
                    return re.sub(
                        r"<w:txbxContent>.*?</w:txbxContent>",
                        f"<w:txbxContent>{marker}</w:txbxContent>",
                        block,
                        flags=re.DOTALL,
                    )

                xml = re.sub(
                    r"<mc:AlternateContent>.*?</mc:AlternateContent>",
                    patch_checkbox,
                    xml,
                    flags=re.DOTALL,
                )
                content = xml.encode("utf-8")
            target.writestr(item, content)
    os.replace(temp_path, docx_path)


def _collect_digit_group_values(form: FormSchema, payload: dict) -> list[str]:
    """Lấy dãy số theo đúng thứ tự các field digit_group do admin cấu hình."""
    values: list[str] = []
    for field in form.fields or []:
        if not isinstance(field, dict) or field.get("type") != "digit_group":
            continue
        value = payload.get(field.get("key")) or payload.get(field.get("name")) or ""
        values.append(re.sub(r"\D", "", str(value)))

    if values:
        return values

    # Backward compatibility: early labelled forms kept visual digit boxes as
    # ordinary string fields.  The PDF overlay still needs those values in the
    # same top-to-bottom order as the two MST rows in mẫu 01/LPTB.
    semantic_rows = (
        ("mã số thuế", "người nộp thuế"),
        ("mã số thuế", "đại lý"),
    )
    for needles in semantic_rows:
        for field in form.fields or []:
            if not isinstance(field, dict):
                continue
            label = str(field.get("name") or "").casefold()
            if not all(needle in label for needle in needles):
                continue
            value = payload.get(field.get("key")) or payload.get(field.get("name")) or ""
            values.append(re.sub(r"\D", "", str(value)))
            break
    return values


def _collect_boolean_control_values(form: FormSchema, payload: dict) -> list[bool]:
    """Return only checkboxes physically present on the Word/PDF template."""
    from backend.app.core.form_flow import order_fields
    values: list[bool] = []
    for field in order_fields(form.fields or []):
        if not _is_checkbox_field(field):
            continue
        values.append(_evaluate_checkbox_value(field, payload))
    return values


def _snap_text_overlay_to_baseline(
    page_obj: Any, zx: float, zy: float, zw: float, zh: float
) -> tuple[float, float, float, float, float, float, float, float]:
    """Align a manually-drawn text overlay zone with the neighboring label's exact baseline & font size.

    Returns (text_x, baseline_y, fontsize, mask_x0, mask_y0, mask_x1, mask_y1, avail_w).
    """
    zcy = zy + zh / 2.0
    best_label = None
    best_score = 1e9
    all_spans: list[dict] = []
    try:
        page_dict = page_obj.get_text("dict")
        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = (span.get("text") or "").strip()
                    if not txt:
                        continue
                    bbox = span.get("bbox")
                    origin = span.get("origin")
                    if not bbox or not origin:
                        continue
                    info = {
                        "text": txt,
                        "x0": float(bbox[0]),
                        "y0": float(bbox[1]),
                        "x1": float(bbox[2]),
                        "y1": float(bbox[3]),
                        "ox": float(origin[0]),
                        "oy": float(origin[1]),
                        "size": float(span.get("size") or 11.0),
                        "is_dots": bool(re.fullmatch(r"[\.\s…_]+", txt)),
                    }
                    all_spans.append(info)
                    if info["is_dots"]:
                        continue
                    scy = (info["y0"] + info["y1"]) / 2.0
                    dy = abs(scy - zcy)
                    # Label must sit to the left of the zone (or slightly overlapping its left edge) on the same line
                    if dy <= 14.0 and info["x1"] <= zx + 24.0:
                        dx = max(0.0, zx - info["x1"])
                        if dx <= 60.0:
                            # Prefer spans closest horizontally & vertically, bonus for ending with ":"
                            score = dy * 3.0 + dx - (8.0 if txt.endswith(":") else 0.0)
                            if score < best_score:
                                best_score = score
                                best_label = info
    except Exception:
        best_label = None

    if best_label is not None:
        fs = min(13.0, max(9.5, best_label["size"]))
        baseline_y = best_label["oy"]
        # If the label span itself ends with trailing dots (e.g. "Ngày sinh: ."),
        # pull the effective right edge back before the dots so no stray "." remains.
        label_right = best_label["x1"]
        raw_ltxt = best_label["text"]
        m_trail = re.search(r"([.\s…_]+)$", raw_ltxt)
        if m_trail and len(raw_ltxt) > len(m_trail.group(1)):
            trail_ratio = len(m_trail.group(1)) / max(1, len(raw_ltxt))
            label_right = best_label["x1"] - (best_label["x1"] - best_label["x0"]) * trail_ratio

        gap = zx - label_right
        if -10.0 <= gap <= 22.0:
            mask_x0 = label_right + 0.5
            text_x = label_right + 3.5
        else:
            mask_x0 = zx - 2.0
            text_x = zx + 1.0

        mask_x1 = max(zx + zw, text_x + 20.0)
        # Cover any contiguous dot-placeholder spans on the exact same baseline inside/touching the zone
        for sp in all_spans:
            if abs(sp["oy"] - baseline_y) > 3.5:
                continue
            if sp["is_dots"] and sp["x0"] >= mask_x0 - 8.0 and sp["x0"] <= mask_x1 + 12.0:
                mask_x0 = min(mask_x0, sp["x0"] - 0.5)
                mask_x1 = max(mask_x1, sp["x1"] + 1.0)
        # Never clip a real label span sitting to the right on the same line,
        # and compute full available width up to the right margin / next right label.
        right_limit = float(page_obj.rect.width) - 45.0
        for sp in all_spans:
            if sp["is_dots"] or abs(sp["oy"] - baseline_y) > 4.0:
                continue
            if sp["x0"] > text_x + 8.0:
                right_limit = min(right_limit, sp["x0"] - 3.0)
                mask_x1 = min(mask_x1, sp["x0"] - 2.5)

        mask_y0 = baseline_y - fs * 0.78
        mask_y1 = baseline_y + fs * 0.22
        return text_x, baseline_y, fs, mask_x0, mask_y0, max(mask_x0 + 10.0, mask_x1), mask_y1, max(30.0, right_limit - text_x)

    fs = min(12.0, max(9.5, zh * 0.78))
    baseline_y = zy + zh - max(2.0, zh * 0.18)
    return zx + 1.0, baseline_y, fs, zx, zy - 1.0, zx + zw, zy + zh + 1.5, max(30.0, zw)


def _draw_centered_digit(digit_page: Any, cell: Any, ch: str) -> None:
    """Draw a single digit centered horizontally and vertically inside an MST box."""
    import fitz
    inner = fitz.Rect(cell.x0 + 1, cell.y0 + 1, cell.x1 - 1, cell.y1 - 1)
    digit_page.draw_rect(inner, color=None, fill=(1, 1, 1), overlay=True)
    if not ch:
        return
    fs = min(11.0, max(8.5, cell.height * 0.62))
    try:
        tw = fitz.Font("helv").text_length(ch, fontsize=fs)
    except Exception:
        tw = fs * 0.56
    cx = (cell.x0 + cell.x1) / 2.0
    cy = (cell.y0 + cell.y1) / 2.0
    digit_page.insert_text(
        fitz.Point(cx - tw / 2.0, cy + fs * 0.35),
        ch,
        fontname="helv",
        fontsize=fs,
        color=(0, 0, 0),
        overlay=True,
    )


def _draw_checkbox_mark(checkbox_page: Any, box: Any, target_type: str, is_checked: bool) -> None:
    """Draw a clean X inside a checkbox rect/glyph when checked."""
    import fitz
    if not is_checked:
        return
    if target_type == "rectangle":
        checkbox_page.draw_rect(box, color=None, fill=(1, 1, 1), overlay=True)
        checkbox_page.draw_rect(box, color=(0, 0, 0), width=0.8, overlay=True)
        x_font_size = min(9.5, max(6.0, box.height * 0.68))
        rc = checkbox_page.insert_textbox(
            box, "X", fontname="hebo",
            fontsize=x_font_size, align=1,
            color=(0, 0, 0), overlay=True,
        )
        if rc < 0:
            cx = (box.x0 + box.x1) / 2.0 - x_font_size * 0.33
            cy = (box.y0 + box.y1) / 2.0 + x_font_size * 0.35
            checkbox_page.insert_text(
                fitz.Point(cx, cy), "X", fontname="hebo",
                fontsize=x_font_size, color=(0, 0, 0), overlay=True,
            )
    else:
        checkbox_page.draw_rect(box, color=None, fill=(1, 1, 1), overlay=True)
        center_x = (box.x0 + box.x1) / 2
        center_y = (box.y0 + box.y1) / 2
        size = min(box.width, box.height)
        if size < 7.0 or size > 16.0:
            size = 10.0
        sq_box = fitz.Rect(center_x - size / 2, center_y - size / 2, center_x + size / 2, center_y + size / 2)
        checkbox_page.draw_rect(sq_box, color=None, fill=(1, 1, 1), overlay=True)
        checkbox_page.draw_rect(sq_box, color=(0, 0, 0), width=0.7, overlay=True)
        x_font_size = max(5.5, size * 0.68)
        rc = checkbox_page.insert_textbox(
            sq_box, "X", fontname="hebo",
            fontsize=x_font_size, align=1,
            color=(0, 0, 0), overlay=True,
        )
        if rc < 0:
            checkbox_page.insert_text(
                fitz.Point(center_x - x_font_size * 0.33, center_y + x_font_size * 0.35),
                "X", fontname="hebo", fontsize=x_font_size, color=(0, 0, 0), overlay=True,
            )


def _overlay_form_controls(
    pdf_path: str,
    digit_values: list[str],
    boolean_values: list[bool],
    *,
    form: Optional[FormSchema] = None,
    payload: Optional[dict] = None,
    bound_keys: Optional[set[str]] = None,
) -> None:
    """Điền control vẽ nổi (checkbox, digit_group) và ô text tự vẽ (visual_zones chưa bind Jinja).

    Ưu tiên khớp theo tọa độ `visual_zones` của từng field (hỗ trợ chính xác các ô
    lặp lại trên nhiều trang như trang 2 & trang 3 và ô tự thêm bằng + Thêm vùng).
    Với biểu mẫu cũ chưa có `visual_zones`, fallback sang khớp tuần tự theo thứ tự đọc.
    """
    import fitz
    from backend.app.core.form_flow import order_fields

    pdf = fitz.open(pdf_path)
    checkbox_targets: list[tuple[int, Any, Any, str]] = []
    digit_rows: list[tuple[int, Any, list[Any]]] = []
    for page_index, control_page in enumerate(pdf):
        rectangles = [drawing["rect"] for drawing in control_page.get_drawings()]
        square_rows: list[list[Any]] = []
        squares = sorted(
            (rect for rect in rectangles if 8 <= rect.width <= 25 and 8 <= rect.height <= 25 and abs(rect.width - rect.height) <= 6),
            key=lambda rect: (rect.y0, rect.x0),
        )
        for square in squares:
            if not square_rows or abs(square_rows[-1][0].y0 - square.y0) > 2:
                square_rows.append([square])
            else:
                square_rows[-1].append(square)

        for row in square_rows:
            if len(row) >= 5:
                unique: list[Any] = []
                for rect in sorted(row, key=lambda item: item.x0):
                    if not unique or abs(unique[-1].x0 - rect.x0) > 3:
                        unique.append(rect)
                digit_rows.append((page_index, control_page, unique))
            else:
                checkbox_targets.extend(
                    (page_index, control_page, rect, "rectangle")
                    for rect in sorted(row, key=lambda item: item.x0)
                )

        import json as _json
        try:
            raw = _json.loads(control_page.get_text("rawjson"))
            for block in raw.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        for char in span.get("chars", []):
                            ch = char.get("c", "")
                            if not ch:
                                continue
                            is_checkbox_glyph = (
                                ch in {"☐", "☑", "□", "■", "☒", "✓", "✔"}
                                or any(0xE000 <= ord(x) <= 0xF8FF for x in ch)
                            )
                            if is_checkbox_glyph:
                                bounds = fitz.Rect(char.get("bbox"))
                                if bounds.width <= 25 and bounds.height <= 25:
                                    checkbox_targets.append((page_index, control_page, bounds, "glyph"))
        except Exception:
            pass

        for word in control_page.get_text("words"):
            text = str(word[4])
            bounds = fitz.Rect(word[:4])
            is_checkbox_glyph = (
                text in {"☐", "☑", "□", "■", "☒", "✓", "✔"}
                or any(0xE000 <= ord(char) <= 0xF8FF for char in text)
            )
            if is_checkbox_glyph and bounds.width <= 25 and bounds.height <= 25:
                checkbox_targets.append((page_index, control_page, bounds, "glyph"))

    checkbox_targets.sort(key=lambda item: (item[0], item[2].y0, item[2].x0))
    deduplicated_targets: list[tuple[int, Any, Any, str]] = []
    for target in checkbox_targets:
        if deduplicated_targets:
            previous = deduplicated_targets[-1]
            if (target[0] == previous[0] and
                    abs(target[2].x0 - previous[2].x0) < 3 and
                    abs(target[2].y0 - previous[2].y0) < 3):
                continue
        deduplicated_targets.append(target)

    # ── 1. Checkbox overlay (prefer visual_zones coordinates, fallback sequential) ──
    claimed_cb_indices: set[int] = set()
    legacy_cb_values: list[bool] = []
    if form is not None and payload is not None:
        for field in order_fields(form.fields or []):
            if not _is_checkbox_field(field):
                continue
            if bound_keys and str(field.get("key") or "") in bound_keys:
                continue
            is_checked = _evaluate_checkbox_value(field, payload)
            zones = [z for z in (field.get("visual_zones") or []) if isinstance(z, dict) and z.get("page")]
            if not zones:
                legacy_cb_values.append(is_checked)
                continue
            full_label = str(field.get("name") or "").strip()
            raw_label = re.sub(r"^\[\d+(?:\.\d+)*\]\s*", "", full_label).strip()
            m_code = re.match(r"^(\[\d+(?:\.\d+)*\])", full_label)
            for z in zones:
                p_idx = int(z.get("page", 1)) - 1
                if p_idx < 0 or p_idx >= len(pdf):
                    continue
                zx = float(z.get("x", 0))
                zy = float(z.get("y", 0))
                zw = max(8.0, float(z.get("width", 12)))
                zh = max(8.0, float(z.get("height", 12)))
                zcx, zcy = zx + zw / 2.0, zy + zh / 2.0

                best_idx = None

                # 1. Explicit bracket-code anchor (e.g. [44.1], [44.2], [18], [20], [34]):
                # Prefer the unclaimed checkbox sitting on the exact same line as the code
                # so vertical reflow never causes [44.1] to accidentally grab [44.2] 20pt away.
                if m_code and len(zones) == 1:
                    code_token = m_code.group(1)
                    for cand_p in [p_idx, p_idx + 1, p_idx - 1]:
                        if cand_p < 0 or cand_p >= len(pdf):
                            continue
                        code_rects = pdf[cand_p].search_for(code_token)
                        if not code_rects:
                            continue
                        lrect = code_rects[0]
                        lcy = (lrect.y0 + lrect.y1) / 2.0
                        best_code_score = 1e9
                        for idx_t, (tp, _, tbox, _) in enumerate(deduplicated_targets):
                            if tp != cand_p or idx_t in claimed_cb_indices:
                                continue
                            tcy = (tbox.y0 + tbox.y1) / 2.0
                            dy = abs(tcy - lcy)
                            if dy < 12.0 and tbox.x0 >= lrect.x0 - 20.0:
                                tcx = (tbox.x0 + tbox.x1) / 2.0
                                score = dy * 4.0 + abs(tcx - zcx) * 0.2
                                if score < best_code_score:
                                    best_code_score = score
                                    best_idx = idx_t
                        if best_idx is not None:
                            break

                # 2. Snap to nearest detected PDF square/glyph within ±22pt on the same page
                if best_idx is None:
                    best_dist = 22.0
                    for idx_t, (tp, _, tbox, _) in enumerate(deduplicated_targets):
                        if tp != p_idx or idx_t in claimed_cb_indices:
                            continue
                        tcx = (tbox.x0 + tbox.x1) / 2.0
                        tcy = (tbox.y0 + tbox.y1) / 2.0
                        dist = ((tcx - zcx) ** 2 + (tcy - zcy) ** 2) ** 0.5
                        if dist < best_dist:
                            best_dist = dist
                            best_idx = idx_t

                if best_idx is None:
                    # 3. Reflow fallback: when earlier filled lines push a checkbox onto the next
                    # page (e.g. [18] Thửa duy nhất moving from Page 1 to Page 2), locate the
                    # field's label text across adjacent pages and snap to the unclaimed PDF
                    # checkbox on that same line.
                    search_terms = []
                    if m_code:
                        search_terms.append(m_code.group(1))
                    if len(raw_label) >= 5:
                        search_terms.append(raw_label)
                    if "thửa duy nhất" in raw_label.lower():
                        search_terms.append("thửa đất duy nhất")
                    for cand_p in [p_idx, p_idx + 1, p_idx - 1]:
                        if cand_p < 0 or cand_p >= len(pdf):
                            continue
                        label_rects = []
                        for term in search_terms:
                            label_rects = pdf[cand_p].search_for(term)
                            if label_rects:
                                break
                        if not label_rects:
                            continue
                        lrect = label_rects[0]
                        lcy = (lrect.y0 + lrect.y1) / 2.0
                        best_reflow_dist = 18.0
                        for idx_t, (tp, _, tbox, _) in enumerate(deduplicated_targets):
                            if tp != cand_p or idx_t in claimed_cb_indices:
                                continue
                            tcy = (tbox.y0 + tbox.y1) / 2.0
                            dy = abs(tcy - lcy)
                            if dy < best_reflow_dist and tbox.x0 >= lrect.x0 - 20.0:
                                best_reflow_dist = dy
                                best_idx = idx_t
                        if best_idx is not None:
                            break

                if best_idx is not None:
                    claimed_cb_indices.add(best_idx)
                    _, cpage, cbox, ctype = deduplicated_targets[best_idx]
                    _draw_checkbox_mark(cpage, cbox, ctype, is_checked)
                elif is_checked:
                    # Draw directly inside the admin-drawn zone rectangle
                    zrect = fitz.Rect(zx, zy, zx + zw, zy + zh)
                    _draw_checkbox_mark(pdf[p_idx], zrect, "rectangle", True)
    else:
        legacy_cb_values = list(boolean_values)

    remaining_cb_targets = [
        target for idx_t, target in enumerate(deduplicated_targets)
        if idx_t not in claimed_cb_indices
    ]
    for (_, checkbox_page, box, target_type), is_checked in zip(remaining_cb_targets, legacy_cb_values):
        _draw_checkbox_mark(checkbox_page, box, target_type, is_checked)

    # ── 2. Digit-group overlay (prefer visual_zones coordinates, fallback sequential) ──
    claimed_digit_row_indices: set[int] = set()
    legacy_digit_values: list[str] = []
    if form is not None and payload is not None:
        seen_digit_groups: set[str] = set()
        for field in order_fields(form.fields or []):
            if not isinstance(field, dict) or field.get("type") != "digit_group":
                continue
            gk = str(field.get("group_key") or field.get("name") or field.get("key") or "")
            if gk in seen_digit_groups:
                continue
            seen_digit_groups.add(gk)
            raw_val = payload.get(field.get("group_key")) or payload.get(field.get("key")) or payload.get(field.get("name")) or ""
            digits = "" if raw_val == "__SKIPPED__" else re.sub(r"\D", "", str(raw_val))
            zones = [z for z in (field.get("visual_zones") or []) if isinstance(z, dict) and z.get("page")]
            if not zones:
                legacy_digit_values.append(digits)
                continue
            for z in zones:
                p_idx = int(z.get("page", 1)) - 1
                zy = float(z.get("y", 0))
                zh = float(z.get("height", 16))
                zcy = zy + zh / 2.0
                best_r_idx = None
                best_dy = 25.0
                for r_idx, (rp, _, cells) in enumerate(digit_rows):
                    if rp != p_idx or r_idx in claimed_digit_row_indices or len(cells) < 2:
                        continue
                    rcy = (cells[0].y0 + cells[0].y1) / 2.0
                    dy = abs(rcy - zcy)
                    if dy < best_dy:
                        best_dy = dy
                        best_r_idx = r_idx
                # Reflow fallback: when earlier filled lines shift a page vertically,
                # snap to the nearest unclaimed digit row on the same page (or adjacent page).
                if best_r_idx is None:
                    for cand_p in (p_idx, p_idx + 1, p_idx - 1):
                        if cand_p < 0 or cand_p >= len(pdf):
                            continue
                        cand_best_dy = 260.0
                        for r_idx, (rp, _, cells) in enumerate(digit_rows):
                            if rp != cand_p or r_idx in claimed_digit_row_indices or len(cells) < 2:
                                continue
                            rcy = (cells[0].y0 + cells[0].y1) / 2.0
                            dy = abs(rcy - zcy)
                            if dy < cand_best_dy:
                                cand_best_dy = dy
                                best_r_idx = r_idx
                        if best_r_idx is not None:
                            break
                if best_r_idx is not None:
                    claimed_digit_row_indices.add(best_r_idx)
                    _, digit_page, cells = digit_rows[best_r_idx]
                    cells_sorted = sorted(cells, key=lambda rect: rect.x0)
                    for index, cell in enumerate(cells_sorted):
                        _draw_centered_digit(digit_page, cell, digits[index] if index < len(digits) else "")
    else:
        legacy_digit_values = list(digit_values)

    remaining_digit_rows = [
        (dpage, cells) for r_idx, (_, dpage, cells) in enumerate(digit_rows)
        if r_idx not in claimed_digit_row_indices and len(cells) >= 2
    ]
    for (digit_page, cells), digits in zip(remaining_digit_rows, legacy_digit_values):
        cells.sort(key=lambda rect: rect.x0)
        for index, cell in enumerate(cells):
            _draw_centered_digit(digit_page, cell, digits[index] if index < len(digits) else "")

    # ── 3. Unbound visual-zone text fields (including manually drawn zones merged into bound fields) ──
    if form is not None and payload is not None and bound_keys is not None:
        font_path = _find_vietnamese_font_path()
        mapping_dict = getattr(form, "mapping", None) or {}
        for field in order_fields(form.fields or []):
            if not isinstance(field, dict) or field.get("is_virtual"):
                continue
            fkey = str(field.get("key") or "")
            if not fkey:
                continue
            if _is_checkbox_field(field) or field.get("type") == "digit_group":
                continue
            raw_val = payload.get(fkey)
            if raw_val in (None, ""):
                raw_val = payload.get(field.get("name"))
            if raw_val in (None, "", "__SKIPPED__"):
                continue
            text_val = str(raw_val).strip()
            if not text_val:
                continue
            zones = [z for z in (field.get("visual_zones") or []) if isinstance(z, dict) and z.get("page")]
            for z in zones:
                z_idx = z.get("idx")
                try:
                    z_idx_int = int(z_idx) if z_idx is not None else None
                except (TypeError, ValueError):
                    z_idx_int = None
                mapped_key = mapping_dict.get(str(z_idx)) if z_idx is not None else None
                # Skip zones already rendered natively via a Jinja tag in the DOCX
                if mapped_key and mapped_key in bound_keys:
                    continue
                if fkey in bound_keys and len(zones) == 1:
                    continue
                if fkey in bound_keys and (z_idx_int is None or z_idx_int <= 10**11):
                    continue
                p_idx = int(z.get("page", 1)) - 1
                if p_idx < 0 or p_idx >= len(pdf):
                    continue
                zx = float(z.get("x", 0))
                zy = float(z.get("y", 0))
                zw = max(20.0, float(z.get("width", 100)))
                zh = max(12.0, float(z.get("height", 14)))
                page_obj = pdf[p_idx]
                text_x, baseline_y, matched_fs, mask_x0, mask_y0, mask_x1, mask_y1, avail_w = _snap_text_overlay_to_baseline(
                    page_obj, zx, zy, zw, zh
                )
                # Measure width with matched font; expand mask right if needed up to avail_w,
                # shrink font slightly only if text exceeds the full available line space.
                fs = matched_fs
                text_w = 0.0
                try:
                    font_obj = fitz.Font(fontfile=font_path) if font_path else fitz.Font("helv")
                    text_w = font_obj.text_length(text_val, fontsize=fs)
                    if text_w > avail_w and text_w > 0:
                        fs = max(8.5, fs * (avail_w / text_w))
                        text_w = font_obj.text_length(text_val, fontsize=fs)
                except Exception:
                    pass
                effective_mask_x1 = min(text_x + avail_w, max(mask_x1, text_x + text_w + 3.0))
                mask_rect = fitz.Rect(mask_x0, mask_y0, effective_mask_x1, mask_y1)
                page_obj.draw_rect(mask_rect, color=None, fill=(1, 1, 1), overlay=True)

                if font_path:
                    page_obj.insert_text(
                        fitz.Point(text_x, baseline_y),
                        text_val,
                        fontname="vnserif",
                        fontfile=font_path,
                        fontsize=fs,
                        color=(0, 0, 0),
                        overlay=True,
                    )
                else:
                    page_obj.insert_text(
                        fitz.Point(text_x, baseline_y),
                        text_val,
                        fontname="helv",
                        fontsize=fs,
                        color=(0, 0, 0),
                        overlay=True,
                    )

    pdf.save(pdf_path + ".overlay")
    pdf.close()
    os.replace(pdf_path + ".overlay", pdf_path)


def _find_jinja_table_indices(doc: Any) -> set[int]:
    """Identify tables already natively bound with Jinja {{ ... }} placeholders."""
    indices: set[int] = set()
    try:
        docx_obj = doc.get_docx() if hasattr(doc, "get_docx") else doc
        for ti, table in enumerate(getattr(docx_obj, "tables", [])):
            if any("{{" in cell.text for row in table.rows for cell in row.cells):
                indices.add(ti)
    except Exception:
        pass
    return indices


def _populate_table_data(
    doc: Any,
    payload: dict,
    form: FormSchema,
    skip_table_indices: Optional[set[int]] = None,
) -> None:
    """Điền dữ liệu danh sách (đồng sở hữu, ...) vào bảng Word (chỉ cho bảng chưa bind Jinja)."""
    import re
    key_to_meta: dict[str, dict] = {}
    if form and isinstance(form.fields, list):
        for f in form.fields:
            if isinstance(f, dict):
                fkey = str(f.get("key") or "").lower().strip()
                fname = str(f.get("name") or "").lower().strip()
                fgk = str(f.get("group_key") or "").lower().strip()
                meta = {"name": fname, "group_key": fgk, "type": str(f.get("type") or "")}
                if fkey:
                    key_to_meta[fkey] = meta
                if fname:
                    key_to_meta[fname] = meta

    entries = []
    for person_idx in range(1, 10):
        p_name = ""
        p_mst = ""
        p_cmnd = ""
        p_ty_le = ""
        for k, v in payload.items():
            if not v or v == "__SKIPPED__":
                continue
            k_str = str(k).lower().strip()
            v_str = str(v).strip()
            meta = key_to_meta.get(k_str, {})
            fname = meta.get("name", "")
            search_str = f"{k_str} {fname} {meta.get('group_key', '')}".strip()

            # Determine person index: look for digits in fname or search_str
            idx_match = re.search(r"(?:đồng sở hữu|dsh|sh|người)\s*(\d+)", search_str)
            if not idx_match:
                idx_match = re.search(r"(\d+)", fname)
            
            if idx_match:
                item_person_idx = int(idx_match.group(1))
            else:
                if any(w in search_str for w in ["đồng sở hữu", "dsh", "tỷ lệ sh", "ty le sh"]):
                    item_person_idx = 1
                else:
                    item_person_idx = -1

            if item_person_idx == person_idx:
                if any(w in search_str for w in ["tên", "người", "tổ chức", "chu_so_huu"]) and any(w in search_str for w in ["đồng sở hữu", "dsh", "đồng"]):
                    p_name = v_str
                elif any(w in search_str for w in ["mst", "mã số thuế", "ma_so_thue"]):
                    p_mst = v_str
                elif any(w in search_str for w in ["cmnd", "cccd", "hộ chiếu", "hc"]):
                    p_cmnd = v_str
                elif any(w in search_str for w in ["tỷ lệ", "ty le", "ty_le", "phần trăm", "%"]):
                    p_ty_le = v_str if "%" in v_str else f"{v_str}%"

        if p_name or p_mst or p_cmnd or p_ty_le:
            entries.append({
                "stt": str(person_idx),
                "name": p_name,
                "mst": p_mst,
                "cmnd": p_cmnd,
                "ty_le": p_ty_le
            })

    skip_set = skip_table_indices or set()
    live_docx = _get_live_rendered_docx(doc)
    for ti, table in enumerate(getattr(live_docx, "tables", [])):
        if ti in skip_set:
            continue
        if len(table.rows) >= 2 and any(re.search(r"\[\d+\.\d+\]", c.text) for c in table.rows[1].cells):
            continue
        header_text = " ".join(c.text.lower() for c in table.rows[0].cells) if table.rows else ""
        if "đồng sở hữu" in header_text or ("sở hữu" in header_text and "tỷ lệ" in header_text):
            for idx, entry in enumerate(entries):
                row_idx = idx + 1
                if row_idx < len(table.rows):
                    row = table.rows[row_idx]
                else:
                    row = table.add_row()
                
                cols = len(row.cells)
                if cols >= 5:
                    vals = [entry["stt"], entry["name"], entry["mst"], entry["cmnd"], entry["ty_le"]]
                    for c_idx, val in enumerate(vals):
                        cell = row.cells[c_idx]
                        cell.text = val
                        if cell.paragraphs:
                            p = cell.paragraphs[0]
                            if c_idx in (0, 4):
                                p.alignment = 1

            # Blank out any remaining unused template rows in this co-owner table
            for unused_row in table.rows[len(entries) + 1:]:
                for cell in unused_row.cells:
                    cell.text = ""




#     Endpoints                                                     

@router.get("/{form_id}")
async def get_form(
    form_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Lấy chi tiết một biểu mẫu theo ID."""
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Không tìm thấy biểu mẫu")
    from backend.app.core.form_flow import order_fields
    if form.fields and isinstance(form.fields, list):
        form.fields = order_fields(form.fields)
    return form


@router.delete("/{form_id}")
async def delete_form(
    form_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Soft-delete:   t is_active=False thay v  x a h n kh i DB."""
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Kh ng t m th y bi u m u")

    form.is_active = False
    await db.commit()
    return {"message": "Đã ẩn biểu mẫu (soft delete)", "form_id": form_id}


class FormUpdateRequest(BaseModel):
    name: str
    procedure_type: str
    description: str = ""
    fields: Optional[list] = None


@router.put("/{form_id}")
async def update_form(
    form_id: str,
    data: FormUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cập nhật tên, loại thủ tục, mô tả và các nhãn (fields) của biểu mẫu."""
    if data.fields is not None:
        _validate_logic_groups(data.fields)
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Không tìm thấy biểu mẫu")

    form.name = data.name
    form.procedure_type = data.procedure_type
    form.description = data.description
    if data.fields is not None:
        form.fields = data.fields
    await db.commit()
    await db.refresh(form)
    return {"message": "Cập nhật thành công", "form_id": str(form.id)}

@router.put("/{form_id}/template")
async def update_form_template(
    form_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Ghi đè file DOCX mẫu mới cho biểu mẫu đã có."""
    if not file.filename.endswith('.docx'):
        raise HTTPException(status_code=400, detail="Chỉ chấp nhận định dạng .docx")
    
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Không tìm thấy biểu mẫu")

    template_path = writable_template_path(str(form.id))
    raw_template_path = writable_template_path(f"{form.id}_raw")
    content = await file.read()
    with open(template_path, "wb") as f:
        f.write(content)
    with open(raw_template_path, "wb") as f:
        f.write(content)

    import shutil
    for d in [os.path.join("data", "templates"), os.path.join("backend", "data", "templates")]:
        try:
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, f"{form.id}.docx")
            p_raw = os.path.join(d, f"{form.id}_raw.docx")
            if os.path.abspath(p) != os.path.abspath(template_path):
                shutil.copy2(template_path, p)
            if os.path.abspath(p_raw) != os.path.abspath(raw_template_path):
                shutil.copy2(raw_template_path, p_raw)
        except Exception:
            pass

    if form.mapping:
        try:
            _inject_jinja_tags(template_path, form.mapping)
            for d in [os.path.join("data", "templates"), os.path.join("backend", "data", "templates")]:
                try:
                    p = os.path.join(d, f"{form.id}.docx")
                    if os.path.abspath(p) != os.path.abspath(template_path):
                        shutil.copy2(template_path, p)
                except Exception:
                    pass
        except Exception:
            pass

    return {"message": "Đã cập nhật file Word mẫu", "form_id": str(form.id), "filename": file.filename}


from docxtpl import DocxTemplate
from fastapi.responses import StreamingResponse
import io

class GenerateFormRequest(BaseModel):
    data: dict

@router.post("/{form_id}/generate")
async def generate_form(
    form_id: str,
    payload: GenerateFormRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    form = await db.scalar(select(FormSchema).where(FormSchema.id == form_id))
    if not form:
        raise HTTPException(status_code=404, detail="Không tìm thấy biểu mẫu")
        
    template_path = resolve_template_path(
        str(form.id), expected_fields=form.fields or [], form_name=form.name
    )
    if not template_path:
        raise HTTPException(status_code=404, detail="Không tìm thấy file DOCX gốc")
        
    try:
        tpl_stream = bound_template_stream(template_path, form.mapping or {}, form.fields or [])
        doc = DocxTemplate(tpl_stream)
        
        # Build robust render context mapping both keys and labels
        render_context = _build_render_context(
            form=form,
            payload=payload.data,
            template_path=template_path,
            mode="user",
            is_docx_export=True,
        )
        jinja_tables = _find_jinja_table_indices(doc)
        doc.render(render_context)
        _populate_table_data(doc, payload.data, form, skip_table_indices=jinja_tables)
        _polish_rendered_tables(doc)
        
        file_stream = io.BytesIO()
        doc.save(file_stream)
        file_stream = _deduplicate_docx_stream(file_stream)
        
        clean_form_name = form.name or "Bieu_mau"
        safe_ascii = re.sub(r'[^\w\-.]', '_', unicodedata.normalize('NFKD', clean_form_name).encode('ASCII', 'ignore').decode('ASCII')).strip('_') or "bieu_mau"
        encoded_filename = quote(f"{clean_form_name}.docx")
        content_disposition = f"attachment; filename=\"{safe_ascii}.docx\"; filename*=utf-8''{encoded_filename}"

        headers = {
            'Content-Disposition': content_disposition,
            'Access-Control-Expose-Headers': 'Content-Disposition'
        }
        return StreamingResponse(
            file_stream, 
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", 
            headers=headers
        )
    except Exception as e:
        logger.error(f"Error generating DOCX: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi khi tạo văn bản: {str(e)}")

@router.post("/{form_id}/save-mapping")
async def save_mapping(
    form_id: str,
    body: SaveMappingRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    L u  nh x  (blank_idx   field_key) sau khi admin g n nh n tr n UI.
    Backend t    ng b m tag Jinja2 v o file DOCX t  ng  ng.
    """
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Kh ng t m th y bi u m u")

    template_path = resolve_template_path(
        form_id, expected_fields=form.fields or [], form_name=form.name
    )
    if not template_path:
        raise HTTPException(status_code=404, detail="Kh ng t m th y file DOCX m u")

    try:
        _inject_jinja_tags(template_path, body.mapping)
        form.mapping = body.mapping
        await db.commit()
        return {
            "message": "L u mapping th nh c ng v     b m tag v o DOCX",
            "form_id": form_id,
            "total_mapped": len(body.mapping),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"L i khi b m tag v o DOCX: {str(e)}")


@router.post("/export/{form_id}")
async def export_form(
    form_id: str,
    payload: dict,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    format: str = Query(default="docx", pattern="^(docx|pdf)$"),
):
    """
    Sinh file t  bi u m u v i d  li u ng  i d ng cung c p.
    - Validation: Ki m tra c c field required ph i    c  i n   .
    - Format: H  tr  ?format=docx (m c   nh) ho c ?format=pdf.
    - L u l ch s  xu t   n v o b ng form_submissions.
    - T    ng d n d p file t m sau khi tr  v .
    """
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Kh ng t m th y bi u m u")

    #    1. Validation: ki m tra c c tr  ng required               
    if isinstance(form.fields, list):
        # Track which group_keys have already been checked to avoid duplicate errors
        _checked_groups: set = set()
        missing = []
        for f in form.fields:
            if not f.get("required", False):
                continue
            ftype = f.get("type", "text")
            if ftype == "digit_group":
                # For digit_group, check group_key OR field name (not individual slot key)
                gk = f.get("group_key") or f.get("name", "")
                if gk in _checked_groups:
                    continue
                _checked_groups.add(gk)
                has_value = bool(payload.get(gk) or payload.get(f.get("key", "")))
                if not has_value:
                    missing.append(f.get("name", f.get("key", "?")))
            else:
                # Normal field: check by key OR name
                has_value = bool(
                    payload.get(f.get("key", ""))
                    or payload.get(f.get("name", ""))
                )
                if not has_value:
                    missing.append(f.get("name", f.get("key", "?")))
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Thi u c c tr  ng b t bu c: {', '.join(missing)}"
            )

    template_path = resolve_template_path(
        form_id,
        allow_default=True,
        expected_fields=form.fields or [],
        form_name=form.name,
    )
    if not template_path:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy file DOCX gốc của biểu mẫu. Vui lòng tải lại file mẫu.",
        )

    try:
        tpl_stream = bound_template_stream(template_path, form.mapping or {}, form.fields or [])
        bound_keys = _extract_docx_bound_keys(tpl_stream)
        doc = DocxTemplate(tpl_stream)
        
        if isinstance(payload, str):
            import json
            try: payload_dict = json.loads(payload)
            except: payload_dict = {}
        else:
            payload_dict = payload
        
        # Prepare render context with boolean normalization, digit_group and key/label mapping
        render_dict = _build_render_context(
            form=form,
            payload=payload_dict,
            template_path=template_path,
            mode="user",
            is_docx_export=(format.lower() == "docx"),
        )
            
        jinja_tables = _find_jinja_table_indices(doc)
        doc.render(render_dict)
        _populate_table_data(doc, payload_dict, form, skip_table_indices=jinja_tables)
        _polish_rendered_tables(doc)
        
        temp_id = f"export_{uuid.uuid4().hex}"
        temp_dir = os.path.join("data", "exports")
        os.makedirs(temp_dir, exist_ok=True)
        
        output_docx = os.path.join(temp_dir, f"{temp_id}.docx")
        doc.save(output_docx)
        _deduplicate_docx_zip(output_docx)
        
        submission = FormSubmission(
            form_id=form_id,
            user_id=str(current_user.id),
            filled_data=payload_dict
        )
        db.add(submission)
        await db.commit()
        
        if format.lower() == "pdf":
            output_pdf = os.path.join(temp_dir, f"{temp_id}.pdf")
            import subprocess
            try:
                subprocess.run([
                    "libreoffice", "--headless", "--convert-to", "pdf",
                    "--outdir", os.path.abspath(temp_dir),
                    os.path.abspath(output_docx)
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                _cleanup_export_file(output_docx)
                raise HTTPException(status_code=500, detail="Không tìm thấy LibreOffice. Vui lòng cài đặt LibreOffice hoặc chạy qua Docker để dùng tính năng xuất PDF.")
            finally:
                _cleanup_export_file(output_docx)
            if os.path.exists(output_pdf):
                _overlay_form_controls(
                    output_pdf,
                    _collect_digit_group_values(form, payload_dict),
                    _collect_boolean_control_values(form, payload_dict),
                    form=form,
                    payload=payload_dict,
                    bound_keys=bound_keys,
                )
                background_tasks.add_task(_cleanup_export_file, output_pdf)
                return FileResponse(
                    output_pdf,
                    media_type="application/pdf",
                    filename=f"{form.name}.pdf"
                )
            else:
                raise Exception("Loi tao PDF")

        background_tasks.add_task(_cleanup_export_file, output_docx)
        return FileResponse(
            output_docx,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"{form.name}.docx"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/preview-pdf/{form_id}")
async def preview_pdf_form(
    form_id: str,
    payload: dict,
    mode: str = Query("user"),
    format: str = Query("pdf"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Render DOCX template với dữ liệu người dùng, convert sang PDF và trả về
    binary PDF để hiển thị inline trên trình duyệt (không download).
    """
    from fastapi.responses import Response

    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Không tìm thấy biểu mẫu")

    # Never overlay the original form's zones onto an unrelated fallback.
    template_path = resolve_template_path(
        form_id,
        allow_default=True,
        expected_fields=form.fields or [],
        form_name=form.name,
    )
    if not template_path:
        raise HTTPException(status_code=404, detail="Không tìm thấy file DOCX mẫu")

    try:
        from docxtpl import DocxTemplate

        preview_data = _build_render_context(
            form=form,
            payload=payload,
            template_path=template_path,
            mode=mode,
            is_docx_export=False,
        )

        # ── Step 4: Render ────────────────────────────────────────────────────────
        temp_id = f"preview_{uuid.uuid4().hex}"
        temp_dir = os.path.join("data", "exports")
        os.makedirs(temp_dir, exist_ok=True)

        output_docx = os.path.join(temp_dir, f"{temp_id}.docx")
        output_pdf  = os.path.join(temp_dir, f"{temp_id}.pdf")

        # For admin visual zone editor preview without submitted payload data,
        # use the untouched original DOCX (_raw.docx) if available. This preserves
        # original blank dots, tabs, line spacing, and square boxes 100% identically
        # to the Step 2 labeling screen.
        raw_candidates = [
            writable_template_path(f"{form_id}_raw"),
            os.path.join("data", "templates", f"{form_id}_raw.docx"),
            os.path.join("backend", "data", "templates", f"{form_id}_raw.docx"),
        ]
        raw_source = next((p for p in raw_candidates if os.path.exists(p)), None)
        has_real_payload = bool(payload and any(str(v).strip() for v in payload.values() if v is not None))

        bound_keys: set[str] = set()
        if mode == "admin" and format == "images" and not has_real_payload and raw_source:
            import shutil
            shutil.copy2(raw_source, output_docx)
        else:
            tpl_stream = bound_template_stream(template_path, form.mapping or {}, form.fields or [])
            bound_keys = _extract_docx_bound_keys(tpl_stream)
            doc = DocxTemplate(tpl_stream)
            print("DEBUG PREVIEW DATA:", preview_data)
            jinja_tables = _find_jinja_table_indices(doc)
            doc.render(preview_data)
            _populate_table_data(doc, payload, form, skip_table_indices=jinja_tables)
            _polish_rendered_tables(doc)
            doc.save(output_docx)
            _deduplicate_docx_zip(output_docx)
        # Convert sang PDF bằng LibreOffice
        try:
            subprocess.run([
                "libreoffice", "--headless", "--convert-to", "pdf",
                "--outdir", os.path.abspath(temp_dir),
                os.path.abspath(output_docx)
            ], check=True, capture_output=True, timeout=30)
        except FileNotFoundError:
            raise HTTPException(
                status_code=500,
                detail="Không tìm thấy LibreOffice. Vui lòng kiểm tra cài đặt container."
            )
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=500, detail=f"LibreOffice lỗi: {e.stderr.decode()[:300]}")
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="Timeout khi tạo PDF preview")

        if not os.path.exists(output_pdf):
            raise HTTPException(status_code=500, detail="LibreOffice không tạo được file PDF")

        _overlay_form_controls(
            output_pdf,
            _collect_digit_group_values(form, payload),
            _collect_boolean_control_values(form, payload),
            form=form if has_real_payload else None,
            payload=payload if has_real_payload else None,
            bound_keys=bound_keys if has_real_payload else None,
        )

        with open(output_pdf, "rb") as f:
            pdf_bytes = f.read()

        # Dọn dẹp file tạm
        for p in [output_docx, output_pdf]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

        if format == "images":
            import fitz
            import base64
            from fastapi.responses import JSONResponse
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            page_images = []
            page_dimensions = []
            for page in doc:
                page_dimensions.append({"page": page.number + 1, "width": page.rect.width, "height": page.rect.height})
                pix = page.get_pixmap(dpi=150)
                b64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")
                page_images.append(f"data:image/png;base64,{b64}")
            doc.close()
            return JSONResponse(content={"page_images": page_images, "page_dimensions": page_dimensions, "total_pages": len(page_images)})

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "inline"},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi tạo PDF preview: {str(e)}")


@router.post("/analyze-docx")
async def analyze_docx(file: UploadFile = File(...)):
    """
    Dùng PyMuPDF bóc tách tọa độ X,Y,W,H và xóa tag ẩn trên PDF.
    Tự động hỗ trợ cả file Word .docx hiện đại và chuyển đổi file .doc (Word 97-2003 cũ) nếu cần.
    """

    try:
        temp_id = f"temp_{uuid.uuid4().hex}"
        temp_dir = os.path.join("data", "uploaded")
        os.makedirs(temp_dir, exist_ok=True)
        raw_path = os.path.join(temp_dir, f"{temp_id}_raw.docx")
        
        file_bytes = await file.read()
        if not file_bytes:
            raise HTTPException(status_code=400, detail="File tải lên bị rỗng (0 bytes). Vui lòng chọn lại file Word.")

        # Kiểm tra file có phải định dạng Word cũ .doc (OLE2 Binary) hay không
        is_legacy_doc = (file.filename and file.filename.lower().endswith(".doc")) or file_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        if is_legacy_doc:
            legacy_path = os.path.join(temp_dir, f"{temp_id}_legacy.doc")
            with open(legacy_path, "wb") as f:
                f.write(file_bytes)
            converted = False
            try:
                import subprocess
                subprocess.run([
                    "libreoffice", "--headless", "--convert-to", "docx",
                    "--outdir", os.path.abspath(temp_dir),
                    os.path.abspath(legacy_path)
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                converted_docx = os.path.join(temp_dir, f"{temp_id}_legacy.docx")
                if os.path.exists(converted_docx):
                    if os.path.exists(raw_path):
                        os.remove(raw_path)
                    os.rename(converted_docx, raw_path)
                    converted = True
            except Exception as conv_err:
                import logging
                logging.getLogger(__name__).warning(f"Chuyển đổi .doc sang .docx thất bại: {conv_err}")
            finally:
                if os.path.exists(legacy_path):
                    try:
                        os.remove(legacy_path)
                    except Exception:
                        pass

            if not converted or not os.path.exists(raw_path):
                raise HTTPException(
                    status_code=400,
                    detail="File tải lên có định dạng Word cũ (.doc). Hệ thống yêu cầu định dạng .docx. Vui lòng mở file bằng Microsoft Word và Lưu dưới dạng 'Word Document (*.docx)' rồi tải lên lại."
                )
        else:
            with open(raw_path, "wb") as f:
                f.write(file_bytes)

        try:
            doc = docx.Document(raw_path)
        except Exception as docx_err:
            raise HTTPException(
                status_code=400,
                detail=f"Không thể đọc file Word: file có thể bị hỏng hoặc định dạng không đúng ({str(docx_err)}). Vui lòng lưu lại dưới định dạng Word Document (.docx) chuẩn."
            )
        normalize_docx_symbols(doc)
        doc.save(raw_path)
        # Detect: ASCII dots/underscores (3+), tabs, checkbox ☐,
        # Unicode ellipsis (U+2026 …), repeated ellipsis, en/em dash sequences
        blank_pattern = re.compile(
            r'(?:[\._](?:&nbsp;|\s)*){3,}'  # ASCII dots/underscores 3+ (require dots or underscores)
            r'|\t+'                             # tabs
            r'|[\u2610\u25a1]'                  # checkbox ☐ or □
            r'|(?:\u2026){1,}'                  # Unicode ellipsis … (1+ repeated)
            r'|(?:\u2025){1,}'                  # Two-dot leader ‥
            r'|(?:[\u2013\u2014]){2,}'          # EN/EM dash sequences –– ——
        )
        CHECKBOX_CHAR = '\u2610'
        
        blank_idx = [1]
        tag_map = {}
        blank_types = {}  # idx -> 'checkbox' or 'text'
        ai_full_text_parts = []
        import copy
        def process_paragraph(paragraph):
            ai_par_text = ""
            # We must snapshot the runs because we will add new runs to the paragraph
            for run in list(paragraph.runs):
                if not run.text:
                    continue
                matches = list(blank_pattern.finditer(run.text))
                if not matches:
                    ai_par_text += run.text
                    continue
                
                text = run.text
                last_end = 0
                new_runs = []
                for match in matches:
                    start, end = match.span()
                    if start > last_end:
                        ai_par_text += text[last_end:start]
                        r1 = paragraph.add_run()
                        if run._r.rPr is not None:
                            r1._r.append(copy.deepcopy(run._r.rPr))
                        r1.text = text[last_end:start]
                        new_runs.append(r1)
                        
                    # Blank run WITH UNIQUE COLOR AND SHADING
                    r_blank = paragraph.add_run()
                    if run._r.rPr is not None:
                        new_rpr = copy.deepcopy(run._r.rPr)
                        for c in new_rpr.findall('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}color'):
                            new_rpr.remove(c)
                        r_blank._r.append(new_rpr)
                    r_blank.text = text[start:end]
                        
                    idx = blank_idx[0]
                    matched_text = text[start:end]
                    is_checkbox = (matched_text == CHECKBOX_CHAR)
                    blank_types[idx] = 'checkbox' if is_checkbox else 'text'
                    
                    g_val = idx // 256
                    b_val = idx % 256
                    
                    # 1. Font color
                    r_blank.font.color.rgb = docx.shared.RGBColor(254, g_val, b_val)
                    
                    if r_blank._r.rPr is not None:
                        for c in r_blank._r.rPr.findall('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}color'):
                            c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeColor', None)
                            c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeTint', None)
                            c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeShade', None)
                            
                    new_runs.append(r_blank)
                    
                    ai_par_text += f" [[{idx}]] "
                    blank_idx[0] += 1
                    last_end = end
                    
                if last_end < len(text):
                    ai_par_text += text[last_end:]
                    r_last = paragraph.add_run()
                    if run._r.rPr is not None:
                        r_last._r.append(copy.deepcopy(run._r.rPr))
                    r_last.text = text[last_end:]
                    new_runs.append(r_last)
                    
                # Move all new runs right after the original run
                current_element = run._r
                for new_run in new_runs:
                    current_element.addnext(new_run._r)
                    current_element = new_run._r
                    
                # Remove the original run
                run._r.getparent().remove(run._r)
            
            if ai_par_text.strip():
                ai_full_text_parts.append(ai_par_text)

        for p in doc.paragraphs:
            process_paragraph(p)
            
        analyzed_cells = set()
        for t in doc.tables:
            for row in t.rows:
                for cell in row.cells:
                    if cell._tc in analyzed_cells:
                        continue
                    analyzed_cells.add(cell._tc)
                    if not cell.text.strip():
                        # Empty cell blank
                        idx = blank_idx[0]
                        blank_types[idx] = 'text'
                        
                        g_val = idx // 256
                        b_val = idx % 256
                        
                        p = cell.paragraphs[0] if cell.paragraphs else cell.add_paragraph()
                        r_blank = p.add_run(" " * 5)
                        r_blank.font.color.rgb = docx.shared.RGBColor(254, g_val, b_val)
                        if r_blank._r.rPr is not None:
                            for c in r_blank._r.rPr.findall('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}color'):
                                c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeColor', None)
                                c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeTint', None)
                                c.attrib.pop('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}themeShade', None)
                                
                        ai_full_text_parts.append(f" [[{idx}]] ")
                        blank_idx[0] += 1
                    else:
                        for p in cell.paragraphs:
                            process_paragraph(p)

        # ── Digit group: detect consecutive blank patterns in same paragraph ──────
        # Nếu 1 paragraph có >= 2 blank liên tiếp (vd: ____ ____ ____) → digit_group
        # Chúng ta chạy lại sau khi process_paragraph đã đánh số xong
        # blank_idx đã tăng, ta dùng ai_full_text_parts để phát hiện pattern
        # Approach: group các blank_types liên tiếp trong cùng 1 text part
        _par_digit_groups: dict[int, str] = {}  # idx → group_key (paragraph level)
        for _part in ai_full_text_parts:
            _blanks_in_part = [int(m.group(1)) for m in re.finditer(r'\[\[(\d+)\]\]', _part)]
            # Lấy nhãn ngữ cảnh bên trái cho group (text trước [[N]] đầu tiên)
            _ctx_match = re.search(r'(.{0,40})\s*\[\[', _part)
            _ctx_label = _ctx_match.group(1).strip().strip(':.,-\t') if _ctx_match else ''
            _ctx_label = re.sub(r'\[+\d+\]+', '', _ctx_label).strip()  # bỏ [06] v.v.
            if len(_blanks_in_part) >= 2:
                # Kiểm tra chúng liên tiếp (idx tăng dần và liền nhau)
                _consecutive = all(
                    _blanks_in_part[i+1] == _blanks_in_part[i] + 1
                    for i in range(len(_blanks_in_part) - 1)
                )
                if _consecutive:
                    # Tạo group_key từ context label hoặc fallback
                    _gkey = re.sub(r'\s+', '_', _ctx_label.lower())[:30] or f"group_{_blanks_in_part[0]}"
                    for _bidx in _blanks_in_part:
                        blank_types[_bidx] = 'digit_group'
                        _par_digit_groups[_bidx] = _gkey


        marked_docx_path = os.path.join(temp_dir, f"{temp_id}_marked.docx")
        doc.save(marked_docx_path)
        
        # Convert sang PDF bằng LibreOffice
        pdf_path = os.path.join(temp_dir, f"{temp_id}_marked.pdf")
        original_pdf_path = os.path.join(temp_dir, f"{temp_id}_raw.pdf")
        import subprocess
        try:
            subprocess.run([
                "libreoffice", "--headless", "--convert-to", "pdf",
                "--outdir", os.path.abspath(temp_dir),
                os.path.abspath(marked_docx_path),
                os.path.abspath(raw_path),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="Không tìm thấy LibreOffice. Vui lòng cài đặt LibreOffice hoặc chạy qua Docker để dùng tính năng này.")
        
        # Mở PDF bằng PyMuPDF — scan text spans để tìm màu ẩn
        import fitz
        pdf_doc = fitz.open(pdf_path)
        zones = []
        text_blocks = []
        page_dimensions = []
        total_blanks = blank_idx[0] - 1

        for page_num, page in enumerate(pdf_doc):
            page_dimensions.append({
                "page": page_num + 1,
                "width": page.rect.width,
                "height": page.rect.height
            })
            text_dict = page.get_text("dict")  # 'dict' has 'text' and 'color' in spans
            for block in text_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    line_text_parts = []
                    line_bbox = line.get("bbox")
                    for span in line.get("spans", []):
                        color_val = span.get("color", 0)
                        # PyMuPDF color is sRGB: R << 16 | G << 8 | B
                        if isinstance(color_val, int):
                            r = (color_val >> 16) & 255
                            g = (color_val >> 8) & 255
                            b = color_val & 255
                            
                            if r == 254:  # Detected our hidden color marker!
                                idx = g * 256 + b
                                if 0 < idx <= total_blanks:
                                    x0, y0, x1, y1 = span.get("bbox", (0, 0, 0, 0))
                                    w = x1 - x0
                                    h = y1 - y0
                                    if blank_types.get(idx) == 'checkbox' or (h > 0 and w / h < 0.6):
                                        sq_size = max(12.0, min(16.0, h))
                                        center_y = (y0 + y1) / 2
                                        y0 = center_y - sq_size / 2
                                        w = sq_size
                                        h = sq_size
                                    zones.append({
                                        "idx": idx,
                                        "page": page_num + 1,
                                        "x": x0,
                                        "y": y0,
                                        "width": w,
                                        "height": h
                                    })
                            else:
                                line_text_parts.append(span.get("text", ""))
                        else:
                            line_text_parts.append(span.get("text", ""))
                    
                    line_text = "".join(line_text_parts).strip()
                    if line_text:
                        text_blocks.append({
                            "page": page_num + 1,
                            "x": line_bbox[0],
                            "y": line_bbox[1],
                            "width": line_bbox[2] - line_bbox[0],
                            "height": line_bbox[3] - line_bbox[1],
                            "text": line_text
                        })
                                    
        # Ensure zones are sorted by idx for consistent UI and AI mapping
        zones.sort(key=lambda z: z["idx"])
        
        # Save perfectly synced ai_full_text_parts for ai-predict
        ai_text_path = os.path.join(temp_dir, f"{temp_id}_ai_text.txt")
        with open(ai_text_path, "w", encoding="utf-8") as f:
            f.write("\n".join(ai_full_text_parts))
        
        full_text = "\n".join(ai_full_text_parts)
        predictions = {}
        
        # EXTRACT FALLBACK LABELS
        fallback_labels = {}
        for part in ai_full_text_parts:
            matches = list(re.finditer(r'\[\[(\d+)\]\]', part))
            for i, m in enumerate(matches):
                idx = m.group(1)
                start_search = matches[i-1].end() if i > 0 else 0
                text_before = part[start_search:m.start()].strip()
                if text_before:
                    label = text_before.strip(" :.-,\t\n")
                    snippets = re.split(r'[\n\t\[\]]', label)
                    label = snippets[-1].strip()
                    if label:
                        fallback_labels[idx] = label

        # Merge AI predictions vào zones, kèm field_type + confidence + section
        # Tính digit_index per group_key cho digit_group zones
        _group_key_counter: dict[str, int] = {}

        for z in zones:
            ftype = blank_types.get(z["idx"], "text")
            z["field_type"] = ftype
            z["fallback_name"] = fallback_labels.get(str(z["idx"]), "")
            pred = predictions.get(str(z["idx"]))
            if pred:
                z["suggested_label"] = pred["label"]
                z["suggested_description"] = pred["description"]
                z["confidence"] = pred.get("confidence", 0.5)
                z["section"] = pred.get("section", "khac")
            else:
                z["confidence"] = 0.0
                z["section"] = "khac"

            # Gán group_key + digit_index cho digit_group
            if ftype == "digit_group":
                # Ưu tiên group_key từ paragraph detect, fallback sang fallback_name
                gk = _par_digit_groups.get(z["idx"]) or z["fallback_name"] or f"group_{z['idx']}"
                gk = re.sub(r'[^\w]', '_', gk.lower()).strip('_')[:30]
                digit_idx = _group_key_counter.get(gk, 0)
                _group_key_counter[gk] = digit_idx + 1
                z["group_key"] = gk
                z["digit_index"] = digit_idx

        # Render m i trang th nh  nh (PNG) thay v  tr  v  PDF    tr nh l i react-pdf
        page_images = []
        # Detect zones from the marked copy, but show the untouched original so
        # dot leaders and blank lines remain visible as guides while adjusting.
        with fitz.open(original_pdf_path) as original_pdf:
            for page_num, page in enumerate(original_pdf):
                pix = page.get_pixmap(dpi=150)
                img_filename = f"{temp_id}_page_{page_num+1}.png"
                img_path = os.path.join("data", "uploaded", img_filename)
                pix.save(img_path)
                page_images.append(f"/api/v1/forms/preview/{img_filename}")
        pdf_doc.close()
            
        # Clean up file r c
        for p in [marked_docx_path]:
            if os.path.exists(p):
                os.remove(p)
                
        return {
            "preview_url": page_images[0] if page_images else "",
            "page_images": page_images,
            "zones": zones,
            "text_blocks": text_blocks,
            "page_dimensions": page_dimensions,
            "total_blanks": total_blanks,
            "temp_id": temp_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Lỗi phân tích DOCX bằng PDF: {str(e)}")


class AiPredictRequest(BaseModel):
    temp_id: str
    zones: List[Dict[str, Any]]
    user_labels: Optional[Dict[str, str]] = None


@router.post("/ai-predict")
async def ai_predict(body: AiPredictRequest):
    """
    Gọi AI dự đoán nhãn cho các zones dựa trên raw DOCX đã upload.
    Trả về predictions kèm confidence + section cho từng zone.
    """
    raw_path = os.path.join("data", "uploaded", f"{body.temp_id}_raw.docx")
    if not os.path.exists(raw_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy file DOCX tạm. Vui lòng upload lại.")

    try:
        # Read the perfectly synced AI text generated during analyze-docx
        ai_text_path = os.path.join("data", "uploaded", f"{body.temp_id}_ai_text.txt")
        if os.path.exists(ai_text_path):
            with open(ai_text_path, "r", encoding="utf-8") as f:
                full_text = f.read()
        else:
            raise HTTPException(status_code=404, detail="Không tìm thấy file văn bản đồng bộ. Vui lòng upload lại file.")

        
        if body.user_labels:
            user_ctx = "\n\n--- THÔNG TIN NGƯỜI DÙNG ĐÃ CHỈNH SỬA ---\n"
            for idx, label in body.user_labels.items():
                if label.strip():
                    user_ctx += f"[[{idx}]]: {label}\n"
            full_text += user_ctx

        # Vùng vẽ tay không tồn tại trong DOCX gốc, nên bổ sung ngữ cảnh xung
        # quanh chúng vào prompt.  Tọa độ vùng đã ở hệ PDF (do frontend quy đổi
        # lúc vẽ), vì vậy dùng trực tiếp với PyMuPDF.
        pdf_path = os.path.join("data", "uploaded", f"{body.temp_id}_marked.pdf")
        if os.path.exists(pdf_path):
            import fitz
            doc = fitz.open(pdf_path)
            manual_additions = []
            manual_zone_ids = []
            for z in body.zones:
                try:
                    idx_val = int(z.get("idx", 0))
                    if idx_val > 1000000:  # Manual zone
                        p_num = z.get("page", 1) - 1
                        x, y, w, h = z.get("x", 0), z.get("y", 0), z.get("width", 0), z.get("height", 0)
                        if 0 <= p_num < len(doc):
                            page = doc[p_num]
                            page_rect = page.rect
                            # Lấy ngữ cảnh bốn phía và cả dòng hiện tại. Không
                            # lấy riêng phía trái vì các ô ký/ngày tháng thường
                            # có nhãn nằm ở phía trên hoặc phía phải.
                            context_rect = fitz.Rect(
                                max(page_rect.x0, x - 260), max(page_rect.y0, y - 80),
                                min(page_rect.x1, x + w + 260), min(page_rect.y1, y + h + 80),
                            )
                            context = " ".join(page.get_textbox(context_rect).split())
                            if not context:
                                context = "Vùng trống được người quản trị thêm thủ công trên biểu mẫu."
                            manual_zone_ids.append(str(idx_val))
                            manual_additions.append(f"Vùng [[{idx_val}]]; ngữ cảnh xung quanh: {context}")
                except ValueError:
                    pass
            doc.close()
            
            if manual_additions:
                full_text += "\n\n--- CÁC VÙNG BỔ SUNG ---\n" + "\n".join(manual_additions)

        predictions = await asyncio.to_thread(_predict_labels, full_text, manual_zone_ids if 'manual_zone_ids' in locals() else [])

        # Gắn predictions vào từng zone
        enriched_zones = []
        for z in body.zones:
            z_copy = dict(z)
            pred = predictions.get(str(z["idx"]))
            if pred:
                z_copy["suggested_label"] = pred["label"]
                z_copy["suggested_description"] = pred["description"]
                z_copy["confidence"] = pred.get("confidence", 0.5)
                z_copy["section"] = pred.get("section", "khac")
            else:
                # Luôn cho admin thấy rõ vùng vẽ tay chưa thể suy luận, thay vì
                # âm thầm để trống khiến tưởng rằng AI không hề xử lý vùng đó.
                try:
                    if int(z.get("idx", 0)) > 1000000:
                        z_copy["suggested_label"] = "Cần đặt tên"
                        z_copy["suggested_description"] = "AI chưa xác định chắc chắn; vui lòng đặt tên theo nội dung trên biểu mẫu."
                except (TypeError, ValueError):
                    pass
                z_copy.setdefault("confidence", 0.0)
                z_copy.setdefault("section", "khac")
            enriched_zones.append(z_copy)

        return {
            "predictions": predictions,
            "zones": enriched_zones,
            "total": len(predictions),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi AI predict: {str(e)}")


@router.get("/preview/{filename}")
async def get_preview_pdf(filename: str):
    file_path = os.path.join("data", "uploaded", filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File kh ng t n t i")
    media_type = "image/png" if filename.endswith(".png") else "application/pdf"
    return FileResponse(file_path, media_type=media_type)


@router.post("/create-visual")
async def create_visual_form(
    data: FormVisualCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    form_fields = []
    for f in data.fields:
        field_key = f.key or f.name
        form_fields.append({
            "key": field_key,
            "name": f.name,
            "description": f.description,
            "type": f.type,
            "required": f.required,
            "group_key": f.group_key,
            "digit_index": f.digit_index,
            "display_order": f.display_order,
            "is_auto_fill": f.is_auto_fill,
            "value_source": f.value_source,
            "auto_rule": f.auto_rule,
            "is_virtual": f.is_virtual,
            "options": f.options,
            "question_group": f.question_group,
            "composite_group_id": getattr(f, "composite_group_id", None),
            "composite_group_name": getattr(f, "composite_group_name", None),
            "composite_question": getattr(f, "composite_question", None),
            "group_depends_on": f.group_depends_on,
            "depends_on": getattr(f, "depends_on", None),
            "require_one_of_group": getattr(f, "require_one_of_group", None),
            "visual_zones": f.visual_zones,
        })

    _validate_logic_groups(form_fields)
    form = FormSchema(
        name=data.name,
        procedure_type=data.procedure_type,
        fields=form_fields,
        html_template="",
        description=data.description,
        legal_basis="",
        mapping=data.mapping,
        created_by=str(current_user.id),
    )

    db.add(form)
    await db.commit()
    await db.refresh(form)

    # L y raw_path t  temp_id, b m mapping v o DOCX v  l u th nh {form_id}.docx
    if data.temp_id:
        import os
        temp_dir = os.path.join("data", "uploaded")
        raw_path = os.path.join(temp_dir, f"{data.temp_id}_raw.docx")
        
        if os.path.exists(raw_path):
            template_path = writable_template_path(str(form.id))
            raw_backup_path = writable_template_path(f"{form.id}_raw")
            
            import shutil
            shutil.copy2(raw_path, template_path)
            shutil.copy2(raw_path, raw_backup_path)

            for d in [os.path.join("data", "templates"), os.path.join("backend", "data", "templates")]:
                try:
                    os.makedirs(d, exist_ok=True)
                    p = os.path.join(d, f"{form.id}.docx")
                    p_raw = os.path.join(d, f"{form.id}_raw.docx")
                    if os.path.abspath(p) != os.path.abspath(template_path):
                        shutil.copy2(template_path, p)
                    if os.path.abspath(p_raw) != os.path.abspath(raw_backup_path):
                        shutil.copy2(raw_backup_path, p_raw)
                except Exception:
                    pass
            
            # Auto-patch TerraLegal square shapes to support mst_ jinja tags
            try:
                import zipfile, re
                out_path = template_path + '.tmp'
                with zipfile.ZipFile(template_path, 'r') as zin:
                    with zipfile.ZipFile(out_path, 'w') as zout:
                        for item in zin.infolist():
                            content = zin.read(item.filename)
                            if item.filename == 'word/document.xml':
                                xml = content.decode('utf-8')
                                xml = xml.replace('{{ field_9007 }}', '')
                                state_patch = {'count': 0}
                                def make_text_para(group, idx):
                                    return (
                                        f'<w:p><w:pPr><w:jc w:val="center"/>'
                                        f'<w:spacing w:before="0" w:after="0"/></w:pPr>'
                                        f'<w:r><w:rPr><w:sz w:val="16"/><w:szCs w:val="16"/></w:rPr>'
                                        f'<w:t>{{{{ mst_{group}_{idx} }}}}</w:t></w:r></w:p>'
                                    )
                                def next_slot():
                                    c = state_patch['count']
                                    g = (c // 13) + 1
                                    i = c % 13
                                    state_patch['count'] += 1
                                    return g, i
                                def patch_wps_alt(m):
                                    alt = m.group(0)
                                    if '17.35pt' not in alt and 'cx="220345"' not in alt:
                                        return alt
                                    g, i = next_slot()
                                    tp = make_text_para(g, i)
                                    def patch_choice(cm):
                                        c = cm.group(0)
                                        c = re.sub(r'<a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>', '<a:noFill/>', c)
                                        c = re.sub(r'<w:txbxContent>.*?</w:txbxContent>', f'<w:txbxContent>{tp}</w:txbxContent>', c, flags=re.DOTALL)
                                        return c
                                    alt = re.sub(r'<mc:Choice.*?</mc:Choice>', patch_choice, alt, flags=re.DOTALL)
                                    def patch_fallback_rect(rm):
                                        r = rm.group(0)
                                        r = re.sub(r'\bfillcolor="[^"]*"', '', r)
                                        r = re.sub(r'\bfilled="[^"]*"', '', r)
                                        r = r.replace('<v:rect ', '<v:rect filled="f" ')
                                        r = re.sub(r'<w:txbxContent>.*?</w:txbxContent>', f'<w:txbxContent>{tp}</w:txbxContent>', r, flags=re.DOTALL)
                                        return r
                                    alt = re.sub(r'<v:rect\b.*?</v:rect>', patch_fallback_rect, alt, flags=re.DOTALL)
                                    return alt
                                def patch_naked_rect(m):
                                    r = m.group(0)
                                    if '17.35pt' not in r:
                                        return r
                                    g, i = next_slot()
                                    tp = make_text_para(g, i)
                                    r = re.sub(r'\bfillcolor="[^"]*"', '', r)
                                    r = re.sub(r'\bfilled="[^"]*"', '', r)
                                    r = r.replace('<v:rect ', '<v:rect filled="f" ')
                                    if '<v:textbox' in r:
                                        r = re.sub(r'<w:txbxContent>.*?</w:txbxContent>', f'<w:txbxContent>{tp}</w:txbxContent>', r, flags=re.DOTALL)
                                    else:
                                        r = r.replace('</v:rect>', f'<v:textbox inset="0,0,0,0"><w:txbxContent>{tp}</w:txbxContent></v:textbox></v:rect>')
                                    return r
                                xml = re.sub(r'<mc:AlternateContent>.*?</mc:AlternateContent>', patch_wps_alt, xml, flags=re.DOTALL)
                                xml = re.sub(r'<v:rect\b.*?</v:rect>', patch_naked_rect, xml, flags=re.DOTALL)
                                content = xml.encode('utf-8')
                            zout.writestr(item, content)
                os.replace(out_path, template_path)
            except Exception as e:
                print(f"Failed to auto-patch squares: {e}")
            
            if data.mapping:
                _inject_jinja_tags(template_path, data.mapping)
                for d in [os.path.join("data", "templates"), os.path.join("backend", "data", "templates")]:
                    try:
                        p = os.path.join(d, f"{form.id}.docx")
                        if os.path.abspath(p) != os.path.abspath(template_path):
                            shutil.copy2(template_path, p)
                    except Exception:
                        pass
                
            os.remove(raw_path)
            final_pdf = os.path.join(temp_dir, f"{data.temp_id}_final.pdf")
            if os.path.exists(final_pdf):
                os.remove(final_pdf)

    return {"message": "T o bi u m u th nh c ng", "form_id": str(form.id), "id": str(form.id), "name": data.name}


    """
    Xem lịch sử các lần người dùng xuất đơn từ biểu mẫu này.
    """
    result = await db.execute(
        select(FormSubmission)
        .where(
            FormSubmission.form_id == form_id,
            FormSubmission.user_id == str(current_user.id),
        )
        .order_by(FormSubmission.created_at.desc())
    )
    submissions = result.scalars().all()
    return submissions



@router.get("/{form_id}")
async def get_form_detail(
    form_id: str,
    db: AsyncSession = Depends(get_db),
):
    """L y chi ti t m t bi u m u theo ID."""
    result = await db.execute(select(FormSchema).where(FormSchema.id == form_id))
    form = result.scalars().first()
    if not form:
        raise HTTPException(status_code=404, detail="Kh ng t m th y bi u m u")
    return form


