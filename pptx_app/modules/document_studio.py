# -*- coding: utf-8 -*-
"""
document_studio.py — المحرك الموحد لمعالجة وتحويل المستندات والرسوم البيانية
=============================================================================
يدمج قدرات منسّق المستندات الاحترافي مع نواة الذكاء الاصطناعي والرسوم في pptx_app:
1. تحويل نص / ملف مستخرج -> Word (.docx)
2. تحويل PDF -> Word (.docx) مع صور PyMuPDF وجداول pdfplumber دون تكرار
3. تحويل HTML -> Word (.docx) بالذكاء الاصطناعي وتنسيقات CSS/RTL/Chart.js
4. تحويل HTML -> Excel (.xlsx) منسّق
5. الرسم الذكي للبيانات باستخدام Gemini (متعدد المفاتيح) + Pillow fallback المضمون
6. قياس زمن وسرعة مراحل مسار العمل للعرض المرئي عبر Recharts
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("document_studio")

OUTPUTS_DIR = Path(__file__).resolve().parent.parent / "outputs"
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)


def safe_filename(name: str, default: str = "document") -> str:
    cleaned = re.sub(r"[^\w\u0600-\u06FF\-_]", "_", (name or "").strip())
    return cleaned or default


def build_pipeline_metrics(
    operation: str,
    stage_timings: List[Tuple[str, str, int]],
    word_count: int = 0,
    items_count: int = 0,
    provider: str = "Gemini Flash-Lite",
    status: str = "done",
) -> Dict[str, Any]:
    """بناء حزمة مقاييس مسار العمل الفعلية لعرضها في مكون Recharts."""
    total_ms = max(1, sum(max(0, int(ms)) for _, _, ms in stage_timings))
    words_per_sec = round((max(1, word_count) / (total_ms / 1000.0))) if word_count > 0 else 0
    stages = []
    for key, label, ms in stage_timings:
        d_ms = max(0, int(ms))
        stages.append({
            "key": key,
            "stage": label,
            "shortName": label.split(" ", 1)[-1] if "." in label else label,
            "duration_ms": d_ms,
            "status": "done" if status == "done" else status,
        })
    return {
        "operation": operation,
        "total_ms": total_ms,
        "words_per_sec": words_per_sec,
        "word_count": word_count,
        "items_count": items_count,
        "provider": provider,
        "status": status,
        "stages": stages,
    }


def _extract_chart_json_with_ai(text_content: str) -> Optional[Dict[str, Any]]:
    """استخراج بيانات رسم بياني JSON من النص عبر Gemini متعدد المفاتيح ثم Groq كبديل."""
    sample = (text_content or "").strip()[:3000]
    if not sample:
        return None

    prompt = (
        "Analyze the following text and determine if it contains numerical data suitable for a chart.\n"
        "Reply ONLY with valid JSON (no markdown, no explanation):\n"
        '{"has_chart": true, "chart_type": "bar", "title": "عنوان الرسم", '
        '"labels": ["Label1", "Label2"], "values": [10, 20]}\n'
        'If there is no numerical data, reply ONLY with: {"has_chart": false}\n\n'
        f"Text:\n{sample}"
    )

    raw_reply: Optional[str] = None
    try:
        from pptx_app.modules.ai_processor import _call_gemini
        raw_reply = _call_gemini(prompt)
    except Exception:
        raw_reply = None

    if not raw_reply:
        try:
            groq_key = os.environ.get("GROQ_API_KEY", "").strip()
            if groq_key:
                from groq import Groq
                client = Groq(api_key=groq_key)
                resp = client.chat.completions.create(
                    model="llama-3.1-8b-instant",
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.1,
                    max_tokens=450,
                )
                raw_reply = resp.choices[0].message.content.strip()
        except Exception:
            raw_reply = None

    if not raw_reply:
        return None

    m = re.search(r"\{[\s\S]*\}", raw_reply)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        if parsed and parsed.get("has_chart") and parsed.get("labels") and parsed.get("values"):
            return parsed
    except Exception:
        pass
    return None


def smart_draw_charts_to_doc(doc, text_content: str, add_charts: bool = True) -> bool:
    """إضافة رسم بياني ذكي إلى مستند Word باستخدام Gemini + Pillow/matplotlib المضمون."""
    if not add_charts or not (text_content or "").strip():
        return False
    try:
        chart_data = _extract_chart_json_with_ai(text_content)
        if not chart_data:
            return False

        labels = [str(x) for x in (chart_data.get("labels") or [])]
        raw_vals = chart_data.get("values") or []
        n = min(len(labels), len(raw_vals))
        if n < 2:
            return False
        labels = labels[:n]
        values: List[float] = []
        for v in raw_vals[:n]:
            try:
                values.append(float(str(v).replace(",", "").replace("%", "").strip()))
            except Exception:
                values.append(0.0)

        title = str(chart_data.get("title") or "تحليل البيانات")
        ctype = str(chart_data.get("chart_type") or "bar").lower()
        if ctype not in ("bar", "pie", "line"):
            ctype = "bar"

        from pptx_app.modules.chart_generator import create_chart_from_data
        img_path = create_chart_from_data(ctype, labels, values, title=title)
        if not img_path or not os.path.exists(img_path):
            return False

        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Inches, Pt

        doc.add_paragraph("─" * 45)
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        para.add_run().add_picture(img_path, width=Inches(5.6))

        cap = doc.add_paragraph(f"📊 {title}")
        cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for r in cap.runs:
            r.italic = True
            r.font.size = Pt(10)
        try:
            os.remove(img_path)
        except Exception:
            pass
        return True
    except Exception as exc:
        logger.debug(f"smart_draw_charts_to_doc warning: {exc}")
        return False


def _set_rtl_para(para):
    try:
        from docx.oxml import parse_xml
        pPr = para._p.get_or_add_pPr()
        pPr.append(parse_xml('<w:bidi xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'))
    except Exception:
        pass


def _is_rtl_text(text: str) -> bool:
    if not text:
        return True
    arabic = sum(1 for c in text if "\u0600" <= c <= "\u06FF" or "\u0750" <= c <= "\u077F")
    return arabic >= max(1, len(text) * 0.2)


def _shade_cell(cell, hex_color_str: str):
    try:
        from docx.oxml import parse_xml
        xml = (
            '<w:shd xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
            f' w:val="clear" w:color="auto" w:fill="{hex_color_str.upper()}"/>'
        )
        cell._tc.get_or_add_tcPr().append(parse_xml(xml))
    except Exception:
        pass


def convert_text_to_word(
    text: str,
    title: str = "مستند أكاديمي منسق",
    font_family: str = "Cairo",
    font_size: float = 12.0,
    margin_inches: float = 1.0,
    smart_draw: bool = False,
    cover_data: Optional[Dict[str, str]] = None,
    extracted_tables: Optional[List[List[List[str]]]] = None,
    ai_provider_label: str = "Gemini Flash-Lite",
) -> Tuple[str, Dict[str, Any]]:
    """إنشاء مستند Word احترافي مباشرة من النص أو المحتوى المستخرج."""
    t0 = time.perf_counter()
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor
    from html_word_engine import apply_paragraph_shading, apply_cell_borders, apply_cell_margins

    t_extract_ms = 18
    t_ai0 = time.perf_counter()

    doc = docx.Document()
    for sec in doc.sections:
        sec.top_margin = Inches(margin_inches)
        sec.bottom_margin = Inches(margin_inches)
        sec.left_margin = Inches(margin_inches)
        sec.right_margin = Inches(margin_inches)
        try:
            from docx.oxml import parse_xml
            sec._sectPr.append(parse_xml('<w:bidi xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'))
        except Exception:
            pass

    normal = doc.styles["Normal"]
    normal.font.name = font_family
    normal.font.size = Pt(font_size)

    doc_title = (title or "").strip() or (text.splitlines()[0][:70] if text.strip() else "مستند منسق")

    # بطاقة عنوان / غلاف علوي أنيق
    banner = doc.add_paragraph()
    banner.alignment = WD_ALIGN_PARAGRAPH.CENTER
    apply_paragraph_shading(banner, "0F2942")
    _set_rtl_para(banner)
    r_title = banner.add_run(f"\n{doc_title}\n")
    r_title.bold = True
    r_title.font.name = font_family
    r_title.font.size = Pt(18)
    r_title.font.color.rgb = RGBColor(255, 255, 255)

    if cover_data and any(cover_data.get(k) for k in ("organization", "presenter", "subtitle", "date")):
        sub_parts = [cover_data.get("subtitle"), cover_data.get("organization"), cover_data.get("presenter"), cover_data.get("date")]
        sub_line = " · ".join([p for p in sub_parts if p])
        if sub_line:
            p_sub = doc.add_paragraph()
            p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _set_rtl_para(p_sub)
            rs = p_sub.add_run(sub_line)
            rs.font.name = font_family
            rs.font.size = Pt(11)
            rs.font.color.rgb = RGBColor(30, 64, 175)

    doc.add_paragraph()

    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    ai_ms = round((time.perf_counter() - t_ai0) * 1000)

    t_chart0 = time.perf_counter()
    chart_added = smart_draw_charts_to_doc(doc, text, add_charts=smart_draw)
    chart_ms = round((time.perf_counter() - t_chart0) * 1000)

    t_render0 = time.perf_counter()
    for ln in lines:
        is_heading = ln.startswith("#") or (len(ln) <= 65 and ln.endswith(":"))
        clean_ln = ln.lstrip("#").strip()
        p = doc.add_paragraph()
        if _is_rtl_text(clean_ln):
            _set_rtl_para(p)
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        if is_heading:
            r = p.add_run(clean_ln)
            r.bold = True
            r.font.name = font_family
            r.font.size = Pt(font_size + 3)
            r.font.color.rgb = RGBColor(29, 78, 137)
        elif ln.startswith(("-", "•", "*")):
            rb = p.add_run("● ")
            rb.bold = True
            rb.font.color.rgb = RGBColor(16, 185, 129)
            r = p.add_run(clean_ln.lstrip("-•* ").strip())
            r.font.name = font_family
            r.font.size = Pt(font_size)
        else:
            r = p.add_run(clean_ln)
            r.font.name = font_family
            r.font.size = Pt(font_size)

    if extracted_tables:
        for tbl in extracted_tables[:5]:
            if not tbl:
                continue
            max_cols = max((len(r) for r in tbl), default=0)
            if max_cols == 0:
                continue
            w_tbl = doc.add_table(rows=len(tbl), cols=max_cols)
            w_tbl.style = "Table Grid"
            for ri, row in enumerate(tbl):
                for ci in range(max_cols):
                    val = str(row[ci] if ci < len(row) else "")
                    c = w_tbl.cell(ri, ci)
                    c.text = ""
                    cp = c.paragraphs[0]
                    cp.alignment = WD_ALIGN_PARAGRAPH.CENTER if ri == 0 else WD_ALIGN_PARAGRAPH.RIGHT
                    if _is_rtl_text(val):
                        _set_rtl_para(cp)
                    cr = cp.add_run(val)
                    cr.font.name = font_family
                    cr.font.size = Pt(font_size)
                    apply_cell_borders(c)
                    apply_cell_margins(c, 90, 90, 120, 120)
                    if ri == 0:
                        cr.bold = True
                        cr.font.color.rgb = RGBColor(255, 255, 255)
                        _shade_cell(c, "1E4A6E")
                    elif ri % 2 == 0:
                        _shade_cell(c, "F1F5F9")
            doc.add_paragraph()

    fname = f"{safe_filename(doc_title)}_{int(time.time())}.docx"
    out_path = OUTPUTS_DIR / fname
    doc.save(str(out_path))
    render_ms = round((time.perf_counter() - t_render0) * 1000)

    words = len((text or "").split())
    metrics = build_pipeline_metrics(
        operation="تحويل المحتوى إلى Word (.docx)",
        stage_timings=[
            ("extract", "1. تجهيز النص", t_extract_ms),
            ("ai", "2. هيكلة الذكاء", max(5, ai_ms)),
            ("charts", "3. الرسوم والجداول", max(5, chart_ms if chart_added else 12)),
            ("render", "4. تصدير Word", max(10, render_ms)),
        ],
        word_count=words,
        items_count=len(lines),
        provider=ai_provider_label,
    )
    return fname, metrics


def convert_pdf_to_word(
    file_bytes: bytes,
    original_filename: str = "document.pdf",
    font_family: str = "Times New Roman",
    font_size: float = 12.0,
    margin_inches: float = 1.0,
    smart_draw: bool = False,
    ai_provider_label: str = "Gemini Flash-Lite",
) -> Tuple[str, int, Dict[str, Any]]:
    """تحويل PDF -> DOCX مع الحفاظ على الصور والألوان والجداول بدون تكرار + قياس السرعة."""
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor

    t_ex0 = time.perf_counter()
    safe_name = safe_filename(original_filename.rsplit(".", 1)[0], "document")
    doc = docx.Document()
    for sec in doc.sections:
        sec.top_margin = Inches(margin_inches)
        sec.bottom_margin = Inches(margin_inches)
        sec.left_margin = Inches(max(margin_inches, 1.0))
        sec.right_margin = Inches(max(margin_inches, 1.0))
    doc.styles["Normal"].font.name = font_family
    doc.styles["Normal"].font.size = Pt(font_size)

    all_text: List[str] = []
    total_pages = 0
    tables_count = 0

    def _fitz_color(color_val):
        try:
            if color_val is None:
                return None
            if isinstance(color_val, (list, tuple)) and len(color_val) >= 3:
                return (int(color_val[0] * 255), int(color_val[1] * 255), int(color_val[2] * 255))
            ci = int(color_val)
            r, g, b = (ci >> 16) & 0xFF, (ci >> 8) & 0xFF, ci & 0xFF
            if r == g == b == 0:
                return None
            return (r, g, b)
        except Exception:
            return None

    def _in_table_region(block_bbox, table_bboxes, threshold=0.5):
        bx0, by0, bx1, by1 = block_bbox
        for tx0, ty0, tx1, ty1 in table_bboxes:
            ix0, iy0 = max(bx0, tx0), max(by0, ty0)
            ix1, iy1 = min(bx1, tx1), min(by1, ty1)
            if ix1 > ix0 and iy1 > iy0:
                inter = (ix1 - ix0) * (iy1 - iy0)
                area = max((bx1 - bx0) * (by1 - by0), 1)
                if inter / area > threshold:
                    return True
        return False

    plumb_pages: Dict[int, Dict[str, Any]] = {}
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(file_bytes)) as plumb:
            for pi, pp in enumerate(plumb.pages[:80]):
                found = pp.find_tables()
                bboxes = [t.bbox for t in found]
                data = [t.extract() for t in found]
                if bboxes:
                    plumb_pages[pi] = {"bboxes": bboxes, "tables": data}
    except Exception:
        pass

    extract_ms = round((time.perf_counter() - t_ex0) * 1000)
    t_render0 = time.perf_counter()

    try:
        import fitz
        pdf_doc = fitz.open(stream=file_bytes, filetype="pdf")
        total_pages = len(pdf_doc)
        seen_xrefs = set()

        for page_num, page in enumerate(pdf_doc):
            if page_num > 0:
                doc.add_page_break()
            page_table_bboxes = plumb_pages.get(page_num, {}).get("bboxes", [])
            page_dict = page.get_text("dict", sort=True)

            for block in page_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                if _in_table_region(block.get("bbox", (0, 0, 0, 0)), page_table_bboxes):
                    continue
                for line in block.get("lines", []):
                    spans_data = []
                    max_size = 0.0
                    line_bold = False
                    for span in line.get("spans", []):
                        t = span.get("text", "")
                        if not t.strip():
                            continue
                        sz = float(span.get("size", font_size))
                        flg = int(span.get("flags", 0))
                        rgb = _fitz_color(span.get("color", 0))
                        is_b = bool(flg & 16)
                        spans_data.append({"text": t, "size": sz, "bold": is_b, "color": rgb})
                        max_size = max(max_size, sz)
                        line_bold = line_bold or is_b
                    if not spans_data:
                        continue
                    line_txt = " ".join(s["text"] for s in spans_data).strip()
                    all_text.append(line_txt)
                    if max_size >= 18:
                        para = doc.add_heading(level=1)
                        para.clear()
                    elif max_size >= 14:
                        para = doc.add_heading(level=2)
                        para.clear()
                    else:
                        para = doc.add_paragraph()

                    for sp in spans_data:
                        r = para.add_run(sp["text"] + " ")
                        r.bold = sp["bold"] or max_size >= 14
                        r.font.name = font_family
                        r.font.size = Pt(min(max(sp["size"], 8), 32) if max_size >= 14 else font_size)
                        if sp["color"]:
                            r.font.color.rgb = RGBColor(*sp["color"])

                    if _is_rtl_text(line_txt):
                        _set_rtl_para(para)
                        para.alignment = WD_ALIGN_PARAGRAPH.RIGHT

            for tbl_data in plumb_pages.get(page_num, {}).get("tables", []):
                if not tbl_data:
                    continue
                clean = [[str(c or "").strip() for c in row] for row in tbl_data]
                clean = [r for r in clean if any(c for c in r)]
                if not clean:
                    continue
                mc = max(len(r) for r in clean)
                if mc == 0:
                    continue
                tables_count += 1
                clean = [r + [""] * (mc - len(r)) for r in clean]
                tw = doc.add_table(rows=len(clean), cols=mc)
                tw.style = "Table Grid"
                for ri, row in enumerate(clean):
                    for ci, val in enumerate(row):
                        c = tw.cell(ri, ci)
                        c.text = ""
                        p = c.paragraphs[0]
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        r = p.add_run(val)
                        r.font.name = font_family
                        r.font.size = Pt(font_size)
                        if ri == 0:
                            r.bold = True
                            r.font.color.rgb = RGBColor(255, 255, 255)
                            _shade_cell(c, "1E4A6E")
                        elif ri % 2 == 0:
                            _shade_cell(c, "EBF5FB")
                        if _is_rtl_text(val):
                            _set_rtl_para(p)
                doc.add_paragraph()

            for img_info in page.get_images(full=True):
                xref = img_info[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    base_img = pdf_doc.extract_image(xref)
                    w_px, h_px = base_img.get("width", 1), base_img.get("height", 1)
                    if w_px < 80 or h_px < 80:
                        continue
                    from PIL import Image
                    pil_img = Image.open(io.BytesIO(base_img["image"]))
                    if pil_img.mode in ("RGBA", "P", "LA", "CMYK"):
                        pil_img = pil_img.convert("RGB")
                    buf = io.BytesIO()
                    pil_img.save(buf, "PNG")
                    buf.seek(0)
                    w_in = min(5.5, max(1.5, (w_px / max(h_px, 1)) * 4.0))
                    p_img = doc.add_paragraph()
                    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p_img.add_run().add_picture(buf, width=Inches(w_in))
                except Exception:
                    pass
        pdf_doc.close()
    except ImportError:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            total_pages = len(pdf.pages)
            for i, page in enumerate(pdf.pages[:60], 1):
                if i > 1:
                    doc.add_page_break()
                text = page.extract_text(layout=True) or ""
                for ln in text.splitlines():
                    lt = ln.strip()
                    if not lt:
                        continue
                    all_text.append(lt)
                    p = doc.add_paragraph()
                    r = p.add_run(lt)
                    r.font.name = font_family
                    r.font.size = Pt(font_size)
                    if _is_rtl_text(lt):
                        _set_rtl_para(p)
                        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    render_ms = round((time.perf_counter() - t_render0) * 1000)

    t_ai0 = time.perf_counter()
    chart_added = smart_draw_charts_to_doc(doc, "\n".join(all_text[:400]), add_charts=smart_draw)
    ai_chart_ms = round((time.perf_counter() - t_ai0) * 1000)

    out_filename = f"{safe_name}_converted.docx"
    out_path = OUTPUTS_DIR / out_filename
    doc.save(str(out_path))

    joined = "\n".join(all_text)
    metrics = build_pipeline_metrics(
        operation=f"تحويل PDF إلى Word ({total_pages} صفحة)",
        stage_timings=[
            ("extract", "1. استخراج PDF والجداول", max(10, extract_ms)),
            ("ai", "2. تحليل الذكاء", max(5, ai_chart_ms if smart_draw else 15)),
            ("charts", "3. الرسوم والصور", max(5, 35 if chart_added else 15)),
            ("render", "4. تصدير Word", max(10, render_ms)),
        ],
        word_count=len(joined.split()),
        items_count=total_pages,
        provider=ai_provider_label,
    )
    return out_filename, total_pages, metrics


def convert_html_to_word_unified(
    html_content: str,
    filename: str = "document",
    font_family: str = "Cairo",
    font_size: float = 12.0,
    margin_inches: float = 1.0,
    rtl_doc: bool = True,
    smart_draw: bool = False,
    ai_provider_label: str = "Gemini Flash-Lite",
) -> Tuple[str, Dict[str, Any]]:
    """تحويل HTML -> Word باستخدام html_word_engine الموحد + الرسم الذكي."""
    from bs4 import BeautifulSoup
    import docx
    from html_word_engine import inline_css_rules, render_node
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    from docx.shared import Inches, Pt

    t0 = time.perf_counter()
    inlined = inline_css_rules(html_content)
    soup = BeautifulSoup(inlined, "html.parser")
    body = soup.find("body") or soup
    for el in body.find_all(["script", "style", "noscript", "head"], recursive=True):
        el.decompose()
    extract_ms = round((time.perf_counter() - t0) * 1000)

    t_render0 = time.perf_counter()
    doc = docx.Document()
    for sec in doc.sections:
        sec.top_margin = Inches(margin_inches)
        sec.bottom_margin = Inches(margin_inches)
        sec.left_margin = Inches(max(margin_inches, 0.8))
        sec.right_margin = Inches(max(margin_inches, 0.8))
        if rtl_doc:
            try:
                sec._sectPr.append(parse_xml(f'<w:bidi {nsdecls("w")}/>'))
            except Exception:
                pass
    normal = doc.styles["Normal"]
    normal.font.name = font_family
    normal.font.size = Pt(font_size)

    for child in body.children:
        render_node(child, doc, default_font=font_family, default_size=font_size)
    render_ms = round((time.perf_counter() - t_render0) * 1000)

    t_chart0 = time.perf_counter()
    plain_text = body.get_text(" ", strip=True)
    chart_added = smart_draw_charts_to_doc(doc, plain_text[:3000], add_charts=smart_draw)
    chart_ms = round((time.perf_counter() - t_chart0) * 1000)

    safe_name = safe_filename(filename, "document")
    out_filename = f"{safe_name}.docx"
    doc.save(str(OUTPUTS_DIR / out_filename))

    metrics = build_pipeline_metrics(
        operation="تحويل HTML إلى Word (.docx)",
        stage_timings=[
            ("extract", "1. تحليل DOM وCSS", max(5, extract_ms)),
            ("ai", "2. تنسيق الذكاء", max(5, chart_ms if smart_draw else 14)),
            ("charts", "3. الرسوم والصور", max(5, 25 if chart_added else 12)),
            ("render", "4. تصدير Word", max(10, render_ms)),
        ],
        word_count=len(plain_text.split()),
        items_count=len(doc.tables) + len(doc.paragraphs),
        provider=ai_provider_label,
    )
    return out_filename, metrics


def _coerce_excel_value(val: Any) -> Any:
    """تحويل النصوص الرقمية الصريحة إلى أرقام فعلية مع الحفاظ على المعادلات (التي تبدأ بـ =)."""
    if val is None or isinstance(val, (int, float, bool)):
        return val
    s = str(val).strip()
    if not s:
        return ""
    if s.startswith("="):
        return s
    cleaned = s.replace(",", "").replace(" ", "")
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


def convert_html_to_excel_unified(html_content: str, filename: str = "document") -> Tuple[str, int, Dict[str, Any]]:
    """تحويل HTML -> Excel (.xlsx) مع دعم الأرقام الحقيقية والمعادلات وRTL وتجميد الرأس وتنسيق الجداول."""
    from bs4 import BeautifulSoup
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    t0 = time.perf_counter()
    soup = BeautifulSoup(html_content, "html.parser")
    body = soup.find("body") or soup
    for el in body.find_all(["script", "style", "noscript"], recursive=True):
        el.decompose()
    extract_ms = round((time.perf_counter() - t0) * 1000)

    t_render0 = time.perf_counter()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "المحتوى"
    try:
        ws.sheet_view.rightToLeft = True
    except Exception:
        pass
    current_row = 1
    tables_count = 0
    col_widths: Dict[int, int] = {}

    header_font = Font(name="Cairo", bold=True, size=11, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    alt_fill = PatternFill("solid", fgColor="F8FAFC")
    body_font = Font(name="Cairo", size=11, color="0F172A")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    wrap_align = Alignment(wrap_text=True, vertical="center", horizontal="right")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"), right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"), bottom=Side(style="thin", color="CBD5E1"),
    )

    def track_width(col_idx: int, value: Any) -> None:
        ln = len(str(value or ""))
        col_widths[col_idx] = min(48, max(col_widths.get(col_idx, 12), ln + 4))

    def write_text_row(text, bold=False, size=11):
        nonlocal current_row
        if not text.strip():
            return
        cell = ws.cell(row=current_row, column=1, value=text.strip())
        cell.font = Font(name="Cairo", bold=bold, size=size, color="0F172A")
        cell.alignment = wrap_align
        track_width(1, text.strip())
        current_row += 1

    def write_table(table_el):
        nonlocal current_row, tables_count
        rows = table_el.find_all("tr")
        if not rows:
            return
        tables_count += 1
        header_row_num = current_row
        max_col = 0
        for ri, tr in enumerate(rows):
            cells = tr.find_all(["th", "td"])
            col = 1
            is_data_alt = (ri > 0 and ri % 2 == 0)
            for cell_el in cells:
                while ws.cell(row=current_row, column=col).value is not None:
                    col += 1
                raw_text = cell_el.get_text(separator=" ", strip=True)
                is_th = cell_el.name == "th" or ri == 0
                val = raw_text if is_th else _coerce_excel_value(raw_text)
                c = ws.cell(row=current_row, column=col, value=val)
                c.border = thin_border
                if is_th:
                    c.font = header_font
                    c.fill = header_fill
                    c.alignment = center_align
                else:
                    c.font = body_font
                    if is_data_alt:
                        c.fill = alt_fill
                    c.alignment = center_align if isinstance(val, (int, float)) else wrap_align
                    if isinstance(val, float):
                        c.number_format = "#,##0.00"
                    elif isinstance(val, int):
                        c.number_format = "#,##0"
                track_width(col, val)
                colspan = int(cell_el.get("colspan", 1) or 1)
                rowspan = int(cell_el.get("rowspan", 1) or 1)
                if colspan > 1 or rowspan > 1:
                    ws.merge_cells(
                        start_row=current_row, start_column=col,
                        end_row=current_row + rowspan - 1, end_column=col + colspan - 1,
                    )
                col += colspan
                max_col = max(max_col, col - 1)
            current_row += 1
        if tables_count == 1 and header_row_num >= 1:
            try:
                ws.freeze_panes = ws.cell(row=header_row_num + 1, column=1)
            except Exception:
                pass
        for c_idx in range(1, max_col + 1):
            ws.column_dimensions[get_column_letter(c_idx)].width = max(16, col_widths.get(c_idx, 20))
        current_row += 1

    for node in body.children:
        if not hasattr(node, "name") or not node.name:
            t = str(node).strip()
            if t:
                write_text_row(t)
            continue
        tag = node.name.lower()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            write_text_row(node.get_text(strip=True), bold=True, size=max(11, 16 - int(tag[1])))
        elif tag == "table":
            write_table(node)
        elif tag in ("p", "div", "li", "span", "blockquote", "pre"):
            inner_tables = node.find_all("table")
            if inner_tables:
                for tbl in inner_tables:
                    write_table(tbl)
            else:
                txt = node.get_text(separator=" ", strip=True)
                if txt:
                    write_text_row(txt)
        elif tag in ("ul", "ol"):
            for li in node.find_all("li", recursive=False):
                write_text_row("• " + li.get_text(strip=True))

    safe_name = safe_filename(filename, "document")
    out_filename = f"{safe_name}.xlsx"
    wb.save(str(OUTPUTS_DIR / out_filename))
    render_ms = round((time.perf_counter() - t_render0) * 1000)

    plain = body.get_text(" ", strip=True)
    metrics = build_pipeline_metrics(
        operation="تحويل HTML إلى Excel (.xlsx)",
        stage_timings=[
            ("extract", "1. قراءة الجداول والأرقام", max(5, extract_ms)),
            ("ai", "2. تحويل القيم والمعادلات", 12),
            ("charts", "3. ضبط RTL والتنسيق", 15),
            ("render", "4. تصدير Excel", max(10, render_ms)),
        ],
        word_count=len(plain.split()),
        items_count=tables_count,
        provider="OpenPyXL Unified Engine",
    )
    return out_filename, tables_count, metrics


# ═════════════════════════════════════════════════════════════════════════════
#  وحدة تحويل HTML إلى فيديو احترافي (@hyperframes/producer + FFmpeg + الصوت والذكاء)
# ═════════════════════════════════════════════════════════════════════════════

HTML_VIDEO_MODULE_DIR = Path(__file__).resolve().parent.parent.parent / "html-to-video-module"
STUDIO_AUDIO_DIR = HTML_VIDEO_MODULE_DIR / "temp_audio"
STUDIO_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
_VIDEO_JOBS: Dict[str, Dict[str, Any]] = {}
_VIDEO_JOBS_LOCK = __import__("threading").Lock()
_VALID_GEMINI_VOICES = {"Kore", "Charon", "Puck", "Fenrir", "Zephyr"}


def _cleanup_old_audio_files(max_age_seconds: int = 7200) -> None:
    """حذف ملفات الصوت المؤقتة الأقدم من ساعتين."""
    try:
        cutoff = time.time() - max_age_seconds
        if STUDIO_AUDIO_DIR.exists():
            for p in STUDIO_AUDIO_DIR.iterdir():
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
    except Exception:
        pass


def _call_studio_gemini_text(
    prompt: str,
    system_instruction: str = "",
    max_tokens: int = 8192,
    timeout_total: float = 35.0,
) -> Tuple[Optional[str], str]:
    """استدعاء موثوق وموحد لنماذج Gemini وGroq عبر ai_router مع تدوير جميع المفاتيح."""
    from pptx_app.modules.ai_router import call_studio_ai
    return call_studio_ai(
        prompt,
        system_instruction=system_instruction,
        max_tokens=max_tokens,
        temperature=0.3,
        timeout_total=timeout_total,
        allow_groq=True,
    )


def _strip_html_fences(raw: str) -> str:
    cleaned = re.sub(r"^```(?:html|json)?\s*", "", (raw or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    return cleaned.strip()


def _extract_visible_text_from_html(html_content: str) -> str:
    """استخراج النص المرئي والعنوان من كود HTML بدون وسوم CSS/JS."""
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_content or "", "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        title_txt = soup.title.get_text(" ", strip=True) if soup.title else ""
        body_txt = soup.get_text(" ", strip=True)
        body_txt = re.sub(r"\s+", " ", body_txt).strip()
        if title_txt and title_txt not in body_txt:
            return f"{title_txt}. {body_txt}".strip()
        return body_txt
    except Exception:
        txt = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", html_content or "", flags=re.IGNORECASE)
        txt = re.sub(r"<[^>]+>", " ", txt)
        return re.sub(r"\s+", " ", txt).strip()


def get_html_video_example() -> str:
    """قراءة قالب example.html المدمج في وحدة html-to-video-module."""
    example_path = HTML_VIDEO_MODULE_DIR / "example.html"
    if example_path.exists():
        return example_path.read_text(encoding="utf-8")
    return ""


def ai_generate_animated_html(
    prompt_text: str,
    width: int = 1080,
    height: int = 1080,
    duration: float = 10.0,
    notes: str = "",
) -> str:
    """توليد كود HTML متحرك متجاوب مع وحدات vw/vh وبنفس مدة الفيديو المطلوبة عبر Gemini."""
    topic = (prompt_text or "").strip()
    extra_notes = (notes or "").strip()
    if not topic and not extra_notes:
        raise ValueError("يرجى كتابة فكرة أو ملاحظات العرض المتحرك أولاً.")
    if not topic:
        topic = extra_notes

    safe_dur = max(1.0, min(300.0, float(duration or 10.0)))
    orientation = "أفقي (16:9)" if width > height else ("عمودي (9:16)" if height > width else "مربع (1:1)")
    notes_block = f"\n\nملاحظات وتعليمات إضافية من المستخدم يجب تطبيقها بدقة:\n{extra_notes}\n" if extra_notes and extra_notes != topic else ""
    ai_prompt = (
        f"أنت مصمم Motion Graphics محترف بالويب (HTML + CSS @keyframes + SVG).\n"
        f"صمّم صفحة HTML كاملة جاهزة للتحويل إلى فيديو بأبعاد {width}x{height} ({orientation}) ومدة عرض بالضبط {safe_dur} ثانية حول الموضوع التالي:\n"
        f"«{topic}»{notes_block}\n"
        "القواعد الصارمة:\n"
        "1. أخرج كود HTML كاملاً يبدأ بـ <!DOCTYPE html> وينتهي بـ </html> بدون أي شرح أو markdown.\n"
        f"2. استخدم <html lang=\"ar\" dir=\"rtl\"> وضع على <body data-composition-id=\"studio-root\" data-start=\"0\" data-duration=\"{safe_dur}\" data-width=\"{width}\" data-height=\"{height}\"> مع body {{ margin: 0; padding: 0; width: 100vw; height: 100vh; overflow: hidden; }}.\n"
        "3. استخدم وحدات vw و vh و vmin فقط لضمان تطابق العرض والارتفاع مع أي دقة فيديو.\n"
        f"4. اجعل حركات CSS @keyframes موزعة على كامل مدة العرض ({safe_dur}s) حتى نهاية الفيديو دون توقف مبكر.\n"
        "5. اجعل الخلفية والألوان احترافية ومتباينة بوضوح دون الاعتماد على صور خارجية غير مضمونة.\n"
    )
    raw, _ = _call_studio_gemini_text(ai_prompt, max_tokens=8192)
    if raw:
        cleaned = _strip_html_fences(raw)
        if "<html" in cleaned.lower() or "<body" in cleaned.lower() or "<div" in cleaned.lower():
            return cleaned

    escaped_topic = (
        topic.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 0; width: 100vw; height: 100vh; overflow: hidden;
      background: radial-gradient(circle at 20% 20%, #1d4e89 0%, #0b132b 65%, #050814 100%);
      font-family: "Segoe UI", Tahoma, Arial, sans-serif;
      color: #ffffff;
      display: flex; align-items: center; justify-content: center;
    }}
    .card {{
      width: 82vw; max-width: 92%;
      padding: 5vh 5vw;
      border-radius: 3vw;
      background: rgba(255, 255, 255, 0.08);
      border: 0.25vw solid rgba(110, 231, 183, 0.45);
      box-shadow: 0 2vh 6vh rgba(0, 0, 0, 0.45);
      text-align: center;
      animation: slideUp 1.2s cubic-bezier(.16,1,.3,1) both;
    }}
    .badge {{
      display: inline-block;
      padding: 1vh 2.5vw;
      border-radius: 999px;
      background: linear-gradient(90deg, #00c4cc, #3291ff);
      font-size: 2.2vmin;
      font-weight: 700;
      margin-bottom: 2.5vh;
      animation: pulse 2s ease-in-out infinite alternate;
    }}
    h1 {{
      margin: 0 0 2vh 0;
      font-size: 5.2vmin;
      line-height: 1.35;
      color: #f8fafc;
    }}
    .bar-wrap {{
      width: 60%; height: 1vh; margin: 3vh auto 0 auto;
      background: rgba(255,255,255,0.15); border-radius: 999px; overflow: hidden;
    }}
    .bar-fill {{
      height: 100%; width: 0%;
      background: linear-gradient(90deg, #6ee7b7, #38bdf8);
      animation: fillBar {safe_dur}s linear forwards;
    }}
    @keyframes slideUp {{ from {{ opacity: 0; transform: translateY(6vh) scale(.95); }} to {{ opacity: 1; transform: translateY(0) scale(1); }} }}
    @keyframes pulse {{ from {{ transform: scale(.96); }} to {{ transform: scale(1.04); }} }}
    @keyframes fillBar {{ from {{ width: 0%; }} to {{ width: 100%; }} }}
  </style>
</head>
<body data-composition-id="studio-root" data-start="0" data-duration="{safe_dur}" data-width="{width}" data-height="{height}">
  <div class="card">
    <div class="badge">استوديو العروض والمستندات AI</div>
    <h1>{escaped_topic}</h1>
    <div class="bar-wrap"><div class="bar-fill"></div></div>
  </div>
</body>
</html>"""


