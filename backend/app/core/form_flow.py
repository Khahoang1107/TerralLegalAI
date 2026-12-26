"""Deterministic form-question flow shared by the chat API and the AI prompt.

The AI may phrase questions and extract answers, but it must not decide whether a
form group is complete or whether a dependent field is applicable.
"""
from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Dict, Iterable, List, MutableMapping, Tuple


SKIPPED = "__SKIPPED__"
_TRUE_VALUES = {
    "có", "co", "yes", "true", "1", "x", "☑", "đúng", "dung", "đúng rồi", "dung roi",
    "rồi", "roi", "r", "được", "duoc", "đc", "dc", "ok", "vâng", "vang",
    "dạ", "da", "dạ có", "da co", "phải", "phai", "đồng ý", "dong y", "uh", "ừ",
}
_FALSE_VALUES = {
    "không", "khong", "no", "false", "0", "☐", "sai", "chưa", "chua", "ko", "k",
    "kh", "khg", "hk", "kg", "kô", "khoog", "khôg", "hông", "hong",
    "bỏ qua", "bo qua", "không có", "khong co", "ko có", "ko co", "k có", "k co",
    "chưa có", "chua co", "khg có", "khg co",
}
_LABEL_RE = re.compile(r"\[(\d+(?:\.\d+)*)\]")
_FORMULA_REF_RE = re.compile(r"\[([^\[\]]+)\]")


def is_real_value(value: Any) -> bool:
    return value not in (None, "", SKIPPED)


def _decimal_value(value: Any) -> Decimal:
    """Parse common Vietnamese currency/number input without guessing text."""
    if isinstance(value, bool) or value in (None, "", SKIPPED):
        raise InvalidOperation
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    raw = str(value).strip()
    # Strip trailing Vietnamese units such as "đồng", "VNĐ", "VND", "m2", "m²", "%"
    raw = re.sub(r"(?:đồng|dong|vnđ|vnd|m2|m²|mét\s*vuông|%)\s*$", "", raw, flags=re.IGNORECASE).strip()
    raw = raw.replace(" ", "")
    if not re.fullmatch(r"[-+]?\d[\d.,]*", raw):
        raise InvalidOperation
    if "." in raw and "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif raw.count(".") > 1 or ("." in raw and len(raw.rsplit(".", 1)[1]) == 3):
        raw = raw.replace(".", "")
    elif raw.count(",") > 1 or ("," in raw and len(raw.rsplit(",", 1)[1]) == 3):
        raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", ".")
    return Decimal(raw)


def _normalize_formula_expression(formula: str) -> str:
    """Normalize Vietnamese administrative formula syntax into pure arithmetic.

    Supports 'x'/'×' multiplication, percentages ('2%' -> '(2/100)'), and
    Vietnamese thousand-grouped constants ('10.000.000' -> '10000000').
    """
    expr = (formula or "").strip()
    # Strip leading "[46] =" or "{" / "}" wrappers if copied from form prose
    expr = expr.strip("{}")
    expr = re.sub(r"^\s*(?:\[\d+(?:\.\d+)*\]\s*)?=\s*", "", expr)
    # Replace multiplication symbols x / × between operands
    expr = expr.replace("×", "*")
    expr = re.sub(r"(?<=[\]\d\)\s])[xX](?=[\[\d\(\s])", "*", expr)
    # Convert Vietnamese thousand-grouped literals like 10.000.000 -> 10000000
    expr = re.sub(r"\b\d{1,3}(?:\.\d{3})+\b", lambda m: m.group(0).replace(".", ""), expr)
    # Convert percentages like 2% or 10.5% -> (2/100)
    expr = re.sub(r"(\d+(?:[.,]\d+)?)\s*%", lambda m: f"({m.group(1).replace(',', '.')}/100)", expr)
    return expr


