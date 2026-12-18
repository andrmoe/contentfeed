#!/usr/bin/env python3
"""Content feed: turns a plain list of links and subscriptions into a browsable feed, served on the LAN.

All personal data lives in the data directory (--data-dir, default ./data), never in the code:
links.txt holds single links and feeds.txt holds subscriptions (RSS/Atom feeds, or pages that have
one, such as YouTube channels, or blogs without a feed). Both have one URL per line; lines
starting with "#" are comments. They are created with instructions on first run.

For each link the server fetches the page once and extracts title, description, image and site
name from OpenGraph / HTML metadata (cached in cache.json). Subscriptions are re-checked on a timer
and their posts are kept in feeds.json, including posts that have since left the feed. For YouTube
channels and playlists, older videos than the feed lists are loaded once (see feeds.older_videos).
"""

import argparse
import collections
import functools
import gzip
import hashlib
import json
import math
import re
import subprocess
import threading
import tempfile
import urllib.error
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import feeds
import caldav
import citations
import icalendar_parser
import audiobookshelf
import jellyfin
import linklists
import nb
import nrk
import pages
import scholar
from content_length import mp3_minutes, mp4_minutes, page_minutes, youtube_minutes

import ranking
import series

ROOT = Path(__file__).resolve().parent  # code and pages; the server never writes here


def git(*args: str) -> str:
    """A git command's output for the checkout the code runs from, or "" without git or a checkout.

    The service user doesn't own the checkout (see deploy/), and git refuses to read a repository
    owned by someone else unless it is listed in safe.directory, so it is trusted here explicitly.
    """
    try:
        return subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args],
                              capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# The version is VERSION's major.minor plus the number of commits, so each merged change counts up
# without anyone editing a file that every pull request would then conflict on. The code runs from
# a git checkout (see deploy/); without one, the version is VERSION alone.
COMMIT = git("rev-parse", "--short", "HEAD")  # shown next to the version in the page footer
VERSION = ".".join(filter(None, [(ROOT / "VERSION").read_text(encoding="ascii").strip(), git("rev-list", "--count", "HEAD")]))


def version_label() -> str:
    """The version shown in the page footer."""
    return VERSION + (f" ({COMMIT})" if COMMIT else "")


DEFAULT_DATA_DIR = ROOT / "data"
# Data files; set_data_dir() points these into the data directory at startup.
DATA_FILES = {
    "LINKS_FILE": "links.txt", "FEEDS_FILE": "feeds.txt", "CACHE_FILE": "cache.json", "FEED_CACHE_FILE": "feeds.json",
    "STATE_FILE": "state.json", "SETTINGS_FILE": "settings.json", "JELLYFIN_FILE": "jellyfin.json",
    "AUDIOBOOKSHELF_FILE": "audiobookshelf.json", "CALDAV_FILE": "caldav.json", "LISTS_DIR": "lists",
    "LIMIT_FILE": "daily_limit.json",
}
LINKS_FILE = FEEDS_FILE = CACHE_FILE = FEED_CACHE_FILE = STATE_FILE = SETTINGS_FILE = JELLYFIN_FILE = AUDIOBOOKSHELF_FILE = CALDAV_FILE = Path()
LIMIT_FILE = Path()
LISTS_DIR = Path()  # uploaded files of links, each a subscription (see linklists.py)
# Before state.json, each of its fields had a file of its own, {url: value}.
OLD_STATE_FILES = {"added": "added.json", "viewed": "viewed.json", "skipped": "skipped.json", "color": "colors.json"}
TEMPLATES = {
    "links.txt": """\
# One link per line. Lines starting with # are ignored.
# Newest links go at the bottom; they show up first in the feed.
""",
    "feeds.txt": """\
# Subscriptions: one per line.
# A line like [Space] starts a folder: the subscriptions below it, up to the next one, are in it, and
# their posts count as alike. Subscriptions above the first folder are in none.
# A line can be an RSS/Atom feed, or a page that has one: a YouTube channel (@handle, /channel/…)
# or playlist, a subreddit, a blog, a Mastodon profile, and so on. A blog or news page without a feed
# works too: its posts are read from the page. Lines starting with # are ignored.
# A Jellyfin server, or a library or series on one, needs its login in jellyfin.json; see the README.
# A book or book series on an Audiobookshelf server needs its login in audiobookshelf.json; see the README.
# A private CalDAV calendar needs its login in caldav.json; credentials don't go in this list.
# A series on NRK TV is its address, such as https://tv.nrk.no/serie/skam.
# A file of links uploaded on the Subscriptions page is list:<its name>, kept in the lists folder here.
# An author on arXiv is their author page (https://arxiv.org/a/lecun_y_1) or an author search on arXiv,
# and an author on Google Scholar is their profile (https://scholar.google.com/citations?user=…).
# The papers citing a paper are its address on arXiv (https://arxiv.org/abs/1706.03762) or on Google
# Scholar: a paper on a profile, its "Cited by" list (…/scholar?cites=…) or its versions (…/scholar?cluster=…).
#
# https://www.youtube.com/@veritasium science video
# https://www.reddit.com/r/python programming
# https://xkcd.com comics
""",
}
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8"}
PAGES = {  # request path -> file
    "/": "index.html", "/subscription": "index.html", "/subscription/next-up": "index.html", "/post": "index.html",
    "/subscriptions": "subscriptions.html",
    **{"/" + name: name for name in ("style.css", "common.js", "feed.css", "feed.js", "settings.js",
                                     "subscriptions.css", "subscriptions.js")},
}
MAX_BYTES = 1_000_000
MAX_ITEMS_SHOWN = 300  # per page of the feed; "Show more" asks for the next page
# A guard against a source, or a bug, that adds or removes posts by the thousand: in a day, the
# subscriptions may gain this many posts and lose this many, all together. A change past it isn't
# saved, and every subscription stops taking in posts until you allow it (see admit_change).
DAILY_CHANGE_LIMIT = 1000
OLDER_RETRY = 6 * 3600  # seconds before trying again to load a channel's older videos after a failure

lock = threading.Lock()
cache: dict[str, dict] = {}
# What you did with each item, saved together in state.json (see save_state):
added: dict[str, float] = {}  # url -> unix time the server first saw the link
viewed: dict[str, float] = {}  # url -> unix time you last opened it
colors: dict[str, str] = {}  # url -> the tag you gave it (see ranking.TAGS); most items have none
not_next_up: dict[str, float] = {}  # url -> unix time you said it isn't next up (see series_state)
# Modes, each with its own settings, saved in settings.json. With no mode on, the feed is empty.
def starting_modes() -> list[dict]:
    """The modes before you change any: Normal, with the default settings, on in free time."""
    return [{"name": "Normal", "when": {"busy": False, "not_busy": False, "free_time": True},
             "terms": dict(ranking.DEFAULT_TERMS)}]


modes: list[dict] = starting_modes()  # [{"name", "when": {situation: bool}, "terms": the mode's own}], highest priority first
subscriptions: dict[str, dict] = {}  # feeds.txt url -> resolved feed, its posts and fetch status
pending: set[str] = set()
# The day's count against DAILY_CHANGE_LIMIT, saved in daily_limit.json (see admit_change): {"day": its
# date, "added", "removed": posts gained and lost so far that day, "allowance": {url: {"added", "removed"}}:
# what you allowed a subscription past the limit and it hasn't used yet, "paused": None, or once a change
# went past the limit, {"since": time, "subscriptions": {url: {"title", "added", "removed"}}}: the changes
# not saved}.
daily_limit: dict = {}
feed_interval = 30 * 60  # seconds between checks of each subscription; set by --feed-interval
executor = ThreadPoolExecutor(max_workers=8)


def set_data_dir(path: Path):
    """Use path for all data files, creating it and the starter lists if they don't exist yet."""
    path.mkdir(parents=True, exist_ok=True)
    globals().update({name: path / file for name, file in DATA_FILES.items()})
    for name, text in TEMPLATES.items():
        if not (path / name).exists():
            (path / name).write_text(text, encoding="utf-8")


_entries_read: dict[Path, tuple[tuple, list[str]]] = {}  # path -> (file stamp, entries)


def read_entries(path: Path | None = None) -> list[str]:
    """The URLs, each once, in file order (links.txt by default). A line's first word is its URL; any
    words after it, such as the tags older versions had, are ignored. The lists are read on almost every
    request, so they're parsed again only when the file changes."""
    path = path or LINKS_FILE
    try:
        info = path.stat()
    except FileNotFoundError:
        return []
    stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    known = _entries_read.get(path)
    if known is None or known[0] != stamp:
        urls = (line_url(line) for line in path.read_text(encoding="utf-8").splitlines())
        urls = (url for url in urls if url and (path == FEEDS_FILE or not linklists.name_of(url)))  # lists are subscriptions
        known = _entries_read[path] = (stamp, list(dict.fromkeys(urls)))
    return list(known[1])


def line_url(line: str) -> str | None:
    """The web address a line of links.txt or feeds.txt starts with, or an uploaded list (list:<name>), or
    None for comments and other lines."""
    url = (line.split() or [""])[0]
    return url if urlparse(url).scheme in ("http", "https") or linklists.name_of(url) else None


MP3_FILE = re.compile(r"\.mp3(/[^/]*)?$", re.I)  # as feeds.AUDIO_FILE, for files served with another type
AUDIO_HEAD_BYTES = 65536  # enough for an MP3's tags, unless they hold a large picture, and its first frame
VIDEO_FILE_TYPES = ("video/mp4", "video/quicktime", "video/x-m4v", "application/octet-stream")


MP4_FILE = re.compile(r"\.(mp4|m4v|mov)$", re.I)


def page_video_file(parser: feeds.MetaParser, page_url: str) -> str | None:
    """The address of the video file a page plays: its <video>'s, or its og:video where that is an MP4
    file rather than a player to embed."""
    if parser.video and not parser.video.startswith("blob:"):
        url = urljoin(page_url, parser.video)
    else:
        m = parser.meta
        url = urljoin(page_url, m.get("og:video:secure_url") or m.get("og:video:url") or m.get("og:video") or "")
        if not MP4_FILE.search(urlparse(url).path):
            return None
    return url if urlparse(url).scheme in ("http", "https") else None


def video_file_minutes(url: str) -> float | None:
    """A video file's length from its MP4 header, read in a few small ranges rather than downloaded.
    None if the address isn't such a file, or its server won't send parts of it."""
    def read(start: int, length: int) -> bytes:
        with feeds.open_url(url, "video/*", {"Range": f"bytes={start}-{start + length - 1}"}) as resp:
            if resp.headers.get_content_type() not in VIDEO_FILE_TYPES or (start and resp.status != 206):
                return b""
            return resp.read(length)
    try:
        return mp4_minutes(read)
    except (OSError, ValueError):
        return None


def file_size(resp) -> int:
    """A file's whole size from a response to a range of it, or to all of it: 0 if not given."""
    total = (resp.headers.get("Content-Range") or "").rpartition("/")[2]
    return int(total) if total.isdigit() else int(resp.headers.get("Content-Length") or 0)


def json_ld_audio(blocks: list[str]) -> str | None:
    """The audio file in a page's JSON-LD: an AudioObject's contentUrl, or that of a PodcastEpisode's or
    RadioEpisode's associatedMedia."""
    def find(obj, of_episode=False):
        if isinstance(obj, list):
            return next(filter(None, (find(value, of_episode) for value in obj)), None)
        if not isinstance(obj, dict):
            return None
        kinds = obj.get("@type")
        kinds = set(kinds) if isinstance(kinds, list) else {kinds}
        if ("AudioObject" in kinds or of_episode) and isinstance(obj.get("contentUrl"), str):
            return obj["contentUrl"]
        episode = bool(kinds & {"PodcastEpisode", "RadioEpisode"})
        return next(filter(None, (find(value, episode and key == "associatedMedia") for key, value in obj.items())),
                    None)
    for block in blocks:
        try:
            if url := find(json.loads(block)):
                return url
        except (ValueError, TypeError):
            pass
    return None


def page_audio_file(parser: feeds.MetaParser, page_url: str) -> str | None:
    """The address of the audio file a page plays: its og:audio, its <audio>'s, or its JSON-LD's (see
    json_ld_audio)."""
    m = parser.meta
    for found in (m.get("og:audio:secure_url") or m.get("og:audio:url") or m.get("og:audio"), parser.audio,
                  json_ld_audio(parser.json_ld)):
        url = urljoin(page_url, found) if found and not found.startswith("blob:") else ""
        if urlparse(url).scheme in ("http", "https"):
            return url
    return None


def audio_file_minutes(url: str) -> float | None:
    """An audio file's length from its header, read in a few small ranges rather than downloaded: an MP3's
    (see mp3_minutes) or an M4A's (see mp4_minutes). None if it's neither, or can't be read."""
    size = 0

    def read(start: int, length: int) -> bytes:
        nonlocal size
        with feeds.open_url(url, "audio/*", {"Range": f"bytes={start}-{start + length - 1}"}) as resp:
            ctype = resp.headers.get_content_type()
            if not (ctype.startswith("audio/") or ctype in VIDEO_FILE_TYPES) or (start and resp.status != 206):
                return b""
            size = size or file_size(resp)
            return resp.read(length)
    try:
        head = read(0, AUDIO_HEAD_BYTES)
        if head[4:8] == b"ftyp":
            return mp4_minutes(read)
        return mp3_minutes(head, size) or None
    except (OSError, ValueError):
        return None


# Answers that say a page is no longer there, rather than that fetching it failed (see fetch_metadata)
GONE_STATUSES = (404, 410)


def fetch_metadata(url: str) -> dict:
    item = {"url": url, "domain": urlparse(url).netloc.removeprefix("www."), "fetched": time.time(), "length_version": 1}
    yt = feeds.youtube_id(url)
    if yt:
        item["youtube"] = yt
        item["image"] = f"https://i.ytimg.com/vi/{yt}/hqdefault.jpg"
    if nb.item_id(url):  # nb.no's pages are built by JavaScript, so read its API instead
        try:
            item.update(nb.details(url), icon="https://www.nb.no/favicon.ico")
        except Exception as e:
            item["error"] = str(e)[:200]
        item["title"] = (item.get("title") or url)[:300]
        item["description"] = (item.get("description") or "")[:500]
        return item
    # Only an audio file's first bytes are read, for the length in its header.
    headers = {"Range": f"bytes=0-{AUDIO_HEAD_BYTES - 1}"} if feeds.is_audio_url(url) else None
    try:
        with feeds.open_url(url, "text/html,*/*", headers) as resp:
            ctype = resp.headers.get_content_type()
            final_url = resp.geturl()
            if ctype.startswith("image/"):
                item["image"] = final_url
            elif ctype.startswith("audio/"):
                item["audio"] = final_url
                if ctype in ("audio/mpeg", "audio/mp3") or MP3_FILE.search(urlparse(final_url).path):
                    item["estimated_minutes"] = mp3_minutes(resp.read(AUDIO_HEAD_BYTES), file_size(resp))
            elif "html" in ctype:
                charset = resp.headers.get_content_charset() or "utf-8"
                parser = feeds.MetaParser()
                html = resp.read(feeds.MAX_WATCH_PAGE_BYTES if yt else MAX_BYTES).decode(charset, errors="replace")
                parser.feed(html)
                m = parser.meta
                # A page with a video file but no length for it, such as stortinget.no's archive, gives
                # the file's own length, not the time to read the page's text.
                video_file = page_video_file(parser, final_url) if not yt else None
                video = bool(yt) or item["domain"] == "tv.nrk.no"
                # A podcast episode's page, the only place left to find its audio once it has dropped off
                # its feed, gives the audio's length too, never the time to read its show notes.
                audio_file = page_audio_file(parser, final_url) if not (video or video_file) else None
                item["estimated_minutes"] = (youtube_minutes(html) if yt else None) or page_minutes(
                    parser, video=video or bool(video_file) or bool(audio_file))
                # If the file's length can't be read either, the length stays empty rather than the time to
                # read the page's text, which for a page that is mostly a player would rank it first.
                if video_file and not item["estimated_minutes"]:
                    if minutes := video_file_minutes(video_file):
                        item["estimated_minutes"], item["media"] = minutes, "video"
                if audio_file:
                    item["audio"] = audio_file
                    item["estimated_minutes"] = item["estimated_minutes"] or audio_file_minutes(audio_file)
                item["title"] = m.get("og:title") or m.get("twitter:title") or parser.title.strip()
                item["description"] = (
                    m.get("og:description") or m.get("twitter:description") or m.get("description") or ""
                )
                img = m.get("og:image") or m.get("og:image:url") or m.get("twitter:image")
                if img and "image" not in item:
                    item["image"] = urljoin(final_url, img)
                if parser.video and not parser.video.startswith("blob:"):
                    item["media"] = "video"
                item["site"] = m.get("og:site_name") or ""
                if published := pages.meta_date(parser):  # for a subscription's post whose source has none
                    item["published"] = published
                item["icon"] = urljoin(final_url, parser.icon or "/favicon.ico")
        item.setdefault("media", "audio" if item.get("audio") else None)  # checked (see ranking.media_type)
    except Exception as e:  # network errors, bad encodings, etc. — still show the link
        item["error"] = str(e)[:200]
        if isinstance(e, urllib.error.HTTPError) and e.code in GONE_STATUSES:
            item["gone"] = True  # the page says it's no longer there, not merely that it failed
    item["title"] = (item.get("title") or url)[:300]
    item["description"] = (item.get("description") or "")[:500]
    return item


