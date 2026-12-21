"""Tests for extractors (search box, results, modals)."""

import json
from unittest.mock import AsyncMock

import pytest

from agentic_search_audit.core.types import (
    LLMConfig,
    LocationConfig,
    ModalsConfig,
    ResultsConfig,
    SearchConfig,
)
from agentic_search_audit.extractors.modals import LOCATION_MODAL_SELECTORS, ModalHandler
from agentic_search_audit.extractors.results import ResultsExtractor
from agentic_search_audit.extractors.search_box import SearchBoxFinder


@pytest.mark.unit
def test_search_config_defaults():
    """Test SearchConfig default values."""
    config = SearchConfig()

    assert len(config.input_selectors) > 0
    assert 'input[type="search"]' in config.input_selectors
    assert config.submit_strategy == "enter"


@pytest.mark.unit
def test_search_config_custom():
    """Test SearchConfig with custom values."""
    config = SearchConfig(
        input_selectors=["#search-input"],
        submit_strategy="clickSelector",
        submit_selector="button[type='submit']",
    )

    assert config.input_selectors == ["#search-input"]
    assert config.submit_strategy == "clickSelector"
    assert config.submit_selector == "button[type='submit']"


@pytest.mark.unit
def test_results_config_defaults():
    """Test ResultsConfig default values."""
    config = ResultsConfig()

    assert len(config.item_selectors) > 0
    assert len(config.title_selectors) > 0
    assert config.url_attr == "href"


@pytest.mark.unit
def test_results_config_custom():
    """Test ResultsConfig with custom values."""
    config = ResultsConfig(
        item_selectors=[".product"],
        title_selectors=["h2.title"],
        url_attr="data-url",
        snippet_selectors=[".desc"],
        price_selectors=[".price"],
    )

    assert config.item_selectors == [".product"]
    assert config.title_selectors == ["h2.title"]
    assert config.url_attr == "data-url"


@pytest.mark.unit
def test_modals_config_defaults():
    """Test ModalsConfig default values."""
    config = ModalsConfig()

    assert len(config.close_text_matches) > 0
    assert "accept" in config.close_text_matches
    assert "close" in config.close_text_matches
    assert config.max_auto_clicks == 3
    assert config.wait_after_close_ms == 500


@pytest.mark.unit
def test_modals_config_custom():
    """Test ModalsConfig with custom values."""
    config = ModalsConfig(
        close_text_matches=["ok", "dismiss"],
        max_auto_clicks=5,
        wait_after_close_ms=1000,
    )

    assert config.close_text_matches == ["ok", "dismiss"]
    assert config.max_auto_clicks == 5
    assert config.wait_after_close_ms == 1000


def _make_finder(trigger_selector: str | None = None) -> tuple[SearchBoxFinder, AsyncMock]:
    """Create a SearchBoxFinder with a mock browser client."""
    client = AsyncMock()
    config = SearchConfig(trigger_selector=trigger_selector)
    llm_config = LLMConfig()
    finder = SearchBoxFinder(client, config, llm_config, use_intelligent_fallback=False)
    return finder, client


@pytest.mark.unit
async def test_click_trigger_noop_when_none():
    """_click_trigger returns True immediately when trigger_selector is None."""
    finder, client = _make_finder(trigger_selector=None)
    assert await finder._click_trigger() is True
    client.click.assert_not_called()


@pytest.mark.unit
async def test_click_trigger_clicks_and_waits():
    """_click_trigger clicks the trigger and waits for an input selector to appear."""
    finder, client = _make_finder(trigger_selector=".search-icon")
    client.wait_for_selector = AsyncMock(return_value=True)

    assert await finder._click_trigger() is True
    client.click.assert_awaited_once_with(".search-icon")
    client.wait_for_selector.assert_awaited()


@pytest.mark.unit
async def test_click_trigger_returns_false_on_click_error():
    """_click_trigger returns False when the click itself raises."""
    finder, client = _make_finder(trigger_selector=".search-icon")
    client.click = AsyncMock(side_effect=RuntimeError("element not found"))

    assert await finder._click_trigger() is False


@pytest.mark.unit
async def test_click_trigger_rejects_dangerous_selector():
    """_click_trigger returns False for dangerous selectors."""
    finder, client = _make_finder(trigger_selector="javascript:alert(1)")

    assert await finder._click_trigger() is False
    client.click.assert_not_called()


def _submission_probe(*, drawer=False):
    selectors = iter(
        [None, ".open-search", 'input[type="search"]'] if drawer else ['input[type="search"]']
    )
    states = iter([{"url": "/"}, {"url": "/search"}])

    def probe(script):
        if "selectors, input" in script:
            return next(selectors)
        if "url:location.href" in script:
            return next(states)
        return "input.value ===" in script

    return probe


