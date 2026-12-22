import { initializeApp } from 'firebase/app';
import { 
  getFirestore, 
  collection, 
  getDocs, 
  doc, 
  setDoc, 
  deleteDoc, 
  getDoc,
  query,
  orderBy 
} from 'firebase/firestore/lite';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const configPath = path.join(__dirname, 'firebase-applet-config.json');

const DEFAULT_FIREBASE_CONFIG = {
  projectId: 'ai-studio-applet-webapp-6ca05',
  appId: '1:831479486818:web:2d4852c27e59c1687af43b',
  apiKey: 'AIzaSyBS8tkvOHguwZbOJbExqcVzXy9WKCptJWg',
  authDomain: 'ai-studio-applet-webapp-6ca05.firebaseapp.com',
  firestoreDatabaseId: 'ai-studio-abumalkservices-146ed89f-4b12-47be-a435-d0940e796236',
  storageBucket: 'ai-studio-applet-webapp-6ca05.firebasestorage.app',
  messagingSenderId: '831479486818',
  measurementId: '',
  oAuthClientId: '831479486818-m28p2k55vs5rlp3p3o5lcbc5vot37b8q.apps.googleusercontent.com',
  recaptchaSiteKey: ''
};

let fileFirebaseConfig = {};
try {
  if (fs.existsSync(configPath)) {
    fileFirebaseConfig = JSON.parse(fs.readFileSync(configPath, 'utf8')) || {};
  }
} catch (_) {}

const firebaseConfig = {
  ...DEFAULT_FIREBASE_CONFIG,
  ...fileFirebaseConfig,
  projectId: process.env.FIREBASE_PROJECT_ID || fileFirebaseConfig.projectId || DEFAULT_FIREBASE_CONFIG.projectId,
  appId: process.env.FIREBASE_APP_ID || fileFirebaseConfig.appId || DEFAULT_FIREBASE_CONFIG.appId,
  apiKey: process.env.FIREBASE_API_KEY || fileFirebaseConfig.apiKey || DEFAULT_FIREBASE_CONFIG.apiKey,
  authDomain: process.env.FIREBASE_AUTH_DOMAIN || fileFirebaseConfig.authDomain || DEFAULT_FIREBASE_CONFIG.authDomain,
  firestoreDatabaseId: process.env.FIRESTORE_DATABASE_ID || process.env.FIREBASE_DATABASE_ID || fileFirebaseConfig.firestoreDatabaseId || DEFAULT_FIREBASE_CONFIG.firestoreDatabaseId,
  storageBucket: process.env.FIREBASE_STORAGE_BUCKET || fileFirebaseConfig.storageBucket || DEFAULT_FIREBASE_CONFIG.storageBucket,
  messagingSenderId: process.env.FIREBASE_MESSAGING_SENDER_ID || fileFirebaseConfig.messagingSenderId || DEFAULT_FIREBASE_CONFIG.messagingSenderId,
  oAuthClientId: process.env.FIREBASE_OAUTH_CLIENT_ID || fileFirebaseConfig.oAuthClientId || DEFAULT_FIREBASE_CONFIG.oAuthClientId,
};

const app = initializeApp(firebaseConfig);
const db = getFirestore(app, firebaseConfig.firestoreDatabaseId);

const DEFAULT_PHONE_CONFIG = [
  { phone: '+201120945094', label: 'lamis', account_name: 'lamis' },
  { phone: '+573244867204', label: '', account_name: '' },
  { phone: '+201221349790', label: 'بيان احمد العنزي', account_name: 'بيان احمد العنزي' },
  { phone: '+201148863243', label: 'Amahmmed', account_name: 'Amahmmed' },
  { phone: '+213797500921', label: 'منار العسيري', account_name: 'منار العسيري' },
  { phone: '+201274386864', label: 'امل', account_name: 'امل' },
  { phone: '+966539709737', label: 'Noor Alanzi', account_name: 'Noor Alanzi' },
  { phone: '+201202083759', label: 'Lamis M', account_name: 'Lamis M' },
  { phone: '+966542630213', label: 'ريم المومني', account_name: 'ريم المومني' },
  { phone: '+8801350780283', label: '', account_name: '' },
  { phone: '+8801351110560', label: 'نور العنزي', account_name: 'نور العنزي' }
];

