"""Regression cases for selecting queries before an audit opens a browser."""

import json
import sys
from unittest.mock import AsyncMock

import pytest

from agentic_search_audit.cli.main import main_async
from agentic_search_audit.core.config import load_config
from agentic_search_audit.generators import storefront
from agentic_search_audit.generators.query_gen import QueryGenerator


def catalog():
    page = storefront.CatalogPage("https://shop.example/us/en/")
    page.feed("""
        <html lang="en-US"><a href="/us/en/ca/bags"><b>Shoulder bags</b></a>
        <a href="/us/en/ca/all">Shop now</a>
        <div lang="ja"><a href="/us/en/ca/other">アイスクリーム</a></div>
        <a href="/jp/ja/ca/bags">Japanese catalog</a>
        <a href="https://other.example/products/gelato">Ice cream</a>
        <a href="/privacy">Privacy</a>
        <a href="/us/en/ca/bags">Shoulder bags</a>
        <script type="application/ld+json">{"@graph":[{"@type":"Product",
            "name":"Leather loafers","url":"/us/en/pr/loafers"}]}</script></html>""")
    return page


def test_observed_terms_exclude_cross_market_or_unrelated_content():
    page = catalog()
    queries = page.queries("en-US")
    assert [q.text for q in queries] == ["Shoulder bags", "Leather loafers"]
    assert [q.lang for q in queries] == ["en", "en"]
    assert queries == catalog().queries("en-US")
    with pytest.raises(ValueError, match="language"):
        page.queries("ja-JP")


def test_unrecognized_storefront_and_localized_catalog():
    assert storefront.matching_pack("https://www.gucci.com/jp/ja/", None) is None
    assert storefront.matching_pack("https://www.gucci.com/us/en/?market=jp", None) is None
    assert storefront.matching_pack("https://www.gucci.com/us/en/", "ja-JP") is None
    page = storefront.CatalogPage("https://example.jp")
    page.feed('<html lang="ja"><a href="/products/bag">ショルダーバッグ</a></html>')
    assert [(q.text, q.lang) for q in page.queries("ja-JP")] == [("ショルダーバッグ", "ja")]


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--site", "adidas"], "running shoes"),
        (["--site", "corning"], "fiber optic cable"),
        (["--url", "https://www.gucci.com/us/en"], "Horsebit 1953 loafer"),
        (["--site", "adidas", "--queries", "data/queries/adidas.json"], "Laufschuhe"),
    ],
)
async def test_dry_run_previews_actual_queries_offline(
    args, expected, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys, "argv", ["search-audit", *args, "--dry-run", "--output", str(tmp_path)]
    )
    monkeypatch.setattr(
        sys.modules[main_async.__module__], "run_audit", AsyncMock(side_effect=AssertionError)
    )
    monkeypatch.setattr(storefront, "fetch_storefront", AsyncMock(side_effect=AssertionError))
    assert await main_async() == 0
    rows = json.loads((tmp_path / "generated_queries.json").read_text())["queries"]
    assert expected in capsys.readouterr().out and expected in [q["text"] for q in rows]
    if "--queries" not in args:
        assert len(rows) <= 10 and {q["lang"] for q in rows} == {"en"}
    else:
        assert len(rows) == 500


async def test_new_url_uses_local_evidence_and_never_runs_with_empty_catalog(monkeypatch):
    config = load_config()
    page = catalog()
    monkeypatch.setattr(storefront, "fetch_storefront", AsyncMock(return_value=page))
    queries = await storefront.storefront_baseline(config, None, locale=None)
    assert [q.text for q in queries] == ["Shoulder bags", "Leather loafers"]
    page.links.clear()
    page.products.clear()
    with pytest.raises(ValueError, match="No catalog terms"):
        await storefront.storefront_baseline(config, None, locale=None)


async def test_llm_can_only_select_observed_terms(monkeypatch):
    config = load_config()
    model = QueryGenerator(config.llm.model_copy(update={"provider": "openai", "api_key": "test"}))
    response = AsyncMock(return_value={"indices": [2, 2, -1, True, 883, "ice cream", {}]})
    monkeypatch.setattr(model, "_call_llm", response)
    queries = catalog().queries("en-US")
    assert await model.select_baseline(queries, "en-US", catalog().url, 3) == [queries[1]]
    response.return_value = None
    assert await model.select_baseline(queries, "en-US", catalog().url, 3) == queries


async def test_new_storefront_through_cli_uses_page_language(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    async def homepage(request):
        return web.Response(
            text='<html lang="fr-FR"><a href="/collections/sacs">Sacs en cuir</a></html>',
            content_type="text/html",
        )

    app = web.Application()
    app.router.add_get("/", homepage)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "search-audit",
                "--url",
                str(server.make_url("/")),
                "--allow-internal",
                "--ignore-robots",
                "--dry-run",
                "--output",
                str(tmp_path),
            ],
        )
        assert await main_async() == 0
    rows = json.loads((tmp_path / "generated_queries.json").read_text())["queries"]
    assert [(q["lang"], q["text"]) for q in rows] == [("fr", "Sacs en cuir")]


def test_filters_campaigns_and_ranks_entire_catalog_before_truncating():
    page = storefront.CatalogPage("https://shop.example/")
    page.feed(
        '<html lang="en-GB">'
        + "".join(
            f'<a href="/collections/{i}">{label}</a>'
            for i, label in enumerate(
                ["New", "Gift Certificate", "Christmas deals", "Shop all", "All new"]
                + [f"Paper {j}" for j in range(12)]
                + ["Rubber Stamps"]
            )
        )
        + '<a lang="en-US" href="/products/us">US edition</a></html>'
    )
    reasons: dict[str, str] = {}
    rows = page.queries("en-GB", reasons)
    assert [q.text for q in rows[:2]] == ["Paper 0", "Rubber Stamps"]
    assert len(rows) == 13
    assert "/collections/17" in reasons[rows[1].id]
    assert rows == page.queries("en-GB")


def test_french_promotions_and_nested_labels():
    page = storefront.CatalogPage("https://shop.example/")
    page.feed("""<html lang="fr"><a href="/collections/vente">JOYEUX SLIP DE NOËL 🎄
        <span>Jusqu'à -50%</span>Découvrir</a>
        <a href="/c-123-fete">FRENCH DAYS</a>
        <a href="/c-123-pull"><span>Pull</span><span>100% coton</span></a>
        <a href="/collections/short">Shorts £20</a></html>""")
    assert [q.text for q in page.queries("fr")] == ["Pull 100% coton"]
