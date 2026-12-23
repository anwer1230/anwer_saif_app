let chatHistory = [];
let allDocuments = [];
const API_BASE = '/api/doc_chat_rag';

// ============ التبويبات ============
document.querySelectorAll('.tab').forEach(tab => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
    tab.classList.add('active');
    document.getElementById(tab.dataset.tab + '-tab').classList.add('active');
    if (tab.dataset.tab === 'keys') loadStatus();
  });
});

// ============ رفع الملفات ============
document.getElementById('file-input').addEventListener('change', async (e) => {
  const files = e.target.files;
  if (!files.length) return;
  const formData = new FormData();
  for (const f of files) formData.append('files', f);

  const status = document.getElementById('upload-status');
  status.innerHTML = '⏳ جاري الرفع + التقطيع + التضمين... (قد يستغرق وقتاً)';

  try {
    const res = await fetch(`${API_BASE}/upload`, { method: 'POST', body: formData });
    const data = await res.json();
    let html = '';
    if (data.documents?.length) {
      html += `✅ ${data.documents.length} ملف قبل:<br>`;
      html += data.documents.map(d =>
        `&nbsp;&nbsp;• <b>${escapeHtml(d.name)}</b> — ${d.wordCount.toLocaleString()} كلمة → ${d.chunkCount} مقطع`
      ).join('<br>');
    }
    if (data.rejected?.length) {
      html += `<br>⚠️ مرفوض:<br>` + data.rejected.map(r =>
        `&nbsp;&nbsp;• ${escapeHtml(r.name)}: ${escapeHtml(r.reason)}`
      ).join('<br>');
    }
    if (data.error && !html) {
      html = `❌ ${escapeHtml(data.error)}`;
    }
    status.innerHTML = html;
    e.target.value = '';
    await loadDocuments();
    await loadStatus();
  } catch (err) {
    status.innerHTML = `❌ ${escapeHtml(err.message)}`;
  }
});

// ============ لصق ============
document.getElementById('paste-btn').addEventListener('click', async () => {
  const name = document.getElementById('paste-name').value;
  const text = document.getElementById('paste-text').value;
  const statusEl = document.getElementById('upload-status');
  if (!text.trim()) {
    statusEl.innerHTML = '⚠️ الصق نصاً أولاً';
    return;
  }

  const words = text.trim().split(/\s+/).filter(Boolean).length;
  if (words > 20000) {
    statusEl.innerHTML = `❌ ${words.toLocaleString()} كلمة > 20,000`;
    return;
  }

  try {
    const res = await fetch(`${API_BASE}/paste`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, text })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error);
    document.getElementById('paste-name').value = '';
    document.getElementById('paste-text').value = '';
    wordCounter.textContent = '📊 0 / 20,000 كلمة';
    wordCounter.style.color = '#94a3b8';
    await loadDocuments();
    await loadStatus();
    statusEl.innerHTML = `✅ حُفظ: <b>${escapeHtml(data.document.name)}</b> — ${data.document.wordCount.toLocaleString()} كلمة → ${data.document.chunkCount} مقطع`;
  } catch (err) {
    statusEl.innerHTML = '❌ ' + escapeHtml(err.message);
  }
});

// ============ المستندات ============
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
    });
  });
}

// ============ المحادثة مع Streaming ============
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

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let fullText = '';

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

          if (data.type === 'delta') {
            fullText += data.text;
            assistantEl.textContent = fullText;
            assistantEl.classList.remove('loading');
            scrollToBottom();
          }
          else if (data.type === 'stage') {
            if (!fullText) {
              assistantEl.textContent = data.stage === 'retrieving'
                ? '🔍 جاري البحث في المستندات...'
                : '💭 جاري التوليد...';
            }
          }
          else if (data.type === 'sources') {
            renderSources(sourcesEl, data.sources);
          }
          else if (data.type === 'error') {
            assistantEl.textContent = (fullText ? fullText + '\n\n' : '') + `❌ ${data.error}`;
            assistantEl.classList.remove('loading');
          }
          else if (data.type === 'done') {
            assistantEl.textContent = data.fullText || fullText;
            assistantEl.classList.remove('loading');
          }
        } catch (e) { /* ignore */ }
      }
    }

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
  container.innerHTML = `<div class="sources-label">📎 المصادر المسترجعة:</div>${html}`;
}

function scrollToBottom() {
  const c = document.getElementById('chat-messages');
  c.scrollTop = c.scrollHeight;
}

// ============ الحالة ============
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
    detail.innerHTML = `
      <div class="stat-row">📄 المستندات: <b>${data.stats.documents}</b></div>
      <div class="stat-row">✂️ المقاطع (Chunks): <b>${data.stats.chunks}</b></div>
      <div class="stat-row">📏 الحد لكل ملف: <b>${data.limits.maxWordsPerFile.toLocaleString()} كلمة</b></div>
      <div class="stat-row">🧩 حجم المقطع: <b>${data.limits.chunkWords} كلمة</b></div>
      <div class="stat-row">🎯 Top-K: <b>${data.limits.topKChunks}</b></div>
      <div class="stat-row">📊 عتبة السياق الكامل: <b>${data.limits.smallContextThreshold.toLocaleString()} حرف</b></div>
    `;
  } catch (err) { console.error(err); }
}

// ============ أدوات ============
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

// ============ عداد الكلمات ============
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

// ============ التهيئة ============
loadDocuments();
loadStatus();
setInterval(loadStatus, 30000);