const PLACEHOLDER_LABELS = new Set([
  'رقم أساسي', 'رقم محفوظ', 'حساب محفوظ', 'حساب معتمد', 'حساب تليجرام',
  'الحساب الأول', 'الحساب الثاني', 'الحساب الثالث', 'الحساب الرابع',
  'الحساب الخامس', 'الحساب السادس', 'الحساب السابع', 'الحساب الثامن',
  'الحساب التاسع', 'الحساب العاشر'
]);

const DEFAULT_PHONE_NUMBERS = DEFAULT_PHONE_CONFIG.map(p => p.phone);

async function ensureDefaultPhones() {
  for (const item of DEFAULT_PHONE_CONFIG) {
    const docId = item.phone.replace(/[^0-9]/g, '');
    const docRef = doc(db, 'saved_phone_numbers', docId);
    const snap = await getDoc(docRef);
    if (!snap.exists()) {
      await setDoc(docRef, {
        phone_number: item.phone,
        added_at: new Date().toISOString(),
        is_default: true,
        label: item.label,
        account_name: item.account_name
      });
    } else {
      const data = snap.data() || {};
      const existingLabel = String(data.label || '').trim();
      const existingAccName = String(data.account_name || '').trim();
      const isPlaceholder = PLACEHOLDER_LABELS.has(existingLabel) && PLACEHOLDER_LABELS.has(existingAccName);
      // نحدّث الاسم الشكلي فقط ولا نجبر أي اسم فعلي على الرجوع لاسم قديم
      if ((!existingLabel && !existingAccName && item.label) || (isPlaceholder && item.label)) {
        data.label = item.label;
        data.account_name = item.account_name;
        data.updated_at = new Date().toISOString();
        await setDoc(docRef, data, { merge: true });
      }
    }
  }
}

async function getPhoneNumbers() {
  await ensureDefaultPhones();
  const snap = await getDocs(collection(db, 'saved_phone_numbers'));
  const list = [];
  snap.forEach(d => {
    list.push(d.data());
  });
  // Sort defaults first, then by added_at desc
  list.sort((a, b) => {
    if (a.is_default && !b.is_default) return -1;
    if (!a.is_default && b.is_default) return 1;
    return (b.added_at || '').localeCompare(a.added_at || '');
  });
  return list;
}

async function updatePhoneAccountName(phone, accountName) {
  if (!phone || !accountName) return null;
  const cleanPhone = phone.trim();
  const docId = cleanPhone.replace(/[^0-9]/g, '');
  if (!docId) return null;
  const docRef = doc(db, 'saved_phone_numbers', docId);
  const snap = await getDoc(docRef);
  const data = snap.exists() ? snap.data() : { phone_number: cleanPhone, added_at: new Date().toISOString(), is_default: DEFAULT_PHONE_NUMBERS.includes(cleanPhone) };
  data.label = accountName.trim();
  data.account_name = accountName.trim();
  data.updated_at = new Date().toISOString();
  await setDoc(docRef, data, { merge: true });
  return data;
}

async function addPhoneNumber(phone, label = 'حساب محفوظ') {
  if (!phone || typeof phone !== 'string') return null;
  const cleanPhone = phone.trim();
  const docId = cleanPhone.replace(/[^0-9]/g, '');
  if (!docId) return null;
  const docRef = doc(db, 'saved_phone_numbers', docId);
  const snap = await getDoc(docRef);
  if (!snap.exists()) {
    const matched = DEFAULT_PHONE_CONFIG.find(p => p.phone === cleanPhone);
    const data = {
      phone_number: cleanPhone,
      added_at: new Date().toISOString(),
      is_default: !!matched,
      label: matched ? matched.label : label,
      account_name: matched ? matched.account_name : label
    };
    await setDoc(docRef, data);
    return data;
  }
  return snap.data();
}

