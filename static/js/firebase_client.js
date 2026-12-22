import { initializeApp, getApps, getApp } from 'https://www.gstatic.com/firebasejs/11.4.0/firebase-app.js';
import {
  getAuth,
  GoogleAuthProvider,
  onAuthStateChanged,
  signInWithPopup,
  signOut,
} from 'https://www.gstatic.com/firebasejs/11.4.0/firebase-auth.js';
import {
  getFirestore,
  collection,
  doc,
  getDoc,
  getDocFromServer,
  getDocs,
  setDoc,
  query,
  where,
  limit,
  serverTimestamp,
} from 'https://www.gstatic.com/firebasejs/11.4.0/firebase-firestore.js';

// Embedded fallback matching firebase-applet-config.json (public browser config only)
const FALLBACK_FIREBASE_CONFIG = {
  projectId: 'ai-studio-applet-webapp-6ca05',
  appId: '1:831479486818:web:2d4852c27e59c1687af43b',
  apiKey: 'AIzaSyBS8tkvOHguwZbOJbExqcVzXy9WKCptJWg',
  authDomain: 'ai-studio-applet-webapp-6ca05.firebaseapp.com',
  firestoreDatabaseId: 'ai-studio-abumalkservices-146ed89f-4b12-47be-a435-d0940e796236',
  storageBucket: 'ai-studio-applet-webapp-6ca05.firebasestorage.app',
  messagingSenderId: '831479486818',
  measurementId: '',
  oAuthClientId: '831479486818-m28p2k55vs5rlp3p3o5lcbc5vot37b8q.apps.googleusercontent.com',
  recaptchaSiteKey: '',
};

const OperationType = {
  CREATE: 'create',
  UPDATE: 'update',
  DELETE: 'delete',
  LIST: 'list',
  GET: 'get',
  WRITE: 'write',
};

let firebaseApp = null;
let auth = null;
let db = null;
let googleProvider = null;
let currentUser = null;
let authReady = false;
let initPromise = null;

function handleFirestoreError(error, operationType, path) {
  const errInfo = {
    error: error instanceof Error ? error.message : String(error),
    authInfo: {
      userId: auth?.currentUser?.uid || null,
      email: auth?.currentUser?.email || null,
      emailVerified: auth?.currentUser?.emailVerified ?? null,
      isAnonymous: auth?.currentUser?.isAnonymous ?? null,
      tenantId: auth?.currentUser?.tenantId || null,
      providerInfo: (auth?.currentUser?.providerData || []).map((provider) => ({
        providerId: provider.providerId,
        email: provider.email,
      })),
    },
    operationType,
    path,
  };
  console.error('Firestore Error: ', JSON.stringify(errInfo));
  throw new Error(JSON.stringify(errInfo));
}

async function loadFirebaseConfig() {
  try {
    const resp = await fetch('/firebase-applet-config.json', { cache: 'no-store' });
    if (resp.ok) {
      const cfg = await resp.json();
      if (cfg && cfg.projectId) {
        return { ...FALLBACK_FIREBASE_CONFIG, ...cfg };
      }
    }
  } catch (_) {}
  return FALLBACK_FIREBASE_CONFIG;
}

async function testConnection() {
  if (!db) return;
  try {
    await getDocFromServer(doc(db, 'test', 'connection'));
  } catch (error) {
    if (error instanceof Error && error.message.includes('the client is offline')) {
      console.error('Please check your Firebase configuration.');
    }
  }
}

function updateCloudBadges(user) {
  const badges = document.querySelectorAll('.saved-phones-cloud-badge');
  badges.forEach((badge) => {
    if (user) {
      badge.className = 'badge bg-success-subtle text-success border border-success-subtle saved-phones-cloud-badge';
      badge.style.cursor = 'pointer';
      badge.title = `متصل بـ Firestore (${user.email || 'حساب موثّق'}) — اضغط لإعادة المزامنة`;
      badge.innerHTML = '<i class="fas fa-cloud-check me-1"></i>Firestore متصل';
    } else {
      badge.className = 'badge bg-light text-primary border saved-phones-cloud-badge';
      badge.style.cursor = 'pointer';
      badge.title = 'اضغط لتسجيل الدخول بحساب Google وتفعيل المزامنة السحابية الآمنة في Firestore';
      badge.innerHTML = '<i class="fas fa-cloud me-1"></i>مزامنة Firestore';
    }
  });
}

async function ensureInit() {
  if (initPromise) return initPromise;
  initPromise = (async () => {
    const cfg = await loadFirebaseConfig();
    firebaseApp = getApps().length ? getApp() : initializeApp(cfg);
    // CRITICAL: Always pass explicit firestoreDatabaseId
    db = getFirestore(firebaseApp, cfg.firestoreDatabaseId);
    auth = getAuth(firebaseApp);
    googleProvider = new GoogleAuthProvider();

    await new Promise((resolve) => {
      let resolved = false;
      onAuthStateChanged(auth, async (user) => {
        currentUser = user || null;
        authReady = true;
        updateCloudBadges(currentUser);
        if (currentUser) {
          testConnection();
          try {
            await syncPhonesWithCloud();
          } catch (_) {}
          if (typeof window.loadSavedPhones === 'function') {
            window.loadSavedPhones();
          }
        }
        if (!resolved) {
          resolved = true;
          resolve();
        }
      });
    });
  })();
  return initPromise;
}

