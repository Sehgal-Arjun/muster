"""Reading facts out of documents, and refusing the ones that cannot be shown.

A local model reads; code checks. The model has to quote the words it took each
value from. The quote has to be in the document, and a date has to be readable
from the quote without the model's help. Anything that fails is dropped, and
anything short of certain waits for the owner.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from muster import facts
from muster.extraction import DEFAULT_MODEL, ModelUnavailable, _ask_model
from muster.facts import DATES, KINDS
from muster.search import DEFAULT_EXCLUDED
from muster.temporal import MONTHS

log = logging.getLogger(__name__)

# Bump when the prompt or KINDS changes what would be read.
VERSION = 1
MAX_CHARS = 7000

PROMPT = """Read one document and record facts about {owner} from it.

Things to look for:
{kinds}

Return ONLY JSON:
{{"records": [{{"kind": one of {names},
  "holder": the person it belongs to or is addressed to, as written, or null,
  "status": "actual" or "example" or "other",
  "facts": [{{"field": string, "value": string, "quote": string}}]}}]}}

Rules:
- One record per separate thing. Return {{"records": []}} when the document only
  mentions such things: instructions, advertisements, checklists, a form asking for
  a date. This is the usual answer.
- status is "actual" only when this document itself shows the thing exists and
  is or was in force, or was firmly offered to the holder.
- quote is copied exactly from the document, short, and contains the value and
  the words next to it. Never quote something that is not there.
- Dates are written YYYY-MM-DD in value and left as they are in quote.
- Leave out any field the document does not state. Never guess, never calculate.
- Never include passport, licence, policy or other identifying numbers.

