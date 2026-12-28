# -*- coding: utf-8 -*-
"""
live_voice.py: المحادثة الصوتية المباشرة باستخدام مفاتيح AI Doc Analyzer المتتالية.
يدعم مسارين حقيقيين:
1. Gemini Live Bidirectional WebSocket Bridge (عبر Flask-SocketIO) عند توفر مكتبة websockets.
2. محادثة صوتية سريعة متوافقة مع جميع المفاتيح المجانية (Multimodal Audio Input عبر REST)
   تستقبل مقطع صوت المستخدم (WebM/WAV/OGG/MP4/PCM) وترسله مباشرة إلى Gemini مع سياق RAG اختياري
   لتعيد إجابة نصية فورية (تُقرأ صوتياً في المتصفح عبر Web Speech Synthesis أو تُعرض كتابياً).
"""

import asyncio
import base64
import importlib.util
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

import requests

GEMINI_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
GEMINI_LIVE_MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-2.0-flash-exp").strip() or "gemini-2.0-flash-exp"


def has_websockets() -> bool:
    return importlib.util.find_spec("websockets") is not None


class GeminiLiveSocketBridge:
    """جسر صوتي مباشر ثنائي الاتجاه بين المتصفح (Socket.IO) وGemini Live WebSocket."""

    def __init__(self, socketio, sid: str, key_rotator, voice_name: str = "Puck"):
        self.socketio = socketio
        self.sid = sid
        self.key_rotator = key_rotator
        self.voice_name = voice_name
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._in_queue: Optional[asyncio.Queue] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def push_audio_chunk(self, b64_pcm16: str) -> None:
        if self._stop_event.is_set() or not self._loop or not self._in_queue:
            return
        try:
            self._loop.call_soon_threadsafe(self._in_queue.put_nowait, b64_pcm16)
        except Exception:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._loop and self._in_queue:
            try:
                self._loop.call_soon_threadsafe(self._in_queue.put_nowait, None)
            except Exception:
                pass

    def _emit(self, payload: Dict[str, Any]) -> None:
        try:
            self.socketio.emit("ai_voice_event", payload, to=self.sid)
        except Exception:
            pass

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._session_main())
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _session_main(self) -> None:
        try:
            import websockets
        except ImportError:
            self._emit({
                "type": "fallback",
                "message": "مكتبة websockets غير مثبتة على هذا الخادم؛ سيتم استخدام الوضع الصوتي السريع المتوافق مع جميع المفاتيح.",
            })
            return

        candidates = self.key_rotator.get_candidate_keys()
        if not candidates:
            self._emit({"type": "error", "message": "لا توجد مفاتيح Gemini متاحة."})
            return

        self._in_queue = asyncio.Queue(maxsize=200)
        ws_conn = None
        connected_info = None
        last_err = ""

        for key_id, raw_key, k_info in candidates:
            url = f"{GEMINI_WS_URL}?key={raw_key}"
            try:
                ws_conn = await websockets.connect(url, max_size=10 * 1024 * 1024, open_timeout=12)
                setup = {
                    "setup": {
                        "model": f"models/{GEMINI_LIVE_MODEL}",
                        "generation_config": {
                            "response_modalities": ["AUDIO"],
                            "speech_config": {
                                "voice_config": {"prebuilt_voice_config": {"voice_name": self.voice_name}}
                            },
                        },
                    }
                }
                await ws_conn.send(json.dumps(setup))
                # انتظار setupComplete
                for _ in range(10):
                    raw = await asyncio.wait_for(ws_conn.recv(), timeout=10)
                    msg = json.loads(raw)
                    if "setupComplete" in msg:
                        connected_info = (key_id, k_info)
                        break
                if connected_info:
                    self.key_rotator.mark_key_success(key_id)
                    break
                await ws_conn.close()
                ws_conn = None
            except Exception as ex:
                last_err = str(ex)
                if ws_conn:
                    try:
                        await ws_conn.close()
                    except Exception:
                        pass
                    ws_conn = None
                if "429" in last_err or "403" in last_err or "401" in last_err:
                    self.key_rotator.mark_key_rate_limited(key_id, cooldown=60)
                else:
                    self.key_rotator.mark_key_error(key_id, last_err)

        if not ws_conn or not connected_info:
            self._emit({
                "type": "fallback",
                "message": (
                    "تعذر فتح جلسة Gemini Live الصوتية مباشرة (غالباً بسبب حدود الطبقة المجانية). "
                    "تم التبديل تلقائياً للوضع الصوتي السريع المتوافق مع جميع المفاتيح. "
                    f"({last_err[:120]})"
                ),
            })
            return

        _, k_info = connected_info
        self._emit({
            "type": "ready",
            "mode": "live_ws",
            "model": GEMINI_LIVE_MODEL,
            "key_name": k_info.get("name", ""),
            "key_hint": k_info.get("hint", ""),
        })

        async def _send_loop():
            while not self._stop_event.is_set():
                chunk = await self._in_queue.get()
                if chunk is None:
                    break
                await ws_conn.send(json.dumps({
                    "realtime_input": {
                        "media_chunks": {
                            "mime_type": "audio/pcm;rate=16000",
                            "data": chunk,
                        }
                    }
                }))

        async def _recv_loop():
            async for raw in ws_conn:
                if self._stop_event.is_set():
                    break
                msg = json.loads(raw)
                server_content = msg.get("serverContent", {})
                model_turn = server_content.get("modelTurn", {})
                for part in model_turn.get("parts", []):
                    inline = part.get("inlineData")
                    if inline and inline.get("data"):
                        self._emit({"type": "audio", "data": inline["data"]})
                    if part.get("text"):
                        self._emit({"type": "text", "data": part["text"]})

        t_send = asyncio.create_task(_send_loop())
        t_recv = asyncio.create_task(_recv_loop())
        try:
            done, pending = await asyncio.wait(
                [t_send, t_recv], return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
        except Exception as e:
            self._emit({"type": "error", "message": str(e)})
        finally:
            try:
                await ws_conn.close()
            except Exception:
                pass
            self._emit({"type": "closed"})


_ACTIVE_BRIDGES: Dict[str, GeminiLiveSocketBridge] = {}
_BRIDGES_LOCK = threading.Lock()


def cleanup_voice_session(sid: str) -> None:
    """إيقاف جلسة Gemini Live الصوتية المرتبطة بمعرّف Socket.IO عند الانفصال."""
    if not sid:
        return
    with _BRIDGES_LOCK:
        bridge = _ACTIVE_BRIDGES.pop(sid, None)
    if bridge:
        bridge.stop()


def register_voice_socketio_handlers(socketio, key_rotator) -> None:
    """تسجيل أحداث Socket.IO للجلسة الصوتية المباشرة Gemini Live (بدون استبدال حدث disconnect الرئيسي)."""

    @socketio.on("ai_voice_start")
    def _on_start(data=None):
        from flask import request
        sid = request.sid
        voice_name = str((data or {}).get("voice") or "Puck")
        with _BRIDGES_LOCK:
            old = _ACTIVE_BRIDGES.pop(sid, None)
            if old:
                old.stop()
            bridge = GeminiLiveSocketBridge(socketio, sid, key_rotator, voice_name=voice_name)
            _ACTIVE_BRIDGES[sid] = bridge
        bridge.start()

    @socketio.on("ai_voice_audio")
    def _on_audio(data=None):
        from flask import request
        sid = request.sid
        b64_chunk = (data or {}).get("data") or ""
        if not b64_chunk:
            return
        with _BRIDGES_LOCK:
            bridge = _ACTIVE_BRIDGES.get(sid)
        if bridge:
            bridge.push_audio_chunk(b64_chunk)

    @socketio.on("ai_voice_stop")
    def _on_stop():
        from flask import request
        cleanup_voice_session(request.sid)


def process_voice_turn_with_groq(
    audio_bytes: bytes,
    mime_type: str,
    rag_context: str = "",
    history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """
    مسار صوتي سريع جداً عبر Groq: STT (Whisper v3) -> LLM (openai/gpt-oss-120b مع خطط بديلة).
    متوافق مع جميع مفاتيح Groq المحفوظة في .env مع التدوير التلقائي.
    """
    from ai_doc_agent.groq_service import groq_chat_completion, groq_transcribe_audio_bytes

    t0 = time.time()
    ext_map = {
        "audio/webm": "voice.webm",
        "audio/wav": "voice.wav",
        "audio/x-wav": "voice.wav",
        "audio/mp4": "voice.m4a",
        "audio/mpeg": "voice.mp3",
        "audio/ogg": "voice.ogg",
        "audio/flac": "voice.flac",
    }
    clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
    fname = ext_map.get(clean_mime, "voice.webm")

    stt = groq_transcribe_audio_bytes(audio_bytes, filename=fname, language="ar")
    if not stt.get("success"):
        return {"success": False, "error": stt.get("error") or "تعذر تحويل الصوت إلى نص عبر Groq Whisper."}

    transcript = (stt.get("text") or "").strip()
    sys_parts = [
        "أنت مساعد صوتي ذكي وسريع. أجب بإيجاز ووضوح وباللغة العربية الطبيعية دون رموز Markdown زائدة.",
    ]
    if rag_context:
        sys_parts.append(f"اعتمد على المستندات التالية عند الإجابة:\n{rag_context[:18000]}")

    messages: List[Dict[str, str]] = [{"role": "system", "content": "\n\n".join(sys_parts)}]
    if history:
        for m in history[-6:]:
            role = "user" if m.get("role") == "user" else "assistant"
            content = str(m.get("content") or "").strip()
            if content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": transcript})

    llm = groq_chat_completion(messages=messages, temperature=0.4, max_tokens=1024)
    if not llm.get("success"):
        return {
            "success": False,
            "transcript": transcript,
            "error": llm.get("error") or "تعذر توليد الرد عبر Groq.",
        }

    return {
        "success": True,
        "provider": "groq",
        "transcript": transcript,
        "reply": (llm.get("text") or "").strip(),
        "key_name": llm.get("key_name", stt.get("key_name", "Groq")),
        "key_hint": llm.get("key_hint", stt.get("key_hint", "")),
        "model": f"{stt.get('model', 'whisper-large-v3')} + {llm.get('model', 'openai/gpt-oss-120b')}",
        "elapsed_seconds": round(time.time() - t0, 2),
    }


def _process_voice_turn_with_gemini(
    audio_bytes: bytes,
    mime_type: str,
    key_rotator,
    rag_context: str = "",
    history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """معالجة دور صوتي واحد عبر Gemini Multimodal Audio Input مع التدوير الكامل للمفاتيح."""
    candidates = key_rotator.get_candidate_keys()
    if not candidates:
        return {"success": False, "error": "لا توجد مفاتيح Gemini متاحة."}

    b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
    clean_mime = (mime_type or "audio/webm").split(";")[0].strip() or "audio/webm"

    hist_text = ""
    if history:
        lines = []
        for m in history[-6:]:
            role_lbl = "المستخدم" if m.get("role") == "user" else "المساعد"
            lines.append(f"{role_lbl}: {m.get('content', '')}")
        hist_text = "\n".join(lines)

    prompt_parts = [
        "استمع بعناية إلى كلام المستخدم في التسجيل الصوتي المرفق.",
        "أعد النتيجة بصيغة JSON فقط بدون أي نص خارج JSON، بالشكل التالي:",
        '{"transcript": "ما قاله المستخدم حرفياً", "reply": "إجابتك الصوتية الواضحة والمختصرة والطبيعية باللغة العربية"}',
    ]
    if rag_context:
        prompt_parts.append(f"\nاعتمد على المستندات التالية عند الإجابة:\n{rag_context[:20000]}")
    if hist_text:
        prompt_parts.append(f"\nسجل المحادثة السابق:\n{hist_text}")

    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": clean_mime, "data": b64_audio}},
                {"text": "\n".join(prompt_parts)},
            ],
        }],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 2048},
    }

    models = ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-2.0-flash"]
    t0 = time.time()
    last_err = ""

    for key_id, raw_key, k_info in candidates:
        for curr_model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{curr_model}:generateContent"
            try:
                res = requests.post(
                    url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": raw_key},
                    json=payload,
                    timeout=60,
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
                raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                key_rotator.mark_key_success(key_id)

                transcript = ""
                reply = raw_text
                cleaned = raw_text.strip()
                if cleaned.startswith("```"):
                    cleaned = cleaned.strip("`").replace("json\n", "", 1).strip()
                try:
                    parsed = json.loads(cleaned)
                    if isinstance(parsed, dict):
                        transcript = str(parsed.get("transcript") or "").strip()
                        reply = str(parsed.get("reply") or raw_text).strip()
                except Exception:
                    pass

                return {
                    "success": True,
                    "provider": "gemini",
                    "transcript": transcript,
                    "reply": reply,
                    "key_name": k_info.get("name", key_id),
                    "key_hint": k_info.get("hint", f"...{raw_key[-4:]}"),
                    "model": curr_model,
                    "elapsed_seconds": round(time.time() - t0, 2),
                }
            except Exception as ex:
                last_err = str(ex)
                key_rotator.mark_key_error(key_id, last_err)
                break

    return {"success": False, "error": f"تعذر تحليل الصوت عبر Gemini: {last_err}"}


def process_voice_turn(
    audio_bytes: bytes,
    mime_type: str,
    key_rotator,
    rag_context: str = "",
    history: Optional[List[Dict[str, str]]] = None,
    provider: str = "auto",
) -> Dict[str, Any]:
    """
    معالجة دور صوتي واحد مع تبديل تلقائي (Fallback) بين Gemini و Groq:
    - provider='groq': يبدأ بـ Groq (Whisper + GPT-OSS 120B) ثم ينتقل لـ Gemini عند الفشل.
    - provider='gemini' أو 'auto': يبدأ بـ Gemini ثم ينتقل تلقائياً لـ Groq عند الفشل أو تجاوز الحدود.
    """
    if not audio_bytes:
        return {"success": False, "error": "المقطع الصوتي فارغ."}

    from ai_doc_agent.groq_service import is_groq_configured
    choice = (provider or "auto").strip().lower()

    if choice == "groq":
        order = ["groq", "gemini"]
    else:
        order = ["gemini", "groq"]

    errors = []
    for p in order:
        if p == "groq":
            if not is_groq_configured():
                errors.append("Groq: غير مضبوط")
                continue
            res = process_voice_turn_with_groq(audio_bytes, mime_type, rag_context=rag_context, history=history)
        else:
            res = _process_voice_turn_with_gemini(audio_bytes, mime_type, key_rotator, rag_context=rag_context, history=history)
        if res.get("success"):
            if len(errors) > 0:
                res["fallbackUsed"] = True
            return res
        errors.append(f"{p}: {res.get('error', 'فشل')}")

    return {"success": False, "error": "تعذر تحليل الصوت عبر المزودين المتاحين: " + " | ".join(errors)}
