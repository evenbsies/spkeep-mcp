"""Stdlib-only MCP over newline-delimited JSON-RPC on stdio.

Search the public spkeep Space archive and retrieve tweet media links.
Space audio stays on the website; transcripts are excerpts only.
"""

from __future__ import annotations

from collections import OrderedDict
import gzip
import http.client
import io
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://spkeep.com"
VERSION = "0.1.0"
USER_AGENT = f"spkeep-mcp/{VERSION} (+{BASE})"
PROTOCOL_VERSIONS = (
    "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05",
)
CATEGORIES = [
    "tech", "crypto", "gaming", "sports", "music", "news", "business", "talk",
]
TWEET_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
}
SPACE_ID_RE = re.compile(r"[A-Za-z0-9]{8,32}")
HANDLE_RE = re.compile(r"@?[A-Za-z0-9_]{1,15}")
TWEET_PATH_RE = re.compile(
    r"/(?:[A-Za-z0-9_]{1,15}/status|i/status)/([0-9]{5,25})"
    r"(?:/(?:photo|video)/[0-9]+)?/?"
)
_EXPLORE_LINE = re.compile(
    r"^- \*\*\[(.+?)\]\(https://spkeep\.com/space/"
    r"([A-Za-z0-9]{8,32})\)\*\* by @([A-Za-z0-9_]{1,15}) \((.+?)\)$",
    re.M,
)

MAX_INPUT = 65536
MAX_DEPTH = 48
MAX_WIRE = 16 * 1024 * 1024
MAX_BODY = 32 * 1024 * 1024
_CACHE_TTL = 300.0
_CACHE_ENTRIES = 32
_CACHE_BYTES = 16 * 1024 * 1024
_cache: OrderedDict[tuple[str, str], tuple[float, str, int]] = OrderedDict()


class UpstreamError(RuntimeError):
    """An unreadable or unsuccessful upstream response."""


class RateLimited(UpstreamError):
    """Throttling must not trigger retries or explore fallback."""


class NotFound(UpstreamError):
    """An explicit HTTP 404, rather than a connectivity failure."""


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _depth_ok(value: object, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("JSON nesting is too deep")
    if isinstance(value, dict):
        for child in value.values():
            _depth_ok(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _depth_ok(child, depth + 1)


def _loads(text: str) -> object:
    value = json.loads(text, parse_constant=_reject_constant)
    _depth_ok(value)
    return value


def _read_text(response) -> str:
    """Bound both the transferred body and gzip expansion."""
    raw = response.read(MAX_WIRE + 1)
    if len(raw) > MAX_WIRE:
        raise UpstreamError("spkeep response exceeds the transfer-size limit")
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(MAX_BODY + 1)
    elif encoding not in ("", "identity"):
        raise UpstreamError("Unsupported spkeep content encoding")
    if len(raw) > MAX_BODY:
        raise UpstreamError("spkeep response exceeds the decoded-size limit")
    return raw.decode("utf-8")


def _http(url: str, accept: str, body: bytes | None = None,
          as_json: bool = False):
    """Two attempts for transient failures; never retry HTTP 429.

    The public parse POST is a read-only lookup. Media links are not cached.
    JSON decoding occurs inside the attempt so truncated JSON can be retried.
    """
    last_error: Exception | None = None
    for attempt in range(2):
        if attempt:
            time.sleep(0.5)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "gzip",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(
                request, timeout=30 if body is not None else 25,
            ) as response:
                text = _read_text(response)
            return _loads(text) if as_json else text
        except urllib.error.HTTPError as err:
            code = err.code
            message = f"HTTP {code}"
            try:
                detail = _loads(_read_text(err))
                if isinstance(detail, dict):
                    error = detail.get("error")
                    if isinstance(error, str) and error:
                        message += ": " + error[:300]
            except Exception:
                pass
            finally:
                err.close()
            if code == 429:
                raise RateLimited("spkeep rate limited the request; try later") from err
            if code == 404:
                raise NotFound(f"spkeep returned {message}") from err
            if code not in (500, 502, 503, 504):
                raise UpstreamError(f"spkeep returned {message}") from err
            last_error = UpstreamError(message)
        except UpstreamError:
            raise
        except (
            urllib.error.URLError, http.client.HTTPException, OSError,
            EOFError, ValueError, RecursionError, OverflowError,
        ) as err:
            last_error = err
    raise UpstreamError(
        f"Could not read spkeep response ({type(last_error).__name__}); try again"
    ) from last_error


def _prune_cache(now: float) -> None:
    for key, (created, _, _) in list(_cache.items()):
        if now - created >= _CACHE_TTL:
            del _cache[key]
    while (
        len(_cache) > _CACHE_ENTRIES
        or sum(entry[2] for entry in _cache.values()) > _CACHE_BYTES
    ):
        _cache.popitem(last=False)


def _fetch(url: str, accept: str) -> str:
    key = (url, accept)
    now = time.monotonic()
    _prune_cache(now)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key][1]
    text = _http(url, accept)
    size = len(text.encode("utf-8"))
    if size <= _CACHE_BYTES:
        _cache[key] = (time.monotonic(), text, size)
        _prune_cache(time.monotonic())
    return text


def _object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise UpstreamError(f"spkeep returned invalid {label}: expected object")
    return value


def _typed(obj: dict, names: str, kind: type) -> None:
    for name in names.split():
        value = obj.get(name)
        if value is None:
            continue
        valid = isinstance(value, kind)
        if kind is int:
            valid = type(value) is int and value >= 0
        if not valid:
            raise UpstreamError(f"spkeep returned invalid field: {name}")


def _records(obj: dict, key: str) -> list[dict]:
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, dict) for item in value
    ):
        raise UpstreamError(f"spkeep returned invalid list: {key}")
    return value


