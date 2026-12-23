"""What is true about the owner: kept, sourced, and never overwritten.

A search finds the document that says when the passport expires. This holds the
date itself, beside that document.

Values are only ever added. Accepting one makes it current and leaves the one
before it as history. See migrations/024_facts.sql.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from muster.db import transaction


@dataclass(frozen=True)
class Kind:
    """One sort of thing a person has, and what is worth knowing about it.

    No field holds an identifying number. The expiry of a passport is useful to
    have to hand; its number is only useful to somebody else.
    """

    name: str
    label: str
    group: str
    # What the model is told this is.
    meaning: str
    # Phrases that mark a document as possibly about one.
    phrases: tuple[str, ...]
    # field -> what it means. Dates are the names in DATES.
    fields: dict[str, str]
    # The field that says which one, when there are several.
    which: str
    # What a person calls it, for questions.
    words: tuple[str, ...]
    # Whether the document settles it. A passport is a passport; an unsigned lease
    # and a declined offer look exactly like the ones that were taken.
    settles: bool = True


# Before the start of a document's hash: something it describes without naming.
UNNAMED = "in-"

DATES = frozenset({"issued", "expires", "starts", "ends"})

KINDS: dict[str, Kind] = {k.name: k for k in (
    Kind("passport", "Passport", "IDs", "a passport", ("passport",),
         {"country": "issuing country", "issued": "date of issue", "expires": "date of expiry"},
         "country", ("passport",)),
    Kind("visa", "Visa", "IDs", "a visa that was granted, such as a visa sticker or approval",
         ("visa",),
         {"country": "country it admits to", "type": "visa class, such as J-1",
          "issued": "date of issue", "expires": "expiration date"},
         "country", ("visa",)),
    Kind("programme", "Exchange programme", "IDs",
         "a DS-2019, DS-7002 or I-20: the programme a student or exchange visitor is on",
         ("ds 2019", "ds2019", "ds 7002", "ds7002", "form i 20"),
         {"sponsor": "programme sponsor or school", "starts": "programme start date",
          "ends": "programme end date"},
         "sponsor", ("ds2019", "ds 2019", "ds-2019", "ds7002", "ds-7002", "ds 7002", "i20",
                     "i-20", "program", "programme")),
    Kind("permit", "Permit", "IDs", "a study, work or residence permit",
         ("study permit", "work permit", "residence permit"),
         {"type": "study, work or residence", "country": "issuing country",
          "issued": "date of issue", "expires": "expiry date"},
         "type", ("permit",)),
    Kind("licence", "Driver's licence", "IDs", "a driver's licence",
         ("driver s licence", "driver s license", "drivers license", "drivers licence",
          "driver license"),
         {"region": "issuing state, province or country", "issued": "date of issue",
          "expires": "expiry date"},
         "region", ("licence", "license", "driver's licence", "driver's license")),
    Kind("insurance", "Insurance", "Health", "health, travel or tenant insurance held",
         ("health card", "insurance card", "certificate of insurance", "proof of insurance",
          "insurance policy", "policy period"),
         {"provider": "insurer", "type": "health, travel, tenant or car",
          "starts": "cover start date", "ends": "cover end date"},
         "provider", ("insurance", "cover", "coverage", "policy", "health card")),
    Kind("home", "Home", "Housing", "a lease or tenancy agreement for somewhere lived in",
         ("lease agreement", "tenancy agreement", "residential tenancy", "rental agreement",
          "sublease", "sublet", "mietvertrag"),
         {"address": "address of the home", "rent": "rent, with currency and period",
          "landlord": "landlord", "starts": "tenancy start date", "ends": "tenancy end date"},
         "address", ("lease", "rent", "apartment", "home", "tenancy", "landlord", "sublet"),
         settles=False),
    Kind("job", "Job", "Work", "a job offered or held, including internships",
         ("offer letter", "employment agreement", "offer of employment", "employment contract",
          "internship agreement", "letter of employment"),
         {"employer": "employer", "title": "job title", "starts": "first day of work",
          "ends": "last day of work"},
         "employer", ("job", "internship", "work", "employer", "co-op", "coop", "position"),
         settles=False),
    Kind("school", "School", "School", "a degree programme enrolled in or admitted to",
         ("offer of admission", "enrolment verification", "enrollment verification",
          "confirmation of enrolment", "confirmation of enrollment", "proof of enrolment",
          "certificate of enrolment", "unofficial transcript", "official transcript"),
         {"institution": "university or school", "degree": "degree and subject",
          "starts": "start date",
          "graduates": "expected graduation, in the document's words, such as winter 2028"},
         "institution", ("school", "university", "degree", "graduate", "graduation")),
)}


@dataclass
class Source:
    doc_id: int | None
    title: str | None
    quote: str


@dataclass
class Fact:
    id: int
    kind: str
    subject: str
    field: str
    value: str
    found_by: str
    found_at: str
    # 'waiting' | 'accepted' | 'replaced' | 'rejected'
    state: str = "waiting"
    decided_by: str | None = None
    decided_at: str | None = None
    sources: list[Source] = field(default_factory=list)

    @property
    def slot(self) -> tuple[str, str, str]:
        return (self.kind, self.subject, self.field)

    def as_json(self) -> dict:
        return {
            "id": self.id, "field": self.field, "value": self.value,
            "is_date": self.field in DATES, "state": self.state,
            "decided_by": self.decided_by, "decided_at": self.decided_at,
            "sources": [vars(s) for s in self.sources],
        }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# A passport says GBR on one line and United Kingdom on another.
_COUNTRIES = {
    alias: name for name, aliases in {
        "United Kingdom": "gbr uk gb british great-britain england "
                          "united-kingdom-of-great-britain-and-northern-ireland",
        "United States": "usa us american united-states-of-america u-s u-s-a",
        "Canada": "can canadian", "India": "ind indian republic-of-india",
        "Germany": "deu d german deutschland federal-republic-of-germany",
        "Australia": "aus australian", "France": "fra french", "Ireland": "irl irish",
    }.items() for alias in aliases.split()
}


def country(text: str) -> str:
    return _COUNTRIES.get(slug(text), text)


def slug(text: str) -> str:
    """'Northwind, Inc.' and 'NORTHWIND' are one employer."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", text)
    kept = [w for w in words if w not in _COMPANY]
    return "-".join(kept or words)[:80]


