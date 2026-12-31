# -*- coding: utf-8 -*-
"""
text_to_song_engine.py — محرك تحويل النص وكلمات الأغاني إلى أغنية + كليب فيديو MP4
==================================================================================
يربط بدقة بمفاتيح الذكاء الموجودة في المشروع عبر pptx_app/modules/ai_router.py:
  1. تنظيم الكلمات وبناء وصف التلحين والمشاهد البصرية عبر Gemini النصي / Groq الاحتياطي.
  2. التلحين والغناء الحقيقي عبر Gemini Lyria (lyria-4 / lyria-3.5 / lyria-3-clip-preview)
     على v1beta/interactions — مع دعم التعديل متعدد الأدوار (previous_interaction_id)
     ورفع لحن مرجعي موسيقي بدون غناء (MP3/WAV).
  3. عند عدم توفر فوترة لنماذج Lyria على المفاتيح الحالية (أو اختيار وضع الأداء السريع):
     يعمل تلقائياً بوضع "أداء إلقائي/إنشادي تعبيري + خلفية إيقاعية متعددة الطبقات"
     باستخدام Gemini TTS المتاح فعلياً في مفاتيح المشروع + مولّد إيقاعات FFmpeg مخصص لكل نوع.
  4. بناء فيديو كليب MP4 متكامل بإعادة استخدام text_to_video_engine (صور حقيقية دائمة +
     حركة Ken Burns + شريط كلمات RTL بكلمة مميزة بالأصفر) متزامناً مع مدة الأغنية الفعلية.
"""

from __future__ import annotations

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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("text_to_song_engine")

BASE_DIR = Path(__file__).resolve().parent
OUTPUTS_ROOT = BASE_DIR / "pptx_app" / "outputs" / "_text_to_song"
REF_UPLOAD_DIR = OUTPUTS_ROOT / "_uploaded_references"
IMG_UPLOAD_DIR = OUTPUTS_ROOT / "_uploaded_images"
OUTPUTS_ROOT.mkdir(parents=True, exist_ok=True)
REF_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
IMG_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

JOB_TTL_SECONDS = 24 * 60 * 60
_JOBS_LOCK = threading.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_SOCKETIO: Any = None
_THREAD_FACTORY: Optional[Callable[..., threading.Thread]] = None

_VALID_GEMINI_VOICES = {"Kore", "Charon", "Puck", "Fenrir", "Zephyr"}

VOCAL_TYPES: Dict[str, Dict[str, str]] = {
    "male": {"label": "صوت رجالي منفرد", "en": "powerful expressive solo male Arabic vocalist"},
    "female": {"label": "صوت نسائي منفرد", "en": "expressive solo female Arabic vocalist"},
    "choir": {"label": "كورال / نشيد جماعي", "en": "epic Arabic choir and anthem ensemble vocals"},
    "duet": {"label": "دويتو (رجالي + نسائي)", "en": "emotional duet with alternating male and female Arabic vocalists"},
    "instrumental": {"label": "موسيقى فقط (بدون غناء)", "en": "purely instrumental arrangement with no vocals"},
}

VOCAL_TONES: Dict[str, Dict[str, str]] = {
    "powerful": {"label": "قوي ومهيب", "en": "commanding, heroic, resonant delivery", "tts_style": "ألقِ الكلمات بصوت قوي ومهيب وحماسي كنشيد مؤثر"},
    "warm": {"label": "دافئ وعاطفي", "en": "warm, intimate, emotional, heartfelt delivery", "tts_style": "ألقِ الكلمات بصوت دافئ وعاطفي وهادئ بنبرة شجن"},
    "tarab": {"label": "طربي شرقي", "en": "classical Arabic tarab singing with rich maqam ornamentation", "tts_style": "ألقِ الكلمات بإحساس طربي شرقي متأنٍ ومؤثر"},
    "bright": {"label": "حيوي ومبهج", "en": "energetic, joyful, uplifting bright vocal tone", "tts_style": "ألقِ الكلمات بحيوية وبهجة ونشاط وإيقاع واضح"},
    "fast": {"label": "سريع / راب إيقاعي", "en": "rhythmic fast-flow spoken/sung Arabic rap cadence", "tts_style": "ألقِ الكلمات بإيقاع سريع وحاسم ومتماسك مثل الراب"},
}

INSTRUMENTS_CATALOG: Dict[str, Dict[str, str]] = {
    "oud": {"label": "عود", "en": "Arabic oud"},
    "qanun": {"label": "قانون", "en": "qanun zither"},
    "ney": {"label": "ناي", "en": "expressive ney flute"},
    "violin": {"label": "كمان شرقي", "en": "sweeping eastern violins"},
    "darbuka": {"label": "دربوكة ودفوف", "en": "darbuka and Arabic frame drums"},
    "epic_drums": {"label": "طبول قوية / مارش", "en": "cinematic booming percussion and march drums"},
    "piano": {"label": "بيانو", "en": "emotive grand piano"},
    "guitar": {"label": "غيتار", "en": "acoustic guitar"},
    "orchestra": {"label": "أوركسترا ووتريات", "en": "full lush orchestral strings and brass"},
    "synth": {"label": "إلكترونيك / سينث", "en": "modern punchy synth bass and electronic drums"},
}

