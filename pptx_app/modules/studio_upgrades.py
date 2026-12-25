# -*- coding: utf-8 -*-
"""
Unified Presentation Studio Upgrades (`studio_upgrades.py`)
Native Python/Flask implementation of the advanced capabilities identified in the comparison:
  1. Bidi mixed Arabic/English run splitter (`is_rtl_text`, `split_mixed_text`, `apply_bidi_runs`)
  2. Theme palette & extractor (`PRESET_THEMES`, `palette_for_name`, `extract_pptx_theme`, `normalize_custom_theme`)
  3. Semantic SVG icon & visual classifier (`SLIDE_FRAMES`, `classify_semantic_topic`, `detect_visual_and_icon`, `build_icon_svg`, `build_visual_svg`)
  4. SlideForge deck engine (`get_sample_deck`, `convert_text_to_slideforge_deck`, `export_slideforge_pptx`)
  5. Interactive PPTX viewer/inspector (`inspect_pptx_file`)
  6. Custom `.pptx` template manager (`save_uploaded_template`, `list_uploaded_templates`, `delete_uploaded_template`, `get_template_thumb_path`, `apply_uploaded_template`)
  7. Direct PDF -> PPTX (`convert_pdf_to_pptx`) with `editable` & `visual` modes
  8. Direct Slides/PPTX -> PDF (`convert_slides_to_pdf`)
"""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Emu, Inches, Pt

# Optional Arabic shaping for Pillow PDF / thumbnail rendering
try:
    import arabic_reshaper  # type: ignore
    from bidi.algorithm import get_display  # type: ignore
    HAS_ARABIC_SHAPING = True
except Exception:
    HAS_ARABIC_SHAPING = False

try:
    import pdfplumber  # type: ignore
    HAS_PDFPLUMBER = True
except Exception:
    HAS_PDFPLUMBER = False

try:
    from pypdf import PdfReader  # type: ignore
    HAS_PYPDF = True
except Exception:
    HAS_PYPDF = False


BASE_DIR = Path(__file__).resolve().parent.parent.parent
TEMPLATES_STORE_DIR = BASE_DIR / "data" / "uploaded_pptx_templates"
OUTPUTS_DIR = BASE_DIR / "pptx_app" / "outputs"
TEMPLATES_STORE_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

MAX_PPTX_UPLOAD_BYTES = 35 * 1024 * 1024
MAX_PDF_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_SLIDES = 80
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")

# ==============================================================================
# 1. Arabic / English Bidi Mixed-Text Engine
# ==============================================================================

_ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_OR_NUM_TOKEN_RE = re.compile(
    r"(https?://\S+|www\.\S+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\([A-Za-z0-9._:/+\-#&\s]+\)|[A-Za-z][A-Za-z0-9._:/+\-#&]*|\d+(?:[.,:/\-]\d+)*(?:%)?)"
)


def is_rtl_text(text: str) -> bool:
    if not text:
        return True
    ar_count = len(_ARABIC_RE.findall(text))
    lat_count = len(re.findall(r"[A-Za-z]", text))
    if ar_count == 0 and lat_count > 0:
        return False
    return ar_count >= lat_count


def has_mixed_direction(text: str) -> bool:
    if not text:
        return False
    return bool(_ARABIC_RE.search(text)) and bool(re.search(r"[A-Za-z]", text))


def split_mixed_text(text: str) -> List[Dict[str, Any]]:
    """Split text into directional runs preserving exact Arabic & English segments."""
    if not text:
        return []
    base_rtl = is_rtl_text(text)
    if not has_mixed_direction(text):
        return [{"text": text, "dir": "rtl" if base_rtl else "ltr", "lang": "ar-SA" if base_rtl else "en-US"}]

    segments: List[Dict[str, Any]] = []
    pos = 0
    for match in _LATIN_OR_NUM_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            chunk = text[pos:start]
            segments.append({
                "text": chunk,
                "dir": "rtl" if _ARABIC_RE.search(chunk) or base_rtl else "ltr",
                "lang": "ar-SA" if _ARABIC_RE.search(chunk) or base_rtl else "en-US",
            })
        token = match.group(0)
        segments.append({"text": token, "dir": "ltr", "lang": "en-US"})
        pos = end
    if pos < len(text):
        tail = text[pos:]
        segments.append({
            "text": tail,
            "dir": "rtl" if _ARABIC_RE.search(tail) or base_rtl else "ltr",
            "lang": "ar-SA" if _ARABIC_RE.search(tail) or base_rtl else "en-US",
        })

    # Merge adjacent runs with same direction
    merged: List[Dict[str, Any]] = []
    for seg in segments:
        if not seg["text"]:
            continue
        if merged and merged[-1]["dir"] == seg["dir"]:
            merged[-1]["text"] += seg["text"]
        else:
            merged.append(seg)
    return merged


def _set_paragraph_rtl(paragraph, rtl: bool) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pPr.set("rtl", "1" if rtl else "0")
    if rtl:
        pPr.set("algn", "r")
    else:
        pPr.set("algn", "l")


