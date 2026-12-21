"""Recover judgments from a single saved audit without starting a browser."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from pydantic import HttpUrl

from ..core.types import AuditConfig, AuditRecord, JudgeScore
from ..report import ReportGenerator
from ..report.triage import evidence_links, load_saved_run
from .judge import SearchQualityJudge
from .rate_limiter import LLMRateLimiter

logger = logging.getLogger(__name__)


def eligible(record: AuditRecord) -> bool:
    """An explicit empty page is evidence. An empty extraction is not."""
    if record.page.result_state == "extraction_failed":
        return False
    if record.page.result_state == "no_results":
        return not record.items
    return any(
        (item.title or "").strip().lower() not in {"", "untitled", "n/a"}
        or len((item.snippet or "").strip()) > 2
        for item in record.items
    )


def _resolve_artifacts(record: AuditRecord, source: Path) -> None:
    """Resolve moved evidence against the original run before writing a new one."""
    links = evidence_links(record, source)
    for field, label in (
        ("screenshot_path", "Screenshot"),
        ("html_path", "Page evidence"),
        ("trace_path", "Action trace"),
    ):
        if label in links:
            setattr(record.page, field, str((source / unquote(links[label])).resolve()))


async def rescore_run(
    source: Path,
    config: AuditConfig,
    *,
    output: Path | None = None,
    rescore_all: bool = False,
    locale: str | None = None,
    generate_pdf: bool = False,
) -> tuple[Path, int]:
    """Write a separate run containing refreshed scores and unchanged valid judgments."""
    records, failures = load_saved_run(source)
    if not records:
        raise ValueError("No captured records in audit.jsonl")
    if len({r.site for r in records}) != 1:
        raise ValueError("Rescore one storefront run at a time")
    now = datetime.now(UTC)
    destination = output or source / "rescored" / now.strftime("%Y%m%dT%H%M%S%fZ")
    if destination.exists():
        raise ValueError(f"Choose a new output directory to preserve existing data: {destination}")
    config = config.model_copy(deep=True)
    config.site.url = HttpUrl(records[0].site)
    usable = [r for r in records if eligible(r)]
    candidates = [r for r in usable if rescore_all or not r.has_quality_score]
    if not usable:
        raise ValueError("No usable captures. Recapture results or verify an explicit empty state.")
    if not candidates:
        raise ValueError(
            "No eligible judgments to recover. Use --rescore-all to replace valid scores."
        )
    llm = config.llm
    judge = SearchQualityJudge(
        llm,
        rate_limiter=LLMRateLimiter(
            max_concurrent=llm.max_concurrent, min_interval_seconds=llm.min_request_interval_s
        ),
        seed=config.run.seed,
    )
    if error := await judge.preflight():
        raise ValueError(f"Cannot rescore. {error}")
    destination.mkdir(parents=True)
    manifest = {
        "source_run": str(source.resolve()),
        "created_at": now.isoformat(),
        "model": llm.model,
        "provider": llm.provider,
        "rubric_version": "2.1",
        "inputs": "saved query, result fields and URL, without raw HTML or screenshots",
        "eligible": len(candidates),
        "selected_query_ids": [r.query.id for r in candidates],
        "ineligible": len(records) - len(usable),
        "preserved": len(usable) - len(candidates),
        "rescore_all": rescore_all,
    }
    provenance = destination / "judge-source.json"
    provenance.write_text(json.dumps(manifest, indent=2) + "\n")
    attempted = 0
    failed = 0
    with (destination / "audit.jsonl").open("x", encoding="utf-8") as handle:
        for record in records:
            _resolve_artifacts(record, source)
            if not eligible(record):
                record.judge = JudgeScore.unscored("No usable capture", skipped=True)
            elif rescore_all or not record.has_quality_score:
                attempted += 1
                try:
                    record.judge = await judge.evaluate(
                        query=record.query,
                        results=record.items,
                        page_url=record.page.final_url,
                        html_content="",
                        site_name=record.site,
                        locale=locale or record.query.lang or config.site.locale,
                    )
                except Exception as exc:
                    record.judge = JudgeScore.unscored(type(exc).__name__)
                if not record.has_quality_score:
                    failed += 1
            handle.write(record.model_dump_json() + "\n")
            handle.flush()
    if failures:
        (destination / "failures.jsonl").write_text(
            "".join(f.model_dump_json() + "\n" for f in failures)
        )
    manifest.update({"rescored": attempted - failed, "failed": failed})
    provenance.write_text(json.dumps(manifest, indent=2) + "\n")
    ReportGenerator(config, destination).generate_reports(
        records, failures=failures, generate_pdf=generate_pdf
    )
    logger.info(
        "Rescored %d/%d eligible judgments in %s", attempted - failed, attempted, destination
    )
    return destination, failed