DOCUMENT
--------
{document}
"""


def _letters(text: str) -> str:
    """For comparing with what was typed on a page: "1 st" is "1st"."""
    return _plain(text).replace(" ", "")


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


# --- dates -----------------------------------------------------------------

_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_WRITTEN = (
    (re.compile(r"(?<!\d)(\d{4})[-/. ](\d{1,2})[-/. ](\d{1,2})(?!\d)"), "ymd"),
    (re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[-\s./]*(?:of\s+)?({_MONTH})[a-z]*"
                rf"(?:\s*/\s*[^\W\d]+)?[-\s.,/]*(\d{{4}}|\d{{2}})(?!\d)", re.I), "dby"),
    (re.compile(rf"\b({_MONTH})[a-z]*[-\s./]*(\d{{1,2}})(?:st|nd|rd|th)?[-\s,./]+(\d{{4}})(?!\d)",
                re.I), "bdy"),
    # Whoever writes dates with dots writes the day first.
    (re.compile(r"(?<!\d)(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})(?!\d)"), "dmy"),
    (re.compile(r"(?<!\d)(\d{1,2})[-/ ](\d{1,2})[-/ ](\d{4})(?!\d)"), "either"),
)


def _iso(year: str, month: int, day: str) -> str | None:
    full = int(year) + (2000 if len(year) == 2 else 0)
    try:
        return date(full, month, int(day)).isoformat()
    except ValueError:
        return None


def _dates(text: str):
    """(where it starts, where it ends, the dates it could be) for each one."""
    for pattern, order in _WRITTEN:
        for m in pattern.finditer(text):
            if order == "ymd":
                found = {_iso(m[1], int(m[2]), m[3])}
            elif order == "dby":
                found = {_iso(m[3], MONTHS[m[2].lower()], m[1])}
            elif order == "dmy":
                found = {_iso(m[3], int(m[2]), m[1])}
            elif order == "bdy":
                found = {_iso(m[3], MONTHS[m[1].lower()], m[2])}
            else:
                found = {_iso(m[3], int(m[2]), m[1]), _iso(m[3], int(m[1]), m[2])}
            yield m.start(), m.end(), found - {None}


def dates_in(text: str) -> tuple[set[str], set[str]]:
    """Dates written in ``text``: (certain, possible).

    03/04/2027 is two dates, and only its author knows which.
    """
    sure: set[str] = set()
    maybe: set[str] = set()
    for _start, _end, found in _dates(text):
        (sure if len(found) == 1 else maybe).update(found)
    return sure, maybe - sure


# --- choosing what to read -------------------------------------------------


def owner_names(conn: sqlite3.Connection) -> list[str]:
    """What the owner signs mail as."""
    return [
        row[0] for row in conn.execute(
            "SELECT sender_name FROM docs WHERE origin = 'captured'"
            " AND coalesce(sender_name, '') LIKE '% %' AND sender_name NOT LIKE '%@%'"
            " AND json_extract(coalesce(meta_json, '{}'), '$.labels') LIKE '%SENT%'"
            " GROUP BY lower(sender_name) HAVING count(*) >= 3 ORDER BY count(*) DESC LIMIT 3"
        )
    ]


@dataclass
class Candidate:
    doc_id: int
    content_hash: str
    title: str | None
    kinds: list[str]


def _match(kind: facts.Kind) -> str:
    return " OR ".join(f'"{p}"' for p in kind.phrases)


def candidates(
    conn: sqlite3.Connection, *, exclude: Path | None = None, version: int = VERSION
) -> list[Candidate]:
    """Documents that might state a fact and have not been read. Likeliest first.

    By phrase, not by search: a search answers "the best ten", and a new document
    has to be read whether or not it outranks the old ones.
    """
    marks = ",".join("?" * len(DEFAULT_EXCLUDED))
    found: dict[str, tuple[tuple, Candidate]] = {}
    for name, kind in KINDS.items():
        rows = conn.execute(
            f"""
            SELECT d.id, d.content_hash, d.title, d.source, d.doc_date,
                   coalesce(json_extract(d.meta_json, '$.path'), d.source_uid) AS source_uid,
                   d.id IN (SELECT c2.doc_id FROM chunks_fts JOIN chunks c2
                            ON c2.id = chunks_fts.rowid WHERE chunks_fts MATCH ?) AS named
            FROM docs d
            WHERE d.id IN (SELECT c.doc_id FROM chunks_fts JOIN chunks c
                           ON c.id = chunks_fts.rowid WHERE chunks_fts MATCH ?)
              AND d.origin = 'captured' AND d.missing_since IS NULL
              AND (d.category IS NULL OR d.category NOT IN ({marks}))
              AND NOT EXISTS (SELECT 1 FROM fact_reads r
                              WHERE r.content_hash = d.content_hash AND r.version = ?)
            """,
            (f"title : ({_match(kind)})", _match(kind), *sorted(DEFAULT_EXCLUDED), version),
        ).fetchall()
        for row in rows:
            if exclude and row["source"] == "file" and Path(row["source_uid"]).is_relative_to(exclude):
                continue
            message = row["source"] == "gmail" and "#" not in row["source_uid"]
            rank = (bool(row["named"]), not message, row["doc_date"])
            known = found.get(row["content_hash"])
            if known:
                if name not in known[1].kinds:
                    known[1].kinds.append(name)
                found[row["content_hash"]] = (max(known[0], rank), known[1])
            else:
                found[row["content_hash"]] = (
                    rank, Candidate(row["id"], row["content_hash"], row["title"], [name])
                )
    return [c for _rank, c in sorted(found.values(), key=lambda p: p[0], reverse=True)]


def worth_reading(text: str, owners: list[str]) -> bool:
    """Whether a document names the owner and any date at all.

    A model is asked for ten seconds of its time; this takes none.
    """
    names = {part for owner in owners for part in _plain(owner).split()}
    if names and not names & set(_plain(text).split()):
        return False
    return any(dates_in(text))


def document(conn: sqlite3.Connection, candidate: Candidate) -> str:
    """The start of it, and the parts that mention what is being looked for."""
    texts = [
        r[0] for r in conn.execute(
            "SELECT text FROM chunks WHERE doc_id = ? ORDER BY ord", (candidate.doc_id,)
        )
    ]
    phrases = [_plain(p) for k in candidate.kinds for p in KINDS[k].phrases]
    keep = {0, 1}
    size = sum(len(t) for t in texts[:2])
    for i, text in enumerate(texts):
        if i not in keep and size < MAX_CHARS and any(p in _plain(text) for p in phrases):
            keep.add(i)
            size += len(text)
    body = "\n".join(t for i, t in enumerate(texts) if i in keep)[:MAX_CHARS]
    row = conn.execute(
        "SELECT title, sender_name, sender, doc_date, source FROM docs WHERE id = ?",
        (candidate.doc_id,),
    ).fetchone()
    head = [f"Title: {row['title']}"]
    if row["source"] == "gmail":
        head += [f"From: {row['sender_name'] or ''} {row['sender'] or ''}",
                 f"Sent: {row['doc_date'][:10]}"]
    return "\n".join(head) + "\n\n" + body


# --- reading ---------------------------------------------------------------


@dataclass
class Found:
    kind: str
    subject: str
    field: str
    value: str
    quote: str
    sure: bool


def _is_owner(holder: str | None, owners: list[str]) -> bool | None:
    """True, False for somebody else, None when nobody is named."""
    named = set(_plain(holder or "").split())
    if not named:
        return None
    for owner in owners:
        parts = _plain(owner).split()
        if parts[0] in named and parts[-1] in named:
            return True
        # "Dear Sam" is probably Sam, and is not certainly this one.
        if named <= {*parts, "mr", "ms", "mrs", "mx", "dear"}:
            return None
    return False


def _around(text: str, field: str, value: str) -> str | None:
    """The words either side of ``value``, or None if the document lacks it."""
    if field in DATES:
        spans = [(start, end) for start, end, found in _dates(text) if value in found]
    else:
        words = r"\s+".join(re.escape(w) for w in value.split())
        if field == "rent":
            # 467.70 EUR a month is on the page as 467,70, in another column.
            figure = re.search(r"\d[\d.,]*\d", value)
            words = re.sub(r"[.,]", "[.,]", figure[0]) if figure else words
        spans = [m.span() for m in re.finditer(words, text, re.I)]
    if not spans:
        return None
    start, end = spans[0]
    return " ".join(text[max(0, start - 60) : end + 60].split())


def check(raw: str, text: str, kinds: list[str], owners: list[str]) -> list[Found]:
    """What survives of the model's answer."""
    body = json.loads(raw)
    if not isinstance(body, dict) or not isinstance(body.get("records"), list):
        raise ValueError("no records in the answer")
    letters = _letters(text)
    out: list[Found] = []
    for record in body["records"]:
        if not isinstance(record, dict) or record.get("kind") not in KINDS:
            continue
        kind = KINDS[record["kind"]]
        mine = _is_owner(record.get("holder") if isinstance(record.get("holder"), str) else None,
                         owners)
        if kind.name not in kinds or record.get("status") != "actual" or mine is False:
            continue
        held: dict[str, tuple[str, str, bool]] = {}
        for item in record.get("facts") or []:
            if not isinstance(item, dict):
                continue
            name, value, quote = (item.get(k) for k in ("field", "value", "quote"))
            if name not in kind.fields or not isinstance(value, str):
                continue
            value = " ".join(value.split())[:160]
            said = _letters(quote) if isinstance(quote, str) else ""
            if len(said) < 4 or said not in letters:
                # Not the document's words: from a form, usually, pieced together
                # out of two columns. The value is on the page or it is dropped,
                # and a date without its label could be any date: never sure.
                quote = _around(text, name, value)
                if quote is None:
                    continue
                held[name] = (facts.country(value) if name == "country" else value,
                              quote, name not in DATES)
                continue
            if name in DATES:
                certain, possible = dates_in(quote)
                if value not in certain | possible:
                    continue
                held[name] = (value, quote, value in certain)
            elif _letters(value) and _letters(value) in said:
                if name == "country":
                    value = facts.country(value)
                held[name] = (value, quote, True)
        # Which one it is, and nothing else, is not worth keeping.
        if not set(held) - {kind.which, "type"}:
            continue
        subject = facts.slug(held[kind.which][0]) if kind.which in held else ""
        for name, (value, quote, certain) in held.items():
            out.append(Found(kind.name, subject, name, value, " ".join(quote.split())[:300],
                             kind.settles and certain and mine is True and bool(subject)))
    # A visa or a permit prints the passport it goes with, but not its dates: one
    # read as belonging to both is the visa's.
    others = {(f.field, f.value) for f in out if f.kind != "passport"}
    out = [f for f in out if f.kind != "passport" or f.field not in DATES
           or (f.field, f.value) not in others]
    if len({(f.kind, f.subject) for f in out}) > 1:
        # A visa page has a passport's name on it, and its dates have been read as
        # the passport's. One of the two is wrong, and nothing here says which.
        for f in out:
            f.sure = False
    return out


