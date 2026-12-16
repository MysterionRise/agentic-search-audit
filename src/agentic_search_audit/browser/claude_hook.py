"""Run-scoped Claude Code hook. Only browser action names and final page evidence persist."""

import base64
import json
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote

PAGE_PROBE = (
    '"ASA_PAGE:" + encodeURIComponent(JSON.stringify({url: location.href, '
    "text: document.body.innerText.slice(0, 4000)}))"
)


def blocks(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [block for item in value for block in blocks(item)]
    if isinstance(value, dict):
        if value.get("type") in ("text", "image"):
            return [value]
        return [block for item in value.values() for block in blocks(item)]
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    return []


def publish(path: Path, value: str) -> None:
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as temp:
        temp.write(value)
    Path(temp.name).replace(path)


def read_session(out: Path, transcript: Path) -> None:
    """Read this session’s Chrome tool calls and their corresponding results."""
    calls: dict[str, dict[str, Any]] = {}
    with transcript.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("isSidechain") or entry.get("type") not in {"assistant", "user"}:
                continue
            content = entry.get("message", {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") == "tool_use" and block["name"].startswith(
                    "mcp__claude-in-chrome__"
                ):
                    calls[block["id"]] = block
                elif block.get("type") == "tool_result" and not block.get("is_error"):
                    call = calls.pop(block["tool_use_id"], None)
                    if call:
                        receive(
                            out,
                            {
                                "tool_name": call["name"],
                                "tool_input": call["input"],
                                "tool_response": block["content"],
                                "hook_event_name": "ToolResult",
                            },
                        )


def decode_page(encoded: str) -> dict[str, str] | None:
    # Chrome can truncate tool output mid-string. The fully captured URL still establishes
    # provenance; preserve the visible text prefix and mark the truncation explicitly.
    raw = unquote(encoded)
    try:
        page, _ = json.JSONDecoder().raw_decode(raw)
        return {"url": page["url"], "text": page["text"]}
    except (ValueError, KeyError, TypeError):
        match = re.match(r'^\{"url":("(?:\\.|[^"\\])*"),"text":"(.*)$', raw, re.S)
        if not match:
            return None
        prefix = match[2].split("[TRUNCATED]")[0].rstrip("\\")
        while prefix:
            try:
                return {
                    "url": json.loads(match[1]),
                    "text": json.loads('"' + prefix + '"') + " [truncated]",
                }
            except ValueError:
                prefix = prefix[:-1]
        return None


def receive(out: Path, event: dict[str, Any]) -> None:
    if event.get("hook_event_name") == "Stop":
        transcript = Path(event.get("transcript_path", ""))
        if transcript.is_file() and not (out / "page.json").is_file():
            read_session(out, transcript)
        publish(out / "answer.json", json.dumps(event.get("last_assistant_message", "")))
        return
    tool = event.get("tool_name", "")
    if not tool.startswith("mcp__claude-in-chrome__"):
        return
    args = event.get("tool_input", {})
    name = tool.removeprefix("mcp__claude-in-chrome__")
    tab = args.get("tabId")
    with (out / "trace.jsonl").open("a", encoding="utf-8") as trace:
        trace.write(
            json.dumps(
                {
                    "tool": name,
                    "tab": tab,
                    "event": event.get("hook_event_name"),
                    "action": args.get("action"),
                    "duration_ms": event.get("duration_ms"),
                }
            )
            + "\n"
        )
    if tab is None:
        return
    content = blocks(event.get("tool_response"))
    if name == "javascript_tool" and args.get("text", "").strip().rstrip(";") == PAGE_PROBE:
        for item in content:
            match = re.search(r"ASA_PAGE:(%7B[^\s\"'`<>]+)", item.get("text", ""))
            if match:
                urltext = decode_page(match[1])
                if urltext:
                    publish(out / "page.json", json.dumps({**urltext, "tab": tab}))
                return
    page = out / "page.json"
    if name == "get_page_text" and page.is_file():
        evidence = json.loads(page.read_text())
        if evidence["tab"] == tab:
            # Carry only page text emitted by a browser tool, never model narration.
            rendered = [str(item.get("text", "")) for item in content if item.get("type") == "text"]
            if rendered:
                evidence["text"] += "\n" + "\n".join(rendered)[:12000]
                publish(page, json.dumps(evidence))
    if name == "computer" and args.get("action") == "screenshot" and page.is_file():
        if json.loads(page.read_text())["tab"] != tab:
            return
        for item in content:
            if item.get("type") == "image":
                source = item.get("source", item)
                data = base64.b64decode(source.get("data", ""), validate=True)
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    (out / "result.png").write_bytes(data)
                elif data.startswith(b"\xff\xd8\xff"):
                    (out / "result.jpg").write_bytes(data)


if __name__ == "__main__":
    receive(Path(sys.argv[1]), json.load(sys.stdin))
