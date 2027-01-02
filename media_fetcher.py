import asyncio
import hashlib
import ipaddress
import math
import os
import re
import socket
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import httpx
import isodate  # type: ignore[import-untyped]
import yt_dlp
from yt_dlp.networking._urllib import HTTPHandler, RedirectHandler, UrllibRH

from logs import logger as base_logger
from config import config
from media_file import MediaFile
from arguments import args

__all__ = ["fetch_media_for_query", "MediaFetchError", "is_external_query"]

_API_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
_API_INFO_URL = "https://www.googleapis.com/youtube/v3/videos"

_logger = base_logger.bind(context="YoutubeDL")
_SAVE_DIR = Path(tempfile.gettempdir()) / 'meu-chapeu'

_client = httpx.AsyncClient()


class MediaFetchError(Exception):
    pass


class _YoutubeDLLogger:
    def debug(self, msg):
        if args.ydl_verbose:
            _logger.info(msg)

    def warning(self, msg):
        _logger.warning(msg)

    def error(self, msg):
        _logger.error(msg)


_YDL_OPTS = {
    'format': 'bestaudio',
    'fixup': 'never',
    'logger': _YoutubeDLLogger(),
    'outtmpl': str(_SAVE_DIR / "%(id)s"),
    'allowed_extractors': ["youtube"],
    'verbose': args.ydl_verbose,
    'extractor_args': {'youtube': {'skip': ['hls', 'translated_subs']}},
    'noplaylist': True
}

_ydl = yt_dlp.YoutubeDL(params=_YDL_OPTS)  # type: ignore[arg-type]

_EXTERNAL_OPTS = {
    "format": "bestaudio[protocol~='^(https?|m3u8_native|http_dash_segments)$']",
    "logger": _YoutubeDLLogger(),
    "fixup": "never",
    "verbose": args.ydl_verbose,
    "socket_timeout": 5,
    "retries": 1,
    "fragment_retries": 1,
    "extractor_retries": 1,
    "extract_flat": "in_playlist",
    "playlistend": 1,
    "noplaylist": True,
    "proxy": "",
    # Never delegate remote requests to ffmpeg outside the filtered transport.
    "ffmpeg_location": os.devnull,
}


def _public_connection(address, timeout, source_address):
    host, port = address
    if port not in (80, 443):
        raise OSError("Unsupported port")
    # Connect to a checked numeric address, keeping the hostname for TLS.
    for *_, endpoint in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(endpoint[0])
        if ip.is_global and not ip.is_multicast and not ip.is_reserved:
            try:
                return socket.create_connection((str(ip), port), timeout, source_address)
            except OSError:
                continue
    raise OSError("No reachable public address")


class _PublicHTTPHandler(HTTPHandler):
    @staticmethod
    def _make_conn_class(base, req):
        # Do not allow per-request proxies to bypass the socket checks.
        return base

    def do_open(self, factory, req, **kwargs):
        def connect(*args, **options):
            connection = factory(*args, **options)
            connection._create_connection = _public_connection
            return connection

        return super().do_open(connect, req, **kwargs)


class _PublicRH(UrllibRH):
    _SUPPORTED_URL_SCHEMES = ("http", "https")

    def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
        # Apply the same connection policy to redirects and media fragments.
        opener = urllib.request.OpenerDirector()
        for handler in (_PublicHTTPHandler(context=self._make_sslcontext()),
                        urllib.request.HTTPCookieProcessor(cookiejar), RedirectHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                        urllib.request.UnknownHandler()):
            opener.add_handler(handler)
        return opener


class _ExternalDL(yt_dlp.YoutubeDL):
    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([_PublicRH])


def is_external_query(query: str) -> bool:
    query = query.strip()
    if not re.match(r"^(?:[a-zA-Z][\w+.-]*:)?//", query):
        return False
    try:
        return not _is_youtube_url(urllib.parse.urlsplit(query).netloc)
    except ValueError:
        return True


def _download_external(info: dict, path: Path) -> None:
    if path.is_file():
        return
    try:
        with _ExternalDL(dict(_EXTERNAL_OPTS, outtmpl=str(path)), auto_init=False) as ydl:
            ydl.process_info(info.copy())
    except (yt_dlp.utils.YoutubeDLError, OSError) as exc:
        raise MediaFetchError("External download failed") from exc
    if not path.is_file():
        raise MediaFetchError("No audio file returned")