GENRE_PRESETS: Dict[str, Dict[str, Any]] = {
    "enthusiastic": {
        "label": "حماسية / تحفيزية",
        "en_genre": "epic motivational Arabic pop-orchestral anthem",
        "default_vocal_type": "male",
        "default_vocal_tone": "powerful",
        "default_tts_voice": "Fenrir",
        "default_instruments": ["epic_drums", "orchestra", "oud"],
        "default_bpm": 126,
        "bpm_min": 112,
        "bpm_max": 140,
        "video_style": "cinematic",
        "mood_desc": "energetic, triumphant, rising momentum, inspiring",
        "tts_style": "ألقِ الأبيات بنبرة حماسية متصاعدة وواثقة ومليئة بالطاقة والإصرار",
        "beat_profile": {
            "chords": [(146.83, 220.00, 293.66), (116.54, 174.61, 233.08), (130.81, 196.00, 261.63), (110.00, 164.81, 220.00)],
            "kick_strength": 0.42,
            "hat_strength": 0.14,
            "pad_gain": 0.18,
        },
    },
    "patriotic": {
        "label": "وطنية",
        "en_genre": "grand patriotic Arabic national anthem with marching orchestral arrangement",
        "default_vocal_type": "choir",
        "default_vocal_tone": "powerful",
        "default_tts_voice": "Charon",
        "default_instruments": ["epic_drums", "orchestra", "oud"],
        "default_bpm": 104,
        "bpm_min": 88,
        "bpm_max": 120,
        "video_style": "documentary",
        "mood_desc": "noble, proud, majestic, dignified, unifying",
        "tts_style": "ألقِ الكلمات بصوت وطني مهيب وفخور ورزين يبعث على العزة والانتماء",
        "beat_profile": {
            "chords": [(130.81, 196.00, 261.63), (174.61, 220.00, 261.63), (196.00, 246.94, 293.66), (130.81, 196.00, 329.63)],
            "kick_strength": 0.40,
            "hat_strength": 0.10,
            "pad_gain": 0.22,
        },
    },
    "dance": {
        "label": "رقص / أفراح",
        "en_genre": "upbeat celebratory Arabic dance-pop party track",
        "default_vocal_type": "duet",
        "default_vocal_tone": "bright",
        "default_tts_voice": "Puck",
        "default_instruments": ["darbuka", "synth", "violin"],
        "default_bpm": 128,
        "bpm_min": 116,
        "bpm_max": 144,
        "video_style": "cultural",
        "mood_desc": "festive, joyful, danceable, clapping energy, radiant",
        "tts_style": "ألقِ الكلمات بمرح وحيوية عالية وإيقاع راقص احتفالي مبهج",
        "beat_profile": {
            "chords": [(164.81, 246.94, 329.63), (146.83, 220.00, 293.66), (130.81, 196.00, 261.63), (146.83, 220.00, 293.66)],
            "kick_strength": 0.50,
            "hat_strength": 0.20,
            "pad_gain": 0.16,
        },
    },
    "sad": {
        "label": "حزينة / شجن",
        "en_genre": "deeply emotional slow Arabic ballad",
        "default_vocal_type": "male",
        "default_vocal_tone": "warm",
        "default_tts_voice": "Kore",
        "default_instruments": ["piano", "ney", "violin"],
        "default_bpm": 70,
        "bpm_min": 56,
        "bpm_max": 84,
        "video_style": "cultural",
        "mood_desc": "melancholic, tender, reflective, nostalgic, spacious reverb",
        "tts_style": "ألقِ الكلمات ببطء وهدوء وحزن صادق ونبرة شجن عميقة ومتأثرة",
        "beat_profile": {
            "chords": [(110.00, 164.81, 261.63), (146.83, 174.61, 220.00), (130.81, 196.00, 246.94), (110.00, 164.81, 220.00)],
            "kick_strength": 0.16,
            "hat_strength": 0.04,
            "pad_gain": 0.24,
        },
    },
    "romantic": {
        "label": "رومانسية",
        "en_genre": "warm romantic contemporary Arabic love song",
        "default_vocal_type": "female",
        "default_vocal_tone": "tarab",
        "default_tts_voice": "Zephyr",
        "default_instruments": ["oud", "guitar", "violin"],
        "default_bpm": 84,
        "bpm_min": 70,
        "bpm_max": 100,
        "video_style": "cultural",
        "mood_desc": "tender, dreamy, loving, silky harmonies",
        "tts_style": "ألقِ الكلمات بصوت دافئ رقيق وحالم ومليء بالمحبة والسكينة",
        "beat_profile": {
            "chords": [(174.61, 220.00, 261.63), (130.81, 196.00, 246.94), (146.83, 174.61, 220.00), (116.54, 174.61, 233.08)],
            "kick_strength": 0.22,
            "hat_strength": 0.07,
            "pad_gain": 0.22,
        },
    },
    "shaila": {
        "label": "شيلة / تراثية عربية",
        "en_genre": "traditional Gulf Arabic shaila chant with heavy rhythmic frame drums and claps",
        "default_vocal_type": "choir",
        "default_vocal_tone": "powerful",
        "default_tts_voice": "Charon",
        "default_instruments": ["darbuka", "oud"],
        "default_bpm": 112,
        "bpm_min": 96,
        "bpm_max": 128,
        "video_style": "documentary",
        "mood_desc": "authentic Arabian desert heritage, proud rhythmic chant",
        "tts_style": "ألقِ الأبيات بنبرة شيلة عربية أصيلة متزنة وقوية ذات إيقاع واضح",
        "beat_profile": {
            "chords": [(146.83, 220.00, 293.66), (146.83, 196.00, 293.66), (130.81, 196.00, 261.63), (146.83, 220.00, 293.66)],
            "kick_strength": 0.44,
            "hat_strength": 0.16,
            "pad_gain": 0.15,
        },
    },
    "rap": {
        "label": "راب / إيقاع سريع",
        "en_genre": "modern Arabic hip-hop rap with deep sub-bass and crisp boom-bap trap percussion",
        "default_vocal_type": "male",
        "default_vocal_tone": "fast",
        "default_tts_voice": "Puck",
        "default_instruments": ["synth", "epic_drums"],
        "default_bpm": 96,
        "bpm_min": 82,
        "bpm_max": 118,
        "video_style": "cinematic",
        "mood_desc": "confident, sharp rhythm, urban modern groove, punchy drums",
        "tts_style": "ألقِ الكلمات بإيقاع راب عربي سريع وحاد وواثق وموزون",
        "beat_profile": {
            "chords": [(110.00, 164.81, 220.00), (103.83, 155.56, 207.65), (98.00, 146.83, 196.00), (110.00, 164.81, 220.00)],
            "kick_strength": 0.52,
            "hat_strength": 0.22,
            "pad_gain": 0.12,
        },
    },
    "kids": {
        "label": "أطفال / تربوية",
        "en_genre": "cheerful educational Arabic children song with playful light percussion and piano",
        "default_vocal_type": "female",
        "default_vocal_tone": "bright",
        "default_tts_voice": "Zephyr",
        "default_instruments": ["piano", "guitar", "darbuka"],
        "default_bpm": 112,
        "bpm_min": 96,
        "bpm_max": 128,
        "video_style": "cartoon",
        "mood_desc": "playful, educational, clear pronunciation, happy, innocent",
        "tts_style": "ألقِ الكلمات بصوت واضح ولطيف ومبهج ومحبب للأطفال",
        "beat_profile": {
            "chords": [(261.63, 329.63, 392.00), (196.00, 246.94, 293.66), (220.00, 261.63, 329.63), (174.61, 220.00, 261.63)],
            "kick_strength": 0.28,
            "hat_strength": 0.14,
            "pad_gain": 0.18,
        },
    },
}


def configure_engine(socketio=None, thread_factory=None) -> None:
    global _SOCKETIO, _THREAD_FACTORY
    if socketio is not None:
        _SOCKETIO = socketio
    if thread_factory is not None:
        _THREAD_FACTORY = thread_factory


def get_presets_payload() -> Dict[str, Any]:
    genres = []
    for k, v in GENRE_PRESETS.items():
        genres.append({
            "id": k,
            "label": v["label"],
            "default_vocal_type": v["default_vocal_type"],
            "default_vocal_tone": v["default_vocal_tone"],
            "default_tts_voice": v["default_tts_voice"],
            "default_instruments": v["default_instruments"],
            "default_bpm": v["default_bpm"],
            "bpm_min": v["bpm_min"],
            "bpm_max": v["bpm_max"],
            "video_style": v["video_style"],
        })
    return {
        "genres": genres,
        "vocal_types": [{"id": k, "label": v["label"]} for k, v in VOCAL_TYPES.items()],
        "vocal_tones": [{"id": k, "label": v["label"]} for k, v in VOCAL_TONES.items()],
        "instruments": [{"id": k, "label": v["label"]} for k, v in INSTRUMENTS_CATALOG.items()],
        "tts_voices": [
            {"id": "Charon", "label": "Charon (رجالي عميق مهيب)"},
            {"id": "Fenrir", "label": "Fenrir (رجالي قوي حماسي)"},
            {"id": "Puck", "label": "Puck (حيوي إيقاعي سريع)"},
            {"id": "Kore", "label": "Kore (دافئ هادئ شجي)"},
            {"id": "Zephyr", "label": "Zephyr (ناعم متوازن مشرق)"},
        ],
    }


def get_sample_lyrics() -> Dict[str, str]:
    return {
        "title": "فجر العزيمة",
        "genre": "enthusiastic",
        "lyrics": (
            "[Intro]\n"
            "في قلب الليل يولد نور، ومع كل خطوة يقترب الحلم\n\n"
            "[Verse 1]\n"
            "قمنا نخطو نحو القمم، نحمل فكراً يعلو السحاب\n"
            "لا يوقفنا طول الطريق، ولا نخشى صعب الصعاب\n\n"
            "[Chorus]\n"
            "يا فجر العزيمة أشرق فينا، واكتب أسماءنا في المجد\n"
            "معاً نبني الغد بأيدينا، ونصنع من أحلامنا وعد\n\n"
            "[Verse 2]\n"
            "صوت الأمل يجمع قلوبنا، والعلم نور يهدي الخطى\n"
            "كل إنجاز يبدأ بفكرة، تزرع خيراً في كل مدى\n\n"
            "[Outro]\n"
            "يا فجر العزيمة أشرق فينا، فالمستقبل ينادينا"
        ),
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_job_id(job_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(job_id or ""))
    return clean[:48]


def _safe_filename(name: str, fallback: str = "song_studio") -> str:
    cleaned = re.sub(r"[^\w\u0600-\u06FF\- ]+", "_", (name or "").strip()).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)[:64]
    return cleaned or fallback


def _cleanup_old_jobs(max_age_seconds: int = JOB_TTL_SECONDS) -> None:
    now = time.time()
    for base in (OUTPUTS_ROOT, REF_UPLOAD_DIR, IMG_UPLOAD_DIR):
        if not base.exists():
            continue
        for entry in base.iterdir():
            if entry.name.startswith("_uploaded_"):
                continue
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
            except Exception:
                pass


def _probe_duration(path: Path) -> float:
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        val = float((r.stdout or "").strip())
        return val if val > 0.2 else 0.0
    except Exception:
        return 0.0


