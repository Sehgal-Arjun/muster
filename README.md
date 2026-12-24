# muster

A local-first personal knowledge index. It ingests email and files, stores the
originals immutably, and lets you search everything you have ever received.

Everything is one SQLite file plus a content-addressed blob store. No services,
no ORM, no frameworks.

## Layout

```
~/.muster/
  config.toml        optional; every field has a default
  muster.db          the index
  blobs/ab/abcd…     content-addressed originals, never modified
  credentials.json   Google OAuth client secret
  gmail_token.json   cached OAuth token
```

Set `MUSTER_HOME` to point all of that somewhere else.

## Setup

```sh
make install               # venv, deps, and the talon workaround below
.venv/bin/muster init      # creates the db, applies migrations; safe to re-run
.venv/bin/muster status
```

`muster status` breaks documents down by kind and by month, reporting distinct
content hashes alongside the count so a month with unusual volume can be told
apart from duplication, and counts documents with no chunks — which match no
query, and are how a parser regression hides.

Use `make install`, not a bare `pip install -e .`. talon's published metadata
hard-requires `cchardet`, whose C extension cannot build on Python 3.11+, so
talon has to go in with `--no-deps` alongside `faust-cchardet`. `pyproject.toml`
lists talon's real dependencies by hand and explains why; the Makefile asserts
afterwards that talon imports with its scikit-learn classifier switched off.

## Gmail

One-time setup:

1. In Google Cloud Console, create a project and enable the **Gmail API**.
2. Create an **OAuth client ID** of type *Desktop app*; download the JSON.
3. Save it as `~/.muster/credentials.json`.
4. Add your own address as a test user on the OAuth consent screen.

```sh
muster sync gmail --query "newer_than:7d" --limit 50
```

The first run opens a browser for consent and caches a token at
`~/.muster/gmail_token.json` (mode 0600); later runs refresh it silently. The
scope is `gmail.readonly`.

## Local mail

No OAuth needed — useful for Takeout exports, and for exercising the parser:

```sh
muster sync mbox ~/takeout/All\ mail.mbox
muster sync mbox tests/fixtures/sample.mbox
```

## Cleaning

Marketing email is the adversary. Before chunking, extracted text has:

- **Invisible characters removed** — zero-width space/joiner/non-joiner, soft
  hyphen, BOM, word joiner. Preheader padding runs to 900 of them in one chunk.
  Bidi marks are deliberately left alone; stripping all of Cf would corrupt
  right-to-left text.
- **URLs reduced to their registrable domain** —
  `click.email.bananarepublicfactory.com/?qs=<200 chars of base64>` becomes
  `bananarepublicfactory.com`, so domain queries still hit but BM25 term
  statistics and embeddings are not swamped. Runs of the same domain collapse.
- **Low-content chunks dropped** — too few alphanumerics, or too much
  punctuation. A document left with nothing falls back to a chunk built from
  its subject, because `docs.title` is not in the FTS index and a document with
  no chunks matches no query. `muster status` reports the count of such
  documents, since that is how a parser regression hides.

HTML is converted with lxml, not talon: talon refuses any document over 419
tags — two thirds of real mail — and returned `None`, so almost every
promotional message fell through to a regex fallback that could not see
conditional comments. Office metadata leaked in as bare text.

## Credentials are kept out of the index

A mail archive accumulates login codes, password resets and magic links: the
highest-risk content it holds and the least useful to search. A rule fires only
when **both** the sender and the subject pattern match — plenty of real mail
comes from no-reply addresses, and "password" appears in ordinary
correspondence.

```toml
[redaction]
enabled = true
mode = "redact"        # or "drop"

[[redaction.rules]]
name = "one-time-credentials"
sender = "(?i)(?:^|[.<@_-])(?:no-?reply|do-?not-?reply|verify|accounts?|security)\\b"
subject = "(?i)\\b(?:code|verification|sign[- ]?in|login|secure link|one[- ]?time|otp|password)\\b"
```

- **`redact`** keeps the document and its original blob but indexes nothing:
  no chunks at all — not even the title fallback, since the code is usually
  *in* the subject — and digit runs in the stored title are masked. **The raw
  original still contains the secret under `blobs/`.**
- **`drop`** stores nothing: no document row, no blob.

Providing `[[redaction.rules]]` replaces the built-in list rather than adding
to it.

## Putting a folder first

```sh
muster prioritize ~/Documents/Important            # its files lead when they match
muster prioritize ~/Documents/Important --remove
muster prioritize                                  # list them
```

Or ⌘K on a result in the panel. It changes the order of results, never what
matches.

## Facts

What is true about you, each value beside the document that says so: when the
passport expires, when the lease ends, when the job starts.

```sh
muster facts list              # `?` marks what waits for a decision
muster facts read              # read everything that might state one; resumable
muster facts pages             # write the Obsidian pages now
```

