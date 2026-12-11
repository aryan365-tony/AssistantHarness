# Persistent 6-Category Personal Memory System

Implemented in `harness/memory.py` on top of SQLite WAL + FTS5 (`harness/db.py`).

## Categories & Scoping

- **Categories**: `working`, `episodic`, `semantic`, `procedural`, `prospective`, `environmental`.
- **Scopes**: `global` (cross-workspace), `project` (keyed by `PROJECT_ROOT`), `task`.
- **Provenance**: `user_stated`, `observed`, `inferred`.

## Hybrid Retrieval

Retrieval combines:
1. **FTS5 BM25** candidate search (`memories_fts` with `porter unicode61` tokenizer).
2. **Deterministic 128-dim hashed n-gram embeddings** (`local_embed()`) — runs offline on Raspberry Pi with zero local ML model memory overhead.
3. **Lexical Jaccard + Entity overlap + Recency decay + Importance + Confidence + Project bonus + Source weighting**.

Each returned memory includes `score` and `score_breakdown` for explainability.

## Maintenance & Contradiction Handling

- **Deduplication**: Near-identical entries in the same category/scope merge entities and reinforce confidence/importance.
- **Contradiction & supersession**: Updated `semantic`/`environmental`/`prospective` facts with matching subject keys or entities link the previous record via `superseded_by` and `valid_until` while preserving audit history. Speculative `inferred` records cannot supersede `user_stated` facts.
- **Export & Forgetting**: `harness memory export --format json|markdown` and `harness memory forget --id|--query`.