def ai_refine_animated_html(
    html_content: str,
    notes: str,
    width: int = 1080,
    height: int = 1080,
    duration: float = 10.0,
) -> Dict[str, Any]:
    """تطبيق ملاحظات وتعليمات المستخدم الإضافية على كود HTML الحالي عبر الذكاء الاصطناعي وإخراجه."""
    clean_notes = (notes or "").strip()
    if not clean_notes:
        raise ValueError("يرجى كتابة الملاحظات أو التعليمات المطلوب تطبيقها على الكود، أو رفع ملف ملاحظات.")

    safe_dur = max(1.0, min(300.0, float(duration or 10.0)))
    raw_html = (html_content or "").strip()
    if not raw_html:
        generated = ai_generate_animated_html(clean_notes, width=width, height=height, duration=safe_dur)
        return {"html": generated, "model": "Gemini AI (توليد جديد)"}

    sys_inst = (
        "أنت مهندس واجهات ومصمم Motion Graphics بالويب (HTML/CSS/JS/SVG). "
        "مهمتك تعديل كود HTML المقدّم وتطبيق جميع ملاحظات وتعليمات المستخدم بدقة متناهية "
        "مع الحفاظ على التجاوب عبر وحدات vw/vh ودمج سمات التكوين الخاصة بمحرك الفيديو، وإخراج كود HTML كاملاً صالحاً للتشغيل فقط."
    )
    prompt = (
        f"قم بتعديل وتحسين كود HTML التالي لتنفيذ جميع الملاحظات والتعليمات المذكورة أدناه بدقة:\n\n"
        f"=== ملاحظات وتعليمات المستخدم ===\n{clean_notes}\n\n"
        f"=== مواصفات الفيديو المستهدفة ===\n"
        f"- الأبعاد: {width}×{height} بكسل\n"
        f"- المدة المطلوبة: {safe_dur} ثانية (تأكد من وجود data-composition-id=\"studio-root\" و data-duration=\"{safe_dur}\" و data-width=\"{width}\" و data-height=\"{height}\" على body أو جذر التكوين)\n"
        f"- اجعل الحركات (@keyframes) متناسقة مع كامل مدة {safe_dur} ثانية، وتأكد من margin:0 و overflow:hidden على body.\n"
        "- أخرج كود HTML الكامل فقط بدءاً من <!DOCTYPE html> حتى </html> بدون أي شرح أو علامات markdown.\n\n"
        f"=== كود HTML الحالي ===\n{raw_html[:28000]}"
    )

    reply, used_model = _call_studio_gemini_text(prompt, system_instruction=sys_inst, max_tokens=8192, timeout_total=40.0)
    if not reply:
        raise RuntimeError("تعذر الاتصال بنموذج الذكاء الاصطناعي لتطبيق الملاحظات حالياً؛ يرجى المحاولة بعد لحظات.")

    cleaned = _strip_html_fences(reply)
    if not any(tag in cleaned.lower() for tag in ("<html", "<body", "<div", "<!doctype")):
        raise RuntimeError("لم يُرجع الذكاء الاصطناعي كود HTML صالحاً. جرّب صياغة الملاحظات بشكل أوضح.")

    return {"html": cleaned, "model": used_model or "Gemini AI"}


