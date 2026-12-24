let chatHistory = [];
let allDocuments = [];
const API_BASE = '/api/doc_chat_rag';

// ============ التبويبات ============
function switchToTab(tabName) {
  const targetBtn = document.querySelector(`.tab[data-tab="${tabName}"]`);
  const targetPanel = document.getElementById(tabName + '-tab');
  if (!targetBtn || !targetPanel) return;
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  targetBtn.classList.add('active');
  targetPanel.classList.add('active');
  if (tabName === 'keys') loadStatus();
}

document.querySelectorAll('.tab').forEach(tab => {
  tab.addEventListener('click', () => switchToTab(tab.dataset.tab));
});

// ==================== 🍞 نظام Toast ====================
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
  toast.className = `toast toast-${type}`;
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
  setTimeout(() => toast.remove(), 350);
}

// ==================== 📊 Progress Toast ====================
function createProgressToast(title) {
  const container = ensureToastContainer();
  const toast = document.createElement('div');
  toast.className = 'toast toast-progress toast-in';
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
      const safePct = Math.max(0, Math.min(100, percent));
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
    },
    isClosed() {
      return closed;
    }
  };
}

// ==================== SSE Reader ====================
async function readSSE(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split('\n\n');
    buffer = events.pop();
    for (const evt of events) {
      const dataLine = evt.split('\n').find(l => l.startsWith('data:'));
      if (!dataLine) continue;
      try {
        const data = JSON.parse(dataLine.slice(5).trim());
        onEvent(data);
      } catch (e) { /* skip malformed line */ }
    }
  }
}

