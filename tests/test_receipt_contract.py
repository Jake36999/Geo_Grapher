"""G1 & G2: v1.2 receipt schema contracts, fixtures, and accurate G3 build statuses."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sqlite3

import jsonschema
import pytest

from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import publish
from geographer.pipeline import ingest
from geographer.receipts import (
    build_not_applicable_receipt,
    build_refusal_receipt,
    load_receipt_schema,
    validate_receipt,
)
from geographer.source import Repository
from geographer.store import SnapshotStore
from test_phase8_conversion_graph import artifact  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "contracts" / "v1.2" / "fixtures"

GRAPH_REQUIRED = load_receipt_schema("graph_building")["required"]
PAPER_REQUIRED = load_receipt_schema("paper_import")["required"]


def test_v12_receipt_schemas_and_fixtures_are_valid():
    for kind in ("graph_building", "paper_import"):
        jsonschema.Draft202012Validator.check_schema(load_receipt_schema(kind))
    fixture_files = sorted(FIXTURES.glob("*.json"))
    assert len(fixture_files) == 9
    for path in fixture_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        validate_receipt(payload)


@pytest.mark.parametrize("field", GRAPH_REQUIRED)
def test_graph_receipt_missing_required_field_fails_validation(field):
    sample = json.loads((FIXTURES / "graph-building.complete.json").read_text(encoding="utf-8"))
    del sample[field]
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(sample)


@pytest.mark.parametrize("field", PAPER_REQUIRED)
def test_paper_receipt_missing_required_field_fails_validation(field):
    sample = json.loads((FIXTURES / "paper-import.complete.json").read_text(encoding="utf-8"))
    del sample[field]
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(sample)


@pytest.mark.parametrize(
    "nested_key,child_key",
    [
        ("parser_version", "extractor_version"),
        ("parser_version", "version_id"),
        ("coverage", "files_total"),
        ("coverage", "unparsed_files"),
        ("changed_entity_ids", "added"),
        ("changed_entity_ids", "changed"),
        ("changed_entity_ids", "deleted"),
        ("counts", "entities"),
    ],
)
def test_graph_receipt_missing_nested_field_fails_validation(nested_key, child_key):
    sample = json.loads((FIXTURES / "graph-building.complete.json").read_text(encoding="utf-8"))
    del sample[nested_key][child_key]
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(sample)


def test_status_invariants_keep_complete_partial_refused_and_not_applicable_distinct():
    complete = json.loads((FIXTURES / "graph-building.complete.json").read_text(encoding="utf-8"))
    bad_complete = copy.deepcopy(complete)
    bad_complete["coverage"]["files_unparsed"] = 1
    bad_complete["coverage"]["unparsed_files"] = [
        {"repo_id": "r", "rel_path": "bad.py", "language": "python", "code": "SyntaxError", "message": "oops"}
    ]
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(bad_complete)

    refused = build_refusal_receipt("graph_building", "DISK_RESERVE", "less than 5 GiB free")
    assert refused["status"] == "refused" and refused["written"] is False
    validate_receipt(refused)

    not_app = build_not_applicable_receipt("graph_building", "no non-excluded folders")
    assert not_app["status"] == "not_applicable" and not_app["written"] is False
    validate_receipt(not_app)

    paper_refused = build_refusal_receipt("paper_import", "PAPER_SCOPE", "outside graph scope")
    assert paper_refused["status"] == "refused" and paper_refused["published"] is False
    validate_receipt(paper_refused)


def test_parse_failure_is_partial_and_coverage_matches_parse_log(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog" / "catalog.sqlite")
    root = tmp_path / "src"
    root.mkdir()
    (root / "ok.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (root / "broken.py").write_text("def bad(:\n", encoding="utf-8")
    (root / "bad_utf8.py").write_bytes(b"\xff\xfe\x00\x00def x(): pass\n")
    card = dict(
        source_root=str(root),
        path=".",
        status="accepted",
        decision=dict(purpose="own-current", graph="own-system", accepted_by="person"),
    )
    try:
        out = apply_review(cat, dict(library=str(tmp_path / "vault"), decisions=[card]))
        assert out["status"] == "partial"
        entry = out["graphs"][0]
        receipt = entry["receipt"]
        validate_receipt(receipt)
        assert receipt["status"] == "partial"
        assert receipt["coverage"]["files_total"] == 3
        assert receipt["coverage"]["files_parsed"] == 1
        assert receipt["coverage"]["files_unparsed"] == 2
        assert {u["rel_path"] for u in receipt["coverage"]["unparsed_files"]} == {"broken.py", "bad_utf8.py"}

        db_path = Path(cat.graph(entry["graph_id"])["code_database"])
        with SnapshotStore(db_path) as store:
            db_failures = [
                {
                    "repo_id": snap["repo_id"],
                    "rel_path": row["rel_path"],
                    "language": row["language"],
                    "code": row["code"],
                    "message": row["message"],
                }
                for snap in store.connection.execute(
                    "SELECT repo_id, parse_failures_json FROM snapshots WHERE snapshot_id=? AND repo_id<>'@workspace'",
                    (entry["snapshot_id"],),
                )
                for row in json.loads(snap["parse_failures_json"])
            ]
        db_failures.sort(key=lambda r: (r["repo_id"], r["rel_path"], r["code"], r["message"]))
        assert receipt["coverage"]["unparsed_files"] == db_failures

        # Reusing the exact same snapshot still reports partial, never complete.
        again = apply_review(cat, dict(library=str(tmp_path / "vault"), decisions=[card]))
        assert again["status"] == "partial"
        assert again["graphs"][0]["receipt"]["status"] == "partial"
        assert again["graphs"][0]["receipt"]["changed_entity_ids"]["basis"] == "snapshot_reused"
        assert again["graphs"][0]["receipt"]["changed_entity_ids"]["added"] == []
        assert again["graphs"][0]["receipt"]["changed_entity_ids"]["changed"] == []
        assert again["graphs"][0]["receipt"]["changed_entity_ids"]["deleted"] == []
    finally:
        cat.close()


def test_genuinely_empty_input_is_complete_and_excluded_only_is_not_applicable(tmp_path):
    empty_repo = Repository("empty", "rev-empty", {})
    with SnapshotStore() as store:
        report = ingest(store, [empty_repo], stage=3)
    assert report["status"] == "complete"
    assert report["coverage"]["empty_input"] is True
    assert report["coverage"]["files_total"] == 0
    assert report["coverage"]["files_unparsed"] == 0

    cat = GraphCatalog(tmp_path / "catalog" / "catalog.sqlite")
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.py").write_text("X = 1\n", encoding="utf-8")
    try:
        out = apply_review(
            cat,
            dict(
                library=str(tmp_path / "vault"),
                decisions=[
                    dict(
                        source_root=str(root),
                        path=".",
                        status="accepted",
                        decision=dict(purpose="exclude", graph="ignored", accepted_by="person"),
                    )
                ],
            ),
        )
        assert out["status"] == "not_applicable"
        assert out["graphs"] == []
        validate_receipt(out["receipt"])
        assert out["receipt"]["written"] is False
    finally:
        cat.close()


def test_changed_entity_ids_tracks_added_changed_and_deleted_entities(tmp_path):
    cat = GraphCatalog(tmp_path / "catalog" / "catalog.sqlite")
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.py").write_text("def keep_fn():\n    return 1\n\ndef drop_fn():\n    return 2\n", encoding="utf-8")
    card = dict(
        source_root=str(root),
        path=".",
        status="accepted",
        decision=dict(purpose="own-current", graph="own-system", accepted_by="person"),
    )
    try:
        first = apply_review(cat, dict(library=str(tmp_path / "vault"), decisions=[card]))
        first_receipt = first["graphs"][0]["receipt"]
        validate_receipt(first_receipt)
        assert first_receipt["status"] == "complete"
        assert first_receipt["changed_entity_ids"]["basis"] == "initial_snapshot"
        assert first_receipt["changed_entity_ids"]["added"]

        (root / "a.py").write_text("def keep_fn():\n    return 99\n\ndef new_fn():\n    return 3\n", encoding="utf-8")
        second = apply_review(cat, dict(library=str(tmp_path / "vault"), decisions=[card]))
        diff = second["graphs"][0]["receipt"]["changed_entity_ids"]
        validate_receipt(second["graphs"][0]["receipt"])
        assert diff["previous_snapshot_id"] == first["graphs"][0]["snapshot_id"]
        assert diff["added"] and diff["deleted"] and diff["changed"]
    finally:
        cat.close()


def test_paper_import_receipt_reports_document_id_source_identity_and_empty_partial(artifact, tmp_path):
    _, _, data = artifact
    library = tmp_path / "library"
    derived = library / ".librarian/derived/paper-graph"
    derived.mkdir(parents=True)
    converted = library / ".librarian/conversions/fixture.md"
    converted.parent.mkdir()
    converted.write_bytes(Path(data["conversion"]["path"]).read_bytes())
    data["conversion"]["path"] = converted.as_posix()
    populated = copy.deepcopy(data)
    populated["sections"][0]["claims"] = [{"text": "Fixture claim supported by conversion.", "claim_type": "finding"}]
    populated["sections"][0]["concepts"] = [{"name": "Receipt Contract", "concept_type": "term", "definition": "Schema-checked build receipt."}]
    path = derived / "fixture.nodes.json"
    path.write_text(json.dumps(populated), encoding="utf-8")
    catalog = GraphCatalog(library / ".librarian/geographer/catalog.sqlite")
    try:
        apply_review(
            catalog,
            dict(
                library=str(library),
                decisions=[
                    dict(
                        source_root=str(tmp_path),
                        path=".",
                        status="accepted",
                        decision=dict(purpose="research-docs", graph="papers", accepted_by="person"),
                    )
                ],
            ),
        )
        req = dict(
            library=str(library),
            graph_label="papers",
            artifact=str(path),
            artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            source_note_id="Sources/Fixture Paper.md",
        )
        res = publish(catalog, req)
        validate_receipt(res["receipt"])
        assert res["status"] == "complete"
        assert res["document_id"] == "doc:1"
        assert res["cite_as"] == "papers/doc:1"
        assert res["source_identity"]["source_note_id"] == "Sources/Fixture Paper.md"
        assert res["source_identity"]["artifact_sha256"] == req["artifact_sha256"]
        assert res["counts"]["claims"] >= 1 and res["counts"]["concepts"] >= 1

        # Multi-page paper with 0 claims and 0 concepts is partial, not complete.
        empty_data = copy.deepcopy(data)
        empty_orig = tmp_path / "empty_paper.pdf"
        empty_orig.write_bytes(b"%PDF-1.4\nempty fixture\n")
        empty_conv = library / ".librarian/conversions/empty.md"
        empty_conv.write_text("[page 1]\nPage one text\n\n[page 2]\nPage two text\n", encoding="utf-8")
        empty_sha = hashlib.sha256(empty_orig.read_bytes()).hexdigest()
        conv_sha = hashlib.sha256(empty_conv.read_bytes()).hexdigest()
        empty_data["file_path"] = empty_orig.as_posix()
        empty_data["source_sha256"] = empty_sha
        empty_data["page_count"] = 2
        empty_data["metadata"]["title"] = "Multi-page empty claims paper"
        empty_data["original"] = {"path": str(empty_orig), "sha256": empty_sha, "authorship": "third_party"}
        empty_data["conversion"] = {"path": empty_conv.as_posix(), "sha256": conv_sha, "authorship": "generated"}
        empty_data["sections"] = [
            {
                "position": 0,
                "heading": "Body",
                "section_type": "body",
                "page_start": 1,
                "page_end": 2,
                "text": "Page one text\n\nPage two text",
                "word_count": 6,
                "claims": [],
                "concepts": [],
            }
        ]
        empty_path = derived / "empty.nodes.json"
        empty_path.write_text(json.dumps(empty_data), encoding="utf-8")
        empty_res = publish(
            catalog,
            dict(
                library=str(library),
                graph_label="papers",
                artifact=str(empty_path),
                artifact_sha256=hashlib.sha256(empty_path.read_bytes()).hexdigest(),
            ),
        )
        validate_receipt(empty_res["receipt"])
        assert empty_res["status"] == "partial"
        assert empty_res["counts"]["claims"] == 0 and empty_res["counts"]["concepts"] == 0
        assert any("EMPTY_PAPER_CONTENT" in r for r in empty_res["status_reasons"])
    finally:
        catalog.close()
