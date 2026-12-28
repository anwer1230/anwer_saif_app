# -*- coding: utf-8 -*-
"""
article_extractor.py: استخراج المحتوى الرئيسي من صفحات الويب والمقالات كـ Markdown.
الاستراتيجية المتتابعة:
1. trafilatura (إن كانت مثبتة)
2. BeautifulSoup4 + lxml مع تحويل ذكي إلى Markdown (عناوين، فقرات، قوائم، جداول، روابط)
3. Playwright كخطة بديلة اختيارية للصفحات الديناميكية المبنية بـ JavaScript
مع حماية SSRF صارمة تمنع الوصول إلى العناوين المحلية أو الخاصة.
"""

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
}


def validate_public_url(url: str) -> str:
    """التحقق من سلامة الرابط ومنع هجمات SSRF (localhost / private IPs)."""
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("يجب أن يبدأ الرابط بـ http:// أو https://")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("الرابط لا يحتوي على اسم نطاق صالح")
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        raise ValueError("غير مسموح بجلب الروابط الداخلية أو المحلية")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise RuntimeError(f"تعذر الوصول إلى النطاق {host}: {e}")

    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                raise ValueError("غير مسموح بالوصول إلى عناوين IP الخاصة أو الداخلية")
        except ValueError as ve:
            if "غير مسموح" in str(ve):
                raise
    return clean


def _bs4_to_markdown(html: str, base_url: str) -> str:
    """تحويل نظيف لصفحة HTML إلى Markdown مع الإبقاء على العناوين والقوائم والجداول والروابط."""
    soup = BeautifulSoup(html, "lxml")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()

    # حذف العناصر غير المفيدة للمحتوى
    for tag in soup.select("script, style, noscript, iframe, svg, nav, footer, header, aside, form, button"):
        tag.decompose()

    # اختيار العنصر الأكثر تمثيلاً للمقال
    main_node = (
        soup.find("article")
        or soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.find(id=lambda x: x and any(k in x.lower() for k in ("article", "content", "post", "main")))
        or soup.body
        or soup
    )

    lines = []
    if title:
        lines.append(f"# {title}")
        lines.append("")

    seen = set()

    def _emit(line: str) -> None:
        s = (line or "").strip()
        if not s or s in seen:
            return
        seen.add(s)
        lines.append(s)

    for el in main_node.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre", "table"]):
        name = el.name.lower()
        if name == "table":
            rows_md = []
            for r_idx, tr in enumerate(el.find_all("tr")[:80]):
                cells = [c.get_text(" ", strip=True).replace("|", "/") for c in tr.find_all(["th", "td"])]
                if not any(cells):
                    continue
                rows_md.append("| " + " | ".join(cells) + " |")
                if r_idx == 0:
                    rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
            if rows_md:
                lines.append("")
                lines.extend(rows_md)
                lines.append("")
            continue

        # تجاهل العناصر المتداخلة داخل جدول تم استخراجه
        if el.find_parent("table") is not None:
            continue

        if name == "pre":
            code_txt = el.get_text("\n", strip=True)
            if code_txt:
                lines.append(f"\n```\n{code_txt}\n```\n")
            continue

        text = el.get_text(" ", strip=True)
        if not text:
            continue

        # إضافة رابط إن كان النص يمثل رابطاً واضحاً
        a_tag = el.find("a", href=True) if name in ("p", "li") and len(text) < 120 else None
        if a_tag and a_tag.get_text(strip=True) == text:
            full_href = urljoin(base_url, a_tag["href"])
            if full_href.startswith(("http://", "https://")):
                text = f"[{text}]({full_href})"

        if name == "h1":
            _emit(f"\n# {text}")
        elif name == "h2":
            _emit(f"\n## {text}")
        elif name == "h3":
            _emit(f"\n### {text}")
        elif name == "h4":
            _emit(f"\n#### {text}")
        elif name == "li":
            _emit(f"- {text}")
        elif name == "blockquote":
            _emit(f"> {text}")
        else:
            if len(text) >= 15:
                _emit(text)

    return "\n".join(lines).strip()


def _extract_with_trafilatura(html: str, url: str) -> str:
    try:
        import trafilatura
    except ImportError:
        return ""
    text = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_links=True,
        include_formatting=True,
        favor_recall=True,
    )
    return (text or "").strip()


def _extract_with_playwright(url: str) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "الصفحة تبدو ديناميكية (JavaScript) ولم يتم العثور على نص كافٍ. "
            "يمكنك تثبيت Playwright أو لصق محتوى الصفحة يدوياً."
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(url, wait_until="networkidle", timeout=60000)
            html = page.content()
        finally:
            browser.close()

    text = _extract_with_trafilatura(html, url) or _bs4_to_markdown(html, url)
    if not text.strip():
        raise RuntimeError("لم يُعثر على محتوى نصي قابل للاستخراج من هذه الصفحة.")
    return text.strip()


def extract_article(url: str) -> str:
    """يجلب صفحة الويب ويستخرج محتواها الرئيسي كـ Markdown نظيف."""
    safe_url = validate_public_url(url)

    # منع إعادة التوجيه إلى عناوين خاصة
    session = requests.Session()
    current_url = safe_url
    resp = None
    for _ in range(5):
        resp = session.get(current_url, headers=HEADERS, timeout=30, allow_redirects=False)
        if resp.is_redirect and resp.headers.get("Location"):
            next_url = urljoin(current_url, resp.headers["Location"])
            current_url = validate_public_url(next_url)
            continue
        break

    if resp is None:
        raise RuntimeError("لم يتم استلام استجابة من الخادم.")
    resp.raise_for_status()
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding or "utf-8"

    html = resp.text

    # 1. trafilatura (إن وُجدت)
    text = _extract_with_trafilatura(html, current_url)
    if text and len(text) > 100:
        return text

    # 2. BeautifulSoup4 + lxml (تعمل دائماً بدون تبعيات خارجية)
    bs_text = _bs4_to_markdown(html, current_url)
    if bs_text and len(bs_text) > 80:
        return bs_text

    # 3. Playwright (خطة بديلة اختيارية للصفحات الديناميكية)
    return _extract_with_playwright(current_url)