# Bumped when saved data changes the ranked feed. Fetch status alone doesn't affect ranking.
state_version = 0


# Held while a file is written, so two threads saving the same file, such as two sites' fetches saving
# the cache, don't share its temporary file, and the later save is written last.
save_lock = threading.Lock()


def save_json(path: Path, obj: dict, *, affects_feed: bool = True):
    global state_version
    with save_lock:
        with lock:
            data = json.dumps(obj, indent=1)
            if affects_feed:
                state_version += 1
        tmp = path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(path)


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(*, affects_feed: bool = True):
    """Save what you did with each item to state.json, as
    {"version": 1, "items": {url: {"added": time, "viewed": time, "color": tag, "not_next_up": time}}},
    each field only when it has a value."""
    with lock:
        items: dict[str, dict] = {}
        for field, values in (("added", added), ("viewed", viewed), ("color", colors), ("not_next_up", not_next_up)):
            for url, value in values.items():
                items.setdefault(url, {})[field] = value
    save_json(STATE_FILE, {"version": 1, "items": items}, affects_feed=affects_feed)


def load_state():
    """Read state.json, or the files it replaced, which are kept as .bak once it's written."""
    skipped: dict[str, float] = {}
    maps = {"added": added, "viewed": viewed, "skipped": skipped, "color": colors, "not_next_up": not_next_up}
    if STATE_FILE.exists():
        for url, fields in load_json(STATE_FILE).get("items", {}).items():
            for field, value in fields.items():
                if field in maps:
                    maps[field][url] = value
        if skipped:
            tag_skipped(skipped)
            save_state(affects_feed=False)
        return
    old = {field: STATE_FILE.parent / name for field, name in OLD_STATE_FILES.items()}
    for field, path in old.items():
        maps[field].update(load_json(path))
    tag_skipped(skipped)
    if any(path.exists() for path in old.values()):
        save_state(affects_feed=False)
        for path in old.values():
            if path.exists():
                path.replace(path.with_name(path.name + ".bak"))
        print(f"Moved added.json, viewed.json, skipped.json and colors.json into {STATE_FILE}.")


def tag_skipped(skipped: dict[str, float]):
    """Skipping (the old white dot) counted as viewing an item. Tags no longer do, so an untagged item
    whose last skip came after you last opened it is tagged white ("maybe later") instead."""
    for url, at in skipped.items():
        if url not in colors and at > viewed.get(url, 0):
            colors[url] = "white"


def migrate_caldav_url_credentials() -> int:
    """Move legacy credentials out of feeds.txt and cached subscription keys into caldav.json."""
    if not FEEDS_FILE.exists():
        return 0
    lines = FEEDS_FILE.read_text(encoding="utf-8").splitlines()
    migrated, rewritten, replacements = 0, [], {}
    logins, problem = caldav.read_logins(CALDAV_FILE)
    for line in lines:
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            rewritten.append(line)
            continue
        clean_url, login = caldav.extract_url_login(parts[0])
        if login is None:
            rewritten.append(line)
            continue
        if problem:
            raise RuntimeError(f"Can't migrate saved CalDAV credentials: {problem}")
        logins.setdefault(clean_url, login)
        replacements[parts[0]] = clean_url
        rewritten.append(" ".join([clean_url, *parts[1:]]))
        migrated += 1
    if not migrated:
        return 0

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=CALDAV_FILE.parent, delete=False) as f:
        json.dump(logins, f, indent=2)
        credential_temp = Path(f.name)
    credential_temp.chmod(0o600)
    credential_temp.replace(CALDAV_FILE)
    FEEDS_FILE.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
    with lock:
        for old_url, clean_url in replacements.items():
            if old_url in subscriptions:
                subscriptions.setdefault(clean_url, subscriptions[old_url])
                subscriptions.pop(old_url, None)
    save_json(FEED_CACHE_FILE, subscriptions, affects_feed=False)
    return migrated


# Background jobs. Each job has a pending key, its prefix and argument, such as "feed:<url>": while
# it's queued or running the key is in pending, so it isn't started twice, and the page can say how
# many fetches are under way.
def job(prefix: str):
    """Make fn a job whose pending key is prefix + its first argument, released however it ends."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(arg, *args, **kwargs):
            try:
                return fn(arg, *args, **kwargs)
            finally:
                with lock:
                    pending.discard(prefix + arg)
                    ended = [b for b in batches if b.ended()]
                for batch in ended:
                    batch.finish()
        run.key = lambda arg: prefix + arg
        return run
    return wrap


class Batch:
    """Jobs queued together, such as a full refresh's fetches (see submit_once): how many are done, a way
    to drop those still waiting, and what to do once none is left. A job that was already pending when
    the batch asked for it is waited for, but isn't the batch's to drop.

    Submit its jobs, then seal it: on_done(batch) runs once, in the thread that ends its last job (or
    in the one that seals or cancels it, if none is left then)."""

    def __init__(self, on_done=None):
        self.keys: set[str] = set()  # every job it waits for
        self.own: set[str] = set()  # those it queued, which cancel drops while they wait
        self.dropped: set[str] = set()
        self.sealed = self.cancelled = self.finished = False
        self.on_done = on_done
        self.done_event = threading.Event()

    def progress(self) -> tuple[int, int]:
        """(jobs done, jobs in it); dropped ones aren't done. Call with lock held."""
        return sum(k not in pending and k not in self.dropped for k in self.keys), len(self.keys)

    def ended(self) -> bool:
        """Whether it's sealed, none of its jobs is left and on_done hasn't run. Call with lock held."""
        return self.sealed and not self.finished and not any(k in pending for k in self.keys)

    def seal(self):
        """No more jobs: on_done runs once those submitted are done."""
        with lock:
            self.sealed = True
            batches.append(self)
            ended = self.ended()
        if ended:
            self.finish()

    def cancel(self):
        """Drop its jobs still waiting in the site queues; those already done or running stay so."""
        with lock:
            self.cancelled = True
            for queue in site_queues.values():
                waiting = [job for job in queue if job[0].key(job[1]) in self.own]
                for job in waiting:
                    queue.remove(job)
                    key = job[0].key(job[1])
                    pending.discard(key)
                    self.dropped.add(key)
            ended = self.ended()
        if ended:
            self.finish()

    def finish(self):
        with lock:
            if self.finished:
                return
            self.finished = True
            if self in batches:
                batches.remove(self)
        try:
            if self.on_done:
                self.on_done(self)
        finally:
            self.done_event.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self.done_event.wait(timeout)


batches: list[Batch] = []  # sealed batches whose on_done hasn't run


def submit_once(work, arg, *args, unless=None, site: str | None = None, batch: Batch | None = None) -> bool:
    """Queue a job unless it's already pending or unless() (called with lock held) is true. With a
    site, the job waits in that site's queue (see site_queues) instead of the shared executor. With a
    batch, the batch waits for it, even if it was already pending; a cancelled batch takes no more jobs."""
    key = work.key(arg)
    with lock:
        if (unless is not None and unless()) or (batch is not None and batch.cancelled):
            return False
        if batch is not None:
            batch.keys.add(key)
        if key in pending:
            return False
        if batch is not None:
            batch.own.add(key)
        pending.add(key)
        if site is not None:
            queue = site_queues.get(site)
            start = queue is None
            if start:
                queue = site_queues[site] = collections.deque()
            queue.append((work, arg, args))
    if site is None:
        executor.submit(work, arg, *args)
    elif start:
        threading.Thread(target=work_through, args=(site,), daemon=True).start()
    return True


# Fetches of a post's details wait in a queue per site, each worked through by a thread of its own
# while it has jobs. outbound paces requests to a site one at a time anyway, so a site with hundreds
# of posts to fetch, such as YouTube, only delays its own fetches, not other sites' or the executor's.
site_queues: dict[str, collections.deque] = {}


def work_through(site: str):
    while True:
        with lock:
            queue = site_queues[site]
            if not queue:
                del site_queues[site]
                return
            work, arg, args = queue.popleft()
        try:
            work(arg, *args)
        except Exception as e:  # like the executor, carry on with the next job
            print(f"Fetching details from {site} failed: {e}")


def run_now(work, arg, *args):
    """Run a job here and wait for it, marking it pending meanwhile."""
    with lock:
        pending.add(work.key(arg))
    return work(arg, *args)


@job("")
def refresh(url: str):
    item = fetch_metadata(url)
    with lock:
        cache[url] = item
    save_json(CACHE_FILE, cache)


def schedule(url: str, force: bool = False, batch: Batch | None = None):
    submit_once(refresh, url, unless=lambda: url in cache and not force, site=urlparse(url).netloc.lower(), batch=batch)


def post_key(post: dict) -> str:
    return post.get("youtube") or post["url"]  # a YouTube short has two urls: /shorts/ID and /watch?v=ID


def post_date(post: dict) -> float | None:
    """When a post was published, or None if neither its source nor its page says (see missing_details)."""
    return post.get("published")


def newest_first(posts: list[dict]) -> list[dict]:
    """Posts by date, newest first, undated ones last."""
    return sorted(posts, key=lambda p: post_date(p) or 0, reverse=True)


def admit_change(url: str, title: str, added: int, removed: int) -> bool:
    """Whether a subscription may gain added posts and lose removed ones now (see DAILY_CHANGE_LIMIT),
    counting them if so. What you allowed the subscription past the limit is used up first. Past the
    limit, or while paused, the change is noted for the banner and refused. Call with lock held, and
    save_daily_limit after."""
    today = time.strftime("%Y-%m-%d")
    if daily_limit.get("day") != today:
        daily_limit.update(day=today, added=0, removed=0)
    allowance = daily_limit.setdefault("allowance", {}).get(url, {"added": 0, "removed": 0})
    over = {kind: max(0, n - allowance[kind]) for kind, n in (("added", added), ("removed", removed))}
    if daily_limit.get("paused") or any(daily_limit[kind] + n > DAILY_CHANGE_LIMIT for kind, n in over.items()):
        if added or removed:
            paused = daily_limit.get("paused") or {"since": time.time(), "subscriptions": {}}
            paused["subscriptions"][url] = {"title": title, "added": added, "removed": removed}
            daily_limit["paused"] = paused
        return not daily_limit.get("paused")
    for kind, n in (("added", added), ("removed", removed)):
        allowance[kind] -= n - over[kind]
        daily_limit[kind] += over[kind]
    if url in daily_limit["allowance"] and not any(allowance.values()):
        del daily_limit["allowance"][url]
    elif any(allowance.values()):
        daily_limit["allowance"][url] = allowance
    return True


def save_daily_limit():
    with lock:
        snapshot = json.loads(json.dumps(daily_limit))
    save_json(LIMIT_FILE, snapshot)  # a pause shows in the feed, so it changes it


def limit_paused() -> dict | None:
    """The pause the daily limit is in, for the banner: since when, and the changes not saved, largest
    first. None if it isn't paused. Call with lock held."""
    paused = daily_limit.get("paused")
    if not paused:
        return None
    subs = sorted(({"url": u, **c} for u, c in paused["subscriptions"].items()),
                  key=lambda c: c["added"] + c["removed"], reverse=True)
    return {"since": paused["since"], "limit": DAILY_CHANGE_LIMIT, "subscriptions": subs}


def paused_now() -> dict | None:
    with lock:
        return limit_paused()


def allow_paused() -> bool:
    """Allow the changes that went past the daily limit, and take in posts again: those subscriptions
    are checked again now, and may make those changes once (older videos load again on their own).
    False if it wasn't paused."""
    with lock:
        paused = daily_limit.get("paused")
        if not paused:
            return False
        subscribed = set(read_entries(FEEDS_FILE))
        urls = [u for u in paused["subscriptions"] if u in subscribed]
        allowances = daily_limit.setdefault("allowance", {})
        for url in urls:  # not one you unsubscribed from meanwhile
            change, allowance = paused["subscriptions"][url], allowances.setdefault(url, {"added": 0, "removed": 0})
            allowance["added"] += change["added"]
            allowance["removed"] += change["removed"]
        daily_limit["paused"] = None
    save_daily_limit()
    for url in urls:
        schedule_subscription(url, force=True)
    return True


def merge_posts(old: list[dict], new: list[dict], now: float) -> list[dict]:
    """Old and new posts together, newest first. New posts replace old copies."""
    merged = {post_key(p): p for p in old}
    for p in new:
        if not p.get("estimated_minutes") and merged.get(post_key(p), {}).get("estimated_minutes"):
            p = {**p, "estimated_minutes": merged[post_key(p)]["estimated_minutes"]}
        if merged.get(post_key(p), {}).get("video_metadata_checked"):
            p = {**p, "video_metadata_checked": merged[post_key(p)]["video_metadata_checked"]}
        merged[post_key(p)] = p
    return newest_first(list(merged.values()))


def fetch_calendar(url: str) -> dict:
    """A CalDAV calendar or .ics file, with its login from caldav.json. A missing login is a FeedError."""
    logins, problem = caldav.read_logins(CALDAV_FILE)
    try:
        return caldav.fetch(url, caldav.login_for(url, logins))
    except caldav.CredentialsInURL as e:
        raise feeds.FeedError(str(e)) from e
    except caldav.CalDAVError as e:
        if "HTTP 401" in str(e):
            detail = problem or f"add a username and password for this calendar to {CALDAV_FILE}"
            raise feeds.FeedError(f"CalDAV requires a login: {detail}") from e
        raise


def jellyfin_login(url: str) -> dict:
    logins, problem = jellyfin.read_logins(JELLYFIN_FILE)
    login = jellyfin.login_for(url, logins)
    if login is None:
        raise feeds.FeedError(jellyfin.missing_login(url, logins, problem, JELLYFIN_FILE))
    return login


def audiobookshelf_login(url: str) -> dict:
    logins, problem = audiobookshelf.read_logins(AUDIOBOOKSHELF_FILE)
    login = audiobookshelf.login_for(url, logins)
    if login is None:
        raise feeds.FeedError(audiobookshelf.missing_login(url, logins, problem, AUDIOBOOKSHELF_FILE))
    return login


def known_paper_titles() -> dict[str, str]:
    """url -> title of the posts from Google Scholar profiles, so a paper on one needn't be read again."""
    with lock:
        return {p["url"]: p["title"] for s in subscriptions.values() if s.get("source") == "scholar"
                for p in s.get("items", [])}


def saved_urls(prior: dict | None) -> set[str]:
    """The addresses of the posts saved about a subscription."""
    return {p["url"] for p in (prior or {}).get("items", [])}


def checked_lately(prior: dict | None, field: str, interval: float, force: bool) -> bool:
    """Whether a source that turns away clients that ask often was read lately enough to skip."""
    return prior is not None and not force and time.time() - prior.get(field, 0) < interval


def has_login(read_logins, login_for, path) -> Callable[[str], bool]:
    return lambda url: login_for(url, read_logins(path)[0]) is not None


def read_feed(url: str, prior: dict | None, force: bool) -> dict | None:
    """A feed: the one found before, asked whether it changed since unless forced, or else the one the
    page links to. A feed found before that is gone raises feeds.NoFeed (see read_source)."""
    if prior is None:
        return feeds.fetch(feeds.discover(url))
    return feeds.fetch(prior["feed_url"], *(() if force else (prior.get("etag"), prior.get("modified"))))


def read_citations(url: str, prior: dict | None, force: bool) -> dict | None:
    if checked_lately(prior, "citations_checked", citations.CHECK_INTERVAL, force):
        return None  # citing papers come slowly, and OpenAlex has a small free daily budget
    cited = (prior or {}).get("cited")
    # Other subscriptions' titles save asking Google Scholar for the cited paper's (see citations.resolve).
    return citations.fetch(url, cited, None if cited else known_paper_titles())


def read_scholar(url: str, prior: dict | None, force: bool) -> dict | None:
    if checked_lately(prior, "scholar_checked", scholar.CHECK_INTERVAL, force):
        return None  # Google Scholar turns away clients that ask often
    if prior is None:
        return scholar.fetch(url)
    return scholar.fetch(url, {p["url"]: p.get("published") for p in prior.get("items", [])})


