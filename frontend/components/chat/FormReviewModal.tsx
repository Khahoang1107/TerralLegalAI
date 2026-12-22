import React, { useState, useEffect, useRef } from "react";
import { formsApi } from "@/lib/api";
import { X, Download, FileText, RefreshCw, ExternalLink } from "lucide-react";

interface FormReviewModalProps {
  formId: string;
  initialData: Record<string, string>;
  onClose: () => void;
}

const SKIP_LITERALS = new Set(["__skipped__", "bỏ qua", "bo qua", "skip"]);

function parseViNumber(raw: string | undefined): number | null {
  if (!raw) return null;
  let cleaned = String(raw).trim();
  if (!cleaned || SKIP_LITERALS.has(cleaned.toLowerCase())) return null;
  cleaned = cleaned.replace(/(?:đồng|dong|vnđ|vnd|m2|m²|%)\s*$/i, "").replace(/\s+/g, "");
  if (!/^[-+]?\d[\d.,]*$/.test(cleaned)) return null;
  if (cleaned.includes(".") && cleaned.includes(",")) {
    cleaned = cleaned.replace(/\./g, "").replace(",", ".");
  } else if ((cleaned.match(/\./g) || []).length > 1 || (cleaned.includes(".") && cleaned.split(".").pop()?.length === 3)) {
    cleaned = cleaned.replace(/\./g, "");
  } else if ((cleaned.match(/,/g) || []).length > 1 || (cleaned.includes(",") && cleaned.split(",").pop()?.length === 3)) {
    cleaned = cleaned.replace(/,/g, "");
  } else {
    cleaned = cleaned.replace(",", ".");
  }
  const num = Number(cleaned);
  return Number.isFinite(num) ? num : null;
}

function applyModalTaxFormulas(fields: any[], data: Record<string, string>): Record<string, string> {
  if (!Array.isArray(fields) || fields.length === 0) return data;
  const byCode: Record<string, any> = {};
  for (const f of fields) {
    if (!f || f.is_virtual) continue;
    const name = String(f.name || "");
    const m = name.match(/\[(\d+(?:\.\d+)*)\]/);
    if (m) byCode[m[1]] = f;
    const low = name.toLowerCase();
    if (!byCode["45"] && low.includes("giá trị chuyển nhượng") && low.includes("bất động sản")) byCode["45"] = f;
    if (!byCode["46"] && low.includes("thuế") && low.includes("phát sinh") && low.includes("chuyển nhượng")) byCode["46"] = f;
    if (!byCode["47"] && low.includes("thu nhập miễn thuế")) byCode["47"] = f;
    if (!byCode["48"] && low.includes("thuế") && low.includes("được miễn") && !m?.[1]?.startsWith("51") && !low.includes("đồng sở hữu") && !low.includes("chủ sở hữu") && !low.includes("số thuế được miễn")) byCode["48"] = f;
    if (!byCode["49"] && low.includes("thuế") && low.includes("phải nộp") && low.includes("chuyển nhượng")) byCode["49"] = f;
    if (!byCode["50"] && low.includes("thuế") && low.includes("phải nộp") && (low.includes("thừa kế") || low.includes("quà tặng"))) byCode["50"] = f;
  }
  if (!byCode["45"]) return data;

  const getVal = (f: any) => {
    if (!f) return "";
    for (const k of [f.group_key, f.key, f.name].filter(Boolean)) {
      if (data[k] !== undefined && data[k] !== null && data[k] !== "") return String(data[k]);
    }
    return "";
  };
  const isTrue = (v: string) => ["true", "có", "co", "yes", "1", "x", "☑"].includes(v.trim().toLowerCase());
  const v45 = parseViNumber(getVal(byCode["45"]));
  if (v45 === null) return data;
  const v47 = parseViNumber(getVal(byCode["47"])) ?? 0;
  const has44_1 = Boolean(byCode["44.1"]);
  const has44_2 = Boolean(byCode["44.2"]);
  const isTransfer = has44_1 ? (getVal(byCode["44.1"]) ? isTrue(getVal(byCode["44.1"])) : true) : true;
  const isInheritance = has44_2 ? isTrue(getVal(byCode["44.2"])) : false;

  const next = { ...data };
  const setAll = (f: any, value: string) => {
    if (!f) return;
    const keys = f.type === "digit_group" ? [f.group_key, f.key] : [f.key || f.name];
    for (const k of keys.filter(Boolean)) {
      next[k] = value;
    }
  };

  if (isTransfer || !isInheritance) {
    const v46 = Math.max(0, Math.round(v45 * 0.02));
    const v48 = Math.max(0, Math.round(v47 * 0.02));
    const v49 = Math.max(0, v46 - v48);
    if (byCode["46"]) setAll(byCode["46"], String(v46));
    if (byCode["48"]) setAll(byCode["48"], String(v48));
    if (byCode["49"]) setAll(byCode["49"], String(v49));
    if (byCode["50"] && !isInheritance) setAll(byCode["50"], "");
  } else if (isInheritance) {
    const v50 = Math.max(0, Math.round((v45 - v47 - 10_000_000) * 0.1));
    if (byCode["50"]) setAll(byCode["50"], String(v50));
    if (byCode["46"]) setAll(byCode["46"], "");
    if (byCode["49"]) setAll(byCode["49"], "");
  }
  return next;
}

