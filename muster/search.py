"""Retrieval.

Keyword search over the FTS5 index, ranked by BM25. Two rules apply to every
query and will apply to every retrieval mode added later:

* ``docs.origin = 'captured'`` unless explicitly widened. What Muster was told
  and what Muster concluded must never be silently mixed in a result list.
* Results are deduplicated to one row per document, keeping its best-scoring
  chunk. Chunks are an implementation detail of embedding; documents are what
  a person is looking for.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field, replace

from muster.categories import DEFAULT_EXCLUDED
from muster.temporal import apply as apply_temporal

DEFAULT_LIMIT = 10
# Chunks to consider before collapsing to documents. A long document can hold
# several matching chunks, so the chunk-level cut has to be wider than the
# document-level one or the tail of the ranking goes missing.
CANDIDATE_FACTOR = 6
# Reciprocal rank fusion constant. 60 is the value from the original paper and
# is where every comparable system sits; changing it needs an eval run, not an
# opinion.
RRF_K = 60
# How much deeper each arm of a hybrid query retrieves than the final cut.
FUSION_DEPTH = 3
# BM25 magnitude scales with log(collection size), because that is how IDF
# scales. A floor calibrated on one index would be meaningless on another, so
# the configured value is expressed at this collection size and scaled to the
# index actually being searched.
REFERENCE_CHUNKS = 1000
# A clause matching more than this share of the index tells us nothing about
# relevance — it is a stopword for this collection, whatever a dictionary says.
DISCRIMINATING_SHARE = 0.10

_TERM_RE = re.compile(r'"[^"]+"|\S+')
_STRIP_RE = re.compile(r"^\W+|\W+$", re.UNICODE)
# Mirrors what the unicode61 tokenizer does to the indexed text. Note the
# excluded underscore: \w would keep "Rechnung_2026" whole, but FTS5 splits it.
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)

# A form, a course, a model: DS-2019, MATH213, I-20. People write one with a dash
# or without and mean the same thing, and the index holds whichever was written:
# two words for DS-2019, one for DS2019.
_CODE_RE = re.compile(
    r"(?<![\w-])([^\W\d_]{1,6})[-_]?(\d{1,6}[^\W\d_]{0,2})(?![\w-])", re.UNICODE
)
# The same with a space, which is a code only if a file turns out to be called it.
_SPACED_CODE_RE = re.compile(r"(?<![\w-])([^\W\d_]{1,4}) (?=\d{1,6}(?![\w-]))", re.UNICODE)
# One alternative in a MATCH expression: a term, or every spelling of a code.
_CLAUSE_RE = re.compile(r'\([^)]*\)|"[^"]*"')


def _is_code(match: re.Match) -> bool:
    from muster.temporal import MONTHS

    return match[1].lower() not in MONTHS      # june-2025 is a date


def _spellings(match: re.Match) -> str:
    letters, digits = match[1], match[2]
    return f'("{letters}{digits}" OR "{letters} {digits}")'


def _units(text: str) -> list[str]:
    """The words of a name or a query as MATCH clauses, a code being one word."""
    out: list[str] = []
    at = 0
    text = (text or "").lower()
    for match in _CODE_RE.finditer(text):
        if _is_code(match):
            out += [f'"{w}"' for w in _WORD_RE.findall(text[at : match.start()])]
            out.append(_spellings(match))
            at = match.end()
    out += [f'"{w}"' for w in _WORD_RE.findall(text[at:])]
    return list(dict.fromkeys(out))


@dataclass(frozen=True)
class DocRef:
    """One copy of a document: enough to open it, not enough to rank it."""

    doc_id: int
    source: str
    source_uid: str
    title: str | None
    doc_date: str


@dataclass
class Hit:
    doc_id: int
    chunk_id: int
    title: str | None
    source: str
    source_uid: str
    doc_date: str
    counterparty: str | None
    score: float
    snippet: str
    content_hash: str | None = None
    # Every copy of these bytes *in this result list*, best-scoring first. The
    # result list describes itself: if the confidence floor cut two of four
    # copies, two is the honest number to show.
    copies: list[DocRef] = field(default_factory=list)
    # Rank this document held in each arm before fusion, e.g.
    # {"keyword": 1, "vector": 4}. Empty for single-arm modes. Agreement
    # between arms is far stronger evidence than either alone, and it is
    # precisely what RRF discards on its way to a single number.
    arms: dict[str, int] = field(default_factory=dict)

    @property
    def duplicates(self) -> int:
        return max(len(self.copies), 1)

    def as_ref(self) -> DocRef:
        return DocRef(self.doc_id, self.source, self.source_uid, self.title, self.doc_date)


def build_match_query(query: str) -> str:
    """Turn free text into a safe FTS5 MATCH expression.

    Terms are OR-ed rather than AND-ed. A natural-language question run as a
    conjunction usually matches nothing at all, and BM25 already floats the
    documents containing every term to the top — so OR costs precision at the
    tail and buys recall, which is the trade this index wants.

    Every term is quoted, so punctuation in a query is searched for rather than
    interpreted as FTS5 syntax. But quoting alone turns any punctuated term into
    a strict phrase: "Rechnung_2026-0042.pdf" would only match documents with
    those four tokens adjacent and in order, which finds the covering email and
    misses the invoice itself. So a punctuated term contributes both the phrase
    — which ranks an exact filename match highest — and its parts.

    A code is the exception: either spelling of it, and not its parts. "DS" and
    "2019" apart are in thousands of documents that are not about the form.

    A term the user quoted explicitly stays a strict phrase. That is what the
    quotes are for.
    """
    terms: list[str] = []
    seen: set[str] = set()

    def push(expression: str) -> None:
        if expression not in seen:
            seen.add(expression)
            terms.append(expression)

    for raw in _TERM_RE.findall(query or ""):
        if raw.startswith('"') and raw.endswith('"') and len(raw) > 1:
            phrase = " ".join(_WORD_RE.findall(raw[1:-1]))
            if phrase:
                push(f'"{phrase}"')
            continue

        code = _CODE_RE.fullmatch(_STRIP_RE.sub("", raw))
        if code and _is_code(code):
            push(_spellings(code))
            continue

        parts = _WORD_RE.findall(_STRIP_RE.sub("", raw))
        if not parts:
            continue
        if len(parts) > 1:
            push('"' + " ".join(parts) + '"')
        for part in parts:
            push(f'"{part}"')

    return " OR ".join(terms)


def keyword_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    since: str | None = None,
    until: str | None = None,
    origin: str | None = "captured",
    source: str | None = None,
    exclude_categories=DEFAULT_EXCLUDED,
    min_score: float | None = None,
    temporal: bool = True,
) -> list[Hit]:
    if temporal:
        query, since, until, _span = apply_temporal(query, since, until)
    match = build_match_query(query)
    if not match:
        return []

    sql = """
        SELECT c.id                                        AS chunk_id,
               c.doc_id                                    AS doc_id,
               d.title, d.source, d.source_uid, d.doc_date, d.counterparty,
               d.content_hash                              AS content_hash,
               bm25(chunks_fts, :wtext, :wtitle, :wparty)  AS score,
               snippet(chunks_fts, 0, '[', ']', ' … ', 18) AS snippet
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN docs   d ON d.id = c.doc_id
        WHERE chunks_fts MATCH :match
    """
    where, params = _filter_clause(origin, since, until, source, exclude_categories)
    sql += where
    weights = _weights()
    params |= {
        "match": match,
        "n": max(limit, 1) * CANDIDATE_FACTOR,
        "wtext": weights[0],
        "wtitle": weights[1],
        "wparty": weights[2],
    }
    # bm25() is negative, most relevant first.
    sql += " ORDER BY score ASC LIMIT :n"

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        raise ValueError(f"could not run query {query!r}: {exc}") from exc

    floor = (
        _scaled_keyword_floor(conn, _floor("keyword"), match)
        if min_score is None
        else min_score
    )
    return _collapse_to_docs(rows, limit, floor, _ratio_floor() if min_score is None else 0.0)


def _weights() -> tuple[float, float, float]:
    from muster.config import load_config

    cfg = load_config().search
    return cfg.text_weight, cfg.title_weight, cfg.party_weight


def _floor(mode: str) -> float:
    from muster.config import load_config

    return getattr(load_config().search, f"min_score_{mode}", 0.0)


def _ratio_floor() -> float:
    from muster.config import load_config

    return load_config().search.min_score_ratio


def _discriminating_clauses(conn: sqlite3.Connection, match: str, n_chunks: int) -> int:
    """How many clauses are rare enough to carry signal.

    The count is capped: we only need to know whether a clause is below the
    threshold, so the scan stops there rather than walking the whole doclist of
    a term like "the".
    """
    if not match:
        return 1
    cap = max(int(n_chunks * DISCRIMINATING_SHARE), 1)
    found = sum(0 < _clause_hits(conn, clause, cap) <= cap for clause in _CLAUSE_RE.findall(match))
    return max(found, 1)


def _clause_hits(conn: sqlite3.Connection, clause: str, cap: int) -> int:
    """How many chunks match, counting no further than one past ``cap``."""
    try:
        return conn.execute(
            "SELECT count(*) FROM ("
            " SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT ?)",
            (clause, cap + 1),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def _is_discriminating(conn: sqlite3.Connection, clause: str, n_chunks: int) -> bool:
    # A floor under the cap, or in an index of twenty documents every word that
    # appears three times would count as a stopword.
    cap = max(int(n_chunks * DISCRIMINATING_SHARE), 20)
    return _clause_hits(conn, clause, cap) <= cap


def _scaled_keyword_floor(
    conn: sqlite3.Connection, configured: float, match: str = ""
) -> float:
    """Turn the configured floor into a raw-BM25 threshold for this query.

    Two normalisations, because a raw BM25 sum is comparable neither across
    indexes nor across queries:

    * **Collection size.** BM25 magnitude tracks IDF, which grows with
      log(collection size). The same phrase scores ~2 on a 20-chunk index and
      ~15 on a 1500-chunk one.
    * **Discriminating query terms.** The sum runs over clauses that actually
      matched something rare. Counting *all* clauses over-penalises a politely
      phrased question, whose extra words are stopwords contributing 0.0;
      counting none of them cannot separate a distinctive one-word query
      ("Solaranlage", 13.8) from a vague two-word one ("lost jacket", 7.2),
      because both are simply small.

    So the configured number means "BM25 per discriminating clause, on an index
    of REFERENCE_CHUNKS chunks". Measured on a 1447-chunk index, queries with a
    real answer score 4.9-13.8 by that measure and queries without one 1.8-3.7.
    """
    if configured <= 0:
        return 0.0
    try:
        n = conn.execute("SELECT count(*) FROM chunks").fetchone()[0] or 1
    except sqlite3.Error:
        n = REFERENCE_CHUNKS
    clauses = _discriminating_clauses(conn, match, n)
    return configured * (math.log1p(n) / math.log1p(REFERENCE_CHUNKS)) * clauses


def collapse_duplicates(hits: list[Hit]) -> list[Hit]:
    """One hit per distinct file, keeping the best-scoring copy.

    Identical bytes are the same document however many messages carried them.
    Leaving the copies in spends result slots on repetition: four copies of one
    PDF held ranks one to four of a ten-result list, so six of the ten slots
    were doing the work of nine.
    """
    from muster.config import load_config

    if not load_config().search.dedupe_by_content:
        return hits

    best: dict[str, Hit] = {}
    for hit in hits:
        key = _content_key(hit)
        if key not in best:
            hit.copies = hit.copies or [hit.as_ref()]
            best[key] = hit
        else:
            _add_copies(best[key], hit)
    return list(best.values())


def _content_key(hit: Hit) -> str:
    return hit.content_hash or f"doc:{hit.doc_id}"


def _add_copies(hit: Hit, other: Hit) -> None:
    """Fold another hit for the same bytes into this one's list of copies."""
    known = {ref.doc_id for ref in hit.copies}
    hit.copies += [r for r in (other.copies or [other.as_ref()]) if r.doc_id not in known]