_COMPANY = frozenset("inc llc ltd gmbh corp corporation limited co company the".split())


def is_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return len(text) == 10


def all_facts(conn: sqlite3.Connection) -> list[Fact]:
    """Everything, with where each value stands. Oldest first."""
    out = {
        row["id"]: Fact(**dict(row))
        for row in conn.execute(
            "SELECT id, kind, subject, field, value, found_by, found_at FROM facts ORDER BY id"
        )
    }
    for row in conn.execute("SELECT fact_id, doc_id, title, quote FROM fact_sources ORDER BY rowid"):
        out[row["fact_id"]].sources.append(Source(row["doc_id"], row["title"], row["quote"]))
    current: dict[tuple, Fact] = {}
    for row in conn.execute(
        "SELECT fact_id, verdict, decided_by, decided_at FROM fact_decisions ORDER BY id"
    ):
        fact = out[row["fact_id"]]
        fact.state, fact.decided_by, fact.decided_at = (
            row["verdict"], row["decided_by"], row["decided_at"]
        )
        standing = current.get(fact.slot)
        if row["verdict"] == "accepted":
            if standing is not None and standing is not fact:
                standing.state = "replaced"
            current[fact.slot] = fact
        elif standing is fact:
            del current[fact.slot]
    return list(out.values())


def decide(conn: sqlite3.Connection, fact_ids: list[int], verdict: str, *, by: str) -> int:
    """Accept or reject. Returns how many of the ids exist."""
    known = [
        r[0] for r in conn.execute(
            f"SELECT id FROM facts WHERE id IN ({','.join('?' * len(fact_ids))}) ORDER BY id",
            fact_ids,
        )
    ]
    with transaction(conn):
        conn.executemany(
            "INSERT INTO fact_decisions (fact_id, verdict, decided_by, decided_at)"
            " VALUES (?, ?, ?, ?)",
            [(i, verdict, by, _now()) for i in known],
        )
    return len(known)


