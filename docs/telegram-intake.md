# Telegram intake

This optional collector reads a small, explicit account/peer allowlist through the operator's existing `tg mtproto history` command and produces private JSON input for Morning. It does not log in, send messages, mark messages as read or subscribe to sources.

Use an existing authorized read-only `tg` installation. Keep its session material there. `tg_command` is trusted local configuration: `["tg"]` or, for example, `["ssh", "-T", "reader-host", "/absolute/path/to/tg"]`. The collector appends fixed operation flags and validated numeric IDs. It never invokes a shell or accepts commands from messages or the model.

## Private configuration

The identities below are fictitious. Replace them in a private file; never commit real account/chat identities or API keys.

```json
{
  "tg_command": ["tg"],
  "expected_account_id": 123456789,
  "profile_id": "reader",
  "timezone": "Europe/Belgrade",
  "source_timezone": "Europe/Belgrade",
  "limit": 30,
  "max_age_hours": 48,
  "max_calls_per_day": 1,
  "model": "YOUR_CONFIGURED_ANTHROPIC_MODEL",
  "api_key_envs": ["ANTHROPIC_API_KEY"],
  "editorial_brief": "Focus on released developer tools, agents, design and useful small open source projects. Skip games and unsupported promises.",
  "peers": [
    {"id": -1001234567890, "name": "Example family chat", "category": "friends"},
    {"id": -1009876543210, "name": "Example AI channel", "category": "ai", "optional": true}
  ]
}
```

Every read pins `expected_account_id` through the native identity check. At most eight peers and 30 messages per peer are accepted. No automatic pagination or discovery of private chats takes place. Source names come from operator configuration; sender identities are never guessed.

`profile_id` is required before any history read or paid selection. It must match the target profile's lowercase identifier (`[a-z][a-z0-9_-]{0,39}`), or explicitly be `public`. Missing scope, generic `personal`, uppercase identifiers and unsupported identifier shapes are rejected; no audience is inferred.

Native `tg` dates may lack an offset. Establish their timezone from the installed runtime and declare it explicitly in `source_timezone`; an absent offset does not mean UTC. Existing aware timestamps retain their offset. Ambiguous/nonexistent local times around a daylight-saving change are rejected. `timezone` separately determines the local daily billing budget and cache day.

## Run and connect a profile

```sh
python -m morning_magazine.telegram_intake \
  --config ~/.config/morning-magazine/reader-telegram.json \
  --output ~/.config/morning-magazine/reader-telegram-events.json \
  --state ~/.local/share/morning-magazine/telegram/reader
```

Add `{"type":"json","path":"reader-telegram-events.json"}` to the reader profile's `sources`. Prepare the edition with its normal `--edit` flow: this collector selects evidence, and the existing Russian editor/TextLint prepare printable copy.

The selector returns only existing message IDs, category, integer importance and a short reason. It cannot write headlines, prose or quotations. Validation enforces at most two friends items and two AI items, preserves categories, rejects unknown/duplicate IDs, and prevents combining unrelated groups. Zero personal items is an ordinary result when a chat has only everyday conversation.

Consecutive messages from the same author or a direct reply within three minutes form a context group, with at most three messages and 20,000 characters. The selector can choose a subset. Every resulting item retains exact original text, dates and Telegram links. `body` is an exact source prefix for the downstream editor. `source.author` is the configured chat name. The editor may separately choose up to two short exact quotes for an edition.

Sources carry `evidence_kind: telegram_report` and `primary_source_verified: false`. Primary links are not fetched or independently verified here. The downstream editor should retain attribution such as “the channel reported”, not turn an author's claim into independent confirmation.

Deterministic screening excludes obvious advertisement/credential/payment-detail markers, stale/future messages and visibly truncated text. Semantic selection additionally excludes promises, unsupported leaks and trivial conversation. These are conservative heuristics, not a complete privacy detector or fact checker. The retained message text goes to the configured Anthropic API, so only explicitly approved chats belong in the allowlist.

Read output is capped at 2 MB and 90 seconds. Whole message groups share a 100 KB prompt budget; omissions are counted. Text-only reads do not download media or infer photo rights. A reply target outside the fetched window is not invented or fetched automatically.

## Costs and failures

The response cache is keyed by local date, exact prompt and model. A locked ledger reserves a paid attempt **before** the provider call. Uncertain failures and invalid/truncated responses consume the attempt. The default is one call a day, configurable to at most three. Changed input does not evade that cap. No automatic retries, provider fallbacks or web-search tools are used. Empty eligible input incurs no model call.

Input evidence snapshots and provider responses are saved privately before parsing. A local parser fix can re-read the same response without another paid request. Only text blocks enter the JSON parser; documented thinking/redacted-thinking blocks are ignored without being displayed, and tool blocks are rejected. An invalid selection is omitted with its validation reason in the receipt; other selections still have to pass every ID, category, grouping and quota check. The collector never repairs a model's selection by inventing or splitting a story.

Output, cached selections, attempt ledgers and lock files are mode `0600`; the state directory is `0700`. Output is written atomically. Failed selection replaces old output with an empty document and a required collection failure, preventing silent reuse of yesterday's personal stories. Receipts retain source counts, filter/budget omissions and actual provider usage. Stdout contains counts/cache status, without conversation text or provider error bodies.

A same-day rerun with changed input can hit the daily paid-call cap before a new provider request starts. Only in that case, the collector preserves an existing valid successful output for the same local day, including a successful empty selection. It requires the exact current configuration digest (account, allowlist and profile included), validates source evidence and message freshness, and leaves the file and its original `telegram_intake.collected_at` unchanged. A stale, failed, uncertain, malformed or differently scoped output cannot be preserved. Legacy output without the configuration identity also fails closed. An uncertain provider call is still an error, not this budget-preservation case.

JSON source intake checks the actual `telegram_intake.collected_at`, not the messages' publication dates or the file modification time. Collection must have succeeded on the current profile-local date, be at most 24 hours old and at most five minutes ahead of the current clock. A missed previous-day Telegram collection therefore fails a required JSON source even when its individual messages remain recent. An explicitly optional source can be omitted through the normal collector failure handling.

Inspect uncertain failures before allowing a later paid retry; timers must not erase the ledger. Conversations, outputs, caches, configs, images and editions belong outside the public repository.

## Overnight timer

`morning-telegram@.service` / `.timer` runs at **03:10 Europe/Belgrade**, before the separate **03:30** build. It avoids 03:00, when home routers and access points commonly run their nightly restart and a `tg_command` routed over ssh cannot connect; the service timeout still ends before the build. An existing install keeps its old time until the timer is copied again and `systemctl --user daemon-reload` runs; `systemctl --user list-timers 'morning-telegram@*'` shows the next run. Copy both units into `~/.config/systemd/user`, then:

```sh
systemctl --user daemon-reload
systemctl --user enable --now morning-telegram@reader.timer
```

The unit uses the same venv/private environment as the build service, has an eighteen-minute timeout, and does not persist missed runs. Check the first private receipt and service status to verify session/key availability.