# Titles read while looking for a name. Past this many, the words are in so many
# names that being one of them says nothing.
NAME_CANDIDATES = 2000
# Words people put around a name without meaning them to be part of it. Commonness
# in the index does not catch these: "my" is in too few chunks to count as a
# stopword, and "my passport" then looked for a file with "my" in its name.
NAME_FILLER = frozenset(
    "a an and at by for from in is it me my of on or our the to where with your".split()
)


def name_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    since: str | None = None,
    until: str | None = None,
    origin: str | None = "captured",
    source: str | None = None,
    exclude_categories=DEFAULT_EXCLUDED,
    min_score: float | None = None,  # accepted for symmetry; a name matches or not
) -> list[Hit]:
    """Documents called what was typed.

    BM25 cannot see this. It sums over the whole text, so for "passport" a visa
    form that says the word thirty times beats the file named Passport.jpeg,
    whose scanned text says it once: that file was not in the first seventy-five
    candidates. But the name is what a person gave it, and the likeliest thing
    for them to type.

    Every word typed has to be in the name, apart from filler and words
    too common in this index to tell anything apart. Names closest to being nothing but the
    query come first.
    """
    typed, bounds = query, (since, until)
    query, since, until, span = apply_temporal(query, since, until)
    hits = _named(conn, query, since, until, origin, source, exclude_categories)
    joined = _SPACED_CODE_RE.sub(
        lambda m: m[0] if m[1].lower() in NAME_FILLER else f"{m[1]}-", typed or ""
    )
    if joined != typed or (span and span.kind == "year" and _units(query)):
        # "DS 2019" may be a form rather than a year. A file with all of it in
        # its name is a match whenever it is from.
        known = {hit.doc_id for hit in hits}
        hits += [
            hit for hit in _named(conn, joined, *bounds, origin, source, exclude_categories)
            if hit.doc_id not in known
        ]
    # Newest first among equals: of two passports, the current one.
    hits.sort(key=lambda h: h.doc_date, reverse=True)
    hits.sort(key=lambda h: -h.score)
    return collapse_duplicates(hits)[:limit]