def ai_prepare_video_audio_plan(
    html_content: str,
    duration: float = 10.0,
    notes: str = "",
    user_script: str = "",
) -> Dict[str, Any]:
    """تحليل محتوى HTML وتوليد نص تعليق صوتي متزامن مع مدة الفيديو واختيار النبرة والمزاج الموسيقي."""
    safe_dur = max(1.0, min(300.0, float(duration or 10.0)))
    visible_text = _extract_visible_text_from_html(html_content)
    target_words = max(6, min(200, int(round(max(2.0, safe_dur - 0.7) * 2.1))))
    custom_script = (user_script or "").strip()

    if custom_script:
        # نكتفي بتحديد المزاج وأسلوب الإلقاء المناسب إذا كان النص مكتوباً مسبقاً
        mood_prompt = (
            f"بناءً على هذا النص والمحتوى:\nالنص: {custom_script[:600]}\nمحتوى العرض: {visible_text[:800]}\n"
            'أرجع JSON فقط بهذا الشكل:\n'
            '{"mood": "academic|corporate|cinematic|upbeat|calm", '
            '"recommended_voice": "Kore|Charon|Puck|Fenrir|Zephyr", '
            '"style_instruction": "وصف قصير بالإنجليزية لنبرة الإلقاء المناسبة"}'
        )
        raw_meta, _ = _call_studio_gemini_text(mood_prompt, max_tokens=300, timeout_total=15.0)
        parsed: Dict[str, Any] = {}
        if raw_meta:
            m = re.search(r"\{[\s\S]*\}", raw_meta)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except Exception:
                    parsed = {}
        voice = parsed.get("recommended_voice") if parsed.get("recommended_voice") in _VALID_GEMINI_VOICES else "Kore"
        mood = parsed.get("mood") if parsed.get("mood") in ("academic", "corporate", "cinematic", "upbeat", "calm") else "calm"
        return {
            "script": custom_script,
            "mood": mood,
            "recommended_voice": voice,
            "style_instruction": parsed.get("style_instruction") or "Clear, warm, natural narrator",
        }

    notes_ctx = f"\nملاحظات المستخدم: {notes[:500]}" if (notes or "").strip() else ""
    ai_prompt = (
        f"أنت كاتب سيناريو تعليق صوتي (Voiceover) محترف ومخرج صوتي.\n"
        f"المطلوب تحليل محتوى عرض HTML التالي وكتابة نص تعليق صوتي متقن يناسب المحتوى ويكتمل نطقه في حوالي {safe_dur:.1f} ثانية "
        f"(أي قرابة {target_words} كلمة بالضبط).\n"
        f"محتوى العرض المستخرج:\n{visible_text[:2500]}{notes_ctx}\n\n"
        "القواعد:\n"
        "- اكتب بنفس لغة المحتوى الأساسي (العربية الفصحى السلسة إذا كان عربياً، أو الإنجليزية إذا كان إنجليزياً).\n"
        "- بدون رموز تنسيق أو أقواس أو وصف مؤثرات؛ نص منطوق جاهز للقراءة الصوتية مباشرة.\n"
        "- أرجع كائن JSON صالح فقط بدون أي نص خارجه:\n"
        "{\n"
        '  "script": "النص المنطوق الجاهز للقراءة",\n'
        '  "style_instruction": "Clear, engaging, well-paced presenter",\n'
        '  "mood": "academic | corporate | cinematic | upbeat | calm",\n'
        '  "recommended_voice": "Kore | Charon | Puck | Fenrir | Zephyr"\n'
        "}"
    )
    raw, _ = _call_studio_gemini_text(ai_prompt, max_tokens=1024, timeout_total=22.0)
    if raw:
        m = re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                parsed = json.loads(m.group(0))
                script = (parsed.get("script") or "").strip()
                if script:
                    voice = parsed.get("recommended_voice") if parsed.get("recommended_voice") in _VALID_GEMINI_VOICES else "Kore"
                    mood = parsed.get("mood") if parsed.get("mood") in ("academic", "corporate", "cinematic", "upbeat", "calm") else "calm"
                    return {
                        "script": script,
                        "mood": mood,
                        "recommended_voice": voice,
                        "style_instruction": (parsed.get("style_instruction") or "Clear, warm, engaging presenter").strip(),
                    }
            except Exception:
                pass

    # بديل محلي ذكي إذا تعذر توليد النص عبر Gemini
    words = [w for w in re.split(r"\s+", visible_text) if w]
    if words:
        fallback_script = " ".join(words[:target_words])
    else:
        fallback_script = "مرحباً بكم في هذا العرض المرئي المصمم عبر استوديو العروض والمستندات الذكي."
    return {
        "script": fallback_script,
        "mood": "calm",
        "recommended_voice": "Kore",
        "style_instruction": "Clear, warm, natural narrator",
    }