def _strings(obj: dict, key: str) -> list[str]:
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
        raise UpstreamError(f"spkeep returned invalid string list: {key}")
    return value


def _validate_space(space: dict) -> None:
    _typed(
        space,
        "space_id title creator_name creator_screen_name started_at "
        "duration_formatted category url transcript",
        str,
    )
    if not isinstance(space.get("space_id"), str) or not SPACE_ID_RE.fullmatch(
        space["space_id"]
    ):
        raise UpstreamError("spkeep returned an invalid Space id")
    handle = space.get("creator_screen_name")
    if handle and not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
        raise UpstreamError("spkeep returned an invalid host handle")
    summary = space.get("summary")
    if summary is None:
        return
    summary = _object(summary, "summary")
    _typed(summary, "overview", str)
    _strings(summary, "keywords")
    points = summary.get("key_points")
    if points is None:
        return
    if not isinstance(points, list):
        raise UpstreamError("spkeep returned invalid key_points")
    for point in points:
        if isinstance(point, dict):
            _strings(point, "points")
        elif not isinstance(point, str):
            raise UpstreamError("spkeep returned invalid key point")


def _archive(params: dict) -> dict:
    url = f"{BASE}/api/archive?{urllib.parse.urlencode(params)}"
    try:
        data = _object(_http(url, "application/json", as_json=True), "archive")
        _typed(data, "total", int)
        _typed(data, "has_more", bool)
        for space in _records(data, "spaces"):
            _validate_space(space)
        return data
    except UpstreamError:
        raise
    except Exception as err:
        raise UpstreamError("spkeep archive returned unreadable data") from err


def _trim(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    if not isinstance(text, str):
        raise UpstreamError("spkeep returned invalid text: expected string")
    if text == "":
        return None
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    prefix = text[:limit]
    return prefix.rsplit(" ", 1)[0] + "…" if " " in prefix else prefix + "…"


def _abs(path: str | None) -> str | None:
    if path is None:
        return None
    if not isinstance(path, str) or len(path) > 16384:
        raise UpstreamError("spkeep returned an invalid URL")
    if path == "":
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in path):
        raise UpstreamError("spkeep returned an invalid URL")
    try:
        url = urllib.parse.urljoin(BASE + "/", path)
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
        ):
            raise ValueError("unsafe URL")
        parsed.port
        return url
    except ValueError as err:
        raise UpstreamError("spkeep returned an invalid URL") from err


def _space_card(space: dict, with_summary: bool = False) -> dict:
    _validate_space(space)
    handle = space.get("creator_screen_name")
    card = {
        "space_id": space["space_id"],
        "title": space.get("title") or None,
        "host": space.get("creator_name"),
        "host_handle": handle,
        "host_page": f"{BASE}/spkeeper/{handle}" if handle else None,
        "started_at": space.get("started_at"),
        "duration": space.get("duration_formatted"),
        "category": space.get("category"),
        "spkeep_page": f"{BASE}/space/{space['space_id']}",
        "x_url": _abs(space.get("url")),
        "has_transcript": bool(space.get("transcript")),
    }
    if with_summary:
        summary = space.get("summary") or {}
        points = []
        for point in summary.get("key_points") or []:
            points.extend(point.get("points") or [] if isinstance(point, dict) else [point])
        card.update(
            summary=_trim(summary.get("overview"), 600),
            key_points=points[:5],
            keywords=(summary.get("keywords") or [])[:10],
        )
    return card