def _split_lyrics_sections(raw_lyrics: str) -> List[Dict[str, str]]:
    """تقسيم نص الكلمات إلى مقاطع منظمة حسب الوسوم [Verse] / [Chorus] أو الأسطر."""
    txt = (raw_lyrics or "").replace("\r\n", "\n").strip()
    if not txt:
        return []
    tag_re = re.compile(r"^\s*\[([^\]]{1,40})\]\s*$")
    sections: List[Dict[str, str]] = []
    cur_tag = "Verse"
    cur_lines: List[str] = []

    for ln in txt.splitlines():
        m = tag_re.match(ln)
        if m:
            if cur_lines:
                sections.append({"tag": cur_tag, "text": "\n".join(cur_lines).strip()})
                cur_lines = []
            cur_tag = m.group(1).strip()
        elif ln.strip():
            cur_lines.append(ln.strip())
        elif cur_lines:
            sections.append({"tag": cur_tag, "text": "\n".join(cur_lines).strip()})
            cur_lines = []
    if cur_lines:
        sections.append({"tag": cur_tag, "text": "\n".join(cur_lines).strip()})

    return [s for s in sections if s["text"]]


def _build_song_blueprint(
    title: str,
    raw_lyrics: str,
    genre_id: str,
    vocal_type: str,
    vocal_tone: str,
    instruments: List[str],
    bpm: int,
    duration_sec: int,
    custom_notes: str = "",
) -> Tuple[Dict[str, Any], str]:
    """
    استخدام مفاتيح Gemini النصية (أو Groq) لتنظيم الكلمات بدقة وتجهيز:
      1) music_prompt: وصف تلحين إنجليزي احترافي لـ Lyria 4.
      2) structured_lyrics: الكلمات المنظمة دون حذف أو تحريف.
      3) scenes: مشاهد فيديو مناسبة لكلمات الأغنية مع photo_query إنجليزي للصور الحقيقية.
    """
    preset = GENRE_PRESETS.get(genre_id, GENRE_PRESETS["enthusiastic"])
    vt = VOCAL_TYPES.get(vocal_type, VOCAL_TYPES[preset["default_vocal_type"]])
    vtn = VOCAL_TONES.get(vocal_tone, VOCAL_TONES[preset["default_vocal_tone"]])
    inst_en = [INSTRUMENTS_CATALOG[i]["en"] for i in instruments if i in INSTRUMENTS_CATALOG]
    if not inst_en:
        inst_en = [INSTRUMENTS_CATALOG[i]["en"] for i in preset["default_instruments"] if i in INSTRUMENTS_CATALOG]

    fallback_sections = _split_lyrics_sections(raw_lyrics)
    structured_fallback = "\n\n".join(f"[{s['tag']}]\n{s['text']}" for s in fallback_sections) or raw_lyrics.strip()

    default_prompt = (
        f"Create a {duration_sec}-second {preset['en_genre']} at {bpm} BPM. "
        f"Mood: {preset['mood_desc']}. "
        f"Instrumentation: {', '.join(inst_en)}. "
        f"Vocals: {vt['en']}, {vtn['en']}. "
        + (f"Extra direction: {custom_notes.strip()}. " if custom_notes.strip() else "")
        + (
            "Strictly instrumental track with no singing or spoken lyrics."
            if vocal_type == "instrumental"
            else f"Sing these exact Arabic lyrics clearly with natural melodic phrasing:\n{structured_fallback}"
        )
    )

    prompt = (
        "أنت مخرج موسيقي ومرئي عربي. أعد كائن JSON فقط بدون أي نص خارجه.\n"
        "المطلوب:\n"
        "1) حافظ على كلمات المستخدم العربية الأصلية دون تغييرها أو اختصارها في structured_lyrics.\n"
        "2) اكتب music_prompt باللغة الإنجليزية يصف التوزيع الموسيقي والغناء بدقة لنموذج Lyria.\n"
        "3) قسّم الأغنية إلى 4-10 مشاهد بصرية في scenes، ولكل مشهد:\n"
        '   - text: سطر أو سطران من الكلمات الأصلية العربية (لا تزيد عن 110 حرفاً).\n'
        '   - visual_prompt: وصف مشهد بصري إنجليزي سينمائي يلائم المعنى.\n'
        '   - photo_query: 2-3 كلمات إنجليزية ملموسة للبحث عن صورة فوتوغرافية حقيقية في ويكيبيديا (مثل "sunrise desert mountains" أو "arabic orchestra stage").\n'
        '   - highlight_word: كلمة واحدة مميزة من النص العربي.\n'
        f"العنوان: {title}\n"
        f"النوع: {preset['label']} ({preset['en_genre']})\n"
        f"نوع الصوت: {vt['label']} ({vt['en']})\n"
        f"طابع الصوت: {vtn['label']} ({vtn['en']})\n"
        f"الآلات: {', '.join(inst_en)}\n"
        f"السرعة: {bpm} BPM | المدة المستهدفة: {duration_sec} ثانية\n"
        f"ملاحظات إضافية: {custom_notes or 'لا يوجد'}\n"
        f"الكلمات:\n{raw_lyrics.strip()[:4500]}\n\n"
        "صيغة JSON المطلوبة:\n"
        '{"structured_lyrics": "...", "music_prompt": "...", "scenes": [{"text": "...", "visual_prompt": "...", "photo_query": "...", "highlight_word": "..."}]}'
    )

    used_model = "local_planner"
    parsed: Optional[Dict[str, Any]] = None
    try:
        from pptx_app.modules.ai_router import call_studio_ai_json
        res_obj, used_model = call_studio_ai_json(prompt, max_tokens=3000, temperature=0.35, timeout_total=32.0)
        if isinstance(res_obj, dict):
            parsed = res_obj
    except Exception as exc:
        logger.debug(f"Song blueprint AI fallback: {exc}")

    structured_lyrics = structured_fallback
    music_prompt = default_prompt
    scenes: List[Dict[str, Any]] = []

    if parsed:
        if isinstance(parsed.get("structured_lyrics"), str) and parsed["structured_lyrics"].strip():
            structured_lyrics = parsed["structured_lyrics"].strip()
        if isinstance(parsed.get("music_prompt"), str) and len(parsed["music_prompt"].strip()) > 30:
            ai_mp = parsed["music_prompt"].strip()
            if vocal_type != "instrumental" and raw_lyrics.strip()[:25] not in ai_mp:
                music_prompt = f"{ai_mp}\n\nSing these exact Arabic lyrics clearly with natural melodic phrasing:\n{structured_lyrics}"
            else:
                music_prompt = ai_mp
        raw_scenes = parsed.get("scenes")
        if isinstance(raw_scenes, list):
            for idx, item in enumerate(raw_scenes[:16], 1):
                if not isinstance(item, dict):
                    continue
                t = str(item.get("text") or "").strip()
                if not t:
                    continue
                hl = str(item.get("highlight_word") or "").strip()
                if not hl or hl not in t:
                    words = [w for w in re.split(r"\s+", t) if len(w) >= 3]
                    hl = words[min(1, len(words) - 1)] if words else ""
                scenes.append({
                    "id": idx,
                    "text": t,
                    "visual_prompt": str(item.get("visual_prompt") or f"cinematic {preset['en_genre']} music video scene").strip(),
                    "photo_query": str(item.get("photo_query") or "arabic concert stage lighting").strip(),
                    "highlight_word": hl,
                })

    if not scenes:
        for idx, sec in enumerate(fallback_sections[:12] or [{"tag": "Verse", "text": raw_lyrics.strip()[:140]}], 1):
            t = re.sub(r"\s+", " ", sec["text"]).strip()[:140]
            words = [w for w in re.split(r"\s+", t) if len(w) >= 3]
            scenes.append({
                "id": idx,
                "text": t,
                "visual_prompt": f"cinematic {preset['en_genre']} scene, atmospheric lighting, dramatic composition",
                "photo_query": {
                    "patriotic": "flag sunrise monument",
                    "dance": "concert lights celebration",
                    "sad": "rainy night window",
                    "romantic": "sunset ocean silhouette",
                    "shaila": "desert dunes sunset",
                    "rap": "city skyline night",
                    "kids": "colorful balloons playground",
                }.get(genre_id, "golden sunrise mountains"),
                "highlight_word": words[min(1, len(words) - 1)] if words else "",
            })

    return {
        "structured_lyrics": structured_lyrics,
        "music_prompt": music_prompt,
        "scenes": scenes,
    }, (used_model or "local_planner")