def _named(
    conn: sqlite3.Connection, query: str, since: str | None, until: str | None,
    origin: str | None, source: str | None, exclude_categories,
) -> list[Hit]:
    words = [w for w in _units(query) if w.strip('"') not in NAME_FILLER]
    if not words:
        return []
    total = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    # All of them common is different from some of them common: with nothing
    # rarer to go on, a common word may still be the whole name.
    words = [w for w in words if _is_discriminating(conn, w, total)] or words

    where, params = _filter_clause(origin, since, until, source, exclude_categories)
    params |= {
        "match": "title : (" + " AND ".join(words) + ")",
        "n": NAME_CANDIDATES,
    }
    rows = conn.execute(
        f"""
        SELECT min(c.id) AS chunk_id, d.id AS doc_id,
               d.title, d.source, d.source_uid, d.doc_date, d.counterparty,
               d.content_hash, substr(c.text, 1, 220) AS snippet
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN docs   d ON d.id = c.doc_id
        WHERE chunks_fts MATCH :match{where}
        GROUP BY d.id
        LIMIT :n
        """,
        params,
    ).fetchall()

    return [
        Hit(
            doc_id=row["doc_id"], chunk_id=row["chunk_id"], title=row["title"],
            source=row["source"], source_uid=row["source_uid"], doc_date=row["doc_date"],
            counterparty=row["counterparty"],
            score=len(words) / max(len(_units(row["title"])), len(words)),
            snippet=" ".join((row["snippet"] or "").split()),
            content_hash=row["content_hash"],
        )
        for row in rows
    ]