def read_one(
    conn: sqlite3.Connection, candidate: Candidate, owners: list[str], *,
    model: str = DEFAULT_MODEL, ask=_ask_model,
) -> list[Found]:
    text = document(conn, candidate)
    kinds = "\n".join(
        f"- {k}: {KINDS[k].meaning}. Fields: "
        + "; ".join(f"{f} ({m})" for f, m in KINDS[k].fields.items())
        for k in candidate.kinds
    )
    prompt = PROMPT.format(
        owner=owners[0] if owners else "the reader", kinds=kinds,
        names=json.dumps(candidate.kinds), document=text,
    )
    return check(ask(prompt, model), text, candidate.kinds, owners)


def read_pending(
    conn: sqlite3.Connection, *, model: str = DEFAULT_MODEL, limit: int | None = None,
    exclude: Path | None = None, should_stop=None, progress=None, ask=_ask_model,
) -> tuple[int, int]:
    """Read what has not been read. Returns (documents, facts found).

    Raises ModelUnavailable, having recorded nothing about the document in hand.
    """
    owners = owner_names(conn)
    todo = candidates(conn, exclude=exclude)
    read = kept = 0
    for candidate in todo:
        if read == limit or (should_stop is not None and should_stop()):
            break
        error = None
        try:
            found = []
            if worth_reading(document(conn, candidate), owners):
                read += 1
                found = read_one(conn, candidate, owners, model=model, ask=ask)
        except ModelUnavailable:
            raise       # and not recorded: nobody has read it
        except Exception as exc:  # noqa: BLE001 — one document must not end the pass
            log.warning("could not read facts from doc %s: %s", candidate.doc_id, exc)
            found, error = [], str(exc)[:300]
        for f in found:
            # Two offers that name no employer are still two offers.
            subject = f.subject or f"{facts.UNNAMED}{candidate.content_hash[:8]}"
            facts.record(
                conn, (f.kind, subject, f.field), f.value, doc_id=candidate.doc_id,
                content_hash=candidate.content_hash, title=candidate.title,
                quote=f.quote, sure=f.sure,
            )
        conn.execute(
            "INSERT OR REPLACE INTO fact_reads (content_hash, version, error, read_at)"
            " VALUES (?, ?, ?, ?)",
            (candidate.content_hash, VERSION, error,
             datetime.now(UTC).isoformat(timespec="seconds")),
        )
        kept += len(found)
        if progress:
            progress(read, len(todo), candidate, found)
    return read, kept
