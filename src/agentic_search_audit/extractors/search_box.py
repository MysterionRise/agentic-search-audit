"""Search box detection and interaction."""

import asyncio
import json
import logging
import re

from ..browser._js import coerce_int
from ..core.types import BrowserClient, LLMConfig, ResultsConfig, SearchConfig
from .intelligent_finder import IntelligentSearchBoxFinder

logger = logging.getLogger(__name__)


def _is_click_blocked(exc: BaseException) -> bool:
    """True when a click failed because another element covers the target.

    Selenium reports "element click intercepted"; Playwright times out with
    "<element> intercepts pointer events".
    """
    msg = str(exc).lower()
    return "click intercepted" in msg or "intercepts pointer events" in msg


# Pattern to validate CSS selectors - only allow safe characters
# This prevents JavaScript injection via malicious selectors
CSS_SELECTOR_PATTERN = re.compile(r'^[a-zA-Z0-9_\-\[\]="\'\.#:,\s\*\(\)>+~^$|]+$')


def sanitize_css_selector(selector: str) -> str:
    """Sanitize a CSS selector to prevent JavaScript injection.

    Args:
        selector: CSS selector to sanitize

    Returns:
        Sanitized selector

    Raises:
        ValueError: If selector contains potentially dangerous characters
    """
    if not selector or not isinstance(selector, str):
        raise ValueError("Invalid selector: must be a non-empty string")

    # Remove any null bytes or control characters
    selector = selector.replace("\x00", "").strip()

    # Check against whitelist pattern
    if not CSS_SELECTOR_PATTERN.match(selector):
        raise ValueError(f"Invalid CSS selector: contains disallowed characters: {selector!r}")

    # Additional checks for potential injection patterns
    dangerous_patterns = [
        "javascript:",
        "data:",
        "<script",
        "</script",
        "onerror",
        "onload",
        "onclick",
        "onmouse",
        "onfocus",
        "onblur",
        "eval(",
        "expression(",
    ]

    selector_lower = selector.lower()
    for pattern in dangerous_patterns:
        if pattern in selector_lower:
            raise ValueError(f"Invalid CSS selector: contains dangerous pattern: {pattern}")

    return selector


_TRIGGERS = [
    'button[aria-label="Search" i]',
    'button[aria-label*="open search" i]',
    'button[aria-label*="recherch" i]',
    'summary[aria-label*="search" i]',
    'summary[class*="search" i]',
    "a.search-drawer-button",
    ".search-icon-item",
    'button[aria-controls*="search" i]',
    '[role="button"][aria-label="search" i]',
    '[role="button"][aria-label^="open" i][aria-label*="search" i]',
]

# Return a selector for the actual visible node. A selector shared by desktop and
# mobile controls would otherwise focus the first (often hidden) duplicate.
_ACTIONABLE = r"""((selectors, input) => {
  for (const sel of selectors) {
    let nodes;
    try { nodes = document.querySelectorAll(sel); } catch { continue; }
    for (const el of nodes) {
      if (input && (!el.matches('input,textarea') || el.readOnly)) continue;
      if (el.matches(':disabled') || el.closest('[inert],[aria-disabled=true]')) continue;
      const rect = el.getBoundingClientRect();
      if (!rect.width || !rect.height || rect.right <= 0 || rect.left >= innerWidth ||
          rect.bottom <= 0 || getComputedStyle(el).pointerEvents === 'none') continue;
      if (el.checkVisibility ? !el.checkVisibility({opacityProperty:true,visibilityProperty:true})
                             : getComputedStyle(el).visibility !== 'visible') continue;
      // Some sticky headers leave aria-hidden on a menu that is actually clickable.
      if (el.closest('[aria-hidden=true]') &&
          !el.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2))) continue;
      if (nodes.length === 1) return sel;
      const path = [];
      for (let n = el; n && n.parentElement; n = n.parentElement) {
        path.unshift(n.localName + ':nth-child(' + (1 + Array.prototype.indexOf.call(n.parentElement.children, n)) + ')');
      }
      return 'html > ' + path.join(' > ');
    }
  }
  return null;
})(__SELECTORS__, __INPUT__)"""

