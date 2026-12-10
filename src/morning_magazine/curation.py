"""Private candidates, confirmed exposures and reversible explicit reader choices."""

import json
import math
import secrets
import sqlite3
import uuid
from pathlib import Path

from .content import IssueError, _category_rejection, digest, timestamp, validate_item
from . import curation_identity as identity
from .editor import CARD_SUMMARY_CHAR_LIMIT, CARD_TITLE_CHAR_LIMIT, _validate_lint_report

BUTTONS = [
    [
        {"action": "include", "label": "В номер"},
        {"action": "skip", "label": "Пропустить"},
    ],
    [{"action": "dislike", "label": "Не интересно"}],
]
UNDO = [[{"action": "undo", "label": "Отменить выбор"}]]
ASSEMBLE = [[{"action": "assemble", "label": "Собрать PDF"}]]
CHOICES = {
    "include": "Выбрано в номер",
    "skip": "Пропущено",
    "dislike": "Не интересно",
    "undo": "Выбор отменён",
}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def scope(profile):
    config = profile.get("curation", {})
    if not isinstance(config, dict):
        raise IssueError("curation must be an object")
    if type(config.get("chat_id")) is not int or config["chat_id"] <= 0:
        raise IssueError("Curation requires the verified owner's private chat")
    if config.get("owner_id") != config["chat_id"]:
        raise IssueError("Curation is restricted to the verified owner")
    if not isinstance(config.get("bot_id"), str) or not config["bot_id"].isdigit():
        raise IssueError("Curation requires the verified bot ID")
    topic = config.get("topic_id")
    if topic is not None and (type(topic) is not int or topic <= 0):
        raise IssueError("Curation topic_id must be a positive integer or null")
    return {
        "kind": "curation",
        "bot_id": config["bot_id"],
        "chat_id": config["chat_id"],
    }


def destination(profile):
    native = scope(profile)
    if not isinstance(profile.get("id"), str) or not profile["id"]:
        raise IssueError("The canonical reader profile is required")
    return {
        "profile_id": profile["id"],
        "owner_id": profile["curation"]["owner_id"],
        "bot_id": native["bot_id"],
        "chat_id": native["chat_id"],
        "topic_id": profile["curation"].get("topic_id"),
    }


def selection_summary(included, remaining):
    """Format a bounded confirmation without queueing or sending anything."""
    lines = ["В этот выпуск:"] + ["• " + row["card"]["title"] for row in included]
    if remaining:
        lines += ["Останутся для следующего выпуска:"] + [
            "• " + row["card"]["title"] for row in remaining
        ]
    counts = f"Материалов в PDF: {len(included)}. Остаётся в очереди: {len(remaining)}."
    listing = "\n".join(lines)
    if len(listing.encode("utf-16-le")) // 2 <= 2800:
        return counts + "\n\n" + listing, []
    chunks, chunk = [], []
    for line in lines:
        if len(("\n".join(chunk + [line])).encode("utf-16-le")) // 2 > 3400:
            chunks.append("\n".join(chunk))
            chunk = []
        chunk.append(line)
    if chunk:
        chunks.append("\n".join(chunk))
    return counts + "\nПолные списки материалов стоят в очереди на отправку.", chunks


def _card_text(row):
    card, item = row["card"], row["item"]
    text = (
        card["title"] + "\n\n" + card["summary"] + "\n\n"
        + item["source"]["author"] + "\n"
        + item["source"].get("permalink", item["source"]["url"])
    )
    if row["revision"] > 1:
        text += "\nОбновлённый материал"
    return text


def _seed_weight(features, seeds):
    weak = 0
    for seed in seeds:
        if not isinstance(seed, dict) or not seed.get("evidence"):
            continue
        if features & set(seed.get("terms", [])):
            weak += min(0.08, max(0, float(seed.get("weight", 0.04))))
    return weak


def _candidate_topic(row):
    topics = row["item"]["source"].get("topics", [])
    return (
        topics[0]
        if isinstance(topics, list) and topics and isinstance(topics[0], str)
        else row["item"]["category"]
    )


def _diversity_eligible(pool, sources, categories):
    return [
        row for row in pool
        if sources.get(row["item"]["source"]["author"], 0) < 2
        and categories.get(_candidate_topic(row), 0) < 2
    ]


def _diverse_candidates(pool, limit):
    chosen, sources, categories = [], {}, {}
    while pool and len(chosen) < limit:
        eligible = _diversity_eligible(pool, sources, categories)
        if not eligible:
            break

        def score(row):
            redundancy = max(
                (identity.similarity(row["features"], old["features"]) for old in chosen),
                default=0,
            )
            return (0.8 * row["score"] - 0.2 * redundancy, row["candidate_id"])

        best = max(eligible, key=score)
        chosen.append(best)
        pool.remove(best)
        source, category = best["item"]["source"]["author"], _candidate_topic(best)
        sources[source] = sources.get(source, 0) + 1
        categories[category] = categories.get(category, 0) + 1
    return [
        {key: value for key, value in row.items() if key != "features"}
        for row in chosen
    ]


