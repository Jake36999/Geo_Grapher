import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from geographer.bridges import resolve_ref
from geographer.folder_review import apply_review, prune_snapshots
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import prune_paper_generations, publish as publish_paper
from geographer.locks import GroupLockError, group_write_lock
from geographer.receipts import parser_version_info, validate_receipt
from geographer.store import SnapshotStore


def _card(source_root: Path, rel: str, *, purpose: str, graph: str) -> dict:
    return {
        "source_root": str(source_root),
        "path": rel,
        "status": "accepted",
        "decision": {"purpose": purpose, "graph": graph, "accepted_by": "person"},
    }


def _make_paper_artifact(library: Path, source_root: Path, pdf_name: str, title: str, claim_text: str) -> tuple[Path, str]:
    derived = library / ".librarian/derived/paper-graph"
    derived.mkdir(parents=True, exist_ok=True)
    conv_dir = library / ".librarian/conversions"
    conv_dir.mkdir(parents=True, exist_ok=True)
    orig = source_root / pdf_name
    orig.parent.mkdir(parents=True, exist_ok=True)
    orig.write_bytes(f"%PDF-1.4\n% {title}\n".encode("utf-8"))
    conv = conv_dir / f"{pdf_name}.md"
    page_one = f"{title}."
    page_two = f"{claim_text}"
    full_text = f"{page_one}\n\n{page_two}"
    conv.write_text(f"[page 1]\n{page_one}\n\n[page 2]\n{page_two}\n", encoding="utf-8")
    data = {
        "file_path": orig.resolve().as_posix(),
        "source": "librarian_conversion",
        "source_sha256": hashlib.sha256(orig.read_bytes()).hexdigest(),
        "page_count": 2,
        "coverage": {"status": "full_conversion", "reading_status": "complete", "page_verification": False},
        "original": {"path": orig.resolve().as_posix(), "sha256": hashlib.sha256(orig.read_bytes()).hexdigest(), "authorship": "third_party"},
        "conversion": {"path": conv.resolve().as_posix(), "sha256": hashlib.sha256(conv.read_bytes()).hexdigest(), "authorship": "generated"},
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
                "concepts": [{"name": f"concept_{pdf_name}", "concept_type": "term"}],
            }
        ],
    }
    art = derived / f"{pdf_name}.nodes.json"
    art.write_text(json.dumps(data), encoding="utf-8")
    return art, hashlib.sha256(art.read_bytes()).hexdigest()


def test_row1_delete_file_records_tombstone_and_preserves_pinned_snapshot(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "keep.py").write_text("def stay():\n    return 1\n", encoding="utf-8")
        (root / "gone.py").write_text("def vanish():\n    return 2\n", encoding="utf-8")
        first = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="sys")]})
        g1 = first["graphs"][0]
        old_sid = g1["snapshot_id"]
        cat.pin_snapshot(g1["graph_id"], old_sid, reason="row1-history")

        (root / "gone.py").unlink()
        second = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="sys")]})
        g2 = second["graphs"][0]
        assert validate_receipt(g2["receipt"]) == g2["receipt"]
        assert g2["tombstones"] and any(t["path"] == "gone.py" for t in g2["tombstones"])
        assert g2["changed_entity_ids"]["deleted"]

        with SnapshotStore(cat.graph(g2["graph_id"])["code_database"]) as store:
            active_names = {r[0] for r in store.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (g2["snapshot_id"],))}
            old_names = {r[0] for r in store.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (old_sid,))}
        assert not any("vanish" in n for n in active_names)
        assert any("vanish" in n for n in old_names)
    finally:
        cat.close()


def test_row2_unique_rename_preserves_resolution_and_pinned_history_while_duplicates_stay_ambiguous(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        caller_root = tmp_path / "callers"; caller_root.mkdir()
        unique_body = "def unique_fn():\n    return 42\n"
        dup_body = "def dup_fn():\n    return 7\n"
        (root / "alpha.py").write_text(unique_body, encoding="utf-8")
        (root / "dup1.py").write_text(dup_body, encoding="utf-8")
        (root / "dup2.py").write_text(dup_body, encoding="utf-8")
        (caller_root / "consumer.py").write_text("def use_unique():\n    return 1\n", encoding="utf-8")
        first = apply_review(cat, {
            "library": str(lib),
            "decisions": [
                _card(root, ".", purpose="own-current", graph="renames"),
                _card(caller_root, ".", purpose="own-current", graph="callers"),
            ],
        })
        by_lbl = {g["label"]: g for g in first["graphs"]}
        gid = by_lbl["renames"]["graph_id"]
        caller_gid = by_lbl["callers"]["graph_id"]
        old_sid = by_lbl["renames"]["snapshot_id"]
        caller_sid = by_lbl["callers"]["snapshot_id"]
        cat.pin_snapshot(gid, old_sid, reason="pinned-rename-history")

        with SnapshotStore(cat.graph(gid)["code_database"]) as store:
            old_eid = store.connection.execute(
                "SELECT entity_id FROM entities WHERE snapshot_id=? AND rel_path='alpha.py' AND kind='function'",
                (old_sid,),
            ).fetchone()[0]
            dup_eid = store.connection.execute(
                "SELECT entity_id FROM entities WHERE snapshot_id=? AND rel_path='dup1.py' AND kind='function'",
                (old_sid,),
            ).fetchone()[0]
        with SnapshotStore(cat.graph(caller_gid)["code_database"]) as cstore:
            caller_eid = cstore.connection.execute(
                "SELECT entity_id FROM entities WHERE snapshot_id=? AND kind='function'",
                (caller_sid,),
            ).fetchone()[0]

        # Accepted inbound bridge from `callers` targeting the renamed entity in `renames`
        bid = cat.add_bridge(caller_gid, f"entity:{caller_eid}", gid, f"entity:{old_eid}", "reference", "caller invokes unique_fn", [{"test": "row2-inbound"}])
        assert cat.bridge_state(bid) == "accepted"

        # Rename alpha.py -> beta.py (unique SHA), and delete+recreate duplicates with shared SHA
        (root / "alpha.py").unlink()
        (root / "beta.py").write_text(unique_body, encoding="utf-8")
        (root / "dup1.py").unlink()
        (root / "dup2.py").unlink()
        (root / "dup3.py").write_text(dup_body, encoding="utf-8")
        (root / "dup4.py").write_text(dup_body, encoding="utf-8")

        second = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["renames"],
            "decisions": [
                _card(root, ".", purpose="own-current", graph="renames"),
                _card(caller_root, ".", purpose="own-current", graph="callers"),
            ],
        })
        g2 = second["graphs"][0]
        new_sid = g2["snapshot_id"]
        assert any(r["old_entity_id"] == old_eid for r in g2["renames"])
        assert len(g2["ambiguous_renames"]) == 1

        # Inbound bridge remains accepted and resolves dynamically to the new frozen entity ID in beta.py
        assert cat.bridge_state(bid) == "accepted"
        bridge_row = cat.connection.execute("SELECT target_ref FROM bridges WHERE bridge_id=?", (bid,)).fetchone()
        active_res = resolve_ref(cat, gid, bridge_row["target_ref"])
        assert active_res["snapshot_id"] == new_sid
        assert active_res["aliased_from"] == old_eid
        assert active_res["resolved_entity_id"] != old_eid
        assert active_res["resolved_entity_id"].startswith("entity:") and len(active_res["resolved_entity_id"]) == len("entity:") + 64
        with SnapshotStore(cat.graph(gid)["code_database"]) as store:
            resolved_row = store.connection.execute(
                "SELECT rel_path FROM entities WHERE snapshot_id=? AND entity_id=?",
                (new_sid, active_res["resolved_entity_id"]),
            ).fetchone()
        assert resolved_row is not None and resolved_row[0] == "beta.py"

        # Duplicate entities remain ambiguous (old dup1.py entity does NOT auto-alias to dup3/dup4)
        with pytest.raises(ValueError, match="BRIDGE_ENDPOINT_UNRESOLVED"):
            resolve_ref(cat, gid, f"entity:{dup_eid}")

        # Historical pinned query preserves literal original entity ID and meaning
        hist_res = resolve_ref(cat, gid, f"entity:{old_eid}", snapshot_id=old_sid)
        assert hist_res["snapshot_id"] == old_sid
        assert hist_res["resolved_entity_id"] == old_eid
        with SnapshotStore(cat.graph(gid)["code_database"]) as store:
            hist_row = store.connection.execute(
                "SELECT rel_path FROM entities WHERE snapshot_id=? AND entity_id=?",
                (old_sid, hist_res["resolved_entity_id"]),
            ).fetchone()
        assert hist_row is not None and hist_row[0] == "alpha.py"
        assert "aliased_from" not in hist_res
    finally:
        cat.close()


