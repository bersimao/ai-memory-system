# Retrieval interface

`mem search QUERY [-k N] [-c curated|transcripts|checkpoints|sdk] [--scope all|project]
[--project PATH] [--domain SKILL] [--semantic|--auto] [--json] [--session ID]`

`-c sdk` searches `references/_md/` (Markdown generated from the offline SDK reference)
through SQLite FTS5 in `data/memory-system/index.sqlite`: bm25 score (higher is better),
one hit per source, `engine: fts5`, scope and domain ignored. It is lexical only:
`--semantic` is an error and `--auto` never falls back. Build or refresh the index with
`scripts/memory-index.py --collection sdk` (changed revisions only; vanished files removed).

The default scope is private `automatic_recall_scope` configuration. `all` means all
private project contexts plus shared global and skill knowledge/references. `project`
uses the pinned/git-root anchor plus shared sources. Domain narrows skill knowledge;
it does not classify or restrict private project documents. Scope is a selection rule
for a trusted local user, not multi-user access control.

Curated searches exclude raw transcripts. Checkpoints and distilled candidates remain
unverified and carry provenance. Project labels use stable store identifiers; legacy
Codex imports retain explicit original project names.

Human output retains `N. [score] REQUEST_ID:RESULT_ID  SOURCE` plus a labeled preview.
JSON includes source paths, revision hashes, source lines, project, engine, request ID,
and result ID, plus `verified` (the page's frontmatter `verified:` date, else null; automatic
recall prints `Verified: <date>` only when set). `mem expand REQUEST_ID:RESULT_ID` checks membership and file revision
before returning content. Old bare chunk hashes must be replaced by a new search.

Automatic prompt recall uses lexical search and includes expansion references. Try
identifiers, synonyms, English/Portuguese alternatives, then `--semantic` on misses.
The semantic adapter (`index.sqlite`: bge-m3 vectors fused by RRF with the lexical scan) filters by
scope before ranking and rejects stale text. There is no reranker and no second engine: memsearch
was retired on 2026-10-11.

`--auto` (exclusive with `--semantic`) runs lexical and switches to semantic only when
lexical is empty or its top score is under the private `recall_min_score` floor; with no
floor configured, only an empty result switches. JSON `engine` names the engine whose
results are shown. If semantic fails, the lexical result is kept with `semantic_error`.
Semantic always returns nearest pages, even for absent topics: a semantic result under
`--auto` is a lead to verify, not evidence the topic exists.

`mem feedback REQUEST_ID:RESULT_ID relevant|irrelevant|used|code_passed|code_failed`
records explicit observations; `mem report` keeps them separate from result opens.
Query text is hashed in telemetry; result source metadata remains private.
