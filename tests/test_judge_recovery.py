"""Recovery must reuse the saved evidence, without browser traffic or synthetic scores."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentic_search_audit.cli.main import main_async
from agentic_search_audit.core.orchestrator import CapturedQuery, SearchAuditOrchestrator
from agentic_search_audit.core.types import (
    AuditConfig,
    AuditRecord,
    JudgeScore,
    LLMConfig,
    PageArtifacts,
    Query,
    ResultItem,
)
from agentic_search_audit.judge import SearchQualityJudge
from agentic_search_audit.judge.rescore import eligible, rescore_run
from agentic_search_audit.report.triage import replay
from tests.helpers import make_fqi_judge_score


def config():
    return AuditConfig.model_validate(
        {
            "site": {"url": "https://example.org"},
            "llm": {
                "provider": "vllm",
                "base_url": "http://localhost:8000/v1",
                "model": "judge-test",
            },
        }
    )


def record(key="q1", state="results"):
    return AuditRecord(
        site="https://example.com/fr/",
        query=Query(id=key, text="chaussures", lang="fr", origin="predefined"),
        items=[ResultItem(rank=1, title="Chaussures", price="€29")] if state == "results" else [],
        page=PageArtifacts(
            url="https://example.com/fr/",
            final_url="https://example.com/fr/search",
            html_path="old/html_snapshots/page.html",
            screenshot_path="",
            result_state=state,
        ),
        judge=JudgeScore.unscored("HTTP 404"),
    )


def save(source, *records):
    (source / "html_snapshots").mkdir()
    (source / "html_snapshots/page.html").write_text("private raw HTML")
    path = source / "audit.jsonl"
    path.write_text("".join(r.model_dump_json() + "\n" for r in records))
    return path.read_bytes()


async def test_cli_recovers_only_usable_unscored_rows(tmp_path, monkeypatch):
    success = record("ok")
    success.judge = make_fqi_judge_score()
    original = save(
        tmp_path,
        record(),
        record("q2", "no_results"),
        record("q3", "extraction_failed"),
        record("q4", "unknown"),
        success,
    )
    output = tmp_path / "new"
    evaluate = AsyncMock(
        return_value=make_fqi_judge_score(
            results_relevance_score=1, evidence=[{"rank": 1, "reason": "Check material"}]
        )
    )
    monkeypatch.setattr(SearchQualityJudge, "evaluate", evaluate)
    monkeypatch.setattr(SearchQualityJudge, "preflight", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sys.modules["agentic_search_audit.cli.main"],
        "run_audit",
        AsyncMock(side_effect=AssertionError("no browser")),
    )
    monkeypatch.setattr(
        sys, "argv", ["search-audit", "--rescore-run", str(tmp_path), "--output", str(output)]
    )
    assert await main_async() == 0
    assert evaluate.await_count == 2
    first = evaluate.await_args_list[0].kwargs
    assert (first["locale"], first["site_name"], first["html_content"]) == (
        "fr",
        "https://example.com/fr/",
        "",
    )
    assert first["results"][0].price == "€29"
    assert (tmp_path / "audit.jsonl").read_bytes() == original
    rows = [
        AuditRecord.model_validate_json(s)
        for s in (output / "audit.jsonl").read_text().splitlines()
    ]
    assert [r.judge.status for r in rows] == ["ok", "ok", "skipped", "skipped", "ok"]
    assert rows[-1].judge == success.judge
    meta = json.loads((output / "judge-source.json").read_text())
    assert meta["created_at"] and meta["rubric_version"] == "2.1" and meta["model"]
    assert (meta["rescored"], meta["ineligible"], meta["preserved"]) == (2, 2, 1)
    queue = json.loads((output / "review-queue.json").read_text())
    assert queue["scored"] == 3 and queue["capture_failures"] == 1
    assert queue["judge_failures"] == 0
    assert all((output / q["evidence"]["Page evidence"]).is_file() for q in queue["queries"])
    assert (output / "report.html").is_file()
    assert await main_async() == 1
    assert evaluate.await_count == 2


async def test_rescore_all_preserves_source_with_failed_judge(tmp_path, monkeypatch):
    success = record()
    success.judge = make_fqi_judge_score()
    original = save(tmp_path, success)
    monkeypatch.setattr(SearchQualityJudge, "preflight", AsyncMock(return_value=None))
    monkeypatch.setattr(SearchQualityJudge, "evaluate", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(ValueError, match="No eligible"):
        await rescore_run(tmp_path, config())
    output, failed = await rescore_run(tmp_path, config(), rescore_all=True)
    assert failed == 1 and output.parent == tmp_path / "rescored"
    assert (tmp_path / "audit.jsonl").read_bytes() == original
    queue = json.loads((output / "review-queue.json").read_text())
    assert queue["judge_failures"] == 1 and queue["mean_fqi"] is None


async def test_no_output_when_judge_is_unavailable(tmp_path, monkeypatch):
    save(tmp_path, record())
    monkeypatch.setattr(SearchQualityJudge, "preflight", AsyncMock(return_value="HTTP 401"))
    with pytest.raises(ValueError, match="HTTP 401"):
        await rescore_run(tmp_path, config())
    assert not (tmp_path / "rescored").exists()


def test_legacy_dual_failure_prioritizes_capture(tmp_path):
    save(tmp_path, record("q3", "extraction_failed"))
    replay(tmp_path)
    queue = json.loads((tmp_path / "review-queue.json").read_text())
    assert queue["capture_failures"] == 1 and queue["judge_failures"] == 0
    assert "Extraction" in queue["queries"][0]["reason"]


def test_placeholder_titles_do_not_count_as_captures():
    row = record()
    row.items[0].title = "Untitled"
    row.items[0].snippet = "<"
    assert not eligible(row)


async def test_preflight_stops_scoring_for_missing_local_model(monkeypatch):
    judge = SearchQualityJudge(config().llm)
    client = Mock()
    client.with_options.return_value.models.list = AsyncMock(return_value=SimpleNamespace(data=[]))
    judge.client = client
    call = AsyncMock()
    monkeypatch.setattr(judge, "_call_llm", call)
    assert "judge-test" in await judge.preflight()
    result = await judge.evaluate(record().query, [], "", "", "example.com")
    assert result.status == "failed"
    call.assert_not_awaited()


@pytest.mark.parametrize("status,blocked", [(401, True), (403, True), (405, False)])
async def test_discovery_permissions(status, blocked):
    judge = SearchQualityJudge(config().llm)
    exc = RuntimeError("response body")
    exc.status_code = status
    judge.client = Mock()
    judge.client.with_options.return_value.models.list = AsyncMock(side_effect=exc)
    reason = await judge.preflight()
    assert bool(reason) == blocked
    assert "response body" not in (reason or "")


async def test_missing_credentials_still_saves_capture(tmp_path, monkeypatch):
    cfg = config()
    cfg.llm = LLMConfig(provider="openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    r = record()
    orch = SearchAuditOrchestrator(cfg, [r.query], tmp_path, client=AsyncMock())
    orch._init_components()
    captured = CapturedQuery(r.query, r.items, r.page, "", r.page.final_url)
    saved = await orch._judge_query(captured)
    assert saved.items == r.items and saved.judge.status == "failed"
    assert not saved.has_quality_score
    captured.page.result_state = "extraction_failed"
    assert (await orch._judge_query(captured)).judge.status == "skipped"
