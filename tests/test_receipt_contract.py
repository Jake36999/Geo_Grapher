"""G1 & G2: v1.2 receipt schema contracts, fixtures, and accurate G3 build statuses."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from geographer.folder_review import apply_review
from geographer.graph_catalog import GraphCatalog
from geographer.library_papers import publish
from geographer.pipeline import ingest
from geographer.receipts import (
    build_not_applicable_receipt,
    build_refusal_receipt,
    classify_paper_coverage,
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
    assert len(fixture_files) == 11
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

    # Reject complete paper receipts that mask unknown page count, unknown coverage, or missing extraction.
    paper_complete = json.loads((FIXTURES / "paper-import.complete.json").read_text(encoding="utf-8"))

    unknown_pages = copy.deepcopy(paper_complete)
    unknown_pages["counts"]["page_count"] = None
    unknown_pages["content_coverage"]["page_count_known"] = False
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(unknown_pages)

    unknown_cov = copy.deepcopy(paper_complete)
    unknown_cov["content_coverage"]["basis"] = "coverage_unknown"
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(unknown_cov)

    single_unconfirmed = copy.deepcopy(paper_complete)
    single_unconfirmed["counts"].update(page_count=1, claims=0, concepts=0)
    single_unconfirmed["content_coverage"].update(readable_words=20, reading_status=None)
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(single_unconfirmed)

    multi_empty = copy.deepcopy(paper_complete)
    multi_empty["counts"].update(page_count=2, claims=0, concepts=0)
    multi_empty["content_coverage"].update(readable_words=120, reading_status="complete")
    with pytest.raises(jsonschema.ValidationError):
        validate_receipt(multi_empty)

    status, cov, reasons = classify_paper_coverage(
        page_count=None, readable_words=0, claims_count=0, concepts_count=0
    )
    assert status == "partial"
    assert cov["basis"] == "coverage_unknown" and cov["page_count_known"] is False
    assert any("COVERAGE_UNKNOWN" in r for r in reasons)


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


def _make_paper_artifact(
    base_data: dict,
    *,
    tmp_path: Path,
    derived: Path,
    library: Path,
    stem: str,
    pages: list[str],
    sections: list[dict],
    coverage_extra: dict | None = None,
) -> Path:
    data = copy.deepcopy(base_data)
    orig = tmp_path / f"{stem}.pdf"
    orig.write_bytes(f"%PDF-1.4\n{stem}\n".encode("utf-8"))
    conv = library / ".librarian/conversions" / f"{stem}.md"
    conv_text = "\n\n".join(f"[page {idx}]\n{text}".rstrip() for idx, text in enumerate(pages, 1))
    conv.write_text(conv_text, encoding="utf-8")
    orig_sha = hashlib.sha256(orig.read_bytes()).hexdigest()
    conv_sha = hashlib.sha256(conv.read_bytes()).hexdigest()
    data["file_path"] = orig.as_posix()
    data["source_sha256"] = orig_sha
    data["page_count"] = len(pages)
    data["metadata"]["title"] = f"Title for {stem}"
    data["original"] = {"path": str(orig), "sha256": orig_sha, "authorship": "third_party"}
    data["conversion"] = {"path": conv.as_posix(), "sha256": conv_sha, "authorship": "generated"}
    data["sections"] = sections
    if coverage_extra:
        data["coverage"] = {**data["coverage"], **coverage_extra}
    artifact_path = derived / f"{stem}.nodes.json"
    artifact_path.write_text(json.dumps(data), encoding="utf-8")
    return artifact_path


def test_paper_import_receipt_distinguishes_known_empty_unknown_coverage_and_missing_extraction(artifact, tmp_path):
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
        assert res["status"] == "complete" and res["published"] is True
        assert res["content_coverage"]["basis"] == "extracted_content"
        assert res["document_id"] == "doc:1"
        assert res["cite_as"] == "papers/doc:1"
        assert res["source_identity"]["source_note_id"] == "Sources/Fixture Paper.md"
        assert res["source_identity"]["artifact_sha256"] == req["artifact_sha256"]
        assert res["counts"]["claims"] >= 1 and res["counts"]["concepts"] >= 1

        # Zero concepts with extracted claims (multi-page) remains complete.
        claims_only = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="claims_only",
            pages=["Page one text", "Page two text"],
            sections=[{
                "position": 0, "heading": "Body", "section_type": "body", "page_start": 1, "page_end": 2,
                "text": "Page one text\n\nPage two text", "word_count": 6,
                "claims": [{"text": "Claim without concept tags.", "claim_type": "finding"}], "concepts": [],
            }],
        )
        claims_only_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(claims_only),
            artifact_sha256=hashlib.sha256(claims_only.read_bytes()).hexdigest(),
        ))
        validate_receipt(claims_only_res["receipt"])
        assert claims_only_res["status"] == "complete" and claims_only_res["published"] is True
        assert claims_only_res["counts"]["concepts"] == 0 and claims_only_res["counts"]["claims"] == 1

        # Single-page note with extracted claim and 0 concepts remains complete.
        one_page_claim = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="one_page_claim",
            pages=["Single page finding."],
            sections=[{
                "position": 0, "heading": "Note", "section_type": "body", "page_start": 1, "page_end": 1,
                "text": "Single page finding.", "word_count": 3,
                "claims": [{"text": "Concise single-page claim.", "claim_type": "finding"}], "concepts": [],
            }],
        )
        one_page_claim_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(one_page_claim),
            artifact_sha256=hashlib.sha256(one_page_claim.read_bytes()).hexdigest(),
        ))
        validate_receipt(one_page_claim_res["receipt"])
        assert one_page_claim_res["status"] == "complete" and one_page_claim_res["published"] is True

        # Single-page readable input with confirmed reading_status="complete" and 0 claims/concepts is complete.
        one_page_read = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="one_page_read_ok",
            pages=["Cover sheet only."],
            sections=[{
                "position": 0, "heading": "Cover", "section_type": "body", "page_start": 1, "page_end": 1,
                "text": "Cover sheet only.", "word_count": 3, "claims": [], "concepts": [],
            }],
            coverage_extra={"reading_status": "complete"},
        )
        one_page_read_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(one_page_read),
            artifact_sha256=hashlib.sha256(one_page_read.read_bytes()).hexdigest(),
        ))
        validate_receipt(one_page_read_res["receipt"])
        assert one_page_read_res["status"] == "complete" and one_page_read_res["published"] is True

        # Case 1 (known-empty): verified empty/blank conversion (0 readable words) -> complete with empty_input=True.
        known_empty = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="known_empty",
            pages=[""],
            sections=[{
                "position": 0, "heading": "Blank", "section_type": "body", "page_start": 1, "page_end": 1,
                "text": "", "word_count": 0, "claims": [], "concepts": [],
            }],
            coverage_extra={"reading_status": "empty"},
        )
        known_empty_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(known_empty),
            artifact_sha256=hashlib.sha256(known_empty.read_bytes()).hexdigest(),
        ))
        validate_receipt(known_empty_res["receipt"])
        assert known_empty_res["status"] == "complete" and known_empty_res["published"] is True
        assert known_empty_res["content_coverage"]["basis"] == "known_empty"
        assert known_empty_res["content_coverage"]["empty_input"] is True
        assert known_empty_res["content_coverage"]["readable_words"] == 0

        unsupported_empty = copy.deepcopy(known_empty_res["receipt"])
        unsupported_empty["content_coverage"]["reading_status"] = "not_run"
        with pytest.raises(jsonschema.ValidationError):
            validate_receipt(unsupported_empty)

        for reading, basis in (("not_run", "missing_extraction"), ("partial", "missing_extraction"), (None, "coverage_unknown")):
            scan = _make_paper_artifact(
                data, tmp_path=tmp_path, derived=derived, library=library, stem=f"scan_{reading}",
                pages=[""] * 12, sections=[dict(json.loads(known_empty.read_text())["sections"][0], page_end=12, text="\n\n" * 11)], coverage_extra={"reading_status": reading},
            )
            result = publish(catalog, dict(library=str(library), graph_label="papers", artifact=str(scan),
                                           artifact_sha256=hashlib.sha256(scan.read_bytes()).hexdigest()))
            assert result["published"] and result["status"] == "partial"
            assert result["content_coverage"]["basis"] == basis

        # Case 2 (coverage unknown): 1-page readable text with 0 claims/concepts & no confirmed reading completion -> partial.
        cov_unknown = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="coverage_unknown",
            pages=["Single page text with no reading status."],
            sections=[{
                "position": 0, "heading": "Body", "section_type": "body", "page_start": 1, "page_end": 1,
                "text": "Single page text with no reading status.", "word_count": 7, "claims": [], "concepts": [],
            }],
        )
        cov_unknown_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(cov_unknown),
            artifact_sha256=hashlib.sha256(cov_unknown.read_bytes()).hexdigest(),
        ))
        validate_receipt(cov_unknown_res["receipt"])
        assert cov_unknown_res["status"] == "partial" and cov_unknown_res["published"] is True
        assert cov_unknown_res["content_coverage"]["basis"] == "coverage_unknown"
        assert any("COVERAGE_UNKNOWN" in r for r in cov_unknown_res["status_reasons"])

        # Case 3 (readable input with missing extraction): multi-page readable text with 0 claims/concepts -> partial.
        missing_ext = _make_paper_artifact(
            data, tmp_path=tmp_path, derived=derived, library=library, stem="missing_extraction",
            pages=["Page one text", "Page two text"],
            sections=[{
                "position": 0, "heading": "Body", "section_type": "body", "page_start": 1, "page_end": 2,
                "text": "Page one text\n\nPage two text", "word_count": 6, "claims": [], "concepts": [],
            }],
        )
        missing_ext_res = publish(catalog, dict(
            library=str(library), graph_label="papers", artifact=str(missing_ext),
            artifact_sha256=hashlib.sha256(missing_ext.read_bytes()).hexdigest(),
        ))
        validate_receipt(missing_ext_res["receipt"])
        assert missing_ext_res["status"] == "partial" and missing_ext_res["published"] is True
        assert missing_ext_res["content_coverage"]["basis"] == "missing_extraction"
        assert missing_ext_res["content_coverage"]["readable_words"] == 6
        assert any("MISSING_PAPER_EXTRACTION" in r for r in missing_ext_res["status_reasons"])
    finally:
        catalog.close()
