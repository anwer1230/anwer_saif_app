# -*- coding: utf-8 -*-
"""
🤖 AI Doc Chat — النسخة الكاملة بـ RAG + Streaming + كل التحسينات
Python/Flask Blueprint mirroring the exact architecture, limits, SQLite schema,
key rotation, chunking, embeddings, cosine retrieval, Smart Context, and SSE streaming.
"""

import io
import json
import math
import os
import random
import re
import sqlite3
import string
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Generator, List, Optional, Tuple

import requests
from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    render_template,
    request,
    stream_with_context,
)

# ============ الإعدادات والنماذج ============
CHAT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
EMBED_MODEL = os.environ.get("GEMINI_EMBED_MODEL", "text-embedding-004").strip() or "text-embedding-004"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

# ============ الحدود ============
MAX_WORDS_PER_FILE = 20000
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024
CHUNK_WORDS = 500        # حجم المقطع
CHUNK_OVERLAP = 50       # تداخل بين المقاطع
TOP_K_CHUNKS = 8         # عدد المقاطع المسترجعة
SMALL_CONTEXT_THRESHOLD = 80000  # أحرف — أقل من هذا نرسل النص كاملاً
KEY_COOLDOWN_SECONDS = 3600      # ساعة واحدة لإعادة تفعيل المفتاح المستنفد

# ============ قاعدة البيانات ============
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(_BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "rag.db")
_DB_LOCK = threading.RLock()