async function getIdToken() {
  await ensureInit();
  if (!auth?.currentUser) return '';
  try {
    return await auth.currentUser.getIdToken();
  } catch (_) {
    return '';
  }
}

async function signInWithGoogle() {
  await ensureInit();
  const result = await signInWithPopup(auth, googleProvider);
  currentUser = result.user;
  updateCloudBadges(currentUser);
  await syncPhonesWithCloud();
  if (typeof window.loadSavedPhones === 'function') {
    await window.loadSavedPhones();
  }
  return result.user;
}

async function signOutCloud() {
  await ensureInit();
  await signOut(auth);
  currentUser = null;
  updateCloudBadges(null);
}

async function loadCloudPhones() {
  await ensureInit();
  const uid = auth?.currentUser?.uid;
  if (!uid) return [];
  const path = 'saved_phone_numbers';
  try {
    const isBootstrappedAdmin = (auth.currentUser.emailVerified && auth.currentUser.email === 'anwerfoud80@gmail.com');
    const q = isBootstrappedAdmin
      ? query(collection(db, path), limit(100))
      : query(collection(db, path), where('ownerId', '==', uid), limit(100));
    const snap = await getDocs(q);
    return snap.docs.map((d) => ({ id: d.id, ...d.data() }));
  } catch (error) {
    handleFirestoreError(error, OperationType.LIST, path);
  }
}

async function syncPhonesWithCloud() {
  await ensureInit();
  const uid = auth?.currentUser?.uid;
  if (!uid || !auth?.currentUser?.emailVerified) return;

  const token = await getIdToken();
  const resp = await fetch('/api/saved_phone_numbers', {
    cache: 'no-store',
    credentials: 'same-origin',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!resp.ok) return;
  const payload = await resp.json();
  const localPhones = Array.isArray(payload?.phones) ? payload.phones : [];

  for (const item of localPhones) {
    const rawPhone = String(item?.phone_number || '').trim();
    const docId = rawPhone.replace(/[^0-9]/g, '');
    if (!docId || !rawPhone) continue;

    const ref = doc(db, 'saved_phone_numbers', docId);
    const displayName = String(item.account_name || item.label || '').trim().slice(0, 120);
    const nowIso = new Date().toISOString();

    try {
      const snap = await getDoc(ref);
      const baseData = {
        phone_number: rawPhone.slice(0, 32),
        account_name: displayName,
        label: displayName,
        is_default: Boolean(item.is_default),
        has_saved_2fa: Boolean(item.has_saved_2fa),
        added_at: String(item.added_at || nowIso).slice(0, 40),
        updated_at: String(item.updated_at || nowIso).slice(0, 40),
        two_factor_updated_at: String(item.two_factor_updated_at || '').slice(0, 40),
        ownerId: snap.exists() ? (snap.data()?.ownerId || uid) : uid,
        updatedAt: serverTimestamp(),
      };
      if (!snap.exists()) {
        baseData.createdAt = serverTimestamp();
        await setDoc(ref, baseData);
      } else {
        const existingData = snap.data() || {};
        const exName = String(existingData.account_name || existingData.label || '').trim();
        // فقط اكتب عند وجود تغيير فعلي لتفادي استهلاك الحصة
        if (
          exName !== displayName ||
          Boolean(existingData.has_saved_2fa) !== Boolean(item.has_saved_2fa)
        ) {
          await setDoc(ref, { ...existingData, ...baseData, createdAt: existingData.createdAt }, { merge: true });
        }
      }
    } catch (error) {
      handleFirestoreError(error, OperationType.WRITE, `saved_phone_numbers/${docId}`);
    }
  }
}

window.firebaseCloudSync = {
  init: ensureInit,
  signIn: signInWithGoogle,
  signOut: signOutCloud,
  getIdToken,
  getUser: () => currentUser,
  isReady: () => authReady,
  isConnected: () => Boolean(currentUser),
  loadCloudPhones,
  syncPhonesWithCloud,
  handleCloudBadgeClick: async () => {
    try {
      if (!currentUser) {
        await signInWithGoogle();
      } else {
        await syncPhonesWithCloud();
        if (typeof window.loadSavedPhones === 'function') {
          await window.loadSavedPhones();
        }
      }
    } catch (e) {
      console.warn('Firestore cloud sync interaction:', e?.message || e);
    }
  },
};

if (typeof window !== 'undefined') {
  ensureInit().catch((e) => console.warn('Firebase init notice:', e?.message || e));
}
