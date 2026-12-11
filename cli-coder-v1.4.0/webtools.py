"""Web search and web fetch tools for CLI CODER.

``web_search`` mirrors Qwen Code's tool: a backend abstraction (DuckDuckGo,
Brave, Tavily, Exa, SearXNG or a generic JSON endpoint), per-session caps and
a single formatted result envelope so provider errors reach the model in a
consistent shape. ``web_fetch`` turns a URL into readable text with an SSRF
guard (private/loopback/link-local addresses are refused).

Everything is stdlib-only (urllib + html.parser). HTTP access goes through an
injectable ``http_get`` callable so tests never touch the network:

    http_get(url, headers, timeout, method="GET", body=None)
        -> (final_url, body_text, content_type) or plain body_text
"""
import html
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser

__all__ = [
    "DEFAULT_MAX_PER_SESSION",
    "MAX_ALLOWED_PER_SESSION",
    "WebToolsError",
    "WebSearchError",
    "WebFetchError",
    "SearchRequest",
    "SearchResultItem",
    "SearchResponse",
    "DuckDuckGoBackend",
    "BraveBackend",
    "TavilyBackend",
    "ExaBackend",
    "SearxngBackend",
    "CustomEndpointBackend",
    "resolve_max_per_session",
    "resolve_backend",
    "execute_search",
    "run_search",
    "format_search_results",
    "format_search_error",
    "validate_fetch_url",
    "html_to_text",
    "fetch_url",
]

DEFAULT_MAX_PER_SESSION = 200
MAX_ALLOWED_PER_SESSION = 10000
DEFAULT_NUM_RESULTS = 5
MAX_NUM_RESULTS = 10
DEFAULT_TIMEOUT_SECONDS = 20
DEFAULT_FETCH_MAX_CHARS = 20_000
BROWSER_USER_AGENT = "CLI-CODER/1.5 webtools"


class WebToolsError(Exception):
    """Base error for web tool failures."""


class WebSearchError(WebToolsError):
    def __init__(self, message, provider=""):
        super().__init__(message)
        self.provider = provider


class WebFetchError(WebToolsError):
    pass


def resolve_max_per_session(value) -> int:
    """Per-session search cap: default 200 unless *value* is a positive safe
    integer of at most 10000."""
    if isinstance(value, bool):
        return DEFAULT_MAX_PER_SESSION
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_PER_SESSION
    if number <= 0 or number > MAX_ALLOWED_PER_SESSION:
        return DEFAULT_MAX_PER_SESSION
    return number


def _clamp_num_results(value, default=DEFAULT_NUM_RESULTS) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(MAX_NUM_RESULTS, number))