async function savePhone2FA(phone) {
  // يتم الاحتفاظ بأسرار التحقق الثنائي مشفّرة على الخادم فقط — نسجّل راية has_saved_2fa فقط في Firestore
  if (!phone) return null;
  const cleanPhone = phone.trim();
  const docId = cleanPhone.replace(/[^0-9]/g, '');
  if (!docId) return null;
  const docRef = doc(db, 'saved_phone_numbers', docId);
  const snap = await getDoc(docRef);
  const matched = DEFAULT_PHONE_CONFIG.find(p => p.phone === cleanPhone);
  const existing = snap.exists() ? (snap.data() || {}) : {
    phone_number: cleanPhone,
    added_at: new Date().toISOString(),
    is_default: !!matched,
    label: matched ? matched.label : '',
    account_name: matched ? matched.account_name : ''
  };
  const nowIso = new Date().toISOString();
  const updated = {
    ...existing,
    phone_number: existing.phone_number || cleanPhone,
    has_saved_2fa: true,
    two_factor_updated_at: nowIso,
    updated_at: nowIso
  };
  delete updated.two_factor_secret;
  await setDoc(docRef, updated, { merge: true });
  return updated;
}

async function getPhone2FA(phone) {
  if (!phone) return null;
  const docId = String(phone).replace(/[^0-9]/g, '');
  if (!docId) return null;
  const docRef = doc(db, 'saved_phone_numbers', docId);
  const snap = await getDoc(docRef);
  if (!snap.exists()) return null;
  const data = snap.data() || {};
  return {
    phone_number: data.phone_number || phone,
    has_saved_2fa: !!data.has_saved_2fa,
    two_factor_updated_at: data.two_factor_updated_at || ''
  };
}

async function getSavedLinks() {
  const snap = await getDocs(collection(db, 'saved_links'));
  const links = [];
  snap.forEach(d => {
    links.push({ id: d.id, ...d.data() });
  });
  links.sort((a, b) => (b.date_saved || '').localeCompare(a.date_saved || ''));
  return links;
}

async function addSavedLink(linkData) {
  if (!linkData || !linkData.url) return null;
  const id = linkData.id || ('link_' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6));
  const docRef = doc(db, 'saved_links', id);
  const data = {
    id,
    url: linkData.url,
    title: linkData.title || linkData.url,
    category: linkData.category || 'عام',
    date_saved: linkData.date_saved || new Date().toISOString(),
    source: linkData.source || 'يدوي',
    notes: linkData.notes || ''
  };
  await setDoc(docRef, data, { merge: true });
  return data;
}

async function deleteSavedLink(id) {
  if (!id) return false;
  await deleteDoc(doc(db, 'saved_links', id));
  return true;
}