def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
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
                  size INTEGER,
                  type TEXT,
                  char_count INTEGER,
                  word_count INTEGER,
                  chunk_count INTEGER DEFAULT 0,
                  created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS chunks (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  document_id TEXT NOT NULL,
                  chunk_index INTEGER NOT NULL,
                  text TEXT NOT NULL,
                  embedding BLOB NOT NULL,
                  word_count INTEGER,
                  FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
                """
            )
            conn.commit()
        finally:
            conn.close()


_init_db()


# ============ إدارة المفاتيح ============
_KEY_LOCK = threading.RLock()


def _is_valid_key(key: str) -> bool:
    k = (key or "").strip()
    if not k or len(k) < 12:
        return False
    if k.startswith("__AIST") or "your_gemini_api_key" in k.lower():
        return False
    return True


def _load_api_keys() -> List[str]:
    seen = set()
    keys: List[str] = []

    def _add_many(raw_list: List[str]) -> None:
        for item in raw_list:
            k = (item or "").strip()
            if _is_valid_key(k) and k not in seen:
                seen.add(k)
                keys.append(k)

    # 1. متغير البيئة GEMINI_KEYS (الأولوية الأولى كما في المواصفة)
    env_keys = os.environ.get("GEMINI_KEYS", "")
    if env_keys:
        _add_many(env_keys.split(","))

    # 2. المفاتيح الموحدة من config.py (تشمل GEMINI_API_KEYS و GEMINI_API_KEY والمفاتيح الدائمة)
    try:
        import config
        if hasattr(config, "get_all_gemini_keys"):
            _add_many(config.get_all_gemini_keys())
    except Exception:
        pass

    # 3. احتياط من متغيرات البيئة القياسية
    for env_name in ("GEMINI_API_KEYS",):
        raw = os.environ.get(env_name, "")
        if raw:
            _add_many(raw.split(","))
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        raw = os.environ.get(env_name, "")
        if raw:
            _add_many([raw])

    return keys


_API_KEYS: List[str] = _load_api_keys()
_KEY_STATE: List[Dict[str, Any]] = [
    {"key": k, "exhausted": False, "exhaustedAt": 0.0, "lastUsed": 0.0}
    for k in _API_KEYS
]
_current_key_index = 0


def _ensure_keys_loaded() -> None:
    global _API_KEYS, _KEY_STATE
    with _KEY_LOCK:
        if not _KEY_STATE:
            fresh = _load_api_keys()
            if fresh:
                _API_KEYS = fresh
                _KEY_STATE = [
                    {"key": k, "exhausted": False, "exhaustedAt": 0.0, "lastUsed": 0.0}
                    for k in _API_KEYS
                ]


def _get_active_key() -> Optional[Dict[str, Any]]:
    global _current_key_index
    _ensure_keys_loaded()
    with _KEY_LOCK:
        if not _KEY_STATE:
            return None
        now = time.time()
        for k in _KEY_STATE:
            if k["exhausted"] and (now - k["exhaustedAt"]) > KEY_COOLDOWN_SECONDS:
                k["exhausted"] = False
        n = len(_KEY_STATE)
        for i in range(n):
            idx = (_current_key_index + i) % n
            if not _KEY_STATE[idx]["exhausted"]:
                _current_key_index = idx
                return {**_KEY_STATE[idx], "idx": idx}
        return None


def _mark_exhausted(idx: int, reason: str = "") -> None:
    global _current_key_index
    with _KEY_LOCK:
        if 0 <= idx < len(_KEY_STATE):
            _KEY_STATE[idx]["exhausted"] = True
            _KEY_STATE[idx]["exhaustedAt"] = time.time()
            _current_key_index = (idx + 1) % len(_KEY_STATE)
            print(f"[AI Doc Chat RAG] المفتاح #{idx} مستنفد ({reason})")


# ============ أدوات النص ============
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
        chunks.append(
            {
                "index": len(chunks),
                "text": " ".join(chunk_words),
                "wordCount": len(chunk_words),
            }
        )
        if end >= len(words):
            break
        i = end - overlap_words
        if i <= start:
            i = end
    return chunks


def extract_text(raw_bytes: bytes, filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    try:
        if ext == ".pdf":
            # pypdf -> PyPDF2 -> pdfplumber fallback chain
            try:
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(raw_bytes))
                return "\n".join((p.extract_text() or "") for p in reader.pages)
            except Exception:
                pass
            try:
                import PyPDF2
                reader = PyPDF2.PdfReader(io.BytesIO(raw_bytes))
                return "\n".join((p.extract_text() or "") for p in reader.pages)
            except Exception:
                pass
            import pdfplumber
            with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
                return "\n".join((p.extract_text() or "") for p in pdf.pages)

        if ext in (".docx", ".doc"):
            try:
                import docx as python_docx
                document = python_docx.Document(io.BytesIO(raw_bytes))
                parts = [p.text for p in document.paragraphs if p.text]
                for tbl in document.tables:
                    for row in tbl.rows:
                        parts.append(" | ".join(cell.text.strip() for cell in row.cells))
                return "\n".join(parts)
            except Exception as doc_err:
                if ext == ".doc":
                    return raw_bytes.decode("utf-8", errors="ignore")
                raise doc_err

        return raw_bytes.decode("utf-8", errors="replace")
    except Exception as err:
        raise RuntimeError(f"فشل استخراج النص من {filename}: {err}")


# ============ تشفير وفك تشفير المتجهات (Float32 BLOB) ============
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


# ============ Embeddings ============
def _embed_batch(texts: List[str]) -> List[List[float]]:
    _ensure_keys_loaded()
    max_attempts = max(len(_KEY_STATE) * 2, 1)
    last_error: Optional[Exception] = None

    for attempt in range(max_attempts):
        k = _get_active_key()
        if not k:
            raise RuntimeError("جميع المفاتيح مستنفدة")

        try:
            url = f"{GEMINI_BASE}/models/{EMBED_MODEL}:batchEmbedContents"
            payload = {
                "requests": [
                    {
                        "model": f"models/{EMBED_MODEL}",
                        "content": {"parts": [{"text": t}]},
                    }
                    for t in texts
                ]
            }
            res = requests.post(
                url,
                headers={"Content-Type": "application/json", "X-goog-api-key": k["key"]},
                json=payload,
                timeout=60,
            )

            if res.status_code in (429, 401, 403):
                _mark_exhausted(k["idx"], f"embed {res.status_code}")
                last_error = RuntimeError(f"Key #{k['idx']} embed failed: {res.status_code}")
                continue
            if not res.ok:
                raise RuntimeError(f"Embed API {res.status_code}: {res.text[:200]}")

            data = res.json()
            with _KEY_LOCK:
                _KEY_STATE[k["idx"]]["lastUsed"] = time.time()
            return [e["values"] for e in data.get("embeddings", [])]

        except Exception as err:
            last_error = err
            if attempt == max_attempts - 1:
                raise err

    raise last_error or RuntimeError("embed failed")


def embed_texts(texts: List[str]) -> List[List[float]]:
    results: List[List[float]] = []
    for i in range(0, len(texts), 100):
        batch = texts[i : i + 100]
        embeddings = _embed_batch(batch)
        results.extend(embeddings)
    return results


# ============ حفظ مستند مع التقطيع والتضمين ============
def _make_doc_id() -> str:
    ms = int(time.time() * 1000)
    rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ms}-{rand}"


def save_document_with_embeddings(doc_data: Dict[str, Any]) -> int:
    chunks = chunk_text(doc_data["text"])
    if not chunks:
        raise RuntimeError("المستند لا يحتوي على نص قابل للتقطيع")

    embeddings = embed_texts([c["text"] for c in chunks])
    if len(embeddings) != len(chunks):
        raise RuntimeError("عدم تطابق عدد المتجهات مع عدد المقاطع")

    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.execute(
                """
                INSERT INTO documents (id, name, size, type, char_count, word_count, chunk_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_data["id"],
                    doc_data["name"],
                    doc_data["size"],
                    doc_data["type"],
                    doc_data["charCount"],
                    doc_data["wordCount"],
                    len(chunks),
                    doc_data["createdAt"],
                ),
            )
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

    return len(chunks)