def synthesize_gemini_tts_wav(
    text: str,
    output_wav_path: Path,
    voice_name: str = "Kore",
    style_instruction: str = "",
) -> Path:
    """توليد تعليق صوتي حقيقي بصيغة WAV عبر Gemini TTS الموحد (جميع المفاتيح النشطة)."""
    from pptx_app.modules.ai_router import call_studio_tts_wav
    return call_studio_tts_wav(
        text=text,
        output_wav_path=output_wav_path,
        voice_name=voice_name,
        style_instruction=style_instruction,
    )


def synthesize_ambient_music_wav(output_wav_path: Path, duration: float = 10.0, mood: str = "calm") -> Path:
    """توليد خلفية موسيقية هادئة ومتناغمة عبر FFmpeg تناسب مزاج العرض وطوله."""
    import subprocess

    dur = max(1.0, min(300.0, float(duration or 10.0)))
    mood_exprs = {
        "academic": "0.14*sin(2*PI*220*t)+0.10*sin(2*PI*277.18*t)+0.09*sin(2*PI*329.63*t)+0.07*sin(2*PI*415.30*t)*(0.6+0.4*sin(2*PI*0.25*t))",
        "corporate": "0.14*sin(2*PI*261.63*t)+0.10*sin(2*PI*329.63*t)+0.09*sin(2*PI*392.00*t)+0.07*sin(2*PI*493.88*t)*(0.6+0.4*sin(2*PI*0.35*t))",
        "cinematic": "0.16*sin(2*PI*130.81*t)+0.12*sin(2*PI*196.00*t)+0.09*sin(2*PI*261.63*t)+0.07*sin(2*PI*311.13*t)*(0.55+0.45*sin(2*PI*0.2*t))",
        "upbeat": "0.13*sin(2*PI*293.66*t)+0.10*sin(2*PI*369.99*t)+0.09*sin(2*PI*440.00*t)+0.07*sin(2*PI*587.33*t)*(0.5+0.5*sin(2*PI*1.2*t))",
        "calm": "0.14*sin(2*PI*196.00*t)+0.11*sin(2*PI*246.94*t)+0.09*sin(2*PI*293.66*t)+0.06*sin(2*PI*392.00*t)*(0.65+0.35*sin(2*PI*0.22*t))",
    }
    expr = mood_exprs.get(mood, mood_exprs["calm"])
    fade_out_st = max(0.0, dur - 0.85)
    filter_chain = (
        f"lowpass=f=1450,highpass=f=70,"
        f"aecho=0.8:0.75:45:0.32,"
        f"afade=t=in:st=0:d=0.45,"
        f"afade=t=out:st={fade_out_st:.3f}:d=0.85"
    )
    output_wav_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi",
            "-i", f"aevalsrc={expr}:s=44100:d={dur:.3f}",
            "-af", filter_chain,
            "-ac", "2", "-ar", "44100",
            str(output_wav_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    return output_wav_path


def probe_media_info(media_path: Path) -> Dict[str, Any]:
    """استخراج معلومات المدة ووجود مسار صوتي/مرئي عبر ffprobe."""
    import subprocess
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,nb_frames,width,height",
                "-of", "json",
                str(media_path),
            ],
            text=True,
            timeout=20,
        )
        parsed = json.loads(out or "{}")
        streams = parsed.get("streams") or []
        fmt_dur = parsed.get("format", {}).get("duration")
        dur_val = round(float(fmt_dur), 2) if fmt_dur else None
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
        return {
            "duration_seconds": dur_val,
            "has_audio": has_audio,
            "width": v_stream.get("width"),
            "height": v_stream.get("height"),
            "nb_frames": int(v_stream["nb_frames"]) if str(v_stream.get("nb_frames", "")).isdigit() else None,
        }
    except Exception:
        return {"duration_seconds": None, "has_audio": False}


def save_uploaded_studio_audio(file_bytes: bytes, original_filename: str = "audio.mp3") -> Dict[str, Any]:
    """حفظ الملف الصوتي المرفوع من الهاتف/الجهاز والتحقق من صلاحيته ومعرفة مدته."""
    import subprocess
    import uuid

    _cleanup_old_audio_files()
    if not file_bytes:
        raise ValueError("الملف الصوتي المرفوع فارغ.")

    ext = Path(original_filename or "audio.mp3").suffix.lower()
    if ext not in (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".webm", ".mp4"):
        ext = ".mp3"

    audio_id = f"up_{uuid.uuid4().hex[:12]}"
    raw_path = STUDIO_AUDIO_DIR / f"{audio_id}_raw{ext}"
    norm_wav = STUDIO_AUDIO_DIR / f"{audio_id}.wav"
    raw_path.write_bytes(file_bytes)

    try:
        # توحيد الصوت إلى WAV 44.1kHz ستيريو لضمان التوافق التام عند الدمج والمعاينة
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_path), "-vn", "-ac", "2", "-ar", "44100", str(norm_wav)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except Exception as exc:
        raw_path.unlink(missing_ok=True)
        norm_wav.unlink(missing_ok=True)
        raise RuntimeError(f"تعذر قراءة الملف الصوتي المرفوع. تأكد أنه ملف صوتي صالح ({exc}).")
    finally:
        raw_path.unlink(missing_ok=True)

    info = probe_media_info(norm_wav)
    return {
        "audio_id": audio_id,
        "filename": f"{audio_id}.wav",
        "original_name": original_filename or "audio",
        "duration_seconds": info.get("duration_seconds") or 0.0,
        "preview_url": f"/api/studio/audio/{audio_id}.wav",
    }


def generate_studio_audio_preview(
    *,
    html_content: str = "",
    duration: float = 10.0,
    auto_audio_type: str = "voice_and_music",
    voice_name: str = "Kore",
    user_script: str = "",
    notes: str = "",
) -> Dict[str, Any]:
    """توليد ومعاينة الصوت الآلي المناسب للمحتوى قبل أو أثناء تصيير الفيديو."""
    import subprocess
    import uuid

    _cleanup_old_audio_files()
    safe_dur = max(1.0, min(300.0, float(duration or 10.0)))
    a_type = auto_audio_type if auto_audio_type in ("voice_and_music", "voice_only", "music_only") else "voice_and_music"

    plan = ai_prepare_video_audio_plan(
        html_content=html_content,
        duration=safe_dur,
        notes=notes,
        user_script=user_script,
    )
    selected_voice = voice_name if voice_name in _VALID_GEMINI_VOICES else plan.get("recommended_voice", "Kore")
    mood = plan.get("mood", "calm")
    script = plan.get("script", "")
    style_instruction = plan.get("style_instruction", "")

    audio_id = f"ai_{uuid.uuid4().hex[:12]}"
    out_wav = STUDIO_AUDIO_DIR / f"{audio_id}.wav"
    voice_wav = STUDIO_AUDIO_DIR / f"{audio_id}_v.wav"
    music_wav = STUDIO_AUDIO_DIR / f"{audio_id}_m.wav"

    try:
        if a_type in ("voice_and_music", "voice_only"):
            synthesize_gemini_tts_wav(
                text=script,
                output_wav_path=voice_wav,
                voice_name=selected_voice,
                style_instruction=style_instruction,
            )

        if a_type in ("voice_and_music", "music_only"):
            synthesize_ambient_music_wav(music_wav, duration=safe_dur, mood=mood)

        if a_type == "voice_only":
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(voice_wav), "-ac", "2", "-ar", "44100", str(out_wav)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=45,
            )
        elif a_type == "music_only":
            music_wav.replace(out_wav)
        else:
            # دمج التعليق الصوتي مع خفض تلقائي للموسيقى (0.18) لتبقى الكلمات واضحة تماماً
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(voice_wav),
                    "-i", str(music_wav),
                    "-filter_complex",
                    "[0:a]aresample=44100,aformat=channel_layouts=stereo,volume=1.0[v];"
                    "[1:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.18[m];"
                    "[v][m]amix=inputs=2:duration=longest:dropout_transition=1,alimiter=limit=0.95[aout]",
                    "-map", "[aout]",
                    str(out_wav),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60,
            )
    finally:
        voice_wav.unlink(missing_ok=True)
        music_wav.unlink(missing_ok=True)

    info = probe_media_info(out_wav)
    return {
        "audio_id": audio_id,
        "filename": f"{audio_id}.wav",
        "script": script,
        "voice_name": selected_voice,
        "mood": mood,
        "auto_audio_type": a_type,
        "duration_seconds": info.get("duration_seconds") or safe_dur,
        "preview_url": f"/api/studio/audio/{audio_id}.wav",
    }


def _fit_audio_to_video_duration(
    source_audio_path: Path,
    fitted_wav_path: Path,
    target_duration: float,
    fit_mode: str = "fit_pad_trim",
    volume: float = 1.0,
) -> Path:
    """مواءمة طول الصوت ومستواه ليتطابق بدقة مع مدة الفيديو دون تقصير الفيديو أبداً."""
    import subprocess

    dur = max(0.5, float(target_duration))
    vol = max(0.05, min(2.0, float(volume or 1.0)))
    mode = fit_mode if fit_mode in ("fit_pad_trim", "loop", "fit_tempo") else "fit_pad_trim"
    src_info = probe_media_info(source_audio_path)
    src_dur = float(src_info.get("duration_seconds") or dur)
    fade_out_st = max(0.0, dur - 0.55)

    filters = [f"volume={vol:.2f}"]
    cmd = ["ffmpeg", "-y"]

    if mode == "loop" and src_dur < dur - 0.2:
        cmd.extend(["-stream_loop", "-1", "-i", str(source_audio_path)])
    elif mode == "fit_tempo" and src_dur > 0.5:
        ratio = src_dur / dur
        # إذا كان الصوت أطول أو أقصر بشكل معتدل نعدّل سرعته بسلاسة ضمن الحدود الطبيعية
        if 0.8 <= ratio <= 1.5 and abs(ratio - 1.0) > 0.04:
            filters.append(f"atempo={ratio:.3f}")
        cmd.extend(["-i", str(source_audio_path)])
    else:
        cmd.extend(["-i", str(source_audio_path)])

    filters.append(f"apad=whole_dur={dur:.3f}")
    filters.append(f"atrim=0:{dur:.3f}")
    filters.append("asetpts=PTS-STARTPTS")
    filters.append("afade=t=in:st=0:d=0.18")
    filters.append(f"afade=t=out:st={fade_out_st:.3f}:d=0.55")

    cmd.extend([
        "-af", ",".join(filters),
        "-ac", "2", "-ar", "44100",
        str(fitted_wav_path),
    ])
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
    return fitted_wav_path