def _rgb(hex_color: str, fallback: str = "#1E293B") -> RGBColor:
    c = (hex_color or fallback).strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", c):
        c = fallback.lstrip("#")
    return RGBColor(int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


def apply_bidi_runs(
    paragraph,
    text: str,
    font_name: str = "Cairo",
    font_size: int = 16,
    color_hex: str = "#1E293B",
    bold: bool = False,
    italic: bool = False,
    force_rtl: Optional[bool] = None,
    align: Optional[PP_ALIGN] = None,
) -> None:
    """Populate a python-pptx paragraph with properly tagged Arabic/English bidi runs."""
    rtl = is_rtl_text(text) if force_rtl is None else force_rtl
    _set_paragraph_rtl(paragraph, rtl)
    paragraph.alignment = align if align is not None else (PP_ALIGN.RIGHT if rtl else PP_ALIGN.LEFT)

    runs = split_mixed_text(text)
    if not runs:
        return
    rgb_color = _rgb(color_hex)
    for seg in runs:
        r = paragraph.add_run()
        r.text = seg["text"]
        r.font.name = font_name
        r.font.size = Pt(font_size)
        r.font.bold = bold
        r.font.italic = italic
        r.font.color.rgb = rgb_color
        rPr = r._r.get_or_add_rPr()
        rPr.set("lang", seg["lang"])
        rPr.set("rtl", "1" if seg["dir"] == "rtl" else "0")
        # Ensure complex-script font is set for Arabic rendering
        cs = rPr.find(qn("a:cs"))
        if cs is None:
            cs = OxmlElement("a:cs")
            rPr.append(cs)
        cs.set("typeface", font_name)


def _shape_ar(text: str) -> str:
    """Shape Arabic text for Pillow image drawing."""
    if not text:
        return ""
    if not HAS_ARABIC_SHAPING or not _ARABIC_RE.search(text):
        return text
    try:
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


# ==============================================================================
# 2. Theme Utilities & Extractor
# ==============================================================================

PRESET_THEMES: Dict[str, Dict[str, str]] = {
    "emerald": {
        "name": "emerald",
        "label": "الزمردي الأكاديمي",
        "primary": "#065F46",
        "secondary": "#10B981",
        "accent": "#D97706",
        "bg": "#F8FAFC",
        "surface": "#FFFFFF",
        "text": "#0F172A",
        "muted": "#475569",
        "border": "#CBD5E1",
        "cover_bg": "#064E3B",
        "cover_text": "#FFFFFF",
        "font": "Cairo",
    },
    "royal": {
        "name": "royal",
        "label": "الأزرق الملكي",
        "primary": "#1E3A8A",
        "secondary": "#3B82F6",
        "accent": "#F59E0B",
        "bg": "#F8FAFC",
        "surface": "#FFFFFF",
        "text": "#0F172A",
        "muted": "#475569",
        "border": "#CBD5E1",
        "cover_bg": "#0F172A",
        "cover_text": "#FFFFFF",
        "font": "Cairo",
    },
    "midnight": {
        "name": "midnight",
        "label": "الليلي العصري (Dark)",
        "primary": "#38BDF8",
        "secondary": "#10B981",
        "accent": "#FBBF24",
        "bg": "#0B1120",
        "surface": "#1E293B",
        "text": "#F8FAFC",
        "muted": "#94A3B8",
        "border": "#334155",
        "cover_bg": "#020617",
        "cover_text": "#F8FAFC",
        "font": "Cairo",
    },
    "crimson": {
        "name": "crimson",
        "label": "القرمزي التنفيذي",
        "primary": "#881337",
        "secondary": "#E11D48",
        "accent": "#D97706",
        "bg": "#FFFDFD",
        "surface": "#FFFFFF",
        "text": "#1F2937",
        "muted": "#6B7280",
        "border": "#E5E7EB",
        "cover_bg": "#4C0519",
        "cover_text": "#FFFFFF",
        "font": "Cairo",
    },
    "warm_gold": {
        "name": "warm_gold",
        "label": "الذهبي الفاخر",
        "primary": "#1E293B",
        "secondary": "#B45309",
        "accent": "#D97706",
        "bg": "#FFFBEB",
        "surface": "#FFFFFF",
        "text": "#1C1917",
        "muted": "#57534E",
        "border": "#E7E5E4",
        "cover_bg": "#0F172A",
        "cover_text": "#FEF3C7",
        "font": "Cairo",
    },
    "teal_pro": {
        "name": "teal_pro",
        "label": "الفيروزي التقني",
        "primary": "#0F766E",
        "secondary": "#14B8A6",
        "accent": "#6366F1",
        "bg": "#F0FDFA",
        "surface": "#FFFFFF",
        "text": "#134E4A",
        "muted": "#475569",
        "border": "#99F6E4",
        "cover_bg": "#115E59",
        "cover_text": "#FFFFFF",
        "font": "Cairo",
    },
}


def blend_hex(hex_a: str, hex_b: str, weight: float = 0.5) -> str:
    w = max(0.0, min(1.0, float(weight)))
    a = (hex_a or "#000000").lstrip("#")
    b = (hex_b or "#FFFFFF").lstrip("#")
    if len(a) != 6:
        a = "000000"
    if len(b) != 6:
        b = "FFFFFF"
    ra, ga, ba = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
    rb, gb, bb = int(b[0:2], 16), int(b[2:4], 16), int(b[4:6], 16)
    r = round(ra * (1 - w) + rb * w)
    g = round(ga * (1 - w) + gb * w)
    bl = round(ba * (1 - w) + bb * w)
    return f"#{r:02X}{g:02X}{bl:02X}"


def _clean_hex(val: Any, fallback: str) -> str:
    if not isinstance(val, str):
        return fallback
    v = val.strip().lstrip("#")
    if len(v) == 3:
        v = "".join(ch * 2 for ch in v)
    if re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return f"#{v.upper()}"
    return fallback


def normalize_custom_theme(theme: Optional[Dict[str, Any]], base_name: str = "emerald") -> Dict[str, str]:
    base = dict(PRESET_THEMES.get(base_name, PRESET_THEMES["emerald"]))
    if not isinstance(theme, dict):
        return base
    for key in ("primary", "secondary", "accent", "bg", "surface", "text", "muted", "border", "cover_bg", "cover_text"):
        if key in theme:
            base[key] = _clean_hex(theme[key], base[key])
    if theme.get("font") and isinstance(theme["font"], str):
        base["font"] = theme["font"].strip()[:40] or base["font"]
    if theme.get("label") and isinstance(theme["label"], str):
        base["label"] = theme["label"].strip()[:60]
    if theme.get("name") and isinstance(theme["name"], str):
        base["name"] = re.sub(r"[^a-zA-Z0-9_-]", "", theme["name"])[:30] or "custom"
    return base


def palette_for_name(name: Optional[str]) -> Dict[str, str]:
    if not name:
        return dict(PRESET_THEMES["emerald"])
    key = name.strip().lower()
    return dict(PRESET_THEMES.get(key, PRESET_THEMES["emerald"]))


def extract_pptx_theme(pptx_path: Path) -> Dict[str, Any]:
    """Extract real theme colors and font names from a `.pptx` zip package (`ppt/theme/theme1.xml`)."""
    colors: Dict[str, str] = {}
    fonts: List[str] = []
    try:
        with zipfile.ZipFile(pptx_path, "r") as zf:
            theme_files = [n for n in zf.namelist() if re.match(r"ppt/theme/theme\d+\.xml$", n)]
            if theme_files:
                xml_bytes = zf.read(sorted(theme_files)[0])
                root = ET.fromstring(xml_bytes)
                ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
                clr_scheme = root.find(".//a:clrScheme", ns)
                if clr_scheme is not None:
                    for tag in ("dk1", "lt1", "dk2", "lt2", "accent1", "accent2", "accent3", "accent4"):
                        node = clr_scheme.find(f"a:{tag}", ns)
                        if node is not None:
                            srgb = node.find("a:srgbClr", ns)
                            sys_clr = node.find("a:sysClr", ns)
                            if srgb is not None and srgb.attrib.get("val"):
                                colors[tag] = f"#{srgb.attrib['val'].upper()}"
                            elif sys_clr is not None and sys_clr.attrib.get("lastClr"):
                                colors[tag] = f"#{sys_clr.attrib['lastClr'].upper()}"
                font_scheme = root.find(".//a:fontScheme", ns)
                if font_scheme is not None:
                    for xpath in (".//a:majorFont/a:latin", ".//a:majorFont/a:cs", ".//a:minorFont/a:latin", ".//a:minorFont/a:cs"):
                        fnode = font_scheme.find(xpath, ns)
                        if fnode is not None:
                            tf = (fnode.attrib.get("typeface") or "").strip()
                            if tf and tf not in fonts:
                                fonts.append(tf)
    except Exception:
        pass

    primary = colors.get("accent1") or colors.get("dk2") or "#1E3A8A"
    secondary = colors.get("accent2") or blend_hex(primary, "#10B981", 0.35)
    accent = colors.get("accent3") or colors.get("accent4") or "#D97706"
    bg = colors.get("lt1") or "#F8FAFC"
    text = colors.get("dk1") or "#0F172A"
    cover_bg = colors.get("dk2") or blend_hex(primary, "#0F172A", 0.45)

    return {
        "name": "extracted",
        "label": "ثيم مستخرج من القالب",
        "primary": primary,
        "secondary": secondary,
        "accent": accent,
        "bg": bg,
        "surface": "#FFFFFF" if bg.upper() not in ("#000000", "#0F172A", "#0B1120") else "#1E293B",
        "text": text,
        "muted": blend_hex(text, bg, 0.45),
        "border": blend_hex(text, bg, 0.8),
        "cover_bg": cover_bg,
        "cover_text": "#FFFFFF",
        "font": fonts[0] if fonts else "Cairo",
        "fonts_detected": fonts,
        "raw_scheme": colors,
    }


# ==============================================================================
# 3. Semantic SVG Icons & Visual Diagrams
# ==============================================================================

SLIDE_FRAMES: Dict[str, str] = {
    "cover": "غلاف رئيسي",
    "bullets": "نقاط مع أيقونة دلالية",
    "left": "محتوى يسار + مشهد بصري يمين",
    "right": "محتوى يمين + مشهد بصري يسار",
    "cards": "بطاقات مقارنة / محاور",
    "stats": "مؤشرات وأرقام KPI",
    "steps": "مراحل وخطوات تنفيذية",
    "table": "جدول بيانات منظم",
    "quote": "اقتباس / رسالة رئيسية",
    "full": "مشهد كامل / ملخص ختامي",
}

_TOPIC_KEYWORDS: List[Tuple[str, List[str]]] = [
    ("analytics", ["تحليل", "نتائج", "إحصاء", "بيانات", "مؤشر", "نسبة", "KPI", "chart", "data", "analytics", "results"]),
    ("growth", ["نمو", "تطور", "تحسن", "ارتفاع", "إنجاز", "تميز", "تقدم", "growth", "progress", "success"]),
    ("education", ["تعليم", "طالب", "معلم", "مدرسة", "اختبار", "درس", "منهج", "أكاديمي", "تدريب", "education", "study", "school"]),
    ("tech", ["تقنية", "ذكاء", "AI", "برمجة", "نظام", "منصة", "تطبيق", "موقع", "سحابة", "software", "tech", "code", "digital"]),
    ("timeline", ["خطة", "جدول", "مرحلة", "زمني", "أسبوع", "شهر", "خطوة", "تنفيذ", "timeline", "roadmap", "plan", "steps"]),
    ("team", ["فريق", "شراكة", "مجتمع", "تعاون", "قيادة", "إدارة", "أعضاء", "team", "community", "leadership"]),
    ("goals", ["هدف", "أهداف", "رؤية", "رسالة", "استراتيجية", "مبادرة", "goal", "vision", "mission", "target"]),
    ("finance", ["ميزانية", "تكلفة", "مالي", "سعر", "استثمار", "عائد", "دفع", "finance", "budget", "cost", "revenue"]),
    ("security", ["أمان", "حماية", "خصوصية", "صلاحيات", "حوكمة", "مخاطر", "security", "privacy", "safety"]),
    ("warning", ["تحدي", "مشكلة", "عائق", "تنبيه", "فاقد", "فجوة", "challenge", "risk", "issue", "warning"]),
]

_ICON_PATHS: Dict[str, str] = {
    "analytics": '<path d="M4 20h16M6 16v-4m6 4V6m6 10v-7" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>',
    "growth": '<path d="M4 17l6-6 4 4 6-8M14 7h6v6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>',
    "education": '<path d="M12 4l9 5-9 5-9-5 9-5zm-5 7v5c0 1.5 2.2 3 5 3s5-1.5 5-3v-5" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
    "tech": '<rect x="6" y="6" width="12" height="12" rx="2" fill="none" stroke="currentColor" stroke-width="2"/><path d="M9 1v3m6-3v3M9 20v3m6-3v3M1 9h3m-3 6h3M20 9h3m-3 6h3" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    "timeline": '<circle cx="6" cy="12" r="2.2" fill="currentColor"/><circle cx="12" cy="12" r="2.2" fill="currentColor"/><circle cx="18" cy="12" r="2.2" fill="currentColor"/><path d="M8.2 12h1.6m4.4 0h1.6" stroke="currentColor" stroke-width="2"/>',
    "team": '<circle cx="9" cy="8" r="3" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="16.5" cy="9.5" r="2.3" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M3.5 19c.6-3.2 2.9-5 5.5-5s4.9 1.8 5.5 5M14.5 18.8c.5-2.2 2-3.5 4-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    "goals": '<circle cx="12" cy="12" r="8" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="12" r="4" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="12" r="1.4" fill="currentColor"/>',
    "finance": '<circle cx="12" cy="12" r="8.5" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 7v10m2.8-7.7c-.5-1-1.5-1.5-2.8-1.5-1.6 0-2.7.8-2.7 2s1.1 1.7 2.7 2.1c1.6.4 2.8 1 2.8 2.2s-1.2 2.1-2.8 2.1c-1.5 0-2.6-.6-3-1.7" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>',
    "security": '<path d="M12 3l7 3v5c0 4.5-3 8.3-7 10-4-1.7-7-5.5-7-10V6l7-3z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M9 12l2 2 4-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    "warning": '<path d="M12 4l9 16H3L12 4z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M12 10v4m0 3h.01" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>',
    "default": '<path d="M12 3l2.6 5.3L20.5 9l-4.2 4.1 1 5.8L12 16.2 6.7 19l1-5.8L3.5 9l5.9-.7L12 3z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
}


def classify_semantic_topic(text: str) -> str:
    low = (text or "").lower()
    best_topic = "default"
    best_score = 0
    for topic, keywords in _TOPIC_KEYWORDS:
        score = sum(1 for kw in keywords if kw.lower() in low)
        if score > best_score:
            best_score = score
            best_topic = topic
    return best_topic


def detect_visual_and_icon(title: str, body: str = "") -> Dict[str, str]:
    combined = f"{title} {body}"
    icon = classify_semantic_topic(combined)
    if re.search(r"\d+%|\d+\s*(ألف|مليون|طالب|معلم|ملف|يوم|ساعة)", combined):
        visual = "kpi"
    elif icon == "analytics":
        visual = "bars"
    elif icon == "timeline":
        visual = "steps"
    elif icon == "growth":
        visual = "trend"
    else:
        visual = "emblem"
    return {"icon": icon, "visual": visual}


def build_icon_svg(icon_name: str, color: str = "#10B981", size: int = 40) -> str:
    inner = _ICON_PATHS.get(icon_name, _ICON_PATHS["default"])
    safe_color = _clean_hex(color, "#10B981")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" style="color:{safe_color}">{inner}</svg>'
    )


