# -*- coding: utf-8 -*-
"""
video_transcriber.py: تحويل روابط الفيديو (YouTube وغيرها) إلى نص كامل مع الطوابع الزمنية.
الاستراتيجية المتتابعة:
1. captionless CLI (إن كان مثبتاً مع مفتاح Groq)
2. استخراج الترجمة المنشورة (Captions/Subtitles) مباشرة من YouTube
3. Gemini API مباشرة باستخدام مجموعة المفاتيح الدوارة في ai_doc_analyzer.key_rotator
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests

from ai_doc_agent.article_extractor import validate_public_url
from ai_doc_agent.groq_service import groq_transcribe_audio_file, is_groq_configured

DIRECT_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".webm", ".flac", ".mpga", ".mpeg")


def _format_ts(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _extract_youtube_id(url: str) -> Optional[str]:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().replace("www.", "")
    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
        return vid if re.match(r"^[A-Za-z0-9_-]{6,15}$", vid) else None
    if host.endswith("youtube.com"):
        if parsed.path.startswith("/watch"):
            vid = parse_qs(parsed.query).get("v", [""])[0]
            return vid if re.match(r"^[A-Za-z0-9_-]{6,15}$", vid) else None
        for prefix in ("/shorts/", "/embed/", "/live/"):
            if parsed.path.startswith(prefix):
                vid = parsed.path[len(prefix):].split("/")[0]
                return vid if re.match(r"^[A-Za-z0-9_-]{6,15}$", vid) else None
    return None


def transcribe_with_captionless(url: str) -> str:
    """يستخدم captionless CLI إن كان مثبتاً مع مفتاح Groq."""
    if not shutil.which("captionless"):
        raise RuntimeError("captionless غير مثبت في البيئة")
    env = dict(os.environ)
    try:
        import config
        groq_key = config.get_groq_api_key()
        if groq_key:
            env.setdefault("GROQ_API_KEY", groq_key)
    except Exception:
        pass
    if not env.get("GROQ_API_KEY"):
        raise RuntimeError("مفتاح GROQ_API_KEY غير مضبوط")

    result = subprocess.run(
        ["captionless", url, "--provider", "groq"],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "captionless error")[:500])
    out = (result.stdout or "").strip()
    if not out:
        raise RuntimeError("أعاد captionless نصاً فارغاً")
    return out


def transcribe_with_groq_whisper(audio_filepath: str, language: str = "ar") -> str:
    """يستخدم Groq Whisper مباشرة لتحويل ملف صوتي محلي إلى نص مع تدوير مفاتيح Groq."""
    res = groq_transcribe_audio_file(audio_filepath, language=language)
    if not res.get("success"):
        raise RuntimeError(res.get("error") or "فشل Groq Whisper")
    return (res.get("text") or "").strip()


def _transcribe_direct_audio_url_with_groq(url: str, max_bytes: int = 25 * 1024 * 1024) -> str:
    """تنزيل رابط صوتي مباشر بأمان وتحويله إلى نص عبر Groq Whisper."""
    if not is_groq_configured():
        raise RuntimeError("مفاتيح Groq غير مضبوطة")
    parsed = urlparse(url)
    ext = os.path.splitext(parsed.path)[1].lower()
    if ext not in DIRECT_AUDIO_EXTS:
        raise RuntimeError("الرابط ليس ملفاً صوتياً مباشراً")

    tmp_path = ""
    try:
        with requests.get(url, stream=True, timeout=60, allow_redirects=True) as r:
            r.raise_for_status()
            total = 0
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
                tmp_path = tf.name
                for chunk in r.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("حجم الملف الصوتي يتجاوز الحد المسموح (25 ميجا)")
                    tf.write(chunk)
        return transcribe_with_groq_whisper(tmp_path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def transcribe_with_youtube_captions(url: str) -> str:
    """استخراج الترجمة المنشورة مباشرة من صفحة YouTube مع الطوابع الزمنية."""
    vid = _extract_youtube_id(url)
    if not vid:
        raise RuntimeError("الرابط ليس رابط YouTube قياسياً")

    watch_url = f"https://www.youtube.com/watch?v={vid}&hl=ar"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "ar,en;q=0.8",
    }
    resp = requests.get(watch_url, headers=headers, timeout=25)
    resp.raise_for_status()
    page_html = resp.text

    m = re.search(r'"captionTracks"\s*:\s*(\[.*?\])\s*,\s*"audioTracks"', page_html)
    if not m:
        m = re.search(r'"captionTracks"\s*:\s*(\[[^\]]+\])', page_html)
    if not m:
        raise RuntimeError("لم يتم العثور على ترجمة منشورة لهذا الفيديو")

    raw_json = m.group(1)
    tracks = json.loads(raw_json)
    if not tracks:
        raise RuntimeError("قائمة الترجمات فارغة")

    # الأولوية للعربية، ثم الإنجليزية، ثم أول مسار متاح
    def _track_score(t: dict) -> int:
        lang = (t.get("languageCode") or "").lower()
        kind = (t.get("kind") or "").lower()
        if lang.startswith("ar"):
            return 0 if kind != "asr" else 1
        if lang.startswith("en"):
            return 2 if kind != "asr" else 3
        return 4

    tracks.sort(key=_track_score)
    base_url = tracks[0].get("baseUrl")
    if not base_url:
        raise RuntimeError("رابط ملف الترجمة غير متاح")

    cap_resp = requests.get(base_url, headers=headers, timeout=20)
    cap_resp.raise_for_status()
    xml_data = cap_resp.text.strip()
    if not xml_data:
        raise RuntimeError("ملف الترجمة فارغ")

    lines = []
    root = ET.fromstring(xml_data)
    for node in root.findall(".//text"):
        start = float(node.attrib.get("start", "0") or 0)
        txt = html.unescape("".join(node.itertext())).replace("\n", " ").strip()
        if txt:
            lines.append(f"[{_format_ts(start)}] {txt}")

    if not lines:
        raise RuntimeError("تعذر قراءة أسطر الترجمة")
    return "\n".join(lines)


def transcribe_with_gemini(url: str, key_rotator=None) -> str:
    """
    يستخدم Gemini API مباشرة (يقبل روابط YouTube) مع التدوير الكامل على مفاتيح AI Doc Analyzer الخمسة.
    """
    if key_rotator is None:
        from ai_doc_analyzer import key_rotator as default_rotator
        key_rotator = default_rotator

    candidates = key_rotator.get_candidate_keys()
    if not candidates:
        raise RuntimeError("لا توجد مفاتيح Gemini فعالة")

    prompt = (
        "حوّل الكلام في هذا الفيديو إلى نص كامل ودقيق مع الطوابع الزمنية، دون تلخيص أو اختصار. "
        "إذا كان الفيديو بلغة أخرى، احتفظ بالنص الأصلي كما هو أو قدّم ترجمة عربية واضحة إن لزم."
    )
    models = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash", "gemini-flash-lite-latest"]
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": prompt},
                {"file_data": {"mime_type": "video/mp4", "file_uri": url}},
            ],
        }],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192},
    }

    last_err = ""
    for key_id, raw_key, k_info in candidates:
        for model_name in models:
            api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                res = requests.post(
                    api_url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": raw_key},
                    json=payload,
                    timeout=120,
                )
                if res.status_code in (429, 401, 403, 500, 502, 503, 504):
                    last_err = f"HTTP {res.status_code}: {res.text[:120]}"
                    key_rotator.mark_key_rate_limited(key_id, cooldown=60)
                    break
                if res.status_code in (400, 404):
                    last_err = f"HTTP {res.status_code}: {res.text[:120]}"
                    continue
                if not res.ok:
                    last_err = f"HTTP {res.status_code}: {res.text[:120]}"
                    key_rotator.mark_key_error(key_id, last_err)
                    break

                data = res.json()
                cands = data.get("candidates") or []
                parts = (cands[0].get("content", {}).get("parts") or []) if cands else []
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                if text:
                    key_rotator.mark_key_success(key_id)
                    return text
                last_err = "أعاد النموذج استجابة فارغة"
            except Exception as ex:
                last_err = str(ex)
                key_rotator.mark_key_error(key_id, last_err)
                break

    raise RuntimeError(last_err or "فشل Gemini في تحويل الفيديو إلى نص")


def transcribe_video(url: str, key_rotator=None) -> tuple[str, str]:
    """المدخل الرئيسي: Groq Whisper (للروابط الصوتية المباشرة) -> captionless -> YouTube Captions -> Gemini."""
    safe_url = validate_public_url(url)
    errors = []

    pipeline = []
    if urlparse(safe_url).path.lower().endswith(DIRECT_AUDIO_EXTS):
        pipeline.append(("groq_whisper", lambda: _transcribe_direct_audio_url_with_groq(safe_url)))
    pipeline.extend([
        ("captionless+groq", lambda: transcribe_with_captionless(safe_url)),
        ("youtube_captions", lambda: transcribe_with_youtube_captions(safe_url)),
        ("gemini_video", lambda: transcribe_with_gemini(safe_url, key_rotator=key_rotator)),
    ])

    for label, fn in pipeline:
        try:
            text = fn()
            if text and text.strip():
                return text.strip(), label
        except Exception as e:
            errors.append(f"{label}: {e}")

    raise RuntimeError("فشل تحويل الفيديو إلى نص. " + " | ".join(errors))
