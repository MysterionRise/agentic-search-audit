"""Build a small search baseline from the catalog of the requested storefront."""

import hashlib
import json
import logging
import re
from html.parser import HTMLParser
from itertools import zip_longest
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

from ..core.compliance import RobotsPolicy
from ..core.config import load_yaml
from ..core.types import AuditConfig, Query, QueryOrigin

BASELINE_SIZE = 10
_CATALOG_PATH = re.compile(
    r"/(?:products?|produits?|produkte|productos?|collections?|categor(?:y|ies|ia|ias)|kategorie|shop|catalog(?:ue)?|p|c|ca|pr|pd)/|-[pc]-",
    re.I,
)
_GENERIC = {"shop", "shop now", "shop all", "view all", "see all", "learn more", "home", "sale"}


def language(locale: str) -> str:
    return locale.strip().replace("_", "-").split("-")[0].lower()


def same_host(first: str, second: str) -> bool:
    a, b = urlsplit(first), urlsplit(second)
    return (
        b.scheme in {"http", "https"}
        and (a.hostname or "").removeprefix("www.") == (b.hostname or "").removeprefix("www.")
        and a.port == b.port
        and not b.username
        and not b.password
    )


def matching_pack(url: str, locale: str | None, root: Path = Path(".")) -> tuple[Path, str] | None:
    """Match the configured storefront, including its market path and query string."""
    target = urlsplit(url)
    for pack in sorted((root / "data/queries").glob("*.json")):
        config_file = root / "configs/sites" / (pack.stem + ".yaml")
        if not config_file.is_file():
            continue
        site = load_yaml(config_file)["site"]
        base = urlsplit(site["url"])
        configured = site.get("locale", "en-US")
        if (
            (not locale or locale.casefold() == configured.casefold())
            and same_host(site["url"], url)
            and base.path.rstrip("/") == target.path.rstrip("/")
            and base.query == target.query
        ):
            return pack, configured
    return None


def market_path(url: str) -> str:
    """Recognize common storefront prefixes such as /us/en/ and /sv_se/."""
    match = re.match(r"^/([a-z]{2}[/_-][a-z]{2})(?:/|$)", urlsplit(url).path, re.I)
    return match[1].lower() if match else ""


def same_storefront(first: str, second: str) -> bool:
    first_market, second_market = market_path(first), market_path(second)
    return same_host(first, second) and not (
        first_market and second_market and first_market != second_market
    )


def curated_baseline(queries: list[Query], locale: str) -> list[Query]:
    """Use the opening catalog cases in the site's own pack and retain their original IDs."""
    return [q for q in queries if q.lang and language(q.lang) == language(locale)][:BASELINE_SIZE]


def load_queries(queries_path: Path, default_lang: str = "en") -> list[Query]:
    """Read explicit query packs, preserving IDs, language annotations and order."""
    with queries_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    rows = data.get("queries", []) if isinstance(data, dict) else data
    queries = []
    for index, item in enumerate(rows, 1):
        if isinstance(item, str):
            queries.append(Query(id=f"q{index:03d}", text=item, lang=default_lang))
        elif isinstance(item, dict):
            queries.append(Query(**{"lang": default_lang, **item}))
    return queries