// ==================== 📤 رفع الملفات (مع SSE Progress) ====================
document.getElementById('file-input').addEventListener('change', async (e) => {
  const files = Array.from(e.target.files);
  if (!files.length) return;

  const formData = new FormData();
  for (const f of files) formData.append('files', f);

  const uploadStatus = document.getElementById('upload-status');
  uploadStatus.innerHTML = '⏳ جاري رفع الملفات وتجهيزها...';
  const progress = createProgressToast(`⏳ جاري رفع ${files.length} ملف...`);
  e.target.value = '';

  try {
    const res = await fetch(`${API_BASE}/upload`, { method: 'POST', body: formData });

    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({ error: 'فشل الاتصال' }));
      const msg = `❌ ${escapeHtml(err.error || 'خطأ غير معروف')}`;
      uploadStatus.innerHTML = msg;
      progress.fail(msg);
      return;
    }

    let totalFiles = files.length;
    let streamError = null;
    const accepted = [];
    const rejected = [];

    await readSSE(res, (data) => {
      switch (data.type) {
        case 'start':
          totalFiles = data.totalFiles;
          progress.update(`⏳ معالجة ${totalFiles} ملف...`, 5, '');
          break;

        case 'file-start': {
          const basePercent = ((data.fileIndex - 1) / totalFiles) * 100;
          progress.update(
            `📄 ملف ${data.fileIndex}/${data.totalFiles}: ${data.file}`,
            Math.round(basePercent),
            'جاري البدء...'
          );
          break;
        }

        case 'stage': {
          const basePercent = ((data.fileIndex - 1) / totalFiles) * 100;
          const fileWeight = 100 / totalFiles;
          if (data.stage === 'extracting') {
            progress.update(
              `📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`,
              Math.round(basePercent + fileWeight * 0.1),
              '🔍 استخراج النص...'
            );
          } else if (data.stage === 'chunking') {
            progress.update(
              `📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`,
              Math.round(basePercent + fileWeight * 0.2),
              `✂️ تقطيع إلى ${data.chunkCount} مقطع`
            );
          } else if (data.stage === 'embedding') {
            progress.update(
              `📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`,
              Math.round(basePercent + fileWeight * 0.3),
              `🧠 توليد Embeddings (0/${data.total})`
            );
          }
          break;
        }

        case 'embed-progress': {
          const basePercent = ((data.fileIndex - 1) / totalFiles) * 100;
          const fileWeight = 100 / totalFiles;
          const embedProgress = 0.3 + (data.percent / 100) * 0.65;
          progress.update(
            `📄 ${data.fileIndex}/${data.totalFiles}: ${data.file}`,
            Math.round(basePercent + fileWeight * embedProgress),
            `🧠 توليد Embeddings (${data.done}/${data.total})`
          );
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

    if (streamError && accepted.length === 0) {
      const html = `❌ <b>فشل الرفع:</b> ${escapeHtml(streamError)}`;
      uploadStatus.innerHTML = html;
      progress.fail(html);
      return;
    }

    if (accepted.length > 0) {
      let html = `🎉 <b>تم رفع ${accepted.length} ملف بنجاح!</b><br>`;
      html += `<small>✅ تم التقطيع والتضمين وإيصاله للذكاء الاصطناعي — جاهز للأسئلة</small><br><br>`;
      html += accepted.map(d =>
        `&nbsp;• <b>${escapeHtml(d.name)}</b> — ${d.wordCount.toLocaleString()} كلمة → ${d.chunkCount} مقطع`
      ).join('<br>');

      if (rejected.length > 0) {
        html += `<br><br>⚠️ <b>ملفات مرفوضة (${rejected.length}):</b><br>`;
        html += rejected.map(r =>
          `&nbsp;• ${escapeHtml(r.name)}: ${escapeHtml(r.reason || r.error)}`
        ).join('<br>');
      }
      html += `<div class="toast-actions"><button type="button" class="toast-action-btn" data-go-chat="1">💬 اذهب للمحادثة الآن</button></div>`;
      uploadStatus.innerHTML = `✅ تم رفع ${accepted.length} ملف بنجاح — جاهز للرد على أسئلتك.`;
      progress.finish(html, (toastEl) => {
        const goBtn = toastEl.querySelector('[data-go-chat]');
        if (goBtn) {
          goBtn.addEventListener('click', () => {
            switchToTab('chat');
            removeToast(toastEl);
          });
        }
      });
    } else {
      let html = `❌ <b>لم يُرفع أي ملف</b><br>`;
      html += rejected.map(r =>
        `• ${escapeHtml(r.name)}: ${escapeHtml(r.reason || r.error)}`
      ).join('<br>');
      uploadStatus.innerHTML = html;
      progress.fail(html);
    }

    await loadDocuments();
    await loadStatus();

  } catch (err) {
    const html = `❌ ${escapeHtml(err.message)}`;
    uploadStatus.innerHTML = html;
    progress.fail(html);
  }
});

// ==================== 📝 لصق نص (مع SSE Progress) ====================
document.getElementById('paste-btn').addEventListener('click', async () => {
  const nameInput = document.getElementById('paste-name');
  const textInput = document.getElementById('paste-text');
  const name = nameInput.value;
  const text = textInput.value;

  if (!text.trim()) {
    showToast('⚠️ الصق نصاً أولاً', 'info', 3000);
    return;
  }

  const words = text.trim().split(/\s+/).filter(Boolean).length;
  if (words > 20000) {
    showToast(`❌ ${words.toLocaleString()} كلمة > الحد 20,000`, 'error', 5000);
    return;
  }

  const progress = createProgressToast('📝 جاري حفظ النص...');

  try {
    const res = await fetch(`${API_BASE}/paste`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, text })
    });

    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({ error: 'فشل الاتصال' }));
      progress.fail(`❌ ${escapeHtml(err.error || 'خطأ غير معروف')}`);
      return;
    }

    let docData = null;
    let streamError = null;

    await readSSE(res, (data) => {
      switch (data.type) {
        case 'stage':
          if (data.stage === 'chunking') {
            progress.update('📝 جاري حفظ النص...', 20, '✂️ تقطيع النص...');
          } else if (data.stage === 'embedding') {
            progress.update(
              '📝 جاري حفظ النص...',
              30,
              `🧠 توليد Embeddings (0/${data.total})`
            );
          }
          break;

        case 'embed-progress':
          progress.update(
            '📝 جاري حفظ النص...',
            Math.round(30 + (data.percent / 100) * 65),
            `🧠 توليد Embeddings (${data.done}/${data.total})`
          );
          break;

        case 'done':
          docData = data.document;
          break;

        case 'error':
          streamError = data.error || 'خطأ غير معروف';
          break;
      }
    });

    if (streamError) {
      progress.fail(`❌ ${escapeHtml(streamError)}`);
      return;
    }

    if (docData) {
      nameInput.value = '';
      textInput.value = '';
      wordCounter.textContent = '📊 0 / 20,000 كلمة';
      wordCounter.style.color = '#94a3b8';

      const inlinePasteMsg = document.getElementById('paste-status');
      if (inlinePasteMsg) {
        inlinePasteMsg.innerHTML = `✅ تم حفظ <b>${escapeHtml(docData.name)}</b> وإيصاله للذكاء الاصطناعي (${docData.wordCount.toLocaleString()} كلمة → ${docData.chunkCount} مقطع) — جاهز للأسئلة!`;
      }

      progress.finish(`
        🎉 <b>تم حفظ النص بنجاح!</b><br>
        <small>✅ تم إيصال النص وتجهيزه للذكاء الاصطناعي — جاهز للرد على أي سؤال من هذا النص</small><br><br>
        📄 <b>${escapeHtml(docData.name)}</b><br>
        📊 ${docData.wordCount.toLocaleString()} كلمة → ${docData.chunkCount} مقطع
        <div class="toast-actions"><button type="button" class="toast-action-btn" data-go-chat="1">💬 اذهب للمحادثة واسأل أي شيء</button></div>
      `, (toastEl) => {
        const goBtn = toastEl.querySelector('[data-go-chat]');
        if (goBtn) {
          goBtn.addEventListener('click', () => {
            switchToTab('chat');
            removeToast(toastEl);
          });
        }
      });

      await loadDocuments();
      await loadStatus();
    }

  } catch (err) {
    progress.fail(`❌ ${escapeHtml(err.message)}`);
  }
});

