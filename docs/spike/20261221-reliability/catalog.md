# Storefront query check, 21 December 2026

Ran `search-audit --url URL --dry-run --output DIR` without a supplied pack or model.
Each preview contained ten terms. The first term had to name a real category,
product or family in the storefront language. This is a manual check of query
selection. Capture and relevance are separate tests.

| Storefront | Earlier first query | Selected first query | Language |
| --- | --- | --- | --- |
| www.presentandcorrect.com | New | Rubber Stamps | en |
| www.leslipfrancais.fr | Christmas discount banner | Boxers unitaires | fr |
| www.adafruit.com | Circuit Playground in December's original run, Gift Certificate on refresh | Circuit Playground | en-US |
| shop.pimoroni.com | Fresh case | Raspberry Pi | en |
| www.thejournalshop.com | Fresh case | 2027 Daily Planners | en |
| www.damart.fr | Fresh case, previously no candidates | Sports d'hiver | fr |

All three original sites and all three fresh sites passed this first-term check.
Damart's first category is broad. A future check should measure how often
category searches yield products. The family heuristic uses shared words, so
synonyms can still repeat. Explicit query files retain their order, IDs and language.
