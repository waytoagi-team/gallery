"""Export atlas discovery snapshots into standardized model-launch-ops candidates.

Pure Python standard library; never modifies accepted topic data or published pages.
Supports GitHub, Hacker News, Reddit (Arctic Shift), Bilibili, YouTube, Zenn/RSS/Atom,
as well as fallback conversion from minimal discovery report.json candidates.
"""
import argparse
import datetime
import email.utils
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .build import norm_url
from .config import ROOT, load_topic, topics

SCHEMA_VERSION = "1.0"
SOURCE_NAME = "waytoagi-gallery/atlas"
CANDIDATE_FIELDS = (
    "source_post_id",
    "canonical_url",
    "platform",
    "author_name",
    "author_handle",
    "content_text",
    "created_at",
    "likes",
    "retweets",
    "replies",
    "views",
    "external_urls",
)

PLATFORM_ALIASES = {
    "github": "github",
    "hacker news": "hn",
    "hackernews": "hn",
    "hn": "hn",
    "reddit": "reddit",
    "bilibili": "bilibili",
    "youtube": "youtube",
    "zenn": "zenn",
    "rss": "rss",
    "x": "x",
    "twitter": "x",
    "web": "web",
}

URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
TAG_RE = re.compile(r"<[^>]+>")
COUNT_RE = re.compile(r"([\d,.]+)\s*([kKmMbB万亿])?")
MAX_CONTENT_LEN = 2000


def utcnow_iso(now=None):
    current = now or datetime.datetime.now(datetime.timezone.utc)
    return current.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_html(text):
    if not text:
        return ""
    cleaned = TAG_RE.sub(" ", str(text))
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _truncate(text, limit=MAX_CONTENT_LEN):
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _to_nonneg_int(value):
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip()
    if not text:
        return 0
    match = COUNT_RE.search(text)
    if not match:
        return 0
    raw_num = match.group(1).replace(",", "")
    try:
        num = float(raw_num)
    except ValueError:
        return 0
    unit = (match.group(2) or "").lower()
    multiplier = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000, "万": 10_000, "亿": 100_000_000}.get(unit, 1)
    return max(0, int(round(num * multiplier)))


def _normalize_timestamp(value):
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value <= 0:
            return ""
        dt = datetime.datetime.fromtimestamp(float(value), tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return _normalize_timestamp(float(text))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text + "T00:00:00Z"
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError):
        return ""


def _valid_http_url(url):
    if not isinstance(url, str):
        return ""
    cleaned = url.strip().rstrip(".,;:")
    if not cleaned:
        return ""
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return ""
    return cleaned


def _extract_urls(text):
    if not text:
        return []
    found = []
    for match in URL_RE.findall(str(text)):
        url = _valid_http_url(match)
        if url:
            found.append(url)
    return found


def _collect_external_urls(canonical_url, explicit_urls=(), text=""):
    canonical_key = norm_url(canonical_url)
    seen = {canonical_key}
    result = []
    for candidate in list(explicit_urls) + _extract_urls(text):
        url = _valid_http_url(candidate)
        if not url:
            continue
        key = norm_url(url)
        if key in seen:
            continue
        seen.add(key)
        result.append(url)
    return result


def _normalize_platform(name, url=""):
    if name:
        key = str(name).strip().lower()
        if key in PLATFORM_ALIASES:
            return PLATFORM_ALIASES[key]
    host = re.sub(r"^(www\.|mobile\.|m\.)", "", urllib.parse.urlsplit(url).netloc.lower())
    if host == "github.com":
        return "github"
    if host == "news.ycombinator.com":
        return "hn"
    if host in ("reddit.com", "old.reddit.com"):
        return "reddit"
    if host == "bilibili.com":
        return "bilibili"
    if host in ("youtube.com", "youtu.be"):
        return "youtube"
    if host == "zenn.dev":
        return "zenn"
    if host in ("x.com", "twitter.com"):
        return "x"
    return "web"


def _stable_post_id(platform, canonical_url, raw_id=""):
    cleaned = str(raw_id or "").strip()
    if cleaned:
        return f"{platform}:{cleaned}" if not cleaned.startswith(f"{platform}:") else cleaned
    digest = hashlib.sha256(norm_url(canonical_url).encode("utf-8")).hexdigest()[:16]
    return f"{platform}:{digest}"


