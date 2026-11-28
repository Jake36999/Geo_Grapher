"""G5 + B3 Inbox route integration: CAS, pinned historical reads, crash recovery, rollback, WAL, disk reserve, legacy compatibility, and O(N) benchmark."""
from __future__ import annotations

from collections import namedtuple
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

from geographer.bridges import resolve_ref
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog
from geographer.graph_router import GraphRouter
from geographer.library_papers import (
    open_paper_snapshot,
    prune_paper_generations,
    publish as publish_paper,
    query_paper_snapshot,
)
from geographer.receipts import validate_receipt


def _paper_card(source_root: Path, graph: str = "papers") -> dict:
    return {
        "source_root": str(source_root),
        "path": ".",
        "status": "accepted",
        "decision": {"purpose": "research-docs", "graph": graph, "accepted_by": "person"},
    }


def _make_paper(
    library: Path,
    source_root: Path,
    pdf_name: str,
    title: str,
    claim_text: str,
    *,
    concept_name: str | None = None,
    concept_def: str | None = None,
    extra_text: str = "",
) -> tuple[Path, str]:
    derived = library / ".librarian/derived/paper-graph"
    derived.mkdir(parents=True, exist_ok=True)
    conv_dir = library / ".librarian/conversions"
    conv_dir.mkdir(parents=True, exist_ok=True)
    orig = source_root / pdf_name
    orig.parent.mkdir(parents=True, exist_ok=True)
    orig.write_bytes(f"%PDF-1.4\n% {title}\n{extra_text}\n".encode("utf-8"))
    conv = conv_dir / f"{pdf_name}.md"
    page_one = f"{title}."
    page_two = f"{claim_text} {extra_text}".strip()
    full_text = f"{page_one}\n\n{page_two}"
    conv.write_text(f"[page 1]\n{page_one}\n\n[page 2]\n{page_two}\n", encoding="utf-8")
    concepts = []
    if concept_name:
        entry = {"name": concept_name, "concept_type": "term"}
        if concept_def is not None:
            entry["definition"] = concept_def
        concepts.append(entry)
    orig_sha = hashlib.sha256(orig.read_bytes()).hexdigest()
    conv_sha = hashlib.sha256(conv.read_bytes()).hexdigest()
    data = {
        "file_path": orig.resolve().as_posix(),
        "source": "librarian_conversion",
        "source_sha256": orig_sha,
        "page_count": 2,
        "coverage": {"status": "full_conversion", "reading_status": "complete", "page_verification": False},
        "original": {"path": orig.resolve().as_posix(), "sha256": orig_sha, "authorship": "third_party"},
        "conversion": {"path": conv.resolve().as_posix(), "sha256": conv_sha, "authorship": "generated"},
        "metadata": {"title": title, "authors": ["Fixture Author"]},
        "sections": [
            {
                "heading": "Introduction",
                "position": 0,
                "section_type": "other",
                "text": full_text,
                "word_count": len(full_text.split()),
                "page_start": 1,
                "page_end": 2,
                "claims": [{"text": claim_text, "claim_type": "reading_point"}],
                "concepts": concepts,
            }
        ],
    }
    art = derived / f"{pdf_name}.nodes.json"
    art.write_text(json.dumps(data), encoding="utf-8")
    return art, hashlib.sha256(art.read_bytes()).hexdigest()


def _setup_paper_group(tmp_path: Path, label: str = "papers") -> tuple[GraphCatalog, Path, Path, str]:
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    lib = tmp_path / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    root = lib / "Inbox"
    root.mkdir(parents=True, exist_ok=True)
    gid = cat.ensure_library_papers_graph(lib, "third_party")
    return cat, lib, root, gid


