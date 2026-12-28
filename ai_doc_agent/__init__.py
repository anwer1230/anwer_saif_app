# -*- coding: utf-8 -*-
"""
ai_doc_agent: حزمة خدمات الوكيل الذكي المدمجة داخل المستكشف والمحلل الذكي (AI Doc Analyzer)
تشمل:
- معالجة الروابط (فيديو / مقالات) مع حماية SSRF
- تحويل الفيديو إلى نص (captionless/Groq -> ترجمة YouTube -> مفاتيح Gemini المتتالية)
- استخراج المقالات كـ Markdown (trafilatura -> BeautifulSoup4 -> Playwright اختياري)
- إنشاء ملفات DOCX / XLSX / PDF / TXT / MD قابلة للتحميل المباشر
- بث إشعارات المهام الفوري عبر SSE (task_events)
- المحادثة الصوتية المباشرة (Gemini Live WS + وضع المحادثة الصوتية المتعددة الوسائط)
"""

import os
from config import DATA_DIR

OUTPUT_DIR = os.path.join(DATA_DIR, "ai_docs_outputs")
os.makedirs(OUTPUT_DIR, exist_ok=True)