def normalize_candidate(raw):
    canonical_url = _valid_http_url(raw.get("canonical_url", ""))
    if not canonical_url:
        raise ValueError("Candidate requires a valid http(s) canonical_url")
    platform = _normalize_platform(raw.get("platform", ""), canonical_url)
    source_post_id = _stable_post_id(platform, canonical_url, raw.get("source_post_id", ""))
    author_name = str(raw.get("author_name") or "").strip()
    author_handle = str(raw.get("author_handle") or "").strip()
    content_text = _truncate(str(raw.get("content_text") or ""))
    created_at = _normalize_timestamp(raw.get("created_at"))
    external_urls = _collect_external_urls(canonical_url, raw.get("external_urls") or ())
    return {
        "source_post_id": source_post_id,
        "canonical_url": canonical_url,
        "platform": platform,
        "author_name": author_name,
        "author_handle": author_handle,
        "content_text": content_text,
        "created_at": created_at,
        "likes": _to_nonneg_int(raw.get("likes")),
        "retweets": _to_nonneg_int(raw.get("retweets")),
        "replies": _to_nonneg_int(raw.get("replies")),
        "views": _to_nonneg_int(raw.get("views")),
        "external_urls": external_urls,
    }


def extract_github_candidates(parsed):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return []
    rows = []
    for item in parsed["items"]:
        if not isinstance(item, dict):
            continue
        url = _valid_http_url(item.get("html_url", ""))
        if not url:
            continue
        owner = item.get("owner") or item.get("user") or {}
        handle = str(owner.get("login") or "").strip()
        is_thread = bool(item.get("pull_request")) or "/issues/" in url or "/pull/" in url
        title = str(item.get("full_name") or item.get("title") or "").strip()
        body = _strip_html(item.get("description") or item.get("body") or "")
        content = "\n".join(part for part in (title, body) if part)
        if is_thread:
            reactions = item.get("reactions") or {}
            likes = reactions.get("total_count") if isinstance(reactions, dict) else 0
            retweets = 0
            replies = item.get("comments", 0)
        else:
            likes = item.get("stargazers_count", 0)
            retweets = item.get("forks_count", 0)
            replies = item.get("comments", 0)
        raw_id = item.get("id") or item.get("full_name") or ""
        explicit = [item.get("homepage")] if item.get("homepage") else []
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": str(raw_id),
                    "canonical_url": url,
                    "platform": "github",
                    "author_name": handle,
                    "author_handle": handle,
                    "content_text": content,
                    "created_at": item.get("created_at") or item.get("updated_at") or "",
                    "likes": likes,
                    "retweets": retweets,
                    "replies": replies,
                    "views": 0,
                    "external_urls": _collect_external_urls(url, explicit, body),
                }
            )
        )
    return rows


def extract_hn_candidates(parsed):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("hits"), list):
        return []
    rows = []
    for item in parsed["hits"]:
        if not isinstance(item, dict):
            continue
        obj_id = str(item.get("objectID") or "").strip()
        if not obj_id:
            continue
        url = f"https://news.ycombinator.com/item?id={obj_id}"
        title = str(item.get("title") or item.get("story_title") or "").strip()
        body = _strip_html(item.get("story_text") or item.get("comment_text") or "")
        content = "\n".join(part for part in (title, body) if part)
        author = str(item.get("author") or "").strip()
        explicit = [u for u in (item.get("url"), item.get("story_url")) if u]
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": obj_id,
                    "canonical_url": url,
                    "platform": "hn",
                    "author_name": author,
                    "author_handle": author,
                    "content_text": content,
                    "created_at": item.get("created_at") or item.get("created_at_i") or "",
                    "likes": item.get("points", 0),
                    "retweets": 0,
                    "replies": item.get("num_comments", 0),
                    "views": 0,
                    "external_urls": _collect_external_urls(url, explicit, body),
                }
            )
        )
    return rows