def test_g5_inbox_pinned_historical_reads_preserve_exact_prior_snapshot_after_publishes_and_revisions(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a1, sha_a1 = _make_paper(
            lib,
            root,
            "alpha.pdf",
            "Alpha Paper v1",
            "Original alpha claim.",
            concept_name="Quantum Lattice",
            concept_def="Original lattice definition.",
        )
        res_1 = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a1), "artifact_sha256": sha_a1})
        validate_receipt(res_1["receipt"])
        snap_1 = res_1["paper_snapshot_id"]
        assert res_1["publication_version"] == 1
        cat.pin_snapshot(gid, snap_1, reason="g5-pinned-v1")

        art_b, sha_b = _make_paper(
            lib,
            root,
            "beta.pdf",
            "Beta Paper",
            "Beta independent claim.",
            concept_name="Quantum Lattice",
        )
        res_2 = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b})
        validate_receipt(res_2["receipt"])
        snap_2 = res_2["paper_snapshot_id"]
        assert res_2["publication_version"] == 2
        assert res_2["paper_database"] == res_1["paper_database"]

        # Revise alpha.pdf (changes title, removes concept definition, replaces claim)
        art_a2, sha_a2 = _make_paper(
            lib,
            root,
            "alpha.pdf",
            "Alpha Paper v2",
            "Revised alpha claim.",
            concept_name="Gamma Concept",
        )
        res_3 = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a2), "artifact_sha256": sha_a2})
        validate_receipt(res_3["receipt"])
        assert res_3["publication_version"] == 3
        assert res_3["paper_database"] == res_1["paper_database"]
        assert len(list(Path(res_3["paper_database"]).parent.glob("papers*.sqlite"))) == 1

        # Active head reflects v3
        router = GraphRouter(cat)
        try:
            active_search = router.query(gid, "paper_search_documents", {"query": "Alpha"})["result"]
            assert [r["title"] for r in active_search["results"]] == ["Alpha Paper v2"]
            active_beta = router.query(gid, "paper_search_documents", {"query": "Beta"})["result"]
            assert len(active_beta["results"]) == 1

            # Pinned v1 snapshot returns exact v1 state: only Alpha Paper v1, original claim, original definition, exact revision
            v1_search = router.query(gid, "paper_search_documents", {"query": "Alpha", "snapshot_id": snap_1})["result"]
            assert [r["title"] for r in v1_search["results"]] == ["Alpha Paper v1"]
            v1_no_beta = router.query(gid, "paper_search_documents", {"query": "Beta", "snapshot_id": snap_1})["result"]
            assert v1_no_beta["results"] == []
            v1_concept = query_paper_snapshot(cat, gid, "paper_get_concept", {"name": "Quantum Lattice"}, snapshot_id=snap_1)
            assert v1_concept["matches"][0]["definition"] == "Original lattice definition."

            with open_paper_snapshot(cat, gid, snapshot_id=snap_1) as hist_conn:
                assert hist_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
                assert hist_conn.execute("SELECT text FROM claims").fetchone()[0] == "Original alpha claim."
                assert hist_conn.execute("SELECT value FROM corpus_metadata WHERE key='revision'").fetchone()[0] == res_1["corpus_revision"]

            # Snapshot v2 returns both Alpha v1 + Beta + original definition
            with open_paper_snapshot(cat, gid, snapshot_id=snap_2) as v2_conn:
                titles_v2 = {r[0] for r in v2_conn.execute("SELECT title FROM documents").fetchall()}
                assert titles_v2 == {"Alpha Paper v1", "Beta Paper"}
                assert v2_conn.execute("SELECT value FROM corpus_metadata WHERE key='revision'").fetchone()[0] == res_2["corpus_revision"]

            resolved_v1 = resolve_ref(cat, gid, res_1["document_id"], snapshot_id=snap_1)
            assert resolved_v1["paper_read_model"] == res_1["corpus_revision"]
            assert resolved_v1["snapshot_id"] == snap_1
        finally:
            router.close()
    finally:
        cat.close()