def build_visual_svg(visual_type: str, primary: str, secondary: str, accent: str) -> str:
    p = _clean_hex(primary, "#065F46")
    s = _clean_hex(secondary, "#10B981")
    a = _clean_hex(accent, "#D97706")
    if visual_type == "bars":
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 280 180">'
            f'<rect width="280" height="180" rx="16" fill="{blend_hex(p, "#FFFFFF", 0.92)}"/>'
            f'<line x1="28" y1="145" x2="252" y2="145" stroke="{blend_hex(p, "#FFFFFF", 0.6)}" stroke-width="2"/>'
            f'<rect x="48" y="95" width="32" height="50" rx="6" fill="{s}"/>'
            f'<rect x="102" y="65" width="32" height="80" rx="6" fill="{p}"/>'
            f'<rect x="156" y="45" width="32" height="100" rx="6" fill="{a}"/>'
            f'<rect x="210" y="30" width="32" height="115" rx="6" fill="{p}"/>'
            f'</svg>'
        )
    if visual_type == "trend":
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 280 180">'
            f'<rect width="280" height="180" rx="16" fill="{blend_hex(p, "#FFFFFF", 0.92)}"/>'
            f'<polyline points="28,136 86,102 140,114 196,62 246,38" fill="none" stroke="{p}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<circle cx="86" cy="102" r="6" fill="{s}"/>'
            f'<circle cx="140" cy="114" r="6" fill="{a}"/>'
            f'<circle cx="196" cy="62" r="6" fill="{s}"/>'
            f'<circle cx="246" cy="38" r="8" fill="{a}"/>'
            f'</svg>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 280 180">'
        f'<rect width="280" height="180" rx="16" fill="{blend_hex(p, "#FFFFFF", 0.92)}"/>'
        f'<circle cx="140" cy="90" r="56" fill="{blend_hex(s, "#FFFFFF", 0.7)}"/>'
        f'<circle cx="140" cy="90" r="34" fill="{p}"/>'
        f'<circle cx="198" cy="52" r="14" fill="{a}" opacity="0.85"/>'
        f'</svg>'
    )


