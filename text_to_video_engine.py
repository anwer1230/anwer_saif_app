# -*- coding: utf-8 -*-
"""
text_to_video_engine.py — محرك تحويل أي نص عادي إلى فيديو وثائقي / فيلم ثقافي / مسلسل
=====================================================================================
مدمج بأمان بجانب استوديو HTML-to-Video الحالي دون المساس بأي مسار أو ميزة سابقة.

المزايا الفعلية المدمجة:
1. تقسيم النص العادي إلى مشاهد منظمة عبر Gemini/Groq (من ai_router الموحد بجميع المفاتيح)
   مع استخراج وصف بصري إنجليزي (`visual_prompt`) وكلمات بحث فوتوغرافية (`photo_query`).
2. تجهيز صور حقيقية ثابتة ودائمة لكل مشهد عبر سلسلة واضحة وصادقة:
   - صور مرفوعة من المستخدم (إن وُجدت)
   - Gemini Image API (`gemini-3.1-flash-lite-image` / `gemini-nano-banana-3`) عند توفر مفتاح مدفوع
   - صور فوتوغرافية حقيقية مجانية ودائمة من Wikipedia PageImages / Wikimedia Commons
   - بطاقة نصية سينمائية احتياطية (تُسجَّل بوضوح في montage.json باسم `card_fallback`)
3. تعليق صوتي عربي حقيقي عبر Gemini TTS (بجميع المفاتيح النشطة) أو edge-tts (اختياري) أو صوت مرفوع.
4. خلفية موسيقية هادئة فعلية مولّدة بـ FFmpeg ومخفوضة الصوت تحت التعليق الصوتي (`volume=0.16`).
5. تصيير MP4 بـ FFmpeg مع حركة Ken Burns، وترجمة عربية RTL حقيقية مع إبراز الكلمة المفتاحية بالأصفر `#FFD60A`.
6. توليد كامل ملفات الإنتاج: `series.txt`, `e1/story.txt`, `montage.json`, `montage.txt`, `e1/check.png`, `episode_1.mp4`, `*_bundle.zip`.
7. حفظ حالة المهمة على القرص (`status.json`) + تنظيف تلقائي للمهام القديمة (TTL 24h) + بث Socket.IO.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("text_to_video_engine")

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps, features as pil_features
except Exception:
    Image = ImageDraw = ImageEnhance = ImageFont = ImageOps = pil_features = None

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    HAS_BIDI = True
except Exception:
    HAS_BIDI = False

BASE_DIR = Path(__file__).resolve().parent
OUTPUTS_ROOT = Path(os.environ.get("TEXT_TO_VIDEO_ROOT", str(BASE_DIR / "pptx_app" / "outputs" / "text_to_video_jobs")))
OUTPUTS_ROOT.mkdir(parents=True, exist_ok=True)
AUDIO_UPLOAD_DIR = OUTPUTS_ROOT / "_uploaded_audio"
AUDIO_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
IMAGE_UPLOAD_DIR = OUTPUTS_ROOT / "_uploaded_images"
IMAGE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

JOB_TTL_SECONDS = 24 * 3600
MAX_SCENES = 45

PIPELINE_STEPS: List[Tuple[str, str, int]] = [
    ("analyze_text", "تحليل النص وتقسيم المشاهد وإعداد الأوصاف البصرية", 12),
    ("build_series", "إنشاء ملفات المسلسل/الفيلم الثقافي (series.txt و story.txt)", 24),
    ("build_montage", "إنشاء ملف المونتاج الزمني (montage.json و montage.txt)", 34),
    ("prepare_scenes", "توليد وجلب الصور الحقيقية لكل مشهد", 58),
    ("generate_voice", "توليد التعليق الصوتي العربي والموسيقى الخلفية", 76),
    ("check_board", "فحص مطابقة المشاهد وإنشاء لوحة المعاينة (check.png)", 84),
    ("render_video", "تصيير الفيديو النهائي (MP4) مع الترجمة المميزة والصوت", 96),
    ("completed", "اكتمل إنشاء الفيديو وحزمة الملفات بنجاح", 100),
]

STYLE_PRESETS: Dict[str, Dict[str, str]] = {
    "documentary": {
        "label": "وثائقي واقعي",
        "look": "realistic documentary cinema, natural daylight, authentic Middle Eastern environment, sharp editorial photography, subtle warm film tone, no text, no watermarks",
        "world": "real-world urban, historic, and highland scenes matching each narration line",
        "voice": "Charon",
        "mood": "cinematic",
    },
    "cultural": {
        "label": "فيلم ثقافي",
        "look": "cinematic cultural film, rich editorial photography, golden hour lighting, heritage architecture, balanced color grading, no text, no watermarks",
        "world": "cultural landmarks, libraries, historic streets, and everyday human scenes",
        "voice": "Kore",
        "mood": "academic",
    },
    "cartoon": {
        "label": "عرض مبسّط / كرتوني",
        "look": "bright stylized 3D illustration, clean rounded shapes, warm sunny light, rich vibrant colors, no text, no watermarks",
        "world": "a lively colorful world with expressive educational visuals",
        "voice": "Puck",
        "mood": "upbeat",
    },
}

SFX_KEYWORDS = [
    (["انفجار", "قصف", "غارة", "صاروخ", "تدمير", "دمرت"], "thud"),
    (["فجأة", "مفاجأة", "صدمة", "تحول", "سقوط"], "drum"),
    (["نزوح", "جري", "هروب", "سريع", "هجوم"], "run"),
    (["حصار", "مأساة", "ضحايا", "حرمان", "حزن"], "sad"),
    (["بداية", "أول", "فتح", "رسالة", "قرار", "مبادرة", "فكرة"], "ding"),
    (["تصاعد", "ضغط", "توتر", "خطر", "تهديد"], "rise"),
    (["هاتف", "اتصال", "مكالمة"], "ring"),
    (["ظهور", "جديد", "ظهر", "كشف", "اكتشاف"], "pop"),
]

_VALID_GEMINI_VOICES = {"Kore", "Charon", "Puck", "Fenrir", "Zephyr"}
_VALID_IMAGE_MODES = {"auto", "real_photo", "gemini_ai", "card_only"}

_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_SOCKETIO = None
_THREAD_FACTORY: Optional[Callable[..., threading.Thread]] = None


def configure_engine(socketio=None, thread_factory=None) -> None:
    """ربط Socket.IO ومُنشئ الخيوط الحقيقية من app.py."""
    global _SOCKETIO, _THREAD_FACTORY
    if socketio is not None:
        _SOCKETIO = socketio
    if thread_factory is not None:
        _THREAD_FACTORY = thread_factory


def get_sample_plain_text() -> Dict[str, str]:
    """نموذج نص عادي (غير HTML) جاهز للتجربة الفورية."""
    return {
        "title": "المدينة التي تصنع ذاكرتها",
        "style": "cultural",
        "text": (
            "المدينة القديمة لا تُقاس بحجارتها فقط، بل بذاكرة الناس الذين مروا من أزقتها الضيقة.\n"
            "مع كل صباح جديد، تفتح الأسواق الشعبية أبوابها وتبدأ حكايات التجار والحرفيين.\n"
            "رغم تغير الزمن وارتفاع المباني الحديثة، بقيت المآذن والأقواس شاهدة على قرون من التاريخ.\n"
            "في قلب المكتبات الصغيرة، يحفظ القراء مخطوطات نادرة تروي علوم الأجداد وتجاربهم.\n"
            "هكذا يستمر الحوار بين الماضي والحاضر، ليصنع ثقافة حية لا تنطفئ."
        ),
    }


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_filename(name: str, fallback: str = "text_video") -> str:
    cleaned = re.sub(r"[^\w\u0600-\u06ff\-]+", "_", (name or "").strip()).strip("_")
    return cleaned[:60] or fallback


def _safe_job_id(job_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "", job_id or "")


def _cleanup_old_jobs(max_age_seconds: int = JOB_TTL_SECONDS) -> None:
    """حذف المهام والملفات المؤقتة الأقدم من 24 ساعة لمنع امتلاء القرص في Render."""
    cutoff = time.time() - max_age_seconds
    try:
        for d in (OUTPUTS_ROOT, AUDIO_UPLOAD_DIR, IMAGE_UPLOAD_DIR):
            if not d.exists():
                continue
            for item in d.iterdir():
                if item.name.startswith("_uploaded_"):
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        if item.is_dir():
                            shutil.rmtree(item, ignore_errors=True)
                        else:
                            item.unlink(missing_ok=True)
                except Exception:
                    pass
    except Exception:
        pass

    with _JOBS_LOCK:
        stale = [k for k, v in _JOBS.items() if v.get("_ts", time.time()) < cutoff]
        for k in stale:
            _JOBS.pop(k, None)


def _strip_html_if_pasted(raw: str) -> str:
    if not raw:
        return ""
    if re.search(r"<(html|body|div|p|script|style|span|h[1-6])\b", raw, flags=re.IGNORECASE):
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"</(p|div|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"[ \t]+", " ", text)
        return text.strip()
    return raw.strip()


def _detect_sfx(line: str) -> str:
    for keywords, sfx_name in SFX_KEYWORDS:
        if any(kw in line for kw in keywords):
            return sfx_name
    return ""


def _pick_highlight_word(line: str) -> str:
    cleaned = re.sub(r"[^\w\u0600-\u06ff\s]", " ", line)
    stop_words = {
        "في", "من", "على", "إلى", "عن", "مع", "هذا", "هذه", "التي", "الذي",
        "كان", "كانت", "بين", "كل", "بعد", "قبل", "غير", "ذلك", "كما", "أن",
        "إن", "أو", "ثم", "حتى", "منذ", "وقد", "وهو", "وهي", "لأن", "حيث", "بل", "لا",
    }
    words = [w for w in cleaned.split() if len(w) >= 3 and w not in stop_words]
    if not words:
        raw_words = cleaned.split()
        return raw_words[0] if raw_words else ""
    for w in words:
        if re.search(r"\d", w):
            return w
    return max(words, key=len)


def _star_word(line: str, word: str) -> str:
    if not word or "*" in line:
        return line
    pattern = re.compile(re.escape(word))
    return pattern.sub(f"*{word}*", line, count=1)


def _extract_fallback_photo_query(line: str) -> str:
    """استخراج كلمات بحث إنجليزية بسيطة احتياطية إن تعذر اتصال الذكاء الاصطناعي."""
    kw_map = {
        "مدينة": "historic city",
        "سوق": "traditional market",
        "أسواق": "traditional market",
        "تاريخ": "ancient architecture",
        "مآذن": "mosque minaret",
        "أقواس": "stone archway",
        "مكتبة": "ancient library",
        "مكتبات": "ancient library",
        "مخطوطات": "arabic manuscript",
        "صحراء": "desert dunes",
        "شمس": "solar panels",
        "طاقة": "renewable energy",
        "بحر": "ocean waves",
        "جبل": "mountain landscape",
        "جبال": "mountain landscape",
        "مدرسة": "classroom education",
        "تعليم": "university library",
        "تقنية": "technology computer",
        "ذكاء": "artificial intelligence",
        "طبيعة": "green forest",
        "ماء": "water river",
        "نهر": "river valley",
        "فضاء": "outer space galaxy",
        "طب": "medical laboratory",
        "مستشفى": "modern hospital",
        "زراعة": "agriculture farm",
        "ثقافة": "cultural heritage",
        "صنعاء": "Sanaa",
        "الرياض": "Riyadh",
        "القاهرة": "Cairo",
        "مكة": "Mecca",
    }
    for ar, en in kw_map.items():
        if ar in line:
            return en
    return "historic architecture"


def _split_plain_text_into_scenes(
    raw_text: str,
    title: str = "",
    style: str = "documentary",
    max_scenes: int = 30,
) -> Tuple[str, List[Dict[str, Any]], str]:
    """
    تقسيم النص العادي إلى مشاهد منظمة وإثرائها عبر ai_router الموحد (10 مفاتيح Gemini + Groq):
    لكل مشهد يُستخرج `visual_prompt` (للذكاء الاصطناعي) و`photo_query` (لجلب صورة حقيقية).
    """
    plain = _strip_html_if_pasted(raw_text)
    if not plain:
        raise ValueError("النص المدخل فارغ.")

    inferred_title = (title or "").strip()
    if not inferred_title:
        first_line = plain.splitlines()[0].strip()
        first_line = re.sub(r"^title\s*:\s*", "", first_line, flags=re.IGNORECASE).strip()
        inferred_title = " ".join(first_line.split()[:5]) or "فيلم ثقافي جديد"

    raw_lines: List[str] = []
    for block in re.split(r"\n+", plain):
        block = block.strip()
        if not block:
            continue
        if re.match(r"^title\s*:\s*", block, flags=re.IGNORECASE):
            inferred_title = re.sub(r"^title\s*:\s*", "", block, flags=re.IGNORECASE).strip() or inferred_title
            continue
        block = re.sub(r"^\d+\s*(?:[:.\-]|راوي\s*:)\s*", "", block).strip()
        sentences = [s.strip() for s in re.split(r"(?<=[.!؟؛])\s+", block) if s.strip()]
        for s in sentences:
            if len(s.split()) > 22:
                parts = [p.strip() for p in re.split(r"[،,]\s*", s) if p.strip()]
                buf = ""
                for p in parts:
                    candidate = (buf + "، " + p).strip("، ")
                    if len(candidate.split()) <= 16:
                        buf = candidate
                    else:
                        if buf:
                            raw_lines.append(buf)
                        buf = p
                if buf:
                    raw_lines.append(buf)
            else:
                raw_lines.append(s)

    if not raw_lines:
        raw_lines = [plain]

    safe_limit = max(1, min(MAX_SCENES, int(max_scenes or 30)))
    raw_lines = raw_lines[:safe_limit]

    preset = STYLE_PRESETS.get(style, STYLE_PRESETS["documentary"])
    ai_meta: Dict[int, Dict[str, str]] = {}
    ai_provider_used = "local_parser"

    try:
        from pptx_app.modules.ai_router import call_studio_ai_json
        numbered = "\n".join(f"{i+1}: {ln}" for i, ln in enumerate(raw_lines))
        prompt = (
            "أنت مخرج مونتاج وثائقي خبير. لكل جملة عربية مرقمة أدناه، أعد كائن JSON صالح فقط بهذه البنية:\n"
            '{"scenes":[{"n":1,"visual_prompt":"short literal English cinematic photo prompt matching the exact sentence, no text","photo_query":"2 to 3 concrete English words for Wikipedia/Wikimedia photo search","highlight":"أهم كلمة عربية واحدة من الجملة"}]}\n'
            f"الأسلوب البصري المطلوب: {preset['look']}\n"
            "قواعد صارمة:\n"
            "- اجعل photo_query كلمات إنجليزية مادية ملموسة يمكن تصويرها (مثل: ancient library, traditional market, solar panels, stone archway, desert dunes).\n"
            "- اجعل visual_prompt مطابقاً حرفياً لمعنى الجملة بدون نصوص داخل الصورة.\n"
            f"الجمل:\n{numbered}"
        )
        parsed, used_model = call_studio_ai_json(
            prompt,
            system_instruction="أعد JSON صالح فقط بدون أي شرح أو علامات markdown.",
            max_tokens=4096,
            temperature=0.2,
            timeout_total=32.0,
        )
        if isinstance(parsed, dict) and isinstance(parsed.get("scenes"), list):
            ai_provider_used = used_model or "Gemini AI"
            for item in parsed["scenes"]:
                if not isinstance(item, dict):
                    continue
                try:
                    n = int(item.get("n", 0))
                except Exception:
                    continue
                if n > 0:
                    ai_meta[n] = {
                        "visual_prompt": str(item.get("visual_prompt") or "").strip(),
                        "photo_query": str(item.get("photo_query") or "").strip(),
                        "highlight": str(item.get("highlight") or "").strip(),
                    }
    except Exception as exc:
        logger.debug(f"Scene AI enrichment skipped: {exc}")

    camera_cycle = ["zoom_in", "pan_right", "zoom_out", "pan_left", "slow_push", "close_focus"]
    scenes: List[Dict[str, Any]] = []
    for idx, line in enumerate(raw_lines, start=1):
        clean_line = line.replace("*", "").strip()
        meta = ai_meta.get(idx, {})
        suggested_hl = meta.get("highlight", "").replace("*", "").strip()
        highlight = suggested_hl if suggested_hl and suggested_hl in clean_line else _pick_highlight_word(clean_line)
        starred_line = _star_word(clean_line, highlight)
        sfx = _detect_sfx(clean_line)
        word_count = max(1, len(clean_line.split()))
        est_duration = round(max(2.8, min(14.0, 1.4 + word_count * 0.44)), 2)
        photo_query = meta.get("photo_query") or _extract_fallback_photo_query(clean_line)
        visual_prompt = meta.get("visual_prompt") or (
            f"{preset['look']}. Literal visual scene representing: {photo_query}."
        )
        scenes.append({
            "n": idx,
            "speaker": "راوي",
            "text": clean_line,
            "starred_text": starred_line,
            "highlight_word": highlight,
            "sfx": sfx,
            "camera": camera_cycle[(idx - 1) % len(camera_cycle)],
            "duration_sec": est_duration,
            "visual_prompt": visual_prompt,
            "photo_query": photo_query,
            "image_source": "",
            "image_ref": "",
            "audio_source": "",
            "image_file": f"e1/{idx}.png",
            "audio_file": f"e1/{idx}.wav",
        })

    return inferred_title, scenes, ai_provider_used


def _write_series_and_story_files(
    job_dir: Path,
    title: str,
    style: str,
    voice_name: str,
    scenes: List[Dict[str, Any]],
) -> Tuple[Path, Path]:
    ep_dir = job_dir / "e1"
    ep_dir.mkdir(parents=True, exist_ok=True)
    preset = STYLE_PRESETS.get(style, STYLE_PRESETS["documentary"])
    voice = voice_name if voice_name in _VALID_GEMINI_VOICES else preset["voice"]

    series_content = (
        f"name: {title}\n"
        f"style: {preset['label']}\n"
        f"look: {preset['look']}\n"
        f"world: {preset['world']}\n"
        f"hero راوي: pitch=0 voice={voice} | documentary narrator telling the story clearly\n"
    )
    series_path = job_dir / "series.txt"
    series_path.write_text(series_content, encoding="utf-8")

    story_lines = [f"title: {title}"]
    for s in scenes:
        sfx_part = f" [{s['sfx']}]" if s["sfx"] else ""
        story_lines.append(f"{s['n']} {s['speaker']}: {s['starred_text']}{sfx_part}")
    story_lines.append("last: النهاية")
    story_lines.append("next: ")

    story_path = ep_dir / "story.txt"
    story_path.write_text("\n".join(story_lines) + "\n", encoding="utf-8")
    return series_path, story_path


def _write_montage_files(
    job_dir: Path,
    title: str,
    style: str,
    scenes: List[Dict[str, Any]],
    width: int,
    height: int,
    fps: int,
    image_mode: str,
    music_enabled: bool,
) -> Tuple[Path, Path]:
    preset = STYLE_PRESETS.get(style, STYLE_PRESETS["documentary"])
    total_dur = 0.0
    timeline = []
    for s in scenes:
        start_t = round(total_dur, 2)
        end_t = round(start_t + float(s["duration_sec"]), 2)
        total_dur = end_t
        timeline.append({
            "scene": s["n"],
            "start_sec": start_t,
            "end_sec": end_t,
            "duration_sec": s["duration_sec"],
            "speaker": s["speaker"],
            "caption": s["starred_text"],
            "highlight_word": s["highlight_word"],
            "camera_motion": s["camera"],
            "sfx_tag": s["sfx"] or "none",
            "photo_query": s.get("photo_query", ""),
            "visual_prompt": s["visual_prompt"],
            "image_source": s.get("image_source") or "pending",
            "image_ref": s.get("image_ref") or "",
            "audio_source": s.get("audio_source") or "pending",
            "image_file": s["image_file"],
            "audio_file": s["audio_file"],
        })

    montage_data = {
        "title": title,
        "style": style,
        "style_label": preset["label"],
        "image_mode": image_mode,
        "resolution": f"{width}x{height}",
        "fps": fps,
        "scenes_count": len(scenes),
        "estimated_duration_sec": round(total_dur, 2),
        "caption_rules": {
            "direction": "RTL",
            "highlight_color": "#FFD60A",
            "text_color": "#FFFFFF",
            "burned_in_highlight": True,
        },
        "audio_rules": {
            "voice_channel": "per_scene_wav",
            "background_music_enabled": music_enabled,
            "background_music_volume": 0.16 if music_enabled else 0.0,
        },
        "timeline": timeline,
    }
    json_path = job_dir / "montage.json"
    json_path.write_text(json.dumps(montage_data, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"=== ملف المونتاج الزمني: {title} ===",
        f"النمط البصري: {preset['label']} | وضع الصور: {image_mode}",
        f"الدقة: {width}x{height} | الإطارات: {fps} FPS",
        f"عدد المشاهد: {len(scenes)} | المدة التقديرية: {int(total_dur // 60)}:{int(total_dur % 60):02d}",
        f"موسيقى خلفية مدمجة: {'نعم (منخفضة 0.16)' if music_enabled else 'لا'}",
        "",
    ]
    for item in timeline:
        lines.append(
            f"[المشهد {item['scene']:02d}] {item['start_sec']:.2f}s -> {item['end_sec']:.2f}s "
            f"| الكاميرا: {item['camera_motion']} | مصدر الصورة: {item['image_source']} | مصدر الصوت: {item['audio_source']}"
        )
        lines.append(f"  النص: {item['caption']}")
        if item.get("image_ref"):
            lines.append(f"  مرجع الصورة: {item['image_ref']}")
        lines.append(f"  وصف المشهد: {item['visual_prompt']}")
        lines.append("")

    txt_path = job_dir / "montage.txt"
    txt_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, txt_path


def _find_arabic_font(size: int = 40) -> Optional[Any]:
    if ImageFont is None:
        return None
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoKufiArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoKufiArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                layout_kw = {}
                if pil_features and pil_features.check("raqm"):
                    layout_kw["layout_engine"] = ImageFont.Layout.RAQM
                return ImageFont.truetype(p, size, **layout_kw)
            except Exception:
                continue
    return ImageFont.load_default()


def _has_raqm() -> bool:
    try:
        return bool(pil_features and pil_features.check("raqm"))
    except Exception:
        return False


def _shape_ar(text: str) -> str:
    if not text:
        return ""
    if _has_raqm():
        return text
    if HAS_BIDI:
        try:
            return get_display(arabic_reshaper.reshape(text))
        except Exception:
            return text
    return text


def _wrap_arabic_text(text: str, max_chars: int = 44) -> List[str]:
    words = text.split()
    lines, cur = [], []
    for w in words:
        if cur and sum(len(x) for x in cur) + len(cur) + len(w) > max_chars:
            lines.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(" ".join(cur))
    return lines or [text]


def _compose_real_photo_frame(
    photo_bytes: bytes,
    out_path: Path,
    width: int,
    height: int,
    scene_num: int,
) -> bool:
    """ضبط أبعاد الصورة الحقيقية بملء الإطار دون مطّ مع تحسين تباين سينمائي وتظليل سفلي للترجمة."""
    if Image is None:
        return False
    try:
        im = Image.open(io.BytesIO(photo_bytes)).convert("RGB")
        im = ImageOps.fit(im, (width, height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.45))
        im = ImageEnhance.Contrast(im).enhance(1.06)
        im = ImageEnhance.Color(im).enhance(1.05)

        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay, "RGBA")
        # تظليل علوي خفيف + تظليل سفلي ناعم لتبرز الترجمة العربية بوضوح تام
        for y in range(0, int(height * 0.16)):
            alpha = int(110 * (1.0 - y / max(1, height * 0.16)))
            d.line([(0, y), (width, y)], fill=(8, 10, 14, alpha))
        start_y = int(height * 0.62)
        for y in range(start_y, height):
            t = (y - start_y) / max(1, height - start_y)
            alpha = int(205 * (t ** 1.35))
            d.line([(0, y), (width, y)], fill=(8, 10, 14, alpha))

        # شارة رقم المشهد الأنيقة أعلى اليمين
        badge_w = max(90, int(width * 0.085))
        badge_h = max(36, int(height * 0.055))
        bx1 = width - int(width * 0.03)
        bx0 = bx1 - badge_w
        by0 = int(height * 0.04)
        d.rounded_rectangle([(bx0, by0), (bx1, by0 + badge_h)], radius=12, fill=(14, 17, 23, 195), outline=(255, 214, 10, 210), width=2)
        f_badge = _find_arabic_font(max(18, int(height * 0.028)))
        d.text(((bx0 + bx1) // 2, by0 + badge_h // 2), f"{scene_num:02d}", font=f_badge, fill=(255, 214, 10, 255), anchor="mm")

        combined = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
        combined.save(str(out_path), "PNG")
        return True
    except Exception as exc:
        logger.debug(f"compose_real_photo_frame failed: {exc}")
        return False


def _render_card_fallback(
    scene: Dict[str, Any],
    title: str,
    style: str,
    out_path: Path,
    width: int,
    height: int,
) -> None:
    """بطاقة نصية سينمائية احتياطية تُستخدم فقط عند تعذر جلب/توليد صورة حقيقية."""
    if Image is None:
        return
    palettes = {
        "documentary": [((20, 28, 38), (58, 44, 34)), ((26, 36, 48), (82, 60, 40)), ((18, 32, 34), (54, 42, 32))],
        "cultural": [((22, 32, 52), (76, 52, 30)), ((34, 54, 58), (62, 38, 48)), ((20, 26, 44), (88, 62, 32))],
        "cartoon": [((24, 78, 128), (38, 114, 92)), ((116, 66, 34), (70, 44, 108)), ((28, 92, 112), (98, 72, 36))],
    }
    p_list = palettes.get(style, palettes["documentary"])
    c1, c2 = p_list[(scene["n"] - 1) % len(p_list)]

    img = Image.new("RGB", (width, height), c1)
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(height):
        t = y / max(1, height - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b, 255))

    margin_x = int(width * 0.04)
    margin_y = int(height * 0.05)
    draw.rectangle([(margin_x, margin_y), (width - margin_x, height - int(height * 0.22))], outline=(255, 214, 10, 75), width=2)
    f_badge = _find_arabic_font(max(20, int(height * 0.032)))
    f_title = _find_arabic_font(max(22, int(height * 0.036)))
    f_main = _find_arabic_font(max(30, int(height * 0.055)))

    bx1 = width - margin_x - 24
    bx0 = bx1 - int(width * 0.14)
    by0 = margin_y + 20
    by1 = by0 + int(height * 0.062)
    draw.rounded_rectangle([(bx0, by0), (bx1, by1)], radius=12, fill=(255, 214, 10, 235))
    draw.text(((bx0 + bx1) // 2, (by0 + by1) // 2), _shape_ar(f"المشهد {scene['n']:02d}"), font=f_badge, fill=(18, 18, 22, 255), anchor="mm")
    draw.text((bx0 - 20, (by0 + by1) // 2), _shape_ar(title[:40]), font=f_title, fill=(235, 238, 245, 220), anchor="rm")

    wrapped = _wrap_arabic_text(scene["text"], max_chars=34)[:3]
    line_step = int(height * 0.088)
    yc = int(height * 0.42) - (len(wrapped) * line_step) // 2
    for ln in wrapped:
        s_ln = _shape_ar(ln)
        draw.text((width // 2 + 2, yc + 3), s_ln, font=f_main, fill=(0, 0, 0, 165), anchor="mm")
        draw.text((width // 2, yc), s_ln, font=f_main, fill=(255, 255, 255, 248), anchor="mm")
        yc += line_step

    img.save(str(out_path), "PNG")


def _draw_highlighted_rtl_subtitle(
    img: Any,
    text: str,
    highlight_word: str,
    width: int,
    height: int,
) -> None:
    """
    رسم شريط الترجمة العربية السفلية مع إبراز فعلي للكلمة المفتاحية باللون الأصفر `#FFD60A`.
    """
    if ImageDraw is None:
        return
    draw = ImageDraw.Draw(img, "RGBA")
    font_size = max(24, int(height * 0.044))
    f_cap = _find_arabic_font(font_size)
    wrapped = _wrap_arabic_text(text.replace("*", "").strip(), max_chars=46)[:2]
    line_h = int(font_size * 1.65)
    bar_h = line_h * len(wrapped) + 32
    y0 = height - bar_h - max(22, int(height * 0.036))
    x_pad = int(width * 0.07)

    draw.rounded_rectangle(
        [(x_pad, y0), (width - x_pad, y0 + bar_h)],
        radius=18,
        fill=(10, 13, 20, 212),
        outline=(255, 255, 255, 38),
        width=1,
    )

    clean_hl = re.sub(r"[^\w\u0600-\u06ff]", "", (highlight_word or "").replace("*", ""))
    yc = y0 + 16 + line_h // 2

    use_raqm = _has_raqm()
    for ln in wrapped:
        if use_raqm and clean_hl:
            # قياس العرض الكلي وتلوين الكلمة المميزة فعلياً من اليمين إلى اليسار
            words = ln.split()
            space_w = max(8, int(draw.textlength(" ", font=f_cap)))
            widths = [draw.textlength(w, font=f_cap) for w in words]
            total_w = sum(widths) + space_w * max(0, len(words) - 1)
            cursor_x = (width + total_w) / 2.0
            for w, ww in zip(words, widths):
                w_norm = re.sub(r"[^\w\u0600-\u06ff]", "", w)
                is_hl = bool(clean_hl) and (w_norm == clean_hl or (len(clean_hl) >= 4 and clean_hl in w_norm))
                color = (255, 214, 10, 255) if is_hl else (255, 255, 255, 255)
                draw.text((cursor_x + 1, yc + 2), w, font=f_cap, fill=(0, 0, 0, 180), anchor="rm")
                draw.text((cursor_x, yc), w, font=f_cap, fill=color, anchor="rm")
                cursor_x -= ww + space_w
        else:
            shaped = _shape_ar(ln)
            draw.text((width // 2 + 1, yc + 2), shaped, font=f_cap, fill=(0, 0, 0, 180), anchor="mm")
            draw.text((width // 2, yc), shaped, font=f_cap, fill=(255, 255, 255, 255), anchor="mm")
        yc += line_h


def _probe_duration(path: Path) -> float:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
        )
        return float(res.stdout.decode().strip() or 0.0)
    except Exception:
        return 0.0


def _generate_silence_wav(out_wav: Path, duration_sec: float) -> float:
    dur = max(2.0, float(duration_sec or 3.5))
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
            "-t", f"{dur:.3f}",
            "-c:a", "pcm_s16le", str(out_wav),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=True,
    )
    return dur


def _normalize_to_wav_48k(src: Path, dst: Path) -> float:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=40,
        check=True,
    )
    return _probe_duration(dst)


def _generate_scene_tts_wav(
    text: str,
    voice_name: str,
    out_wav: Path,
    fallback_sec: float,
) -> Tuple[float, str]:
    """
    توليد تعليق صوتي عربي حقيقي عبر:
    1. Gemini TTS الموحد (ai_router.call_studio_tts_wav — 10 مفاتيح مع التدوير التلقائي)
    2. edge-tts إن كان مثبتاً في النظام
    3. ملف صامت احتياطي بالتوقيت المحسوب (يُوثّق بوضوح باسم `silence_fallback`)
    """
    clean_text = re.sub(r"\[[^\]]+\]", "", text).replace("*", "").strip()
    if not clean_text:
        return _generate_silence_wav(out_wav, fallback_sec), "silence_empty"

    # 1) Gemini TTS الحقيقي
    tmp_raw = out_wav.with_suffix(".gemini.wav")
    try:
        from pptx_app.modules.ai_router import call_studio_tts_wav
        safe_voice = voice_name if voice_name in _VALID_GEMINI_VOICES else "Kore"
        call_studio_tts_wav(
            text=clean_text,
            output_wav_path=tmp_raw,
            voice_name=safe_voice,
            style_instruction="Clear, warm, natural Arabic documentary narrator",
            timeout_per_req=28.0,
        )
        if tmp_raw.exists() and tmp_raw.stat().st_size > 200:
            dur = _normalize_to_wav_48k(tmp_raw, out_wav)
            if dur > 0.4:
                return dur, f"gemini_tts:{safe_voice}"
    except Exception as exc:
        logger.debug(f"Gemini TTS failed for scene: {exc}")
    finally:
        tmp_raw.unlink(missing_ok=True)

    # 2) edge-tts الاختياري
    mp3_tmp = out_wav.with_suffix(".edge.mp3")
    try:
        if shutil.which("edge-tts"):
            edge_voice = "ar-SA-HamedNeural" if voice_name in ("Charon", "Fenrir", "Puck") else "ar-EG-SalmaNeural"
            subprocess.run(
                ["edge-tts", "--voice", edge_voice, "--text", clean_text, "--write-media", str(mp3_tmp)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
            )
            if mp3_tmp.exists() and mp3_tmp.stat().st_size > 500:
                dur = _normalize_to_wav_48k(mp3_tmp, out_wav)
                if dur > 0.4:
                    return dur, f"edge_tts:{edge_voice}"
    except Exception:
        pass
    finally:
        mp3_tmp.unlink(missing_ok=True)

    # 3) احتياطي صامت موثّق
    dur = _generate_silence_wav(out_wav, fallback_sec)
    return dur, "silence_fallback"


def _synthesize_music_wav(out_wav: Path, duration: float, mood: str = "cinematic") -> bool:
    """توليد موسيقى خلفية فعلية هادئة عبر FFmpeg."""
    try:
        from pptx_app.modules.document_studio import synthesize_ambient_music_wav
        synthesize_ambient_music_wav(out_wav, duration=duration, mood=mood)
        return out_wav.exists() and out_wav.stat().st_size > 1000
    except Exception as exc:
        logger.debug(f"Ambient music synthesis failed: {exc}")
        return False


def _build_check_board(job_dir: Path, scenes: List[Dict[str, Any]]) -> Path:
    check_path = job_dir / "e1" / "check.png"
    if Image is None:
        return check_path
    cw, ch = 480, 270
    cols = min(4, max(1, len(scenes)))
    rows = max(1, (len(scenes) + cols - 1) // cols)
    pad = 10
    board = Image.new("RGB", (cols * (cw + pad) + pad, rows * (ch + pad) + pad), (20, 24, 30))
    draw = ImageDraw.Draw(board)
    f_num = _find_arabic_font(28)

    for i, s in enumerate(scenes):
        p = job_dir / s["image_file"]
        if not p.exists():
            continue
        im = Image.open(p).convert("RGB").resize((cw, ch))
        x = pad + (i % cols) * (cw + pad)
        y = pad + (i // cols) * (ch + pad)
        board.paste(im, (x, y))
        draw.rounded_rectangle([(x + 8, y + 8), (x + 62, y + 48)], radius=8, fill=(14, 17, 23))
        draw.text((x + 35, y + 28), str(s["n"]), font=f_num, fill=(255, 214, 10), anchor="mm")

    board.save(str(check_path), "PNG")
    return check_path


def _render_mp4(
    job_dir: Path,
    scenes: List[Dict[str, Any]],
    width: int,
    height: int,
    fps: int,
    style: str,
    music_enabled: bool,
    uploaded_audio_path: Optional[Path] = None,
) -> Path:
    out_mp4 = job_dir / "episode_1.mp4"
    ep_dir = job_dir / "e1"
    segment_paths: List[Path] = []
    preset = STYLE_PRESETS.get(style, STYLE_PRESETS["documentary"])
    total_video_dur = 0.0

    for idx, s in enumerate(scenes):
        img_path = job_dir / s["image_file"]
        wav_path = job_dir / s["audio_file"]
        probed = _probe_duration(wav_path) if wav_path.exists() else 0.0
        dur = max(2.4, (probed + 0.35) if probed > 0.4 else float(s.get("duration_sec") or 3.5))
        total_video_dur += dur

        seg_path = ep_dir / f"seg_{idx+1:03d}.mp4"
        composed_path = ep_dir / f"comp_{idx+1:03d}.png"
        if Image is not None and img_path.exists():
            im = Image.open(img_path).convert("RGB").resize((width, height))
            _draw_highlighted_rtl_subtitle(im, s["text"], s.get("highlight_word", ""), width, height)
            im.save(str(composed_path), "PNG")
        else:
            composed_path = img_path

        n_frames = max(1, int(round(dur * fps)))
        cam = s.get("camera", "zoom_in")
        if cam in ("zoom_out", "pan_left"):
            z_expr = "if(eq(on,1),1.07,max(1.0,zoom-0.00045))"
        else:
            z_expr = "min(zoom+0.00045,1.07)"
        vf = (
            f"zoompan=z='{z_expr}':d={n_frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps},"
            "format=yuv420p"
        )

        # تجهيز صوت المشهد بطول مطابق تماماً مع apad + atrim لمنع أي عدم تطابق في concat
        seg_wav = ep_dir / f"seg_a_{idx+1:03d}.wav"
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-i", str(wav_path),
                "-af", f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS",
                "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                str(seg_wav),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )

        cmd = [
            "ffmpeg", "-v", "error", "-y",
            "-loop", "1", "-i", str(composed_path),
            "-i", str(seg_wav),
            "-vf", vf,
            "-t", f"{dur:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            str(seg_path),
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
        segment_paths.append(seg_path)
        seg_wav.unlink(missing_ok=True)
        if composed_path != img_path:
            composed_path.unlink(missing_ok=True)

    concat_list = ep_dir / "concat_list.txt"
    concat_list.write_text("".join(f"file '{p.name}'\n" for p in segment_paths), encoding="utf-8")
    merged_tmp = ep_dir / "merged_tmp.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-c", "copy", "-movflags", "+faststart",
            str(merged_tmp),
        ],
        cwd=str(ep_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=True,
    )

    actual_dur = _probe_duration(merged_tmp) or total_video_dur

    # دمج الصوت المرفوع (مع توحيده وتمديده بـ apad دون قطع الفيديو) أو مزج الموسيقى الخلفية
    if uploaded_audio_path and uploaded_audio_path.exists():
        norm_up = ep_dir / "uploaded_norm.wav"
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-i", str(uploaded_audio_path),
                "-vn",
                "-af", f"apad=whole_dur={actual_dur:.3f},atrim=0:{actual_dur:.3f},afade=t=out:st={max(0.0, actual_dur - 0.6):.3f}:d=0.6",
                "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                str(norm_up),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-i", str(merged_tmp),
                "-i", str(norm_up),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-t", f"{actual_dur:.3f}", "-movflags", "+faststart",
                str(out_mp4),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )
        norm_up.unlink(missing_ok=True)
    elif music_enabled:
        music_wav = ep_dir / "bg_music.wav"
        if _synthesize_music_wav(music_wav, duration=actual_dur, mood=preset["mood"]):
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-i", str(merged_tmp),
                    "-i", str(music_wav),
                    "-filter_complex",
                    "[0:a]aresample=48000,aformat=channel_layouts=stereo,volume=1.0[v];"
                    "[1:a]aresample=48000,aformat=channel_layouts=stereo,volume=0.16[m];"
                    "[v][m]amix=inputs=2:duration=first:dropout_transition=1,alimiter=limit=0.95[aout]",
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                    "-t", f"{actual_dur:.3f}", "-movflags", "+faststart",
                    str(out_mp4),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                check=True,
            )
            music_wav.unlink(missing_ok=True)
        else:
            shutil.move(str(merged_tmp), str(out_mp4))
    else:
        shutil.move(str(merged_tmp), str(out_mp4))

    merged_tmp.unlink(missing_ok=True)
    for sp in segment_paths:
        sp.unlink(missing_ok=True)
    return out_mp4


def _build_bundle_zip(job_dir: Path, title: str) -> Path:
    zip_path = job_dir / f"{_safe_filename(title, 'project')}_bundle.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in ("series.txt", "montage.json", "montage.txt", "episode_1.mp4", "e1/story.txt", "e1/check.png"):
            p = job_dir / rel
            if p.exists():
                zf.write(p, arcname=rel)
    return zip_path


def _init_steps(width: int, height: int) -> List[Dict[str, Any]]:
    steps = []
    for sid, label, pct in PIPELINE_STEPS:
        shown_label = label.replace("(MP4)", f"({width}×{height} MP4)") if sid == "render_video" else label
        steps.append({
            "id": sid,
            "label": shown_label,
            "target_progress": pct,
            "status": "pending",
            "detail": "",
            "started_at": None,
            "finished_at": None,
        })
    return steps


def _persist_job_status(job_id: str, snapshot: Dict[str, Any]) -> None:
    try:
        job_dir = OUTPUTS_ROOT / _safe_job_id(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        clean_copy = {k: v for k, v in snapshot.items() if not k.startswith("_")}
        (job_dir / "status.json").write_text(json.dumps(clean_copy, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _emit_progress(job_id: str, snapshot: Dict[str, Any]) -> None:
    _persist_job_status(job_id, snapshot)
    if _SOCKETIO is None:
        return
    try:
        clean_copy = {k: v for k, v in snapshot.items() if not k.startswith("_")}
        _SOCKETIO.emit("text_to_video_progress", clean_copy)
    except Exception:
        pass


def _update_step(
    job_id: str,
    step_id: str,
    status: str,
    progress: Optional[int] = None,
    detail: str = "",
) -> None:
    snapshot: Optional[Dict[str, Any]] = None
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        now = _now_iso()
        for step in job["steps"]:
            if step["id"] == step_id:
                if status == "running" and not step["started_at"]:
                    step["started_at"] = now
                if status in ("done", "error"):
                    step["finished_at"] = now
                step["status"] = status
                if detail:
                    step["detail"] = detail
                if progress is None and status == "done":
                    progress = step["target_progress"]
                elif progress is None and status == "running":
                    progress = max(job["progress"], step["target_progress"] - 8)
                if status == "running":
                    job["current_step"] = step_id
                    job["current_step_label"] = step["label"]
                break
        if progress is not None:
            job["progress"] = max(0, min(100, int(progress)))
        if detail:
            job["logs"].append({"time": now, "step": step_id, "message": detail})
            job["logs"] = job["logs"][-80:]
        job["updated_at"] = now
        snapshot = json.loads(json.dumps(job, ensure_ascii=False))
    if snapshot:
        _emit_progress(job_id, snapshot)


def _run_job_pipeline(
    job_id: str,
    text: str,
    title: str,
    style: str,
    width: int,
    height: int,
    fps: int,
    voice_name: str,
    image_mode: str,
    music_enabled: bool,
    max_scenes: int,
    uploaded_audio_path: Optional[Path],
    uploaded_image_paths: List[Path],
) -> None:
    job_dir = OUTPUTS_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    ep_dir = job_dir / "e1"
    ep_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. تحليل النص وتقسيم المشاهد
        _update_step(job_id, "analyze_text", "running", 4, "جاري تحليل النص واستخراج المشاهد والأوصاف البصرية...")
        final_title, scenes, ai_provider = _split_plain_text_into_scenes(
            text, title=title, style=style, max_scenes=max_scenes
        )
        with _JOBS_LOCK:
            _JOBS[job_id]["title"] = final_title
            _JOBS[job_id]["scenes_count"] = len(scenes)
            _JOBS[job_id]["ai_provider"] = ai_provider
        _update_step(job_id, "analyze_text", "done", 12, f"تم تقسيم النص إلى {len(scenes)} مشهداً بعنوان «{final_title}» ({ai_provider}).")

        # 2. ملفات المسلسل / الفيلم الثقافي
        preset = STYLE_PRESETS.get(style, STYLE_PRESETS["documentary"])
        resolved_voice = voice_name if voice_name in _VALID_GEMINI_VOICES else preset["voice"]
        _update_step(job_id, "build_series", "running", 18, "جاري إنشاء series.txt و e1/story.txt...")
        _write_series_and_story_files(job_dir, final_title, style, resolved_voice, scenes)
        _update_step(job_id, "build_series", "done", 24, "تم إنشاء series.txt و e1/story.txt بنجاح.")

        # 3. ملفات المونتاج
        _update_step(job_id, "build_montage", "running", 29, "جاري إنشاء ملف المونتاج الزمني الأولي...")
        _write_montage_files(job_dir, final_title, style, scenes, width, height, fps, image_mode, music_enabled)
        _update_step(job_id, "build_montage", "done", 34, "تم إنشاء montage.json و montage.txt بنجاح.")

        # 4. تجهيز الصور الحقيقية لكل مشهد
        from pptx_app.modules.ai_router import call_studio_image_bytes
        aspect_ratio = "16:9" if width > height else ("9:16" if height > width else "1:1")
        used_urls: set = set()
        src_counts: Dict[str, int] = {}

        _update_step(job_id, "prepare_scenes", "running", 38, f"جاري تجهيز الصور الحقيقية ({len(scenes)} مشاهد · الوضع: {image_mode})...")
        for i, s in enumerate(scenes, start=1):
            out_img = job_dir / s["image_file"]
            img_saved = False

            # أولوية قصوى لصورة المستخدم المرفوعة لنفس المشهد
            if i - 1 < len(uploaded_image_paths) and uploaded_image_paths[i - 1].exists():
                raw_up = uploaded_image_paths[i - 1].read_bytes()
                if _compose_real_photo_frame(raw_up, out_img, width, height, s["n"]):
                    s["image_source"] = "user_upload"
                    s["image_ref"] = uploaded_image_paths[i - 1].name
                    img_saved = True

            # ثم مولد الصور الحقيقي الموحد (Gemini Image API إن توفّر مفتاح مدفوع -> Wikipedia/Wikimedia Commons)
            if not img_saved and image_mode != "card_only":
                img_bytes, img_src, img_ref = call_studio_image_bytes(
                    s["visual_prompt"],
                    photo_query=s["photo_query"],
                    aspect_ratio=aspect_ratio,
                    width=width,
                    mode=image_mode,
                    used_urls=used_urls,
                )
                if img_bytes and _compose_real_photo_frame(img_bytes, out_img, width, height, s["n"]):
                    s["image_source"] = img_src
                    s["image_ref"] = img_ref
                    img_saved = True

            # بديل احتياطي موثق بوضوح
            if not img_saved:
                _render_card_fallback(s, final_title, style, out_img, width, height)
                s["image_source"] = "card_fallback"
                s["image_ref"] = ""

            src_counts[s["image_source"]] = src_counts.get(s["image_source"], 0) + 1
            if i == 1 and out_img.exists():
                shutil.copy2(str(out_img), str(job_dir / "cast.png"))

            pct = 38 + int((i / max(1, len(scenes))) * 20)
            _update_step(job_id, "prepare_scenes", "running", pct, f"تم تجهيز صورة المشهد {i}/{len(scenes)} ({s['image_source']}).")

        summary_src = " · ".join(f"{k}: {v}" for k, v in src_counts.items())
        _update_step(job_id, "prepare_scenes", "done", 58, f"اكتمل تجهيز {len(scenes)} صورة ({summary_src}).")

        # 5. توليد التعليق الصوتي العربي
        audio_counts: Dict[str, int] = {}
        total_audio_sec = 0.0
        _update_step(job_id, "generate_voice", "running", 62, f"جاري توليد التعليق الصوتي العربي (النبرة: {resolved_voice})...")
        for i, s in enumerate(scenes, start=1):
            if uploaded_audio_path and uploaded_audio_path.exists():
                dur = _generate_silence_wav(job_dir / s["audio_file"], s["duration_sec"])
                a_src = "custom_audio_track"
            else:
                dur, a_src = _generate_scene_tts_wav(
                    s["text"], resolved_voice, job_dir / s["audio_file"], fallback_sec=s["duration_sec"]
                )
            s["duration_sec"] = round(dur, 2)
            s["audio_source"] = a_src
            audio_counts[a_src] = audio_counts.get(a_src, 0) + 1
            total_audio_sec += dur
            pct = 62 + int((i / max(1, len(scenes))) * 14)
            _update_step(job_id, "generate_voice", "running", pct, f"تم تجهيز صوت المشهد {i}/{len(scenes)} ({a_src}).")

        # تحديث ملف المونتاج بالمدد ومصادر الصور والصوت الفعلية
        _write_montage_files(job_dir, final_title, style, scenes, width, height, fps, image_mode, music_enabled)
        a_summary = " · ".join(f"{k}: {v}" for k, v in audio_counts.items())
        _update_step(job_id, "generate_voice", "done", 76, f"تم تجهيز الصوت ({a_summary} · ~{int(total_audio_sec)}ث).")

        # 6. لوحة المعاينة
        _update_step(job_id, "check_board", "running", 80, "جاري إنشاء لوحة المعاينة check.png...")
        _build_check_board(job_dir, scenes)
        _update_step(job_id, "check_board", "done", 84, "تم إنشاء لوحة المعاينة check.png بنجاح.")

        # 7. التصيير النهائي بـ FFmpeg
        _update_step(job_id, "render_video", "running", 88, f"جاري تصيير الفيديو ({width}×{height} @ {fps}fps) مع الترجمة المميزة والصوت...")
        video_path = _render_mp4(
            job_dir=job_dir,
            scenes=scenes,
            width=width,
            height=height,
            fps=fps,
            style=style,
            music_enabled=music_enabled and not (uploaded_audio_path and uploaded_audio_path.exists()),
            uploaded_audio_path=uploaded_audio_path,
        )
        _build_bundle_zip(job_dir, final_title)
        _update_step(job_id, "render_video", "done", 96, "تم تصيير الفيديو النهائي وحزمة ZIP بنجاح.")

        actual_dur = _probe_duration(video_path) or total_audio_sec
        size_mb = round(video_path.stat().st_size / (1024 * 1024), 2) if video_path.exists() else 0.0
        with _JOBS_LOCK:
            job = _JOBS[job_id]
            job["status"] = "completed"
            job["progress"] = 100
            job["current_step"] = "completed"
            job["current_step_label"] = "اكتمل إنشاء الفيديو وحزمة الملفات بنجاح"
            job["engine_used"] = f"FFmpeg + Pillow ({summary_src})"
            job["image_sources"] = src_counts
            job["audio_sources"] = audio_counts
            job["duration_sec"] = round(actual_dur, 2)
            job["video_size_mb"] = size_mb
            job["files"] = {
                "video": f"/api/studio/text_to_video/download/{job_id}/video",
                "montage_txt": f"/api/studio/text_to_video/download/{job_id}/montage_txt",
                "montage_json": f"/api/studio/text_to_video/download/{job_id}/montage_json",
                "series": f"/api/studio/text_to_video/download/{job_id}/series",
                "story": f"/api/studio/text_to_video/download/{job_id}/story",
                "check": f"/api/studio/text_to_video/download/{job_id}/check",
                "bundle": f"/api/studio/text_to_video/download/{job_id}/bundle",
            }
        _update_step(job_id, "completed", "done", 100, f"جاهز للعرض والتحميل ({round(actual_dur, 1)} ثانية · {size_mb} MB).")

    except Exception as exc:
        logger.error(f"Text-to-video job {job_id} failed: {exc}", exc_info=True)
        err_msg = str(exc)
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = err_msg
                job["updated_at"] = _now_iso()
                active_step = job.get("current_step") or "analyze_text"
            else:
                active_step = "analyze_text"
        _update_step(job_id, active_step, "error", detail=f"حدث خطأ: {err_msg}")


def start_text_to_video_job(
    text: str,
    title: str = "",
    style: str = "documentary",
    width: int = 1280,
    height: int = 720,
    fps: int = 24,
    voice_name: str = "Kore",
    image_mode: str = "auto",
    music_enabled: bool = True,
    max_scenes: int = 30,
    uploaded_audio_id: str = "",
    uploaded_image_ids: Optional[List[str]] = None,
) -> str:
    """إنشاء مهمة خلفية لتحويل النص العادي إلى فيديو + صور حقيقية + صوت + ملفات مونتاج."""
    _cleanup_old_jobs()

    clean_text = _strip_html_if_pasted(text)
    if not clean_text:
        raise ValueError("يرجى إدخال نص عادي أولاً لتحويله إلى فيديو.")

    if style not in STYLE_PRESETS:
        style = "documentary"
    clean_img_mode = (image_mode or "auto").strip().lower()
    if clean_img_mode not in _VALID_IMAGE_MODES:
        clean_img_mode = "auto"

    safe_w = max(640, min(1920, (int(width or 1280) & ~1) or 1280))
    safe_h = max(360, min(1920, (int(height or 720) & ~1) or 720))
    safe_fps = max(15, min(30, int(fps or 24)))
    safe_voice = voice_name if voice_name in _VALID_GEMINI_VOICES else STYLE_PRESETS[style]["voice"]

    uploaded_audio_path: Optional[Path] = None
    if uploaded_audio_id:
        safe_id = os.path.basename(uploaded_audio_id)
        cand = AUDIO_UPLOAD_DIR / safe_id
        if cand.exists() and cand.is_file():
            uploaded_audio_path = cand

    uploaded_image_paths: List[Path] = []
    for raw_id in (uploaded_image_ids or [])[:MAX_SCENES]:
        safe_id = os.path.basename(str(raw_id))
        cand = IMAGE_UPLOAD_DIR / safe_id
        if cand.exists() and cand.is_file():
            uploaded_image_paths.append(cand)

    job_id = uuid.uuid4().hex[:12]
    now = _now_iso()
    job_obj: Dict[str, Any] = {
        "job_id": job_id,
        "status": "running",
        "title": (title or "").strip() or "مشروع فيديو نصي جديد",
        "style": style,
        "style_label": STYLE_PRESETS[style]["label"],
        "image_mode": clean_img_mode,
        "resolution": f"{safe_w}x{safe_h}",
        "fps": safe_fps,
        "voice_name": safe_voice,
        "music_enabled": bool(music_enabled),
        "progress": 0,
        "current_step": "analyze_text",
        "current_step_label": PIPELINE_STEPS[0][1],
        "scenes_count": 0,
        "duration_sec": 0.0,
        "video_size_mb": 0.0,
        "engine_used": "",
        "ai_provider": "",
        "image_sources": {},
        "audio_sources": {},
        "error": "",
        "created_at": now,
        "updated_at": now,
        "steps": _init_steps(safe_w, safe_h),
        "logs": [{"time": now, "step": "queued", "message": "تم إنشاء المهمة وإضافتها إلى خط الإنتاج."}],
        "files": {},
        "_ts": time.time(),
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = job_obj
    _persist_job_status(job_id, job_obj)

    runner = _THREAD_FACTORY or threading.Thread
    th = runner(
        target=_run_job_pipeline,
        kwargs={
            "job_id": job_id,
            "text": clean_text,
            "title": title,
            "style": style,
            "width": safe_w,
            "height": safe_h,
            "fps": safe_fps,
            "voice_name": safe_voice,
            "image_mode": clean_img_mode,
            "music_enabled": bool(music_enabled),
            "max_scenes": max_scenes,
            "uploaded_audio_path": uploaded_audio_path,
            "uploaded_image_paths": uploaded_image_paths,
        },
        daemon=True,
    )
    th.start()
    return job_id


def get_text_to_video_job_status(job_id: str) -> Optional[Dict[str, Any]]:
    safe_id = _safe_job_id(job_id)
    if not safe_id:
        return None
    with _JOBS_LOCK:
        job = _JOBS.get(safe_id)
        if job:
            return {k: v for k, v in json.loads(json.dumps(job, ensure_ascii=False)).items() if not k.startswith("_")}
    # استرجاع الحالة من القرص بعد إعادة تشغيل الخادم
    st_file = OUTPUTS_ROOT / safe_id / "status.json"
    if st_file.exists():
        try:
            return json.loads(st_file.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def list_text_to_video_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    items_map: Dict[str, Dict[str, Any]] = {}
    with _JOBS_LOCK:
        for jid, j in _JOBS.items():
            items_map[jid] = {
                "job_id": j["job_id"],
                "title": j["title"],
                "status": j["status"],
                "progress": j["progress"],
                "current_step_label": j["current_step_label"],
                "scenes_count": j["scenes_count"],
                "created_at": j["created_at"],
                "files": j.get("files", {}),
                "image_sources": j.get("image_sources", {}),
            }
    if OUTPUTS_ROOT.exists():
        for d in OUTPUTS_ROOT.iterdir():
            if not d.is_dir() or d.name.startswith("_") or d.name in items_map:
                continue
            st_file = d / "status.json"
            if st_file.exists():
                try:
                    j = json.loads(st_file.read_text(encoding="utf-8"))
                    items_map[j["job_id"]] = {
                        "job_id": j["job_id"],
                        "title": j.get("title", ""),
                        "status": j.get("status", ""),
                        "progress": j.get("progress", 0),
                        "current_step_label": j.get("current_step_label", ""),
                        "scenes_count": j.get("scenes_count", 0),
                        "created_at": j.get("created_at", ""),
                        "files": j.get("files", {}),
                        "image_sources": j.get("image_sources", {}),
                    }
                except Exception:
                    continue
    items = sorted(items_map.values(), key=lambda x: x.get("created_at", ""), reverse=True)[:limit]
    return items


def save_uploaded_audio(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    if not file_bytes:
        raise ValueError("الملف الصوتي فارغ.")
    ext = Path(filename or "audio.mp3").suffix.lower() or ".mp3"
    if ext not in (".wav", ".mp3", ".m4a", ".ogg", ".aac", ".opus", ".flac", ".webm"):
        raise ValueError("صيغة الملف الصوتي غير مدعومة. استخدم WAV أو MP3 أو M4A أو OGG أو AAC.")
    audio_id = f"{uuid.uuid4().hex[:12]}.wav"
    raw_path = AUDIO_UPLOAD_DIR / f"raw_{uuid.uuid4().hex[:8]}{ext}"
    norm_path = AUDIO_UPLOAD_DIR / audio_id
    raw_path.write_bytes(file_bytes)
    try:
        dur = _normalize_to_wav_48k(raw_path, norm_path)
    except Exception as exc:
        norm_path.unlink(missing_ok=True)
        raise RuntimeError(f"تعذر معالجة الملف الصوتي: {exc}")
    finally:
        raw_path.unlink(missing_ok=True)
    return {"audio_id": audio_id, "filename": filename, "duration_seconds": round(dur, 2)}


def save_uploaded_scene_image(file_bytes: bytes, filename: str) -> Dict[str, str]:
    if not file_bytes:
        raise ValueError("ملف الصورة فارغ.")
    if Image is None:
        raise RuntimeError("مكتبة Pillow غير متاحة لمعالجة الصور.")
    try:
        im = Image.open(io.BytesIO(file_bytes)).convert("RGB")
    except Exception:
        raise ValueError("الملف المرفوع ليس صورة صالحة (استخدم JPG أو PNG أو WEBP).")
    image_id = f"{uuid.uuid4().hex[:12]}.png"
    out_path = IMAGE_UPLOAD_DIR / image_id
    im.save(str(out_path), "PNG")
    return {"image_id": image_id, "filename": filename}


def get_job_artifact_path(job_id: str, artifact: str) -> Optional[Tuple[Path, str, str]]:
    safe_job = _safe_job_id(job_id)
    if not safe_job:
        return None
    job_dir = (OUTPUTS_ROOT / safe_job).resolve()
    try:
        job_dir.relative_to(OUTPUTS_ROOT.resolve())
    except ValueError:
        return None
    if not job_dir.exists():
        return None
    mapping = {
        "video": (job_dir / "episode_1.mp4", f"video_{safe_job}.mp4", "video/mp4"),
        "montage_txt": (job_dir / "montage.txt", f"montage_{safe_job}.txt", "text/plain; charset=utf-8"),
        "montage_json": (job_dir / "montage.json", f"montage_{safe_job}.json", "application/json; charset=utf-8"),
        "series": (job_dir / "series.txt", f"series_{safe_job}.txt", "text/plain; charset=utf-8"),
        "story": (job_dir / "e1" / "story.txt", f"story_{safe_job}.txt", "text/plain; charset=utf-8"),
        "check": (job_dir / "e1" / "check.png", f"check_{safe_job}.png", "image/png"),
    }
    if artifact == "bundle":
        zips = list(job_dir.glob("*_bundle.zip"))
        if zips:
            return (zips[0], zips[0].name, "application/zip")
        return None
    item = mapping.get(artifact)
    if not item or not item[0].exists():
        return None
    return item


def get_text_to_video_capabilities() -> Dict[str, Any]:
    """فحص آمن لجاهزية محرك تحويل النص إلى فيديو والصور والصوت دون كشف أي أسرار."""
    from pptx_app.modules.ai_router import get_studio_ai_status
    ai_info = get_studio_ai_status()
    return {
        "ffmpeg_ready": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "pillow_ready": Image is not None,
        "arabic_raqm": _has_raqm(),
        "edge_tts_installed": bool(shutil.which("edge-tts")),
        "image_modes": [
            {"id": "auto", "label": "تلقائي ذكي (Gemini AI إن توفّر + صور حقيقية دائمة)"},
            {"id": "real_photo", "label": "صور فوتوغرافية حقيقية مجانية (Wikipedia/Wikimedia)"},
            {"id": "gemini_ai", "label": "توليد صور بالذكاء الاصطناعي (يتطلب مفتاح Gemini مدفوع)"},
            {"id": "card_only", "label": "بطاقات نصية سينمائية سريعة"},
        ],
        "ai": ai_info,
    }