@pytest.mark.unit
@pytest.mark.parametrize("field", ["results", "empty", "url"])
async def test_submit_requires_changed_evidence(field, monkeypatch):
    finder, client = _make_finder()
    monkeypatch.setattr("agentic_search_audit.extractors.search_box.asyncio.sleep", AsyncMock())
    before = {"url": "/", "results": ["old"], "empty": None}
    client.evaluate.return_value = before
    assert not await finder._changed(before)
    client.evaluate.return_value = {**before, field: "new"}
    assert await finder._changed(before)


@pytest.mark.unit
async def test_positive_multiple_of_ten_is_not_empty():
    ext, client = _make_results_extractor()
    client.evaluate.return_value = "Showing 40 results"
    assert not await ext.check_for_no_results()


@pytest.mark.unit
async def test_submit_search_calls_trigger_before_find():
    """submit_search invokes _click_trigger before looking for the search box."""
    finder, client = _make_finder(trigger_selector=".open-search")
    # Trigger click succeeds, input appears
    client.wait_for_selector = AsyncMock(return_value=True)
    # query_selector returns a match for the first default selector
    client.query_selector = AsyncMock(return_value=None)
    # evaluate / type_text / press_key succeed
    client.evaluate = AsyncMock(side_effect=_submission_probe(drawer=True))
    client.type_text = AsyncMock()
    client.press_key = AsyncMock()

    result = await finder.submit_search("shoes")

    assert result is True
    assert "Escape" not in [c.args[0] for c in client.press_key.call_args_list]
    # Trigger was clicked first
    client.click.assert_any_call(".open-search")


# --- check_for_no_results tests ---


def _make_results_extractor(
    no_results_selectors: list[str] | None = None,
) -> tuple[ResultsExtractor, AsyncMock]:
    """Create a ResultsExtractor with a mock browser client."""
    client = AsyncMock()
    config = ResultsConfig(
        no_results_selectors=no_results_selectors or [],
    )
    return ResultsExtractor(client, config, "https://example.com"), client


@pytest.mark.unit
async def test_no_results_explicit_selector_visible():
    """Explicit no_results_selectors: returns True when element is visible."""
    ext, client = _make_results_extractor(no_results_selectors=[".no-results-msg"])
    client.evaluate = AsyncMock(return_value=True)

    assert await ext.check_for_no_results() is True


@pytest.mark.unit
async def test_no_results_explicit_selector_hidden():
    """Explicit no_results_selectors: returns False when element is hidden."""
    ext, client = _make_results_extractor(no_results_selectors=[".no-results-msg"])
    client.evaluate = AsyncMock(return_value=False)

    assert await ext.check_for_no_results() is False


@pytest.mark.unit
async def test_no_results_explicit_selector_missing():
    """Explicit no_results_selectors: returns False when element doesn't exist."""
    ext, client = _make_results_extractor(no_results_selectors=[".no-results-msg"])
    client.evaluate = AsyncMock(return_value=False)

    assert await ext.check_for_no_results() is False


@pytest.mark.unit
async def test_no_results_heuristic_detects_pattern():
    """Heuristic fallback: detects 'no results' in scoped content area."""
    ext, client = _make_results_extractor()
    client.evaluate = AsyncMock(
        return_value="showing no results for your search. try something else."
    )

    assert await ext.check_for_no_results() is True


@pytest.mark.unit
async def test_no_results_heuristic_ignores_footer_text():
    """Heuristic fallback: the JS scope excludes footer/nav text.

    The mock returns scoped text that does NOT contain a no-results
    pattern, simulating the fix where footer text is excluded.
    """
    ext, client = _make_results_extractor()
    # Scoped text only has product content, no 'no results' phrase
    client.evaluate = AsyncMock(return_value="nike air max running shoes best sellers")

    assert await ext.check_for_no_results() is False


@pytest.mark.unit
async def test_no_results_heuristic_null_text():
    """Heuristic fallback: returns False when evaluate returns null."""
    ext, client = _make_results_extractor()
    client.evaluate = AsyncMock(return_value=None)

    assert await ext.check_for_no_results() is False


@pytest.mark.unit
async def test_no_results_config_field_defaults_empty():
    """no_results_selectors defaults to empty list."""
    config = ResultsConfig()
    assert config.no_results_selectors == []


@pytest.mark.unit
async def test_no_results_config_field_accepts_selectors():
    """no_results_selectors accepts custom selectors."""
    config = ResultsConfig(
        no_results_selectors=[".empty-state", "#no-results-banner"],
    )
    assert config.no_results_selectors == [".empty-state", "#no-results-banner"]