def test_row3_parser_version_bump_reparses_all_files_and_records_both_versions(tmp_path, monkeypatch):
    import geographer.pipeline as gp_pipeline
    import geographer.incremental as gp_inc
    import geographer.receipts as gp_receipts

    v1 = dict(parser_version_info(), version_id="1" * 64)
    v2 = dict(parser_version_info(), version_id="2" * 64)
    current = [v1]
    monkeypatch.setattr(gp_receipts, "parser_version_info", lambda: dict(current[0]))
    monkeypatch.setattr(gp_pipeline, "parser_version_info", lambda: dict(current[0]))

    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "a.py").write_text("def fa():\n    return 1\n", encoding="utf-8")
        (root / "b.py").write_text("def fb():\n    return 2\n", encoding="utf-8")
        first = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="pver")]})
        g1 = first["graphs"][0]
        assert g1["parser_version"]["version_id"] == "1" * 64

        # Unchanged files, bumped parser version -> full reparse (0 reused)
        current[0] = v2
        # Patch incremental import reference as well
        monkeypatch.setattr(gp_receipts, "parser_version_info", lambda: dict(v2))
        second = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="pver")]})
        g2 = second["graphs"][0]
        assert validate_receipt(g2["receipt"]) == g2["receipt"]
        assert g2["parser_version_changed"] is True
        assert g2["receipt"]["parser_version"]["version_id"] == "2" * 64
        assert g2["receipt"]["parser_version"]["previous_parser_version"]["version_id"] == "1" * 64
        with SnapshotStore(cat.graph(g2["graph_id"])["code_database"]) as store:
            inc = json.loads(
                store.connection.execute(
                    "SELECT result_json FROM analysis_results WHERE snapshot_id=? AND analysis_id LIKE 'incremental:%'",
                    (g2["snapshot_id"],),
                ).fetchone()[0]
            )
        assert inc["reused_normal_forms"] == 0
        assert inc["compatible_normalizer"] is False
    finally:
        cat.close()


def test_row4_interrupted_write_rolls_back_snapshot_and_records_ticket(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "m.py").write_text("def base():\n    return 1\n", encoding="utf-8")
        first = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="crashgrp")]})
        g1 = first["graphs"][0]
        gid = g1["graph_id"]
        old_sid = g1["snapshot_id"]
        db_path = Path(cat.graph(gid)["code_database"])
        cat.close()

        # Spawn real subprocess that opens a pending ticket + begins atomic_transaction then sleeps until killed
        marker = tmp_path / "mid_write.ready"
        worker_code = f"""
import time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
from geographer.locks import catalog_write_lock, group_write_lock
from geographer.source import Repository
from geographer.store import SnapshotStore

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
repo = Repository.from_directory(Path({str(root)!r}), {gid + ':crash'!r})
with group_write_lock(cat.locks_dir, {gid!r}, blocking=False):
    with catalog_write_lock(cat.locks_dir):
        cat.open_publication_ticket('t_crash_test', {gid!r}, {old_sid!r}, detail={{'test': 'crash'}})
    with SnapshotStore(Path({str(db_path)!r})) as store:
        with store.atomic_transaction():
            store.begin([repo], {{'stage': 3, 'crash_test': True}})
            Path({str(marker)!r}).write_text('ready', encoding='utf-8')
            time.sleep(30)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.Popen([sys.executable, "-c", worker_code], env=env)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        proc.kill()
        proc.wait(timeout=10)

        # Store opens cleanly at old snapshot with zero building rows; next apply succeeds and reconciles interrupted ticket
        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        with SnapshotStore(db_path) as store:
            statuses = [r[0] for r in store.connection.execute("SELECT status FROM snapshot_sets").fetchall()]
            assert statuses == ["complete"]
        assert cat.graph(gid)["snapshot_id"] == old_sid

        (root / "m.py").write_text("def base():\n    return 2\n", encoding="utf-8")
        recovered = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="crashgrp")]})
        g2 = recovered["graphs"][0]
        assert any(t["ticket_id"] == "t_crash_test" and t["status"] == "aborted" for t in g2["interrupted_tickets"])
    finally:
        cat.close()


def test_rows5_and_11_retention_disabled_by_default_and_explicit_prune_keeps_pinned_and_rollback(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        sids = []
        for i in range(4):
            (root / "m.py").write_text(f"VAL = {i}\n", encoding="utf-8")
            res = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="retgrp")]})
            sids.append(res["graphs"][0]["snapshot_id"])
            time.sleep(0.01)
        gid = res["graphs"][0]["graph_id"]
        db_path = Path(cat.graph(gid)["code_database"])

        # Row 11: default settings retain every snapshot (no automatic prune; opt-in returns disabled=True)
        assert prune_snapshots(cat, gid)["disabled"] is True
        with SnapshotStore(db_path) as store:
            all_sids = {r[0] for r in store.connection.execute("SELECT snapshot_id FROM snapshot_sets").fetchall()}
        assert set(sids) == all_sids

        # Row 5: pin oldest snapshot sids[0]; explicit prune(keep_last=1) retains sids[0] (pinned), sids[2] (rollback), sids[3] (active) and prunes sids[1]
        cat.pin_snapshot(gid, sids[0], reason="pinned-baseline")
        pruned = prune_snapshots(cat, gid, keep_last=1, allow_prune=True)
        assert sids[1] in pruned["pruned"]
        assert {sids[0], sids[2], sids[3]}.issubset(set(pruned["retained"]))
    finally:
        cat.close()


def test_row6_same_group_refused_concurrently_and_different_groups_run_in_parallel(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        ra = tmp_path / "ra"; ra.mkdir(); (ra / "a.py").write_text("A = 1\n", encoding="utf-8")
        rb = tmp_path / "rb"; rb.mkdir(); (rb / "b.py").write_text("B = 1\n", encoding="utf-8")
        init_res = apply_review(cat, {
            "library": str(lib),
            "decisions": [_card(ra, ".", purpose="own-current", graph="grpA"), _card(rb, ".", purpose="own-current", graph="grpB")],
        })
        gid_a = next(g["graph_id"] for g in init_res["graphs"] if g["label"] == "grpA")
        locks_dir = cat.locks_dir
        cat.close()

        # Hold grpA lock in a child process and attempt both grpA (refused) and grpB (succeeds concurrently)
        held_marker = tmp_path / "lock_a.held"
        release_marker = tmp_path / "lock_a.release"
        holder_code = f"""