def _prioritised(conn: sqlite3.Connection, hits: list[Hit]) -> list[Hit]:
    """Those of ``hits`` the owner has said come first, in the order given.

    Each is pointed at the copy in the chosen place. The same bytes attached to an
    old email are the same result, and the one kept on purpose is the one to open.
    """
    from muster import priorities

    paths = priorities.all_paths(conn)
    if not paths:
        return []
    where = priorities.file_paths(
        conn, [ref.doc_id for hit in hits for ref in hit.copies]
    )
    out = []
    for hit in hits:
        for ref in hit.copies:
            if priorities.covering(where.get(ref.doc_id), paths):
                hit.doc_id, hit.title, hit.doc_date = ref.doc_id, ref.title, ref.doc_date
                hit.source, hit.source_uid = ref.source, ref.source_uid
                out.append(hit)
                break
    return out


def _collapse_to_docs(
    rows, limit: int, floor: float = 0.0, ratio: float = 0.0
) -> list[Hit]:
    """One hit per document, keeping the best-scoring chunk."""
    best: dict[int, Hit] = {}
    for row in rows:
        hit = Hit(
            doc_id=row["doc_id"],
            chunk_id=row["chunk_id"],
            title=row["title"],
            source=row["source"],
            source_uid=row["source_uid"],
            doc_date=row["doc_date"],
            counterparty=row["counterparty"],
            score=-float(row["score"]),
            snippet=" ".join((row["snippet"] or "").split()),
            content_hash=row["content_hash"],
        )
        current = best.get(hit.doc_id)
        if current is None or hit.score > current.score:
            best[hit.doc_id] = hit

    ranked = sorted(best.values(), key=lambda h: (-h.score, h.doc_date))
    if floor:
        ranked = [hit for hit in ranked if hit.score >= floor]
    if ratio and ranked:
        # Scale-free companion to the absolute floor: a long tail scoring a
        # fraction of the best hit is the shape of a query the index cannot
        # answer, whatever the absolute numbers happen to be.
        cutoff = ranked[0].score * ratio
        ranked = [hit for hit in ranked if hit.score >= cutoff]
    # Deduplicate after ranking so the surviving copy is the best-scoring one.
    return collapse_duplicates(ranked)[:limit]