def _draw_pillow_visual_card(visual_type: str, theme: Dict[str, str], width: int = 560, height: int = 380) -> io.BytesIO:
    """Render a crisp visual illustration PNG via Pillow for embedding in exported `.pptx` slides."""
    bg_hex = blend_hex(theme["primary"], theme["bg"], 0.88)
    img = Image.new("RGBA", (width, height), bg_hex)
    draw = ImageDraw.Draw(img)
    p = theme["primary"]
    s = theme["secondary"]
    a = theme["accent"]

    # Outer frame
    draw.rounded_rectangle([8, 8, width - 8, height - 8], radius=24, outline=theme["border"], width=2)

    if visual_type == "bars":
        base_y = height - 60
        draw.line([(50, base_y), (width - 50, base_y)], fill=theme["muted"], width=3)
        bars = [(0.38, s), (0.64, p), (0.78, a), (0.90, p)]
        bw = 66
        gap = 38
        sx = 78
        for idx, (ratio, col) in enumerate(bars):
            bh = int((height - 130) * ratio)
            x1 = sx + idx * (bw + gap)
            draw.rounded_rectangle([x1, base_y - bh, x1 + bw, base_y], radius=10, fill=col)
    elif visual_type == "trend":
        pts = [(64, height - 82), (168, height - 150), (275, height - 122), (382, height - 220), (492, height - 275)]
        draw.line(pts, fill=p, width=8, joint="curve")
        for i, (px, py) in enumerate(pts):
            col = a if i == len(pts) - 1 else s
            rad = 14 if i == len(pts) - 1 else 10
            draw.ellipse([px - rad, py - rad, px + rad, py + rad], fill=col, outline="#FFFFFF", width=3)
    elif visual_type == "steps":
        cy = height // 2
        draw.line([(90, cy), (width - 90, cy)], fill=theme["border"], width=6)
        for i, col in enumerate((p, s, a, p)):
            cx = 90 + i * ((width - 180) // 3)
            draw.ellipse([cx - 32, cy - 32, cx + 32, cy + 32], fill=col, outline="#FFFFFF", width=4)
            fnt = _load_font(26, bold=True)
            lbl = str(i + 1)
            bbox = draw.textbbox((0, 0), lbl, font=fnt)
            draw.text((cx - (bbox[2] - bbox[0]) / 2, cy - (bbox[3] - bbox[1]) / 2 - 4), lbl, fill="#FFFFFF", font=fnt)
    else:
        cx, cy = width // 2, height // 2
        draw.ellipse([cx - 115, cy - 115, cx + 115, cy + 115], fill=blend_hex(s, bg_hex, 0.55))
        draw.ellipse([cx - 72, cy - 72, cx + 72, cy + 72], fill=p)
        draw.ellipse([cx + 76, cy - 112, cx + 118, cy - 70], fill=a)
        draw.ellipse([cx - 126, cy + 64, cx - 96, cy + 94], fill=s)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


# ==============================================================================
# 4. SlideForge Deck Engine
# ==============================================================================

def get_sample_deck() -> Dict[str, Any]:
    return {
        "title": "خطة التميز الرقمي 2027 — Digital Excellence Plan",
        "subtitle": "نموذج عرض تفاعلي ثنائي اللغة (عربي / English) مع مؤشرات KPI وبطاقات وجداول",
        "author": "مركز سرعة إنجاز للخدمات التعليمية والأكاديمية",
        "theme": dict(PRESET_THEMES["emerald"]),
        "slides": [
            {
                "layout": "cover",
                "title": "خطة التميز الرقمي 2027",
                "subtitle": "منظومة متكاملة لإدارة الجودة وتحليل الأداء — Quality & Analytics Studio",
                "badge": "إصدار احترافي • Pro Edition",
                "notes": "شريحة الغلاف الرئيسية — يمكن تعديل العنوان والثيم بحرية.",
            },
            {
                "layout": "stats",
                "title": "أبرز مؤشرات الأداء (KPI Summary)",
                "icon": "analytics",
                "stats": [
                    {"label": "نسبة رضا العملاء", "value": "98%"},
                    {"label": "معدل سرعة الإنجاز", "value": "24h"},
                    {"label": "المشاريع المنجزة", "value": "1,450+"},
                    {"label": "دقة المخرجات", "value": "99.2%"},
                ],
                "bullets": [
                    "ارتفاع ملحوظ في كفاءة الإنجاز عبر أتمتة التقارير باستخدام AI & Python.",
                    "تحقيق معايير الجودة في جميع ملفات الإنجاز والسجلات المدرسية.",
                ],
                "notes": "استعرض الأرقام الأربعة باختصار ثم اشرح أثر التحول الرقمي.",
            },
            {
                "layout": "left",
                "title": "الخدمات الأساسية وحلول النصوص المختلطة (RTL/LTR)",
                "icon": "tech",
                "visual": "bars",
                "bullets": [
                    "معالجة ذكية للنصوص المختلطة مثل: PowerPoint (.pptx) و Excel (.xlsx) و PDF.",
                    "توليد أيقونات ومشاهد دلالية تلقائياً حسب محتوى كل شريحة.",
                    "إخراج احترافي متوافق مع خطوط Cairo و Arial في Windows و Mac.",
                    "إمكانية التصدير المباشر بصيغة .pptx قابلة للتعديل أو PDF للطباعة.",
                ],
                "notes": "اشرح كيف يحافظ محرك Bidi على ترتيب الكلمات الإنجليزية داخل الجملة العربية.",
            },
            {
                "layout": "steps",
                "title": "خارطة طريق التنفيذ (Roadmap)",
                "icon": "timeline",
                "cards": [
                    {"title": "المرحلة 1", "body": "جمع البيانات والمرفقات وتحليل المتطلبات الأولية."},
                    {"title": "المرحلة 2", "body": "تنظيم المحتوى وبناء هيكل الشرائح والهوية البصرية."},
                    {"title": "المرحلة 3", "body": "إضافة الجداول والرسوم البيانية ومراجعة الجودة."},
                    {"title": "المرحلة 4", "body": "التصدير النهائي (PPTX / PDF) والتسليم المباشر."},
                ],
                "notes": "عرض الخطوات الأربع بتسلسل واضح مع توضيح مدة كل مرحلة.",
            },
            {
                "layout": "table",
                "title": "مقارنة خطط التنفيذ (Plan Matrix)",
                "icon": "finance",
                "table": {
                    "headers": ["الخدمة / Module", "المدة", "الصيغ المدعومة", "الحالة"],
                    "rows": [
                        ["ملفات الإنجاز الرقمية", "24 ساعة", "PDF / DOCX / PPTX", "جاهز"],
                        ["تحليل النتائج ومهاراتي", "12 ساعة", "XLSX / Charts", "جاهز"],
                        ["تصميم العروض الذكية", "24 ساعة", "PPTX / PDF", "نشط"],
                    ],
                },
                "notes": "جدول مقارنة سريع يوضح الصيغ والمدد الزمنية.",
            },
            {
                "layout": "quote",
                "title": "رسالة ختامية",
                "icon": "goals",
                "quote": "الجودة ليست خطوة إضافية في نهاية العمل، بل هي المنهج الذي يبدأ من أول فكرة حتى لحظة التسليم.",
                "bullets": ["التواصل المباشر عبر الواتساب • إمكانية التعديل بعد التسليم"],
                "notes": "اختم العرض بتأكيد التزام الجودة وفتح باب الأسئلة.",
            },
        ],
    }


def convert_text_to_slideforge_deck(
    raw_text: str,
    title: str = "",
    theme_name: str = "emerald",
) -> Dict[str, Any]:
    """Convert raw text / Markdown outline into a clean SlideForge JSON deck deterministically."""
    text = (raw_text or "").strip()
    if not text:
        return get_sample_deck()

    theme = palette_for_name(theme_name)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    deck_title = title.strip() if title else ""
    slides: List[Dict[str, Any]] = []

    current: Optional[Dict[str, Any]] = None

    def flush():
        nonlocal current
        if not current:
            return
        meta = detect_visual_and_icon(current.get("title", ""), " ".join(current.get("bullets", [])))
        current.setdefault("icon", meta["icon"])
        current.setdefault("visual", meta["visual"])
        if not current.get("layout"):
            bcount = len(current.get("bullets", []))
            if current.get("stats"):
                current["layout"] = "stats"
            elif current.get("table"):
                current["layout"] = "table"
            elif bcount >= 4 and len(slides) % 2 == 1:
                current["layout"] = "left"
            elif bcount == 4 and meta["icon"] == "timeline":
                current["layout"] = "steps"
            elif bcount in (3, 4) and len(slides) % 3 == 2:
                current["layout"] = "cards"
            else:
                current["layout"] = "bullets"
        slides.append(current)
        current = None

    for ln in lines:
        heading_match = re.match(r"^(#{1,3}\s+|شريحة\s*\d+[:\-–]?\s*|Slide\s*\d+[:\-–]?\s*)(.+)$", ln, re.I)
        bullet_match = re.match(r"^([-*•·▪︎]|\d+[.)])\s+(.+)$", ln)
        if heading_match:
            flush()
            htitle = heading_match.group(2).strip()
            if not deck_title:
                deck_title = htitle
            else:
                current = {"title": htitle, "bullets": [], "notes": ""}
        elif bullet_match:
            if current is None:
                current = {"title": deck_title or "محور رئيسي", "bullets": [], "notes": ""}
            current["bullets"].append(bullet_match.group(2).strip())
        elif "|" in ln and ln.count("|") >= 2:
            parts = [c.strip() for c in ln.strip("|").split("|")]
            if all(re.fullmatch(r"[:\- ]+", p) for p in parts):
                continue
            if current is None:
                current = {"title": "بيانات مجدولة", "bullets": [], "notes": ""}
            if "table" not in current:
                current["table"] = {"headers": parts, "rows": []}
                current["layout"] = "table"
            else:
                current["table"]["rows"].append(parts)
        else:
            if current is None:
                if not deck_title and len(ln) <= 90:
                    deck_title = ln
                else:
                    current = {"title": deck_title or "نظرة عامة", "bullets": [ln], "notes": ""}
            elif len(current["bullets"]) < 6:
                current["bullets"].append(ln)
            else:
                flush()
                current = {"title": ln[:70], "bullets": [ln], "notes": ""}

    flush()

    if not deck_title:
        deck_title = "عرض تقديمي ذكي"

    if not slides:
        slides = [
            {
                "layout": "bullets",
                "title": "أبرز النقاط",
                "bullets": [ln[:180] for ln in lines[:6]],
                "icon": classify_semantic_topic(text),
                "visual": "emblem",
                "notes": "",
            }
        ]

    # Prepend cover slide if first slide isn't cover
    if slides[0].get("layout") != "cover":
        slides.insert(
            0,
            {
                "layout": "cover",
                "title": deck_title,
                "subtitle": f"{len(slides)} شرائح منظمة — تم البناء عبر SlideForge Studio",
                "badge": "SlideForge • شرائح",
                "notes": "",
            },
        )

    return {
        "title": deck_title,
        "subtitle": f"عرض مكوّن من {len(slides)} شرائح",
        "author": "SlideForge Studio",
        "theme": theme,
        "slides": slides[:MAX_SLIDES],
    }


def _set_slide_bg(slide, hex_color: str) -> None:
    bg = slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(hex_color)


def export_slideforge_pptx(deck: Dict[str, Any], output_path: Path) -> Path:
    """Export a SlideForge JSON deck into a styled 16:9 `.pptx` with bidi mixed text & visuals."""
    if not isinstance(deck, dict):
        raise ValueError("صيغة العرض JSON غير صالحة")
    slides_data = deck.get("slides") or []
    if not isinstance(slides_data, list) or not slides_data:
        raise ValueError("العرض لا يحتوي على أي شرائح")

    theme = normalize_custom_theme(deck.get("theme"), str((deck.get("theme") or {}).get("name") or "emerald"))
    font_name = theme["font"] or "Cairo"

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    for idx, sdata in enumerate(slides_data[:MAX_SLIDES], start=1):
        if not isinstance(sdata, dict):
            continue
        layout = str(sdata.get("layout") or "bullets").lower()
        title = str(sdata.get("title") or f"شريحة {idx}").strip()
        subtitle = str(sdata.get("subtitle") or "").strip()
        bullets = [str(b).strip() for b in (sdata.get("bullets") or []) if str(b).strip()]
        notes_text = str(sdata.get("notes") or "").strip()
        rtl = is_rtl_text(title + " " + " ".join(bullets[:2]))

        slide = prs.slides.add_slide(blank)

        if layout == "cover":
            _set_slide_bg(slide, theme["cover_bg"])
            # Accent side bar & geometric circles
            bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(0.28), Inches(7.5))
            bar.fill.solid()
            bar.fill.fore_color.rgb = _rgb(theme["accent"])
            bar.line.fill.background()

            circ = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(-1.2), Inches(-1.2), Inches(4.5), Inches(4.5))
            circ.fill.solid()
            circ.fill.fore_color.rgb = _rgb(blend_hex(theme["secondary"], theme["cover_bg"], 0.65))
            circ.line.fill.background()

            badge = str(sdata.get("badge") or deck.get("author") or "SlideForge • شرائح")
            bt = slide.shapes.add_textbox(Inches(1.1), Inches(1.55), Inches(11.1), Inches(0.55))
            apply_bidi_runs(bt.text_frame.paragraphs[0], badge, font_name, 14, theme["accent"], bold=True, align=PP_ALIGN.RIGHT if rtl else PP_ALIGN.LEFT)

            tb = slide.shapes.add_textbox(Inches(1.1), Inches(2.25), Inches(11.1), Inches(1.8))
            tb.text_frame.word_wrap = True
            apply_bidi_runs(tb.text_frame.paragraphs[0], title, font_name, 40, theme["cover_text"], bold=True, align=PP_ALIGN.RIGHT if rtl else PP_ALIGN.LEFT)

            sub = subtitle or str(deck.get("subtitle") or "")
            if sub:
                sb = slide.shapes.add_textbox(Inches(1.1), Inches(4.3), Inches(11.1), Inches(1.2))
                sb.text_frame.word_wrap = True
                apply_bidi_runs(sb.text_frame.paragraphs[0], sub, font_name, 20, blend_hex(theme["cover_text"], theme["cover_bg"], 0.25), align=PP_ALIGN.RIGHT if rtl else PP_ALIGN.LEFT)

            line_bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(9.7 if rtl else 1.1), Inches(5.85), Inches(2.5), Inches(0.08))
            line_bar.fill.solid()
            line_bar.fill.fore_color.rgb = _rgb(theme["secondary"])
            line_bar.line.fill.background()
        else:
            _set_slide_bg(slide, theme["bg"])
            # Top header bar
            top_bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(0.14))
            top_bar.fill.solid()
            top_bar.fill.fore_color.rgb = _rgb(theme["primary"])
            top_bar.line.fill.background()

            # Title box
            title_box = slide.shapes.add_textbox(Inches(0.8), Inches(0.45), Inches(11.7), Inches(0.85))
            title_box.text_frame.word_wrap = True
            apply_bidi_runs(title_box.text_frame.paragraphs[0], title, font_name, 26, theme["primary"], bold=True, align=PP_ALIGN.RIGHT if rtl else PP_ALIGN.LEFT)

            sep = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.8), Inches(1.32), Inches(11.7), Inches(0.03))
            sep.fill.solid()
            sep.fill.fore_color.rgb = _rgb(theme["border"])
            sep.line.fill.background()

            if layout == "stats" and isinstance(sdata.get("stats"), list) and sdata["stats"]:
                stats = sdata["stats"][:4]
                n = len(stats)
                card_w = (11.7 - 0.35 * (n - 1)) / n
                for i, st in enumerate(stats):
                    x = Inches(0.8 + i * (card_w + 0.35))
                    card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, Inches(1.85), Inches(card_w), Inches(2.2))
                    card.fill.solid()
                    card.fill.fore_color.rgb = _rgb(theme["surface"])
                    card.line.color.rgb = _rgb(theme["border"])

                    accent_strip = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, Inches(1.85), Inches(card_w), Inches(0.1))
                    accent_strip.fill.solid()
                    accent_strip.fill.fore_color.rgb = _rgb(theme["secondary"] if i % 2 == 0 else theme["accent"])
                    accent_strip.line.fill.background()

                    val_tb = slide.shapes.add_textbox(x + Inches(0.15), Inches(2.25), Inches(card_w - 0.3), Inches(0.9))
                    apply_bidi_runs(val_tb.text_frame.paragraphs[0], str(st.get("value", "")), font_name, 34, theme["primary"], bold=True, align=PP_ALIGN.CENTER, force_rtl=False)

                    lbl_tb = slide.shapes.add_textbox(x + Inches(0.15), Inches(3.15), Inches(card_w - 0.3), Inches(0.7))
                    lbl_tb.text_frame.word_wrap = True
                    apply_bidi_runs(lbl_tb.text_frame.paragraphs[0], str(st.get("label", "")), font_name, 14, theme["muted"], bold=True, align=PP_ALIGN.CENTER)

                if bullets:
                    bb = slide.shapes.add_textbox(Inches(0.8), Inches(4.5), Inches(11.7), Inches(2.2))
                    bb.text_frame.word_wrap = True
                    for bi, b in enumerate(bullets[:4]):
                        p = bb.text_frame.paragraphs[0] if bi == 0 else bb.text_frame.add_paragraph()
                        p.space_after = Pt(10)
                        apply_bidi_runs(p, f"• {b}", font_name, 16, theme["text"], force_rtl=rtl)

            elif layout in ("cards", "steps") and isinstance(sdata.get("cards"), list) and sdata["cards"]:
                cards = sdata["cards"][:4]
                n = len(cards)
                card_w = (11.7 - 0.3 * (n - 1)) / n
                for i, c in enumerate(cards):
                    x = Inches(0.8 + i * (card_w + 0.3))
                    rect = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, Inches(2.0), Inches(card_w), Inches(3.9))
                    rect.fill.solid()
                    rect.fill.fore_color.rgb = _rgb(theme["surface"])
                    rect.line.color.rgb = _rgb(theme["border"])

                    badge_c = slide.shapes.add_shape(MSO_SHAPE.OVAL, x + Inches(card_w / 2 - 0.36), Inches(2.25), Inches(0.72), Inches(0.72))
                    badge_c.fill.solid()
                    badge_c.fill.fore_color.rgb = _rgb(theme["primary"] if i % 2 == 0 else theme["secondary"])
                    badge_c.line.fill.background()
                    apply_bidi_runs(badge_c.text_frame.paragraphs[0], str(i + 1), font_name, 20, "#FFFFFF", bold=True, align=PP_ALIGN.CENTER, force_rtl=False)

                    ct = slide.shapes.add_textbox(x + Inches(0.2), Inches(3.15), Inches(card_w - 0.4), Inches(0.65))
                    ct.text_frame.word_wrap = True
                    apply_bidi_runs(ct.text_frame.paragraphs[0], str(c.get("title", "")), font_name, 17, theme["primary"], bold=True, align=PP_ALIGN.CENTER)

                    cb = slide.shapes.add_textbox(x + Inches(0.2), Inches(3.9), Inches(card_w - 0.4), Inches(1.8))
                    cb.text_frame.word_wrap = True
                    apply_bidi_runs(cb.text_frame.paragraphs[0], str(c.get("body", "")), font_name, 13, theme["text"], align=PP_ALIGN.CENTER)

            elif layout == "table" and isinstance(sdata.get("table"), dict):
                tbl_data = sdata["table"]
                headers = [str(h) for h in (tbl_data.get("headers") or [])]
                rows = [r for r in (tbl_data.get("rows") or []) if isinstance(r, list)]
                cols_count = max(len(headers), max((len(r) for r in rows), default=0))
                if cols_count > 0:
                    total_rows = 1 + len(rows[:12])
                    shape = slide.shapes.add_table(total_rows, cols_count, Inches(0.8), Inches(1.85), Inches(11.7), Inches(min(4.8, 0.62 * total_rows)))
                    table = shape.table
                    for ci in range(cols_count):
                        cell = table.cell(0, ci)
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = _rgb(theme["primary"])
                        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                        htxt = headers[ci] if ci < len(headers) else ""
                        apply_bidi_runs(cell.text_frame.paragraphs[0], htxt, font_name, 14, "#FFFFFF", bold=True, align=PP_ALIGN.CENTER)
                    for ri, rdata in enumerate(rows[:12], start=1):
                        bg_row = theme["surface"] if ri % 2 == 1 else blend_hex(theme["primary"], theme["bg"], 0.92)
                        for ci in range(cols_count):
                            cell = table.cell(ri, ci)
                            cell.fill.solid()
                            cell.fill.fore_color.rgb = _rgb(bg_row)
                            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                            val = str(rdata[ci]) if ci < len(rdata) else ""
                            apply_bidi_runs(cell.text_frame.paragraphs[0], val, font_name, 13, theme["text"], align=PP_ALIGN.CENTER)

            elif layout == "quote":
                q_card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(1.2), Inches(2.0), Inches(10.9), Inches(3.2))
                q_card.fill.solid()
                q_card.fill.fore_color.rgb = _rgb(theme["surface"])
                q_card.line.color.rgb = _rgb(theme["accent"])
                q_card.line.width = Pt(2)
                qt = slide.shapes.add_textbox(Inches(1.7), Inches(2.5), Inches(9.9), Inches(2.2))
                qt.text_frame.word_wrap = True
                qtext = str(sdata.get("quote") or (bullets[0] if bullets else title))
                apply_bidi_runs(qt.text_frame.paragraphs[0], f"« {qtext} »", font_name, 24, theme["primary"], bold=True, align=PP_ALIGN.CENTER)
                if bullets and sdata.get("quote"):
                    sb = slide.shapes.add_textbox(Inches(1.2), Inches(5.55), Inches(10.9), Inches(0.8))
                    apply_bidi_runs(sb.text_frame.paragraphs[0], " • ".join(bullets[:2]), font_name, 14, theme["muted"], align=PP_ALIGN.CENTER)

            elif layout in ("left", "right"):
                visual_type = str(sdata.get("visual") or detect_visual_and_icon(title, " ".join(bullets))["visual"])
                img_buf = _draw_pillow_visual_card(visual_type, theme)
                if layout == "left":
                    text_x, img_x = Inches(0.8), Inches(7.2)
                else:
                    img_x, text_x = Inches(0.8), Inches(6.1)
                slide.shapes.add_picture(img_buf, img_x, Inches(1.95), width=Inches(5.3))
                tb = slide.shapes.add_textbox(text_x, Inches(1.95), Inches(6.0), Inches(4.5))
                tb.text_frame.word_wrap = True
                for bi, b in enumerate(bullets[:7]):
                    p = tb.text_frame.paragraphs[0] if bi == 0 else tb.text_frame.add_paragraph()
                    p.space_after = Pt(14)
                    apply_bidi_runs(p, f"●  {b}", font_name, 17, theme["text"], force_rtl=rtl)

            else:
                card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.8), Inches(1.75), Inches(11.7), Inches(4.85))
                card.fill.solid()
                card.fill.fore_color.rgb = _rgb(theme["surface"])
                card.line.color.rgb = _rgb(theme["border"])
                tb = slide.shapes.add_textbox(Inches(1.2), Inches(2.15), Inches(10.9), Inches(4.15))
                tb.text_frame.word_wrap = True
                if not bullets and subtitle:
                    bullets = [subtitle]
                for bi, b in enumerate(bullets[:8]):
                    p = tb.text_frame.paragraphs[0] if bi == 0 else tb.text_frame.add_paragraph()
                    p.space_after = Pt(14)
                    apply_bidi_runs(p, f"◆  {b}", font_name, 18, theme["text"], force_rtl=rtl)

            # Footer
            ft = slide.shapes.add_textbox(Inches(0.8), Inches(6.95), Inches(11.7), Inches(0.38))
            apply_bidi_runs(
                ft.text_frame.paragraphs[0],
                f"{deck.get('title', 'SlideForge')}  |  {idx} / {min(len(slides_data), MAX_SLIDES)}",
                font_name,
                10,
                theme["muted"],
                align=PP_ALIGN.CENTER,
            )

        if notes_text:
            slide.notes_slide.notes_text_frame.text = notes_text

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
    return output_path