def _input_url(value: object):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("URL must be a string of at most 2048 characters")
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("URL must not contain whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in TWEET_HOSTS:
            raise ValueError("Use an http(s) x.com or twitter.com URL")
        return parsed
    except ValueError as err:
        raise ValueError("Use a valid X or Twitter URL without credentials or a port") from err


def _extract_space_id(value: object) -> str:
    if isinstance(value, str):
        value = value.strip()
        if SPACE_ID_RE.fullmatch(value):
            return value
    parsed = _input_url(value)
    match = re.fullmatch(r"/i/spaces/([A-Za-z0-9]{8,32})/?", parsed.path)
    if not match:
        raise ValueError("Pass a Space id or https://x.com/i/spaces/<id> URL")
    return match.group(1)


def _normalize_tweet_url(value: object) -> str:
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[0-9]{5,25}", value):
            return f"https://x.com/i/status/{value}"
    parsed = _input_url(value)
    match = TWEET_PATH_RE.fullmatch(parsed.path)
    if not match:
        raise ValueError("Pass a tweet URL or numeric tweet id; use resolve_space_url for Spaces")
    return f"https://x.com/i/status/{match.group(1)}"


def _explore_cards(category: str | None = None) -> list[dict]:
    cards = {}
    for page in ([category] if category else [None, *CATEGORIES]):
        url = f"{BASE}/explore/{page}" if page else f"{BASE}/explore"
        try:
            markdown = _fetch(url, "text/markdown")
        except RateLimited:
            raise
        except UpstreamError:
            continue
        for title, space_id, handle, duration in _EXPLORE_LINE.findall(markdown):
            cards.setdefault(space_id, {
                "space_id": space_id, "title": title,
                "host_handle": handle, "host_page": f"{BASE}/spkeeper/{handle}",
                "duration": duration, "category": page,
                "spkeep_page": f"{BASE}/space/{space_id}",
                "x_url": f"https://x.com/i/spaces/{space_id}",
            })
    return list(cards.values())


def search_spaces(args: dict) -> dict:
    args = _validate_args("search_spaces", args)
    query = args.get("query", "").strip()
    host = args.get("host", "").strip().removeprefix("@")
    category = args.get("category", "")
    limit, page = args.get("limit", 5), args.get("page", 1)
    params = {
        "page": page,
        "per_page": 20 if category or (host and query) else limit,
    }
    if host or query or category:
        params["q"] = host or query or category
    try:
        data = _archive(params)
    except RateLimited:
        raise
    except UpstreamError:
        cards = _explore_cards(category or None)
        if host:
            cards = [c for c in cards if c["host_handle"].lower() == host.lower()]
        if query:
            cards = [
                c for c in cards
                if query.lower() in c["title"].lower()
                or query.lower() in c["host_handle"].lower()
            ]
        return {
            "total_matches": None, "page": 1,
            "returned": min(len(cards), limit), "spaces": cards[:limit],
            "note": "Archive unavailable; recent explore-page results only, "
                    "not the full ~1,128 archive. Requested pagination is not "
                    "available in fallback mode. Retry for full results.",
        }
    spaces = _records(data, "spaces")
    for space in spaces:
        _validate_space(space)
    if host:
        spaces = [s for s in spaces if (s.get("creator_screen_name") or "").lower() == host.lower()]
    if category:
        spaces = [s for s in spaces if (s.get("category") or "").lower() == category]
    if host and query:
        spaces = [s for s in spaces if query.lower() in (s.get("title") or "").lower()]
    return {
        "total_matches": data.get("total"), "page": page,
        "returned": min(len(spaces), limit),
        "total_scope": "upstream free-text search, before local filters",
        "note": "About 1,128 recorded Spaces; transcripts cover only part of "
                "the archive. Host/category and combined filters apply to "
                "the fetched page, so pages may be short. Open spkeep_page "
                "to listen or download Space audio.",
        "spaces": [_space_card(s, True) for s in spaces[:limit]],
    }


def list_host_spaces(args: dict) -> dict:
    args = _validate_args("list_host_spaces", args)
    handle = args["handle"].strip().removeprefix("@")
    limit, page = args.get("limit", 10), args.get("page", 1)
    base = {"host_handle": handle, "host_page": f"{BASE}/spkeeper/{handle}"}
    try:
        data = _archive({"q": handle, "page": page, "per_page": 20})
    except RateLimited:
        raise
    except UpstreamError:
        cards = [c for c in _explore_cards() if c["host_handle"].lower() == handle.lower()]
        return {
            **base, "archived_spaces_total": None, "page": 1,
            "returned": min(len(cards), limit), "spaces": cards[:limit],
            "note": "Archive unavailable; recent Spaces only, without "
                    "pagination. The host page lists everything archived.",
        }
    spaces = _records(data, "spaces")
    for space in spaces:
        _validate_space(space)
    spaces = [
        s for s in spaces
        if (s.get("creator_screen_name") or "").lower() == handle.lower()
    ]
    return {
        **base, "archived_spaces_total": data.get("total"), "page": page,
        "total_scope": "upstream free-text search, not an exact host count",
        "returned": min(len(spaces), limit),
        "note": "Exact host filtering applies only to the fetched search page.",
        "spaces": [_space_card(s) for s in spaces[:limit]],
    }


def _space_markdown(space_id: str) -> str:
    markdown = _fetch(f"{BASE}/space/{space_id}", "text/markdown")
    if not isinstance(markdown, str):
        raise UpstreamError("spkeep returned a non-text Space page")
    if re.match(r"\s*<(?:!doctype|html)\b", markdown, re.I):
        raise UpstreamError("spkeep returned HTML instead of a readable Space page")
    if not re.search(r"^# .+", markdown, re.M):
        raise UpstreamError("spkeep returned an unreadable Space page")
    return markdown


def get_space(args: dict) -> dict:
    args = _validate_args("get_space", args)
    space_id = _extract_space_id(args.get("space_id") or args.get("url"))
    markdown = _space_markdown(space_id)

    def section(name: str) -> str | None:
        match = re.search(
            rf"^## {re.escape(name)}[ \t]*\r?\n(.*?)(?=^## |\Z)",
            markdown, re.M | re.S,
        )
        return match.group(1).strip() if match else None

    def field(label: str) -> str | None:
        match = re.search(
            rf"^- \*\*{re.escape(label)}\*\*:[ \t]*(.+)$", markdown, re.M,
        )
        return match.group(1).strip() if match else None

    title = re.search(r"^# (.+)$", markdown, re.M)
    return {
        "space_id": space_id, "title": title.group(1).strip() if title else None,
        "host": field("Host"), "duration": field("Duration"),
        "date": field("Date"), "category": field("Category"),
        "spkeep_page": f"{BASE}/space/{space_id}",
        "x_url": f"https://x.com/i/spaces/{space_id}",
        "summary": _trim(section("Summary"), 4000),
        "transcript_excerpt": _trim(
            section("Transcript (excerpt)") or section("Transcript"),
            args.get("transcript_chars", 2000),
        ),
        "transcript_note": "Excerpt only; transcripts cover part of the archive. "
                           "Full text, when available, and Space audio playback "
                           "and download are on the spkeep page.",
    }


def resolve_space_url(args: dict) -> dict:
    args = _validate_args("resolve_space_url", args)
    space_id = _extract_space_id(args.get("url") or args.get("space_id"))
    title = None
    try:
        markdown = _space_markdown(space_id)
        match = re.search(r"^# (.+)$", markdown, re.M)
        title = match.group(1).strip() if match else None
        archived = True
    except NotFound:
        archived = False
    return {
        "space_id": space_id, "x_url": f"https://x.com/i/spaces/{space_id}",
        "in_spkeep_archive": archived, "title": title,
        "spkeep_page": f"{BASE}/space/{space_id}" if archived else None,
        "next_step": (
            "Open the spkeep page to listen, read the summary/transcript, "
            "or download Space audio."
            if archived else
            "Not found in the public archive. Paste the X Space link into "
            "https://spkeep.com/ to fetch and download it there instead."
        ),
    }


def _validate_tweet(value: object) -> dict:
    res = _object(value, "tweet")
    _typed(res, "tweet_id tweet_url text created_at photos_zip_url error", str)
    tweet_id = res.get("tweet_id")
    if tweet_id and not re.fullmatch(r"[0-9]{5,25}", tweet_id):
        raise UpstreamError("spkeep returned an invalid tweet id")
    if res.get("error"):
        raise UpstreamError("spkeep could not resolve that tweet")
    if res.get("author") is not None:
        _typed(_object(res["author"], "author"), "name screen_name", str)
    for media in _records(res, "media"):
        _typed(media, "type thumbnail audio_mp3_url audio_m4a_url gif_url", str)
        _typed(media, "width height", int)
        duration = media.get("duration_seconds")
        if duration is not None and (
            type(duration) not in (int, float)
            or not math.isfinite(duration) or duration < 0
        ):
            raise UpstreamError("spkeep returned invalid duration_seconds")
        for variant in _records(media, "variants"):
            _typed(variant, "label resolution direct_url download_url", str)
            _typed(variant, "bitrate size_bytes", int)
    for photo in _records(res, "photos"):
        _typed(photo, "filename direct_url download_url", str)
    return res


def _resolve_tweet(value: str) -> dict:
    url = _normalize_tweet_url(value)
    return _validate_tweet(_http(
        f"{BASE}/api/video/parse", "application/json",
        json.dumps({"url": url}).encode(), as_json=True,
    ))


def _tweet_arg(args: dict) -> str:
    return _normalize_tweet_url(args.get("url") or args.get("tweet_id"))


def _tweet_head(res: dict) -> dict:
    author = res.get("author") or {}
    tweet_id = res.get("tweet_id")
    return {
        "tweet_id": tweet_id, "tweet_url": _abs(res.get("tweet_url")),
        "author": author.get("name"), "author_handle": author.get("screen_name"),
        "text": _trim(res.get("text"), 500), "created_at": res.get("created_at"),
        "share_page": f"{BASE}/v/{tweet_id}" if tweet_id else None,
    }


def get_video_download_links(args: dict) -> dict:
    args = _validate_args("get_video_download_links", args)
    res = _validate_tweet(_resolve_tweet(_tweet_arg(args)))
    videos = []
    for media in _records(res, "media"):
        variants = [{
            "quality": v.get("label"), "resolution": v.get("resolution"),
            "bitrate": v.get("bitrate"), "size_bytes": v.get("size_bytes"),
            "direct_mp4_url": _abs(v.get("direct_url")),
            "spkeep_download_url": _abs(v.get("download_url")),
        } for v in _records(media, "variants")]
        videos.append({
            "type": media.get("type"),
            "duration_seconds": media.get("duration_seconds"),
            "width": media.get("width"), "height": media.get("height"),
            "thumbnail": _abs(media.get("thumbnail")), "variants": variants,
            "audio_mp3_url": _abs(media.get("audio_mp3_url")),
            "audio_m4a_url": _abs(media.get("audio_m4a_url")),
            "gif_url": _abs(media.get("gif_url")),
        })
    return {
        **_tweet_head(res), "videos": videos,
        "note": (
            "Variants are the original qualities X serves, in API order. "
            "direct_mp4_url is X's file link; spkeep_download_url saves with "
            "a filename. Signed spkeep links expire after about one hour; "
            "call again for fresh links. Free, no X login. Website subtitles: "
            "spkeep.com/twitter-video-to-text (15-minute cap)."
            if videos else
            "No video or GIF in this tweet. For photos use "
            "get_image_download_links; otherwise open share_page."
        ),
    }


def get_image_download_links(args: dict) -> dict:
    args = _validate_args("get_image_download_links", args)
    res = _validate_tweet(_resolve_tweet(_tweet_arg(args)))
    images = [{
        "filename": photo.get("filename"),
        "direct_image_url": _abs(photo.get("direct_url")),
        "spkeep_download_url": _abs(photo.get("download_url")),
    } for photo in _records(res, "photos")]
    return {
        **_tweet_head(res), "images": images,
        "all_images_zip_url": _abs(res.get("photos_zip_url")),
        "note": (
            "Original-quality images. Signed spkeep download/ZIP links expire "
            "after about one hour; call again for fresh links. Free, no X login."
            if images else
            "No photos in this tweet. For video use get_video_download_links; "
            "otherwise open share_page."
        ),
    }


def _string(description: str, maximum: int = 2048) -> dict:
    return {
        "type": "string", "minLength": 1, "maxLength": maximum,
        "description": description,
    }


def _integer(default: int, maximum: int, minimum: int = 1) -> dict:
    return {
        "type": "integer", "minimum": minimum,
        "maximum": maximum, "default": default,
    }


def _tool(name: str, description: str, properties: dict,
          required: tuple[str, ...] = (), alternatives: tuple[str, ...] = ()) -> dict:
    schema = {
        "type": "object", "properties": properties,
        "additionalProperties": False, "required": list(required),
    }
    if alternatives:
        schema["anyOf"] = [{"required": [key]} for key in alternatives]
    return {
        "name": name, "description": description, "inputSchema": schema,
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": True,
        },
    }


