# -*- coding: utf-8 -*-
"""
📊 إكسل برو الذكي — Excel Pro Blueprint
- GET  /excel_pro                     : Interactive Arabic RTL spreadsheet & extractor UI
- POST /api/excel/extract_image       : Extract tables from image(s) using Gemini Vision
- POST /api/excel/extract_text        : Extract structured tables from text/CSV/TSV/Markdown/AI prompt
- POST /api/excel/import              : Import existing .xlsx / .csv into interactive grid
- POST /api/excel/export              : Build richly styled RTL `.xlsx` workbook via openpyxl
- GET  /api/excel/download/<filename> : Safe download of generated workbook
"""

import base64
import csv
import io
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
import requests
from flask import Blueprint, jsonify, render_template, request, send_from_directory
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

try:
    import ai_doc_chat_rag as _rag
except Exception:
    _rag = None

excel_pro_bp = Blueprint("excel_pro", __name__)

BASE_DIR = Path(__file__).resolve().parent
OUTPUTS_DIR = BASE_DIR / "pptx_app" / "outputs"
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMPORT_BYTES = 20 * 1024 * 1024
ALLOWED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}
SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,160}$")

EXCEL_THEMES = {
    "emerald": {"header": "065F46", "zebra": "ECFDF5", "accent": "10B981", "border": "CBD5E1"},
    "royal": {"header": "1E3A8A", "zebra": "EFF6FF", "accent": "3B82F6", "border": "CBD5E1"},
    "slate": {"header": "0F172A", "zebra": "F1F5F9", "accent": "475569", "border": "CBD5E1"},
    "crimson": {"header": "881337", "zebra": "FFF1F2", "accent": "E11D48", "border": "E2E8F0"},
    "gold": {"header": "78350F", "zebra": "FFFBEB", "accent": "D97706", "border": "E7E5E4"},
}


def _extract_json_payload(raw_text: str) -> Optional[Dict[str, Any]]:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            return None
    return None


def _call_gemini_json(parts: List[Dict[str, Any]], timeout: int = 45) -> Dict[str, Any]:
    if _rag is None:
        raise RuntimeError("محرك مفاتيح Gemini غير متاح حالياً")
    _rag._ensure_keys_loaded()
    skipped: set = set()
    last_err = ""
    models = list(_rag.CHAT_FALLBACK_MODELS or ["gemini-flash-lite-latest", "gemini-3.1-flash-lite"])

    for _ in range(max(1, len(getattr(_rag, "_API_KEYS", [])))):
        key_info = _rag._get_active_key(skip_indices=skipped)
        if not key_info:
            break
        key = key_info["key"]
        idx = key_info["idx"]
        for model in models:
            url = f"{_rag.GEMINI_BASE}/models/{model}:generateContent?key={key}"
            body = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }
            try:
                res = requests.post(url, json=body, timeout=timeout)
                if res.status_code == 200:
                    _rag._mark_key_success(idx)
                    data = res.json()
                    cands = data.get("candidates") or []
                    text_out = ""
                    if cands:
                        pt = (cands[0].get("content") or {}).get("parts") or []
                        text_out = "".join(p.get("text", "") for p in pt)
                    parsed = _extract_json_payload(text_out)
                    if parsed:
                        return parsed
                    last_err = "لم تُرجع خدمة الذكاء الاصطناعي بنية JSON صالحة"
                elif res.status_code in (403, 429):
                    _rag._mark_exhausted(idx, f"HTTP {res.status_code}")
                    skipped.add(idx)
                    last_err = f"HTTP {res.status_code}"
                    break
                else:
                    last_err = f"HTTP {res.status_code}: {res.text[:160]}"
            except Exception as e:
                last_err = str(e)
        skipped.add(idx)
    raise RuntimeError(last_err or "تعذر الاتصال بنموذج Gemini حالياً")