def _synthesize_genre_beat_wav(out_wav: Path, duration: float, genre_id: str, bpm: int) -> bool:
    """
    توليد إيقاع موسيقي متعدد الطبقات عبر FFmpeg مخصص لكل نوع أغنية وبسرعة BPM الفعلية
    (كوردات هارمونية + بيس + ضربة كيك/دف + هاي-هات) للاستخدام في وضع الأداء الفوري الاحتياطي.
    """
    dur = max(3.0, min(320.0, float(duration or 20.0)))
    safe_bpm = max(55, min(160, int(bpm or 110)))
    beat_hz = safe_bpm / 60.0
    preset = GENRE_PRESETS.get(genre_id, GENRE_PRESETS["enthusiastic"])
    bp = preset["beat_profile"]
    chords = bp["chords"]
    kick_g = bp["kick_strength"]
    hat_g = bp["hat_strength"]
    pad_g = bp["pad_gain"]

    # اختيار الكورد المتغير كل 4 نبضات
    bar_sec = 4.0 / beat_hz
    f1_expr = (
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec:.3f}),{chords[0][0]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*2:.3f}),{chords[1][0]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*3:.3f}),{chords[2][0]:.2f},{chords[3][0]:.2f})))"
    )
    f2_expr = (
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec:.3f}),{chords[0][1]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*2:.3f}),{chords[1][1]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*3:.3f}),{chords[2][1]:.2f},{chords[3][1]:.2f})))"
    )
    f3_expr = (
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec:.3f}),{chords[0][2]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*2:.3f}),{chords[1][2]:.2f},"
        f"if(lt(mod(t,{bar_sec*4:.3f}),{bar_sec*3:.3f}),{chords[2][2]:.2f},{chords[3][2]:.2f})))"
    )

    beat_phase = f"mod(t*{beat_hz:.4f},1)"
    off_phase = f"mod(t*{beat_hz:.4f}+0.5,1)"
    # ضربة كيك/دف عميقة + نبض بيس + كورد دافئ + إيقاع سريع
    expr = (
        f"{kick_g:.3f}*sin(2*PI*(58+95*exp(-18*{beat_phase}))*{beat_phase})*exp(-10*{beat_phase})"
        f"+{hat_g:.3f}*sin(2*PI*3800*t)*exp(-48*{off_phase})"
        f"+{pad_g:.3f}*(0.52*sin(2*PI*({f1_expr})*t)+0.28*sin(2*PI*({f2_expr})*t)+0.20*sin(2*PI*({f3_expr})*t))"
        f"*(0.65+0.35*sin(2*PI*{beat_hz*0.5:.4f}*t))"
    )
    fade_out_st = max(0.0, dur - 1.2)
    af = (
        f"highpass=f=42,lowpass=f=6800,"
        f"aecho=0.75:0.55:38:0.22,"
        f"afade=t=in:st=0:d=0.6,"
        f"afade=t=out:st={fade_out_st:.3f}:d=1.2,"
        f"alimiter=limit=0.9"
    )
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "lavfi",
                "-i", f"aevalsrc='{expr}':s=44100:d={dur:.3f}",
                "-af", af,
                "-ac", "2", "-ar", "44100",
                str(out_wav),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90,
        )
        return out_wav.exists() and out_wav.stat().st_size > 1000
    except Exception as exc:
        logger.debug(f"Genre beat synth failed: {exc}")
        return False


def _render_tts_performance_track(
    job_dir: Path,
    structured_lyrics: str,
    genre_id: str,
    vocal_type: str,
    vocal_tone: str,
    tts_voice: str,
    bpm: int,
    duration_sec: int,
    output_format: str,
) -> Tuple[Path, str, float, str]:
    """
    وضع الأداء الصوتي الفوري (باستخدام مفاتيح Gemini TTS النشطة في المشروع + إيقاع FFmpeg مخصص).
    ملاحظة صريحة: هذا أداء إلقائي/إنشادي تعبيري وليس غناءً طربياً من نموذج Lyria.
    """
    preset = GENRE_PRESETS.get(genre_id, GENRE_PRESETS["enthusiastic"])
    vt_tone = VOCAL_TONES.get(vocal_tone, VOCAL_TONES[preset["default_vocal_tone"]])
    safe_voice = tts_voice if tts_voice in _VALID_GEMINI_VOICES else preset["default_tts_voice"]

    out_ext = "wav" if output_format == "wav" else "mp3"
    final_track = job_dir / f"song.{out_ext}"

    if vocal_type == "instrumental":
        beat_wav = job_dir / "beat_only.wav"
        if not _synthesize_genre_beat_wav(beat_wav, float(duration_sec), genre_id, bpm):
            raise RuntimeError("تعذر توليد المسار الموسيقي عبر FFmpeg.")
        if out_ext == "wav":
            shutil.copy2(beat_wav, final_track)
        else:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(beat_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(final_track)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
            )
        beat_wav.unlink(missing_ok=True)
        return final_track, f"ffmpeg_instrumental:{genre_id}:{bpm}bpm", _probe_duration(final_track), "موسيقى إيقاعية مولّدة محلياً (مؤقتة — لا تحتوي غناء)."

    sections = _split_lyrics_sections(structured_lyrics)
    if not sections:
        sections = [{"tag": "Verse", "text": structured_lyrics.strip()[:800]}]

    sec_wavs: List[Path] = []
    style_hint = f"{preset['tts_style']} — {vt_tone['tts_style']}"
    from pptx_app.modules.ai_router import call_studio_tts_wav

    duet_pair = [safe_voice, "Zephyr" if safe_voice in ("Charon", "Fenrir", "Puck") else "Charon"]
    for idx, sec in enumerate(sections[:12], 1):
        sec_text = re.sub(r"\[[^\]]+\]", "", sec["text"]).strip()
        if not sec_text:
            continue
        chosen_voice = duet_pair[(idx - 1) % 2] if vocal_type == "duet" else safe_voice
        sec_wav = job_dir / f"vocal_{idx}.wav"
        try:
            call_studio_tts_wav(sec_text, sec_wav, voice_name=chosen_voice, style_instruction=style_hint)
            if sec_wav.exists() and sec_wav.stat().st_size > 100:
                sec_wavs.append(sec_wav)
        except Exception as exc:
            logger.warning(f"TTS vocal section {idx} failed: {exc}")

    if not sec_wavs:
        raise RuntimeError("تعذر توليد الصوت عبر Gemini TTS على المفاتيح المتاحة حالياً.")

    # دمج المقاطع مع فاصل موسيقي قصير بين كل مقطع
    gap_wav = job_dir / "gap_short.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", "0.85", "-ac", "2", "-ar", "44100", str(gap_wav),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
    )
    concat_list = job_dir / "vocal_concat.txt"
    norm_paths: List[Path] = []
    for i, w in enumerate(sec_wavs, 1):
        nw = job_dir / f"vocal_norm_{i}.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(w), "-ac", "2", "-ar", "44100", str(nw)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
        norm_paths.append(nw)
        w.unlink(missing_ok=True)

    lines = ["file '{}'".format(str(gap_wav).replace("'", "'\\''"))]
    for nw in norm_paths:
        lines.append("file '{}'".format(str(nw).replace("'", "'\\''")))
        lines.append("file '{}'".format(str(gap_wav).replace("'", "'\\''")))
    concat_list.write_text("\n".join(lines), encoding="utf-8")

    vocals_merged = job_dir / "vocals_merged.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c:a", "pcm_s16le", str(vocals_merged)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
    )
    for nw in norm_paths:
        nw.unlink(missing_ok=True)
    gap_wav.unlink(missing_ok=True)
    concat_list.unlink(missing_ok=True)

    total_dur = max(4.0, _probe_duration(vocals_merged) + 1.4)
    beat_wav = job_dir / "beat_bed.wav"
    has_beat = _synthesize_genre_beat_wav(beat_wav, total_dur, genre_id, bpm)

    codec_args = ["-c:a", "pcm_s16le"] if out_ext == "wav" else ["-c:a", "libmp3lame", "-b:a", "192k"]
    if has_beat:
        # إضافة لمسة صدى لطيفة للصوت + دمج الإيقاع الموسيقي بالخلفية
        fc = (
            "[0:a]aecho=0.8:0.5:42:0.18,volume=1.18[v];"
            "[1:a]volume=0.34[m];"
            "[v][m]amix=inputs=2:duration=longest:dropout_transition=2,alimiter=limit=0.95[aout]"
        )
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", str(vocals_merged),
                "-i", str(beat_wav),
                "-filter_complex", fc,
                "-map", "[aout]",
                "-t", f"{total_dur:.3f}",
                "-ar", "44100", "-ac", "2",
                *codec_args, str(final_track),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
        )
        beat_wav.unlink(missing_ok=True)
    else:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(vocals_merged), "-ar", "44100", "-ac", "2", *codec_args, str(final_track)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
        )
    vocals_merged.unlink(missing_ok=True)

    actual_dur = _probe_duration(final_track)
    note = (
        "تم إنتاج المسار بوضع الأداء الإلقائي/الإنشادي التعبيري عبر Gemini TTS مع إيقاع موسيقي مخصص للنوع "
        "(مفاتيح Gemini الحالية لا تتضمن فوترة لتشغيل نموذج الغناء الحقيقي Lyria-4؛ فور تفعيل مفتاح مدفوع يتحول تلقائياً للغناء الملحّن الكامل)."
    )
    return final_track, f"gemini_tts_performance:{safe_voice}", actual_dur, note