import time
from pathlib import Path
from geographer.locks import group_write_lock
with group_write_lock(Path({str(locks_dir)!r}), {gid_a!r}, blocking=False):
    Path({str(held_marker)!r}).write_text('held', encoding='utf-8')
    while not Path({str(release_marker)!r}).exists():
        time.sleep(0.02)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.Popen([sys.executable, "-c", holder_code], env=env)
        try:
            deadline = time.monotonic() + 10.0
            while not held_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert held_marker.exists()

            cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
            (ra / "a.py").write_text("A = 2\n", encoding="utf-8")
            (rb / "b.py").write_text("B = 2\n", encoding="utf-8")
            with pytest.raises(GroupLockError, match="GROUP_LOCKED"):
                apply_review(cat, {
                    "library": str(lib),
                    "target_groups": ["grpA"],
                    "decisions": [_card(ra, ".", purpose="own-current", graph="grpA"), _card(rb, ".", purpose="own-current", graph="grpB")],
                })
            # While grpA is still locked in the other process, grpB proceeds concurrently
            res_b = apply_review(cat, {
                "library": str(lib),
                "target_groups": ["grpB"],
                "decisions": [_card(ra, ".", purpose="own-current", graph="grpA"), _card(rb, ".", purpose="own-current", graph="grpB")],
            })
            assert [g["label"] for g in res_b["graphs"]] == ["grpB"]
        finally:
            release_marker.write_text("go", encoding="utf-8")
            proc.wait(timeout=10)
    finally:
        cat.close()


def test_row7_disk_reserve_refuses_group_and_paper_before_writing(tmp_path, monkeypatch):
    import geographer.folder_review as gp_fr
    import geographer.library_papers as gp_lp
    from collections import namedtuple

    DU = namedtuple("usage", "total used free")
    real_disk_usage = shutil.disk_usage
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "m.py").write_text("X = 1\n", encoding="utf-8")
        # Refuse folder apply under 5 GiB reserve
        monkeypatch.setattr(gp_fr.shutil, "disk_usage", lambda _p: DU(10 * 1024**3, 5 * 1024**3, 5 * 1024**3))
        with pytest.raises(ValueError, match="DISK_RESERVE"):
            apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="third-party", graph="papers_grp")]})
        assert not cat.graphs()

        # Restore disk_usage, create paper group, then test paper import reserve refusal
        monkeypatch.setattr(gp_fr.shutil, "disk_usage", real_disk_usage)
        apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="third-party", graph="papers_grp")]})
        art, sha = _make_paper_artifact(lib, root, "lowdisk.pdf", "Low Disk Paper", "Claim in low disk test")
        monkeypatch.setattr(gp_lp.shutil, "disk_usage", lambda _p: DU(10 * 1024**3, 5 * 1024**3, 5 * 1024**3))
        with pytest.raises(ValueError, match="DISK_RESERVE"):
            publish_paper(cat, {"library": str(lib), "graph_label": "papers_grp", "artifact": str(art), "artifact_sha256": sha})
        assert cat.graphs()[0]["paper_database"] is None
    finally:
        cat.close()


def test_row8_and_11_paper_cas_retry_preserves_both_concurrent_imports_and_double_conflict_refuses(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="research-docs", graph="papers")]})

        art_a, sha_a = _make_paper_artifact(lib, root, "a.pdf", "Paper Alpha", "Alpha claim text")
        art_b, sha_b = _make_paper_artifact(lib, root, "b.pdf", "Paper Beta", "Beta claim text")

        # Simulate concurrent worker B completing right before worker A attempts CAS #1
        def concurrent_b(attempt):
            if attempt == 1:
                publish_paper(cat, {"library": str(lib), "graph_label": "papers", "artifact": str(art_b), "artifact_sha256": sha_b})

        res_a = publish_paper(
            cat,
            {"library": str(lib), "graph_label": "papers", "artifact": str(art_a), "artifact_sha256": sha_a},
            _before_cas=concurrent_b,
        )
        assert res_a["published"] is True
        active_db = Path(res_a["paper_database"])
        with sqlite3.connect(active_db) as conn:
            titles = {r[0] for r in conn.execute("SELECT title FROM documents").fetchall()}
        assert {"Paper Alpha", "Paper Beta"}.issubset(titles)

        # Row 11: both publication snapshots survive in the single active DB and default prune is disabled
        gid = cat.graphs()[0]["graph_id"]
        assert prune_paper_generations(cat, gid)["disabled"] is True
        pubs = cat.paper_publications(gid)
        assert len(pubs) >= 2
        assert Path(cat.graph(gid)["paper_database"]).is_file()

        # Explicit Row 5 opt-in prune in disposable store keeps active & rollback and prunes older legacy generations
        art_c, sha_c = _make_paper_artifact(lib, root, "c.pdf", "Paper Gamma", "Gamma claim text")
        res_c = publish_paper(cat, {"library": str(lib), "graph_label": "papers", "artifact": str(art_c), "artifact_sha256": sha_c})
        assert res_c["documents"] == 3
        legacy_older = active_db.parent / "papers-native-legacy1.sqlite"
        legacy_rollback = active_db.parent / "papers-native-legacy2.sqlite"
        legacy_older.write_bytes(b"old-gen-1")
        legacy_rollback.write_bytes(b"old-gen-2")
        with cat.lock, cat.connection:
            cat.connection.execute(
                "INSERT OR IGNORE INTO paper_generations(graph_id,paper_database,snapshot_id,published_at) VALUES(?,?,?,?)",
                (gid, str(legacy_older.resolve()), None, "2020-01-01T00:00:00+00:00"),
            )
            cat.connection.execute(
                "INSERT OR IGNORE INTO paper_generations(graph_id,paper_database,snapshot_id,published_at) VALUES(?,?,?,?)",
                (gid, str(legacy_rollback.resolve()), None, "2021-01-01T00:00:00+00:00"),
            )
        pruned = prune_paper_generations(cat, gid, keep_last=1, allow_prune=True)
        assert pruned["disabled"] is False and len(pruned["pruned"]) >= 1
        assert Path(cat.graph(gid)["paper_database"]).is_file()
        assert not legacy_older.exists()
    finally:
        cat.close()


