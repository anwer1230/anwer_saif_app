# -*- coding: utf-8 -*-
"""
groq_service.py: خدمة Groq المركزية مع تدوير تلقائي لجميع المفاتيح المحفوظة في .env و config.py.
توفر:
- الدردشة وتوليد الملفات (openai/gpt-oss-120b مع خطط بديلة تلقائية: qwen/qwen3.8-27b و openai/gpt-oss-20b)
- تحويل الصوت إلى نص بدقة عالية عبر Groq Whisper (whisper-large-v3 و whisper-large-v3-turbo)
- حماية كاملة للمفاتيح (لا تُطبع المفاتيح الخام أبداً، فقط تلميحات مثل ...kO2y)
"""

import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import config

_LOCK = threading.Lock()
_COOLDOWNS: Dict[str, float] = {}


def _get_groq_keys() -> List[str]:
    """قراءة مفاتيح Groq من config.py وبيئة التشغيل دون تكرار."""
    try:
        keys = config.get_all_groq_keys()
        if keys:
            return keys
    except Exception:
        pass
    out: List[str] = []
    seen = set()
    for name in ("GROQ_API_KEY", "GROQ_API_KEY_1", "GROQ_API_KEY_2", "GROQ_API_KEY_3"):
        val = os.environ.get(name, "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    csv_val = os.environ.get("GROQ_API_KEYS", "")
    for part in csv_val.replace(";", ",").split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _get_candidate_keys() -> List[Tuple[str, str, str]]:
    """إرجاع قائمة (key_name, raw_key, hint) مرتّبة بحيث تتقدم المفاتيح الجاهزة."""
    keys = _get_groq_keys()
    now = time.time()
    ready = []
    cooling = []
    with _LOCK:
        for idx, k in enumerate(keys, start=1):
            hint = f"...{k[-4:]}" if len(k) >= 6 else "****"
            name = f"Groq Key {idx}"
            if _COOLDOWNS.get(k, 0.0) <= now:
                ready.append((name, k, hint))
            else:
                cooling.append((name, k, hint))
    return ready + cooling


def _mark_cooldown(raw_key: str, seconds: float = 60.0) -> None:
    with _LOCK:
        _COOLDOWNS[raw_key] = time.time() + seconds


def _clear_cooldown(raw_key: str) -> None:
    with _LOCK:
        _COOLDOWNS.pop(raw_key, None)


def is_groq_configured() -> bool:
    return bool(_get_groq_keys())


def get_groq_status() -> Dict[str, Any]:
    keys = _get_groq_keys()
    return {
        "configured": bool(keys),
        "keysCount": len(keys),
        "hints": [f"...{k[-4:]}" if len(k) >= 6 else "****" for k in keys],
        "chatModel": getattr(config, "GROQ_CHAT_MODEL", "openai/gpt-oss-120b"),
        "fastModel": getattr(config, "GROQ_FAST_MODEL", "openai/gpt-oss-20b"),
        "whisperModel": getattr(config, "GROQ_WHISPER_MODEL", "whisper-large-v3"),
    }


def groq_chat_completion(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: int = 2048,
    fallback_models: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """تنفيذ طلب محادثة/توليد محتوى عبر Groq مع تدوير المفاتيح والنماذج تلقائياً."""
    candidates = _get_candidate_keys()
    if not candidates:
        return {"success": False, "error": "مفاتيح GROQ_API_KEY غير مضبوطة."}

    try:
        from groq import Groq
    except ImportError:
        return {"success": False, "error": "مكتبة groq غير مثبتة في البيئة."}

    primary_model = model or getattr(config, "GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
    models: List[str] = []
    for m in [primary_model] + (
        fallback_models
        if fallback_models is not None
        else [
            "qwen/qwen3.8-27b",
            getattr(config, "GROQ_FAST_MODEL", "openai/gpt-oss-20b"),
        ]
    ):
        if m and m not in models:
            models.append(m)

    t0 = time.time()
    last_err = ""
    for key_name, raw_key, hint in candidates:
        client = Groq(api_key=raw_key, timeout=60.0)
        for curr_model in models:
            try:
                resp = client.chat.completions.create(
                    model=curr_model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max(256, max_tokens),
                )
                msg = resp.choices[0].message if resp.choices else None
                text = ((msg.content if msg else "") or "").strip()
                if text:
                    _clear_cooldown(raw_key)
                    return {
                        "success": True,
                        "text": text,
                        "provider": "groq",
                        "key_name": key_name,
                        "key_hint": hint,
                        "model": curr_model,
                        "elapsed_seconds": round(time.time() - t0, 2),
                    }
                last_err = f"{curr_model}: أعاد النموذج نصاً فارغاً"
            except Exception as ex:
                last_err = str(ex)[:200]
                low = last_err.lower()
                if any(tok in low for tok in ("429", "rate limit", "401", "invalid api key", "403")):
                    _mark_cooldown(raw_key, seconds=60.0)
                    break
                continue

    return {"success": False, "error": f"فشل Groq: {last_err}"}


def groq_transcribe_audio_file(
    audio_filepath: str,
    language: Optional[str] = "ar",
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """تحويل ملف صوتي محلي إلى نص باستخدام Groq Whisper مع تدوير المفاتيح."""
    if not audio_filepath or not os.path.isfile(audio_filepath):
        return {"success": False, "error": "الملف الصوتي غير موجود."}

    candidates = _get_candidate_keys()
    if not candidates:
        return {"success": False, "error": "مفاتيح GROQ_API_KEY غير مضبوطة."}

    try:
        from groq import Groq
    except ImportError:
        return {"success": False, "error": "مكتبة groq غير مثبتة في البيئة."}

    primary_whisper = model or getattr(config, "GROQ_WHISPER_MODEL", "whisper-large-v3")
    whisper_models = [primary_whisper]
    if "whisper-large-v3-turbo" not in whisper_models:
        whisper_models.append("whisper-large-v3-turbo")

    t0 = time.time()
    last_err = ""
    for key_name, raw_key, hint in candidates:
        client = Groq(api_key=raw_key, timeout=120.0)
        for wm in whisper_models:
            try:
                kwargs: Dict[str, Any] = {"model": wm}
                if language:
                    kwargs["language"] = language
                with open(audio_filepath, "rb") as audio_file:
                    kwargs["file"] = audio_file
                    result = client.audio.transcriptions.create(**kwargs)
                text = (getattr(result, "text", "") or "").strip()
                if text:
                    _clear_cooldown(raw_key)
                    return {
                        "success": True,
                        "text": text,
                        "provider": "groq",
                        "key_name": key_name,
                        "key_hint": hint,
                        "model": wm,
                        "elapsed_seconds": round(time.time() - t0, 2),
                    }
                last_err = f"{wm}: أعاد Whisper نصاً فارغاً"
            except Exception as ex:
                last_err = str(ex)[:200]
                low = last_err.lower()
                if any(tok in low for tok in ("429", "rate limit", "401", "invalid api key", "403")):
                    _mark_cooldown(raw_key, seconds=60.0)
                    break
                continue

    return {"success": False, "error": f"فشل Groq Whisper: {last_err}"}


def groq_transcribe_audio_bytes(
    audio_bytes: bytes,
    filename: str = "voice.webm",
    language: Optional[str] = "ar",
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """تحويل مقطع صوتي (bytes) إلى نص بأمان عبر ملف مؤقت معزول (آمن مع الخيوط المتعددة)."""
    if not audio_bytes:
        return {"success": False, "error": "المقطع الصوتي فارغ."}
    ext = os.path.splitext(filename or "voice.webm")[1].lower()
    if ext not in (".wav", ".mp3", ".webm", ".ogg", ".m4a", ".mp4", ".flac", ".mpeg", ".mpga"):
        ext = ".webm"

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(audio_bytes)
            tmp_path = tf.name
        return groq_transcribe_audio_file(tmp_path, language=language, model=model)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
