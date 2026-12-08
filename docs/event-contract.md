# Input contract

Collectors produce a UTF-8 JSON object with `items` and optional `collection_failures`. The structural schema is [events.schema.json](events.schema.json). Runtime checks also enforce source spans, local image boundaries, editorial rules, timestamps, font coverage and printed-text fidelity. The schema alone does not make an edition ready.

Every item needs `id`, `category`, `title`, `body`, `audience` and `source`. Store the actual original text in `source.text`, its author in `source.author` and a retrievable source link in `source.url`. An AI search answer is not original evidence. `source.observed_at` optionally records when a collector observed the source; it does not establish publication freshness. `source.published_at` or `event_at` must be an ISO 8601 timestamp with a timezone. `event_id` can identify one real event reported by several URLs; otherwise the source URL is the duplicate key. `source_event_ids` lists every contributing event in a grouped story; selection and printed history compare every identity, so a later overlapping subset is also a duplicate. Older Telegram receipts retain the same exact IDs in `source.messages`.

```json
{
  "items": [{
    "id": "collector-stable-id",
    "event_id": "upstream-event-id",
    "category": "agents",
    "title": "Короткий русский заголовок",
    "body": "Проверенное описание завершённого результата.",
    "event_at": "2026-12-06T08:00:00+01:00",
    "audience": "ultra",
    "verified": true,
    "result_url": "https://example.org/result",
    "source": {
      "url": "https://example.org/result",
      "author": "Автор результата",
      "text": "Original evidence, not the collector's invented summary."
    }
  }]
}
```

This is a structural example, not a real accomplishment. All public fixtures are explicitly labelled demos and cannot be printed through the ready-edition path.

## Optional content

| Field | Meaning |
|---|---|
| `quote` | An unchanged contiguous span of `source.text`. Newly selected model quotes are at most 12 words with a photo or 25 without one, at most two per edition; existing supplied quotes remain unchanged. Omit unused fields instead of supplying `null`. |
| `image` | `{path, credit, rights}`. The JPEG, PNG or WebP file must exist under `--assets`; no traversal outside that directory. The layout scales to fit without cropping. `rights` records the collector's evidence; it does not confer a license. |
| `chart` | `{unit, source, values: [{label, value}]}`. One to six finite nonnegative numeric values. The renderer draws actual bars. |
| `audience` | Required nonempty string: `public` or the exact profile ID. Missing, empty and non-string values are malformed items; generic `personal` and other reader IDs are excluded as different audiences. |
| `page` | Optional preferred page 1–4. The packer may use another page to preserve complete copy; cover memes always stay on page 1. Long articles can continue across the two columns of one page. Whole stories without enough space are deferred, never clipped or shrunk. |
| `importance` | Numeric secondary rank within the configured section priority. |

## Conditional categories

- `agents`: `verified: true` and `result_url` are required. A proposed plan or a worker's unverified success message is not a result.
- `politics`, `science`, `spacex`, `tesla`: require `material: true` and `occurred: true`. Politics additionally needs `direct_relevance: true` or `importance >= 95`.
- `weather`: `weather_alert`, an absolute `temperature_delta_c` at least the threshold, or a material `forecast_change` from the optional weather intake. The collector must calculate the comparison honestly and distinguish forecasts from official alerts.
- `pets`: `due_at` must be due within 36 hours; overdue items remain eligible. Upstream collectors own completed-reminder suppression.
- `meme`: at most one, on the cover only, without a separate rubric. Its image requires `provenance: existing_published_meme`, `generated: false`, `source_url` for the original public image, `rights_verified: true`, a substantive publication `context`, the usual credit/rights fields, and `source.published_at`. These metadata record evidence checked by the collector; claiming a flag is not a license. Omit the meme if no suitable existing image is available. Generated illustrations and humorous text fallbacks are rejected even in demos.
- `friends`, `local`, `culture`, `home`, `ai`, `reading`: normal topic, audience and freshness rules. `reading` can be older when deliberately selected.

The default profile excludes items older than 48 hours except pets/reading. Every selected production item still needs an event or publication timestamp. No eligible stories means no issue. Finding no fresh AI articles does not block otherwise valid personal news. Real provider failures remain visible blocking errors, as do required source failures.

## Collection and private state

Profile `sources` entries support JSON, RSS and optional weather inputs. JSON paths resolve relative to the profile directory. Ordinary RSS uses feed text; `enrich: true` fetches original articles from explicit allowed domains, as described in [RSS intake](rss-followup.md). [Weather intake](weather-followup.md) preserves deterministic copy with `copy_locked: true`; this does not skip TextLint or publication validation. [Telegram intake](telegram-intake.md) runs as a separate read-only collector and supplies a private JSON source. Its reports retain `source.evidence_kind: telegram_report` and `primary_source_verified: false`; the editor must name the reporting source.

The receipt retains selected/rejected IDs, original evidence, editing usage, lint reports and collection failures. Treat it and the SQLite database as private. Do not commit real conversations, subscription feeds, device identities, API keys, source images or editions to the public engine repository.

## Editorial selection

The optional model edit has one response row per candidate ID. A row contains `title` and `body` (and optionally an exact `quote`), or `omit: true` with a nonempty `reason` of at most 300 characters. Omitted stories are recorded with their original ID, title and source URL. Invalid model rows are rejected as invalid items; a malformed response envelope remains an error. Deterministic `copy_locked` items do not go to the model and still pass the ordinary Russian-copy, TextLint and layout checks.

When editing, selection first applies source validity, audience, freshness, event and duplicate rules. Topic pools are formed before the bounded pool of up to 16 goes to the existing edit call, so a high-volume feed cannot remove every personal/local candidate. Default relative targets are personal 30, technology 25, local/culture 20, verified work 15 and home 10; `editorial_targets` can override positive weights and a section can set its `pool`. Empty pools redistribute their opportunities without filler. Final section and edition limits are applied after editorial omissions. Copy may use up to 160 words with a photo or 220 without; these are ceilings, not targets. Measured layout defers complete stories that cannot fit, preserving all printed text and quotes. Selection reasons, exceptions, deferrals and actual page/column/topic area measurements remain in the private receipt.