@dataclass(frozen=True)
class Source:
    """A kind of subscription: how to read its posts, and how to tell a subscription is one.

    read(url, prior, force): its posts like feeds.fetch(), or None if unchanged since last time. prior is
    what was saved about the subscription, or None to read it from scratch: every shortcut a source
    takes, such as not reading again the posts it has, is driven by prior. force reads it even if it
    was read lately.
    claims(url): whether a new subscription is this kind by its address, or a login for its server.
    saved_as(old): whether a subscription saved before sources were recorded is this kind.
    pages: whether its posts have pages of their own to read their details from (see fetch_metadata);
    if not, the source is the only place they come from (see missing_details)."""
    name: str
    read: Callable[[str, dict | None, bool], dict | None]
    claims: Callable[[str], bool] = lambda url: False
    saved_as: Callable[[dict], bool] = lambda old: False
    pages: bool = True


# The kinds of subscription, in the order a new one's address is tried (see detect_source). A
# subscription's kind is saved as its "source" once found.
SOURCE_TABLE = (
    Source("list", lambda url, prior, force: linklists.fetch(list_file(url)), claims=lambda url: bool(linklists.name_of(url))),
    Source("nrk", lambda url, prior, force: nrk.fetch(url, saved_urls(prior)), claims=lambda url: bool(nrk.series_id(url))),
    Source("citations", read_citations, claims=citations.is_paper),
    Source("scholar", read_scholar, claims=lambda url: bool(scholar.user_id(url)), pages=False),
    Source("jellyfin", lambda url, prior, force: jellyfin.fetch(url, jellyfin_login(url)),
           claims=lambda url: has_login(jellyfin.read_logins, jellyfin.login_for, JELLYFIN_FILE)(url),
           saved_as=lambda old: any(p.get("jellyfin") for p in old.get("items", [])), pages=False),
    Source("audiobookshelf", lambda url, prior, force: audiobookshelf.fetch(url, audiobookshelf_login(url)),
           claims=lambda url: has_login(audiobookshelf.read_logins, audiobookshelf.login_for, AUDIOBOOKSHELF_FILE)(url),
           saved_as=lambda old: any(p.get("audiobookshelf") for p in old.get("items", [])), pages=False),
    Source("page", lambda url, prior, force: pages.fetch(url, saved_urls(prior)), saved_as=lambda old: bool(old.get("page"))),
    Source("feed", read_feed, saved_as=lambda old: bool(old.get("feed_url"))),
    Source("caldav", lambda url, prior, force: fetch_calendar(url),
           saved_as=lambda old: bool(old.get("events")) or any(p.get("calendar_kind") for p in old.get("items", [])),
           pages=False),
)
SOURCE_BY_NAME = {source.name: source for source in SOURCE_TABLE}
SOURCES = tuple(SOURCE_BY_NAME)


def known_source(url: str, old: dict) -> str | None:
    """The subscription's kind, if it has been found before or its address says."""
    if old.get("source") in SOURCE_BY_NAME:
        return old["source"]
    for source in SOURCE_TABLE:
        # A login says it only for a new subscription: a saved one's posts say it (saved_as).
        if (source.claims(url) and source.name not in ("jellyfin", "audiobookshelf")) or source.saved_as(old):
            return source.name
    return None


def fetch_source(source: str, url: str, old: dict, force: bool) -> tuple[str, dict | None]:
    """(source, posts) from a known source; posts are None when it's unchanged since last time."""
    try:
        return source, SOURCE_BY_NAME[source].read(url, old, force)
    except feeds.NoFeed:
        if source != "feed":
            raise
        return "page", SOURCE_BY_NAME["page"].read(url, None, force)  # the feed is gone, so read the page


def detect_source(url: str) -> tuple[str, dict]:
    """(source, posts) for a new subscription, or one read from scratch: the first kind whose address
    it is (see Source.claims), else a calendar, a feed, or a page without one, read with no prior."""
    for source in SOURCE_TABLE:
        if source.claims(url):
            return source.name, source.read(url, None, True)
    try:
        try:
            return "caldav", SOURCE_BY_NAME["caldav"].read(url, None, True)
        except caldav.CalDAVError:
            pass  # not a calendar
        return "feed", SOURCE_BY_NAME["feed"].read(url, None, True)
    except feeds.FeedError as e:
        if jellyfin.is_jellyfin(url):
            logins, problem = jellyfin.read_logins(JELLYFIN_FILE)
            raise feeds.FeedError(jellyfin.missing_login(url, logins, problem, JELLYFIN_FILE)) from e
        if audiobookshelf.is_audiobookshelf(url):
            abs_logins, abs_problem = audiobookshelf.read_logins(AUDIOBOOKSHELF_FILE)
            raise feeds.FeedError(audiobookshelf.missing_login(url, abs_logins, abs_problem, AUDIOBOOKSHELF_FILE)) from e
        if not isinstance(e, feeds.NoFeed):
            raise
        return "page", SOURCE_BY_NAME["page"].read(url, None, True)  # no feed, so read the posts from the page


def read_source(url: str, prior: dict | None, force: bool) -> tuple[str, dict | None]:
    """(source, posts) of a subscription: from the kind it's known to be, with what was saved about it
    (prior), or, with no prior, found again and read from scratch (see detect_source)."""
    source = known_source(url, prior) if prior is not None else None
    return fetch_source(source, url, prior, force) if source else detect_source(url)


# A subscription's saved fields that the feed shows or ranks by (see build_items, resolve, paper_reason
# and series.listing); the others say when and how it was last read
FEED_FIELDS = ("items", "events", "title", "icon", "youtube_playlists", "source", "page", "feed_url", "cited")


def apply_change(url: str, change) -> bool:
    """The one way a subscription's saved entry changes. change(current) gives its new entry without
    changing current, or None to leave it; it's called with lock held, with {} for a subscription not
    saved yet. Posts the change adds or removes count against the daily limit (see admit_change): past
    it, nothing is saved. Returns whether the change was saved."""
    with lock:
        old = subscriptions.get(url, {})
        entry = change(old)
        if entry is None:
            return False
        before, after = {post_key(p) for p in old.get("items", [])}, {post_key(p) for p in entry.get("items", [])}
        added, removed = len(after - before), len(before - after)
        admitted = not (added or removed) or admit_change(url, entry.get("title") or url, added, removed)
        if admitted:
            affects_feed = any(old.get(field) != entry.get(field) for field in FEED_FIELDS)
            subscriptions[url] = entry
    if added or removed:
        save_daily_limit()
    if admitted:
        save_json(FEED_CACHE_FILE, subscriptions, affects_feed=affects_feed)
    return admitted


@job("feed:")
def refresh_subscription(url: str, force: bool = False):
    """Check one subscription and merge its posts, keeping posts that have left the feed. Not while the
    daily limit is paused, and its posts aren't saved if they would go past it (see apply_change)."""
    with lock:
        if daily_limit.get("paused"):
            return
        old = dict(subscriptions.get(url, {}))
    try:
        source, fresh = read_source(url, old, force)
    except Exception as e:  # keep the old posts; show the error in the subscriptions list
        failed = time.time()
        apply_change(url, lambda current: {**current, "error": str(e)[:600], "fetched": failed})
        return
    now = time.time()

    def change(current):
        if fresh is None:  # not modified since last check
            entry = {**current, "fetched": now, "source": source}
        else:
            kept = current.get("items", [])
            if fresh.get("complete"):  # the source lists everything it has, so posts missing from it are gone
                listed = {post_key(p) for p in fresh["items"]}
                kept = [p for p in kept if post_key(p) in listed]
            entry = {**current, **fresh, "items": merge_posts(kept, fresh["items"], now), "fetched": now, "source": source}
        entry.pop("error", None)
        return entry
    apply_change(url, change)


def schedule_subscription(url: str, force: bool = False):
    submit_once(refresh_subscription, url, force, unless=lambda: not force and
                time.time() - subscriptions.get(url, {}).get("fetched", 0) < feed_interval)


@job("older:")
def load_older(url: str):
    """Import video history and playlists independently, retaining completed work on retry."""
    with lock:
        original = subscriptions.get(url, {})
        feed_url = original.get("feed_url")
        older_loaded = original.get("older_loaded")
        playlists_loaded = original.get("playlists_loaded")
    if not feed_url:
        return
    for kind, loaded, fetch in (("older", older_loaded, feeds.older_videos),
                                ("playlists", playlists_loaded, feeds.channel_playlists)):
        if loaded:
            continue
        with lock:
            if daily_limit.get("paused"):
                return
        try:
            result = fetch(feed_url)
        except feeds.FeedError as e:
            failure = {"error": str(e)[:300], "time": time.time()}
            apply_change(url, lambda s: {**s, "older_error": failure} if s.get("feed_url") == feed_url else None)
            return
        now = time.time()

        def change(s):
            if s.get("feed_url") != feed_url:  # unsubscribed, or its feed changed meanwhile
                return None
            entry = {key: value for key, value in s.items() if key != "older_error"}
            if kind == "older":
                known = {post_key(p) for p in s.get("items", [])}
                durations = {post_key(p): p.get("estimated_minutes") for p in result}
                items = [{**p, "estimated_minutes": durations[post_key(p)]}
                         if not p.get("estimated_minutes") and durations.get(post_key(p)) else p
                         for p in s.get("items", [])]
                entry["items"] = merge_posts(items, [p for p in result if post_key(p) not in known], now)
            else:
                entry["youtube_playlists"] = result
            entry[kind + "_loaded"] = now
            return entry
        if not apply_change(url, change):  # past the daily limit: loaded again once you allow it (see schedule_older)
            return


def schedule_older(url: str, batch: Batch | None = None):
    """Load a YouTube subscription's older videos once, after its feed has been read. With a batch, as
    one of its jobs (see Batch)."""
    def done_or_failed_lately():
        s = subscriptions.get(url, {})
        return ((s.get("older_loaded") and s.get("playlists_loaded")) or not feeds.youtube_playlist_id(s.get("feed_url") or "")
                or time.time() - s.get("older_error", {}).get("time", 0) < OLDER_RETRY or bool(daily_limit.get("paused")))
    submit_once(load_older, url, unless=done_or_failed_lately, batch=batch)


def subscribe(line: str) -> str | None:
    """Add a subscription to feeds.txt, above the first folder. Returns an error message, or None."""
    url = (line.split() or [""])[0]
    if urlparse(url).scheme not in ("http", "https") and not (linklists.name_of(url) and list_file(url).exists()):
        return "That isn't a web address."
    if urlparse(url).username is not None or urlparse(url).password is not None:
        return "Don't put credentials in a subscription URL. For CalDAV, store them in caldav.json."
    if url in read_entries(FEEDS_FILE):
        return "Already subscribed."
    run_now(refresh_subscription, url, True)
    with lock:
        error = subscriptions.get(url, {}).get("error")
        if error:
            subscriptions.pop(url, None)
    if error:
        save_json(FEED_CACHE_FILE, subscriptions)
        return error
    insert_subscription(url, None)
    schedule_older(url)
    return None


def list_file(url: str) -> Path:
    """Where an uploaded list (list:<name>) is kept."""
    return LISTS_DIR / linklists.name_of(url)


