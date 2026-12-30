"""
Saved answers for the accuracy benchmark.

Every outside answer the pipeline needs (Google, the model, Apify, Wikipedia, profile
pages) goes through ``requests``. ``Answers`` sits at that one point: it replays a saved
answer when it has one, and either fetches and saves it, or reports it as missing.

No key, token or request header is ever saved.
"""
from __future__ import annotations

import base64
import collections
import io
import json
import lzma
import re
import threading
import zlib
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

_SECRET_PARAMS = {"token", "key", "api_key", "apikey", "timeout"}
_KEEP_HEADERS = ("content-type", "location")
GOOGLE = "google.serper.dev"
MODEL = ("api.openai.com", "api.anthropic.com")


def answer_key(method: str, url: str, params=None, body=None, user_agent: str = "") -> str:
    """What was asked, without credentials. Two user agents can get two answers."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if params:
        query += [(str(k), str(v)) for k, v in dict(params).items()]
    query = sorted((k, v) for k, v in query if k.lower() not in _SECRET_PARAMS)
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    payload = json.dumps(body, sort_keys=True, ensure_ascii=False) if body is not None else ""
    agent = "crawler" if "facebookexternalhit" in user_agent else ""
    return "\n".join((method.upper(), clean, agent, payload))


class MissingAnswer(requests.ConnectionError):
    """Replay was asked something that was never saved."""


class Answers:
    def __init__(self, path: Path, *, fetch: bool = False, fresh: bool = False,
                 max_google: int = 0):
        self.path, self.fetch, self.fresh = Path(path), fetch, fresh
        self.max_google = max_google
        self._data: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._live = requests.sessions.Session.request
        self.used, self.missing, self.fetched = set(), set(), set()
        self.calls: collections.Counter = collections.Counter()
        if self.path.exists():
            with lzma.open(self.path, "rt", encoding="utf-8") as f:
                for line in f:
                    row = json.loads(line)
                    self._data[row.pop("ask")] = row

    # ── one answer ────────────────────────────────────────────────────────────
    @staticmethod
    def _pack(resp: requests.Response) -> dict:
        body = resp.content or b""
        row = {"status": resp.status_code, "url": _without_secrets(resp.url),
               "headers": {k: v for k, v in resp.headers.items() if k.lower() in _KEEP_HEADERS},
               "encoding": resp.encoding}
        try:
            text = body.decode("utf-8")
            host = urlsplit(resp.url or "").netloc
            row["text"] = _reduce(text) if host.endswith(_BIG_PAGES) else text
            if row["text"] != text:
                row["size"] = len(body)
        except UnicodeDecodeError:
            row["b64"] = base64.b64encode(zlib.compress(body)).decode()
        return row

    @staticmethod
    def _unpack(row: dict) -> requests.Response:
        if "error" in row:
            raise requests.ConnectionError(row["error"])
        body = (zlib.decompress(base64.b64decode(row["b64"])) if "b64" in row
                else row["text"].encode("utf-8"))
        # The tool's page-size limit must see the size the site really sent.
        body += b" " * (row.get("size", 0) - len(body))
        resp = requests.Response()
        resp.status_code, resp.url, resp.encoding = row["status"], row["url"], row["encoding"]
        resp.headers.update(row["headers"])
        resp.raw, resp._content = io.BytesIO(body), body
        return resp

    # ── the replacement for requests' Session.request ─────────────────────────
    def install(self) -> None:
        answers = self

        def request(session, method, url, **kw):
            agent = str((kw.get("headers") or {}).get("User-Agent") or "")
            ask = answer_key(method, url, kw.get("params"), kw.get("json"), agent)
            host = urlsplit(url).netloc
            with answers._lock:
                saved = answers._data.get(ask)
                answers.used.add(ask)
            # A fresh run still reuses Google and anything fetched a moment ago.
            again = answers.fresh and host != GOOGLE and ask not in answers.fetched
            if saved is not None and not again:
                return answers._unpack(saved)
            with answers._lock:
                spent = host == GOOGLE and answers.calls[GOOGLE] >= answers.max_google
                if not answers.fetch or spent:
                    answers.missing.add(ask)
                    raise MissingAnswer("no saved answer")
                answers.calls[host] += 1
            try:
                resp = answers._live(session, method, url, **kw)
                row = answers._pack(resp)
            except requests.RequestException as exc:
                row = {"error": exc.__class__.__name__}
            with answers._lock:
                # A failure is saved only if nothing better is known, and is asked again
                # by the tool's own retries.
                if _is_answer(row) or ask not in answers._data:
                    answers._data[ask] = row
                if _is_answer(row):
                    answers.fetched.add(ask)
            if "error" in row:
                raise requests.ConnectionError(row["error"])
            return resp

        requests.sessions.Session.request = request

    def add(self, ask: str, row: dict) -> None:
        self._data.setdefault(ask, row)

    def save(self, *, drop_unused: bool = False) -> int:
        rows = {k: v for k, v in self._data.items() if not drop_unused or k in self.used}
        tmp = self.path.with_suffix(".tmp")
        with lzma.open(tmp, "wt", encoding="utf-8", preset=6) as f:
            for ask in sorted(rows, key=lambda k: (k.split("\n", 2)[1], k)):
                f.write(json.dumps({"ask": ask, **rows[ask]}, ensure_ascii=False) + "\n")
        tmp.replace(self.path)
        return len(rows)


# YouTube, Facebook and Instagram pages are megabytes of player and layout code. Kept is
# what a reader of the page can use, in page order: tags, links and account flags.
_BIG_PAGES = ("youtube.com", "facebook.com", "instagram.com")
_KEEP_RE = re.compile(
    r"""<title\b.*?</title>|<(?:meta|link|a)\b[^>]*>|\btitle="[^"]{2,90}"|PagePlugin
    |"(?:is_private|isPrivate|is_verified|isVerified|verified)"\s*:\s*(?:true|false)
    |"(?:channelId|externalId)"\s*:\s*"UC[\w-]{22}"
    |"pageName"\s*:\s*"(?:[^"\\]|\\.)*"
    |this\ page\ isn.{1,8}t\ available|the\ link\ you\ followed\ may\ be\ broken|page\ not\ found
    |"?(?:https?:(?:\\?/){2}|www\.)[^\s"'<>]+"?
    |(?<![\w./@-])(?:instagram|facebook|youtube|tiktok|twitter|x)\.com/[^\s"'<>]+""",
    re.I | re.S | re.X)
_LAYOUT_RE = re.compile(r"(?:ytimg|ggpht|googlevideo|gstatic|fbcdn|cdninstagram|googleapis)\.", re.I)


def _reduce(html: str) -> str:
    kept = dict.fromkeys(m.group(0) for m in _KEEP_RE.finditer(html))
    return "\n".join(k for k in kept if k.startswith(("<meta", "<title")) or not _LAYOUT_RE.search(k))


def _is_answer(row: dict) -> bool:
    return "error" not in row and row["status"] not in (429, 500, 502, 503, 504)


def _without_secrets(url: str) -> str:
    parts = urlsplit(url or "")
    query = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() not in _SECRET_PARAMS]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