# Only a navigation, changed result content, or a new visible empty state counts.
# Ignore autocomplete listboxes, marketing banners and pre-existing homepage grids.
_SEARCH_STATE = r"""((selectors) => {
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible'
    && !e.closest('[hidden],[aria-hidden=true],[role=listbox],predictive-search');
  const text = e => (e.innerText || '').trim().slice(0,200);
  const rows = [];
  for (const sel of selectors) {
    try {
      for (const e of document.querySelectorAll(sel)) {
        if (visible(e) && text(e)) rows.push(text(e));
        if (rows.length >= 5) break;
      }
    } catch { continue; }
    if (rows.length >= 5) break;
  }
  const empty = (document.querySelector('main, [role=main]') || document.body).innerText
    .match(/\b(?:no results|no items found|0 results|0 products found|nothing found|aucun résultat)\b/i);
  return {url:location.href, results:rows, empty:empty && empty[0]};
})(__SELECTORS__)"""


class SearchBoxFinder:
    """Finds and interacts with search input boxes."""

    def __init__(
        self,
        client: BrowserClient,
        config: SearchConfig,
        llm_config: LLMConfig,
        use_intelligent_fallback: bool = True,
        results_config: ResultsConfig | None = None,
    ):
        """Initialize search box finder.

        Args:
            client: Browser client (Playwright or MCP)
            config: Search configuration
            llm_config: LLM configuration for vision-based detection
            use_intelligent_fallback: Use LLM-based detection if CSS selectors fail
        """
        self.client = client
        self.config = config
        # A site can pick a cheaper or more capable vision model for search-box detection
        if config.intelligent_detection_model:
            llm_config = llm_config.model_copy(update={"model": config.intelligent_detection_model})
        self.llm_config = llm_config
        self.use_intelligent_fallback = use_intelligent_fallback
        self._intelligent_finder: IntelligentSearchBoxFinder | None = None

        results = results_config or ResultsConfig()
        selectors = [
            *results.item_selectors,
            *results.no_results_selectors,
            '[role="dialog"] [class*="product-grid"]',
            ".search-results",
            "#search-results",
        ]
        self._state_js = _SEARCH_STATE.replace("__SELECTORS__", json.dumps(selectors))
        self._opened = False
        self.failure_reason = ""

    async def _probe(self, selectors: list[str], *, inputs: bool = True) -> str | None:
        script = _ACTIONABLE.replace("__INPUT__", json.dumps(inputs)).replace(
            "__SELECTORS__", json.dumps(selectors)
        )
        try:
            value = await self.client.evaluate(script)
            if isinstance(value, str) and (value in selectors or value.startswith("html > ")):
                return sanitize_css_selector(value)
        except Exception as exc:
            logger.debug("Search control probe failed: %s", exc)
        return None

    async def find_search_box(self) -> str | None:
        """Prefer an open input, then a configured or accessible search trigger."""
        self._opened = False
        selector = await self._probe(self.config.input_selectors)
        if selector:
            return selector
        triggers = (
            [self.config.trigger_selector] if self.config.trigger_selector else []
        ) + _TRIGGERS
        trigger = await self._probe(triggers, inputs=False)
        if trigger and await self._click_trigger(trigger):
            self._opened = True
            for _ in range(8):
                selector = await self._probe(self.config.input_selectors)
                if selector:
                    return selector
                await asyncio.sleep(0.2)
        if self.use_intelligent_fallback:
            return await self._intelligent_find()
        return None

    async def _changed(self, before: object) -> bool:
        if not isinstance(before, dict):
            return False
        for _ in range(12):
            await asyncio.sleep(0.35)
            try:
                state = await self.client.evaluate(self._state_js)
            except Exception:
                continue  # The execution context may disappear during navigation.
            if isinstance(state, dict) and any(
                state.get(k) and state[k] != before.get(k) for k in ("url", "results", "empty")
            ):
                return True
        return False

    async def _intelligent_find(self) -> str | None:
        """Use LLM to intelligently find the search box.

        Returns:
            CSS selector of found search box, or None if not found
        """
        try:
            # Initialize intelligent finder if needed
            if not self._intelligent_finder:
                self._intelligent_finder = IntelligentSearchBoxFinder(
                    self.client, llm_config=self.llm_config
                )

            # Find search box using LLM
            result = await self._intelligent_finder.find_search_box()

            if not result or not result.get("selectors"):
                return None

            # Validate and use the suggested selectors
            for selector in result["selectors"]:
                if isinstance(selector, str) and (resolved := await self._probe([selector])):
                    logger.info(f"LLM found valid search box: {selector}")

                    # Update config with discovered strategy
                    if result.get("submit_strategy"):
                        self.config.submit_strategy = result["submit_strategy"]
                    if result.get("submit_selector"):
                        self.config.submit_selector = result["submit_selector"]

                    return resolved

            logger.warning("LLM suggested selectors but none were valid")
            return None

        except Exception as e:
            logger.error(f"Intelligent search box detection failed: {e}")
            return None

    async def _click_trigger(self, trigger: str | None = None) -> bool:
        """Click the trigger selector to reveal the search input (for overlay-style search).

        Returns:
            True if trigger was clicked and an input appeared, False on failure.
        """
        trigger = trigger or self.config.trigger_selector
        if not trigger:
            return True  # nothing to do

        try:
            safe_trigger = sanitize_css_selector(trigger)
        except ValueError as e:
            logger.error(f"Invalid trigger_selector: {e}")
            return False

        logger.info(f"Clicking search trigger: {safe_trigger}")
        try:
            await self.client.click(safe_trigger)
        except Exception as e:
            logger.error(f"Failed to click trigger_selector '{safe_trigger}': {e}")
            return False

        try:
            await self.client.wait_for_selector(
                ", ".join(self.config.input_selectors), timeout=2500, visible=True
            )
        except Exception:
            pass  # The probe resolves duplicate inputs even when the first is hidden.
        return True

    async def submit_search(self, query_text: str, *, selector: str | None = None) -> bool:
        """Submit and require observable evidence that the search took effect."""
        self.failure_reason = ""
        search_selector = selector or await self.find_search_box()
        if not search_selector:
            self.failure_reason = "no actionable search input after checking search controls"
            logger.error(self.failure_reason)
            return False

        try:
            # Sanitize selector to prevent JavaScript injection
            try:
                safe_selector = sanitize_css_selector(search_selector)
            except ValueError as e:
                logger.error(f"Invalid search selector: {e}")
                return False

            # json.dumps output is a valid JS string literal, so the selector is safe to embed
            sel_js = json.dumps(safe_selector)
            before = await self.client.evaluate(self._state_js)

            # Clear any existing text using multiple approaches for reliability
            # 1. Set value to empty (works for simple inputs)
            await self.client.evaluate(
                f"(function() {{ const el = document.querySelector({sel_js});"
                f" if (el) el.value = ''; return !!el; }})()"
            )
            # 2. Also dispatch input event for React/Angular frameworks
            await self.client.evaluate(f"""
                (function() {{
                    const input = document.querySelector({sel_js});
                    if (input) {{
                        input.value = "";
                        input.dispatchEvent(new Event("input", {{ bubbles: true }}));
                        input.dispatchEvent(new Event("change", {{ bubbles: true }}));
                    }}
                }})()
            """)
            # 3. Click to focus and use keyboard shortcuts as fallback
            try:
                await self.client.click(safe_selector)
            except Exception as click_err:
                if _is_click_blocked(click_err):
                    logger.warning(
                        "Click intercepted by overlay — force-removing overlays and retrying"
                    )
                    await self._force_remove_overlays()
                    await asyncio.sleep(0.5)
                    try:
                        await self.client.click(safe_selector)
                    except Exception as retry_err:
                        if _is_click_blocked(retry_err):
                            logger.warning(
                                "Click still intercepted — using JavaScript click as fallback"
                            )
                            await self.client.evaluate(
                                f"(function() {{ const el = document.querySelector({sel_js});"
                                f" if (el) el.click(); return !!el; }})()"
                            )
                        else:
                            raise
                else:
                    raise
            await asyncio.sleep(0.2)
            # A search launcher can transfer focus to a second input in an overlay.
            transferred = await self.client.evaluate(f"""(() => {{
                const el = document.activeElement;
                return el !== document.querySelector({sel_js}) &&
                    el?.matches('input[type=search],input[role=searchbox],input[name=q]');
            }})()""")
            if transferred is True:
                focused = await self._probe(["input:focus"])
                if not focused:
                    self.failure_reason = "search overlay did not expose an editable input"
                    return False
                safe_selector = focused
                sel_js = json.dumps(focused)
                self._opened = True
            # Select all and delete using keyboard
            await self.client.evaluate(
                f"(function() {{ const el = document.querySelector({sel_js});"
                f" if (el && el.select) el.select(); return !!el; }})()"
            )
            await self.client.press_key("Backspace")
            await asyncio.sleep(0.2)

            # Type query
            try:
                await self.client.type_text(safe_selector, query_text, delay=30)
            except Exception as type_err:
                if _is_click_blocked(type_err):
                    logger.warning("type_text intercepted by overlay — using JS input fallback")
                    text_js = json.dumps(query_text)
                    await self.client.evaluate(f"""
                        (function() {{
                            var el = document.querySelector({sel_js});
                            if (el) {{
                                el.focus();
                                el.value = {text_js};
                                el.dispatchEvent(new Event("input", {{bubbles: true}}));
                                el.dispatchEvent(new Event("change", {{bubbles: true}}));
                            }}
                        }})()
                    """)
                else:
                    raise

            # Wait for autocomplete to load (many search boxes have autocomplete)
            await asyncio.sleep(1.0)

            # Escape dismisses autocomplete, but would also close a search drawer.
            drawer = self._opened or await self.client.evaluate(
                f"""!!document.querySelector({sel_js})?.closest(
                     'dialog,details,[role="dialog"],[class*="drawer" i],[class*="modal" i]')"""
            )
            if not drawer:
                await self.client.press_key("Escape")
                await asyncio.sleep(0.3)
            ready = await self.client.evaluate(f"""(() => {{
                    const input = document.querySelector({sel_js});
                    return !!input && !!input.getClientRects().length && !input.disabled &&
                        input.value === {json.dumps(query_text)};
                }})()""")
            if ready is not True:
                self.failure_reason = "search input disappeared or did not retain the query"
                return False

            # Submit based on strategy
            if self.config.submit_strategy == "enter":
                logger.debug("Submitting search with Enter key")
                # Focus the input element first
                await self.client.evaluate(f"""
                    (function() {{
                        const input = document.querySelector({sel_js});
                        if (input) {{
                            input.focus();
                            return true;
                        }}
                        return false;
                    }})()
                """)
                await asyncio.sleep(0.3)
                # Use native MCP press_key for Enter
                await self.client.press_key("Enter")

            elif self.config.submit_strategy == "clickSelector" and self.config.submit_selector:
                logger.debug(f"Submitting search by clicking {self.config.submit_selector}")
                await self.client.click(self.config.submit_selector)

            else:
                logger.error(f"Invalid submit strategy: {self.config.submit_strategy}")
                return False

            if await self._changed(before):
                return True
            if self.config.submit_strategy == "enter":
                # Only retry a search form that still contains the requested text.
                retried = await self.client.evaluate(f"""(() => {{
                    const el = document.querySelector({sel_js});
                    if (!el?.form || el.value !== {json.dumps(query_text)} ||
                        !el.form.matches('[role=search], [action*="search" i]')) return false;
                    el.form.requestSubmit();
                    return true;
                }})()""")
                if retried is True and await self._changed(before):
                    return True
            self.failure_reason = (
                "no navigation, changed results or visible empty state after submit"
            )
            logger.warning(self.failure_reason)
            return False

        except Exception as e:
            self.failure_reason = f"search interaction failed: {e}"
            logger.error(self.failure_reason)
            return False

    async def _force_remove_overlays(self) -> int:
        """Force-hide modal overlays blocking interaction via JavaScript.

        Uses display:none instead of remove() to avoid breaking page structure.
        Also removes any body scroll locks that overlays may have set.

        Returns:
            Number of overlays hidden
        """
        try:
            result = await self.client.evaluate("""
                (function() {
                    var hidden = 0;
                    // Target specific marketing/promo overlay patterns
                    var selectors = [
                        '.modal-overlay.marketing-popup',
                        '.modal-overlay.newsletter-popup',
                        '.modal-overlay.promo-popup',
                        '[class*="marketing-popup"]',
                        '[class*="newsletter-popup"]',
                        '[class*="promo-popup"]',
                        '[class*="signup-modal"]',
                        '[class*="email-capture"]',
                        '[class*="email-popup"]',
                        '[class*="popup-overlay"]',
                        '[class*="authDialog"]',
                        '[class*="auth-dialog"]',
                        '[class*="auth-modal"]',
                        '[class*="login-modal"]',
                        '[class*="signin-modal"]',
                        '[data-testid="modal-dialog"]',
                        '[data-testid="modal-overlay"]',
                        '[class*="controls-overlay"]'
                    ];
                    for (var i = 0; i < selectors.length; i++) {
                        var elements = document.querySelectorAll(selectors[i]);
                        for (var j = 0; j < elements.length; j++) {
                            var el = elements[j];
                            var rect = el.getBoundingClientRect();
                            if (!el.querySelector('input[type=search],input[name=q],[role=search]') &&
                                rect.width > 200 && rect.height > 200) {
                                el.style.display = 'none';
                                hidden++;
                            }
                        }
                    }
                    // Also hide any generic .modal-overlay that has high z-index AND
                    // fixed/absolute position (require both to avoid false positives)
                    var overlays = document.querySelectorAll('.modal-overlay');
                    for (var k = 0; k < overlays.length; k++) {
                        var ov = overlays[k];
                        var style = window.getComputedStyle(ov);
                        var zIndex = parseInt(style.zIndex) || 0;
                        var isOverlay = zIndex > 100
                            && (style.position === 'fixed' || style.position === 'absolute');
                        if (isOverlay && !ov.querySelector('input[type=search],input[name=q],[role=search]')) {
                            ov.style.display = 'none';
                            hidden++;
                        }
                    }
                    // Only clear body scroll lock if we actually hid overlays
                    if (hidden > 0) {
                        document.body.style.overflow = '';
                        document.body.style.position = '';
                        document.documentElement.style.overflow = '';
                    }
                    return hidden;
                })()
            """)
            count = coerce_int(result)
            if count > 0:
                logger.info(f"Force-hidden {count} blocking overlay(s)")
            return count
        except Exception as e:
            logger.debug(f"Force overlay removal failed: {e}")
            return 0

    async def get_search_suggestions(self) -> list[str]:
        """Get search suggestions if available (for future use).

        Returns:
            List of suggestion texts
        """
        # Common selectors for search suggestions
        suggestion_selectors = [
            '[role="option"]',
            ".search-suggestion",
            '[data-testid*="suggestion"]',
            ".autocomplete-item",
        ]

        suggestions = []
        for selector in suggestion_selectors:
            elements = await self.client.query_selector_all(selector)
            if elements:
                for elem in elements:
                    text = await self.client.get_element_text(selector)
                    if text:
                        suggestions.append(text)
                break

        return suggestions
