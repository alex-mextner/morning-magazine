# Morning Magazine

A Russian newspaper with source-backed articles and reader selection in Telegram. The digest arrives at 11:00 Europe/Belgrade; the reader chooses articles and requests a PDF. Printing is a separate, paused action for curated profiles.

The engine is public. Actual profiles, conversations, credentials, source archives and editions belong outside this repository.

## Included

- A private candidate pool, duplicate grouping across sources and days, reversible Telegram choices and a selected-only PDF queue. Confirmed exposure, skip and explicit preference remain separate. See [curation](docs/curation.md).
- JSON events and public RSS/Atom with original text, author, source URL and publication time.
- Optional Anthropic web-search discovery, followed by fetching real primary pages. Search prose never becomes evidence. Missing publication dates, stale pages and incomplete extraction are rejected.
- Separate reader profiles, topic pools before candidate ranking, audience checks and duplicate suppression across editions.
- Event rules for verified agent results, due pet reminders, changed weather and exceptional politics/science/SpaceX/Tesla. Empty sections produce no heading or filler.
- Optional Russian copy editing with room for substantive reporting (up to 160 words with a photo, 220 without; at most eight stories by default). Exact quotes are preserved separately and must occur in original source text.
- Real TextLint gate per article: `text-lint/report@1`, accepted verdict, all four engines complete, Laya not truncated. Quotes are excluded from rewriting.
- Deterministic ReportLab PDF: two columns, body at least 9.5 pt, credited images, exact quotes and numeric charts. Long paragraphs can continue into the second column on the same page. Whole stories that cannot fit are deferred with reasons before TextLint, never clipped or reduced to smaller type.
- Existing, attributable and reusable topical memes may appear on the cover only. Generated humor, unverified images and a separate meme rubric are rejected.
- Four A5 reader pages and two A4 landscape print pages, imposed `4|1`, `2|3`. Extracted PDF text must contain every article.
- Direct IPP without CUPS: expected UUID, capabilities and Validate-Job. CUPS remains optional.
- SQLite reservation before printing. Uncertain responses and crashes cannot automatically submit a duplicate.

Instagram and Threads collectors are **not implemented**. Telegram intake requires an explicit account and peer allowlist; no friendships are guessed. Other authorized collectors, including pet reminders and verified agent results, can write the [event contract](docs/event-contract.md).

## Install and preview

Requires Python 3.11+, ReportLab, pypdf, Pillow, OpenCV, PDFium and DejaVu TrueType fonts (`fonts-dejavu-core` and `fonts-dejavu-extra` on Debian/Ubuntu). Default font directory: `/usr/share/fonts/truetype/dejavu`; override `font_dir` if needed.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install --no-deps -e .
.venv/bin/morning-magazine build --profile profiles/ultra.json \
  --input examples/reference-issue.json --demo \
  --output output --state state/demo.sqlite3
```

The reference specimen describes real projects, is labelled as a demo and stays unprintable. Files: `reader-a5.pdf`, `booklet-a4.pdf`, `receipt.json`, `copy.txt`. The second profile is an unconfigured template, not inferred preferences.

## Private setup

Copy a full profile to `~/.config/morning-magazine/ultra.json`. Configure `printer_uri` and `printer_uuid` for direct IPP, or `printer` for CUPS. IPP `print_quality` defaults to 4 and must be advertised by the device. API keys are read only from configured environment-variable names (`api_key_envs`). Never put values in profiles.

The optional `editorial_brief` profile field supplies the reader's tone and interests. It cannot remove source facts or change the required item/quote contract.

`textlint_command` is an argv array, run without a shell. One article is sent via stdin. A trusted SSH wrapper may run TextLint on another owned computer. The default is `text-lint check --lang ru --profile prose --fail-on error --format json`: the prose profile itself fails on warnings, so without `--fail-on error` a warn-severity dictionary rule (the owner relaxation) would reject the card instead of only warning.

```sh
morning-magazine collect --profile /private/ultra.json \
  --assets /private/assets --output /private/events.json
morning-magazine collect --profile /private/ultra.json --live \
  --assets /private/assets --output /private/events.json
morning-magazine build --profile /private/ultra.json \
  --input /private/events.json --assets /private/assets --edit \
  --output /private/editions --state /private/state.sqlite3
