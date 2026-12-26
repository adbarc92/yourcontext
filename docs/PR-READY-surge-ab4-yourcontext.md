# PR-READY: `yourcontext` Show HN Launch Polish, Perf-Audit & Adversarial Security Suite

- **Branch:** `feat/surge-ab4-showhn-launch` -> `main` (base `dev/main` `63c191e`)
- **PR Title:** `feat(launch): Show HN onboarding UX, hot-path perf optimizations, and adversarial security suite`

## Summary
- **Whole-Pipeline Hot-Path Performance Optimizations (`index.py`, `query/scanner.py`, `safe_pull/{atomizer,classifier,qid,engine}.py`):**
  - `safe_pull/atomizer.py`: Replaced 3,047 hot-loop regex compilations in `_with_context()` with a pure-Python ASCII word-boundary scan; added frontmatter/BOM/marker fast guards in `atomize_unit_text()`.
  - `safe_pull/classifier.py` & `safe_pull/qid.py`: Eliminated redundant `text.lower()` and non-ASCII normalization passes per atom; short-circuited digit-only QID regexes when no digit is present; added single-open `os.fstat()` + `(st_mtime_ns, st_size, st_ino)` caching to `SessionQidBudget`.
  - `safe_pull/engine.py`: Eliminated 8x-per-search `safe_pull_session.json` re-reads by tracking cached QID points across `_search`, `_gate_fetch`, and `_expand_siblings` (refreshed on every `LOW`-risk charge attempt).
  - `index.py`: Eliminated 1,050 per-file `SELECT unit_rowid` round-trips, batched `_index_claims_file` via `executemany`, added cold-sync bulk FTS5 rebuild (`units_fts`/`atoms_fts`) inside the atomic transaction, added bounded 64-file chunk prefetch (`Peak 2,707 KiB`), and cached read-only sync metadata by `(PRAGMA data_version, total_changes)`.
  - `query/scanner.py`: Replaced `Path.glob`/`is_file` with `os.scandir` + bounded parallel read prefetch (`query_scan`: `13,106 ms -> 815 ms` on clean local run, **16.1x**; `index_sync`: `18,101 ms -> 6,561 ms`, **2.8x**; `safe_pull_search`: `81.89 ms -> 32.27 ms` under sandbox, **2.5x**; bit-identical correctness fingerprint).
- **60-Second Show HN Onboarding UX (`demo.py`, `cli.py`, `README.md`):**
  - Upgraded `yourcontext demo` to include a synthetic sensitive note, run Stage 5 SQLite FTS5 + SafePull atom indexing, preview work-only `SafePullEngine.search_work`, and print copy-pasteable quoted tour commands (`pull search`, `brief`, `status`, `ui`).
  - Polished `README.md` with top-of-page 30-second offline demo, Privacy & Air-Gap Guarantees table, and Reproducible Local Benchmarks table.
- **Adversarial Privacy, Path-Traversal, Loopback & OPSEC Test Suite (`tests/test_adversarial_security.py`, `tests/test_public_readiness.py`):**
  - Added 22 adversarial tests covering 15 loopback-bypass URLs, `trust_env=False` cloud API-key/proxy isolation, UI `/api/preview` path-traversal & symlink escapes, `query --out` protected-directory refusal, zip-slip/drive-letter archive rejection, SafePull uniform `handle_not_permitted` oracle resistance, balanced Markdown code-fence truncation, UTF-8 BOM stripping without frontmatter, and zero-secret checks.
  - Extended `tests/test_public_readiness.py` to scan `scripts/**/*.py` and `docs/*.md`.

## Verification
- `ruff check .`: **PASS** (`All checks passed!`)
- `mypy src tests` (`--strict`): **PASS** (`Success: no issues found in 105 source files`)
- `pytest -q`: **PASS** (`309 passed, 0 failed, 0 skipped`)
- `node .atlas/atlas.mjs map && lint && parity`: **PASS** (`lint: ok`, `E-level: E0  ratio: 0.75`)
- `scripts/bench_pipeline_perf.py`: Exact correctness fingerprint verified across baseline and post-optimization runs (`query_scan` `13,106 ms -> 815 ms` quiet / `1,153 ms` loaded; `index_sync` `18,101 ms -> 6,561 ms` quiet / `9,937 ms` loaded with `2,707 KiB` peak traced memory; note: host Windows sandbox disk I/O contention from concurrent waves elevated unmodified disk-write stages on the final loaded run — re-run on an idle host before tagging).
- Fresh-context adversarial pre-review + public OPSEC audit (2 rounds): **PASS** (`0 P0, 0 P1, 0 P2`).
