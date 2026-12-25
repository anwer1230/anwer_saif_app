(() => {
  let deck = null;
  let themes = [];
  const $ = (id) => document.getElementById(id);

  function toast(msg, kind = "success") {
    const host = $("sfToastHost");
    if (!host) return;
    const el = document.createElement("div");
    el.className = `sf-toast ${kind}`;
    el.textContent = msg;
    host.appendChild(el);
    setTimeout(() => el.remove(), 4500);
  }

  function hasMixedBidi(str) {
    return /[\u0600-\u06FF]/.test(str || "") && /[A-Za-z]/.test(str || "");
  }

  function setBusy(btn, busy, label) {
    if (!btn) return;
    if (busy) {
      btn.dataset.orig = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = label || "جاري المعالجة...";
    } else {
      btn.disabled = false;
      if (btn.dataset.orig) btn.innerHTML = btn.dataset.orig;
    }
  }

  function populateThemes(list) {
    themes = list || themes;
    const sel = $("sfThemeSelect");
    sel.innerHTML = "";
    themes.forEach((t) => {
      const opt = document.createElement("option");
      opt.value = t.name;
      opt.textContent = t.label || t.name;
      sel.appendChild(opt);
    });
    if (deck?.theme?.name) sel.value = deck.theme.name;
  }

  function renderPreview() {
    const list = $("sfPreviewList");
    list.innerHTML = "";
    if (!deck || !Array.isArray(deck.slides)) return;
    const t = deck.theme || { primary: "#065F46", secondary: "#10B981", accent: "#D97706", bg: "#F8FAFC", text: "#0F172A", cover_bg: "#064E3B", cover_text: "#FFFFFF" };
    let mixedSlides = 0;

    deck.slides.forEach((s, i) => {
      const isCover = (s.layout || "").toLowerCase() === "cover";
      const allText = [s.title, s.subtitle, s.quote, ...(s.bullets || [])].join(" ");
      const isMixed = hasMixedBidi(allText);
      if (isMixed) mixedSlides++;

      const card = document.createElement("div");
      card.className = "sf-slide-card";
      card.style.background = isCover ? t.cover_bg : t.bg;
      card.style.color = isCover ? t.cover_text : t.text;
      if (!isCover) card.style.borderTop = `5px solid ${t.primary}`;

      const tag = document.createElement("span");
      tag.className = "sf-slide-tag";
      tag.textContent = `${i + 1} • ${s.layout || "bullets"}${isMixed ? " • RTL/LTR" : ""}`;
      card.appendChild(tag);

      const h = document.createElement("h4");
      h.className = "sf-slide-title";
      h.style.color = isCover ? t.cover_text : t.primary;
      h.textContent = s.title || `شريحة ${i + 1}`;
      card.appendChild(h);

      if (s.subtitle) {
        const sub = document.createElement("p");
        sub.className = "sf-slide-sub";
        sub.textContent = s.subtitle;
        card.appendChild(sub);
      }

      if (s.layout === "stats" && Array.isArray(s.stats)) {
        const row = document.createElement("div");
        row.className = "sf-stats-row";
        s.stats.slice(0, 4).forEach((st) => {
          const box = document.createElement("div");
          box.className = "sf-stat-box";
          const v = document.createElement("div");
          v.className = "sf-stat-val";
          v.style.color = t.primary;
          v.textContent = st.value || "";
          const l = document.createElement("div");
          l.className = "sf-stat-lbl";
          l.textContent = st.label || "";
          box.append(v, l);
          row.appendChild(box);
        });
        card.appendChild(row);
      }

      if ((s.layout === "cards" || s.layout === "steps") && Array.isArray(s.cards)) {
        const row = document.createElement("div");
        row.className = "sf-stats-row";
        s.cards.slice(0, 4).forEach((c, ci) => {
          const box = document.createElement("div");
          box.className = "sf-stat-box";
          const v = document.createElement("div");
          v.className = "sf-stat-val";
          v.style.fontSize = "13px";
          v.style.color = t.primary;
          v.textContent = `${ci + 1}. ${c.title || ""}`;
          const l = document.createElement("div");
          l.className = "sf-stat-lbl";
          l.textContent = c.body || "";
          box.append(v, l);
          row.appendChild(box);
        });
        card.appendChild(row);
      }

      if (s.layout === "table" && s.table) {
        const tbl = document.createElement("table");
        tbl.className = "sf-mini-tbl";
        const thead = document.createElement("thead");
        const htr = document.createElement("tr");
        (s.table.headers || []).forEach((ht) => {
          const th = document.createElement("th");
          th.style.background = t.primary;
          th.textContent = ht;
          htr.appendChild(th);
        });
        thead.appendChild(htr);
        tbl.appendChild(thead);
        const tbody = document.createElement("tbody");
        (s.table.rows || []).slice(0, 5).forEach((r) => {
          const tr = document.createElement("tr");
          r.forEach((cell) => {
            const td = document.createElement("td");
            td.textContent = cell;
            tr.appendChild(td);
          });
          tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        card.appendChild(tbl);
      }

      if (s.quote) {
        const q = document.createElement("p");
        q.style.fontWeight = "700";
        q.style.fontSize = "15px";
        q.style.color = t.primary;
        q.style.textAlign = "center";
        q.style.margin = "auto 0";
        q.textContent = `« ${s.quote} »`;
        card.appendChild(q);
      } else if (Array.isArray(s.bullets) && s.bullets.length) {
        const ul = document.createElement("ul");
        ul.className = "sf-slide-bullets";
        s.bullets.slice(0, 5).forEach((b) => {
          const li = document.createElement("li");
          li.textContent = b;
          ul.appendChild(li);
        });
        card.appendChild(ul);
      }

      list.appendChild(card);
    });

    $("sfSlideCountBadge").textContent = `${deck.slides.length} شريحة`;
    $("sfBidiReport").textContent = `فحص Bidi: ${mixedSlides} شريحة تحتوي نصوصاً مختلطة عربي/إنجليزي — سيتم فصل اتجاه المقاطع تلقائياً عند التصدير.`;
  }

  function syncEditor() {
    $("sfJsonEditor").value = JSON.stringify(deck, null, 2);
    renderPreview();
  }

  async function loadSample() {
    try {
      const res = await fetch("/api/slideforge/sample");
      const data = await res.json();
      if (!data.success) throw new Error(data.error || "تعذر تحميل النموذج");
      deck = data.deck;
      populateThemes(data.themes);
      syncEditor();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // Subtabs
  document.querySelectorAll(".sf-subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".sf-subtab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.dataset.pane;
      $("sfPaneEditor").classList.toggle("active", target === "editor");
      $("sfPaneViewer").classList.toggle("active", target === "viewer");
    });
  });

  $("sfSampleBtn").addEventListener("click", () => { loadSample(); toast("تم تحميل نموذج العرض الاحترافي", "info"); });

  $("sfThemeSelect").addEventListener("change", () => {
    const found = themes.find((t) => t.name === $("sfThemeSelect").value);
    if (found && deck) {
      deck.theme = { ...found };
      syncEditor();
      toast(`تم تطبيق ثيم: ${found.label}`);
    }
  });

  $("sfApplyJsonBtn").addEventListener("click", () => {
    try {
      const parsed = JSON.parse($("sfJsonEditor").value);
      if (!parsed || !Array.isArray(parsed.slides)) throw new Error("يجب وجود مصفوفة slides");
      deck = parsed;
      renderPreview();
      toast("تم تحديث معاينة الشرائح");
    } catch (err) {
      toast(`خطأ في JSON: ${err.message}`, "error");
    }
  });

  $("sfConvertBtn").addEventListener("click", async () => {
    const text = $("sfRawText").value.trim();
    if (!text) { toast("يرجى كتابة أو لصق النص أولاً", "error"); return; }
    const btn = $("sfConvertBtn");
    setBusy(btn, true, "جاري التحويل...");
    try {
      const res = await fetch("/api/slideforge/convert", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, title: $("sfDeckTitle").value.trim(), theme: $("sfThemeSelect").value || "emerald" }),
      });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "فشل التحويل");
      deck = data.deck;
      syncEditor();
      toast(`تم بناء ${data.slide_count} شريحة بنجاح`);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  async function exportDeck(fmt) {
    try {
      deck = JSON.parse($("sfJsonEditor").value);
    } catch {
      toast("تأكد من صحة صيغة JSON قبل التصدير", "error");
      return;
    }
    const btn = fmt === "pdf" ? $("sfExportPdfBtn") : $("sfExportPptxBtn");
    setBusy(btn, true, fmt === "pdf" ? "جاري تصدير PDF..." : "جاري تصدير PPTX...");
    try {
      const res = await fetch("/api/slideforge/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ deck, format: fmt }),
      });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "فشل التصدير");
      const a = document.createElement("a");
      a.href = data.download_url;
      a.download = data.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast(`تم تصدير وتنزيل ${data.filename} بنجاح`);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy(btn, false);
    }
  }

  $("sfExportPptxBtn").addEventListener("click", () => exportDeck("pptx"));
  $("sfExportPdfBtn").addEventListener("click", () => exportDeck("pdf"));

  $("sfViewPptxBtn").addEventListener("click", async () => {
    const file = $("sfViewPptxInput").files[0];
    if (!file) { toast("اختر ملف .pptx أولاً", "error"); return; }
    const btn = $("sfViewPptxBtn");
    setBusy(btn, true, "جاري فحص الشرائح...");
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch("/api/slideforge/view_pptx", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "تعذر قراءة الملف");
      const meta = $("sfViewerMeta");
      meta.innerHTML = "";
      const info = document.createElement("span");
      info.textContent = `الملف: ${data.filename} • الشرائح: ${data.slide_count} • الكلمات: ${data.total_words} • الجداول: ${data.total_tables} • الصور: ${data.total_images} • شرائح مختلطة Bidi: ${data.mixed_bidi_slides}`;
      meta.appendChild(info);
      ["primary", "secondary", "accent"].forEach((k) => {
        if (data.theme?.[k]) {
          const sw = document.createElement("span");
          sw.className = "sf-swatch";
          sw.style.background = data.theme[k];
          sw.title = `${k}: ${data.theme[k]}`;
          meta.appendChild(sw);
        }
      });

      const grid = $("sfViewerSlides");
      grid.innerHTML = "";
      (data.slides || []).forEach((s) => {
        const wrap = document.createElement("div");
        wrap.className = "sf-vslide-wrap";
        const stage = document.createElement("div");
        stage.className = "sf-vslide-stage";
        stage.style.background = s.bg || "#f8fafc";
        (s.elements || []).forEach((el) => {
          const node = document.createElement("div");
          node.className = "sf-v-el";
          node.style.left = `${el.x}%`;
          node.style.top = `${el.y}%`;
          node.style.width = `${el.w}%`;
          node.style.height = `${el.h}%`;
          if (el.kind === "shape") {
            node.style.background = el.fill || "#1e3a8a";
          } else if (el.kind === "image" && el.data_uri) {
            const img = document.createElement("img");
            img.src = el.data_uri;
            img.style.width = "100%";
            img.style.height = "100%";
            img.style.objectFit = "cover";
            node.appendChild(img);
          } else if (el.kind === "table") {
            node.style.background = "#ffffff";
            node.style.border = "1px solid #94a3b8";
            node.style.color = "#0f172a";
            node.textContent = `جدول (${(el.rows || []).length} صف)`;
          } else if (el.kind === "text") {
            if (el.fill) node.style.background = el.fill;
            node.style.color = el.color || "#0f172a";
            node.style.fontWeight = el.bold ? "700" : "400";
            node.style.direction = el.rtl ? "rtl" : "ltr";
            node.textContent = el.text || "";
          }
          stage.appendChild(node);
        });
        const cap = document.createElement("div");
        cap.style.fontSize = "12px";
        cap.style.color = "#cbd5e1";
        cap.textContent = `شريحة ${s.index}: ${s.title}${s.has_mixed_bidi ? " (RTL/LTR)" : ""}`;
        wrap.append(stage, cap);
        grid.appendChild(wrap);
      });
      toast(`تمت معاينة ${data.slide_count} شريحة بنجاح`);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  $("sfExtractThemeBtn").addEventListener("click", async () => {
    const file = $("sfViewPptxInput").files[0];
    if (!file) { toast("اختر ملف .pptx لاستخراج ثيمه", "error"); return; }
    const btn = $("sfExtractThemeBtn");
    setBusy(btn, true, "جاري استخراج الألوان...");
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch("/api/slideforge/theme", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "تعذر الاستخراج");
      if (deck) {
        deck.theme = data.theme;
        syncEditor();
      }
      toast("تم استخراج الثيم وتطبيقه على العرض الحالي");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  loadSample();
})();