def _insert(conn: sqlite3.Connection, slot: tuple[str, str, str], value: str, by: str) -> int:
    conn.execute(
        "INSERT INTO facts (kind, subject, field, value, found_by, found_at)"
        " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (*slot, value, by, _now()),
    )
    return conn.execute(
        "SELECT id FROM facts WHERE kind = ? AND subject = ? AND field = ? AND value = ?",
        (*slot, value),
    ).fetchone()[0]


def correct(conn: sqlite3.Connection, fact_id: int, value: str) -> int:
    """The owner says what it really is. The value read stays, as history."""
    row = conn.execute(
        "SELECT kind, subject, field FROM facts WHERE id = ?", (fact_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no fact {fact_id}")
    value = " ".join(value.split())
    if not value:
        raise ValueError("a value is required")
    if row["field"] in DATES and not is_date(value):
        raise ValueError(f"{row['field']} is a date, written 2027-03-31")
    new = _insert(conn, tuple(row), value, "owner")
    if new != fact_id:
        decide(conn, [fact_id], "rejected", by="owner")
    decide(conn, [new], "accepted", by="owner")
    return new


def record(
    conn: sqlite3.Connection, slot: tuple[str, str, str], value: str, *,
    doc_id: int, content_hash: str, title: str | None, quote: str, sure: bool,
) -> int:
    """Something a document says.

    Accepted outright only when it is ``sure`` and nothing disagrees. A second
    value for the same field is always a question: a renewal, a misreading and
    somebody else's document look the same from here.
    """
    if slot[2] not in DATES and slug(value):
        # 'ACME INC' beside 'Acme, Inc.' is a spelling, not a disagreement.
        same = [f for f in all_facts(conn) if f.slot == slot and slug(f.value) == slug(value)]
        same.sort(key=lambda f: f.state != "accepted")
        value = same[0].value if same else value
    with transaction(conn):
        fact_id = _insert(conn, slot, value, "muster")
        conn.execute(
            "INSERT INTO fact_sources (fact_id, content_hash, doc_id, title, quote)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (fact_id, content_hash, doc_id, title, quote),
        )
    if sure:
        rivals = [f for f in all_facts(conn) if f.slot == slot]
        undecided = all(f.state == "waiting" for f in rivals)
        if undecided and len(rivals) == 1:
            decide(conn, [fact_id], "accepted", by="muster")
    return fact_id


@dataclass
class Subject:
    """One passport, one job: its facts together."""

    kind: str
    subject: str
    facts: list[Fact]

    @property
    def current(self) -> dict[str, Fact]:
        return {f.field: f for f in self.facts if f.state == "accepted"}

    @property
    def waiting(self) -> list[Fact]:
        return [f for f in self.facts if f.state == "waiting"]

    @property
    def name(self) -> str:
        """'Passport — Canada'"""
        kind = KINDS[self.kind]
        which = self.current.get(kind.which) or next(
            (f for f in self.facts if f.field == kind.which and f.state == "waiting"), None
        )
        if which:
            return f"{kind.label} — {which.value}"
        if self.subject.startswith(UNNAMED) and self.facts[0].sources:
            return f"{kind.label} — {self.facts[0].sources[0].title or 'untitled'}"
        return kind.label

    @property
    def until(self) -> str | None:
        fact = self.current.get("expires") or self.current.get("ends")
        return fact.value if fact else None

    def as_json(self) -> dict:
        return {
            "kind": self.kind, "subject": self.subject, "name": self.name,
            "group": KINDS[self.kind].group, "until": self.until,
            "facts": [f.as_json() for f in self.facts if f.state != "rejected"],
        }


def subjects(conn: sqlite3.Connection) -> list[Subject]:
    """Every subject with something other than a rejection to say about it."""
    grouped: dict[tuple[str, str], Subject] = {}
    for fact in all_facts(conn):
        if fact.kind in KINDS:
            key = (fact.kind, fact.subject)
            grouped.setdefault(key, Subject(*key, [])).facts.append(fact)
    order = list(KINDS)
    fields = {k: list(v.fields) for k, v in KINDS.items()}
    out = [s for s in grouped.values() if any(f.state != "rejected" for f in s.facts)]
    for s in out:
        s.facts.sort(key=lambda f: fields[s.kind].index(f.field) if f.field in fields[s.kind] else 99)
    out.sort(key=lambda s: s.until or "", reverse=True)
    out.sort(key=lambda s: order.index(s.kind))
    return out