# ==============================================================================
# 5. Interactive PPTX Viewer / Inspector
# ==============================================================================

def _hex_from_color_format(color_obj) -> Optional[str]:
    try:
        if color_obj is not None and color_obj.type is not None and color_obj.rgb is not None:
            return f"#{str(color_obj.rgb).upper()}"
    except Exception:
        pass
    return None


def inspect_pptx_file(pptx_path: Path, include_images: bool = True) -> Dict[str, Any]:
    """Return structured visual preview data for every slide of a `.pptx` file."""
    prs = Presentation(str(pptx_path))
    sw = float(prs.slide_width or Inches(13.333))
    sh = float(prs.slide_height or Inches(7.5))
    theme = extract_pptx_theme(pptx_path)

    slides_out: List[Dict[str, Any]] = []
    total_words = 0
    total_images = 0
    total_tables = 0
    mixed_count = 0

    for idx, slide in enumerate(prs.slides, start=1):
        bg_hex = None
        try:
            if slide.background.fill.type is not None:
                bg_hex = _hex_from_color_format(slide.background.fill.fore_color)
        except Exception:
            bg_hex = None

        elements: List[Dict[str, Any]] = []
        slide_title = ""
        slide_words = 0
        slide_mixed = False

        for shape in slide.shapes:
            x_pct = round(max(0.0, min(100.0, float(shape.left or 0) / sw * 100.0)), 2)
            y_pct = round(max(0.0, min(100.0, float(shape.top or 0) / sh * 100.0)), 2)
            w_pct = round(max(1.0, min(100.0, float(shape.width or 0) / sw * 100.0)), 2)
            h_pct = round(max(1.0, min(100.0, float(shape.height or 0) / sh * 100.0)), 2)

            if shape.has_table:
                total_tables += 1
                tbl = shape.table
                rows = []
                for r in tbl.rows:
                    row_vals = [c.text.strip() for c in r.cells]
                    slide_words += sum(len(v.split()) for v in row_vals)
                    rows.append(row_vals)
                elements.append({
                    "kind": "table",
                    "x": x_pct, "y": y_pct, "w": w_pct, "h": h_pct,
                    "rows": rows[:15],
                })
                continue

            if shape.shape_type == 13:  # PICTURE
                total_images += 1
                el: Dict[str, Any] = {"kind": "image", "x": x_pct, "y": y_pct, "w": w_pct, "h": h_pct}
                if include_images and total_images <= 24:
                    try:
                        blob = shape.image.blob
                        if len(blob) <= 600_000:
                            ctype = shape.image.content_type or "image/png"
                            el["data_uri"] = f"data:{ctype};base64,{base64.b64encode(blob).decode('ascii')}"
                    except Exception:
                        pass
                elements.append(el)
                continue

            fill_hex = None
            try:
                if shape.fill and shape.fill.type is not None:
                    fill_hex = _hex_from_color_format(shape.fill.fore_color)
            except Exception:
                fill_hex = None

            if shape.has_text_frame:
                txt = (shape.text_frame.text or "").strip()
                if txt:
                    if not slide_title and y_pct < 30:
                        slide_title = txt.splitlines()[0][:120]
                    slide_words += len(txt.split())
                    if has_mixed_direction(txt):
                        slide_mixed = True
                    txt_color = None
                    font_size = None
                    bold = False
                    try:
                        first_p = shape.text_frame.paragraphs[0]
                        if first_p.runs:
                            fr = first_p.runs[0]
                            txt_color = _hex_from_color_format(fr.font.color)
                            font_size = round(fr.font.size.pt, 1) if fr.font.size else None
                            bold = bool(fr.font.bold)
                    except Exception:
                        pass
                    elements.append({
                        "kind": "text",
                        "x": x_pct, "y": y_pct, "w": w_pct, "h": h_pct,
                        "text": txt[:800],
                        "rtl": is_rtl_text(txt),
                        "mixed": has_mixed_direction(txt),
                        "color": txt_color or theme["text"],
                        "fill": fill_hex,
                        "font_size": font_size,
                        "bold": bold,
                    })
                elif fill_hex:
                    elements.append({
                        "kind": "shape",
                        "x": x_pct, "y": y_pct, "w": w_pct, "h": h_pct,
                        "fill": fill_hex,
                    })
            elif fill_hex:
                elements.append({
                    "kind": "shape",
                    "x": x_pct, "y": y_pct, "w": w_pct, "h": h_pct,
                    "fill": fill_hex,
                })

        notes = ""
        try:
            if slide.has_notes_slide:
                notes = (slide.notes_slide.notes_text_frame.text or "").strip()
        except Exception:
            notes = ""

        total_words += slide_words
        if slide_mixed:
            mixed_count += 1

        slides_out.append({
            "index": idx,
            "title": slide_title or f"شريحة {idx}",
            "layout_name": slide.slide_layout.name if slide.slide_layout else "",
            "bg": bg_hex or theme["bg"],
            "word_count": slide_words,
            "has_mixed_bidi": slide_mixed,
            "notes": notes,
            "elements": elements,
        })

    return {
        "slide_count": len(slides_out),
        "width_inches": round(sw / 914400.0, 2),
        "height_inches": round(sh / 914400.0, 2),
        "aspect_ratio": round(sw / sh, 3),
        "total_words": total_words,
        "total_images": total_images,
        "total_tables": total_tables,
        "mixed_bidi_slides": mixed_count,
        "theme": theme,
        "slides": slides_out,
    }