def upload_list(name: str, data: bytes) -> tuple[str | None, str | None]:
    """Keep an uploaded file of links and subscribe to it, above the first folder, or with a list of that
    name already subscribed to, replace it and check it again. Returns (error, the subscription's url)."""
    kept = linklists.file_name(name)
    if not kept:
        return "Give the file a name, such as radio.txt.", None
    if len(data) > linklists.MAX_BYTES:
        return f"The file is too big: at most {linklists.MAX_BYTES // 1_000_000} MB.", None
    try:
        linklists.read(data.decode("utf-8-sig", errors="replace"), kept)  # check it before keeping it
    except feeds.FeedError as e:
        return f"Couldn't read the file: {e}", None
    url = linklists.PREFIX + kept
    LISTS_DIR.mkdir(exist_ok=True)
    tmp = LISTS_DIR / (kept + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(LISTS_DIR / kept)
    if url in read_entries(FEEDS_FILE):
        run_now(refresh_subscription, url, True)
        return None, url
    error = subscribe(url)
    if error:
        (LISTS_DIR / kept).unlink(missing_ok=True)
    return error, url


def media_type_counts(posts: list[dict]) -> list[dict]:
    """How a subscription's posts got their media types (see ranking.media_type_reason): for each type,
    most posts first and the posts whose type isn't known yet (type None) last, {"type", "count",
    "reasons": [{"reason", "count", "example"}, ...]}, an example being the title of one post the rule
    applied to."""
    types: dict[str, dict] = {}
    for post in posts:
        if post.get("calendar_kind"):  # an event or a task has no media type
            continue
        kind, reason = ranking.media_type_reason(post)
        t = types.setdefault(kind, {"type": kind, "count": 0, "reasons": {}})
        t["count"] += 1
        r = t["reasons"].setdefault(reason, {"reason": reason, "count": 0, "example": post.get("title") or post["url"]})
        r["count"] += 1
    out = sorted(types.values(), key=lambda t: (t["type"] is None, -t["count"]))
    for t in out:
        t["reasons"] = sorted(t["reasons"].values(), key=lambda r: -r["count"])
    return out


def subscription_status() -> list[dict]:
    status = []
    with lock:
        subs = read_entries(FEEDS_FILE)
        folder_of = read_folders()[1]
        next_up_map, _ = series_state(subs)
        for url in subs:
            s = subscriptions.get(url, {})
            items = [sub_post(s, p) for p in s.get("items", [])]
            dates = [date for date in map(post_date, items) if date]
            states = [view_state(u) for u in {p["url"] for p in s.get("items", [])}]
            next_up_count = sum(1 for p in s.get("items", []) if p["url"] in next_up_map)
            missing = sum(map(missing_details, items))
            status.append({
                "url": url,
                "href": f"/lists/{linklists.name_of(url)}" if linklists.name_of(url) else url,  # where to open it
                "folder": folder_of.get(url),
                "title": s.get("title") or url,
                "site": s.get("site"),
                "icon": s.get("icon"),
                "feed_url": s.get("feed_url"),
                "page": s.get("source") == "page" or bool(s.get("page")),
                "source": s.get("source"),
                "posts": len(s.get("items", [])),
                "opened": sum(state["last_viewed"] is not None for state in states),
                "unseen": sum(state["last_viewed"] is None for state in states),
                "next_up": next_up_count,
                "missing_details": missing,  # posts left out of the main feed; see missing_details
                "media_types": media_type_counts(items),
                "color_counts": {color: sum(state["color"] == color for state in states) for color in ranking.TAGS},
                "last_viewed": max((state["last_viewed"] for state in states if state["last_viewed"] is not None), default=None),
                "latest": max(dates, default=None),
                "fetched": s.get("fetched"),
                "error": s.get("error"),
                "older": "loading" if "older:" + url in pending else "loaded" if s.get("older_loaded") else None,
                "older_error": s.get("older_error", {}).get("error"),
                "checking": "feed:" + url in pending,
                "full_refresh": full_refresh_status(url),
            })
    return status


def replace_line(path: Path, url: str, new_line: str | None) -> bool:
    """Replace (or with None, delete) the line for url, leaving comments and other lines as they are."""
    with lock:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        for i, line in enumerate(lines):
            if (line.split() or [""])[0] == url:
                if new_line is None:
                    del lines[i]
                else:
                    lines[i] = new_line
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                if path == FEEDS_FILE:
                    forget_feeds_read()
                return True
    return False


# Folders are sections of feeds.txt: a line like [Space] starts one, and the subscriptions below it, up
# to the next, are in it. Subscriptions above the first are in no folder. So each subscription is in at
# most one, a folder can be empty, and folders are listed in file order. Lines of the same name are one folder.
FOLDER_LINE = re.compile(r"\s*\[([^\]]*\S[^\]]*)\]\s*")
_folders_read: tuple[tuple, tuple[list[str], dict[str, str]]] | None = None


def folder_heading(line: str) -> str | None:
    """The folder a line starts, such as "Space" for "[Space]", or None."""
    m = FOLDER_LINE.fullmatch(line)
    return " ".join(m.group(1).split()) if m else None


def parse_folders(lines: list[str]) -> tuple[list[str], dict[str, str]]:
    """The folders in file order, and the folder of each subscription in one."""
    folders: dict[str, None] = {}
    of: dict[str, str] = {}
    current = None
    for line in lines:
        if (name := folder_heading(line)) is not None:
            current = name
            folders[name] = None
            continue
        url = line_url(line)
        if current and url and url not in of:
            of[url] = current
    return list(folders), of


def read_folders() -> tuple[list[str], dict[str, str]]:
    """parse_folders for feeds.txt, read again only when the file changes."""
    global _folders_read
    try:
        info = FEEDS_FILE.stat()
        stamp = (str(FEEDS_FILE), info.st_mtime_ns, info.st_size, info.st_ino)
        if _folders_read is None or _folders_read[0] != stamp:
            _folders_read = (stamp, parse_folders(FEEDS_FILE.read_text(encoding="utf-8").splitlines()))
    except OSError:  # no feeds.txt yet
        return [], {}
    folders, of = _folders_read[1]
    return list(folders), dict(of)


def folder_name(name: str) -> str | None:
    """A folder name as a heading can hold it: one line, single spaces, no brackets. None if empty."""
    name = " ".join(str(name).replace("[", " ").replace("]", " ").split())
    return name or None


def section_end(lines: list[str], folder: str | None) -> int | None:
    """Where a line goes at the end of a folder (None: above the first folder), after its last non-blank
    line; None if there's no such folder. The last section of a folder that has several."""
    starts = [i for i, line in enumerate(lines) if folder_heading(line) is not None]
    if folder is None:
        start, end = -1, starts[0] if starts else len(lines)
    else:
        own = [i for i in starts if folder_heading(lines[i]) == folder]
        if not own:
            return None
        start = own[-1]
        end = next((i for i in starts if i > start), len(lines))
    while end - 1 > start and not lines[end - 1].strip():
        end -= 1
    return end


def write_feeds(change) -> str | None:
    """Change feeds.txt's lines in place with change(lines), which returns an error message or None."""
    with lock:
        lines = FEEDS_FILE.read_text(encoding="utf-8").splitlines() if FEEDS_FILE.exists() else []
        if error := change(lines):
            return error
        FEEDS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        forget_feeds_read()
    return None


def forget_feeds_read():
    """Read feeds.txt again next time, after writing it: moving a line keeps its size, and a quick
    rewrite can keep its time, so the file can look unchanged."""
    global _folders_read
    _folders_read = None
    _entries_read.pop(FEEDS_FILE, None)


def insert_line(lines: list[str], line: str, folder: str | None):
    """Put a line at the end of a folder, making the folder if it isn't there, or above the first folder."""
    at = section_end(lines, folder)
    if at is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines.extend(["", f"[{folder}]"])
        at = len(lines)
    lines.insert(at, line)


def insert_subscription(line: str, folder: str | None):
    write_feeds(lambda lines: insert_line(lines, line, folder))


def add_folder(name: str) -> str | None:
    """Start a new, empty folder at the end of feeds.txt. Returns an error message, or None."""
    folder = folder_name(name)
    if not folder:
        return "A folder needs a name."

    def change(lines):
        if any(f.casefold() == folder.casefold() for f in parse_folders(lines)[0]):
            return f"There's already a folder called {folder}."
        while lines and not lines[-1].strip():
            lines.pop()
        lines.extend(["", f"[{folder}]"] if lines else [f"[{folder}]"])
    return write_feeds(change)


def rename_folder(old: str, new: str) -> str | None:
    """Rename a folder. Returns an error message, or None."""
    folder = folder_name(new)
    if not folder:
        return "A folder needs a name."

    def change(lines):
        folders = parse_folders(lines)[0]
        if old not in folders:
            return f"There's no folder called {old}."
        if any(f.casefold() == folder.casefold() and f != old for f in folders):
            return f"There's already a folder called {folder}."
        for i, line in enumerate(lines):
            if folder_heading(line) == old:
                lines[i] = f"[{folder}]"
    return write_feeds(change)


def remove_folder(name: str) -> str | None:
    """Remove a folder. Its subscriptions, and comments, move above the first folder, in no folder."""
    def change(lines):
        if name not in parse_folders(lines)[0]:
            return f"There's no folder called {name}."
        kept, moved, inside = [], [], False
        for line in lines:
            if (heading := folder_heading(line)) is not None:
                inside = heading == name
                if inside:
                    continue
            (moved if inside else kept).append(line)
        while moved and not moved[-1].strip():
            moved.pop()
        lines[:] = kept
        at = section_end(lines, None)
        lines[at:at] = moved
    return write_feeds(change)


def set_subscription_folder(url: str, name: str | None) -> str | None:
    """Move a subscription's line to the end of a folder, making the folder if it's new, or with no
    name above the first folder. Returns an error message, or None."""
    folder = folder_name(name) if name else None

    def change(lines):
        at = next((i for i, line in enumerate(lines) if (line.split() or [""])[0] == url), None)
        if at is None:
            return "That subscription is no longer in feeds.txt."
        if parse_folders(lines)[1].get(url) == folder:
            return None
        line = lines.pop(at)
        existing = next((f for f in parse_folders(lines)[0] if folder and f.casefold() == folder.casefold()), folder)
        insert_line(lines, line, existing)
    return write_feeds(change)


def unsubscribe(url: str) -> bool:
    """Remove the subscription, with its posts and when you opened or tagged them, so subscribing
    again starts afresh. Posts that are also in links.txt or another subscription keep theirs."""
    if not replace_line(FEEDS_FILE, url, None):
        return False
    if linklists.name_of(url):  # the uploaded file goes with it; upload it again to subscribe again
        list_file(url).unlink(missing_ok=True)
    elsewhere = known_urls()  # feeds.txt no longer has url
    with lock:
        daily_limit.get("allowance", {}).pop(url, None)
        if daily_limit.get("paused"):  # its change no longer waits for you
            daily_limit["paused"]["subscriptions"].pop(url, None)
        posts = {p["url"] for p in subscriptions.pop(url, {}).get("items", [])} - elsewhere
        for post in posts:
            viewed.pop(post, None)
            colors.pop(post, None)
            not_next_up.pop(post, None)
    save_json(FEED_CACHE_FILE, subscriptions)
    save_state()
    save_daily_limit()
    return True


def check_subscription(url: str) -> bool:
    """Check one subscription now and wait for the result."""
    if url not in read_entries(FEEDS_FILE):
        return False
    run_now(refresh_subscription, url, True)
    return True


# Full refreshes of subscriptions, by their url, while under way and after (until the next one or a restart):
# {"started", "phase": "feed", "details" or "done", "keys": the details' fetches, "before": each post's
# details before, "summary" once done (see refresh_summary)}.
full_refreshes: dict[str, dict] = {}


def shown_details(s: dict, post: dict) -> dict:
    """A subscription's post's length and media type as the feed has them (see build_items), to compare
    before and after a full refresh. Call with lock held."""
    item = sub_post(s, post)
    return {"minutes": item.get("estimated_minutes"), "media": ranking.media_type(item),
            "missing": missing_details(item)}


def address_only(post: dict) -> dict:
    """What a full refresh keeps of a post its source no longer lists: its identity alone, the rest to
    come from its own page (see resolve)."""
    return {"url": post["url"], "title": None, "published": None,
            **({"youtube": post["youtube"]} if post.get("youtube") else {})}


def rebuilt(source: str, fresh: dict, old: dict, now: float) -> dict:
    """A subscription's entry rebuilt from scratch: what its source says now, and nothing else saved
    about it but the addresses of posts the source no longer lists, where they can be rebuilt from their
    own pages (see Source.pages). A source that lists all it has (complete) keeps none."""
    listed = {post_key(p) for p in fresh["items"]}
    unlisted = [] if fresh.get("complete") or not SOURCE_BY_NAME[source].pages else [
        address_only(p) for p in old.get("items", []) if post_key(p) not in listed]
    return {**fresh, "items": newest_first([*fresh["items"], *unlisted]), "fetched": now, "source": source}


@job("full:")
def full_refresh_subscription(url: str):
    """Rebuild a subscription from scratch. Kept: each post's address and what you did with it (opened,
    tagged, not next up, saved apart from it), and the subscription's address, folder and logins. All
    else is read again:
    1. From the source, found again and read whole (see read_source), including a YouTube channel's
       older videos and playlists.
    2. From each post's own page (or video), always; a post the source no longer lists comes from its
       page alone (see rebuilt).
    3. A post whose page answers that it's gone (404 or 410) is dropped (see finish_full_refresh).
    Its progress and, once done, what changed are in full_refreshes; its fetches are a Batch."""
    with lock:
        run = full_refreshes.get(url)
        if run is None or run["phase"] != "queued":  # not started by start_full_refresh
            run = new_full_refresh(url)
        run["phase"] = "feed"
    try:
        if run["batch"].cancelled:  # before it started
            run["batch"].seal()
            return
        with lock:
            if daily_limit.get("paused"):
                raise feeds.FeedError("subscriptions wait until you allow the change past the daily limit")
        source, fresh = read_source(url, None, True)
        now = time.time()
        if run["batch"].cancelled:  # while it read the source: nothing has changed yet, so nothing does
            run["batch"].seal()
            return
        if not apply_change(url, lambda old: rebuilt(source, fresh, old, now)):
            raise feeds.FeedError("it would go past the daily limit on posts added or removed")
        listed = {post_key(p) for p in fresh["items"]}
        with lock:
            s = subscriptions.get(url, {})
            keys = list(dict.fromkeys(
                k for p in s.get("items", [])
                # A post known only by its address needs its page, a video's too, for its title.
                if (k := details_key({**p, "kind": "subscription"}) if post_key(p) in listed else p["url"]) is not None))
            run["phase"] = "details"
        for key in keys:  # a cancelled batch takes no more (see cancel_full_refresh)
            schedule_details(key, force=True, batch=run["batch"])
        schedule_older(url, batch=run["batch"])
        run["batch"].seal()
    except Exception as e:  # say it stopped, rather than seem under way forever
        with lock:
            run.update(phase="done", finished=time.time(), error=str(e)[:300])


def finish_full_refresh(url: str, run: dict):
    """Once a full refresh's fetches are done: drop the posts whose page said it's gone (see
    fetch_metadata) when this refresh fetched it, and say what changed (see refresh_summary)."""
    with lock:
        gone = {p["url"] for p in subscriptions.get(url, {}).get("items", [])
                if cache.get(p["url"], {}).get("gone") and cache[p["url"]].get("fetched", 0) >= run["started"]}
    dropped = bool(gone) and apply_change(url, lambda s: {**s, "items": [p for p in s.get("items", []) if p["url"] not in gone]})
    with lock:
        summary = refresh_summary(subscriptions.get(url, {}), run["before"])
        summary["gone"] = len(gone) if dropped else 0
        run.update(phase="done", finished=time.time(), summary=summary)


def cancel_full_refresh(url: str) -> bool:
    """Stop a subscription's full refresh: it queues no more fetches and drops those still waiting in
    the site queues. Fetches already done stay done, and its summary says what changed until then.
    False if none is under way."""
    with lock:
        run = full_refreshes.get(url)
        if run is None or run["phase"] == "done":
            return False
    run["batch"].cancel()
    return True


def full_refresh_status(url: str) -> dict | None:
    """A subscription's full refresh as the page shows it: its phase, how many of its posts' fetches are
    done, and once all are, what changed (see refresh_summary). None if there hasn't been one. Call with
    lock held."""
    run = full_refreshes.get(url)
    if run is None:
        return None
    done, total = run["batch"].progress()
    return {"phase": run["phase"], "started": run["started"], "finished": run.get("finished"),
            "done": done, "total": total, "summary": run.get("summary"), "error": run.get("error"),
            "cancelled": run["batch"].cancelled}


def refresh_summary(s: dict, before: dict) -> dict:
    """What a full refresh changed: the posts that are new, those whose length or media type changed (each
    with its title and details before and after), and how many still miss details or failed to fetch.
    Call with lock held."""
    changed, new, failed = [], 0, 0
    for p in s.get("items", []):
        after = shown_details(s, p)
        old = before.get(p["url"])
        if cache.get(p["url"], {}).get("error"):
            failed += 1
        if old is None:
            new += 1
        elif (old["minutes"], old["media"]) != (after["minutes"], after["media"]):
            changed.append({"url": p["url"], "title": p.get("title") or p["url"], "before": old, "after": after})
    return {"new": new, "changed": changed, "failed": failed,
            "missing": sum(shown_details(s, p)["missing"] for p in s.get("items", []))}


def new_full_refresh(url: str) -> dict:
    """A full refresh of the subscription, queued: what its posts show now, to compare once it's done,
    and the Batch of its fetches. Call with lock held."""
    s = subscriptions.get(url, {})
    run = full_refreshes[url] = {"started": time.time(), "phase": "queued",
                                 "before": {p["url"]: shown_details(s, p) for p in s.get("items", [])},
                                 "batch": Batch(on_done=lambda batch: finish_full_refresh(url, run))}
    return run


def start_full_refresh(url: str) -> bool:
    """Start a subscription's full refresh (see full_refresh_subscription) unless one is under way. It's
    recorded before this returns, so the page that asked shows it under way at once."""
    if url not in read_entries(FEEDS_FILE):
        return False
    with lock:
        if url in full_refreshes and full_refreshes[url]["phase"] != "done":
            return True
        new_full_refresh(url)
    submit_once(full_refresh_subscription, url)
    return True


def poll_subscriptions():
    while True:
        for url in read_entries(FEEDS_FILE):
            schedule_subscription(url)
            schedule_older(url)
        time.sleep(60)


def view_state(url: str) -> dict:
    """The item's tag (None if it has none) and when you last opened it. Tags don't count as opening
    it. Call with lock held."""
    return {"color": colors.get(url), "last_viewed": viewed.get(url)}


def being_viewed(items: list[dict]) -> dict | None:
    """The item you opened most recently: the one you're viewing now, if any. Items carry last_viewed
    from view_state."""
    opened = [it for it in items if it.get("last_viewed")]
    return max(opened, key=lambda it: it["last_viewed"], default=None)


def known_urls() -> set[str]:
    urls = set(read_entries())
    subs = read_entries(FEEDS_FILE)
    with lock:
        for sub_url in subs:
            urls.update(post["url"] for post in subscriptions.get(sub_url, {}).get("items", []))
    return urls


def is_known(url: str) -> bool:
    """Whether url is a link or a subscription's post: an item in the feed."""
    if url in read_entries():
        return True
    subs = read_entries(FEEDS_FILE)
    with lock:
        return any(post["url"] == url for sub_url in subs for post in subscriptions.get(sub_url, {}).get("items", []))


def set_viewed(url: str) -> bool:
    """Record that you opened url now. Only for items in the feed."""
    if not is_known(url):
        return False
    with lock:
        viewed[url] = time.time()
        video = next((p["youtube"] for s in subscriptions.values() for p in s.get("items", [])
                      if p["url"] == url and p.get("youtube")
                      and (p.get("date_approx") or not p.get("published") or not p.get("estimated_minutes"))), None)
    save_state()
    if video:
        schedule_video_metadata(video)
    return True


@job("video:")
def update_video_metadata(video: str):
    """Enrich every copy of a video with its exact date and runtime in one fetch."""
    metadata = feeds.video_metadata(video)
    now = time.time()

    def change(s):
        items, changed_date = [], False
        for post in s.get("items", []):
            if post.get("youtube") == video:
                post = {**post, "video_metadata_checked": now}
                if metadata.get("estimated_minutes"):
                    post["estimated_minutes"] = metadata["estimated_minutes"]
                if (post.get("date_approx") or not post.get("published")) and metadata.get("published"):
                    post["published"] = metadata["published"]
                    post.pop("date_approx", None)
                    changed_date = True
            items.append(post)
        return {**s, "items": newest_first(items) if changed_date else items}
    with lock:
        having = [url for url, s in subscriptions.items() if any(p.get("youtube") == video for p in s.get("items", []))]
    for url in having:
        apply_change(url, change)


def schedule_video_metadata(video: str, batch: Batch | None = None):
    submit_once(update_video_metadata, video, site="www.youtube.com", batch=batch)


def set_not_next_up(url: str) -> bool:
    """Stop url being next up, until you open another post that makes it next up again. Opening it
    doesn't change this. Only for items in the feed."""
    if not is_known(url):
        return False
    with lock:
        not_next_up[url] = time.time()
    save_state()
    return True


def set_color(url: str, color: str) -> bool:
    """Tag an item (see ranking.TAGS), or with "none" remove its tag. A tag only adds its points; it
    doesn't count as opening the item. Only for items in the feed."""
    if (color not in ranking.TAGS and color != "none") or not is_known(url):
        return False
    with lock:
        if color == "none":
            colors.pop(url, None)
        else:
            colors[url] = color
    save_state()
    return True


# Rules for tagging a subscription's posts at once, by their details: a field, a comparison and a value.
# Numbers are compared by size (age in seconds since it was published, length in minutes), text by
# whether it contains the value, ignoring case, and a post's media type (see ranking.media_type) by equality.
TAG_RULE_FIELDS = {"age": "number", "length": "number", "title": "text", "description": "text",
                   "author": "text", "address": "text", "type": "type"}
TAG_RULE_OPS = {"number": ("over", "under"), "text": ("contains", "lacks"), "type": ("is", "isnt")}
POST_TYPES = ("video", "audio", "image", "article")  # as ranking.media_type gives them


def tag_rule(body: dict) -> dict | str:
    """The rule {"field", "op", "value"} in a request, checked (see TAG_RULE_FIELDS), or what's wrong with it."""
    field, op, value = body.get("field"), body.get("op"), body.get("value")
    kind = TAG_RULE_FIELDS.get(field) if isinstance(field, str) else None
    if not kind:
        return f"field must be one of {', '.join(TAG_RULE_FIELDS)}"
    if op not in TAG_RULE_OPS[kind]:
        return f"op for {field} must be one of {', '.join(TAG_RULE_OPS[kind])}"
    if kind == "number":
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = -1
        if not 0 <= value < float("inf"):
            return f"value for {field} must be a number, 0 or more"
    elif kind == "type":
        if value not in POST_TYPES:
            return f"value for type must be one of {', '.join(POST_TYPES)}"
    elif not isinstance(value, str) or not value.strip():
        return f"value for {field} must be some text"
    else:
        value = value.strip()
    return {"field": field, "op": op, "value": value}


def post_field(post: dict, field: str, now: float):
    """A post's value for a rule's field, or None when the post doesn't have it: posts without a date
    have no age, ones whose length or media type isn't known yet no length or type, and ones without an
    author list (only arXiv's feeds have them) no author. Call with lock held."""
    if field == "age":
        return now - post["published"] if post.get("published") else None
    if field == "length":
        return post.get("estimated_minutes") or cache.get(post["url"], {}).get("estimated_minutes")
    if field == "author":
        return "\n".join(post["authors"]) if post.get("authors") else None
    if field == "address":
        return post["url"]
    if field == "type":
        return ranking.media_type(post)
    return post.get(field) or ""


def rule_matches(rule: dict, post: dict, now: float) -> bool:
    """Whether a post meets a rule (see tag_rule). A post without the field never does. Call with lock held."""
    have = post_field(post, rule["field"], now)
    if have is None:
        return False
    op, value = rule["op"], rule["value"]
    if op in ("over", "under"):
        return have > value if op == "over" else have < value
    if op in ("is", "isnt"):
        return (have == value) == (op == "is")
    return (value.casefold() in have.casefold()) == (op == "contains")


def tag_matching(url: str, rule: dict, color: str) -> list[str] | None:
    """Tag the subscription's posts that meet the rule (see tag_rule) with color (see ranking.TAGS),
    except ones you've already tagged, which keep their tag. Returns the posts it tagged, for undoing
    (see untag_posts), or None if it isn't subscribed."""
    if color not in ranking.TAGS:
        raise ValueError(f"unknown tag {color!r}")
    if url not in read_entries(FEEDS_FILE):
        return None
    now = time.time()
    with lock:
        s = subscriptions.get(url, {})
        posts = [p["url"] for p in s.get("items", [])
                 if p["url"] not in colors and rule_matches(rule, sub_post(s, p), now)]
        for post in posts:
            colors[post] = color
    save_state()
    return posts


def untag_posts(url: str, posts: list[str], color: str) -> int | None:
    """Undo tag_matching: remove the tag from those of the subscription's posts that still have color,
    so a post you've tagged differently since keeps its tag. Returns how many were untagged, or None if
    it isn't subscribed."""
    if url not in read_entries(FEEDS_FILE):
        return None
    with lock:
        own = {p["url"] for p in subscriptions.get(url, {}).get("items", [])}
        undone = [p for p in dict.fromkeys(posts) if p in own and colors.get(p) == color]
        for post in undone:
            del colors[post]
    save_state()
    return len(undone)


def settings(choice: tuple[str, float] | None = None) -> dict:
    """The settings panel's data: the modes with their settings, the active mode and how it was chosen
    (see active_mode, with the page's choice), and the defaults and limits."""
    with lock:
        mode = active_mode(calendar_events(list(subscriptions)), time.time(), choice)
        return {"modes": [mode_data(m) for m in modes],
                "mode": mode, "defaults": ranking.DEFAULT_TERMS, "limits": ranking.TERM_LIMITS}


MODE_NAME_MAX = 40


def find_mode(name: str) -> dict | None:
    """The mode with this name, ignoring case, or None. Call with lock held."""
    return next((m for m in modes if m["name"].casefold() == name.casefold()), None)


def mode_terms(name: str | None) -> dict | None:
    """A copy of a mode's settings, or None if there's no such mode. Call with lock held."""
    mode = find_mode(name) if name else None
    return dict(mode["terms"]) if mode else None


def terms_for(name: str | None) -> dict:
    """The terms in effect in a mode: its own. With no such mode, as when none is on, the defaults.
    Call with lock held."""
    return {**ranking.DEFAULT_TERMS, **(mode_terms(name) or {})}


# The calendar situations a mode can be on in (its toggles, all off for a new mode): during a busy
# event, during a free (not busy) event, and in free time, when no event takes place. All-day events,
# such as birthdays, don't count (see is_timed).
SITUATIONS = ("busy", "not_busy", "free_time")


def mode_data(mode: dict) -> dict:
    """A mode as saved and sent to the panel."""
    return {"name": mode["name"], "when": dict(mode["when"]), "terms": dict(mode["terms"])}


def when_error(when) -> str | None:
    """Why this can't change a mode's toggles ({situation: bool}, some or all), or None if it can."""
    if not isinstance(when, dict) or not when:
        return "expected the situations to turn on or off"
    unknown = [k for k in when if k not in SITUATIONS]
    if unknown:
        return f"there's no situation called {unknown[0]}"
    if not all(isinstance(v, bool) for v in when.values()):
        return "each situation must be on (true) or off (false)"
    return None


def is_timed(event: dict) -> bool:
    """Whether a calendar item is an event at a time of day, with a start and an end: the events that
    turn modes on. All-day events, such as birthdays, and tasks don't."""
    return (event.get("calendar_kind") == "event" and not event.get("all_day")
            and event.get("calendar_start") is not None and event.get("deadline") is not None)


def begins(event: dict) -> float:
    """When an event begins: its start, or earlier by a mode's lead time (see with_leads)."""
    return event.get("begins", event["calendar_start"])


def event_lead(event: dict, preview: tuple[str, dict] | None = None) -> float:
    """An event's lead time, in seconds: that of the first mode in the list on during events of its
    kind, busy or free (not busy), which the event turns on; 0 if no mode is. With preview, (a mode's
    name, terms to use for it instead of its own), such as while you move a slider. Call with lock held."""
    situation = "not_busy" if event.get("free") else "busy"
    mode = next((m for m in modes if m["when"][situation]), None)
    if mode is None:
        return 0
    terms = preview[1] if preview and preview[0] == mode["name"] else mode["terms"]
    return terms.get("event_lead_minutes", ranking.DEFAULT_TERMS["event_lead_minutes"]) * 60


def with_leads(events: list[dict], preview: tuple[str, dict] | None = None) -> list[dict]:
    """The events, with each timed one (see is_timed) beginning its lead time early (see event_lead):
    a copy with "begins", its start minus the lead. The mode it turns on is on from then, and free
    time ends then. Call with lock held."""
    return [dict(e, begins=e["calendar_start"] - event_lead(e, preview)) if is_timed(e) else e for e in events]


def calendar_situations(events: list[dict], now: float) -> dict:
    """What takes place now: {situation: (event title or None, until) or None} for each of SITUATIONS.
    An event takes place from when it begins (see begins, with_leads) until its end. For an event, until
    is its end (of several, the one ending first); for free time, when the next event begins, or None if
    there's none. Only timed events count (see is_timed)."""
    out = {}
    for situation in ("busy", "not_busy"):
        event = situation_event(events, now, situation)
        out[situation] = (event.get("title"), event["deadline"]) if event else None
    if any(begins(e) <= now < e["deadline"] for e in events if is_timed(e)):
        out["free_time"] = None
    else:
        following = situation_event(events, now, "free_time")
        out["free_time"] = (None, begins(following) if following else None)
    return out


def situation_event(events: list[dict], now: float, situation: str) -> dict | None:
    """The event behind a situation at now: for busy or not_busy, the event of that kind taking place
    (of several, the one ending first); for free_time, the next event to begin, which ends it. None if
    there's no such event. Only timed events count (see is_timed)."""
    timed = [e for e in events if is_timed(e)]
    if situation == "free_time":
        later = [e for e in timed if begins(e) > now]
        return min(later, key=begins) if later else None
    free = situation == "not_busy"
    ongoing = [e for e in timed if begins(e) <= now < e["deadline"] and bool(e.get("free")) == free]
    return min(ongoing, key=lambda e: e["deadline"]) if ongoing else None


def mode_trigger(events: list[dict], now: float, situation: str | None) -> dict | None:
    """What turned the calendar's mode on, for the status line to show: the event behind the situation
    (see situation_event) with its calendar's name, title, start, end, description and link; for free
    time, the event that ends it, or None. Call with lock held."""
    event = situation_event(events, now, situation) if situation else None
    if event is None:
        return None
    calendar = next((sub.get("title") or url for url, sub in subscriptions.items()
                     if any(e.get("url") == event.get("url") for e in sub.get("events", []))), None)
    return {**{k: event.get(k) for k in ("url", "title", "description", "calendar_start", "deadline")},
            "calendar": calendar}


def calendar_mode(events: list[dict], now: float) -> tuple[dict | None, str | None, tuple | None]:
    """The mode the calendar turns on at now, ignoring the mode you chose: (the first mode in the list,
    the highest priority, turned on for a situation taking place then, the situation, and (the event's
    title or None, when the situation ends)), or (None, None, None). Call with lock held."""
    now_on = calendar_situations(events, now)
    for mode in modes:
        situation = next((s for s in SITUATIONS if mode["when"][s] and now_on[s]), None)
        if situation:
            return mode, situation, now_on[situation]
    return None, None, None


MODE_LOOKAHEAD = 7 * 86400  # how far ahead to look for the next mode change, in seconds


def next_mode_change(events: list[dict], now: float, name: str | None,
                     ahead: float = MODE_LOOKAHEAD) -> tuple[float | None, str | None]:
    """When the calendar next turns on a mode other than name (None: no mode), and which (None: none),
    within ahead seconds; (None, None) if it doesn't. The mode can only change when an event begins
    (see begins) or ends, so those are the times to check. Call with lock held."""
    times = sorted({t for e in events if is_timed(e)
                    for t in (begins(e), e["deadline"]) if now < t <= now + ahead})
    for t in times:
        mode = calendar_mode(events, t)[0]
        if (mode and mode["name"]) != name:
            return t, mode and mode["name"]
    return None, None


def active_mode(events: list[dict], now: float, choice: tuple[str, float] | None = None) -> dict:
    """The mode in effect: {"name", "source", "situation", "event", "trigger", "until", "next",
    "calendar", "since"}. The calendar turns modes on (see calendar_mode): "source" is "calendar", with
    the situation, the event's title, if any, and the event in full as trigger (see mode_trigger); or,
    when it turns none on, "none" ("name": None), and the feed is empty. A page can choose a mode
    instead (choice: its name and when it was chosen; see mode_choice), which is on ("source":
    "chosen", with since) until the calendar next changes the mode after that; then the calendar's is
    again. Either way until is when the calendar next changes the mode and next the mode then (see
    next_mode_change), and calendar is the mode the calendar has on now. Events begin their lead time
    early (see with_leads). Call with lock held."""
    events = with_leads(events)
    mode, situation, on = calendar_mode(events, now)
    name = mode["name"] if mode else None
    until, following = next_mode_change(events, now, name)
    chosen = find_mode(choice[0]) if choice else None
    if chosen and choice_holds(events, choice[1], now):
        return {"name": chosen["name"], "source": "chosen", "situation": None, "event": None, "trigger": None,
                "until": until, "next": following, "calendar": name, "since": choice[1]}
    return {"name": name, "source": "calendar" if mode else "none", "situation": situation,
            "event": on[0] if on else None, "trigger": mode_trigger(events, now, situation),
            "until": until, "next": following, "calendar": name, "since": None}


def choice_holds(events: list[dict], since: float, now: float) -> bool:
    """Whether a mode chosen at since is still on at now: the calendar hasn't changed the mode in
    between. Events must have their lead times (see with_leads). Call with lock held."""
    if since >= now:
        return True
    then = calendar_mode(events, since)[0]
    return next_mode_change(events, since, then and then["name"], now - since)[0] is None


def mode_choice(name, since) -> tuple[str, float] | None:
    """A page's chosen mode, from its request (see active_mode): (the name, when it was chosen, at the
    latest now, and now when not given), or None for none, as when the page follows the calendar."""
    if not isinstance(name, str) or not name:
        return None
    now = time.time()
    if since is None or since == "":
        return name, now
    try:
        since = float(since)
    except (TypeError, ValueError):
        return None
    return (name, min(since, now)) if math.isfinite(since) else None


def write_settings():
    """Save the modes to settings.json. The mode a page chose stays in that page (see active_mode)."""
    with lock:
        data = {"version": SETTINGS_VERSION, "modes": [mode_data(m) for m in modes]}
    save_json(SETTINGS_FILE, data)


def save_settings(terms, mode: str | None = None) -> str | None:
    """Set a mode's terms from the feed's settings panel: all of them, for the mode in effect by default.
    Returns an error message, or None."""
    try:
        checked = ranking.check_terms(terms if isinstance(terms, dict) else {})
    except ValueError as e:
        return str(e)
    with lock:
        if mode is None:
            mode = active_mode(calendar_events(list(subscriptions)), time.time())["name"]
        if mode is None:
            return "no mode is on, so there are no settings to save"
        target = find_mode(mode)
        if target is None:
            return f"there's no mode called {mode}"
        target["terms"].update(checked)
    write_settings()
    return None


def mode_name_error(name) -> str | None:
    """Why a new mode can't have this name, or None if it can. Call with lock held."""
    if not isinstance(name, str) or not name.strip():
        return "a mode needs a name"
    if len(name.strip()) > MODE_NAME_MAX:
        return f"a mode's name can be at most {MODE_NAME_MAX} characters"
    if not name.isprintable():
        return "a mode's name can't have control characters"
    if find_mode(name.strip()):
        return f"there's already a mode called {name.strip()}"
    return None


def add_mode(name, copy_from: str | None = None) -> str | None:
    """Add a mode whose settings start as a copy of another mode's, or the defaults. The page that
    added it chooses it (see modes_api), so the panel shows its settings to change. The calendar doesn't
    turn it on until you turn on a situation (see set_mode_when). Returns an error message, or None."""
    with lock:
        error = mode_name_error(name)
        if error:
            return error
        name = name.strip()
        modes.append({"name": name, "when": dict.fromkeys(SITUATIONS, False), "terms": mode_terms(copy_from) or dict(ranking.DEFAULT_TERMS)})
    write_settings()
    return None


def set_mode_when(name, when) -> str | None:
    """Turn the calendar situations in which a mode is on on or off ({situation: bool}, see SITUATIONS).
    Returns an error, or None."""
    error = when_error(when)
    if error:
        return error
    with lock:
        mode = find_mode(name) if isinstance(name, str) else None
        if mode is None:
            return f"there's no mode called {name}"
        mode["when"].update(when)
    write_settings()
    return None


def move_mode(name, to) -> str | None:
    """Move a mode to position to in the list (0 is the top). When several modes could be on, the
    highest wins (see active_mode). Returns an error, or None."""
    with lock:
        mode = find_mode(name) if isinstance(name, str) else None
        if mode is None:
            return f"there's no mode called {name}"
        if not isinstance(to, int) or isinstance(to, bool) or not 0 <= to < len(modes):
            return f"the position must be a whole number from 0 to {len(modes) - 1}"
        modes.remove(mode)
        modes.insert(to, mode)
    write_settings()
    return None


def remove_mode(name) -> str | None:
    """Remove a mode and its settings. Pages that had chosen it follow the calendar again."""
    with lock:
        mode = find_mode(name) if isinstance(name, str) else None
        if mode is None:
            return f"there's no mode called {name}"
        modes.remove(mode)
    write_settings()
    return None


SETTINGS_VERSION = 6  # 3: the normal settings are the Normal mode's; 4: global settings; 5: past the mode change; 6: no global settings


def migrate_terms(data: dict) -> dict | None:
    """The saved terms in the current format, or None if there are none."""
    terms = data.get("terms")
    if terms is None:
        terms = data.get("weights")  # settings saved before the terms were called terms
    if not isinstance(terms, dict):
        return None
    if data.get("version", 0) < 1:
        # The old repeat setting is the per-100%-similarity amount for posts above.
        if "above_similarity_penalty" not in terms and "repeat_per_post" in terms:
            terms["above_similarity_penalty"] = terms["repeat_per_post"]
        # The oldest calendar field, task_bonus, controlled the deadline ramp; task_bonus now means
        # fixed per-item points, so move a saved ramp setting to its explicit name.
        if "task_bonus" in terms and "task_deadline_bonus" not in terms:
            terms["task_deadline_bonus"] = terms.pop("task_bonus")
    if data.get("version", 0) < 2:
        # Green's points were green_bonus_points, 0 by default. Keep them only if you changed them, so
        # the new tag defaults apply otherwise.
        green = terms.pop("green_bonus_points", 0)
        if green and "green_points" not in terms:
            terms["green_points"] = green
    if data.get("version", 0) < 5:
        # The points for running past the stop time are now for running past the next mode change.
        if "past_stop_per_minute" in terms and "past_mode_change_per_minute" not in terms:
            terms["past_mode_change_per_minute"] = terms.pop("past_stop_per_minute")
    return terms


def complete_terms(terms: dict) -> dict:
    """Saved terms, checked. Settings saved by another version may lack newer terms, which keep their
    defaults, or have ones that no longer exist, which are dropped. ValueError if a value is wrong."""
    terms = {k: v for k, v in terms.items() if k in ranking.DEFAULT_TERMS}
    return ranking.check_terms({**ranking.DEFAULT_TERMS, **terms})


def saved_when(mode: dict) -> dict:
    """A saved mode's toggles (see SITUATIONS). Modes saved with a title pattern instead, which matched
    free events, are on during free events, unless the pattern was empty (never on)."""
    when = mode.get("when")
    if isinstance(when, dict):
        return {s: when.get(s) is True for s in SITUATIONS}
    pattern = mode.get("pattern", True)  # modes saved before patterns matched their name
    return dict(dict.fromkeys(SITUATIONS, False), not_busy=bool(pattern))


def load_settings():
    """Load the modes from settings.json. Without saved settings, the modes are
    the starting ones (see starting_modes). Settings saved before version 3 had normal settings, used
    whenever no mode was on; they become the Normal mode, at the bottom of the list, on in free time.
    Versions 4 and 5 also saved global settings, which are ignored, as is the mode you chose, which
    settings once saved too."""
    data = load_json(SETTINGS_FILE)
    saved_modes = data.get("modes") if isinstance(data.get("modes"), list) else []
    with lock:
        modes.clear()
        for mode in saved_modes:
            if not isinstance(mode, dict) or mode_name_error(mode.get("name")):
                continue
            mode_terms_saved = migrate_terms({"version": data.get("version", 0), "terms": mode.get("terms")})
            try:
                modes.append({"name": mode["name"].strip(), "when": saved_when(mode),
                              "terms": complete_terms(mode_terms_saved or {})})
            except ValueError as e:
                print(f"Ignoring mode {mode['name']} in {SETTINGS_FILE}: {e}")
        if data.get("version", 0) < 3 and not find_mode("Normal"):
            normal = starting_modes()[0]
            terms = migrate_terms(data)
            try:
                normal["terms"] = complete_terms(terms or {})
            except ValueError as e:
                print(f"Ignoring the normal settings in {SETTINGS_FILE}: {e}")
            modes.append(normal)


def series_state(subs: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """For the subscriptions. Call with lock held. Returns:
    - next up, as {its url: the opened post's title}: for each subscription, the post after the one
      you opened most recently: the next part of its series, or else the next published. A subscription
      whose posts belong to series of their own, such as the seasons of a Jellyfin server's TV shows, has
      a next post in each series, in episode order. A post you said isn't next up stays off until you open a
      post after you said so that makes it next up again.
    - later parts of a series none of whose earlier parts you've opened, as {url: the first part's title}.
    See series.py for what makes a series."""
    next_up, unstarted = {}, {}
    started = set()
    for sub_url in subs:
        for group in series.groups(subscriptions.get(sub_url, {})):
            posts, prev = group["posts"], group["prev"]
            opened = [(t, i) for i, p in enumerate(posts) if (t := viewed.get(p["url"]))]
            if opened:
                t, i = max(opened)
                after = [p for p in posts if prev.get(p["url"]) is posts[i]]
                nxt = after[0] if after else posts[i - 1] if i > 0 else None
                if nxt and not_next_up.get(nxt["url"], 0) <= t:
                    next_up.setdefault(nxt["url"], posts[i]["title"] or posts[i]["url"])
            # For each part: (the series' first part, whether it or anything before it was opened)
            state = {}
            for p in posts:
                chain = [p]
                while chain[-1]["url"] in prev and prev[chain[-1]["url"]]["url"] not in state:
                    chain.append(prev[chain[-1]["url"]])
                for q in reversed(chain):
                    before = prev.get(q["url"])
                    first, any_opened = state[before["url"]] if before else (q, False)
                    state[q["url"]] = (first, any_opened or q["url"] in viewed)
                    if before and any_opened:
                        started.add(q["url"])
                    if before and not any_opened:
                        unstarted.setdefault(q["url"], first["title"] or first["url"])
    return next_up, {url: title for url, title in unstarted.items() if url not in started}


def series_summary(sub_url: str) -> list[dict]:
    """The subscription's series, for its page's Series view: each {"id", "title", "url", "first", "image", "posts",
    "opened", "minutes", "next_up"}: its page, if it has one, its first part's url, a picture (its first part's,
    or another part's if that has none), how many parts it has and
    how many you've opened, their total length, and its next up part ({"url", "title"}) or None. Playlists
    come first in YouTube's order, then seasons and books by their number, then series from titles, oldest first."""
    with lock:
        s = dict(subscriptions.get(sub_url, {}))
        next_up, _ = series_state([sub_url])
        opened = {p["url"] for p in s.get("items", []) if p["url"] in viewed}
    by_url = {p["url"]: p for p in s.get("items", [])}
    playlist_order = {f"playlist:{pl['id']}": i for i, pl in enumerate(s.get("youtube_playlists", []))}
    found = {}
    for url, entries in series.listing(s).items():
        for entry in entries:
            found.setdefault(entry["id"], {**entry, "parts": []})["parts"].append(by_url[url])

    def order(group):
        first = by_url[group["first"]]
        if group["id"] in playlist_order:
            return 0, [playlist_order[group["id"]]], 0
        if group["id"].startswith("series:"):
            return 1, min(p.get("episode") or [0] for p in group["parts"]), first.get("published") or 0
        return 2, [], first.get("published") or 0

    out = []
    for group in sorted(found.values(), key=order):
        parts = group.pop("parts")
        nxt = next((p for p in sorted(parts, key=lambda p: p.get("episode") or []) if p["url"] in next_up), None)
        first = by_url[group["first"]]
        image = first.get("image") or next((p["image"] for p in parts if p.get("image")), None)
        out.append({**group, "image": image, "posts": len(parts), "opened": sum(p["url"] in opened for p in parts),
                    "minutes": sum(p.get("estimated_minutes") or 0 for p in parts),
                    "next_up": {"url": nxt["url"], "title": nxt.get("title") or nxt["url"]} if nxt else None})
    return out


def last_opened(subs) -> dict[str, float]:
    """For each subscription you've opened a post of, when you last did. Call with lock held."""
    out = {}
    for sub_url in subs:
        times = [t for p in subscriptions.get(sub_url, {}).get("items", []) if (t := viewed.get(p["url"]))]
        if times:
            out[sub_url] = max(times)
    return out


@functools.lru_cache(maxsize=200_000)
def domain(url: str) -> str:
    return urlparse(url).netloc.removeprefix("www.")


# Recently ranked feeds, so checking for changes or moving a slider back doesn't rank everything again.
# Each is kept for a minute at most, as points change with the time since things were published or opened.
RANKED_TTL = 60
RANKED_KEPT = 20


@dataclass
class CachedRanking:
    built: float  # unix time
    ranked: ranking.RankedItems
    change: float | None  # the next mode change it was marked for; see ranking_for
    state_version: int
    waiting: list[dict]  # the posts left out until they have their details; see ranking_for


ranked_cache: dict[tuple, CachedRanking] = {}


def missing_details(post: dict) -> bool:
    """Whether a post lacks its title, length, date (none, or only an approximate one) or media type (see
    ranking.media_type), which keeps it out of the main feed: a date is never guessed, such as from when the
    app first saw the post. Tasks, Jellyfin, Audiobookshelf and Google Scholar posts never count as missing
    them: their details can't be fetched."""
    if post.get("calendar_kind") or post.get("jellyfin") or post.get("audiobookshelf") or post.get("scholar"):
        return False
    return (not post.get("title") or not post.get("estimated_minutes") or not post.get("published")
            or bool(post.get("date_approx")) or ranking.media_type(post) is None)


def details_key(post: dict) -> str | None:
    """The job key that fetches a post's details: its video's for a subscription's YouTube video, else its
    page's. None if its details can't be fetched: Tasks, Jellyfin, Audiobookshelf and Google Scholar posts
    (see missing_details), and a podcast episode, whose page's text would give a reading time; an audio file
    that is the post's own address is fetched, though, for the length in its header."""
    if post.get("calendar_kind") or post.get("jellyfin") or post.get("audiobookshelf") or post.get("scholar"):
        return None
    if post.get("audio") and post["audio"] != post["url"]:
        return None
    video = post.get("youtube") if post.get("kind") == "subscription" else None
    return "video:" + video if video else post["url"]


def details_job(post: dict, cached: dict) -> tuple[str, float] | None:
    """For a post whose length, exact date or media type is missing and can be fetched: (the fetch's job
    key, when it was last fetched, or 0 if never). None for a complete post, or one whose details can't be
    fetched (see details_key)."""
    key = details_key(post) if missing_details(post) else None
    if key is None:
        return None
    metadata = cached.get(post["url"], {})
    checked = post.get("video_metadata_checked", 0) if key.startswith("video:") else (
        metadata.get("fetched", 0) if metadata.get("length_version") == 1 else 0)
    return key, checked


def schedule_details(key: str, force: bool = False, batch: Batch | None = None):
    """Queue the fetch of a post's details by its job key (see details_key); with force, even if fetched.
    With a batch, as one of its jobs (see Batch)."""
    extra = {"batch": batch} if batch is not None else {}
    if key.startswith("video:"):
        schedule_video_metadata(key.removeprefix("video:"), **extra)
    else:
        schedule(key, force=force, **extra)


def enrichment_key(post: dict, cached: dict, pending_keys: set, now: float) -> str | None:
    """The job key to fetch an incomplete post's details: never fetched, or not for six hours. None if
    it's complete, can't be fetched, or is being fetched."""
    job = details_job(post, cached)
    if job is None:
        return None
    key, checked = job
    if key in pending_keys or (checked and now - checked < 6 * 3600):
        return None
    return key


def enrich_posts(ranked: list[dict]):
    """Fetch the details of incomplete posts (see enrichment_key), in their sites' queues (see
    site_queues)."""
    with lock:
        cached, pending_keys = dict(cache), set(pending)
    seen = set()
    now = time.time()
    for post in ranked:
        key = enrichment_key(post, cached, pending_keys, now)
        if key is None or key in seen:
            continue
        seen.add(key)
        schedule_details(key, force=True)


ARXIV_AUTHOR_TITLE = re.compile(r"^(.+?)(?:'s articles)? on arXiv$")


def paper_reason(s: dict, sub_url: str) -> dict | None:
    """Why a subscription's papers are in the feed: {"kind": "author", "name": <author>} for an author on
    arXiv or Google Scholar, {"kind": "cites", "name": <cited paper's title>} for the papers citing one."""
    source, title, feed_url = s.get("source"), s.get("title") or sub_url, s.get("feed_url") or ""
    if source == "citations" and s.get("cited"):
        return {"kind": "cites", "name": s["cited"]["title"], "sub": sub_url}
    if source == "scholar":
        return {"kind": "author", "name": title, "sub": sub_url}
    if source == "feed" and (feed_url.startswith("https://arxiv.org/a/") or feed_url.startswith(feeds.ARXIV_API)):
        m = ARXIV_AUTHOR_TITLE.match(title)  # "Yann LeCun's articles on arXiv", "LeCun, Yann on arXiv"
        return {"kind": "author", "name": m.group(1) if m else title, "sub": sub_url}
    return None


def resolve(s: dict, post: dict, page: dict) -> dict:
    """A subscription's post as the feed shows it: what its source said (post) and what its own page said
    (page, as fetch_metadata saves it), combined by one rule for each field. The source's word wins
    where it says something; the page fills in what it doesn't:
      title                  the page's if the source gave none, or only the address
      description, image,    the page's if the source gave none, such as all but the title in a plain
      audio                  list of links
      published              the page's if the source gave none, or only an approximate one (date_approx)
      media                  the page's if the source didn't say (None too: its page was read and it
                             isn't a recording, see ranking.media_type), which a feed seldom does
      estimated_minutes      the page's if the source gave none. For a page without a feed the page's
                             wins: its posts' own were read with the page's list of them (see
                             pages.read_post), its page's fetch is the fuller one, which reads a video
                             file's length, and is what refreshing it renews."""
    out = dict(post)
    for field in ("description", "image", "audio"):
        if page.get(field) and not post.get(field):
            out[field] = page[field]
    if page.get("title") and post.get("title") in (None, "", post["url"]):
        out["title"] = page["title"]
    if page.get("published") and (not post.get("published") or post.get("date_approx")):
        out["published"] = page["published"]
        out.pop("date_approx", None)
    if "media" in page and not post.get("media"):
        out["media"] = page["media"]
    page_first = s.get("source") == "page" or s.get("page")
    if page.get("estimated_minutes") and (page_first or not post.get("estimated_minutes")):
        out["estimated_minutes"] = page["estimated_minutes"]
    return out


def sub_post(s: dict, post: dict) -> dict:
    """A subscription's post as the feed shows it, with what was fetched about its page (see resolve).
    Call with lock held."""
    return resolve(s, post, cache.get(post["url"], {}))


def build_items(entries: list[str], subs: list[str], now: float) -> tuple[list[dict], list[str]]:
    """The links and subscriptions' posts as feed items (see ranking.py for their fields), each url once,
    and the links seen for the first time. Call with lock held."""
    new = [url for url in entries if url not in added]
    added.update({url: now for url in new})
    items = [
        {**cache.get(url, {"url": url, "loading": True}), "kind": "link",
         "added": added[url], "date": added[url], "position": i, "sub": None}
        for i, url in enumerate(entries)
    ]
    seen = set(entries)
    next_after, series_first = series_state(subs)
    sub_opened = last_opened(subs)
    folder_of = read_folders()[1]
    # A paper can be in several subscriptions, such as by an author you follow and citing a paper you follow;
    # its card says each reason, though it is one post, in the first subscription that has it.
    reasons = {}
    for sub_url in subs:
        s = subscriptions.get(sub_url, {})
        if reason := paper_reason(s, sub_url):
            for post in s.get("items", []):
                if reason not in reasons.setdefault(post["url"], []):
                    reasons[post["url"]].append(reason)
    for sub_url in subs:
        s = subscriptions.get(sub_url, {})
        in_series = series.listing(s)
        for post in s.get("items", []):
            if post["url"] in seen:
                continue
            seen.add(post["url"])
            post = sub_post(s, post)
            items.append({
                **post,
                "kind": "subscription", "folder": folder_of.get(sub_url),
                "feed": s["title"], "icon": s.get("icon"),
                "domain": domain(post["url"]),
                "date": post_date(post), "position": -1,
                "sub_last_viewed": sub_opened.get(sub_url), "sub": sub_url,
                "series_ids": [entry["id"] for entry in in_series.get(post["url"], [])],
                "series_list": [{k: entry[k] for k in ("title", "url", "first")} for entry in in_series.get(post["url"], [])],
                "via": reasons.get(post["url"], []),
            })
    for item in items:
        item.update(view_state(item["url"]), next_after=next_after.get(item["url"]),
                    series_first=series_first.get(item["url"]))
    return items, new


def mark_past_mode_change(items: list[dict], change: float | None, now: float, post_url: str | None) -> list[dict]:
    """While the calendar is set to change the mode (change, when it next does; see active_mode), give
    each post past_mode_change: how many minutes it would run past then, for the ranker's points. A
    mode you chose ends then too. The post whose page is open and the one you're viewing are left
    unmarked, so reloading while you watch doesn't push it down."""
    if change is None:
        return items
    watching = being_viewed(items)
    for it in items:
        if it is not watching and it["url"] != post_url:
            it["past_mode_change"] = ranking.minutes_past(it, now, change)
    return items


def ranking_for(ranker: str, terms: dict, entries: dict, subs: dict, search: str, post_url: str | None,
                change: float | None, now: float, complete_only: bool = False) -> tuple[ranking.RankedItems, list[dict]]:
    """The ranked feed and the posts left out of it, from the cache when it's recent and was marked for
    the same next mode change (see mark_past_mode_change), which changes with time alone. With
    complete_only, as for the main feed, posts missing their length, exact date or type are left out (see
    missing_details); they enter once fetching them saves the details, which rebuilds the ranking."""
    with lock:
        # Folders are part of it: moving or renaming one can leave the subscriptions as they were.
        key = (ranker, json.dumps(terms, sort_keys=True),
               json.dumps([entries, subs, read_folders()[1], search, post_url, complete_only]))
        hit = ranked_cache.get(key)
        if hit and now - hit.built < RANKED_TTL and hit.change == change and hit.state_version == state_version:
            return hit.ranked, hit.waiting
        version = state_version
        items, new = build_items(entries, subs, now)
    if new:
        save_state(affects_feed=False)
    waiting = [p for p in items if missing_details(p)] if complete_only else []
    if waiting:
        left_out = {id(p) for p in waiting}
        items = [p for p in items if id(p) not in left_out]
    if post_url is None and search.strip():
        items = [p for p in items if matches_search(p, search)]
    ranked = ranking.rank(ranker, mark_past_mode_change(items, change, now, post_url), now, terms, lazy=True)
    with lock:
        for k in [k for k, c in ranked_cache.items() if now - c.built >= RANKED_TTL or c.state_version != state_version]:
            del ranked_cache[k]
        if len(ranked_cache) >= RANKED_KEPT:
            ranked_cache.pop(next(iter(ranked_cache)))
        if version == state_version:
            ranked_cache[key] = CachedRanking(now, ranked, change, version, waiting)
    return ranked, waiting


def feed(ranker: str, limit: int = MAX_ITEMS_SHOWN, terms: dict | None = None, *, enrich: bool = False,
         search: str = "", post_url: str | None = None, subscription_url: str | None = None,
         choice: tuple[str, float] | None = None) -> dict:
    """The ranked feed: everything, or a subscription's posts (with its next up), or a post's page
    (see post_details). It uses the active mode's settings (see active_mode, with the page's choice);
    terms other than the saved ones preview them, such as while you move a slider."""
    entries = read_entries()
    subs = all_subs = read_entries(FEEDS_FILE)
    if subscription_url is not None:
        if subscription_url not in subs:
            return {"error": "Subscription not found"}
        entries = []
        subs = [subscription_url]
    for url in entries:
        schedule(url)
    for url in subs:
        schedule_subscription(url)
    sync_calendars(all_subs)
    now = time.time()
    with lock:
        # Every subscribed calendar's events turn modes on, on every page, not only their own subscription's.
        events = calendar_events(all_subs)
        mode = active_mode(events, now, choice)
        # With no mode on, the main feed is empty; other pages rank with the default settings.
        preview = (mode["name"], terms) if terms and mode["name"] else None
        terms = terms or terms_for(mode["name"])
        if preview and mode["source"] != "none":
            # A previewed lead time can move the next mode change, such as by opening a gap between
            # meetings, so the points for running past it follow the preview.
            until, following = next_mode_change(with_leads(events, preview), now, mode["calendar"])
            mode = {**mode, "until": until, "next": following}
    with lock:
        paused = limit_paused()
    context = {"mode": mode, "calendars_unreachable": unreachable_calendars(all_subs), "paused": paused}
    main = post_url is None and subscription_url is None
    ranked, waiting = ranking_for(ranker, terms, entries, subs, search, post_url, mode["until"], now, complete_only=main)
    # Posts left out of the main feed are fetched on every request, not only on page load, so they
    # enter it as soon as they can; enrich_posts skips those already queued.
    if waiting:
        enrich_posts(waiting)
    if post_url is not None:
        return {**post_details(ranked.source, post_url, ranker, limit, terms, now, enrich=enrich, search=search), **context}
    # The post limit applies to the main feed, not to a subscription's page, where you browse its posts.
    post_limit = terms["post_limit"] if subscription_url is None and terms["post_limit"] < ranking.LIMIT else None
    if subscription_url is None and mode["name"] is None:
        post_limit = 0
    if post_limit is not None:
        limit = min(limit, post_limit)
    visible = ranked.read(limit)
    next_up = (sorted((p for p in ranked.source if p.get("next_after")), key=ranking.order, reverse=True)
               if subscription_url is not None else [])
    if enrich:
        enrich_posts([*next_up, *visible])
    result = {"items": ranking.explain_similarities(visible, ranked.source, terms, now),
              "total": ranked.total, "post_limit": post_limit, "pending": pending_count(), "ranker": ranker,
              "waiting": len(waiting), **context}
    if subscription_url is not None:
        result["next_up"] = ranking.explain_similarities(next_up, ranked.source, terms, now)
        incomplete = sorted((p for p in ranked.source if missing_details(p)), key=ranking.order, reverse=True)
        result["incomplete"] = ranking.explain_similarities(incomplete, ranked.source, terms, now)
    return result


def pending_count() -> int:
    with lock:
        return len(pending)


def matches_search(post: dict, search: str) -> bool:
    text = " ".join([*(str(post.get(k) or "") for k in ("title", "description", "url", "feed", "site")),
                     *(reason["name"] for reason in post.get("via") or [])]).casefold()
    return all(word in text for word in search.casefold().split())


def post_details(source: list[dict], url: str, ranker: str, limit: int, terms: dict,
                 now: float, *, enrich: bool = False, search: str = "") -> dict:
    """Related feeds use base scores: their order is series order or similarity, not feed spreading."""
    by_url = {p["url"]: p for p in source}
    target = by_url.get(url)
    if target is None:
        return {"error": "Post not found"}

    def cards(posts):
        scored = []
        for p in posts:
            reasons = [{"label": label, "points": value} for label, value in ranking.RANKERS[ranker](p, now, terms)]
            scored.append({**p, "reasons": reasons, "score": ranking.points(sum(r["points"] for r in reasons))})
        return ranking.explain_similarities(scored, source, terms, now)

    feeds_of_series = []
    with lock:
        memberships = [(sub, dict(subscriptions.get(sub, {}))) for sub in read_entries(FEEDS_FILE)]
    for sub, subscription in memberships:
        for group in series.of_post(subscription, url):
            ordered = list({p["url"]: by_url[p["url"]] for p in group["posts"] if p["url"] in by_url}.values())
            ordered = [p for p in ordered if matches_search(p, search)]
            feeds_of_series.append({"id": sub + ":" + group["id"], "title": group["title"], "url": group["url"],
                                    "items": cards(ordered[:limit]), "total": len(ordered)})
    matches = []
    for p in source:
        if matches_search(p, search) and p["url"] != url and target.get("sub") and p.get("sub") == target["sub"]:
            percent, _ = ranking.similarity(target, p, terms, now)
            if percent:
                matches.append((percent, p))
    matches.sort(key=lambda pair: (pair[0], pair[1]["date"] or 0, pair[1]["url"]), reverse=True)
    similar = cards([p for _, p in matches[:limit]])
    for p, (percent, _) in zip(similar, matches):
        p["related_percent"] = percent
    item = cards([target])[0]
    if enrich:
        enrich_posts([item, *(p for group in feeds_of_series for p in group["items"]), *similar])
    return {"item": item, "series": feeds_of_series, "similar": {"items": similar, "total": len(matches)},
            "pending": pending_count(), "ranker": ranker}


def append_line(path: Path, line: str):
    with lock:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        path.write_text(text + line + "\n", encoding="utf-8")


def add_link(line: str) -> bool:
    """Add a URL to the end of links.txt."""
    url = (line.split() or [""])[0]
    if urlparse(url).scheme not in ("http", "https") or url in read_entries():
        return False
    append_line(LINKS_FILE, url)
    schedule(url)
    return True


# Playing Jellyfin videos in the feed: the browser asks the feed server, which relays from Jellyfin with its
# own login. Only videos of posts in the feed are relayed, and only the parts a player needs.
RELAY = re.compile(r"^/jellyfin/([0-9a-f]{12})(/videos/([0-9a-f-]{32,36})/(?:stream|master\.m3u8|main\.m3u8|hls1/\w+/-?\d+\.(?:mp4|ts)))$",
                   re.I)
IMAGE_RELAY = re.compile(r"^/jellyfin/([0-9a-f]{12})/images/([0-9a-f]{32})$", re.I)


def relay_key(server: str) -> str:
    return hashlib.sha256(server.encode()).hexdigest()[:12]


def jellyfin_post(url: str) -> tuple[str, dict] | None:
    """(server, login) for a Jellyfin post in the feed, or None."""
    with lock:
        known = any(p["url"] == url and p.get("jellyfin") for s in subscriptions.values() for p in s.get("items", []))
    login = jellyfin.login_for(url, jellyfin.read_logins(JELLYFIN_FILE)[0]) if known else None
    return (jellyfin.server_of(url), login) if login is not None else None


def jellyfin_posts(key: str, item: str) -> list[tuple[dict, str, dict]]:
    """(post, server, login) for each post in the feed of the Jellyfin item on the server with that relay key."""
    item = jellyfin.normal_id(item)
    with lock:
        posts = [p for s in subscriptions.values() for p in s.get("items", [])
                 if p.get("jellyfin") and jellyfin.normal_id(jellyfin.item_id(p["url"]) or "") == item]
    if not posts:
        return []
    logins = jellyfin.read_logins(JELLYFIN_FILE)[0]
    found = []
    for post in posts:
        server, login = jellyfin.server_of(post["url"]), jellyfin.login_for(post["url"], logins)
        if login is not None and relay_key(server) == key.lower():
            found.append((post, server, login))
    return found


def jellyfin_relay_target(key: str, item: str) -> tuple[str, dict] | None:
    """(server, login) for a relay request, if item is a post in the feed on the server with that key."""
    return next(((server, login) for _, server, login in jellyfin_posts(key, item)), None)


def jellyfin_image_target(key: str, item: str) -> tuple[tuple[str, dict], str] | None:
    """The authenticated Jellyfin image URL for a pictured post in the feed."""
    for post, server, login in jellyfin_posts(key, item):
        # The source address came from Jellyfin metadata; relay only its path and query.
        image = urlparse(post.get("_jellyfin_image", ""))
        if image.scheme in ("http", "https") and image.netloc == urlparse(server).netloc and image.path.startswith("/Items/"):
            return (server, login), image.path + (f"?{image.query}" if image.query else "")
    return None


# Playing Audiobookshelf chapters in the feed: a post's audio is /audiobookshelf/<server key>/<book>/<file>,
# with the chapter's times after #t=. The feed server relays the file, or the book's cover, with its own login.
ABS_RELAY = re.compile(r"^/audiobookshelf/([0-9a-f]{12})/([\w-]+)/(\d+|cover)$", re.I)


def audiobookshelf_relay_target(key: str, book: str, part: str) -> tuple[str, dict, str] | None:
    """(server, login, path on it) for a book's audio file or cover, if a post in the feed plays or shows it."""
    prefix = f"/audiobookshelf/{key.lower()}/{book}/"
    wanted = prefix + "cover" if part == "cover" else prefix + part + "#"
    with lock:
        post = next((p for s in subscriptions.values() for p in s.get("items", []) if p.get("audiobookshelf")
                     and (p.get("image") == wanted if part == "cover" else (p.get("audio") or "").startswith(wanted))),
                    None)
    if post is None:
        return None
    server = audiobookshelf.server_of(post["url"])
    login = audiobookshelf.login_for(post["url"], audiobookshelf.read_logins(AUDIOBOOKSHELF_FILE)[0])
    if login is None or audiobookshelf.relay_key(server) != key.lower():
        return None
    path = f"/api/items/{book}/cover?width=640" if part == "cover" else f"/api/items/{book}/file/{part}"
    return server, login, path


def migrate_calendar_events() -> bool:
    """Move calendar events saved among a subscription's posts, before they were kept apart, to its events."""
    changed = False
    with lock:
        for subscription in subscriptions.values():
            items = subscription.get("items", [])
            events = [p for p in items if p.get("calendar_kind") == "event"]
            if events:
                subscription["items"] = [p for p in items if p.get("calendar_kind") != "event"]
                subscription["events"] = [*subscription.get("events", []), *events]
                changed = True
    return changed


def calendar_events(subs) -> list[dict]:
    """The subscriptions' calendar events. Call with lock held."""
    return [event for url in subs for event in subscriptions.get(url, {}).get("events", [])]


# CalDAV calendars are kept in step on every feed request, not only on the subscription timer: each
# request asks for the calendar's version (see caldav.version), which changes with every change in it,
# and reads the calendar again only when it has. So events are at most a page update behind the
# calendar. When the server doesn't answer, the events from the last read stay in use, and the feed
# response names the calendar as unreachable. Shared .ics links are read on the timer as before.
CALENDAR_CHECK_GAP = 2  # seconds: requests within this long of a check reuse it
CALENDAR_RETRY = 30  # seconds between checks while a calendar doesn't answer
CALENDAR_UNVERSIONED = 60  # seconds between reads of a calendar whose server reports no version
calendar_checks: dict[str, dict] = {}  # url -> {"lock", "checked" (monotonic time), "unreachable" (unix time or None)}
calendar_checker = ThreadPoolExecutor(max_workers=4)  # apart from executor, so fetches don't delay checks


def checked_calendars(subs) -> list[str]:
    """The CalDAV collections among the subscriptions: those whose last read reported a version (or None)."""
    with lock:
        return [url for url in subs if subscriptions.get(url, {}).get("source") == "caldav"
                and "version" in subscriptions[url]]


def check_calendar(url: str):
    """Read the calendar again if it has changed since it was last read."""
    state = calendar_checks.setdefault(url, {"lock": threading.Lock(), "checked": float("-inf"), "unreachable": None})
    with state["lock"]:  # requests arriving during a check wait for it, and then use it
        gap = CALENDAR_RETRY if state["unreachable"] else CALENDAR_CHECK_GAP
        if time.monotonic() - state["checked"] < gap:
            return
        with lock:
            saved = dict(subscriptions.get(url, {}))
        try:
            current = caldav.version(url, caldav.login_for(url, caldav.read_logins(CALDAV_FILE)[0]))
            if (current != saved.get("version") or saved.get("error")
                    or (current is None and time.time() - saved.get("fetched", 0) >= CALENDAR_UNVERSIONED)):
                run_now(refresh_subscription, url, True)
                with lock:
                    failed = bool(subscriptions.get(url, {}).get("error"))
            else:
                failed = False
        except (caldav.CalDAVError, OSError):
            failed = True
        state["unreachable"] = (state["unreachable"] or time.time()) if failed else None
        state["checked"] = time.monotonic()


def reread_outdated_calendars() -> int:
    """Read again the calendars last read with an older parser, whose saved events and tasks would
    otherwise stay as that parser read them until the calendar changes. Returns how many."""
    with lock:
        outdated = [url for url, s in subscriptions.items() if s.get("source") == "caldav"
                    and s.get("parser") != icalendar_parser.PARSER_VERSION]
    for url in outdated:
        schedule_subscription(url, force=True)
    return len(outdated)


def sync_calendars(subs):
    """Bring every CalDAV calendar among the subscriptions up to date, checking them side by side."""
    for future in [calendar_checker.submit(check_calendar, url) for url in checked_calendars(subs)]:
        future.result()


def unreachable_calendars(subs) -> list[dict]:
    """The calendars whose server didn't answer the last check, with when their events were last read."""
    out = []
    with lock:
        for url in subs:
            state = calendar_checks.get(url)
            if state and state["unreachable"]:
                s = subscriptions.get(url, {})
                out.append({"url": url, "title": s.get("title") or url, "fetched": s.get("fetched")})
    return out


def migrate_playlist_titles() -> bool:
    """Import again the playlists of YouTube subscriptions imported before playlists' names were saved."""
    changed = False
    with lock:
        for s in subscriptions.values():
            if s.get("playlists_loaded") and any("title" not in pl for pl in s.get("youtube_playlists", [])):
                s.pop("playlists_loaded")  # schedule_older imports them again; the older videos stay loaded
                changed = True
    return changed


def migrate_summary_lengths() -> bool:
    """Drop the lengths feeds' posts were given from their summaries' reading time before only full texts
    gave one (see feeds.parse): a summary gave a minute, a guess that ranked the post first. Those posts
    then miss their length, and their own pages are fetched for it. A length a feed states comes back with
    its next check."""
    changed = False
    with lock:
        for url, s in subscriptions.items():
            if known_source(url, s) != "feed":
                continue
            for post in s.get("items", []):
                if (post.get("estimated_minutes") == 1 and not post.get("youtube") and not post.get("audio")
                        and not post.get("video")):
                    del post["estimated_minutes"]
                    changed = True
    return changed


def migrate_first_seen() -> bool:
    """Drop first_seen, the time the app first saw a post, which was once used as an undated post's date."""
    changed = False
    for s in subscriptions.values():
        for post in s.get("items", []):
            changed |= post.pop("first_seen", None) is not None
    return changed


def migrate_jellyfin_images() -> bool:
    """Move cached Jellyfin thumbnails onto the feed origin after upgrading."""
    changed = False
    with lock:
        for subscription in subscriptions.values():
            for post in subscription.get("items", []):
                source = post.get("image")
                if not post.get("jellyfin") or not source or post.get("_jellyfin_image"):
                    continue
                image = urlparse(source)
                server = jellyfin.server_of(post["url"])
                item = jellyfin.item_id(post["url"])
                if (item and image.scheme in ("http", "https")
                        and image.netloc == urlparse(server).netloc and image.path.startswith("/Items/")):
                    post["_jellyfin_image"] = source
                    post["image"] = f"/jellyfin/{relay_key(server)}/images/{jellyfin.normal_id(item)}"
                    changed = True
    return changed


def jellyfin_play(url: str) -> dict:
    """Where the browser can play a Jellyfin post: {"src": relay address, "hls": bool}, or {"error": …}."""
    target = jellyfin_post(url)
    if target is None:
        return {"error": "not a Jellyfin post in the feed, or its server has no login in jellyfin.json"}
    server, login = target
    try:
        path, hls = jellyfin.playback(url, login)
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code} from Jellyfin"}
    except (OSError, ValueError, KeyError, feeds.FeedError) as e:
        return {"error": str(e)[:300]}
    return {"src": f"/jellyfin/{relay_key(server)}{path}", "hls": hls}


def query_limit(query: dict) -> int:
    limit = query.get("limit", [""])[0]
    return max(int(limit), 1) if limit.isdigit() else MAX_ITEMS_SHOWN


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _not_found(self):
        self._send(404, b"Not found", "text/plain")

    def _feed_json(self, obj):
        """Send the feed compressed, and with an ETag, so the page's checks for changes get a short
        "not modified" when nothing has changed."""
        body = json.dumps(obj).encode()
        tag = '"' + hashlib.sha1(body).hexdigest() + '"'
        if self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, compresslevel=5)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", tag)
        self.send_header("Cache-Control", "no-cache")  # always asks, but can be answered with "not modified"
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path in PAGES:
            return self._page(PAGES[path])
        if path in FEED_APIS:
            return self._feed(path, query)
        if path in GET_APIS:
            return self._json(*GET_APIS[path](query))
        if path.startswith("/lists/"):
            return self._list_file(unquote(path.removeprefix("/lists/")))
        if m := IMAGE_RELAY.fullmatch(path):
            return self._relay_image(m)
        if m := RELAY.fullmatch(path):
            return self._relay(m, parsed.query)
        if m := ABS_RELAY.fullmatch(path):
            return self._relay_audiobookshelf(m)
        self._not_found()

    def _list_file(self, name: str):
        """An uploaded list of links, as it was uploaded, for "Visit source"."""
        url = linklists.PREFIX + name
        if not linklists.name_of(url) or url not in read_entries(FEEDS_FILE) or not list_file(url).exists():
            return self._not_found()
        body = list_file(url).read_bytes()
        self._send(200, body, "application/xml" if linklists.is_feed(body[:1000].decode("utf-8", "replace"))
                   else "text/plain; charset=utf-8")

    def _upload_list(self, query: dict):
        """POST /api/lists?name=<file name>, with the file as the body (see upload_list)."""
        length = int(self.headers.get("Content-Length") or 0)
        if length > linklists.MAX_BYTES:
            return self._json({"ok": False, "error": f"The file is too big: at most {linklists.MAX_BYTES // 1_000_000} MB."}, 413)
        error, url = upload_list(query.get("name", [""])[0], self.rfile.read(length))
        self._json({"ok": not error, "error": error, "url": url, "subscriptions": subscription_status(),
                    "folders": read_folders()[0], "paused": paused_now()}, 400 if error else 200)

    def _page(self, name: str):
        body = (ROOT / name).read_bytes()
        if name.endswith(".html"):
            body = body.replace(b"{{VERSION}}", version_label().encode("ascii"))
        self._send(200, body, CONTENT_TYPES[Path(name).suffix])

    def _feed(self, path: str, query: dict):
        """/api/feed, or with url, /api/post (a post's page) or /api/subscription (one subscription, with
        its next up and the posts missing details; view=next-up for its next up only)."""
        ranker = query.get("ranker", [self.server.ranker])[0]
        if ranker not in ranking.RANKERS:
            return self._json({"error": f"unknown ranker; available: {sorted(ranking.RANKERS)}"}, 400)
        terms = None
        if "terms" in query:  # unsaved terms, to preview them while you move a slider
            try:
                terms = ranking.check_terms(json.loads(query["terms"][0]))
            except (ValueError, TypeError) as e:
                return self._json({"error": f"terms: {e}"}, 400)
        options = {"enrich": query.get("enrich") == ["1"], "search": query.get("q", [""])[0],
                   "choice": query_choice(query)}
        if path != "/api/feed":
            url = query.get("url", [""])[0]
            if not url:
                return self._json({"error": "url is required"}, 400)
            options["post_url" if path == "/api/post" else "subscription_url"] = url
        result = feed(ranker, query_limit(query), terms, **options)
        if "error" in result:
            return self._json(result, 404)
        if path == "/api/subscription":
            result["subscription"] = next((s for s in subscription_status() if s["url"] == url), None)
            result["folders"] = read_folders()[0]
            result["series"] = series_summary(url)
            if query.get("view") == ["next-up"]:
                result["items"] = result.get("next_up", [])
                result["total"] = len(result["items"])
        self._feed_json(result)

    def _stream(self, r, headers: tuple[str, ...], extra: dict | None = None):
        """Pass on an upstream response's status, the named headers and its body."""
        self.send_response(r.status)
        for name in headers:
            if r.headers.get(name):
                self.send_header(name, r.headers[name])
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        try:
            while chunk := r.read(256 * 1024):
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):  # the player stopped or seeked elsewhere
            pass

    def _open_jellyfin(self, server: str, login: dict, path: str, headers: dict):
        """The Jellyfin response, or None after sending the error."""
        try:
            return jellyfin.stream(server, login, path, headers)
        except urllib.error.HTTPError as e:
            self._send(e.code, f"HTTP {e.code} from Jellyfin".encode(), "text/plain")
        except (OSError, feeds.FeedError) as e:
            self._send(502, f"couldn't reach Jellyfin: {e}".encode(), "text/plain")
        return None

    def _relay(self, m, query: str):
        """Pass on a Jellyfin video, playlist or segment, with byte ranges so the player can seek."""
        target = jellyfin_relay_target(m.group(1), m.group(3))
        if target is None:
            return self._not_found()
        server, login = target
        headers = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        r = self._open_jellyfin(server, login, m.group(2) + (f"?{jellyfin.without_token(query)}" if query else ""), headers)
        if r is None:
            return
        with r:
            if m.group(2).endswith(".m3u8"):  # playlists name the next files with the token in them
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                return self._send(200, jellyfin.without_token(r.read(jellyfin.MAX_BYTES).decode()).encode(), ctype)
            self._stream(r, ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"))

    def _relay_audiobookshelf(self, m):
        """Pass on a book's audio file, with byte ranges so the player can seek, or its cover."""
        target = audiobookshelf_relay_target(*m.groups())
        if target is None:
            return self._not_found()
        server, login, path = target
        headers = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        try:
            r = audiobookshelf.stream(server, login, path, headers)
        except urllib.error.HTTPError as e:
            return self._send(e.code, f"HTTP {e.code} from Audiobookshelf".encode(), "text/plain")
        except (OSError, feeds.FeedError) as e:
            return self._send(502, f"couldn't reach Audiobookshelf: {e}".encode(), "text/plain")
        with r:
            self._stream(r, ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"))

    def _relay_image(self, m):
        """Serve a Jellyfin preview through this origin to avoid browser mixed content blocking."""
        result = jellyfin_image_target(m.group(1), m.group(2))
        if result is None:
            return self._not_found()
        (server, login), path = result
        r = self._open_jellyfin(server, login, path, {})
        if r is None:
            return
        with r:
            self._stream(r, ("Content-Length",), {"Content-Type": r.headers.get("Content-Type", "application/octet-stream"),
                                                  "Cache-Control": "no-store"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/lists":  # a file, not JSON
            return self._upload_list(parse_qs(parsed.query))
        length = min(int(self.headers.get("Content-Length") or 0), 10_000)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "invalid json"}, 400)
        action = POST_APIS.get(urlparse(self.path).path)
        if action is None or not isinstance(body, dict):
            return self._json({"error": "not found" if action is None else "expected a json object"},
                              404 if action is None else 400)
        self._json(*action(body))

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")


# The JSON API: each takes the query (GET) or body (POST) and returns (response, status code).
def ok(done: bool, failed: int = 404, **extra) -> tuple[dict, int]:
    return {"ok": done, **extra}, 200 if done else failed


def with_status(done: bool) -> tuple[dict, int]:
    return ok(done, subscriptions=subscription_status(), folders=read_folders()[0], paused=paused_now())


def folder_result(error: str | None) -> tuple[dict, int]:
    return {"ok": not error, "error": error, "subscriptions": subscription_status(),
            "folders": read_folders()[0], "paused": paused_now()}, 400 if error else 200


def folders_api(body):
    """{"add": name}, {"rename": name, "to": new name} or {"remove": name}."""
    if "add" in body:
        return folder_result(add_folder(str(body["add"])))
    if "rename" in body:
        return folder_result(rename_folder(str(body["rename"]), str(body.get("to", ""))))
    if "remove" in body:
        return folder_result(remove_folder(str(body["remove"])))
    return folder_result("expected add, rename or remove")


def subscription_folder_api(body):
    """{"url": subscription, "folder": name, or "" or null for none}."""
    folder = body.get("folder")
    return folder_result(set_subscription_folder(str(body.get("url", "")), str(folder) if folder else None))


def subscribe_api(body):
    error = subscribe(str(body.get("url", "")))
    return ok(not error, 400, error=error)


def tag_posts_api(body):
    """{"url": subscription, "tag": one of ranking.TAGS, "field", "op", "value"} (see tag_rule)."""
    rule = tag_rule(body)
    if isinstance(rule, str):
        return {"error": rule}, 400
    color = body.get("tag")
    if color not in ranking.TAGS:
        return {"error": f"tag must be one of {', '.join(ranking.TAGS)}"}, 400
    tagged = tag_matching(str(body.get("url", "")), rule, color)
    return ok(tagged is not None, marked=None if tagged is None else len(tagged), tagged=tagged,
              subscriptions=subscription_status())


def untag_posts_api(body):
    """{"url": subscription, "tag": one of ranking.TAGS, "posts": [post, ...]}: undo tag_posts_api with
    the posts it tagged (see untag_posts)."""
    color, posts = body.get("tag"), body.get("posts")
    if color not in ranking.TAGS:
        return {"error": f"tag must be one of {', '.join(ranking.TAGS)}"}, 400
    if not isinstance(posts, list) or not all(isinstance(p, str) for p in posts):
        return {"error": "posts must be a list of addresses"}, 400
    untagged = untag_posts(str(body.get("url", "")), posts, color)
    return ok(untagged is not None, untagged=untagged, subscriptions=subscription_status())


def query_choice(query: dict) -> tuple[str, float] | None:
    """The mode a page chose, from chosen and since in its query (see mode_choice)."""
    return mode_choice(query.get("chosen", [None])[0], query.get("since", [None])[0])


def body_choice(body: dict) -> tuple[str, float] | None:
    """The mode a page chose, from chosen and since in its request's body (see mode_choice)."""
    return mode_choice(body.get("chosen"), body.get("since"))


def settings_api(body):
    """{"terms": the mode's settings, "mode": name}, with the page's choice (see body_choice)."""
    mode = body.get("mode")
    error = save_settings(body.get("terms"), mode if isinstance(mode, str) else None)
    return {"ok": not error, "error": error, **settings(body_choice(body))}, 400 if error else 200


def modes_api(body):
    """{"add": name, "copy_from": mode}, {"remove": name}, {"when": {situation: bool}, "mode": name}
    (see set_mode_when) or {"move": name, "to": position} (see move_mode), with the page's choice (see
    body_choice). The page that adds a mode chooses it, from now."""
    choice = body_choice(body)
    if "add" in body:
        copy_from = body.get("copy_from")
        error = add_mode(body["add"], copy_from if isinstance(copy_from, str) else None)
        if not error:
            choice = mode_choice(body["add"].strip(), None)
    elif "remove" in body:
        error = remove_mode(body["remove"])
    elif "when" in body:
        error = set_mode_when(body.get("mode"), body["when"])
    elif "move" in body:
        error = move_mode(body["move"], body.get("to"))
    else:
        error = "expected add, remove, when or move"
    return {"ok": not error, "error": error, **settings(choice)}, 400 if error else 200


def refresh_api(body):
    for u in read_entries():
        schedule(u, force=True)
    for u in read_entries(FEEDS_FILE):
        schedule_subscription(u, force=True)
    return {"ok": True}, 200


def jellyfin_play_api(query):
    result = jellyfin_play(query.get("url", [""])[0])
    return result, 400 if "error" in result else 200


FEED_APIS = ("/api/feed", "/api/post", "/api/subscription")
GET_APIS = {
    "/api/subscriptions": lambda query: ({"subscriptions": subscription_status(), "folders": read_folders()[0],
                                          "interval_minutes": feed_interval / 60, "paused": paused_now()}, 200),
    "/api/settings": lambda query: (settings(query_choice(query)), 200),
    "/api/jellyfin/play": jellyfin_play_api,
}
POST_APIS = {
    "/api/links": lambda body: ok(add_link(str(body.get("url", ""))), 400),
    "/api/subscriptions": subscribe_api,
    "/api/subscriptions/folder": subscription_folder_api,
    "/api/folders": folders_api,
    "/api/subscriptions/remove": lambda body: with_status(unsubscribe(str(body.get("url", "")))),
    "/api/subscriptions/check": lambda body: with_status(check_subscription(str(body.get("url", "")))),
    "/api/subscriptions/full-refresh": lambda body: with_status(start_full_refresh(str(body.get("url", "")))),
    "/api/subscriptions/full-refresh/cancel": lambda body: with_status(cancel_full_refresh(str(body.get("url", "")))),
    "/api/subscriptions/tag": tag_posts_api,
    "/api/subscriptions/untag": untag_posts_api,
    "/api/viewed": lambda body: ok(set_viewed(str(body.get("url", "")))),
    "/api/not-next-up": lambda body: ok(set_not_next_up(str(body.get("url", "")))),
    "/api/color": lambda body: ok(set_color(str(body.get("url", "")), str(body.get("color", "")))),
    "/api/settings": settings_api,
    "/api/modes": modes_api,
    "/api/refresh": refresh_api,
    "/api/daily-limit/allow": lambda body: ok(allow_paused(), 409),
}


def lan_addresses() -> list[str]:
    import socket

    addrs = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packets sent; just picks the outbound interface
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(addrs) or ["<this-machine-ip>"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="0.0.0.0", help="bind address (default: all interfaces)")
    ap.add_argument("--port", type=int, default=80, help="default 80; ports below 1024 need extra permission")
    ap.add_argument("--ranker", default=ranking.DEFAULT, choices=sorted(ranking.RANKERS))
    ap.add_argument("--feed-interval", type=float, default=30, help="minutes between subscription checks")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR,
                    help="where links.txt, feeds.txt and the caches are kept (default: ./data)")
    args = ap.parse_args()

    global feed_interval
    feed_interval = max(args.feed_interval, 1) * 60
    set_data_dir(args.data_dir.resolve())
    cache.update(load_json(CACHE_FILE))
    daily_limit.update(load_json(LIMIT_FILE))
    subscriptions.update(load_json(FEED_CACHE_FILE))
    migrated_credentials = migrate_caldav_url_credentials()
    if migrated_credentials:
        print(f"Moved credentials out of {FEEDS_FILE} for {migrated_credentials} CalDAV subscription(s).")
    if migrate_calendar_events() | migrate_jellyfin_images() | migrate_playlist_titles() | migrate_summary_lengths() | migrate_first_seen():
        save_json(FEED_CACHE_FILE, subscriptions, affects_feed=False)
    load_state()
    load_settings()
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except PermissionError:
        raise SystemExit(
            f"Not allowed to use port {args.port}: ports below 1024 need root or CAP_NET_BIND_SERVICE "
            f"(the systemd service grants this). For development, use e.g. --port 8090."
        )
    except OSError as e:
        raise SystemExit(f"Can't use port {args.port}: {e.strerror}. Choose another with --port.")
    server.ranker = args.ranker
    feed(args.ranker)  # warm the caches in the background
    if outdated := reread_outdated_calendars():
        print(f"Reading {outdated} calendar(s) again with the current parser.")
    threading.Thread(target=poll_subscriptions, daemon=True).start()

    suffix = "" if args.port == 80 else f":{args.port}"
    print(f"Content feed using data in {LINKS_FILE.parent}, serving on:")
    print(f"  http://localhost{suffix}")
    for ip in lan_addresses():
        print(f"  http://{ip}{suffix}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
