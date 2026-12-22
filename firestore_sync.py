# -*- coding: utf-8 -*-
"""
وحدة المزامنة السريعة مع قاعدة البيانات الخارجية Firestore + PostgreSQL + الكاش المحلي
====================================================================================
تدعم حفظ واسترجاع:
1. أرقام الهواتف المحفوظة
2. الروابط المكتشفة والمحفوظة (واتساب وتيليجرام) مع كاش ذاكري فوري ودمج آمن للمصادر
3. تقارير فحص ومستوى أمان المجموعات (Group Safety Reports)
مع الاتصال المباشر عبر Firestore REST API (بدون تأخير عمليات Node الفرعية)
والمزامنة الخلفية غير الحاجزة (Non-blocking background sync).
"""

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

try:
    import requests
except Exception:
    requests = None

try:
    from ai_engine.telegram_bridge import generate_reply
except Exception:
    generate_reply = None

logger = logging.getLogger('firestore_sync')

from config import (
    BASE_DIR,
    DATA_DIR,
    FIREBASE_CONFIG_FILE,
    GITHUB_BRANCH,
    GITHUB_REPO_NAME,
    GITHUB_REPO_OWNER,
    GITHUB_TOKEN,
    SAVED_LINKS_FILE as LOCAL_LINKS_CACHE_FILE,
    SAVED_PHONES_FILE as LOCAL_PHONES_CACHE_FILE,
    GROUP_SAFETY_CACHE_FILE as LOCAL_SAFETY_CACHE_FILE,
    get_firebase_config,
)

BRIDGE_SCRIPT = os.path.join(BASE_DIR, 'firestore_bridge.js')
NODE_FIREBASE_INSTALLED = os.path.isdir(os.path.join(BASE_DIR, 'node_modules', 'firebase'))

_SAFETY_CACHE_LOCK = threading.Lock()
_LINKS_CACHE_LOCK = threading.Lock()
_PHONES_CACHE_LOCK = threading.Lock()
_LINKS_MEM_LOCK = threading.Lock()

# مجمع خيوط للمزامنة الخلفية غير الحاجزة
_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="FirestoreSyncWorker")

_FIREBASE_CFG_CACHE = None

_LINKS_MEM_CACHE = {
    "links": None,
    "ts": 0.0,
    "ttl": 25.0,
}

_LINKS_STATUS = {
    "firestore_live": False,
    "firestore_error": None,
    "last_probe_ts": 0.0,
    "last_sync_time": None,
    "cloud_count": 0,
    "pg_count": 0,
    "local_count": 0,
}

_SYNC_STATS = {
    "total_synced_reports": 0,
    "total_synced_links": 0,
    "last_sync_time": None,
    "last_error": None,
    "is_online": True,
}


def _load_json_file(file_path, default_val):
    try:
        if os.path.exists(file_path):
            with open(file_path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        logger.debug(f"خطأ في قراءة الكاش {file_path}: {e}")
    return default_val


def _save_json_file(file_path, data):
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.error(f"خطأ في حفظ الكاش {file_path}: {e}")
        return False


# ==========================================
# 🌐 Firestore REST API المباشر والسريع
# ==========================================
def _get_firebase_config():
    global _FIREBASE_CFG_CACHE
    if _FIREBASE_CFG_CACHE is None:
        _FIREBASE_CFG_CACHE = get_firebase_config()
    return _FIREBASE_CFG_CACHE


def _get_firestore_base_url():
    cfg = _get_firebase_config()
    project_id = cfg.get("projectId") or ""
    db_id = cfg.get("firestoreDatabaseId") or "(default)"
    if not project_id:
        return None, None
    url = f"https://firestore.googleapis.com/v1/projects/{project_id}/databases/{db_id}/documents"
    return url, cfg.get("apiKey") or ""


def _fs_val_to_py(val):
    if not isinstance(val, dict):
        return val
    if "stringValue" in val:
        return val["stringValue"]
    if "integerValue" in val:
        try:
            return int(val["integerValue"])
        except Exception:
            return val["integerValue"]
    if "doubleValue" in val:
        try:
            return float(val["doubleValue"])
        except Exception:
            return val["doubleValue"]
    if "booleanValue" in val:
        return bool(val["booleanValue"])
    if "nullValue" in val:
        return None
    if "timestampValue" in val:
        return val["timestampValue"]
    if "arrayValue" in val:
        vals = val["arrayValue"].get("values", [])
        return [_fs_val_to_py(x) for x in vals]
    if "mapValue" in val:
        fields = val["mapValue"].get("fields", {})
        return {k: _fs_val_to_py(v) for k, v in fields.items()}
    return None


def _py_val_to_fs(val):
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, list):
        return {"arrayValue": {"values": [_py_val_to_fs(x) for x in val]}}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {str(k): _py_val_to_fs(v) for k, v in val.items()}}}
    return {"stringValue": str(val)}


def _doc_to_dict(doc_obj):
    if not isinstance(doc_obj, dict):
        return None
    name = doc_obj.get("name", "")
    doc_id = name.rsplit("/", 1)[-1] if "/" in name else ""
    fields = doc_obj.get("fields", {})
    out = {k: _fs_val_to_py(v) for k, v in fields.items()}
    if doc_id and not out.get("id"):
        out["id"] = doc_id
    return out


def _fs_headers(bearer_token=None):
    hdrs = {"Content-Type": "application/json"}
    tok = (bearer_token or "").strip()
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    return hdrs


def _firestore_rest_list(collection_name, timeout=3.0, bearer_token=None):
    """جلب كافة وثائق مجموعة من Firestore REST API مع التصفح السريع."""
    if not requests:
        return None, "requests module unavailable"
    base_url, api_key = _get_firestore_base_url()
    if not base_url:
        return None, "missing firebase projectId"

    docs = []
    page_token = None
    try:
        while True:
            params = {"pageSize": 300}
            if api_key:
                params["key"] = api_key
            if page_token:
                params["pageToken"] = page_token
            resp = requests.get(f"{base_url}/{collection_name}", params=params, headers=_fs_headers(bearer_token), timeout=timeout)
            if resp.status_code != 200:
                err_msg = f"HTTP {resp.status_code}"
                try:
                    err_json = resp.json().get("error", {})
                    status = err_json.get("status") or resp.status_code
                    msg = err_json.get("message") or resp.text[:160]
                    err_msg = f"{status} ({resp.status_code}): {msg}"
                except Exception:
                    pass
                return None, err_msg
            payload = resp.json() or {}
            for d in payload.get("documents", []):
                parsed = _doc_to_dict(d)
                if parsed is not None:
                    docs.append(parsed)
            page_token = payload.get("nextPageToken")
            if not page_token or len(docs) >= 3000:
                break
        return docs, None
    except Exception as exc:
        return None, str(exc)


def _firestore_rest_get(collection_name, doc_id, timeout=2.5, bearer_token=None):
    if not requests or not doc_id:
        return None, "unavailable"
    base_url, api_key = _get_firestore_base_url()
    if not base_url:
        return None, "missing firebase projectId"
    try:
        params = {"key": api_key} if api_key else {}
        resp = requests.get(f"{base_url}/{collection_name}/{doc_id}", params=params, headers=_fs_headers(bearer_token), timeout=timeout)
        if resp.status_code == 200:
            return _doc_to_dict(resp.json()), None
        if resp.status_code == 404:
            return None, None
        return None, f"HTTP {resp.status_code}"
    except Exception as exc:
        return None, str(exc)


def _firestore_rest_patch(collection_name, doc_id, data_dict, timeout=3.0, bearer_token=None):
    if not requests or not doc_id or not isinstance(data_dict, dict):
        return False, "invalid args"
    base_url, api_key = _get_firestore_base_url()
    if not base_url:
        return False, "missing firebase projectId"
    try:
        params = {"key": api_key} if api_key else {}
        body = {"fields": {str(k): _py_val_to_fs(v) for k, v in data_dict.items()}}
        resp = requests.patch(f"{base_url}/{collection_name}/{doc_id}", params=params, headers=_fs_headers(bearer_token), json=body, timeout=timeout)
        if resp.status_code in (200, 201):
            return True, None
        err_msg = f"HTTP {resp.status_code}"
        try:
            err_json = resp.json().get("error", {})
            err_msg = f"{err_json.get('status', resp.status_code)}: {err_json.get('message', '')[:120]}"
        except Exception:
            pass
        return False, err_msg
    except Exception as exc:
        return False, str(exc)