def test_g5_inbox_crash_after_db_commit_before_catalog_commit_recovers_cleanly(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a, sha_a = _make_paper(lib, root, "a.pdf", "Paper Alpha", "Alpha claim.")
        res_a = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a), "artifact_sha256": sha_a})
        db_path = Path(res_a["paper_database"])
        art_b, sha_b = _make_paper(lib, root, "b.pdf", "Paper Beta", "Beta claim.")
        cat.close()

        # Simulate a worker that commits v=2 to papers.sqlite and gets SIGKILL'd BEFORE committing catalog.sqlite
        marker = tmp_path / "post_db_commit_crash.ready"
        worker_code = f"""
import time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import publish

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
def kill_point(attempt, next_ver):
    Path({str(marker)!r}).write_text('ready', encoding='utf-8')
    time.sleep(30)

publish(
    cat,
    {{'library': {str(lib)!r}, 'graph_label': 'lib-papers-third_party', 'library_papers': True, 'authorship': 'third_party', 'artifact': {str(art_b)!r}, 'artifact_sha256': {sha_b!r}}},
    _after_db_commit=kill_point,
)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + str(Path(__file__).resolve().parents[1]))
        proc = subprocess.Popen([sys.executable, "-c", worker_code], env=env)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        proc.kill()
        proc.wait(timeout=10)

        # Before recovery: catalog head is still v=1, readers only see Paper Alpha (never uncommitted Paper Beta)
        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        assert cat.paper_head(gid)["publication_version"] == 1
        with open_paper_snapshot(cat, gid) as conn:
            titles = {r[0] for r in conn.execute("SELECT title FROM documents").fetchall()}
        assert titles == {"Paper Alpha"}

        # Publish Paper C, then retry Paper B: dead ticket is aborted, v=2 rolled back, zero duplicates or lost writes
        art_c, sha_c = _make_paper(lib, root, "c.pdf", "Paper Gamma", "Gamma claim.")
        res_c = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_c), "artifact_sha256": sha_c})
        assert res_c["publication_version"] == 2
        assert res_c["documents"] == 2

        res_b = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b})
        assert res_b["publication_version"] == 3
        assert res_b["documents"] == 3

        with sqlite3.connect(db_path) as conn:
            titles = [r[0] for r in conn.execute("SELECT title FROM documents ORDER BY id").fetchall()]
        assert titles == ["Paper Alpha", "Paper Gamma", "Paper Beta"]
        statuses = [r[0] for r in cat.connection.execute("SELECT status FROM paper_publish_tickets ORDER BY created_at").fetchall()]
        assert statuses == ["committed", "aborted", "committed", "committed"]
    finally:
        cat.close()


def test_g5_inbox_crash_mid_transaction_rolls_back_and_retries_cleanly(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a, sha_a = _make_paper(lib, root, "a.pdf", "Paper Alpha", "Alpha claim.")
        res_a = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a), "artifact_sha256": sha_a})
        db_path = Path(res_a["paper_database"])
        art_b, sha_b = _make_paper(lib, root, "b.pdf", "Paper Beta", "Beta claim.")
        cat.close()

        marker = tmp_path / "mid_tx_crash.ready"
        worker_code = f"""
import time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import publish

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
def mid_tx(attempt, conn, next_ver):
    Path({str(marker)!r}).write_text('ready', encoding='utf-8')
    time.sleep(30)

publish(
    cat,
    {{'library': {str(lib)!r}, 'graph_label': 'lib-papers-third_party', 'library_papers': True, 'authorship': 'third_party', 'artifact': {str(art_b)!r}, 'artifact_sha256': {sha_b!r}}},
    _before_db_commit=mid_tx,
)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + str(Path(__file__).resolve().parents[1]))
        proc = subprocess.Popen([sys.executable, "-c", worker_code], env=env)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        proc.kill()
        proc.wait(timeout=10)

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        with sqlite3.connect(db_path) as conn:
            titles = [r[0] for r in conn.execute("SELECT title FROM documents").fetchall()]
            max_ver = conn.execute("SELECT MAX(publication_version) FROM paper_snapshots").fetchone()[0]
        assert titles == ["Paper Alpha"]
        assert max_ver == 1

        res_b = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b})
        assert res_b["publication_version"] == 2
        assert res_b["documents"] == 2
    finally:
        cat.close()


