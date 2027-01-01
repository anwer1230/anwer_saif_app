# -*- coding: utf-8 -*-
"""
ai_router.py — الموجّه الموحد لمفاتيح ونماذج الذكاء الاصطناعي لاستوديو العروض والمستندات
====================================================================================
- يدور تلقائياً على جميع مفاتيح Gemini من config.py وبيئة التشغيل (دون اقتطاع [:5]).
- يحفظ فترة تهدئة مؤقتة (Cooldown) لأي مفتاح يتلقى 429/403 لتجنب إبطاء الطلبات.
- يخزّن النماذج التي تُرجع 404 مؤقتاً لتجاوزها فوراً عبر بقية المفاتيح.
- يدعم المخرجات المهيكلة JSON (responseMimeType: application/json).
- ينتقل تلقائياً إلى Groq كبديل احتياطي مضمون عند تعذر Gemini.
- يوفّر توليد الصوت عبر Gemini TTS (gemini-3.8-flash-lite-tts / gemini-3.8-flash-tts).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("studio_ai_router")

TEXT_MODELS: List[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest",
    "gemini-helium",
    "gemini-4-hydrogen",
]

CODE_MODELS: List[str] = [
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-flash-lite-latest",
]

IMAGE_MODELS: List[str] = [
    "gemini-3.1-flash-lite-image",
    "gemini-nano-banana-3",
    "gemini-3-pro-image",
]

TTS_MODELS: List[str] = [
    "gemini-3.8-flash-lite-tts",
    "gemini-3.8-flash-tts",
]

MUSIC_MODELS: List[str] = [
    "lyria-4",
    "lyria-3.5",
    "lyria-3-clip-preview",
]

VALID_GEMINI_VOICES = {"Kore", "Charon", "Puck", "Fenrir", "Zephyr"}

_STATE_LOCK = threading.Lock()
_KEY_COOLDOWN_UNTIL: Dict[str, float] = {}
_MODEL_UNAVAILABLE_UNTIL: Dict[str, float] = {}
_KEY_CURSOR = 0

_KEY_COOLDOWN_SEC = 60.0
_MODEL_404_COOLDOWN_SEC = 600.0


def get_gemini_keys() -> List[str]:
    """جلب جميع مفاتيح Gemini المتاحة من config.py ومتغيرات البيئة دون تكرار."""
    keys: List[str] = []
    try:
        import config as _cfg
        for k in _cfg.get_all_gemini_keys():
            kc = str(k or "").strip()
            if kc and kc not in keys:
                keys.append(kc)
    except Exception as exc:
        logger.debug(f"config.get_all_gemini_keys fallback: {exc}")

    if not keys:
        for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val and val not in keys:
                keys.append(val)
        csv_val = os.environ.get("GEMINI_API_KEYS", "").strip()
        if csv_val:
            for raw in csv_val.replace(";", ",").split(","):
                kc = raw.strip()
                if kc and kc not in keys:
                    keys.append(kc)
    return keys


def get_groq_keys() -> List[str]:
    """جلب جميع مفاتيح Groq المتاحة من config.py أو البيئة دون تكرار."""
    keys: List[str] = []
    try:
        import config as _cfg
        if hasattr(_cfg, "get_all_groq_keys"):
            for k in _cfg.get_all_groq_keys():
                kc = str(k or "").strip()
                if kc and kc not in keys:
                    keys.append(kc)
        elif hasattr(_cfg, "get_groq_api_key"):
            kc = str(_cfg.get_groq_api_key() or "").strip()
            if kc:
                keys.append(kc)
    except Exception:
        pass
    for env_name in ("GROQ_API_KEY", "GROQ_API_KEY_1", "GROQ_API_KEY_2"):
        val = os.environ.get(env_name, "").strip()
        if val and val not in keys:
            keys.append(val)
    env_csv = os.environ.get("GROQ_API_KEYS", "").strip()
    if env_csv:
        for raw in env_csv.replace(";", ",").split(","):
            kc = raw.strip()
            if kc and kc not in keys:
                keys.append(kc)
    return keys


def get_groq_key() -> str:
    """جلب مفتاح Groq الأساسي من config.py أو البيئة."""
    keys = get_groq_keys()
    return keys[0] if keys else ""


def _ordered_keys_for_attempt(all_keys: List[str]) -> List[str]:
    """ترتيب المفاتيح بتوزيع دائري (Round-Robin) مع استبعاد المفاتيح التي في فترة التهدئة أولاً."""
    global _KEY_CURSOR
    if not all_keys:
        return []
    now = time.time()
    with _STATE_LOCK:
        start = _KEY_CURSOR % len(all_keys)
        _KEY_CURSOR = (start + 1) % len(all_keys)
        rotated = all_keys[start:] + all_keys[:start]
        ready = [k for k in rotated if _KEY_COOLDOWN_UNTIL.get(k, 0.0) <= now]
        cooling = [k for k in rotated if _KEY_COOLDOWN_UNTIL.get(k, 0.0) > now]
    return ready if ready else cooling


def _mark_key_cooldown(key: str, seconds: float = _KEY_COOLDOWN_SEC) -> None:
    with _STATE_LOCK:
        _KEY_COOLDOWN_UNTIL[key] = time.time() + seconds


def _mark_model_unavailable(model: str, seconds: float = _MODEL_404_COOLDOWN_SEC) -> None:
    with _STATE_LOCK:
        _MODEL_UNAVAILABLE_UNTIL[model] = time.time() + seconds


def _available_models(candidates: List[str]) -> List[str]:
    now = time.time()
    with _STATE_LOCK:
        active = [m for m in candidates if _MODEL_UNAVAILABLE_UNTIL.get(m, 0.0) <= now]
    return active if active else list(candidates)


def _call_groq_fallback(
    prompt: str,
    system_instruction: str = "",
    max_tokens: int = 8192,
    temperature: float = 0.25,
    prefer_code: bool = False,
    json_mode: bool = False,
) -> Tuple[Optional[str], str]:
    """الانتقال التلقائي إلى Groq مع التدوير بين جميع المفاتيح والنماذج الحديثة."""
    groq_keys = get_groq_keys()
    if not groq_keys:
        return None, ""
    try:
        from groq import Groq
    except Exception as exc:
        logger.debug(f"Groq import error: {exc}")
        return None, ""

    msgs: List[Dict[str, str]] = []
    if system_instruction:
        msgs.append({"role": "system", "content": system_instruction})
    elif json_mode:
        msgs.append({"role": "system", "content": "أرجع كائن أو مصفوفة JSON صالحة فقط بدون أي شرح أو markdown."})
    msgs.append({"role": "user", "content": prompt})

    groq_models: List[str] = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    try:
        import config as _cfg
        for attr in ("GROQ_CHAT_MODEL", "GROQ_FAST_MODEL"):
            m_val = str(getattr(_cfg, attr, "") or "").strip()
            if m_val and m_val not in groq_models:
                groq_models.insert(0, m_val)
        cfg_model = (_cfg.MODEL_CODE if prefer_code else _cfg.MODEL_TEXT) or ""
        if cfg_model and cfg_model not in groq_models:
            groq_models.append(cfg_model)
    except Exception:
        pass

    for groq_key in groq_keys:
        try:
            client = Groq(api_key=groq_key)
        except Exception:
            continue
        for model_name in groq_models:
            try:
                kwargs: Dict[str, Any] = {
                    "model": model_name,
                    "messages": msgs,
                    "temperature": temperature,
                    "max_tokens": max(512, min(max_tokens, 8000)),
                }
                if json_mode and model_name in ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"):
                    kwargs["response_format"] = {"type": "json_object"}
                resp = client.chat.completions.create(**kwargs)
                content = (resp.choices[0].message.content or "").strip()
                if content:
                    return content, f"Groq:{model_name}"
            except Exception as exc:
                logger.debug(f"Groq model {model_name} failed: {exc}")
                if json_mode and "response_format" in str(exc).lower():
                    try:
                        resp = client.chat.completions.create(
                            model=model_name,
                            messages=msgs,
                            temperature=temperature,
                            max_tokens=max(512, min(max_tokens, 8000)),
                        )
                        content = (resp.choices[0].message.content or "").strip()
                        if content:
                            return content, f"Groq:{model_name}"
                    except Exception:
                        pass
                continue

    return None, ""


def call_studio_ai(
    prompt: str,
    system_instruction: str = "",
    *,
    model: Optional[str] = None,
    prefer_code: bool = False,
    response_mime_type: Optional[str] = None,
    max_tokens: int = 8192,
    temperature: float = 0.25,
    timeout_total: float = 38.0,
    allow_groq: bool = True,
) -> Tuple[Optional[str], str]:
    """
    استدعاء موحد لجميع عمليات الذكاء الاصطناعي داخل استوديو العروض والمستندات.
    يُرجع: (النص الناتج أو None, اسم المزوّد/النموذج الذي نجح).
    """
    prompt_text = (prompt or "").strip()
    if not prompt_text:
        return None, ""

    all_keys = get_gemini_keys()
    keys_order = _ordered_keys_for_attempt(all_keys)
    base_models = CODE_MODELS if prefer_code else TEXT_MODELS
    ordered_models: List[str] = []
    if model and model not in ordered_models:
        ordered_models.append(model)
    for m in base_models:
        if m not in ordered_models:
            ordered_models.append(m)

    if keys_order:
        gen_cfg: Dict[str, Any] = {
            "maxOutputTokens": max(256, int(max_tokens)),
        }
        # بعض النماذج الحديثة مثل gemini-helium / gemini-4-hydrogen تفضل تجنب معامل temperature إذا تسبب بـ 400،
        # لذا نرسل temperature أولاً وعند 400 نعيد المحاولة بدونه.
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)
        if response_mime_type:
            gen_cfg["responseMimeType"] = response_mime_type

        base_payload: Dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": gen_cfg,
        }
        if system_instruction:
            base_payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        deadline = time.time() + max(5.0, float(timeout_total))
        for key in keys_order:
            if time.time() >= deadline:
                break
            active_models = _available_models(ordered_models)
            for curr_model in active_models:
                rem = deadline - time.time()
                if rem <= 1.2:
                    break
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{curr_model}:generateContent"
                try:
                    resp = requests.post(
                        url,
                        headers={"Content-Type": "application/json", "X-goog-api-key": key},
                        json=base_payload,
                        timeout=min(18.0, rem),
                    )
                    # إذا رفض النموذج temperature أو responseMimeType (400)، نجرب مرة بدون temperature/mime
                    if resp.status_code == 400:
                        retry_cfg = {k: v for k, v in gen_cfg.items() if k != "temperature"}
                        retry_payload = dict(base_payload)
                        retry_payload["generationConfig"] = retry_cfg
                        rem2 = deadline - time.time()
                        if rem2 > 1.2:
                            resp = requests.post(
                                url,
                                headers={"Content-Type": "application/json", "X-goog-api-key": key},
                                json=retry_payload,
                                timeout=min(16.0, rem2),
                            )

                    if resp.status_code == 200:
                        data = resp.json()
                        cands = data.get("candidates") or []
                        if cands:
                            parts = cands[0].get("content", {}).get("parts") or []
                            text = "".join(str(p.get("text", "")) for p in parts if not p.get("thought")).strip()
                            if not text:
                                text = "".join(str(p.get("text", "")) for p in parts).strip()
                            if text:
                                return text, curr_model
                    elif resp.status_code == 404:
                        logger.debug(f"Gemini model 404 ({curr_model}) — caching unavailable")
                        _mark_model_unavailable(curr_model)
                        continue
                    elif resp.status_code in (403, 429):
                        _mark_key_cooldown(key, _KEY_COOLDOWN_SEC)
                        break
                    elif resp.status_code in (500, 502, 503, 504):
                        continue
                except requests.Timeout:
                    continue
                except Exception as exc:
                    logger.debug(f"Gemini call error ({curr_model}): {exc}")
                    continue

    if allow_groq:
        is_json = (response_mime_type or "").lower() == "application/json"
        return _call_groq_fallback(
            prompt_text,
            system_instruction=system_instruction,
            max_tokens=max_tokens,
            temperature=float(temperature if temperature is not None else 0.25),
            prefer_code=prefer_code,
            json_mode=is_json,
        )

    return None, ""


def extract_json_payload(raw_text: str) -> Optional[Any]:
    """استخراج JSON بأمان من رد الذكاء الاصطناعي سواء كان خاماً أو داخل ```json."""
    if not raw_text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned.strip()).strip()
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    for pattern in (r"\{[\s\S]*\}", r"\[[\s\S]*\]"):
        m = re.search(pattern, cleaned)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                continue
    return None


def call_studio_ai_json(
    prompt: str,
    system_instruction: str = "",
    *,
    prefer_code: bool = False,
    max_tokens: int = 8192,
    temperature: float = 0.2,
    timeout_total: float = 40.0,
) -> Tuple[Optional[Any], str]:
    """استدعاء AI موحد مع طلب وإرجاع JSON منظم جاهز للاستخدام."""
    raw, model_used = call_studio_ai(
        prompt,
        system_instruction=system_instruction,
        prefer_code=prefer_code,
        response_mime_type="application/json",
        max_tokens=max_tokens,
        temperature=temperature,
        timeout_total=timeout_total,
    )
    if not raw:
        return None, ""
    parsed = extract_json_payload(raw)
    return parsed, model_used


def call_studio_tts_wav(
    text: str,
    output_wav_path: Path,
    voice_name: str = "Kore",
    style_instruction: str = "",
    timeout_per_req: float = 35.0,
) -> Path:
    """توليد تعليق صوتي حقيقي بصيغة WAV عبر تدوير جميع مفاتيح Gemini TTS."""
    spoken_text = (text or "").strip()
    if not spoken_text:
        raise ValueError("النص الصوتي فارغ.")
    voice = voice_name if voice_name in VALID_GEMINI_VOICES else "Kore"

    all_keys = get_gemini_keys()
    keys_order = _ordered_keys_for_attempt(all_keys)
    if not keys_order:
        raise RuntimeError("لا تتوفر مفاتيح Gemini لتوليد الصوت.")

    prompt_text = f"{style_instruction}: {spoken_text}" if style_instruction else spoken_text
    last_err = ""

    for key in keys_order:
        active_models = _available_models(TTS_MODELS)
        for model in active_models:
            try:
                part_obj: Dict[str, Any] = {"text": spoken_text}
                if style_instruction:
                    part_obj["speechMetadata"] = {"style": style_instruction}
                payload = {
                    "contents": [{"role": "user", "parts": [part_obj]}],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {"voiceName": voice}
                            }
                        },
                    },
                }
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = requests.post(
                    url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": key},
                    json=payload,
                    timeout=timeout_per_req,
                )
                if resp.status_code == 400 and style_instruction:
                    payload["contents"][0]["parts"] = [{"text": prompt_text}]
                    resp = requests.post(
                        url,
                        headers={"Content-Type": "application/json", "X-goog-api-key": key},
                        json=payload,
                        timeout=timeout_per_req,
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    inline = parts[0].get("inlineData", {}) if parts else {}
                    b64 = inline.get("data", "")
                    mime = (inline.get("mimeType") or "").lower()
                    if b64:
                        raw_bytes = base64.b64decode(b64)
                        output_wav_path.parent.mkdir(parents=True, exist_ok=True)
                        if raw_bytes[:4] == b"RIFF" and ("wav" in mime or not mime):
                            output_wav_path.write_bytes(raw_bytes)
                        else:
                            rate_m = re.search(r"rate=(\d+)", mime)
                            sample_rate = int(rate_m.group(1)) if rate_m else 24000
                            with wave.open(str(output_wav_path), "wb") as wf:
                                wf.setnchannels(1)
                                wf.setsampwidth(2)
                                wf.setframerate(sample_rate)
                                wf.writeframes(raw_bytes)
                        if output_wav_path.exists() and output_wav_path.stat().st_size > 44:
                            return output_wav_path
                elif resp.status_code == 404:
                    last_err = f"HTTP 404 ({model})"
                    _mark_model_unavailable(model)
                    continue
                elif resp.status_code in (403, 429):
                    last_err = f"HTTP {resp.status_code}"
                    _mark_key_cooldown(key, _KEY_COOLDOWN_SEC)
                    break
                else:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:160]}"
            except Exception as exc:
                last_err = str(exc)
                continue

    raise RuntimeError(f"تعذر توليد التعليق الصوتي عبر Gemini TTS: {last_err or 'استنفاد جميع المفاتيح'}")


_IMAGE_KEY_COOLDOWN_UNTIL: Dict[str, float] = {}
_IMAGE_UA = "SpeedEnjazStudio/1.0 (https://github.com/anwer1230/anwer_saif_app)"


def _try_gemini_image_bytes(
    prompt: str,
    *,
    aspect_ratio: str = "16:9",
    timeout_per_req: float = 35.0,
) -> Tuple[Optional[bytes], str, str]:
    """
    محاولة توليد صورة حقيقية بالذكاء الاصطناعي عبر مفاتيح Gemini المهيأة.
    ملاحظة: نماذج توليد الصور تتطلب مفتاح Gemini مدفوع (Billing Enabled).
    """
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return None, "", "prompt_empty"

    all_keys = get_gemini_keys()
    if not all_keys:
        return None, "", "no_gemini_keys"

    now = time.time()
    with _STATE_LOCK:
        active_keys = [k for k in all_keys if _IMAGE_KEY_COOLDOWN_UNTIL.get(k, 0.0) <= now]
    if not active_keys:
        return None, "", "image_keys_cooling"

    last_err = ""
    for key in active_keys:
        for model in _available_models(IMAGE_MODELS):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            payload: Dict[str, Any] = {
                "contents": [{"parts": [{"text": clean_prompt}]}],
                "generationConfig": {
                    "responseModalities": ["IMAGE"],
                },
            }
            if aspect_ratio in ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9"):
                payload["generationConfig"]["imageConfig"] = {"aspectRatio": aspect_ratio}
            try:
                resp = requests.post(
                    url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": key},
                    json=payload,
                    timeout=timeout_per_req,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    cands = data.get("candidates") or []
                    if cands:
                        parts = cands[0].get("content", {}).get("parts") or []
                        for p in parts:
                            inline = p.get("inlineData") or {}
                            b64 = inline.get("data") or ""
                            if b64:
                                img_bytes = base64.b64decode(b64)
                                if len(img_bytes) > 512:
                                    return img_bytes, f"gemini:{model}", ""
                elif resp.status_code == 404:
                    _mark_model_unavailable(model)
                    last_err = f"404:{model}"
                    continue
                elif resp.status_code in (403, 429):
                    # المفتاح غير مفوّض لتوليد الصور أو استُنفدت حصته — نضعه في تهدئة خاصة بالصور
                    with _STATE_LOCK:
                        _IMAGE_KEY_COOLDOWN_UNTIL[key] = time.time() + 300.0
                    last_err = f"{resp.status_code}:billing_or_quota"
                    break
                elif resp.status_code == 400 and "imageConfig" in payload["generationConfig"]:
                    payload["generationConfig"].pop("imageConfig", None)
                    resp2 = requests.post(
                        url,
                        headers={"Content-Type": "application/json", "X-goog-api-key": key},
                        json=payload,
                        timeout=timeout_per_req,
                    )
                    if resp2.status_code == 200:
                        data = resp2.json()
                        parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts") or []
                        for p in parts:
                            b64 = (p.get("inlineData") or {}).get("data") or ""
                            if b64:
                                img_bytes = base64.b64decode(b64)
                                if len(img_bytes) > 512:
                                    return img_bytes, f"gemini:{model}", ""
                    last_err = f"400:{resp2.text[:120]}"
                else:
                    last_err = f"HTTP_{resp.status_code}"
            except Exception as exc:
                last_err = str(exc)[:120]
                continue

    return None, "", last_err or "gemini_image_unavailable"


def _download_valid_image(url: str, timeout: float = 14.0) -> Optional[bytes]:
    if not url or not url.startswith(("https://", "http://")):
        return None
    try:
        r = requests.get(url, headers={"User-Agent": _IMAGE_UA}, timeout=timeout)
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("Content-Type") or "").lower()
        raw = r.content
        if not raw or len(raw) < 4096:
            return None
        is_magic_ok = raw[:3] == b"\xff\xd8\xff" or raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:4] == b"RIFF"
        if ("image/" in ctype or is_magic_ok) and "svg" not in ctype:
            return raw
    except Exception:
        return None
    return None


def fetch_real_scene_photo_bytes(
    query: str,
    *,
    width: int = 1280,
    used_urls: Optional[set] = None,
    timeout: float = 12.0,
) -> Tuple[Optional[bytes], str, str]:
    """
    جلب صورة فوتوغرافية حقيقية عالية الدقة ومجانية دائماً بدون مفاتيح API
    عبر Wikipedia PageImages ثم Wikimedia Commons Search.
    """
    clean_q = re.sub(r"[^\w\u0600-\u06ff\s\-]", " ", query or "").strip()
    clean_q = re.sub(r"\s+", " ", clean_q).strip()
    if not clean_q:
        return None, "", ""

    words = clean_q.split()
    search_variants: List[str] = []
    # نجرب العبارة القصيرة ثم الكلمتين الأساسيتين ثم أول كلمة مهمة
    for v in (
        " ".join(words[:3]),
        " ".join(words[:2]),
        words[0] if words else "",
    ):
        vv = v.strip()
        if vv and vv.lower() not in [x.lower() for x in search_variants]:
            search_variants.append(vv)

    seen_urls = used_urls if used_urls is not None else set()
    thumb_w = max(640, min(1600, int(width or 1280)))

    # 1) Wikipedia PageImages (الأسرع والأدق للمواضيع الوثائقية والثقافية والعلمية)
    for variant in search_variants:
        try:
            r = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": variant,
                    "gsrlimit": 5,
                    "prop": "pageimages",
                    "piprop": "thumbnail",
                    "pithumbsize": thumb_w,
                    "format": "json",
                },
                headers={"User-Agent": _IMAGE_UA},
                timeout=timeout,
            )
            if r.status_code == 200:
                pages = (r.json() or {}).get("query", {}).get("pages", {}) or {}
                ordered = sorted(pages.values(), key=lambda p: p.get("index", 99))
                for p in ordered:
                    thumb = p.get("thumbnail") or {}
                    src = thumb.get("source") or ""
                    tw = int(thumb.get("width") or 0)
                    th = int(thumb.get("height") or 0)
                    if not src or src in seen_urls:
                        continue
                    if tw < 420 or th < 260 or ".svg" in src.lower():
                        continue
                    raw = _download_valid_image(src, timeout=timeout)
                    if raw:
                        seen_urls.add(src)
                        return raw, "wikipedia_commons", str(p.get("title") or variant)
        except Exception as exc:
            logger.debug(f"Wikipedia image fetch error ({variant}): {exc}")

    # 2) Wikimedia Commons File Search
    for variant in search_variants:
        try:
            r = requests.get(
                "https://commons.wikimedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": variant,
                    "srnamespace": 6,
                    "srlimit": 6,
                    "format": "json",
                },
                headers={"User-Agent": _IMAGE_UA},
                timeout=timeout,
            )
            if r.status_code == 200:
                hits = (r.json() or {}).get("query", {}).get("search", []) or []
                for h in hits:
                    title = str(h.get("title") or "")
                    if not title or any(bad in title.lower() for bad in (".svg", ".pdf", ".tif", ".djvu", ".ogv", ".webm", "logo", "icon", "flag")):
                        continue
                    r2 = requests.get(
                        "https://commons.wikimedia.org/w/api.php",
                        params={
                            "action": "query",
                            "titles": title,
                            "prop": "imageinfo",
                            "iiprop": "url|size|mime",
                            "iiurlwidth": thumb_w,
                            "format": "json",
                        },
                        headers={"User-Agent": _IMAGE_UA},
                        timeout=timeout,
                    )
                    if r2.status_code != 200:
                        continue
                    pages = (r2.json() or {}).get("query", {}).get("pages", {}) or {}
                    for p in pages.values():
                        ii = (p.get("imageinfo") or [{}])[0]
                        mime = str(ii.get("mime") or "").lower()
                        src = str(ii.get("thumburl") or ii.get("url") or "")
                        iw = int(ii.get("width") or 0)
                        if mime not in ("image/jpeg", "image/png") or iw < 600 or not src or src in seen_urls:
                            continue
                        raw = _download_valid_image(src, timeout=timeout)
                        if raw:
                            seen_urls.add(src)
                            return raw, "wikimedia_commons", title
        except Exception as exc:
            logger.debug(f"Wikimedia search error ({variant}): {exc}")

    return None, "", ""


def call_studio_image_bytes(
    prompt: str,
    *,
    photo_query: str = "",
    aspect_ratio: str = "16:9",
    width: int = 1280,
    mode: str = "auto",
    used_urls: Optional[set] = None,
) -> Tuple[Optional[bytes], str, str]:
    """
    مولّد/مُجهّز الصور الموحد والدائم للمشاهد:
    - mode="auto": يحاول Gemini Image API (إن توفّر مفتاح مدفوع) ثم Wikipedia/Wikimedia Commons الحقيقية.
    - mode="gemini_ai": Gemini Image API فقط.
    - mode="real_photo": صور فوتوغرافية حقيقية من Wikipedia/Wikimedia Commons.
    - mode="card_only": يرجع None لاستخدام البطاقة السينمائية المرسومة.
    يُرجع: (bytes أو None, مصدر الصورة, ملاحظة/مرجع).
    """
    clean_mode = (mode or "auto").strip().lower()
    if clean_mode == "card_only":
        return None, "card_only", ""

    if clean_mode in ("auto", "gemini_ai"):
        img_bytes, src, err = _try_gemini_image_bytes(prompt, aspect_ratio=aspect_ratio)
        if img_bytes:
            return img_bytes, src, ""
        if clean_mode == "gemini_ai":
            return None, "gemini_unavailable", err

    if clean_mode in ("auto", "real_photo"):
        query = (photo_query or "").strip() or (prompt or "").strip()
        img_bytes, src, ref_title = fetch_real_scene_photo_bytes(query, width=width, used_urls=used_urls)
        if img_bytes:
            return img_bytes, src, ref_title

    return None, "unavailable", ""


_MUSIC_KEY_COOLDOWN_UNTIL: Dict[str, float] = {}


def _extract_interaction_audio(data: Dict[str, Any]) -> Tuple[Optional[bytes], str, str]:
    """استخراج بيانات الصوت والنص (الكلمات إن وجدت) من استجابة v1beta/interactions."""
    lyrics_parts: List[str] = []
    audio_b64 = ""
    audio_mime = "audio/mpeg"

    out_audio = data.get("output_audio")
    if isinstance(out_audio, dict) and out_audio.get("data"):
        audio_b64 = str(out_audio.get("data") or "")
        audio_mime = str(out_audio.get("mime_type") or "audio/mpeg")

    out_text = data.get("output_text")
    if isinstance(out_text, str) and out_text.strip():
        lyrics_parts.append(out_text.strip())

    for step in data.get("steps") or []:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        for block in step.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "audio" and block.get("data") and not audio_b64:
                audio_b64 = str(block.get("data") or "")
                audio_mime = str(block.get("mime_type") or "audio/mpeg")
            elif btype == "text" and block.get("text"):
                lyrics_parts.append(str(block["text"]).strip())

    if not audio_b64:
        return None, "", "\n".join(lyrics_parts)
    try:
        raw = base64.b64decode(audio_b64)
        return (raw if len(raw) > 512 else None), audio_mime, "\n".join(lyrics_parts)
    except Exception:
        return None, "", "\n".join(lyrics_parts)


def _normalize_music_mime(mime: str, filename: str = "") -> str:
    m = (mime or "").strip().lower()
    ext = Path(filename or "").suffix.lower()
    if m in ("audio/mp3", "audio/mpeg") or ext == ".mp3":
        return "audio/mpeg"
    if m in ("audio/wav", "audio/x-wav", "audio/wave") or ext == ".wav":
        return "audio/wav"
    return "audio/mpeg" if ext != ".wav" else "audio/wav"


def call_studio_music_bytes(
    prompt: str,
    *,
    model: Optional[str] = None,
    output_format: str = "mp3",
    previous_interaction_id: Optional[str] = None,
    reference_audio_bytes: Optional[bytes] = None,
    reference_mime_type: str = "audio/wav",
    timeout_per_req: float = 240.0,
) -> Tuple[Optional[bytes], str, str, str, str, str]:
    """
    توليد أو تعديل أغنية كاملة بغناء وتوزيع موسيقي عبر Lyria (v1beta/interactions).
    يدعم التعديل متعدد الأدوار عبر previous_interaction_id ورفع مرجع موسيقي بدون غناء.
    ملاحظة: جميع نماذج Lyria تتطلب مفتاح Gemini مُفعّل عليه الفوترة (Paid Tier).
    يُرجع: (audio_bytes, mime_type, model_used, interaction_id, lyrics_text, error_reason).
    """
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return None, "", "", "", "", "prompt_empty"

    all_keys = get_gemini_keys()
    if not all_keys:
        return None, "", "", "", "", "no_gemini_keys"

    now = time.time()
    with _STATE_LOCK:
        active_keys = [k for k in all_keys if _MUSIC_KEY_COOLDOWN_UNTIL.get(k, 0.0) <= now]
    if not active_keys:
        return None, "", "", "", "", "billing_required_or_cooling"

    fmt = (output_format or "mp3").strip().lower()
    want_wav = fmt == "wav"

    # عند وجود previous_interaction_id أو مرجع صوتي نستخدم lyria-4 حصراً لأنه الوحيد الداعم لهما.
    if previous_interaction_id or reference_audio_bytes:
        candidates = ["lyria-4"]
    elif model and model in MUSIC_MODELS:
        candidates = [model] + [m for m in MUSIC_MODELS if m != model]
    else:
        candidates = list(MUSIC_MODELS)

    input_payload: Any = clean_prompt
    if reference_audio_bytes and not previous_interaction_id:
        norm_mime = _normalize_music_mime(reference_mime_type)
        b64_ref = base64.b64encode(reference_audio_bytes).decode("ascii")
        input_payload = [
            {"type": "text", "text": clean_prompt},
            {"type": "audio", "data": b64_ref, "mime_type": norm_mime},
        ]

    last_err = ""
    billing_block_count = 0
    for key in active_keys:
        for mdl in _available_models(candidates):
            body: Dict[str, Any] = {
                "model": mdl,
                "input": input_payload,
                "store": True,
            }
            if previous_interaction_id:
                body["previous_interaction_id"] = previous_interaction_id
            if want_wav and mdl == "lyria-4":
                body["response_format"] = {"type": "audio", "mime_type": "audio/wav"}
            try:
                resp = requests.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                    headers={
                        "x-goog-api-key": key,
                        "Content-Type": "application/json",
                        "User-Agent": "aistudio-build",
                    },
                    json=body,
                    timeout=timeout_per_req,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    audio_bytes, mime_type, lyrics_txt = _extract_interaction_audio(data)
                    if audio_bytes:
                        inter_id = str(data.get("id") or "")
                        return audio_bytes, mime_type, mdl, inter_id, lyrics_txt, ""
                    last_err = f"empty_audio ({data.get('status', 'unknown')})"
                    continue
                if resp.status_code == 404:
                    _mark_model_unavailable(mdl, 300.0)
                    last_err = f"HTTP 404 ({mdl})"
                    continue
                if resp.status_code in (403, 429):
                    err_txt = ""
                    try:
                        err_txt = str(resp.json().get("error", {}).get("message", ""))[:180]
                    except Exception:
                        err_txt = resp.text[:160]
                    with _STATE_LOCK:
                        _MUSIC_KEY_COOLDOWN_UNTIL[key] = time.time() + 300.0
                    billing_block_count += 1
                    last_err = f"HTTP {resp.status_code}: {err_txt or 'billing_or_quota_required'}"
                    break
                try:
                    err_msg = str(resp.json().get("error", {}).get("message", ""))[:180]
                except Exception:
                    err_msg = resp.text[:160]
                last_err = f"HTTP {resp.status_code}: {err_msg}"
                if "prohibited" in last_err.lower():
                    return None, "", "", "", "", last_err
            except Exception as exc:
                last_err = str(exc)[:180]
                continue

    if billing_block_count == len(active_keys):
        return None, "", "", "", "", f"lyria_requires_billing: {last_err}"
    return None, "", "", "", "", last_err or "lyria_unavailable"


def call_studio_audio_analysis_json(
    audio_bytes: bytes,
    *,
    mime_type: str = "audio/mp3",
    prompt: str = "",
    timeout_per_req: float = 40.0,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    تحليل مقطع صوتي مستخرج من فيديو أو ملف صوتي عبر الاستماع الفعلي لنماذج Gemini متعددة الوسائط.
    يُرتب gemini-3-flash-preview أولاً لأنه الأدق في رصد الإيقاع والطبول والآلات والتأثيرات.
    """
    if not audio_bytes or len(audio_bytes) < 512:
        return None, "audio_empty"
    if not (prompt or "").strip():
        return None, "prompt_empty"

    all_keys = get_gemini_keys()
    keys_order = _ordered_keys_for_attempt(all_keys)
    if not keys_order:
        return None, "no_gemini_keys"

    norm_mime = (mime_type or "audio/mp3").strip().lower()
    if norm_mime == "audio/mpeg":
        norm_mime = "audio/mp3"
    b64_audio = base64.b64encode(audio_bytes).decode("ascii")
    candidates = ["gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"]

    last_err = ""
    for key in keys_order:
        for model in _available_models(candidates):
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = requests.post(
                    url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": key},
                    json={
                        "contents": [{
                            "role": "user",
                            "parts": [
                                {"inlineData": {"mimeType": norm_mime, "data": b64_audio}},
                                {"text": prompt},
                            ],
                        }],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.15,
                            "maxOutputTokens": 2048,
                        },
                    },
                    timeout=timeout_per_req,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    raw_txt = "".join(str(p.get("text") or "") for p in parts).strip()
                    if raw_txt:
                        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.IGNORECASE).strip()
                        try:
                            parsed = json.loads(cleaned)
                            if isinstance(parsed, dict):
                                return parsed, model
                        except Exception:
                            m = re.search(r"\{[\s\S]*\}", cleaned)
                            if m:
                                parsed = json.loads(m.group(0))
                                if isinstance(parsed, dict):
                                    return parsed, model
                    last_err = f"invalid_json ({model})"
                elif resp.status_code == 404:
                    _mark_model_unavailable(model)
                    last_err = f"HTTP 404 ({model})"
                elif resp.status_code in (403, 429):
                    _mark_key_cooldown(key, _KEY_COOLDOWN_SEC)
                    last_err = f"HTTP {resp.status_code}"
                    break
                else:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:140]}"
            except Exception as exc:
                last_err = str(exc)[:140]
                continue
    return None, last_err or "audio_analysis_failed"


_HEARTMULA_MIRRORS: List[Tuple[str, str]] = [
    ("heartmula:mrfakename", "https://mrfakename-heartmula.hf.space"),
    ("heartmula:projectlosangeles", "https://projectlosangeles-heartmula.hf.space"),
    ("heartmula:daesung1", "https://daesung1-heartmula.hf.space"),
]
_ACESTEP_V15_BASE = "https://ace-music-ace-step-v1-5.hf.space"


def get_hf_token() -> str:
    """قراءة رمز Hugging Face الاختياري من متغيرات البيئة فقط (بدون أي قيم ثابتة في الكود)."""
    for env_name in ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HF_API_TOKEN"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    return ""


def _hf_headers() -> Dict[str, str]:
    tok = get_hf_token()
    hdr = {"User-Agent": _IMAGE_UA}
    if tok:
        hdr["Authorization"] = f"Bearer {tok}"
    return hdr


def _is_valid_audio_bytes(raw: bytes) -> Tuple[bool, str]:
    if not raw or len(raw) < 4096:
        return False, ""
    head = raw[:12]
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return True, "audio/wav"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return True, "audio/mpeg"
    if head[:4] == b"fLaC":
        return True, "audio/flac"
    if head[:4] == b"OggS":
        return True, "audio/ogg"
    return False, ""


def _call_gradio_queue(
    base_url: str,
    api_prefix: str,
    fn_index: int,
    trigger_id: Any,
    data: List[Any],
    *,
    timeout_total: float = 120.0,
) -> Tuple[Optional[List[Any]], str]:
    """عميل Gradio 5/6 خفيف عبر requests فقط (queue/join + queue/data SSE)."""
    import uuid as _uuid

    prefix = (api_prefix or "/gradio_api").rstrip("/")
    sh = _uuid.uuid4().hex[:12]
    hdr = _hf_headers()
    hdr["Content-Type"] = "application/json"

    join_payload = {
        "data": data,
        "event_data": None,
        "fn_index": fn_index,
        "trigger_id": trigger_id,
        "session_hash": sh,
    }
    try:
        rj = requests.post(f"{base_url}{prefix}/queue/join", headers=hdr, json=join_payload, timeout=20)
        if rj.status_code != 200:
            return None, f"queue_join HTTP {rj.status_code}: {rj.text[:160]}"
    except Exception as exc:
        return None, f"queue_join error: {str(exc)[:140]}"

    deadline = time.time() + max(20.0, timeout_total)
    try:
        with requests.get(
            f"{base_url}{prefix}/queue/data",
            params={"session_hash": sh},
            headers=_hf_headers(),
            stream=True,
            timeout=(15, max(25.0, timeout_total)),
        ) as rs:
            if rs.status_code != 200:
                return None, f"queue_data HTTP {rs.status_code}"
            for raw_line in rs.iter_lines(decode_unicode=True):
                if time.time() > deadline:
                    return None, "timeout_waiting_gpu"
                if not raw_line or not raw_line.startswith("data: "):
                    continue
                try:
                    msg = json.loads(raw_line[6:])
                except Exception:
                    continue
                mtype = msg.get("msg")
                if mtype == "process_completed":
                    out = msg.get("output") or {}
                    if not msg.get("success"):
                        err = str(out.get("error") or out.get("title") or "worker_failed")[:220]
                        return None, err
                    return out.get("data") or [], ""
    except Exception as exc:
        return None, f"queue_stream error: {str(exc)[:140]}"

    return None, "stream_ended_without_result"


def _extract_gradio_file_url(item: Any, base_url: str, api_prefix: str = "/gradio_api") -> str:
    if isinstance(item, dict):
        u = str(item.get("url") or "").strip()
        if u.startswith(("https://", "http://")):
            return u
        p = str(item.get("path") or "").strip()
        if p:
            return f"{base_url}{(api_prefix or '/gradio_api').rstrip('/')}/file={p}"
    elif isinstance(item, list) and item:
        return _extract_gradio_file_url(item[0], base_url, api_prefix)
    elif isinstance(item, str) and item.startswith(("https://", "http://")):
        return item
    return ""


def _try_heartmula_space(
    base_url: str,
    lyrics: str,
    tags: str,
    duration_sec: int,
    *,
    timeout_total: float = 125.0,
) -> Tuple[Optional[bytes], str, str]:
    try:
        cfg_r = requests.get(f"{base_url}/config", headers=_hf_headers(), timeout=15)
        if cfg_r.status_code != 200:
            return None, "", f"config HTTP {cfg_r.status_code}"
        cfg = cfg_r.json()
    except Exception as exc:
        return None, "", f"config error: {str(exc)[:120]}"

    api_prefix = str(cfg.get("api_prefix") or "/gradio_api")
    dep = None
    for d in cfg.get("dependencies") or []:
        if d.get("api_name") == "generate_music" and len(d.get("inputs") or []) == 6:
            dep = d
            break
    if not dep:
        return None, "", "generate_music_endpoint_missing"

    safe_dur = max(20, min(90, int(duration_sec or 45)))
    data = [
        lyrics,
        tags,
        safe_dur,
        1.0,   # Temperature
        50,    # Top-K
        1.5,   # CFG Scale
    ]
    trigger_id = (dep.get("targets") or [[None]])[0][0]
    out_data, err = _call_gradio_queue(
        base_url,
        api_prefix,
        int(dep["id"]),
        trigger_id,
        data,
        timeout_total=timeout_total,
    )
    if err or not out_data:
        return None, "", err or "empty_output"

    file_url = _extract_gradio_file_url(out_data[0], base_url, api_prefix)
    if not file_url:
        return None, "", "audio_url_missing"
    try:
        dl = requests.get(file_url, headers=_hf_headers(), timeout=60)
        if dl.status_code != 200:
            return None, "", f"download HTTP {dl.status_code}"
        ok, mime = _is_valid_audio_bytes(dl.content)
        if not ok:
            return None, "", "invalid_audio_bytes"
        return dl.content, mime, ""
    except Exception as exc:
        return None, "", f"download error: {str(exc)[:120]}"


def _try_acestep_v15_space(
    lyrics: str,
    caption: str,
    bpm: int,
    duration_sec: int,
    *,
    vocal_language: str = "ar",
    timeout_total: float = 135.0,
) -> Tuple[Optional[bytes], str, str]:
    """استدعاء ديناميكي لـ ACE-Music/Ace-Step-v1.5 (يدعم العربية 'ar' وموصى به مع HF_TOKEN)."""
    try:
        cfg_r = requests.get(f"{_ACESTEP_V15_BASE}/config", headers=_hf_headers(), timeout=18)
        if cfg_r.status_code != 200:
            return None, "", f"config HTTP {cfg_r.status_code}"
        cfg = cfg_r.json()
    except Exception as exc:
        return None, "", f"config error: {str(exc)[:120]}"

    api_prefix = str(cfg.get("api_prefix") or "/gradio_api")
    comps = {c["id"]: c for c in cfg.get("components") or []}
    dep = None
    for d in cfg.get("dependencies") or []:
        if d.get("api_name") == "generation_wrapper":
            dep = d
            break
    if not dep:
        return None, "", "generation_wrapper_missing"

    data: List[Any] = []
    label_idx: Dict[str, List[int]] = {}
    for idx, cid in enumerate(dep.get("inputs") or []):
        c = comps.get(cid) or {}
        p = c.get("props") or {}
        val = None if c.get("type") == "state" else p.get("value")
        data.append(val)
        lbl = str(p.get("label") or "").strip().lower()
        if lbl:
            label_idx.setdefault(lbl, []).append(idx)

    def _set_first(label_name: str, value: Any) -> None:
        idxs = label_idx.get(label_name.lower())
        if idxs:
            data[idxs[0]] = value

    if len(data) > 1:
        data[1] = "custom"
    _set_first("vocal language (optional)", vocal_language)
    _set_first("vocal language", vocal_language)
    _set_first("prompt", caption)
    _set_first("lyrics", lyrics)
    _set_first("bpm (optional)", max(55, min(165, int(bpm or 120))))
    _set_first("audio duration (seconds)", max(20, min(90, int(duration_sec or 45))))
    _set_first("batch size", 1)
    _set_first("audio format", "mp3")
    _set_first("random seed", True)

    trigger_id = (dep.get("targets") or [[None]])[0][0]
    out_data, err = _call_gradio_queue(
        _ACESTEP_V15_BASE,
        api_prefix,
        int(dep["id"]),
        trigger_id,
        data,
        timeout_total=timeout_total,
    )
    if err or not out_data:
        return None, "", err or "empty_output"

    file_url = _extract_gradio_file_url(out_data[0], _ACESTEP_V15_BASE, api_prefix)
    if not file_url:
        return None, "", "audio_url_missing"
    try:
        dl = requests.get(file_url, headers=_hf_headers(), timeout=60)
        if dl.status_code != 200:
            return None, "", f"download HTTP {dl.status_code}"
        ok, mime = _is_valid_audio_bytes(dl.content)
        if not ok:
            return None, "", "invalid_audio_bytes"
        return dl.content, mime, ""
    except Exception as exc:
        return None, "", f"download error: {str(exc)[:120]}"


def call_studio_free_song_bytes(
    lyrics: str,
    tags: str,
    *,
    caption: str = "",
    bpm: int = 120,
    duration_sec: int = 45,
    vocal_language: str = "ar",
    timeout_per_mirror: float = 125.0,
) -> Tuple[Optional[bytes], str, str, str]:
    """
    توليد أغنية حقيقية بغناء وتلحين كامل مجاناً عبر نماذج المصادر المفتوحة على Hugging Face ZeroGPU:
      1) مرايا HeartMuLa (الأسرع وموثوق بالعربية بدون مفتاح — 48kHz).
      2) ACE-Music/Ace-Step-v1.5 (عند توفر HF_TOKEN في بيئة السيرفر أو كمحاولة إضافية).
    يُرجع: (audio_bytes, mime_type, engine_name, error_summary).
    """
    clean_lyrics = (lyrics or "").strip()
    clean_tags = re.sub(r"\s+", " ", (tags or "arabic pop, upbeat, vocals, studio")).strip()[:260]
    clean_caption = (caption or clean_tags).strip()[:450]
    if not clean_lyrics:
        clean_lyrics = "[Verse]\nموسيقى وأمل ونور"

    errors: List[str] = []

    # إذا توفر HF_TOKEN نجرب ACE-Step v1.5 أيضاً كخيار غنائي متقدم، لكن نبدأ دائماً بمرايا HeartMuLa المثبتة.
    for engine_name, base_url in _HEARTMULA_MIRRORS:
        audio_bytes, mime, err = _try_heartmula_space(
            base_url,
            clean_lyrics,
            clean_tags,
            duration_sec,
            timeout_total=timeout_per_mirror,
        )
        if audio_bytes:
            return audio_bytes, mime, engine_name, ""
        errors.append(f"{engine_name}: {err}")
        logger.info(f"Free singing mirror {engine_name} skipped: {err}")

    if get_hf_token():
        audio_bytes, mime, err = _try_acestep_v15_space(
            clean_lyrics,
            clean_caption,
            bpm,
            duration_sec,
            vocal_language=vocal_language,
            timeout_total=timeout_per_mirror,
        )
        if audio_bytes:
            return audio_bytes, mime, "acestep-v1.5:hf", ""
        errors.append(f"acestep-v1.5: {err}")
    else:
        errors.append("acestep-v1.5: يحتاج HF_TOKEN لحصة ZeroGPU (180s)")

    return None, "", "", " | ".join(errors)[:420]


def get_studio_ai_status() -> Dict[str, Any]:
    """إرجاع حالة آمنة لمفاتيح الذكاء الاصطناعي والنماذج دون كشف أي أسرار."""
    all_keys = get_gemini_keys()
    groq_keys = get_groq_keys()
    hf_ok = bool(get_hf_token())
    now = time.time()
    with _STATE_LOCK:
        cooling_count = sum(1 for k in all_keys if _KEY_COOLDOWN_UNTIL.get(k, 0.0) > now)
        img_cooling = sum(1 for k in all_keys if _IMAGE_KEY_COOLDOWN_UNTIL.get(k, 0.0) > now)
        music_cooling = sum(1 for k in all_keys if _MUSIC_KEY_COOLDOWN_UNTIL.get(k, 0.0) > now)
        unavailable_models = [m for m, ts in _MODEL_UNAVAILABLE_UNTIL.items() if ts > now]
    groq_ok = bool(groq_keys)
    return {
        "gemini_keys_total": len(all_keys),
        "gemini_keys_ready": max(0, len(all_keys) - cooling_count),
        "gemini_image_keys_ready": max(0, len(all_keys) - img_cooling),
        "gemini_music_keys_ready": max(0, len(all_keys) - music_cooling),
        "groq_configured": groq_ok,
        "groq_keys_total": len(groq_keys),
        "hf_token_configured": hf_ok,
        "free_singing_ready": True,
        "free_singing_engine": "HeartMuLa (3 مرايا مجانية)" + (" + ACE-Step v1.5" if hf_ok else ""),
        "free_singing_mirrors": [m[0] for m in _HEARTMULA_MIRRORS] + (["acestep-v1.5:hf"] if hf_ok else []),
        "text_models": TEXT_MODELS,
        "code_models": CODE_MODELS,
        "image_models": IMAGE_MODELS,
        "tts_models": TTS_MODELS,
        "music_models": MUSIC_MODELS,
        "lyria_engine": "Gemini Lyria (v1beta/interactions)",
        "real_photo_engine": "Wikipedia PageImages + Wikimedia Commons (permanent, free)",
        "temporarily_unavailable_models": unavailable_models,
        "provider_label": (
            f"Gemini AI ({len(all_keys)} مفاتيح نشطة)" + (" + Groq" if groq_ok else "")
            if all_keys
            else ("Groq AI" if groq_ok else "معالجة محلية")
        ),
    }
