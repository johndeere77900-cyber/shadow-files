# Research ingestion

Production needs real, attributed research before it renders. A GitHub Actions
runner starts empty, so the research library must be filled from a durable
source, not from a cache that can be evicted.

## Where approved research lives

Approved sources are version-controlled Markdown files:

```
research/sources/<channel-slug>/<source>.md
```

Each file has a front-matter block and a body of factual, attributed sentences:

```markdown
---
title: Somerton Man — discovery, suitcase and the Tamam Shud slip
uri: https://www.abc.net.au/news/2021-05-19/six-clues-.../100148922
publisher: ABC News (Australian Broadcasting Corporation)
published_at: 2021-05-19
retrieved_at: 2026-12-12
licence: Quoted factual excerpts for news reporting; full article remains the publisher's copyright
---

According to ABC News, the fully clothed body of a man was found against the
seawall on Somerton Beach, south of Adelaide, on the morning of 1 December 1948.
```

Required front matter: `title`, `uri`, `publisher`, `retrieved_at`, `licence`.
`published_at` is optional. `uri` must be an `http(s)` URL. `licence` must state
the access or reuse terms; `UNKNOWN` is rejected. The body must be at least 200
characters, so a placeholder cannot stand in for a source.

## What happens on a production run

1. The runner resolves the channel from the durable request (fail closed).
2. `shadow_platform.research_ingestion.ingest_channel` loads only that channel's
   directory and stores each source as a research document.
3. Claims are extracted from each document by the deterministic classifier in
   `shadow_platform/research.py`.
4. The preflight runs. It fails if the channel still has no claims.

Ingestion is idempotent: the document checksum is unique per channel and a claim
statement is stored once per document, so a repeated run adds nothing. A source
that changes gets a new checksum and a new document; the old one stays for
provenance.

## Editorial rules

- Every claim links to a document with a URI, publisher and retrieval date.
- The classifier decides the claim type from the sentence. An allegation stays
  `ALLEGATION`; a negated statement ("no published report exists", "remains
  unconfirmed") is not promoted to `VERIFIED`.
- Nothing is fetched, rewritten or invented at run time. A channel with no
  approved sources fails closed.
- Do not add a source to satisfy the preflight. Add it because it is real,
  attributable and licensed for this use.

## Commands

```bash
# ingest every channel that has a source directory
python -m shadow_platform ingest-approved

# ingest one channel
python -m shadow_platform ingest-approved --channel football

# inspect the result
python -m shadow_platform claims --channel football
```
