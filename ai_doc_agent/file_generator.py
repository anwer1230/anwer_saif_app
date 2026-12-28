# -*- coding: utf-8 -*-
"""
file_generator.py: إنشاء ملفات حقيقية قابلة للتحميل بصيغ:
DOCX, XLSX, PDF, TXT, Markdown من محتوى نصي (عادي أو Markdown).
يدعم اللغة العربية واتجاه RTL مع fallback احترافي لـ PDF عند غياب reportlab.
"""

import csv
import io
import os
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from ai_doc_agent import OUTPUT_DIR


def _safe_filename(title: str, ext: str) -> Path:
    base = re.sub(r"[^\w\u0600-\u06FF\- ]+", "_", (title or "file")).strip()[:50] or "file"
    base = re.sub(r"\s+", "_", base)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Path(OUTPUT_DIR) / f"{base}_{timestamp}.{ext}"


def _has_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


def _shape_arabic_for_pdf(text: str) -> str:
    if not _has_arabic(text):
        return text
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def _find_unicode_font(bold: bool = False) -> Optional[str]:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _set_paragraph_rtl(paragraph, is_rtl: bool = True) -> None:
    if not is_rtl:
        return
    try:
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        pPr = paragraph._p.get_or_add_pPr()
        bidi = OxmlElement("w:bidi")
        bidi.set(qn("w:val"), "1")
        pPr.append(bidi)
    except Exception:
        pass


def generate_docx(content: str, title: str = "تقرير") -> Path:
    from docx import Document

    doc = Document()
    is_rtl = _has_arabic(title) or _has_arabic(content)
    h = doc.add_heading(title, level=1)
    _set_paragraph_rtl(h, is_rtl)

    lines = (content or "").splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue

        # جدول Markdown
        next_line = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if "|" in stripped and re.match(r"^\|?\s*[:\-]+\s*(\|\s*[:\-]+\s*)+\|?$", next_line):
            def _split_row(s: str) -> List[str]:
                return [c.strip() for c in s.strip().strip("|").split("|")]
            headers = _split_row(stripped)
            rows = [headers]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_split_row(lines[i]))
                i += 1
            col_count = max(len(r) for r in rows)
            table = doc.add_table(rows=len(rows), cols=col_count)
            table.style = "Table Grid"
            for r_idx, r_vals in enumerate(rows):
                for c_idx in range(col_count):
                    cell = table.cell(r_idx, c_idx)
                    val = r_vals[c_idx] if c_idx < len(r_vals) else ""
                    cell.text = val
                    if cell.paragraphs:
                        _set_paragraph_rtl(cell.paragraphs[0], _has_arabic(val) or is_rtl)
            continue

        if stripped.startswith("### "):
            p = doc.add_heading(stripped[4:].strip(), level=3)
            _set_paragraph_rtl(p, is_rtl)
        elif stripped.startswith("## "):
            p = doc.add_heading(stripped[3:].strip(), level=2)
            _set_paragraph_rtl(p, is_rtl)
        elif stripped.startswith("# "):
            p = doc.add_heading(stripped[2:].strip(), level=1)
            _set_paragraph_rtl(p, is_rtl)
        elif stripped.startswith(("- ", "* ", "• ")):
            p = doc.add_paragraph(stripped[2:].strip(), style="List Bullet")
            _set_paragraph_rtl(p, is_rtl)
        else:
            clean = re.sub(r"\*\*(.*?)\*\*", r"\1", stripped)
            p = doc.add_paragraph(clean)
            _set_paragraph_rtl(p, is_rtl)
        i += 1

    path = _safe_filename(title, "docx")
    doc.save(str(path))
    return path


def _parse_tabular_rows(content: str) -> List[List[str]]:
    lines = [l for l in (content or "").splitlines() if l.strip()]
    if not lines:
        return [["لا توجد بيانات"]]

    # تجاهل سياج ``` إن وُجد
    lines = [l for l in lines if not l.strip().startswith("```")]
    if not lines:
        return [["لا توجد بيانات"]]

    # Markdown table
    if any("|" in l for l in lines[:3]):
        rows = []
        for l in lines:
            st = l.strip()
            if re.match(r"^\|?\s*[:\-]+\s*(\|\s*[:\-]+\s*)+\|?$", st):
                continue
            if "|" in st:
                rows.append([c.strip() for c in st.strip("|").split("|")])
            else:
                rows.append([st])
        return rows

    # TSV
    if any("\t" in l for l in lines[:3]):
        return [[c.strip() for c in l.split("\t")] for l in lines]

    # CSV
    reader = csv.reader(io.StringIO("\n".join(lines)))
    return [[c.strip() for c in row] for row in reader if any(x.strip() for x in row)]


