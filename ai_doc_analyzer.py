# -*- coding: utf-8 -*-
"""
ai_doc_analyzer.py: المحلل والمستكشف الذكي للملفات والمستندات والصور بالذكاء الاصطناعي
================================================================================
نسخة مطوّرة بالكامل تجمع جميع مزايا AI Doc Chat (RAG + Streaming + SSE Progress)
مع قدرات التحليل البصري للصور ودعم جميع صيغ الأوفيس وإدارة المفاتيح المتتالية:
- قاعدة بيانات SQLite دائمة مع تخزين المتجهات (Float32 BLOB) وسجل المحادثة.
- تقطيع ذكي للنصوص (Chunking: 500 كلمة / تداخل 50) + تضمين (gemini-embedding-001) على دفعات (25 مقطع).
- استرجاع دلالي بالتشابه الكوني (Cosine Similarity, Top-K=8) + Smart Context (عتبة 80,000 حرف).
- دعم الصور (PNG, JPG, JPEG, WEBP, GIF, BMP) عبر الرؤية الحاسوبية Gemini Vision مع حفظ دائم على القرص.
- دعم PDF, DOCX, DOC, XLSX, XLS, CSV, PPTX, PPT, TXT, MD, JSON, HTML, XML حتى 100 ميغابايت.
- لصق نصوص مباشرة مع تقطيع وتضمين وبث تقدم فوري SSE.
- بث مباشر لحظي للإجابات (Streaming SSE) مع UTF-8 آمن وإظهار المصادر ونسب التشابه.
- وضعان للمحادثة: من المستندات والصور (RAG) / محادثة عامة.
- تدوير متسلسل فائق السرعة للمفاتيح الدائمة + مفاتيح النظام مع تجاوز فوري (Failover) وإدارة كاملة من الواجهة.
"""

import os
import io
import re
import json
import math
import time
import base64
import random
import string
import struct
import sqlite3
import logging
import zipfile
import threading
import requests
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

logger = logging.getLogger("AiDocAnalyzer")

# ═════════════════════════════════════════════════════════════════════════════
# 1. الإعدادات، النماذج، وحدود RAG
# ═════════════════════════════════════════════════════════════════════════════

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

CHAT_MODEL = (
    os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest").strip()
    or "gemini-flash-lite-latest"
)
EMBED_MODEL = (
    os.environ.get("GEMINI_EMBED_MODEL", "gemini-embedding-001").strip()
    or "gemini-embedding-001"
)


