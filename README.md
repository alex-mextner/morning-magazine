# Morning Magazine

A personal Russian newspaper: four A5 pages, printed as one duplex A4 sheet and folded in half. Preparation runs overnight; printing has its own 11:00 Europe/Belgrade timer.

The engine is public. Actual profiles, conversations, credentials, source archives and editions belong outside this repository.

## Included

- JSON events and public RSS/Atom with original text, author, source URL and publication time.
- Optional Anthropic web-search discovery, followed by fetching real primary pages. Search prose never becomes evidence. Missing publication dates, stale pages and incomplete extraction are rejected.
- Separate reader profiles, section priorities, audience checks and duplicate suppression across editions.
- Event rules for verified agent results, due pet reminders, changed weather and exceptional politics/science/SpaceX/Tesla. Empty sections produce no heading or filler.
- Optional Russian copy editing with a measured layout budget (40 words with a photo, 80 without; at most eight stories by default). Exact quotes are preserved separately and must occur in original source text.
- Real TextLint gate per article: `text-lint/report@1`, accepted verdict, all four engines complete, Laya not truncated. Quotes are excluded from rewriting.
- Deterministic ReportLab PDF: two columns, body at least 9.5 pt, credited images, exact quotes and numeric charts. Overflow fails instead of shrinking or clipping.
- Four A5 reader pages and two A4 landscape print pages, imposed `4|1`, `2|3`. Extracted PDF text must contain every article.
- Direct IPP without CUPS: expected UUID, capabilities and Validate-Job. CUPS remains optional.
- SQLite reservation before printing. Uncertain responses and crashes cannot automatically submit a duplicate.

Instagram, Threads and Telegram collectors are **not implemented**. Existing authorized collectors can write the [event contract](docs/event-contract.md). No accounts or friendships are guessed. Actual weather/pet feeds also require a collector; selection rules already exist.

## Install and preview

Requires Python 3.11+, ReportLab, pypdf, Pillow and DejaVu TrueType fonts (`fonts-dejavu-core` and `fonts-dejavu-extra` on Debian/Ubuntu). Default font directory: `/usr/share/fonts/truetype/dejavu`; override `font_dir` if needed.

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

`textlint_command` is an argv array, run without a shell. One article is sent via stdin. A trusted SSH wrapper may run TextLint on another owned computer. The default is `text-lint check --lang ru --profile prose --format json`.

```sh
morning-magazine collect --profile /private/ultra.json --output /private/events.json
morning-magazine collect --profile /private/ultra.json --live \
  --assets /private/assets --output /private/events.json
morning-magazine build --profile /private/ultra.json \
  --input /private/events.json --assets /private/assets --edit \
  --output /private/editions --state /private/state.sqlite3
```

`--live` explicitly enables billed primary-source discovery; `--edit` enables billed Russian editing. `build --live --edit` combines discovery with configured JSON/RSS sources. Source images are optional (`download_source_images: true`), privately stored and credited. Rights metadata is recorded, not invented.

Search is cached by day/query/model; editing by day/input/model. Raw editorial responses are stored privately before contract validation, so a parser correction can reuse a paid response. An uncertain attempt without a saved response blocks another charge. A complete HTTP rejection releases the attempt while preserving Retry-After; there is no automatic retry loop. `--draft` skips TextLint and cannot become ready. Invalid stories are rejected individually with reasons; no remaining valid story, required collection failures and malformed documents block publication. A valid input with no eligible stories returns `skipped` with exit 0. Provider and TextLint failures remain errors.

## Printer and schedule

```sh
morning-magazine printer-check --profile /private/ultra.json
morning-magazine print --profile /private/ultra.json \
  --state /private/state.sqlite3 --dry-run
```

These commands never print: direct IPP uses Get-Printer-Attributes and Validate-Job. CUPS dry-run only shows argv. Missing editions and already-submitted editions return an explicit `skipped` result. The real `print` accepts today's ready edition only, during the configured 11:00–11:20 window. `submitted` means accepted by the print system, not a confirmed physical sheet. `reserved` after a crash or `uncertain` after a timeout requires inspection; no automatic reset is provided.

User-service templates in `deploy/` prepare at 03:30 and print at 11:00 Europe/Belgrade. `Persistent=false` prevents catch-up after a late reboot. They expect the executable in `~/.local/share/morning-magazine/venv`. Copy them to `~/.config/systemd/user`, reload the user manager, then enable the two `@ultra.timer` units after setup. Installation alone enables nothing. Verify that the user manager remains running. Errors are in the journal/CLI; notifications are not implemented.

## Validation and limits

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

The suite covers quote fidelity, editorial rules, duplicates, audiences, actual TextLint schema/engine completion, truncation, PDF text/pages/imposition, overflow, IPP decoding, reservation before transport, uncertain retries, late printing and billed-call caching. Provider and print transports are mocked in unit tests; deployment must separately verify the actual environment.

Source grounding is not a universal fact checker: context and causal claims still need editorial evaluation. Next work includes authorized social collectors, actual home/weather/pet feeds, local preview/archive UI, feedback and printer calibration.

Every operational CLI run reports a private diagnostics file under `/tmp`. The log records stages, errors, duration and return status, excluding API keys and article contents; stdout stays machine-readable JSON. Do not use temporary logs as a permanent archive.
