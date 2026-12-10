"""
HTTP transport seam for the Wizz Air API.

The transport owns: the httpx client, the retry policy, the User-Agent rotation,
the two-step session handshake against wizzair.com, the rotating
``X-RequestVerificationToken`` header, and API-version discovery. The rest of the
SDK (``WizzAir`` / ``AsyncWizzAir`` and ``flywizz.wire``) talks to the transport in
terms of "give me parsed JSON for this path" and nothing else.

Two adapters ship: ``WizzairTransport`` (sync) and ``AsyncWizzairTransport``
(async). Each has its own TTL cache wrapper -- ``CachingTransport`` and
``AsyncCachingTransport`` -- for endpoints that change rarely (notably
``asset/map``). The wrappers are not interchangeable: a cache that stored
un-awaited coroutines would hand the same one out twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import random
import re
import threading
import time
from typing import Any, Dict, Optional, Protocol, Tuple

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

logger = logging.getLogger("Flywizz")


class WizzairException(Exception):
    """Raised when the transport cannot satisfy a request."""

    def __init__(self, message: str):
        super().__init__(f"Wizz Air API: {message}")


class BotGateError(WizzairException):
    """Raised when Kasada refuses the request (HTTP 429, empty body).

    Retrying does not help. ``search/search``, ``booking/seatmap``,
    ``booking/ancillaries`` and ``booking/passengers`` sit behind the gate; the
    rest of the API does not. Pass ``kasada_headers`` to the transport if you
    already have a live browser session to borrow tokens from.
    """

    def __init__(self, path: str):
        super().__init__(
            f"{path} is behind the Kasada bot gate (429). "
            f"Use an un-gated endpoint, or supply kasada_headers=..."
        )


class ValidationError(WizzairException):
    """The endpoint answered 400 with a list of business validation codes."""

    def __init__(self, path: str, codes: list[str]):
        self.codes = codes
        super().__init__(f"{path} rejected the request: {', '.join(codes)}")


_USER_AGENTS = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:129.0) Gecko/20100101 Firefox/129.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:129.0) Gecko/20100101 Firefox/129.0",
)

HOMEPAGE_URL = "https://www.wizzair.com/en-gb"
API_HOST = "https://be.wizzair.com"
DEFAULT_API_VERSION = "29.14.0"
TOKEN_COOKIE = "RequestVerificationToken"
TOKEN_HEADER = "X-RequestVerificationToken"

# The SPA embeds its API base as apiUrl:"https://be.wizzair.com/29.14.0/Api".
_VERSION_RE = re.compile(r"be\.wizzair\.com/(\d+\.\d+\.\d+)/Api")


def _default_headers() -> Dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-GB,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": "https://www.wizzair.com",
        "Referer": HOMEPAGE_URL,
        "User-Agent": random.choice(_USER_AGENTS),
    }


def _is_transient(exc: BaseException) -> bool:
    """Retry only on network issues or 5xx. Never on 429: that is the bot gate."""
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return 500 <= exc.response.status_code < 600
    return False


def _scrape_version(html: str) -> Optional[str]:
    match = _VERSION_RE.search(html)
    return match.group(1) if match else None


def _raise_for_retryable_status(path: str, response: httpx.Response) -> None:
    """Raise ``httpx.HTTPStatusError`` for 5xx so tenacity retries it.

    ``_interpret`` handles JSON errors and the bot gate; a 5xx from a
    proxy or an upstream hiccup is transient and must be retried *before*
    the body is parsed (which is usually not JSON at all).
    """
    if 500 <= response.status_code < 600:
        raise httpx.HTTPStatusError(
            f"{path} answered {response.status_code}",
            request=response.request,
            response=response,
        )


def _interpret(path: str, response: httpx.Response) -> Dict[str, Any]:
    """Turn a raw response into parsed JSON, or the right exception."""
    if response.status_code == 429:
        raise BotGateError(path)
    try:
        data = response.json()
    except ValueError as exc:
        raise WizzairException(f"non-JSON response from {path}: {exc}") from exc
    if response.status_code == 400:
        codes = data.get("validationCodes")
        if codes:
            raise ValidationError(path, codes)
        if data.get("handlerError") == "InvalidProtocol":
            raise WizzairException(
                f"{path} answered InvalidProtocol: the verification token is stale "
                f"or the request body failed model binding"
            )
    if response.status_code >= 400:
        raise WizzairException(f"{path} answered {response.status_code}: {data}")
    return data


class Transport(Protocol):
    """Sync transport interface."""

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """GET ``path`` relative to the API base and parse the JSON."""

    def post_json(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """POST ``body`` to ``path`` relative to the API base and parse the JSON."""

    def close(self) -> None:
        """Release any underlying resources (HTTP client, etc.)."""


class AsyncTransport(Protocol):
    """Async transport interface."""

    async def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """GET ``path`` relative to the API base and parse the JSON."""

    async def post_json(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """POST ``body`` to ``path`` relative to the API base and parse the JSON."""

    async def aclose(self) -> None:
        """Release any underlying resources (HTTP client, etc.)."""


class WizzairTransport:
    """Live sync HTTP transport against be.wizzair.com.

    :param client: inject your own ``httpx.Client``.
    :param api_version: pin the version segment instead of scraping the SPA.
    :param kasada_headers: ``x-kpsdk-*`` headers copied from a live browser
        session. Without them the four gated endpoints answer 429.
    """

    def __init__(
        self,
        client: Optional[httpx.Client] = None,
        api_version: Optional[str] = None,
        kasada_headers: Optional[Dict[str, str]] = None,
    ):
        self.client = client or httpx.Client(
            headers=_default_headers(), follow_redirects=True, timeout=30.0
        )
        self.api_version = api_version
        self.kasada_headers = dict(kasada_headers or {})
        self._session_ready = False
        self._session_lock = threading.Lock()

    @property
    def base(self) -> str:
        return f"{API_HOST}/{self.api_version or DEFAULT_API_VERSION}/Api"

    def close(self) -> None:
        # Best-effort cleanup: a double-close or already-broken client
        # shouldn't bubble out of __exit__/finally callers.
        with contextlib.suppress(Exception):
            self.client.close()

    def __enter__(self) -> "WizzairTransport":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_session(self) -> None:
        """Warm cookies, discover the API version, mint a verification token.

        The flag is set only after the warm-up finishes, and the whole
        sequence is under a lock, so concurrent callers cannot observe a
        half-warmed transport.
        """
        if self._session_ready:
            return
        with self._session_lock:
            if self._session_ready:
                return
            try:
                home = self.client.get(HOMEPAGE_URL)
                if self.api_version is None:
                    self.api_version = _scrape_version(home.text) or DEFAULT_API_VERSION
            except httpx.HTTPError:
                logger.warning("Could not warm session from %s", HOMEPAGE_URL)
                self.api_version = self.api_version or DEFAULT_API_VERSION
            try:
                self.client.get(f"{self.base}/userSession/new")
            except httpx.HTTPError:
                logger.warning("Could not mint a verification token")
            self._session_ready = True

    def _auth_headers(self) -> Dict[str, str]:
        # The token rotates: read it fresh from the jar on every request.
        headers = dict(self.kasada_headers)
        token = self.client.cookies.get(TOKEN_COOKIE)
        if token:
            headers[TOKEN_HEADER] = token
        return headers

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(),
        retry=retry_if_exception(_is_transient),
        reraise=True,
    )
    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        response = self.client.request(
            method,
            f"{self.base}/{path}",
            params=params,
            json=body,
            headers=self._auth_headers(),
        )
        _raise_for_retryable_status(path, response)
        return response

    def _call(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self._ensure_session()
        try:
            response = self._request(method, path, params, body)
        except httpx.HTTPError as exc:
            raise WizzairException(f"request to {path} failed: {exc}") from exc
        try:
            return _interpret(path, response)
        except WizzairException:
            raise
        except Exception as exc:
            raise WizzairException(f"unexpected response from {path}: {exc}") from exc

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._call("GET", path, params=params)

    def post_json(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._call("POST", path, body=body or {})


class AsyncWizzairTransport:
    """Live async HTTP transport against be.wizzair.com."""

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        api_version: Optional[str] = None,
        kasada_headers: Optional[Dict[str, str]] = None,
    ):
        self.client = client or httpx.AsyncClient(
            headers=_default_headers(), follow_redirects=True, timeout=30.0
        )
        self.api_version = api_version
        self.kasada_headers = dict(kasada_headers or {})
        self._session_ready = False
        self._session_lock = asyncio.Lock()

    @property
    def base(self) -> str:
        return f"{API_HOST}/{self.api_version or DEFAULT_API_VERSION}/Api"

    async def aclose(self) -> None:
        with contextlib.suppress(Exception):
            await self.client.aclose()

    async def __aenter__(self) -> "AsyncWizzairTransport":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def _ensure_session(self) -> None:
        """Warm cookies, discover the API version, mint a verification token.

        ``_session_ready`` is set only after the warm-up completes. The
        original set it first, so concurrent ``get_flight_dates_multi``
        batches raced past the warm-up and sent requests with no API
        version or verification token.
        """
        if self._session_ready:
            return
        async with self._session_lock:
            if self._session_ready:
                return
            try:
                home = await self.client.get(HOMEPAGE_URL)
                if self.api_version is None:
                    self.api_version = _scrape_version(home.text) or DEFAULT_API_VERSION
            except httpx.HTTPError:
                logger.warning("Could not warm session from %s", HOMEPAGE_URL)
                self.api_version = self.api_version or DEFAULT_API_VERSION
            try:
                await self.client.get(f"{self.base}/userSession/new")
            except httpx.HTTPError:
                logger.warning("Could not mint a verification token")
            self._session_ready = True

    def _auth_headers(self) -> Dict[str, str]:
        headers = dict(self.kasada_headers)
        token = self.client.cookies.get(TOKEN_COOKIE)
        if token:
            headers[TOKEN_HEADER] = token
        return headers

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(),
        retry=retry_if_exception(_is_transient),
        reraise=True,
    )
    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        response = await self.client.request(
            method,
            f"{self.base}/{path}",
            params=params,
            json=body,
            headers=self._auth_headers(),
        )
        _raise_for_retryable_status(path, response)
        return response

    async def _call(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        await self._ensure_session()
        try:
            response = await self._request(method, path, params, body)
        except httpx.HTTPError as exc:
            raise WizzairException(f"request to {path} failed: {exc}") from exc
        try:
            return _interpret(path, response)
        except WizzairException:
            raise
        except Exception as exc:
            raise WizzairException(f"unexpected response from {path}: {exc}") from exc

    async def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return await self._call("GET", path, params=params)

    async def post_json(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return await self._call("POST", path, body=body or {})


def _is_async_transport(inner: Any) -> bool:
    """True when ``inner.get_json`` is a coroutine function."""
    return inspect.iscoroutinefunction(getattr(inner, "get_json", None))


class _ResponseCache:
    """The TTL bookkeeping shared by the sync and async cache wrappers."""

    def __init__(self, ttl: float, max_entries: int):
        self.ttl = ttl
        self.max_entries = max_entries
        self._store: Dict[
            Tuple[str, Tuple[Tuple[str, str], ...]], Tuple[float, Dict[str, Any]]
        ] = {}

    @staticmethod
    def key(
        path: str, params: Optional[Dict[str, Any]]
    ) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
        items = tuple(sorted((str(k), str(v)) for k, v in (params or {}).items()))
        return (path, items)

    def get(self, key) -> Optional[Dict[str, Any]]:
        cached = self._store.get(key)
        if cached is None or (time.monotonic() - cached[0]) >= self.ttl:
            return None
        return cached[1]

    def put(self, key, data: Dict[str, Any]) -> None:
        self._store[key] = (time.monotonic(), data)
        if len(self._store) <= self.max_entries:
            return
        for stale, _ in sorted(self._store.items(), key=lambda kv: kv[1][0])[
            : len(self._store) - self.max_entries
        ]:
            self._store.pop(stale, None)

    def clear(self) -> None:
        self._store.clear()


class CachingTransport:
    """TTL-cache wrapper over a sync :class:`Transport`.

    Caches ``get_json`` results keyed by (path, frozen-params). ``post_json`` is
    never cached: every POST endpoint on this API is either price-sensitive or a
    mutation. Use this for ``asset/map`` and the other rarely-changing reads.

    Sync only. Wrapping an async transport would cache the *coroutine* rather
    than its result and hand the same one out on the second call, so that is
    rejected at construction; use :class:`AsyncCachingTransport` instead.

    :param inner: the transport to wrap.
    :param ttl: cache lifetime in seconds. Default 1h.
    :param max_entries: drop oldest entries beyond this; keeps memory bounded.
    :raises TypeError: if ``inner`` is an async transport.
    """

    def __init__(self, inner: Transport, ttl: float = 3600.0, max_entries: int = 256):
        if _is_async_transport(inner):
            raise TypeError(
                f"{type(inner).__name__} is async; wrap it in AsyncCachingTransport"
            )
        self.inner = inner
        self._cache = _ResponseCache(ttl, max_entries)

    @property
    def ttl(self) -> float:
        return self._cache.ttl

    @property
    def max_entries(self) -> int:
        return self._cache.max_entries

    def invalidate(self) -> None:
        """Drop every cached entry."""
        self._cache.clear()

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        key = self._cache.key(path, params)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        data = self.inner.get_json(path, params)
        self._cache.put(key, data)
        return data

    def post_json(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.inner.post_json(path, body)

    def close(self) -> None:
        self.inner.close()


class AsyncCachingTransport:
    """TTL-cache wrapper over an :class:`AsyncTransport`.

    The async twin of :class:`CachingTransport`, with the same policy: cache
    ``get_json`` by (path, frozen-params), never cache ``post_json``. It awaits
    the inner call before storing, so the cache holds results and not spent
    coroutines.

    :raises TypeError: if ``inner`` is a sync transport.
    """

    def __init__(
        self, inner: "AsyncTransport", ttl: float = 3600.0, max_entries: int = 256
    ):
        if not _is_async_transport(inner):
            raise TypeError(
                f"{type(inner).__name__} is sync; wrap it in CachingTransport"
            )
        self.inner = inner
        self._cache = _ResponseCache(ttl, max_entries)

    @property
    def ttl(self) -> float:
        return self._cache.ttl

    @property
    def max_entries(self) -> int:
        return self._cache.max_entries

    def invalidate(self) -> None:
        """Drop every cached entry."""
        self._cache.clear()

    async def get_json(
        self, path: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        key = self._cache.key(path, params)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        data = await self.inner.get_json(path, params)
        self._cache.put(key, data)
        return data

    async def post_json(
        self, path: str, body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        return await self.inner.post_json(path, body)

    async def aclose(self) -> None:
        await self.inner.aclose()