# ==============================================================================
# 6. Custom `.pptx` Template Manager & Preview Renderer
# ==============================================================================

def _render_slide_preview_png(slide_info: Dict[str, Any], theme: Dict[str, Any], out_path: Path, size: Tuple[int, int] = (640, 360)) -> None:
    """Geometry-accurate Pillow preview renderer for `.pptx` slides (works without LibreOffice)."""
    w, h = size
    bg = _clean_hex(slide_info.get("bg") or theme.get("bg"), "#F8FAFC")
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    for el in slide_info.get("elements", []):
        x1 = int(el["x"] / 100.0 * w)
        y1 = int(el["y"] / 100.0 * h)
        x2 = int((el["x"] + el["w"]) / 100.0 * w)
        y2 = int((el["y"] + el["h"]) / 100.0 * h)
        if x2 <= x1:
            x2 = x1 + 4
        if y2 <= y1:
            y2 = y1 + 4

        kind = el.get("kind")
        if kind == "shape":
            draw.rectangle([x1, y1, x2, y2], fill=_clean_hex(el.get("fill"), theme.get("primary", "#1E3A8A")))
        elif kind == "image":
            drawn = False
            uri = el.get("data_uri")
            if uri and "," in uri:
                try:
                    raw = base64.b64decode(uri.split(",", 1)[1])
                    pic = Image.open(io.BytesIO(raw)).convert("RGB").resize((max(4, x2 - x1), max(4, y2 - y1)))
                    img.paste(pic, (x1, y1))
                    drawn = True
                except Exception:
                    drawn = False
            if not drawn:
                draw.rectangle([x1, y1, x2, y2], fill="#E2E8F0", outline="#94A3B8")
        elif kind == "table":
            draw.rectangle([x1, y1, x2, y2], fill="#FFFFFF", outline=theme.get("border", "#CBD5E1"), width=1)
            rows = el.get("rows") or []
            if rows:
                rh = max(12, (y2 - y1) // max(1, len(rows)))
                draw.rectangle([x1, y1, x2, min(y2, y1 + rh)], fill=theme.get("primary", "#1E3A8A"))
                for ri in range(1, len(rows)):
                    ry = y1 + ri * rh
                    if ry < y2:
                        draw.line([(x1, ry), (x2, ry)], fill="#CBD5E1", width=1)
        elif kind == "text":
            if el.get("fill"):
                draw.rectangle([x1, y1, x2, y2], fill=_clean_hex(el["fill"], "#FFFFFF"))
            txt = (el.get("text") or "").strip().replace("\n", " ")[:70]
            if txt:
                fsize = max(10, min(22, int((el.get("font_size") or 14) * 0.65)))
                fnt = _load_font(fsize, bold=bool(el.get("bold")))
                tcol = _clean_hex(el.get("color"), "#0F172A")
                shaped = _shape_ar(txt)
                draw.text((x1 + 4, y1 + 2), shaped, fill=tcol, font=fnt)

    draw.rectangle([0, 0, w - 1, h - 1], outline="#CBD5E1", width=1)
    img.save(str(out_path), format="PNG")


def _try_libreoffice_to_pdf(src_path: Path, out_dir: Path) -> Optional[Path]:
    soffice = shutil.which("libreoffice") or shutil.which("soffice")
    if not soffice:
        return None
    try:
        subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(src_path)],
            check=True,
            timeout=90,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        pdf_candidate = out_dir / f"{src_path.stem}.pdf"
        if pdf_candidate.exists() and pdf_candidate.stat().st_size > 0:
            return pdf_candidate
    except Exception:
        return None
    return None