```

`--live` explicitly enables billed primary-source discovery; `--edit` enables billed Russian editing. `build --live --edit` combines discovery with configured JSON/RSS sources. Source images are optional (`download_source_images: true`), privately stored and credited. Rights metadata is recorded, not invented.

Search is cached by day/query/model; editing by day/editorial input/model. A successful source intake for an edited build is frozen privately by local date, profile and input configuration, including its collection time. Restarting that build reuses the same sources and selection time instead of fetching changing pages and causing another editorial charge. Changing an explicit input document creates a distinct snapshot. The exact candidate items, locked context, prompt, resolved model and output limit are saved privately before the editorial call; raw responses are saved before contract validation. Request digests are checked on replay. A parser correction can reuse a response only under its original input identity. Legacy responses without request snapshots retain that limitation; new inputs are never presented as the original request.

An empty intake with collection failures is not frozen: no editorial request can have used it, so a restart may retry collection. A nonempty partial intake stays frozen to protect any paid or uncertain editorial attempt. To recover additional sources after a completed partial edition, run `collect` to a new explicit JSON input, inspect that input, then build with `--input` pointing to it; editing genuinely changed input may incur a new charge. Do not delete response, attempt or source records to force a retry. Combined source snapshots and editorial request records are each bounded to 20 MB on both write and replay; oversized records are rejected before an editorial call is reserved. Telegram collection freshness is checked on direct inputs and retained collection receipts, including a collect-to-build handoff.

Cached copy is applied to the current item: corrected image credits, chart values, audience, event identity and supplied quotes are never replaced by stale metadata. An uncertain attempt without a saved response blocks another charge, including a changed prompt for the same reader and local day. A private admission lock covers request validation and persisted reservation, then releases before the provider call. Request digests are checked before trusting reader and date metadata. Only a proven earlier local day or another reader exempts an unresolved attempt; unproven legacy scope and invalid date evidence require inspection. An identical cache key keeps its existing shared uncertainty across readers. A complete HTTP rejection releases the attempt while preserving Retry-After; there is no automatic retry loop. `--draft` skips TextLint and cannot become ready. Invalid stories, including invalid edited copy, are rejected individually with reasons. A response containing unique known candidate IDs may omit other candidates; those are recorded as `invalid item: no editorial response`, never as an invented editorial decision. Duplicate or unknown response IDs still block the contract. No remaining valid story, required collection failures and malformed documents block publication. A valid input with no eligible stories returns `skipped` with exit 0. Provider and TextLint failures remain errors. A TextLint failure saves private copy and reports under the profile's `failed` output folder; no ready edition is created.

## Printer and schedule

```sh
morning-magazine printer-check --profile /private/ultra.json
morning-magazine print --profile /private/ultra.json \
  --state /private/state.sqlite3 --dry-run
```

These commands never print: direct IPP uses Get-Printer-Attributes and Validate-Job. CUPS dry-run only shows argv. Missing editions and already-submitted editions return an explicit `skipped` result. The real `print` accepts today's ready edition only, during the configured 11:00–11:20 window. `submitted` means accepted by the print system, not a confirmed physical sheet. `reserved` after a crash or `uncertain` after a timeout requires inspection; no automatic reset is provided.

For curated readers, install `morning-curation@.service` and `morning-digest@.timer` on the newspaper host. The digest timer runs at 11:00 Europe/Belgrade with `Persistent=false`. Install `morning-documents@.timer` on the existing Telegram owner host; it pulls only gated selected PDFs through the established SSH route. They expect the executable in `~/.local/share/morning-magazine/venv`. Keep legacy `morning-build@.timer` and `morning-print@.timer` disabled, and the print service masked while printing is paused. Installation alone enables nothing. Private configuration, exact owner/topic verification and receipt reconciliation are described in [curation](docs/curation.md).

## Validation and limits

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

The suite covers quote fidelity, editorial rules, duplicates, audiences, actual TextLint schema/engine completion, truncation, PDF text/pages/imposition, overflow, IPP decoding, reservation before transport, uncertain retries, late printing and billed-call caching. Provider and print transports are mocked in unit tests; deployment must separately verify the actual environment.

With `--edit`, up to 16 eligible stories enter one editorial request. Locked copy first passes production validation, section limits and measured layout before it consumes an editorial slot. The request allows full copy for at most eight stories, reduced by the profile's `max_items` and slots occupied by accepted locked copy. The prompt includes each candidate's category and the remaining section allowances; remaining IDs require explicit `omit: true` rows with a short reason. Valid additional copy already received is retained as reserve until final layout selection. Omissions stay in the receipt; an all-omitted issue skips without printing. `editorial_candidate_limit` may lower the pool to 1–16. Final profile and section limits count only stories accepted by measured layout, so a deferred oversized story does not consume a fitting replacement's slot.

Candidate selection starts from separate personal, technology, local/culture, verified work and home pools. Their default relative targets are 30/25/20/15/10, configurable through `editorial_targets`. Empty pools redistribute space without inventing stories. Exceptional completed events with importance at least 95 may lead the issue; the receipt records that override. Final receipts include per-story page/column placement and actual topic area shares. These measured shares can differ from selection targets because real articles have different lengths.

For web discovery beyond the default technical sources, configure `research_domains` together with `research_categories`, an explicit domain-to-category mapping. A local source is not silently labelled as AI. A mapping selects the topic; the normal date, evidence, audience and event checks still apply.

When several verified source URLs describe the same event, `event_aliases` can map those exact URLs to one canonical event ID. Selection applies that identity to JSON, RSS and live sources, including URL keys from earlier printed editions. The first eligible report wins; its original URL, attribution and evidence remain intact. The mapping must reflect a verified shared event, not merely similar headlines.

Optional adapters now include [dated RSS article and image intake](docs/rss-followup.md), [material forecast changes](docs/weather-followup.md), and an account-pinned, read-only [Telegram intake](docs/telegram-intake.md). Telegram runs at 03:10 before the 03:30 build when its separately installed timer is enabled. Its selections are reports from the named source; linked primary articles are not automatically verified.

Source grounding is not a universal fact checker: context and causal claims still need editorial evaluation. Instagram, Threads and real pet/agent feeds still require authorized source wiring. Local preview/archive UI, reader feedback and printer calibration remain future work.

Every operational CLI run reports a private diagnostics file under `/tmp`. The log records stages, error types, duration and return status, excluding API keys and article contents; stdout stays machine-readable JSON. Do not use temporary logs as a permanent archive.
