-- What is true about the owner, each value beside the document that says so.
--
-- Nothing here is edited or removed. A value is a row; what became of it is a row
-- in `fact_decisions`; the current value of a field is the one most recently
-- accepted. So "what did this used to say, and why did it change" always has an
-- answer, and a wrong decision is undone by making another one.
CREATE TABLE facts (
    id       INTEGER PRIMARY KEY,
    kind     TEXT NOT NULL,          -- 'passport', 'lease', ...: see facts.KINDS
    subject  TEXT NOT NULL,          -- which one: 'canada', 'northwind', or ''
    field    TEXT NOT NULL,          -- 'expires', 'employer', ...
    value    TEXT NOT NULL,          -- ISO date where the field is a date
    found_by TEXT NOT NULL CHECK (found_by IN ('muster', 'owner')),
    found_at TEXT NOT NULL,
    UNIQUE (kind, subject, field, value)
);

-- Every document that says it. The title and hash are copied so the evidence can
-- still be named after the document has left the index.
CREATE TABLE fact_sources (
    fact_id      INTEGER NOT NULL REFERENCES facts(id),
    content_hash TEXT NOT NULL,
    doc_id       INTEGER REFERENCES docs(id) ON DELETE SET NULL,
    title        TEXT,
    quote        TEXT NOT NULL,
    PRIMARY KEY (fact_id, content_hash)
);
CREATE INDEX idx_fact_sources_doc ON fact_sources(doc_id);

CREATE TABLE fact_decisions (
    id         INTEGER PRIMARY KEY,
    fact_id    INTEGER NOT NULL REFERENCES facts(id),
    verdict    TEXT NOT NULL CHECK (verdict IN ('accepted', 'rejected')),
    decided_by TEXT NOT NULL CHECK (decided_by IN ('muster', 'owner')),
    decided_at TEXT NOT NULL
);
CREATE INDEX idx_fact_decisions_fact ON fact_decisions(fact_id);

CREATE TRIGGER facts_are_kept BEFORE DELETE ON facts
BEGIN SELECT RAISE(ABORT, 'facts are never deleted'); END;
CREATE TRIGGER facts_are_not_edited BEFORE UPDATE ON facts
BEGIN SELECT RAISE(ABORT, 'facts are never edited'); END;
CREATE TRIGGER decisions_are_kept BEFORE DELETE ON fact_decisions
BEGIN SELECT RAISE(ABORT, 'decisions are never deleted'); END;
CREATE TRIGGER decisions_are_not_edited BEFORE UPDATE ON fact_decisions
BEGIN SELECT RAISE(ABORT, 'decisions are never edited'); END;

-- Contents already read, so no document is put to the model twice.
CREATE TABLE fact_reads (
    content_hash TEXT NOT NULL,
    version      INTEGER NOT NULL,
    error        TEXT,
    read_at      TEXT NOT NULL,
    PRIMARY KEY (content_hash, version)
);
