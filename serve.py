#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import socket
import ssl
import ipaddress
import sqlite3
import base64
import binascii
import hmac
from html import unescape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent


def load_local_env(path: Path) -> None:
    if not path.exists():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if not key:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            os.environ.setdefault(key, value)
    except OSError:
        return


load_local_env(ROOT / ".env")

DB_PATH = ROOT / "journal_app.db"
JOURNAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
KLIPY_API_KEY = os.environ.get("KLIPY_API_KEY", "").strip()
KLIPY_CUSTOMER_ID = os.environ.get("KLIPY_CUSTOMER_ID", "journal-app-local").strip() or "journal-app-local"
KLIPY_LOCALE = os.environ.get("KLIPY_LOCALE", "en_US").strip() or "en_US"
APIHZ_ID = os.environ.get("APIHZ_ID", "88888888").strip() or "88888888"
APIHZ_KEY = os.environ.get("APIHZ_KEY", "88888888").strip() or "88888888"
STICKER_TRANSLATION_PROVIDER = os.environ.get("STICKER_TRANSLATION_PROVIDER", "mymemory").strip().lower()
MYMEMORY_EMAIL = os.environ.get("MYMEMORY_EMAIL", "").strip()
TRANSLATION_CACHE: dict[str, str] = {}


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS journals (
                journal_id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def load_journal_state(journal_id: str) -> dict | None:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT state_json, updated_at FROM journals WHERE journal_id = ?",
            (journal_id,),
        ).fetchone()
    if not row:
        return None
    payload = json.loads(row["state_json"])
    if isinstance(payload, dict):
        payload["_updated_at"] = row["updated_at"]
        return payload
    return None


def save_journal_state(journal_id: str, payload: dict) -> None:
    state_json = json.dumps(payload, ensure_ascii=False)
    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO journals (journal_id, state_json, created_at, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(journal_id) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (journal_id, state_json),
        )
        conn.commit()