def _filter_clause(
    origin: str | None,
    since: str | None,
    until: str | None,
    source: str | None,
    exclude_categories=None,
    include_missing: bool = False,
) -> tuple[str, dict[str, object]]:
    sql = ""
    params: dict[str, object] = {}
    if not include_missing:
        # Documents whose original is gone stay in the database — an archive
        # should not lose its record because a file moved — but they are not
        # what someone is looking for, and offering one that cannot be opened
        # is worse than not offering it.
        sql += " AND d.missing_since IS NULL"
    if origin is not None:
        sql += " AND d.origin = :origin"
        params["origin"] = origin
    if exclude_categories:
        # NULL is "not categorised" — every non-Gmail document and all ordinary
        # correspondence — so it must always pass.
        names = sorted(exclude_categories)
        keys = [f"cat{i}" for i in range(len(names))]
        placeholders = ", ".join(f":{key}" for key in keys)
        sql += f" AND (d.category IS NULL OR d.category NOT IN ({placeholders}))"
        params.update(dict(zip(keys, names, strict=True)))
    if since:
        sql += " AND d.doc_date >= :since"
        params["since"] = since
    if until:
        sql += " AND d.doc_date <= :until"
        params["until"] = until
    if source:
        sql += " AND d.source = :source"
        params["source"] = source
    return sql, params