# ============ استرجاع المقاطع ذات الصلة ============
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
                    f"SELECT document_id, chunk_index, text, embedding, word_count FROM chunks WHERE document_id IN ({placeholders})",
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
        scored.append(
            {
                "document_id": r["document_id"],
                "chunk_index": r["chunk_index"],
                "text": r["text"],
                "word_count": r["word_count"],
                "score": cosine_sim(q_vec, vec),
            }
        )

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


# ============ استدعاء Gemini للتوليد (بدون streaming) ============
def call_gemini(prompt: str, temperature: float = 0.7, max_tokens: int = 2048) -> Tuple[str, int]:
    _ensure_keys_loaded()
    max_attempts = max(len(_KEY_STATE) * 2, 1)
    last_error: Optional[Exception] = None

    for attempt in range(max_attempts):
        k = _get_active_key()
        if not k:
            raise RuntimeError("جميع المفاتيح مستنفدة")

        try:
            url = f"{GEMINI_BASE}/models/{CHAT_MODEL}:generateContent"
            res = requests.post(
                url,
                headers={"Content-Type": "application/json", "X-goog-api-key": k["key"]},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": temperature,
                        "maxOutputTokens": max_tokens,
                        "topP": 0.95,
                    },
                },
                timeout=120,
            )

            if res.status_code in (429, 401, 403):
                _mark_exhausted(k["idx"], f"chat {res.status_code}")
                last_error = RuntimeError(f"Key #{k['idx']} failed: {res.status_code}")
                continue
            if not res.ok:
                raise RuntimeError(f"Gemini {res.status_code}: {res.text[:200]}")

            data = res.json()
            candidates = data.get("candidates") or []
            parts = (candidates[0].get("content", {}).get("parts") or []) if candidates else []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            with _KEY_LOCK:
                _KEY_STATE[k["idx"]]["lastUsed"] = time.time()
            return text, k["idx"]

        except Exception as err:
            last_error = err
            if attempt == max_attempts - 1:
                raise err

    raise last_error or RuntimeError("فشلت جميع المحاولات")


# ============ استدعاء Gemini مع Streaming (SSE) ============
def call_gemini_stream(
    prompt: str,
    temperature: float = 0.7,
    max_tokens: int = 2048,
) -> Generator[Tuple[str, Any], None, None]:
    """
    Yields ('delta', text_piece) while streaming, and finally ('done', (full_text, key_idx)).
    """
    _ensure_keys_loaded()
    max_attempts = max(len(_KEY_STATE) * 2, 1)
    last_error: Optional[Exception] = None

    for attempt in range(max_attempts):
        k = _get_active_key()
        if not k:
            raise RuntimeError("جميع المفاتيح مستنفدة")

        try:
            url = f"{GEMINI_BASE}/models/{CHAT_MODEL}:streamGenerateContent?alt=sse"
            with requests.post(
                url,
                headers={"Content-Type": "application/json", "X-goog-api-key": k["key"]},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": temperature,
                        "maxOutputTokens": max_tokens,
                        "topP": 0.95,
                    },
                },
                stream=True,
                timeout=(15, 180),
            ) as res:
                if res.status_code in (429, 401, 403):
                    _mark_exhausted(k["idx"], f"stream {res.status_code}")
                    last_error = RuntimeError(f"Key #{k['idx']} stream failed: {res.status_code}")
                    continue
                if not res.ok:
                    raise RuntimeError(f"Gemini stream {res.status_code}: {res.text[:200]}")

                with _KEY_LOCK:
                    _KEY_STATE[k["idx"]]["lastUsed"] = time.time()

                full_text = ""
                for raw_line in res.iter_lines(decode_unicode=True):
                    if not raw_line:
                        continue
                    if not raw_line.startswith("data:"):
                        continue
                    json_str = raw_line[5:].strip()
                    if not json_str or json_str == "[DONE]":
                        continue
                    try:
                        data = json.loads(json_str)
                        candidates = data.get("candidates") or []
                        parts = (
                            (candidates[0].get("content", {}).get("parts") or [])
                            if candidates
                            else []
                        )
                        text_piece = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                        if text_piece:
                            full_text += text_piece
                            yield ("delta", text_piece)
                    except Exception:
                        continue

                yield ("done", (full_text, k["idx"]))
                return

        except Exception as err:
            last_error = err
            if attempt == max_attempts - 1:
                raise err

    raise last_error or RuntimeError("streaming failed")


