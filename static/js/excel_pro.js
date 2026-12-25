(() => {
  let sheets = [
    {
      name: "تقرير الأداء",
      headers: ["الخدمة", "الكمية", "السعر (ر.س)", "الإجمالي (ر.س)"],
      rows: [
        ["ملف إنجاز إلكتروني", 4, 150, 600],
        ["تحليل نتائج مهاراتي", 6, 80, 480],
        ["تصميم عرض بوربوينت", 3, 200, 600],
        ["خطة علاجية وإثرائية", 5, 70, 350],
      ],
    },
  ];
  let activeIdx = 0;

  const $ = (id) => document.getElementById(id);

  function toast(msg, kind = "success") {
    const host = $("epToastHost");
    if (!host) return;
    const el = document.createElement("div");
    el.className = `ep-toast ${kind}`;
    el.textContent = msg;
    host.appendChild(el);
    setTimeout(() => el.remove(), 4500);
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

  function renderTabs() {
    const wrap = $("epSheetTabs");
    wrap.innerHTML = "";
    sheets.forEach((sh, i) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ep-tab${i === activeIdx ? " active" : ""}`;
      btn.textContent = sh.name;
      btn.addEventListener("click", () => {
        activeIdx = i;
        render();
      });
      wrap.appendChild(btn);
    });
  }

  function renderTable() {
    const wrap = $("epTableWrap");
    wrap.innerHTML = "";
    const sh = sheets[activeIdx];
    if (!sh) return;

    const tbl = document.createElement("table");
    tbl.className = "ep-table";
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    const corner = document.createElement("th");
    corner.className = "ep-row-idx";
    corner.textContent = "#";
    htr.appendChild(corner);

    sh.headers.forEach((h, ci) => {
      const th = document.createElement("th");
      const inp = document.createElement("input");
      inp.value = h;
      inp.addEventListener("input", (e) => { sh.headers[ci] = e.target.value; });
      th.appendChild(inp);
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    tbl.appendChild(thead);

    const tbody = document.createElement("tbody");
    sh.rows.forEach((row, ri) => {
      const tr = document.createElement("tr");
      const rno = document.createElement("td");
      rno.className = "ep-row-idx";
      rno.textContent = String(ri + 1);
      tr.appendChild(rno);

      sh.headers.forEach((_, ci) => {
        const td = document.createElement("td");
        const inp = document.createElement("input");
        inp.value = row[ci] !== undefined && row[ci] !== null ? String(row[ci]) : "";
        inp.addEventListener("input", (e) => { sh.rows[ri][ci] = e.target.value; });
        td.appendChild(inp);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
  }

  function render() {
    if (activeIdx >= sheets.length) activeIdx = Math.max(0, sheets.length - 1);
    renderTabs();
    renderTable();
  }

  $("epImageInput").addEventListener("change", (e) => {
    const f = e.target.files[0];
    $("epImageLabel").textContent = f ? `تم اختيار: ${f.name}` : "اختر صورة جدول (PNG / JPG / WebP) حتى 15MB";
  });

  $("epImportInput").addEventListener("change", (e) => {
    const f = e.target.files[0];
    $("epImportLabel").textContent = f ? `تم اختيار: ${f.name}` : "اختر ملف Excel أو CSV للتعديل وإعادة التنسيق";
  });

  $("epExtractImgBtn").addEventListener("click", async () => {
    const file = $("epImageInput").files[0];
    if (!file) { toast("يرجى اختيار صورة أولاً", "error"); return; }
    const btn = $("epExtractImgBtn");
    setBusy(btn, true, "جاري قراءة الجدول من الصورة...");
    try {
      const fd = new FormData();
      fd.append("image", file);
      fd.append("instruction", $("epImageNote").value.trim());
      const res = await fetch("/api/excel/extract_image", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "فشل الاستخراج");
      sheets = data.sheets;
      activeIdx = 0;
      render();
      toast(`تم استخراج ${sheets.length} ورقة عمل من الصورة بنجاح`);
    } catch (err) {
      toast(err.message || "خطأ غير متوقع", "error");
    } finally {
      setBusy(btn, false);
    }
  });

  async function extractFromText(useAi) {
    const text = $("epTextInput").value.trim();
    if (!text) { toast("يرجى لصق نص أو بيانات جدول أولاً", "error"); return; }
    const btn = useAi ? $("epExtractAiBtn") : $("epExtractTextBtn");
    setBusy(btn, true, "جاري التحويل...");
    try {
      const res = await fetch("/api/excel/extract_text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, use_ai: useAi }),
      });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "تعذر التحويل");
      sheets = data.sheets;
      activeIdx = 0;
      render();
      toast(`تم تجهيز ${sheets.length} جدول (${data.engine === "local_parser" ? "تحويل فوري" : "تحليل ذكي AI"})`);
    } catch (err) {
      toast(err.message || "خطأ غير متوقع", "error");
    } finally {
      setBusy(btn, false);
    }
  }

  $("epExtractTextBtn").addEventListener("click", () => extractFromText(false));
  $("epExtractAiBtn").addEventListener("click", () => extractFromText(true));

  $("epDemoBtn").addEventListener("click", () => {
    $("epTextInput").value = [
      "| الطالب | المادة | الدرجة | التقدير |",
      "| --- | --- | --- | --- |",
      "| أحمد خالد | الرياضيات | 96 | ممتاز |",
      "| سارة محمد | العلوم | 92 | ممتاز |",
      "| فهد عبدالله | الإنجليزية | 88 | جيد جداً |",
    ].join("\n");
    toast("تم إدراج مثال Markdown جاهز — اضغط تحويل تلقائي", "info");
  });

  $("epImportBtn").addEventListener("click", async () => {
    const file = $("epImportInput").files[0];
    if (!file) { toast("يرجى اختيار ملف .xlsx أو .csv", "error"); return; }
    const btn = $("epImportBtn");
    setBusy(btn, true, "جاري الاستيراد...");
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch("/api/excel/import", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "فشل الاستيراد");
      sheets = data.sheets;
      activeIdx = 0;
      render();
      toast(`تم استيراد ${sheets.length} ورقة من الملف`);
    } catch (err) {
      toast(err.message || "خطأ في الاستيراد", "error");
    } finally {
      setBusy(btn, false);
    }
  });

  $("epAddSheetBtn").addEventListener("click", () => {
    sheets.push({
      name: `ورقة ${sheets.length + 1}`,
      headers: ["العمود 1", "العمود 2", "العمود 3"],
      rows: [["", "", ""], ["", "", ""]],
    });
    activeIdx = sheets.length - 1;
    render();
  });

  $("epDelSheetBtn").addEventListener("click", () => {
    if (sheets.length <= 1) { toast("يجب الإبقاء على ورقة واحدة على الأقل", "info"); return; }
    sheets.splice(activeIdx, 1);
    activeIdx = Math.max(0, activeIdx - 1);
    render();
  });

  $("epAddRowBtn").addEventListener("click", () => {
    const sh = sheets[activeIdx];
    sh.rows.push(sh.headers.map(() => ""));
    renderTable();
  });

  $("epAddColBtn").addEventListener("click", () => {
    const sh = sheets[activeIdx];
    sh.headers.push(`عمود ${sh.headers.length + 1}`);
    sh.rows.forEach((r) => r.push(""));
    renderTable();
  });

  $("epExportBtn").addEventListener("click", async () => {
    const btn = $("epExportBtn");
    setBusy(btn, true, "جاري بناء ملف Excel...");
    try {
      const res = await fetch("/api/excel/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sheets,
          theme: $("epTheme").value,
          rtl: $("epRtl").checked,
          add_totals: $("epTotals").checked,
          filename: sheets[0]?.name || "excel_pro",
        }),
      });
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.error || "فشل التصدير");
      const a = document.createElement("a");
      a.href = data.download_url;
      a.download = data.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast("تم إنشاء وتنزيل ملف Excel المنسق بنجاح");
    } catch (err) {
      toast(err.message || "خطأ أثناء التصدير", "error");
    } finally {
      setBusy(btn, false);
    }
  });

  render();
})();