def _render_music_video_clip(
    job_dir: Path,
    title: str,
    genre_id: str,
    scenes: List[Dict[str, Any]],
    song_path: Path,
    song_duration: float,
    image_mode: str,
    uploaded_image_ids: List[str],
    width: int,
    height: int,
    fps: int,
) -> Tuple[Path, Path, Dict[str, int]]:
    """إعادة استخدام محرك text_to_video_engine لإنشاء كليب فيديو MP4 متزامن مع مدة الأغنية الفعلية."""
    import text_to_video_engine as ttv
    from pptx_app.modules.ai_router import call_studio_image_bytes

    preset = GENRE_PRESETS.get(genre_id, GENRE_PRESETS["enthusiastic"])
    video_style = preset["video_style"] if preset["video_style"] in ("documentary", "cultural", "cartoon") else "cultural"

    ep_dir = job_dir / "e1"
    ep_dir.mkdir(parents=True, exist_ok=True)

    safe_scenes: List[Dict[str, Any]] = []
    per_scene_dur = max(3.0, song_duration / max(1, len(scenes)))
    used_urls: set = set()
    img_counts: Dict[str, int] = {}

    def _burn_subtitle(frame_path: Path, lyric_text: str, hl_word: str) -> None:
        if getattr(ttv, "Image", None) is None or not frame_path.exists():
            return
        im = ttv.Image.open(str(frame_path)).convert("RGBA")
        ttv._draw_highlighted_rtl_subtitle(im, lyric_text, hl_word, width, height)
        im.convert("RGB").save(str(frame_path), "PNG")

    for idx, s in enumerate(scenes, 1):
        img_path = ep_dir / f"scene_{idx}.png"
        src_label = "card_fallback"
        ref_label = ""
        scene_obj = {
            "n": idx,
            "id": idx,
            "text": s["text"],
            "highlight_word": s.get("highlight_word", ""),
            "caption": s["text"],
            "duration_sec": round(per_scene_dur, 3),
            "camera_motion": "zoom_in" if idx % 3 == 1 else ("pan_right" if idx % 3 == 2 else "zoom_out"),
            "image_file": f"e1/scene_{idx}.png",
            "audio_file": f"e1/silent_{idx}.wav",
        }

        # 1) صورة مرفوعة من المستخدم بالترتيب
        if idx - 1 < len(uploaded_image_ids):
            uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(uploaded_image_ids[idx - 1]))
            up_cand = None
            for search_dir in (IMG_UPLOAD_DIR, ttv.IMG_UPLOAD_DIR):
                for m in search_dir.glob(f"{uid}.*"):
                    up_cand = m
                    break
                if up_cand:
                    break
            if up_cand and up_cand.exists():
                try:
                    ok = ttv._compose_real_photo_frame(up_cand.read_bytes(), img_path, width, height, idx)
                    if ok:
                        _burn_subtitle(img_path, s["text"], s.get("highlight_word", ""))
                        src_label = "user_upload"
                        ref_label = up_cand.name
                except Exception as exc:
                    logger.debug(f"user upload compose failed: {exc}")

        # 2) Gemini Image API (إن توفّر مفتاح مدفوع) أو Wikipedia/Wikimedia Commons الحقيقية
        if src_label == "card_fallback" and image_mode != "card_only":
            img_bytes, got_src, got_ref = call_studio_image_bytes(
                s.get("visual_prompt") or s["text"],
                photo_query=s.get("photo_query") or "arabic music concert",
                aspect_ratio="16:9" if width >= height else "9:16",
                width=width,
                mode=image_mode,
                used_urls=used_urls,
            )
            if img_bytes:
                try:
                    ok = ttv._compose_real_photo_frame(img_bytes, img_path, width, height, idx)
                    if ok:
                        _burn_subtitle(img_path, s["text"], s.get("highlight_word", ""))
                        src_label = got_src
                        ref_label = got_ref
                except Exception as exc:
                    logger.debug(f"fetched photo compose failed: {exc}")
                    src_label = "card_fallback"

        # 3) بطاقة سينمائية احتياطية واضحة
        if src_label == "card_fallback":
            ttv._render_card_fallback(scene_obj, title, video_style, img_path, width, height)

        img_counts[src_label] = img_counts.get(src_label, 0) + 1
        scene_obj["image_source"] = src_label
        scene_obj["image_ref"] = ref_label
        safe_scenes.append(scene_obj)
        ttv._generate_silence_wav(ep_dir / f"silent_{idx}.wav", per_scene_dur)

    # لوحة معاينة المشاهد
    check_path = ttv._build_check_board(job_dir, safe_scenes)
    final_check = job_dir / "check.png"
    if check_path.exists() and check_path != final_check:
        shutil.copy2(check_path, final_check)

    # تركيب الفيديو مع ملف الأغنية الفعلي
    out_mp4 = job_dir / "clip.mp4"
    seg_files: List[Path] = []
    for idx, s in enumerate(safe_scenes, 1):
        seg_mp4 = ep_dir / f"seg_{idx}.mp4"
        dur = max(2.5, float(s["duration_sec"]))
        total_frames = max(12, int(round(dur * fps)))
        motion = s["camera_motion"]
        if motion == "zoom_in":
            zp = f"zoompan=z='min(zoom+0.0012,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
        elif motion == "pan_right":
            zp = f"zoompan=z='1.08':x='if(eq(on,1),0,min(x+0.7,iw-iw/zoom))':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
        else:
            zp = f"zoompan=z='if(eq(on,1),1.12,max(1.0,zoom-0.0012))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-loop", "1", "-i", str(job_dir / s["image_file"]),
                "-vf", f"{zp},format=yuv420p",
                "-t", f"{dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-an", str(seg_mp4),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180,
        )
        seg_files.append(seg_mp4)

    concat_txt = ep_dir / "concat.txt"
    concat_txt.write_text("\n".join("file '{}'".format(str(p).replace("'", "'\\''")) for p in seg_files), encoding="utf-8")
    video_only = ep_dir / "video_only.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(video_only)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
    )
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(video_only),
            "-i", str(song_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
            "-af", f"apad=whole_dur={song_duration:.3f},atrim=0:{song_duration:.3f}",
            "-movflags", "+faststart",
            "-t", f"{song_duration:.3f}",
            str(out_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180,
    )
    for sf in seg_files:
        sf.unlink(missing_ok=True)
    video_only.unlink(missing_ok=True)
    concat_txt.unlink(missing_ok=True)
    return out_mp4, final_check, img_counts


def _build_bundle_zip(job_dir: Path, title: str, song_file: Path) -> Path:
    zip_path = job_dir / f"{_safe_filename(title, 'song')}_bundle.zip"
    include = [song_file, job_dir / "lyrics.txt", job_dir / "song_plan.json", job_dir / "clip.mp4", job_dir / "check.png"]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in include:
            if f.exists() and f.is_file():
                zf.write(f, arcname=f.name)
    return zip_path


def _init_steps(make_video: bool) -> List[Dict[str, Any]]:
    steps = [
        {"id": "plan", "label": "تنظيم الكلمات وبناء وصف التلحين", "status": "pending"},
        {"id": "music", "label": "توليد اللحن والغناء (Lyria / Gemini TTS)", "status": "pending"},
    ]
    if make_video:
        steps.append({"id": "video", "label": "تجهيز الصور الحقيقية ومونتاج كليب الفيديو MP4", "status": "pending"})
    steps.append({"id": "package", "label": "حفظ الملفات وتجهيز روابط التحميل والحزمة", "status": "pending"})
    return steps


def _persist_status(job_id: str, snap: Dict[str, Any]) -> None:
    try:
        jdir = OUTPUTS_ROOT / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "status.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _update_step(job_id: str, step_id: str, status: str, pct: int, message: str = "", log_line: str = "") -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        for st in job["steps"]:
            if st["id"] == step_id:
                st["status"] = status
                break
        job["progress"] = max(job.get("progress", 0), min(100, int(pct)))
        if message:
            job["message"] = message
        if log_line:
            job["logs"].append(f"[{datetime.now().strftime('%H:%M:%S')}] {log_line}")
            if len(job["logs"]) > 60:
                job["logs"] = job["logs"][-60:]
        job["updated_at"] = _now_iso()
        snap = json.loads(json.dumps(job))
    _persist_status(job_id, snap)
    if _SOCKETIO is not None:
        try:
            _SOCKETIO.emit("text_to_song_progress", snap)
        except Exception:
            pass


def _run_song_pipeline(
    job_id: str,
    *,
    title: str,
    raw_lyrics: str,
    genre_id: str,
    vocal_type: str,
    vocal_tone: str,
    tts_voice: str,
    instruments: List[str],
    bpm: int,
    duration_sec: int,
    output_format: str,
    generation_mode: str,
    custom_notes: str,
    reference_id: str,
    make_video: bool,
    image_mode: str,
    uploaded_image_ids: List[str],
    width: int,
    height: int,
    fps: int,
    previous_interaction_id: Optional[str] = None,
    edit_instruction: str = "",
) -> None:
    job_dir = OUTPUTS_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        # 1) التخطيط
        _update_step(job_id, "plan", "running", 12, "جاري تحليل الكلمات وبناء وصف التلحين والمشاهد...", "بدء التخطيط الموسيقي والمرئي")
        blueprint, planner_model = _build_song_blueprint(
            title, raw_lyrics, genre_id, vocal_type, vocal_tone, instruments, bpm, duration_sec, custom_notes
        )
        (job_dir / "lyrics.txt").write_text(blueprint["structured_lyrics"], encoding="utf-8")
        _update_step(job_id, "plan", "done", 28, "تم تنظيم الكلمات وبناء وصف التلحين.", f"نموذج التخطيط: {planner_model} | مشاهد مقترحة: {len(blueprint['scenes'])}")

        # 2) التلحين والغناء
        _update_step(job_id, "music", "running", 40, "جاري توليد اللحن والصوت...", f"الوضع: {generation_mode} | النوع: {genre_id} | {bpm} BPM")
        ref_bytes: Optional[bytes] = None
        ref_mime = "audio/wav"
        if reference_id and not previous_interaction_id:
            clean_ref = _safe_job_id(reference_id)
            for cand in REF_UPLOAD_DIR.glob(f"{clean_ref}.*"):
                ref_bytes = cand.read_bytes()
                ref_mime = "audio/wav" if cand.suffix.lower() == ".wav" else "audio/mpeg"
                break

        song_path: Optional[Path] = None
        audio_engine = ""
        interaction_id = ""
        music_note = ""
        actual_dur = 0.0
        lyria_err = ""

        if generation_mode in ("auto", "lyria_only"):
            from pptx_app.modules.ai_router import call_studio_music_bytes
            effective_prompt = edit_instruction.strip() if (previous_interaction_id and edit_instruction.strip()) else blueprint["music_prompt"]
            audio_bytes, mime_type, model_used, inter_id, returned_lyrics, err_reason = call_studio_music_bytes(
                effective_prompt,
                output_format=output_format,
                previous_interaction_id=previous_interaction_id,
                reference_audio_bytes=ref_bytes,
                reference_mime_type=ref_mime,
            )
            if audio_bytes:
                ext = "wav" if ("wav" in (mime_type or "").lower() or output_format == "wav") else "mp3"
                song_path = job_dir / f"song.{ext}"
                song_path.write_bytes(audio_bytes)
                audio_engine = model_used
                interaction_id = inter_id
                actual_dur = _probe_duration(song_path)
                if returned_lyrics and vocal_type != "instrumental":
                    (job_dir / "lyrics.txt").write_text(blueprint["structured_lyrics"] + "\n\n---\n" + returned_lyrics, encoding="utf-8")
                music_note = f"تم التلحين والغناء الحقيقي عبر {model_used}!"
            else:
                lyria_err = err_reason
                if generation_mode == "lyria_only":
                    raise RuntimeError(
                        "تعذر تشغيل نموذج الغناء الحقيقي Lyria على المفاتيح الحالية "
                        "(مفاتيح المشروع الحالية تعمل على الباقة المجانية للنصوص والصوت فقط، بينما يتطلب Lyria مفتاح Gemini مُفعّل عليه الفوترة). "
                        f"التفاصيل: {err_reason[:180]}"
                    )

        if song_path is None:
            _update_step(job_id, "music", "running", 52, "الانتقال إلى وضع الأداء الصوتي والإيقاعي الفوري بمفاتيح المشروع...", f"سبب تجاوز Lyria: {lyria_err or 'وضع الأداء المباشر'}")
            song_path, audio_engine, actual_dur, music_note = _render_tts_performance_track(
                job_dir=job_dir,
                structured_lyrics=blueprint["structured_lyrics"],
                genre_id=genre_id,
                vocal_type=vocal_type,
                vocal_tone=vocal_tone,
                tts_voice=tts_voice,
                bpm=bpm,
                duration_sec=duration_sec,
                output_format=output_format,
            )

        _update_step(job_id, "music", "done", 68 if make_video else 86, "تم إنتاج الملف الصوتي للأغنية بنجاح.", f"المحرّك: {audio_engine} | المدة: {actual_dur:.1f} ثانية")

        # 3) كليب الفيديو (اختياري)
        img_counts: Dict[str, int] = {}
        clip_path: Optional[Path] = None
        check_path: Optional[Path] = None
        if make_video:
            _update_step(job_id, "video", "running", 74, "جاري تجهيز الصور الحقيقية وبناء فيديو الكليب MP4...", f"دقة {width}×{height} @ {fps}fps")
            clip_path, check_path, img_counts = _render_music_video_clip(
                job_dir=job_dir,
                title=title,
                genre_id=genre_id,
                scenes=blueprint["scenes"],
                song_path=song_path,
                song_duration=max(3.0, actual_dur),
                image_mode=image_mode,
                uploaded_image_ids=uploaded_image_ids,
                width=width,
                height=height,
                fps=fps,
            )
            _update_step(job_id, "video", "done", 90, "تم إنتاج كليب الفيديو بنجاح.", f"مصادر الصور: {img_counts}")

        # 4) حفظ خطة الأغنية + الحزمة
        _update_step(job_id, "package", "running", 95, "جاري تجهيز الحزمة وروابط التحميل...", "ضغط الملفات")
        plan_doc = {
            "job_id": job_id,
            "title": title,
            "genre": genre_id,
            "genre_label": GENRE_PRESETS.get(genre_id, {}).get("label", genre_id),
            "vocal_type": vocal_type,
            "vocal_tone": vocal_tone,
            "tts_voice": tts_voice,
            "instruments": instruments,
            "bpm": bpm,
            "duration_sec": round(actual_dur, 2),
            "audio_engine": audio_engine,
            "audio_file": song_path.name,
            "interaction_id": interaction_id,
            "lyria_edit_supported": bool(interaction_id),
            "planner_model": planner_model,
            "music_prompt": blueprint["music_prompt"],
            "image_sources": img_counts,
            "has_video": bool(clip_path and clip_path.exists()),
            "note": music_note,
            "created_at": _now_iso(),
            "scenes": blueprint["scenes"],
        }
        (job_dir / "song_plan.json").write_text(json.dumps(plan_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        zip_path = _build_bundle_zip(job_dir, title, song_path)

        artifacts = {
            "audio": f"/api/studio/text_to_song/download/{job_id}/audio",
            "lyrics": f"/api/studio/text_to_song/download/{job_id}/lyrics",
            "plan": f"/api/studio/text_to_song/download/{job_id}/plan",
            "zip": f"/api/studio/text_to_song/download/{job_id}/zip",
        }
        if clip_path and clip_path.exists():
            artifacts["video"] = f"/api/studio/text_to_song/download/{job_id}/video"
        if check_path and check_path.exists():
            artifacts["check"] = f"/api/studio/text_to_song/download/{job_id}/check"

        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["status"] = "completed"
                job["progress"] = 100
                job["message"] = "اكتملت الأغنية وأصبحت جاهزة للاستماع والتحميل."
                job["audio_engine"] = audio_engine
                job["audio_format"] = song_path.suffix.lstrip(".")
                job["duration_sec"] = round(actual_dur, 2)
                job["interaction_id"] = interaction_id
                job["lyria_edit_supported"] = bool(interaction_id)
                job["has_video"] = bool(clip_path and clip_path.exists())
                job["image_sources"] = img_counts
                job["note"] = music_note
                job["artifacts"] = artifacts
                job["zip_name"] = zip_path.name
                job["updated_at"] = _now_iso()
                snap = json.loads(json.dumps(job))
        _update_step(job_id, "package", "done", 100, "اكتملت الأغنية بنجاح!", f"حجم الحزمة: {zip_path.stat().st_size // 1024} KB")
        _persist_status(job_id, snap)
    except Exception as exc:
        logger.error(f"Text-to-song job {job_id} failed: {exc}", exc_info=True)
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                job["message"] = f"تعذر إكمال المهمة: {exc}"
                job["updated_at"] = _now_iso()
                for st in job["steps"]:
                    if st["status"] == "running":
                        st["status"] = "error"
                snap = json.loads(json.dumps(job))
        _persist_status(job_id, snap)
        if _SOCKETIO is not None:
            try:
                _SOCKETIO.emit("text_to_song_progress", snap)
            except Exception:
                pass


def _spawn_job(fn: Callable[..., None], kwargs: Dict[str, Any]) -> None:
    if _THREAD_FACTORY is not None:
        t = _THREAD_FACTORY(target=fn, kwargs=kwargs, daemon=True)
    else:
        t = threading.Thread(target=fn, kwargs=kwargs, daemon=True)
    t.start()


def start_text_to_song_job(payload: Dict[str, Any]) -> Dict[str, Any]:
    _cleanup_old_jobs()
    raw_lyrics = str(payload.get("lyrics") or "").strip()
    genre_id = str(payload.get("genre") or "enthusiastic").strip().lower()
    if genre_id not in GENRE_PRESETS:
        genre_id = "enthusiastic"
    preset = GENRE_PRESETS[genre_id]

    vocal_type = str(payload.get("vocal_type") or preset["default_vocal_type"]).strip().lower()
    if vocal_type not in VOCAL_TYPES:
        vocal_type = preset["default_vocal_type"]
    if not raw_lyrics and vocal_type != "instrumental":
        raise ValueError("يرجى كتابة كلمات الأغنية أولاً (أو اختيار وضع موسيقى فقط).")
    if not raw_lyrics:
        raw_lyrics = "مقطوعة موسيقية بدون غناء"

    title = str(payload.get("title") or "").strip() or f"أغنية {preset['label']}"
    vocal_tone = str(payload.get("vocal_tone") or preset["default_vocal_tone"]).strip().lower()
    if vocal_tone not in VOCAL_TONES:
        vocal_tone = preset["default_vocal_tone"]
    tts_voice = str(payload.get("tts_voice") or preset["default_tts_voice"]).strip()
    if tts_voice not in _VALID_GEMINI_VOICES:
        tts_voice = preset["default_tts_voice"]

    raw_inst = payload.get("instruments")
    instruments = [str(i).strip() for i in raw_inst if str(i).strip() in INSTRUMENTS_CATALOG] if isinstance(raw_inst, list) else list(preset["default_instruments"])
    if not instruments:
        instruments = list(preset["default_instruments"])

    try:
        bpm = max(55, min(160, int(payload.get("bpm") or preset["default_bpm"])))
    except Exception:
        bpm = int(preset["default_bpm"])
    try:
        duration_sec = max(30, min(300, int(payload.get("duration_sec") or 60)))
    except Exception:
        duration_sec = 60

    output_format = "wav" if str(payload.get("output_format") or "mp3").strip().lower() == "wav" else "mp3"
    generation_mode = str(payload.get("generation_mode") or "auto").strip().lower()
    if generation_mode not in ("auto", "lyria_only", "tts_performance"):
        generation_mode = "auto"

    custom_notes = str(payload.get("custom_notes") or "").strip()[:400]
    reference_id = _safe_job_id(str(payload.get("reference_id") or ""))
    make_video = bool(payload.get("make_video", True))
    image_mode = str(payload.get("image_mode") or "auto").strip().lower()
    if image_mode not in ("auto", "real_photo", "gemini_ai", "card_only"):
        image_mode = "auto"
    raw_imgs = payload.get("uploaded_image_ids") or []
    uploaded_image_ids = [_safe_job_id(str(x)) for x in raw_imgs[:12] if x]

    res_key = str(payload.get("resolution") or "720p").strip().lower()
    width, height = (1920, 1080) if res_key == "1080p" else ((720, 1280) if res_key == "9:16" else (1280, 720))
    fps = 30 if str(payload.get("fps") or "24") == "30" else 24

    job_id = uuid.uuid4().hex[:12]
    job_obj = {
        "job_id": job_id,
        "title": title,
        "genre": genre_id,
        "genre_label": preset["label"],
        "vocal_type": vocal_type,
        "vocal_tone": vocal_tone,
        "tts_voice": tts_voice,
        "instruments": instruments,
        "bpm": bpm,
        "duration_target": duration_sec,
        "output_format": output_format,
        "generation_mode": generation_mode,
        "make_video": make_video,
        "lyrics": raw_lyrics,
        "status": "running",
        "progress": 5,
        "message": "تم استلام الطلب وبدء التجهيز...",
        "steps": _init_steps(make_video),
        "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] بدء مهمة الأغنية: {title}"],
        "artifacts": {},
        "error": "",
        "note": "",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = job_obj
    _persist_status(job_id, job_obj)

    _spawn_job(_run_song_pipeline, {
        "job_id": job_id,
        "title": title,
        "raw_lyrics": raw_lyrics,
        "genre_id": genre_id,
        "vocal_type": vocal_type,
        "vocal_tone": vocal_tone,
        "tts_voice": tts_voice,
        "instruments": instruments,
        "bpm": bpm,
        "duration_sec": duration_sec,
        "output_format": output_format,
        "generation_mode": generation_mode,
        "custom_notes": custom_notes,
        "reference_id": reference_id,
        "make_video": make_video,
        "image_mode": image_mode,
        "uploaded_image_ids": uploaded_image_ids,
        "width": width,
        "height": height,
        "fps": fps,
    })
    return {"job_id": job_id, "status": "running"}


def edit_text_to_song_job(source_job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """تعديل أغنية سابقة عبر previous_interaction_id (لـ Lyria 4) أو إعادة التوليد بتعليمات جديدة."""
    clean_src = _safe_job_id(source_job_id)
    src = get_text_to_song_job_status(clean_src)
    if not src:
        raise ValueError("لم يتم العثور على المهمة الأصلية.")
    instruction = str(payload.get("instruction") or "").strip()
    if not instruction:
        raise ValueError("يرجى كتابة التعديل المطلوب (مثال: ارفع الحماس في اللازمة وأضف دفوفاً).")

    new_bpm = int(payload.get("bpm") or src.get("bpm") or 110)
    new_voice = str(payload.get("tts_voice") or src.get("tts_voice") or "Charon")
    make_video = bool(payload.get("make_video", src.get("make_video", True)))
    prev_id = str(src.get("interaction_id") or "").strip() or None
    mode = "lyria_only" if prev_id else str(payload.get("generation_mode") or "auto")

    new_job_id = uuid.uuid4().hex[:12]
    title = f"{src.get('title', 'أغنية')} (تعديل)"
    genre_id = str(src.get("genre") or "enthusiastic")
    job_obj = {
        "job_id": new_job_id,
        "parent_job_id": clean_src,
        "title": title,
        "genre": genre_id,
        "genre_label": GENRE_PRESETS.get(genre_id, {}).get("label", genre_id),
        "vocal_type": src.get("vocal_type", "male"),
        "vocal_tone": src.get("vocal_tone", "powerful"),
        "tts_voice": new_voice,
        "instruments": src.get("instruments", []),
        "bpm": new_bpm,
        "duration_target": src.get("duration_target", 60),
        "output_format": src.get("output_format", "mp3"),
        "generation_mode": mode,
        "make_video": make_video,
        "lyrics": src.get("lyrics", ""),
        "status": "running",
        "progress": 5,
        "message": "جاري تطبيق التعديل على الأغنية...",
        "steps": _init_steps(make_video),
        "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] تعديل الأغنية السابقة: {clean_src}"],
        "artifacts": {},
        "error": "",
        "note": "",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    with _JOBS_LOCK:
        _JOBS[new_job_id] = job_obj
    _persist_status(new_job_id, job_obj)

    _spawn_job(_run_song_pipeline, {
        "job_id": new_job_id,
        "title": title,
        "raw_lyrics": str(src.get("lyrics") or ""),
        "genre_id": genre_id,
        "vocal_type": str(src.get("vocal_type") or "male"),
        "vocal_tone": str(src.get("vocal_tone") or "powerful"),
        "tts_voice": new_voice,
        "instruments": list(src.get("instruments") or []),
        "bpm": new_bpm,
        "duration_sec": int(src.get("duration_target") or 60),
        "output_format": str(src.get("output_format") or "mp3"),
        "generation_mode": mode,
        "custom_notes": instruction,
        "reference_id": "",
        "make_video": make_video,
        "image_mode": "auto",
        "uploaded_image_ids": [],
        "width": 1280,
        "height": 720,
        "fps": 24,
        "previous_interaction_id": prev_id,
        "edit_instruction": instruction,
    })
    return {"job_id": new_job_id, "status": "running", "used_lyria_edit": bool(prev_id)}


def get_text_to_song_job_status(job_id: str) -> Optional[Dict[str, Any]]:
    clean = _safe_job_id(job_id)
    if not clean:
        return None
    with _JOBS_LOCK:
        job = _JOBS.get(clean)
        if job:
            return json.loads(json.dumps(job))
    st_file = OUTPUTS_ROOT / clean / "status.json"
    if st_file.exists():
        try:
            data = json.loads(st_file.read_text(encoding="utf-8"))
            with _JOBS_LOCK:
                _JOBS[clean] = data
            return data
        except Exception:
            return None
    return None


def list_text_to_song_jobs(limit: int = 15) -> List[Dict[str, Any]]:
    items: Dict[str, Dict[str, Any]] = {}
    with _JOBS_LOCK:
        for k, v in _JOBS.items():
            items[k] = {
                "job_id": v.get("job_id", k),
                "title": v.get("title", ""),
                "genre_label": v.get("genre_label", ""),
                "status": v.get("status", ""),
                "progress": v.get("progress", 0),
                "audio_engine": v.get("audio_engine", ""),
                "duration_sec": v.get("duration_sec", 0),
                "has_video": bool(v.get("has_video")),
                "created_at": v.get("created_at", ""),
            }
    if OUTPUTS_ROOT.exists():
        for entry in OUTPUTS_ROOT.iterdir():
            if not entry.is_dir() or entry.name.startswith("_"):
                continue
            if entry.name in items:
                continue
            sf = entry / "status.json"
            if sf.exists():
                try:
                    v = json.loads(sf.read_text(encoding="utf-8"))
                    items[entry.name] = {
                        "job_id": v.get("job_id", entry.name),
                        "title": v.get("title", ""),
                        "genre_label": v.get("genre_label", ""),
                        "status": v.get("status", ""),
                        "progress": v.get("progress", 0),
                        "audio_engine": v.get("audio_engine", ""),
                        "duration_sec": v.get("duration_sec", 0),
                        "has_video": bool(v.get("has_video")),
                        "created_at": v.get("created_at", ""),
                    }
                except Exception:
                    continue
    ranked = sorted(items.values(), key=lambda x: x.get("created_at", ""), reverse=True)
    return ranked[: max(1, min(50, limit))]


def save_uploaded_reference_audio(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    ext = Path(filename or "").suffix.lower()
    if ext not in (".mp3", ".wav"):
        raise ValueError("المرجع الموسيقي يجب أن يكون MP3 أو WAV فقط (وموسيقى بدون غناء).")
    if len(file_bytes) > 8 * 1024 * 1024:
        raise ValueError("حجم المرجع الصوتي يتجاوز الحد الأقصى (8MB).")
    ref_id = uuid.uuid4().hex[:12]
    out_path = REF_UPLOAD_DIR / f"{ref_id}{ext}"
    out_path.write_bytes(file_bytes)
    dur = _probe_duration(out_path)
    return {"reference_id": ref_id, "filename": Path(filename).name, "duration_sec": round(dur, 2)}


def save_uploaded_scene_image(file_bytes: bytes, filename: str) -> Dict[str, str]:
    ext = Path(filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        raise ValueError("صيغة الصورة غير مدعومة (PNG / JPG / WEBP فقط).")
    img_id = uuid.uuid4().hex[:12]
    out_path = IMG_UPLOAD_DIR / f"{img_id}{ext}"
    out_path.write_bytes(file_bytes)
    return {"image_id": img_id, "filename": Path(filename).name}


def get_job_artifact_path(job_id: str, artifact: str) -> Optional[Tuple[Path, str, str]]:
    clean_id = _safe_job_id(job_id)
    if not clean_id:
        return None
    jdir = (OUTPUTS_ROOT / clean_id).resolve()
    try:
        jdir.relative_to(OUTPUTS_ROOT.resolve())
    except ValueError:
        return None
    if not jdir.exists():
        return None

    art = (artifact or "").strip().lower()
    if art == "audio":
        for ext, mime in (("wav", "audio/wav"), ("mp3", "audio/mpeg")):
            p = jdir / f"song.{ext}"
            if p.exists():
                return p, f"song_{clean_id}.{ext}", mime
        return None
    if art == "video":
        p = jdir / "clip.mp4"
        return (p, f"clip_{clean_id}.mp4", "video/mp4") if p.exists() else None
    if art == "lyrics":
        p = jdir / "lyrics.txt"
        return (p, f"lyrics_{clean_id}.txt", "text/plain; charset=utf-8") if p.exists() else None
    if art == "plan":
        p = jdir / "song_plan.json"
        return (p, f"song_plan_{clean_id}.json", "application/json; charset=utf-8") if p.exists() else None
    if art == "check":
        p = jdir / "check.png"
        return (p, f"check_{clean_id}.png", "image/png") if p.exists() else None
    if art == "zip":
        zips = sorted(jdir.glob("*_bundle.zip"))
        return (zips[0], zips[0].name, "application/zip") if zips else None
    return None


def get_text_to_song_capabilities() -> Dict[str, Any]:
    ai_status: Dict[str, Any] = {}
    try:
        from pptx_app.modules.ai_router import get_studio_ai_status
        ai_status = get_studio_ai_status()
    except Exception:
        pass
    has_ffmpeg = shutil.which("ffmpeg") is not None
    return {
        "ai": ai_status,
        "ffmpeg_ready": has_ffmpeg,
        "lyria_models": ai_status.get("music_models", ["lyria-4", "lyria-3.5", "lyria-3-clip-preview"]),
        "tts_voices_count": len(_VALID_GEMINI_VOICES),
        "genres_count": len(GENRE_PRESETS),
        "real_photo_engine": "Wikipedia PageImages + Wikimedia Commons",
        "fallback_mode_ready": has_ffmpeg and int(ai_status.get("gemini_keys_total") or 0) > 0,
    }
