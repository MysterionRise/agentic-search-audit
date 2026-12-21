"""Playwright MCP transport.

``@playwright/mcp --extension`` attaches to the user's tabs through the official
"Playwright MCP Chrome Extension"; ``--cdp-endpoint`` attaches over CDP; otherwise the
server launches its own browser. The server returns evaluated values in the Result section of its tool response.
"""

import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ...core.types import BridgeMode, BrowserCapabilities
from .capabilities import LAUNCH_CAPABILITIES, real_profile_capabilities
from .mcp_base import McpStdioTransportBase, SessionFactory, parse_json_block
from .node import check_node_version
from .transport import BridgeToolError, BridgeUnsupportedError

logger = logging.getLogger(__name__)

NPM_PACKAGE = "@playwright/mcp@latest"

TOOL_MAP = {
    "navigate": "browser_navigate",
    "evaluate": "browser_evaluate",
    "press_key": "browser_press_key",
    "screenshot": "browser_take_screenshot",
    "resize": "browser_resize",
    "tabs": "browser_tabs",
    "snapshot": "browser_snapshot",
}


class PlaywrightMcpTransport(McpStdioTransportBase):
    """Drives a browser through ``@playwright/mcp`` over stdio (experimental)."""

    name = "playwright_mcp"
    not_ready_help = (
        "Playwright MCP could not reach a browser. Check that Chrome is installed. For --extension install the "
        '"Playwright MCP Chrome Extension" and keep Chrome open; for a CDP endpoint start '
        "Chrome with --remote-debugging-port and a non-default --user-data-dir."
    )

    def __init__(
        self,
        *,
        mode: BridgeMode = BridgeMode.AUTOCONNECT,
        cdp_endpoint: str | None = None,
        headless: bool = True,
        server_command: str = "npx",
        server_args: list[str] | None = None,
        extra_server_args: list[str] | None = None,
        connect_timeout_s: float = 60.0,
        tool_timeout_s: float = 30.0,
        allow_profile_mutations: bool = False,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.mode = mode
        self.cdp_endpoint = cdp_endpoint
        self.headless = headless
        self.extra_server_args = list(extra_server_args or [])
        self.allow_profile_mutations = allow_profile_mutations
        self._page_open = False
        self._output_dir: TemporaryDirectory[str] | None = None
        self._use_temp_output = server_args is None and not any(
            arg.split("=")[0] == "--output-dir" for arg in self.extra_server_args
        )
        super().__init__(
            server_command=server_command,
            server_args=list(server_args) if server_args is not None else [],
            env=dict(os.environ),
            connect_timeout_s=connect_timeout_s,
            tool_timeout_s=tool_timeout_s,
            session_factory=session_factory,
        )
        if server_args is None:
            self.server_args = self.build_server_args()

    def build_server_args(self) -> list[str]:
        args = ["-y", NPM_PACKAGE]
        if self.mode == BridgeMode.AUTOCONNECT:
            args.append("--extension")
        elif self.mode == BridgeMode.BROWSER_URL:
            args += ["--cdp-endpoint", self.cdp_endpoint or "http://127.0.0.1:9222"]
        elif self.headless:
            args.append("--headless")
        return args + self.extra_server_args

    @property
    def capabilities(self) -> BrowserCapabilities:
        if self.mode == BridgeMode.LAUNCH:
            return LAUNCH_CAPABILITIES
        return real_profile_capabilities(allow_profile_mutations=self.allow_profile_mutations)

    async def open(self) -> None:
        if self._session_factory is None and self.server_command in ("node", "npx"):
            await check_node_version(minimum=(18, 0, 0), server="Playwright MCP")
        if self._use_temp_output:
            self._output_dir = TemporaryDirectory(prefix="search-audit-playwright-mcp-")
            self.server_args = self.build_server_args() + ["--output-dir", self._output_dir.name]
        try:
            await self._start()
            await self._call(TOOL_MAP["tabs"], {"action": "new"}, self.connect_timeout_s)
        except BaseException:
            await self.close()
            raise
        self._page_open = True
        self._page_gone = False

    async def close(self) -> None:
        self._page_open = False
        try:
            await self._stop()
        finally:
            if self._output_dir is not None:
                self._output_dir.cleanup()
                self._output_dir = None

    def page_alive(self) -> bool:
        return self._page_open and not self._page_gone

    async def navigate(self, url: str, timeout_ms: int) -> str:
        await self._call(TOOL_MAP["navigate"], {"url": url}, timeout_ms / 1000 + 10)
        return url

    async def evaluate(self, function_source: str, timeout_s: float) -> Any:
        text = await self._call(TOOL_MAP["evaluate"], {"function": function_source}, timeout_s)
        if text.startswith("### Result\n"):
            body = text.removeprefix("### Result\n").split("\n### ", 1)[0].strip()
            if body == "undefined":
                return None
            try:
                return json.loads(body)
            except ValueError as exc:
                raise BridgeToolError(TOOL_MAP["evaluate"], "Invalid JSON result") from exc
        return parse_json_block(text, tool=TOOL_MAP["evaluate"])

    async def press_key(self, key: str) -> None:
        await self._call(TOOL_MAP["press_key"], {"key": key})

    async def type_into_focused(self, text: str) -> None:
        for char in text:
            await self._call(TOOL_MAP["press_key"], {"key": char})

    async def click_at(self, x: float, y: float) -> None:
        raise BridgeUnsupportedError("playwright_mcp clicks by snapshot ref, not coordinates")

    async def screenshot(self, output_path: Path, full_page: bool) -> Path:
        result = await self._call_raw(
            TOOL_MAP["screenshot"],
            {"fullPage": full_page, "type": "png"},
            self.tool_timeout_s * 2,
        )
        for item in getattr(result, "content", None) or []:
            if getattr(item, "type", None) == "image" and getattr(item, "data", None):
                import base64

                output_path.write_bytes(base64.b64decode(item.data))
                return output_path
        raise BridgeToolError(TOOL_MAP["screenshot"], f"no file written to {output_path}")

    async def set_viewport(self, width: int, height: int) -> None:
        await self._call(TOOL_MAP["resize"], {"width": width, "height": height})

    async def new_tab(self, url: str) -> None:
        await self._call(TOOL_MAP["tabs"], {"action": "new"})
        await self.navigate(url, 30000)
        self._page_gone = False

    async def snapshot(self) -> str:
        return await self._call(TOOL_MAP["snapshot"], {})

    async def set_user_agent(self, user_agent: str) -> None:
        raise BridgeUnsupportedError("playwright_mcp cannot override the user agent")

    async def clear_cookies(self) -> None:
        raise BridgeUnsupportedError("playwright_mcp cookie clearing is not wired")

    async def set_proxy(self, proxy_url: str) -> None:
        raise BridgeUnsupportedError("playwright_mcp proxies are set on the server command line")