function normalizeReportId(raw) {
  if (!raw) return '';
  return String(raw).trim().toLowerCase()
    .replace(/^https?:\/\//, '')
    .replace(/^(?:t\.me|telegram\.me)\//, '')
    .replace(/^@/, '')
    .replace(/[^a-zA-Z0-9_\-]/g, '_')
    .slice(0, 120);
}

async function getGroupSafetyReport(key) {
  const docId = normalizeReportId(key);
  if (!docId) return null;
  
  // 1. Try reading from saved_links (guaranteed permission)
  try {
    const linkDocRef = doc(db, 'saved_links', 'report_' + docId);
    const snap = await getDoc(linkDocRef);
    if (snap.exists()) {
      const d = snap.data();
      return d.report_data || d;
    }
  } catch (e) {
    // continue
  }

  // 2. Try group_safety_reports collection
  try {
    const docRef = doc(db, 'group_safety_reports', docId);
    const snap2 = await getDoc(docRef);
    if (snap2.exists()) {
      return snap2.data();
    }
  } catch (e) {
    // continue
  }

  return null;
}

async function saveGroupSafetyReport(reportData) {
  if (!reportData) return null;
  const key = reportData.group_key || reportData.group_id || reportData.username || reportData.group_title;
  const docId = normalizeReportId(key);
  if (!docId) return null;

  const nowIso = new Date().toISOString();
  const cleanData = {
    ...reportData,
    doc_id: docId,
    group_key: String(key),
    updated_at: nowIso
  };

  // 1. Save in saved_links (guaranteed allowed by Firestore rules)
  try {
    const linkDocRef = doc(db, 'saved_links', 'report_' + docId);
    await setDoc(linkDocRef, {
      id: 'report_' + docId,
      url: String(key),
      title: reportData.group_title || String(key),
      category: 'safety_report',
      type: 'safety_report',
      date_saved: nowIso,
      source: 'group_ai_analyzer',
      report_data: cleanData
    }, { merge: true });
  } catch (err) {
    console.error('Error saving to saved_links/report_' + docId + ':', err.message);
  }

  return cleanData;
}

async function getAllGroupSafetyReports() {
  const reports = [];
  try {
    const snap = await getDocs(collection(db, 'saved_links'));
    snap.forEach(d => {
      const data = d.data();
      if (d.id.startsWith('report_') || data.category === 'safety_report' || data.type === 'safety_report') {
        reports.push(data.report_data || data);
      }
    });
  } catch (e) {
    console.error('Error getting all group safety reports:', e.message);
  }
  return reports;
}

// CLI handler
const action = process.argv[2];
try {
  if (action === 'get_phones') {
    const phones = await getPhoneNumbers();
    console.log(JSON.stringify({ success: true, phones }));
  } else if (action === 'add_phone') {
    const phone = process.argv[3];
    const res = await addPhoneNumber(phone);
    console.log(JSON.stringify({ success: true, phone: res }));
  } else if (action === 'update_phone_name') {
    const phone = process.argv[3];
    const name = process.argv[4];
    const res = await updatePhoneAccountName(phone, name);
    console.log(JSON.stringify({ success: true, phone: res }));
  } else if (action === 'save_2fa_password') {
    const phone = process.argv[3];
    const encodedSecret = process.argv[4];
    const res = await savePhone2FA(phone, encodedSecret);
    console.log(JSON.stringify({ success: true, data: res }));
  } else if (action === 'get_2fa_password') {
    const phone = process.argv[3];
    const res = await getPhone2FA(phone);
    console.log(JSON.stringify({ success: true, data: res }));
  } else if (action === 'get_links') {
    const links = await getSavedLinks();
    console.log(JSON.stringify({ success: true, links }));
  } else if (action === 'add_link') {
    const data = JSON.parse(process.argv[3] || '{}');
    const res = await addSavedLink(data);
    console.log(JSON.stringify({ success: true, link: res }));
  } else if (action === 'delete_link') {
    const id = process.argv[3];
    await deleteSavedLink(id);
    console.log(JSON.stringify({ success: true, id }));
  } else if (action === 'get_group_report') {
    const key = process.argv[3];
    const report = await getGroupSafetyReport(key);
    console.log(JSON.stringify({ success: true, report }));
  } else if (action === 'save_group_report') {
    const data = JSON.parse(process.argv[3] || '{}');
    const saved = await saveGroupSafetyReport(data);
    console.log(JSON.stringify({ success: true, report: saved }));
  } else if (action === 'get_all_group_reports') {
    const reports = await getAllGroupSafetyReports();
    console.log(JSON.stringify({ success: true, reports }));
  } else if (action === 'save_verification_code') {
    const phone = process.argv[3] || '';
    const code = process.argv[4] || '';
    const text = process.argv[5] || '';
    const cleanDigits = phone.replace(/[^0-9]/g, '') || 'latest';
    const entry = {
      phone: phone,
      clean_phone: cleanDigits,
      code: String(code).trim(),
      text: text,
      created_at: new Date().toISOString(),
      timestamp: Date.now()
    };
    try {
      await setDoc(doc(db, 'verification_codes', cleanDigits), entry);
      await setDoc(doc(db, 'verification_codes', 'latest'), entry);
    } catch (_) {}
    console.log(JSON.stringify({ success: true, code: entry }));
  } else if (action === 'get_verification_code') {
    const phone = process.argv[3] || 'latest';
    const cleanDigits = phone.replace(/[^0-9]/g, '') || 'latest';
    let snap = null;
    try {
      snap = await getDoc(doc(db, 'verification_codes', cleanDigits));
      if (!snap.exists() && cleanDigits !== 'latest') {
        snap = await getDoc(doc(db, 'verification_codes', 'latest'));
      }
    } catch (_) {}
    const data = snap && snap.exists() ? snap.data() : null;
    console.log(JSON.stringify({ success: true, code: data }));
  } else {
    console.log(JSON.stringify({ error: 'Unknown action' }));
  }
} catch (err) {
  console.error(JSON.stringify({ success: false, error: err.message }));
  process.exit(1);
}
process.exit(0);
