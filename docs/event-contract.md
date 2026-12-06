# Input contract

Collectors produce a UTF-8 JSON object with `items` and optional `collection_failures`. The structural schema is [events.schema.json](events.schema.json). Runtime checks also enforce source spans, local image boundaries, editorial rules, timestamps, font coverage and printed-text fidelity. The schema alone does not make an edition ready.

Every item needs `id`, `category`, `title`, `body` and `source`. Store the actual original text in `source.text`, its author in `source.author` and a retrievable source link in `source.url`. An AI search answer is not original evidence. `source.published_at` or `event_at` must be an ISO 8601 timestamp with a timezone. `event_id` can identify one real event reported by several URLs; otherwise the source URL is the duplicate key.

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
| `image` | `{path, credit, rights}`. The file must exist under `--assets`; no traversal outside that directory. The layout scales to fit without cropping. `rights` records the collector's evidence; it does not confer a license. |
| `chart` | `{unit, source, values: [{label, value}]}`. One to six finite nonnegative numeric values. The renderer draws actual bars. |
| `audience` | `public`, `personal` or the exact profile ID. An explicit other reader ID is excluded. |
| `page` | Optional integer 1–4. Otherwise stories are spread across four pages. An oversized story fails rather than shrinking the type. |
| `importance` | Numeric secondary rank within the configured section priority. |

## Conditional categories

- `agents`: `verified: true` and `result_url` are required. A proposed plan or a worker's unverified success message is not a result.
- `politics`, `science`, `spacex`, `tesla`: require `material: true` and `occurred: true`. Politics additionally needs `direct_relevance: true` or `importance >= 95`.
- `weather`: `weather_alert` or an absolute `temperature_delta_c` at least the profile threshold. The collector must calculate the comparison honestly; this package has no weather API adapter yet.
- `pets`: `due_at` must be due within 36 hours; overdue items remain eligible. Upstream collectors own completed-reminder suppression.
- `meme`: at most one per edition. Images require provenance like every other image.
- `friends`, `ai`, `reading`: normal priority, audience and freshness rules. `reading` can be older when deliberately selected.

The default profile excludes items older than 48 hours except pets/reading. Every selected production item still needs an event or publication timestamp. No eligible stories means no issue. Finding no fresh AI articles does not block otherwise valid personal news. Real provider failures remain visible blocking errors, as do required source failures.

## Collection and private state

Profile `sources` entries support `{ "type": "json", "path": "events.json" }` and `{ "type": "rss", "url": "https://publisher/feed.xml", "category": "ai" }`. JSON paths resolve relative to the profile directory. RSS uses feed text, not an invented fetched article. Social, agent, weather and pet integrations can emit the same JSON contract after obtaining authorized access.

The receipt retains selected/rejected IDs, original evidence, editing usage, lint reports and collection failures. Treat it and the SQLite database as private. Do not commit real conversations, subscription feeds, device identities, API keys, source images or editions to the public engine repository.