A scheduled sync reads a minute's worth at a time, only on mains power, with the
local model. Muster checks the model rather than trusting it: a value has to be
in the document, and a date has to be readable without the model's help. It is
accepted without asking only when an official document names you, quotes it
plainly, and nothing disagrees. Leases and job offers always ask, because an
unsigned one looks the same as a signed one. Identifying numbers are never kept.

Nothing is edited or deleted, which the database itself enforces. A new value
replaces the old one and the old one stays as history.

For pages to read in Obsidian, name a folder in `~/.muster/config.toml`:

```toml
[facts]
folder = "~/Documents/Life Facts"
```

Each page has a part Muster rewrites and a part it never touches. Correct a value
in Muster; write whatever you like under *My notes*. Pages can be renamed and
moved within the folder.

## Removing documents

```sh
muster purge --source file --dry-run     # fixtures that leaked into the index
muster purge --category promotions
muster purge --uid-prefix "gmail:19fe"
```

Blobs are kept: they are content-addressed and immutable, some are shared with
documents that are staying, and re-indexing is a `muster sync` away precisely
because the originals survive. A purge without a selector is refused.

## Gmail categories

Label IDs are stored in `docs.meta_json`, and the single most exclusion-worthy
`CATEGORY_*` is denormalised into the indexed `docs.category` column. Retrieval
hides `promotions` and `social` by default; `updates` stays, because receipts
and shipping notices live there.

```sh
muster sync gmail --exclude-categories promotions,social   # keep them out entirely
muster search "..." --all-categories                       # look at everything
muster search "..." --exclude-categories promotions        # or pick
```

## Reparse

Ingest is idempotent on `(source, source_uid)` — which is what makes a crashed
sync safe to re-run, and what stops a parser fix from ever reaching mail that is
already indexed.

```sh
muster reparse              # re-derive from stored originals; no re-fetching
muster reparse --force      # rebuild even where the text is unchanged
muster embed                # fill vectors for whatever was rebuilt
```

Documents whose rebuilt chunks hash identically are left completely untouched,
which makes the command both cheap to re-run and resumable after an interrupt.
Where chunks *are* rebuilt, vectors are carried across by `text_hash`, so a fix
touching one message in fifty does not cost forty-nine re-embeddings.

## What ingestion does

Per message, in one transaction:

1. The raw RFC822 bytes go to the blob store, content-addressed.
2. `text/plain` wins; `text/html` is converted only when it is all there is.
3. Quoted replies go (talon plus our own English and German openers), then a
   conservative signature strip — a trailing block of ≤4 lines after a `--`
   delimiter or a sign-off, removed only if it also holds a phone or URL.
4. The body is chunked to ~512 tokens with 15% overlap on paragraph breaks.
5. Attachments become blobs. Text-bearing ones (PDF via PyMuPDF, OCR via
   `ocrmac` when there is no text layer) also become their own `docs` rows, so
   an invoice is searchable in its own right. Their filenames are appended to
   the parent's first chunk, because that is how people remember email.

Re-running is a no-op: a message is identified by `(source, source_uid)`, and an
existing row means the whole message is skipped. Malformed MIME, invented
charsets and missing headers are logged to `docs.meta_json` and stepped over —
a bad message never ends a run.

## Search

```sh
muster search "warehouse lease renewal" --limit 10 --since 2026-01-01
muster search "..." --mode keyword | vector | hybrid
```

- **keyword** — BM25 over FTS5, with the subject and the sender's display name
  indexed as their own weighted columns, and dates read out of the query and
  applied as a `doc_date` filter. Terms are OR-ed, and a punctuated term contributes both its
  phrase and its parts, so `Rechnung_2026-0042.pdf` finds the covering email
  *and* the invoice.
- **vector** — `bge-m3` via sqlite-vec cosine distance. Needs `muster embed`
  first.
- **hybrid** — both arms fused with Reciprocal Rank Fusion at k=60. Falls back
  to keyword alone when nothing is embedded.

Results are collapsed by content hash: identical bytes are one document however
many messages carried them, and four copies of one PDF were taking four of the
top five slots.

All three stay available so they remain comparable under `muster eval`; a mode
that cannot be measured against the others is a mode nobody can reason about.

### Why hybrid, in one query

```
muster search "thing i left on the plane"
  -> Lost jacket in YYZ->LGA flight (PD603 @ 7:15am today)
```

| arm | rank |
|---|---|
| keyword | **no results at all** |
| vector | **1** |
| hybrid | **1** |

The query shares no word with the subject or the body. BM25 has nothing to
match on and correctly returns nothing rather than guessing; the embedding
places "thing i left on the plane" next to "lost jacket in flight" because that
is what the sentence means. This is the case the whole vector arm exists for,
and it is invisible in any eval set whose queries were written by reading the
messages — the words leak in.

The converse is just as sharp. Searching the confirmation code `MXUFEM` is a
query BM25 answers exactly and vectors cannot answer at all: the token is not
in the embedding model's vocabulary, so the vector arm returns confident-looking
noise. Neither arm is reliably better; the fusion is the product.

### Confidence floor

Ten confident-looking wrong answers are worse than none, so results that only
clear the noise level are suppressed and search says `no confident matches`.