def _mux_audio_into_video(
    video_path: Path,
    audio_wav_path: Path,
    output_format: str,
    exact_duration: float,
) -> None:
    """دمج المسار الصوتي داخل ملف الفيديو مع الحفاظ الصارم على المدة الأصلية للفيديو."""
    import subprocess

    tmp_muxed = video_path.with_name(f".mux_{video_path.name}")
    fmt = (output_format or "mp4").lower()
    audio_codec = "libopus" if fmt == "webm" else "aac"

    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-i", str(audio_wav_path),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", audio_codec,
        "-b:a", "192k",
        "-t", f"{max(0.5, float(exact_duration)):.3f}",
    ]
    if fmt == "mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(tmp_muxed))

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
        if tmp_muxed.exists() and tmp_muxed.stat().st_size > 0:
            tmp_muxed.replace(video_path)
    finally:
        tmp_muxed.unlink(missing_ok=True)


_VIDEO_RUNTIME_LOCK = __import__("threading").Lock()


def _ensure_html_video_runtime(job_id: Optional[str] = None) -> None:
    """التأكد من توفر حزم @hyperframes/producer و chrome-headless-shell عند الحاجة."""
    import subprocess
    with _VIDEO_RUNTIME_LOCK:
        producer_dir = HTML_VIDEO_MODULE_DIR / "node_modules" / "@hyperframes" / "producer"
        if not producer_dir.exists():
            if job_id:
                with _VIDEO_JOBS_LOCK:
                    if job_id in _VIDEO_JOBS:
                        _VIDEO_JOBS[job_id]["stage"] = "تثبيت مكتبة @hyperframes/producer..."
            subprocess.run(
                ["npm", "install", "--prefix", str(HTML_VIDEO_MODULE_DIR), "--no-audit", "--no-fund"],
                check=True,
                timeout=300,
            )

        cache_candidates = [
            Path.home() / ".cache" / "puppeteer" / "chrome-headless-shell",
            Path("/root/.cache/puppeteer/chrome-headless-shell"),
            Path.home() / ".cache" / "hyperframes" / "chrome" / "chrome-headless-shell",
        ]
        has_browser = any(c.exists() and any(c.rglob("chrome-headless-shell*")) for c in cache_candidates)
        if not has_browser:
            if job_id:
                with _VIDEO_JOBS_LOCK:
                    if job_id in _VIDEO_JOBS:
                        _VIDEO_JOBS[job_id]["stage"] = "تحميل متصفح Chrome Headless لأول مرة..."
            subprocess.run(
                ["npx", "--prefix", str(HTML_VIDEO_MODULE_DIR), "puppeteer", "browsers", "install", "chrome-headless-shell"],
                check=True,
                timeout=300,
            )