def _eval_decimal_expression(expression: str) -> Decimal:
    """Evaluate arithmetic only; names, calls and every other AST node are rejected."""
    operators = {
        ast.Add: lambda a, b: a + b,
        ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b,
    }

    def visit(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and type(node.op) in operators:
            return operators[type(node.op)](visit(node.left), visit(node.right))
        raise ValueError("Công thức chỉ được dùng số và các phép +, -, *, /, ().")

    return visit(ast.parse(expression, mode="eval"))


def _format_decimal_result(result: Decimal) -> str:
    integral = result == result.to_integral_value()
    return str(result.quantize(Decimal("1"))) if integral else format(result.normalize(), "f")


def _infer_builtin_tax_formula(
    field: Dict[str, Any],
    references: Dict[str, Dict[str, Any]],
    data: MutableMapping[str, Any],
) -> tuple[str | None, bool]:
    """Infer standard legal formulas for 03/BĐS-TNCN fields ([46], [48], [49], [50]).

    Returns (formula_string_or_None, clamp_non_negative).
    """
    name = str(field.get("name") or "")
    name_low = name.lower()
    label = _label_order(name)
    label_str = ".".join(str(p) for p in label) if label else ""

    # Check [44.1] (chuyển nhượng) vs [44.2] (thừa kế, quà tặng) when present
    f_44_1 = references.get("44.1")
    f_44_2 = references.get("44.2")
    is_transfer = (
        not is_false_value(data.get(str(f_44_1.get("key", ""))))
        if f_44_1 and data.get(str(f_44_1.get("key", ""))) not in (None, "")
        else True
    )
    is_inheritance = (
        not is_false_value(data.get(str(f_44_2.get("key", ""))))
        if f_44_2 and data.get(str(f_44_2.get("key", ""))) not in (None, "")
        else False
    )

    # 1. Explicit inline formula in field name: e.g. "(= [45] x 2%)", "(= [47] x 2%)"
    m_inline = re.search(r"\(\s*(?:=\s*)?([^\(\)]*\[\d+(?:\.\d+)*\][^\(\)]*)\)", name)
    if m_inline:
        candidate = m_inline.group(1).strip()
        if label_str == "46" and not is_transfer and is_inheritance:
            return None, True
        if label_str == "50" and not is_inheritance:
            return None, True
        if any(op in candidate for op in ("*", "x", "X", "×", "+", "-", "/")):
            return candidate, True

    # 2. Standard 03/BĐS-TNCN legal formulas by bracket index or semantic label
    if label_str == "46" or ("thuế" in name_low and "phát sinh" in name_low and "chuyển nhượng" in name_low):
        if not is_transfer and is_inheritance:
            return None, True
        if "45" in references:
            return "[45] * 2%", True

    if label_str == "48" or (
        "thuế" in name_low
        and "được miễn" in name_low
        and "51" not in label_str
        and not any(ex in name_low for ex in ("đồng sở hữu", "chủ sở hữu", "số thuế được miễn"))
    ):
        if "47" in references:
            return "[47] * 2%", True

    if label_str == "49" or ("thuế" in name_low and "phải nộp" in name_low and "chuyển nhượng" in name_low):
        if not is_transfer and is_inheritance:
            return None, True
        if "46" in references and "48" in references:
            return "[46] - [48]", True
        if "46" in references:
            return "[46]", True

    if label_str == "50" or ("thuế" in name_low and "phải nộp" in name_low and ("thừa kế" in name_low or "quà tặng" in name_low)):
        if not is_inheritance:
            return None, True
        if "45" in references:
            return "([45] - [47] - 10.000.000) * 10%", True

    return None, False


def apply_calculated_fields(fields: Iterable[Dict[str, Any]], data: MutableMapping[str, Any]) -> None:
    """Resolve explicit and standard legal formula fields in display order."""
    ordered = order_fields(fields)
    references: Dict[str, Dict[str, Any]] = {}
    for field in ordered:
        key = str(field.get("key", ""))
        name = str(field.get("name", ""))
        name_low = name.lower()
        if key:
            references[key] = field
        if name:
            references[name] = field
        label = _label_order(name)
        if label:
            references[".".join(str(part) for part in label)] = field
        # Semantic fallback for [45] when Admin omitted the "[45]" prefix on the label
        if "45" not in references and "giá trị chuyển nhượng" in name_low and "bất động sản" in name_low:
            references["45"] = field
        if "47" not in references and "thu nhập miễn thuế" in name_low:
            references["47"] = field
        raw_order = field.get("display_order")
        if isinstance(raw_order, int) and raw_order > 0 and raw_order % 100 == 0:
            references.setdefault(str(raw_order // 100), field)

    # Identify optional/zero-defaultable references (e.g. [47] Thu nhập miễn thuế, [48] Thuế được miễn)
    def _is_zero_default_ref(ref_field: Dict[str, Any] | None) -> bool:
        if not ref_field:
            return False
        lbl = _label_order(str(ref_field.get("name") or ""))
        if lbl in {(47,), (48,)}:
            return True
        nlow = str(ref_field.get("name") or "").lower()
        return "miễn thuế" in nlow or "được miễn" in nlow

    for field in ordered:
        target = str(field.get("key", ""))
        if not target or field.get("is_virtual"):
            continue

        is_explicit_formula = field.get("value_source") == "formula"
        formula = str(field.get("calculation_formula") or "").strip() if is_explicit_formula else ""
        clamp_non_negative = False

        if not formula:
            # Do not overwrite an explicit user-entered number on non-formula fields
            # unless the field is empty or skipped.
            if not is_explicit_formula and is_real_value(data.get(target)):
                continue
            inferred, clamp_non_negative = _infer_builtin_tax_formula(field, references, data)
            if not inferred:
                continue
            formula = inferred

        normalized_formula = _normalize_formula_expression(formula)
        missing = False
        had_any_real_ref = False

        def replace_reference(match: re.Match[str]) -> str:
            nonlocal missing, had_any_real_ref
            ref = match.group(1).strip()
            source = references.get(ref)
            value = data.get(source.get("key", "")) if source else None
            try:
                dec = _decimal_value(value)
                had_any_real_ref = True
                return str(dec)
            except (InvalidOperation, ValueError):
                if _is_zero_default_ref(source):
                    return "0"
                missing = True
                return "0"

        expression = _FORMULA_REF_RE.sub(replace_reference, normalized_formula)
        if missing or _FORMULA_REF_RE.search(expression):
            if is_explicit_formula:
                data.pop(target, None)
            continue
        # For inferred formulas referencing only [47] (like [48] = [47] * 2%),
        # compute 0 only when [47] or [45] actually has a real value so blank forms stay blank.
        if not is_explicit_formula and not had_any_real_ref:
            f45 = references.get("45")
            if not (f45 and is_real_value(data.get(str(f45.get("key", ""))))):
                continue
        try:
            result = _eval_decimal_expression(expression)
            if not result.is_finite():
                raise ValueError("Kết quả không hữu hạn")
            if clamp_non_negative and result < 0:
                result = Decimal("0")
            data[target] = _format_decimal_result(result)
        except (ArithmeticError, InvalidOperation, SyntaxError, ValueError):
            if is_explicit_formula:
                data.pop(target, None)


def is_false_value(value: Any) -> bool:
    return value == SKIPPED or (isinstance(value, str) and value.strip().lower() in _FALSE_VALUES)


def _label_order(name: str) -> Tuple[int, ...] | None:
    match = _LABEL_RE.search(name or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def order_fields(fields: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return fields in the Admin/PDF order.

    New visual forms persist ``display_order``. Older forms retain their existing
    JSON-array order unless their labels explicitly contain a numeric [n] prefix.
    Virtual condition fields (section_condition_*) are dynamically anchored right
    before their first member field if their stored display_order is unconfigured or <= 10.
    """
    field_list = list(fields)

    # Determine the minimum display_order of physical fields belonging to each section
    member_min_orders: Dict[str, int] = {}
    for index, f in enumerate(field_list):
        if not f.get("is_virtual"):
            raw_order = f.get("display_order")
            try:
                ord_val = int(raw_order) if raw_order is not None else None
            except (TypeError, ValueError):
                ord_val = None
            if ord_val is None:
                ord_val = (index + 1) * 100
            sec_id = (
                f.get("section_id")
                or f.get("composite_group_id")
                or f.get("alternative_group_id")
                or f.get("condition_group_id")
            )
            dep = f.get("depends_on")
            dep_key = dep.get("field") if isinstance(dep, dict) else None
            derived = f.get("derived_from")
            derived_key = derived.get("field") if isinstance(derived, dict) else None
            if sec_id:
                member_min_orders[str(sec_id)] = min(member_min_orders.get(str(sec_id), 999999), ord_val)
            if dep_key:
                member_min_orders[str(dep_key)] = min(member_min_orders.get(str(dep_key), 999999), ord_val)
            if derived_key:
                member_min_orders[str(derived_key)] = min(member_min_orders.get(str(derived_key), 999999), ord_val)

    decorated = []
    for index, field in enumerate(field_list):
        raw_order = field.get("display_order")
        try:
            display_order = int(raw_order) if raw_order is not None else None
        except (TypeError, ValueError):
            display_order = None

        key_str = str(field.get("key", ""))
        is_virt = field.get("is_virtual") or key_str.startswith("section_condition_")
        if is_virt:
            sec_id = key_str.replace("section_condition_", "")
            target_order = member_min_orders.get(sec_id) or member_min_orders.get(key_str)
            if target_order is not None:
                display_order = target_order - 1
            elif display_order is None or display_order < 100:
                display_order = 9999
        elif display_order is None:
            display_order = (index + 1) * 100

        label_order = _label_order(str(field.get("name", "")))
        # Do not make an unlabelled old field jump ahead of the stored Admin order.
        key = (0, display_order, index) if display_order is not None else ((1, label_order, index) if label_order else (2, (), index))
        decorated.append((key, field))
    return [field for _, field in sorted(decorated, key=lambda item: item[0])]


def _dependency_is_active(field: Dict[str, Any], field_by_name: Dict[str, Dict[str, Any]], data: Dict[str, Any]) -> bool | None:
    """True/False when a dependency can be evaluated; None when parent is absent."""
    depends_on = field.get("depends_on") or field.get("group_depends_on")
    if not isinstance(depends_on, dict) or not depends_on.get("field"):
        return True
    parent_ref = str(depends_on["field"])
    parent = field_by_name.get(parent_ref) or next(
        (candidate for candidate in field_by_name.values() if str(candidate.get("key", "")) == parent_ref),
        None,
    )
    if not parent:
        return True  # Invalid Admin reference must not silently hide required data.
    value = data.get(parent.get("key", ""))
    if value in (None, ""):
        return None
    expected = depends_on.get("value", True)
    if isinstance(expected, bool):
        actual = not is_false_value(value) if expected else is_false_value(value)
        return actual
    return str(value).strip().casefold() == str(expected).strip().casefold()


def _legacy_label_dependency_active(field: Dict[str, Any], fields: Iterable[Dict[str, Any]], data: Dict[str, Any]) -> bool | None:
    """Compatibility for old forms where [20.1] follows boolean [20].

    New forms should always use ``depends_on`` from Admin.  This fallback is
    deliberately limited to boolean parents so ordinary numbered sections are
    never treated as branches.
    """
    if field.get("depends_on"):
        return True
    label = _label_order(str(field.get("name", "")))
    if not label or len(label) < 2:
        return True
    parent_number = (label[0],)
    for parent in fields:
        if _label_order(str(parent.get("name", ""))) == parent_number and parent.get("type") == "boolean":
            value = data.get(parent.get("key", ""))
            if value in (None, ""):
                return None
            return not is_false_value(value)
    return True


def apply_flow_rules(
    fields: Iterable[Dict[str, Any]],
    data: MutableMapping[str, Any],
    flow_state: Dict[str, Any] | None = None,
) -> Dict[str, List[str]]:
    """Apply reversible branch/group skips and return their provenance.

    Only skips created by this function are reopened when a parent answer changes.
    A user's explicit ``__SKIPPED__`` remains an explicit answer.
    """
    ordered = order_fields(fields)
    field_by_name = {str(f.get("name", "")): f for f in ordered}
    state = flow_state or {}
    branch_skipped = set(state.get("branch_skipped_keys", []))
    group_skipped = set(state.get("group_skipped_keys", []))

    # Resolve output-only fields from an earlier answer. These fields represent
    # physical marks on the PDF and must never become extra questions. Members
    # may be far apart in PDF order; resolving them does not affect fields in
    # between.
    for field in ordered:
        derived_from = field.get("derived_from")
        key = field.get("key")
        if not key or not isinstance(derived_from, dict) or not derived_from.get("field"):
            continue
        parent_ref = str(derived_from["field"])
        parent = field_by_name.get(parent_ref) or next(
            (candidate for candidate in field_by_name.values() if str(candidate.get("key", "")) == parent_ref),
            None,
        )
        if not parent:
            continue
        parent_value = data.get(parent.get("key", ""))
        if parent_value in (None, "", SKIPPED):
            data.pop(key, None)
            continue
        expected = derived_from.get("value", True)
        if isinstance(expected, bool):
            matches = (not is_false_value(parent_value)) if expected else is_false_value(parent_value)
        else:
            matches = str(parent_value).strip().casefold() == str(expected).strip().casefold()
        data[key] = "có" if matches else "không"

    # Auto-tick sole checkbox fields bound via string depends_on to a choice condition
    # (e.g. "Chọn 1 phương án" where each branch is a single PDF checkbox [37]..[40]).
    # This prevents asking a redundant Yes/No question right after the user picked an option.
    choice_parent_keys = {
        str(f.get("key") or "")
        for f in ordered
        if f.get("type") == "choice" and f.get("key")
    }
    branch_option_counts: Dict[Tuple[str, str], int] = {}
    for field in ordered:
        if field.get("derived_from"):
            continue
        dep = field.get("depends_on")
        if isinstance(dep, dict) and str(dep.get("field") or "") in choice_parent_keys and isinstance(dep.get("value"), str):
            pair = (str(dep["field"]), dep["value"].strip().casefold())
            branch_option_counts[pair] = branch_option_counts.get(pair, 0) + 1

    def _looks_like_checkbox_option(f: Dict[str, Any]) -> bool:
        ftype = str(f.get("type") or "").lower()
        if ftype in ("boolean", "checkbox"):
            return True
        if ftype == "digit_group":
            return False
        zones = f.get("visual_zones") or []
        return bool(
            zones
            and all(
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
            )
        )

    for field in ordered:
        if field.get("derived_from"):
            continue
        key = field.get("key")
        dep = field.get("depends_on")
        if not key or not isinstance(dep, dict):
            continue
        parent_key = str(dep.get("field") or "")
        expected = dep.get("value")
        if parent_key not in choice_parent_keys or not isinstance(expected, str) or not expected.strip():
            continue
        pair = (parent_key, expected.strip().casefold())
        if branch_option_counts.get(pair, 0) == 1 and _looks_like_checkbox_option(field):
            parent_value = data.get(parent_key)
            if parent_value in (None, "", SKIPPED):
                if key in branch_skipped:
                    data.pop(key, None)
                    branch_skipped.discard(key)
            elif str(parent_value).strip().casefold() == expected.strip().casefold():
                data[key] = "có"
                branch_skipped.discard(key)
            else:
                data[key] = SKIPPED
                branch_skipped.add(key)

    # Re-evaluate dependencies until parent/child cascades settle.
    changed = True
    while changed:
        changed = False
        for field in ordered:
            key = field.get("key")
            if not key:
                continue
            active = _dependency_is_active(field, field_by_name, data)
            if active is True:
                active = _legacy_label_dependency_active(field, ordered, data)
            if active is False:
                if data.get(key) != SKIPPED:
                    data[key] = SKIPPED
                    changed = True
                    branch_skipped.add(key)
                # Preserve provenance only if this engine (or one-of handling)
                # created the old skip. An explicit user skip must stay explicit
                # if the parent later becomes active again.
                elif key in branch_skipped or key in group_skipped:
                    branch_skipped.add(key)
            elif active is True and key in branch_skipped:
                if data.get(key) == SKIPPED:
                    data.pop(key, None)
                    changed = True
                branch_skipped.discard(key)
            elif key in branch_skipped and is_real_value(data.get(key)):
                branch_skipped.discard(key)

    # A valid answer to one member fulfils exactly one "one-of" group.
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for field in ordered:
        group = field.get("require_one_of_group")
        if group:
            groups.setdefault(str(group), []).append(field)
    for members in groups.values():
        fulfilled = any(is_real_value(data.get(member.get("key", ""))) for member in members)
        if fulfilled:
            for member in members:
                key = member.get("key")
                if key and not is_real_value(data.get(key)):
                    data[key] = SKIPPED
                    group_skipped.add(key)
        else:
            # Reopen only values the engine skipped; user skips must remain visible
            # so get_missing_fields can ask the group again.
            for member in members:
                key = member.get("key")
                if key in group_skipped:
                    if data.get(key) == SKIPPED:
                        data.pop(key, None)
                    group_skipped.discard(key)

    return {
        "branch_skipped_keys": sorted(branch_skipped),
        "group_skipped_keys": sorted(group_skipped),
    }


def get_missing_fields(fields: Iterable[Dict[str, Any]], data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the deterministic next questions, including an unmet one-of group."""
    ordered = order_fields(fields)
    field_by_name = {str(f.get("name", "")): f for f in ordered}
    for f in ordered:
        if f.get("key"):
            field_by_name[str(f.get("key"))] = f
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for field in ordered:
        if field.get("require_one_of_group"):
            groups.setdefault(str(field["require_one_of_group"]), []).append(field)

    unmet_representatives: Dict[str, str] = {}
    for group, members in groups.items():
        if not any(is_real_value(data.get(member.get("key", ""))) for member in members):
            candidate = next((m for m in members if data.get(m.get("key", "")) != SKIPPED), members[0])
            unmet_representatives[group] = candidate.get("key", "")

    missing: List[Dict[str, Any]] = []
    for field in ordered:
        key = field.get("key", "")
        if field.get("derived_from"):
            continue
        group = field.get("require_one_of_group")
        if group:
            if unmet_representatives.get(str(group)) == key:
                missing.append(field)
            continue
        if is_real_value(data.get(key)) or data.get(key) == SKIPPED:
            continue
        # A child waits for a missing parent; a false parent was already skipped.
        active = _dependency_is_active(field, field_by_name, data)
        if active is True:
            active = _legacy_label_dependency_active(field, ordered, data)
        if active is None:
            continue
        missing.append(field)
    return missing


def get_one_of_members(
    fields: Iterable[Dict[str, Any]],
    field_or_key: Dict[str, Any] | str,
) -> List[Dict[str, Any]]:
    """Return the alternatives belonging to the same legacy one-of group.

    Newer forms have a virtual ``choice`` lead field. Older saved forms only
    carry ``require_one_of_group`` on each alternative. Chat uses this helper
    to give both schemas the same two-step UX: choose an alternative, then
    provide its value.
    """
    ordered = order_fields(fields)
    if isinstance(field_or_key, dict):
        target = field_or_key
    else:
        target = next(
            (field for field in ordered if str(field.get("key", "")) == str(field_or_key)),
            None,
        )
    if not target or not target.get("require_one_of_group"):
        return []
    group = str(target["require_one_of_group"])
    return [field for field in ordered if str(field.get("require_one_of_group") or "") == group]


def build_one_of_choice_question(members: Iterable[Dict[str, Any]]) -> str:
    """Build the canonical, user-facing question for a legacy one-of group."""
    names = []
    for field in members:
        name = str(field.get("name") or field.get("key") or "").strip()
        # Labels such as "[15]" are useful for PDF ordering, not conversation.
        name = _LABEL_RE.sub("", name, count=1).strip(" .:-")
        names.append(name)
    names = [name for name in names if name]
    if not names:
        return "Bạn cần khai báo một trong các thông tin của nhóm này. Bạn muốn cung cấp thông tin nào?"
    if len(names) == 1:
        choices = names[0]
    elif len(names) == 2:
        choices = f"{names[0]} hoặc {names[1]}"
    else:
        choices = f"{', '.join(names[:-1])} hoặc {names[-1]}"
    return f"Bạn cần khai báo một trong các thông tin sau: {choices}. Bạn muốn cung cấp thông tin nào?"


def is_valid_one_of_next_field(
    fields: Iterable[Dict[str, Any]],
    representative: Dict[str, Any] | None,
    candidate_key: str | None,
) -> bool:
    """Allow the AI to move from a group representative to a chosen member."""
    if not representative or not candidate_key:
        return False
    return any(
        str(member.get("key", "")) == str(candidate_key)
        for member in get_one_of_members(fields, representative)
    )


def is_valid_next_question(fields, next_field, candidate_key, data) -> bool:
    """Enforce question order while allowing an unanswered active alternative."""
    if not next_field or not candidate_key:
        return False
    if candidate_key == next_field.get("key"):
        return True
    return (is_valid_one_of_next_field(fields, next_field, candidate_key)
            and data.get(candidate_key) in (None, ""))


def prepend_group_introduction(fields, candidate_key, reply, introduced_groups):
    """Show a configured cluster introduction once, before its first question."""
    introduced = list(introduced_groups or [])
    field = next((f for f in fields if f.get("key") == candidate_key), None)
    if (
        not field
        or field.get("condition_group_id")
        or field.get("alternative_group_id")
        or field.get("composite_group_id")
    ):
        return reply, introduced
    group = field.get("section_id")
    if not group or str(group) in introduced:
        return reply, introduced
    introduction = str(field.get("question_group") or "").strip()
    if not introduction:
        sec_name = str(field.get("section_name") or "").strip()
        if sec_name and not is_internal_group_label(sec_name):
            introduction = f"📌 **Phần {sec_name}:**"
    if not introduction:
        return reply, introduced
    if not introduction.endswith((":", "?", ".", "!")):
        introduction = f"{introduction}:"
    # The backend owns the introduction; avoid doubling it if an older agent
    # happens to include the exact configured text already.
    if introduction not in reply:
        reply = f"{introduction}\n\n{reply}"
    introduced.append(str(group))
    return reply, introduced


# ─── Composite Group Helpers (1 Big Input → Auto-Split Sub-fields) ────────────

_OPTIONAL_COMPOSITE_SUBFIELD_MARKERS = (
    "số nhà", "so nha", "tòa nhà", "toa nha",
    "đường", "duong", "phố", "pho", "ngõ", "ngo", "hẻm", "hem",
    "tổ", "to ", "thôn", "thon", "ấp", "ap ", "khóm", "khom", "khu phố", "khu pho", "bản", "buôn",
)


def get_composite_group_members(
    fields: Iterable[Dict[str, Any]],
    field_or_key: Dict[str, Any] | str,
) -> List[Dict[str, Any]]:
    """Return ordered physical fields belonging to the same composite group."""
    ordered = order_fields(fields)
    if isinstance(field_or_key, dict):
        target = field_or_key
    else:
        target = next(
            (f for f in ordered if str(f.get("key", "")) == str(field_or_key)),
            None,
        )
    if not target or not target.get("composite_group_id"):
        return []
    group_id = str(target["composite_group_id"])
    return [
        f for f in ordered
        if not f.get("is_virtual") and str(f.get("composite_group_id") or "") == group_id
    ]


_INTERNAL_GROUP_LABEL_RE = re.compile(
    r"^(?:nhóm\s*logic(?:\s*\d+)?|nhom\s*logic(?:\s*\d+)?|nhóm\s*\d+|nhom\s*\d+|"
    r"cụm\s*\d+|cum\s*\d+|chưa\s*đặt\s*tên.*|section_[\w\-]+|group_[\w\-]+|field_[\w\-]+|[a-z0-9_]{1,2})$",
    re.IGNORECASE | re.UNICODE,
)


def is_internal_group_label(name: str | None) -> bool:
    """Return True if a section/group label is an internal/placeholder name that must never be shown to citizens."""
    cleaned = (name or "").strip()
    if not cleaned:
        return True
    return bool(_INTERNAL_GROUP_LABEL_RE.match(cleaned))


def build_composite_group_question(
    members: Iterable[Dict[str, Any]],
    is_first: bool = False,
) -> str:
    """Build the single big prompt for a composite group (e.g. full address -> sub-fields)."""
    member_list = list(members)
    if not member_list:
        return "Bạn vui lòng cung cấp đầy đủ thông tin cho phần này nhé?"

    configured_q = next(
        (str(m.get("composite_question") or "").strip() for m in member_list if str(m.get("composite_question") or "").strip()),
        "",
    )
    if configured_q:
        q = configured_q
        if not q.endswith(("?", ":", ".")):
            q += "?"
        if is_first and len(q) > 1:
            return q[0].lower() + q[1:]
        return q

    raw_group_name = next(
        (
            str(m.get("composite_group_name") or m.get("section_name") or "").strip()
            for m in member_list
            if not is_internal_group_label(str(m.get("composite_group_name") or m.get("section_name") or "").strip())
        ),
        "",
    )
    names: List[str] = []
    for m in member_list:
        raw_name = str(m.get("name") or m.get("key") or "").strip()
        clean_name = _LABEL_RE.sub("", raw_name, count=1).strip(" .:-")
        if clean_name:
            names.append(clean_name)

    parts_hint = f" (gồm: {', '.join(names)})" if names else ""
    if raw_group_name:
        q = f"bạn vui lòng cung cấp đầy đủ thông tin **{raw_group_name}**{parts_hint} trong một câu trả lời nhé?"
    else:
        q = f"bạn vui lòng cung cấp đầy đủ các thông tin sau{parts_hint} trong một câu trả lời nhé?"
    if not is_first:
        q = q[0].upper() + q[1:]
    return q


def _classify_address_slot(field_name: str) -> str | None:
    """Classify a Vietnamese address sub-field into a canonical slot."""
    n = (field_name or "").strip().lower()
    if any(k in n for k in ("số nhà", "so nha")):
        return "house_number"
    if any(k in n for k in ("tòa nhà", "toà nhà", "toa nha")):
        return "building"
    if any(k in n for k in ("ngõ", "ngo", "hẻm", "hem", "ngách")) and not any(k in n for k in ("đường", "duong", "phố", "pho")):
        return "alley"
    if any(k in n for k in ("đường", "duong", "phố", "pho", "ngõ", "ngo", "hẻm", "hem")) and "khu phố" not in n and "thành phố" not in n:
        return "street"
    if any(k in n for k in ("ấp", "thôn", "khóm", "tổ", "khu phố", "bản", "buôn", "xóm", "làng")):
        return "hamlet"
    if "tỉnh" in n or ("thành phố" in n and "trực thuộc" in n) or "tỉnh/tp" in n or "tỉnh/thành" in n:
        return "province"
    if any(k in n for k in ("huyện", "quận", "thị xã")):
        return "district"
    if any(k in n for k in ("xã", "phường", "thị trấn")):
        return "ward"
    if "thành phố" in n or "tp" in n:
        return "district_or_province"
    if re.fullmatch(r"(?:\[\d+(?:\.\d+)*\]\s*)?(?:\d+(?:\.\d+)*\.?\s*)?(?:địa\s*chỉ|dia\s*chi)(?:\s+(?:thửa\s*đất|cư\s*trú|nhà\s*ở|bất\s*động\s*sản))?", n):
        return "full_address"
    return None


def extract_composite_address_deterministic(
    text: str,
    members: Iterable[Dict[str, Any]],
) -> Dict[str, str]:
    """Best-effort Vietnamese address splitter for composite address groups.

    Used as a deterministic complement to LLM extraction so rural and urban
    addresses like "123 Lê Lợi, ấp Tân Bình, xã Tân Hạnh, huyện Long Hồ, tỉnh Vĩnh Long"
    reliably populate their sub-fields.
    """
    member_list = list(members)
    if not text or not member_list:
        return {}

    slot_to_key: Dict[str, str] = {}
    for m in member_list:
        key = str(m.get("key") or "")
        slot = _classify_address_slot(str(m.get("name") or m.get("description") or ""))
        if key and slot and slot not in slot_to_key:
            slot_to_key[slot] = key

    # Only run when the composite group actually looks like an address group (>= 2 address slots)
    if len(slot_to_key) < 2:
        return {}

    raw_parts = [p.strip(" .;-") for p in re.split(r"[,;\n]+", text) if p.strip(" .;-")]
    if not raw_parts:
        return {}

    extracted_slots: Dict[str, str] = {}
    remaining: List[str] = []

    for part in raw_parts:
        low = part.lower()
        if re.match(r"^(?:tỉnh|tp\.?\s*hồ\s*chí\s*minh|tp\.?\s*hà\s*nội|tp\.?\s*cần\s*thơ|tp\.?\s*đà\s*nẵng|tp\.?\s*hải\s*phòng|thành\s*phố\s*(?:hồ\s*chí\s*minh|hà\s*nội|cần\s*thơ|đà\s*nẵng|hải\s*phòng))\b", low):
            extracted_slots.setdefault("province", part)
        elif re.match(r"^(?:huyện|quận|thị\s*xã|tx\.?|thành\s*phố|tp\.?)\s+", low):
            if "district" in slot_to_key and "district" not in extracted_slots:
                extracted_slots["district"] = part
            elif "province" in slot_to_key and "province" not in extracted_slots:
                extracted_slots["province"] = part
            else:
                remaining.append(part)
        elif re.match(r"^(?:xã|phường|thị\s*trấn|tt\.?)\s+", low):
            extracted_slots.setdefault("ward", part)
        elif re.match(r"^(?:ấp|thôn|khóm|tổ|khu\s*phố|kp\.?|bản|buôn|xóm)\s+", low):
            if "hamlet" in extracted_slots:
                extracted_slots["hamlet"] = f"{extracted_slots['hamlet']}, {part}"
            else:
                extracted_slots["hamlet"] = part
        elif re.match(r"^(?:tòa\s*nhà|toà\s*nhà|toa\s*nha|chung\s*cư|block)\s+", low):
            if "building" in slot_to_key:
                extracted_slots.setdefault("building", part)
            else:
                remaining.append(part)
        elif re.match(r"^(?:ngõ|hẻm|ngách)\s+", low):
            if "alley" in slot_to_key:
                extracted_slots.setdefault("alley", part)
            else:
                extracted_slots.setdefault("street", part)
        elif re.match(r"^(?:đường|phố|quốc\s*lộ|tỉnh\s*lộ|ql\.?|tl\.?)\s+", low):
            extracted_slots.setdefault("street", part)
        else:
            remaining.append(part)

    # Check if the first remaining segment is "<số nhà> <tên đường>" (e.g. "123 Lê Lợi" or "Số 45/2 đường Nguyễn Huệ")
    if remaining:
        first = remaining[0]
        m_num_street = re.match(
            r"^(?:số(?:\s*nhà)?\s*)?(\d+[a-zA-Z]?(?:/\d+[a-zA-Z]?)*)\s+(?:đường\s+|phố\s+)?(.+)$",
            first,
            flags=re.IGNORECASE,
        )
        if m_num_street and ("house_number" in slot_to_key or "street" in slot_to_key):
            num_val = m_num_street.group(1).strip()
            street_val = m_num_street.group(2).strip()
            if "house_number" in slot_to_key and "house_number" not in extracted_slots:
                extracted_slots["house_number"] = num_val
            if "street" in slot_to_key and "street" not in extracted_slots and street_val:
                extracted_slots["street"] = street_val
            remaining = remaining[1:]
        elif re.match(r"^(?:số(?:\s*nhà)?\s*)?\d+[a-zA-Z]?(?:/\d+[a-zA-Z]?)*$", first, flags=re.IGNORECASE):
            if "house_number" in slot_to_key and "house_number" not in extracted_slots:
                extracted_slots["house_number"] = re.sub(r"^số(?:\s*nhà)?\s*", "", first, flags=re.IGNORECASE).strip()
                remaining = remaining[1:]

    # If the last remaining part looks like a bare province name (e.g. "... huyện Long Hồ, Vĩnh Long")
    if remaining and "province" in slot_to_key and "province" not in extracted_slots:
        if any(k in extracted_slots for k in ("district", "ward", "hamlet")):
            extracted_slots["province"] = remaining[-1]
            remaining = remaining[:-1]

    result: Dict[str, str] = {}
    # If a 3-field address (e.g. [08] Địa chỉ, [09] Quận/huyện, [10] Tỉnh/TP) has no ward slot,
    # keep the ward inside the street/full_address slot rather than losing it or pushing it to district.
    if "ward" in extracted_slots and "ward" not in slot_to_key:
        if "full_address" in slot_to_key:
            pass  # full_address already captures the whole address below
        elif "street" in slot_to_key:
            extracted_slots["street"] = (
                f"{extracted_slots['street']}, {extracted_slots['ward']}"
                if extracted_slots.get("street")
                else extracted_slots["ward"]
            )
    if "full_address" in slot_to_key and extracted_slots:
        if "ward" not in slot_to_key and ("district" in slot_to_key or "province" in slot_to_key):
            # Keep only the local prefix (remaining + house/street/hamlet/ward) in [08] so district/province aren't duplicated
            local_parts = list(remaining) + [
                extracted_slots[s]
                for s in ("house_number", "building", "alley", "street", "hamlet", "ward")
                if extracted_slots.get(s)
            ]
            result[slot_to_key["full_address"]] = (
                ", ".join(local_parts) if local_parts else " ".join(text.split()).strip(" .;-")
            )
        else:
            result[slot_to_key["full_address"]] = " ".join(text.split()).strip(" .;-")
    for slot, val in extracted_slots.items():
        target_key = slot_to_key.get(slot)
        if not target_key and slot in ("district", "province"):
            target_key = slot_to_key.get("district_or_province")
        if target_key and val:
            result[target_key] = val.strip()
    return result


def finalize_composite_group_turn(
    fields: Iterable[Dict[str, Any]],
    composite_group_id: str,
    collected_data: MutableMapping[str, Any],
) -> List[str]:
    """Auto-skip unmentioned optional sub-fields after a composite answer is extracted.

    When a citizen answers a composite address prompt with e.g.
    "Ấp Tân Bình, xã Tân Hạnh, huyện Long Hồ, tỉnh Vĩnh Long",
    rural addresses have no house number or street name. Marking those optional
    sub-fields as ``__SKIPPED__`` prevents tedious follow-up questions while
    preserving any genuinely missing *required* sub-field so the agent can ask it.
    """
    members = [
        f for f in order_fields(fields)
        if not f.get("is_virtual") and str(f.get("composite_group_id") or "") == str(composite_group_id)
    ]
    if not members:
        return []

    has_any_real = any(is_real_value(collected_data.get(str(m.get("key") or ""))) for m in members)
    if not has_any_real:
        return []

    auto_skipped: List[str] = []
    for m in members:
        key = str(m.get("key") or "")
        if not key or is_real_value(collected_data.get(key)) or collected_data.get(key) == SKIPPED:
            continue
        name_low = str(m.get("name") or "").lower()
        is_core_admin_unit = any(
            adm in name_low for adm in ("tỉnh", "thành phố", "quận", "huyện", "thị xã", "xã", "phường", "thị trấn")
        )
        is_opt_address = (not is_core_admin_unit) and any(
            marker in name_low for marker in _OPTIONAL_COMPOSITE_SUBFIELD_MARKERS
        )
        if not m.get("required") or is_opt_address:
            collected_data[key] = SKIPPED
            auto_skipped.append(key)
    return auto_skipped


def _find_semantic_field_key(
    form_fields: List[Dict[str, Any]],
    include_any: Tuple[str, ...],
    exclude_any: Tuple[str, ...] = (),
    *,
    skip_composite: bool = False,
) -> str | None:
    """Resolve a physical field key by semantic name rather than hardcoded key IDs."""
    for f in order_fields(form_fields):
        if not isinstance(f, dict) or f.get("is_virtual"):
            continue
        if skip_composite and f.get("composite_group_id"):
            continue
        key = str(f.get("key") or "")
        if not key:
            continue
        label = f"{f.get('name') or ''} {f.get('description') or ''}".lower()
        if exclude_any and any(ex in label for ex in exclude_any):
            continue
        if any(inc in label for inc in include_any):
            return key
    return None


_SECONDARY_ENTITY_MARKERS = (
    "đại lý", "dai ly", "ủy quyền", "uy quyen", "khai thay",
    "đồng sở hữu", "dong so huu", "người sử dụng đất 2", "nguoi su dung dat 2",
    "chủ sở hữu 2", "chu so huu 2", "sử dụng đất thứ 2", "đồng chủ sở hữu",
    "người chuyển giao", "nguoi chuyen giao", "bên chuyển nhượng", "ben chuyen nhuong",
    "chủ dự án", "chu du an", "vợ", "chồng",
)


def extract_multi_fields_deterministic(text: str, form_fields: List[Dict[str, Any]]) -> Dict[str, str]:
    """Deterministic multi-field extraction when user provides batch declarations.

    Matches target fields semantically by name/description so fields from one
    template (e.g. Mẫu 18) can never overwrite unrelated keys on another form.
    When the text mentions a secondary entity (e.g. Đại lý thuế, Đồng sở hữu 2),
    primary taxpayer personal keys are skipped so they can never be clobbered.
    """
    if not text or not form_fields:
        return {}

    text_low = text.lower()
    mentions_secondary_entity = any(marker in text_low for marker in _SECONDARY_ENTITY_MARKERS)

    extracted: Dict[str, str] = {}

    # 1. Nơi tiếp nhận / Kính gửi
    k_recipient = _find_semantic_field_key(
        form_fields,
        ("nơi tiếp nhận", "kính gửi", "cơ quan tiếp nhận"),
        ("đại lý",),
    )
    if k_recipient:
        m = re.search(r"(?:nơi\s*tiếp\s*nhận(?:\s*là)?|kính\s*gửi)\s*[:=]?\s*([^;,\.]+)", text, re.IGNORECASE)
        if m:
            extracted[k_recipient] = m.group(1).strip(" .;,")

    # 2. Họ và tên (người nộp thuế / người sử dụng đất chính, tránh đại lý / đồng sở hữu 2)
    k_name = None if mentions_secondary_entity else _find_semantic_field_key(
        form_fields,
        ("họ và tên", "họ tên", "tên người sử dụng", "tên người nộp thuế"),
        ("đại lý", "người sử dụng đất 2", "đồng sở hữu", "vợ", "chồng"),
    )
    if k_name:
        m = re.search(r"(?:tôi\s*tên(?:\s*là)?|họ\s*và\s*tên(?:\s*là)?|tên\s*tôi\s*là)\s*[:=]?\s*([^;,\.]+)", text, re.IGNORECASE)
        if m:
            extracted[k_name] = m.group(1).strip(" .;,")

    # 3. Giấy tờ nhân thân / CCCD — bắt buộc đúng 12 chữ số CCCD
    k_cccd = None if mentions_secondary_entity else _find_semantic_field_key(
        form_fields,
        ("giấy tờ nhân thân", "cccd", "căn cước", "cmnd", "số định danh"),
        ("ngày cấp", "nơi cấp", "cơ quan cấp", "đại lý", "2"),
    )
    if k_cccd:
        m_edit = re.search(r"sửa\s*lại\s*(?:giấy\s*tờ\s*nhân\s*thân\s*(?:thành)?)\s*[:=]?\s*([^;\.]+)", text, re.IGNORECASE)
        raw_cccd = None
        if m_edit and any(kw in m_edit.group(1).lower() for kw in ("căn cước", "cccd", "cmnd")):
            raw_cccd = m_edit.group(1).strip(" .;,")
        else:
            m = re.search(r"(?:giấy\s*tờ\s*nhân\s*thân(?:\s*là)?\s*[:=]?\s*|(?<!\w)(?:cccd|cmnd|căn\s*cước\s*công\s*dân)\s*(?:số)?\s*[:=]?\s*)([a-zA-Z0-9\s\.\-]+?)(?=[;,\.]|(?:\s+địa\s*chỉ|\s+điện\s*thoại|$))", text, re.IGNORECASE)
            if m:
                raw_cccd = re.sub(
                    r"^(?:giấy\s*tờ\s*nhân\s*thân|căn\s*cước(?:\s*công\s*dân)?|cccd|cmnd)(?:\s*là)?\s*(?:số)?\s*[:=]?\s*",
                    "",
                    m.group(0).strip(" .;,"),
                    flags=re.IGNORECASE,
                ).strip(" .;,")
        if raw_cccd:
            cleaned_cccd = re.sub(
                r"^(?:căn\s*cước(?:\s*công\s*dân)?|cccd|cmnd)\s*(?:số)?\s*[:=]?\s*",
                "",
                raw_cccd,
                flags=re.IGNORECASE,
            )
            cleaned_cccd = re.sub(r"[\s.\-]", "", cleaned_cccd)
            if re.fullmatch(r"\d{12}", cleaned_cccd):
                extracted[k_cccd] = cleaned_cccd

    # 4. Địa chỉ đơn (chỉ match trường địa chỉ tổng, không ghi đè vào ô con hoặc đại lý)
    k_addr = None if (mentions_secondary_entity or "thửa đất" in text_low) else _find_semantic_field_key(
        form_fields,
        ("địa chỉ",),
        ("đại lý", "thửa đất", "số nhà", "đường", "tổ", "thôn", "phường", "xã", "quận", "huyện", "tỉnh", "email", "thư điện tử"),
        skip_composite=True,
    )
    if k_addr:
        m = re.search(r"(?:địa\s*chỉ(?:\s*là)?)\s*[:=]?\s*([^;]+?)(?=[;]|(?:\s+điện\s*thoại|\s+sđt|$))", text, re.IGNORECASE)
        if m:
            extracted[k_addr] = m.group(1).strip(" .;,")

    # 5. Điện thoại
    k_phone = None if mentions_secondary_entity else _find_semantic_field_key(
        form_fields,
        ("điện thoại", "sđt", "phone"),
        ("đại lý",),
    )
    if k_phone:
        if re.search(r"(?:không\s*có\s*(?:số\s*)?điện\s*thoại|bỏ\s*qua\s*(?:trường\s*)?(?:số\s*)?điện\s*thoại)", text, re.IGNORECASE):
            extracted[k_phone] = SKIPPED
        else:
            m = re.search(r"(?:số\s*điện\s*thoại(?:\s*đúng)?(?:\s*là)?|điện\s*thoại(?:\s*là)?|sđt(?:\s*là)?)\s*[:=]?\s*([0-9\s\.\-\+]{9,15})", text, re.IGNORECASE)
            if m:
                clean_phone = re.sub(r"[^\d\+]", "", m.group(1))
                extracted[k_phone] = clean_phone

    # 6. Email / Hộp thư điện tử
    k_email = None if mentions_secondary_entity else _find_semantic_field_key(
        form_fields,
        ("email", "hộp thư", "thư điện tử"),
        ("đại lý",),
    )
    if k_email:
        if re.search(r"(?:không\s*có\s*email|bỏ\s*qua\s*(?:trường\s*)?email|không\s*có\s*hộp\s*thư)", text, re.IGNORECASE):
            extracted[k_email] = SKIPPED
        else:
            m = re.search(r"(?:email(?:\s*là)?|hộp\s*thư(?:\s*điện\s*tử)?(?:\s*là)?)\s*[:=]?\s*([^\s;,]+@[^\s;,]+)", text, re.IGNORECASE)
            if m:
                extracted[k_email] = m.group(1).strip(" .;,")

    # 7. Nội dung biến động
    k_change = _find_semantic_field_key(form_fields, ("nội dung biến động",))
    if k_change:
        m = re.search(r"(?:nội\s*dung\s*biến\s*động(?:\s*là)?)\s*[:=]?\s*([^;]+?)(?=[;]|$)", text, re.IGNORECASE)
        if m:
            extracted[k_change] = m.group(1).strip(" .;,")

    # 8. Giấy tờ liên quan thứ hai
    k_doc2 = _find_semantic_field_key(form_fields, ("giấy tờ liên quan 2", "giấy tờ liên quan thứ hai", "giấy tờ thứ 2", "giấy tờ thứ hai"))
    if k_doc2:
        m = re.search(r"(?:giấy\s*tờ(?:\s*liên\s*quan)?\s*thứ\s*hai(?:\s*là)?)\s*[:=]?\s*([^;]+?)(?=[;]|$)", text, re.IGNORECASE)
        if m:
            extracted[k_doc2] = m.group(1).strip(" .;,")

    # 9. Giấy tờ liên quan thứ ba
    k_doc3 = _find_semantic_field_key(form_fields, ("giấy tờ liên quan 3", "giấy tờ liên quan thứ ba", "giấy tờ thứ 3", "giấy tờ thứ ba"))
    if k_doc3:
        m = re.search(r"(?:giấy\s*tờ(?:\s*liên\s*quan)?\s*thứ\s*ba(?:\s*là)?)\s*[:=]?\s*([^;]+?)(?=[;]|$)", text, re.IGNORECASE)
        if m:
            extracted[k_doc3] = m.group(1).strip(" .;,")

    # 10. Nơi viết đơn
    k_place = _find_semantic_field_key(form_fields, ("nơi viết đơn", "tỉnh (nơi viết)"))
    if k_place:
        m = re.search(r"(?:nơi\s*viết\s*đơn(?:\s*là)?)\s*[:=]?\s*([^;\.]+)", text, re.IGNORECASE)
        if m:
            extracted[k_place] = m.group(1).strip(" .;,")

    return extracted


# ─── Smart Edit Disambiguation (tránh sửa nhầm khi biểu mẫu có nhiều trường cùng loại) ───

_EDIT_COMMAND_RE = re.compile(
    r"\b(?:sửa(?:\s*lại)?|sua(?:\s*lai)?|đổi(?:\s*lại)?|doi(?:\s*lai)?|"
    r"cập\s*nhật(?:\s*lại)?|cap\s*nhat(?:\s*lai)?|thay\s*đổi|thay\s*doi|"
    r"chỉnh\s*sửa|chinh\s*sua|điền\s*lại|dien\s*lai)\b",
    re.IGNORECASE | re.UNICODE,
)

_CANCEL_EDIT_RE = re.compile(
    r"^\s*(?:hủy|huy|thôi|thoi|không\s*sửa(?:\s*nữa)?|khong\s*sua(?:\s*nua)?|"
    r"ko\s*sửa(?:\s*nữa)?|bỏ\s*qua|bo\s*qua|hủy\s*sửa|huy\s*sua)\s*$",
    re.IGNORECASE | re.UNICODE,
)

# (category_id, display_label, user_cues, field_include_any, field_exclude_any)
_EDIT_CATEGORY_SPECS: Tuple[Tuple[str, str, Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]], ...] = (
    (
        "phone",
        "Số điện thoại",
        ("số điện thoại", "so dien thoai", "điện thoại", "dien thoai", "sđt", "sdt", "phone"),
        ("điện thoại", "sđt", "phone"),
        ("fax",),
    ),
    (
        "email",
        "Email",
        ("email", "hộp thư", "hop thu", "thư điện tử", "thu dien tu"),
        ("email", "hộp thư", "thư điện tử"),
        (),
    ),
    (
        "mst",
        "Mã số thuế",
        ("mã số thuế", "ma so thue", "mst"),
        ("mã số thuế", "mst"),
        ("chưa có mst", "chua co mst"),
    ),
    (
        "issue_date",
        "Ngày cấp",
        ("ngày cấp", "ngay cap"),
        ("ngày cấp",),
        (),
    ),
    (
        "issue_place",
        "Nơi cấp",
        ("nơi cấp", "noi cap", "cơ quan cấp", "co quan cap"),
        ("nơi cấp", "cơ quan cấp"),
        (),
    ),
    (
        "dob",
        "Ngày sinh",
        ("ngày sinh", "ngay sinh", "ngày tháng năm sinh", "ngày/tháng/năm sinh"),
        ("ngày sinh", "ngày/tháng/năm sinh"),
        (),
    ),
    (
        "cccd",
        "CCCD / CMND",
        ("cccd", "căn cước", "can cuoc", "cmnd", "giấy tờ nhân thân", "giay to nhan than", "số định danh"),
        ("cccd", "căn cước", "cmnd", "giấy tờ nhân thân", "số định danh", "hộ chiếu"),
        ("ngày cấp", "nơi cấp", "cơ quan cấp"),
    ),
    (
        "address",
        "Địa chỉ",
        ("địa chỉ", "dia chi"),
        ("địa chỉ",),
        ("email", "thư điện tử"),
    ),
    (
        "name",
        "Họ và tên",
        ("họ và tên", "ho va ten", "họ tên", "ho ten", "tên người", "tên đại lý", "tên chủ"),
        ("họ và tên", "họ tên", "tên người", "tên tổ chức", "tên đại lý", "tên chủ", "tên cá nhân"),
        ("địa chỉ", "mã số thuế", "mst", "điện thoại", "ngày", "hợp đồng"),
    ),
    (
        "area",
        "Diện tích",
        ("diện tích", "dien tich"),
        ("diện tích",),
        (),
    ),
)

_CONTEXT_HINTS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("đại lý thuế", ("đại lý", "dai ly", "khai thay", "ủy quyền", "uy quyen")),
    ("người nộp thuế", ("người nộp thuế", "nguoi nop thue", "nộp thuế", "của tôi", "cua toi", "bản thân")),
    ("người sử dụng đất 2", ("người sử dụng đất 2", "nguoi su dung dat 2", "đồng sở hữu", "dong so huu", "đồng chủ sở hữu", "thứ 2", "thứ hai", "số 2")),
    ("người sử dụng đất 1", ("người sử dụng đất 1", "nguoi su dung dat 1", "người sử dụng đất số 1", "thứ 1", "thứ nhất", "số 1")),
    ("người chuyển giao", ("chuyển giao", "chuyen giao", "bên chuyển nhượng", "ben chuyen nhuong")),
    ("thửa đất", ("thửa đất", "thua dat", "đất chịu thuế", "dat chiu thue")),
    ("cư trú", ("cư trú", "cu tru", "thường trú", "thuong tru", "nhận thông báo", "nhan thong bao")),
    ("dự án", ("dự án", "du an", "chung cư", "chung cu")),
    ("giấy chứng nhận", ("giấy chứng nhận", "giay chung nhan", "sổ đỏ", "so do", "gcn")),
)


def is_cancel_edit_reply(text: str) -> bool:
    return bool(_CANCEL_EDIT_RE.match(text or ""))


def format_field_display_name(field: Dict[str, Any]) -> str:
    """Return a clean human-readable field label with meaningful group context."""
    raw_name = str(field.get("name") or field.get("key") or "").strip()
    clean_name = _LABEL_RE.sub("", raw_name, count=1).strip(" .:-")
    group_name = str(
        field.get("composite_group_name")
        or field.get("condition_group_name")
        or field.get("section_name")
        or ""
    ).strip()
    if group_name and not is_internal_group_label(group_name) and group_name.lower() not in clean_name.lower():
        return f"{clean_name} *(mục {group_name})*"
    return clean_name


def _field_context_blob(field: Dict[str, Any]) -> str:
    parts = [
        str(field.get("name") or ""),
        str(field.get("description") or ""),
        str(field.get("section_name") or ""),
        str(field.get("condition_group_name") or ""),
        str(field.get("composite_group_name") or ""),
        str(field.get("alternative_branch_name") or ""),
    ]
    return " ".join(parts).lower()


def _extract_edit_target_and_value(text: str) -> Tuple[str, str | None]:
    """Split an edit command into (target_phrase, new_value_or_None)."""
    cleaned = " ".join((text or "").split()).strip()
    m_val = re.search(
        r"\b(?:thành|thanh|sang|đổi\s*thành|doi\s*thanh|là|la)\s*[:=]?\s*(.+)$",
        cleaned,
        flags=re.IGNORECASE | re.UNICODE,
    )
    if m_val:
        target = cleaned[: m_val.start()].strip(" ,:;-")
        value = m_val.group(1).strip(" .;,\"'")
        return target, (value or None)
    m_colon = re.search(r"[:=]\s*(.+)$", cleaned)
    if m_colon:
        target = cleaned[: m_colon.start()].strip(" ,:;-")
        value = m_colon.group(1).strip(" .;,\"'")
        return target, (value or None)
    return cleaned, None


def _collect_edit_candidates(
    category_id: str,
    include_any: Tuple[str, ...],
    exclude_any: Tuple[str, ...],
    form_fields: List[Dict[str, Any]],
    collected_data: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Collect active physical fields (or composite address groups) matching an edit category."""
    ordered = order_fields(form_fields)
    candidates: List[Dict[str, Any]] = []
    seen_comp_groups: set[str] = set()

    for f in ordered:
        if not isinstance(f, dict) or f.get("is_virtual"):
            continue
        key = str(f.get("key") or "")
        if not key or f.get("value_source") in {"formula", "current_date"}:
            continue

        # Composite address groups appear as ONE logical editable target
        comp_id = str(f.get("composite_group_id") or "")
        if category_id == "address" and comp_id:
            if comp_id in seen_comp_groups:
                continue
            members = get_composite_group_members(ordered, f)
            slot_count = sum(
                1 for m in members if _classify_address_slot(str(m.get("name") or "")) is not None
            )
            if slot_count >= 2:
                seen_comp_groups.add(comp_id)
                member_vals = [
                    str(collected_data.get(str(m.get("key") or ""))).strip()
                    for m in members
                    if is_real_value(collected_data.get(str(m.get("key") or "")))
                ]
                group_label = str(
                    f.get("composite_group_name") or f.get("section_name") or "Địa chỉ"
                ).strip()
                if is_internal_group_label(group_label):
                    group_label = "Địa chỉ"
                candidates.append({
                    "kind": "composite",
                    "key": key,
                    "composite_group_id": comp_id,
                    "label": group_label,
                    "display_name": f"**{group_label}**",
                    "current_value": ", ".join(member_vals),
                    "has_real_value": bool(member_vals),
                    "is_skipped": all(collected_data.get(str(m.get("key") or "")) == SKIPPED for m in members),
                    "context_blob": f"{group_label} " + " ".join(_field_context_blob(m) for m in members),
                })
                continue

        name_low = str(f.get("name") or "").lower()
        if exclude_any and any(ex in name_low for ex in exclude_any):
            continue
        if not any(inc in name_low for inc in include_any):
            continue
        val = collected_data.get(key)
        candidates.append({
            "kind": "field",
            "key": key,
            "label": str(f.get("name") or key).strip(),
            "display_name": f"**{format_field_display_name(f)}**" if "*(mục " not in format_field_display_name(f) else format_field_display_name(f).replace(" *(mục ", "** *(mục ", 1).replace("", "**", 1),
            "current_value": str(val).strip() if is_real_value(val) else "",
            "has_real_value": is_real_value(val),
            "is_skipped": val == SKIPPED,
            "context_blob": _field_context_blob(f),
        })

    # Prefer currently filled fields; if none filled yet, include non-skipped fields
    filled = [c for c in candidates if c["has_real_value"]]
    if filled:
        return filled
    active = [c for c in candidates if not c["is_skipped"]]
    return active or candidates


def parse_edit_request(
    text: str,
    form_fields: List[Dict[str, Any]],
    collected_data: Dict[str, Any],
) -> Dict[str, Any] | None:
    """Detect a single-target edit command and check whether it is unique or ambiguous.

    Returns:
      - {"status": "ambiguous", "category_label": ..., "candidates": [...], "new_value": ...}
      - {"status": "resolved", "category_label": ..., "candidate": {...}, "new_value": ...}
      - None (not a recognized edit command or multi-field batch edit -> let LLM handle)
    """
    if not text or not form_fields or ";" in text:
        return None
    if not _EDIT_COMMAND_RE.search(text):
        return None

    target_phrase, new_value = _extract_edit_target_and_value(text)
    target_low = target_phrase.lower()

    matched_spec = None
    for spec in _EDIT_CATEGORY_SPECS:
        if any(cue in target_low for cue in spec[2]):
            matched_spec = spec
            break
    if not matched_spec:
        return None

    cat_id, cat_label, _, include_any, exclude_any = matched_spec
    candidates = _collect_edit_candidates(cat_id, include_any, exclude_any, form_fields, collected_data)
    if not candidates:
        return None

    # Clean display_name formatting cleanly
    for c in candidates:
        if c["kind"] == "field":
            fdef = next((f for f in form_fields if str(f.get("key") or "") == c["key"]), {})
            raw_fmt = format_field_display_name(fdef)
            if " *(mục " in raw_fmt:
                base, rest = raw_fmt.split(" *(mục ", 1)
                c["display_name"] = f"**{base}** *(mục {rest}"
            else:
                c["display_name"] = f"**{raw_fmt}**"

    if len(candidates) == 1:
        return {
            "status": "resolved",
            "category_label": cat_label,
            "candidate": candidates[0],
            "new_value": new_value,
        }

    # Try narrowing down by entity/section context mentioned in target_phrase
    matched_by_ctx: List[Dict[str, Any]] = []
    for _, hint_keywords in _CONTEXT_HINTS:
        if any(hk in target_low for hk in hint_keywords):
            narrowed = [
                c for c in candidates
                if any(hk in c["context_blob"] for hk in hint_keywords)
            ]
            if len(narrowed) == 1:
                return {
                    "status": "resolved",
                    "category_label": cat_label,
                    "candidate": narrowed[0],
                    "new_value": new_value,
                }
            if narrowed:
                matched_by_ctx = narrowed

    final_candidates = matched_by_ctx if len(matched_by_ctx) >= 2 else candidates
    return {
        "status": "ambiguous",
        "category_label": cat_label,
        "candidates": final_candidates,
        "new_value": new_value,
    }


def build_edit_disambiguation_question(
    category_label: str,
    candidates: List[Dict[str, Any]],
    new_value: str | None = None,
) -> str:
    """Build a clear numbered clarification question when >= 2 matching fields exist."""
    val_clause = f" thành **{new_value}**" if new_value else ""
    lines = [
        f"Biểu mẫu hiện có **{len(candidates)} mục {category_label}** đang có dữ liệu. Bạn muốn sửa mục nào{val_clause}?"
    ]
    for idx, c in enumerate(candidates, start=1):
        cur = f" — hiện tại: `{c['current_value']}`" if c.get("current_value") else ""
        lines.append(f"{idx}. {c['display_name']}{cur}")
    lines.append("*(Bạn chỉ cần gõ số thứ tự hoặc tên mục muốn sửa nhé; gõ **hủy** nếu không muốn sửa nữa)*")
    return "\n".join(lines)


def resolve_pending_edit_choice(
    text: str,
    candidates: List[Dict[str, Any]],
) -> Dict[str, Any] | None:
    """Resolve user's selection ('1', 'mục 2', 'đại lý thuế', ...) to one pending edit candidate."""
    if not text or not candidates:
        return None
    cleaned = " ".join(text.strip().lower().split())

    m_idx = re.fullmatch(r"(?:số|so|mục|muc|cái|cai|chọn|chon|lựa\s*chọn)?\s*(\d+)", cleaned)
    if m_idx:
        idx = int(m_idx.group(1))
        if 1 <= idx <= len(candidates):
            return candidates[idx - 1]

    # Context hint match
    for _, hint_keywords in _CONTEXT_HINTS:
        if any(hk in cleaned for hk in hint_keywords):
            hits = [c for c in candidates if any(hk in c.get("context_blob", "") for hk in hint_keywords)]
            if len(hits) == 1:
                return hits[0]

    # Token overlap on candidate context_blob
    tokens = {t for t in re.findall(r"[a-zA-Z0-9À-ỹ]+", cleaned) if len(t) >= 2}
    if tokens:
        scored = []
        for c in candidates:
            blob_tokens = set(re.findall(r"[a-zA-Z0-9À-ỹ]+", c.get("context_blob", "")))
            overlap = len(tokens & blob_tokens)
            if overlap > 0:
                scored.append((overlap, c))
        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            if len(scored) == 1 or scored[0][0] > scored[1][0]:
                return scored[0][1]

    return None