The floor is applied to each arm's **native** score, never to the fused one:
RRF discards magnitude by design, compressing everything into a narrow band
just above 1/(k+1), so a threshold there cannot tell a strong match from a weak
one. BM25 and cosine still can.

`min_score_keyword` is expressed as *BM25 per discriminating clause at a
1000-chunk index* and rescaled at search time, because a raw BM25 number is
comparable neither across indexes (magnitude tracks log collection size) nor
across queries (a one-word query can only accumulate one term's worth). A
clause matching more than 10% of the index is treated as a stopword for this
collection and does not count. Measured on a 1447-chunk index:

| | per discriminating clause |
|---|---|
| queries with a real answer | 4.9 – 13.8 |
| queries with none | 1.8 – 3.7 |

`--min-score N` overrides it for one search; `--no-min-score` shows everything.

```sh
make install-embed        # adds sentence-transformers (pulls torch)
muster embed              # resumable; skips chunks that already have a vector
```

Query and passage prefixes are per model, from a lookup rather than a guess:
bge-v1.5 takes an instruction prefix on queries, bge-m3 takes none, and the e5
family needs `query: ` / `passage: `. Using the wrong one measurably costs
recall.

`muster embed` is safe to interrupt — each batch commits — and identical chunk
text is encoded once and written for every chunk that shares its `text_hash`.
Switching models inserts alongside the old vectors rather than replacing them.

### Where it stands

Corpus `81af6e3cf91dc885` — 8,038 documents spanning 2023-08 to 2026-08, 34
hand-written queries, k=10, `bge-m3`:

| mode | recall@10 | MRR |
|---|---|---|
| keyword | 0.5294 | 0.4103 |
| vector | 0.4706 | 0.3811 |
| **hybrid** | **0.7647** | **0.5659** |

Hybrid beats the better arm by 40% on recall. That gap is the whole argument
for keeping both: neither arm is reliably ahead, they fail on different
queries, and fusing them recovers documents that neither finds alone.

Alongside recall there is a **no-answer probe**: eight queries made of invented
words, scored on whether search stays quiet. Recall cannot see this failure —
a system returning its ten nearest neighbours for every input scores exactly as
well as one that knows when to say nothing, and is far worse to use. It is
committed at `eval/no_answer.jsonl` precisely so it cannot rot when the
embedding model changes, which is how it broke last time.

**Only compare runs with the same corpus fingerprint.** Every earlier number in
this project's history was measured on a smaller corpus or a smaller query set,
and is not comparable to these. Growing the archive makes retrieval harder —
more documents to be wrong about — so a falling number can mean the index got
bigger rather than worse. The fingerprint is what tells the two apart.

## Desktop UI

A macOS panel on ⌘⇧Space — floats over fullscreen apps, does not steal focus,
hides on blur, no Dock icon. Tauri v2 with React; the Rust shell knows nothing
about retrieval and talks to `muster serve` over loopback.

To install it, or to update after a change, double-click
`packaging/rebuild.command`. It builds the app, puts it in /Applications,
starts the server and the sync at login, and brings the database up to date.
`packaging/uninstall.sh` takes all of that away and leaves the index.

To work on it, quit the installed Muster first; only one can run at a time.

```sh
cd ui && npm install && npm run tauri dev
muster serve                       # only if the installed server is not running
```

`VITE_USE_MOCK=1` runs the whole screen against `ui/src/mock.ts` with no
server, including the states that are awkward to provoke on demand — the
confidence floor rejecting everything, a date lifted out of the query,
four copies of one file collapsed into a single row.

## Configuration

`~/.muster/config.toml`, all optional:

```toml
[storage]
db_path = "muster.db"      # relative paths resolve against ~/.muster
blob_dir = "blobs"

[gmail]
credentials_path = "credentials.json"
token_path = "gmail_token.json"
query = "newer_than:7d"

[embed]
model_id = "BAAI/bge-m3"     # changing it means `muster embed` for everything again
batch_size = 64
# device = "mps"           # default: autodetect

[search]
title_weight = 1.0            # subject column in bm25(chunks_fts, text, title)
text_weight = 1.0
min_score_keyword = 4.0       # per discriminating clause at 1000 chunks
min_score_vector = 0.55       # cosine similarity
min_score_ratio = 0.25        # drop results below this fraction of the best hit

[identity]
addresses = ["you@example.com"]   # so `counterparty` names the other party
```

## Schema

Numbered `.sql` files in `migrations/`, applied in filename order by
`muster init` and recorded in `schema_migrations`. Migrations are additive;
each applies atomically with its bookkeeping row.

Three invariants the schema exists to enforce:

- **Originals are immutable.** The database holds blob paths, never bytes.
- **Re-embedding never re-parses.** `vectors` is keyed `(chunk_id, model_id)`,
  so a new model is an insert alongside the old rows. `chunks.text_hash` lets
  unchanged text skip re-embedding.
- **Captured and derived content are separate.** `docs.origin` is `'captured'`
  or `'derived'`; retrieval filters to `'captured'` by default.