def extract_reddit_candidates(parsed):
    if not isinstance(parsed, dict):
        return []
    raw_data = parsed.get("data")
    if isinstance(raw_data, list):
        items = raw_data
    elif isinstance(raw_data, dict) and isinstance(raw_data.get("children"), list):
        items = [c.get("data") for c in raw_data["children"] if isinstance(c, dict)]
    else:
        return []
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        post_id = str(item.get("id") or "").strip()
        permalink = str(item.get("permalink") or "").strip()
        if permalink.startswith("/"):
            canonical_url = "https://www.reddit.com" + permalink.rstrip("/")
        elif post_id:
            canonical_url = f"https://www.reddit.com/comments/{post_id}"
        else:
            continue
        subreddit = str(item.get("subreddit") or "").strip()
        title = str(item.get("title") or "").strip()
        heading = f"[r/{subreddit}] {title}".strip() if subreddit and title else (title or f"r/{subreddit}")
        selftext = str(item.get("selftext") or "").strip()
        if selftext in ("[deleted]", "[removed]"):
            selftext = ""
        content = "\n".join(part for part in (heading, selftext) if part)
        author = str(item.get("author") or "").strip()
        if author in ("[deleted]", "[removed]"):
            author = ""
        explicit = [item.get("url")] if item.get("url") else []
        likes = item.get("score") if item.get("score") is not None else item.get("ups", 0)
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": post_id,
                    "canonical_url": canonical_url,
                    "platform": "reddit",
                    "author_name": author,
                    "author_handle": author,
                    "content_text": content,
                    "created_at": item.get("created_utc") or "",
                    "likes": likes,
                    "retweets": item.get("num_crossposts", 0),
                    "replies": item.get("num_comments", 0),
                    "views": 0,
                    "external_urls": _collect_external_urls(canonical_url, explicit, selftext),
                }
            )
        )
    return rows


def extract_bilibili_candidates(parsed):
    if not isinstance(parsed, dict):
        return []
    data = parsed.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        return []
    items = []
    for entry in data["result"]:
        if isinstance(entry, dict) and isinstance(entry.get("data"), list) and entry.get("result_type") == "video":
            items.extend(entry["data"])
        elif isinstance(entry, dict):
            items.append(entry)
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        bvid = str(item.get("bvid") or "").strip()
        aid = str(item.get("aid") or item.get("id") or "").strip()
        if bvid:
            canonical_url = f"https://www.bilibili.com/video/{bvid}"
            raw_id = bvid
        elif aid:
            canonical_url = f"https://www.bilibili.com/video/av{aid}"
            raw_id = f"av{aid}"
        else:
            raw_arc = str(item.get("arcurl") or "").strip()
            if raw_arc.startswith("//"):
                raw_arc = "https:" + raw_arc
            arcurl = _valid_http_url(raw_arc.replace("http://", "https://", 1))
            if not arcurl:
                continue
            canonical_url = arcurl
            raw_id = ""
        title = _strip_html(item.get("title") or "")
        desc = _strip_html(item.get("description") or "")
        content = "\n".join(part for part in (title, desc) if part)
        author = str(item.get("author") or "").strip()
        mid = str(item.get("mid") or "").strip()
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": raw_id,
                    "canonical_url": canonical_url,
                    "platform": "bilibili",
                    "author_name": author,
                    "author_handle": mid or author,
                    "content_text": content,
                    "created_at": item.get("pubdate") or item.get("senddate") or "",
                    "likes": item.get("like") if item.get("like") is not None else item.get("favorites", 0),
                    "retweets": 0,
                    "replies": item.get("review", 0),
                    "views": item.get("play", 0),
                    "external_urls": _collect_external_urls(canonical_url, (), desc),
                }
            )
        )
    return rows


def _yt_text(node):
    if not isinstance(node, dict):
        return ""
    if "simpleText" in node:
        return str(node["simpleText"]).strip()
    if isinstance(node.get("runs"), list):
        return "".join(str(r.get("text") or "") for r in node["runs"] if isinstance(r, dict)).strip()
    return ""


def _walk_video_renderers(obj, out):
    if isinstance(obj, dict):
        if "videoRenderer" in obj and isinstance(obj["videoRenderer"], dict):
            out.append(obj["videoRenderer"])
        for value in obj.values():
            _walk_video_renderers(value, out)
    elif isinstance(obj, list):
        for value in obj:
            _walk_video_renderers(value, out)


