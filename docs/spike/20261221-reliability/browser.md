# Public homepage checks, 21 December 2026

Ran the four frozen tasks per site with `scripts/agentic_pilot.py`, launch mode,
one session per site, search inputs only, top ten, no judge. All four tasks on
each of these sites returned ten titled cards per backend. The table counts
captures. The two match columns are per backend and use the original regular
expressions against one title or one card at a time.

| Site | Previous captures per MCP backend | Chrome DevTools MCP | Playwright MCP | Title matches | Title with type or subtitle |
| --- | ---: | ---: | ---: | ---: | ---: |
| Floor & Decor | 4/4 | 4/4 | 4/4 | 2/4 | 2/4 |
| New Era | 0/4 | 4/4 | 4/4 | 2/4 | 2/4 |
| Shutterfly | 0/4 | 4/4 | 4/4 | 0/4 | 4/4 |

Floor & Decor initially regressed to zero. Its clickable sticky search field has
an ancestor marked hidden for assistive technology. A hit test and a fresh run
verified the correction. Shutterfly's first photo book was titled “Create Your
Own”. The product type supplies “Photo Book”. A pattern match is a diagnostic,
and cannot establish relevance or validate constraints like pack size.

## Cold start

Used the same homepage ladder with Chrome DevTools MCP and top five. Replayed
the December 17 first queries and tested the new previews.

| Storefront | Frozen capture | New preview capture |
| --- | --- | --- |
| Present & Correct | 5 for New | 5 for Rubber Stamps |
| Le Slip Français | 1 gift card for a seasonal banner | 5 for Boxers unitaires |
| Adafruit | 5 for Circuit Playground | Same query and capture |
| Pimoroni | Fresh | 5 for Raspberry Pi |
| The Journal Shop | Fresh | Search control missing, access denied in saved DOM |
| Damart | Fresh | Overlay opened, no verified result change |

The cold rerun used the new overlay handling for Le Slip Français. The two fresh
failures remain outside the quality denominator. Added a regression for the
access-denied widget and stopped live testing there. Corning stayed out of the
live pilot because of the previous block. A retained Corning sample remains in
the offline reviewer evaluation. No customer sessions or purchases were used.