def _external_media(target: str) -> MediaFile | None:
    url = urllib.parse.urlsplit(target)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        return None
    if url.port not in (None, 80, 443) or "\\" in url.netloc:
        return None
    with _ExternalDL(dict(_EXTERNAL_OPTS)) as ydl:
        info = ydl.extract_info(target, download=False)
    if not info or info.get("_type", "video") != "video" or not info.get("url"):
        return None
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        return None
    duration = info.get("duration")
    if type(duration) not in (float, int) or not math.isfinite(duration) or duration <= 0:
        return None

    source = info.get("extractor_key") or url.hostname
    source = {"Generic": url.hostname, "Soundcloud": "SoundCloud"}.get(source, source)
    link = info.get("webpage_url") or target
    key = f"{source}\0{link}\0{info.get('id')}"
    track_id = "external-" + hashlib.sha256(key.encode()).hexdigest()
    path = _file_path(track_id)
    return MediaFile(
        id=track_id, file_path=path, link=link, source=source,
        title=info.get("title") or source, thumbnail=info.get("thumbnail"),
        duration=math.ceil(duration), download=lambda: _download_external(info, path),
    )


async def _video_id_from_search(query: str) -> str | None:
    params = {"part": "snippet",
              "type": "video",
              "key": config.google_api_token,
              "q": query,
              "regionCode": "BR",
              "relevanceLanguage": "pt"}
    headers = {"Accept": "application/json"}
    _logger.info(f"Searching YouTube for query '{query}'")
    res = await _client.get(_API_SEARCH_URL, headers=headers, params=params)
    if res.status_code == 200:
        results = res.json()["items"]
        if len(results) > 0:
            video_id = results[0]["id"]["videoId"]
            _logger.info(f"Found video ID {video_id} for query '{query}'")
            return video_id
        _logger.info(f"Search for '{query}' returned no results")
        return None
    else:
        _logger.warning(f"YouTube API returned {res.status_code}")
        return None


def _file_path(video_id: str) -> Path:
    return _SAVE_DIR / video_id


def _youtube_link(video_id: str) -> str:
    return f"https://youtube.com/watch?v={video_id}"


def _download(video_id: str) -> None:
    path = _file_path(video_id)
    if path.is_file():
        _logger.info(f"Video ID {video_id} is already downloaded, skipping download")
        return

    _logger.info(f"Downloading video ID {video_id}")
    try:
        _ydl.download([_youtube_link(video_id)])
    except yt_dlp.utils.DownloadError as e:
        _logger.error(f"Failed to download video ID {video_id}")
        raise MediaFetchError(f"Could not download video ID {video_id}") from e
    _logger.info(f"Downloaded video ID {video_id} successfully")


def _is_youtube_url(netloc: str) -> bool:
    return netloc.lower() in ["youtu.be", "www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"]


def _validate_video_id(video_id: str | None) -> str | None:
    if video_id is not None and re.fullmatch(r'[a-zA-Z0-9_-]{11}', video_id) is not None:
        return video_id
    return None


def _video_id_from_url(user_query: str) -> str | None:
    parsed_url = urllib.parse.urlparse(user_query)
    parsed_qs = urllib.parse.parse_qs(parsed_url.query)

    if _is_youtube_url(parsed_url.netloc):
        if "v" in parsed_qs:
            return _validate_video_id(parsed_qs["v"][0])
        return _validate_video_id(parsed_url.path[-11:])
    return None


async def _get_video_id(user_query: str) -> str | None:
    video_id = _video_id_from_url(user_query)
    if video_id is not None:
        _logger.info(f"Extracted video ID {video_id} from user query '{user_query}'")
        return video_id
    if _is_youtube_url(urllib.parse.urlsplit(user_query).netloc):
        return None
    return await _video_id_from_search(user_query)


async def _build_media_file(video_id: str) -> MediaFile | None:
    params = {"part": ["snippet", "contentDetails"],
              "key": config.google_api_token,
              "id": video_id}
    headers = {"Accept": "application/json"}
    _logger.info(f"Fetching metadata for video ID {video_id}")
    res = await _client.get(_API_INFO_URL, headers=headers, params=params)
    if res.status_code == 200:
        items = res.json()["items"]
        if not items:
            return None
        data = items[0]
        if data["snippet"].get("liveBroadcastContent") in ("live", "upcoming"):
            return None
        return MediaFile(id=video_id,
                         file_path=_file_path(video_id),
                         link=_youtube_link(video_id),
                         title=data["snippet"]["title"],
                         thumbnail=data["snippet"].get("thumbnails", {}).get("default", {}).get("url"),
                         duration=int(isodate.parse_duration(data["contentDetails"]["duration"]).total_seconds()),
                         source="YouTube",
                         download=lambda: _download(video_id))
    return None


async def fetch_media_for_query(user_query: str) -> MediaFile | None:
    user_query = user_query.strip()
    if is_external_query(user_query):
        try:
            async with asyncio.timeout(15):
                return await asyncio.to_thread(_external_media, user_query)
        except (TimeoutError, yt_dlp.utils.YoutubeDLError, ValueError, OSError):
            _logger.warning("External track lookup failed")
            return None

    video_id = await _get_video_id(user_query)
    if video_id is None:
        _logger.warning(f"Failed to find video for query '{user_query}'")
        return None

    media_file = await _build_media_file(video_id)
    if media_file is None:
        _logger.error(f"Failed to retrieve data about video ID {video_id} for query '{user_query}'")
        return None

    return media_file