def list_journals(limit: int = 100) -> list[dict]:
    with db_connect() as conn:
        rows = conn.execute(
            """
            SELECT journal_id, state_json, created_at, updated_at
            FROM journals
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    items: list[dict] = []
    for row in rows:
        page_count = 0
        item_count = 0
        current_page = 0
        try:
            payload = json.loads(row["state_json"])
            pages = payload.get("pages", [])
            if isinstance(pages, list):
                page_count = len(pages)
                item_count = sum(len(page) for page in pages if isinstance(page, list))
            current_page = int(payload.get("currentPage", 0) or 0)
        except Exception:
            pass
        items.append(
            {
                "journal_id": row["journal_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "page_count": page_count,
                "item_count": item_count,
                "current_page": current_page,
            }
        )
    return items


def fetch_binary(url: str, timeout: int = 10, headers: dict[str, str] | None = None, verify_ssl: bool = True) -> tuple[bytes, str]:
    req_headers = {"User-Agent": "journal-app/1.0", "Accept": "image/*,*/*;q=0.8"}
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers)
    context = None if verify_ssl else ssl._create_unverified_context()
    with urlopen(req, timeout=timeout, context=context) as resp:  # nosec B310
        data = resp.read()
        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        return data, content_type


def fetch_text(url: str, timeout: int = 10, headers: dict[str, str] | None = None) -> tuple[str, str]:
    req_headers = {
        "User-Agent": "journal-app/1.0",
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.7",
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers)
    with urlopen(req, timeout=timeout) as resp:  # nosec B310
        content_type = resp.headers.get("Content-Type", "text/html")
        charset = resp.headers.get_content_charset() or "utf-8"
        data = resp.read(900_000)
        return data.decode(charset, errors="replace"), content_type


def fetch_json(url: str, timeout: int = 10) -> dict:
    req = Request(
        url,
        headers={
            "User-Agent": "journal-app/1.0",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=timeout) as resp:  # nosec B310
        charset = resp.headers.get_content_charset() or "utf-8"
        data = resp.read(900_000)
        payload = json.loads(data.decode(charset, errors="replace"))
        return payload if isinstance(payload, dict) else {}


def normalize_sticker_query(query: str) -> str:
    normalized = re.sub(r"\s+", " ", query or "").strip()
    lowered = normalized.lower()
    aliases = {
        "海绵宝宝": "SpongeBob sticker",
        "海綿寶寶": "SpongeBob sticker",
        "天线宝宝": "Teletubbies sticker",
        "天線寶寶": "Teletubbies sticker",
    }
    for key, value in aliases.items():
        if key in normalized:
            extra = lowered.replace(key.lower(), "").replace("sticker", "").replace("贴纸", "").strip()
            return f"{value} {extra}".strip()
    return normalized


KLIPY_QUERY_TRANSLATIONS = [
    (re.compile(r"海螺|贝壳|貝殼|螺", re.IGNORECASE), "conch shell"),
    (re.compile(r"海星", re.IGNORECASE), "starfish"),
    (re.compile(r"海洋|大海|海边|海邊|沙滩|沙灘", re.IGNORECASE), "ocean beach"),
    (re.compile(r"海绵宝宝|海綿寶寶|spongebob", re.IGNORECASE), "SpongeBob"),
    (re.compile(r"天线宝宝|天線寶寶|teletubbies", re.IGNORECASE), "Teletubbies"),
    (re.compile(r"卡通|动漫|動畫|动画|cartoon", re.IGNORECASE), "cartoon"),
    (re.compile(r"可爱|可愛|萌|cute", re.IGNORECASE), "cute"),
    (re.compile(r"心情|表情|mood", re.IGNORECASE), "mood emoji"),
    (re.compile(r"开心|開心|高兴|快樂|快乐|happy", re.IGNORECASE), "happy"),
    (re.compile(r"难过|難過|伤心|傷心|sad", re.IGNORECASE), "sad"),
    (re.compile(r"生气|生氣|angry", re.IGNORECASE), "angry"),
    (re.compile(r"晚安|睡觉|睡覺|困|good night|sleep", re.IGNORECASE), "sleepy good night"),
    (re.compile(r"早安|早上好|good morning", re.IGNORECASE), "good morning"),
    (re.compile(r"咖啡|coffee", re.IGNORECASE), "coffee"),
    (re.compile(r"奶茶|珍珠奶茶|boba|bubble tea", re.IGNORECASE), "boba bubble tea"),
    (re.compile(r"蛋糕|甜点|甜點|cake|dessert", re.IGNORECASE), "cake dessert"),
    (re.compile(r"美食|食物|food", re.IGNORECASE), "food"),
    (re.compile(r"花|花朵|樱花|櫻花|flower|sakura", re.IGNORECASE), "flower sakura"),
    (re.compile(r"植物|叶子|葉子|plant|leaf", re.IGNORECASE), "plant leaf"),
    (re.compile(r"旅行|旅游|旅遊|地图|地圖|机票|機票|travel|map|ticket", re.IGNORECASE), "travel map ticket"),
    (re.compile(r"猫|貓|cat", re.IGNORECASE), "cat"),
    (re.compile(r"狗|dog", re.IGNORECASE), "dog"),
    (re.compile(r"兔|兔子|rabbit|bunny", re.IGNORECASE), "bunny rabbit"),
    (re.compile(r"熊|bear", re.IGNORECASE), "bear"),
    (re.compile(r"企鹅|企鵝|penguin", re.IGNORECASE), "penguin"),
    (re.compile(r"星星|闪闪|閃閃|sparkle|star", re.IGNORECASE), "sparkle star"),
    (re.compile(r"爱心|愛心|心|heart|love", re.IGNORECASE), "heart love"),
    (re.compile(r"贴纸|貼紙|sticker", re.IGNORECASE), "sticker"),
    (re.compile(r"手账|手帳|journal|diary", re.IGNORECASE), "journal sticker"),
]


def translate_klipy_query(query: str) -> str:
    normalized = normalize_sticker_query(query)
    if not re.search(r"[\u4e00-\u9fff]", normalized):
        return normalized
    translated = []
    for pattern, phrase in KLIPY_QUERY_TRANSLATIONS:
        if pattern.search(normalized):
            translated.extend(phrase.split())
    ascii_tail = re.sub(r"[^\x00-\x7f]+", " ", normalized)
    ascii_tail = re.sub(r"\s+", " ", ascii_tail).strip()
    if ascii_tail:
        translated.extend(ascii_tail.split())
    if "sticker" not in [word.lower() for word in translated]:
        translated.append("sticker")
    if not translated:
        translated = ["cute", "sticker"]
    deduped = []
    seen = set()
    for word in translated:
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(word)
    return " ".join(deduped)


def has_cjk_text(value: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", value or ""))


def clean_translated_sticker_query(value: str) -> str:
    cleaned = clean_inline_text(value)
    cleaned = re.sub(r"[^\w\s-]", " ", cleaned, flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    words = cleaned.lower().split()
    if "sticker" not in words and "stickers" not in words:
        cleaned = f"{cleaned} sticker"
    return cleaned[:120]


def translate_sticker_query_online(query: str) -> str:
    normalized = normalize_sticker_query(query)
    if not normalized or not has_cjk_text(normalized) or STICKER_TRANSLATION_PROVIDER in {"", "none", "off", "false"}:
        return ""
    cached = TRANSLATION_CACHE.get(normalized)
    if cached:
        return cached
    if STICKER_TRANSLATION_PROVIDER != "mymemory":
        return ""
    params = {
        "q": normalized,
        "langpair": "zh-CN|en",
    }
    if MYMEMORY_EMAIL:
        params["de"] = MYMEMORY_EMAIL
    payload = fetch_json(f"https://api.mymemory.translated.net/get?{urlencode(params)}", timeout=8)
    translated = ""
    response_data = payload.get("responseData")
    if isinstance(response_data, dict):
        translated = str(response_data.get("translatedText") or "")
    translated = clean_translated_sticker_query(translated)
    if translated and "mymemory warning" not in translated.lower() and "quota" not in translated.lower():
        TRANSLATION_CACHE[normalized] = translated
        return translated
    return ""


def translate_sticker_query_for_klipy(query: str) -> str:
    online = translate_sticker_query_online(query)
    if online:
        return online
    return translate_klipy_query(query)


def search_openverse_stickers(query: str, page: int = 1, page_size: int = 16) -> dict:
    query = normalize_sticker_query(query)
    params = urlencode(
        {
            "q": query,
            "page": max(1, page),
            "page_size": max(1, min(page_size, 30)),
            "mature": "false",
        }
    )
    payload = fetch_json(f"https://api.openverse.org/v1/images?{params}", timeout=12)
    items = []
    for result in payload.get("results", []):
        if not isinstance(result, dict) or result.get("mature"):
            continue
        image_url = str(result.get("url") or "").strip()
        thumbnail_url = str(result.get("thumbnail") or image_url).strip()
        if not image_url or not thumbnail_url:
            continue
        try:
            parsed_image = urlparse(image_url)
            parsed_thumb = urlparse(thumbnail_url)
        except Exception:
            continue
        if parsed_image.scheme not in {"http", "https"} or parsed_thumb.scheme not in {"http", "https"}:
            continue
        title = clean_inline_text(str(result.get("title") or "Online sticker"))
        items.append(
            {
                "title": title[:100],
                "image_url": image_url,
                "thumbnail_url": thumbnail_url,
                "provider": str(result.get("provider") or ""),
                "license": str(result.get("license") or ""),
                "source_url": str(result.get("foreign_landing_url") or ""),
            }
        )
    return {
        "items": items,
        "page": int(payload.get("page") or page),
        "page_count": int(payload.get("page_count") or 0),
        "result_count": int(payload.get("result_count") or 0),
    }


def klipy_media_url(value) -> str:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    if isinstance(value, dict):
        for key in ("url", "webp", "gif", "mp4", "src"):
            url = klipy_media_url(value.get(key))
            if url:
                return url
    return ""


def klipy_file_url(file_data, size_order=("md", "hd", "sm"), format_order=("png", "webp", "gif")) -> str:
    if not isinstance(file_data, dict):
        return ""
    for size in size_order:
        size_data = file_data.get(size)
        if not isinstance(size_data, dict):
            continue
        for fmt in format_order:
            url = klipy_media_url(size_data.get(fmt))
            if url:
                return url
    return ""


def normalize_klipy_item(raw) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    title = clean_inline_text(str(raw.get("title") or raw.get("name") or raw.get("slug") or "KLIPY sticker"))
    media = raw.get("media") if isinstance(raw.get("media"), dict) else {}
    images = raw.get("images") if isinstance(raw.get("images"), dict) else {}
    formats = raw.get("formats") if isinstance(raw.get("formats"), dict) else {}
    file_data = raw.get("file") if isinstance(raw.get("file"), dict) else {}
    thumbnail_url = (
        klipy_media_url(raw.get("thumbnail"))
        or klipy_media_url(raw.get("tinygif"))
        or klipy_media_url(raw.get("preview"))
        or klipy_media_url(media.get("tinygif"))
        or klipy_media_url(media.get("preview"))
        or klipy_media_url(images.get("fixed_width_small"))
        or klipy_media_url(formats.get("tinygif"))
        or klipy_file_url(file_data, size_order=("sm", "md", "hd"), format_order=("png", "webp", "gif"))
    )
    image_url = (
        klipy_media_url(raw.get("url"))
        or klipy_media_url(raw.get("gif"))
        or klipy_media_url(raw.get("webp"))
        or klipy_media_url(media.get("gif"))
        or klipy_media_url(media.get("webp"))
        or klipy_media_url(images.get("original"))
        or klipy_media_url(formats.get("gif"))
        or klipy_file_url(file_data, size_order=("md", "hd", "sm"), format_order=("png", "webp", "gif"))
        or thumbnail_url
    )
    if not image_url:
        return None
    return {
        "title": title[:100],
        "image_url": image_url,
        "thumbnail_url": thumbnail_url or image_url,
        "provider": "KLIPY",
        "license": "",
        "source_url": str(raw.get("share_url") or (f"https://klipy.com/sticker/{raw.get('slug')}" if raw.get("slug") else "") or "https://klipy.com/"),
    }


def klipy_results_from_payload(payload: dict) -> list:
    candidates = [
        payload.get("data"),
        payload.get("results"),
        payload.get("items"),
    ]
    if isinstance(payload.get("data"), dict):
        candidates.extend(
            [
                payload["data"].get("data"),
                payload["data"].get("results"),
                payload["data"].get("items"),
            ]
        )
    for candidate in candidates:
        if isinstance(candidate, list):
            return candidate
    return []


def search_klipy_stickers(query: str, page: int = 1, page_size: int = 16) -> dict:
    if not KLIPY_API_KEY:
        raise RuntimeError("Set KLIPY_API_KEY in .env to enable KLIPY sticker search")
    page = max(1, page)
    page_size = max(1, min(page_size, 30))
    translated_query = translate_sticker_query_for_klipy(query)
    params = urlencode(
        {
            "q": translated_query,
            "customer_id": KLIPY_CUSTOMER_ID,
            "locale": KLIPY_LOCALE,
            "page": page,
            "per_page": page_size,
        }
    )
    url = f"https://api.klipy.co/api/v1/{KLIPY_API_KEY}/stickers/search?{params}"
    payload = fetch_json(url, timeout=12)
    items = []
    for raw_item in klipy_results_from_payload(payload):
        item = normalize_klipy_item(raw_item)
        if item:
            items.append(item)
    total = payload.get("total") or payload.get("total_count") or payload.get("result_count") or 0
    if isinstance(payload.get("data"), dict):
        total = total or payload["data"].get("total") or payload["data"].get("total_count") or 0
    page_count = int(total) // page_size + (1 if int(total or 0) % page_size else 0) if str(total).isdigit() else 0
    return {
        "items": items,
        "page": page,
        "page_count": page_count or (page + 1 if len(items) >= page_size else page),
        "result_count": int(total or len(items)),
        "source": "klipy",
        "source_url": "https://klipy.com/",
        "translated_query": translated_query,
    }


def apihz_results_from_payload(payload: dict) -> list:
    candidates = [
        payload.get("data"),
        payload.get("res"),
        payload.get("result"),
        payload.get("list"),
    ]
    for candidate in candidates:
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, dict):
            for key in ("data", "list", "items", "res"):
                nested = candidate.get(key)
                if isinstance(nested, list):
                    return nested
    return []


def normalize_apihz_item(raw) -> dict[str, str] | None:
    title = "APIHZ sticker"
    image_url = ""
    source_url = "https://www.apihz.cn/"
    if isinstance(raw, str):
        image_url = raw.strip()
    elif isinstance(raw, dict):
        title = clean_inline_text(
            str(raw.get("title") or raw.get("name") or raw.get("text") or raw.get("desc") or "APIHZ sticker")
        )
        for key in ("img", "image", "url", "pic", "pic_url", "thumb", "thumbnail", "image_url"):
            value = str(raw.get(key) or "").strip()
            if value.startswith(("http://", "https://")):
                image_url = value
                break
        source_url = str(raw.get("source_url") or raw.get("source") or source_url)
    if not image_url.startswith(("http://", "https://")):
        return None
    return {
        "title": title[:100],
        "image_url": image_url,
        "thumbnail_url": image_url,
        "provider": "APIHZ",
        "license": "",
        "source_url": source_url,
    }


def search_apihz_stickers(query: str, page: int = 1, page_size: int = 16) -> dict:
    page = max(1, page)
    page_size = max(1, min(page_size, 30))
    params = urlencode(
        {
            "id": APIHZ_ID,
            "key": APIHZ_KEY,
            "type": "2",
            "words": normalize_sticker_query(query),
            "page": page,
            "limit": page_size,
        }
    )
    # The HTTPS endpoint currently fails certificate verification on some Windows Python installs.
    url = f"http://cn.apihz.cn/api/img/apihzbqb.php?{params}"
    payload = fetch_json(url, timeout=12)
    code = str(payload.get("code") or "")
    if code and code not in {"1", "200", "2000"}:
        raise RuntimeError(clean_inline_text(str(payload.get("msg") or f"APIHZ returned code {code}")))
    items = []
    for raw_item in apihz_results_from_payload(payload):
        item = normalize_apihz_item(raw_item)
        if item:
            items.append(item)
    total = payload.get("total") or payload.get("count") or len(items)
    try:
        total_int = int(total or len(items))
    except (TypeError, ValueError):
        total_int = len(items)
    try:
        page_count = int(payload.get("maxpage") or 0)
    except (TypeError, ValueError):
        page_count = 0
    if not page_count:
        page_count = max(1, (total_int + page_size - 1) // page_size) if total_int else 0
    return {
        "items": items,
        "page": page,
        "page_count": page_count or (page + 1 if len(items) >= page_size else page),
        "result_count": total_int,
        "source": "apihz",
        "source_url": "https://www.apihz.cn/",
    }


def is_disallowed_host(hostname: str | None) -> bool:
    if not hostname:
        return True
    lowered = hostname.lower()
    if lowered in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


SSL_VERIFY_FALLBACK_IMAGE_HOSTS = {"res.apihz.cn"}


META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
ATTR_RE = re.compile(r'([A-Za-z_:.-]+)\s*=\s*(".*?"|\'.*?\'|[^\s>]+)', re.DOTALL)


def parse_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in ATTR_RE.finditer(tag):
        key = match.group(1).lower()
        value = match.group(2).strip().strip("'\"")
        attrs[key] = unescape(value)
    return attrs


def clean_inline_text(value: str) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    return unescape(text)


def extract_preview(html: str, page_url: str) -> dict[str, str]:
    title = ""
    og_title = ""
    site_name = ""
    image = ""
    favicon = ""

    title_match = TITLE_RE.search(html)
    if title_match:
        title = clean_inline_text(title_match.group(1))

    for tag in META_TAG_RE.findall(html):
        attrs = parse_attrs(tag)
        key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        content = clean_inline_text(attrs.get("content", ""))
        if not key or not content:
            continue
        if key in {"og:title", "twitter:title"} and not og_title:
            og_title = content
        elif key == "og:site_name" and not site_name:
            site_name = content
        elif key in {"og:image", "twitter:image", "twitter:image:src"} and not image:
            image = content

    for tag in LINK_TAG_RE.findall(html):
        attrs = parse_attrs(tag)
        rel = (attrs.get("rel") or "").lower()
        href = attrs.get("href", "")
        if not href:
            continue
        if "icon" in rel and not favicon:
            favicon = href

    if image:
        image = urljoin(page_url, image)
    if favicon:
        favicon = urljoin(page_url, favicon)

    parsed = urlparse(page_url)
    host = parsed.hostname or ""
    screenshot = f"https://image.thum.io/get/width/900/crop/560/noanimate/{page_url}"
    return {
        "title": og_title or title or host or page_url,
        "site_name": site_name or host,
        "thumbnail_url": image or screenshot,
        "favicon_url": favicon,
    }


class JournalHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_admin_auth_required(self, message: str = "Authentication required", status: int = 401) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("WWW-Authenticate", 'Basic realm="Journal Admin"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _is_admin_authorized(self) -> bool:
        if not ADMIN_PASSWORD:
            self._send_admin_auth_required("ADMIN_PASSWORD is not configured", status=503)
            return False

        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            self._send_admin_auth_required()
            return False

        token = header.split(" ", 1)[1].strip()
        try:
            decoded = base64.b64decode(token).decode("utf-8")
        except (ValueError, binascii.Error, UnicodeDecodeError):
            self._send_admin_auth_required("Invalid auth header")
            return False

        username, _, password = decoded.partition(":")
        if not (
            hmac.compare_digest(username, ADMIN_USERNAME)
            and hmac.compare_digest(password, ADMIN_PASSWORD)
        ):
            self._send_admin_auth_required("Invalid username or password")
            return False
        return True

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/admin/journals":
            if not self._is_admin_authorized():
                return
            params = parse_qs(parsed.query)
            try:
                limit = max(1, min(int((params.get("limit", ["100"])[0] or "100")), 300))
            except ValueError:
                limit = 100
            try:
                items = list_journals(limit=limit)
            except Exception as exc:
                self._send_json({"error": f"journal list failed: {exc}"}, status=500)
                return
            self._send_json({"ok": True, "items": items})
            return

        if parsed.path.startswith("/api/journals/"):
            journal_id = parsed.path.rsplit("/", 1)[-1].strip()
            if not JOURNAL_ID_RE.fullmatch(journal_id):
                self._send_json({"error": "Invalid journal id"}, status=400)
                return
            try:
                state = load_journal_state(journal_id)
            except Exception as exc:
                self._send_json({"error": f"journal load failed: {exc}"}, status=500)
                return
            if not state:
                self._send_json({"error": "Journal not found"}, status=404)
                return
            self._send_json({"ok": True, "journal_id": journal_id, "state": state})
            return

        if parsed.path == "/api/url-preview" or parsed.path.endswith("/api/url-preview"):
            params = parse_qs(parsed.query)
            raw_url = (params.get("url", [""])[0] or "").strip()
            if not raw_url:
                self._send_json({"error": "Missing url parameter"}, status=400)
                return
            if "://" not in raw_url:
                raw_url = f"https://{raw_url}"
            try:
                target = urlparse(raw_url)
                if target.scheme not in {"http", "https"}:
                    self._send_json({"error": "Unsupported URL scheme"}, status=400)
                    return
                if is_disallowed_host(target.hostname):
                    self._send_json({"error": "Local/private addresses are not allowed"}, status=400)
                    return
                html, content_type = fetch_text(raw_url, timeout=12)
                if "html" not in content_type.lower():
                    self._send_json({"error": "Target is not an HTML page"}, status=400)
                    return
                preview = extract_preview(html, raw_url)
                self._send_json({"ok": True, "url": raw_url, **preview})
            except Exception as exc:
                self._send_json({"error": f"url preview failed: {exc}"}, status=502)
            return

        if parsed.path == "/api/sticker-search" or parsed.path.endswith("/api/sticker-search"):
            params = parse_qs(parsed.query)
            query = (params.get("q", [""])[0] or "").strip()
            provider = (params.get("provider", ["klipy"])[0] or "klipy").strip().lower()
            if not query:
                self._send_json({"error": "Missing q parameter"}, status=400)
                return
            try:
                page = max(1, int((params.get("page", ["1"])[0] or "1")))
            except ValueError:
                page = 1
            try:
                if provider == "klipy":
                    results = search_klipy_stickers(query, page=page)
                elif provider == "apihz":
                    results = search_apihz_stickers(query, page=page)
                else:
                    self._send_json({"error": "Unsupported sticker provider"}, status=400)
                    return
                self._send_json({"ok": True, "query": query, "provider": provider, **results})
            except Exception as exc:
                self._send_json({"error": f"sticker search failed: {exc}"}, status=502)
            return

        if parsed.path == "/api/image-proxy" or parsed.path.endswith("/api/image-proxy"):
            params = parse_qs(parsed.query)
            raw_url = (params.get("url", [""])[0] or "").strip()
            if not raw_url:
                self._send_json({"error": "Missing url parameter"}, status=400)
                return
            try:
                target = urlparse(raw_url)
                if target.scheme not in {"http", "https"}:
                    self._send_json({"error": "Unsupported URL scheme"}, status=400)
                    return
                if is_disallowed_host(target.hostname):
                    self._send_json({"error": "Local addresses are not allowed"}, status=400)
                    return
                referer_base = f"{target.scheme}://{target.netloc}/"
                verify_ssl = (target.hostname or "").lower() not in SSL_VERIFY_FALLBACK_IMAGE_HOSTS
                data, content_type = fetch_binary(raw_url, headers={"Referer": referer_base}, verify_ssl=verify_ssl)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                self._send_json({"error": f"image proxy failed: {exc}"}, status=502)
            return

        if parsed.path == "/":
            self.path = "/index.html"
        elif parsed.path == "/admin":
            if not self._is_admin_authorized():
                return
            self.path = "/admin.html"
        return super().do_GET()

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/journals/"):
          self._send_json({"error": "Not found"}, status=404)
          return

        journal_id = parsed.path.rsplit("/", 1)[-1].strip()
        if not JOURNAL_ID_RE.fullmatch(journal_id):
            self._send_json({"error": "Invalid journal id"}, status=400)
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0:
            self._send_json({"error": "Missing request body"}, status=400)
            return

        try:
            raw_body = self.rfile.read(content_length)
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self._send_json({"error": "Invalid JSON body"}, status=400)
            return

        state = payload.get("state")
        if not isinstance(state, dict) or not isinstance(state.get("pages"), list):
            self._send_json({"error": "Invalid journal state"}, status=400)
            return

        try:
            save_journal_state(journal_id, state)
        except Exception as exc:
            self._send_json({"error": f"journal save failed: {exc}"}, status=500)
            return

        self._send_json({"ok": True, "journal_id": journal_id})

    def log_message(self, format: str, *args) -> None:
        return


def run(host: str = "127.0.0.1", port: int = 8010) -> None:
    init_db()
    with ThreadingHTTPServer((host, port), JournalHandler) as server:
        print(f"Journal app serving at http://{host}:{port}")
        server.serve_forever()


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8010"))
    run(host=host, port=port)
