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
    "gemini-helium",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest",
]

CODE_MODELS: List[str] = [
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest",
]

TTS_MODELS: List[str] = [
    "gemini-3.8-flash-lite-tts",
    "gemini-3.8-flash-tts",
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


def get_groq_key() -> str:
    """جلب مفتاح Groq من config.py أو البيئة."""
    try:
        import config as _cfg
        key = (_cfg.get_groq_api_key() or "").strip()
        if key:
            return key
    except Exception:
        pass
    return os.environ.get("GROQ_API_KEY", "").strip()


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
    """الانتقال التلقائي إلى Groq عند استنفاد مفاتيح Gemini."""
    groq_key = get_groq_key()
    if not groq_key:
        return None, ""
    try:
        from groq import Groq
        client = Groq(api_key=groq_key)
    except Exception as exc:
        logger.debug(f"Groq init error: {exc}")
        return None, ""

    msgs: List[Dict[str, str]] = []
    if system_instruction:
        msgs.append({"role": "system", "content": system_instruction})
    elif json_mode:
        msgs.append({"role": "system", "content": "أرجع كائن أو مصفوفة JSON صالحة فقط بدون أي شرح أو markdown."})
    msgs.append({"role": "user", "content": prompt})

    groq_models: List[str] = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
    try:
        import config as _cfg
        cfg_model = (_cfg.MODEL_CODE if prefer_code else _cfg.MODEL_TEXT) or ""
        if cfg_model and cfg_model not in groq_models:
            groq_models.insert(0, cfg_model)
    except Exception:
        pass

    for model_name in groq_models:
        try:
            kwargs: Dict[str, Any] = {
                "model": model_name,
                "messages": msgs,
                "temperature": temperature,
                "max_tokens": min(max_tokens, 8000),
            }
            if json_mode and model_name in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant"):
                kwargs["response_format"] = {"type": "json_object"}
            resp = client.chat.completions.create(**kwargs)
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return content, f"Groq:{model_name}"
        except Exception as exc:
            logger.debug(f"Groq model {model_name} failed: {exc}")
            # إن فشل response_format نعيد بدون json_mode لنفس النموذج
            if json_mode and "response_format" in str(exc).lower():
                try:
                    resp = client.chat.completions.create(
                        model=model_name,
                        messages=msgs,
                        temperature=temperature,
                        max_tokens=min(max_tokens, 8000),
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


def get_studio_ai_status() -> Dict[str, Any]:
    """إرجاع حالة آمنة لمفاتيح الذكاء الاصطناعي والنماذج دون كشف أي أسرار."""
    all_keys = get_gemini_keys()
    now = time.time()
    with _STATE_LOCK:
        cooling_count = sum(1 for k in all_keys if _KEY_COOLDOWN_UNTIL.get(k, 0.0) > now)
        unavailable_models = [m for m, ts in _MODEL_UNAVAILABLE_UNTIL.items() if ts > now]
    groq_ok = bool(get_groq_key())
    return {
        "gemini_keys_total": len(all_keys),
        "gemini_keys_ready": max(0, len(all_keys) - cooling_count),
        "groq_configured": groq_ok,
        "text_models": TEXT_MODELS,
        "code_models": CODE_MODELS,
        "tts_models": TTS_MODELS,
        "temporarily_unavailable_models": unavailable_models,
        "provider_label": (
            f"Gemini AI ({len(all_keys)} مفاتيح نشطة)" + (" + Groq" if groq_ok else "")
            if all_keys
            else ("Groq AI" if groq_ok else "معالجة محلية")
        ),
    }
