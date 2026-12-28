# -*- coding: utf-8 -*-
"""
url_processor.py: توجيه الروابط تلقائياً إلى محول الفيديو أو مستخرج المقالات.
"""

from urllib.parse import urlparse

from ai_doc_agent.article_extractor import extract_article, validate_public_url
from ai_doc_agent.video_transcriber import transcribe_video

VIDEO_HOSTS = {
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "twitch.tv",
}


def is_video_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().replace("www.", "")
    return any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS)


def process_url(url: str, key_rotator=None) -> dict:
    """يفحص الرابط ويوجهه تلقائياً إلى الفيديو أو المقال ويعيد قاموساً بالنتيجة."""
    safe_url = validate_public_url(url)
    if is_video_url(safe_url):
        text, method = transcribe_video(safe_url, key_rotator=key_rotator)
        return {"type": "video", "method": method, "url": safe_url, "text": text}

    text = extract_article(safe_url)
    return {"type": "article", "method": "article_extractor", "url": safe_url, "text": text}