class Store:
    def __init__(self, path, timeout=30):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, timeout=timeout)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS candidates (
          profile TEXT NOT NULL, id TEXT NOT NULL, story TEXT NOT NULL,
          item TEXT NOT NULL, fingerprint TEXT NOT NULL, features TEXT NOT NULL,
          published_at TEXT NOT NULL, created_at TEXT NOT NULL, revision INTEGER NOT NULL,
          card TEXT, lint TEXT, PRIMARY KEY(profile,id));
        CREATE INDEX IF NOT EXISTS candidate_story ON candidates(profile,story,revision);
        CREATE INDEX IF NOT EXISTS candidate_fingerprint ON candidates(profile,fingerprint);
        CREATE TABLE IF NOT EXISTS aliases (
          profile TEXT NOT NULL, alias TEXT NOT NULL, story TEXT NOT NULL,
          PRIMARY KEY(profile,alias));
        CREATE TABLE IF NOT EXISTS exposures (
          profile TEXT NOT NULL, candidate TEXT NOT NULL, shown_at TEXT NOT NULL,
          reason TEXT NOT NULL, PRIMARY KEY(profile,candidate));
        CREATE TABLE IF NOT EXISTS decisions (
          profile TEXT NOT NULL, candidate TEXT NOT NULL, choice TEXT NOT NULL,
          changed_at TEXT NOT NULL, event_seq INTEGER NOT NULL, consumed_job TEXT,
          PRIMARY KEY(profile,candidate));
        CREATE TABLE IF NOT EXISTS deliveries (
          token TEXT PRIMARY KEY, profile TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL,
          candidate TEXT, batch TEXT NOT NULL, envelope TEXT NOT NULL,
          state TEXT NOT NULL, message_id INTEGER, created_at TEXT NOT NULL,
          expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS callbacks (
          callback_id TEXT PRIMARY KEY, profile TEXT NOT NULL, token TEXT NOT NULL,
          event_seq INTEGER NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rejected_callbacks (
          callback_id TEXT PRIMARY KEY, profile TEXT NOT NULL, event TEXT NOT NULL,
          reason TEXT NOT NULL, ack TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS card_edits (
          token TEXT PRIMARY KEY, profile TEXT NOT NULL, callback_id TEXT NOT NULL,
          event_seq INTEGER NOT NULL, ack TEXT NOT NULL, state TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, profile TEXT NOT NULL, status TEXT NOT NULL,
          created_at TEXT NOT NULL, snapshot TEXT NOT NULL, result TEXT,
          delivery_id TEXT UNIQUE NOT NULL);
        """)

    def close(self):
        self.db.close()

    def _publication_time(self, item, now):
        published = item["source"].get("published_at")
        schedule = item.get("schedule")
        if not published and isinstance(schedule, dict) and schedule.get("starts_at"):
            timestamp(schedule["starts_at"])
            published = item["source"].get("observed_at")
        if not published:
            raise IssueError(
                "Curation needs a primary publication time or an observed dated event schedule"
            )
        if timestamp(published).timestamp() > now.timestamp() + 300:
            raise IssueError("Source publication time is in the future")
        return published

    def _story_from_aliases(self, profile, aliases):
        for alias in sorted(aliases):
            found = self.db.execute(
                "SELECT story FROM aliases WHERE profile=? AND alias=?",
                (profile, alias),
            ).fetchone()
            if found:
                return found["story"]
        return None

    def _matching_story(self, item, profile, aliases):
        existing = self.db.execute(
            "SELECT * FROM candidates WHERE profile=? AND fingerprint=? LIMIT 1",
            (profile, identity.source_fingerprint(item)),
        ).fetchone()
        if existing and not identity.lexical_duplicate(json.loads(existing["item"]), item):
            existing = None
        story = existing["story"] if existing else None
        story = story or self._story_from_aliases(profile, aliases)
        if not story:
            for row in self.db.execute(
                "SELECT * FROM candidates WHERE profile=? ORDER BY created_at DESC LIMIT 2000",
                (profile,),
            ):
                if identity.lexical_duplicate(json.loads(row["item"]), item):
                    return row["story"], row
        return story, existing

    def _insert_revision(self, item, profile, now, published, story, latest):
        story = story or digest(
            {
                "source": identity.canonical_url(
                    item["source"].get("permalink", item["source"]["url"]),
                    keep_fragment=bool(item["source"].get("permalink")),
                ),
                "event": item.get("event_id"),
            }
        )[:24]
        revision = latest["revision"] + 1 if latest else 1
        fingerprint = identity.source_fingerprint(item)
        candidate = digest({"story": story, "evidence": fingerprint})[:24]
        self.db.execute(
            "INSERT OR IGNORE INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                profile, candidate, story, encoded(item), fingerprint,
                encoded(identity.features(item)), timestamp(published).isoformat(),
                now.isoformat(), revision, None, None,
            ),
        )
        return story, candidate, revision, "revision" if latest else "new"

    def _ingest_item(self, item, profile, now):
        published = self._publication_time(item, now)
        aliases = identity.aliases(item)
        story, existing = self._matching_story(item, profile, aliases)
        latest = (
            self.db.execute(
                "SELECT * FROM candidates WHERE profile=? AND story=? ORDER BY revision DESC LIMIT 1",
                (profile, story),
            ).fetchone()
            if story else None
        )
        if latest and (
            (existing and existing["fingerprint"] == identity.source_fingerprint(item))
            or not identity.meaningful_revision(json.loads(latest["item"]), item)
        ):
            candidate, revision, outcome = latest["id"], latest["revision"], "duplicate"
        else:
            story, candidate, revision, outcome = self._insert_revision(
                item, profile, now, published, story, latest
            )
        for alias in aliases:
            self.db.execute(
                "INSERT OR IGNORE INTO aliases VALUES (?,?,?)", (profile, alias, story)
            )
        return {
            "id": item["id"], "candidate_id": candidate,
            "outcome": outcome, "revision": revision,
        }

    def ingest(self, items, profile, now, assets):
        """Fold source aliases without resetting delivery or decision history."""
        result = []
        with self.db:
            for item in items:
                validate_item(item, assets)
                if item["audience"] in ("public", profile["id"]):
                    result.append(self._ingest_item(item, profile["id"], now))
        return result

    def candidate(self, profile, candidate):
        row = self.db.execute(
            "SELECT * FROM candidates WHERE profile=? AND id=?", (profile, candidate)
        ).fetchone()
        if not row:
            raise IssueError("Unknown curation candidate")
        value = dict(row)
        for field in ("item", "features", "card", "lint"):
            value[field] = json.loads(value[field]) if value[field] else None
        return value

    def save_card(self, profile, candidate, card, report):
        if not isinstance(card, dict) or any(
            not isinstance(card.get(key), str) or not card[key].strip()
            for key in ("title", "summary")
        ):
            raise IssueError("Card needs a title and summary")
        if (
            len(card["title"]) > CARD_TITLE_CHAR_LIMIT
            or len(card["summary"]) > CARD_SUMMARY_CHAR_LIMIT
        ):
            raise IssueError("Card copy exceeds the digest budget")
        if (
            report.get("schema") != "morning-lint@1"
            or report.get("complete") is not True
        ):
            raise IssueError("Card needs a complete TextLint receipt")

        row = self.candidate(profile, candidate)
        articles = report.get("articles", [])
        if len(articles) != 1 or articles[0].get("id") != row["item"]["id"]:
            raise IssueError("Card lint receipt does not identify its source")
        _validate_lint_report(articles[0].get("report"), row["item"], {})
        with self.db:
            self.db.execute(
                "UPDATE candidates SET card=?,lint=? WHERE profile=? AND id=?",
                (encoded(card), encoded(report), profile, candidate),
            )

    def bootstrap_seen(self, profile, candidates, now, reason):
        if reason not in ("previously_delivered_pdf", "previously_ready_edition"):
            raise IssueError("Unsupported exposure provenance")
        with self.db:
            for candidate in candidates:
                self.candidate(profile, candidate)
                self.db.execute(
                    "INSERT OR IGNORE INTO exposures VALUES (?,?,?,?)",
                    (profile, candidate, now.isoformat(), reason),
                )

    def weights(self, profile, now):
        weights = {}
        rows = self.db.execute(
            "SELECT d.*,c.features FROM decisions d JOIN candidates c ON c.profile=d.profile AND c.id=d.candidate WHERE d.profile=? AND d.choice IN ('include','dislike')",
            (profile["id"],),
        )
        for row in rows:
            age = max(0, (now - timestamp(row["changed_at"])).total_seconds() / 86400)
            strength = (0.10 if row["choice"] == "include" else -0.06) * math.exp(
                -age / 90
            )
            for feature in json.loads(row["features"]):
                weights[feature] = max(
                    -0.5, min(0.5, weights.get(feature, 0) + strength)
                )
        return weights

    def _ranked_candidate(self, row, profile, now, weights, require_card):
        item, features = json.loads(row["item"]), set(json.loads(row["features"]))
        if require_card and not row["card"]:
            return None
        sections = profile.get("sections", {})
        if item["category"] not in sections or not sections[item["category"]].get("enabled", True):
            return None
        if _category_rejection(item, profile, now):
            return None
        schedule = item.get("schedule", {})
        until = schedule.get("ends_at") or schedule.get("starts_at")
        if until and timestamp(until) < now:
            return None
        age = max(0, (now - timestamp(row["published_at"])).total_seconds() / 3600)
        max_age = profile.get("curation", {}).get("max_age_hours", 336)
        if age > max_age or identity.advertising_score(item) >= 0.5:
            return None
        preference = sum(weights.get(term, 0) for term in features) / max(1, len(features))
        weak = _seed_weight(features, profile.get("curation", {}).get("interest_seeds", []))
        score = 0.55 * math.exp(-age / 72) + min(0.16, weak) + preference
        return {
            "candidate_id": row["id"], "item": item, "features": features,
            "score": score,
            "reason": {
                "age_hours": round(age, 1),
                "explicit_preference": round(preference, 4),
                "weak_seed": min(0.16, weak),
            },
        }

    def ranked(self, profile, now, limit=10, require_card=True):
        if type(limit) is not int or not 1 <= limit <= 12:
            raise IssueError("Digest limit must be between 1 and 12")
        weights = self.weights(profile, now)
        rows = self.db.execute(
            """SELECT c.* FROM candidates c
          WHERE c.profile=? AND NOT EXISTS (SELECT 1 FROM exposures e WHERE e.profile=c.profile AND e.candidate=c.id)
          AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.profile=c.profile AND d.candidate=c.id AND d.choice!='undo')
          AND NOT EXISTS (SELECT 1 FROM deliveries x WHERE x.profile=c.profile AND x.candidate=c.id AND x.state NOT IN ('failed','expired'))
          AND NOT EXISTS (SELECT 1 FROM candidates n WHERE n.profile=c.profile AND n.story=c.story AND n.revision>c.revision)
          ORDER BY c.created_at DESC LIMIT 2000""",
            (profile["id"],),
        )
        pool = []
        for row in rows:
            candidate = self._ranked_candidate(row, profile, now, weights, require_card)
            if candidate:
                pool.append(candidate)
        return _diverse_candidates(pool, limit)

    def _delivery(self, profile, now, batch, text, buttons, candidate=None):
        limit = 3500 if candidate else 4000
        if len(text.encode("utf-16-le")) // 2 > limit:
            raise IssueError("A digest card exceeds Telegram's atomic message budget")
        token, request = secrets.token_urlsafe(18), str(uuid.uuid4())
        expires = int(now.timestamp()) + 14 * 86400
        envelope = {
            **scope(profile),
            "op": "publish",
            "request_id": request,
            "card": {
                "token": token,
                "text": text,
                "topic_id": profile["curation"].get("topic_id"),
                "expires_at": expires,
                "disable_notification": True,
                "buttons": buttons,
            },
        }
        self.db.execute(
            "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                token,
                profile["id"],
                request,
                candidate,
                batch,
                encoded(envelope),
                "prepared",
                None,
                now.isoformat(),
                expires,
            ),
        )
        return envelope

    def _active_control(self, profile_id, candidate, now):
        return self.db.execute(
            "SELECT 1 FROM deliveries WHERE profile=? AND candidate IS ? AND expires_at>? AND state NOT IN ('failed','expired') LIMIT 1",
            (profile_id, candidate, int(now.timestamp())),
        ).fetchone()

    def _renew_selection_controls(self, profile, now, limit, batch):
        result = []
        for selected in self.selected(profile["id"]):
            if len(result) >= limit:
                break
            if self._active_control(profile["id"], selected["id"], now):
                continue
            row = self.candidate(profile["id"], selected["id"])
            text = _card_text(row)
            notice = "\n\nМатериал из сохранённой подборки."
            if len((text + notice).encode("utf-16-le")) // 2 <= 3500:
                text += notice
            result.append(self._delivery(profile, now, batch, text, UNDO, row["id"]))
        return result

    def prepare_digest(self, profile, now, limit=10):
        rows = self.ranked(profile, now, limit)
        batch = str(uuid.uuid4())
        with self.db:
            result = self._renew_selection_controls(profile, now, limit, batch)
            for ranked in rows[:limit - len(result)]:
                row = self.candidate(profile["id"], ranked["candidate_id"])
                result.append(
                    self._delivery(profile, now, batch, _card_text(row), BUTTONS, row["id"])
                )
            if result:
                text = "Выберите материалы кнопкой «В номер». «Пропустить» не влияет на интересы. «Не интересно» учитывается в следующих подборках. Выбор можно отменить.\n\n«Собрать PDF» создаст выпуск только из выбранных материалов. Печать приостановлена."
                result.append(self._delivery(profile, now, batch, text, ASSEMBLE))
            elif self.selected(profile["id"]) and not self._active_control(profile["id"], None, now):
                result.append(self._delivery(
                    profile, now, "selection-access:" + batch,
                    "Ваши выбранные материалы сохранены. Кнопка позволяет собрать выпуск или проверить состояние уже начатой сборки. Печать приостановлена.",
                    ASSEMBLE,
                ))
        return result

    def pending_deliveries(self, profile):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT envelope FROM deliveries WHERE profile=? AND state IN ('prepared','queued','sending','uncertain') ORDER BY created_at,rowid",
                (profile,),
            )
        ]

    def failure_notice(self, profile, job, now):
        batch = "failed:" + job
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM deliveries WHERE profile=? AND batch=?",
                (profile["id"], batch),
            ).fetchone():
                return
            self._delivery(
                profile,
                now,
                batch,
                "Выбранный выпуск не прошёл проверку текста или вёрстки. Материалы сохранены. Можно изменить выбор и собрать новый набор. Повтор прежнего набора заблокирован до исправления; после исправления оператор запустит его снова. Печать не запускалась.",
                ASSEMBLE,
            )

    def prepare_edit(self, profile, event, ack):
        token, sequence = event.get("token"), event.get("event_seq")
        if type(sequence) is not int or sequence <= 0:
            return
        with self.db:
            if not self.db.execute(
                "SELECT 1 FROM deliveries WHERE profile=? AND token=?", (profile, token)
            ).fetchone():
                return
            self.db.execute(
                "INSERT INTO card_edits VALUES (?,?,?,?,?,?) ON CONFLICT(token) DO UPDATE SET callback_id=excluded.callback_id,event_seq=excluded.event_seq,ack=excluded.ack,state=excluded.state WHERE excluded.event_seq>card_edits.event_seq",
                (
                    token,
                    profile,
                    ack["callback_id"],
                    sequence,
                    encoded(ack),
                    "prepared",
                ),
            )

    def record_edit(self, profile, token, callback, state, now):
        if state not in (
            "accepted",
            "queued",
            "sending",
            "delivered",
            "uncertain",
            "failed",
            "none",
        ):
            raise IssueError("Unknown native card edit state")
        with self.db:
            edit = self.db.execute(
                "SELECT * FROM card_edits WHERE profile=? AND token=? AND callback_id=?",
                (profile["id"], token, callback),
            ).fetchone()
            if not edit:
                return
            self.db.execute(
                "UPDATE card_edits SET state=? WHERE token=?", (state, token)
            )
            if state not in ("uncertain", "failed"):
                return
            batch = "edit-attention:" + callback
            if self.db.execute(
                "SELECT 1 FROM deliveries WHERE profile=? AND batch=?",
                (profile["id"], batch),
            ).fetchone():
                return
            row = self.db.execute(
                "SELECT candidate FROM deliveries WHERE token=?", (token,)
            ).fetchone()
            title, choice = "Morning Magazine", "Сохранённое решение остаётся в силе"
            if row and row["candidate"]:
                candidate = self.candidate(profile["id"], row["candidate"])
                title = candidate["card"]["title"]
                decision = self.db.execute(
                    "SELECT choice FROM decisions WHERE profile=? AND candidate=?",
                    (profile["id"], row["candidate"]),
                ).fetchone()
                if decision:
                    choice = CHOICES[decision["choice"]]
            text = (
                title
                + "\n\n"
                + choice
                + ". Telegram не подтвердил обновление карточки. Её кнопки могут показывать прежнее состояние. Оператору нужно проверить доставку обновления; повторная отправка статьи не запускается."
            )
            self._delivery(profile, now, batch, text, ASSEMBLE)

    def record_delivery(self, profile, request_id, receipt, now):
        status = receipt.get("status")
        if status not in (
            "queued",
            "sending",
            "delivered",
            "uncertain",
            "failed",
            "expired",
        ):
            raise IssueError("Unknown native curation delivery status")
        if receipt.get("request_id") != request_id:
            raise IssueError("Native delivery request identity mismatch")
        with self.db:
            row = self.db.execute(
                "SELECT * FROM deliveries WHERE profile=? AND request_id=?",
                (profile, request_id),
            ).fetchone()
            if not row:
                raise IssueError("Unknown native delivery receipt")
            envelope = json.loads(row["envelope"])
            for key, expected in (
                ("kind", "curation"),
                ("bot_id", envelope["bot_id"]),
                ("chat_id", envelope["chat_id"]),
                ("token", row["token"]),
            ):
                if receipt.get(key) != expected:
                    raise IssueError("Native delivery receipt scope mismatch")
            if row["state"] == "delivered":
                return
            message_id = receipt.get("message_id")
            if status == "delivered" and (
                type(message_id) is not int or message_id <= 0
            ):
                raise IssueError("Delivered native card lacks a confirmed message ID")
            self.db.execute(
                "UPDATE deliveries SET state=?,message_id=? WHERE request_id=?",
                (status, message_id, request_id),
            )
            if status == "delivered" and row["candidate"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO exposures VALUES (?,?,?,?)",
                    (profile, row["candidate"], now.isoformat(), "telegram_delivered"),
                )

    def selected(self, profile):
        return [
            dict(row)
            for row in self.db.execute(
                """SELECT c.id,c.story,c.revision,d.event_seq,c.item,c.card
                FROM candidates c JOIN decisions d ON d.profile=c.profile AND d.candidate=c.id
                WHERE c.profile=? AND d.choice='include' AND d.consumed_job IS NULL
                AND NOT EXISTS (SELECT 1 FROM candidates n JOIN decisions nd ON nd.profile=n.profile AND nd.candidate=n.id
                    WHERE n.profile=c.profile AND n.story=c.story AND n.revision>c.revision AND nd.choice='include' AND nd.consumed_job IS NULL)
                ORDER BY d.changed_at,c.id""",
                (profile,),
            )
        ]

    def _queue_job(self, profile, now, recipient):
        active = self.db.execute(
            "SELECT id,snapshot FROM jobs WHERE profile=? AND status IN ('queued','building','built','delivering') ORDER BY created_at LIMIT 1",
            (profile,),
        ).fetchone()
        if active:
            if any(
                row.get("destination") != recipient
                for row in json.loads(active["snapshot"])
            ):
                raise IssueError(
                    "The active edition has a different verified destination"
                )
            return active["id"]
        selection = self.selected(profile)[:12]
        if not selection:
            return None
        snapshot = [
            {
                "candidate_id": row["id"],
                "event_seq": row["event_seq"],
                "choice": "include",
                "item": json.loads(row["item"]),
                "card": json.loads(row["card"]),
                "destination": recipient,
                "superseded": [
                    dict(old)
                    for old in self.db.execute(
                        "SELECT c.id AS candidate_id,d.event_seq FROM candidates c JOIN decisions d ON d.profile=c.profile AND d.candidate=c.id WHERE c.profile=? AND c.story=? AND c.revision<? AND d.choice='include' AND d.consumed_job IS NULL",
                        (profile, row["story"], row["revision"]),
                    )
                ],
            }
            for row in selection
        ]
        job = digest({"profile": profile, "selection": snapshot})[:24]
        self.db.execute(
            "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?)",
            (
                job,
                profile,
                "queued",
                now.isoformat(),
                encoded(snapshot),
                None,
                str(uuid.uuid4()),
            ),
        )
        return job

    def _cancel_selection_job(self, job, now):
        previous = json.loads(job["result"]) if job["result"] else {}
        previous.update(cancelled_at=now.isoformat(), reason="reader_changed_selection")
        self.db.execute(
            "UPDATE jobs SET status='cancelled',result=? WHERE id=?",
            (encoded(previous), job["id"]),
        )

    def _choice_effect(self, profile, candidate, action, now):
        cancelled, claimed, effect = False, False, ""
        for job in self.db.execute(
            "SELECT * FROM jobs WHERE profile=? AND status IN ('queued','building','built','delivering','failed')",
            (profile,),
        ).fetchall():
            included = {row["candidate_id"] for row in json.loads(job["snapshot"])}
            if action == "include":
                if candidate not in included and job["status"] != "failed":
                    effect = "Материал сохранён для следующего выпуска: текущий набор уже подтверждён."
                continue
            if candidate not in included:
                continue
            if job["status"] == "delivering":
                claimed = True
                continue
            self._cancel_selection_job(job, now)
            cancelled = True
        if claimed:
            return "Текущий PDF уже передан на доставку; изменение учтётся в следующих выпусках."
        if cancelled:
            return "Неотправленный выпуск отменён. Остальные выбранные статьи сохранены; нажмите «Собрать PDF» ещё раз."
        return effect

    def _selection_summary(self, profile, job, now):
        row = self.db.execute("SELECT snapshot FROM jobs WHERE id=?", (job,)).fetchone()
        included = json.loads(row["snapshot"])
        ids = {(item["candidate_id"], item["event_seq"]) for item in included}
        remaining = [
            {**item, "card": json.loads(item["card"])}
            for item in self.selected(profile["id"])
            if (item["id"], item["event_seq"]) not in ids
        ]
        text, chunks = selection_summary(included, remaining)
        identity = digest(
            {
                "job": job,
                "included": sorted(ids),
                "remaining": [(item["id"], item["event_seq"]) for item in remaining],
                "chunks": chunks,
            }
        )[:24]
        for index, chunk in enumerate(chunks):
            batch = f"selection:{identity}:{index}"
            if not self.db.execute(
                "SELECT 1 FROM deliveries WHERE profile=? AND batch=?",
                (profile["id"], batch),
            ).fetchone():
                self._delivery(profile, now, batch, chunk, ASSEMBLE)
        return text

    def _rejected_card(self, profile, token):
        row = self.db.execute(
            "SELECT * FROM deliveries WHERE profile=? AND token=?", (profile, token)
        ).fetchone()
        if not row:
            return "Morning Magazine", []
        text = json.loads(row["envelope"])["card"]["text"]
        choice = self.db.execute(
            "SELECT choice FROM decisions WHERE profile=? AND candidate=?",
            (profile, row["candidate"]),
        ).fetchone()
        if choice:
            text += "\n\n" + CHOICES[choice["choice"]]
        if not row["candidate"]:
            return text, ASSEMBLE
        buttons = BUTTONS if not choice or choice["choice"] == "undo" else UNDO
        return text, buttons

    def reject_event(self, profile, event, reason, now):
        """Quarantine one bad native event without changing any reader preference."""
        callback = event.get("callback_id")
        expected = scope(profile)
        if not isinstance(callback, str) or not 1 <= len(callback) <= 256:
            raise IssueError("Rejected event has no bounded callback identity")
        if (
            event.get("bot_id") != expected["bot_id"]
            or event.get("chat_id") != expected["chat_id"]
            or event.get("from_id") != profile["curation"]["owner_id"]
        ):
            raise IssueError("Rejected event is outside the owner's scope")
        with self.db:
            saved = self.db.execute(
                "SELECT * FROM rejected_callbacks WHERE callback_id=?", (callback,)
            ).fetchone()
            if saved:
                if saved["profile"] != profile["id"] or saved["event"] != encoded(
                    event
                ):
                    raise IssueError("Rejected callback identity was reused")
                return json.loads(saved["ack"])
            text, buttons = self._rejected_card(profile["id"], event.get("token"))
            text += "\n\nЭто действие не удалось сохранить. Текущий выбор не изменён."
            ack = {
                **expected,
                "op": "ack",
                "callback_id": callback,
                "text": text,
                "buttons": buttons,
            }
            self.db.execute(
                "INSERT INTO rejected_callbacks VALUES (?,?,?,?,?,?)",
                (
                    callback,
                    profile["id"],
                    encoded(event),
                    str(reason)[:500],
                    encoded(ack),
                    now.isoformat(),
                ),
            )
            return ack

    def _check_callback_time(self, event, row, now):
        received = event.get("received_at")
        try:
            received_at = (
                timestamp(received).timestamp()
                if isinstance(received, str)
                else float(received)
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise IssueError("Callback reception time is invalid") from exc
        if (
            not math.isfinite(received_at)
            or received_at > row["expires_at"]
            or received_at > now.timestamp() + 300
        ):
            raise IssueError("Callback was not received before card expiry")

    def _confirmed_callback(self, profile, event, now):
        expected = scope(profile)
        row = self.db.execute(
            "SELECT * FROM deliveries WHERE profile=? AND token=?",
            (profile["id"], event.get("token")),
        ).fetchone()
        if not row or row["state"] != "delivered":
            raise IssueError("Callback has no active confirmed card")
        self._check_callback_time(event, row, now)
        envelope = json.loads(row["envelope"])
        if (
            event.get("bot_id") != expected["bot_id"]
            or event.get("chat_id") != expected["chat_id"]
            or event.get("from_id") != profile["curation"]["owner_id"]
            or event.get("message_id") != row["message_id"]
            or event.get("topic_id") != envelope["card"].get("topic_id")
        ):
            raise IssueError("Callback does not belong to the owner and card")
        callback, seq, action = (
            event.get("callback_id"),
            event.get("event_seq"),
            event.get("action"),
        )
        if (
            not isinstance(callback, str)
            or not callback
            or type(seq) is not int
            or seq <= 0
            or not isinstance(action, str)
        ):
            raise IssueError("Callback identity is invalid")
        return expected, row, envelope, callback, seq, action

    def _apply_article_choice(self, profile, row, action, seq, now, text):
        if action not in CHOICES:
            raise IssueError("Unsupported article callback")
        previous = self.db.execute(
            "SELECT * FROM decisions WHERE profile=? AND candidate=?",
            (profile["id"], row["candidate"]),
        ).fetchone()
        effect = ""
        if previous and previous["event_seq"] >= seq:
            action = previous["choice"]
        else:
            self.db.execute(
                "INSERT INTO decisions VALUES (?,?,?,?,?,?) ON CONFLICT(profile,candidate) DO UPDATE SET choice=excluded.choice,changed_at=excluded.changed_at,event_seq=excluded.event_seq,consumed_job=CASE WHEN excluded.choice='include' THEN NULL ELSE decisions.consumed_job END",
                (profile["id"], row["candidate"], action, now.isoformat(), seq, None),
            )
            effect = self._choice_effect(profile["id"], row["candidate"], action, now)
        text += "\n\n" + CHOICES[action]
        if effect:
            text += "\n" + effect
        return text, BUTTONS if action == "undo" else UNDO, None

    def _assembly_message(self, job, job_status):
        if job_status == "failed":
            return "Этот набор пока не прошёл проверку. Выбор сохранён. Можно изменить набор. Повтор прежнего набора заблокирован: после исправления его запустит оператор."
        if job_status not in ("built", "delivering"):
            return (
                "Сборка выбранного выпуска поставлена в очередь."
                if job else "Пока не выбрано ни одного материала."
            )
        stored = self.db.execute("SELECT result FROM jobs WHERE id=?", (job,)).fetchone()[0]
        delivery = (json.loads(stored) if stored else {}).get("document_receipt", {}).get("status")
        if delivery == "queued":
            return "PDF принят в очередь Telegram, но квитанция доставки ещё не получена. Выбранные статьи сохранены. Оператору нужно сверить отправку; новые сборки ожидают этой проверки."
        if delivery == "uncertain":
            return "Результат отправки PDF неизвестен. Выбранные статьи сохранены. Оператору нужно сверить квитанцию доставки; новые сборки ожидают этой проверки."
        return "Этот выпуск уже собран; ожидается подтверждение доставки PDF."

    def _apply_assembly(self, profile, action, now):
        if action != "assemble":
            raise IssueError("Unsupported digest callback")
        job = self._queue_job(profile["id"], now, destination(profile))
        job_status = (
            self.db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()[0]
            if job else None
        )
        text = "Morning Magazine\n\n" + self._assembly_message(job, job_status)
        if job and job_status != "failed":
            text += "\n\n" + self._selection_summary(profile, job, now)
        return text, ASSEMBLE, job

    def apply_event(self, profile, event, now):
        expected, row, envelope, callback, seq, action = self._confirmed_callback(profile, event, now)
        with self.db:
            saved = self.db.execute(
                "SELECT * FROM callbacks WHERE callback_id=?", (callback,)
            ).fetchone()
            if saved:
                if (
                    saved["profile"] != profile["id"]
                    or saved["token"] != row["token"]
                    or saved["event_seq"] != seq
                ):
                    raise IssueError("Callback identity was reused")
                return json.loads(saved["result"])
            if row["candidate"]:
                text, buttons, job = self._apply_article_choice(
                    profile, row, action, seq, now, envelope["card"]["text"]
                )
            else:
                text, buttons, job = self._apply_assembly(profile, action, now)
            result = {
                **expected, "op": "ack", "callback_id": callback,
                "text": text, "buttons": buttons,
            }
            if job:
                result["job_id"] = job
            self.db.execute(
                "INSERT INTO callbacks VALUES (?,?,?,?,?,?)",
                (callback, profile["id"], row["token"], seq, encoded(result), now.isoformat()),
            )
            return result

    def jobs(self, profile):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM jobs WHERE profile=? AND status IN ('queued','building','built','delivering') ORDER BY created_at",
                (profile,),
            )
        ]

    def update_job(self, job, status, result):
        if status not in ("building", "built", "delivering", "delivered", "failed"):
            raise IssueError("Unknown assembly state")
        with self.db:
            row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if not row:
                raise IssueError("Unknown selected edition")
            self.db.execute(
                "UPDATE jobs SET status=?,result=? WHERE id=?",
                (status, encoded(result), job),
            )
            if status == "delivered":
                for selected in json.loads(row["snapshot"]):
                    for approved in [selected, *selected.get("superseded", [])]:
                        self.db.execute(
                            "UPDATE decisions SET consumed_job=? WHERE profile=? AND candidate=? AND event_seq=? AND choice='include'",
                            (
                                job,
                                row["profile"],
                                approved["candidate_id"],
                                approved["event_seq"],
                            ),
                        )