def slice_at_char_boundary(text: str, limit: int) -> str:
    """Truncate to *limit* characters without leaving a lone high surrogate."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    while cut and 0xD800 <= ord(cut[-1]) <= 0xDBFF:
        cut = cut[:-1]
    return cut


_WHITESPACE_RE = re.compile(r"\s+")


def _fold(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", str(text or "")).strip()


# ─── Request / response shapes ────────────────────────────────

@dataclass
class SearchRequest:
    query: str
    num_results: int = DEFAULT_NUM_RESULTS
    include_domains: list = field(default_factory=list)
    exclude_domains: list = field(default_factory=list)
    search_depth: str = "basic"   # basic | advanced
    topic: str = ""               # general | news | finance
    time_range: str = ""          # day | week | month | year

    def __post_init__(self):
        self.query = str(self.query or "").strip()
        self.num_results = _clamp_num_results(self.num_results)
        self.include_domains = [str(d).strip() for d in (self.include_domains or []) if str(d).strip()]
        self.exclude_domains = [str(d).strip() for d in (self.exclude_domains or []) if str(d).strip()]
        self.search_depth = "advanced" if str(self.search_depth).lower() == "advanced" else "basic"
        self.topic = str(self.topic or "").strip().lower()
        self.time_range = str(self.time_range or "").strip().lower()


@dataclass
class SearchResultItem:
    title: str
    url: str
    snippet: str = ""
    published_date: str = ""
    score: float | None = None


@dataclass
class SearchResponse:
    query: str
    provider: str
    results: list = field(default_factory=list)


# ─── HTTP plumbing ────────────────────────────────────────────

def _default_http_get(url, headers=None, timeout=20, method="GET", body=None):
    """Real HTTP via urllib. Returns (final_url, text, content_type)."""
    final_headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "*/*"}
    final_headers.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        final_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=final_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            text = response.read().decode(charset, errors="replace")
            return response.geturl(), text, response.headers.get_content_type()
    except urllib.error.HTTPError as exc:
        raise WebSearchError(f"HTTP {exc.code} from the search provider") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WebSearchError(f"network error while contacting the search provider: {exc}") from exc


def _unpack_http_result(result, url: str):
    if isinstance(result, tuple) and len(result) >= 2:
        final_url = result[0] or url
        body = result[1] or ""
        content_type = result[2] if len(result) > 2 else ""
        return final_url, body, content_type
    return url, str(result or ""), ""


def _domain_allowed(url: str, include_domains, exclude_domains) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if exclude_domains and any(host == d.lower() or host.endswith("." + d.lower()) for d in exclude_domains):
        return False
    if include_domains and not any(host == d.lower() or host.endswith("." + d.lower()) for d in include_domains):
        return False
    return True


_TAG_RE = re.compile(r"<[^>]+>")


def _clean_html_text(fragment: str) -> str:
    return _fold(html.unescape(_TAG_RE.sub(" ", fragment or "")))


class _JsonBackend:
    """Base for JSON-API search backends; HTTP is injectable for tests."""

    name = "json"
    endpoint = ""

    def __init__(self, timeout=DEFAULT_TIMEOUT_SECONDS, http_get=None, api_key="", base_url=""):
        self.timeout = timeout
        self.http_get = http_get or _default_http_get
        self.api_key = api_key or ""
        if base_url:
            self.endpoint = base_url.rstrip("/")

    def _get_json(self, url, params=None, headers=None, method="GET", body=None):
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        result = self.http_get(url, headers or {}, self.timeout, method=method, body=body)
        _final, text, _ctype = _unpack_http_result(result, url)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise WebSearchError(f"invalid JSON from {self.name}: {exc}", provider=self.name) from exc

    def search(self, request: SearchRequest) -> SearchResponse:
        try:
            items = self._items(request)
        except WebSearchError as exc:
            if exc.provider:
                raise
            raise WebSearchError(str(exc), provider=self.name) from exc
        except Exception as exc:  # provider blew up in an unexpected way
            raise WebSearchError(f"{self.name} search failed: {exc}", provider=self.name) from exc
        results = [it for it in items if _domain_allowed(it.url, request.include_domains, request.exclude_domains)]
        return SearchResponse(query=request.query, provider=self.name, results=results)

    def _items(self, request: SearchRequest) -> list:
        raise NotImplementedError


class DuckDuckGoBackend:
    """Keyless fallback using the DuckDuckGo HTML endpoint."""

    name = "duckduckgo"
    endpoint = "https://html.duckduckgo.com/html/"

    def __init__(self, timeout=DEFAULT_TIMEOUT_SECONDS, http_get=None, **_ignored):
        self.timeout = timeout
        self.http_get = http_get or _default_http_get

    def search(self, request: SearchRequest) -> SearchResponse:
        params = {"q": request.query, "kl": "us-en"}
        url = self.endpoint + "?" + urllib.parse.urlencode(params)
        try:
            result = self.http_get(url, {"User-Agent": BROWSER_USER_AGENT}, self.timeout)
            _final, body, _ctype = _unpack_http_result(result, url)
        except WebSearchError as exc:
            if exc.provider:
                raise
            raise WebSearchError(str(exc), provider=self.name) from exc
        except Exception as exc:
            raise WebSearchError(f"duckduckgo search failed: {exc}", provider=self.name) from exc
        results = parse_duckduckgo_html(body, request.num_results)
        results = [r for r in results if _domain_allowed(r.url, request.include_domains, request.exclude_domains)]
        return SearchResponse(query=request.query, provider=self.name, results=results)


_RESULT_LINK_RE = re.compile(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_RESULT_SNIPPET_RE = re.compile(r'class="result__snippet"[^>]*>(.*?)</a>', re.DOTALL)


def parse_duckduckgo_html(body: str, limit: int) -> list:
    snippets = [_clean_html_text(m.group(1)) for m in _RESULT_SNIPPET_RE.finditer(body or "")]
    results = []
    for index, match in enumerate(_RESULT_LINK_RE.finditer(body or "")):
        href = html.unescape(match.group(1))
        title = _clean_html_text(match.group(2))
        url = href
        if "uddg=" in href:
            query = urllib.parse.urlsplit(href).query or href.split("?", 1)[-1]
            parsed = urllib.parse.parse_qs(query)
            if parsed.get("uddg"):
                url = parsed["uddg"][0]
        elif href.startswith("//"):
            url = "https:" + href
        snippet = snippets[index] if index < len(snippets) else ""
        domain_note = ""
        results.append(SearchResultItem(title=title or url, url=url, snippet=snippet or domain_note))
        if len(results) >= limit:
            break
    return results


class BraveBackend(_JsonBackend):
    name = "brave"
    endpoint = "https://api.search.brave.com/res/v1/web/search"

    def _items(self, request):
        data = self._get_json(
            self.endpoint,
            params={"q": request.query, "count": request.num_results},
            headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
        )
        web = data.get("web") if isinstance(data, dict) else None
        items = []
        for raw in (web or {}).get("results", []) if isinstance(web, dict) else []:
            items.append(SearchResultItem(
                title=_fold(raw.get("title", "")),
                url=str(raw.get("url", "")),
                snippet=_fold(raw.get("description", "")),
                published_date=_fold(raw.get("age", "")),
            ))
        return items


class TavilyBackend(_JsonBackend):
    name = "tavily"
    endpoint = "https://api.tavily.com/search"

    def _items(self, request):
        body = {
            "api_key": self.api_key,
            "query": request.query,
            "max_results": request.num_results,
            "include_domains": request.include_domains,
            "exclude_domains": request.exclude_domains,
            "search_depth": request.search_depth,
        }
        if request.topic:
            body["topic"] = request.topic
        if request.time_range:
            body["time_range"] = request.time_range
        data = self._get_json(self.endpoint, headers={"Accept": "application/json"}, method="POST", body=body)
        items = []
        for raw in data.get("results", []) if isinstance(data, dict) else []:
            items.append(SearchResultItem(
                title=_fold(raw.get("title", "")),
                url=str(raw.get("url", "")),
                snippet=_fold(raw.get("content", "")),
                published_date=_fold(raw.get("published_date", "")),
                score=raw.get("score") if isinstance(raw.get("score"), (int, float)) else None,
            ))
        return items


class ExaBackend(_JsonBackend):
    name = "exa"
    endpoint = "https://api.exa.ai/search"

    def _items(self, request):
        body = {
            "query": request.query,
            "numResults": request.num_results,
            "includeDomains": request.include_domains,
            "excludeDomains": request.exclude_domains,
            "type": "neural" if request.search_depth == "advanced" else "auto",
            "contents": {"text": {"maxCharacters": 800}},
        }
        data = self._get_json(
            self.endpoint,
            headers={"x-api-key": self.api_key, "Accept": "application/json"},
            method="POST", body=body,
        )
        items = []
        for raw in data.get("results", []) if isinstance(data, dict) else []:
            items.append(SearchResultItem(
                title=_fold(raw.get("title", "")),
                url=str(raw.get("url", "")),
                snippet=_fold(raw.get("text", "")),
                published_date=_fold(raw.get("publishedDate", "")),
            ))
        return items


class SearxngBackend(_JsonBackend):
    name = "searxng"

    def _items(self, request):
        url = self.endpoint.rstrip("/") + "/search"
        data = self._get_json(url, params={"q": request.query, "format": "json", "categories": "general"})
        items = []
        for raw in data.get("results", []) if isinstance(data, dict) else []:
            items.append(SearchResultItem(
                title=_fold(raw.get("title", "")),
                url=str(raw.get("url", "")),
                snippet=_fold(raw.get("content", "")),
                published_date=_fold(raw.get("publishedDate", "")),
            ))
        return items


class CustomEndpointBackend(_JsonBackend):
    """Any HTTP JSON endpoint: GET <endpoint>?q=...&count=... returning a list
    or {"results": [...]} with title/url/snippet-ish fields."""

    name = "custom"

    def _items(self, request):
        data = self._get_json(self.endpoint, params={"q": request.query, "count": request.num_results},
                              headers={"Accept": "application/json"})
        rows = data if isinstance(data, list) else (data.get("results", []) if isinstance(data, dict) else [])
        items = []
        for raw in rows or []:
            if not isinstance(raw, dict):
                continue
            items.append(SearchResultItem(
                title=_fold(raw.get("title") or raw.get("name", "")),
                url=str(raw.get("url") or raw.get("link", "")),
                snippet=_fold(raw.get("snippet") or raw.get("content") or raw.get("description") or raw.get("text", "")),
                published_date=_fold(raw.get("published_date") or raw.get("publishedDate") or raw.get("date", "")),
            ))
        return items


# ─── Backend resolution ───────────────────────────────────────

_BACKEND_KEY_ENVS = {
    "brave": "BRAVE_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "exa": "EXA_API_KEY",
}

_BACKEND_CLASSES = {
    "duckduckgo": DuckDuckGoBackend,
    "brave": BraveBackend,
    "tavily": TavilyBackend,
    "exa": ExaBackend,
    "searxng": SearxngBackend,
    "custom": CustomEndpointBackend,
}


def _settings_get(settings, key, default=None):
    if settings is None:
        return default
    try:
        value = settings.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def resolve_backend(settings=None, *, http_get=None, environ=None):
    """Pick a search backend from settings/env. ``auto`` prefers Tavily, then
    Exa, then Brave (when their keys are present), then a configured
    SearXNG/custom endpoint, and finally keyless DuckDuckGo."""
    import os

    env = os.environ if environ is None else environ
    timeout = _settings_get(settings, "webSearch.timeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(1, min(120, timeout))
    configured_key = str(_settings_get(settings, "webSearch.apiKey", "") or "")
    endpoint = str(
        _settings_get(settings, "webSearch.endpoint", "")
        or _settings_get(settings, "webSearch.baseUrl", "")
        or env.get("SEARXNG_URL", "")
        or env.get("CLI_CODER_SEARCH_ENDPOINT", "")
        or ""
    ).strip()
    name = str(_settings_get(settings, "webSearch.backend", "auto") or "auto").strip().lower()

    def build(backend_name):
        cls = _BACKEND_CLASSES[backend_name]
        key_env = _BACKEND_KEY_ENVS.get(backend_name, "")
        api_key = configured_key or (env.get(key_env, "") if key_env else "")
        if backend_name in _BACKEND_KEY_ENVS and not api_key:
            raise WebSearchError(
                f"the {backend_name} backend needs an API key - set webSearch.apiKey in settings "
                f"or the {key_env} environment variable",
                provider=backend_name,
            )
        if backend_name in ("searxng", "custom") and not endpoint:
            hint = "SEARXNG_URL" if backend_name == "searxng" else "webSearch.endpoint"
            raise WebSearchError(
                f"the {backend_name} backend needs an endpoint - set {hint} in settings",
                provider=backend_name,
            )
        return cls(timeout=timeout, http_get=http_get, api_key=api_key, base_url=endpoint)

    if name == "auto":
        for candidate in ("tavily", "exa", "brave"):
            if configured_key or env.get(_BACKEND_KEY_ENVS[candidate]):
                return build(candidate)
        if endpoint:
            return build("searxng")
        return build("duckduckgo")
    if name not in _BACKEND_CLASSES:
        raise WebSearchError(
            f"unknown webSearch.backend {name!r} - choose one of: auto, "
            + ", ".join(sorted(_BACKEND_CLASSES))
        )
    return build(name)


# ─── Formatting (one envelope for every backend) ──────────────

def format_search_results(response: SearchResponse, max_chars: int = 8000) -> str:
    seen = set()
    unique = []
    for item in response.results or []:
        if item.url in seen:
            continue
        seen.add(item.url)
        unique.append(item)
    if not unique:
        return (
            f'No results found for "{response.query}".\n'
            "Try different wording, or use web_fetch on a known source directly."
        )
    lines = [
        f'Search results for "{response.query}" ({len(unique)} result(s), via {response.provider}):',
        "",
    ]
    for index, item in enumerate(unique, start=1):
        lines.append(f"{index}. {item.title or item.url}")
        lines.append(f"   {item.url}")
        if item.published_date:
            lines.append(f"   Published: {item.published_date}")
        snippet = slice_at_char_boundary(_fold(item.snippet), 600)
        if snippet:
            lines.append(f"   {snippet}")
        lines.append("")
    text = "\n".join(lines).rstrip()
    if len(text) > max_chars:
        text = slice_at_char_boundary(text, max_chars) + "\n[Results truncated.]"
    return text


def format_search_error(error) -> str:
    provider = getattr(error, "provider", "") or "unknown provider"
    return (
        f"Web search failed ({provider}): {error}\n"
        "Answer without search results or tell the user web search is unavailable; "
        "do not invent sources or URLs."
    )


def execute_search(request: SearchRequest, settings=None, *, backend=None) -> str:
    """Run one search and return the model-visible formatted text."""
    if not request.query:
        return "Error: web_search needs a non-empty query."
    try:
        active = backend or resolve_backend(settings)
        response = active.search(request)
    except WebSearchError as exc:
        return format_search_error(exc)
    except Exception as exc:  # never leak a raw traceback to the model
        return format_search_error(WebSearchError(str(exc)))
    return format_search_results(response)


def run_search(query, settings=None, **kwargs) -> str:
    """Convenience wrapper: build a SearchRequest and execute it."""
    default_results = _settings_get(settings, "webSearch.maxResults", DEFAULT_NUM_RESULTS)
    request = SearchRequest(
        query=str(query or ""),
        num_results=kwargs.pop("num_results", None) or default_results,
        include_domains=kwargs.pop("include_domains", None) or [],
        exclude_domains=kwargs.pop("exclude_domains", None) or [],
        search_depth=str(kwargs.pop("search_depth", "basic") or "basic"),
        topic=str(kwargs.pop("topic", "") or ""),
        time_range=str(kwargs.pop("time_range", "") or ""),
    )
    backend = kwargs.pop("backend", None)
    return execute_search(request, settings, backend=backend)


# ─── Web fetch ────────────────────────────────────────────────

_BLOCKED_HOSTNAMES = {"localhost"}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "div", "dl", "dt", "dd",
    "figure", "figcaption", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table",
    "tr", "ul",
}
_SKIP_TAGS = {"script", "style", "noscript", "iframe", "svg", "template", "head"}


def validate_fetch_url(url: str) -> str:
    """SSRF guard: http(s) only, no credentials, no loopback/private/
    link-local/reserved targets."""
    raw = str(url or "").strip()
    if not raw:
        raise WebFetchError("no URL given.")
    if "://" not in raw:
        raw = "https://" + raw
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https"):
        raise WebFetchError(f"refusing non-http(s) URL scheme: {parts.scheme!r}.")
    if parts.username or parts.password:
        raise WebFetchError("refusing URLs with embedded credentials.")
    host = (parts.hostname or "").lower()
    if not host:
        raise WebFetchError("URL has no host.")
    if host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".local", ".internal")):
        raise WebFetchError(f"refusing to fetch local host {host!r}.")
    compact = host.replace(".", "")
    if compact.isdigit():
        raise WebFetchError("refusing numeric-host URLs (possible IP encoding trick).")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    ):
        raise WebFetchError(f"refusing to fetch non-public address {host!r}.")
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


class _TextExtractor(HTMLParser):
    def __init__(self, base_url=""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url or ""
        self.parts = []
        self.title_parts = []
        self._in_title = False
        self._skip_depth = 0
        self._link_stack = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            absolute = urllib.parse.urljoin(self.base_url, href) if href and self.base_url else href
            self._link_stack.append(absolute or None)
            if absolute:
                self.parts.append("[")
            return
        if tag == "img":
            alt = dict(attrs).get("alt") or ""
            if alt:
                self.parts.append(f" {alt} ")
            return
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in _SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            url = self._link_stack.pop() if self._link_stack else None
            if url:
                self.parts.append(f"]({url})")
            return
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth:
            return
        self.parts.append(data)


def html_to_text(html_text: str, base_url: str = ""):
    """Convert an HTML page to (title, readable text)."""
    parser = _TextExtractor(base_url)
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass
    title = _fold(" ".join(parser.title_parts))
    raw = "".join(parser.parts)
    cleaned = []
    blank = True
    for line in raw.splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if not line:
            if cleaned and not blank:
                cleaned.append("")
            blank = True
            continue
        cleaned.append(line)
        blank = False
    return title, "\n".join(cleaned).strip()


def fetch_url(url, *, timeout=30, max_chars=DEFAULT_FETCH_MAX_CHARS, fetcher=None) -> str:
    """Fetch *url* and return readable text (HTML converted, other types raw).

    Raises WebFetchError with a model/user-friendly message on any failure.
    """
    target = validate_fetch_url(url)
    getter = fetcher or _default_http_get
    try:
        timeout = max(1, min(120, int(timeout)))
    except (TypeError, ValueError):
        timeout = 30
    try:
        max_chars = max(200, int(max_chars))
    except (TypeError, ValueError):
        max_chars = DEFAULT_FETCH_MAX_CHARS
    try:
        result = getter(
            target,
            {"User-Agent": BROWSER_USER_AGENT, "Accept": "text/html, text/plain;q=0.9, */*;q=0.5"},
            timeout,
        )
    except WebToolsError:
        raise
    except Exception as exc:
        raise WebFetchError(f"failed to fetch {target}: {exc}") from exc
    final_url, body, content_type = _unpack_http_result(result, target)
    try:
        final_url = validate_fetch_url(final_url)
    except WebFetchError:
        final_url = target
    body = body[:2_000_000]
    ctype = (content_type or "").split(";")[0].strip().lower()
    head = body[:512].lower()
    if "html" in ctype or "<html" in head or "<!doctype html" in head:
        title, text = html_to_text(body, final_url)
        rendered = (f"# {title}\n\n" if title else "") + f"Source: {final_url}\n\n{text}"
    else:
        rendered = f"Source: {final_url}\n\n{body.strip()}"
    if len(rendered) > max_chars:
        rendered = slice_at_char_boundary(rendered, max_chars) + "\n[Content truncated.]"
    return rendered