def test_row8_double_cas_conflict_refuses_cleanly(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="research-docs", graph="papers")]})
        gid = cat.graphs()[0]["graph_id"]
        art_a, sha_a = _make_paper_artifact(lib, root, "a.pdf", "Paper Alpha", "Alpha claim")
        art_b, sha_b = _make_paper_artifact(lib, root, "b.pdf", "Paper Beta", "Beta claim")
        art_c, sha_c = _make_paper_artifact(lib, root, "c.pdf", "Paper Gamma", "Gamma claim")

        # Simulate two back-to-back concurrent paper commits racing worker A's CAS #1 and CAS #2
        def bump_cas(attempt):
            race_art, race_sha = (art_b, sha_b) if attempt == 1 else (art_c, sha_c)
            publish_paper(cat, {"library": str(lib), "graph_label": "papers", "artifact": str(race_art), "artifact_sha256": race_sha})

        with pytest.raises(ValueError, match="PAPER_CAS_CONFLICT"):
            publish_paper(
                cat,
                {"library": str(lib), "graph_label": "papers", "artifact": str(art_a), "artifact_sha256": sha_a},
                _before_cas=bump_cas,
            )
        # Active single paper DB points to c's commit (b + c published, a refused cleanly, zero orphaned files)
        active_db = cat.graphs()[0]["paper_database"]
        assert active_db is not None
        with sqlite3.connect(active_db) as conn:
            titles = {r[0] for r in conn.execute("SELECT title FROM documents").fetchall()}
        assert titles == {"Paper Beta", "Paper Gamma"}
        paper_files = list(Path(active_db).parent.glob("papers*.sqlite"))
        assert len(paper_files) == 1
        assert len(cat.paper_publications(gid)) == 2
        with cat.lock:
            staging_rows = cat.connection.execute("SELECT COUNT(*) FROM paper_import_staging WHERE graph_id=?", (gid,)).fetchone()[0]
        assert staging_rows == 0
    finally:
        cat.close()


def test_publication_boundary_crash_after_snapshot_commit_before_catalog_update(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "m.py").write_text("def base():\n    return 1\n", encoding="utf-8")
        first = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="pubbnd")]})
        g1 = first["graphs"][0]
        gid = g1["graph_id"]
        old_sid = g1["snapshot_id"]
        db_path = Path(cat.graph(gid)["code_database"])
        with SnapshotStore(db_path) as store:
            old_eid = store.connection.execute(
                "SELECT entity_id FROM entities WHERE snapshot_id=? AND kind='function'",
                (old_sid,),
            ).fetchone()[0]
        cat.close()

        # Modify source so SnapshotStore commits a real new snapshot, then kill process BEFORE catalog update
        (root / "m.py").write_text("def base():\n    return 2\n", encoding="utf-8")
        marker = tmp_path / "committed_snap_before_catalog.ready"
        worker_code = f"""
import time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
from geographer.locks import catalog_write_lock, group_write_lock
from geographer.pipeline import ingest
from geographer.source import Repository
from geographer.store import SnapshotStore

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
repo = Repository.from_directory(Path({str(root)!r}), {gid + ':' + 'crash'!r})
with group_write_lock(cat.locks_dir, {gid!r}, blocking=False):
    with catalog_write_lock(cat.locks_dir):
        cat.open_publication_ticket('t_post_commit_crash', {gid!r}, {old_sid!r}, detail={{'phase': 'post_snap'}})
    with SnapshotStore(Path({str(db_path)!r})) as store:
        ingest(store, [repo], stage=3, previous_snapshot_id={old_sid!r}, atomic=True)
    Path({str(marker)!r}).write_text('ready', encoding='utf-8')
    time.sleep(30)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.Popen([sys.executable, "-c", worker_code], env=env)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        proc.kill()
        proc.wait(timeout=10)

        # Readers still see old_sid (catalog active pointer never moved to uncommitted-to-catalog snapshot)
        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        assert cat.graph(gid)["snapshot_id"] == old_sid
        assert resolve_ref(cat, gid, f"entity:{old_eid}")["snapshot_id"] == old_sid

        # Next apply reconciles ticket as 'aborted' and publishes cleanly
        (root / "m.py").write_text("def base():\n    return 3\n", encoding="utf-8")
        recovered = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="pubbnd")]})
        g2 = recovered["graphs"][0]
        assert g2["snapshot_id"] != old_sid
        assert any(t["ticket_id"] == "t_post_commit_crash" and t["status"] == "aborted" for t in g2["interrupted_tickets"])
        assert cat.graph(gid)["snapshot_id"] == g2["snapshot_id"]
    finally:
        cat.close()


def test_row6_cross_process_parallel_different_groups_share_catalog(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        ra = tmp_path / "ra"; ra.mkdir(); (ra / "a.py").write_text("A = 1\n", encoding="utf-8")
        rb = tmp_path / "rb"; rb.mkdir(); (rb / "b.py").write_text("B = 1\n", encoding="utf-8")
        init_res = apply_review(cat, {
            "library": str(lib),
            "decisions": [_card(ra, ".", purpose="own-current", graph="grpA"), _card(rb, ".", purpose="own-current", graph="grpB")],
        })
        sid_a1 = next(g["snapshot_id"] for g in init_res["graphs"] if g["label"] == "grpA")
        sid_b1 = next(g["snapshot_id"] for g in init_res["graphs"] if g["label"] == "grpB")
        cat.close()

        (ra / "a.py").write_text("A = 2\n", encoding="utf-8")
        (rb / "b.py").write_text("B = 2\n", encoding="utf-8")
        go = tmp_path / "go.barrier"

        def spawn_worker(target_label: str, ready_file: Path, out_file: Path) -> subprocess.Popen:
            code = f"""
import json, time
from pathlib import Path
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')
while not Path({str(go)!r}).exists():
    time.sleep(0.01)
cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    res = apply_review(cat, {{
        'library': {str(lib)!r},
        'target_groups': [{target_label!r}],
        'decisions': [
            {{'source_root': {str(ra)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'grpA', 'accepted_by': 'person'}}}},
            {{'source_root': {str(rb)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'grpB', 'accepted_by': 'person'}}}},
        ],
    }})
    Path({str(out_file)!r}).write_text(json.dumps({{'snapshot_id': res['graphs'][0]['snapshot_id'], 'label': res['graphs'][0]['label']}}), encoding='utf-8')
finally:
    cat.close()
"""
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
            return subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        ra_ready, rb_ready = tmp_path / "ra.ready", tmp_path / "rb.ready"
        ra_out, rb_out = tmp_path / "ra.out", tmp_path / "rb.out"
        pa = spawn_worker("grpA", ra_ready, ra_out)
        pb = spawn_worker("grpB", rb_ready, rb_out)
        deadline = time.monotonic() + 10.0
        while not (ra_ready.exists() and rb_ready.exists()) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ra_ready.exists() and rb_ready.exists()
        go.write_text("go", encoding="utf-8")
        out_a, err_a = pa.communicate(timeout=30)
        out_b, err_b = pb.communicate(timeout=30)
        assert pa.returncode == 0, err_a.decode("utf-8", errors="replace")
        assert pb.returncode == 0, err_b.decode("utf-8", errors="replace")

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        by_lbl = {g["label"]: g for g in cat.graphs()}
        assert by_lbl["grpA"]["snapshot_id"] != sid_a1
        assert by_lbl["grpB"]["snapshot_id"] != sid_b1
        assert json.loads(ra_out.read_text(encoding="utf-8"))["snapshot_id"] == by_lbl["grpA"]["snapshot_id"]
        assert json.loads(rb_out.read_text(encoding="utf-8"))["snapshot_id"] == by_lbl["grpB"]["snapshot_id"]
    finally:
        cat.close()


def test_row9_interrupted_paper_import_cleans_only_dead_staging_preserves_active_and_legacy(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="research-docs", graph="papers")]})
        art_a, sha_a = _make_paper_artifact(lib, root, "a.pdf", "Paper A", "Claim A")
        res_a = publish_paper(cat, {"library": str(lib), "graph_label": "papers", "artifact": str(art_a), "artifact_sha256": sha_a})
        active_db = Path(res_a["paper_database"])
        gid = res_a["graph_id"]
        legacy_file = active_db.parent / "papers-native-legacy-untracked.sqlite"
        legacy_file.write_bytes(b"legacy")
        cat.close()

        # Spawn child process that registers staging candidate DB, creates it on disk, then hangs until killed
        marker = tmp_path / "paper_crash.ready"
        cand_db = active_db.parent / "papers-native-crashed-cand.sqlite"
        worker_code = f"""
import sqlite3, time
from pathlib import Path
from geographer.graph_catalog import GraphCatalog
cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
cat.record_paper_staging({str(cand_db)!r}, {gid!r}, {str(active_db)!r})
con = sqlite3.connect({str(cand_db)!r})
con.execute('CREATE TABLE x(a INT)')
con.commit()
con.close()
Path({str(marker)!r}).write_text('ready', encoding='utf-8')
time.sleep(30)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.Popen([sys.executable, "-c", worker_code], env=env)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        proc.kill()
        proc.wait(timeout=10)

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        art_b, sha_b = _make_paper_artifact(lib, root, "b.pdf", "Paper B", "Claim B")
        res_b = publish_paper(cat, {"library": str(lib), "graph_label": "papers", "artifact": str(art_b), "artifact_sha256": sha_b})
        assert not cand_db.exists()
        assert active_db.exists() and legacy_file.exists()
        assert Path(res_b["paper_database"]).exists()
    finally:
        cat.close()


def test_row10_and_target_groups_preserve_siblings_run_lineage_sweep_and_handle_moves(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        ra = tmp_path / "ra"; ra.mkdir(); (ra / "api.py").write_text("def endpoint(x):\n    return x + 1\n", encoding="utf-8")
        rb = tmp_path / "rb"; rb.mkdir(); (rb / "client.py").write_text("def call_api(y):\n    return y\n", encoding="utf-8")
        rc = tmp_path / "rc"; rc.mkdir(); (rc / "util.py").write_text("def helper():\n    return 0\n", encoding="utf-8")
        init = apply_review(cat, {
            "library": str(lib),
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rb, ".", purpose="own-current", graph="grpB"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        by_lbl = {g["label"]: g for g in init["graphs"]}
        gid_a, gid_b, gid_c = by_lbl["grpA"]["graph_id"], by_lbl["grpB"]["graph_id"], by_lbl["grpC"]["graph_id"]
        sid_b_before, sid_c_before = cat.graph(gid_b)["snapshot_id"], cat.graph(gid_c)["snapshot_id"]

        with SnapshotStore(cat.graph(gid_a)["code_database"]) as sa, SnapshotStore(cat.graph(gid_b)["code_database"]) as sb:
            eid_a = sa.connection.execute("SELECT entity_id FROM entities WHERE snapshot_id=? AND kind='function'", (by_lbl["grpA"]["snapshot_id"],)).fetchone()[0]
            eid_b = sb.connection.execute("SELECT entity_id FROM entities WHERE snapshot_id=? AND kind='function'", (sid_b_before,)).fetchone()[0]

        bid = cat.add_bridge(gid_a, f"entity:{eid_a}", gid_b, f"entity:{eid_b}", "reference", "client calls endpoint", [{"test": "row10"}])
        assert cat.bridge_state(bid) == "accepted"

        # Targeted update on grpA only (unchanged signature on endpoint -> bridge stays accepted; siblings B & C untouched)
        (ra / "api.py").write_text("def endpoint(x):\n    return x + 99\n", encoding="utf-8")
        upd = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpA"],
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rb, ".", purpose="own-current", graph="grpB"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        assert [g["label"] for g in upd["graphs"]] == ["grpA"]
        g_a2 = upd["graphs"][0]
        assert validate_receipt(g_a2["receipt"]) == g_a2["receipt"]
        assert g_a2["changed_entity_ids"]["changed"]
        assert any(d["artifact_id"] == bid for d in g_a2["dependants"])
        assert g_a2["lineage"] is not None
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before
        assert cat.graph(gid_c)["snapshot_id"] == sid_c_before

        # Folder move/exclusion across groups with target_groups: move r_move from grpA to grpC, leaving grpB untouched
        rm = tmp_path / "r_move"; rm.mkdir(); (rm / "m.py").write_text("MOVE = 1\n", encoding="utf-8")
        apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpA"],
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rm, ".", purpose="own-current", graph="grpA"),
            ],
        })
        move_res = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpC"],
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rm, ".", purpose="own-current", graph="grpC"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        rebuilt_labels = {g["label"] for g in move_res["graphs"]}
        assert rebuilt_labels == {"grpA", "grpC"}
        assert any(t["from_label"] == "grpA" and t["to_graph"] == "grpC" for t in move_res["membership_transitions"])
        with SnapshotStore(cat.graph(gid_a)["code_database"]) as sa:
            names_a = {r[0] for r in sa.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (cat.graph(gid_a)["snapshot_id"],))}
        assert not any("MOVE" in n for n in names_a)
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before

        # Explicit exclusion of rm under target_groups=['grpC'] drops rm from grpC, leaving grpB intact
        excl_res = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpC"],
            "decisions": [
                _card(rm, ".", purpose="exclude", graph="grpC"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        assert [g["label"] for g in excl_res["graphs"]] == ["grpC"]
        assert any(t["from_label"] == "grpC" and t["to_graph"] is None for t in excl_res["membership_transitions"])
        with SnapshotStore(cat.graph(gid_c)["code_database"]) as sc:
            names_c = {r[0] for r in sc.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (cat.graph(gid_c)["snapshot_id"],))}
        assert not any("MOVE" in n for n in names_c)
        assert any("helper" in n for n in names_c)
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before

        # Excluding the remaining root rc retires grpC as disabled=True without touching grpB
        retire_res = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpC"],
            "decisions": [_card(rc, ".", purpose="exclude", graph="grpC")],
        })
        assert retire_res["status"] == "not_applicable"
        assert gid_c in retire_res["retired_graphs"]
        assert json.loads(cat.graph(gid_c)["profile_json"])["disabled"] is True
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before
        assert json.loads(cat.graph(gid_b)["profile_json"]).get("disabled") is False
    finally:
        cat.close()