def test_g5_inbox_mid_publish_failure_rollback_leaves_no_orphan_rows_or_pointer_drift(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a, sha_a = _make_paper(lib, root, "a.pdf", "Paper Alpha", "Alpha claim.")

        def fail_mid_tx(_attempt, _conn, _next_ver):
            raise RuntimeError("injected mid-publish failure")

        # Failure on initial publish (v=0 -> fail) leaves no DB file and no pointer drift
        with pytest.raises(RuntimeError, match="injected mid-publish failure"):
            publish_paper(
                cat,
                {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a), "artifact_sha256": sha_a},
                _before_db_commit=fail_mid_tx,
            )
        assert cat.graph(gid)["paper_database"] is None
        assert cat.paper_head(gid) is None
        assert not (Path(cat.graph(gid)["code_database"]).parent / "papers.sqlite").exists()

        # Succeed on initial publish (v=1), then fail mid-publish on BOTH a new paper and a revision
        res_a = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a), "artifact_sha256": sha_a})
        db_path = Path(res_a["paper_database"])
        art_b, sha_b = _make_paper(lib, root, "b.pdf", "Paper Beta", "Beta claim.", concept_name="OrphanConcept", concept_def="Should roll back")
        with pytest.raises(RuntimeError, match="injected mid-publish failure"):
            publish_paper(
                cat,
                {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b},
                _before_db_commit=fail_mid_tx,
            )

        art_a2, sha_a2 = _make_paper(lib, root, "a.pdf", "Paper Alpha Revised", "Revised claim.")
        with pytest.raises(RuntimeError, match="injected mid-publish failure"):
            publish_paper(
                cat,
                {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a2), "artifact_sha256": sha_a2},
                _before_db_commit=fail_mid_tx,
            )

        assert cat.paper_head(gid)["publication_version"] == 1
        assert cat.paper_head(gid)["corpus_revision"] == res_a["corpus_revision"]
        with sqlite3.connect(db_path) as conn:
            assert [r[0] for r in conn.execute("SELECT title FROM documents").fetchall()] == ["Paper Alpha"]
            assert conn.execute("SELECT COUNT(*) FROM concepts WHERE canonical_name='orphanconcept'").fetchone()[0] == 0
            assert conn.execute("SELECT MAX(publication_version) FROM paper_snapshots").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM paper_doc_versions WHERE superseded_at_version IS NULL").fetchone()[0] == 1
    finally:
        cat.close()


def test_g5_inbox_wal_checkpoint_truncate_keeps_wal_bounded(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        db_path = None
        for idx in range(5):
            art, sha = _make_paper(lib, root, f"p{idx}.pdf", f"Paper {idx}", f"Claim {idx}.")
            res = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art), "artifact_sha256": sha})
            db_path = Path(res["paper_database"])
            wal_path = db_path.with_name(db_path.name + "-wal")
            wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
            assert wal_bytes == 0

        # Hold an open reader during publish 5 -> WAL grows temporarily, then closes and publish 6 truncates back to 0
        ro_conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        ro_conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        art5, sha5 = _make_paper(lib, root, "p5.pdf", "Paper 5", "Claim 5.")
        publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art5), "artifact_sha256": sha5})
        ro_conn.close()

        art6, sha6 = _make_paper(lib, root, "p6.pdf", "Paper 6", "Claim 6.")
        publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art6), "artifact_sha256": sha6})
        wal_path = db_path.with_name(db_path.name + "-wal")
        assert (wal_path.stat().st_size if wal_path.is_file() else 0) == 0
    finally:
        cat.close()


def test_g5_inbox_disk_reserve_sized_to_incoming_payload_fails_before_mutation(tmp_path, monkeypatch):
    import geographer.library_papers as gp_lp
    DU = namedtuple("usage", "total used free")
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a, sha_a = _make_paper(lib, root, "a.pdf", "Paper Alpha", "Alpha claim.")
        res_a = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_a), "artifact_sha256": sha_a})
        db_path = Path(res_a["paper_database"])

        art_b, sha_b = _make_paper(lib, root, "b.pdf", "Paper Beta", "Beta claim.")
        # Less than 5 GiB + 100 MiB reserve -> fails cleanly before mutation
        monkeypatch.setattr(gp_lp.shutil, "disk_usage", lambda _p: DU(20 * 1024**3, 15 * 1024**3, 5 * 1024**3 + 50 * 1024**2))
        with pytest.raises(ValueError, match="DISK_RESERVE"):
            publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b})
        assert cat.paper_head(gid)["publication_version"] == 1
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1

        # Even if active DB size were huge (mocked 200 MiB), reserve is sized to incoming paper payload so 5 GiB + 110 MiB succeeds
        monkeypatch.setattr(gp_lp, "_db_peak_size", lambda _p: 200 * 1024**2)
        monkeypatch.setattr(gp_lp.shutil, "disk_usage", lambda _p: DU(20 * 1024**3, 14 * 1024**3, 5 * 1024**3 + 110 * 1024**2))
        res_b = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_b), "artifact_sha256": sha_b})
        assert res_b["publication_version"] == 2
        assert res_b["documents"] == 2
    finally:
        cat.close()