@pytest.mark.unit
async def test_submit_search_presses_escape_before_enter():
    """submit_search presses Escape to dismiss autocomplete before pressing Enter."""
    finder, client = _make_finder()
    client.query_selector = AsyncMock(return_value=None)
    client.evaluate = AsyncMock(side_effect=_submission_probe())
    client.type_text = AsyncMock()
    client.press_key = AsyncMock()

    result = await finder.submit_search("red shoes")

    assert result is True
    # Escape must be called before Enter
    key_calls = [call.args[0] for call in client.press_key.call_args_list]
    assert "Escape" in key_calls, "Escape should be pressed to dismiss autocomplete"
    assert "Enter" in key_calls, "Enter should be pressed to submit"
    escape_idx = key_calls.index("Escape")
    enter_idx = key_calls.index("Enter")
    assert escape_idx < enter_idx, "Escape must come before Enter"


# --- Location modal tests ---


@pytest.mark.unit
def test_location_config_defaults():
    """Test LocationConfig default values."""
    config = LocationConfig()

    assert config.default_country == "United States"
    assert config.default_zip_code is None
    assert config.enabled is True


@pytest.mark.unit
def test_location_config_custom():
    """Test LocationConfig with custom values."""
    config = LocationConfig(
        default_country="United Kingdom",
        default_zip_code="SW1A 1AA",
        enabled=False,
    )

    assert config.default_country == "United Kingdom"
    assert config.default_zip_code == "SW1A 1AA"
    assert config.enabled is False


@pytest.mark.unit
def test_modals_config_has_location():
    """Test ModalsConfig includes location sub-config with defaults."""
    config = ModalsConfig()

    assert hasattr(config, "location")
    assert config.location.default_country == "United States"
    assert config.location.enabled is True


@pytest.mark.unit
def test_modals_config_custom_location():
    """Test ModalsConfig with custom location settings."""
    config = ModalsConfig(
        location=LocationConfig(default_zip_code="90210", enabled=True),
    )

    assert config.location.default_zip_code == "90210"


@pytest.mark.unit
def test_location_modal_selectors_exist():
    """Test that location modal selectors list is populated."""
    assert len(LOCATION_MODAL_SELECTORS) > 0
    # Verify some key selectors are present
    assert any("location" in s for s in LOCATION_MODAL_SELECTORS)
    assert any("ship-to" in s for s in LOCATION_MODAL_SELECTORS)
    assert any("country" in s for s in LOCATION_MODAL_SELECTORS)


@pytest.mark.unit
async def test_location_modal_skipped_when_disabled():
    """Location modals are not attempted when location.enabled is False."""
    client = AsyncMock()
    config = ModalsConfig(location=LocationConfig(enabled=False))
    handler = ModalHandler(client, config)

    # No cookie consent found, no close buttons found
    client.query_selector = AsyncMock(return_value=None)
    client.evaluate = AsyncMock(return_value=None)

    result = await handler.dismiss_modals()

    # Should not have tried any location selectors
    # (evaluate is called only for cookie consent text-based, not location)
    assert result == 0


@pytest.mark.unit
async def test_location_modal_dismissed_via_selector():
    """Location modal found via CSS selector is dismissed."""
    client = AsyncMock()
    config = ModalsConfig(location=LocationConfig(enabled=True))
    handler = ModalHandler(client, config)

    client.query_selector = AsyncMock(return_value=None)

    def mock_evaluate(script: str) -> object:
        # The location probe (one call for the whole list) finds the first selector;
        # the consent probe finds nothing; the confirm button click succeeds.
        if "requireVisible" in script and json.dumps(LOCATION_MODAL_SELECTORS[0]) in script:
            return LOCATION_MODAL_SELECTORS[0]
        if "confirmPatterns" in script:
            return {"clicked": True, "text": "Continue"}
        return False

    client.evaluate = AsyncMock(side_effect=mock_evaluate)

    result = await handler.dismiss_modals()
    assert result >= 1


@pytest.mark.unit
async def test_location_modal_dismissed_via_text_pattern():
    """Location modal found via text matching is dismissed."""
    client = AsyncMock()
    config = ModalsConfig(location=LocationConfig(enabled=True))
    handler = ModalHandler(client, config)

    # Nothing found via CSS selectors
    client.query_selector = AsyncMock(return_value=None)

    call_index = 0

    async def mock_evaluate(script: str) -> object:
        nonlocal call_index
        call_index += 1
        # Cookie consent API calls return false
        if call_index <= 3:
            return False
        # Location text pattern detection returns true
        if "locationPatterns" in script:
            return True
        # Confirm button click
        if "confirmPatterns" in script:
            return {"clicked": True, "text": "Continue"}
        return False

    client.evaluate = AsyncMock(side_effect=mock_evaluate)

    result = await handler.dismiss_modals()
    assert result >= 1


