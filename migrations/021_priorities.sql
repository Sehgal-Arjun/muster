-- Places whose files should come first when they match.
--
-- A fact about the owner rather than about any document: nothing in a passport
-- scan says the copy in this folder is the one that is kept on purpose. A path
-- covers itself and everything beneath it, so a folder and a single file are the
-- same kind of row.
CREATE TABLE priorities (
    path     TEXT PRIMARY KEY,
    added_at TEXT NOT NULL
);