def _extract_yt_initial_data(raw_text):
    marker = re.search(r'(?:var\s+|window\[["\']?)?ytInitialData(?:["\']?\])?\s*=\s*', raw_text)
    if not marker:
        return None
    decoder = json.JSONDecoder()
    try:
        parsed, _ = decoder.raw_decode(raw_text[marker.end() :].lstrip())
        return parsed
    except json.JSONDecodeError:
        return None


def extract_youtube_candidates(raw_text):
    if not raw_text:
        return []
    parsed = None
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
    if parsed is None:
        parsed = _extract_yt_initial_data(raw_text)
    if not isinstance(parsed, dict):
        return []
    renderers = []
    _walk_video_renderers(parsed, renderers)
    rows = []
    for renderer in renderers:
        video_id = str(renderer.get("videoId") or "").strip()
        if not video_id:
            continue
        canonical_url = f"https://www.youtube.com/watch?v={video_id}"
        title = _yt_text(renderer.get("title"))
        snippet = _yt_text(renderer.get("descriptionSnippet"))
        if not snippet and isinstance(renderer.get("detailedMetadataSnippets"), list):
            parts = [
                _yt_text(s.get("snippetText"))
                for s in renderer["detailedMetadataSnippets"]
                if isinstance(s, dict)
            ]
            snippet = " ".join(p for p in parts if p)
        owner_node = renderer.get("ownerText") or renderer.get("longBylineText") or {}
        author_name = _yt_text(owner_node)
        author_handle = ""
        if isinstance(owner_node, dict) and isinstance(owner_node.get("runs"), list) and owner_node["runs"]:
            nav = owner_node["runs"][0].get("navigationEndpoint") or {}
            base_url = ((nav.get("browseEndpoint") or {}).get("canonicalBaseUrl") or "").strip()
            author_handle = base_url.lstrip("/").lstrip("@")
        views_text = _yt_text(renderer.get("viewCountText")) or _yt_text(renderer.get("shortViewCountText"))
        content = "\n".join(part for part in (title, snippet) if part)
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": video_id,
                    "canonical_url": canonical_url,
                    "platform": "youtube",
                    "author_name": author_name,
                    "author_handle": author_handle or author_name,
                    "content_text": content,
                    "created_at": "",
                    "likes": 0,
                    "retweets": 0,
                    "replies": 0,
                    "views": views_text,
                    "external_urls": _collect_external_urls(canonical_url, (), snippet),
                }
            )
        )
    return rows