# ============ بناء Prompt ============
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


def build_prompt(
    message: str,
    mode: str,
    document_ids: Optional[List[str]],
    history: Any,
) -> Tuple[str, List[Dict[str, Any]]]:
    if mode == "general":
        hist = _format_history(history, 10)
        prefix = f"{hist}\n" if hist else ""
        return f"{prefix}المستخدم: {message}\n\nالمساعد:", []

    # grounded mode
    safe_ids = [str(x) for x in (document_ids or []) if x]
    with _DB_LOCK:
        conn = _get_db()
        try:
            if safe_ids:
                placeholders = ",".join("?" for _ in safe_ids)
                docs = conn.execute(
                    f"SELECT * FROM documents WHERE id IN ({placeholders})",
                    tuple(safe_ids),
                ).fetchall()
            else:
                docs = conn.execute("SELECT * FROM documents").fetchall()

            if not docs:
                raise RuntimeError("لا توجد مستندات. ارفع ملفاً أو الصق نصاً أولاً.")

            total_chars = sum(int(d["char_count"] or 0) for d in docs)
            context = ""
            sources: List[Dict[str, Any]] = []

            if total_chars <= SMALL_CONTEXT_THRESHOLD:
                # صغير: أرسل النص الكامل
                blocks = []
                for d in docs:
                    chunk_rows = conn.execute(
                        "SELECT text FROM chunks WHERE document_id = ? ORDER BY chunk_index",
                        (d["id"],),
                    ).fetchall()
                    full_doc_text = " ".join(c["text"] for c in chunk_rows)
                    blocks.append(f"### المستند: {d['name']}\n{full_doc_text}")
                context = "\n\n---\n\n".join(blocks)
                sources = [{"type": "full", "documents": [d["name"] for d in docs]}]
        finally:
            conn.close()

    if total_chars > SMALL_CONTEXT_THRESHOLD:
        # كبير: استخدم RAG
        chunks = retrieve_chunks(message, [d["id"] for d in docs], TOP_K_CHUNKS)
        doc_map = {d["id"]: d["name"] for d in docs}
        blocks = []
        sources = []
        for i, c in enumerate(chunks):
            doc_name = doc_map.get(c["document_id"], "مستند")
            blocks.append(
                f'[مقطع {i + 1} — من "{doc_name}" — التشابه: {c["score"] * 100:.1f}%]\n{c["text"]}'
            )
            sources.append(
                {
                    "document": doc_name,
                    "chunkIndex": c["chunk_index"],
                    "score": round(c["score"], 2),
                    "preview": c["text"][:150] + "...",
                }
            )
        context = "\n\n---\n\n".join(blocks)

    hist = _format_history(history, 6)
    history_text = f"\n\nسجل المحادثة السابق:\n{hist}" if hist else ""

    prompt = f"""أنت مساعد ذكي دقيق. مهمتك الإجابة على أسئلة المستخدم **فقط** بالاعتماد على المحتوى الموجود في المستندات أدناه.

قواعد صارمة:
1. لا تستخدم أي معرفة خارجية.
2. إذا لم تكن الإجابة في المستندات، قل: "لم أجد هذه المعلومة في المستندات المتاحة."
3. اذكر اسم المستند الذي أخذت منه المعلومة.
4. أجب بنفس لغة السؤال.

═══════ المستندات ═══════
{context}
═══════════════════════════
{history_text}

سؤال المستخدم: {message}

الإجابة:"""

    return prompt, sources


# ============ Blueprint والمسارات ============
ai_doc_chat_rag_bp = Blueprint("ai_doc_chat_rag", __name__)