def _dedupe_models(models: List[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for m in models:
        mm = (m or "").strip()
        if mm and mm not in seen:
            seen.add(mm)
            out.append(mm)
    return out


CHAT_FALLBACK_MODELS = _dedupe_models([
    CHAT_MODEL,
    "gemini-flash-latest",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
])
EMBED_FALLBACK_MODELS = _dedupe_models([
    EMBED_MODEL,
    "gemini-embedding-2",
])

MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_WORDS_PER_FILE = 100000              # 100,000 كلمة/ملف (ملائم للملفات الضخمة مع RAG)
CHUNK_WORDS = 500                        # حجم المقطع
CHUNK_OVERLAP = 50                       # تداخل بين المقاطع
EMBED_BATCH_SIZE = 25                    # دفعة أصغر لبث نسبة تقدم أدق وأسرع
TOP_K_CHUNKS = 8                         # عدد المقاطع المسترجعة دلالياً
SMALL_CONTEXT_THRESHOLD = 80000          # أحرف — أقل من هذا يُرسل السياق كاملاً
DEFAULT_KEY_COOLDOWN = 60                # ثوانٍ لراحة المفتاح عند 429/5xx

from config import (
    DATA_DIR as _CONFIG_DATA_DIR,
    AI_DOCS_UPLOADS_DIR as UPLOADS_CACHE_DIR,
    GEMINI_KEYS_CONFIG_FILE as CONFIG_FILE_PATH,
    get_permanent_gemini_keys_records,
    get_all_gemini_keys as _cfg_get_all_gemini_keys,
)

os.makedirs(UPLOADS_CACHE_DIR, exist_ok=True)
DB_PATH = os.path.join(_CONFIG_DATA_DIR, "ai_docs_rag.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
_DB_LOCK = threading.RLock()


# ═════════════════════════════════════════════════════════════════════════════
# 2. قاعدة بيانات SQLite الدائمة للمستندات والصور والمتجهات والمحادثة
# ═════════════════════════════════════════════════════════════════════════════

class NoDocumentsError(RuntimeError):
    """استثناء مخصص عندما تكون قاعدة بيانات المستندات فارغة فعلياً."""


def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_db() -> None:
    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                  id TEXT PRIMARY KEY,
                  name TEXT NOT NULL,
                  size INTEGER DEFAULT 0,
                  size_human TEXT DEFAULT '',
                  mime_type TEXT DEFAULT '',
                  extension TEXT DEFAULT '',
                  source_kind TEXT DEFAULT 'upload',
                  is_image INTEGER DEFAULT 0,
                  image_path TEXT DEFAULT '',
                  char_count INTEGER DEFAULT 0,
                  word_count INTEGER DEFAULT 0,
                  page_count INTEGER DEFAULT 1,
                  chunk_count INTEGER DEFAULT 0,
                  preview_summary TEXT DEFAULT '',
                  created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  document_id TEXT NOT NULL,
                  chunk_index INTEGER NOT NULL,
                  text TEXT NOT NULL,
                  embedding BLOB NOT NULL,
                  word_count INTEGER DEFAULT 0,
                  FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_ai_docs_chunks_doc ON chunks(document_id);

                CREATE TABLE IF NOT EXISTS chat_messages (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  role TEXT NOT NULL,
                  content TEXT NOT NULL,
                  mode TEXT DEFAULT 'grounded',
                  sources_json TEXT DEFAULT '[]',
                  meta_json TEXT DEFAULT '{}',
                  created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()


_init_db()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_doc_id() -> str:
    ms = int(time.time() * 1000)
    rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"doc_{ms}_{rand}"


def _format_size_human(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _to_buffer(values: List[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def _from_buffer(buf: bytes) -> Tuple[float, ...]:
    count = len(buf) // 4
    return struct.unpack(f"<{count}f", buf[: count * 4])


def cosine_sim(a: Tuple[float, ...], b: Tuple[float, ...]) -> float:
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for i in range(n):
        ai = a[i]
        bi = b[i]
        dot += ai * bi
        na += ai * ai
        nb += bi * bi
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


# ═════════════════════════════════════════════════════════════════════════════
# 3. مدير تدوير مفاتيح الذكاء الاصطناعي المتتالية (GeminiKeyRotator)
# ═════════════════════════════════════════════════════════════════════════════

def _decode_secret(val: str) -> str:
    """فك ترميز آمن ومحمي للمفاتيح المشفرة بـ Base64"""
    if not val:
        return ""
    try:
        decoded = base64.b64decode(val.encode("utf-8")).decode("utf-8").strip()
        if decoded.startswith("AQ.") or decoded.startswith("AIzaSy"):
            return decoded
        return val.strip()
    except Exception:
        return val.strip()


def _is_valid_key(key: str) -> bool:
    k = (key or "").strip()
    if not k or len(k) < 12:
        return False
    if k.startswith("__AIST") or "your_gemini_api_key" in k.lower():
        return False
    return True


DEFAULT_KEYS_TEMPLATE = [
    {
        "id": item["id"],
        "name": item["name"],
        "hint": item["hint"],
        "key": item["key"],
        "encoded_key": item["encoded_key"],
        "project_id": item.get("project_id", "gen-lang-client-0197022210"),
        "tier": item.get("tier", "Free tier"),
        "active": True,
        "priority": item["priority"],
    }
    for item in get_permanent_gemini_keys_records(include_env=False)
]


class GeminiKeyRotator:
    """
    يدير تدوير مفاتيح Gemini بالتتابع (Round-Robin) مع تجاوز تلقائي فوري
    لأي مفتاح يتجاوز الحصة (429/401/403) أو يواجه خطأ عابراً، بالإضافة إلى
    استخدام مفاتيح النظام الإضافية كاحتياط لضمان عدم التوقف أبداً.
    """

    def __init__(self, config_path: str = CONFIG_FILE_PATH):
        self.config_path = config_path
        self._lock = threading.RLock()
        self.current_index = 0
        self.keys_data: List[Dict[str, Any]] = []
        self.stats: Dict[str, Dict[str, Any]] = {}
        self.cooldown_seconds = DEFAULT_KEY_COOLDOWN
        self.default_model = CHAT_MODEL
        self.load_config()

    def load_config(self):
        with self._lock:
            loaded_keys: List[Dict[str, Any]] = []
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        loaded_keys = data.get("keys", [])
                        self.cooldown_seconds = data.get("rate_limit_cooldown_seconds", DEFAULT_KEY_COOLDOWN)
                        self.default_model = data.get("default_model", CHAT_MODEL)
                except Exception as e:
                    logger.error(f"Error loading gemini_keys_config.json: {e}")

            if not loaded_keys:
                loaded_keys = [dict(k) for k in DEFAULT_KEYS_TEMPLATE]

            for k_item in loaded_keys:
                if not k_item.get("key") and k_item.get("encoded_key"):
                    k_item["key"] = _decode_secret(k_item["encoded_key"])

            env_keys_str = os.environ.get("GEMINI_API_KEYS", "")
            env_keys_list = [k.strip() for k in re.split(r"[,;\n]+", env_keys_str) if _is_valid_key(k)]
            for i, k_item in enumerate(loaded_keys):
                env_single = os.environ.get(f"GEMINI_KEY_{i+1}", "")
                if _is_valid_key(env_single) and not k_item.get("key"):
                    k_item["key"] = env_single
                elif i < len(env_keys_list) and not k_item.get("key"):
                    k_item["key"] = env_keys_list[i]

            self.keys_data = loaded_keys
            for k_item in self.keys_data:
                k_id = k_item["id"]
                self.stats.setdefault(k_id, {
                    "requests": 0,
                    "success": 0,
                    "rate_limits": 0,
                    "errors": 0,
                    "cooldown_until": 0.0,
                    "last_used": None,
                    "last_status": "ready",
                })

    def save_config(self) -> bool:
        with self._lock:
            try:
                disk_keys = []
                for k in self.keys_data:
                    k_copy = dict(k)
                    raw_k = k_copy.get("key", "").strip()
                    if raw_k:
                        k_copy["encoded_key"] = base64.b64encode(raw_k.encode("utf-8")).decode("utf-8")
                        k_copy["key"] = ""
                    disk_keys.append(k_copy)

                payload = {
                    "keys": disk_keys,
                    "rotation_mode": "sequential_round_robin",
                    "auto_failover": True,
                    "rate_limit_cooldown_seconds": self.cooldown_seconds,
                    "default_model": self.default_model,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)

                mirror_dir = os.path.join(os.path.dirname(self.config_path), "data")
                if os.path.exists(mirror_dir):
                    mirror_path = os.path.join(mirror_dir, "gemini_keys_config.json")
                    with open(mirror_path, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=2)

                logger.info("Saved gemini_keys_config.json successfully.")
                return True
            except Exception as e:
                logger.error(f"Error saving gemini_keys_config.json: {e}")
                return False

    def update_key(self, key_id: str, new_key_val: str, name: str = "", active: Optional[bool] = None) -> bool:
        with self._lock:
            for item in self.keys_data:
                if item["id"] == key_id:
                    if new_key_val.strip():
                        item["key"] = new_key_val.strip()
                    if name.strip():
                        item["name"] = name.strip()
                    if active is not None:
                        item["active"] = bool(active)
                    # مسح فترة الراحة عند التحديث
                    st = self.stats.setdefault(key_id, {})
                    st["cooldown_until"] = 0.0
                    st["last_status"] = "ready"
                    break
            else:
                return False
        return self.save_config()

    def _collect_extra_system_keys(self, existing_raw: set) -> List[Tuple[str, str, Dict[str, Any]]]:
        extras: List[Tuple[str, str, Dict[str, Any]]] = []
        raw_pool: List[str] = []

        env_rag = os.environ.get("GEMINI_KEYS", "")
        if env_rag:
            raw_pool.extend(k.strip() for k in env_rag.split(","))
        env_csv = os.environ.get("GEMINI_API_KEYS", "")
        if env_csv:
            raw_pool.extend(k.strip() for k in re.split(r"[,;\n]+", env_csv))
        for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                raw_pool.append(val)

        try:
            raw_pool.extend(_cfg_get_all_gemini_keys())
        except Exception:
            pass

        idx = 1
        for k_val in raw_pool:
            if not _is_valid_key(k_val) or k_val in existing_raw:
                continue
            existing_raw.add(k_val)
            kid = f"pool_extra_{idx}"
            extras.append((
                kid,
                k_val,
                {
                    "id": kid,
                    "name": f"مفتاح إضافي #{idx}",
                    "hint": f"...{k_val[-4:]}",
                    "project_id": "System Pool",
                    "tier": "Fallback Pool",
                },
            ))
            idx += 1
        return extras

    def get_keys_status(self) -> List[Dict[str, Any]]:
        with self._lock:
            res: List[Dict[str, Any]] = []
            now = time.time()
            seen_raw = set()

            for item in self.keys_data:
                k_id = item["id"]
                st = self.stats.get(k_id, {})
                raw_key = item.get("key", "").strip()
                is_configured = _is_valid_key(raw_key)
                if is_configured:
                    seen_raw.add(raw_key)

                masked = item.get("hint", "")
                if is_configured:
                    prefix = raw_key[:7] if len(raw_key) >= 12 else "..."
                    masked = f"{prefix}...{raw_key[-4:]}"

                cooldown_until = st.get("cooldown_until", 0.0)
                is_in_cooldown = cooldown_until > now
                if not item.get("active", True):
                    status_str = "disabled"
                elif not is_configured:
                    status_str = "unconfigured"
                elif is_in_cooldown:
                    status_str = "rate_limited"
                else:
                    status_str = "active"

                res.append({
                    "id": k_id,
                    "name": item.get("name", "Gemini Key"),
                    "hint": item.get("hint", ""),
                    "masked_key": masked,
                    "has_key": is_configured,
                    "active": item.get("active", True),
                    "project_id": item.get("project_id", "gen-lang-client-0197022210"),
                    "tier": item.get("tier", "Free tier"),
                    "status": status_str,
                    "requests": st.get("requests", 0),
                    "success": st.get("success", 0),
                    "rate_limits": st.get("rate_limits", 0),
                    "errors": st.get("errors", 0),
                    "last_used": st.get("last_used"),
                    "cooldown_remaining": max(0, int(cooldown_until - now)),
                    "is_extra": False,
                })

            # إظهار مفتاح النظام البيئي إن وُجد
            system_env_key = os.environ.get("GEMINI_API_KEY", "").strip()
            if _is_valid_key(system_env_key) and system_env_key not in seen_raw:
                st = self.stats.get("system_env", {})
                cooldown_until = st.get("cooldown_until", 0.0)
                res.append({
                    "id": "system_env",
                    "name": "System Environment Key",
                    "hint": f"...{system_env_key[-4:]}",
                    "masked_key": f"AIzaSy...{system_env_key[-4:]}",
                    "has_key": True,
                    "active": True,
                    "project_id": "System Default",
                    "tier": "Environment",
                    "status": "rate_limited" if cooldown_until > now else "active",
                    "requests": st.get("requests", 0),
                    "success": st.get("success", 0),
                    "rate_limits": st.get("rate_limits", 0),
                    "errors": st.get("errors", 0),
                    "last_used": st.get("last_used"),
                    "cooldown_remaining": max(0, int(cooldown_until - now)),
                    "is_extra": True,
                })
            return res

    def get_candidate_keys(self, include_cooldown: bool = False) -> List[Tuple[str, str, Dict[str, Any]]]:
        now = time.time()
        candidates: List[Tuple[str, str, Dict[str, Any]]] = []
        cooldown_fallback: List[Tuple[str, str, Dict[str, Any]]] = []
        seen_raw = set()

        with self._lock:
            n = len(self.keys_data)
            for offset in range(n):
                idx = (self.current_index + offset) % n
                item = self.keys_data[idx]
                if not item.get("active", True):
                    continue
                k_val = item.get("key", "").strip()
                if not _is_valid_key(k_val):
                    continue
                seen_raw.add(k_val)
                k_id = item["id"]
                st = self.stats.get(k_id, {})
                if st.get("cooldown_until", 0.0) > now:
                    cooldown_fallback.append((k_id, k_val, item))
                    continue
                candidates.append((k_id, k_val, item))

            # إضافة مفاتيح النظام الإضافية كاحتياط غير متوقف
            for kid, k_val, info in self._collect_extra_system_keys(seen_raw):
                st = self.stats.get(kid, {})
                if st.get("cooldown_until", 0.0) > now:
                    cooldown_fallback.append((kid, k_val, info))
                else:
                    candidates.append((kid, k_val, info))

            if include_cooldown or not candidates:
                candidates.extend(cooldown_fallback)

        return candidates

    def mark_key_success(self, key_id: str):
        with self._lock:
            st = self.stats.setdefault(key_id, {})
            st["requests"] = st.get("requests", 0) + 1
            st["success"] = st.get("success", 0) + 1
            st["last_used"] = datetime.now().strftime("%H:%M:%S")
            st["last_status"] = "success"
            st["cooldown_until"] = 0.0
            if self.keys_data:
                self.current_index = (self.current_index + 1) % len(self.keys_data)

    def mark_key_rate_limited(self, key_id: str, cooldown: Optional[int] = None):
        cd = cooldown or self.cooldown_seconds
        with self._lock:
            st = self.stats.setdefault(key_id, {})
            st["requests"] = st.get("requests", 0) + 1
            st["rate_limits"] = st.get("rate_limits", 0) + 1
            st["cooldown_until"] = time.time() + cd
            st["last_status"] = "rate_limited"
            logger.warning(f"⚠️ Key {key_id} put on cooldown for {cd}s (429/401/403/5xx).")
            if self.keys_data:
                self.current_index = (self.current_index + 1) % len(self.keys_data)

    def mark_key_error(self, key_id: str, err_msg: str):
        with self._lock:
            st = self.stats.setdefault(key_id, {})
            st["requests"] = st.get("requests", 0) + 1
            st["errors"] = st.get("errors", 0) + 1
            st["last_status"] = f"error: {err_msg[:40]}"
            if self.keys_data:
                self.current_index = (self.current_index + 1) % len(self.keys_data)


key_rotator = GeminiKeyRotator()


# ═════════════════════════════════════════════════════════════════════════════
# 4. أدوات النص، التقطيع، واستخراج المحتوى لجميع الصيغ
# ═════════════════════════════════════════════════════════════════════════════

_WS_RE = re.compile(r"\s+")


def count_words(text: str) -> int:
    if not text or not text.strip():
        return 0
    return len([w for w in _WS_RE.split(text.strip()) if w])


def chunk_text(
    text: str,
    target_words: int = CHUNK_WORDS,
    overlap_words: int = CHUNK_OVERLAP,
) -> List[Dict[str, Any]]:
    words = [w for w in _WS_RE.split((text or "").strip()) if w]
    chunks: List[Dict[str, Any]] = []
    if not words:
        return chunks

    i = 0
    while i < len(words):
        start = i
        end = min(i + target_words, len(words))
        chunk_words = words[start:end]
        chunks.append({
            "index": len(chunks),
            "text": " ".join(chunk_words),
            "wordCount": len(chunk_words),
        })
        if end >= len(words):
            break
        i = end - overlap_words
        if i <= start:
            i = end
    return chunks


def _guess_mime_type(ext: str) -> str:
    mimes = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "gif": "image/gif",
        "bmp": "image/bmp",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "doc": "application/msword",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xls": "application/vnd.ms-excel",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "ppt": "application/vnd.ms-powerpoint",
        "txt": "text/plain",
        "json": "application/json",
        "csv": "text/csv",
        "html": "text/html",
        "xml": "application/xml",
        "md": "text/markdown",
    }
    return mimes.get(ext.lower(), "application/octet-stream")


def _decode_text_safe(raw_bytes: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "windows-1256", "cp1256", "iso-8859-6", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except Exception:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _extract_pdf_fast(file_bytes: bytes) -> List[str]:
    pages: List[str] = []
    # 1. PyMuPDF (fitz)
    try:
        import fitz
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        for i in range(len(doc)):
            page_text = doc[i].get_text("text").strip()
            if page_text:
                pages.append(f"--- [صفحة {i+1}] ---\n{page_text}")
        if pages:
            return pages
    except Exception:
        pass

    # 2. pypdf
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(file_bytes))
        for i, page in enumerate(reader.pages):
            txt = (page.extract_text() or "").strip()
            if txt:
                pages.append(f"--- [صفحة {i+1}] ---\n{txt}")
        if pages:
            return pages
    except Exception:
        pass

    # 3. pdfplumber
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for i, page in enumerate(pdf.pages):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(f"--- [صفحة {i+1}] ---\n{txt}")
        if pages:
            return pages
    except Exception:
        pass

    return pages


def _extract_docx_fast(file_bytes: bytes) -> str:
    try:
        import docx
        doc = docx.Document(io.BytesIO(file_bytes))
        parts: List[str] = []
        for p in doc.paragraphs:
            if p.text.strip():
                parts.append(p.text.strip())
        for t in doc.tables:
            for row in t.rows:
                parts.append(" | ".join(cell.text.strip() for cell in row.cells))
        return "\n\n".join(parts)
    except Exception:
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
                xml_content = z.read("word/document.xml").decode("utf-8", errors="ignore")
                clean_txt = re.sub(r"<[^>]+>", " ", xml_content)
                return re.sub(r"\s+", " ", clean_txt).strip()
        except Exception as e:
            raise RuntimeError(f"تعذر استخراج نص مستند Word: {e}")


def _extract_tabular_fast(file_bytes: bytes, ext: str) -> Tuple[str, int]:
    if ext == "csv":
        text = _decode_text_safe(file_bytes)
        lines = [l for l in text.splitlines() if l.strip()]
        return text, len(lines)

    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        out: List[str] = []
        total_rows = 0
        for sheet_name in wb.sheetnames[:10]:
            ws = wb[sheet_name]
            out.append(f"### ورقة عمل: {sheet_name}")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                if not any(v is not None and str(v).strip() != "" for v in row):
                    continue
                row_str = " | ".join(str(val) if val is not None else "" for val in row)
                out.append(row_str)
                row_count += 1
                total_rows += 1
                if row_count >= 5000:
                    out.append("... [تم الاكتفاء بأول 5,000 صف من هذه الورقة]")
                    break
        return "\n".join(out), total_rows
    except Exception as e:
        raise RuntimeError(f"تعذر استخراج جدول Excel: {e}")


def _extract_pptx_fast(file_bytes: bytes) -> Tuple[str, int]:
    try:
        import pptx
        prs = pptx.Presentation(io.BytesIO(file_bytes))
        slides_text: List[str] = []
        for i, slide in enumerate(prs.slides, 1):
            slide_chunks = [f"--- [شريحة {i}] ---"]
            for shape in slide.shapes:
                if hasattr(shape, "text") and shape.text.strip():
                    slide_chunks.append(shape.text.strip())
                if shape.has_table:
                    for row in shape.table.rows:
                        slide_chunks.append(" | ".join(c.text.strip() for c in row.cells))
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
                slide_chunks.append(f"[ملاحظات المتحدث]: {slide.notes_slide.notes_text_frame.text.strip()}")
            slides_text.append("\n".join(slide_chunks))
        return "\n\n".join(slides_text), len(prs.slides)
    except Exception:
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
                slide_files = sorted(
                    f for f in z.namelist()
                    if f.startswith("ppt/slides/slide") and f.endswith(".xml")
                )
                out = []
                for s_file in slide_files:
                    xml_data = z.read(s_file).decode("utf-8", errors="ignore")
                    txt = re.sub(r"<[^>]+>", " ", xml_data)
                    out.append(re.sub(r"\s+", " ", txt).strip())
                return "\n\n".join(out), len(slide_files)
        except Exception as e:
            raise RuntimeError(f"تعذر استخراج شرائح PowerPoint: {e}")


def extract_file_content(file_bytes: bytes, filename: str, mime_type: str = "") -> Dict[str, Any]:
    ext = os.path.splitext(filename or "")[1].lower().strip(".")
    file_size_bytes = len(file_bytes)
    size_human = _format_size_human(file_size_bytes)
    mime = mime_type or _guess_mime_type(ext)

    res: Dict[str, Any] = {
        "filename": filename,
        "extension": ext,
        "size_bytes": file_size_bytes,
        "size_human": size_human,
        "mime_type": mime,
        "text_content": "",
        "word_count": 0,
        "char_count": 0,
        "page_count": 1,
        "is_image": False,
        "preview_summary": "",
        "success": True,
        "error": None,
    }

    try:
        # 1. الصور (Vision)
        if ext in ("png", "jpg", "jpeg", "webp", "gif", "bmp") or mime.startswith("image/"):
            res["is_image"] = True
            res["mime_type"] = _guess_mime_type(ext) if not mime.startswith("image/") else mime
            res["preview_summary"] = f"صورة رقمية ({ext.upper() or 'IMG'}) بحجم {size_human} — جاهزة للرؤية البصرية بالذكاء الاصطناعي"
            return res

        # 2. PDF
        if ext == "pdf":
            text_pages = _extract_pdf_fast(file_bytes)
            full_text = "\n\n".join(text_pages).strip()
            res["text_content"] = full_text
            res["page_count"] = max(1, len(text_pages))
            res["char_count"] = len(full_text)
            res["word_count"] = count_words(full_text)
            res["preview_summary"] = f"مستند PDF ({res['page_count']} صفحة، {res['word_count']:,} كلمة)"
            return res

        # 3. Word (DOCX/DOC)
        if ext in ("docx", "doc"):
            doc_text = _extract_docx_fast(file_bytes)
            res["text_content"] = doc_text
            res["char_count"] = len(doc_text)
            res["word_count"] = count_words(doc_text)
            res["preview_summary"] = f"مستند Word ({res['word_count']:,} كلمة)"
            return res

        # 4. Excel / CSV
        if ext in ("xlsx", "xls", "csv"):
            table_text, rows_cnt = _extract_tabular_fast(file_bytes, ext)
            res["text_content"] = table_text
            res["char_count"] = len(table_text)
            res["word_count"] = count_words(table_text)
            res["preview_summary"] = f"جدول بيانات ({rows_cnt:,} صف، {res['word_count']:,} كلمة)"
            return res

        # 5. PowerPoint
        if ext in ("pptx", "ppt"):
            ppt_text, slides_cnt = _extract_pptx_fast(file_bytes)
            res["text_content"] = ppt_text
            res["page_count"] = max(1, slides_cnt)
            res["char_count"] = len(ppt_text)
            res["word_count"] = count_words(ppt_text)
            res["preview_summary"] = f"عرض PowerPoint ({slides_cnt} شريحة، {res['word_count']:,} كلمة)"
            return res

        # 6. نصوص وملفات برمجية
        raw_text = _decode_text_safe(file_bytes)
        res["text_content"] = raw_text
        res["char_count"] = len(raw_text)
        res["word_count"] = count_words(raw_text)
        res["preview_summary"] = f"ملف نصي {ext.upper()} ({res['word_count']:,} كلمة)"
        return res

    except Exception as e:
        logger.error(f"Error parsing file {filename}: {e}", exc_info=True)
        res["success"] = False
        res["error"] = str(e)
        res["preview_summary"] = f"تعذر استخراج المحتوى: {e}"
        return res


# ═════════════════════════════════════════════════════════════════════════════
# 5. التضمين (Embeddings)، الاسترجاع الدلالي (Vector RAG)، والاستمرارية في SQLite
# ═════════════════════════════════════════════════════════════════════════════

def _embed_batch(texts: List[str]) -> List[List[float]]:
    candidates = key_rotator.get_candidate_keys()
    if not candidates:
        raise RuntimeError("لا توجد مفاتيح Gemini متاحة لتوليد Embeddings.")

    last_error: Optional[Exception] = None
    for key_id, raw_key, k_info in candidates:
        for model_name in EMBED_FALLBACK_MODELS:
            try:
                url = f"{GEMINI_BASE}/models/{model_name}:batchEmbedContents"
                payload = {
                    "requests": [
                        {
                            "model": f"models/{model_name}",
                            "content": {"parts": [{"text": t}]},
                        }
                        for t in texts
                    ]
                }
                res = requests.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "X-goog-api-key": raw_key,
                    },
                    json=payload,
                    timeout=30,
                )

                if res.status_code in (429, 401, 403):
                    key_rotator.mark_key_rate_limited(key_id, cooldown=60)
                    last_error = RuntimeError(f"المفتاح [{k_info.get('name', key_id)}] غير متاح للتضمين ({res.status_code})")
                    break
                if res.status_code in (404, 503):
                    last_error = RuntimeError(f"نموذج التضمين {model_name} غير متاح مؤقتاً ({res.status_code})")
                    continue
                if not res.ok:
                    raise RuntimeError(f"Embed API {res.status_code}: {res.text[:200]}")

                data = res.json()
                key_rotator.mark_key_success(key_id)
                return [e["values"] for e in data.get("embeddings", [])]

            except Exception as err:
                last_error = err

    raise last_error or RuntimeError("فشل توليد Embeddings عبر جميع المفاتيح المتاحة.")


def embed_texts(
    texts: List[str],
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> List[List[float]]:
    results: List[List[float]] = []
    total = len(texts)
    for i in range(0, total, EMBED_BATCH_SIZE):
        batch = texts[i : i + EMBED_BATCH_SIZE]
        embeddings = _embed_batch(batch)
        results.extend(embeddings)
        if on_progress:
            on_progress(min(i + EMBED_BATCH_SIZE, total), total)
    return results


def _persist_document_and_chunks(
    doc_data: Dict[str, Any],
    chunks: List[Dict[str, Any]],
    embeddings: List[List[float]],
) -> None:
    if len(embeddings) != len(chunks):
        raise RuntimeError("عدم تطابق عدد المتجهات مع عدد المقاطع.")

    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.execute(
                """
                INSERT INTO documents (
                    id, name, size, size_human, mime_type, extension, source_kind,
                    is_image, image_path, char_count, word_count, page_count,
                    chunk_count, preview_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_data["id"],
                    doc_data["name"],
                    doc_data.get("size", 0),
                    doc_data.get("size_human", ""),
                    doc_data.get("mime_type", ""),
                    doc_data.get("extension", ""),
                    doc_data.get("source_kind", "upload"),
                    1 if doc_data.get("is_image") else 0,
                    doc_data.get("image_path", ""),
                    doc_data.get("char_count", 0),
                    doc_data.get("word_count", 0),
                    doc_data.get("page_count", 1),
                    len(chunks),
                    doc_data.get("preview_summary", ""),
                    doc_data.get("created_at", _now_iso()),
                ),
            )
            if chunks:
                conn.executemany(
                    """
                    INSERT INTO chunks (document_id, chunk_index, text, embedding, word_count)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            doc_data["id"],
                            chunks[i]["index"],
                            chunks[i]["text"],
                            sqlite3.Binary(_to_buffer(embeddings[i])),
                            chunks[i]["wordCount"],
                        )
                        for i in range(len(chunks))
                    ],
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _serialize_doc_row(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "filename": row["name"],
        "size": row["size"] or 0,
        "size_human": row["size_human"] or _format_size_human(row["size"] or 0),
        "mime_type": row["mime_type"] or "",
        "extension": row["extension"] or "",
        "source_kind": row["source_kind"] or "upload",
        "is_image": bool(row["is_image"]),
        "charCount": row["char_count"] or 0,
        "wordCount": row["word_count"] or 0,
        "word_count": row["word_count"] or 0,
        "page_count": row["page_count"] or 1,
        "chunkCount": row["chunk_count"] or 0,
        "chunk_count": row["chunk_count"] or 0,
        "preview_summary": row["preview_summary"] or "",
        "createdAt": row["created_at"],
    }


def list_documents_db() -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _get_db()
        try:
            rows = conn.execute(
                "SELECT * FROM documents ORDER BY created_at DESC"
            ).fetchall()
            return [_serialize_doc_row(r) for r in rows]
        finally:
            conn.close()


def delete_document_db(doc_id: str) -> bool:
    image_path = ""
    with _DB_LOCK:
        conn = _get_db()
        try:
            row = conn.execute(
                "SELECT image_path FROM documents WHERE id = ?", (str(doc_id),)
            ).fetchone()
            if not row:
                return False
            image_path = row["image_path"] or ""
            conn.execute("DELETE FROM documents WHERE id = ?", (str(doc_id),))
            conn.commit()
        finally:
            conn.close()

    if image_path and os.path.exists(image_path):
        try:
            os.remove(image_path)
        except Exception:
            pass
    return True


def clear_all_documents_db() -> None:
    paths: List[str] = []
    with _DB_LOCK:
        conn = _get_db()
        try:
            rows = conn.execute("SELECT image_path FROM documents WHERE is_image = 1").fetchall()
            paths = [r["image_path"] for r in rows if r["image_path"]]
            conn.execute("DELETE FROM chunks")
            conn.execute("DELETE FROM documents")
            conn.commit()
        finally:
            conn.close()

    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


def append_chat_message_db(
    role: str,
    content: str,
    mode: str = "grounded",
    sources: Optional[List[Dict[str, Any]]] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.execute(
                """
                INSERT INTO chat_messages (role, content, mode, sources_json, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    role,
                    content,
                    mode,
                    json.dumps(sources or [], ensure_ascii=False),
                    json.dumps(meta or {}, ensure_ascii=False),
                    _now_iso(),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def get_chat_history_db(limit: int = 50) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _get_db()
        try:
            rows = conn.execute(
                """
                SELECT id, role, content, mode, sources_json, meta_json, created_at
                FROM chat_messages ORDER BY id DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            rows = list(reversed(rows))
            out: List[Dict[str, Any]] = []
            for r in rows:
                try:
                    sources = json.loads(r["sources_json"] or "[]")
                except Exception:
                    sources = []
                try:
                    meta = json.loads(r["meta_json"] or "{}")
                except Exception:
                    meta = {}
                out.append({
                    "id": r["id"],
                    "role": r["role"],
                    "content": r["content"],
                    "mode": r["mode"],
                    "sources": sources,
                    "meta": meta,
                    "createdAt": r["created_at"],
                })
            return out
        finally:
            conn.close()


def clear_chat_history_db() -> None:
    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.execute("DELETE FROM chat_messages")
            conn.commit()
        finally:
            conn.close()


def retrieve_chunks(
    question: str,
    doc_ids: Optional[List[str]] = None,
    top_k: int = TOP_K_CHUNKS,
) -> List[Dict[str, Any]]:
    q_embed = embed_texts([question])[0]
    q_vec = tuple(float(x) for x in q_embed)

    with _DB_LOCK:
        conn = _get_db()
        try:
            if doc_ids:
                placeholders = ",".join("?" for _ in doc_ids)
                rows = conn.execute(
                    f"""
                    SELECT document_id, chunk_index, text, embedding, word_count
                    FROM chunks WHERE document_id IN ({placeholders})
                    """,
                    tuple(doc_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT document_id, chunk_index, text, embedding, word_count FROM chunks"
                ).fetchall()
        finally:
            conn.close()

    scored: List[Dict[str, Any]] = []
    for r in rows:
        vec = _from_buffer(bytes(r["embedding"]))
        scored.append({
            "document_id": r["document_id"],
            "chunk_index": r["chunk_index"],
            "text": r["text"],
            "word_count": r["word_count"],
            "score": cosine_sim(q_vec, vec),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def _format_history(history: Any, limit: int) -> str:
    if not isinstance(history, list) or not history:
        return ""
    lines = []
    for m in history[-limit:]:
        if not isinstance(m, dict):
            continue
        role_label = "المستخدم" if m.get("role") == "user" else "المساعد"
        lines.append(f"{role_label}: {str(m.get('content', ''))}")
    return "\n".join(lines)


def build_multimodal_rag_payload(
    message: str,
    mode: str,
    document_ids: Optional[List[str]],
    history: Any,
) -> Tuple[List[Dict[str, Any]], str, List[Dict[str, Any]]]:
    """
    يبني محتوى Gemini المتكامل (نصوص RAG + صور Vision inlineData + تعليمات النظام + المصادر).
    """
    if mode == "general":
        hist = _format_history(history, 10)
        prefix = f"{hist}\n" if hist else ""
        prompt_text = f"{prefix}المستخدم: {message}\n\nالمساعد:"
        sys_inst = "أنت مساعد ذكي دقيق وودود. أجب بوضوح واحترافية بنفس لغة السؤال."
        return [{"role": "user", "parts": [{"text": prompt_text}]}], sys_inst, []

    safe_ids = [str(x) for x in (document_ids or []) if x]
    with _DB_LOCK:
        conn = _get_db()
        try:
            docs = []
            if safe_ids:
                placeholders = ",".join("?" for _ in safe_ids)
                docs = conn.execute(
                    f"SELECT * FROM documents WHERE id IN ({placeholders}) ORDER BY created_at DESC",
                    tuple(safe_ids),
                ).fetchall()
            # إن كانت المعرّفات المحددة قديمة أو محذوفة، ابحث في جميع المستندات المتاحة تلقائياً
            if not docs:
                docs = conn.execute(
                    "SELECT * FROM documents ORDER BY created_at DESC"
                ).fetchall()

            if not docs:
                raise NoDocumentsError("لا توجد مستندات أو صور محفوظة. ارفع ملفاً/صورة أو الصق نصاً أولاً.")

            text_docs = [d for d in docs if not d["is_image"]]
            image_docs = [d for d in docs if d["is_image"]]
            total_chars = sum(int(d["char_count"] or 0) for d in text_docs)

            context_blocks: List[str] = []
            sources: List[Dict[str, Any]] = []

            if text_docs and total_chars <= SMALL_CONTEXT_THRESHOLD:
                for d in text_docs:
                    chunk_rows = conn.execute(
                        "SELECT text FROM chunks WHERE document_id = ? ORDER BY chunk_index",
                        (d["id"],),
                    ).fetchall()
                    full_doc_text = " ".join(c["text"] for c in chunk_rows)
                    context_blocks.append(f"### المستند: {d['name']}\n{full_doc_text}")
                sources.append({
                    "type": "full",
                    "documents": [d["name"] for d in text_docs],
                })
        finally:
            conn.close()

    # استرجاع RAG الدلالي عند تجاوز عتبة السياق الكامل
    if text_docs and total_chars > SMALL_CONTEXT_THRESHOLD:
        chunks = retrieve_chunks(message, [d["id"] for d in text_docs], TOP_K_CHUNKS)
        doc_map = {d["id"]: d["name"] for d in text_docs}
        for i, c in enumerate(chunks):
            doc_name = doc_map.get(c["document_id"], "مستند")
            context_blocks.append(
                f'[مقطع {i + 1} — من "{doc_name}" — التشابه: {c["score"] * 100:.1f}%]\n{c["text"]}'
            )
            sources.append({
                "type": "chunk",
                "document": doc_name,
                "chunkIndex": c["chunk_index"],
                "score": round(c["score"], 2),
                "preview": (c["text"][:160] + "...") if len(c["text"]) > 160 else c["text"],
            })

    # تجهيز أجزاء الصور للرؤية الحاسوبية (Gemini Vision)
    parts: List[Dict[str, Any]] = []
    loaded_images: List[str] = []
    for d in image_docs:
        img_path = d["image_path"] or ""
        if img_path and os.path.exists(img_path):
            try:
                with open(img_path, "rb") as f_img:
                    b64_data = base64.b64encode(f_img.read()).decode("utf-8")
                mime = d["mime_type"] or "image/jpeg"
                parts.append({
                    "inlineData": {
                        "mimeType": mime,
                        "data": b64_data,
                    }
                })
                loaded_images.append(d["name"])
                context_blocks.append(f'🖼️ [مرفق أعلاه صورة الملف: "{d["name"]}"]')
            except Exception as img_err:
                logger.warning(f"Failed loading image {img_path}: {img_err}")

    if loaded_images:
        sources.append({"type": "images", "documents": loaded_images})

    context_str = "\n\n---\n\n".join(context_blocks) if context_blocks else "(لا يوجد محتوى نصي)"
    hist = _format_history(history, 6)
    history_text = f"\n\nسجل المحادثة السابق:\n{hist}" if hist else ""

    prompt_text = f"""═══════ المستندات والصور المتاحة ═══════
{context_str}
════════════════════════════════════════
{history_text}

سؤال المستخدم: {message}

الإجابة:"""

    parts.append({"text": prompt_text})

    system_instruction = """أنت مستشار ومحلل خبير فائق الدقة. مهمتك الإجابة على أسئلة المستخدم **فقط** بالاعتماد على المحتوى الموجود في المستندات والصور المرفقة.

قواعد صارمة:
1. لا تستخدم أي معرفة خارجية غير موجودة في المستندات أو الصور المرفقة.
2. إذا لم تكن الإجابة موجودة في المستندات أو الصور، قل بوضوح: "لم أجد هذه المعلومة في المستندات أو الصور المتاحة."
3. اذكر اسم الملف أو الصورة التي أخذت منها المعلومة.
4. إذا كان الجواب يتضمن أرقاماً أو نسباً أو تواريخ أو مقارنات، نظّمها في جداول Markdown واضحة أو نقاط مرتّبة.
5. أجب بنفس لغة السؤال وبأسلوب احترافي واضح."""

    return [{"role": "user", "parts": parts}], system_instruction, sources


# ═════════════════════════════════════════════════════════════════════════════
# 6. استدعاء Gemini (عادي + Streaming SSE بترميز UTF-8 سليم)
# ═════════════════════════════════════════════════════════════════════════════

def call_gemini_multimodal(
    contents: Any,
    system_instruction: str = "",
    model: str = CHAT_MODEL,
    prompt: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: int = 8192,
) -> Dict[str, Any]:
    if prompt and not contents:
        contents = [{"role": "user", "parts": [{"text": prompt}]}]
    elif isinstance(contents, str):
        contents = [{"role": "user", "parts": [{"text": contents}]}]

    candidates = key_rotator.get_candidate_keys()
    if not candidates:
        return {
            "success": False,
            "error": "لم يتم إعداد أي مفتاح Gemini فعال. يرجى التحقق من نافذة إدارة المفاتيح.",
        }

    ordered_models = _dedupe_models([model] + CHAT_FALLBACK_MODELS)
    payload: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "topP": 0.95,
        },
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    start_time = time.time()
    last_error = ""

    for key_id, raw_key, k_info in candidates:
        k_label = k_info.get("name", key_id)
        k_hint = k_info.get("hint", f"...{raw_key[-4:]}")

        for curr_model in ordered_models:
            url = f"{GEMINI_BASE}/models/{curr_model}:generateContent"
            try:
                res = requests.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "X-goog-api-key": raw_key,
                    },
                    json=payload,
                    timeout=90,
                )
                if res.status_code in (429, 401, 403, 500, 502, 503, 504):
                    last_error = f"HTTP {res.status_code}: {res.text[:120]}"
                    key_rotator.mark_key_rate_limited(
                        key_id, cooldown=30 if res.status_code >= 500 else 60
                    )
                    break
                if res.status_code in (404, 400):
                    last_error = f"HTTP {res.status_code}: {res.text[:120]}"
                    continue
                if not res.ok:
                    last_error = f"HTTP {res.status_code}: {res.text[:120]}"
                    key_rotator.mark_key_error(key_id, last_error)
                    break

                data = res.json()
                cands = data.get("candidates") or []
                parts = (cands[0].get("content", {}).get("parts") or []) if cands else []
                text_out = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                key_rotator.mark_key_success(key_id)
                elapsed = round(time.time() - start_time, 2)
                return {
                    "success": True,
                    "text": text_out,
                    "key_id": key_id,
                    "key_name": k_label,
                    "key_hint": k_hint,
                    "model": curr_model,
                    "elapsed_seconds": elapsed,
                }
            except Exception as ex:
                last_error = str(ex)
                key_rotator.mark_key_error(key_id, last_error)
                break

    return {
        "success": False,
        "error": f"تعذر استدعاء الذكاء الاصطناعي عبر المفاتيح المتاحة: {last_error}",
        "elapsed_seconds": round(time.time() - start_time, 2),
    }


def call_gemini_multimodal_stream(
    contents: Any,
    system_instruction: str = "",
    temperature: float = 0.15,
    max_tokens: int = 8192,
) -> Generator[Tuple[str, Any], None, None]:
    candidates = key_rotator.get_candidate_keys()
    if not candidates:
        raise RuntimeError("لا توجد مفاتيح Gemini فعالة. يرجى التحقق من نافذة إدارة المفاتيح.")

    payload: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "topP": 0.95,
        },
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    start_time = time.time()
    last_error: Optional[Exception] = None

    for key_id, raw_key, k_info in candidates:
        k_label = k_info.get("name", key_id)
        k_hint = k_info.get("hint", f"...{raw_key[-4:]}")

        for curr_model in CHAT_FALLBACK_MODELS:
            try:
                url = f"{GEMINI_BASE}/models/{curr_model}:streamGenerateContent?alt=sse"
                with requests.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "X-goog-api-key": raw_key,
                    },
                    json=payload,
                    stream=True,
                    timeout=(15, 180),
                ) as res:
                    if res.status_code in (429, 401, 403):
                        key_rotator.mark_key_rate_limited(key_id, cooldown=60)
                        last_error = RuntimeError(f"المفتاح [{k_label}] غير متاح ({res.status_code})")
                        break
                    if res.status_code in (404, 503):
                        last_error = RuntimeError(f"النموذج {curr_model} غير متاح مؤقتاً ({res.status_code})")
                        continue
                    if not res.ok:
                        raise RuntimeError(f"Gemini stream {res.status_code}: {res.text[:200]}")

                    key_rotator.mark_key_success(key_id)
                    full_text = ""

                    for raw_bytes_line in res.iter_lines(decode_unicode=False):
                        if not raw_bytes_line:
                            continue
                        raw_line = raw_bytes_line.decode("utf-8", errors="replace")
                        if not raw_line.startswith("data:"):
                            continue
                        json_str = raw_line[5:].strip()
                        if not json_str or json_str == "[DONE]":
                            continue
                        try:
                            data = json.loads(json_str)
                            cands = data.get("candidates") or []
                            parts = (cands[0].get("content", {}).get("parts") or []) if cands else []
                            text_piece = "".join(
                                p.get("text", "") for p in parts if isinstance(p, dict)
                            )
                            if text_piece:
                                full_text += text_piece
                                yield ("delta", text_piece)
                        except Exception:
                            continue

                    elapsed = round(time.time() - start_time, 2)
                    yield (
                        "done",
                        {
                            "fullText": full_text,
                            "key_id": key_id,
                            "key_name": k_label,
                            "key_hint": k_hint,
                            "model": curr_model,
                            "elapsed_seconds": elapsed,
                        },
                    )
                    return

            except Exception as err:
                last_error = err
                key_rotator.mark_key_error(key_id, str(err))
                continue

    raise last_error or RuntimeError("فشل البث المباشر عبر جميع المفاتيح المتاحة.")


def _sse_line(obj: Dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _sse_response(generator: Generator[str, None, None]):
    from flask import Response, stream_with_context
    resp = Response(stream_with_context(generator), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Connection"] = "keep-alive"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


def _save_image_to_disk(doc_id: str, filename: str, raw_bytes: bytes) -> str:
    ext = os.path.splitext(filename or "")[1].lower() or ".jpg"
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        ext = ".jpg"
    out_path = os.path.join(UPLOADS_CACHE_DIR, f"{doc_id}{ext}")
    with open(out_path, "wb") as f:
        f.write(raw_bytes)
    return out_path


# ═════════════════════════════════════════════════════════════════════════════
# 7. مسارات Flask الكاملة (RAG + Vision + Streaming + SSE Progress + Keys)
# ═════════════════════════════════════════════════════════════════════════════

def _get_rag_stats_payload() -> Dict[str, Any]:
    with _DB_LOCK:
        conn = _get_db()
        try:
            docs_count = conn.execute("SELECT COUNT(*) as c FROM documents").fetchone()["c"]
            images_count = conn.execute("SELECT COUNT(*) as c FROM documents WHERE is_image = 1").fetchone()["c"]
            chunks_count = conn.execute("SELECT COUNT(*) as c FROM chunks").fetchone()["c"]
            total_words = conn.execute("SELECT COALESCE(SUM(word_count), 0) as s FROM documents").fetchone()["s"]
        finally:
            conn.close()

    keys = key_rotator.get_keys_status()
    main_keys = [k for k in keys if not k.get("is_extra")]
    active_keys = sum(1 for k in main_keys if k.get("status") == "active")
    total_keys = len(main_keys)
    pool_total = len(key_rotator.get_candidate_keys(include_cooldown=True))

    return {
        "totalKeys": total_keys,
        "activeKeys": active_keys,
        "exhaustedKeys": max(0, total_keys - active_keys),
        "poolTotalKeys": pool_total,
        "models": {"chat": CHAT_MODEL, "embed": EMBED_MODEL},
        "stats": {
            "documents": docs_count,
            "images": images_count,
            "textDocuments": max(0, docs_count - images_count),
            "chunks": chunks_count,
            "totalWords": total_words,
        },
        "limits": {
            "maxFileSizeMB": MAX_FILE_SIZE_BYTES // (1024 * 1024),
            "maxWordsPerFile": MAX_WORDS_PER_FILE,
            "chunkWords": CHUNK_WORDS,
            "chunkOverlap": CHUNK_OVERLAP,
            "topKChunks": TOP_K_CHUNKS,
            "smallContextThreshold": SMALL_CONTEXT_THRESHOLD,
            "embedBatchSize": EMBED_BATCH_SIZE,
        },
        "keys": keys,
    }


def register_ai_doc_analyzer_routes(app, socketio=None):
    """تسجيل كافة مسارات API وواجهة المستكشف والمحلل الذكي المطور بـ RAG والوكيل الذكي"""
    from flask import request, jsonify, render_template, make_response, send_file

    @app.route("/ai_doc_analyzer", methods=["GET"])
    @app.route("/ai_doc_analyzer/", methods=["GET"])
    @app.route("/ai_docs", methods=["GET"])
    def ai_doc_analyzer_page():
        try:
            resp = make_response(render_template("ai_doc_analyzer.html"))
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
        except Exception:
            return jsonify({"status": "ready", "module": "ai_doc_analyzer"})

    # ── رفع الملفات والصور مع بث التقدم الفوري (SSE) ──
    @app.route("/api/ai_docs/upload/stream", methods=["POST"])
    def api_ai_docs_upload_stream():
        files = request.files.getlist("files") or request.files.getlist("file")
        if not files or all(not (f and f.filename) for f in files):
            def _empty() -> Generator[str, None, None]:
                yield _sse_line({"type": "error", "error": "لم يتم اختيار أي ملف للرفع"})
            return _sse_response(_empty())

        loaded_files: List[Tuple[str, str, bytes]] = []
        for f in files[:25]:
            if not f or not f.filename:
                continue
            filename = os.path.basename(f.filename)
            mime = f.content_type or ""
            raw = f.read(MAX_FILE_SIZE_BYTES + 1)
            loaded_files.append((filename, mime, raw))

        def _generate() -> Generator[str, None, None]:
            total_files = len(loaded_files)
            yield _sse_line({"type": "start", "totalFiles": total_files})

            accepted: List[Dict[str, Any]] = []
            rejected: List[Dict[str, Any]] = []

            for idx, (filename, mime, raw) in enumerate(loaded_files, start=1):
                t0 = time.time()
                yield _sse_line({
                    "type": "file-start",
                    "file": filename,
                    "fileIndex": idx,
                    "totalFiles": total_files,
                })

                try:
                    if len(raw) > MAX_FILE_SIZE_BYTES:
                        reason = "حجم الملف يتجاوز الحد الأقصى 100MB"
                        rejected.append({"name": filename, "reason": reason})
                        yield _sse_line({"type": "file-error", "file": filename, "error": reason})
                        continue

                    yield _sse_line({
                        "type": "stage",
                        "stage": "extracting",
                        "file": filename,
                        "fileIndex": idx,
                        "totalFiles": total_files,
                    })

                    parsed = extract_file_content(raw, filename, mime)
                    if not parsed["success"]:
                        reason = parsed.get("error") or "تعذر استخراج محتوى الملف"
                        rejected.append({"name": filename, "reason": reason})
                        yield _sse_line({"type": "file-error", "file": filename, "error": reason})
                        continue

                    doc_id = _make_doc_id()

                    # مسار الصور (حفظ دائم على القرص + SQLite بدون Embeddings نصية)
                    if parsed["is_image"]:
                        yield _sse_line({
                            "type": "stage",
                            "stage": "saving_image",
                            "file": filename,
                            "fileIndex": idx,
                            "totalFiles": total_files,
                        })
                        image_path = _save_image_to_disk(doc_id, filename, raw)
                        doc_data = {
                            "id": doc_id,
                            "name": filename,
                            "size": parsed["size_bytes"],
                            "size_human": parsed["size_human"],
                            "mime_type": parsed["mime_type"],
                            "extension": parsed["extension"],
                            "source_kind": "upload",
                            "is_image": True,
                            "image_path": image_path,
                            "char_count": 0,
                            "word_count": 0,
                            "page_count": 1,
                            "preview_summary": parsed["preview_summary"],
                            "created_at": _now_iso(),
                        }
                        _persist_document_and_chunks(doc_data, [], [])
                        duration_ms = int((time.time() - t0) * 1000)
                        item_summary = {
                            "id": doc_id,
                            "name": filename,
                            "isImage": True,
                            "wordCount": 0,
                            "chunkCount": 0,
                            "sizeHuman": parsed["size_human"],
                            "duration": duration_ms,
                        }
                        accepted.append(item_summary)
                        yield _sse_line({
                            "type": "file-done",
                            "file": filename,
                            "isImage": True,
                            "wordCount": 0,
                            "chunkCount": 0,
                            "duration": duration_ms,
                            "fileIndex": idx,
                            "totalFiles": total_files,
                        })
                        continue

                    # مسار المستندات النصية (PDF, DOCX, XLSX, CSV, PPTX, TXT, ...)
                    text = parsed["text_content"]
                    word_count = parsed["word_count"]
                    if word_count == 0:
                        reason = "لا يحتوي الملف على نص قابل للاستخراج"
                        rejected.append({"name": filename, "reason": reason})
                        yield _sse_line({"type": "file-error", "file": filename, "error": reason})
                        continue

                    if word_count > MAX_WORDS_PER_FILE:
                        reason = f"{word_count:,} كلمة تتجاوز الحد الأقصى ({MAX_WORDS_PER_FILE:,})"
                        rejected.append({"name": filename, "reason": reason})
                        yield _sse_line({"type": "file-error", "file": filename, "error": reason})
                        continue

                    chunks = chunk_text(text)
                    total_chunks = len(chunks)
                    yield _sse_line({
                        "type": "stage",
                        "stage": "chunking",
                        "file": filename,
                        "chunkCount": total_chunks,
                        "fileIndex": idx,
                        "totalFiles": total_files,
                    })

                    yield _sse_line({
                        "type": "stage",
                        "stage": "embedding",
                        "file": filename,
                        "done": 0,
                        "total": total_chunks,
                        "fileIndex": idx,
                        "totalFiles": total_files,
                    })

                    embeddings: List[List[float]] = []
                    chunk_texts = [c["text"] for c in chunks]
                    for i in range(0, total_chunks, EMBED_BATCH_SIZE):
                        batch = chunk_texts[i : i + EMBED_BATCH_SIZE]
                        batch_embs = _embed_batch(batch)
                        embeddings.extend(batch_embs)
                        done_count = min(i + EMBED_BATCH_SIZE, total_chunks)
                        percent = round((done_count / total_chunks) * 100) if total_chunks else 100
                        yield _sse_line({
                            "type": "embed-progress",
                            "file": filename,
                            "done": done_count,
                            "total": total_chunks,
                            "percent": percent,
                            "fileIndex": idx,
                            "totalFiles": total_files,
                        })

                    doc_data = {
                        "id": doc_id,
                        "name": filename,
                        "size": parsed["size_bytes"],
                        "size_human": parsed["size_human"],
                        "mime_type": parsed["mime_type"],
                        "extension": parsed["extension"],
                        "source_kind": "upload",
                        "is_image": False,
                        "image_path": "",
                        "char_count": parsed["char_count"],
                        "word_count": word_count,
                        "page_count": parsed["page_count"],
                        "preview_summary": parsed["preview_summary"],
                        "created_at": _now_iso(),
                    }
                    _persist_document_and_chunks(doc_data, chunks, embeddings)

                    duration_ms = int((time.time() - t0) * 1000)
                    accepted.append({
                        "id": doc_id,
                        "name": filename,
                        "isImage": False,
                        "charCount": parsed["char_count"],
                        "wordCount": word_count,
                        "chunkCount": total_chunks,
                        "sizeHuman": parsed["size_human"],
                        "duration": duration_ms,
                    })
                    yield _sse_line({
                        "type": "file-done",
                        "file": filename,
                        "isImage": False,
                        "chunkCount": total_chunks,
                        "wordCount": word_count,
                        "duration": duration_ms,
                        "fileIndex": idx,
                        "totalFiles": total_files,
                    })

                except Exception as err:
                    rejected.append({"name": filename, "reason": str(err)})
                    yield _sse_line({"type": "file-error", "file": filename, "error": str(err)})

            yield _sse_line({
                "type": "done",
                "documents": accepted,
                "rejected": rejected,
                "totalAccepted": len(accepted),
                "totalRejected": len(rejected),
                "totalDocuments": len(list_documents_db()),
            })

        return _sse_response(_generate())

    # مسار رفع تقليدي (JSON) للتوافق مع أي استدعاءات قديمة
    @app.route("/api/ai_docs/upload", methods=["POST"])
    def api_ai_docs_upload():
        try:
            files = request.files.getlist("files") or request.files.getlist("file")
            if not files or all(not (f and f.filename) for f in files):
                return jsonify({"success": False, "error": "لم يتم اختيار أي ملف للرفع"}), 400

            uploaded_results = []
            rejected_results = []
            for f in files[:25]:
                if not f or not f.filename:
                    continue
                filename = os.path.basename(f.filename)
                raw = f.read(MAX_FILE_SIZE_BYTES + 1)
                if len(raw) > MAX_FILE_SIZE_BYTES:
                    rejected_results.append({"name": filename, "reason": "حجم الملف يتجاوز 100MB"})
                    continue

                parsed = extract_file_content(raw, filename, f.content_type or "")
                if not parsed["success"]:
                    rejected_results.append({"name": filename, "reason": parsed.get("error", "خطأ")})
                    continue

                doc_id = _make_doc_id()
                if parsed["is_image"]:
                    img_path = _save_image_to_disk(doc_id, filename, raw)
                    _persist_document_and_chunks({
                        "id": doc_id,
                        "name": filename,
                        "size": parsed["size_bytes"],
                        "size_human": parsed["size_human"],
                        "mime_type": parsed["mime_type"],
                        "extension": parsed["extension"],
                        "source_kind": "upload",
                        "is_image": True,
                        "image_path": img_path,
                        "preview_summary": parsed["preview_summary"],
                        "created_at": _now_iso(),
                    }, [], [])
                    uploaded_results.append({
                        "id": doc_id,
                        "filename": filename,
                        "size_human": parsed["size_human"],
                        "word_count": 0,
                        "chunk_count": 0,
                        "is_image": True,
                        "preview_summary": parsed["preview_summary"],
                        "success": True,
                    })
                else:
                    if parsed["word_count"] == 0:
                        rejected_results.append({"name": filename, "reason": "لا يحتوي على نص"})
                        continue
                    if parsed["word_count"] > MAX_WORDS_PER_FILE:
                        rejected_results.append({"name": filename, "reason": f"تجاوز حد {MAX_WORDS_PER_FILE:,} كلمة"})
                        continue
                    chunks = chunk_text(parsed["text_content"])
                    embs = embed_texts([c["text"] for c in chunks])
                    _persist_document_and_chunks({
                        "id": doc_id,
                        "name": filename,
                        "size": parsed["size_bytes"],
                        "size_human": parsed["size_human"],
                        "mime_type": parsed["mime_type"],
                        "extension": parsed["extension"],
                        "source_kind": "upload",
                        "is_image": False,
                        "image_path": "",
                        "char_count": parsed["char_count"],
                        "word_count": parsed["word_count"],
                        "page_count": parsed["page_count"],
                        "preview_summary": parsed["preview_summary"],
                        "created_at": _now_iso(),
                    }, chunks, embs)
                    uploaded_results.append({
                        "id": doc_id,
                        "filename": filename,
                        "size_human": parsed["size_human"],
                        "word_count": parsed["word_count"],
                        "chunk_count": len(chunks),
                        "page_count": parsed["page_count"],
                        "is_image": False,
                        "preview_summary": parsed["preview_summary"],
                        "success": True,
                    })

            return jsonify({
                "success": len(uploaded_results) > 0,
                "message": f"تم رفع ومعالجة {len(uploaded_results)} ملف بنجاح",
                "files": uploaded_results,
                "rejected": rejected_results,
                "total_documents": len(list_documents_db()),
            })
        except Exception as e:
            logger.error(f"Error in api_ai_docs_upload: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    # ── لصق نص مباشرة مع تقطيع وتضمين وبث تقدم فوري (SSE) ──
    @app.route("/api/ai_docs/paste", methods=["POST"])
    @app.route("/api/ai_docs/paste/stream", methods=["POST"])
    def api_ai_docs_paste_stream():
        body = request.get_json(silent=True) or {}
        name = str(body.get("name") or "").strip()
        text = str(body.get("text") or "")

        def _generate() -> Generator[str, None, None]:
            try:
                if not text.strip():
                    yield _sse_line({"type": "error", "error": "النص فارغ"})
                    return

                word_count = count_words(text)
                if word_count > MAX_WORDS_PER_FILE:
                    yield _sse_line({
                        "type": "error",
                        "error": f"{word_count:,} كلمة تتجاوز الحد الأقصى ({MAX_WORDS_PER_FILE:,})",
                    })
                    return

                yield _sse_line({"type": "stage", "stage": "chunking"})
                chunks = chunk_text(text)
                total_chunks = len(chunks)

                yield _sse_line({
                    "type": "stage",
                    "stage": "embedding",
                    "done": 0,
                    "total": total_chunks,
                })

                embeddings: List[List[float]] = []
                chunk_texts = [c["text"] for c in chunks]
                for i in range(0, total_chunks, EMBED_BATCH_SIZE):
                    batch = chunk_texts[i : i + EMBED_BATCH_SIZE]
                    batch_embs = _embed_batch(batch)
                    embeddings.extend(batch_embs)
                    done_count = min(i + EMBED_BATCH_SIZE, total_chunks)
                    percent = round((done_count / total_chunks) * 100) if total_chunks else 100
                    yield _sse_line({
                        "type": "embed-progress",
                        "done": done_count,
                        "total": total_chunks,
                        "percent": percent,
                    })

                raw_size = len(text.encode("utf-8"))
                doc_name = name or f"نص ملصق {datetime.now().strftime('%Y-%m-%d %H:%M')}"
                doc_id = _make_doc_id()
                doc_data = {
                    "id": doc_id,
                    "name": doc_name,
                    "size": raw_size,
                    "size_human": _format_size_human(raw_size),
                    "mime_type": "text/plain",
                    "extension": "txt",
                    "source_kind": "paste",
                    "is_image": False,
                    "image_path": "",
                    "char_count": len(text),
                    "word_count": word_count,
                    "page_count": 1,
                    "preview_summary": f"نص ملصق ({word_count:,} كلمة — {total_chunks} مقطع)",
                    "created_at": _now_iso(),
                }
                _persist_document_and_chunks(doc_data, chunks, embeddings)

                yield _sse_line({
                    "type": "done",
                    "document": {
                        "id": doc_id,
                        "name": doc_name,
                        "charCount": len(text),
                        "wordCount": word_count,
                        "chunkCount": total_chunks,
                        "sizeHuman": doc_data["size_human"],
                    },
                    "totalDocuments": len(list_documents_db()),
                })
            except Exception as err:
                yield _sse_line({"type": "error", "error": str(err)})

        return _sse_response(_generate())

    # ── إدارة المستندات المحفوظة في SQLite ──
    @app.route("/api/ai_docs/documents", methods=["GET"])
    def api_ai_docs_documents():
        docs = list_documents_db()
        return jsonify({"success": True, "documents": docs})

    @app.route("/api/ai_docs/documents/<doc_id>", methods=["DELETE"])
    def api_ai_docs_delete_document(doc_id: str):
        ok = delete_document_db(doc_id)
        if not ok:
            return jsonify({"success": False, "error": "المستند غير موجود"}), 404
        return jsonify({"success": True, "ok": True})

    # ── المحادثة مع بث مباشر لحظي (Streaming SSE) + RAG + Vision + Sources ──
    @app.route("/api/ai_docs/chat/stream", methods=["POST"])
    def api_ai_docs_chat_stream():
        body = request.get_json(silent=True) or {}
        message = str(body.get("message") or body.get("question") or "").strip()
        mode = str(body.get("mode") or "grounded")
        document_ids = body.get("documentIds") or body.get("doc_ids") or []
        history = body.get("history") or []
        if mode not in ("grounded", "general"):
            mode = "grounded"

        def _generate() -> Generator[str, None, None]:
            try:
                if not message:
                    yield _sse_line({"type": "error", "error": "الرسالة فارغة"})
                    return

                yield _sse_line({"type": "stage", "stage": "retrieving"})
                contents, sys_inst, sources = build_multimodal_rag_payload(
                    message=message,
                    mode=mode,
                    document_ids=document_ids,
                    history=history,
                )
                yield _sse_line({"type": "sources", "sources": sources})
                yield _sse_line({"type": "stage", "stage": "generating"})

                full_text = ""
                done_meta: Dict[str, Any] = {}
                for kind, payload in call_gemini_multimodal_stream(
                    contents=contents,
                    system_instruction=sys_inst,
                    temperature=0.1 if mode == "grounded" else 0.8,
                ):
                    if kind == "delta":
                        full_text += payload
                        yield _sse_line({"type": "delta", "text": payload})
                    elif kind == "done":
                        done_meta = payload
                        full_text = payload.get("fullText") or full_text

                # حفظ المحادثة بشكل دائم في SQLite
                append_chat_message_db("user", message, mode=mode)
                append_chat_message_db(
                    "assistant",
                    full_text,
                    mode=mode,
                    sources=sources,
                    meta=done_meta,
                )

                yield _sse_line({
                    "type": "done",
                    "fullText": full_text,
                    "sources": sources,
                    "key_name": done_meta.get("key_name", ""),
                    "key_hint": done_meta.get("key_hint", ""),
                    "model": done_meta.get("model", ""),
                    "elapsed_seconds": done_meta.get("elapsed_seconds", 0),
                })
            except NoDocumentsError as nd_err:
                yield _sse_line({"type": "error", "code": "NO_DOCUMENTS", "error": str(nd_err)})
            except Exception as err:
                yield _sse_line({"type": "error", "error": str(err)})

        return _sse_response(_generate())

    # مسار السؤال التقليدي (JSON) للتوافق مع أي استدعاءات قديمة
    @app.route("/api/ai_docs/ask", methods=["POST"])
    def api_ai_docs_ask():
        try:
            data = request.get_json(silent=True) or request.form.to_dict() or {}
            question = str(data.get("question") or data.get("message") or "").strip()
            selected_docs = data.get("doc_ids") or data.get("documentIds") or []
            mode = str(data.get("mode") or "grounded")
            history = data.get("history") or []
            if mode not in ("grounded", "general"):
                mode = "grounded"

            if not question:
                return jsonify({"success": False, "error": "يرجى كتابة سؤال أو استفسار محدد"}), 400

            contents, sys_inst, sources = build_multimodal_rag_payload(
                message=question,
                mode=mode,
                document_ids=selected_docs,
                history=history,
            )
            resp = call_gemini_multimodal(
                contents=contents,
                system_instruction=sys_inst,
                temperature=0.1 if mode == "grounded" else 0.8,
            )
            if resp.get("success"):
                resp["sources"] = sources
                resp["mode"] = mode
                append_chat_message_db("user", question, mode=mode)
                append_chat_message_db(
                    "assistant",
                    resp.get("text", ""),
                    mode=mode,
                    sources=sources,
                    meta={
                        "key_name": resp.get("key_name"),
                        "key_hint": resp.get("key_hint"),
                        "model": resp.get("model"),
                        "elapsed_seconds": resp.get("elapsed_seconds"),
                    },
                )
            return jsonify(resp)
        except NoDocumentsError as nd_err:
            return jsonify({"success": False, "code": "NO_DOCUMENTS", "error": str(nd_err)}), 404
        except Exception as e:
            logger.error(f"Error in api_ai_docs_ask: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    # ── الجلسة وسجل المحادثات ──
    @app.route("/api/ai_docs/session", methods=["GET"])
    def api_ai_docs_session():
        docs = list_documents_db()
        history = get_chat_history_db(limit=60)
        return jsonify({
            "success": True,
            "documents": docs,
            "chat_history": history,
        })

    @app.route("/api/ai_docs/chat/clear", methods=["POST"])
    def api_ai_docs_chat_clear():
        clear_chat_history_db()
        return jsonify({"success": True, "message": "تم مسح سجل المحادثة بنجاح"})

    @app.route("/api/ai_docs/clear", methods=["POST"])
    def api_ai_docs_clear():
        clear_all_documents_db()
        clear_chat_history_db()
        return jsonify({"success": True, "message": "تم مسح جميع المستندات والصور والمحادثة بنجاح"})

    # ── الإحصائيات وحالة RAG والمفاتيح ──
    @app.route("/api/ai_docs/status", methods=["GET"])
    def api_ai_docs_status():
        return jsonify(_get_rag_stats_payload())

    @app.route("/api/ai_docs/keys", methods=["GET"])
    def api_ai_docs_keys_get():
        stats_payload = _get_rag_stats_payload()
        return jsonify({
            "success": True,
            "keys": key_rotator.get_keys_status(),
            "current_index": key_rotator.current_index,
            "cooldown_seconds": key_rotator.cooldown_seconds,
            "default_model": key_rotator.default_model,
            "rag_stats": stats_payload,
        })

    @app.route("/api/ai_docs/keys", methods=["POST"])
    def api_ai_docs_keys_save():
        try:
            data = request.get_json(silent=True) or {}
            keys_to_update = data.get("keys", [])
            for k_up in keys_to_update:
                k_id = k_up.get("id")
                new_val = k_up.get("key", "")
                name = k_up.get("name", "")
                active = k_up.get("active")
                if k_id:
                    key_rotator.update_key(k_id, new_val, name, active)

            return jsonify({
                "success": True,
                "message": "تم حفظ وتثبيت مفاتيح الذكاء الاصطناعي بشكل دائم في التطبيق بنجاح",
                "keys": key_rotator.get_keys_status(),
            })
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route("/api/ai_docs/keys/test", methods=["POST"])
    def api_ai_docs_keys_test():
        test_prompt = [{"role": "user", "parts": [{"text": "مرحباً، أجب بكلمة واحدة: شغال"}]}]
        res = call_gemini_multimodal(test_prompt, system_instruction="رد باختصار شديد")
        return jsonify(res)

    # ═════════════════════════════════════════════════════════════════════════
    # 8. مسارات الوكيل الذكي (روابط وفيديو + إنشاء ملفات + إشعارات SSE + صوت مباشر)
    # ═════════════════════════════════════════════════════════════════════════
    import importlib.util
    import shutil
    from ai_doc_agent import OUTPUT_DIR as _AGENT_OUTPUT_DIR
    from ai_doc_agent import task_events as _task_events
    from ai_doc_agent.url_processor import process_url as _agent_process_url
    from ai_doc_agent.file_generator import (
        generate_file as _agent_generate_file,
        list_output_files as _agent_list_outputs,
        resolve_safe_output_path as _agent_resolve_output,
    )
    from ai_doc_agent.live_voice import (
        has_websockets as _agent_has_ws,
        process_voice_turn as _agent_process_voice_turn,
        register_voice_socketio_handlers as _agent_reg_voice_sio,
    )

    def _ingest_text_into_rag(title: str, text: str, source_kind: str = "url") -> Dict[str, Any]:
        wc = count_words(text)
        if wc == 0:
            raise RuntimeError("النص المستخرج فارغ ولا يمكن إضافته إلى RAG.")
        clipped_words = wc > MAX_WORDS_PER_FILE
        if clipped_words:
            words_list = [w for w in _WS_RE.split(text.strip()) if w][:MAX_WORDS_PER_FILE]
            text = " ".join(words_list)
            wc = len(words_list)
        chunks = chunk_text(text)
        embs = embed_texts([c["text"] for c in chunks])
        raw_size = len(text.encode("utf-8"))
        doc_id = _make_doc_id()
        doc_data = {
            "id": doc_id,
            "name": (title or "محتوى مستخرج").strip()[:120],
            "size": raw_size,
            "size_human": _format_size_human(raw_size),
            "mime_type": "text/plain",
            "extension": "txt",
            "source_kind": source_kind,
            "is_image": False,
            "image_path": "",
            "char_count": len(text),
            "word_count": wc,
            "page_count": 1,
            "preview_summary": f"مستخرج من {source_kind} ({wc:,} كلمة — {len(chunks)} مقطع)",
            "created_at": _now_iso(),
        }
        _persist_document_and_chunks(doc_data, chunks, embs)
        return {"docId": doc_id, "wordCount": wc, "chunkCount": len(chunks), "clipped": clipped_words}

    @app.route("/api/ai_docs/agent/capabilities", methods=["GET"])
    def api_ai_docs_agent_capabilities():
        from ai_doc_agent.groq_service import get_groq_status as _get_groq_status
        g_status = _get_groq_status()
        return jsonify({
            "success": True,
            "capabilities": {
                "captionless": bool(shutil.which("captionless")),
                "groq": g_status["configured"],
                "groqKeysCount": g_status["keysCount"],
                "groqHints": g_status["hints"],
                "groqChatModel": g_status["chatModel"],
                "groqFastModel": g_status["fastModel"],
                "groqWhisperModel": g_status["whisperModel"],
                "trafilatura": importlib.util.find_spec("trafilatura") is not None,
                "playwright": importlib.util.find_spec("playwright") is not None,
                "reportlab": importlib.util.find_spec("reportlab") is not None,
                "arabicReshaper": importlib.util.find_spec("arabic_reshaper") is not None,
                "websockets": _agent_has_ws(),
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "node": bool(shutil.which("node")),
                "liveSocketIO": socketio is not None,
            },
            "outputsCount": len(_agent_list_outputs()),
        })

    @app.route("/api/ai_docs/agent/process-url", methods=["POST"])
    def api_ai_docs_agent_process_url():
        body = request.get_json(silent=True) or {}
        url = str(body.get("url") or "").strip()
        save_to_rag = bool(body.get("saveToRag", True))
        custom_title = str(body.get("title") or "").strip()
        if not url:
            return jsonify({"success": False, "error": "يرجى إدخال رابط صحيح أولاً."}), 400

        task_id = f"task_{int(time.time()*1000)}_{''.join(random.choices(string.ascii_lowercase + string.digits, k=6))}"

        def _worker():
            _task_events.publish(task_id, {"status": "processing", "message": "جاري فحص الرابط وتحديد نوع المحتوى..."})
            try:
                res = _agent_process_url(url, key_rotator=key_rotator)
                extracted_text = res.get("text") or ""
                kind = res.get("type") or "article"
                method = res.get("method") or ""

                out_name = f"extracted_{kind}_{int(time.time())}_{''.join(random.choices(string.ascii_lowercase + string.digits, k=4))}.txt"
                out_path = os.path.join(_AGENT_OUTPUT_DIR, out_name)
                with open(out_path, "w", encoding="utf-8") as f_out:
                    f_out.write(extracted_text)

                rag_info = None
                rag_error = None
                if save_to_rag and extracted_text.strip():
                    _task_events.publish(task_id, {"status": "processing", "message": "تم الاستخراج — جاري تقطيع النص وحفظه في ذاكرة RAG..."})
                    try:
                        rag_title = custom_title or (
                            f"فيديو: {url[:60]}" if kind == "video" else f"مقال: {url[:60]}"
                        )
                        rag_info = _ingest_text_into_rag(rag_title, extracted_text, source_kind="url")
                    except Exception as re_err:
                        rag_error = str(re_err)

                _task_events.publish(task_id, {
                    "status": "done",
                    "type": kind,
                    "method": method,
                    "url": url,
                    "filename": out_name,
                    "file": f"/api/ai_docs/agent/outputs/{out_name}",
                    "wordCount": count_words(extracted_text),
                    "preview": extracted_text[:900],
                    "ragSaved": rag_info is not None,
                    "ragInfo": rag_info,
                    "ragError": rag_error,
                })
            except Exception as err:
                _task_events.publish(task_id, {"status": "error", "message": str(err)})

        threading.Thread(target=_worker, daemon=True).start()
        return jsonify({"success": True, "task_id": task_id})

    @app.route("/api/ai_docs/agent/events/<task_id>", methods=["GET"])
    def api_ai_docs_agent_events(task_id: str):
        return _sse_response(_task_events.subscribe(task_id))

    @app.route("/api/ai_docs/agent/generate-file", methods=["POST"])
    def api_ai_docs_agent_generate_file():
        try:
            body = request.get_json(silent=True) or {}
            prompt = str(body.get("prompt") or "").strip()
            fmt = str(body.get("fmt") or "docx").strip().lower().lstrip(".")
            title = str(body.get("title") or "").strip() or (prompt[:40] if prompt else "ملف")
            raw_content = str(body.get("rawContent") or "").strip()

            if fmt not in ("docx", "xlsx", "pdf", "txt", "md"):
                return jsonify({"success": False, "error": f"صيغة غير مدعومة: {fmt}"}), 400
            if not prompt and not raw_content:
                return jsonify({"success": False, "error": "يرجى كتابة وصف الملف أو لصق المحتوى."}), 400

            used_meta = {}
            if raw_content:
                content = raw_content
            else:
                if fmt == "xlsx":
                    sys_prompt = (
                        "أنت خبير إنشاء جداول Excel. أعد جدولاً منظماً بصيغة CSV (صفوف مفصولة بفواصل، "
                        "والصف الأول هو أسماء الأعمدة). لا تضف أي شرح أو مقدمة أو علامات ``` قبل أو بعد الجدول."
                    )
                else:
                    sys_prompt = (
                        f"أنت مساعد خبير في إنشاء الملفات بصيغة {fmt.upper()}. "
                        "أعد المحتوى المطلوب فقط بشكل احترافي منظم بعناوين ونقاط واضحة ومناسب للغة المستخدم "
                        "(استخدم Markdown منظماً للعناوين والقوائم والجداول). لا تضف مقدمات خارجية."
                    )

                provider = str(body.get("provider") or "auto").strip().lower()
                content = ""
                gemini_err = ""
                groq_err = ""

                # المحاولة الأولى: Gemini (إلا إذا اختار المستخدم Groq صراحةً)
                if provider != "groq":
                    ai_resp = call_gemini_multimodal(
                        contents=[{"role": "user", "parts": [{"text": prompt}]}],
                        system_instruction=sys_prompt,
                        temperature=0.25,
                    )
                    if ai_resp.get("success") and (ai_resp.get("text") or "").strip():
                        content = (ai_resp.get("text") or "").strip()
                        used_meta = {
                            "provider": "gemini",
                            "key_name": ai_resp.get("key_name", ""),
                            "key_hint": ai_resp.get("key_hint", ""),
                            "model": ai_resp.get("model", ""),
                            "elapsed_seconds": ai_resp.get("elapsed_seconds", 0),
                        }
                    else:
                        gemini_err = ai_resp.get("error", "تعذر التوليد عبر Gemini")

                # الخطة البديلة التلقائية: Groq (openai/gpt-oss-120b مع تدوير المفاتيح)
                if not content and provider != "gemini":
                    from ai_doc_agent.groq_service import groq_chat_completion, is_groq_configured
                    if is_groq_configured():
                        g_resp = groq_chat_completion(
                            messages=[
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": prompt},
                            ],
                            temperature=0.3,
                            max_tokens=4096,
                        )
                        if g_resp.get("success") and (g_resp.get("text") or "").strip():
                            content = (g_resp.get("text") or "").strip()
                            used_meta = {
                                "provider": "groq",
                                "fallbackUsed": bool(gemini_err),
                                "key_name": g_resp.get("key_name", ""),
                                "key_hint": g_resp.get("key_hint", ""),
                                "model": g_resp.get("model", ""),
                                "elapsed_seconds": g_resp.get("elapsed_seconds", 0),
                            }
                        else:
                            groq_err = g_resp.get("error", "تعذر التوليد عبر Groq")

                if not content:
                    detail = " | ".join(x for x in (gemini_err, groq_err) if x) or "لا يوجد مزوّد ذكاء متاح"
                    return jsonify({"success": False, "error": f"فشل توليد المحتوى: {detail}"}), 502

            out_path = _agent_generate_file(content, fmt, title=title)
            return jsonify({
                "success": True,
                "filename": out_path.name,
                "file": f"/api/ai_docs/agent/outputs/{out_path.name}",
                "format": fmt,
                "preview": content[:800],
                "size": out_path.stat().st_size,
                "meta": used_meta,
            })
        except Exception as err:
            logger.error(f"Error in generate-file: {err}", exc_info=True)
            return jsonify({"success": False, "error": str(err)}), 500

    @app.route("/api/ai_docs/agent/outputs", methods=["GET"])
    def api_ai_docs_agent_outputs_list():
        return jsonify({"success": True, "files": _agent_list_outputs()})

    @app.route("/api/ai_docs/agent/outputs/<path:filename>", methods=["GET"])
    def api_ai_docs_agent_outputs_download(filename: str):
        try:
            target = _agent_resolve_output(filename)
            return send_file(str(target), as_attachment=True, download_name=target.name)
        except ValueError:
            return jsonify({"success": False, "error": "اسم ملف غير صالح"}), 400
        except FileNotFoundError:
            return jsonify({"success": False, "error": "الملف غير موجود"}), 404

    @app.route("/api/ai_docs/agent/outputs/<path:filename>", methods=["DELETE"])
    def api_ai_docs_agent_outputs_delete(filename: str):
        try:
            target = _agent_resolve_output(filename)
            target.unlink()
            return jsonify({"success": True})
        except ValueError:
            return jsonify({"success": False, "error": "اسم ملف غير صالح"}), 400
        except FileNotFoundError:
            return jsonify({"success": False, "error": "الملف غير موجود"}), 404

    @app.route("/api/ai_docs/agent/voice/turn", methods=["POST"])
    def api_ai_docs_agent_voice_turn():
        try:
            audio_bytes = b""
            mime_type = "audio/webm"
            use_rag = True
            history = []

            voice_provider = "auto"
            if request.content_type and "multipart/form-data" in request.content_type:
                f = request.files.get("audio") or request.files.get("file")
                if not f:
                    return jsonify({"success": False, "error": "لم يتم استلام تسجيل صوتي."}), 400
                audio_bytes = f.read(15 * 1024 * 1024)
                mime_type = f.content_type or "audio/webm"
                use_rag = str(request.form.get("useRag", "1")).lower() in ("1", "true", "yes")
                voice_provider = str(request.form.get("provider") or "auto").strip().lower()
                raw_hist = request.form.get("history") or "[]"
                try:
                    history = json.loads(raw_hist)
                except Exception:
                    history = []
            else:
                body = request.get_json(silent=True) or {}
                b64_data = str(body.get("data") or "")
                if not b64_data:
                    return jsonify({"success": False, "error": "بيانات الصوت فارغة."}), 400
                audio_bytes = base64.b64decode(b64_data)
                mime_type = str(body.get("mimeType") or "audio/webm")
                use_rag = bool(body.get("useRag", True))
                voice_provider = str(body.get("provider") or "auto").strip().lower()
                history = body.get("history") or []

            rag_ctx = ""
            if use_rag:
                try:
                    with _DB_LOCK:
                        conn = _get_db()
                        try:
                            rows = conn.execute(
                                """
                                SELECT d.name, c.text FROM chunks c
                                JOIN documents d ON d.id = c.document_id
                                WHERE d.is_image = 0
                                ORDER BY d.created_at DESC, c.chunk_index ASC
                                LIMIT 25
                                """
                            ).fetchall()
                            if rows:
                                rag_ctx = "\n".join(f"[{r['name']}] {r['text']}" for r in rows)[:18000]
                        finally:
                            conn.close()
                except Exception:
                    rag_ctx = ""

            res = _agent_process_voice_turn(
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                key_rotator=key_rotator,
                rag_context=rag_ctx,
                history=history if isinstance(history, list) else [],
                provider=voice_provider,
            )
            return jsonify(res), (200 if res.get("success") else 502)
        except Exception as err:
            logger.error(f"Error in voice/turn: {err}", exc_info=True)
            return jsonify({"success": False, "error": str(err)}), 500

    # تسجيل جسر Gemini Live WebSocket عبر Socket.IO إن كان متاحاً
    if socketio is not None:
        try:
            _agent_reg_voice_sio(socketio, key_rotator)
            logger.info("✅ Registered Gemini Live Voice Socket.IO bridge handlers.")
        except Exception as vs_err:
            logger.warning(f"Could not register voice Socket.IO handlers: {vs_err}")

    logger.info("✅ Registered upgraded AI Doc & Image Analyzer (RAG + Vision + Streaming + Agent Suite) routes.")