def vector_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    model_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    origin: str | None = "captured",
    source: str | None = None,
    exclude_categories=DEFAULT_EXCLUDED,
    min_score: float | None = None,
    temporal: bool = False,
) -> list[Hit]:
    """Nearest neighbours by cosine distance, using sqlite-vec on the vectors table.

    Temporal parsing is off here and on in the keyword arm, which is what
    measurement supports. Stripping "june 2025" out of "docusign confirmation
    june 2025" leaves a weaker sentence to embed, and narrowing the candidate
    set removes neighbours the arm would otherwise have surfaced: applied to
    both arms it cost hybrid MRR 0.4801 -> 0.4581 while adding no recall.
    """
    from muster.config import load_config
    from muster.db import load_sqlite_vec
    from muster.embed import encode_query, load_model, pack

    if not (query or "").strip():
        return []
    if temporal:
        query, since, until, _span = apply_temporal(query, since, until)

    cfg = load_config()
    model_id = model_id or cfg.embed.model_id

    if not conn.execute(
        "SELECT 1 FROM vectors WHERE model_id = ? LIMIT 1", (model_id,)
    ).fetchone():
        raise ValueError(f"no vectors for model {model_id!r} — run `muster embed` first")

    load_sqlite_vec(conn)
    embedding = pack(encode_query(load_model(model_id, cfg.embed.device), query, model_id))

    where, params = _filter_clause(origin, since, until, source, exclude_categories)
    params |= {
        "embedding": embedding,
        "model": model_id,
        "n": max(limit, 1) * CANDIDATE_FACTOR,
    }

    rows = conn.execute(
        f"""
        SELECT c.id     AS chunk_id,
               c.doc_id AS doc_id,
               d.title, d.source, d.source_uid, d.doc_date, d.counterparty,
               d.content_hash         AS content_hash,
               substr(c.text, 1, 220) AS snippet,
               vec_distance_cosine(v.embedding, :embedding) AS distance
        FROM vectors v
        JOIN chunks c ON c.id = v.chunk_id
        JOIN docs   d ON d.id = c.doc_id
        WHERE v.model_id = :model{where}
        ORDER BY distance ASC
        LIMIT :n
        """,
        params,
    ).fetchall()

    # Cosine distance in [0, 2]; report similarity so higher is better in every
    # mode and the CLI does not need to know which one produced a row.
    hits = [
        Hit(
            doc_id=row["doc_id"],
            chunk_id=row["chunk_id"],
            title=row["title"],
            source=row["source"],
            source_uid=row["source_uid"],
            doc_date=row["doc_date"],
            counterparty=row["counterparty"],
            score=1.0 - float(row["distance"]),
            snippet=" ".join((row["snippet"] or "").split()),
            content_hash=row["content_hash"],
        )
        for row in rows
    ]

    floor = _floor("vector") if min_score is None else min_score
    best: dict[int, Hit] = {}
    for hit in hits:
        if hit.score < floor:
            continue
        if hit.doc_id not in best or hit.score > best[hit.doc_id].score:
            best[hit.doc_id] = hit
    ranked = sorted(best.values(), key=lambda h: (-h.score, h.doc_date))
    return collapse_duplicates(ranked)[:limit]


