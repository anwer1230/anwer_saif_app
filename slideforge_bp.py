# -*- coding: utf-8 -*-
"""
✨ SlideForge / شرائح — استوديو العروض الذكية (Flask Blueprint)
- GET  /slideforge
- GET  /api/slideforge/health
- GET  /api/slideforge/sample
- POST /api/slideforge/theme        (preset lookup or extract from uploaded .pptx)
- POST /api/slideforge/convert      (text/Markdown -> SlideForge JSON deck)
- POST /api/slideforge/view_pptx    (interactive visual inspection of uploaded .pptx)
- POST /api/slideforge/export       (export JSON deck -> .pptx or .pdf)
- POST /api/slideforge/svg_assets   (return semantic SVG icon/visual for a slide)
- GET  /api/slideforge/download/<filename>
"""

import io
import json
import re
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict

from flask import Blueprint, jsonify, render_template, request, send_from_directory

from pptx_app.modules import studio_upgrades as su

slideforge_bp = Blueprint("slideforge", __name__)

OUTPUTS_DIR = su.OUTPUTS_DIR
SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,160}$")


@slideforge_bp.route("/slideforge")
def slideforge_page():
    return render_template("slideforge.html")


@slideforge_bp.route("/api/slideforge/health")
def api_slideforge_health():
    return jsonify({
        "status": "ok",
        "themes": list(su.PRESET_THEMES.keys()),
        "frames": su.SLIDE_FRAMES,
        "max_slides": su.MAX_SLIDES,
    })


@slideforge_bp.route("/api/slideforge/sample")
def api_slideforge_sample():
    return jsonify({
        "success": True,
        "deck": su.get_sample_deck(),
        "themes": list(su.PRESET_THEMES.values()),
        "frames": su.SLIDE_FRAMES,
    })


@slideforge_bp.route("/api/slideforge/theme", methods=["POST"])
def api_slideforge_theme():
    try:
        file = request.files.get("file")
        if file and file.filename:
            raw = file.read()
            if not raw or len(raw) > su.MAX_PPTX_UPLOAD_BYTES:
                return jsonify({"error": "حجم ملف .pptx غير صالح"}), 400
            if not zipfile.is_zipfile(io.BytesIO(raw)):
                return jsonify({"error": "ملف .pptx غير صالح أو تالف"}), 400
            with tempfile.NamedTemporaryFile(suffix=".pptx", delete=True) as tmp:
                tmp.write(raw)
                tmp.flush()
                theme = su.extract_pptx_theme(Path(tmp.name))
            return jsonify({"success": True, "theme": theme, "source": "pptx"})

        data = request.get_json(silent=True) or {}
        if data.get("theme") and isinstance(data["theme"], dict):
            normalized = su.normalize_custom_theme(data["theme"], str(data.get("base") or "emerald"))
            return jsonify({"success": True, "theme": normalized, "source": "custom"})
        name = str(data.get("name") or "emerald")
        return jsonify({"success": True, "theme": su.palette_for_name(name), "themes": list(su.PRESET_THEMES.values())})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@slideforge_bp.route("/api/slideforge/convert", methods=["POST"])
def api_slideforge_convert():
    try:
        data = request.get_json(silent=True) or {}
        raw_text = str(data.get("text") or "").strip()
        title = str(data.get("title") or "").strip()
        theme_name = str(data.get("theme") or "emerald").strip()
        if not raw_text:
            return jsonify({"error": "يرجى إدخال نص أو مخطط الشرائح أولاً"}), 400
        deck = su.convert_text_to_slideforge_deck(raw_text, title=title, theme_name=theme_name)
        return jsonify({"success": True, "deck": deck, "slide_count": len(deck.get("slides", []))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@slideforge_bp.route("/api/slideforge/svg_assets", methods=["POST"])
def api_slideforge_svg_assets():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "")
    body = str(data.get("body") or "")
    theme = su.normalize_custom_theme(data.get("theme"), str(data.get("theme_name") or "emerald"))
    meta = su.detect_visual_and_icon(title, body)
    icon_name = str(data.get("icon") or meta["icon"])
    visual_name = str(data.get("visual") or meta["visual"])
    return jsonify({
        "icon": icon_name,
        "visual": visual_name,
        "icon_svg": su.build_icon_svg(icon_name, theme["primary"], 36),
        "visual_svg": su.build_visual_svg(visual_name, theme["primary"], theme["secondary"], theme["accent"]),
    })


@slideforge_bp.route("/api/slideforge/view_pptx", methods=["POST"])
def api_slideforge_view_pptx():
    try:
        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify({"error": "يرجى اختيار ملف .pptx للمعاينة"}), 400
        raw = file.read()
        if not raw or len(raw) > su.MAX_PPTX_UPLOAD_BYTES:
            return jsonify({"error": "حجم ملف .pptx غير صالح (الحد الأقصى 35 ميجابايت)"}), 400
        if not zipfile.is_zipfile(io.BytesIO(raw)):
            return jsonify({"error": "الملف المرفوع ليس ملف PowerPoint (.pptx) صالحاً"}), 400
        with tempfile.NamedTemporaryFile(suffix=".pptx", delete=True) as tmp:
            tmp.write(raw)
            tmp.flush()
            report = su.inspect_pptx_file(Path(tmp.name), include_images=True)
        report["filename"] = Path(file.filename).name[:120]
        return jsonify({"success": True, **report})
    except Exception as e:
        return jsonify({"error": f"تعذر معاينة الملف: {e}"}), 500


@slideforge_bp.route("/api/slideforge/export", methods=["POST"])
def api_slideforge_export():
    try:
        data = request.get_json(silent=True) or {}
        deck = data.get("deck")
        if isinstance(deck, str):
            deck = json.loads(deck)
        if not isinstance(deck, dict):
            return jsonify({"error": "صيغة بيانات العرض JSON غير صالحة"}), 400
        fmt = str(data.get("format") or "pptx").lower().strip()
        slug = re.sub(r"[^a-zA-Z0-9_-]", "", str(deck.get("title") or "slideforge"))[:24] or "slideforge"
        uid = uuid.uuid4().hex[:8]

        if fmt == "pdf":
            fname = f"{slug}_{uid}.pdf"
            out_path = OUTPUTS_DIR / fname
            res = su.convert_slides_to_pdf(out_path, deck=deck)
            return jsonify({
                "success": True,
                "format": "pdf",
                "filename": fname,
                "download_url": f"/api/slideforge/download/{fname}",
                **res,
            })

        fname = f"{slug}_{uid}.pptx"
        out_path = OUTPUTS_DIR / fname
        su.export_slideforge_pptx(deck, out_path)
        return jsonify({
            "success": True,
            "format": "pptx",
            "filename": fname,
            "download_url": f"/api/slideforge/download/{fname}",
            "size_bytes": out_path.stat().st_size,
            "slide_count": len(deck.get("slides") or []),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@slideforge_bp.route("/api/slideforge/download/<path:filename>")
def api_slideforge_download(filename: str):
    if not SAFE_FILENAME_RE.match(filename or ""):
        return jsonify({"error": "اسم الملف غير صالح"}), 400
    target = (OUTPUTS_DIR / filename).resolve()
    if OUTPUTS_DIR.resolve() not in target.parents or not target.exists():
        return jsonify({"error": "الملف غير موجود"}), 404
    return send_from_directory(str(OUTPUTS_DIR), filename, as_attachment=True)