export default function FormReviewModal({ formId, initialData, onClose }: FormReviewModalProps) {
  // Normalize initialData: convert boolean/number values to strings and strip literal skip tokens
  const normalizeData = (data: Record<string, any>): Record<string, string> => {
    const result: Record<string, string> = {};
    for (const [k, v] of Object.entries(data || {})) {
      if (v === null || v === undefined) result[k] = '';
      else if (typeof v === 'boolean') result[k] = v ? 'true' : 'false';
      else {
        const s = String(v);
        result[k] = SKIP_LITERALS.has(s.trim().toLowerCase()) ? '' : s;
      }
    }
    return result;
  };
  const [formData, setFormData] = useState<Record<string, string>>(() => normalizeData(initialData));
  const [formSchema, setFormSchema] = useState<any>(null);
  const [previewImages, setPreviewImages] = useState<string[]>([]);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [downloadingWord, setDownloadingWord] = useState(false);
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const previewRequestIdRef = useRef(0);

  useEffect(() => {
    formsApi.getForm(formId).then(form => {
      if (form) {
        setFormSchema(form);
        setFormData(prev => applyModalTaxFormulas(form.fields || [], prev));
      }
    }).catch(console.error);
  }, [formId]);

  // Load preview với data bất kỳ — chống race-condition khi user gõ liên tục
  // (bỏ qua kết quả từ các request cũ trả về sau).
  const loadPreview = (data: Record<string, string>) => {
    const reqId = ++previewRequestIdRef.current;
    setLoadingPreview(true);
    formsApi.previewImages(formId, data)
      .then(images => {
        if (reqId === previewRequestIdRef.current) {
          setPreviewImages(images);
        }
      })
      .catch(err => {
        if (reqId === previewRequestIdRef.current) {
          console.error("Lỗi tải bản xem trước", err);
        }
      })
      .finally(() => {
        if (reqId === previewRequestIdRef.current) {
          setLoadingPreview(false);
        }
      });
  };

  const openPdfInNewTab = async () => {
    try {
      const blob = await formsApi.previewPdf(formId, formData);
      const url = URL.createObjectURL(blob);
      window.open(url, "_blank");
      window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (err) {
      console.error("Lỗi mở PDF", err);
    }
  };

  // Tải preview ngay khi mở modal (1 lần duy nhất)
  useEffect(() => {
    loadPreview(formData);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Khi user thay đổi formData, ẩn preview cũ ngay để không hiển thị dữ liệu
  // lệch với cột nhập liệu; sau đó render lại nhanh với dữ liệu mới.
  // mountCountRef để bỏ qua lần đầu tiên (mount) — chỉ react với thay đổi của user
  const mountCountRef = useRef(0);
  useEffect(() => {
    mountCountRef.current += 1;
    if (mountCountRef.current <= 1) return; // bỏ qua lần mount đầu
    if (debounceTimerRef.current) clearTimeout(debounceTimerRef.current);
    // Invalidate any in-flight preview request immediately so stale responses cannot overwrite
    previewRequestIdRef.current += 1;
    setLoadingPreview(true);
    debounceTimerRef.current = setTimeout(() => {
      loadPreview(formData);
    }, 650);
    return () => {
      if (debounceTimerRef.current) clearTimeout(debounceTimerRef.current);
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [formData]);

  const handleDownload = async (format: "docx" | "pdf") => {
    if (format === "docx") setDownloadingWord(true);
    else setDownloadingPdf(true);

    try {
      const blob = await formsApi.generateFormDocument(formId, formData, format);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `Tai_lieu_${format.toUpperCase()}.${format}`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      console.error("Lỗi tải xuống", err);
      alert("Không thể tải xuống tài liệu. Vui lòng thử lại.");
    } finally {
      if (format === "docx") setDownloadingWord(false);
      else setDownloadingPdf(false);
    }
  };

  // Phát hiện các nhãn trùng nhau trong cùng biểu mẫu (VD: "Ngày cấp", "Nơi cấp", "Quận/huyện", "Tỉnh/Thành phố")
  // để tránh việc sửa 1 ô ghi đè sang tất cả các mục khác cùng tên nhãn.
  const duplicateLabelNames = (() => {
    const counts = new Map<string, number>();
    for (const f of (formSchema?.fields || [])) {
      if (!f || f.is_virtual || !f.name) continue;
      counts.set(f.name, (counts.get(f.name) || 0) + 1);
    }
    const dups = new Set<string>();
    counts.forEach((count, name) => {
      if (count > 1) dups.add(name);
    });
    return dups;
  })();

  // Lấy giá trị hiện tại của field (chỉ fallback theo name khi name là duy nhất)
  const getFieldValue = (field: any): string => {
    const keys = [
      field.type === 'digit_group' ? field.group_key : undefined,
      field.key,
      !duplicateLabelNames.has(field.name) ? field.name : undefined,
    ].filter(Boolean);
    for (const key of keys) {
      const v = formData[key];
      if (v !== undefined && v !== null) return String(v);
    }
    return '';
  };

  // Set giá trị chính xác theo key của field (không ghi vào field.name nếu bị trùng nhãn)
  const setFieldValue = (field: any, value: string) => {
    const keys = [
      field.type === 'digit_group' ? field.group_key : undefined,
      field.key || field.name,
    ].filter(Boolean);
    const fname = String(field.name || "").toLowerCase();
    const isFormulaTarget =
      /\[(46|48|49|50)\]/.test(fname) ||
      (fname.includes("thuế") && (fname.includes("phát sinh") || fname.includes("được miễn") || fname.includes("phải nộp")));
    setFormData(prev => {
      const next = { ...prev };
      keys.forEach(k => { next[k] = value; });
      // Nếu nhãn trùng từng bị lưu ở khóa theo tên, xóa khóa tên để không bị nhân bản sang ô khác
      if (field.name && duplicateLabelNames.has(field.name) && field.key && field.key !== field.name) {
        delete next[field.name];
      }
      if (!isFormulaTarget && formSchema?.fields) {
        return applyModalTaxFormulas(formSchema.fields, next);
      }
      return next;
    });
  };

  // Các ô số tách rời trong file Word cùng dùng một giá trị chung. Chỉ gộp ở
  // lớp hiển thị để người dùng nhập một lần; payload vẫn giữ nguyên key cũ.
  const displayFields = (() => {
    const groups = new Set<string>();
    const fields = (formSchema?.fields || []).slice().sort((a: any, b: any) => {
      const ordA = a.display_order ?? 9999;
      const ordB = b.display_order ?? 9999;
      return ordA - ordB;
    });
    return fields.filter((field: any) => {
      if (field.is_virtual || String(field.key || "").startsWith("section_condition_")) return false;
      if (field.type !== "digit_group") return true;
      const groupKey = field.group_key || field.name || field.key;
      if (groups.has(groupKey)) return false;
      groups.add(groupKey);
      return true;
    });
  })();

  if (!formSchema) return (
    <div style={{ position: "fixed", top: 0, left: 0, right: 0, bottom: 0, backgroundColor: "rgba(0,0,0,0.5)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 9999 }}>
      <div style={{ background: "white", padding: 20, borderRadius: 8 }}>Đang tải thông tin biểu mẫu...</div>
    </div>
  );

  return (
    <div
      style={{ position: "fixed", top: 0, left: 0, right: 0, bottom: 0, backgroundColor: "rgba(0,0,0,0.5)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 9999 }}
      onClick={onClose}
    >
      <div
        style={{ background: "white", width: "95vw", maxWidth: 1550, height: "92vh", borderRadius: 12, display: "flex", flexDirection: "column", overflow: "hidden", boxShadow: "0 20px 25px -5px rgba(0, 0, 0, 0.1)", position: "relative", isolation: "isolate" }}
        onClick={(e) => e.stopPropagation()}
      >
        
        <div style={{ padding: "14px 20px", borderBottom: "1px solid #e5e7eb", display: "flex", justifyContent: "space-between", alignItems: "center", background: "#f8fafc" }}>
          <h2 style={{ margin: 0, fontSize: "1.15rem", color: "#1e293b", display: "flex", alignItems: "center", gap: 8 }}>
            <FileText size={20} color="#4f46e5" />
            Kiểm tra dữ liệu: {formSchema.name}
          </h2>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {previewImages.length > 0 && (
              <button
                type="button"
                onClick={openPdfInNewTab}
                title="Mở PDF trong tab mới của trình duyệt để xem rõ nét hơn"
                style={{
                  padding: "5px 10px",
                  fontSize: "0.78rem",
                  color: "#475569",
                  background: "#fff",
                  border: "1px solid #cbd5e1",
                  borderRadius: 6,
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 5,
                  cursor: "pointer",
                  fontWeight: 600
                }}
              >
                <ExternalLink size={14} />
                <span>Mở tab mới</span>
              </button>
            )}
            <button onClick={onClose} style={{ background: "none", border: "none", cursor: "pointer", color: "#64748b" }}>
              <X size={22} />
            </button>
          </div>
        </div>

        <div style={{ display: "flex", flex: 1, overflow: "hidden", minHeight: 0 }}>
          {/* LEFT PANEL - form fields */}
          <div style={{ flex: "0 0 38%", width: "38%", minWidth: 320, borderRight: "1px solid #e5e7eb", padding: 20, overflowY: "auto", display: "flex", flexDirection: "column", gap: 14, position: "relative", zIndex: 2 }}>
            <h3 style={{ margin: 0, fontSize: "0.95rem", color: "#334155" }}>Thông tin đã thu thập</h3>
            
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 4 }}>
              {displayFields.map((field: any, idx: number) => {
                const val = getFieldValue(field);
                const labelText = (field.name && field.name.includes('_') && field.description && !field.description.startsWith('Nhập')) ? field.description : (field.name || field.key);
                
                const isSquareVisualCheckbox =
                  field.type !== 'digit_group' &&
                  Array.isArray(field.visual_zones) &&
                  field.visual_zones.length > 0 &&
                  field.visual_zones.every(
                    (z: any) =>
                      z &&
                      String(z.field_type || '').toLowerCase() !== 'text' &&
                      (['checkbox', 'boolean'].includes(String(z.field_type || '').toLowerCase()) || Number(z.idx || 0) > 1e11) &&
                      Number(z.width) > 0 &&
                      Number(z.width) <= 26 &&
                      Number(z.height) > 0 &&
                      Number(z.height) <= 26 &&
                      Math.abs(Number(z.width) - Number(z.height)) <= 8
                  );
                const isCheckboxField =
                  field.type === 'boolean' ||
                  field.type === 'checkbox' ||
                  Boolean(field.derived_from && typeof field.derived_from === 'object' && field.derived_from.field) ||
                  isSquareVisualCheckbox;

                if (isCheckboxField) {
                  let effectiveVal = val;
                  if ((effectiveVal === undefined || effectiveVal === null || effectiveVal === '' || effectiveVal === '__SKIPPED__') && field.derived_from?.field) {
                    const parentVal = formData[field.derived_from.field];
                    if (parentVal !== undefined && parentVal !== null && parentVal !== '' && parentVal !== '__SKIPPED__') {
                      const parentTrue = ['true', 'có', 'co', 'yes', 'x', '☑', 'rồi', 'đúng', '1'].includes(String(parentVal).toLowerCase().trim());
                      const expected = field.derived_from.value ?? true;
                      effectiveVal = typeof expected === 'boolean' ? (parentTrue === expected ? 'true' : 'false') : (String(parentVal).toLowerCase().trim() === String(expected).toLowerCase().trim() ? 'true' : 'false');
                    }
                  }
                  const isChecked = ['true', 'có', 'co', 'yes', 'x', '☑', 'rồi', 'đúng', '1'].includes(String(effectiveVal ?? '').toLowerCase().trim());
                  return (
                    <label key={idx} style={{ display: "flex", alignItems: "center", gap: 10, fontSize: "0.875rem", cursor: 'pointer', userSelect: 'none', position: 'relative', zIndex: 10 }}>
                      <input
                        type="checkbox"
                        checked={isChecked}
                        onChange={(e) => {
                          e.stopPropagation();
                          setFieldValue(field, e.target.checked ? 'true' : 'false');
                        }}
                        onClick={(e) => e.stopPropagation()}
                        style={{ width: 18, height: 18, cursor: 'pointer', flexShrink: 0, pointerEvents: 'auto', position: 'relative', zIndex: 10 }}
                      />
                      <span style={{ color: "#475569" }}>{labelText}</span>
                    </label>
                  );
                }

                if (field.type === 'choice') {
                  const options = Array.isArray(field.options) ? field.options : [];
                  return <div key={idx} style={{ display: "flex", flexDirection: "column", gap: 6 }}><span style={{ fontSize: "0.875rem", fontWeight: 500, color: "#475569" }}>{labelText}</span><select value={val === '__SKIPPED__' ? '' : val} onChange={(e) => setFieldValue(field, e.target.value)} style={{ padding: "8px 12px", border: "1px solid #cbd5e1", borderRadius: 6, fontSize: "0.9rem" }}><option value="">Chọn đáp án...</option>{options.map((option: string) => <option key={option} value={option}>{option}</option>)}</select></div>;
                }

                return (
                  <div key={idx} style={{ display: "flex", flexDirection: "column", gap: 4, position: 'relative', zIndex: 10 }}>
                    <span style={{ fontSize: "0.875rem", fontWeight: 500, color: "#475569" }}>
                      {labelText}
                    </span>
                    {field.type === 'textarea' || (val && val.length > 50) ? (
                      <textarea
                        value={val === '__SKIPPED__' ? '' : val}
                        onChange={(e) => setFieldValue(field, e.target.value)}
                        onClick={(e) => e.stopPropagation()}
                        style={{ padding: "8px 12px", border: "1px solid #cbd5e1", borderRadius: 6, fontSize: "0.9rem", width: "100%", minHeight: "80px", boxSizing: "border-box", pointerEvents: 'auto', position: 'relative', zIndex: 10 }}
                      />
                    ) : (
                      <input
                        type="text"
                        value={val === '__SKIPPED__' ? '' : val}
                        inputMode={field.type === 'digit_group' ? "numeric" : undefined}
                        onChange={(e) => setFieldValue(
                          field,
                          field.type === 'digit_group' ? e.target.value.replace(/\D/g, '') : e.target.value
                        )}
                        onClick={(e) => e.stopPropagation()}
                        style={{ padding: "8px 12px", border: "1px solid #cbd5e1", borderRadius: 6, fontSize: "0.9rem", width: "100%", boxSizing: "border-box", pointerEvents: 'auto', position: 'relative', zIndex: 10 }}
                      />
                    )}
                    {field.type === 'digit_group' && (
                      <span style={{ fontSize: "0.72rem", color: "#64748b" }}>
                        Nhập một dãy số liền nhau — bản xem trước sẽ đặt từng chữ số vào từng ô.
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
          
          {/* RIGHT PANEL - PDF preview, fully contained */}
          <div style={{ flex: 1, minWidth: 400, background: "#1e293b", display: "flex", flexDirection: "column", padding: 0, overflow: "hidden", position: "relative", zIndex: 1 }}>
            <div style={{ flex: 1, background: "#334155", overflow: "hidden", display: "flex", alignItems: "center", justifyContent: "center", position: "relative" }}>
              {loadingPreview ? (
                <div style={{ color: "#cbd5e1", display: "flex", flexDirection: "column", alignItems: "center", gap: 8 }}>
                  <RefreshCw size={24} className="animate-spin" />
                  <span>Đang cập nhật...</span>
                </div>
              ) : previewImages.length > 0 ? (
                <div style={{ width: "100%", height: "100%", overflow: "auto", padding: 16, boxSizing: "border-box" }}>
                  {previewImages.map((src, index) => (
                    <img
                      key={index}
                      src={src}
                      alt={`Trang ${index + 1}`}
                      style={{ width: "100%", height: "auto", display: "block", marginBottom: 16, background: "white", boxShadow: "0 2px 8px rgba(0,0,0,.25)" }}
                    />
                  ))}
                </div>
              ) : (
                <div style={{ color: "#cbd5e1" }}>Không thể tạo bản xem trước.</div>
              )}
            </div>
          </div>
        </div>

        <div style={{ padding: "14px 20px", borderTop: "1px solid #e5e7eb", display: "flex", justifyContent: "flex-end", gap: 12, background: "#f8fafc" }}>
          <button onClick={onClose} style={{ padding: "9px 18px", borderRadius: 6, border: "1px solid #cbd5e1", background: "white", color: "#475569", fontWeight: 500, cursor: "pointer" }}>
            Đóng
          </button>
          <button 
            onClick={() => handleDownload("pdf")} 
            disabled={downloadingPdf}
            style={{ padding: "9px 18px", borderRadius: 6, border: "none", background: "#f43f5e", color: "white", fontWeight: 600, cursor: "pointer", display: "flex", alignItems: "center", gap: 8 }}
          >
            <Download size={18} />
            {downloadingPdf ? "Đang tạo..." : "Tải xuống PDF"}
          </button>
          <button 
            onClick={() => handleDownload("docx")} 
            disabled={downloadingWord}
            style={{ padding: "9px 18px", borderRadius: 6, border: "none", background: "#4f46e5", color: "white", fontWeight: 600, cursor: "pointer", display: "flex", alignItems: "center", gap: 8 }}
          >
            <Download size={18} />
            {downloadingWord ? "Đang tạo..." : "Tải xuống Word"}
          </button>
        </div>
      </div>
    </div>
  );
}