def test_stale_group_publication_race_two_process_reloads_and_cas_guards(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        root = tmp_path / "src"; root.mkdir()
        (root / "m.py").write_text("V = 1\n", encoding="utf-8")
        init_res = apply_review(cat, {"library": str(lib), "decisions": [_card(root, ".", purpose="own-current", graph="raced")]})
        g1 = init_res["graphs"][0]
        gid = g1["graph_id"]
        sid_1 = g1["snapshot_id"]
        cat.close()

        # Process A enters apply_review after reading S1, pauses right before acquiring group_write_lock;
        # Process B publishes S2 and adds a retained/profile marker in catalog while A is stalled.
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        a_ready = tmp_path / "a_paused.ready"
        a_go = tmp_path / "a_resume.go"
        a_out = tmp_path / "a_result.json"
        b_out = tmp_path / "b_result.json"

        code_a = f"""
import json, time
from pathlib import Path
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

def before_lock(_gid, _label):
    Path({str(a_ready)!r}).write_text('paused', encoding='utf-8')
    while not Path({str(a_go)!r}).exists():
        time.sleep(0.02)

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    res = apply_review(
        cat,
        {{'library': {str(lib)!r}, 'target_groups': ['raced'], 'decisions': [{{'source_root': {str(root)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'raced', 'accepted_by': 'person'}}}}]}},
        _before_group_lock=before_lock,
    )
    g = res['graphs'][0]
    Path({str(a_out)!r}).write_text(json.dumps({{
        'snapshot_id': g['snapshot_id'],
        'previous_snapshot_id': g['previous_snapshot_id'],
        'receipt': g['receipt'],
    }}), encoding='utf-8')
finally:
    cat.close()
"""
        proc_a = subprocess.Popen([sys.executable, "-c", code_a], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 10.0
        while not a_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert a_ready.exists()

        # Process B mutates code and writes S2 + newer profile marker while A is paused before lock
        (root / "m.py").write_text("V = 2\n", encoding="utf-8")
        code_b = f"""
import json
from pathlib import Path
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    res = apply_review(
        cat,
        {{'library': {str(lib)!r}, 'target_groups': ['raced'], 'decisions': [{{'source_root': {str(root)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'raced', 'accepted_by': 'person'}}}}]}},
    )
    sid2 = res['graphs'][0]['snapshot_id']
    with cat.lock, cat.connection:
        cat.connection.execute(
            "UPDATE graphs SET profile_json=json_set(profile_json,'$.newer_writer','procB_S2') WHERE graph_id=?",
            ({gid!r},),
        )
    Path({str(b_out)!r}).write_text(json.dumps({{'snapshot_id': sid2}}), encoding='utf-8')
finally:
    cat.close()
"""
        pb = subprocess.run([sys.executable, "-c", code_b], env=env, capture_output=True, text=True, timeout=30)
        assert pb.returncode == 0, pb.stderr
        sid_2 = json.loads(b_out.read_text(encoding="utf-8"))["snapshot_id"]
        assert sid_2 != sid_1

        # Mutate file for A's post-lock reload & resume A
        (root / "m.py").write_text("V = 3\n", encoding="utf-8")
        a_go.write_text("go", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=30)
        assert proc_a.returncode == 0, err_a.decode("utf-8", errors="replace")

        res_a = json.loads(a_out.read_text(encoding="utf-8"))
        sid_3 = res_a["snapshot_id"]
        assert sid_3 != sid_2 and sid_3 != sid_1
        assert res_a["previous_snapshot_id"] == sid_2

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        row = cat.graph(gid)
        assert row["snapshot_id"] == sid_3
        # Profile retains Process B's newer field (not clobbered by A's pre-lock read)
        assert json.loads(row["profile_json"]).get("newer_writer") == "procB_S2"
        # Receipt predecessor in SnapshotStore incremental analysis + ticket points to S2
        from geographer.model import digest as geo_digest
        with SnapshotStore(row["code_database"]) as store:
            inc = store.connection.execute(
                "SELECT result_json FROM analysis_results WHERE snapshot_id=? AND analysis_id=?",
                (sid_3, "incremental:" + geo_digest(sid_2)),
            ).fetchone()
            assert inc is not None
        ticket = cat.connection.execute(
            "SELECT prior_snapshot_id, status FROM publication_tickets WHERE candidate_snapshot_id=?",
            (sid_3,),
        ).fetchone()
        assert ticket is not None and ticket["prior_snapshot_id"] == sid_2 and ticket["status"] == "committed"

        # Conditional catalog CAS guard rejects update if catalog row changes between reload and commit
        (root / "m.py").write_text("V = 4\n", encoding="utf-8")
        def corrupt_baseline(_gid, _label, _prior_sid, _new_sid):
            with cat.lock, cat.connection:
                cat.connection.execute(
                    "UPDATE graphs SET profile_json=json_set(profile_json,'$.external_bump',1) WHERE graph_id=?",
                    (_gid,),
                )
        with pytest.raises(ValueError, match="GROUP_STALE_CONFLICT"):
            apply_review(
                cat,
                {"library": str(lib), "target_groups": ["raced"], "decisions": [_card(root, ".", purpose="own-current", graph="raced")]},
                _before_publish=corrupt_baseline,
            )
        assert cat.graph(gid)["snapshot_id"] == sid_3
        assert json.loads(cat.graph(gid)["profile_json"]).get("external_bump") == 1
    finally:
        cat.close()


def test_stale_membership_race_two_process_refuses_and_preserves_added_folder(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        rx = tmp_path / "rx"; rx.mkdir(); (rx / "x.py").write_text("ONLY_X = 1\n", encoding="utf-8")
        ry = tmp_path / "ry"; ry.mkdir(); (ry / "y.py").write_text("ADDED_Y = 2\n", encoding="utf-8")
        init_res = apply_review(cat, {"library": str(lib), "decisions": [_card(rx, ".", purpose="own-current", graph="raced")]})
        gid = init_res["graphs"][0]["graph_id"]
        sid_1 = init_res["graphs"][0]["snapshot_id"]
        cat.close()

        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        a_ready = tmp_path / "a_mem_paused.ready"
        a_go = tmp_path / "a_mem_resume.go"
        a_out = tmp_path / "a_mem_result.json"

        code_a = f"""
import json, time
from pathlib import Path
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

def before_lock(_gid, _label):
    Path({str(a_ready)!r}).write_text('paused', encoding='utf-8')
    while not Path({str(a_go)!r}).exists():
        time.sleep(0.02)

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    try:
        apply_review(
            cat,
            {{'library': {str(lib)!r}, 'target_groups': ['raced'], 'decisions': [{{'source_root': {str(rx)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'raced', 'accepted_by': 'person'}}}}]}},
            _before_group_lock=before_lock,
        )
        Path({str(a_out)!r}).write_text(json.dumps({{'raised': False}}), encoding='utf-8')
    except ValueError as exc:
        Path({str(a_out)!r}).write_text(json.dumps({{'raised': True, 'error': str(exc)}}), encoding='utf-8')
finally:
    cat.close()
"""
        proc_a = subprocess.Popen([sys.executable, "-c", code_a], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 10.0
        while not a_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert a_ready.exists()

        # Process B adds ry to the same group while A is paused before acquiring the group lock
        code_b = f"""
import json
from pathlib import Path
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
try:
    res = apply_review(
        cat,
        {{'library': {str(lib)!r}, 'target_groups': ['raced'], 'decisions': [
            {{'source_root': {str(rx)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'raced', 'accepted_by': 'person'}}}},
            {{'source_root': {str(ry)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'raced', 'accepted_by': 'person'}}}},
        ]}},
    )
    Path({str(tmp_path / 'b_mem_result.json')!r}).write_text(json.dumps({{'snapshot_id': res['graphs'][0]['snapshot_id']}}), encoding='utf-8')
finally:
    cat.close()
"""
        pb = subprocess.run([sys.executable, "-c", code_b], env=env, capture_output=True, text=True, timeout=30)
        assert pb.returncode == 0, pb.stderr
        sid_2 = json.loads((tmp_path / "b_mem_result.json").read_text(encoding="utf-8"))["snapshot_id"]
        assert sid_2 != sid_1

        a_go.write_text("go", encoding="utf-8")
        _out_a, err_a = proc_a.communicate(timeout=30)
        assert proc_a.returncode == 0, err_a.decode("utf-8", errors="replace")
        res_a = json.loads(a_out.read_text(encoding="utf-8"))
        assert res_a["raised"] is True
        assert "GROUP_STALE_CONFLICT" in res_a["error"]

        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        row = cat.graph(gid)
        assert row["snapshot_id"] == sid_2
        prof = json.loads(row["profile_json"])
        reviewed = {Path(s["root"]).resolve() for s in prof["source_roots_reviewed"]}
        assert reviewed == {rx.resolve(), ry.resolve()}
        with SnapshotStore(row["code_database"]) as store:
            names = {r[0] for r in store.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (sid_2,))}
        assert any("ONLY_X" in n for n in names)
        assert any("ADDED_Y" in n for n in names)
        pending = cat.connection.execute("SELECT COUNT(*) FROM publication_tickets WHERE status='pending'").fetchone()[0]
        assert pending == 0
    finally:
        cat.close()


def test_group_retirement_refuses_on_concurrent_new_or_same_root_and_preserves_full_review(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        rb = tmp_path / "rb"; rb.mkdir(); (rb / "b.py").write_text("B = 1\n", encoding="utf-8")
        rc = tmp_path / "rc"; rc.mkdir(); (rc / "c.py").write_text("C = 1\n", encoding="utf-8")
        rnew = tmp_path / "rnew"; rnew.mkdir(); (rnew / "n.py").write_text("NEW = 1\n", encoding="utf-8")
        init_res = apply_review(cat, {
            "library": str(lib),
            "decisions": [
                _card(rb, ".", purpose="own-current", graph="grpB"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        by_lbl = {g["label"]: g for g in init_res["graphs"]}
        gid_b, gid_c = by_lbl["grpB"]["graph_id"], by_lbl["grpC"]["graph_id"]
        sid_b_before = by_lbl["grpB"]["snapshot_id"]

        # Subcase A: while retiring grpC, a second writer adds a new root rnew -> must refuse GROUP_STALE_CONFLICT
        def concurrent_add_new(rgid, _label):
            if rgid == gid_c:
                cat2 = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
                try:
                    apply_review(cat2, {
                        "library": str(lib),
                        "target_groups": ["grpC"],
                        "decisions": [_card(rnew, ".", purpose="own-current", graph="grpC")],
                    })
                finally:
                    cat2.close()

        with pytest.raises(ValueError, match="GROUP_STALE_CONFLICT"):
            apply_review(
                cat,
                {
                    "library": str(lib),
                    "target_groups": ["grpC"],
                    "decisions": [_card(rc, ".", purpose="exclude", graph="grpC")],
                },
                _before_retire=concurrent_add_new,
            )
        prof_c_a = json.loads(cat.graph(gid_c)["profile_json"])
        assert prof_c_a["disabled"] is False
        assert any(Path(s["root"]).resolve() == rnew.resolve() for s in prof_c_a["source_roots_reviewed"])
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before

        # Restore grpC to [rc] only for Subcase B (same-root concurrent updates)
        reseed = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpC"],
            "decisions": [
                _card(rnew, ".", purpose="exclude", graph="grpC"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        assert json.loads(cat.graph(gid_c)["profile_json"])["disabled"] is False
        sid_c_reseed = reseed["graphs"][0]["snapshot_id"]

        # Subcase B1: concurrent writer updates same root rc with modified content before retirement lock
        (rc / "c.py").write_text("C = 2\n", encoding="utf-8")
        def concurrent_same_root_modified(rgid, _label):
            if rgid == gid_c:
                cat2 = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
                try:
                    apply_review(cat2, {
                        "library": str(lib),
                        "target_groups": ["grpC"],
                        "decisions": [_card(rc, ".", purpose="own-current", graph="grpC")],
                    })
                finally:
                    cat2.close()

        with pytest.raises(ValueError, match="GROUP_STALE_CONFLICT"):
            apply_review(
                cat,
                {
                    "library": str(lib),
                    "target_groups": ["grpC"],
                    "decisions": [_card(rc, ".", purpose="exclude", graph="grpC")],
                },
                _before_retire=concurrent_same_root_modified,
            )
        row_c_b1 = cat.graph(gid_c)
        assert row_c_b1["snapshot_id"] != sid_c_reseed
        assert json.loads(row_c_b1["profile_json"])["disabled"] is False

        # Subcase B2: concurrent writer re-assigns the exact same unmodified root rc before retirement lock
        created_before_b2 = row_c_b1["created_at"]
        def concurrent_same_root_unmodified(rgid, _label):
            if rgid == gid_c:
                cat2 = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
                try:
                    apply_review(cat2, {
                        "library": str(lib),
                        "target_groups": ["grpC"],
                        "decisions": [_card(rc, ".", purpose="own-current", graph="grpC")],
                    })
                finally:
                    cat2.close()

        with pytest.raises(ValueError, match="GROUP_STALE_CONFLICT"):
            apply_review(
                cat,
                {
                    "library": str(lib),
                    "target_groups": ["grpC"],
                    "decisions": [_card(rc, ".", purpose="exclude", graph="grpC")],
                },
                _before_retire=concurrent_same_root_unmodified,
            )
        row_c_b2 = cat.graph(gid_c)
        assert row_c_b2["created_at"] > created_before_b2
        assert json.loads(row_c_b2["profile_json"])["disabled"] is False

        # Subcase C: full-review apply (target_groups=None) omitting grpC still retires grpC while keeping grpB active
        full_res = apply_review(cat, {
            "library": str(lib),
            "decisions": [_card(rb, ".", purpose="own-current", graph="grpB")],
        })
        assert gid_c in full_res["retired_graphs"]
        assert json.loads(cat.graph(gid_c)["profile_json"])["disabled"] is True
        assert cat.graph(gid_b)["snapshot_id"] == sid_b_before
        assert json.loads(cat.graph(gid_b)["profile_json"])["disabled"] is False
    finally:
        cat.close()


def test_move_between_two_groups_stop_after_first_publish_and_reconcile(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
    try:
        lib = tmp_path / "lib"; lib.mkdir()
        ra = tmp_path / "ra"; ra.mkdir(); (ra / "a.py").write_text("A = 1\n", encoding="utf-8")
        rm = tmp_path / "rm"; rm.mkdir(); (rm / "m.py").write_text("MOVE = 1\n", encoding="utf-8")
        rb = tmp_path / "rb"; rb.mkdir(); (rb / "b.py").write_text("B = 1\n", encoding="utf-8")
        rc = tmp_path / "rc"; rc.mkdir(); (rc / "c.py").write_text("C = 1\n", encoding="utf-8")
        init_res = apply_review(cat, {
            "library": str(lib),
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rm, ".", purpose="own-current", graph="grpA"),
                _card(rb, ".", purpose="own-current", graph="grpB"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        by_lbl = {g["label"]: g for g in init_res["graphs"]}
        gid_a, gid_b, gid_c = by_lbl["grpA"]["graph_id"], by_lbl["grpB"]["graph_id"], by_lbl["grpC"]["graph_id"]
        sid_a1, sid_b1, sid_c1 = by_lbl["grpA"]["snapshot_id"], by_lbl["grpB"]["snapshot_id"], by_lbl["grpC"]["snapshot_id"]
        cat.close()

        # Subprocess starts moving rm from grpA -> grpC, then hard-exits right after first group (grpA) publishes
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        crash_code = f"""
import os
from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog

def crash_after_first(_gid, _label, _sid):
    os._exit(42)

cat = GraphCatalog({str(tmp_path / 'catalog/catalog.sqlite')!r})
apply_review(
    cat,
    {{
        'library': {str(lib)!r},
        'target_groups': ['grpC'],
        'decisions': [
            {{'source_root': {str(ra)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'grpA', 'accepted_by': 'person'}}}},
            {{'source_root': {str(rm)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'grpC', 'accepted_by': 'person'}}}},
            {{'source_root': {str(rc)!r}, 'path': '.', 'status': 'accepted', 'decision': {{'purpose': 'own-current', 'graph': 'grpC', 'accepted_by': 'person'}}}},
        ],
    }},
    _after_group_publish=crash_after_first,
)
"""
        proc = subprocess.run([sys.executable, "-c", crash_code], env=env, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 42

        # Intermediate state: grpA advanced cleanly without rm; grpC is still at sid_c1 without rm; grpB untouched; zero pending tickets
        cat = GraphCatalog(tmp_path / "catalog/catalog.sqlite")
        assert cat.graph(gid_a)["snapshot_id"] != sid_a1
        assert cat.graph(gid_c)["snapshot_id"] == sid_c1
        assert cat.graph(gid_b)["snapshot_id"] == sid_b1
        with SnapshotStore(cat.graph(gid_a)["code_database"]) as sa:
            names_a = {r[0] for r in sa.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (cat.graph(gid_a)["snapshot_id"],))}
        assert not any("MOVE" in n for n in names_a)
        with SnapshotStore(cat.graph(gid_c)["code_database"]) as sc:
            names_c_mid = {r[0] for r in sc.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (sid_c1,))}
        assert not any("MOVE" in n for n in names_c_mid)
        pending = cat.connection.execute("SELECT COUNT(*) FROM publication_tickets WHERE status='pending'").fetchone()[0]
        assert pending == 0

        # Reconciling apply completes the move into grpC cleanly without touching grpB
        rec_res = apply_review(cat, {
            "library": str(lib),
            "target_groups": ["grpC"],
            "decisions": [
                _card(ra, ".", purpose="own-current", graph="grpA"),
                _card(rm, ".", purpose="own-current", graph="grpC"),
                _card(rc, ".", purpose="own-current", graph="grpC"),
            ],
        })
        assert "grpC" in {g["label"] for g in rec_res["graphs"]}
        assert cat.graph(gid_c)["snapshot_id"] != sid_c1
        with SnapshotStore(cat.graph(gid_c)["code_database"]) as sc:
            names_c_end = {r[0] for r in sc.connection.execute("SELECT qualified_name FROM entities WHERE snapshot_id=?", (cat.graph(gid_c)["snapshot_id"],))}
        assert any("MOVE" in n for n in names_c_end)
        assert cat.graph(gid_b)["snapshot_id"] == sid_b1
    finally:
        cat.close()
