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
    r"/(?:products?|produits?|produkte|productos?|collections?|categor(?:y|ies|ia|ias)|kategorie|shop|catalog(?:ue)?|p|c|ca|pr|pd)/|-[pc]-|/[cp]-[0-9]+-",
    re.I,
)
_GENERIC = {"shop", "shop now", "shop all", "view all", "see all", "learn more", "home", "sale"}


# Promotions often precede the entire catalog, especially in seasonal menus.
_PROMOTION = re.compile(
    r"[€£$¥🎄]|(?<!100)%|\b(?:USD|EUR|GBP|JPY|CAD|AUD)\s*\d|\d\s*(?:USD|EUR|GBP|JPY|CAD|AUD)\b|"
    r"\b(?:sale|deals?|discount|black friday|christmas|noël|soldes|promo(?:tions?)?|"
    r"french days|happy week[ -]end|vente flash|jours éclair|vu à la télé|découvrir|livraison|réduction|offres?|geschenke|rabatt|weihnachten|rebajas|navidad)\b|"
    r"^(?:shop all|shop now|gifts?|gift (?:card|certificate)s?|idées cadeaux|cadeaux|"
    r"trouver le cadeau|nouvelle collection|top ventes|petits prix|coup de cœur|tenues de fête)\b",
    re.I,
)
_GENERIC.update(
    {
        "new",
        "new in",
        "new arrivals",
        "popular",
        "bestsellers",
        "nouveautés",
        "nouveau",
        "nouveaux",
        "neu",
        "novedades",
        "all",
        "voir tout",
        "lots",
        "all new",
        "grandes tailles",
        "lots surprises",
        "lots à personnaliser",
    }
)
_CONNECTORS = {
    "and",
    "the",
    "for",
    "of",
    "en",
    "et",
    "les",
    "pour",
    "de",
    "des",
    "lot",
    "lots",
    "with",
}


def _matches_locale(declared: str, locale: str) -> bool:
    """A language without a region is compatible with any matching regional tag."""
    tag = declared.casefold().replace("_", "-")
    target = locale.casefold().replace("_", "-")
    return language(tag) == language(target) and (
        "-" not in tag or "-" not in target or tag == target
    )


def _ranked_terms(terms: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Prefer compact names. Give each product family a turn before related variants."""

    def specificity(term: tuple[str, str]) -> int:
        text, _ = term
        if text.lower().startswith(("lots de ", "lot de ", "collection ", "tendance ")):
            return 1
        if "/" in text or " & " in text or ", " in text or len(text.split()) > 6:
            return 2
        if 2 <= len(text.split()) <= 4:
            return 0
        return 1

    used: set[str] = set()
    distinct, variants = [], []
    for term in sorted(terms, key=specificity):
        words = set(re.findall(r"\w+", term[0].casefold())) - _CONNECTORS
        if words & used:
            variants.append(term)
        else:
            distinct.append(term)
            used.update(words)
    return distinct + variants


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
        self.sources: dict[str, str] = {}
        self.products: list[tuple[str, str]] = []
        self._stack: list[tuple[str, str]] = []
        self._capture: str | None = None
        self._pieces: list[str] = []
        self._label = ""
        self._lang = ""
        self._link_path = ""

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
                self._link_path = urlsplit(href).path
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
                label = (
                    " ".join(piece.strip() for piece in self._pieces if piece.strip())
                    or self._label
                )
                self.links.append((label, self._lang))
                self.sources.setdefault(
                    " ".join(label.split()).casefold(), f"catalog link {self._link_path}"
                )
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
                    self.sources[" ".join(name.split()).casefold()] = "structured product name"
            for value in node.values():
                if isinstance(value, (list, dict)):
                    self._products(value, lang)

    def queries(self, locale: str, reasons: dict[str, str] | None = None) -> list[Query]:
        lang = language(locale)
        if not lang or (self.locale and not _matches_locale(self.locale, locale)):
            raise ValueError(
                f"Storefront language {self.locale or 'unknown'} and requested locale {locale or 'unknown'} need to agree. Check the URL or supply --queries."
            )
        seen = set()
        eligible = []
        for pair in zip_longest(self.links, self.products):
            for term in pair:
                if not term:
                    continue
                text, declared = term
                text = " ".join(text.split())
                key = text.casefold()
                if (
                    (declared and not _matches_locale(declared, locale))
                    or not 2 <= len(text) <= 100
                    or _PROMOTION.search(text)
                    or key in _GENERIC
                    or key in seen
                    or not any(c.isalpha() for c in text)
                ):
                    continue
                # English storefronts sometimes embed an unlabelled Japanese or Chinese menu.
                if lang == "en" and re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text):
                    continue
                seen.add(key)
                eligible.append((text, key))

        queries = []
        for text, key in _ranked_terms(eligible):
            token = hashlib.sha256(f"{self.url}\n{lang}\n{key}".encode()).hexdigest()[:16]
            query = Query(id=f"catalog_{token}", text=text, lang=lang, origin=QueryOrigin.GENERATED)
            if reasons is not None:
                reasons[query.id] = (
                    f"{self.sources.get(key, 'catalog term')} · ranked by specificity and variety"
                )
            queries.append(query)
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
    reasons: dict[str, str] | None = None,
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
        if reasons is not None:
            reasons.update(
                {q.id: f"{site_pack} · authored order for {config.site.locale}" for q in candidates}
            )
        log.info("Selected %s storefront-language queries from %s", len(candidates), site_pack)
    if not candidates:
        page = await fetch_storefront(config, locale)
        config.site.locale = locale or page.locale
        candidates = page.queries(config.site.locale, reasons)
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
