/* ============================================================================
 * ai_doc_analyzer.js — المستكشف والمحلل الذكي للمستندات والصور (RAG + Vision + SSE)
 * ============================================================================ */

const AI_DOCS_API = '/api/ai_docs';
const MAX_WORDS_PER_FILE = 100000;

let allDocuments = [];
let selectedDocIds = new Set();
let chatHistory = [];
let isStreamingChat = false;
let isRestoringDocs = false;

// ── نسخ احتياطي محلي (IndexedDB) لاستعادة الملفات تلقائياً عند إعادة تشغيل الخادم السحابي ──
const IDB_NAME = 'ai_doc_analyzer_backup_v1';
const IDB_STORE = 'docs';
const MAX_CACHE_FILE_BYTES = 15 * 1024 * 1024; // 15MB للملف الواحد

function openBackupDB() {
    return new Promise((resolve, reject) => {
        if (!('indexedDB' in window)) return reject(new Error('IndexedDB unavailable'));
        const req = indexedDB.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {
            const db = req.result;
            if (!db.objectStoreNames.contains(IDB_STORE)) {
                db.createObjectStore(IDB_STORE, { keyPath: 'name' });
            }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
    });
}

async function cacheFileEntry(file, docId = '') {
    if (!file || !file.name || file.size > MAX_CACHE_FILE_BYTES) return;
    try {
        const db = await openBackupDB();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(IDB_STORE, 'readwrite');
            tx.objectStore(IDB_STORE).put({
                name: file.name,
                kind: 'file',
                docId,
                mimeType: file.type || 'application/octet-stream',
                blob: file,
                savedAt: Date.now(),
            });
            tx.oncomplete = resolve;
            tx.onerror = () => reject(tx.error);
        });
        db.close();
    } catch (_) {}
}

async function cachePasteEntry(name, text, docId = '') {
    if (!name || !text) return;
    try {
        const db = await openBackupDB();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(IDB_STORE, 'readwrite');
            tx.objectStore(IDB_STORE).put({
                name,
                kind: 'paste',
                docId,
                text,
                savedAt: Date.now(),
            });
            tx.oncomplete = resolve;
            tx.onerror = () => reject(tx.error);
        });
        db.close();
    } catch (_) {}
}

async function getCachedEntries() {
    try {
        const db = await openBackupDB();
        const items = await new Promise((resolve, reject) => {
            const tx = db.transaction(IDB_STORE, 'readonly');
            const req = tx.objectStore(IDB_STORE).getAll();
            req.onsuccess = () => resolve(req.result || []);
            req.onerror = () => reject(req.error);
        });
        db.close();
        return items;
    } catch (_) {
        return [];
    }
}

async function removeCachedEntryByName(name) {
    if (!name) return;
    try {
        const db = await openBackupDB();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(IDB_STORE, 'readwrite');
            tx.objectStore(IDB_STORE).delete(name);
            tx.oncomplete = resolve;
            tx.onerror = () => reject(tx.error);
        });
        db.close();
    } catch (_) {}
}

async function clearLocalDocCache() {
    try {
        const db = await openBackupDB();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(IDB_STORE, 'readwrite');
            tx.objectStore(IDB_STORE).clear();
            tx.oncomplete = resolve;
            tx.onerror = () => reject(tx.error);
        });
        db.close();
    } catch (_) {}
}

async function restoreMissingDocsToServer() {
    if (isRestoringDocs) return 0;
    const cached = await getCachedEntries();
    if (!cached.length) return 0;

    isRestoringDocs = true;
    let restoredCount = 0;
    try {
        const filesToRestore = cached.filter(e => e.kind === 'file' && e.blob);
        if (filesToRestore.length > 0) {
            const fd = new FormData();
            filesToRestore.forEach(e => {
                const f = new File([e.blob], e.name, { type: e.mimeType || e.blob.type || 'application/octet-stream' });
                fd.append('files', f);
            });
            const res = await fetch(`${AI_DOCS_API}/upload/stream`, { method: 'POST', body: fd });
            if (res.ok && res.body) {
                await readSSE(res, ev => {
                    if (ev.type === 'done' && Array.isArray(ev.documents)) {
                        restoredCount += ev.documents.length;
                    }
                });
            }
        }
        const pastesToRestore = cached.filter(e => e.kind === 'paste' && e.text);
        for (const p of pastesToRestore) {
            const res = await fetch(`${AI_DOCS_API}/paste/stream`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: p.name, text: p.text }),
            });
            if (res.ok && res.body) {
                await readSSE(res, ev => {
                    if (ev.type === 'done' && ev.document) restoredCount += 1;
                });
            }
        }
        if (restoredCount > 0) {
            showToast(`🔄 تمت استعادة <b>${restoredCount}</b> ملف تلقائياً بعد إعادة تشغيل الخادم.`, 'info', 4500);
        }
    } catch (_) {
    } finally {
        isRestoringDocs = false;
    }
    return restoredCount;
}

// ── التبويبات ──
function switchTab(tabName) {
    document.querySelectorAll('.analyzer-tab').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.tab === tabName);
    });
    document.querySelectorAll('.analyzer-panel').forEach(panel => {
        panel.classList.toggle('active', panel.id === `panel-${tabName}`);
    });
    if (tabName === 'status') {
        loadStatus();
        loadAgentCapabilities();
    }
    if (tabName === 'links' || tabName === 'files') {
        loadAgentOutputs();
    }
    if (tabName === 'chat') {
        loadSessionData(false);
        scrollChatToBottom();
    }
}

document.querySelectorAll('.analyzer-tab').forEach(btn => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
});

// ── نظام Toast Notifications ──
function ensureToastContainer() {
    let c = document.getElementById('toast-container');
    if (!c) {
        c = document.createElement('div');
        c.id = 'toast-container';
        c.className = 'toast-container';
        document.body.appendChild(c);
    }
    return c;
}

function showToast(html, type = 'info', duration = 5000) {
    const container = ensureToastContainer();
    const toast = document.createElement('div');
    toast.className = `ai-toast toast-${type}`;
    toast.innerHTML = html;
    container.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add('toast-in'));
    if (duration > 0) {
        setTimeout(() => removeToast(toast), duration);
    }
    return toast;
}

function removeToast(toast) {
    if (!toast) return;
    toast.classList.remove('toast-in');
    toast.classList.add('toast-out');
    setTimeout(() => toast.remove(), 320);
}

function createProgressToast(title) {
    const container = ensureToastContainer();
    const toast = document.createElement('div');
    toast.className = 'ai-toast toast-progress toast-in';
    toast.innerHTML = `
        <div class="progress-header">
            <span class="progress-title">${escapeHtml(title)}</span>
            <span class="progress-percent">0%</span>
        </div>
        <div class="progress-bar-wrap">
            <div class="progress-bar-fill" style="width:0%"></div>
        </div>
        <div class="progress-detail">جاري التحضير...</div>
    `;
    container.appendChild(toast);
    let closed = false;
    return {
        el: toast,
        update(newTitle, percent, detail) {
            if (closed) return;
            const safePct = Math.max(0, Math.min(100, Math.round(percent)));
            toast.querySelector('.progress-title').textContent = newTitle;
            toast.querySelector('.progress-percent').textContent = `${safePct}%`;
            toast.querySelector('.progress-bar-fill').style.width = `${safePct}%`;
            toast.querySelector('.progress-detail').textContent = detail || '';
        },
        finish(successHtml, onAfter) {
            closed = true;
            toast.classList.remove('toast-progress');
            toast.classList.add('toast-success');
            toast.innerHTML = successHtml;
            if (typeof onAfter === 'function') onAfter(toast);
            setTimeout(() => removeToast(toast), 6500);
        },
        fail(errorHtml) {
            closed = true;
            toast.classList.remove('toast-progress');
            toast.classList.add('toast-error');
            toast.innerHTML = errorHtml;
            setTimeout(() => removeToast(toast), 7500);
        }
    };
}

// ── قارئ SSE (يدعم UTF-8 بالكامل) ──
async function readSSE(response, onEvent) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        const events = buffer.split('\n\n');
        buffer = events.pop() || '';
        for (const evt of events) {
            const dataLine = evt.split('\n').find(l => l.startsWith('data:'));
            if (!dataLine) continue;
            try {
                const parsed = JSON.parse(dataLine.slice(5).trim());
                onEvent(parsed);
            } catch (_) {
                // skip malformed chunk
            }
        }
    }
    if (buffer.trim()) {
        const dataLine = buffer.split('\n').find(l => l.startsWith('data:'));
        if (dataLine) {
            try {
                onEvent(JSON.parse(dataLine.slice(5).trim()));
            } catch (_) {}
        }
    }
}

// ── أدوات مساعدة آمنة ──
function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str).replace(/[&<>'"]/g, tag => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        "'": '&#39;',
        '"': '&quot;'
    }[tag] || tag));
}

