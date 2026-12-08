# RSS article and image intake

Enable `enrich` for feeds that supply only a headline, link and original publication date, or when article text and a publisher image are useful. Ordinary RSS still uses the publisher's excerpt.

```json
{"download_source_images": true, "sources": [{"type": "rss", "name": "Hugging Face Blog", "url": "https://huggingface.co/blog/feed.xml", "category": "ai", "enrich": true, "article_domains": ["huggingface.co"], "article_limit": 6, "limit": 20}]}
```

Initial and redirected article URLs must remain on an explicitly allowed HTTPS domain. The collector checks RSS `pubDate` or Atom `published` before fetching; `updated` does not establish original publication. It fetches at most eight dated articles per configured feed and inspects at most 100 entries.

Extraction reuses the bounded primary-source HTML reader. An article needs a heading and at least 200 characters of source text. HTML publication metadata takes priority: a newer feed entry cannot make an old article fresh. Otherwise, the original feed date is retained with its feed URL and field in `source.date_evidence`.

Images are optional, size-limited and checked by Pillow. They remain in the private asset directory with publisher credit and a rights note. Downloading does not license public redistribution; do not commit images or editions to the engine repository.

Individual article failures are recorded and skipped. Feed-fetch failures follow the source's `optional` setting. Receipts record scanned entries and attempted downloads. No eligible articles means no filler. RSS enrichment itself makes no model call; `build --live --edit` explicitly enables billed search and Russian editing.