def test_g5_inbox_cross_process_concurrent_writers_preserve_both_papers(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        art_a, sha_a = _make_paper(lib, root, "a.pdf", "Parallel Alpha", "Alpha claim.")
        art_b, sha_b = _make_paper(lib, root, "b.pdf", "Parallel Beta", "Beta claim.")
        cat.close()

        go = tmp_path / "go.barrier"
        ready_a = tmp_path / "a.ready"
        ready_b = tmp_path / "b.ready"

        def spawn_worker(art: Path, sha: str, ready: Path) -> subprocess.Popen:
            code = f"""
import json, time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import publish

Path({str(ready)!r}).write_text('ready', encoding='utf-8')
while not Path({str(go)!r}).exists():
    time.sleep(0.01)
cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    res = publish(cat, {{'library': {str(lib)!r}, 'graph_label': 'lib-papers-third_party', 'library_papers': True, 'authorship': 'third_party', 'artifact': {str(art)!r}, 'artifact_sha256': {sha!r}}})
    assert res['published'] is True
finally:
    cat.close()
"""
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + str(Path(__file__).resolve().parents[1]))
            return subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        pa = spawn_worker(art_a, sha_a, ready_a)
        pb = spawn_worker(art_b, sha_b, ready_b)
        deadline = time.monotonic() + 10.0
        while not (ready_a.exists() and ready_b.exists()) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_a.exists() and ready_b.exists()
        go.write_text("go", encoding="utf-8")
        _, err_a = pa.communicate(timeout=30)
        _, err_b = pb.communicate(timeout=30)
        assert pa.returncode == 0, err_a.decode("utf-8", errors="replace")
        assert pb.returncode == 0, err_b.decode("utf-8", errors="replace")

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        head = cat.paper_head(gid)
        assert head["publication_version"] == 2
        with sqlite3.connect(head["paper_database"]) as conn:
            titles = {r[0] for r in conn.execute("SELECT title FROM documents").fetchall()}
        assert titles == {"Parallel Alpha", "Parallel Beta"}
        assert len(cat.paper_publications(gid)) == 2
    finally:
        cat.close()