def generate_xlsx(content: str, title: str = "بيانات") -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "البيانات" if _has_arabic(title) or _has_arabic(content) else "Data"
    is_rtl = _has_arabic(title) or _has_arabic(content)
    ws.views.sheetView[0].rightToLeft = is_rtl

    rows = _parse_tabular_rows(content)
    header_fill = PatternFill(start_color="1E3C78", end_color="1E3C78", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    for r_idx, row in enumerate(rows, start=1):
        for c_idx, val in enumerate(row, start=1):
            # حاول تحويل الأرقام الصافية لنوع رقمي حقيقي
            cell_val = val
            clean_num = val.replace(",", "")
            if r_idx > 1 and re.match(r"^-?\d+(\.\d+)?$", clean_num):
                try:
                    cell_val = float(clean_num) if "." in clean_num else int(clean_num)
                except Exception:
                    cell_val = val
            cell = ws.cell(row=r_idx, column=c_idx, value=cell_val)
            cell.alignment = Alignment(
                horizontal="right" if is_rtl else "left",
                vertical="center",
                wrap_text=True,
            )
            if r_idx == 1:
                cell.fill = header_fill
                cell.font = header_font
            elif r_idx % 2 == 1:
                cell.fill = zebra_fill

    ws.freeze_panes = "A2"
    if rows:
        max_cols = max(len(r) for r in rows)
        ws.auto_filter.ref = f"A1:{get_column_letter(max_cols)}{len(rows)}"
        for col_i in range(1, max_cols + 1):
            letter = get_column_letter(col_i)
            max_len = 12
            for r in rows[:200]:
                if col_i - 1 < len(r):
                    max_len = max(max_len, min(55, len(str(r[col_i - 1])) + 4))
            ws.column_dimensions[letter].width = max_len

    path = _safe_filename(title, "xlsx")
    wb.save(str(path))
    return path


def _generate_pdf_pillow(content: str, title: str, out_path: Path) -> Path:
    """بديل عملي مضمون لإنشاء PDF متعدد الصفحات عبر Pillow عند غياب reportlab."""
    from PIL import Image, ImageDraw, ImageFont

    W, H = 1240, 1754  # A4 @ ~150 DPI
    margin_x = 80
    margin_y = 90
    max_w = W - margin_x * 2

    reg_path = _find_unicode_font(bold=False)
    bold_path = _find_unicode_font(bold=True) or reg_path
    title_font = ImageFont.truetype(bold_path, 34) if bold_path else ImageFont.load_default()
    h2_font = ImageFont.truetype(bold_path, 26) if bold_path else ImageFont.load_default()
    body_font = ImageFont.truetype(reg_path, 21) if reg_path else ImageFont.load_default()

    def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font) -> List[str]:
        words = text.split(" ")
        lines: List[str] = []
        cur = ""
        for w in words:
            trial = f"{cur} {w}".strip()
            bbox = draw.textbbox((0, 0), trial, font=font)
            if (bbox[2] - bbox[0]) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines or [""]

    pages: List[Image.Image] = []
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)
    y = margin_y

    def _new_page():
        nonlocal img, draw, y
        pages.append(img)
        img = Image.new("RGB", (W, H), "white")
        draw = ImageDraw.Draw(img)
        y = margin_y

    def _draw_line(txt: str, font, color, line_h: int, is_rtl: bool):
        nonlocal y
        if y + line_h > H - margin_y:
            _new_page()
        shaped = _shape_arabic_for_pdf(txt)
        bbox = draw.textbbox((0, 0), shaped, font=font)
        tw = bbox[2] - bbox[0]
        x = (W - margin_x - tw) if is_rtl else margin_x
        draw.text((x, y), shaped, fill=color, font=font)
        y += line_h

    is_rtl = _has_arabic(title) or _has_arabic(content)
    # شريط عنوان علوي
    draw.rectangle((margin_x, y - 14, W - margin_x, y + 58), fill="#1e3c78")
    shaped_title = _shape_arabic_for_pdf(title)
    tb = draw.textbbox((0, 0), shaped_title, font=title_font)
    tx = (W - margin_x - 20 - (tb[2] - tb[0])) if is_rtl else (margin_x + 20)
    draw.text((tx, y), shaped_title, fill="#ffffff", font=title_font)
    y += 95

    for raw in (content or "").splitlines():
        st = raw.strip()
        if not st:
            y += 14
            continue
        if st.startswith("#"):
            clean_h = st.lstrip("#").strip()
            for wl in _wrap_text(draw, clean_h, h2_font):
                _draw_line(wl, h2_font, "#1e3c78", 38, _has_arabic(wl) or is_rtl)
            y += 6
        else:
            clean = re.sub(r"\*\*(.*?)\*\*", r"\1", st)
            for wl in _wrap_text(draw, clean, body_font):
                _draw_line(wl, body_font, "#0f172a", 32, _has_arabic(wl) or is_rtl)

    pages.append(img)
    pages[0].save(
        str(out_path),
        "PDF",
        resolution=150.0,
        save_all=True,
        append_images=pages[1:],
    )
    return out_path


