"""
tadm/router.py — URL Heuristics Engine & Smart Route Dispatcher

The router is what separates TADM from a dumb aria2c wrapper. It inspects
every incoming URL and decides:
  1. Which backend to use (aria2c direct vs yt-dlp)
  2. What quality/format flags to apply for yt-dlp downloads
  3. What extra headers to pass (cookies, User-Agent spoofing)
  4. The correct output filename and directory

Design principle: decisions should be fast (no network lookups at route time)
and based purely on URL pattern matching + config rules. Network latency
is introduced by the downloader, not the router.
"""

import re
import os
import logging
import mimetypes
from pathlib import Path
from typing import Optional
from dataclasses import dataclass, field
from urllib.parse import urlparse

log = logging.getLogger("tadm.router")

# ─── Known file extensions by category ──────────────────────────────────────
# Used for intelligent output directory routing (Requirement I.5)

MEDIA_VIDEO = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v", ".ts"}
MEDIA_AUDIO = {".mp3", ".flac", ".aac", ".wav", ".ogg", ".opus", ".m4a"}
MEDIA_IMAGE = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp"}
ARCHIVES    = {".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".zst"}
PACKAGES    = {".apk", ".deb", ".rpm"}
CODE        = {".py", ".js", ".ts", ".c", ".h", ".cpp", ".go", ".rs", ".sh"}
DOCUMENTS   = {".pdf", ".epub", ".mobi", ".txt", ".md", ".docx", ".xlsx"}

# Subdirectory names relative to the base download dir
_DIR_MAP = {
    "video":    "Videos",
    "audio":    "Music",
    "image":    "Pictures",
    "archive":  "Archives",
    "package":  "Packages",
    "document": "Documents",
    "code":     "Code",
    "misc":     "Misc",
}

# ─── Site pattern matchers ───────────────────────────────────────────────────
# Order matters — more specific patterns before general ones.

_YTDLP_SITES = re.compile(
    r"(youtube\.com|youtu\.be|twitter\.com|x\.com|instagram\.com|"
    r"tiktok\.com|reddit\.com/r/.*/comments|vimeo\.com|twitch\.tv|"
    r"dailymotion\.com|bilibili\.com|nicovideo\.jp|soundcloud\.com|"
    r"bandcamp\.com|rumble\.com)",
    re.IGNORECASE,
)

_DIRECT_MEDIA = re.compile(
    r"\.(mp4|mkv|avi|mov|webm|mp3|flac|zip|tar\.gz|apk|deb|pdf|epub)(\?.*)?$",
    re.IGNORECASE,
)

_GITHUB_RELEASE = re.compile(
    r"github\.com/[^/]+/[^/]+/releases/download/",
    re.IGNORECASE,
)

_MAGNET_LINK = re.compile(r"^magnet:\?", re.IGNORECASE)

# Mobile-optimized yt-dlp format string.
# Strategy: prefer <=720p video + best audio, merged into mp4 for compatibility.
# Falls back to best single-file stream if separate streams aren't available.
# The [ext=mp4] preference avoids webm (poor support in Android media players).
_MOBILE_FORMAT = "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best"


# ─── Route result ────────────────────────────────────────────────────────────

@dataclass
class RouteResult:
    backend:        str             # "aria2c" | "ytdlp" | "torrent"
    url:            str             # Possibly modified URL (e.g., normalized)
    output_subdir:  str             = "Misc"
    filename:       Optional[str]   = None     # Override output filename
    ytdlp_args:     list            = field(default_factory=list)
    headers:        dict            = field(default_factory=dict)
    cookies_path:   Optional[str]   = None
    description:    str             = ""       # Human-readable explanation


# ─── URL Heuristics Engine ───────────────────────────────────────────────────

class URLRouter:
    """
    Stateless URL classifier. All methods are pure functions of the URL string
    and optional config. No network I/O.
    """

    def __init__(self, base_download_dir: Path, config: Optional[dict] = None):
        self.base_dir = base_download_dir
        self.cfg = config or {}
        # Prefer browser cookies if present (authenticated YT, Instagram, etc.)
        self._cookies_file = self._find_cookies()

    def route(self, url: str) -> RouteResult:
        """
        Main dispatch function. Given a URL, return a RouteResult that tells
        the DownloadManager exactly how to handle it.
        """
        url = url.strip()
        parsed = urlparse(url)

        # ── Case 1: Magnet link → aria2c BitTorrent ──────────────────────
        if _MAGNET_LINK.match(url):
            return RouteResult(
                backend      = "torrent",
                url          = url,
                output_subdir= "Torrents",
                description  = "Magnet link → aria2c BitTorrent mode",
            )

        # ── Case 2: Streaming/Social site → yt-dlp ───────────────────────
        if _YTDLP_SITES.search(parsed.netloc + parsed.path):
            return self._build_ytdlp_route(url, parsed)

        # ── Case 3: Direct media/archive URL → aria2c ────────────────────
        if _DIRECT_MEDIA.search(parsed.path):
            return self._build_direct_route(url, parsed)

        # ── Case 4: GitHub release asset → aria2c with UA override ───────
        if _GITHUB_RELEASE.search(url):
            result = self._build_direct_route(url, parsed)
            result.headers["User-Agent"] = (
                "Mozilla/5.0 (X11; Linux aarch64; rv:109.0) Gecko/20100101 Firefox/115.0"
            )
            result.description = "GitHub release asset — UA override applied"
            return result

        # ── Case 5: Unknown URL → attempt yt-dlp first (it handles more
        #    than you think), fall back to aria2c in core.py on error ──────
        log.debug("Unknown URL pattern for %s — defaulting to aria2c", url[:80])
        return RouteResult(
            backend     = "aria2c",
            url         = url,
            output_subdir = "Misc",
            description = "Unknown URL type — direct download attempt",
        )

    def _build_ytdlp_route(self, url: str, parsed) -> RouteResult:
        """
        Build a yt-dlp route with mobile-optimized flags.

        Quality ladder for mobile:
        - Default: 720p (good quality, manageable file size on mobile storage)
        - User can override in config: ytdlp_max_height = 1080
        - Audio-only sites (SoundCloud, Bandcamp): extract audio only
        """
        max_height = self.cfg.get("ytdlp_max_height", 720)
        audio_only_sites = ("soundcloud.com", "bandcamp.com")

        if any(site in parsed.netloc for site in audio_only_sites):
            ytdlp_args = [
                "--extract-audio",
                "--audio-format", "mp3",
                "--audio-quality", "0",  # Best VBR
            ]
            subdir = "Music"
            desc = f"Audio extraction via yt-dlp ({parsed.netloc})"
        else:
            fmt = _MOBILE_FORMAT.replace("720", str(max_height))
            ytdlp_args = [
                "--format", fmt,
                "--merge-output-format", "mp4",
                "--write-thumbnail",       # Save cover art
                "--embed-thumbnail",
                "--add-metadata",
                "--no-playlist",           # Single video by default; user adds --yes-playlist explicitly
            ]
            subdir = "Videos"
            desc = f"Video stream via yt-dlp (max {max_height}p, {parsed.netloc})"

        # Embed subtitles if available (useful for learning / accessibility)
        ytdlp_args += ["--write-subs", "--sub-lang", "en", "--embed-subs"]

        result = RouteResult(
            backend      = "ytdlp",
            url          = url,
            output_subdir= subdir,
            ytdlp_args   = ytdlp_args,
            cookies_path = self._cookies_file,
            description  = desc,
        )
        return result

    def _build_direct_route(self, url: str, parsed) -> RouteResult:
        """Route a direct file URL to aria2c with proper subdirectory assignment."""
        path_str  = parsed.path.lower()
        extension = Path(path_str.split("?")[0]).suffix

        subdir = self._classify_extension(extension)
        filename = Path(parsed.path).name or None

        return RouteResult(
            backend      = "aria2c",
            url          = url,
            output_subdir= subdir,
            filename     = filename,
            description  = f"Direct download → {subdir}/",
        )

    @staticmethod
    def _classify_extension(ext: str) -> str:
        if ext in MEDIA_VIDEO: return _DIR_MAP["video"]
        if ext in MEDIA_AUDIO: return _DIR_MAP["audio"]
        if ext in MEDIA_IMAGE: return _DIR_MAP["image"]
        if ext in ARCHIVES:    return _DIR_MAP["archive"]
        if ext in PACKAGES:    return _DIR_MAP["package"]
        if ext in DOCUMENTS:   return _DIR_MAP["document"]
        if ext in CODE:        return _DIR_MAP["code"]
        return _DIR_MAP["misc"]

    def _find_cookies(self) -> Optional[str]:
        """
        Look for browser cookies in common Termux locations.

        Export cookies from Firefox/Chrome using a browser extension
        (e.g., "cookies.txt" by Rotem Dan), save to ~/storage/downloads/cookies.txt
        TADM will find and use them automatically for authenticated downloads.
        """
        candidates = [
            Path.home() / "storage" / "downloads" / "cookies.txt",
            Path.home() / ".config" / "tadm" / "cookies.txt",
            Path.home() / "cookies.txt",
        ]
        for p in candidates:
            if p.exists():
                log.debug("Using cookies file: %s", p)
                return str(p)
        return None

    def resolve_output_dir(self, subdir: str) -> Path:
        """Return the full output path for a given subdirectory category."""
        full = self.base_dir / subdir
        full.mkdir(parents=True, exist_ok=True)
        return full