def test_g5_inbox_legacy_papers_native_remains_readable_and_retention_stays_disabled(tmp_path):
    from pipeline.artifacts import write_json
    from pipeline.stage3_build_db import DDL, load_nodes_file

    cat, lib, root, gid = _setup_paper_group(tmp_path)
    try:
        graph = cat.graph(gid)
        legacy_db = Path(graph["code_database"]).parent / "papers-native-legacy001.sqlite"
        legacy_art = tmp_path / "legacy.nodes.json"
        write_json(
            legacy_art,
            {
                "file_path": (root / "legacy.pdf").resolve().as_posix(),
                "metadata": {"title": "Legacy Retained Paper", "authors": ["Legacy Author"]},
                "sections": [
                    {
                        "heading": "Legacy Section",
                        "position": 0,
                        "text": "Legacy preserved content.",
                        "claims": [{"text": "Legacy claim preserved.", "claim_type": "finding"}],
                        "concepts": [{"name": "LegacyTerm", "concept_type": "term", "definition": "Legacy term definition."}],
                    }
                ],
            },
        )
        with sqlite3.connect(legacy_db) as conn:
            conn.executescript(DDL)
            load_nodes_file(legacy_art, conn)
            conn.commit()
        legacy_sha = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        with cat.lock, cat.connection:
            cat.connection.execute("UPDATE graphs SET paper_database=? WHERE graph_id=?", (str(legacy_db.resolve()), gid))
        cat.record_paper_generation(gid, legacy_db, graph["snapshot_id"])

        # Retention stays disabled by default, and legacy DB is readable through router
        assert prune_paper_generations(cat, gid)["disabled"] is True
        router = GraphRouter(cat)
        try:
            found = router.query(gid, "paper_search_documents", {"query": "Legacy"})["result"]
            assert [r["title"] for r in found["results"]] == ["Legacy Retained Paper"]
        finally:
            router.close()

        # Publishing under G5 migrates once to papers.sqlite without modifying legacy papers-native-*.sqlite
        art_new, sha_new = _make_paper(lib, root, "new.pdf", "G5 Migrated Paper", "G5 claim.")
        res = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_new), "artifact_sha256": sha_new})
        validate_receipt(res["receipt"])
        assert Path(res["paper_database"]).name == "papers.sqlite"
        assert res["documents"] == 2
        assert res["publication_version"] == 1
        assert hashlib.sha256(legacy_db.read_bytes()).hexdigest() == legacy_sha

        # Legacy version=0 baseline is also queryable via open_paper_snapshot(..., publication_version=0)
        with open_paper_snapshot(cat, gid, publication_version=0) as v0_conn:
            assert [r[0] for r in v0_conn.execute("SELECT title FROM documents").fetchall()] == ["Legacy Retained Paper"]

        # Subsequent publish updates papers.sqlite in place
        art_next, sha_next = _make_paper(lib, root, "next.pdf", "Second G5 Paper", "Second claim.")
        res2 = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art_next), "artifact_sha256": sha_next})
        validate_receipt(res2["receipt"])
        assert res2["paper_database"] == res["paper_database"]
        assert res2["documents"] == 3
        assert res2["publication_version"] == 2
        assert hashlib.sha256(legacy_db.read_bytes()).hexdigest() == legacy_sha
    finally:
        cat.close()


def test_g5_inbox_100_paper_linear_growth_and_wal_bounded(tmp_path):
    cat, lib, root, gid = _setup_paper_group(tmp_path)
    checkpoints = {1, 10, 25, 50, 75, 100}
    samples = {}
    try:
        db_dir = Path(cat.graph(gid)["code_database"]).parent
        for idx in range(1, 101):
            extra = " ".join(f"token_{idx}_{w}" for w in range(20))
            art, sha = _make_paper(
                lib,
                root,
                f"paper_{idx:03d}.pdf",
                f"Synthetic Paper {idx:03d}",
                f"Synthetic finding number {idx:03d} on graph storage.",
                concept_name=f"Concept_{idx:03d}",
                concept_def=f"Definition for concept {idx:03d}.",
                extra_text=extra,
            )
            res = publish_paper(cat, {"library": str(lib), "graph_label": "lib-papers-third_party", "library_papers": True, "authorship": "third_party", "artifact": str(art), "artifact_sha256": sha})
            if idx == 1 or idx == 100:
                validate_receipt(res["receipt"])
            if idx in checkpoints:
                db_path = Path(res["paper_database"])
                wal_path = db_path.with_name(db_path.name + "-wal")
                samples[idx] = {
                    "main_bytes": db_path.stat().st_size,
                    "wal_bytes": wal_path.stat().st_size if wal_path.is_file() else 0,
                    "file_count": len(list(db_dir.glob("papers*.sqlite"))),
                }

        assert all(s["file_count"] == 1 for s in samples.values())
        assert all(s["wal_bytes"] == 0 for s in samples.values())
        assert cat.paper_head(gid)["publication_version"] == 100

        # Prove O(N) linear growth: delta(50..100) is proportional to delta(1..50), not O(N^2)
        growth_first_half = samples[50]["main_bytes"] - samples[1]["main_bytes"]
        growth_second_half = samples[100]["main_bytes"] - samples[50]["main_bytes"]
        assert growth_first_half > 0 and growth_second_half > 0
        ratio = growth_second_half / growth_first_half
        assert 0.5 <= ratio <= 1.8, f"Expected linear O(N) growth, got ratio={ratio:.2f} samples={samples}"
    finally:
        cat.close()