def _local_tag(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(element, *names):
    wanted = set(names)
    for child in element:
        if _local_tag(child.tag) in wanted and child.text and child.text.strip():
            return child.text.strip()
    return ""


def _atom_link(entry):
    fallback = ""
    for child in entry:
        if _local_tag(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or (child.text or "")).strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").lower()
        if rel == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def _xml_author(element, canonical_url):
    for child in element:
        tag = _local_tag(child.tag)
        if tag == "creator" and child.text and child.text.strip():
            name = child.text.strip()
            return name, name
        if tag == "author":
            name = _child_text(child, "name") or (child.text or "").strip()
            if name:
                return name, name
    parts = urllib.parse.urlsplit(canonical_url)
    host = re.sub(r"^www\.", "", parts.netloc.lower())
    if host == "zenn.dev":
        segments = [s for s in parts.path.split("/") if s]
        if segments:
            return segments[0], segments[0]
    return "", ""


def extract_xml_feed_candidates(raw_bytes, source_url="", source_key=""):
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError:
        return []
    root_tag = _local_tag(root.tag)
    entries = []
    if root_tag == "rss":
        for channel in root:
            if _local_tag(channel.tag) == "channel":
                entries.extend(c for c in channel if _local_tag(c.tag) == "item")
    elif root_tag == "feed":
        entries = [c for c in root if _local_tag(c.tag) == "entry"]
    else:
        entries = [el for el in root.iter() if _local_tag(el.tag) in ("item", "entry")]

    source_host = re.sub(r"^www\.", "", urllib.parse.urlsplit(source_url).netloc.lower())
    rows = []
    for entry in entries:
        link = _atom_link(entry) or _child_text(entry, "link")
        canonical_url = _valid_http_url(link)
        if not canonical_url:
            continue
        host = re.sub(r"^www\.", "", urllib.parse.urlsplit(canonical_url).netloc.lower())
        if host == "zenn.dev" or source_host == "zenn.dev" or source_key.startswith("zenn"):
            platform = "zenn"
        elif host in ("youtube.com", "youtu.be"):
            platform = "youtube"
        else:
            inferred = _normalize_platform("", canonical_url)
            platform = inferred if inferred != "web" else "rss"

        raw_id = ""
        if platform == "zenn":
            match = re.match(r"^/([^/]+)/(?:articles|books|scraps)/([^/?#]+)", urllib.parse.urlsplit(canonical_url).path)
            if match:
                raw_id = f"{match.group(1)}/{match.group(2)}"
        elif platform == "youtube":
            vid = _child_text(entry, "videoid") or urllib.parse.parse_qs(urllib.parse.urlsplit(canonical_url).query).get("v", [""])[0]
            raw_id = vid
        if not raw_id:
            guid = _child_text(entry, "guid", "id")
            if guid and not guid.startswith(("http://", "https://")) and len(guid) <= 120:
                raw_id = guid

        title = _strip_html(_child_text(entry, "title"))
        desc = _strip_html(_child_text(entry, "description", "summary", "content"))
        content = "\n".join(part for part in (title, desc) if part)
        author_name, author_handle = _xml_author(entry, canonical_url)
        published = _child_text(entry, "pubdate", "published", "updated", "date")
        rows.append(
            normalize_candidate(
                {
                    "source_post_id": raw_id,
                    "canonical_url": canonical_url,
                    "platform": platform,
                    "author_name": author_name,
                    "author_handle": author_handle,
                    "content_text": content,
                    "created_at": published,
                    "likes": 0,
                    "retweets": 0,
                    "replies": 0,
                    "views": 0,
                    "external_urls": _collect_external_urls(canonical_url, (), desc),
                }
            )
        )
    return rows


def extract_from_snapshot(source_url, raw_bytes, source_key=""):
    host = urllib.parse.urlsplit(source_url).hostname or ""
    trimmed = raw_bytes.lstrip()
    if trimmed.startswith((b"{", b"[")):
        try:
            parsed = json.loads(raw_bytes)
        except json.JSONDecodeError:
            return []
        if host == "api.github.com":
            return extract_github_candidates(parsed)
        if host == "hn.algolia.com":
            return extract_hn_candidates(parsed)
        if "reddit" in host or source_key.startswith("reddit"):
            return extract_reddit_candidates(parsed)
        if host == "api.bilibili.com" or source_key.startswith("bilibili"):
            return extract_bilibili_candidates(parsed)
        if not host and isinstance(parsed, dict):
            if "items" in parsed:
                return extract_github_candidates(parsed)
            if "hits" in parsed:
                return extract_hn_candidates(parsed)
        return []
    if host in ("www.youtube.com", "youtube.com") and not trimmed.startswith(b"<?xml") and b"<feed" not in trimmed[:200]:
        return extract_youtube_candidates(raw_bytes.decode("utf-8", errors="replace"))
    if trimmed.startswith((b"<?xml", b"<rss", b"<feed")):
        return extract_xml_feed_candidates(raw_bytes, source_url=source_url, source_key=source_key)
    return []


def candidate_from_report_item(item):
    if not isinstance(item, dict):
        return None
    url = _valid_http_url(item.get("sourceUrl") or item.get("canonical_url") or "")
    if not url:
        return None
    platform = _normalize_platform(item.get("platform") or "", url)
    raw_id = ""
    if platform == "hn":
        raw_id = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("id", [""])[0]
    elif platform == "reddit":
        match = re.search(r"/comments/([a-z0-9]+)", url, re.I)
        raw_id = match.group(1).lower() if match else ""
    elif platform == "bilibili":
        match = re.search(r"/video/((?:BV[A-Za-z0-9]+)|(?:av\d+))", url)
        raw_id = match.group(1) if match else ""
    elif platform == "youtube":
        vid = norm_url(url)
        if vid.startswith("youtube.com/watch?v="):
            raw_id = vid.split("v=", 1)[1]
    elif platform == "github":
        raw_id = norm_url(url).removeprefix("github.com/")
    return normalize_candidate(
        {
            "source_post_id": raw_id,
            "canonical_url": url,
            "platform": platform,
            "author_name": item.get("author_name") or item.get("author") or "",
            "author_handle": item.get("author_handle") or "",
            "content_text": item.get("content_text") or item.get("title") or "",
            "created_at": item.get("created_at") or item.get("date") or "",
            "likes": item.get("likes", 0),
            "retweets": item.get("retweets", 0),
            "replies": item.get("replies", 0),
            "views": item.get("views", 0),
            "external_urls": item.get("external_urls") or [],
        }
    )


def _safe_snapshot_path(base_dir, filename):
    if not filename or "/" in filename or "\\" in filename:
        return None
    target = (base_dir / filename).resolve()
    if not target.is_relative_to(base_dir.resolve()) or not target.is_file():
        return None
    return target


def _dedupe_and_filter(candidates, platforms=None, limit=None):
    allowed = None
    if platforms:
        allowed = {_normalize_platform(p) if p.strip().lower() in PLATFORM_ALIASES else p.strip().lower() for p in platforms if p.strip()}
    deduped = []
    seen_urls = set()
    seen_ids = set()
    for candidate in candidates:
        if allowed is not None and candidate["platform"] not in allowed:
            continue
        url_key = norm_url(candidate["canonical_url"])
        id_key = candidate["source_post_id"]
        if url_key in seen_urls or id_key in seen_ids:
            continue
        seen_urls.add(url_key)
        seen_ids.add(id_key)
        deduped.append(candidate)
        if limit is not None and len(deduped) >= limit:
            break
    return deduped


def export_from_path(input_path, *, topic_id=None, platforms=None, limit=None):
    path = Path(input_path)
    if not path.exists():
        raise ValueError(f"Input path does not exist: {path}")

    if path.is_dir():
        base_dir = path
        report_file = path / "report.json"
        manifest_file = path / "manifest.json"
    else:
        base_dir = path.parent
        report_file = path
        manifest_file = base_dir / "manifest.json"

    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.is_file() else {}
    if not isinstance(report, dict):
        raise ValueError(f"Expected JSON object in report: {report_file}")

    records = report.get("sources")
    if not isinstance(records, list) and manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        records = manifest if isinstance(manifest, list) else []
    records = records or []

    collected = []
    for receipt in records:
        if not isinstance(receipt, dict) or not receipt.get("ok"):
            continue
        snap = _safe_snapshot_path(base_dir, receipt.get("file"))
        if snap is None:
            continue
        collected.extend(
            extract_from_snapshot(
                source_url=str(receipt.get("url") or ""),
                raw_bytes=snap.read_bytes(),
                source_key=str(receipt.get("key") or ""),
            )
        )

    for item in report.get("candidates") or []:
        converted = candidate_from_report_item(item)
        if converted is not None:
            collected.append(converted)

    candidates = _dedupe_and_filter(collected, platforms=platforms, limit=limit)
    return {
        "schema_version": SCHEMA_VERSION,
        "source": SOURCE_NAME,
        "topic_id": topic_id or report.get("topicId") or None,
        "run_id": report.get("runId") or None,
        "since": report.get("since") or None,
        "exported_at": utcnow_iso(),
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def find_latest_run_dir(topic_id, root=ROOT):
    cache_dir = Path(root) / ".cache" / "atlas" / topic_id
    if not cache_dir.is_dir():
        raise ValueError(f"No discovery cache found for topic '{topic_id}' under {cache_dir}; pass --input or --collect")
    runs = sorted(p for p in cache_dir.iterdir() if p.is_dir() and ((p / "report.json").is_file() or (p / "manifest.json").is_file()))
    if not runs:
        raise ValueError(f"No discovery runs found for topic '{topic_id}' under {cache_dir}; pass --input or --collect")
    return runs[-1]


def validate_post_url(url):
    cleaned = str(url or "").strip()
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("post_url must be an http(s) URL without embedded credentials")
    return cleaned


def post_payload(post_url, payload, *, token=None, timeout=15):
    url = validate_post_url(post_url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "waytoagi-gallery/atlas-export-launch-ops",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            status = response.status
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:400]
        raise OSError(f"POST {url} failed with HTTP {err.code}: {detail}") from None
    try:
        parsed_resp = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        parsed_resp = raw[:400]
    return {
        "posted": True,
        "url": url,
        "status": status,
        "candidate_count": payload["candidate_count"],
        "response": parsed_resp,
    }


def _guard_output_path(output_path, root=ROOT):
    resolved = Path(output_path).resolve()
    for topic in topics(root):
        if resolved.is_relative_to(topic.data.resolve()) or resolved.is_relative_to(topic.public.resolve()):
            raise ValueError("Export path must stay outside accepted topic data/public directories")
    return resolved


def add_export_arguments(parser):
    parser.add_argument("--input", type=Path, help="Discovery run directory or report.json path")
    parser.add_argument("--topic", help="Configured topic ID (resolves latest .cache/atlas/<topic> run or runs --collect)")
    parser.add_argument("--collect", action="store_true", help="Run atlas discovery first before exporting")
    parser.add_argument("--since", help="Lookback date YYYY-MM-DD when used with --collect")
    parser.add_argument("--only", help="Comma-separated source keys when used with --collect")
    parser.add_argument("--output-dir", type=Path, help="Discovery output directory when used with --collect")
    parser.add_argument("--workers", type=int, default=2, help="Discovery concurrency when used with --collect")
    parser.add_argument("--platform", help="Comma-separated platform filter (e.g. github,hn,reddit,bilibili,youtube,zenn)")
    parser.add_argument("--limit", type=int, help="Maximum number of candidates to export")
    parser.add_argument("--output", type=Path, help="Write exported JSON payload to this file")
    parser.add_argument("--post-url", help="Optional model-launch-ops HTTP endpoint to POST exported JSON")
    parser.add_argument("--token-env", default="LAUNCH_OPS_TOKEN", help="Env var holding optional Bearer token for --post-url")
    parser.add_argument("--timeout", type=int, default=15, help="HTTP timeout in seconds for --post-url (1..120)")
    parser.add_argument("--dry-run", action="store_true", help="Output JSON without sending HTTP POST or fetching live data")
    return parser


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m atlas.export_launch_ops",
        description="Export atlas discovery snapshots into standardized model-launch-ops candidate JSON.",
    )
    return add_export_arguments(parser)


def run_cli(args, root=ROOT):
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be a positive integer")
    if args.timeout < 1 or args.timeout > 120:
        raise ValueError("--timeout must be between 1 and 120 seconds")
    if args.post_url:
        validate_post_url(args.post_url)

    platforms = [p.strip() for p in args.platform.split(",") if p.strip()] if args.platform else None

    if args.collect:
        if not args.topic:
            raise ValueError("--collect requires --topic")
        topic = load_topic(args.topic, root=root)
        from .collectors.discovery import run_discovery

        if args.dry_run:
            plan, status = run_discovery(topic, since=args.since, only=args.only, dry_run=True, workers=args.workers)
            payload = {
                "schema_version": SCHEMA_VERSION,
                "source": SOURCE_NAME,
                "topic_id": topic.id,
                "run_id": None,
                "since": plan["since"],
                "exported_at": utcnow_iso(),
                "dry_run": True,
                "discovery_sources": plan["sources"],
                "candidate_count": 0,
                "candidates": [],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return status
        summary, _ = run_discovery(
            topic,
            since=args.since,
            only=args.only,
            output_dir=args.output_dir,
            dry_run=False,
            workers=args.workers,
        )
        input_path = Path(summary["report"]).parent
        topic_id = topic.id
    elif args.input:
        input_path = args.input
        topic_id = args.topic
    elif args.topic:
        topic = load_topic(args.topic, root=root)
        input_path = find_latest_run_dir(topic.id, root=root)
        topic_id = topic.id
    else:
        raise ValueError("Provide --input <run-dir|report.json> or --topic <topic-id>")

    payload = export_from_path(input_path, topic_id=topic_id, platforms=platforms, limit=args.limit)

    if args.output:
        destination = _guard_output_path(args.output, root=root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.post_url and not args.dry_run:
        token = (os.environ.get(args.token_env) or "").strip() or None
        result = post_payload(args.post_url, payload, token=token, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_cli(args)
    except (ValueError, OSError) as error:
        print(f"atlas: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
