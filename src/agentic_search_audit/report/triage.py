"""Rank captured queries for review using the LLM's relevance and intent judgments."""

import json
import os
import re
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path
from urllib.parse import quote

from ..core.types import AuditRecord, QueryFailure


@dataclass
class ReviewItem:
    site: str
    query_id: str
    query: str
    priority: str
    reason: str
    evidence: dict[str, str]
    fqi: float | None
    rank: int | None = None


def evidence_links(record: AuditRecord, run_dir: Path) -> dict[str, str]:
    """Resolve both the original repo-relative paths and a relocated run directory."""
    links = {}
    for label, value in (
        ("Screenshot", record.page.screenshot_path),
        ("Page evidence", record.page.html_path),
        ("Action trace", record.page.trace_path),
    ):
        if not value:
            continue
        path = Path(value)
        folders = {"screenshots", "html_snapshots", "traces"}
        local = next(
            (
                run_dir.joinpath(*path.parts[i:])
                for i, part in enumerate(path.parts)
                if part in folders
            ),
            run_dir / path.name,
        )
        # A mixed-site pilot can legitimately point at a sibling source run.
        actual = path if path.is_file() else local
        if actual.is_file():
            links[label] = quote(os.path.relpath(actual.resolve(), run_dir.resolve()))
    return links


def review_item(record: AuditRecord, run_dir: Path) -> ReviewItem:
    judge = record.judge
    links = evidence_links(record, run_dir)
    ranks = {item.rank for item in record.items if item.title or item.snippet}
    cited = next(
        (
            e
            for e in judge.evidence
            if isinstance(e.get("rank"), int) and e["rank"] in ranks and e.get("reason")
        ),
        None,
    )
    rank = None
    if record.page.result_state == "extraction_failed":
        priority, reason = "Operational", "Extraction produced no usable results."
        if judge.status == "failed":
            reason += " Judge also failed."
    elif judge.status == "skipped":
        priority, reason = "Insufficient evidence", "Scoring skipped. Check the capture."
    elif judge.status == "failed":
        http = re.search(r"(?:Error code:|HTTP)\s*([45]\d{2})\b", judge.rationale)
        detail = f" (HTTP {http[1]})" if http else ""
        priority, reason = (
            "Operational",
            f"Judge failed{detail}. The capture is available for review.",
        )
    elif not ({"Screenshot", "Page evidence"} & links.keys()):
        priority, reason = "Insufficient evidence", "Page evidence is unavailable."
    elif not ranks and record.page.result_state != "no_results":
        priority, reason = "Insufficient evidence", "Empty capture. Confirm the result page."
    elif record.page.result_state == "no_results":
        priority, reason = (
            "High",
            "The site displayed its no-results state. Check expected matches.",
        )
    elif not cited:
        priority, reason = (
            "Insufficient evidence",
            "The judge supplied no checkable result citation.",
        )
    else:
        rank = cited["rank"]
        relevance = judge.results_relevance.score
        understanding = judge.query_understanding.score
        if min(relevance, understanding) < 2:
            priority = "High"
        elif min(relevance, understanding) < 3 or judge.fqi < 2.5:
            priority = "Medium"
        else:
            priority = "Low"
        reason = judge.results_relevance.diagnosis or judge.rationale
        reason += f" Rank {rank}: {cited['reason']}"
    return ReviewItem(
        record.site,
        record.query.id,
        record.query.text,
        priority,
        reason,
        links,
        judge.fqi if record.has_quality_score else None,
        rank,
    )


def write_queue(run_dir: Path, records: list[AuditRecord], failures: list[QueryFailure]) -> Path:
    entries = [review_item(record, run_dir) for record in records]
    order = ["High", "Medium", "Low", "Insufficient evidence", "Operational"]
    entries.sort(
        key=lambda e: (
            order.index(e.priority),
            e.rank or 0,
            e.fqi if e.fqi is not None else 6,
            e.site,
            e.query,
        )
    )
    # A resumed run may have succeeded after a historical capture failure.
    completed = {(r.site, r.query.id, r.query.text) for r in records}
    latest = {(f.site, f.query.id, f.query.text): f for f in failures}
    pending_judge = sum(
        f.error_kind == "judge" and key not in completed for key, f in latest.items()
    )
    for key, f in latest.items():
        if key not in completed:
            entries.append(
                ReviewItem(
                    f.site,
                    f.query.id,
                    f.query.text,
                    "Operational",
                    f"{f.error_kind}: {f.message}",
                    {},
                    None,
                )
            )
    scored = [r.judge.fqi for r in records if r.has_quality_score]
    data = {
        "attempted": len(entries),
        "scored": len(scored),
        "capture_failures": len(entries)
        - len(records)
        - pending_judge
        + sum(r.page.result_state == "extraction_failed" for r in records),
        "judge_failures": pending_judge
        + sum(
            r.judge.status == "failed" and r.page.result_state != "extraction_failed"
            for r in records
        ),
        "mean_fqi": sum(scored) / len(scored) if scored else None,
        "queries": [asdict(e) for e in entries],
    }
    (run_dir / "review-queue.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )
    html = [
        "<!doctype html><meta charset=utf-8><title>Search audit review queue</title>",
        "<h1>Search audit review queue</h1>",
        f"<p>{len(scored)} scored across {len(entries)} attempted queries.</p>",
        f"<p>Capture failures {data['capture_failures']} · Judge failures {data['judge_failures']}</p>",
    ]
    for priority in order:
        group = [e for e in entries if e.priority == priority]
        if group:
            html.append(f"<h2>{priority} ({len(group)})</h2><ol>")
            for e in group:
                links = " · ".join(
                    f'<a href="{escape(url, quote=True)}">{label}</a>'
                    for label, url in e.evidence.items()
                )
                html.append(
                    f"<li><strong>{escape(e.query)}</strong> ({escape(e.site)})"
                    f"<p>{escape(e.reason)}</p>{links}</li>"
                )
            html.append("</ol>")
    path = run_dir / "review-queue.html"
    path.write_text("\n".join(html), encoding="utf-8")
    return path


def load_saved_run(run_dir: Path) -> tuple[list[AuditRecord], list[QueryFailure]]:
    audit, failures = run_dir / "audit.jsonl", run_dir / "failures.jsonl"
    if not audit.is_file() and not failures.is_file():
        raise ValueError(f"No audit.jsonl or failures.jsonl in {run_dir}")
    records = (
        [AuditRecord.model_validate_json(s) for s in audit.read_text().splitlines() if s.strip()]
        if audit.is_file()
        else []
    )
    failed = (
        [
            QueryFailure.model_validate_json(s)
            for s in failures.read_text().splitlines()
            if s.strip()
        ]
        if failures.is_file()
        else []
    )
    return records, failed


def replay(run_dir: Path) -> Path:
    records, failed = load_saved_run(run_dir)
    return write_queue(run_dir, records, failed)
