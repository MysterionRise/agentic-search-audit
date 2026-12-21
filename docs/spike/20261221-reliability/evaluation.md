# Judgment recovery and review priority, 21 December 2026

## Recovery on retained evidence

We ran `search-audit --rescore-run` once per source directory. The configured
local judge had no working model. With operator approval, a tool-disabled Claude
CLI session judged public queries and the captured rank, title, snippet and price
fields using the FQI 2.1 rubric. The CLI reported `claude-sonnet-5-5`. A temporary
loopback adapter served those validated responses to the OpenAI-compatible
client. This tested recovery with real judgments and a local transport. It did
not establish availability of the operator's original model or credentials.
No raw HTML, screenshots, cookies or browser sessions went to Claude.

| Retained captures | Recovered | Already scored | Insufficient evidence |
| --- | ---: | ---: | ---: |
| Three December 17 cold starts and two controls | 5/5 | 0 | 0 |
| Zalando UK, February 23 | 35/35 | 12 | 3 |

Each source audit remained byte-identical. The new reviewer queues included 55
records with working evidence links and 52 valid scores. Three legacy empty
captures had no explicit zero-result indicator. The separate UK browser
extraction failure was ineligible too. Recovery alone cannot repair capture.
A run with preserved judgments can mix models. Use `--rescore-all` to compare
all eligible rows with one model.

## Blinded holdout

The existing four-domain pilot contains 20 calibration and 20 holdout cases.
A model reviewer examined the holdout queries, product fields and retained page
evidence in opaque case-ID order, without the scores, priorities or queue order.
Votes were fixed before running the comparison on a separate copy of the pilot.
Two cases were high severity, four actionable, eleven clear and three uncertain.
These are provisional model labels. Human validation remains open.

| First ten reviewed | Actionable including high | Clear or uncertain | High severity missed |
| --- | ---: | ---: | ---: |
| Reviewer queue | 3 | 7 | 1 |
| Lowest FQI first | 4 | 6 | 0 |

The queue did worse on this small sample. Keep the existing ranking experimental
and inspect low scores alongside it. We made no changes to the priority thresholds
based on this holdout. Do not reuse these votes as human ground truth.

For independent review, use the original `holdout-review.html` in the local pilot
directory, then run the following with the downloaded labels.

```sh
uv run python scripts/review_pilot.py runs/evaluation-pilot --labels PATH/holdout-labels.json
```

See also the [query check](catalog.md) and [MCP browser check](browser.md).