# --- Iframe consent dismissal tests ---


@pytest.mark.unit
async def test_iframe_consent_dismissal():
    """_try_iframe_consent finds and clicks accept button inside a consent iframe."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    # Simulate: the iframe script clicked a button and reports its text
    client.evaluate = AsyncMock(return_value={"clicked": True, "text": "Accept All Cookies"})

    result = await handler._try_iframe_consent()
    assert result == 1


@pytest.mark.unit
async def test_iframe_consent_not_found():
    """_try_iframe_consent returns 0 when no consent iframe is found."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    client.evaluate = AsyncMock(return_value=False)

    result = await handler._try_iframe_consent()
    assert result == 0


# --- Escape key dismissal tests ---


@pytest.mark.unit
async def test_escape_dismissal_when_overlay_present():
    """_try_escape_dismissal presses Escape when a modal overlay is detected."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    call_count = 0

    async def mock_check_overlay():
        nonlocal call_count
        call_count += 1
        # First call: overlay present, second call: overlay gone (dismissed)
        return call_count == 1

    handler._check_modal_overlay = mock_check_overlay

    result = await handler._try_escape_dismissal()
    assert result == 1
    client.press_key.assert_awaited_once_with("Escape")


@pytest.mark.unit
async def test_escape_dismissal_noop_without_overlay():
    """_try_escape_dismissal returns 0 when no overlay is present."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    handler._check_modal_overlay = AsyncMock(return_value=False)

    result = await handler._try_escape_dismissal()
    assert result == 0
    client.press_key.assert_not_called()


@pytest.mark.unit
async def test_escape_dismissal_as_last_resort():
    """dismiss_modals tries Escape as last resort when nothing else works."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    # No consent selectors match, no consent API or text button, no close button
    client.query_selector = AsyncMock(return_value=None)
    client.evaluate = AsyncMock(return_value=None)

    # Overlay is visible until Escape has been pressed
    async def mock_overlay():
        return client.press_key.await_count == 0

    handler._check_modal_overlay = mock_overlay

    result = await handler.dismiss_modals()
    assert result == 1
    client.press_key.assert_awaited_once_with("Escape")


# --- Modal overlay detection tests ---


@pytest.mark.unit
async def test_check_modal_overlay_found():
    """_check_modal_overlay returns True when a visible overlay exists."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    client.evaluate = AsyncMock(return_value=True)

    result = await handler._check_modal_overlay()
    assert result is True


@pytest.mark.unit
async def test_check_modal_overlay_not_found():
    """_check_modal_overlay returns False when no overlay exists."""
    client = AsyncMock()
    config = ModalsConfig()
    handler = ModalHandler(client, config)

    client.evaluate = AsyncMock(return_value=False)

    result = await handler._check_modal_overlay()
    assert result is False


# --- URL verification in results extraction ---


@pytest.mark.unit
async def test_url_verification_rejects_invalid_scheme():
    """ResultsExtractor flags URLs with non-http(s) schemes."""
    client = AsyncMock()
    config = ResultsConfig(item_selectors=[".product"])

    extractor = ResultsExtractor(client, config, "https://example.com")

    # The batched extraction script returns one item with a javascript: URL
    client.evaluate = AsyncMock(
        return_value={
            "selector": ".product",
            "total": 1,
            "items": [
                {
                    "index": 0,
                    "title": None,
                    "url": "javascript:alert(1)",
                    "snippet": None,
                    "price": None,
                    "image": None,
                }
            ],
        }
    )

    results = await extractor.extract_results(top_k=1)
    assert len(results) == 1
    # The javascript: URL should be rejected (set to None)
    assert results[0].url is None


@pytest.mark.unit
async def test_url_verification_flags_off_domain():
    """ResultsExtractor flags off-domain URLs."""
    client = AsyncMock()
    config = ResultsConfig(
        item_selectors=[".product"],
        title_selectors=["h2"],
    )

    extractor = ResultsExtractor(client, config, "https://www.example.com")

    # The batched extraction script returns one item with an off-domain URL
    client.evaluate = AsyncMock(
        return_value={
            "selector": ".product",
            "total": 1,
            "items": [
                {
                    "index": 0,
                    "title": "Product Title",
                    "url": "https://ad-network.com/track/product",
                    "snippet": None,
                    "price": None,
                    "image": None,
                }
            ],
        }
    )

    results = await extractor.extract_results(top_k=1)
    assert len(results) == 1
    # URL is preserved but flagged as off-domain
    assert results[0].attributes.get("url_off_domain") == "true"