// ==================== المستندات ====================
async function loadDocuments() {
  const res = await fetch(`${API_BASE}/documents`);
  const data = await res.json();
  allDocuments = data.documents || [];

  const list = document.getElementById('docs-list');
  const statsBar = document.getElementById('stats-bar');

  if (allDocuments.length === 0) {
    list.innerHTML = '<div class="empty-state">لا توجد مستندات</div>';
    statsBar.innerHTML = '';
    return;
  }

  const totalWords = allDocuments.reduce((s, d) => s + d.wordCount, 0);
  const totalChunks = allDocuments.reduce((s, d) => s + d.chunkCount, 0);
  statsBar.innerHTML = `
    <div class="stats-inline">
      📊 ${allDocuments.length} مستند • ${totalWords.toLocaleString()} كلمة • ${totalChunks} مقطع
    </div>`;

  list.innerHTML = allDocuments.map(doc => `
    <div class="doc-item">
      <div class="doc-info">
        <div class="doc-name">📄 ${escapeHtml(doc.name)}</div>
        <div class="doc-meta">${doc.wordCount.toLocaleString()} كلمة • ${doc.chunkCount} مقطع • ${formatSize(doc.size)}</div>
      </div>
      <button class="doc-delete" data-id="${escapeHtml(doc.id)}" title="حذف">🗑️</button>
    </div>
  `).join('');

  list.querySelectorAll('.doc-delete').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!btn.dataset.armed) {
        btn.dataset.armed = '1';
        const orig = btn.textContent;
        btn.textContent = 'تأكيد؟';
        setTimeout(() => {
          if (btn.dataset.armed) {
            delete btn.dataset.armed;
            btn.textContent = orig;
          }
        }, 3000);
        return;
      }
      await fetch(`${API_BASE}/documents/` + encodeURIComponent(btn.dataset.id), { method: 'DELETE' });
      await loadDocuments();
      await loadStatus();
      showToast('🗑️ تم حذف المستند', 'info', 2500);
    });
  });
}