def _try_gs_pdf_to_pngs(pdf_path: Path, out_dir: Path, dpi: int = 130, max_pages: int = 40) -> List[Path]:
    gs = shutil.which("gs")
    if not gs:
        return []
    pattern = str(out_dir / "page_%03d.png")
    try:
        subprocess.run(
            [
                gs, "-dNOPAUSE", "-dBATCH", "-dSAFER",
                "-sDEVICE=png16m", f"-r{dpi}",
                f"-dFirstPage=1", f"-dLastPage={max_pages}",
                f"-sOutputFile={pattern}",
                str(pdf_path),
            ],
            check=True,
            timeout=120,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return sorted(out_dir.glob("page_*.png"))
    except Exception:
        return []


def save_uploaded_template(file_bytes: bytes, original_name: str, label: str = "") -> Dict[str, Any]:
    """Validate, persist, inspect, and generate slide preview thumbnails for an uploaded `.pptx` template."""
    if not file_bytes:
        raise ValueError("الملف فارغ")
    if len(file_bytes) > MAX_PPTX_UPLOAD_BYTES:
        raise ValueError("حجم ملف القالب يتجاوز الحد المسموح (35 ميجابايت)")
    if not original_name.lower().endswith(".pptx"):
        raise ValueError("يُسمح برفع ملفات PowerPoint بصيغة .pptx فقط")
    if not zipfile.is_zipfile(io.BytesIO(file_bytes)):
        raise ValueError("ملف .pptx تالف أو غير صالح")

    tid = f"tpl_{uuid.uuid4().hex[:12]}"
    tdir = TEMPLATES_STORE_DIR / tid
    thumbs_dir = tdir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    pptx_path = tdir / "template.pptx"
    pptx_path.write_bytes(file_bytes)

    info = inspect_pptx_file(pptx_path, include_images=True)
    theme = info["theme"]

    # Try LibreOffice + Ghostscript first, fall back to geometry-accurate Pillow previews
    thumb_files: List[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        pdf_p = _try_libreoffice_to_pdf(pptx_path, Path(tmp))
        if pdf_p:
            rendered = _try_gs_pdf_to_pngs(pdf_p, Path(tmp), dpi=96, max_pages=12)
            for idx, rp in enumerate(rendered, start=1):
                dst = thumbs_dir / f"slide_{idx}.png"
                shutil.copy2(rp, dst)
                thumb_files.append(f"/api/pptx/uploaded_templates/{tid}/thumb/{idx}")

    if not thumb_files:
        for sinfo in info["slides"][:12]:
            idx = sinfo["index"]
            dst = thumbs_dir / f"slide_{idx}.png"
            _render_slide_preview_png(sinfo, theme, dst)
            thumb_files.append(f"/api/pptx/uploaded_templates/{tid}/thumb/{idx}")

    meta = {
        "id": tid,
        "label": (label or Path(original_name).stem).strip()[:80],
        "filename": Path(original_name).name[:120],
        "size_bytes": len(file_bytes),
        "slide_count": info["slide_count"],
        "theme": theme,
        "thumbs": thumb_files,
        "width_inches": info["width_inches"],
        "height_inches": info["height_inches"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    (tdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def list_uploaded_templates() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if not TEMPLATES_STORE_DIR.exists():
        return items
    for sub in sorted(TEMPLATES_STORE_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        meta_path = sub / "meta.json"
        if sub.is_dir() and meta_path.exists():
            try:
                items.append(json.loads(meta_path.read_text(encoding="utf-8")))
            except Exception:
                continue
    return items


def delete_uploaded_template(tid: str) -> bool:
    if not SAFE_ID_RE.match(tid or ""):
        return False
    target = (TEMPLATES_STORE_DIR / tid).resolve()
    if TEMPLATES_STORE_DIR.resolve() not in target.parents or not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True


def get_template_thumb_path(tid: str, page: int) -> Optional[Path]:
    if not SAFE_ID_RE.match(tid or "") or page < 1 or page > 100:
        return None
    p = (TEMPLATES_STORE_DIR / tid / "thumbs" / f"slide_{page}.png").resolve()
    if TEMPLATES_STORE_DIR.resolve() in p.parents and p.exists():
        return p
    return None


def apply_uploaded_template(tid: str, deck: Dict[str, Any], output_path: Path) -> Path:
    """Apply an uploaded template's extracted color palette & typography onto a new deck."""
    if not SAFE_ID_RE.match(tid or ""):
        raise ValueError("معرّف القالب غير صالح")
    meta_path = (TEMPLATES_STORE_DIR / tid / "meta.json").resolve()
    if TEMPLATES_STORE_DIR.resolve() not in meta_path.parents or not meta_path.exists():
        raise ValueError("القالب غير موجود")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    merged = dict(deck)
    merged["theme"] = meta.get("theme") or PRESET_THEMES["emerald"]
    return export_slideforge_pptx(merged, output_path)


# ==============================================================================
# 7. Direct PDF -> PPTX Conversion (`visual` & `editable`)
# ==============================================================================

def convert_pdf_to_pptx(
    pdf_bytes: bytes,
    original_name: str,
    output_path: Path,
    mode: str = "editable",
    theme_name: str = "royal",
) -> Dict[str, Any]:
    """Convert PDF into `.pptx` in either `visual` (Ghostscript crisp slides) or `editable` (native text & tables) mode."""
    if not pdf_bytes:
        raise ValueError("ملف PDF فارغ")
    if len(pdf_bytes) > MAX_PDF_UPLOAD_BYTES:
        raise ValueError("حجم ملف PDF يتجاوز 50 ميجابايت")

    mode = (mode or "editable").strip().lower()
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = Path(tmp) / "input.pdf"
        pdf_path.write_bytes(pdf_bytes)

        # Extract per-page text & tables (used for editable mode and speaker notes in visual mode)
        pages_text: List[str] = []
        pages_tables: List[List[List[List[str]]]] = []
        if HAS_PDFPLUMBER:
            with pdfplumber.open(str(pdf_path)) as pdf:
                for page in pdf.pages[:MAX_SLIDES]:
                    pages_text.append((page.extract_text() or "").strip())
                    try:
                        tbls = page.extract_tables() or []
                        cleaned = [[[str(c or "").strip() for c in row] for row in t if row] for t in tbls if t]
                        pages_tables.append(cleaned)
                    except Exception:
                        pages_tables.append([])
        elif HAS_PYPDF:
            reader = PdfReader(str(pdf_path))
            for page in reader.pages[:MAX_SLIDES]:
                pages_text.append((page.extract_text() or "").strip())
                pages_tables.append([])

        actual_mode = mode
        if mode == "visual":
            pngs = _try_gs_pdf_to_pngs(pdf_path, Path(tmp), dpi=130, max_pages=MAX_SLIDES)
            if pngs:
                prs = Presentation()
                with Image.open(pngs[0]) as first_im:
                    pw, ph = first_im.size
                ratio = pw / max(1, ph)
                if ratio >= 1.2:
                    prs.slide_width = Inches(13.333)
                    prs.slide_height = Inches(13.333 / ratio)
                else:
                    prs.slide_height = Inches(10.0)
                    prs.slide_width = Inches(10.0 * ratio)
                blank = prs.slide_layouts[6]
                for i, pimg in enumerate(pngs):
                    slide = prs.slides.add_slide(blank)
                    slide.shapes.add_picture(str(pimg), Inches(0), Inches(0), width=prs.slide_width, height=prs.slide_height)
                    if i < len(pages_text) and pages_text[i]:
                        slide.notes_slide.notes_text_frame.text = pages_text[i][:4000]
                output_path.parent.mkdir(parents=True, exist_ok=True)
                prs.save(str(output_path))
                return {
                    "mode_used": "visual",
                    "slide_count": len(pngs),
                    "tables_extracted": sum(len(t) for t in pages_tables),
                }
            actual_mode = "editable"

        # Editable native SlideForge PPTX
        slides: List[Dict[str, Any]] = []
        title_base = Path(original_name).stem or "ملف PDF"
        slides.append({
            "layout": "cover",
            "title": title_base,
            "subtitle": f"تم التحويل من PDF ({len(pages_text)} صفحة) مع حفظ النصوص والجداول القابلة للتعديل",
            "badge": "PDF → PowerPoint",
        })
        for idx, ptext in enumerate(pages_text, start=1):
            lines = [ln.strip() for ln in ptext.splitlines() if ln.strip()]
            stitle = lines[0][:95] if lines else f"صفحة {idx}"
            body_lines = lines[1:9] if len(lines) > 1 else (lines[:1] if lines else ["(صفحة فارغة أو ممسوحة ضوئياً)"])
            ptables = pages_tables[idx - 1] if idx - 1 < len(pages_tables) else []
            if ptables and len(ptables[0]) >= 2:
                tbl = ptables[0]
                slides.append({
                    "layout": "table",
                    "title": stitle,
                    "table": {"headers": tbl[0], "rows": tbl[1:13]},
                    "notes": ptext[:3000],
                })
            else:
                slides.append({
                    "layout": "bullets",
                    "title": stitle,
                    "bullets": [ln[:220] for ln in body_lines],
                    "notes": ptext[:3000],
                })

        deck = {
            "title": title_base,
            "theme": palette_for_name(theme_name),
            "slides": slides,
        }
        export_slideforge_pptx(deck, output_path)
        return {
            "mode_used": actual_mode,
            "slide_count": len(slides),
            "tables_extracted": sum(len(t) for t in pages_tables),
        }


# ==============================================================================
# 8. Direct Slides / PPTX -> PDF Export
# ==============================================================================

def convert_slides_to_pdf(
    output_path: Path,
    pptx_path: Optional[Path] = None,
    deck: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Export either a `.pptx` file or a SlideForge JSON deck directly to a multi-page landscape PDF."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        working_pptx = pptx_path
        if working_pptx is None:
            if not deck:
                raise ValueError("يجب إرسال ملف .pptx أو بيانات شرائح JSON")
            working_pptx = tmp_dir / "deck.pptx"
            export_slideforge_pptx(deck, working_pptx)

        # Best quality: LibreOffice headless
        lo_pdf = _try_libreoffice_to_pdf(working_pptx, tmp_dir)
        if lo_pdf:
            shutil.copy2(lo_pdf, output_path)
            return {"engine": "libreoffice", "size_bytes": output_path.stat().st_size}

        # Guaranteed native fallback: geometry-accurate Pillow multi-page PDF
        info = inspect_pptx_file(working_pptx, include_images=True)
        images: List[Image.Image] = []
        for sinfo in info["slides"][:MAX_SLIDES]:
            png_p = tmp_dir / f"s_{sinfo['index']}.png"
            _render_slide_preview_png(sinfo, info["theme"], png_p, size=(1280, 720))
            with Image.open(png_p) as im:
                images.append(im.convert("RGB"))
        if not images:
            raise ValueError("لم يتم العثور على شرائح لتصديرها")
        images[0].save(str(output_path), "PDF", resolution=150.0, save_all=True, append_images=images[1:])
        return {"engine": "pillow_pdf", "slide_count": len(images), "size_bytes": output_path.stat().st_size}