def _firestore_rest_delete(collection_name, doc_id, timeout=3.0, bearer_token=None):
    if not requests or not doc_id:
        return False, "invalid args"
    base_url, api_key = _get_firestore_base_url()
    if not base_url:
        return False, "missing firebase projectId"
    try:
        params = {"key": api_key} if api_key else {}
        resp = requests.delete(f"{base_url}/{collection_name}/{doc_id}", params=params, headers=_fs_headers(bearer_token), timeout=timeout)
        if resp.status_code in (200, 204, 404):
            return True, None
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, str(exc)


def _run_node_bridge(args, timeout=8):
    if not NODE_FIREBASE_INSTALLED or not os.path.exists(BRIDGE_SCRIPT):
        return None
    try:
        proc = subprocess.run(
            ['node', BRIDGE_SCRIPT] + list(args),
            capture_output=True, text=True, timeout=timeout, cwd=BASE_DIR
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip())
    except Exception as e:
        logger.debug(f"Node bridge fallback skipped/failed: {e}")
    return None


# ==========================================
# 📱 أرقام الهواتف (Phone Numbers) + 🔐 التحقق الثنائي الدائم (2FA)
# ==========================================
DEFAULT_PHONE_NUMBERS = [
    {"phone_number": "+201120945094", "is_default": True, "label": "lamis", "account_name": "lamis"},
    {"phone_number": "+573244867204", "is_default": True, "label": "", "account_name": ""},
    {"phone_number": "+201221349790", "is_default": True, "label": "بيان احمد العنزي", "account_name": "بيان احمد العنزي"},
    {"phone_number": "+201148863243", "is_default": True, "label": "Amahmmed", "account_name": "Amahmmed"},
    {"phone_number": "+213797500921", "is_default": True, "label": "منار العسيري", "account_name": "منار العسيري"},
    {"phone_number": "+201274386864", "is_default": True, "label": "امل", "account_name": "امل"},
    {"phone_number": "+966539709737", "is_default": True, "label": "Noor Alanzi", "account_name": "Noor Alanzi"},
    {"phone_number": "+201202083759", "is_default": True, "label": "Lamis M", "account_name": "Lamis M"},
    {"phone_number": "+966542630213", "is_default": True, "label": "ريم المومني", "account_name": "ريم المومني"},
    {"phone_number": "+8801350780283", "is_default": True, "label": "", "account_name": ""},
    {"phone_number": "+8801351110560", "is_default": True, "label": "نور العنزي", "account_name": "نور العنزي"},
]

_PLACEHOLDER_PHONE_NAMES = {
    "", "رقم أساسي", "رقم محفوظ", "حساب محفوظ", "حساب معتمد", "حساب تليجرام",
    "الحساب الأول", "الحساب الثاني", "الحساب الثالث", "الحساب الرابع",
    "الحساب الخامس", "الحساب السادس", "الحساب السابع", "الحساب الثامن",
    "الحساب التاسع", "الحساب العاشر"
}

TWO_FACTOR_SECRETS_FILE = os.path.join(DATA_DIR, 'two_factor_secrets.json')
_TWO_FACTOR_LOCK = threading.Lock()
_EPHEMERAL_FERNET_KEY = None

_PHONES_MEM_CACHE = {
    "phones": None,
    "ts": 0.0,
    "ttl": 20.0,
    "last_probe_ts": 0.0,
}

_PHONES_SYNC_STATUS = {
    "firestore_live": False,
    "firestore_error": None,
    "pg_live": False,
    "last_check_ts": 0.0,
}


def get_phones_sync_status():
    return dict(_PHONES_SYNC_STATUS)


def _clean_phone_digits(p):
    return re.sub(r'[^0-9]', '', str(p or ''))


def _normalize_phone_display(p):
    raw = str(p or '').strip()
    digits = _clean_phone_digits(raw)
    if not digits:
        return raw
    return raw if raw.startswith('+') else f"+{digits}"


def _parse_iso_ts(val):
    """تحويل أي صيغة توقيت ISO-8601 إلى طابع زمني UTC رقمي لمقارنة دقيقة بين المصادر."""
    from datetime import datetime, timezone
    s = str(val or '').strip()
    if not s:
        return 0.0
    try:
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _get_fernet_cipher():
    """إنشاء مشفّر Fernet معتمد من متغير البيئة TWO_FACTOR_ENC_KEY بدون أي مفاتيح ثابتة في الكود."""
    global _EPHEMERAL_FERNET_KEY
    import base64
    from cryptography.fernet import Fernet
    raw_key = (os.environ.get("TWO_FACTOR_ENC_KEY") or "").strip()
    if raw_key:
        try:
            key_bytes = raw_key.encode('ascii')
            return Fernet(key_bytes)
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode('utf-8')).digest())
            return Fernet(derived)
    fallback_secret = (os.environ.get("SESSION_SECRET") or "").strip()
    if fallback_secret:
        logger.warning("TWO_FACTOR_ENC_KEY غير مضبوط؛ يتم اشتقاق مفتاح التشفير مؤقتاً من متغير البيئة SESSION_SECRET.")
        derived = base64.urlsafe_b64encode(hashlib.sha256(f"2fa::{fallback_secret}".encode('utf-8')).digest())
        return Fernet(derived)
    if _EPHEMERAL_FERNET_KEY is None:
        logger.warning("TWO_FACTOR_ENC_KEY غير مضبوط؛ سيتم استخدام مفتاح ذاكري مؤقت (اضبطه في متغيرات البيئة لثبات التشفير).")
        _EPHEMERAL_FERNET_KEY = Fernet.generate_key()
    return Fernet(_EPHEMERAL_FERNET_KEY)


def _encode_2fa_secret(password):
    """تشفير كلمة مرور التحقق الثنائي بتشفير Fernet الموثّق مع الحفاظ الكامل على المسافات."""
    raw = "" if password is None else str(password)
    if not raw:
        return ""
    if raw.startswith('enc:'):
        return raw
    cipher = _get_fernet_cipher()
    token = cipher.encrypt(raw.encode('utf-8')).decode('ascii')
    return 'enc:' + token


def _decode_2fa_secret(encoded):
    """فك تشفير كلمة مرور التحقق الثنائي (يدعم enc: المشفّر و b64: القديم للترحيل فقط)."""
    import base64
    raw = "" if encoded is None else str(encoded)
    if not raw:
        return ""
    if raw.startswith('enc:'):
        try:
            cipher = _get_fernet_cipher()
            return cipher.decrypt(raw[4:].encode('ascii')).decode('utf-8')
        except Exception as exc:
            logger.error(f"فشل فك تشفير رمز 2FA (تأكد من ثبات TWO_FACTOR_ENC_KEY): {exc}")
            return ""
    if raw.startswith('b64:'):
        try:
            return base64.b64decode(raw[4:].encode('ascii')).decode('utf-8')
        except Exception:
            return ""
    return raw


def _load_2fa_secrets_map():
    with _TWO_FACTOR_LOCK:
        data = _load_json_file(TWO_FACTOR_SECRETS_FILE, {})
        return data if isinstance(data, dict) else {}


def _save_2fa_secrets_map(secrets_map):
    with _TWO_FACTOR_LOCK:
        return _save_json_file(TWO_FACTOR_SECRETS_FILE, secrets_map if isinstance(secrets_map, dict) else {})


def _strip_phone_secrets(phones, keep_secret=False):
    out = []
    for item in (phones or []):
        if not isinstance(item, dict):
            continue
        clean_item = dict(item)
        has_2fa = bool(clean_item.get('two_factor_secret') or clean_item.get('has_saved_2fa'))
        clean_item['has_saved_2fa'] = has_2fa
        if not keep_secret:
            clean_item.pop('two_factor_secret', None)
        out.append(clean_item)
    return out


