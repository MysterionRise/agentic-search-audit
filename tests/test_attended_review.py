import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from agentic_search_audit.browser import claude_chrome, claude_hook
from agentic_search_audit.browser.bridge.playwright_mcp import PlaywrightMcpTransport
from agentic_search_audit.core.orchestrator import SearchAuditOrchestrator
from agentic_search_audit.core.types import AuditConfig, AuditRecord, Query
from agentic_search_audit.report.triage import replay
from tests.helpers import make_fqi_judge_score


def observed(work: Path, answer: dict, url="https://example.com/search") -> None:
    content = quote(json.dumps({"url": url, "text": "Blue tile"}, separators=(",", ":")), safe="")
    claude_hook.receive(
        work,
        {
            "tool_name": "mcp__claude-in-chrome__javascript_tool",
            "tool_input": {"text": claude_hook.PAGE_PROBE, "tabId": 7},
            "tool_response": [{"type": "text", "text": "ASA_PAGE:" + content}],
        },
    )
    claude_hook.receive(
        work,
        {
            "tool_name": "mcp__claude-in-chrome__computer",
            "tool_input": {"action": "screenshot", "tabId": 7},
            "tool_response": [
                {
                    "type": "image",
                    "source": {"data": base64.b64encode(b"\xff\xd8\xfftest").decode()},
                }
            ],
        },
    )
    claude_hook.receive(
        work, {"hook_event_name": "Stop", "last_assistant_message": json.dumps(answer)}
    )


def test_capture_provenance_and_replay(tmp_path):
    query = Query(id="../q1", text="tile", origin="predefined")
    work = tmp_path / "session"
    work.mkdir()
    observed(work, {"status": "results", "items": [{"rank": 7, "title": "Blue tile"}]})
    captured = claude_chrome._capture_result(work, tmp_path, "https://example.com", query, 10)
    assert captured.items[0].rank == 1
    assert Path(captured.page.screenshot_path).is_file()
    score = make_fqi_judge_score(
        results_relevance_score=1, evidence=[{"rank": 1, "reason": "Wrong color"}]
    )
    record = AuditRecord(
        site="https://example.com",
        query=query,
        page=captured.page,
        items=captured.items,
        judge=score,
    )
    failed = record.model_dump(mode="json")
    failed["query"]["id"] = "q2"
    failed["judge"].pop("status")
    failed["judge"]["rationale"] = "LLM evaluation failed: service unavailable"
    (tmp_path / "audit.jsonl").write_text(record.model_dump_json() + "\n" + json.dumps(failed))
    assert replay(tmp_path).exists()
    queue = json.loads((tmp_path / "review-queue.json").read_text())
    assert queue["scored"] == 1 and queue["mean_fqi"] == score.fqi
    assert [e["priority"] for e in queue["queries"]] == ["High", "Operational"]
    assert set(queue["queries"][0]["evidence"]) == {"Action trace", "Screenshot", "Page evidence"}
    with pytest.raises(claude_chrome.CaptureError, match="another site"):
        claude_chrome._capture_result(work, tmp_path, "https://other.example", query, 10)


@pytest.mark.parametrize("kind", ["permission_denied", "disconnected"])
async def test_capture_failure_resumes_through_orchestrator(tmp_path, monkeypatch, kind):
    query = Query(id="q1", text="tile", origin="predefined")
    config = AuditConfig.model_validate(
        {
            "site": {"url": "https://example.com"},
            "run": {"browser_backend": "claude_in_chrome", "throttle_rps": 0},
            "llm": {"provider": "openai", "api_key": "unit-test"},
        }
    )
    monkeypatch.setattr(SearchAuditOrchestrator, "_check_compliance", AsyncMock())
    monkeypatch.setattr(SearchAuditOrchestrator, "_run_expert_panel", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "agentic_search_audit.judge.SearchQualityJudge.preflight", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(claude_chrome, "preflight", AsyncMock())
    fn = AsyncMock(side_effect=claude_chrome.CaptureError(kind, "operator attention needed"))
    monkeypatch.setattr(claude_chrome, "capture", fn)
    assert await SearchAuditOrchestrator(config, [query], tmp_path).run() == []
    assert json.loads((tmp_path / "failures.jsonl").read_text())["error_kind"] == kind
    work = tmp_path / "session"
    work.mkdir()
    observed(work, {"status": "no_results", "reason": "No matches", "items": []})
    captured = claude_chrome._capture_result(work, tmp_path, str(config.site.url), query, 10)
    fn.side_effect = None
    fn.return_value = captured
    monkeypatch.setattr(
        "agentic_search_audit.judge.SearchQualityJudge.evaluate",
        AsyncMock(return_value=make_fqi_judge_score()),
    )
    assert len(await SearchAuditOrchestrator(config, [query], tmp_path).run()) == 1
    assert len(await SearchAuditOrchestrator(config, [query], tmp_path).run()) == 1
    assert fn.await_count == 2
    assert json.loads((tmp_path / "review-queue.json").read_text())["attempted"] == 1


def test_partial_page_output():
    page = claude_hook.decode_page(
        quote('{"url":"https://example.com","text":"visible text [TRUNCATED]')
    )
    assert page == {"url": "https://example.com", "text": "visible text  [truncated]"}
    assert claude_hook.decode_page("%7B%22url%22") is None


async def test_playwright_mcp_observed_result(monkeypatch):
    transport = PlaywrightMcpTransport()
    monkeypatch.setattr(
        transport,
        "_call",
        AsyncMock(
            return_value='### Result\n{"count":2}\n### Ran Playwright code\n```js\nanything\n```'
        ),
    )
    assert await transport.evaluate("() => ({count:2})", 1) == {"count": 2}


def test_blinded_review_uses_only_labeled_holdout(tmp_path):
    from scripts.review_pilot import case_id, run

    cases, manifest, labels = [], [], {}
    for i in range(40):
        query = Query(id=f"q{i}", text=f"tile {i}", origin="predefined")
        site = "https://example.com"
        evidence = tmp_path / "snapshot.html"
        evidence.write_text("Blue tile")
        record = AuditRecord.model_validate(
            {
                "site": site,
                "query": query,
                "page": {
                    "url": site,
                    "final_url": site,
                    "html_path": str(evidence),
                    "screenshot_path": "",
                    "result_state": "results",
                },
                "items": [{"rank": 1, "title": "Blue tile"}],
                "judge": make_fqi_judge_score(
                    evidence=[{"rank": 1, "reason": "Example rank citation"}]
                ),
            }
        )
        cases.append(record.model_dump_json())
        split = "holdout" if i % 2 else "calibration"
        manifest.append(
            {"source_run": "runs/example.com/test", "query": query.text, "split": split}
        )
        if split == "holdout":
            labels[case_id(site, query.text)] = "actionable"
    (tmp_path / "audit.jsonl").write_text("\n".join(cases))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    run(tmp_path, None)
    blind = (tmp_path / "holdout-review.html").read_text()
    assert blind.count("<select ") == 20 and "Example rank citation" not in blind
    votes = tmp_path / "labels.json"
    votes.write_text(json.dumps(labels))
    run(tmp_path, votes)
    stats = json.loads((tmp_path / "holdout-results.json").read_text())
    assert (
        stats["review_queue"]["confirmed_actionable"]
        == stats["lowest_fqi"]["confirmed_actionable"]
        == 10
    )
    labels.pop(next(iter(labels)))
    votes.write_text(json.dumps(labels))
    with pytest.raises(ValueError, match="20 holdout"):
        run(tmp_path, votes)