class CatalogPage(HTMLParser):
    """Collect same-store catalog links and Product structured data in document order."""

    def __init__(self, url: str):
        super().__init__()
        self.url = url
        self.locale = ""
        self.links: list[tuple[str, str]] = []
        self.products: list[tuple[str, str]] = []
        self._stack: list[tuple[str, str]] = []
        self._capture: str | None = None
        self._pieces: list[str] = []
        self._label = ""
        self._lang = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        lang = fields.get("lang") or (self._stack[-1][1] if self._stack else "")
        if tag == "html":
            self.locale = lang
        if tag not in {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }:
            self._stack.append((tag, lang))
        if tag == "a":
            try:
                href = urljoin(self.url, fields.get("href") or "")
                in_store = same_storefront(self.url, href)
            except ValueError:
                return
            if fields.get("href") and in_store and _CATALOG_PATH.search(urlsplit(href).path):
                self._capture, self._pieces = tag, []
                self._label = fields.get("aria-label") or ""
                self._lang = fields.get("hreflang") or lang
        elif tag == "script" and fields.get("type") == "application/ld+json":
            self._capture, self._pieces, self._lang = tag, [], lang

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._pieces.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._capture == tag:
            value = "".join(self._pieces).strip()
            if tag == "a":
                self.links.append((value or self._label, self._lang))
            else:
                try:
                    self._products(json.loads(value), self._lang)
                except (ValueError, RecursionError):
                    pass
            self._capture = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def _products(self, node: Any, lang: str) -> None:
        if isinstance(node, list):
            for item in node:
                self._products(item, lang)
        elif isinstance(node, dict):
            types = node.get("@type", [])
            node_lang = node.get("inLanguage")
            if isinstance(node_lang, str):
                lang = node_lang
            if "Product" in (types if isinstance(types, list) else [types]):
                name, url = node.get("name"), node.get("url")
                if isinstance(name, str) and (
                    not url
                    or isinstance(url, str)
                    and same_storefront(self.url, urljoin(self.url, url))
                ):
                    self.products.append((name, lang))
            for value in node.values():
                if isinstance(value, (list, dict)):
                    self._products(value, lang)

    def queries(self, locale: str) -> list[Query]:
        lang = language(locale)
        requested, observed = (
            tag.replace("_", "-").lower().split("-") for tag in (locale, self.locale)
        )
        if (
            not lang
            or (self.locale and language(self.locale) != lang)
            or (len(requested) == len(observed) == 2 and requested != observed)
        ):
            raise ValueError(
                f"Storefront language {self.locale or 'unknown'} and requested locale {locale or 'unknown'} need to agree. Check the URL or supply --queries."
            )
        seen = set()
        queries = []
        for pair in zip_longest(self.links, self.products):
            for term in pair:
                if not term:
                    continue
                text, declared = term
                text = " ".join(text.split())
                key = text.casefold()
                if (
                    declared
                    and language(declared) != lang
                    or not 2 <= len(text) <= 100
                    or key in _GENERIC
                    or key in seen
                    or not any(c.isalpha() for c in text)
                ):
                    continue
                # English storefronts sometimes embed an unlabelled Japanese or Chinese menu.
                if lang == "en" and re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text):
                    continue
                seen.add(key)
                token = hashlib.sha256(f"{self.url}\n{lang}\n{key}".encode()).hexdigest()[:16]
                queries.append(
                    Query(id=f"catalog_{token}", text=text, lang=lang, origin=QueryOrigin.GENERATED)
                )
        return queries


async def fetch_storefront(config: AuditConfig, locale: str | None) -> CatalogPage:
    url = str(config.site.url)
    original = url
    policy = RobotsPolicy(
        config.compliance.user_agent,
        config.compliance.respect_robots_txt,
        config.compliance.robots_timeout,
    )
    headers = {"User-Agent": config.compliance.user_agent}
    if locale:
        headers["Accept-Language"] = locale
    async with aiohttp.ClientSession(
        headers=headers, timeout=aiohttp.ClientTimeout(total=25)
    ) as client:
        for _ in range(6):
            if not await policy.can_fetch(url):
                raise ValueError("Storefront discovery disallowed by robots.txt. Supply --queries.")
            async with client.get(url, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308} and response.headers.get(
                    "Location"
                ):
                    url = urljoin(url, response.headers["Location"])
                    if not same_storefront(original, url):
                        raise ValueError(
                            "Storefront redirects to a different host or market. Use its URL or supply --queries."
                        )
                    continue
                if response.status != 200:
                    raise ValueError(
                        f"Catalog discovery at {url} returned HTTP {response.status}. Supply a site-specific --queries file."
                    )
                page = CatalogPage(str(response.url))
                # Bound decompressed input even when the server omits Content-Length.
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) >= 4 * 1024 * 1024:
                        break
                page.feed(data.decode(response.charset or "utf-8", errors="replace"))
                page.close()
                if not page.locale:
                    page.locale = response.headers.get("Content-Language", "").split(",")[0].strip()
                return page
    raise ValueError("Too many storefront redirects. Check the URL or supply --queries.")


async def storefront_baseline(
    config: AuditConfig,
    site_pack: Path | None,
    *,
    locale: str | None,
    model_rank: bool = False,
    limit: int = BASELINE_SIZE,
) -> list[Query]:
    """Prefer a named site's local pack, otherwise use the storefront's own catalog."""
    log = logging.getLogger(__name__)
    candidates = []
    source = str(config.site.url)
    if site_pack and site_pack.is_file():
        candidates = curated_baseline(
            load_queries(site_pack, language(config.site.locale)), config.site.locale
        )
        log.info("Selected %s storefront-language queries from %s", len(candidates), site_pack)
    if not candidates:
        page = await fetch_storefront(config, locale)
        config.site.locale = locale or page.locale
        candidates = page.queries(config.site.locale)
        source = page.url
        if not candidates:
            raise ValueError(
                f"No catalog terms found at {source}. Supply a site-specific --queries file."
            )
        log.info("Found %d catalog terms at %s (%s)", len(candidates), source, config.site.locale)
    if model_rank:
        from .query_gen import QueryGenerator

        try:
            generator = QueryGenerator(config.llm)
            return await generator.select_baseline(candidates, config.site.locale, source, limit)
        except ValueError as exc:
            log.warning("Using catalog order because the query model is unavailable: %s", exc)
    return candidates[:limit]
