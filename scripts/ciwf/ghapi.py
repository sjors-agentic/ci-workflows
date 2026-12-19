"""A small GitHub REST and GraphQL client for the release blocks (stdlib only).

Reads use three tries 10 s apart (design §6.11 V1); a read that still fails raises ApiError, which
the certifier turns into an `unresolved` verdict. Writes are tried once. The token comes from the
caller (GH_TOKEN for reads, the release App token for writes) and is never printed.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"


class ApiError(Exception):
    """A GitHub API call failed; `status` is the HTTP status, or 0 for a transport error."""

    def __init__(self, method: str, path: str, status: int, message: str) -> None:
        super().__init__(f"{method} {path}: {status} {message}".strip())
        self.method = method
        self.path = path
        self.status = status


class Api:
    """GitHub API access for one repository. `sleep` and `opener` are injectable for tests."""

    def __init__(
        self,
        token: str,
        repo: str,
        *,
        base: str = API,
        tries: int = 3,
        delay: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.token = token
        self.repo = repo
        self.base = base.rstrip("/")
        self.tries = tries
        self.delay = delay
        self.sleep = sleep
        self.opener = opener or urllib.request.urlopen

    # --- transport -------------------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        accept: str = "application/vnd.github+json",
        content_type: str = "application/json",
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "srobroek-ci-workflows"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self.opener(req, timeout=60) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                msg = json.loads(text).get("message", text)
            except ValueError:
                msg = text
            raise ApiError(method, _short(url), exc.code, str(msg)[:300]) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(method, _short(url), 0, str(exc)) from None

    def _url(self, path: str, params: dict[str, Any] | None = None) -> str:
        path = path.replace("{repo}", self.repo)
        url = path if path.startswith("http") else f"{self.base}{path}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url += ("&" if "?" in url else "?") + query
        return url

    def _read(self, method: str, url: str, accept: str = "application/vnd.github+json") -> tuple[dict[str, str], bytes]:
        last: ApiError | None = None
        for attempt in range(self.tries):
            try:
                _, headers, data = self._request(method, url, accept=accept)
                return headers, data
            except ApiError as exc:
                # 404 and 422 are answers, not transient failures.
                if exc.status in (404, 410, 422):
                    raise
                last = exc
                if attempt + 1 < self.tries:
                    self.sleep(self.delay)
        if last is None:
            raise ApiError(method, _short(url), 0, "no attempt was made")
        raise last

    # --- reads -----------------------------------------------------------------------------

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        _, data = self._read("GET", self._url(path, params))
        return _json(data, path)

    def get_or_none(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return self.get(path, params)
        except ApiError as exc:
            if exc.status == 404:
                return None
            raise

    def raw(self, path: str, params: dict[str, Any] | None = None, accept: str = "application/vnd.github.raw") -> bytes:
        _, data = self._read("GET", self._url(path, params), accept=accept)
        return data

    def paginate(self, path: str, params: dict[str, Any] | None = None, key: str | None = None) -> Iterator[Any]:
        """Every item of a list endpoint; `key` names the list inside an object response."""
        params = dict(params or {})
        params.setdefault("per_page", 100)
        url: str | None = self._url(path, params)
        while url:
            headers, data = self._read("GET", url)
            page: Any = _json(data, path) or []
            items = page.get(key, []) if key and isinstance(page, dict) else page
            yield from items
            url = _next_link(headers.get("Link") or headers.get("link") or "")

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        body = json.dumps({"query": query, "variables": variables}).encode()
        last: ApiError | None = None
        for attempt in range(self.tries):
            try:
                _, _, data = self._request("POST", f"{self.base}/graphql", body)
                out = _json(data, "/graphql") or {}
                if out.get("errors"):
                    raise ApiError("POST", "/graphql", 200, json.dumps(out["errors"])[:300])
                return out["data"]
            except ApiError as exc:
                last = exc
                if attempt + 1 < self.tries:
                    self.sleep(self.delay)
        if last is None:
            raise ApiError("POST", "/graphql", 0, "no attempt was made")
        raise last

    # --- writes ----------------------------------------------------------------------------

    def send(self, method: str, path: str, payload: Any = None) -> Any:
        body = json.dumps(payload).encode() if payload is not None else None
        _, _, data = self._request(method, self._url(path), body)
        return _json(data, path)

    def upload(self, url: str, data: bytes, content_type: str = "application/octet-stream") -> Any:
        _, _, out = self._request("POST", url, data, content_type=content_type)
        return _json(out, "upload")

    def download(self, path: str, accept: str = "application/octet-stream") -> bytes:
        """A binary that the API answers with a redirect (release assets, artifact zips). The
        redirect target is pre-signed, so it is fetched without the token."""
        url = self._url(path)
        last: ApiError | None = None
        for attempt in range(self.tries):
            try:
                headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "srobroek-ci-workflows"}
                if self.token:
                    headers["Authorization"] = f"Bearer {self.token}"
                opener = urllib.request.build_opener(_NoRedirect)
                try:
                    with opener.open(urllib.request.Request(url, headers=headers), timeout=120) as resp:
                        return resp.read()
                except urllib.error.HTTPError as exc:
                    if exc.code not in (301, 302, 303, 307, 308):
                        raise
                    location = exc.headers.get("Location", "")
                with self.opener(
                    urllib.request.Request(location, headers={"User-Agent": "srobroek-ci-workflows"}), timeout=120
                ) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                last = ApiError("GET", _short(url), exc.code, exc.reason or "")
                if exc.code in (404, 410):
                    raise last from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = ApiError("GET", _short(url), 0, str(exc))
            if attempt + 1 < self.tries:
                self.sleep(self.delay)
        if last is None:
            raise ApiError("GET", _short(url), 0, "no attempt was made")
        raise last


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json(data: bytes, what: str) -> Any:
    if not data:
        return None
    try:
        return json.loads(data)
    except ValueError as exc:
        raise ApiError("GET", what, 0, f"response is not JSON: {exc}") from None


def _next_link(link: str) -> str | None:
    for part in link.split(","):
        section = part.split(";")
        if len(section) >= 2 and 'rel="next"' in section[1]:
            return section[0].strip().strip("<>")
    return None


def _short(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")