def _is_placeholder_phone_name(name):
    s = str(name or '').strip()
    if s in _PLACEHOLDER_PHONE_NAMES:
        return True
    if re.match(r'^(?:حساب|الحساب|المستخدم)\s+[\d\+]+$', s):
        return True
    if s.startswith('الحساب ') and len(s) < 24:
        # يشمل الحساب الأول .. العاشر أو الحساب 1 (+...)
        if any(w in s for w in ('الأول', 'الثاني', 'الثالث', 'الرابع', 'الخامس', 'السادس', 'السابع', 'الثامن', 'التاسع', 'العاشر', '(')):
            return True
    return False


def _pick_best_phone_name(item):
    """اختيار أفضل اسم للحساب مع تغليب الاسم الفعلي على المسمى الأولي"""
    if not isinstance(item, dict):
        return ""
    acc = str(item.get('account_name') or '').strip()
    lbl = str(item.get('label') or '').strip()
    if acc and not _is_placeholder_phone_name(acc):
        return acc
    if lbl and not _is_placeholder_phone_name(lbl):
        return lbl
    return acc or lbl


def _merge_phone_lists(*sources):
    """دمج قوائم الهواتف مع الحفاظ الأبدي على كل رقم مضاف وكل اسم حساب فعلي وكل رمز 2FA محفوظ"""
    defaults_map = {_clean_phone_digits(d['phone_number']): d for d in DEFAULT_PHONE_NUMBERS}
    secrets_map = _load_2fa_secrets_map()
    merged_by_digits = {}

    for src in sources:
        if not isinstance(src, list):
            continue
        for item in src:
            if not isinstance(item, dict):
                continue
            raw_phone = _normalize_phone_display(item.get('phone_number', ''))
            digits = _clean_phone_digits(raw_phone)
            if not digits:
                continue

            cand_name = _pick_best_phone_name(item)
            cand_updated = str(item.get('updated_at') or '')
            cand_added = str(item.get('added_at') or '')
            cand_default = bool(item.get('is_default', False)) or (digits in defaults_map)
            cand_secret = str(item.get('two_factor_secret') or '').strip()
            cand_2fa_ts = str(item.get('two_factor_updated_at') or cand_updated or '')
            cand_has_2fa = bool(cand_secret or item.get('has_saved_2fa'))

            existing = merged_by_digits.get(digits)
            if not existing:
                if digits in defaults_map:
                    default_name = defaults_map[digits]['account_name']
                    best_name = cand_name if (cand_name and not _is_placeholder_phone_name(cand_name)) else default_name
                else:
                    best_name = cand_name if (cand_name and not _is_placeholder_phone_name(cand_name)) else ""
                merged_by_digits[digits] = {
                    "phone_number": raw_phone,
                    "is_default": cand_default,
                    "label": best_name,
                    "account_name": best_name,
                    "added_at": cand_added or "2026-09-20T00:00:00Z",
                    "updated_at": cand_updated,
                    "two_factor_secret": cand_secret,
                    "two_factor_updated_at": cand_2fa_ts if cand_secret else "",
                    "has_saved_2fa": cand_has_2fa,
                }
            else:
                existing["is_default"] = existing["is_default"] or cand_default
                if raw_phone.startswith('+') and not existing["phone_number"].startswith('+'):
                    existing["phone_number"] = raw_phone
                ex_name = _pick_best_phone_name(existing)
                ex_is_placeholder = _is_placeholder_phone_name(ex_name)
                cand_is_placeholder = _is_placeholder_phone_name(cand_name)

                ex_ts = _parse_iso_ts(existing.get("updated_at"))
                cand_ts = _parse_iso_ts(cand_updated)

                # الاسم الفعلي دائماً يهزم الاسم الأولي أو الفارغ؛ وعند وجود اسمين فعليين نختار الأحدث زمنياً بدقة UTC
                should_take_cand = False
                if cand_name and not cand_is_placeholder:
                    if ex_is_placeholder or not ex_name:
                        should_take_cand = True
                    elif cand_ts > 0 and (ex_ts == 0 or cand_ts >= ex_ts):
                        should_take_cand = True
                if should_take_cand:
                    existing["label"] = cand_name
                    existing["account_name"] = cand_name
                    if cand_updated:
                        existing["updated_at"] = cand_updated
                if cand_added and (not existing.get("added_at") or _parse_iso_ts(cand_added) < _parse_iso_ts(existing["added_at"])):
                    existing["added_at"] = cand_added

                if cand_secret:
                    ex_secret = existing.get("two_factor_secret") or ""
                    ex_2fa_ts = _parse_iso_ts(existing.get("two_factor_updated_at"))
                    cand_2fa_epoch = _parse_iso_ts(cand_2fa_ts)
                    if not ex_secret or (cand_2fa_epoch > 0 and (ex_2fa_ts == 0 or cand_2fa_epoch >= ex_2fa_ts)):
                        existing["two_factor_secret"] = cand_secret
                        existing["two_factor_updated_at"] = cand_2fa_ts
                if cand_has_2fa:
                    existing["has_saved_2fa"] = True

    # دمج الأسرار الثابتة من secrets_map (والعكس: حفظ أي سر قادم من السحابة/PG في الملف المحلي)
    secrets_dirty = False
    for d_digits, entry in merged_by_digits.items():
        local_sec_obj = secrets_map.get(d_digits) if isinstance(secrets_map.get(d_digits), dict) else None
        local_sec = str((local_sec_obj or {}).get('two_factor_secret') or '').strip()
        local_ts = str((local_sec_obj or {}).get('updated_at') or '')
        remote_sec = str(entry.get('two_factor_secret') or '').strip()
        remote_ts = str(entry.get('two_factor_updated_at') or '')

        if local_sec and (not remote_sec or (local_ts and (not remote_ts or local_ts >= remote_ts))):
            entry['two_factor_secret'] = local_sec
            entry['two_factor_updated_at'] = local_ts or remote_ts
            entry['has_saved_2fa'] = True
        elif remote_sec and (not local_sec or (remote_ts and (not local_ts or remote_ts > local_ts))):
            secrets_map[d_digits] = {
                "phone_number": entry.get("phone_number", f"+{d_digits}"),
                "two_factor_secret": remote_sec,
                "updated_at": remote_ts or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
            entry['has_saved_2fa'] = True
            secrets_dirty = True

    if secrets_dirty:
        _save_2fa_secrets_map(secrets_map)

    # التأكد من تضمين جميع الأرقام الافتراضية دائماً
    for def_entry in DEFAULT_PHONE_NUMBERS:
        d_digits = _clean_phone_digits(def_entry['phone_number'])
        if d_digits not in merged_by_digits:
            local_sec_obj = secrets_map.get(d_digits) if isinstance(secrets_map.get(d_digits), dict) else None
            local_sec = str((local_sec_obj or {}).get('two_factor_secret') or '').strip()
            new_e = dict(def_entry)
            new_e['added_at'] = new_e.get('added_at', '2026-09-20T00:00:00Z')
            new_e['updated_at'] = new_e.get('updated_at', '')
            if local_sec:
                new_e['two_factor_secret'] = local_sec
                new_e['two_factor_updated_at'] = str((local_sec_obj or {}).get('updated_at') or '')
                new_e['has_saved_2fa'] = True
            else:
                new_e['has_saved_2fa'] = False
            merged_by_digits[d_digits] = new_e

    # ترتيب: الافتراضية أولاً بنفس الترتيب ثم الأرقام الجديدة المضافة حسب الأحدث
    default_order = {_clean_phone_digits(d['phone_number']): i for i, d in enumerate(DEFAULT_PHONE_NUMBERS)}
    defaults_out = []
    custom_out = []
    for d_digits, entry in merged_by_digits.items():
        if d_digits in default_order:
            defaults_out.append((default_order[d_digits], entry))
        else:
            custom_out.append(entry)

    defaults_out.sort(key=lambda x: x[0])
    custom_out.sort(key=lambda x: x.get('updated_at') or x.get('added_at') or '', reverse=True)
    return [x[1] for x in defaults_out] + custom_out


def _bg_sync_phones_remote(phones_snapshot, target_entry=None, target_digits=None, bearer_token=None):
    """مزامنة الأرقام والأسماء الفعلية (وأسرار 2FA إلى PG فقط) في الخلفية."""
    try:
        import db as _pg_db
        if _pg_db.is_enabled():
            if target_entry:
                _pg_db.upsert_saved_phone_number(target_entry)
            elif phones_snapshot:
                _pg_db.upsert_saved_phone_numbers_batch(phones_snapshot)
    except Exception as _pge:
        logger.debug(f"PG saved_phones sync notice: {_pge}")

    if target_digits and target_entry and bearer_token:
        # لا نرسل أسرار التحقق الثنائي إلى Firestore مطلقاً — نحفظ الأرقام والأسماء وراية has_saved_2fa فقط
        safe_remote_entry = _strip_phone_secrets([dict(target_entry)], keep_secret=False)[0]
        ok, fs_err = _firestore_rest_patch('saved_phone_numbers', target_digits, safe_remote_entry, timeout=3.0, bearer_token=bearer_token)
        _PHONES_SYNC_STATUS["firestore_live"] = bool(ok)
        _PHONES_SYNC_STATUS["firestore_error"] = None if ok else fs_err
        _PHONES_SYNC_STATUS["last_check_ts"] = time.time()
        if not ok and fs_err:
            logger.warning(f"Firestore sync skipped for {target_digits}: {fs_err}")

    # نسخ احتياطي في GitHub بدون أسرار 2FA (نحافظ فقط على الأسماء والأرقام وhas_saved_2fa)
    try:
        import base64
        gh_tok = GITHUB_TOKEN or os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_tok and requests and phones_snapshot:
            clean_snapshot = _strip_phone_secrets(phones_snapshot, keep_secret=False)
            owner = GITHUB_REPO_OWNER
            repo = GITHUB_REPO_NAME
            branch = GITHUB_BRANCH
            api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/data/saved_phones.json"
            hdrs = {"Authorization": f"token {gh_tok}", "Accept": "application/vnd.github.v3+json"}
            sha = None
            r_get = requests.get(api_url, headers=hdrs, timeout=8)
            if r_get.status_code == 200:
                sha = r_get.json().get("sha")
            raw_bytes = json.dumps(clean_snapshot, ensure_ascii=False, indent=2).encode("utf-8")
            body = {
                "message": "تحديث الأرقام المحفوظة وأسماء الحسابات",
                "content": base64.b64encode(raw_bytes).decode("utf-8"),
                "branch": branch,
            }
            if sha:
                body["sha"] = sha
            requests.put(api_url, headers=hdrs, json=body, timeout=12)
    except Exception as _ghe:
        logger.debug(f"GitHub saved_phones sync notice: {_ghe}")


def _init_default_phones_from_cache():
    """تحديث الأسماء الافتراضية بالأسماء الحقيقية المحفوظة في الكاش المحلي فور بدء التشغيل"""
    try:
        cached = _load_json_file(LOCAL_PHONES_CACHE_FILE, [])
        for c in cached:
            c_digits = _clean_phone_digits(c.get('phone_number'))
            c_name = _pick_best_phone_name(c)
            if c_name and not _is_placeholder_phone_name(c_name):
                for d in DEFAULT_PHONE_NUMBERS:
                    if _clean_phone_digits(d.get('phone_number')) == c_digits:
                        d['label'] = c_name
                        d['account_name'] = c_name
    except Exception as e:
        logger.debug(f"Init defaults error: {e}")


_init_default_phones_from_cache()


def _sanitize_phone_list(phones):
    """تنقية ودمج وتوحيد قائمة الأرقام مع حماية الأسماء الفعلية"""
    if not isinstance(phones, list):
        return _strip_phone_secrets(DEFAULT_PHONE_NUMBERS, keep_secret=False)
    return _strip_phone_secrets(_merge_phone_lists(phones), keep_secret=False)


def invalidate_phones_cache():
    _PHONES_MEM_CACHE["phones"] = None
    _PHONES_MEM_CACHE["ts"] = 0.0


def get_saved_phone_numbers(force_refresh=False, include_secrets=False, bearer_token=None):
    """استرجاع كافة الأرقام المحفوظة بأسمائها الفعلية الدائمة عبر الدمج الآمن (PG + المحلي + Firestore)"""
    now = time.time()
    if not bearer_token and not include_secrets and not force_refresh and _PHONES_MEM_CACHE["phones"] is not None and (now - _PHONES_MEM_CACHE["ts"]) < _PHONES_MEM_CACHE["ttl"]:
        return [dict(x) for x in _PHONES_MEM_CACHE["phones"]]

    with _PHONES_CACHE_LOCK:
        cached = _load_json_file(LOCAL_PHONES_CACHE_FILE, [])

    pg_phones = None
    try:
        import db as _pg_db
        _PHONES_SYNC_STATUS["pg_live"] = bool(_pg_db.is_enabled())
        if _pg_db.is_enabled():
            pg_phones = _pg_db.get_saved_phone_numbers()
    except Exception as _pge:
        _PHONES_SYNC_STATUS["pg_live"] = False
        logger.debug(f"PG get_saved_phone_numbers notice: {_pge}")

    cloud_phones = None
    if bearer_token and (force_refresh or (now - _PHONES_MEM_CACHE["last_probe_ts"]) >= 15.0):
        _PHONES_MEM_CACHE["last_probe_ts"] = now
        docs, fs_err = _firestore_rest_list('saved_phone_numbers', timeout=2.5, bearer_token=bearer_token)
        _PHONES_SYNC_STATUS["firestore_live"] = (fs_err is None)
        _PHONES_SYNC_STATUS["firestore_error"] = fs_err
        _PHONES_SYNC_STATUS["last_check_ts"] = now
        if docs:
            cloud_phones = docs
        elif fs_err:
            logger.debug(f"Firestore list saved_phone_numbers unavailable: {fs_err}")
    elif not bearer_token and (now - _PHONES_MEM_CACHE["last_probe_ts"]) >= 25.0:
        _PHONES_MEM_CACHE["last_probe_ts"] = now
        _PHONES_SYNC_STATUS["firestore_error"] = "AUTH_REQUIRED"
        _PHONES_SYNC_STATUS["last_check_ts"] = now

    # دمج آمن: المحلي وPostgreSQL وFirestore والافتراضي — بدون أي تراجع للاسم الأولي أبداً
    merged_full = _merge_phone_lists(cached or [], pg_phones or [], cloud_phones or [], DEFAULT_PHONE_NUMBERS)
    clean_public = _strip_phone_secrets(merged_full, keep_secret=False)

    with _PHONES_CACHE_LOCK:
        _save_json_file(LOCAL_PHONES_CACHE_FILE, clean_public)

    _PHONES_MEM_CACHE["phones"] = [dict(x) for x in clean_public]
    _PHONES_MEM_CACHE["ts"] = time.time()

    # تغذية PostgreSQL في الخلفية إذا كان خالياً أو متأخراً
    if pg_phones is None or len(pg_phones) < len(merged_full):
        _SYNC_EXECUTOR.submit(_bg_sync_phones_remote, [dict(x) for x in merged_full], None, None)

    return merged_full if include_secrets else clean_public


def update_phone_account_name(phone, account_name):
    """
    تحديث اسم الحساب الفعلي للرقم وتثبيته بشكل دائم وأبدي في:
    الذاكرة + الكاش المحلي + PostgreSQL + Firestore + GitHub.
    """
    if not phone or not account_name:
        return None
    clean_phone = _normalize_phone_display(phone)
    clean_name = str(account_name).strip()
    if not clean_name:
        return None

    target_digits = _clean_phone_digits(clean_phone)
    if not target_digits:
        return None

    now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    updated_entry = None
    phones_snapshot_full = None
    phones_snapshot_clean = None

    with _PHONES_CACHE_LOCK:
        cached = _load_json_file(LOCAL_PHONES_CACHE_FILE, [])
        pg_phones = None
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                pg_phones = _pg_db.get_saved_phone_numbers()
        except Exception:
            pass
        phones = _merge_phone_lists(cached or [], pg_phones or [], DEFAULT_PHONE_NUMBERS)

        found = False
        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                existing_name = _pick_best_phone_name(p)
                # لا تستبدل اسماً فعلياً محفوظاً باسم شكلي أبداً
                if _is_placeholder_phone_name(clean_name) and existing_name and not _is_placeholder_phone_name(existing_name):
                    updated_entry = p
                    found = True
                    break
                p['phone_number'] = clean_phone if clean_phone.startswith('+') else p.get('phone_number', clean_phone)
                p['label'] = clean_name
                p['account_name'] = clean_name
                p['updated_at'] = now_iso
                updated_entry = p
                found = True
                break

        if not found:
            updated_entry = {
                "phone_number": clean_phone,
                "is_default": False,
                "label": clean_name,
                "account_name": clean_name,
                "added_at": now_iso,
                "updated_at": now_iso,
                "has_saved_2fa": False,
            }
            phones.append(updated_entry)

        phones = _merge_phone_lists(phones)
        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                updated_entry = p
                break
        phones_snapshot_full = [dict(x) for x in phones]
        phones_snapshot_clean = _strip_phone_secrets(phones, keep_secret=False)
        _save_json_file(LOCAL_PHONES_CACHE_FILE, phones_snapshot_clean)

        if not _is_placeholder_phone_name(clean_name):
            for d in DEFAULT_PHONE_NUMBERS:
                if _clean_phone_digits(d.get('phone_number')) == target_digits:
                    d['label'] = clean_name
                    d['account_name'] = clean_name

        try:
            acc_file = os.path.join(DATA_DIR, 'accounts.json')
            if os.path.exists(acc_file):
                with open(acc_file, 'r', encoding='utf-8') as af:
                    accs = json.load(af)
                changed = False
                for uid, udata in accs.items():
                    if isinstance(udata, dict) and _clean_phone_digits(udata.get('phone')) == target_digits:
                        udata['name'] = clean_name
                        changed = True
                if changed:
                    with open(acc_file, 'w', encoding='utf-8') as af:
                        json.dump(accs, af, ensure_ascii=False, indent=2)
        except Exception as _ae:
            logger.debug(f"accounts.json sync error: {_ae}")

    _PHONES_MEM_CACHE["phones"] = [dict(x) for x in phones_snapshot_clean]
    _PHONES_MEM_CACHE["ts"] = time.time()

    # حفظ فوري ومتزامن في PostgreSQL لضمان البقاء عند إعادة التشغيل الفوري
    try:
        import db as _pg_db
        if _pg_db.is_enabled() and updated_entry:
            _pg_db.upsert_saved_phone_number(updated_entry)
    except Exception as _pge:
        logger.debug(f"Direct PG phone upsert notice: {_pge}")

    _SYNC_EXECUTOR.submit(_bg_sync_phones_remote, phones_snapshot_full, dict(updated_entry), target_digits)
    return _strip_phone_secrets([updated_entry], keep_secret=False)[0]


def save_phone_number(phone, label='حساب محفوظ'):
    """حفظ رقم هاتف جديد بشكل دائم وأبدي دون مسح أو طمس أي اسم فعلي موجود"""
    if not phone:
        return None
    clean_phone = _normalize_phone_display(phone)
    clean_label = str(label or 'حساب محفوظ').strip()
    if 'أساسي' in clean_label:
        clean_label = 'حساب معتمد'

    target_digits = _clean_phone_digits(clean_phone)
    if not target_digits:
        return None

    now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    saved_entry = None
    phones_snapshot_full = None
    phones_snapshot_clean = None

    with _PHONES_CACHE_LOCK:
        cached = _load_json_file(LOCAL_PHONES_CACHE_FILE, [])
        pg_phones = None
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                pg_phones = _pg_db.get_saved_phone_numbers()
        except Exception:
            pass
        phones = _merge_phone_lists(cached or [], pg_phones or [], DEFAULT_PHONE_NUMBERS)

        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                existing_name = _pick_best_phone_name(p)
                if not _is_placeholder_phone_name(clean_label) and (
                    not existing_name or _is_placeholder_phone_name(existing_name)
                ):
                    p['label'] = clean_label
                    p['account_name'] = clean_label
                    p['updated_at'] = now_iso
                saved_entry = p
                break

        if not saved_entry:
            saved_entry = {
                "phone_number": clean_phone,
                "is_default": False,
                "label": clean_label,
                "account_name": clean_label,
                "added_at": now_iso,
                "updated_at": now_iso,
                "has_saved_2fa": False,
            }
            phones.append(saved_entry)

        phones = _merge_phone_lists(phones)
        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                saved_entry = p
                break
        phones_snapshot_full = [dict(x) for x in phones]
        phones_snapshot_clean = _strip_phone_secrets(phones, keep_secret=False)
        _save_json_file(LOCAL_PHONES_CACHE_FILE, phones_snapshot_clean)

    _PHONES_MEM_CACHE["phones"] = [dict(x) for x in phones_snapshot_clean]
    _PHONES_MEM_CACHE["ts"] = time.time()

    try:
        import db as _pg_db
        if _pg_db.is_enabled() and saved_entry:
            _pg_db.upsert_saved_phone_number(saved_entry)
    except Exception:
        pass

    _SYNC_EXECUTOR.submit(_bg_sync_phones_remote, phones_snapshot_full, dict(saved_entry), target_digits)
    return _strip_phone_secrets([saved_entry], keep_secret=False)[0]


def save_phone_2fa_password(phone, password):
    """
    حفظ رمز التحقق الثنائي (2FA) للرقم بشكل مشفّر ودائم في:
    الكاش المحلي المشفّر + PostgreSQL (بدون إرسال السر إلى Firestore العام أو GitHub)
    لاستيراده وإدخاله آلياً في كل تسجيل دخول مستقبلي.
    """
    raw_pw = "" if password is None else str(password)
    if not phone or not raw_pw:
        return False
    clean_phone = _normalize_phone_display(phone)
    target_digits = _clean_phone_digits(clean_phone)
    if not target_digits:
        return False

    encoded = _encode_2fa_secret(raw_pw)
    now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

    # 1. حفظ فوري في ملف الأسرار المحلي
    secrets_map = _load_2fa_secrets_map()
    secrets_map[target_digits] = {
        "phone_number": clean_phone,
        "two_factor_secret": encoded,
        "updated_at": now_iso,
    }
    _save_2fa_secrets_map(secrets_map)

    # 2. تحديث قائمة الأرقام المدمجة محلياً وفي الذاكرة
    saved_entry = None
    phones_snapshot_full = None
    phones_snapshot_clean = None
    with _PHONES_CACHE_LOCK:
        cached = _load_json_file(LOCAL_PHONES_CACHE_FILE, [])
        pg_phones = None
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                pg_phones = _pg_db.get_saved_phone_numbers()
        except Exception:
            pass
        phones = _merge_phone_lists(cached or [], pg_phones or [], DEFAULT_PHONE_NUMBERS)
        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                p['two_factor_secret'] = encoded
                p['two_factor_updated_at'] = now_iso
                p['has_saved_2fa'] = True
                saved_entry = p
                break
        if not saved_entry:
            saved_entry = {
                "phone_number": clean_phone,
                "is_default": False,
                "label": "حساب محفوظ",
                "account_name": "حساب محفوظ",
                "added_at": now_iso,
                "updated_at": now_iso,
                "two_factor_secret": encoded,
                "two_factor_updated_at": now_iso,
                "has_saved_2fa": True,
            }
            phones.append(saved_entry)
        phones = _merge_phone_lists(phones)
        for p in phones:
            if _clean_phone_digits(p.get('phone_number')) == target_digits:
                saved_entry = p
                break
        phones_snapshot_full = [dict(x) for x in phones]
        phones_snapshot_clean = _strip_phone_secrets(phones, keep_secret=False)
        _save_json_file(LOCAL_PHONES_CACHE_FILE, phones_snapshot_clean)

    _PHONES_MEM_CACHE["phones"] = [dict(x) for x in phones_snapshot_clean]
    _PHONES_MEM_CACHE["ts"] = time.time()

    # 3. حفظ فوري متزامن في PostgreSQL
    try:
        import db as _pg_db
        if _pg_db.is_enabled() and saved_entry:
            _pg_db.upsert_saved_phone_number(saved_entry)
    except Exception as _pge:
        logger.debug(f"PG save_phone_2fa_password notice: {_pge}")

    # 4. تحديث راية has_saved_2fa فقط في Firestore (بدون رفع السر مطلقاً) + مزامنة خلفية
    try:
        if saved_entry:
            safe_remote = _strip_phone_secrets([dict(saved_entry)], keep_secret=False)[0]
            ok, fs_err = _firestore_rest_patch('saved_phone_numbers', target_digits, safe_remote, timeout=3.0)
            _PHONES_SYNC_STATUS["firestore_live"] = bool(ok)
            _PHONES_SYNC_STATUS["firestore_error"] = None if ok else fs_err
            _PHONES_SYNC_STATUS["last_check_ts"] = time.time()
    except Exception as _fe:
        logger.debug(f"Firestore save_phone_2fa metadata notice: {_fe}")

    _SYNC_EXECUTOR.submit(_bg_sync_phones_remote, phones_snapshot_full, None, None)
    logger.info(f"🔐 تم حفظ رمز التحقق الثنائي للرقم {clean_phone} بشكل مشفّر ودائم")
    return True


def get_phone_2fa_password(phone):
    """استرجاع رمز التحقق الثنائي المحفوظ لرقم الهاتف من (المحلي -> PostgreSQL -> Firestore -> إعدادات الجلسات)"""
    target_digits = _clean_phone_digits(phone)
    if not target_digits:
        return ""

    # 1. الكاش المحلي السريع
    secrets_map = _load_2fa_secrets_map()
    sec_entry = secrets_map.get(target_digits)
    if isinstance(sec_entry, dict) and sec_entry.get('two_factor_secret'):
        decoded = _decode_2fa_secret(sec_entry.get('two_factor_secret'))
        if decoded:
            return decoded

    # 2. PostgreSQL
    try:
        import db as _pg_db
        if _pg_db.is_enabled():
            pg_phones = _pg_db.get_saved_phone_numbers() or []
            for p in pg_phones:
                if _clean_phone_digits(p.get('phone_number')) == target_digits and p.get('two_factor_secret'):
                    decoded = _decode_2fa_secret(p.get('two_factor_secret'))
                    if decoded:
                        secrets_map[target_digits] = {
                            "phone_number": _normalize_phone_display(phone),
                            "two_factor_secret": p.get('two_factor_secret'),
                            "updated_at": p.get('two_factor_updated_at') or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        }
                        _save_2fa_secrets_map(secrets_map)
                        return decoded
    except Exception as _pge:
        logger.debug(f"PG get_phone_2fa_password notice: {_pge}")

    # 3. Firestore REST ثم Node bridge
    try:
        doc_data, _ = _firestore_rest_get('saved_phone_numbers', target_digits, timeout=3.0)
        if not doc_data and NODE_FIREBASE_INSTALLED:
            res = _run_node_bridge(['get_2fa_password', _normalize_phone_display(phone)], timeout=6)
            if res and res.get('success'):
                doc_data = res.get('data')
        if isinstance(doc_data, dict) and doc_data.get('two_factor_secret'):
            decoded = _decode_2fa_secret(doc_data.get('two_factor_secret'))
            if decoded:
                secrets_map[target_digits] = {
                    "phone_number": _normalize_phone_display(phone),
                    "two_factor_secret": doc_data.get('two_factor_secret'),
                    "updated_at": doc_data.get('two_factor_updated_at') or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                }
                _save_2fa_secrets_map(secrets_map)
                return decoded
    except Exception as _fe:
        logger.debug(f"Firestore get_phone_2fa_password notice: {_fe}")

    # 4. بحث احتياطي في ملفات إعدادات الجلسات المحلية
    try:
        from config import SESSIONS_DIR
        if os.path.isdir(SESSIONS_DIR):
            for root_name in os.listdir(SESSIONS_DIR):
                candidate_paths = [os.path.join(SESSIONS_DIR, root_name)] if root_name.endswith('.json') else [
                    os.path.join(SESSIONS_DIR, root_name, 'settings.json')
                ]
                for cp in candidate_paths:
                    if not os.path.isfile(cp):
                        continue
                    try:
                        with open(cp, 'r', encoding='utf-8') as f:
                            st = json.load(f) or {}
                        st_phone = _clean_phone_digits(st.get('phone') or st.get('account_phone'))
                        if st_phone == target_digits:
                            raw_sec = st.get('two_factor_secret') or st.get('password') or ''
                            decoded = _decode_2fa_secret(raw_sec)
                            if decoded:
                                return decoded
                    except Exception:
                        continue
    except Exception:
        pass

    return ""



# ==========================================
# 🔗 الروابط المحفوظة (Saved Links)
# ==========================================
def _is_saved_link_record(item):
    """التحقق من أن السجل رابط محفوظ فعلي وليس تقرير فحص مجموعة مدمج بالخطأ"""
    if not isinstance(item, dict):
        return False
    url = str(item.get("url") or "").strip()
    if not url:
        return False
    item_id = str(item.get("id") or "").strip()
    if item_id.startswith("report_"):
        return False
    if item.get("category") == "safety_report" or item.get("type") == "safety_report":
        return False
    return True


def _normalize_link_record(item):
    url = str(item.get("url") or "").strip()
    link_id = str(item.get("id") or "").strip()
    if not link_id:
        link_id = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    title = str(item.get("title") or "").strip() or url
    category = str(item.get("category") or "").strip() or "عام"
    date_saved = str(item.get("date_saved") or "").strip()
    source = str(item.get("source") or "").strip() or "يدوي"
    notes = str(item.get("notes") or "")
    return {
        "id": link_id,
        "url": url,
        "title": title,
        "category": category,
        "date_saved": date_saved,
        "source": source,
        "notes": notes,
    }


def _read_local_links_file():
    raw = _load_json_file(LOCAL_LINKS_CACHE_FILE, {"links": []})
    if isinstance(raw, dict):
        val = raw.get("links", [])
        while isinstance(val, dict):
            val = val.get("links", [])
        items = val if isinstance(val, list) else []
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    return [_normalize_link_record(x) for x in items if _is_saved_link_record(x)]


def _merge_link_lists(*lists):
    """دمج عدة قوائم روابط دون تكرار وبأفضل بيانات متوفرة، مع استبعاد تقارير الأمان."""
    by_url = {}
    for lst in lists:
        if not lst:
            continue
        for item in lst:
            if not _is_saved_link_record(item):
                continue
            rec = _normalize_link_record(item)
            key = rec["url"].lower()
            existing = by_url.get(key)
            if not existing:
                by_url[key] = rec
            else:
                # نحتفظ بالنسخة الأحدث أو الأكثر تفصيلاً
                if (not existing["notes"] and rec["notes"]) or (existing["title"] == existing["url"] and rec["title"] != rec["url"]):
                    merged_rec = dict(existing)
                    if rec["title"] and rec["title"] != rec["url"]:
                        merged_rec["title"] = rec["title"]
                    if rec["notes"]:
                        merged_rec["notes"] = rec["notes"]
                    if rec["category"] and rec["category"] != "عام":
                        merged_rec["category"] = rec["category"]
                    if rec["date_saved"] > merged_rec["date_saved"]:
                        merged_rec["date_saved"] = rec["date_saved"]
                    by_url[key] = merged_rec
    merged = list(by_url.values())
    merged.sort(key=lambda x: x.get("date_saved") or "", reverse=True)
    return merged


def invalidate_links_cache():
    with _LINKS_MEM_LOCK:
        _LINKS_MEM_CACHE["links"] = None
        _LINKS_MEM_CACHE["ts"] = 0.0


def _try_get_pg_links():
    try:
        import db as _pg_db
        if _pg_db.is_enabled():
            rows = _pg_db.get_saved_links()
            if isinstance(rows, list):
                return [_normalize_link_record(x) for x in rows if _is_saved_link_record(x)]
    except Exception as exc:
        logger.debug(f"PG saved_links read notice: {exc}")
    return None


def _bg_sync_links_to_pg(links_list):
    if not links_list:
        return
    def _task():
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                _pg_db.upsert_saved_links_batch(links_list)
        except Exception as exc:
            logger.debug(f"PG saved_links background sync notice: {exc}")
    _SYNC_EXECUTOR.submit(_task)


def get_firestore_links(force_refresh=True):
    """
    جلب الروابط من Firestore REST API مباشرة.
    تُرجع قائمة (list) عند نجاح الاتصال الفعلي بـ Firestore، أو None عند تعذر الاتصال/الصلاحيات.
    """
    now = time.time()
    # إذا فحصنا منذ أقل من 20 ثانية ولم يكن الفحص إجبارياً، نعيد احترام النتيجة لتسريع الأداء
    if not force_refresh and (now - _LINKS_STATUS["last_probe_ts"]) < 20.0 and not _LINKS_STATUS["firestore_live"]:
        return None

    docs, err = _firestore_rest_list('saved_links', timeout=3.0)
    _LINKS_STATUS["last_probe_ts"] = time.time()

    if err is None and isinstance(docs, list):
        clean_cloud = [_normalize_link_record(d) for d in docs if _is_saved_link_record(d)]
        _LINKS_STATUS["firestore_live"] = True
        _LINKS_STATUS["firestore_error"] = None
        _LINKS_STATUS["cloud_count"] = len(clean_cloud)
        _LINKS_STATUS["last_sync_time"] = time.strftime('%Y-%m-%d %H:%M:%S')
        _SYNC_STATS["is_online"] = True
        _SYNC_STATS["last_error"] = None
        return clean_cloud

    # محاولة ثانية عبر Node bridge فقط إذا كانت مكتبة firebase مثبتة فعلياً
    if NODE_FIREBASE_INSTALLED:
        res = _run_node_bridge(['get_links'], timeout=6)
        if res and res.get('success'):
            clean_cloud = [_normalize_link_record(d) for d in res.get('links', []) if _is_saved_link_record(d)]
            _LINKS_STATUS["firestore_live"] = True
            _LINKS_STATUS["firestore_error"] = None
            _LINKS_STATUS["cloud_count"] = len(clean_cloud)
            _LINKS_STATUS["last_sync_time"] = time.strftime('%Y-%m-%d %H:%M:%S')
            return clean_cloud

    _LINKS_STATUS["firestore_live"] = False
    _LINKS_STATUS["firestore_error"] = err or "Firestore unavailable"
    _SYNC_STATS["last_error"] = _LINKS_STATUS["firestore_error"]
    logger.debug(f"Firestore links probe notice: {_LINKS_STATUS['firestore_error']}")
    return None


def get_merged_saved_links(force_refresh=False):
    """
    استرجاع كافة الروابط المحفوظة بسرعة فائقة مع الدمج الآمن عبر:
    - الذاكرة المؤقتة الفورية (<1ms)
    - قاعدة بيانات PostgreSQL الدائمة
    - الملف المحلي data/saved_links.json
    - سحابة Firebase Firestore REST API (دون حذف الروابط المحلية عند فشل/نقص السحابة)
    """
    now = time.time()
    if not force_refresh:
        with _LINKS_MEM_LOCK:
            cached_mem = _LINKS_MEM_CACHE["links"]
            if cached_mem is not None and (now - _LINKS_MEM_CACHE["ts"]) < _LINKS_MEM_CACHE["ttl"]:
                return [dict(x) for x in cached_mem]

    # 1. القراءة السريعة من الملف المحلي و PostgreSQL
    with _LINKS_CACHE_LOCK:
        local_links = _read_local_links_file()
    _LINKS_STATUS["local_count"] = len(local_links)

    pg_links = _try_get_pg_links()
    _LINKS_STATUS["pg_count"] = len(pg_links) if pg_links is not None else 0

    # 2. استعلام السحابة (فقط عند التحديث الإجباري أو أول تحميل أو إذا انقضت مهلة الفحص)
    cloud_links = get_firestore_links(force_refresh=force_refresh)

    # 3. الدمج الآمن بدون فقدان أي رابط
    merged = _merge_link_lists(cloud_links or [], pg_links or [], local_links or [])

    # 4. تحديث الكاش المحلي و PG في الخلفية إذا ظهر دمج جديد
    if merged:
        if len(merged) != len(local_links):
            with _LINKS_CACHE_LOCK:
                _save_json_file(LOCAL_LINKS_CACHE_FILE, {"links": merged})
            _LINKS_STATUS["local_count"] = len(merged)
        if pg_links is None or len(pg_links) < len(merged):
            _bg_sync_links_to_pg(merged)

    with _LINKS_MEM_LOCK:
        _LINKS_MEM_CACHE["links"] = [dict(x) for x in merged]
        _LINKS_MEM_CACHE["ts"] = time.time()

    return merged


def get_links_sync_status():
    """إرجاع الحالة الحقيقية الفعلية لمصادر تخزين الروابط."""
    return {
        "firestore_live": bool(_LINKS_STATUS["firestore_live"]),
        "firestore_error": _LINKS_STATUS["firestore_error"],
        "cloud_count": int(_LINKS_STATUS["cloud_count"]),
        "pg_count": int(_LINKS_STATUS["pg_count"]),
        "local_count": int(_LINKS_STATUS["local_count"]),
        "last_sync_time": _LINKS_STATUS["last_sync_time"],
    }


def add_firestore_link(link_dict):
    """
    حفظ رابط فورياً في الكاش الذاكري والمحلي وPostgreSQL ومزامنته خلفياً مع Firestore.
    """
    if not _is_saved_link_record(link_dict):
        return None

    rec = _normalize_link_record(link_dict)
    url_lower = rec["url"].lower()

    # 1. تحديث الكاش المحلي والذاكرة فوراً
    with _LINKS_CACHE_LOCK:
        links = _read_local_links_file()
        existing = next((l for l in links if l.get('url', '').lower() == url_lower), None)
        if not existing:
            links.insert(0, rec)
            if len(links) > 3000:
                links = links[:3000]
            _save_json_file(LOCAL_LINKS_CACHE_FILE, {"links": links})

    with _LINKS_MEM_LOCK:
        if _LINKS_MEM_CACHE["links"] is not None:
            if not any(l.get('url', '').lower() == url_lower for l in _LINKS_MEM_CACHE["links"]):
                _LINKS_MEM_CACHE["links"].insert(0, dict(rec))
            _LINKS_MEM_CACHE["ts"] = time.time()

    # 2. حفظ غير حاجز في PG و Firestore REST
    def _bg_add_link():
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                _pg_db.upsert_saved_link(rec)
        except Exception:
            pass
        ok, err = _firestore_rest_patch('saved_links', rec['id'], rec, timeout=3.5)
        if ok:
            _SYNC_STATS["total_synced_links"] += 1
            _SYNC_STATS["last_sync_time"] = time.strftime('%Y-%m-%d %H:%M:%S')
            _LINKS_STATUS["firestore_live"] = True
            _LINKS_STATUS["firestore_error"] = None
        else:
            if err:
                _SYNC_STATS["last_error"] = err
            if NODE_FIREBASE_INSTALLED:
                _run_node_bridge(['add_link', json.dumps(rec, ensure_ascii=False)], timeout=8)

    _SYNC_EXECUTOR.submit(_bg_add_link)
    return rec


def update_firestore_link(link_dict):
    """تحديث بيانات رابط محفوظ في الكاش المحلي وPostgreSQL وFirestore."""
    if not _is_saved_link_record(link_dict):
        return None
    rec = _normalize_link_record(link_dict)

    with _LINKS_MEM_LOCK:
        if _LINKS_MEM_CACHE["links"] is not None:
            for idx, item in enumerate(_LINKS_MEM_CACHE["links"]):
                if item.get("id") == rec["id"] or item.get("url", "").lower() == rec["url"].lower():
                    _LINKS_MEM_CACHE["links"][idx] = dict(rec)
                    break
            _LINKS_MEM_CACHE["ts"] = time.time()

    def _bg_upd():
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                _pg_db.upsert_saved_link(rec)
        except Exception:
            pass
        ok, err = _firestore_rest_patch('saved_links', rec['id'], rec, timeout=3.5)
        if ok:
            _LINKS_STATUS["firestore_live"] = True
            _LINKS_STATUS["firestore_error"] = None
        elif err:
            _SYNC_STATS["last_error"] = err

    _SYNC_EXECUTOR.submit(_bg_upd)
    return rec


def delete_firestore_link(link_id):
    """حذف رابط من الكاش المحلي والذاكري وPostgreSQL وFirestore."""
    if not link_id:
        return False
    str_id = str(link_id)

    with _LINKS_CACHE_LOCK:
        links = _read_local_links_file()
        new_links = [l for l in links if str(l.get('id', '')) != str_id]
        _save_json_file(LOCAL_LINKS_CACHE_FILE, {"links": new_links})

    with _LINKS_MEM_LOCK:
        if _LINKS_MEM_CACHE["links"] is not None:
            _LINKS_MEM_CACHE["links"] = [l for l in _LINKS_MEM_CACHE["links"] if str(l.get('id', '')) != str_id]
            _LINKS_MEM_CACHE["ts"] = time.time()

    def _bg_del():
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                _pg_db.delete_saved_link(str_id)
        except Exception:
            pass
        ok, _ = _firestore_rest_delete('saved_links', str_id, timeout=3.0)
        if not ok and NODE_FIREBASE_INSTALLED:
            _run_node_bridge(['delete_link', str_id], timeout=8)

    _SYNC_EXECUTOR.submit(_bg_del)
    return True


def delete_firestore_links_batch(link_ids):
    """حذف مجموعة روابط دفعة واحدة."""
    if not link_ids:
        return False
    id_set = {str(x) for x in link_ids if x}
    if not id_set:
        return False

    with _LINKS_CACHE_LOCK:
        links = _read_local_links_file()
        new_links = [l for l in links if str(l.get('id', '')) not in id_set]
        _save_json_file(LOCAL_LINKS_CACHE_FILE, {"links": new_links})

    with _LINKS_MEM_LOCK:
        if _LINKS_MEM_CACHE["links"] is not None:
            _LINKS_MEM_CACHE["links"] = [l for l in _LINKS_MEM_CACHE["links"] if str(l.get('id', '')) not in id_set]
            _LINKS_MEM_CACHE["ts"] = time.time()

    def _bg_del_batch():
        try:
            import db as _pg_db
            if _pg_db.is_enabled():
                _pg_db.delete_saved_links_batch(list(id_set))
        except Exception:
            pass
        for lid in id_set:
            _firestore_rest_delete('saved_links', lid, timeout=2.5)

    _SYNC_EXECUTOR.submit(_bg_del_batch)
    return True


# ==========================================
# 🛡️ تقارير فحص وأمان المجموعات (Group Safety Reports)
# ==========================================
def _normalize_group_key(k):
    if not k:
        return ""
    clean = str(k).strip().lower()
    return re.sub(r'^(?:https?://)?(?:t\.me|telegram\.me)/', '', clean).lstrip('@')


def _normalize_report_doc_id(raw):
    if not raw:
        return ""
    s = str(raw).strip().lower()
    s = re.sub(r'^https?://', '', s)
    s = re.sub(r'^(?:t\.me|telegram\.me)/', '', s)
    s = s.lstrip('@')
    s = re.sub(r'[^a-zA-Z0-9_\-]', '_', s)
    return s[:120]


def get_group_safety_report_from_db(group_key, alt_key=None):
    """
    استرجاع تقرير فحص المجموعة من الكاش المحلي أولاً (بسرعة فائقة)
    وإذا لم يتوفر، استرجاعه من Firestore REST وحفظه محلياً.
    """
    if not group_key and not alt_key:
        return None

    keys_to_check = [k for k in [group_key, alt_key] if k]

    with _SAFETY_CACHE_LOCK:
        local_cache = _load_json_file(LOCAL_SAFETY_CACHE_FILE, {})
        for k in keys_to_check:
            clean_k = str(k).strip().lower()
            if clean_k in local_cache:
                return local_cache[clean_k]
            norm_k = _normalize_group_key(clean_k)
            if norm_k in local_cache:
                return local_cache[norm_k]

    for k in keys_to_check:
        doc_id = _normalize_report_doc_id(k)
        if not doc_id:
            continue
        report = None
        doc_data, _ = _firestore_rest_get('saved_links', f'report_{doc_id}', timeout=2.5)
        if doc_data:
            report = doc_data.get('report_data') or doc_data
        else:
            doc_data2, _ = _firestore_rest_get('group_safety_reports', doc_id, timeout=2.5)
            if doc_data2:
                report = doc_data2

        if report:
            with _SAFETY_CACHE_LOCK:
                local_cache = _load_json_file(LOCAL_SAFETY_CACHE_FILE, {})
                local_cache[str(k).strip().lower()] = report
                norm = _normalize_group_key(k)
                if norm:
                    local_cache[norm] = report
                if alt_key:
                    local_cache[str(alt_key).strip().lower()] = report
                _save_json_file(LOCAL_SAFETY_CACHE_FILE, local_cache)
            return report

    return None


def save_group_safety_report_to_db(report_dict):
    """حفظ دائم وثابت لتقرير المجموعة في الكاش المحلي وخلفياً في Firestore."""
    if not report_dict:
        return None

    key = report_dict.get('group_key') or report_dict.get('group_id') or report_dict.get('group_title')
    if not key:
        return None

    with _SAFETY_CACHE_LOCK:
        local_cache = _load_json_file(LOCAL_SAFETY_CACHE_FILE, {})
        str_key = str(key).strip().lower()
        local_cache[str_key] = report_dict
        norm = _normalize_group_key(str_key)
        if norm:
            local_cache[norm] = report_dict
        if report_dict.get('group_id'):
            local_cache[str(report_dict['group_id']).strip().lower()] = report_dict
        if report_dict.get('username'):
            local_cache[str(report_dict['username']).strip().lower()] = report_dict
        _save_json_file(LOCAL_SAFETY_CACHE_FILE, local_cache)

    def _bg_save_report():
        doc_id = _normalize_report_doc_id(key)
        if not doc_id:
            return
        now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        clean_data = dict(report_dict)
        clean_data['doc_id'] = doc_id
        clean_data['group_key'] = str(key)
        clean_data['updated_at'] = now_iso
        payload = {
            'id': f'report_{doc_id}',
            'url': str(key),
            'title': report_dict.get('group_title') or str(key),
            'category': 'safety_report',
            'type': 'safety_report',
            'date_saved': now_iso,
            'source': 'group_ai_analyzer',
            'report_data': clean_data
        }
        ok, err = _firestore_rest_patch('saved_links', f'report_{doc_id}', payload, timeout=3.0)
        if ok:
            _SYNC_STATS["total_synced_reports"] += 1
            _SYNC_STATS["last_sync_time"] = time.strftime('%Y-%m-%d %H:%M:%S')
        elif err:
            _SYNC_STATS["last_error"] = err

    _SYNC_EXECUTOR.submit(_bg_save_report)
    return report_dict


def get_sync_status():
    """معلومات حالة المزامنة والكاش لخدمة الفحص والمراقبة"""
    with _SAFETY_CACHE_LOCK:
        cached_reports_count = len(_load_json_file(LOCAL_SAFETY_CACHE_FILE, {}))
    with _LINKS_CACHE_LOCK:
        cached_links_count = len(_read_local_links_file())

    return {
        "success": True,
        "online": _SYNC_STATS["is_online"],
        "firestore_live": _LINKS_STATUS["firestore_live"],
        "firestore_error": _LINKS_STATUS["firestore_error"],
        "cached_reports": cached_reports_count,
        "cached_links": cached_links_count,
        "pg_links": _LINKS_STATUS["pg_count"],
        "synced_reports": _SYNC_STATS["total_synced_reports"],
        "synced_links": _SYNC_STATS["total_synced_links"],
        "last_sync_time": _SYNC_STATS["last_sync_time"],
        "last_error": _SYNC_STATS["last_error"]
    }


def save_verification_code_to_firestore(phone, code, raw_text=""):
    """حفظ كود التحقق في Firestore لمزامنته سحابياً ولحظياً عبر الأجهزة"""
    if not code:
        return
    def _bg_save():
        clean_phone = re.sub(r'[^0-9]', '', str(phone or 'latest')) or 'latest'
        payload = {
            "phone": str(phone or 'latest'),
            "code": str(code or '').strip(),
            "raw_text": str(raw_text or '')[:300],
            "updated_at": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        }
        ok, _ = _firestore_rest_patch('telegram_verification_codes', clean_phone, payload, timeout=3.0)
        if not ok and NODE_FIREBASE_INSTALLED:
            _run_node_bridge(['save_verification_code', str(phone or ''), str(code or '').strip(), str(raw_text or '')], timeout=8)

    _SYNC_EXECUTOR.submit(_bg_save)
