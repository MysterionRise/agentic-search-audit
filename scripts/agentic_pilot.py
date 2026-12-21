"""Run the 16-task homepage pilot. JSONL is a resumable, per-backend scorecard."""

import argparse
import asyncio
import json
import re
import time
from dataclasses import asdict
from pathlib import Path

from backend_spike import Ladder, create_browser_client, load_config

from agentic_search_audit.browser.claude_chrome import CaptureError, capture, preflight
from agentic_search_audit.core.compliance import RobotsPolicy
from agentic_search_audit.core.types import Query, QueryOrigin

# Each pattern must match one visible result title. These are conservative, inspectable proxies.
CASES = {
    "newera": [
        ("59fifty fitted cap", ["59fifty"]),
        ("59fifty cap size 7", ["59fifty", r"\b7\b"]),
        ("yankes fitted hat", ["yankees", "fitted|59fifty"]),
        ("how to clean a new era cap", ["clean|care"]),
    ],
    "flooranddecor": [
        ("porcelain tile", ["porcelain", "tile"]),
        ("gray wood look porcelain plank 8x48", ["gr[ae]y", "porcelain", r"8\s*[x×]\s*48"]),
        ("baksplash", ["backsplash"]),
        ("NuCore vs Lifeproof", ["nucore", "lifeproof"]),
    ],
    "shutterfly": [
        ("photo books", ["photo", "book"]),
        ("photo coaster set of 4", ["coaster", r"4|four"]),
        ("canvass prints", ["canvas", "print"]),
        ("linen textured cards", ["linen", "card"]),
    ],
    "corning": [
        ("gorilla glass", ["gorilla", "glass"]),
        ("Valor Glass delamination", ["valor", "delamination"]),
        ("gorila glass", ["gorilla", "glass"]),
        ("what glass is on my iphone", ["iphone", "glass|shield"]),
    ],
}


async def run_site(site: str, backend: str, out: Path, completed: set[tuple[str, str]]) -> None:
    control = backend == "control"
    config = load_config(
        site_config_path=Path("configs/sites") / f"{site}.yaml",
        overrides={
            "run": {
                "browser_backend": "playwright" if control else backend,
                "max_retries": 0,
                "bridge": {"mode": "launch"},
            },
        },
    )
    if not control:
        config.site.search.search_url_template = None
    work = out / site / backend
    for sub in ("screenshots", "html_snapshots"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    cases = CASES[site][:1] if control else CASES[site]
    pending = [(i, q, c) for i, (q, c) in enumerate(cases, 1) if (site, q) not in completed]
    if not pending:
        return
    started = time.monotonic()
    client = None
    stop = None
    try:
        if not await RobotsPolicy().can_fetch(str(config.site.url)):
            raise CaptureError("robots", "Site homepage disallows this audit")
        if backend == "claude_in_chrome":
            await preflight()
        else:
            client = create_browser_client(config.run, config.site.locale)
            await client.connect()
    except Exception as exc:
        stop = (getattr(exc, "kind", "connect"), str(exc)[:300])
    setup_s = round(time.monotonic() - started, 2)
    try:
        for index, query, criteria in pending:
            start = time.monotonic()
            row = {
                "site": site,
                "backend": backend,
                "query": query,
                "title_patterns": criteria,
                "setup_s": setup_s,
                "attempted": stop is None,
                "status": "unavailable",
                "first_failed_step": "",
                "detail": "",
                "titles": [],
                "screenshot": None,
                "human_interventions": None if backend == "claude_in_chrome" else 0,
            }
            task = Query(id=f"q{index:03}", text=query, origin=QueryOrigin.PREDEFINED)
            try:
                if stop:
                    row["first_failed_step"], row["detail"] = stop
                elif backend == "claude_in_chrome":
                    result = await asyncio.wait_for(capture(config, task, work), 180)
                    row["titles"] = [i.title for i in result.items if i.title]
                    row["screenshot"] = result.page.screenshot_path or None
                    row["page_evidence"] = result.page.html_path
                    row["trace"] = result.page.trace_path
                    row["status"] = (
                        "no_results" if result.page.result_state == "no_results" else "captured"
                    )
                else:
                    assert client is not None
                    trial = await asyncio.wait_for(
                        Ladder(config, client, work).run(task, index), 150
                    )
                    row["titles"] = trial.result_titles
                    row["cards"] = trial.result_details
                    row["steps"] = [asdict(s) for s in trial.steps]
                    failed = next((s for s in trial.steps if s.status == "fails"), None)
                    if failed:
                        row["first_failed_step"], row["detail"] = failed.step, failed.detail
                    shot = (
                        work
                        / "screenshots"
                        / f"{trial.site}_{backend if not control else 'playwright'}_{index}.png"
                    )
                    row["screenshot"] = str(shot) if shot.is_file() else None
                    if trial.challenge_before or trial.challenge_after:
                        row["status"] = "blocked"
                        stop = ("challenge", trial.challenge_before or trial.challenge_after)
                    elif trial.explicit_no_results:
                        row["status"] = "no_results"
                    elif trial.result_titles:
                        row["status"] = "captured"
                    else:
                        row["status"] = "capture_failed"
                if row["status"] == "captured":
                    matched = next(
                        (t for t in row["titles"] if all(re.search(c, t, re.I) for c in criteria)),
                        None,
                    )
                    row["card_match"] = any(
                        all(
                            re.search(
                                c,
                                " ".join(
                                    card.get(k, "") for k in ("title", "product_type", "subtitle")
                                ),
                                re.I,
                            )
                            for c in criteria
                        )
                        for card in row.get("cards", [])
                    )
                    row["status"] = "matched" if matched else "no_confirmed_match"
                    row["matched_title"] = matched
            except (CaptureError, TimeoutError) as exc:
                kind = getattr(exc, "kind", "timeout")
                row.update(status=kind, first_failed_step=kind, detail=str(exc))
                if kind in {"blocked", "permission_denied", "disconnected", "interrupted"}:
                    stop = (kind, str(exc))
            row["elapsed_s"] = round(time.monotonic() - start, 2)
            with (out / f"{backend}.jsonl").open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(site, query, row["status"], row["first_failed_step"], flush=True)
    finally:
        if client is not None:
            await client.disconnect()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--browser",
        choices=["claude_in_chrome", "chrome_devtools_mcp", "playwright_mcp", "control"],
        required=True,
    )
    parser.add_argument("--site", choices=list(CASES), action="append")
    parser.add_argument("--out", type=Path, default=Path("runs/evaluation-pilot/live"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    log = args.out / f"{args.browser}.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    completed = {(r["site"], r["query"]) for r in rows}
    for site in args.site or CASES:
        await run_site(site, args.browser, args.out, completed)


if __name__ == "__main__":
    asyncio.run(main())
