# Agentic search usability pilot, 16 December 2026

Claude in Chrome captured a ranked list on 11 of 16 homepage-start tasks. Both scripted MCP paths captured four lists, all on Floor & Decor. Opening a results URL directly worked on New Era even though both MCP paths failed to submit the same straightforward search from the homepage.

| Browser path | Planned | Attempted | Ranked lists captured | Title matched the task criterion | Median seconds per attempt |
|---|---:|---:|---:|---:|---:|
| Claude in Chrome, attended | 16 | 16 | 11 | 3 | 46.6 |
| Chrome DevTools MCP, disposable | 16 | 13 | 4 | 2 | 24.5 |
| Playwright MCP, disposable | 16 | 13 | 4 | 2 | 38.3 |
| Scripted Playwright control | 4 | 4 | 2 | 2 | 20.6 |

Each task started on the public homepage. Each MCP run used the accelerator’s selector-based navigation. Claude chose its own actions in the signed-in browser extension. The control used Playwright with each site's configured search route and one straightforward query. Timings include failed attempts and exclude setup. Each MCP path stopped after Corning displayed an access block, leaving three cases unattempted. Operator interventions were unmeasured in the attended pilot.

## Where the paths diverged

| Site | Claude ranked captures | Chrome DevTools MCP | Playwright MCP | Observation |
|---|---:|---:|---:|---|
| New Era | 3/4 | 0/4 | 0/4 | Both scripts failed at the configured search trigger. The first Claude query reached the results page but the extension truncated its evidence. After a parsing fix, the same query through the normal CLI produced ten items, page text, a screenshot, and an action trace. This repeat is outside the table totals. |
| Floor & Decor | 4/4 | 4/4 | 4/4 | All paths found porcelain tile and matched the constrained gray 8×48 plank query. None confirmed the typo or brand comparison through the predefined title check. |
| Shutterfly | 4/4 | 0/4 | 0/4 | Both scripts submitted queries but timed out waiting for configured result cards. Claude captured results with titles such as “Create Your Own” and “Photo Gallery.” Titles alone provided insufficient evidence of the requested product type. |
| Corning | 0/4 | 0/1 | 0/1 | Both MCP browsers encountered “Access Denied.” Claude reported navigation failures on three tasks and produced an incomplete response on the fourth. The new native resource-card selectors were identified in archived page evidence. Live Corning extraction remains unverified. |

A title match requires every case-specific pattern to occur in the same result title. It is a conservative proxy for some tasks and permissive for others. For example, a care kit can match “care” without answering how to clean a cap. Read the captured evidence when assessing task completion.

## Reviewer evaluation

The preserved pilot contains ten distinct captures per site. The queue uses existing LLM judgments on relevance and query understanding, verifies cited ranks against captured items, and links to the evidence. Its initial distribution was 11 high priority, two medium, 23 low, and four with insufficient evidence.

Five cases from each site are reserved for blinded human review. The review sheet hides FQI, both rankings, and the judge's explanations. Once the 20 verdicts are available, the evaluation reports actionable cases among the first ten, unsupported flags, and missed high-severity cases for both rankings. Superiority over lowest-FQI-first review is unverified.

The configured OpenRouter judge returned HTTP 401 on the attended CLI acceptance run. Its report shows zero scored queries and retains the capture. An independent Claude Sonnet 5.5 evaluation of the same public query, result URL and ten products returned FQI 2.875/5 with ten rank citations. The independent evaluation had no browser tools and received no screenshots. Its provenance and report are stored separately.

## Follow-up priorities

1. Repair New Era’s search-trigger selection and Shutterfly’s result-card selectors. Each affected all four homepage tasks on both scripted MCP paths.
2. Restore the configured OpenRouter credential. Verify scoring on a retained capture before a wider run.
3. Review the 20 blinded cases before making the queue the default review order. For the next browser benchmark, include product type, variant and supporting page text in task verification.

Local pilot artifacts live under `runs/evaluation-pilot/`. The browser measurements are in `live/`, the controls in `control-rerun/control.jsonl`, and the reviewer files in `review-queue.html` and `holdout-review.html`. Git excludes these generated files.