TOOLS = [
    _tool(
        "search_spaces",
        "Search about 1,128 archived X Spaces by keyword, host or category. "
        "Returns short summaries and page links, never Space audio. "
        "Transcripts cover only part of the archive. Extra filters apply "
        "to the fetched page; fallback searches recent explore pages only.",
        {
            "query": _string("Keyword in titles/hosts.", 500),
            "host": _string("X host handle, optionally prefixed with @.", 32),
            "category": {"type": "string", "enum": CATEGORIES},
            "limit": _integer(5, 10), "page": _integer(1, 200),
        },
    ),
    _tool(
        "get_space",
        "Get an archived Space summary and transcript excerpt when available. "
        "Not every Space has a transcript. Full text and Space audio playback "
        "or download remain on the linked spkeep page.",
        {
            "space_id": _string("Space id or X Space URL."),
            "url": _string("X Space URL."),
            "transcript_chars": _integer(2000, 8000, 200),
        },
        alternatives=("space_id", "url"),
    ),
    _tool(
        "list_host_spaces",
        "List a host's archived Spaces from one search page, newest first. "
        "Exact host filtering is local; the upstream total is not necessarily "
        "an exact host count. Includes the host page link.",
        {
            "handle": _string("X handle, optionally prefixed with @.", 32),
            "limit": _integer(10, 10), "page": _integer(1, 200),
        },
        required=("handle",),
    ),
    _tool(
        "resolve_space_url",
        "Resolve a Space id or X Space URL to its archived spkeep page. "
        "An explicit HTTP 404 means not found; temporary failures are errors. "
        "Does not download Space audio.",
        {
            "url": _string("X Space URL or bare id."),
            "space_id": _string("Space id or X Space URL."),
        },
        alternatives=("url", "space_id"),
    ),
    _tool(
        "get_video_download_links",
        "Get all video/GIF qualities returned by X, direct MP4 and signed "
        "spkeep download links, metadata, available MP3/M4A/GIF links, and "
        "a share page. Free, no X login. Signed links expire in about one hour.",
        {
            "url": _string("X tweet URL or bare numeric tweet id."),
            "tweet_id": _string("Bare numeric tweet id.", 25),
        },
        alternatives=("url", "tweet_id"),
    ),
    _tool(
        "get_image_download_links",
        "Get original-quality tweet photo links and the available ZIP link. "
        "Free, no X login. Signed spkeep download links expire in about one hour.",
        {
            "url": _string("X tweet URL or bare numeric tweet id."),
            "tweet_id": _string("Bare numeric tweet id.", 25),
        },
        alternatives=("url", "tweet_id"),
    ),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_HANDLERS = {
    "search_spaces": search_spaces, "get_space": get_space,
    "list_host_spaces": list_host_spaces, "resolve_space_url": resolve_space_url,
    "get_video_download_links": get_video_download_links,
    "get_image_download_links": get_image_download_links,
}


def _validate_args(name: str, args: object) -> dict:
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    schema = _SCHEMAS[name]
    properties = schema["properties"]
    if any(key not in properties for key in args):
        raise ValueError("Unknown tool argument")
    for key in schema["required"]:
        if key not in args:
            raise ValueError(f"Missing required argument: {key}")
    alternatives = schema.get("anyOf")
    if alternatives and not any(
        all(key in args for key in option["required"]) for option in alternatives
    ):
        raise ValueError("Provide one of: " + ", ".join(
            option["required"][0] for option in alternatives
        ))
    for key, value in args.items():
        spec = properties[key]
        if spec["type"] == "integer":
            if type(value) is not int:
                raise ValueError(f"{key} must be an integer, not a boolean")
            if not spec["minimum"] <= value <= spec["maximum"]:
                raise ValueError(
                    f"{key} must be between {spec['minimum']} and {spec['maximum']}"
                )
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            if not value.strip() or len(value) > spec.get("maxLength", 2048):
                raise ValueError(f"{key} is empty or too long")
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError(f"{key} must be one of: {', '.join(spec['enum'])}")
            if key in ("host", "handle") and not HANDLE_RE.fullmatch(value.strip()):
                raise ValueError(f"{key} must be an X handle")
    return args


def _rpc_error(req_id: object, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0", "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _dispatch(req: object) -> dict | None:
    if not isinstance(req, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    has_id = "id" in req
    req_id = req.get("id")
    valid_id = req_id is None or type(req_id) in (str, int)
    if (
        req.get("jsonrpc") != "2.0"
        or not isinstance(req.get("method"), str)
        or not req["method"] or not valid_id
    ):
        return _rpc_error(req_id if valid_id and has_id else None, -32600, "Invalid Request")

    method = req["method"]
    # Notifications never receive replies and never execute tool calls.
    if not has_id:
        return None

    def result(payload: dict) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "result": payload}

    params = req.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, "params must be an object")
    if method == "initialize":
        version = params.get("protocolVersion")
        if not isinstance(version, str) or not version or len(version) > 100:
            return _rpc_error(req_id, -32602, "protocolVersion must be a nonempty string")
        # Permit omitted clientInfo/capabilities for lightweight clients, but
        # validate their types when supplied.
        if "capabilities" in params and not isinstance(params["capabilities"], dict):
            return _rpc_error(req_id, -32602, "capabilities must be an object")
        if "clientInfo" in params:
            info = params["clientInfo"]
            if not isinstance(info, dict) or any(
                not isinstance(info.get(key), str) for key in ("name", "version")
            ):
                return _rpc_error(req_id, -32602, "Invalid clientInfo")
        return result({
            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": "spkeep-mcp",
                "title": "spkeep X Space Archive + Video/Image Downloader",
                "version": VERSION,
            },
            "instructions": "Search archived X Spaces and retrieve tweet media "
                            "links. Send users to spkeep_page for Space audio. "
                            "Transcripts are excerpts and cover only part of "
                            "the archive. Signed media links expire in about an hour.",
        })
    if method == "ping":
        return result({})
    if method == "tools/list":
        if "cursor" in params:
            return _rpc_error(req_id, -32602, "This server does not issue pagination cursors")
        return result({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in _HANDLERS:
            return _rpc_error(req_id, -32602, "Unknown or invalid tool name")
        try:
            args = _validate_args(name, params.get("arguments", {}))
            payload = _HANDLERS[name](args)
            _object(payload, "tool result")
            text = json.dumps(payload, ensure_ascii=True, allow_nan=False, indent=2)
        except (ValueError, RuntimeError) as err:
            return result(_tool_error(str(err)[:1000] or "Tool failed"))
        except Exception:
            return result(_tool_error("Unexpected tool failure; try again"))
        return result({
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload, "isError": False,
        })
    return _rpc_error(req_id, -32601, "Method not found")


def handle_request(req: object) -> dict | None:
    """Contain unexpected failures without emitting diagnostics on stdout."""
    try:
        return _dispatch(req)
    except Exception:
        if isinstance(req, dict) and "id" not in req:
            return None
        req_id = req.get("id") if isinstance(req, dict) else None
        if req_id is not None and type(req_id) not in (str, int):
            req_id = None
        return _rpc_error(req_id, -32603, "Internal error")


def _write(response: dict) -> None:
    sys.stdout.write(json.dumps(response, ensure_ascii=True, allow_nan=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    """Read bounded lines, recover after bad requests, and exit on a closed pipe."""
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        while True:
            line = stream.readline(MAX_INPUT + 1)
            if not line:
                break
            newline = b"\n" if isinstance(line, bytes) else "\n"
            if len(line) > MAX_INPUT:
                while line and not line.endswith(newline):
                    line = stream.readline(MAX_INPUT + 1)
                _write(_rpc_error(None, -32700, "Request line exceeds size limit"))
                continue
            try:
                text = line.decode("utf-8") if isinstance(line, bytes) else line
                req = _loads(text)
            except (ValueError, RecursionError, OverflowError):
                _write(_rpc_error(None, -32700, "Parse error"))
                continue
            response = handle_request(req)
            if response is not None:
                _write(response)
    except (BrokenPipeError, OSError):
        return


if __name__ == "__main__":
    main()
