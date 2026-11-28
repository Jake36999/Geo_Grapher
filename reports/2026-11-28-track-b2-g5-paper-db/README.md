# Track B2 — One active paper database (G5)

**Branch:** `feat/g5-single-paper-db`, based on G4 `b39897f`.  
**Status:** implementation, full unit suite, wheel compatibility and M5 acceptance validation pass.  
**Merge/push:** none.

## Implementation

- Paper publish now writes transactionally into one active `papers.sqlite` per graph. The catalog tracks its active head, publication version and corpus revision; it retains prior generations as readable snapshots.
- Compare-and-swap protects catalog publication. A stale writer reloads and retries once; a second conflict returns `PAPER_CAS_CONFLICT`.
- Candidate staging supports crash recovery. A failed or interrupted import rolls back the database transaction and removes only its own unpublished candidate, leaving the prior active database untouched.
- Each publish checkpoints the WAL. The write path checks a 5 GiB free-space reserve plus estimated database, conversion and candidate overhead before mutation.
- Existing `papers-native-*.sqlite` generations remain readable. Default retention performs no pruning; explicit retention remains opt-in.
- Pinned historical reads, bridge lookups and query-context paths resolve the requested paper snapshot without changing the v1.2 receipt fields.

## Measured 100-paper growth

The synthetic benchmark wrote 100 papers into one graph and measured the same active database at each checkpoint:

| Papers | Active DB bytes | WAL bytes | Active paper DB files |
|---:|---:|---:|---:|
| 1 | 212,992 | 0 | 1 |
| 10 | 262,144 | 0 | 1 |
| 25 | 372,736 | 0 | 1 |
| 50 | 569,344 | 0 | 1 |
| 75 | 778,240 | 0 | 1 |
| 100 | 954,368 | 0 | 1 |

Growth from papers 1–50 was 356,352 bytes; growth from 50–100 was 385,024 bytes, a ratio of **1.0805**. The test's accepted linear-growth range is 0.5–1.8. This measures the synthetic fixture, not every real paper corpus.

## Verification

- Targeted G5, paper-publication and incremental-safety tests: **30 passed**.
- Full Geo-Grapher non-integration suite with locked test and tree-sitter extras: **997 passed, 2 skipped, 2 deselected**. The skips require unavailable historical local artifacts.
- Frontend `npm ci --offline` and `npm run build`: passed. Vite reports its existing chunk-size advisory (>500 kB); build completed successfully.
- v1.2 contract files are unchanged. The new G5 tests cover crash recovery, rollback, CAS retry, concurrent writers, WAL checkpointing, disk reserve refusal, pinned historical reads, disabled-by-default pruning, legacy generation readability and the 100-paper benchmark.
- The original unconfigured test attempt saw missing build/tree-sitter environment errors; after installing the declared extras and building the frontend, all 44 prior failures passed on rerun.
- `git diff b39897f -- contracts/` is empty; public API/CLI/HTTP/MCP regression review found no removed surfaces. `git diff --check` is clean apart from the repository line-ending notice.

## G5 wheel compatibility with M5

- Ran the installed G5 wheel through the B1 `ingest-folder` path in a fresh scratch library: `G:\Librarian-work\m5-acceptance-g5\library`.
- Source folder: `E:\DataManagement\03-Retrieval-Routing-and-Graph-Query-Systems` (8 original PDFs; folder was read only). All 8 were staged, read, and accepted; the ingestion ledger reports 8 accepted, 0 unaccounted, and nothing waiting.
- Seven fully read papers published with `graph_paper` links into the library papers graph. RouteLLM was accepted at partial coverage (8/9 parts read) and correctly withheld from paper-graph publication until the last part is read.
- The fresh library has one active `papers.sqlite` (2,695,168 bytes), with no paper WAL or duplicate active paper database. The G5-backed run completed in 739 seconds and spent **$0.155785** of its **$0.25** reservation; the shared ledger marks the reservation completed.
- This validates the built wheel in the integrated M5 path on this eight-source fixture. It does not claim that the one partial paper was fully read or published.