@ai_doc_chat_rag_bp.route("/ai_doc_chat_rag", methods=["GET"])
def page_ai_doc_chat_rag():
    return render_template("ai_doc_chat_rag.html")


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/upload", methods=["POST"])
def api_upload():
    try:
        files = request.files.getlist("files")
        if not files:
            return jsonify({"error": "لم يتم رفع أي ملف"}), 400

        accepted = []
        rejected = []

        for f in files[:20]:
            filename = os.path.basename(f.filename or "file.txt")
            try:
                raw = f.read(MAX_FILE_SIZE_BYTES + 1)
                if len(raw) > MAX_FILE_SIZE_BYTES:
                    rejected.append(
                        {"name": filename, "reason": "حجم الملف يتجاوز الحد الأقصى 50MB"}
                    )
                    continue

                text = extract_text(raw, filename)
                word_count = count_words(text)

                if word_count == 0:
                    rejected.append({"name": filename, "reason": "لا يحتوي على نص"})
                    continue
                if word_count > MAX_WORDS_PER_FILE:
                    rejected.append(
                        {
                            "name": filename,
                            "reason": f"{word_count:,} كلمة > الحد {MAX_WORDS_PER_FILE:,}",
                        }
                    )
                    continue

                doc_data = {
                    "id": _make_doc_id(),
                    "name": filename,
                    "size": len(raw),
                    "type": f.mimetype or "application/octet-stream",
                    "text": text,
                    "charCount": len(text),
                    "wordCount": word_count,
                    "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }

                chunk_count = save_document_with_embeddings(doc_data)
                accepted.append(
                    {
                        "id": doc_data["id"],
                        "name": doc_data["name"],
                        "charCount": doc_data["charCount"],
                        "wordCount": word_count,
                        "chunkCount": chunk_count,
                    }
                )
            except Exception as err:
                rejected.append({"name": filename, "reason": str(err)})

        return jsonify({"ok": True, "documents": accepted, "rejected": rejected})
    except Exception as err:
        return jsonify({"error": str(err)}), 500


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/paste", methods=["POST"])
def api_paste():
    try:
        body = request.get_json(silent=True) or {}
        name = str(body.get("name") or "").strip()
        text = str(body.get("text") or "")

        if not text.strip():
            return jsonify({"error": "النص فارغ"}), 400

        word_count = count_words(text)
        if word_count > MAX_WORDS_PER_FILE:
            return jsonify(
                {"error": f"{word_count:,} كلمة > الحد {MAX_WORDS_PER_FILE:,}"}
            ), 400

        doc_data = {
            "id": _make_doc_id(),
            "name": name or f"نص {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            "size": len(text.encode("utf-8")),
            "type": "text/plain",
            "text": text,
            "charCount": len(text),
            "wordCount": word_count,
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

        chunk_count = save_document_with_embeddings(doc_data)
        return jsonify(
            {
                "ok": True,
                "document": {
                    "id": doc_data["id"],
                    "name": doc_data["name"],
                    "charCount": doc_data["charCount"],
                    "wordCount": word_count,
                    "chunkCount": chunk_count,
                },
            }
        )
    except Exception as err:
        return jsonify({"error": str(err)}), 500


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/documents", methods=["GET"])
def api_documents():
    with _DB_LOCK:
        conn = _get_db()
        try:
            docs = conn.execute(
                """
                SELECT id, name, size, type, char_count, word_count, chunk_count, created_at
                FROM documents ORDER BY created_at DESC
                """
            ).fetchall()
        finally:
            conn.close()

    return jsonify(
        {
            "documents": [
                {
                    "id": d["id"],
                    "name": d["name"],
                    "size": d["size"],
                    "type": d["type"],
                    "charCount": d["char_count"],
                    "wordCount": d["word_count"],
                    "chunkCount": d["chunk_count"],
                    "createdAt": d["created_at"],
                }
                for d in docs
            ]
        }
    )


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/documents/<doc_id>", methods=["DELETE"])
def api_delete_document(doc_id: str):
    with _DB_LOCK:
        conn = _get_db()
        try:
            conn.execute("DELETE FROM documents WHERE id = ?", (str(doc_id),))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/chat", methods=["POST"])
def api_chat():
    try:
        body = request.get_json(silent=True) or {}
        message = str(body.get("message") or "").strip()
        mode = str(body.get("mode") or "grounded")
        document_ids = body.get("documentIds") or []
        history = body.get("history") or []

        if not message:
            return jsonify({"error": "الرسالة فارغة"}), 400
        if mode not in ("grounded", "general"):
            mode = "grounded"

        prompt, sources = build_prompt(message, mode, document_ids, history)
        text, key_index = call_gemini(
            prompt, temperature=0.1 if mode == "grounded" else 0.8
        )
        return jsonify(
            {
                "ok": True,
                "answer": text,
                "mode": mode,
                "sources": sources,
                "usedKeyIndex": key_index,
            }
        )
    except Exception as err:
        return jsonify({"error": str(err)}), 500


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/chat/stream", methods=["POST"])
def api_chat_stream():
    body = request.get_json(silent=True) or {}
    message = str(body.get("message") or "").strip()
    mode = str(body.get("mode") or "grounded")
    document_ids = body.get("documentIds") or []
    history = body.get("history") or []
    if mode not in ("grounded", "general"):
        mode = "grounded"

    def _sse(obj: Dict[str, Any]) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def _generate() -> Generator[str, None, None]:
        try:
            if not message:
                yield _sse({"type": "error", "error": "الرسالة فارغة"})
                return

            yield _sse({"type": "stage", "stage": "retrieving"})
            prompt, sources = build_prompt(message, mode, document_ids, history)
            yield _sse({"type": "sources", "sources": sources})
            yield _sse({"type": "stage", "stage": "generating"})

            full_text = ""
            used_key_index = -1
            for kind, payload in call_gemini_stream(
                prompt, temperature=0.1 if mode == "grounded" else 0.8
            ):
                if kind == "delta":
                    full_text += payload
                    yield _sse({"type": "delta", "text": payload})
                elif kind == "done":
                    full_text, used_key_index = payload

            yield _sse(
                {"type": "done", "fullText": full_text, "usedKeyIndex": used_key_index}
            )
        except Exception as err:
            yield _sse({"type": "error", "error": str(err)})

    resp = Response(
        stream_with_context(_generate()),
        mimetype="text/event-stream",
    )
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Connection"] = "keep-alive"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/status", methods=["GET"])
def api_status():
    _ensure_keys_loaded()
    with _KEY_LOCK:
        now = time.time()
        for k in _KEY_STATE:
            if k["exhausted"] and (now - k["exhaustedAt"]) > KEY_COOLDOWN_SECONDS:
                k["exhausted"] = False
        keys_snapshot = [
            {
                "index": i,
                "exhausted": k["exhausted"],
                "exhaustedAt": (
                    datetime.fromtimestamp(k["exhaustedAt"], tz=timezone.utc).isoformat().replace("+00:00", "Z")
                    if k["exhausted"]
                    else None
                ),
                "lastUsed": (
                    datetime.fromtimestamp(k["lastUsed"], tz=timezone.utc).isoformat().replace("+00:00", "Z")
                    if k["lastUsed"]
                    else None
                ),
            }
            for i, k in enumerate(_KEY_STATE)
        ]
        total_keys = len(_KEY_STATE)
        active_keys = sum(1 for k in _KEY_STATE if not k["exhausted"])

    with _DB_LOCK:
        conn = _get_db()
        try:
            doc_count = conn.execute("SELECT COUNT(*) as c FROM documents").fetchone()["c"]
            chunk_count = conn.execute("SELECT COUNT(*) as c FROM chunks").fetchone()["c"]
        finally:
            conn.close()

    return jsonify(
        {
            "totalKeys": total_keys,
            "activeKeys": active_keys,
            "exhaustedKeys": total_keys - active_keys,
            "stats": {"documents": doc_count, "chunks": chunk_count},
            "limits": {
                "maxWordsPerFile": MAX_WORDS_PER_FILE,
                "chunkWords": CHUNK_WORDS,
                "topKChunks": TOP_K_CHUNKS,
                "smallContextThreshold": SMALL_CONTEXT_THRESHOLD,
            },
            "keys": keys_snapshot,
        }
    )


@ai_doc_chat_rag_bp.route("/api/doc_chat_rag/stats", methods=["GET"])
def api_stats():
    with _DB_LOCK:
        conn = _get_db()
        try:
            docs = conn.execute("SELECT COUNT(*) as c FROM documents").fetchone()["c"]
            chunks = conn.execute("SELECT COUNT(*) as c FROM chunks").fetchone()["c"]
            total_words = conn.execute(
                "SELECT COALESCE(SUM(word_count), 0) as s FROM documents"
            ).fetchone()["s"]
        finally:
            conn.close()
    return jsonify({"documents": docs, "chunks": chunks, "totalWords": total_words})