def generate_pdf(content: str, title: str = "تقرير") -> Path:
    path = _safe_filename(title, "pdf")
    try:
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

        font_path = _find_unicode_font(bold=False)
        font_name = "Helvetica"
        if font_path:
            try:
                pdfmetrics.registerFont(TTFont("DocUnicode", font_path))
                font_name = "DocUnicode"
            except Exception:
                font_name = "Helvetica"

        is_rtl = _has_arabic(title) or _has_arabic(content)
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            "TitleRTL",
            parent=styles["Title"],
            fontName=font_name,
            fontSize=16,
            leading=22,
            alignment=TA_RIGHT if is_rtl else 0,
        )
        body_style = ParagraphStyle(
            "BodyRTL",
            parent=styles["BodyText"],
            fontName=font_name,
            fontSize=11,
            leading=17,
            alignment=TA_RIGHT if is_rtl else 0,
        )
        doc = SimpleDocTemplate(str(path), pagesize=A4)
        story = [
            Paragraph(_shape_arabic_for_pdf(title).replace("&", "&amp;").replace("<", "&lt;"), title_style),
            Spacer(1, 14),
        ]
        for line in (content or "").splitlines():
            st = line.strip()
            if not st:
                story.append(Spacer(1, 8))
                continue
            safe_line = _shape_arabic_for_pdf(st.replace("&", "&amp;").replace("<", "&lt;"))
            story.append(Paragraph(safe_line, body_style))
        doc.build(story)
        return path
    except ImportError:
        return _generate_pdf_pillow(content, title, path)


def generate_txt(content: str, title: str = "نص") -> Path:
    path = _safe_filename(title, "txt")
    path.write_text(content or "", encoding="utf-8")
    return path


def generate_markdown(content: str, title: str = "مستند") -> Path:
    path = _safe_filename(title, "md")
    text = content or ""
    if title and not text.lstrip().startswith("#"):
        text = f"# {title}\n\n{text}"
    path.write_text(text, encoding="utf-8")
    return path


GENERATORS = {
    "docx": generate_docx,
    "xlsx": generate_xlsx,
    "pdf": generate_pdf,
    "txt": generate_txt,
    "md": generate_markdown,
}


def generate_file(content: str, fmt: str, title: str = "ملف") -> Path:
    fmt = (fmt or "").lower().lstrip(".")
    if fmt not in GENERATORS:
        raise ValueError(f"صيغة غير مدعومة: {fmt}. الصيغ المدعومة: docx, xlsx, pdf, txt, md")
    return GENERATORS[fmt](content, title)


def list_output_files() -> List[dict]:
    items = []
    out_dir = Path(OUTPUT_DIR)
    if not out_dir.exists():
        return items
    for p in sorted(out_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not p.is_file():
            continue
        stat = p.stat()
        items.append({
            "name": p.name,
            "ext": p.suffix.lstrip(".").lower(),
            "size": stat.st_size,
            "url": f"/api/ai_docs/agent/outputs/{p.name}",
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return items[:60]


def resolve_safe_output_path(filename: str) -> Path:
    safe_name = os.path.basename(filename or "")
    if not safe_name or safe_name != filename or ".." in safe_name:
        raise ValueError("اسم الملف غير صالح")
    base_dir = Path(OUTPUT_DIR).resolve()
    target = (base_dir / safe_name).resolve()
    if target.parent != base_dir or not target.exists():
        raise FileNotFoundError("الملف غير موجود")
    return target