def _normalize_sheets(raw_sheets: Any) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    if not isinstance(raw_sheets, list):
        return normalized
    for idx, sh in enumerate(raw_sheets[:12], start=1):
        if not isinstance(sh, dict):
            continue
        name = re.sub(r"[:\\/?*\[\]]", " ", str(sh.get("name") or f"ورقة {idx}")).strip()[:31] or f"Sheet{idx}"
        headers = [str(h if h is not None else "").strip() for h in (sh.get("headers") or [])]
        rows_raw = sh.get("rows") or []
        rows: List[List[Any]] = []
        max_cols = len(headers)
        for r in rows_raw[:500]:
            if isinstance(r, list):
                row_vals = [("" if v is None else v) for v in r]
                max_cols = max(max_cols, len(row_vals))
                rows.append(row_vals)
        if max_cols == 0:
            continue
        while len(headers) < max_cols:
            headers.append(f"عمود {len(headers) + 1}")
        padded_rows = [r + [""] * (max_cols - len(r)) for r in rows]
        normalized.append({"name": name, "headers": headers, "rows": padded_rows})
    return normalized


def _parse_deterministic_table(text: str) -> Optional[Dict[str, Any]]:
    """Fast local parser for Markdown tables, CSV, or TSV without burning API calls."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    # Markdown table
    if all("|" in ln for ln in lines[:min(4, len(lines))]) and lines[0].count("|") >= 2:
        parsed_rows: List[List[str]] = []
        for ln in lines:
            parts = [c.strip() for c in ln.strip("|").split("|")]
            if all(re.fullmatch(r"[:\- ]+", p) for p in parts if p != ""):
                continue
            parsed_rows.append(parts)
        if len(parsed_rows) >= 2:
            return {"name": "جدول مستورد", "headers": parsed_rows[0], "rows": parsed_rows[1:]}

    # TSV / CSV
    for delim in ("\t", ";", ","):
        if lines[0].count(delim) >= 1 and all(ln.count(delim) == lines[0].count(delim) for ln in lines[:min(4, len(lines))]):
            reader = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
            if len(reader) >= 2 and len(reader[0]) >= 2:
                return {"name": "بيانات مستوردة", "headers": [c.strip() for c in reader[0]], "rows": [[c.strip() for c in r] for r in reader[1:]]}
    return None


def _coerce_excel_value(val: Any) -> Any:
    if isinstance(val, (int, float)):
        return val
    s = str(val if val is not None else "").strip()
    if not s:
        return ""
    if s.startswith("="):
        return s
    cleaned = s.replace(",", "")
    if re.fullmatch(r"-?\d+", cleaned):
        try:
            return int(cleaned)
        except Exception:
            return s
    if re.fullmatch(r"-?\d+\.\d+", cleaned):
        try:
            return float(cleaned)
        except Exception:
            return s
    return s


def build_styled_excel_bytes(
    sheets: List[Dict[str, Any]],
    theme_key: str = "emerald",
    rtl: bool = True,
    add_totals: bool = False,
) -> bytes:
    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)
    palette = EXCEL_THEMES.get((theme_key or "emerald").lower(), EXCEL_THEMES["emerald"])

    thin = Side(border_style="thin", color=palette["border"])
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill(start_color=palette["header"], end_color=palette["header"], fill_type="solid")
    zebra_fill = PatternFill(start_color=palette["zebra"], end_color=palette["zebra"], fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_font = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    cell_font = Font(name="Calibri", size=11, color="0F172A")
    total_font = Font(name="Calibri", size=11, bold=True, color="0F172A")
    align_center = Alignment(horizontal="center", vertical="center", wrap_text=True, readingOrder=2 if rtl else 1)

    used_names: set = set()
    for sidx, sh in enumerate(sheets, start=1):
        base_name = re.sub(r"[:\\/?*\[\]]", " ", str(sh["name"])).strip()[:28] or f"Sheet{sidx}"
        sname = base_name
        suffix = 2
        while sname in used_names:
            sname = f"{base_name[:25]}_{suffix}"
            suffix += 1
        used_names.add(sname)

        ws = wb.create_sheet(title=sname)
        ws.sheet_view.rightToLeft = bool(rtl)
        ws.freeze_panes = "A2"

        headers = sh["headers"]
        rows = sh["rows"]
        col_widths = [max(12, len(str(h)) + 4) for h in headers]

        # Header row
        for ci, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=ci, value=str(h))
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = align_center
            cell.border = border
        ws.row_dimensions[1].height = 28

        # Data rows
        for ri, rdata in enumerate(rows, start=2):
            fill = white_fill if ri % 2 == 0 else zebra_fill
            for ci in range(len(headers)):
                raw_v = rdata[ci] if ci < len(rdata) else ""
                val = _coerce_excel_value(raw_v)
                cell = ws.cell(row=ri, column=ci + 1, value=val)
                cell.fill = fill
                cell.font = cell_font
                cell.alignment = align_center
                cell.border = border
                col_widths[ci] = min(48, max(col_widths[ci], len(str(val)) + 4))
            ws.row_dimensions[ri].height = 22

        # Optional summary row with real SUM formulas for numeric columns
        if add_totals and rows:
            t_row = len(rows) + 2
            for ci in range(len(headers)):
                col_letter = get_column_letter(ci + 1)
                numeric_count = sum(1 for r in rows if isinstance(_coerce_excel_value(r[ci] if ci < len(r) else ""), (int, float)))
                cell = ws.cell(row=t_row, column=ci + 1)
                if ci == 0 and numeric_count < max(1, len(rows) // 2):
                    cell.value = "الإجمالي"
                elif numeric_count >= max(1, len(rows) // 2):
                    cell.value = f"=SUM({col_letter}2:{col_letter}{t_row - 1})"
                else:
                    cell.value = ""
                cell.fill = total_fill
                cell.font = total_font
                cell.alignment = align_center
                cell.border = border
            ws.row_dimensions[t_row].height = 25

        # AutoFilter & column widths
        last_col = get_column_letter(max(1, len(headers)))
        last_row = max(1, len(rows) + 1)
        ws.auto_filter.ref = f"A1:{last_col}{last_row}"
        for ci, cw in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(ci)].width = cw

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@excel_pro_bp.route("/excel_pro")
def excel_pro_page():
    return render_template("excel_pro.html")


@excel_pro_bp.route("/api/excel/extract_image", methods=["POST"])
def api_excel_extract_image():
    try:
        file = request.files.get("image") or request.files.get("file")
        if not file or not file.filename:
            return jsonify({"error": "يرجى اختيار صورة تحتوي على جدول"}), 400
        raw = file.read()
        if not raw:
            return jsonify({"error": "ملف الصورة فارغ"}), 400
        if len(raw) > MAX_IMAGE_BYTES:
            return jsonify({"error": "حجم الصورة يتجاوز الحد المسموح (15 ميجابايت)"}), 400
        mime = (file.mimetype or "image/png").lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        if mime not in ALLOWED_IMAGE_MIMES:
            mime = "image/png"

        instruction = (request.form.get("instruction") or "").strip()
        prompt = (
            "استخرج جميع الجداول الموجودة في هذه الصورة بدقة تامة (بالعربية أو الإنجليزية كما تظهر).\n"
            "أعد النتيجة بصيغة JSON فقط بدون أي شرح وفق هذا الهيكل الدقيق:\n"
            '{"sheets":[{"name":"اسم الورقة","headers":["عمود 1","عمود 2"],"rows":[["قيمة 1","قيمة 2"]]}]}\n'
            "حافظ على الأرقام والنسب كما هي، ولا تُنشئ قيماً غير موجودة في الصورة."
        )
        if instruction:
            prompt += f"\nملاحظات إضافية من المستخدم: {instruction[:400]}"

        b64 = base64.b64encode(raw).decode("ascii")
        parsed = _call_gemini_json([
            {"text": prompt},
            {"inline_data": {"mime_type": mime, "data": b64}},
        ])
        sheets = _normalize_sheets(parsed.get("sheets"))
        if not sheets:
            return jsonify({"error": "لم يُعثر على جدول واضح داخل الصورة"}), 422
        return jsonify({"success": True, "sheets": sheets, "engine": "gemini_vision"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@excel_pro_bp.route("/api/excel/extract_text", methods=["POST"])
def api_excel_extract_text():
    try:
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "").strip()
        force_ai = bool(data.get("use_ai", False))
        if not text:
            return jsonify({"error": "يرجى إدخال نص أو بيانات جدول أولاً"}), 400

        if not force_ai:
            fast_sheet = _parse_deterministic_table(text)
            if fast_sheet:
                return jsonify({"success": True, "sheets": _normalize_sheets([fast_sheet]), "engine": "local_parser"})

        prompt = (
            "حوّل النص التالي إلى جدول أو عدة جداول منظمة وجاهزة لـ Excel.\n"
            "أعد النتيجة بصيغة JSON فقط وفق هذا الهيكل:\n"
            '{"sheets":[{"name":"اسم الورقة","headers":["العمود 1","العمود 2"],"rows":[["...","..."]]}]}\n'
            f"\nالنص:\n{text[:12000]}"
        )
        parsed = _call_gemini_json([{"text": prompt}])
        sheets = _normalize_sheets(parsed.get("sheets"))
        if not sheets:
            return jsonify({"error": "تعذر استخلاص جدول من النص المدخل"}), 422
        return jsonify({"success": True, "sheets": sheets, "engine": "gemini_ai"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@excel_pro_bp.route("/api/excel/import", methods=["POST"])
def api_excel_import():
    try:
        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify({"error": "يرجى اختيار ملف .xlsx أو .csv"}), 400
        raw = file.read()
        if not raw or len(raw) > MAX_IMPORT_BYTES:
            return jsonify({"error": "حجم الملف غير صالح (الحد الأقصى 20 ميجابايت)"}), 400

        fname = file.filename.lower()
        sheets: List[Dict[str, Any]] = []
        if fname.endswith(".csv"):
            decoded = raw.decode("utf-8-sig", errors="replace")
            rows = list(csv.reader(io.StringIO(decoded)))
            if not rows:
                return jsonify({"error": "ملف CSV فارغ"}), 400
            sheets.append({"name": Path(file.filename).stem[:30] or "CSV", "headers": rows[0], "rows": rows[1:]})
        elif fname.endswith(".xlsx"):
            wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
            for ws in wb.worksheets[:12]:
                all_rows = [["" if v is None else v for v in r] for r in ws.iter_rows(values_only=True)]
                non_empty = [r for r in all_rows if any(str(v).strip() != "" for v in r)]
                if not non_empty:
                    continue
                sheets.append({"name": ws.title, "headers": [str(c) for c in non_empty[0]], "rows": non_empty[1:501]})
            wb.close()
        else:
            return jsonify({"error": "الصيغ المدعومة فقط هي .xlsx و .csv"}), 400

        normalized = _normalize_sheets(sheets)
        if not normalized:
            return jsonify({"error": "الملف لا يحتوي على بيانات جداول"}), 422
        return jsonify({"success": True, "sheets": normalized, "filename": Path(file.filename).name})
    except Exception as e:
        return jsonify({"error": f"تعذر قراءة الملف: {e}"}), 500


@excel_pro_bp.route("/api/excel/export", methods=["POST"])
def api_excel_export():
    try:
        data = request.get_json(silent=True) or {}
        sheets = _normalize_sheets(data.get("sheets"))
        if not sheets:
            return jsonify({"error": "لا توجد بيانات جداول لتصديرها"}), 400
        theme = str(data.get("theme") or "emerald")
        rtl = bool(data.get("rtl", True))
        add_totals = bool(data.get("add_totals", False))
        base_title = re.sub(r"[^a-zA-Z0-9_\u0600-\u06FF-]", "_", str(data.get("filename") or "excel_pro")).strip("_")[:40] or "excel_pro"
        safe_ascii = re.sub(r"[^a-zA-Z0-9_-]", "", base_title) or "excel_pro"
        filename = f"{safe_ascii}_{uuid.uuid4().hex[:8]}.xlsx"
        xlsx_bytes = build_styled_excel_bytes(sheets, theme_key=theme, rtl=rtl, add_totals=add_totals)
        out_path = OUTPUTS_DIR / filename
        out_path.write_bytes(xlsx_bytes)
        return jsonify({
            "success": True,
            "filename": filename,
            "download_url": f"/api/excel/download/{filename}",
            "size_bytes": len(xlsx_bytes),
            "sheets_count": len(sheets),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@excel_pro_bp.route("/api/excel/download/<path:filename>")
def api_excel_download(filename: str):
    if not SAFE_FILENAME_RE.match(filename or ""):
        return jsonify({"error": "اسم الملف غير صالح"}), 400
    target = (OUTPUTS_DIR / filename).resolve()
    if OUTPUTS_DIR.resolve() not in target.parents or not target.exists():
        return jsonify({"error": "الملف غير موجود"}), 404
    return send_from_directory(str(OUTPUTS_DIR), filename, as_attachment=True)
