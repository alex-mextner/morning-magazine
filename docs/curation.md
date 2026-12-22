# Reader choices before an edition

The newspaper keeps a private candidate pool and asks its reader what belongs in
the next issue. Source collection may continue at 03:10 Europe/Belgrade. The new
`morning-digest@.timer` sends a bounded selection digest at 11:00. The previous
03:30 automatic build timer must remain disabled for a curated reader. Printing
remains paused until the owner explicitly resumes it; digest and worker services
contain no print command.

## A single reader's recommendation feed

The pipeline is collection, identity grouping, eligibility, ranking, diversity,
confirmed delivery, and explicit feedback. It does not need a separate multiuser
recommendation server. The separation follows [Gorse's feedback data
model](https://gorse.io/docs/concepts/data-source) and
[recommendation pipeline](https://gorse.io/docs/concepts/pipeline).

* **В номер** adds a candidate to the pending selection and contributes a small
  positive term weight.
* **Пропустить** removes the candidate from future digests without contributing a
  negative preference.
* **Не интересно** suppresses that candidate and contributes a small negative
  term weight. One dislike cannot disable a category.
* **Отменить выбор** reverses the current decision and its preference contribution.
* **Собрать PDF** snapshots only explicit pending selections. An assembly contains
  at most twelve approved articles; additional selections remain queued. The
  confirmation lists both counts and all included and remaining headlines.
  Long lists are chunked once per selection snapshot; repeated assembly requests
  reuse those deliveries. A saved selection receives renewed article-specific undo controls and assembly
  access when its old buttons expire, even if there are no new recommendations.
  Renewed article controls share the digest card limit with fresh candidates;
  preparing another digest while those controls are pending does not duplicate them.

Changing a choice cancels an affected edition that has not yet been claimed for
delivery. The other choices remain available for a new assembly. Once the PDF is
handed to the document worker, the card explicitly says that the change affects
future editions. A new choice after assembly joins the next edition's queue.

Delivery, silence and former automatic selections never become likes or dislikes.
Confirmed historical ready/delivered editions can be imported as exposure-only
evidence. A queued or uncertain send is not recorded as shown; its immutable
request remains reserved so a subsequent digest cannot create a second send.

Identity uses canonical source URLs with tracking parameters removed, explicit
event aliases, source fingerprints, and conservative lexical overlap across
different URLs. This is **lexical duplicate detection**, not a multilingual
semantic model. It can miss paraphrases with little shared vocabulary. A later
distribution timestamp alone is not a new story. A revision requires a later
primary publication time and a meaningful version or content change.

Ranking combines source recency, small explicit-feedback term weights, and weak
evidence-backed interest seeds. Feedback decays over ninety days. Seed weights
are capped; subscriptions are evidence of a possible interest, never synthetic
likes. Ads marked by common affiliate/sponsorship indicators are excluded.
Candidates are diversified by source and topic, with no more than two from each
in a digest. The greedy relevance/overlap tradeoff follows the idea in the
[original maximal marginal relevance paper](https://www.cs.cmu.edu/afs/cs/Web/People/jgc/publication/MMR_DiversityBased_Reranking_SIGIR_1998.pdf).

Do not claim a user's sensitive traits from their Telegram history. Private
subscription and feedback evidence stays outside this repository. A future
multilingual embedding stage would need a real model, measured thresholds and
regressions, for example the documented [Sentence Transformers paraphrase
mining approach](https://www.sbert.net/examples/sentence_transformer/applications/paraphrase-mining/README.html).

## Copy and dates

Source `published_at` is the original publication timestamp. A Telegram repost
belongs in `source.distribution`, with its own URL and time. When publication time
is genuinely unknown for an upcoming scheduled event, use `source.observed_at`
and `schedule.starts_at`; do not fabricate a publication date. A known schedule
end prevents recommending an already-ended event; without an end, discovery stops
at the stated start. Invalid schedule or topic metadata is rejected before it can
enter the pool. Supplied Telegram collection receipts must pass the same actual
collection freshness checks as normal source intake.

The default candidate age limit is fourteen days, with continuous recency decay;
it is independent of the old forty-eight-hour print filter. A private profile may
set a different `curation.max_age_hours` for a reading-oriented pool. Nothing is
relabeled as new to pass that limit.

The approval snapshot freezes the selected source, decision, card and reviewed
operator article copy, together with the verified recipient. The PDF preserves
that article body, rather than replacing
it with the short card summary. For raw-source candidates,
`curation.edit_selected: true` requests full copy only after explicit assembly.
Without reviewed article copy or enabled editing, assembly fails visibly and
keeps the selection. Editing uses the existing provider response cache and uncertain
attempt guard. It never manufactures an API receipt or retries an unknown billed
outcome. The frozen edition date stays stable during retries while provider
cooldown checks use the current execution time. A failed snapshot is not silently
requeued by its button: the reader receives a repair-required notice, and an
operator can explicitly run `retry --job <id> --reason <repair>` after fixing it.
Both card publication and selected PDF copy run real TextLint, including
native, Vale, AIW-RU and non-truncated Laya checks. Operator-imported copy is labeled
as operator copy and still goes through that gate.

Digest cards are short: a title of at most 180 characters and a summary of at most
80 words, checked when the provider answer is reviewed; both limits are checked
again when the card is stored. Accepted cards of an answer are stored even when
another card in it is rejected, including a card that a complete TextLint check
blocks. An unavailable or incomplete check is not a rejection: it stops card
editing at that card and leaves the answer cached. An answer that names an
unknown or repeated candidate is rejected whole. A parsed answer that breaks the
card contract is moved to `.edit-cache/.response-rejected/` for audit instead of
being replayed, and the digest re-requests only the missing cards once in the
same run; if that answer is rejected too, the next run requests the missing cards
again. An unparseable or truncated answer stays cached for a parser correction,
as for editions. When card editing fails with a reported error (provider,
TextLint, contract, file or configuration), the digest still goes out with the
cards already stored and the run then fails visibly. Three rejected answers for
the same input are re-requested; a fourth stays cached together with its attempt
marker, so reruns of that input stop billing until both files are inspected.
Meme candidates keep their locked title and body as the card: they pass the same
card gate without a provider call, and one the gate refuses is skipped and listed
under `locked_skipped` in the digest result.

Selected PDFs use one to as many pages as their approved content needs. Every page
gets the project OpenCV density report. Incomplete or blocked reports prevent PDF
delivery, retain selected articles and generate a reader notice. Local failed
artifacts remain available for diagnosis. Successful selected previews still
never enter the print-ready table. Four-page production editions require the same
visual gate. See [visual quality](visual-quality.md).

## Native Telegram integration

`curation.command` is a trusted configured argument vector, normally the enrolled
native `tg-ctl curation` client. The newspaper passes bounded JSON on stdin. It
does not know a bot token, start another Bot API polling loop, change a webhook,
or run commands from incoming messages.

An enrolled Python-only `tg-remote client hook` transport uses
`curation.transport: "native-hook"`. This protocol keeps stdin open until the
single reply arrives; the application preserves that lifecycle and response
budget. The default `"ctl"` transport uses the regular EOF-based CLI contract.

Shared index pages need an explicit `event_id` with
`source.identity_scope: "event"`, or a verified `source.permalink` containing
the article's fragment. A shared annual blog or monthly program URL must not
collapse unrelated entries. Verified distribution links remain duplicate aliases.

The native bridge admits cards durably and returns separate queued, sending,
delivered, uncertain, failed and expired states. Only a confirmed message ID marks
the candidate shown. The worker long-polls the native event queue, verifies bot,
private owner, message, topic and token, commits feedback transactionally, and
then acknowledges the event. Callback IDs are idempotent and sequence fences are
per card. Acknowledgement means the native queue accepted the card edit; actual
edit delivery is proved separately by native status.

A rejected own-scope callback is durably quarantined and acknowledged with a
truthful unchanged-choice message; it cannot block valid later events or train
preferences. Temporary transport failures retain the same event for retry.

The card retains its headline, summary and source after a choice. Only the choice
line and buttons change. The sole consumer remains the existing shared Telegram
daemon. An uncertain outbound result requires reconciliation of the same request
identity, not a new send.

Callback acknowledgement and visible card edits have separate durable states.
The worker reconciles the original native request until its edit is confirmed;
an acknowledgement lost in transit is replayed under the same callback identity.
A failed or unknown edit produces a bounded status notice about the saved choice,
so stale buttons cannot silently misrepresent it. Definitively failed or expired
unsent cards can be offered by a later digest; uncertain sends stay reserved.

## Private configuration

Keep this block in the existing private reader profile. The example IDs are
fixtures, not production destinations:

```json
{
  "curation": {
    "enabled": true,
    "printing_enabled": false,
    "owner_id": 42,
    "chat_id": 42,
    "bot_id": "100",
    "topic_id": null,
    "command": ["/home/reader/.local/bin/tg-ctl", "curation"],
    "max_age_hours": 336,
    "edit_selected": false,
    "interest_seeds": [
      {"terms": ["home", "assistant"], "weight": 0.04,
       "evidence": "private evidence file: public subscription observed on date"}
    ]
  }
}
```

Import an explicit operator-reviewed source batch with `morning-magazine-curation
import --input <private.json> --operator-cards` plus the required profile, state
and output paths. Its `items` follow the existing content contract; its separate
`cards` array contains `id`, `title`, and `summary`. Normal feeds cannot assert a
lint pass, delivered state or reader approval. Historical suppression imports use
`--bootstrap-seen previously_delivered_pdf` or `previously_ready_edition` and do
not publish or train preferences.

The durable SQLite database and its evidence/output directories are private.
Back up this state with the private profile. Losing it loses confirmed exposure
and feedback history, so a deployment must not replace it with a fresh database.

## Document delivery on the bot owner host

The existing authenticated bot-owner-to-newspaper SSH route pulls PDFs through
`morning-magazine-curation document-claim`. That command verifies the immutable
selection, complete text/visual gates, owned artifact path and SHA256 before
durably claiming and exporting at most ten megabytes. It does not export an
arbitrary path or choose a recipient.
The canonical profile, owner, bot, chat and topic are frozen with the approval
snapshot and returned in each claim. The sending worker requires an exact match
with its own trusted destination before invoking Telegram. Drift on either host
blocks delivery instead of sending first and discovering the mismatch at settlement.
Lock acquisition for a pull claim is bounded below its SSH timeout. Busy state
returns an empty/busy response without a late claim after the caller has left.

`morning-magazine-documents` runs on the bot owner host. Its private configuration
contains verified `profile_id`, `owner_id`, `chat_id`, `bot_id`, `topic_id`, the native
`tg_command` argument vector, and fixed `claim_command` / `settle_command` SSH
argument vectors. The job cannot supply any of those commands or destinations.
It also fixes absolute `native_source_root` and `native_config_dir` paths for the
installed native Telegram helpers. Before claiming a PDF, the worker uses the
native configuration parser and bot-identity helper to verify the actual owner
and bot. That same token/chat snapshot is pinned in the sender's environment, so
a concurrent native authentication change cannot retarget the document. Tokens
stay in process memory and never enter job records or receipts.
The worker stores a private local reservation before calling
`tg --automated --topic <verified-topic> --file <owned-spool-file> <caption>`.

Only exit zero with the exact native `OK tg#<message_id>` receipt is considered
delivered. The worker then settles the matching job, request, PDF hash, bot, owner
and topic back on the newspaper host. Only that settlement consumes the exact
approved choices; other or later choices remain pending. A lost settlement
connection replays the receipt without invoking `tg` again.

Native exit 75 means a durable native outbox admission, not delivery. That outbox
has its own at-least-once retry behavior and no documented document idempotency
key. The newspaper worker therefore holds queued or uncertain submissions and
never calls `tg` again for them. They require actual native receipt reconciliation
before the canonical selected queue can be consumed. An interrupted claim with
no local receipt also stays held. Do not reset either journal to force a send.
The assembly button distinguishes a native queued send from an unknown outcome,
states that choices are preserved, and names the operator reconciliation required
before another assembly can proceed.

Install `morning-documents@.service` and its thirty-second timer on the existing
bot owner host; the service needs systemd 254 or newer (`RestartMode=direct`). The
canonical digest/feedback worker and its database remain on the newspaper host.
Keep the two private journals across upgrades. When the SSH route to the newspaper
host is down, or the handoff does not answer within a minute (a stalled route or a
busy newspaper host), for example during the nightly network restart, the worker
itself exits 75 (the standard temporary-failure status) and systemd retries the
poll after thirty seconds instead of marking the service failed. The worker reads
ssh's error message to tell a route outage from a rejection, so the claim and
settle commands must keep ssh's default log level (no `-q`). A host key or login
failure that ssh reports, an outage longer than ten minutes and any other error
leave the service failed. Such a retry runs without the timer. To pause delivery,
stop the timer and wait until
`systemctl --user is-active morning-documents@<profile>.service` reports
`inactive` or `failed`; a pending retry ends by itself within about fifteen
minutes. Never stop the service while a poll runs: it may be claiming or handing a
PDF to `tg`, and an interrupted send is held for manual reconciliation.

## Focused verification

`python -m unittest discover -s tests -p test_curation.py -v` covers URL and lexical
duplicates, original publication versus revisions, pending/uncertain sends,
owner binding, per-card sequence ordering, idempotence, undo, neutral skips,
approved-only assembly snapshots and exact consumption after delivery. No test
sends a message or fabricates a real reader's choice. Full suites belong in CI.