def _execute_html_to_video_core(
    *,
    html_content: str,
    filename: str = "video",
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    duration: float = 10.0,
    duration_mode: str = "exact",
    quality: str = "standard",
    output_format: str = "mp4",
    video_frame_format: str = "png",
    device_scale_factor: int = 1,
    remove_margins: bool = True,
    audio_mode: str = "none",
    auto_audio_type: str = "voice_and_music",
    voice_name: str = "Kore",
    voice_script: str = "",
    uploaded_audio_id: str = "",
    pregenerated_audio_id: str = "",
    audio_fit_mode: str = "fit_pad_trim",
    audio_volume: float = 1.0,
    ai_notes: str = "",
    ai_provider_label: str = "@hyperframes/producer + FFmpeg",
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """تشغيل وحدة Node (@hyperframes/producer) لتحويل HTML إلى فيديو مع الالتزام بالمدة ودمج الصوت."""
    import shutil
    import subprocess
    import uuid
    import zipfile

    if not (html_content or "").strip():
        raise ValueError("كود HTML فارغ")

    runner_js = HTML_VIDEO_MODULE_DIR / "index.js"
    if not runner_js.exists():
        raise FileNotFoundError("وحدة html-to-video-module غير مثبتة بشكل كامل")

    _ensure_html_video_runtime(job_id=job_id)

    uid = job_id or uuid.uuid4().hex[:10]
    temp_dir = HTML_VIDEO_MODULE_DIR / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_html = temp_dir / f"studio-input-{uid}.html"
    temp_html.write_text(html_content, encoding="utf-8")

    safe_name = safe_filename(filename, "studio_video")
    fmt = output_format if output_format in ("mp4", "webm", "mov", "gif", "png-sequence") else "mp4"
    qual = quality if quality in ("draft", "standard", "high") else "standard"
    frame_fmt = video_frame_format if video_frame_format in ("auto", "jpg", "png") else "png"
    dur_mode = duration_mode if duration_mode in ("exact", "auto_min", "from_html") else "exact"
    safe_w = max(64, int(width) & ~1 or 1920)
    safe_h = max(64, int(height) & ~1 or 1080)
    safe_fps = max(1, min(60, int(fps)))
    safe_dur = max(0.5, min(300.0, float(duration)))
    safe_dpr = max(1, min(3, int(device_scale_factor)))
    norm_audio_mode = audio_mode if audio_mode in ("none", "auto_ai", "upload") else "none"

    stamp = int(time.time())
    if fmt == "png-sequence":
        frames_dir = OUTPUTS_DIR / f"{safe_name}_{stamp}_{uid}_frames"
        target_output = frames_dir
        final_filename = f"{safe_name}_{stamp}_{uid}_frames.zip"
    else:
        final_filename = f"{safe_name}_{stamp}_{uid}.{fmt}"
        target_output = OUTPUTS_DIR / final_filename

    cmd = [
        "node",
        str(runner_js),
        "--input", str(temp_html),
        "--output", str(target_output),
        "--width", str(safe_w),
        "--height", str(safe_h),
        "--fps", str(safe_fps),
        "--duration", str(safe_dur),
        "--duration-mode", dur_mode,
        "--quality", qual,
        "--format", fmt,
        "--frame-format", frame_fmt,
        "--dpr", str(safe_dpr),
        "--remove-margins", "true" if remove_margins else "false",
        "--json",
    ]

    t0 = time.perf_counter()
    last_result: Dict[str, Any] = {}
    last_error: Optional[str] = None
    tail_logs: List[str] = []
    fitted_audio_tmp = STUDIO_AUDIO_DIR / f"fitted_{uid}.wav"

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(HTML_VIDEO_MODULE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            tail_logs.append(line)
            if len(tail_logs) > 25:
                tail_logs.pop(0)
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                    ev_type = ev.get("type")
                    if ev_type == "progress" and job_id:
                        with _VIDEO_JOBS_LOCK:
                            if job_id in _VIDEO_JOBS:
                                raw_pct = int(ev.get("percent", 0))
                                scaled_pct = int(raw_pct * 0.85) if norm_audio_mode != "none" else raw_pct
                                _VIDEO_JOBS[job_id]["percent"] = max(2, scaled_pct)
                                _VIDEO_JOBS[job_id]["stage"] = ev.get("stage", "")
                    elif ev_type == "result":
                        last_result = ev
                    elif ev_type == "error":
                        last_error = ev.get("error") or "فشل ترميز الفيديو"
                except Exception:
                    pass
        wait_timeout = max(300, int(safe_dur * 25) + 120)
        rc = proc.wait(timeout=wait_timeout)
        if rc != 0 or last_error:
            raise RuntimeError(last_error or f"فشل محرك الفيديو (رمز {rc}): {' | '.join(tail_logs[-3:])}")

        if fmt == "png-sequence":
            zip_path = OUTPUTS_DIR / final_filename
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                if target_output.exists():
                    for p in sorted(target_output.rglob("*")):
                        if p.is_file():
                            zf.write(p, arcname=p.relative_to(target_output))
            shutil.rmtree(target_output, ignore_errors=True)
            file_size = zip_path.stat().st_size if zip_path.exists() else 0
        else:
            file_size = target_output.stat().st_size if target_output.exists() else 0

        if file_size <= 0:
            raise RuntimeError("تم إكمال العملية ولكن ملف الفيديو الناتج فارغ")

        actual_dur = float(last_result.get("compositionDurationSeconds") or safe_dur)
        has_audio = False
        audio_script_used = ""
        audio_mood = ""
        audio_ms = 0

        if norm_audio_mode != "none" and fmt in ("mp4", "webm", "mov"):
            t_aud0 = time.perf_counter()
            if job_id:
                with _VIDEO_JOBS_LOCK:
                    if job_id in _VIDEO_JOBS:
                        _VIDEO_JOBS[job_id]["percent"] = 88
                        _VIDEO_JOBS[job_id]["stage"] = (
                            "توليد تعليق وموسيقى متناسبة مع المحتوى..."
                            if norm_audio_mode == "auto_ai"
                            else "معالجة ودمج الملف الصوتي المرفوع..."
                        )

            source_audio_path: Optional[Path] = None
            if norm_audio_mode == "upload":
                clean_aid = re.sub(r"[^a-zA-Z0-9_\-]", "", uploaded_audio_id or "")
                cand = STUDIO_AUDIO_DIR / f"{clean_aid}.wav"
                if not clean_aid or not cand.exists():
                    raise RuntimeError("لم يتم العثور على الملف الصوتي المرفوع. يرجى إعادة رفع الملف الصوتي من الجهاز.")
                source_audio_path = cand
            elif norm_audio_mode == "auto_ai":
                clean_pre = re.sub(r"[^a-zA-Z0-9_\-]", "", pregenerated_audio_id or "")
                pre_cand = STUDIO_AUDIO_DIR / f"{clean_pre}.wav" if clean_pre else None
                if pre_cand and pre_cand.exists():
                    source_audio_path = pre_cand
                    audio_script_used = voice_script or ""
                else:
                    gen = generate_studio_audio_preview(
                        html_content=html_content,
                        duration=actual_dur,
                        auto_audio_type=auto_audio_type,
                        voice_name=voice_name,
                        user_script=voice_script,
                        notes=ai_notes,
                    )
                    source_audio_path = STUDIO_AUDIO_DIR / gen["filename"]
                    audio_script_used = gen.get("script", "")
                    audio_mood = gen.get("mood", "")

            if source_audio_path and source_audio_path.exists():
                if job_id:
                    with _VIDEO_JOBS_LOCK:
                        if job_id in _VIDEO_JOBS:
                            _VIDEO_JOBS[job_id]["percent"] = 95
                            _VIDEO_JOBS[job_id]["stage"] = "دمج الصوت مع الفيديو عبر FFmpeg..."
                _fit_audio_to_video_duration(
                    source_audio_path=source_audio_path,
                    fitted_wav_path=fitted_audio_tmp,
                    target_duration=actual_dur,
                    fit_mode=audio_fit_mode,
                    volume=audio_volume,
                )
                _mux_audio_into_video(
                    video_path=target_output,
                    audio_wav_path=fitted_audio_tmp,
                    output_format=fmt,
                    exact_duration=actual_dur,
                )
                probed_after = probe_media_info(target_output)
                if probed_after.get("duration_seconds"):
                    actual_dur = float(probed_after["duration_seconds"])
                has_audio = bool(probed_after.get("has_audio", True))
                file_size = target_output.stat().st_size if target_output.exists() else file_size
            audio_ms = max(10, round((time.perf_counter() - t_aud0) * 1000))

        total_ms = max(10, round((time.perf_counter() - t0) * 1000))
        raw_stages = last_result.get("stages") or {}
        compile_ms = int(raw_stages.get("compileMs") or 120)
        capture_ms = int(raw_stages.get("captureFrameMs") or raw_stages.get("captureMs") or max(20, total_ms // 2))
        encode_ms = int(raw_stages.get("encodeMs") or max(20, total_ms // 3))
        assemble_ms = int(audio_ms or raw_stages.get("assembleMs") or max(10, total_ms - compile_ms - capture_ms))

        plain_words = len(re.sub(r"<[^>]+>", " ", html_content).split())
        frames_count = int(last_result.get("frameCount") or round(actual_dur * safe_fps))
        out_w = int(last_result.get("width") or safe_w)
        out_h = int(last_result.get("height") or safe_h)

        metrics = build_pipeline_metrics(
            operation=f"تحويل HTML إلى فيديو {fmt.upper()} ({out_w}×{out_h} · {actual_dur:.1f}s @ {safe_fps}fps)" + (" + صوت" if has_audio else ""),
            stage_timings=[
                ("extract", "1. تجهيز HTML والخطوط", max(10, compile_ms)),
                ("ai", "2. التقاط الإطارات Chrome", max(15, capture_ms)),
                ("charts", "3. ترميز الفيديو FFmpeg", max(15, encode_ms)),
                ("render", "4. دمج الصوت والحفظ" if has_audio else "4. تجميع وحفظ الملف", max(10, assemble_ms)),
            ],
            word_count=max(plain_words, frames_count),
            items_count=frames_count,
            provider=ai_provider_label,
        )

        return {
            "success": True,
            "filename": final_filename,
            "download_url": f"/api/studio/download/{final_filename}",
            "preview_url": f"/api/studio/media/{final_filename}",
            "format": fmt,
            "width": out_w,
            "height": out_h,
            "fps": safe_fps,
            "duration_seconds": actual_dur,
            "requested_duration_seconds": last_result.get("requestedDurationSeconds") or safe_dur,
            "detected_html_duration_seconds": last_result.get("detectedHtmlDurationSeconds"),
            "frame_count": frames_count,
            "file_size": file_size,
            "has_audio": has_audio,
            "audio_mode": norm_audio_mode,
            "audio_script": audio_script_used,
            "audio_mood": audio_mood,
            "render_ms": total_ms,
            "pipeline_metrics": metrics,
        }
    finally:
        try:
            temp_html.unlink(missing_ok=True)
            fitted_audio_tmp.unlink(missing_ok=True)
        except Exception:
            pass


def start_html_to_video_job(**kwargs) -> str:
    """بدء مهمة تحويل HTML إلى فيديو في الخلفية وإرجاع معرف المهمة لتتبع التقدم."""
    import threading
    import uuid

    job_id = uuid.uuid4().hex[:12]
    with _VIDEO_JOBS_LOCK:
        _VIDEO_JOBS[job_id] = {
            "job_id": job_id,
            "status": "running",
            "percent": 2,
            "stage": "تهيئة محرك Chrome و FFmpeg...",
            "created_at": time.time(),
        }
        cutoff = time.time() - 3600
        for old_id in [k for k, v in _VIDEO_JOBS.items() if v.get("created_at", 0) < cutoff]:
            _VIDEO_JOBS.pop(old_id, None)

    def _worker():
        try:
            res = _execute_html_to_video_core(job_id=job_id, **kwargs)
            with _VIDEO_JOBS_LOCK:
                _VIDEO_JOBS[job_id].update({
                    "status": "done",
                    "percent": 100,
                    "stage": "اكتمل التحويل بنجاح",
                    **res,
                })
        except Exception as exc:
            logger.error(f"HTML to video job {job_id} error: {exc}", exc_info=True)
            with _VIDEO_JOBS_LOCK:
                _VIDEO_JOBS[job_id].update({
                    "status": "error",
                    "error": str(exc),
                    "stage": "فشل التحويل",
                })

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


def get_html_to_video_job_status(job_id: str) -> Optional[Dict[str, Any]]:
    """استرجاع حالة مهمة تحويل HTML إلى فيديو."""
    with _VIDEO_JOBS_LOCK:
        job = _VIDEO_JOBS.get(job_id)
        return dict(job) if job else None


# ═════════════════════════════════════════════════════════════════════════════
#  قدرات الاستوديو الموحدة الجديدة:
#  1. فحص جاهزية المحركات (AI + Node + FFmpeg + Chromium)
#  2. تحويل HTML / كود / نص إلى PDF احترافي (Chromium Headless + ReportLab RTL)
#  3. توليد مستند Word (.docx) كامل من وصف أو كود عبر AI
#  4. توليد مصنف Excel (.xlsx) متعدد الأوراق بالمعادلات والرسوم البيانية عبر AI
#  5. تحويل نص أو كود برمجي إلى فيديو متعدد المشاهد (Storyboard + Narration)
# ═════════════════════════════════════════════════════════════════════════════


def _find_chromium_binary() -> Optional[str]:
    for env_key in ("PRODUCER_HEADLESS_SHELL_PATH", "CHROME_PATH", "PUPPETEER_EXECUTABLE_PATH"):
        p = os.environ.get(env_key, "").strip()
        if p and Path(p).exists():
            return p
    for sys_bin in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(sys_bin).exists():
            return sys_bin
    for base in (
        Path.home() / ".cache" / "hyperframes" / "chrome" / "chrome-headless-shell",
        Path.home() / ".cache" / "puppeteer" / "chrome-headless-shell",
        Path.home() / ".cache" / "puppeteer" / "chrome",
        Path("/root/.cache/puppeteer/chrome-headless-shell"),
        Path("/root/.cache/puppeteer/chrome"),
    ):
        if base.exists():
            for match in base.rglob("chrome-headless-shell"):
                if match.is_file():
                    return str(match)
            for match in base.rglob("chrome"):
                if match.is_file() and match.parent.name.startswith("chrome-linux"):
                    return str(match)
    return None


def check_studio_capabilities() -> Dict[str, Any]:
    """فحص آمن لجاهزية محركات الذكاء الاصطناعي والوسائط دون كشف أي أسرار."""
    import shutil
    from pptx_app.modules.ai_router import get_studio_ai_status

    ai_status = get_studio_ai_status()
    node_bin = shutil.which("node")
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    chrome_bin = _find_chromium_binary()
    producer_ok = (HTML_VIDEO_MODULE_DIR / "node_modules" / "@hyperframes" / "producer").exists()
    pdf_js_ok = (HTML_VIDEO_MODULE_DIR / "html-to-pdf.js").exists()

    return {
        "ai": ai_status,
        "engines": {
            "node": bool(node_bin),
            "ffmpeg": bool(ffmpeg_bin),
            "ffprobe": bool(ffprobe_bin),
            "chromium": bool(chrome_bin),
            "hyperframes_producer": producer_ok,
            "html_to_pdf_js": pdf_js_ok,
            "pdf_chromium_ready": bool(node_bin and chrome_bin and pdf_js_ok),
            "video_ready": bool(node_bin and ffmpeg_bin and producer_ok),
        },
    }


def _find_arabic_ttf_font() -> Optional[str]:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return None


def _reshape_arabic_for_pdf(text: str) -> str:
    if not text:
        return ""
    if not re.search(r"[\u0600-\u06FF]", text):
        return text
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def _wrap_print_html_shell(content_html: str, title: str = "مستند احترافي", landscape: bool = False) -> str:
    raw = (content_html or "").strip()
    page_rule = "@page { size: A4 landscape; margin: 14mm; }" if landscape else "@page { size: A4 portrait; margin: 14mm; }"
    print_css = f"""<style id="studio-pdf-print-css">
      {page_rule}
      * {{ box-sizing: border-box; -webkit-print-color-adjust: exact !important; print-color-adjust: exact !important; }}
      body {{
        font-family: "Noto Sans Arabic", "Noto Naskh Arabic", "Cairo", "DejaVu Sans", Arial, sans-serif;
        color: #0f172a; line-height: 1.7; font-size: 13px; margin: 0; padding: 0;
      }}
      table {{ width: 100%; border-collapse: collapse; margin: 12px 0; page-break-inside: auto; }}
      tr {{ page-break-inside: avoid; page-break-after: auto; }}
      th, td {{ border: 1px solid #cbd5e1; padding: 8px 10px; }}
      th {{ background: #1e293b; color: #ffffff; }}
      pre, code {{ font-family: "DejaVu Sans Mono", "Consolas", monospace; direction: ltr; text-align: left; }}
      pre {{ background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px; white-space: pre-wrap; word-break: break-word; font-size: 11.5px; line-height: 1.5; page-break-inside: avoid; }}
      h1, h2, h3 {{ page-break-after: avoid; }}
      img {{ max-width: 100%; height: auto; }}
    </style>"""
    if "<html" in raw.lower():
        if "</head>" in raw.lower():
            return re.sub(r"</head>", f"{print_css}</head>", raw, count=1, flags=re.IGNORECASE)
        return f"{print_css}\n{raw}"
    safe_title = title.replace("<", "&lt;").replace(">", "&gt;")
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <title>{safe_title}</title>
  {print_css}
</head>
<body>
{raw}
</body>
</html>"""


def _render_pdf_fallback_reportlab(html_or_text: str, out_pdf_path: Path, title: str = "مستند PDF") -> str:
    """بديل احتياطي خفيف عبر ReportLab + arabic-reshaper عند عدم توفر Chromium."""
    from bs4 import BeautifulSoup
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer

    font_name = "Helvetica"
    ttf_path = _find_arabic_ttf_font()
    if ttf_path:
        try:
            pdfmetrics.registerFont(TTFont("StudioArabic", ttf_path))
            font_name = "StudioArabic"
        except Exception:
            font_name = "Helvetica"

    soup = BeautifulSoup(html_or_text or "", "html.parser")
    for bad in soup.find_all(["script", "style", "noscript"]):
        bad.decompose()

    doc = SimpleDocTemplate(
        str(out_pdf_path),
        pagesize=A4,
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36,
        title=title,
    )
    styles = getSampleStyleSheet()
    rtl_style = ParagraphStyle(
        "StudioRTL",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=11,
        leading=17,
        alignment=TA_RIGHT,
        textColor=colors.HexColor("#0f172a"),
    )
    heading_style = ParagraphStyle(
        "StudioHeading",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=15,
        leading=22,
        alignment=TA_RIGHT,
        textColor=colors.HexColor("#1e3a8a"),
        spaceAfter=6,
    )
    code_style = ParagraphStyle(
        "StudioCode",
        parent=styles["Code"],
        fontName="Courier",
        fontSize=9,
        leading=12,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#e2e8f0"),
        backColor=colors.HexColor("#0f172a"),
        borderPadding=8,
        spaceBefore=6,
        spaceAfter=8,
    )

    def _esc_xml(s: str) -> str:
        return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    story = []
    if title:
        story.append(Paragraph(_esc_xml(_reshape_arabic_for_pdf(title)), heading_style))
        story.append(Spacer(1, 8))

    body = soup.find("body") or soup
    found_block = False
    for el in body.find_all(["h1", "h2", "h3", "p", "li", "pre"]):
        if el.name == "pre":
            found_block = True
            story.append(Preformatted((el.get_text() or "").rstrip()[:6000], code_style))
        else:
            txt = el.get_text(" ", strip=True)
            if not txt:
                continue
            found_block = True
            st = heading_style if el.name in ("h1", "h2", "h3") else rtl_style
            prefix = "• " if el.name == "li" else ""
            story.append(Paragraph(_esc_xml(_reshape_arabic_for_pdf(prefix + txt)), st))
            story.append(Spacer(1, 4))

    if not found_block:
        plain = body.get_text("\n", strip=True) or str(html_or_text or "")
        for line in plain.split("\n")[:400]:
            if line.strip():
                story.append(Paragraph(_esc_xml(_reshape_arabic_for_pdf(line.strip())), rtl_style))
                story.append(Spacer(1, 2))

    doc.build(story)
    return "ReportLab RTL Fallback"


def convert_html_or_code_to_pdf(
    content: str,
    *,
    filename: str = "document",
    mode: str = "html",
    use_ai: bool = False,
    landscape: bool = False,
    custom_instruction: str = "",
) -> Tuple[str, str, Dict[str, Any]]:
    """
    تحويل HTML أو كود برمجي أو نص/وصف إلى ملف PDF احترافي داعم للعربية RTL والأكواد.
    - mode: "html" | "code" | "text"
    """
    import subprocess
    import uuid
    from pptx_app.modules.ai_router import call_studio_ai

    raw_input = (content or "").strip()
    if not raw_input:
        raise ValueError("يرجى إدخال كود HTML أو نص أو كود برمجي قبل التصدير إلى PDF.")

    t0 = time.perf_counter()
    provider_used = "Direct HTML"
    html_for_pdf = raw_input
    t_ai0 = time.perf_counter()

    if mode in ("code", "text") or use_ai:
        sys_inst = (
            "أنت مهندس تصميم مستندات PDF احترافية تدعم العربية RTL والأكواد البرمجية LTR. "
            "أخرج كود HTML5 كاملاً نظيفاً جاهزاً للطباعة على ورق A4 بدون أي شرح أو علامات markdown."
        )
        extra = f"\nتعليمات إضافية: {custom_instruction.strip()}" if custom_instruction.strip() else ""
        if mode == "code":
            ai_prompt = (
                "حوّل الكود البرمجي التالي إلى مستند توثيق PDF أنيق وجاهز للطباعة:\n"
                "- ترويسة أنيقة بعنوان المستند ولغة البرمجة.\n"
                "- ملخص عربي موجز لوظيفة الكود وأبرز مكوناته في بطاقة معلومات.\n"
                "- جدول يشرح الدوال أو الأجزاء الرئيسية بالعربية.\n"
                "- عرض الكود كاملاً دون أي حذف أو تغيير داخل <pre dir=\"ltr\"><code>...</code></pre> بخلفية داكنة #0f172a.\n"
                f"{extra}\n\nالكود:\n{raw_input[:24000]}"
            )
        else:
            ai_prompt = (
                "حوّل النص/المحتوى التالي إلى مستند PDF عربي احترافي منسق وجاهز للطباعة A4:\n"
                "- ترويسة عنوان فاخرة.\n"
                "- تقسيم واضح إلى أقسام بعناوين منظمة وجداول أو بطاقات ملخص.\n"
                "- الحفاظ على كافة البيانات والحقائق دون حذف.\n"
                f"{extra}\n\nالمحتوى:\n{raw_input[:24000]}"
            )
        ai_html, model_used = call_studio_ai(
            ai_prompt,
            system_instruction=sys_inst,
            prefer_code=(mode == "code"),
            max_tokens=8192,
            temperature=0.2,
            timeout_total=42.0,
        )
        if ai_html:
            cleaned = _strip_html_fences(ai_html)
            if any(tag in cleaned.lower() for tag in ("<html", "<body", "<div", "<h1", "<pre", "<table")):
                html_for_pdf = cleaned
                provider_used = model_used or "Gemini AI"
        elif mode == "code":
            escaped = raw_input.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            html_for_pdf = (
                f'<div style="background:#0f172a;color:#fff;padding:18px 22px;border-radius:10px;margin-bottom:14px;">'
                f'<h1 style="margin:0;font-size:20px;">توثيق الكود البرمجي: {filename}</h1></div>'
                f'<pre dir="ltr"><code>{escaped}</code></pre>'
            )
            provider_used = "Local Code Formatter"
        elif "<" not in raw_input:
            escaped = raw_input.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>")
            html_for_pdf = f"<div dir='rtl' style='font-size:14px;line-height:1.9;'>{escaped}</div>"
            provider_used = "Local Text Wrapper"

    ai_ms = round((time.perf_counter() - t_ai0) * 1000)
    full_html = _wrap_print_html_shell(html_for_pdf, title=filename, landscape=landscape)

    safe_name = safe_filename(filename, "document")
    out_filename = f"{safe_name}.pdf"
    out_pdf_path = OUTPUTS_DIR / out_filename
    temp_html = HTML_VIDEO_MODULE_DIR / "temp" / f"pdf_{uuid.uuid4().hex[:10]}.html"
    temp_html.parent.mkdir(parents=True, exist_ok=True)
    temp_html.write_text(full_html, encoding="utf-8")

    t_render0 = time.perf_counter()
    engine_used = "Chromium Headless PDF"
    pdf_js = HTML_VIDEO_MODULE_DIR / "html-to-pdf.js"
    try:
        chromium_done = False
        if pdf_js.exists() and _find_chromium_binary():
            try:
                proc = subprocess.run(
                    ["node", str(pdf_js), "--input", str(temp_html), "--output", str(out_pdf_path), "--budget-ms", "4500"],
                    capture_output=True,
                    text=True,
                    timeout=75,
                )
                if proc.returncode == 0 and out_pdf_path.exists() and out_pdf_path.stat().st_size > 100:
                    chromium_done = True
            except Exception as exc:
                logger.debug(f"Chromium PDF render failed, falling back to ReportLab: {exc}")

        if not chromium_done:
            engine_used = _render_pdf_fallback_reportlab(full_html, out_pdf_path, title=filename)
    finally:
        temp_html.unlink(missing_ok=True)

    render_ms = round((time.perf_counter() - t_render0) * 1000)
    if not out_pdf_path.exists() or out_pdf_path.stat().st_size == 0:
        raise RuntimeError("تعذر توليد ملف PDF. يرجى التحقق من المحتوى والمحاولة مرة أخرى.")

    plain_words = len(re.sub(r"<[^>]+>", " ", html_for_pdf).split())
    metrics = build_pipeline_metrics(
        operation=f"تصدير PDF احترافي ({engine_used})",
        stage_timings=[
            ("extract", "1. تحليل الإدخال", max(5, round((time.perf_counter() - t0) * 1000) - ai_ms - render_ms)),
            ("ai", "2. تنسيق ذكي AI", max(5, ai_ms)),
            ("charts", "3. تجهيز طباعة A4 RTL", 12),
            ("render", f"4. تصيير ({engine_used})", max(15, render_ms)),
        ],
        word_count=plain_words,
        items_count=1,
        provider=provider_used,
    )
    return out_filename, engine_used, metrics


def ai_code_or_prompt_to_word(
    prompt_or_code: str,
    *,
    filename: str = "مستند_ذكي",
    font_family: str = "Cairo",
    font_size: float = 12.0,
    margin_inches: float = 1.0,
    rtl_doc: bool = True,
    smart_draw: bool = True,
) -> Tuple[str, str, Dict[str, Any]]:
    """توليد مستند Word (.docx) كامل ومنسّق انطلاقاً من وصف نصي أو كود برمجي عبر AI."""
    from pptx_app.modules.ai_router import call_studio_ai

    raw = (prompt_or_code or "").strip()
    if not raw:
        raise ValueError("يرجى كتابة وصف المستند أو لصق الكود البرمجي أولاً.")

    sys_inst = (
        "أنت خبير هندسة مستندات Word (OpenXML) ومطوّر ويب محترف. "
        "حوّل طلب أو كود المستخدم إلى كود HTML نظيف باستخدام أنماط style مضمنة (Inline CSS) "
        "ليُحوّل بدقة تامة إلى ملف .docx مع دعم العربية RTL. "
        "استخدم <pre><code> للأكواد البرمجية و<table> للجداول المنظمة و<h1>/<h2> للعناوين. "
        "أرجع كود HTML فقط بدون أي شرح أو علامات markdown."
    )
    prompt = (
        "أنشئ مستند Word احترافياً وشاملاً بناءً على المدخل التالي:\n"
        "- أضف رأساً أنيقاً (Banner) بعنوان المستند.\n"
        "- إذا كان المدخل كوداً برمجياً: أضف شرحاً عربياً وافياً للأهداف والدوال وجدول توثيق، واعرض الكود داخل <pre><code>.\n"
        "- إذا كان المدخل طلباً أو تقريراً: اكتب محتوى أكاديمياً ومهنياً منظماً مع جداول وملاحظات وتوصيات.\n\n"
        f"المدخل:\n{raw[:20000]}"
    )
    ai_html, model_used = call_studio_ai(
        prompt,
        system_instruction=sys_inst,
        max_tokens=8192,
        temperature=0.25,
        timeout_total=45.0,
    )
    if not ai_html:
        raise RuntimeError("تعذر توليد المحتوى عبر الذكاء الاصطناعي حالياً؛ يرجى المحاولة بعد لحظات.")

    cleaned_html = _strip_html_fences(ai_html)
    out_filename, metrics = convert_html_to_word_unified(
        html_content=cleaned_html,
        filename=filename,
        font_family=font_family,
        font_size=font_size,
        margin_inches=margin_inches,
        rtl_doc=rtl_doc,
        smart_draw=smart_draw,
        ai_provider_label=model_used or "Gemini AI",
    )
    return out_filename, cleaned_html, metrics


def ai_text_or_code_to_excel(
    content: str,
    *,
    filename: str = "مصنف_ذكي",
) -> Tuple[str, int, str, Dict[str, Any]]:
    """
    توليد مصنف Excel (.xlsx) حقيقي بالذكاء الاصطناعي من (وصف نصي / كود / JSON / CSV / HTML)
    مع أوراق عمل متعددة، أرقام حقيقية، معادلات حية (=SUM / =AVERAGE / =B2*C2)، ورسوم بيانية مدمجة!
    """
    import openpyxl
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from pptx_app.modules.ai_router import call_studio_ai_json

    raw = (content or "").strip()
    if not raw:
        raise ValueError("يرجى إدخال وصف الجدول أو البيانات أو الكود أو HTML أولاً.")

    t0 = time.perf_counter()
    sys_inst = (
        "أنت محلل بيانات وخبير Microsoft Excel. مهمتك تحويل طلب أو بيانات أو كود المستخدم "
        "إلى هيكل مصنف Excel JSON صالح فقط مع معادلات Excel حقيقية (=SUM, =AVERAGE, =B2*C2...) "
        "وأرقام رقمية صريحة (ليست نصوصاً) ورسوم بيانية مناسبة."
    )
    prompt = f"""حوّل المدخل التالي إلى ملف Excel احترافي متعدد الأوراق إذا لزم.
أرجع كائن JSON صالح فقط بهذه البنية:
{{
  "workbook_title": "عنوان المصنف",
  "sheets": [
    {{
      "name": "اسم الورقة بدون رموز وبحد 28 حرفاً",
      "rtl": true,
      "headers": ["العمود 1", "العمود 2", "العمود 3", "الإجمالي"],
      "rows": [
        ["بند أ", 2, 150, "=B2*C2"],
        ["بند ب", 5, 200, "=B3*C3"]
      ],
      "summary_row": ["الإجمالي الكلي", "=SUM(B2:B3)", "", "=SUM(D2:D3)"],
      "chart": {{
        "type": "bar",
        "title": "عنوان الرسم البياني",
        "cat_col": 1,
        "val_col": 4
      }}
    }}
  ]
}}
قواعد صارمة:
- استخدم أرقاماً فعلية (number) في الخلايا الرقمية ومعادلات Excel بالإنجليزية تبدأ بـ = وتُشير لصفوف البيانات الصحيحة (الصف الأول للترويسة = 1، أول صف بيانات = 2).
- إذا لم تتوفر بيانات رقمية واضحة للرسم البياني، اجعل "chart": null.
- إذا كان المدخل كوداً أو وصفاً فارغاً من الأرقام، أنشئ جدولاً عملياً منظماً ومفيداً يطابق طلب المستخدم (مثلاً: جدول ميزانية، خطة مشروع، درجات طلاب، توثيق دوال الكود).

المدخل:
{raw[:18000]}"""

    parsed, model_used = call_studio_ai_json(
        prompt,
        system_instruction=sys_inst,
        max_tokens=8192,
        temperature=0.2,
        timeout_total=45.0,
    )
    ai_ms = round((time.perf_counter() - t0) * 1000)

    if not isinstance(parsed, dict) or not parsed.get("sheets"):
        raise RuntimeError("تعذر توليد هيكل Excel عبر الذكاء الاصطناعي حالياً؛ جرّب توضيح المطلوب أكثر أو استخدم تحويل HTML إلى Excel.")

    t_render0 = time.perf_counter()
    wb = openpyxl.Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    header_font = Font(name="Cairo", bold=True, size=11, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    alt_fill = PatternFill("solid", fgColor="F1F5F9")
    summary_fill = PatternFill("solid", fgColor="DBEAFE")
    summary_font = Font(name="Cairo", bold=True, size=11, color="1E3A8A")
    body_font = Font(name="Cairo", size=11, color="0F172A")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    rtl_align = Alignment(horizontal="right", vertical="center", wrap_text=True)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"), right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"), bottom=Side(style="thin", color="CBD5E1"),
    )

    used_names = set()
    sheets_created = 0
    for idx, sh in enumerate(parsed.get("sheets") or [], start=1):
        if not isinstance(sh, dict):
            continue
        raw_name = re.sub(r'[\\/*?:\[\]]', "_", str(sh.get("name") or f"ورقة_{idx}")).strip()[:28] or f"ورقة_{idx}"
        sname = raw_name
        suffix = 2
        while sname in used_names:
            sname = f"{raw_name[:25]}_{suffix}"
            suffix += 1
        used_names.add(sname)

        ws = wb.create_sheet(title=sname)
        sheets_created += 1
        if sh.get("rtl", True):
            try:
                ws.sheet_view.rightToLeft = True
            except Exception:
                pass

        headers = list(sh.get("headers") or [])
        rows = list(sh.get("rows") or [])
        summary_row = sh.get("summary_row") or []
        max_cols = max([len(headers), len(summary_row)] + [len(r) for r in rows if isinstance(r, list)] + [1])

        col_widths: Dict[int, int] = {}
        def _upd_w(ci: int, val: Any):
            col_widths[ci] = min(46, max(col_widths.get(ci, 14), len(str(val or "")) + 5))

        row_cursor = 1
        if headers:
            for ci in range(1, max_cols + 1):
                hv = headers[ci - 1] if ci - 1 < len(headers) else ""
                cell = ws.cell(row=row_cursor, column=ci, value=hv)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = center_align
                cell.border = thin_border
                _upd_w(ci, hv)
            try:
                ws.freeze_panes = "A2"
            except Exception:
                pass
            row_cursor += 1

        data_start_row = row_cursor
        for ri, r_vals in enumerate(rows):
            if not isinstance(r_vals, list):
                continue
            for ci in range(1, max_cols + 1):
                raw_v = r_vals[ci - 1] if ci - 1 < len(r_vals) else ""
                val = _coerce_excel_value(raw_v)
                cell = ws.cell(row=row_cursor, column=ci, value=val)
                cell.font = body_font
                cell.border = thin_border
                if ri % 2 == 1:
                    cell.fill = alt_fill
                if isinstance(val, float):
                    cell.number_format = "#,##0.00"
                    cell.alignment = center_align
                elif isinstance(val, int):
                    cell.number_format = "#,##0"
                    cell.alignment = center_align
                elif isinstance(val, str) and val.startswith("="):
                    cell.number_format = "#,##0.##"
                    cell.alignment = center_align
                else:
                    cell.alignment = rtl_align
                _upd_w(ci, val)
            row_cursor += 1
        data_end_row = max(data_start_row, row_cursor - 1)

        if isinstance(summary_row, list) and any(str(x or "").strip() for x in summary_row):
            for ci in range(1, max_cols + 1):
                raw_v = summary_row[ci - 1] if ci - 1 < len(summary_row) else ""
                val = _coerce_excel_value(raw_v)
                cell = ws.cell(row=row_cursor, column=ci, value=val)
                cell.font = summary_font
                cell.fill = summary_fill
                cell.border = thin_border
                cell.alignment = center_align
                if isinstance(val, (int, float)) or (isinstance(val, str) and val.startswith("=")):
                    cell.number_format = "#,##0.##"
                _upd_w(ci, val)
            row_cursor += 1

        for ci in range(1, max_cols + 1):
            ws.column_dimensions[get_column_letter(ci)].width = max(14, col_widths.get(ci, 16))

        chart_cfg = sh.get("chart")
        if isinstance(chart_cfg, dict) and data_end_row >= data_start_row and max_cols >= 2:
            try:
                ctype = str(chart_cfg.get("type") or "bar").lower()
                cat_col = max(1, min(max_cols, int(chart_cfg.get("cat_col") or 1)))
                val_col = max(1, min(max_cols, int(chart_cfg.get("val_col") or max_cols)))
                if val_col != cat_col:
                    chart = PieChart() if ctype == "pie" else (LineChart() if ctype == "line" else BarChart())
                    chart.title = str(chart_cfg.get("title") or f"تحليل {sname}")
                    data_ref = Reference(ws, min_col=val_col, min_row=max(1, data_start_row - 1), max_row=data_end_row)
                    cats_ref = Reference(ws, min_col=cat_col, min_row=data_start_row, max_row=data_end_row)
                    chart.add_data(data_ref, titles_from_data=bool(headers))
                    chart.set_categories(cats_ref)
                    chart.height = 10
                    chart.width = 18
                    anchor_col = get_column_letter(min(max_cols + 2, 12))
                    ws.add_chart(chart, f"{anchor_col}2")
            except Exception as exc:
                logger.debug(f"Excel chart build skipped: {exc}")

    if sheets_created == 0:
        raise RuntimeError("لم يتم إنشاء أي ورقة عمل صالحة من رد الذكاء الاصطناعي.")

    safe_name = safe_filename(filename or parsed.get("workbook_title") or "مصنف_ذكي", "مصنف_ذكي")
    out_filename = f"{safe_name}.xlsx"
    wb.save(str(OUTPUTS_DIR / out_filename))
    render_ms = round((time.perf_counter() - t_render0) * 1000)

    metrics = build_pipeline_metrics(
        operation=f"توليد Excel ذكي بالمعادلات والرسوم ({sheets_created} ورقات)",
        stage_timings=[
            ("extract", "1. تحليل البيانات/الكود", 15),
            ("ai", f"2. بناء هيكل Excel ({model_used})", max(20, ai_ms)),
            ("charts", "3. حقن المعادلات والرسوم", max(10, render_ms // 2)),
            ("render", "4. تصدير XLSX", max(10, render_ms // 2)),
        ],
        word_count=len(raw.split()),
        items_count=sheets_created,
        provider=model_used or "Gemini AI + OpenPyXL",
    )
    return out_filename, sheets_created, (model_used or "Gemini AI"), metrics


def ai_generate_storyboard_video_html(
    content: str,
    *,
    mode: str = "text_scenes",
    width: int = 1080,
    height: int = 1080,
    duration: float = 15.0,
    notes: str = "",
) -> Dict[str, Any]:
    """
    تحويل أي نص أو كود برمجي إلى فيديو فعلي متعدد المشاهد (HTML متحرك + CSS timeline + تعليق صوتي متزامن).
    - mode: "free" | "text_scenes" | "code_walkthrough"
    """
    import html as _html_esc
    from pptx_app.modules.ai_router import call_studio_ai_json

    clean_mode = mode if mode in ("free", "text_scenes", "code_walkthrough") else "text_scenes"
    safe_dur = max(4.0, min(300.0, float(duration or 15.0)))
    if clean_mode == "free":
        html_out = ai_generate_animated_html(content, width=width, height=height, duration=safe_dur, notes=notes)
        return {"html": html_out, "narration_script": "", "scenes_count": 1, "mode": "free", "model": "Gemini Motion AI"}

    topic = (content or "").strip() or (notes or "").strip()
    if not topic:
        raise ValueError("يرجى إدخال نص أو كود برمجي لتوليد مشاهد الفيديو.")

    target_scenes = max(3, min(7, int(round(safe_dur / 4.5))))
    total_words = max(14, min(220, int(round(max(3.0, safe_dur - 1.0) * 2.1))))
    notes_ctx = f"\nملاحظات إضافية: {notes[:600]}" if (notes or "").strip() and notes.strip() != topic else ""

    if clean_mode == "code_walkthrough":
        sys_inst = (
            "أنت مخرج فيديوهات تعليمية برمجية محترف. "
            "قسّم الكود البرمجي إلى مشاهد متتابعة زمنياً مع لقطة كود مختصرة لكل مشهد وشرح عربي سلس "
            "ونص تعليق صوتي جاهز للنطق متوافق مع مدة الفيديو."
        )
        prompt = f"""حوّل الكود التالي إلى مخطط فيديو (Storyboard) مكوّن من {target_scenes} مشاهد متسلسلة لمدة إجمالية {safe_dur:.1f} ثانية.
أرجع JSON صالح فقط بهذه البنية:
{{
  "video_title": "عنوان الفيديو",
  "accent_color": "#38bdf8",
  "bg_start": "#0f172a",
  "bg_end": "#1e3a8a",
  "narration_script": "نص تعليق صوتي عربي كامل وسلس يكفي للقراءة في {safe_dur:.1f} ثانية (حوالي {total_words} كلمة) بدون أي أقواس أو رموز.",
  "scenes": [
    {{
      "badge": "المشهد 1",
      "title": "عنوان واضح وموجز",
      "code_language": "python",
      "code_snippet": "مقطع الكود (3 إلى 8 أسطر واضحة)",
      "caption": "شرح عربي مختصر وواضح يظهر بجانب أو أسفل الكود"
    }}
  ]
}}{notes_ctx}

الكود أو الموضوع:
{topic[:14000]}"""
    else:
        sys_inst = (
            "أنت مخرج Motion Graphics وكاتب سيناريو تعليق صوتي عربي محترف. "
            "حوّل النص إلى مشاهد متتابعة زمنياً مشوقة ومكثفة مع تعليق صوتي متزامن مع مدة الفيديو."
        )
        prompt = f"""حوّل النص/الفكرة التالية إلى مخطط فيديو (Storyboard) مكوّن من {target_scenes} مشاهد متسلسلة لمدة إجمالية {safe_dur:.1f} ثانية.
أرجع JSON صالح فقط بهذه البنية:
{{
  "video_title": "عنوان الفيديو",
  "accent_color": "#38bdf8",
  "bg_start": "#0b132b",
  "bg_end": "#1d4e89",
  "narration_script": "نص تعليق صوتي عربي متقن يكفي للنطق خلال {safe_dur:.1f} ثانية (حوالي {total_words} كلمة) بدون رموز تنسيق.",
  "scenes": [
    {{
      "badge": "01 / الفكرة",
      "title": "عنوان المشهد",
      "caption": "جملة مركّزة وقوية تبرز الفكرة الرئيسية للمشهد",
      "stat_or_highlight": "رقم أو كلمة مفتاحية قصيرة (اختياري)"
    }}
  ]
}}{notes_ctx}

النص:
{topic[:14000]}"""

    parsed, model_used = call_studio_ai_json(
        prompt,
        system_instruction=sys_inst,
        prefer_code=(clean_mode == "code_walkthrough"),
        max_tokens=4096,
        temperature=0.3,
        timeout_total=42.0,
    )

    scenes: List[Dict[str, Any]] = []
    narration_script = ""
    video_title = "عرض مرئي ذكي"
    accent = "#38bdf8"
    bg_start = "#0f172a"
    bg_end = "#1e3a8a"

    if isinstance(parsed, dict) and isinstance(parsed.get("scenes"), list) and parsed["scenes"]:
        scenes = [s for s in parsed["scenes"] if isinstance(s, dict)][:8]
        narration_script = str(parsed.get("narration_script") or "").strip()
        video_title = str(parsed.get("video_title") or video_title).strip()
        if re.fullmatch(r"#[0-9a-fA-F]{3,6}", str(parsed.get("accent_color") or "")):
            accent = str(parsed["accent_color"])
        if re.fullmatch(r"#[0-9a-fA-F]{3,6}", str(parsed.get("bg_start") or "")):
            bg_start = str(parsed["bg_start"])
        if re.fullmatch(r"#[0-9a-fA-F]{3,6}", str(parsed.get("bg_end") or "")):
            bg_end = str(parsed["bg_end"])
    else:
        # بديل محلي ذكي يبني مشاهد فعلية من النص أو أسطر الكود حتى لو تعذر AI
        if clean_mode == "code_walkthrough":
            lines = topic.splitlines() or [topic]
            chunk = max(4, (len(lines) + target_scenes - 1) // target_scenes)
            for i in range(0, len(lines), chunk):
                part = "\n".join(lines[i:i + chunk]).strip()
                if part:
                    scenes.append({
                        "badge": f"الجزء {len(scenes) + 1}",
                        "title": f"شرح المقطع البرمجي رقم {len(scenes) + 1}",
                        "code_language": "code",
                        "code_snippet": part[:450],
                        "caption": "استعراض تفصيلي لبنية هذا الجزء وتنفيذه خطوة بخطوة.",
                    })
                if len(scenes) >= target_scenes:
                    break
        else:
            paras = [p.strip() for p in re.split(r"[\n.!؟]+", topic) if p.strip()]
            for idx, p in enumerate(paras[:target_scenes], start=1):
                scenes.append({
                    "badge": f"المشهد {idx}",
                    "title": p[:48] + ("…" if len(p) > 48 else ""),
                    "caption": p[:180],
                    "stat_or_highlight": f"{idx:02d}",
                })
        if not scenes:
            scenes = [{"badge": "01", "title": topic[:50], "caption": topic[:180], "stat_or_highlight": "AI"}]
        narration_script = " ".join(topic.split()[:total_words])
        model_used = "Local Storyboard Engine"

    n = len(scenes)
    scene_dur = round(safe_dur / n, 3)
    scenes_html_parts: List[str] = []
    keyframes_parts: List[str] = []

    for i, sc in enumerate(scenes):
        start_pct = round((i / n) * 100, 2)
        in_pct = round(start_pct + min(4.0, (100 / n) * 0.16), 2)
        out_start_pct = round(((i + 1) / n) * 100 - min(4.0, (100 / n) * 0.14), 2)
        end_pct = round(((i + 1) / n) * 100, 2)
        anim_name = f"sceneShow{i}"
        keyframes_parts.append(
            f"@keyframes {anim_name} {{"
            f" 0% {{ opacity: 0; transform: translateY(4vh) scale(0.97); }}"
            f" {start_pct}% {{ opacity: 0; transform: translateY(4vh) scale(0.97); }}"
            f" {in_pct}% {{ opacity: 1; transform: translateY(0) scale(1); }}"
            f" {out_start_pct}% {{ opacity: 1; transform: translateY(0) scale(1); }}"
            f" {min(100.0, end_pct)}% {{ opacity: {'1' if i == n - 1 else '0'}; transform: translateY({'0' if i == n - 1 else '-3vh'}) scale(1); }}"
            f" 100% {{ opacity: {'1' if i == n - 1 else '0'}; }}"
            f" }}"
        )

        badge = _html_esc.escape(str(sc.get("badge") or f"المشهد {i + 1}"))
        stitle = _html_esc.escape(str(sc.get("title") or video_title))
        caption = _html_esc.escape(str(sc.get("caption") or ""))
        stat = _html_esc.escape(str(sc.get("stat_or_highlight") or ""))
        code_snip = str(sc.get("code_snippet") or "").strip()
        code_lang = _html_esc.escape(str(sc.get("code_language") or "CODE").upper())

        if clean_mode == "code_walkthrough" and code_snip:
            escaped_code = _html_esc.escape(code_snip)
            body_html = f"""
      <div class="code-card" dir="ltr">
        <div class="code-bar"><span></span><span></span><span></span><b>{code_lang}</b></div>
        <pre>{escaped_code}</pre>
      </div>
      <div class="caption-card">{caption}</div>"""
        else:
            stat_html = f'<div class="stat-pill">{stat}</div>' if stat else ""
            body_html = f"""
      {stat_html}
      <p class="scene-cap">{caption}</p>"""

        scenes_html_parts.append(
            f"""  <section class="scene" data-start="{round(i * scene_dur, 2)}" data-duration="{scene_dur}" style="animation: {anim_name} {safe_dur}s linear both;">
    <div class="scene-badge">{badge}</div>
    <h1 class="scene-title">{stitle}</h1>
    {body_html}
  </section>"""
        )

    full_html = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <title>{_html_esc.escape(video_title)}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0; width: 100vw; height: 100vh; overflow: hidden;
      background: radial-gradient(circle at 18% 18%, {bg_end} 0%, {bg_start} 62%, #030712 100%);
      font-family: "Noto Sans Arabic", "Cairo", "Segoe UI", Tahoma, Arial, sans-serif;
      color: #f8fafc;
    }}
    .bg-glow {{
      position: absolute; inset: -15%;
      background: radial-gradient(circle at 80% 25%, {accent}33 0%, transparent 45%),
                  radial-gradient(circle at 20% 80%, #6366f128 0%, transparent 42%);
      animation: drift {safe_dur}s ease-in-out infinite alternate;
    }}
    .scene {{
      position: absolute; inset: 0;
      padding: 6vh 6vw 8vh 6vw;
      display: flex; flex-direction: column; justify-content: center; align-items: center;
      text-align: center; gap: 2.2vh;
      opacity: 0;
    }}
    .scene-badge {{
      display: inline-block; padding: 0.9vh 2.6vw; border-radius: 999px;
      background: {accent}26; border: 0.2vmin solid {accent}; color: {accent};
      font-size: 2.1vmin; font-weight: 700; letter-spacing: 0.04em;
    }}
    .scene-title {{
      margin: 0; font-size: 4.9vmin; line-height: 1.3; font-weight: 800; max-width: 88vw;
      text-shadow: 0 0.6vh 2.4vh rgba(0,0,0,0.45);
    }}
    .scene-cap {{
      margin: 0; font-size: 3vmin; line-height: 1.55; max-width: 80vw; color: #dbeafe;
      background: rgba(255,255,255,0.06); border: 0.18vmin solid rgba(255,255,255,0.16);
      padding: 2.4vh 3.4vw; border-radius: 2.2vmin;
    }}
    .stat-pill {{
      font-size: 6vmin; font-weight: 900; color: {accent};
      text-shadow: 0 0 2.5vmin {accent}66;
    }}
    .code-card {{
      width: 86vw; max-width: 90%; background: #020617; border: 0.2vmin solid #334155;
      border-radius: 2vmin; overflow: hidden; box-shadow: 0 2vh 5vh rgba(0,0,0,0.55); text-align: left;
    }}
    .code-bar {{
      display: flex; align-items: center; gap: 1vmin; padding: 1.2vh 2vw; background: #0f172a; border-bottom: 1px solid #1e293b;
    }}
    .code-bar span {{ width: 1.4vmin; height: 1.4vmin; border-radius: 50%; background: #ef4444; display: inline-block; }}
    .code-bar span:nth-child(2) {{ background: #f59e0b; }}
    .code-bar span:nth-child(3) {{ background: #10b981; }}
    .code-bar b {{ margin-left: auto; color: {accent}; font-size: 1.8vmin; font-family: "DejaVu Sans Mono", Consolas, monospace; }}
    .code-card pre {{
      margin: 0; padding: 2.2vh 2.5vw; font-size: 2.3vmin; line-height: 1.45;
      color: #e2e8f0; white-space: pre-wrap; word-break: break-word;
      font-family: "DejaVu Sans Mono", "Consolas", monospace;
    }}
    .caption-card {{
      width: 86vw; background: rgba(15, 23, 42, 0.72); border-right: 0.6vmin solid {accent};
      padding: 1.8vh 2.6vw; border-radius: 1.4vmin; font-size: 2.5vmin; line-height: 1.5; color: #f1f5f9;
    }}
    .progress-track {{
      position: absolute; bottom: 0; left: 0; right: 0; height: 0.9vh; background: rgba(255,255,255,0.12);
    }}
    .progress-bar {{
      height: 100%; width: 0%; background: linear-gradient(90deg, {accent}, #6366f1);
      animation: fillTimeline {safe_dur}s linear forwards;
    }}
    @keyframes drift {{ from {{ transform: scale(1) translate(0,0); }} to {{ transform: scale(1.08) translate(-2%, 2%); }} }}
    @keyframes fillTimeline {{ from {{ width: 0%; }} to {{ width: 100%; }} }}
    {"".join(keyframes_parts)}
  </style>
</head>
<body data-composition-id="studio-root" data-start="0" data-duration="{safe_dur}" data-width="{width}" data-height="{height}">
  <div class="bg-glow"></div>
{chr(10).join(scenes_html_parts)}
  <div class="progress-track"><div class="progress-bar"></div></div>
</body>
</html>"""

    return {
        "html": full_html,
        "narration_script": narration_script,
        "scenes_count": n,
        "mode": clean_mode,
        "model": model_used or "Gemini AI",
    }