def reciprocal_rank_fusion(
    rankings: list[list[Hit]],
    *,
    k: int = RRF_K,
    limit: int = DEFAULT_LIMIT,
    weights: list[float] | None = None,
    names: list[str] | None = None,
) -> list[Hit]:
    """Fuse ranked lists by w/(k + rank), summed per document.

    RRF uses only positions, never the underlying scores, which is the whole
    point: BM25 scores and cosine similarities are not on comparable scales and
    any attempt to weight them directly needs a calibration constant that would
    have to be re-tuned per corpus.

    Discarding magnitude has one degenerate case. When each arm returns a
    different document at rank 1, both score exactly 1/(k+1) and the tie is
    broken arbitrarily — so a search for the confirmation code "MXUFEM", which
    BM25 matches exactly at 12.35, lost to whatever the vector arm happened to
    return for a token its model has never seen. Unequal weights make ties
    impossible. The size of the difference does not matter and is not a tuning
    knob: measured on the real query set, every vector weight from 0.5 to 0.9
    gives identical recall and MRR, which is what it looks like when the only
    thing being changed is a tie.
    """
    from muster.config import load_config

    # Fused per file rather than per document. Each arm has already collapsed
    # identical copies to the one it liked best, and they need not like the same
    # one: counted apart, a file both arms ranked first scored as if neither
    # agreed with the other.
    by_content = load_config().search.dedupe_by_content
    fused: dict[str, Hit] = {}
    weights = weights or [1.0] * len(rankings)
    names = names or [f"arm{i}" for i in range(len(rankings))]

    for ranking, weight, name in zip(rankings, weights, names, strict=True):
        for rank, hit in enumerate(ranking, start=1):
            key = _content_key(hit) if by_content else f"doc:{hit.doc_id}"
            if key not in fused:
                # Keep the first list's snippet: keyword snippets show the match,
                # vector ones are just the head of the chunk.
                fused[key] = replace(
                    hit, score=0.0, arms={}, copies=list(hit.copies or [hit.as_ref()])
                )
            else:
                _add_copies(fused[key], hit)
            fused[key].score += weight / (k + rank)
            fused[key].arms.setdefault(name, rank)

    return sorted(fused.values(), key=lambda h: (-h.score, h.doc_date))[:limit]


def hybrid_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    min_score: float | None = None,
    **filters,
) -> list[Hit]:
    """BM25 and vector candidates, fused with RRF.

    Each arm retrieves deeper than the final cut so that a document ranked
    modestly by both — which is exactly what RRF is meant to promote — is still
    in both lists when they are fused.

    The confidence floor is applied to each arm *before* fusion, never to the
    fused score. RRF deliberately discards magnitude, compressing every result
    into a narrow band just above 1/(k+1), so a threshold on the fused number
    cannot distinguish a strong match from a weak one. BM25 and cosine still
    carry that information, so that is where the question gets asked.
    """
    depth = max(limit, 1) * FUSION_DEPTH
    # The date is read by the keyword arm only; see vector_search's docstring.
    keyword = keyword_search(conn, query, limit=depth, min_score=min_score, **filters)
    try:
        vector = vector_search(conn, query, limit=depth, min_score=min_score, **filters)
    except ValueError as exc:
        # An unembedded index should degrade to keyword search, not fail.
        import logging

        logging.getLogger(__name__).warning("hybrid falling back to keyword: %s", exc)
        return keyword[:limit]

    from muster.config import load_config

    cfg = load_config().search
    rankings = [keyword, vector]
    weights = [cfg.rrf_keyword_weight, cfg.rrf_vector_weight]
    names = ["keyword", "vector"]
    named = name_search(conn, query, limit=depth, **filters)
    if named:
        rankings.append(named)
        weights.append(cfg.rrf_name_weight)
        names.append("name")
    # Asked about what already matched, so a prioritised folder can change the
    # order of the results and never what is in them.
    fused = reciprocal_rank_fusion(
        rankings, limit=depth * len(rankings), weights=weights, names=names
    )
    for rank, hit in enumerate(_prioritised(conn, fused), start=1):
        hit.score += cfg.rrf_priority_weight / (RRF_K + rank)
        hit.arms["priority"] = rank
    fused = sorted(fused, key=lambda h: (-h.score, h.doc_date))[:limit]
    fused_floor = _floor("hybrid")
    if fused_floor:
        fused = [hit for hit in fused if hit.score >= fused_floor]
    return fused


MODES = {"keyword": keyword_search, "vector": vector_search, "hybrid": hybrid_search}


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    mode: str = "keyword",
    limit: int = DEFAULT_LIMIT,
    **filters,
) -> list[Hit]:
    """Front door for retrieval."""
    try:
        runner = MODES[mode]
    except KeyError:
        raise ValueError(
            f"unknown search mode: {mode} (expected one of {', '.join(sorted(MODES))})"
        ) from None
    return runner(conn, query, limit=limit, **filters)
