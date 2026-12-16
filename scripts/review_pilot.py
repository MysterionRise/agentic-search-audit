"""Prepare a blinded local review sheet or compare completed labels with both rankings."""

import argparse
import hashlib
import json
from collections import Counter
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from agentic_search_audit.core.types import AuditRecord
from agentic_search_audit.report.triage import evidence_links, replay


def case_id(site: str, query: str) -> str:
    return hashlib.sha256((site + "\n" + query).encode()).hexdigest()[:16]


def run(directory: Path, labels: Path | None) -> None:
    records = [
        AuditRecord.model_validate_json(s)
        for s in (directory / "audit.jsonl").read_text().splitlines()
        if s.strip()
    ]
    manifest = json.loads((directory / "manifest.json").read_text())
    # Query IDs repeat between sites and between New Era's two source runs.
    splits = {(Path(m["source_run"]).parent.name, m["query"]): m["split"] for m in manifest}

    cases = {
        case_id(r.site, r.query.text): (r, splits[(urlsplit(r.site).hostname, r.query.text)])
        for r in records
    }
    if len(cases) != 40 or Counter(split for _, split in cases.values()) != {
        "calibration": 20,
        "holdout": 20,
    }:
        raise ValueError("Expected 20 calibration and 20 distinct holdout cases")
    if labels:
        votes = json.loads(labels.read_text())
        holdout = {key for key, (_, split) in cases.items() if split == "holdout"}
        if set(votes) != holdout or any(
            v not in {"high", "actionable", "clear", "uncertain"} for v in votes.values()
        ):
            raise ValueError("A blinded label is required for each of the 20 holdout cases")
        queue = json.loads((directory / "review-queue.json").read_text())["queries"]
        pool = [q for q in queue if case_id(q["site"], q["query"]) in holdout]

        def compare(rows):
            top = [case_id(r["site"], r["query"]) for r in rows[:10]]
            return {
                "reviewed": len(top),
                "confirmed_actionable": sum(votes[k] in {"high", "actionable"} for k in top),
                "unconfirmed_flags": sum(votes[k] in {"clear", "uncertain"} for k in top),
                "missed_high_severity": sum(votes[k] == "high" for k in holdout - set(top)),
            }

        result = {
            "review_queue": compare(
                [q for q in pool if q["priority"] in {"High", "Medium", "Low"}]
            ),
            "lowest_fqi": compare(
                sorted(
                    (q for q in pool if q["fqi"] is not None),
                    key=lambda q: (q["fqi"], q["site"], q["query"]),
                )
            ),
        }
        (directory / "holdout-results.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))
        return
    replay(directory)
    for split in ("calibration", "holdout"):
        parts = [
            "<!doctype html><meta charset=utf-8><title>Blinded search review</title>",
            "<h1>Blinded search review</h1><p>Inspect the captured result page against the query. "
            "Mark a concrete search problem as actionable. Mark it high severity if it prevents finding "
            "a relevant product or catalog page. Choose insufficient evidence if the capture cannot "
            "support a judgment.</p><ol>",
        ]
        for key, (r, s) in sorted(cases.items()):
            if s != split:
                continue
            links = " · ".join(
                f'<a target="_blank" rel="noopener" href="{escape(v)}">{k}</a>'
                for k, v in evidence_links(r, directory).items()
            )
            parts.append(
                f"<li><strong>{escape(r.query.text)}</strong> ({escape(r.site)})<p>{links}</p>"
                f'<select aria-label="Verdict for {escape(r.query.text)}" id="{key}">'
                '<option value="">Choose a verdict</option><option value="high">High severity</option>'
                '<option value="actionable">Actionable</option><option value="clear">No confirmed issue</option>'
                '<option value="uncertain">Insufficient evidence</option></select></li>'
            )
        parts.append(
            """</ol><button id="save">Download completed labels</button><span role="status" id="status"></span>
<script>
const choices = [...document.querySelectorAll("select")];
document.getElementById("save").onclick = () => {
  if (choices.some(s => !s.value)) {
    document.getElementById("status").textContent = " Choose a verdict for every case first."; return;
  }
  const labels = Object.fromEntries(choices.map(s => [s.id, s.value]));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(labels)], {type:"application/json"}));
  link.download = "SPLIT-labels.json"; link.click();
};
</script>""".replace(
                "SPLIT", split
            )
        )
        (directory / f"{split}-review.html").write_text("\n".join(parts), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--labels", type=Path)
    args = parser.parse_args()
    run(args.directory, args.labels)