// ==================== المحادثة مع Streaming ====================
document.getElementById('send-btn').addEventListener('click', sendMessage);
document.getElementById('chat-input').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});
document.getElementById('clear-chat').addEventListener('click', () => {
  chatHistory = [];
  document.getElementById('chat-messages').innerHTML = '';
  showToast('🗑️ تم مسح المحادثة', 'info', 2000);
});

async function sendMessage() {
  const input = document.getElementById('chat-input');
  const message = input.value.trim();
  if (!message) return;

  const mode = document.querySelector('input[name="mode"]:checked').value;
  addMessage('user', message);
  input.value = '';
  input.focus();

  const { el: assistantEl, sourcesEl } = addAssistantMessage();

  try {
    const res = await fetch(`${API_BASE}/chat/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, mode, history: chatHistory })
    });

    if (!res.ok) {
      const err = await res.json();
      assistantEl.textContent = `❌ ${err.error}`;
      assistantEl.classList.remove('loading');
      return;
    }

    let fullText = '';
    await readSSE(res, (data) => {
      if (data.type === 'delta') {
        fullText += data.text;
        assistantEl.textContent = fullText;
        assistantEl.classList.remove('loading');
        scrollToBottom();
      } else if (data.type === 'stage' && !fullText) {
        assistantEl.textContent = data.stage === 'retrieving'
          ? '🔍 جاري البحث في المستندات...'
          : '💭 جاري التوليد...';
      } else if (data.type === 'sources') {
        renderSources(sourcesEl, data.sources);
      } else if (data.type === 'error') {
        assistantEl.textContent = (fullText ? fullText + '\n\n' : '') + `❌ ${data.error}`;
        assistantEl.classList.remove('loading');
      } else if (data.type === 'done') {
        assistantEl.textContent = data.fullText || fullText;
        assistantEl.classList.remove('loading');
      }
    });

    chatHistory.push({ role: 'user', content: message });
    chatHistory.push({ role: 'assistant', content: fullText });
    if (chatHistory.length > 12) chatHistory = chatHistory.slice(-12);

  } catch (err) {
    assistantEl.textContent = `❌ ${err.message}`;
    assistantEl.classList.remove('loading');
  }
}

function addMessage(role, content) {
  const container = document.getElementById('chat-messages');
  const div = document.createElement('div');
  div.className = `message ${role}`;
  div.textContent = content;
  container.appendChild(div);
  scrollToBottom();
  return div;
}

function addAssistantMessage() {
  const container = document.getElementById('chat-messages');
  const wrapper = document.createElement('div');
  wrapper.className = 'assistant-wrapper';

  const el = document.createElement('div');
  el.className = 'message assistant loading';
  el.textContent = '💭 جاري التفكير...';

  const sourcesEl = document.createElement('div');
  sourcesEl.className = 'sources';

  wrapper.appendChild(el);
  wrapper.appendChild(sourcesEl);
  container.appendChild(wrapper);
  scrollToBottom();

  return { el, sourcesEl };
}

function renderSources(container, sources) {
  if (!sources || sources.length === 0) return;

  if (sources[0]?.type === 'full') {
    container.innerHTML = `<div class="source-tag full">📚 سياق كامل: ${sources[0].documents.map(d => escapeHtml(d)).join('، ')}</div>`;
    return;
  }

  const html = sources.map((s, i) => `
    <div class="source-tag" title="${escapeHtml(s.preview || '')}">
      <span class="source-num">${i + 1}</span>
      <span class="source-doc">${escapeHtml(s.document || '')}</span>
      <span class="source-score">${(s.score * 100).toFixed(0)}%</span>
    </div>
  `).join('');
  container.innerHTML = `<div class="sources-label">📎 المصادر:</div>${html}`;
}

function scrollToBottom() {
  const c = document.getElementById('chat-messages');
  c.scrollTop = c.scrollHeight;
}

// ==================== الحالة ====================
async function loadStatus() {
  try {
    const res = await fetch(`${API_BASE}/status`);
    const data = await res.json();

    const statusEl = document.getElementById('status');
    if (data.activeKeys === 0) {
      statusEl.className = 'status error';
      statusEl.textContent = '⚠️ المفاتيح مستنفدة';
    } else if (data.activeKeys < data.totalKeys) {
      statusEl.className = 'status warn';
      statusEl.textContent = `🔑 ${data.activeKeys}/${data.totalKeys}`;
    } else {
      statusEl.className = 'status ok';
      statusEl.textContent = `✅ ${data.activeKeys}/${data.totalKeys}`;
    }

    const list = document.getElementById('keys-list');
    list.innerHTML = data.keys.map(k => `
      <div class="key-item">
        <span class="key-index">مفتاح #${k.index + 1}</span>
        <span class="key-status ${k.exhausted ? 'exhausted' : 'active'}">
          ${k.exhausted ? '❌ مستنفد' : '✅ نشط'}
        </span>
      </div>
    `).join('');

    const detail = document.getElementById('stats-detail');
    const batchLine = data.limits.embedBatchSize
      ? `<div class="stat-row">📦 حجم الدفعة: <b>${data.limits.embedBatchSize} مقطع</b></div>`
      : '';
    const modelsLine = data.models
      ? `<div class="stat-row">🤖 نموذج المحادثة: <b>${escapeHtml(data.models.chat)}</b></div>
         <div class="stat-row">🧠 نموذج التضمين: <b>${escapeHtml(data.models.embed)}</b></div>`
      : '';
    detail.innerHTML = `
      <div class="stat-row">📄 المستندات: <b>${data.stats.documents}</b></div>
      <div class="stat-row">✂️ المقاطع: <b>${data.stats.chunks}</b></div>
      <div class="stat-row">📏 الحد: <b>${data.limits.maxWordsPerFile.toLocaleString()} كلمة/ملف</b></div>
      <div class="stat-row">🧩 حجم المقطع: <b>${data.limits.chunkWords} كلمة</b></div>
      <div class="stat-row">🎯 Top-K: <b>${data.limits.topKChunks}</b></div>
      <div class="stat-row">📊 عتبة السياق الكامل: <b>${data.limits.smallContextThreshold.toLocaleString()} حرف</b></div>
      ${batchLine}
      ${modelsLine}
    `;
  } catch (err) { console.error(err); }
}

// ==================== أدوات ====================
function escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str || '';
  return div.innerHTML;
}
function formatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1048576).toFixed(1) + ' MB';
}

// ==================== عداد الكلمات + مكان إشعار لصق النص ====================
const pasteTextArea = document.getElementById('paste-text');
const wordCounter = document.createElement('div');
wordCounter.className = 'word-counter';
wordCounter.textContent = '📊 0 / 20,000 كلمة';
pasteTextArea.parentNode.insertBefore(wordCounter, pasteTextArea.nextSibling);
pasteTextArea.addEventListener('input', () => {
  const words = pasteTextArea.value.trim().split(/\s+/).filter(Boolean).length;
  wordCounter.textContent = `📊 ${words.toLocaleString()} / 20,000 كلمة`;
  wordCounter.style.color = words > 20000 ? '#f87171' : '#94a3b8';
});

const pasteBtn = document.getElementById('paste-btn');
const pasteStatusEl = document.createElement('div');
pasteStatusEl.id = 'paste-status';
pasteStatusEl.className = 'paste-status';
pasteBtn.parentNode.insertBefore(pasteStatusEl, pasteBtn.nextSibling);

// ==================== التهيئة ====================
loadDocuments();
loadStatus();
setInterval(loadStatus, 30000);
