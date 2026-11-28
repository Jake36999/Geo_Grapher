# Combined G5/B3 review candidate

Branch: `codex/g5-b3-finish`; G5 base `9ddafcf`. B3 `63bb621` changes were reconciled explicitly, with no merge and no changes to either original branch. No push was made.

The B3 authorship-separated library-papers routing now feeds G5's single `papers.sqlite` transaction, publication history, recovery tickets, CAS and WAL handling. Reviewed folder publication still uses the same path. No receipt contract changed and no retention pruning ran.

Verification:
- Existing G5/publication targeted suite: 16 passed (15.05s).
- Nine G5 safety tests repeated through the Inbox route: 9 passed (12.05s). Coverage includes pinned history, crash after paper DB commit/before catalog commit, crash inside transaction, rollback, WAL, incoming-payload disk refusal, cross-process concurrency, retained legacy generations and 100-paper linear growth.
- Full non-integration suite: 1009 passed, 2 skipped, 2 deselected (311.89s). Both skips require absent local historical artifacts. Full output: `G:/Librarian-work/tmp/g5-b3-full.log`.
- Frontend locked offline install and build passed; existing Vite >500kB advisory only.
- Surface AST comparison versus G5 base records zero removed symbols and zero changed signatures in `surface-audit.json`. Frozen `contracts/` diff is empty; CLI/HTTP/MCP files are unchanged.

Built wheel: `dist/geo_grapher-0.2.0-py3-none-any.whl`, SHA256 `1ddb7547ece5df5fe4d6016281882f0e5370150506830c458d63b675a34288fa`. It was installed without dependencies into a new system-site-packages scratch runtime `G:/Librarian-work/geo-g5-b3-installed-runtime`; source checkouts are not substituted into that subprocess (`python -I -m geographer.cli`).

A zero-paid-call Librarian exercise exposed a further seam defect: B3 used vault display title for the graph label whereas Geo uses the root basename. The separate `codex/b3-installed-seam` Librarian candidate corrects the machine label while preserving the display title. Its actual installed-wheel test successfully published a fully read Inbox fixture, received the v1.2 receipt and accepted a Source note retaining the receipt's `graph_paper` handle. The exercise's fixture title differs from its root basename. Its report and test script are in that candidate under `reports/2026-11-28-g5-b3-installed-seam/`.

This validates synthetic source conversion and zero-cost read records; it does not represent a new paid OCR/reading run or a deployment to live libraries. Original libraries and shared queues were untouched.