function formatSize(bytes) {
    if (!bytes || bytes <= 0) return '0 B';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1048576).toFixed(2)} MB`;
}

function setInlineStatus(elId, html, kind = 'info') {
    const el = document.getElementById(elId);
    if (!el) return;
    if (!html) {
        el.innerHTML = '';
        el.className = 'inline-status-msg';
        return;
    }
    el.innerHTML = html;
    el.className = `inline-status-msg is-${kind}`;
}

function formatMarkdown(rawText) {
    if (!rawText) return '';
    // حماية الأكواد متعددة الأسطر أولاً
    const codeBlocks = [];
    let text = String(rawText).replace(/```([\s\S]*?)```/g, (_, code) => {
        const idx = codeBlocks.length;
        codeBlocks.push(`<pre><code>${escapeHtml(code.replace(/^\n+|\n+$/g, ''))}</code></pre>`);
        return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    text = escapeHtml(text);

    // تحويل جداول Markdown إلى جداول HTML منظمة
    const lines = text.split('\n');
    const outLines = [];
    let i = 0;
    while (i < lines.length) {
        const line = lines[i];
        const next = lines[i + 1] || '';
        if (line.includes('|') && /^\s*\|?\s*[:\-]+\s*(\|\s*[:\-]+\s*)+\|?\s*$/.test(next)) {
            const parseRow = rowStr => rowStr.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map(c => c.trim());
            const headers = parseRow(line);
            let tableHtml = '<div class="table-wrap"><table><thead><tr>';
            headers.forEach(h => { tableHtml += `<th>${h}</th>`; });
            tableHtml += '</tr></thead><tbody>';
            i += 2;
            while (i < lines.length && lines[i].includes('|') && lines[i].trim() !== '') {
                const cells = parseRow(lines[i]);
                tableHtml += '<tr>';
                cells.forEach(c => { tableHtml += `<td>${c}</td>`; });
                tableHtml += '</tr>';
                i++;
            }
            tableHtml += '</tbody></table></div>';
            outLines.push(tableHtml);
            continue;
        }
        outLines.push(line);
        i++;
    }

    let html = outLines.join('\n');
    html = html.replace(/^### (.*)$/gm, '<h6>$1</h6>');
    html = html.replace(/^## (.*)$/gm, '<h5>$1</h5>');
    html = html.replace(/^# (.*)$/gm, '<h4>$1</h4>');
    html = html.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    html = html.replace(/\n/g, '<br>');
    html = html.replace(/<\/div><br>/g, '</div>');
    html = html.replace(/<\/h([456])><br>/g, '</h$1>');

    codeBlocks.forEach((blk, idx) => {
        html = html.replace(`\u0000CODEBLOCK_${idx}\u0000`, blk);
    });
    return html;
}

// ── 1. رفع الملفات والصور (SSE Progress) ──
const dropzone = document.getElementById('dropzoneBox');
const fileInput = document.getElementById('fileInput');

['dragenter', 'dragover'].forEach(evtName => {
    dropzone.addEventListener(evtName, e => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.add('dragover');
    });
});
['dragleave', 'drop'].forEach(evtName => {
    dropzone.addEventListener(evtName, e => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.remove('dragover');
    });
});
dropzone.addEventListener('drop', e => {
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        handleFileUpload(Array.from(e.dataTransfer.files));
    }
});
fileInput.addEventListener('change', e => {
    if (e.target.files && e.target.files.length > 0) {
        handleFileUpload(Array.from(e.target.files));
        e.target.value = '';
    }
});

async function handleFileUpload(files) {
    if (!files.length) return;
    const formData = new FormData();
    files.forEach(f => formData.append('files', f));

    const pContainer = document.getElementById('uploadProgressContainer');
    const pBar = document.getElementById('uploadProgressBar');
    const pText = document.getElementById('uploadProgressText');
    const pPercent = document.getElementById('uploadProgressPercent');

    const updateInlineBar = (pct, label) => {
        pContainer.style.display = 'block';
        const safe = Math.max(0, Math.min(100, Math.round(pct)));
        pBar.style.width = `${safe}%`;
        pPercent.textContent = `${safe}%`;
        pText.textContent = label;
    };

    updateInlineBar(5, `جاري رفع ${files.length} ملف...`);
    setInlineStatus('uploadInlineStatus', '⏳ جاري رفع الملفات وتجهيزها للذكاء الاصطناعي...', 'info');
    const progress = createProgressToast(`⏳ جاري رفع ${files.length} ملف...`);

    try {
        const res = await fetch(`${AI_DOCS_API}/upload/stream`, {
            method: 'POST',
            body: formData
        });

        if (!res.ok || !res.body) {
            const err = await res.json().catch(() => ({ error: 'فشل الاتصال بالخادم' }));
            const msg = `❌ ${escapeHtml(err.error || 'خطأ غير معروف')}`;
            pContainer.style.display = 'none';
            setInlineStatus('uploadInlineStatus', msg, 'error');
            progress.fail(msg);
            return;
        }

        let totalFiles = files.length;
        let streamError = null;
        const accepted = [];
        const rejected = [];

        await readSSE(res, data => {
            switch (data.type) {
                case 'start':
                    totalFiles = data.totalFiles || files.length;
                    progress.update(`⏳ معالجة ${totalFiles} ملف...`, 5, '');
                    updateInlineBar(5, `معالجة ${totalFiles} ملف...`);
                    break;
                case 'file-start': {
                    const base = ((data.fileIndex - 1) / totalFiles) * 100;
                    progress.update(`📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`, base, 'جاري البدء...');
                    updateInlineBar(base, `بدء معالجة: ${data.file}`);
                    break;
                }
                case 'stage': {
                    const base = ((data.fileIndex - 1) / totalFiles) * 100;
                    const weight = 100 / totalFiles;
                    if (data.stage === 'extracting') {
                        progress.update(`📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`, base + weight * 0.12, '🔍 استخراج المحتوى...');
                        updateInlineBar(base + weight * 0.12, `🔍 استخراج النص من ${data.file}...`);
                    } else if (data.stage === 'saving_image') {
                        progress.update(`🖼️ ${data.fileIndex}/${data.totalFiles}: ${data.file}`, base + weight * 0.65, '👁️ حفظ الصورة للتحليل البصري...');
                        updateInlineBar(base + weight * 0.65, `👁️ تجهيز الصورة للرؤية البصرية...`);
                    } else if (data.stage === 'chunking') {
                        progress.update(`📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`, base + weight * 0.24, `✂️ تقطيع إلى ${data.chunkCount} مقطع`);
                        updateInlineBar(base + weight * 0.24, `✂️ تقطيع إلى ${data.chunkCount} مقطع`);
                    } else if (data.stage === 'embedding') {
                        progress.update(`📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`, base + weight * 0.32, `🧠 توليد Embeddings (0/${data.total})`);
                        updateInlineBar(base + weight * 0.32, `🧠 توليد Embeddings (0/${data.total})`);
                    }
                    break;
                }
                case 'embed-progress': {
                    const base = ((data.fileIndex - 1) / totalFiles) * 100;
                    const weight = 100 / totalFiles;
                    const p = base + weight * (0.32 + (data.percent / 100) * 0.63);
                    progress.update(`📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`, p, `🧠 توليد Embeddings (${data.done}/${data.total})`);
                    updateInlineBar(p, `🧠 توليد Embeddings (${data.done}/${data.total})`);
                    break;
                }
                case 'file-done':
                    accepted.push(data);
                    break;
                case 'file-error':
                    rejected.push({ name: data.file, reason: data.error });
                    break;
                case 'done':
                    if (Array.isArray(data.documents)) {
                        accepted.length = 0;
                        accepted.push(...data.documents);
                    }
                    if (Array.isArray(data.rejected)) {
                        rejected.length = 0;
                        rejected.push(...data.rejected);
                    }
                    break;
                case 'error':
                    streamError = data.error || 'خطأ غير معروف';
                    break;
            }
        });

        pBar.style.width = '100%';
        pPercent.textContent = '100%';
        setTimeout(() => { pContainer.style.display = 'none'; }, 900);

        if (streamError && accepted.length === 0) {
            const html = `❌ <b>فشل الرفع:</b> ${escapeHtml(streamError)}`;
            setInlineStatus('uploadInlineStatus', html, 'error');
            progress.fail(html);
            return;
        }

        if (accepted.length > 0) {
            // حفظ نسخة احتياطية محلية في المتصفح لحماية الملفات عند إعادة تشغيل الخادم
            const acceptedByName = new Map(accepted.map(d => [d.name, d.id]));
            for (const f of files) {
                if (acceptedByName.has(f.name)) {
                    await cacheFileEntry(f, acceptedByName.get(f.name));
                }
            }
            // تحديث قائمة المستندات من الخادم قبل إتاحة زر الانتقال للمحادثة
            await loadSessionData(false);
            await loadStatus();

            let html = `🎉 <b>تم رفع وحفظ ${accepted.length} ملف بنجاح!</b><br>`;
            html += `<small>✅ تم التقطيع والتضمين وإيصاله للذكاء الاصطناعي — جاهز للأسئلة</small><br><br>`;
            html += accepted.map(d => {
                if (d.isImage) {
                    return `&nbsp;• 🖼️ <b>${escapeHtml(d.name)}</b> — صورة جاهزة للرؤية البصرية`;
                }
                return `&nbsp;• 📄 <b>${escapeHtml(d.name)}</b> — ${(d.wordCount || 0).toLocaleString()} كلمة → ${d.chunkCount || 0} مقطع`;
            }).join('<br>');

            if (rejected.length > 0) {
                html += `<br><br>⚠️ <b>ملفات مرفوضة (${rejected.length}):</b><br>`;
                html += rejected.map(r => `&nbsp;• ${escapeHtml(r.name)}: ${escapeHtml(r.reason)}`).join('<br>');
            }
            html += `<div class="toast-actions"><button type="button" class="toast-action-btn" data-go-chat="1">💬 اذهب للمحادثة الآن</button></div>`;

            setInlineStatus(
                'uploadInlineStatus',
                `✅ تم رفع وتجهيز <b>${accepted.length}</b> ملف بنجاح وإيصاله للذكاء الاصطناعي — جاهز للرد على أسئلتك.`,
                'success'
            );
            progress.finish(html, toastEl => {
                const goBtn = toastEl.querySelector('[data-go-chat]');
                if (goBtn) {
                    goBtn.addEventListener('click', () => {
                        switchTab('chat');
                        removeToast(toastEl);
                    });
                }
            });
        } else {
            let html = `❌ <b>لم يُرفع أي ملف</b><br>`;
            html += rejected.map(r => `• ${escapeHtml(r.name)}: ${escapeHtml(r.reason)}`).join('<br>');
            setInlineStatus('uploadInlineStatus', html, 'error');
            progress.fail(html);
            await loadSessionData(false);
            await loadStatus();
        }

    } catch (err) {
        pContainer.style.display = 'none';
        const html = `❌ فشل الاتصال بالخادم: ${escapeHtml(err.message)}`;
        setInlineStatus('uploadInlineStatus', html, 'error');
        progress.fail(html);
    }
}

// ── 2. لصق نص مباشر (SSE Progress + Toast + Word Counter) ──
const pasteTextArea = document.getElementById('pasteTextInput');
const pasteWordCounter = document.getElementById('pasteWordCounter');

if (pasteTextArea && pasteWordCounter) {
    pasteTextArea.addEventListener('input', () => {
        const words = pasteTextArea.value.trim().split(/\s+/).filter(Boolean).length;
        pasteWordCounter.textContent = `📊 ${words.toLocaleString()} / ${MAX_WORDS_PER_FILE.toLocaleString()} كلمة`;
        pasteWordCounter.classList.toggle('is-over', words > MAX_WORDS_PER_FILE);
    });
}

document.getElementById('btnSavePaste').addEventListener('click', async () => {
    const nameInput = document.getElementById('pasteNameInput');
    const name = (nameInput.value || '').trim();
    const text = pasteTextArea.value || '';

    if (!text.trim()) {
        showToast('⚠️ يرجى لصق نص أولاً قبل الحفظ.', 'info', 3000);
        return;
    }

    const words = text.trim().split(/\s+/).filter(Boolean).length;
    if (words > MAX_WORDS_PER_FILE) {
        showToast(`❌ عدد الكلمات (${words.toLocaleString()}) يتجاوز الحد (${MAX_WORDS_PER_FILE.toLocaleString()}).`, 'error', 5000);
        return;
    }

    const btn = document.getElementById('btnSavePaste');
    btn.disabled = true;
    const progress = createProgressToast('📝 جاري حفظ النص وإيصاله للذكاء الاصطناعي...');
    setInlineStatus('pasteInlineStatus', '⏳ جاري تقطيع وتضمين النص...', 'info');

    try {
        const res = await fetch(`${AI_DOCS_API}/paste/stream`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, text })
        });

        if (!res.ok || !res.body) {
            const err = await res.json().catch(() => ({ error: 'فشل الاتصال بالخادم' }));
            const msg = `❌ ${escapeHtml(err.error || 'خطأ غير معروف')}`;
            setInlineStatus('pasteInlineStatus', msg, 'error');
            progress.fail(msg);
            return;
        }

        let docData = null;
        let streamError = null;

        await readSSE(res, data => {
            if (data.type === 'stage') {
                if (data.stage === 'chunking') {
                    progress.update('📝 جاري حفظ النص...', 20, '✂️ تقطيع النص إلى مقاطع...');
                } else if (data.stage === 'embedding') {
                    progress.update('📝 جاري حفظ النص...', 32, `🧠 توليد Embeddings (0/${data.total})`);
                }
            } else if (data.type === 'embed-progress') {
                progress.update(
                    '📝 جاري حفظ النص...',
                    32 + (data.percent / 100) * 63,
                    `🧠 توليد Embeddings (${data.done}/${data.total})`
                );
            } else if (data.type === 'done') {
                docData = data.document;
            } else if (data.type === 'error') {
                streamError = data.error || 'خطأ غير معروف';
            }
        });

        if (streamError) {
            const msg = `❌ ${escapeHtml(streamError)}`;
            setInlineStatus('pasteInlineStatus', msg, 'error');
            progress.fail(msg);
            return;
        }

        if (docData) {
            await cachePasteEntry(docData.name, text, docData.id || '');
            await loadSessionData(false);
            await loadStatus();

            nameInput.value = '';
            pasteTextArea.value = '';
            pasteWordCounter.textContent = `📊 0 / ${MAX_WORDS_PER_FILE.toLocaleString()} كلمة`;
            pasteWordCounter.classList.remove('is-over');

            setInlineStatus(
                'pasteInlineStatus',
                `✅ تم حفظ <b>${escapeHtml(docData.name)}</b> وإيصاله للذكاء الاصطناعي (${docData.wordCount.toLocaleString()} كلمة → ${docData.chunkCount} مقطع) — جاهز للرد على أي سؤال من هذا النص!`,
                'success'
            );

            progress.finish(`
                🎉 <b>تم حفظ النص بنجاح!</b><br>
                <small>✅ تم إيصال النص وتجهيزه للذكاء الاصطناعي — جاهز للرد على أي سؤال من هذا النص</small><br><br>
                📄 <b>${escapeHtml(docData.name)}</b><br>
                📊 ${docData.wordCount.toLocaleString()} كلمة → ${docData.chunkCount} مقطع
                <div class="toast-actions"><button type="button" class="toast-action-btn" data-go-chat="1">💬 اذهب للمحادثة واسأل أي شيء</button></div>
            `, toastEl => {
                const goBtn = toastEl.querySelector('[data-go-chat]');
                if (goBtn) {
                    goBtn.addEventListener('click', () => {
                        switchTab('chat');
                        removeToast(toastEl);
                    });
                }
            });
        }
    } catch (err) {
        const msg = `❌ ${escapeHtml(err.message)}`;
        setInlineStatus('pasteInlineStatus', msg, 'error');
        progress.fail(msg);
    } finally {
        btn.disabled = false;
    }
});

// ── 3. إدارة المستندات والصور المحفوظة في SQLite ──
async function loadSessionData(restoreChat = true, allowAutoRestore = true) {
    try {
        const res = await fetch(`${AI_DOCS_API}/session`);
        const data = await res.json();
        if (!data.success) return;

        let serverDocs = data.documents || [];
        // إن أُعيد تشغيل الخادم ومسحت قاعدة البيانات المؤقتة بينما لدينا نسخة محلية، استعدها تلقائياً
        if (allowAutoRestore && serverDocs.length === 0 && !isRestoringDocs) {
            const restored = await restoreMissingDocsToServer();
            if (restored > 0) {
                return loadSessionData(restoreChat, false);
            }
        }

        allDocuments = serverDocs;
        // تنظيف التحديد من أي مستند محذوف
        const validIds = new Set(allDocuments.map(d => d.id));
        selectedDocIds = new Set([...selectedDocIds].filter(id => validIds.has(id)));
        renderDocumentsList();

        if (restoreChat && Array.isArray(data.chat_history)) {
            restoreChatHistory(data.chat_history);
        }
    } catch (e) {
        console.error('Error loading session:', e);
    }
}

function renderDocumentsList() {
    const container = document.getElementById('filesListContainer');
    const countEl = document.getElementById('filesCount');
    const statsBar = document.getElementById('docsStatsBar');
    const clearBtn = document.getElementById('btnClearFiles');
    const selectAllWrap = document.getElementById('selectAllDocsWrap');

    countEl.textContent = allDocuments.length;

    if (allDocuments.length === 0) {
        statsBar.innerHTML = '';
        statsBar.style.display = 'none';
        clearBtn.style.display = 'none';
        selectAllWrap.style.display = 'none';
        container.innerHTML = `
            <div class="text-center py-4 text-muted">
                <i class="fas fa-folder-open fa-3x mb-2 text-secondary opacity-50"></i>
                <p class="small mb-0">لا توجد مستندات أو صور محفوظة حتى الآن.<br>ارفع ملفاً أو صورة أو الصق نصاً للبدء.</p>
            </div>`;
        updateScopeHint();
        return;
    }

    const totalWords = allDocuments.reduce((s, d) => s + (d.wordCount || 0), 0);
    const totalChunks = allDocuments.reduce((s, d) => s + (d.chunkCount || 0), 0);
    const totalImages = allDocuments.filter(d => d.is_image).length;

    statsBar.style.display = 'block';
    statsBar.innerHTML = `📊 ${allDocuments.length} عنصر • ${totalImages} صورة • ${totalWords.toLocaleString()} كلمة • ${totalChunks} مقطع`;
    clearBtn.style.display = 'inline-flex';
    selectAllWrap.style.display = 'inline-flex';

    container.innerHTML = allDocuments.map(doc => {
        const nameLower = (doc.name || '').toLowerCase();
        let iconClass = 'fa-file-alt text-primary';
        if (doc.is_image) iconClass = 'fa-file-image text-success';
        else if (doc.source_kind === 'paste') iconClass = 'fa-paste text-info';
        else if (nameLower.endsWith('.pdf')) iconClass = 'fa-file-pdf text-danger';
        else if (nameLower.endsWith('.xlsx') || nameLower.endsWith('.xls') || nameLower.endsWith('.csv')) iconClass = 'fa-file-excel text-success';
        else if (nameLower.endsWith('.pptx') || nameLower.endsWith('.ppt')) iconClass = 'fa-file-powerpoint text-warning';
        else if (nameLower.endsWith('.docx') || nameLower.endsWith('.doc')) iconClass = 'fa-file-word text-info';

        const checked = selectedDocIds.has(doc.id);
        return `
            <div class="file-item-card ${checked ? 'is-selected' : ''}">
                <div class="file-item-main">
                    <input type="checkbox" class="form-check-input mt-0 doc-select-cb" data-id="${escapeHtml(doc.id)}" ${checked ? 'checked' : ''} title="تضمين في البحث">
                    <i class="fas ${iconClass} fa-lg flex-shrink-0"></i>
                    <div class="file-item-info">
                        <div class="file-item-name" title="${escapeHtml(doc.name)}">${escapeHtml(doc.name)}</div>
                        <div class="file-item-meta">
                            <span class="badge bg-white text-muted border">${escapeHtml(doc.size_human || formatSize(doc.size))}</span>
                            ${doc.is_image
                                ? '<span class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25">رؤية بصرية</span>'
                                : `<span class="badge bg-primary bg-opacity-10 text-primary border border-primary border-opacity-25">${(doc.wordCount || 0).toLocaleString()} كلمة</span>
                                   <span class="badge bg-secondary bg-opacity-10 text-dark border">${doc.chunkCount || 0} مقطع</span>`
                            }
                        </div>
                    </div>
                </div>
                <button type="button" class="btn-doc-delete" data-delete-id="${escapeHtml(doc.id)}" title="حذف">🗑️ حذف</button>
            </div>`;
    }).join('');

    container.querySelectorAll('.doc-select-cb').forEach(cb => {
        cb.addEventListener('change', () => {
            const id = cb.dataset.id;
            if (cb.checked) selectedDocIds.add(id);
            else selectedDocIds.delete(id);
            cb.closest('.file-item-card').classList.toggle('is-selected', cb.checked);
            syncSelectAllCheckbox();
            updateScopeHint();
        });
    });

    container.querySelectorAll('[data-delete-id]').forEach(btn => {
        btn.addEventListener('click', async () => {
            if (!btn.dataset.armed) {
                btn.dataset.armed = '1';
                btn.textContent = 'تأكيد؟';
                setTimeout(() => {
                    if (btn.dataset.armed) {
                        delete btn.dataset.armed;
                        btn.textContent = '🗑️ حذف';
                    }
                }, 3000);
                return;
            }
            const id = btn.dataset.deleteId;
            const deletedDoc = allDocuments.find(d => d.id === id);
            try {
                const res = await fetch(`${AI_DOCS_API}/documents/${encodeURIComponent(id)}`, { method: 'DELETE' });
                if (res.ok) {
                    if (deletedDoc && deletedDoc.name) {
                        await removeCachedEntryByName(deletedDoc.name);
                    }
                    selectedDocIds.delete(id);
                    showToast('🗑️ تم حذف المستند بنجاح', 'info', 2500);
                    await loadSessionData(false, false);
                    await loadStatus();
                } else {
                    showToast('❌ تعذر حذف المستند', 'error', 3500);
                }
            } catch (e) {
                showToast(`❌ خطأ: ${escapeHtml(e.message)}`, 'error', 3500);
            }
        });
    });

    syncSelectAllCheckbox();
    updateScopeHint();
}

function syncSelectAllCheckbox() {
    const cbAll = document.getElementById('selectAllDocsCb');
    if (!cbAll) return;
    cbAll.checked = allDocuments.length > 0 && selectedDocIds.size === allDocuments.length;
}

const selectAllCb = document.getElementById('selectAllDocsCb');
if (selectAllCb) {
    selectAllCb.addEventListener('change', () => {
        if (selectAllCb.checked) {
            selectedDocIds = new Set(allDocuments.map(d => d.id));
        } else {
            selectedDocIds.clear();
        }
        renderDocumentsList();
    });
}

function updateScopeHint() {
    const hintEl = document.getElementById('chatScopeHint');
    if (!hintEl) return;
    if (allDocuments.length === 0) {
        hintEl.textContent = 'لا توجد ملفات محفوظة بعد';
    } else if (selectedDocIds.size > 0) {
        hintEl.textContent = `البحث مخصص في ${selectedDocIds.size} من ${allDocuments.length} ملف محدد`;
    } else {
        hintEl.textContent = `البحث يشمل جميع الملفات والصور (${allDocuments.length})`;
    }
}

document.getElementById('btnClearFiles').addEventListener('click', async function () {
    if (!this.dataset.armed) {
        this.dataset.armed = '1';
        this.innerHTML = '<i class="fas fa-exclamation-triangle me-1"></i> تأكيد المسح؟';
        setTimeout(() => {
            if (this.dataset.armed) {
                delete this.dataset.armed;
                this.innerHTML = '<i class="fas fa-trash-can me-1"></i> مسح الكل';
            }
        }, 3500);
        return;
    }
    delete this.dataset.armed;
    this.innerHTML = '<i class="fas fa-trash-can me-1"></i> مسح الكل';

    try {
        await fetch(`${AI_DOCS_API}/clear`, { method: 'POST' });
        await clearLocalDocCache();
        allDocuments = [];
        selectedDocIds.clear();
        chatHistory = [];
        renderDocumentsList();
        resetChatWelcome();
        showToast('🧹 تم مسح جميع المستندات والصور وسجل المحادثة.', 'info', 3000);
        await loadStatus();
    } catch (e) {
        showToast(`❌ خطأ: ${escapeHtml(e.message)}`, 'error', 4000);
    }
});

// ── 4. المحادثة مع البث المباشر (Streaming SSE) والمصادر ──
function setQuickPrompt(promptText) {
    const inp = document.getElementById('questionInput');
    inp.value = promptText;
    inp.focus();
}

function resetChatWelcome() {
    const chat = document.getElementById('chatContainer');
    chat.innerHTML = `
        <div class="assistant-wrapper">
            <div class="chat-bubble chat-bubble-ai">
                <div class="d-flex align-items-center gap-2 mb-2 pb-1 border-bottom">
                    <i class="fas fa-robot text-primary"></i>
                    <strong class="small">المحلل الذكي للمستندات والصور (RAG + Vision)</strong>
                    <span class="badge bg-success bg-opacity-10 text-success ms-auto" style="font-size:0.65rem;">Streaming</span>
                </div>
                <p class="mb-0">
                    مرحباً بك! تم ترقية هذه الأداة بالكامل بتقنية <strong>RAG + التضمين الدلالي الدائم + البث المباشر + الرؤية البصرية للصور</strong>.<br>
                    ارفع ملفاتك (PDF، صور، Word، Excel، PowerPoint، نصوص) أو الصق نصاً مباشراً، ثم اسأل أي سؤال وستظهر لك الإجابة لحظياً مع المصادر ونسب التشابه.
                </p>
            </div>
        </div>`;
}

function restoreChatHistory(rows) {
    const chat = document.getElementById('chatContainer');
    chatHistory = [];
    if (!rows.length) {
        resetChatWelcome();
        return;
    }
    chat.innerHTML = '';
    rows.forEach(m => {
        if (m.role === 'user') {
            appendUserMessage(m.content);
        } else {
            const { contentEl, metaEl, sourcesEl } = appendAssistantBubble();
            contentEl.innerHTML = formatMarkdown(m.content);
            if (m.meta && (m.meta.key_name || m.meta.model)) {
                renderMetaBar(metaEl, m.meta);
            }
            if (Array.isArray(m.sources) && m.sources.length > 0) {
                renderSources(sourcesEl, m.sources);
            }
        }
        chatHistory.push({ role: m.role, content: m.content });
    });
    if (chatHistory.length > 12) chatHistory = chatHistory.slice(-12);
    scrollChatToBottom();
}

document.getElementById('btnClearChat').addEventListener('click', async () => {
    try {
        await fetch(`${AI_DOCS_API}/chat/clear`, { method: 'POST' });
        chatHistory = [];
        resetChatWelcome();
        showToast('🗑️ تم مسح سجل المحادثة فقط (المستندات محفوظة).', 'info', 2500);
    } catch (e) {
        showToast(`❌ خطأ: ${escapeHtml(e.message)}`, 'error', 3500);
    }
});

document.getElementById('askForm').addEventListener('submit', async e => {
    e.preventDefault();
    if (isStreamingChat) return;

    const input = document.getElementById('questionInput');
    const question = (input.value || '').trim();
    if (!question) return;

    const mode = (document.querySelector('input[name="chatMode"]:checked') || {}).value || 'grounded';
    if (mode === 'grounded' && allDocuments.length === 0) {
        const restored = await restoreMissingDocsToServer();
        if (restored > 0) {
            await loadSessionData(false, false);
        }
    }
    if (mode === 'grounded' && allDocuments.length === 0) {
        showToast('⚠️ لا توجد مستندات أو صور محفوظة. ارفع ملفاً أو الصق نصاً أولاً، أو انتقل إلى وضع "محادثة عامة".', 'info', 4500);
        return;
    }

    appendUserMessage(question);
    input.value = '';
    input.focus();

    const btnSubmit = document.getElementById('btnSubmitAsk');
    btnSubmit.disabled = true;
    btnSubmit.innerHTML = '<span class="spinner-border spinner-border-sm"></span> جاري البث...';
    isStreamingChat = true;

    const { bubbleEl, contentEl, metaEl, sourcesEl, footerEl } = appendAssistantBubble();
    bubbleEl.classList.add('is-loading');
    contentEl.textContent = '💭 جاري التفكير...';

    const runChatRequest = async (allowRetry) => {
        const res = await fetch(`${AI_DOCS_API}/chat/stream`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message: question,
                mode,
                documentIds: selectedDocIds.size > 0 ? [...selectedDocIds] : [],
                history: chatHistory
            })
        });

        if (!res.ok || !res.body) {
            const err = await res.json().catch(() => ({ error: 'فشل الاتصال بالخادم' }));
            bubbleEl.classList.remove('is-loading');
            if (footerEl) footerEl.classList.add('d-none');
            contentEl.innerHTML = `<span class="text-danger fw-bold">❌ ${escapeHtml(err.error || 'خطأ غير معروف')}</span>`;
            return '';
        }

        let fullText = '';
        let noDocsError = false;
        let lastErrText = '';
        await readSSE(res, data => {
            if (data.type === 'stage' && !fullText) {
                contentEl.textContent = data.stage === 'retrieving'
                    ? '🔍 جاري البحث في المستندات والصور...'
                    : '💭 جاري توليد الإجابة مباشرة...';
            } else if (data.type === 'sources') {
                renderSources(sourcesEl, data.sources);
            } else if (data.type === 'delta') {
                fullText += data.text;
                bubbleEl.classList.remove('is-loading');
                contentEl.innerHTML = formatMarkdown(fullText);
                scrollChatToBottom();
            } else if (data.type === 'error') {
                if (allowRetry && mode === 'grounded' && data.code === 'NO_DOCUMENTS') {
                    noDocsError = true;
                } else {
                    lastErrText = data.error || 'حدث خطأ أثناء المعالجة';
                }
            } else if (data.type === 'done') {
                bubbleEl.classList.remove('is-loading');
                fullText = data.fullText || fullText;
                contentEl.innerHTML = formatMarkdown(fullText);
                if (footerEl) footerEl.classList.remove('d-none');
                renderMetaBar(metaEl, data);
                if (Array.isArray(data.sources) && data.sources.length > 0) {
                    renderSources(sourcesEl, data.sources);
                }
                scrollChatToBottom();
            }
        });

        if (noDocsError && allowRetry) {
            contentEl.textContent = '🔄 جاري استعادة المستند تلقائياً وإعادة الإرسال...';
            const restored = await restoreMissingDocsToServer();
            if (restored > 0) {
                await loadSessionData(false, false);
                return runChatRequest(false);
            }
            lastErrText = 'لا توجد مستندات أو صور محفوظة. ارفع ملفاً/صورة أو الصق نصاً أولاً.';
        }

        if (lastErrText) {
            bubbleEl.classList.remove('is-loading');
            if (!fullText && footerEl) footerEl.classList.add('d-none');
            contentEl.innerHTML = (fullText ? formatMarkdown(fullText) + '<br><br>' : '') +
                `<span class="text-danger fw-bold">❌ ${escapeHtml(lastErrText)}</span>`;
        }
        return fullText;
    };

    try {
        const fullText = await runChatRequest(true);
        if (fullText) {
            chatHistory.push({ role: 'user', content: question });
            chatHistory.push({ role: 'assistant', content: fullText });
            if (chatHistory.length > 12) chatHistory = chatHistory.slice(-12);
        }
        loadStatus();
    } catch (err) {
        bubbleEl.classList.remove('is-loading');
        if (footerEl) footerEl.classList.add('d-none');
        contentEl.innerHTML = `<span class="text-danger fw-bold">❌ خطأ في الاتصال: ${escapeHtml(err.message)}</span>`;
    } finally {
        isStreamingChat = false;
        btnSubmit.disabled = false;
        btnSubmit.innerHTML = '<i class="fas fa-paper-plane"></i><span>إرسال</span>';
    }
});

function appendUserMessage(text) {
    const chat = document.getElementById('chatContainer');
    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble chat-bubble-user';
    bubble.innerHTML = `<strong class="small d-block opacity-75">أنت:</strong><div>${escapeHtml(text)}</div>`;
    chat.appendChild(bubble);
    scrollChatToBottom();
}

function appendAssistantBubble() {
    const chat = document.getElementById('chatContainer');
    const wrapper = document.createElement('div');
    wrapper.className = 'assistant-wrapper';

    const bubbleEl = document.createElement('div');
    bubbleEl.className = 'chat-bubble chat-bubble-ai';

    const metaEl = document.createElement('div');
    metaEl.className = 'd-flex flex-wrap align-items-center justify-content-between gap-2 mb-2 pb-1 border-bottom text-muted';
    metaEl.style.fontSize = '0.72rem';
    metaEl.style.display = 'none';

    const contentEl = document.createElement('div');
    contentEl.className = 'ai-content';

    const footerEl = document.createElement('div');
    footerEl.className = 'mt-2 pt-2 border-top d-flex justify-content-end';
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btn btn-sm btn-outline-secondary py-0 px-2';
    copyBtn.style.fontSize = '0.72rem';
    copyBtn.innerHTML = '<i class="fas fa-copy me-1"></i> نسخ الإجابة';
    copyBtn.addEventListener('click', () => {
        navigator.clipboard.writeText(contentEl.innerText || '').then(() => {
            copyBtn.innerHTML = '<i class="fas fa-check text-success me-1"></i> تم النسخ!';
            setTimeout(() => { copyBtn.innerHTML = '<i class="fas fa-copy me-1"></i> نسخ الإجابة'; }, 1800);
        }).catch(() => {});
    });
    footerEl.appendChild(copyBtn);

    const sourcesEl = document.createElement('div');
    sourcesEl.className = 'sources-box';

    bubbleEl.appendChild(metaEl);
    bubbleEl.appendChild(contentEl);
    bubbleEl.appendChild(footerEl);
    wrapper.appendChild(bubbleEl);
    wrapper.appendChild(sourcesEl);
    chat.appendChild(wrapper);
    scrollChatToBottom();

    return { wrapper, bubbleEl, contentEl, metaEl, sourcesEl, footerEl };
}

function renderMetaBar(metaEl, meta) {
    if (!metaEl || !meta) return;
    metaEl.style.display = 'flex';
    const keyLabel = escapeHtml(meta.key_name || 'Gemini Key');
    const keyHint = escapeHtml(meta.key_hint || '');
    const model = escapeHtml(meta.model || '');
    const elapsed = meta.elapsed_seconds !== undefined ? `(${meta.elapsed_seconds}ث)` : '';
    metaEl.innerHTML = `
        <span><i class="fas fa-key text-warning me-1"></i><strong>${keyLabel}</strong> ${keyHint ? `[${keyHint}]` : ''}</span>
        <span><i class="fas fa-microchip text-primary me-1"></i>${model} ${elapsed}</span>`;
}

function renderSources(container, sources) {
    if (!container || !Array.isArray(sources) || sources.length === 0) return;

    const fullSrc = sources.find(s => s.type === 'full');
    const imgSrc = sources.find(s => s.type === 'images');
    const chunkSrcs = sources.filter(s => s.type === 'chunk' || (!s.type && s.document));

    let html = '<span class="sources-label">📎 المصادر:</span>';
    if (fullSrc && Array.isArray(fullSrc.documents)) {
        html += `<div class="source-tag is-full">📚 سياق كامل: ${fullSrc.documents.map(d => escapeHtml(d)).join('، ')}</div>`;
    }
    if (imgSrc && Array.isArray(imgSrc.documents)) {
        html += `<div class="source-tag is-image">🖼️ صور مرفقة: ${imgSrc.documents.map(d => escapeHtml(d)).join('، ')}</div>`;
    }
    chunkSrcs.forEach((s, i) => {
        const pct = Math.round((s.score || 0) * 100);
        html += `
            <div class="source-tag" title="${escapeHtml(s.preview || '')}">
                <span class="source-num">${i + 1}</span>
                <span class="source-doc">${escapeHtml(s.document || '')}</span>
                <span class="source-score">${pct}%</span>
            </div>`;
    });
    container.innerHTML = html;
}

function scrollChatToBottom() {
    const chat = document.getElementById('chatContainer');
    if (chat) chat.scrollTop = chat.scrollHeight;
}

// ── 5. الحالة، الإحصائيات، وإدارة المفاتيح الخمسة ──
async function loadStatus() {
    try {
        const res = await fetch(`${AI_DOCS_API}/status`);
        const data = await res.json();

        const headerBadge = document.getElementById('activeKeysBadge');
        if (headerBadge) {
            headerBadge.textContent = `${data.activeKeys}/${data.totalKeys} جاهزة`;
        }
        const chatIndicator = document.getElementById('activeKeyIndicator');
        if (chatIndicator) {
            if (data.activeKeys === 0) {
                chatIndicator.innerHTML = '<i class="fas fa-circle text-danger me-1"></i> المفاتيح مستنفدة مؤقتاً';
            } else {
                chatIndicator.innerHTML = `<i class="fas fa-circle text-success me-1"></i> ${data.activeKeys}/${data.totalKeys} مفاتيح نشطة`;
            }
        }

        // تحديث لوحة الحالة في التبويب الثالث
        const keysListEl = document.getElementById('statusKeysList');
        if (keysListEl && Array.isArray(data.keys)) {
            keysListEl.innerHTML = data.keys.map(k => {
                let badge = '<span class="badge bg-success rounded-pill">✅ نشط</span>';
                if (k.status === 'rate_limited') {
                    badge = `<span class="badge bg-warning text-dark rounded-pill">⏳ راحة (${k.cooldown_remaining}ث)</span>`;
                } else if (k.status === 'disabled') {
                    badge = '<span class="badge bg-secondary rounded-pill">⏸️ معطل</span>';
                } else if (k.status === 'unconfigured') {
                    badge = '<span class="badge bg-danger rounded-pill">غير مضبوط</span>';
                }
                return `
                    <div class="key-status-row">
                        <div class="min-w-0">
                            <strong class="d-block small">${escapeHtml(k.name)}</strong>
                            <small class="text-muted">${escapeHtml(k.masked_key || k.hint || '')} • نجاح: ${k.success || 0} • 429: ${k.rate_limits || 0}</small>
                        </div>
                        ${badge}
                    </div>`;
            }).join('');
        }

        const statsDetailEl = document.getElementById('ragStatsDetail');
        if (statsDetailEl && data.stats && data.limits && data.models) {
            statsDetailEl.innerHTML = `
                <div class="stat-row"><span>📄 إجمالي المستندات والصور</span><strong>${data.stats.documents}</strong></div>
                <div class="stat-row"><span>🖼️ الصور (رؤية بصرية Vision)</span><strong>${data.stats.images}</strong></div>
                <div class="stat-row"><span>✂️ المقاطع المتجهة (Chunks)</span><strong>${data.stats.chunks}</strong></div>
                <div class="stat-row"><span>📝 إجمالي الكلمات المفهرسة</span><strong>${(data.stats.totalWords || 0).toLocaleString()}</strong></div>
                <div class="stat-row"><span>📦 الحد الأقصى لحجم الملف</span><strong>${data.limits.maxFileSizeMB} MB</strong></div>
                <div class="stat-row"><span>📏 الحد الأقصى للكلمات/ملف</span><strong>${(data.limits.maxWordsPerFile || 0).toLocaleString()} كلمة</strong></div>
                <div class="stat-row"><span>🧩 حجم المقطع / التداخل</span><strong>${data.limits.chunkWords} / ${data.limits.chunkOverlap} كلمة</strong></div>
                <div class="stat-row"><span>🎯 Top-K للاسترجاع</span><strong>${data.limits.topKChunks} مقاطع</strong></div>
                <div class="stat-row"><span>📊 عتبة السياق الكامل</span><strong>${(data.limits.smallContextThreshold || 0).toLocaleString()} حرف</strong></div>
                <div class="stat-row"><span>⚡ حجم دفعة التضمين</span><strong>${data.limits.embedBatchSize} مقطع</strong></div>
                <div class="stat-row"><span>🤖 نموذج المحادثة</span><strong>${escapeHtml(data.models.chat)}</strong></div>
                <div class="stat-row"><span>🧠 نموذج التضمين</span><strong>${escapeHtml(data.models.embed)}</strong></div>
                <div class="stat-row"><span>🔑 إجمالي مفاتيح التدوير الاحتياطي</span><strong>${data.poolTotalKeys || data.totalKeys} مفتاح</strong></div>
            `;
        }
    } catch (e) {
        console.error('Error loading status:', e);
    }
}

// نافذة إدارة المفاتيح الخمسة الدائمة (محفوظة بالكامل)
async function loadKeysStatus() {
    const container = document.getElementById('keysSlotsContainer');
    try {
        const res = await fetch(`${AI_DOCS_API}/keys`);
        const data = await res.json();
        if (data.success) {
            renderKeysSlots(data.keys || []);
        }
    } catch (e) {
        container.innerHTML = `<div class="alert alert-danger">تعذر جلب حالة المفاتيح: ${escapeHtml(e.message)}</div>`;
    }
}

function renderKeysSlots(keys) {
    const container = document.getElementById('keysSlotsContainer');
    container.innerHTML = keys.map(k => {
        let badgeClass = 'bg-secondary';
        let badgeText = 'قيد الإعداد';
        if (k.status === 'active') {
            badgeClass = 'bg-success';
            badgeText = '🟢 نشط وجاهز';
        } else if (k.status === 'rate_limited') {
            badgeClass = 'bg-warning text-dark';
            badgeText = `⏳ راحة (${k.cooldown_remaining}ث)`;
        } else if (k.status === 'disabled') {
            badgeClass = 'bg-secondary';
            badgeText = '⏸️ معطل';
        }
        return `
            <div class="key-slot-card">
                <div class="d-flex align-items-center justify-content-between gap-2 mb-2 flex-wrap">
                    <div>
                        <strong class="small d-block">${escapeHtml(k.name)}</strong>
                        <span class="badge bg-light text-muted border" style="font-size:0.65rem;">المعرف: ${escapeHtml(k.hint || k.masked_key)}</span>
                        <span class="badge bg-light text-muted border" style="font-size:0.65rem;">المشروع: ${escapeHtml(k.project_id)}</span>
                    </div>
                    <span class="badge ${badgeClass} rounded-pill">${badgeText}</span>
                </div>
                ${k.is_extra ? '' : `
                <div class="input-group input-group-sm">
                    <span class="input-group-text bg-white"><i class="fas fa-key text-muted"></i></span>
                    <input type="password" class="form-control key-val-input" data-key-id="${escapeHtml(k.id)}"
                           placeholder="${k.has_key ? 'المفتاح مسجل ومحمي (أدخل جديداً للتعديل)' : 'ألصق المفتاح الكامل AIzaSy... هنا'}"
                           value="">
                </div>`}
                <div class="d-flex justify-content-between small text-muted mt-1" style="font-size: 0.72rem;">
                    <span>الطلبات الناجحة: ${k.success || 0}</span>
                    <span>تجاوز الحصة (429): ${k.rate_limits || 0}</span>
                </div>
            </div>`;
    }).join('');
}

async function saveKeysConfiguration() {
    const inputs = document.querySelectorAll('.key-val-input');
    const keysToUpdate = [];
    inputs.forEach(inp => {
        const val = (inp.value || '').trim();
        if (val) keysToUpdate.push({ id: inp.dataset.keyId, key: val });
    });

    if (!keysToUpdate.length) {
        showToast('⚠️ لم يتم إدخال أي مفتاح جديد لحفظه.', 'info', 3000);
        return;
    }

    try {
        const res = await fetch(`${AI_DOCS_API}/keys`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ keys: keysToUpdate })
        });
        const data = await res.json();
        if (data.success) {
            showToast('✅ تم حفظ وتثبيت المفاتيح بشكل دائم في النظام بنجاح!', 'success', 4500);
            loadKeysStatus();
            loadStatus();
        } else {
            showToast(`❌ خطأ أثناء الحفظ: ${escapeHtml(data.error)}`, 'error', 5000);
        }
    } catch (e) {
        showToast(`❌ فشل الاتصال: ${escapeHtml(e.message)}`, 'error', 5000);
    }
}

async function testKeysConnectivity() {
    const resultBox = document.getElementById('testKeysResult');
    resultBox.style.display = 'block';
    resultBox.className = 'alert alert-info py-2 small';
    resultBox.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> جارٍ اختبار اتصال المفاتيح بخوادم Gemini...';

    try {
        const res = await fetch(`${AI_DOCS_API}/keys/test`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})
        });
        const data = await res.json();
        if (data.success) {
            resultBox.className = 'alert alert-success py-2 small';
            resultBox.innerHTML = `✅ <strong>الاتصال ناجح!</strong> تمت الاستجابة عبر المفتاح: <strong>[${escapeHtml(data.key_name)} - ${escapeHtml(data.key_hint)}]</strong> بنموذج <strong>${escapeHtml(data.model)}</strong> خلال ${data.elapsed_seconds} ثانية.`;
            loadKeysStatus();
            loadStatus();
        } else {
            resultBox.className = 'alert alert-danger py-2 small';
            resultBox.innerHTML = `❌ <strong>فشل الاختبار:</strong> ${escapeHtml(data.error)}`;
        }
    } catch (e) {
        resultBox.className = 'alert alert-danger py-2 small';
        resultBox.innerHTML = `❌ <strong>خطأ:</strong> ${escapeHtml(e.message)}`;
    }
}

// ════════════════════════════════════════════════════════════════════════════
// 6. خدمات الوكيل الذكي: روابط/فيديو (SSE) + إنشاء ملفات + صوت مباشر + قدرات
// ════════════════════════════════════════════════════════════════════════════
const AGENT_API = `${AI_DOCS_API}/agent`;
let activeUrlEventSource = null;

// ── 6.1 معالجة الروابط (فيديو / مقالات) مع SSE ──
const btnProcessAgentUrl = document.getElementById('btnProcessAgentUrl');
if (btnProcessAgentUrl) {
    btnProcessAgentUrl.addEventListener('click', async () => {
        const urlInput = document.getElementById('agentUrlInput');
        const titleInput = document.getElementById('agentUrlTitleInput');
        const saveRagCb = document.getElementById('agentUrlSaveRag');
        const resultWrap = document.getElementById('agentUrlResultWrap');
        const previewEl = document.getElementById('agentUrlPreview');
        const metaBadges = document.getElementById('agentUrlMetaBadges');
        const dlLink = document.getElementById('agentUrlDownloadLink');

        const url = (urlInput.value || '').trim();
        if (!url) {
            showToast('⚠️ يرجى إدخال رابط فيديو أو مقال أولاً.', 'info', 3000);
            return;
        }

        if (activeUrlEventSource) {
            activeUrlEventSource.close();
            activeUrlEventSource = null;
        }

        btnProcessAgentUrl.disabled = true;
        resultWrap.style.display = 'none';
        setInlineStatus('agentUrlStatus', '⏳ جاري إرسال الرابط وبدء المتابعة المباشرة...', 'info');

        try {
            const res = await fetch(`${AGENT_API}/process-url`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    url,
                    title: (titleInput.value || '').trim(),
                    saveToRag: Boolean(saveRagCb && saveRagCb.checked)
                })
            });
            const initData = await res.json();
            if (!res.ok || !initData.task_id) {
                throw new Error(initData.error || 'تعذر بدء مهمة معالجة الرابط');
            }

            const es = new EventSource(`${AGENT_API}/events/${encodeURIComponent(initData.task_id)}`);
            activeUrlEventSource = es;

            es.onmessage = async (ev) => {
                let data = null;
                try {
                    data = JSON.parse(ev.data);
                } catch (_) {
                    return;
                }
                if (!data) return;

                if (data.status === 'processing' || data.status === 'connected') {
                    setInlineStatus('agentUrlStatus', `⏳ ${escapeHtml(data.message || 'جاري المعالجة...')}`, 'info');
                } else if (data.status === 'done') {
                    es.close();
                    activeUrlEventSource = null;
                    btnProcessAgentUrl.disabled = false;

                    const kindLabel = data.type === 'video' ? '🎬 فيديو' : '📰 مقال ويب';
                    const methodLabel = data.method ? ` • ${escapeHtml(data.method)}` : '';
                    const ragMsg = data.ragSaved
                        ? `<br>✅ تم حفظه في ذاكرة RAG (${data.ragInfo.wordCount.toLocaleString()} كلمة → ${data.ragInfo.chunkCount} مقطع) وجاهز لأي سؤال!`
                        : (data.ragError ? `<br>⚠️ تعذر الحفظ في RAG: ${escapeHtml(data.ragError)}` : '');

                    setInlineStatus(
                        'agentUrlStatus',
                        `🎉 <b>تم استخراج النص بنجاح!</b> (${kindLabel}${methodLabel} • ${(data.wordCount || 0).toLocaleString()} كلمة)${ragMsg}`,
                        'success'
                    );
                    showToast(`✅ تم استخراج النص بنجاح (${kindLabel})`, 'success', 5000);

                    metaBadges.textContent = `${kindLabel} • ${(data.wordCount || 0).toLocaleString()} كلمة`;
                    dlLink.href = data.file || '#';
                    previewEl.textContent = data.preview || '';
                    resultWrap.style.display = 'block';

                    await loadAgentOutputs();
                    if (data.ragSaved) {
                        await loadSessionData(false);
                        await loadStatus();
                    }
                } else if (data.status === 'error') {
                    es.close();
                    activeUrlEventSource = null;
                    btnProcessAgentUrl.disabled = false;
                    const msg = `❌ ${escapeHtml(data.message || 'فشل استخراج النص من الرابط')}`;
                    setInlineStatus('agentUrlStatus', msg, 'error');
                    showToast(msg, 'error', 6000);
                }
            };

            es.onerror = () => {
                if (activeUrlEventSource === es) {
                    es.close();
                    activeUrlEventSource = null;
                    btnProcessAgentUrl.disabled = false;
                    setInlineStatus('agentUrlStatus', '⚠️ انقطع الاتصال بخط المتابعة المباشر. تحقق من سجل الملفات المستخرجة.', 'error');
                }
            };
        } catch (err) {
            btnProcessAgentUrl.disabled = false;
            const msg = `❌ ${escapeHtml(err.message)}`;
            setInlineStatus('agentUrlStatus', msg, 'error');
            showToast(msg, 'error', 5000);
        }
    });
}

// ── 6.2 إنشاء الملفات الذكية (DOCX / XLSX / PDF / TXT / MD) ──
function setFilePreset(promptText, fmt) {
    const p = document.getElementById('agentFilePrompt');
    const s = document.getElementById('agentFileFormat');
    if (p) p.value = promptText;
    if (s && fmt) s.value = fmt;
    if (p) p.focus();
}

const btnGenerateAgentFile = document.getElementById('btnGenerateAgentFile');
if (btnGenerateAgentFile) {
    btnGenerateAgentFile.addEventListener('click', async () => {
        const titleInput = document.getElementById('agentFileTitle');
        const promptInput = document.getElementById('agentFilePrompt');
        const fmtSelect = document.getElementById('agentFileFormat');
        const wrap = document.getElementById('agentFilePreviewWrap');
        const previewEl = document.getElementById('agentFilePreview');
        const metaText = document.getElementById('agentFileMetaText');
        const dlBtn = document.getElementById('agentFileDownloadBtn');

        const prompt = (promptInput.value || '').trim();
        const fmt = fmtSelect.value || 'docx';
        const title = (titleInput.value || '').trim();

        if (!prompt) {
            showToast('⚠️ اكتب وصف الملف المطلوب إنشاؤه أولاً.', 'info', 3000);
            return;
        }

        btnGenerateAgentFile.disabled = true;
        btnGenerateAgentFile.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> جاري الإنشاء...';
        wrap.style.display = 'none';
        setInlineStatus('agentFileStatus', `⏳ جاري توليد المحتوى وبناء ملف ${fmt.toUpperCase()}...`, 'info');

        try {
            const res = await fetch(`${AGENT_API}/generate-file`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ prompt, fmt, title })
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
                throw new Error(data.error || 'فشل إنشاء الملف');
            }

            const keyInfo = data.meta && data.meta.key_name
                ? ` • ${escapeHtml(data.meta.key_name)} (${data.meta.elapsed_seconds || 0}ث)`
                : '';
            setInlineStatus(
                'agentFileStatus',
                `✅ تم إنشاء الملف <b>${escapeHtml(data.filename)}</b> (${formatSize(data.size)})${keyInfo}`,
                'success'
            );
            showToast(`✅ تم إنشاء ملف ${data.format.toUpperCase()} بنجاح!`, 'success', 4500);

            metaText.textContent = `${data.filename} • ${formatSize(data.size)}`;
            dlBtn.href = data.file;
            previewEl.textContent = data.preview || '';
            wrap.style.display = 'block';

            await loadAgentOutputs();
        } catch (err) {
            const msg = `❌ ${escapeHtml(err.message)}`;
            setInlineStatus('agentFileStatus', msg, 'error');
            showToast(msg, 'error', 5500);
        } finally {
            btnGenerateAgentFile.disabled = false;
            btnGenerateAgentFile.innerHTML = '<i class="fas fa-file-circle-plus me-1"></i> إنشاء وتحميل الملف';
        }
    });
}

// ── 6.3 سجل الملفات المستخرجة والمُنشأة ──
async function loadAgentOutputs() {
    const targets = [
        document.getElementById('agentOutputsListLinks'),
        document.getElementById('agentOutputsListFiles')
    ].filter(Boolean);
    if (!targets.length) return;

    try {
        const res = await fetch(`${AGENT_API}/outputs`);
        const data = await res.json();
        const files = (data && data.files) || [];

        const html = files.length === 0
            ? '<div class="text-center py-4 text-muted small">لا توجد ملفات مستخرجة أو مُنشأة بعد.</div>'
            : files.map(f => {
                let icon = 'fa-file-lines text-secondary';
                if (f.ext === 'docx') icon = 'fa-file-word text-primary';
                else if (f.ext === 'xlsx') icon = 'fa-file-excel text-success';
                else if (f.ext === 'pdf') icon = 'fa-file-pdf text-danger';
                else if (f.ext === 'md') icon = 'fa-code text-info';
                return `
                    <div class="agent-output-row">
                        <i class="fas ${icon} fa-lg flex-shrink-0"></i>
                        <div class="agent-output-info">
                            <div class="agent-output-name" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</div>
                            <small class="text-muted">${formatSize(f.size)} • ${escapeHtml(f.modified || '')}</small>
                        </div>
                        <a href="${escapeHtml(f.url)}" class="btn btn-sm btn-outline-success py-0 px-2" title="تحميل" target="_blank">
                            <i class="fas fa-download"></i>
                        </a>
                        <button type="button" class="btn btn-sm btn-outline-danger py-0 px-2" data-out-del="${escapeHtml(f.name)}" title="حذف">
                            <i class="fas fa-trash"></i>
                        </button>
                    </div>`;
            }).join('');

        targets.forEach(container => {
            container.innerHTML = html;
            container.querySelectorAll('[data-out-del]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    if (!btn.dataset.armed) {
                        btn.dataset.armed = '1';
                        btn.textContent = '؟';
                        setTimeout(() => {
                            if (btn.dataset.armed) {
                                delete btn.dataset.armed;
                                btn.innerHTML = '<i class="fas fa-trash"></i>';
                            }
                        }, 3000);
                        return;
                    }
                    const name = btn.dataset.outDel;
                    const delRes = await fetch(`${AGENT_API}/outputs/${encodeURIComponent(name)}`, { method: 'DELETE' });
                    if (delRes.ok) {
                        showToast('🗑️ تم حذف الملف.', 'info', 2500);
                        loadAgentOutputs();
                    }
                });
            });
        });
    } catch (_) {
        targets.forEach(c => {
            c.innerHTML = '<div class="text-center py-3 text-danger small">تعذر تحميل سجل الملفات.</div>';
        });
    }
}

// ── 6.4 المحادثة الصوتية المباشرة (Gemini Live WS + Turn Fallback) ──
let voiceRecording = false;
let voiceMediaRecorder = null;
let voiceChunks = [];
let voiceStream = null;
let voiceAudioCtx = null;
let voiceProcessor = null;
let voiceSocket = null;
let voiceHistory = [];

function setVoiceUI(active, badgeText, badgeClass, statusText) {
    const btn = document.getElementById('btnToggleAgentVoice');
    const badge = document.getElementById('agentVoiceBadge');
    const statusEl = document.getElementById('agentVoiceStatusText');
    if (btn) btn.classList.toggle('is-recording', Boolean(active));
    if (badge) {
        badge.className = `badge ${badgeClass} rounded-pill px-3 py-1`;
        badge.textContent = badgeText;
    }
    if (statusEl) statusEl.textContent = statusText;
}

function appendVoiceLog(role, text, meta = '') {
    const logBox = document.getElementById('agentVoiceLog');
    if (!logBox) return;
    const emptyHint = logBox.querySelector('.text-center');
    if (emptyHint) emptyHint.remove();
    const div = document.createElement('div');
    div.className = `voice-msg ${role === 'user' ? 'is-user' : 'is-ai'}`;
    div.innerHTML = `<strong>${role === 'user' ? '🗣️ أنت:' : '🤖 الذكاء:'}</strong> ${escapeHtml(text)}${meta ? `<div class="small opacity-75 mt-1">${escapeHtml(meta)}</div>` : ''}`;
    logBox.appendChild(div);
    logBox.scrollTop = logBox.scrollHeight;
}

function speakArabicText(text) {
    const cb = document.getElementById('agentVoiceSpeakReply');
    if (!cb || !cb.checked || !('speechSynthesis' in window) || !text) return;
    try {
        window.speechSynthesis.cancel();
        const utt = new SpeechSynthesisUtterance(text);
        utt.lang = 'ar-SA';
        utt.rate = 1.0;
        const voices = window.speechSynthesis.getVoices() || [];
        const arVoice = voices.find(v => (v.lang || '').toLowerCase().startsWith('ar'));
        if (arVoice) utt.voice = arVoice;
        window.speechSynthesis.speak(utt);
    } catch (_) {}
}

function playPcm24kBase64(b64) {
    try {
        if (!voiceAudioCtx) {
            voiceAudioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
        }
        const binary = atob(b64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        const pcm16 = new Int16Array(bytes.buffer);
        const buffer = voiceAudioCtx.createBuffer(1, pcm16.length, 24000);
        const channel = buffer.getChannelData(0);
        for (let i = 0; i < pcm16.length; i++) channel[i] = pcm16[i] / 0x8000;
        const src = voiceAudioCtx.createBufferSource();
        src.buffer = buffer;
        src.connect(voiceAudioCtx.destination);
        src.start();
    } catch (_) {}
}

function stopVoiceAll() {
    voiceRecording = false;
    if (voiceMediaRecorder && voiceMediaRecorder.state !== 'inactive') {
        try { voiceMediaRecorder.stop(); } catch (_) {}
    }
    if (voiceProcessor) {
        try { voiceProcessor.disconnect(); } catch (_) {}
        voiceProcessor = null;
    }
    if (voiceStream) {
        voiceStream.getTracks().forEach(t => t.stop());
        voiceStream = null;
    }
    if (voiceSocket) {
        try { voiceSocket.emit('ai_voice_stop'); } catch (_) {}
    }
}

async function startTurnVoiceRecording() {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    voiceStream = stream;
    voiceChunks = [];
    const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
        ? 'audio/webm;codecs=opus'
        : (MediaRecorder.isTypeSupported('audio/webm') ? 'audio/webm' : '');
    voiceMediaRecorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);

    voiceMediaRecorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) voiceChunks.push(ev.data);
    };

    voiceMediaRecorder.onstop = async () => {
        const blob = new Blob(voiceChunks, { type: mimeType || 'audio/webm' });
        if (voiceStream) {
            voiceStream.getTracks().forEach(t => t.stop());
            voiceStream = null;
        }
        if (blob.size < 400) {
            setVoiceUI(false, 'جاهز', 'bg-secondary', 'التسجيل قصير جداً — اضغط وحاول مرة أخرى.');
            return;
        }
        setVoiceUI(false, 'جاري التحليل...', 'bg-warning text-dark', '⏳ جاري إرسال الصوت وتحليله بمفاتيح الذكاء...');
        try {
            const voiceMode = (document.getElementById('agentVoiceMode')?.value || 'turn');
            const fd = new FormData();
            fd.append('audio', blob, 'voice.webm');
            fd.append('useRag', document.getElementById('agentVoiceUseRag').checked ? '1' : '0');
            fd.append('provider', voiceMode === 'groq_turn' ? 'groq' : 'auto');
            fd.append('history', JSON.stringify(voiceHistory.slice(-6)));

            const res = await fetch(`${AGENT_API}/voice/turn`, { method: 'POST', body: fd });
            const data = await res.json();
            if (!res.ok || !data.success) {
                throw new Error(data.error || 'تعذر تحليل الصوت');
            }
            if (data.transcript) {
                appendVoiceLog('user', data.transcript);
                voiceHistory.push({ role: 'user', content: data.transcript });
            }
            const metaStr = `${data.key_name || ''} • ${data.model || ''} (${data.elapsed_seconds || 0}ث)`;
            appendVoiceLog('ai', data.reply || '', metaStr);
            voiceHistory.push({ role: 'assistant', content: data.reply || '' });
            speakArabicText(data.reply || '');
            setVoiceUI(false, 'جاهز', 'bg-success', '✅ تم الرد — اضغط للتحدث مجدداً.');
        } catch (err) {
            showToast(`❌ ${escapeHtml(err.message)}`, 'error', 5000);
            setVoiceUI(false, 'خطأ', 'bg-danger', `❌ ${err.message}`);
        }
    };

    voiceMediaRecorder.start();
    voiceRecording = true;
    setVoiceUI(true, 'يسجّل الآن', 'bg-danger', '🔴 تحدث الآن... ثم اضغط لإيقاف التسجيل وإرسال سؤالك.');
}

async function startLiveWsVoice() {
    if (typeof io === 'undefined') {
        showToast('⚠️ Socket.IO غير متاح — تم التبديل للوضع الصوتي السريع.', 'info', 4000);
        document.getElementById('agentVoiceMode').value = 'turn';
        return startTurnVoiceRecording();
    }
    if (!voiceSocket) {
        voiceSocket = io();
        voiceSocket.on('ai_voice_event', async (msg) => {
            if (!msg) return;
            if (msg.type === 'ready') {
                setVoiceUI(true, 'متصل مباشرة', 'bg-success', `🟢 متصل بـ Gemini Live (${msg.key_name || ''}) — تحدث الآن`);
                try {
                    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
                    voiceStream = stream;
                    voiceAudioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
                    const src = voiceAudioCtx.createMediaStreamSource(stream);
                    voiceProcessor = voiceAudioCtx.createScriptProcessor(4096, 1, 1);
                    voiceProcessor.onaudioprocess = (e) => {
                        if (!voiceRecording || !voiceSocket) return;
                        const input = e.inputBuffer.getChannelData(0);
                        const pcm16 = new Int16Array(input.length);
                        for (let i = 0; i < input.length; i++) {
                            pcm16[i] = Math.max(-1, Math.min(1, input[i])) * 0x7fff;
                        }
                        const bytes = new Uint8Array(pcm16.buffer);
                        let bin = '';
                        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
                        voiceSocket.emit('ai_voice_audio', { data: btoa(bin) });
                    };
                    src.connect(voiceProcessor);
                    voiceProcessor.connect(voiceAudioCtx.destination);
                } catch (micErr) {
                    stopVoiceAll();
                    setVoiceUI(false, 'خطأ', 'bg-danger', `تعذر فتح الميكروفون: ${micErr.message}`);
                }
            } else if (msg.type === 'audio' && msg.data) {
                playPcm24kBase64(msg.data);
            } else if (msg.type === 'text' && msg.data) {
                appendVoiceLog('ai', msg.data, 'Gemini Live WS');
            } else if (msg.type === 'fallback') {
                stopVoiceAll();
                showToast(`ℹ️ ${escapeHtml(msg.message)}`, 'info', 6000);
                document.getElementById('agentVoiceMode').value = 'turn';
                setVoiceUI(false, 'تم التبديل للسريع', 'bg-warning text-dark', 'اضغط على الميكروفون للتسجيل في الوضع السريع المتوافق.');
            } else if (msg.type === 'error') {
                stopVoiceAll();
                setVoiceUI(false, 'خطأ', 'bg-danger', `❌ ${msg.message}`);
            } else if (msg.type === 'closed') {
                if (voiceRecording) {
                    stopVoiceAll();
                    setVoiceUI(false, 'غير متصل', 'bg-secondary', 'تم إغلاق الجلسة الصوتية.');
                }
            }
        });
    }

    voiceRecording = true;
    setVoiceUI(true, 'جاري الاتصال...', 'bg-warning text-dark', '⏳ جاري الاتصال بـ Gemini Live عبر مفاتيح الذكاء...');
    voiceSocket.emit('ai_voice_start', { voice: 'Puck' });
}

const btnToggleAgentVoice = document.getElementById('btnToggleAgentVoice');
if (btnToggleAgentVoice) {
    btnToggleAgentVoice.addEventListener('click', async () => {
        const mode = document.getElementById('agentVoiceMode').value || 'turn';
        if (voiceRecording) {
            if ((mode === 'turn' || mode === 'groq_turn') && voiceMediaRecorder && voiceMediaRecorder.state !== 'inactive') {
                voiceRecording = false;
                voiceMediaRecorder.stop();
            } else {
                stopVoiceAll();
                setVoiceUI(false, 'غير متصل', 'bg-secondary', 'تم إيقاف المحادثة الصوتية.');
            }
            return;
        }
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error('المتصفح لا يدعم الوصول إلى الميكروفون.');
            }
            if (mode === 'live_ws') {
                await startLiveWsVoice();
            } else {
                await startTurnVoiceRecording();
            }
        } catch (err) {
            stopVoiceAll();
            showToast(`❌ ${escapeHtml(err.message)}`, 'error', 5000);
            setVoiceUI(false, 'خطأ', 'bg-danger', `تعذر بدء التسجيل: ${err.message}`);
        }
    });
}

const btnClearVoiceLog = document.getElementById('btnClearVoiceLog');
if (btnClearVoiceLog) {
    btnClearVoiceLog.addEventListener('click', () => {
        voiceHistory = [];
        const logBox = document.getElementById('agentVoiceLog');
        if (logBox) {
            logBox.innerHTML = '<div class="text-center text-muted small py-3">لم تبدأ محادثة صوتية بعد.</div>';
        }
    });
}

// ── 6.5 فحص جاهزية خدمات الوكيل الذكي ──
async function loadAgentCapabilities() {
    const el = document.getElementById('agentCapabilitiesDetail');
    if (!el) return;
    try {
        const res = await fetch(`${AGENT_API}/capabilities`);
        const data = await res.json();
        if (!data.success) return;
        const c = data.capabilities || {};
        const groqHints = Array.isArray(c.groqHints) && c.groqHints.length ? ` (${c.groqHints.join('، ')})` : '';
        const groqLabel = c.groq ? `Groq AI (${c.groqKeysCount || 1} مفاتيح)` : 'Groq AI';
        const items = [
            [groqLabel, c.groq],
            ['captionless CLI', c.captionless],
            ['Trafilatura', c.trafilatura],
            ['BeautifulSoup (بديل)', true],
            ['Playwright (JS)', c.playwright],
            ['ReportLab PDF', c.reportlab],
            ['Pillow PDF (بديل)', true],
            ['WebSockets (Live)', c.websockets],
            ['Socket.IO Bridge', c.liveSocketIO],
            ['FFmpeg', c.ffmpeg],
            ['Node.js', c.node],
            ['Arabic Reshaper', c.arabicReshaper],
        ];
        const groqMeta = c.groq
            ? `<div class="small text-muted mt-2">🚀 <strong>مفاتيح Groq جاهزة${escapeHtml(groqHints)}</strong> — الدردشة: <code>${escapeHtml(c.groqChatModel || 'openai/gpt-oss-120b')}</code> • السريع: <code>${escapeHtml(c.groqFastModel || 'openai/gpt-oss-20b')}</code> • الصوت: <code>${escapeHtml(c.groqWhisperModel || 'whisper-large-v3')}</code></div>`
            : '';
        el.innerHTML = `<div class="cap-grid">${items.map(([label, ok]) => `
            <div class="cap-item">
                <span>${escapeHtml(label)}</span>
                <span class="badge ${ok ? 'bg-success' : 'bg-secondary'} rounded-pill">${ok ? 'جاهز' : 'اختياري'}</span>
            </div>`).join('')}</div>
            ${groqMeta}
            <div class="small text-muted mt-2">📁 الملفات المستخرجة/المُنشأة المحفوظة: <strong>${data.outputsCount || 0}</strong></div>`;
    } catch (_) {
        el.innerHTML = '<div class="text-danger small">تعذر جلب حالة القدرات.</div>';
    }
}

// ── التهيئة ──
window.addEventListener('DOMContentLoaded', () => {
    loadSessionData(true);
    loadStatus();
    loadAgentCapabilities();
    setInterval(loadStatus, 30000);
});
