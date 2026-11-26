"""v1.2 build and import receipt contracts, helpers and validation (G1, G3)."""
from __future__ import annotations

from importlib import metadata
import json
import sys
from typing import Any

import jsonschema

from .model import EXTRACTOR_VERSION, digest
from .resources import resource_root

RECEIPT_VERSION = "1.2"
VALID_STATUSES = frozenset({"complete", "partial", "refused", "not_applicable"})
_SCHEMA_FILES = {
    "graph_building": "contracts/v1.2/graph-building.receipt.schema.json",
    "paper_import": "contracts/v1.2/paper-import.receipt.schema.json",
}
_VALIDATORS: dict[str, jsonschema.Draft202012Validator] = {}


def parser_version_info(previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return deterministic parser/extractor/grammar version metadata."""
    adapters: dict[str, str] = {}
    for pkg in ("tree-sitter", "tree-sitter-javascript", "tree-sitter-typescript"):
        try:
            adapters[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            continue
    core = {
        "extractor_version": EXTRACTOR_VERSION,
        "python_grammar": f"{sys.version_info.major}.{sys.version_info.minor}",
        "normalization_version": "py-ast-v1",
        "adapters": adapters,
    }
    info: dict[str, Any] = {**core, "version_id": digest(core)}
    if previous is not None:
        info["previous_parser_version"] = previous
    return info


def flatten_parse_failures(failures_by_repo: dict[str, list[dict[str, Any]]]) -> list[dict[str, str]]:
    """Flatten repo-keyed parse failure lists into sorted receipt records."""
    records: list[dict[str, str]] = []
    for repo_id in sorted(failures_by_repo):
        for item in failures_by_repo.get(repo_id) or ():
            records.append(
                {
                    "repo_id": str(repo_id),
                    "rel_path": str(item["rel_path"]),
                    "language": str(item["language"]),
                    "code": str(item["code"]),
                    "message": str(item["message"]),
                }
            )
    records.sort(key=lambda r: (r["repo_id"], r["rel_path"], r["code"], r["message"]))
    return records


def build_coverage(files_total: int, unparsed_files: list[dict[str, str]]) -> dict[str, Any]:
    """Compute parse coverage matching the unparsed file log."""
    failed_paths = {(r["repo_id"], r["rel_path"]) for r in unparsed_files}
    files_unparsed = len(failed_paths)
    files_parsed = max(0, files_total - files_unparsed)
    status = "partial" if unparsed_files else "complete"
    return {
        "status": status,
        "files_total": files_total,
        "files_parsed": files_parsed,
        "files_unparsed": files_unparsed,
        "empty_input": files_total == 0,
        "unparsed_files": list(unparsed_files),
    }


def compute_changed_entity_ids(
    store,
    prior_snapshot_id: str | None,
    new_snapshot_id: str,
) -> dict[str, Any]:
    """Compare non-workspace entities across two snapshots in a SnapshotStore."""
    if prior_snapshot_id is not None and prior_snapshot_id == new_snapshot_id:
        return {
            "basis": "snapshot_reused",
            "previous_snapshot_id": prior_snapshot_id,
            "added": [],
            "changed": [],
            "deleted": [],
        }

    def snapshot_entities(sid: str | None) -> dict[str, tuple]:
        if sid is None:
            return {}
        rows = store.connection.execute(
            "SELECT entity_id, qualified_name, kind, rel_path, start_line, end_line, ast_body_hash, wl_3hop_hash "
            "FROM entities WHERE snapshot_id=? AND repo_id<>'@workspace'",
            (sid,),
        ).fetchall()
        return {row[0]: tuple(row[1:]) for row in rows}

    old_map = snapshot_entities(prior_snapshot_id)
    new_map = snapshot_entities(new_snapshot_id)
    old_ids = set(old_map)
    new_ids = set(new_map)
    added = sorted(new_ids - old_ids)
    deleted = sorted(old_ids - new_ids)
    changed = sorted(eid for eid in (old_ids & new_ids) if new_map[eid] != old_map[eid])
    return {
        "basis": "initial_snapshot" if prior_snapshot_id is None else "snapshot_entity_diff_v1",
        "previous_snapshot_id": prior_snapshot_id,
        "added": added,
        "changed": changed,
        "deleted": deleted,
    }


def build_graph_receipt(
    *,
    status: str,
    graph_id: str | None,
    label: str | None,
    snapshot_id: str | None,
    parser_version: dict[str, Any],
    coverage: dict[str, Any],
    changed_entity_ids: dict[str, Any],
    counts: dict[str, int],
    written: bool,
    refusal_code: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a schema-conformant v1.2 graph-building receipt."""
    return {
        "receipt_version": RECEIPT_VERSION,
        "receipt_kind": "graph_building",
        "status": status,
        "graph_id": graph_id,
        "label": label,
        "snapshot_id": snapshot_id,
        "parser_version": parser_version,
        "coverage": coverage,
        "changed_entity_ids": changed_entity_ids,
        "counts": counts,
        "written": written,
        "refusal_code": refusal_code,
        "reason": reason,
    }


def classify_paper_coverage(
    *,
    page_count: int | None,
    readable_words: int,
    claims_count: int,
    concepts_count: int,
    reading_status: str | None = None,
) -> tuple[str, dict[str, Any], list[str]]:
    """Classify published paper content coverage into honest status, coverage object, and reasons."""
    valid_reading = {"complete", "partial", "empty", "not_run", "unknown"}
    norm_reading = (
        None
        if reading_status is None
        else (reading_status if reading_status in valid_reading else "unknown")
    )
    page_count_known = isinstance(page_count, int) and page_count >= 1
    words = max(0, int(readable_words))

    def cov(basis: str, *, empty_input: bool = False) -> dict[str, Any]:
        return {
            "basis": basis,
            "page_count_known": page_count_known,
            "readable_words": words,
            "empty_input": empty_input,
            "reading_status": norm_reading,
        }

    if not page_count_known:
        return (
            "partial",
            cov("coverage_unknown"),
            ["COVERAGE_UNKNOWN: page count is unknown; cannot confirm full paper content coverage"],
        )
    if norm_reading == "unknown":
        return (
            "partial",
            cov("coverage_unknown"),
            ["COVERAGE_UNKNOWN: producer reported unknown reading/extraction coverage"],
        )
    if norm_reading in ("partial", "not_run"):
        return (
            "partial",
            cov("missing_extraction"),
            [f"MISSING_PAPER_EXTRACTION: readable paper ({words} words) published with reading_status={norm_reading!r}"],
        )
    if words == 0 and claims_count == 0 and concepts_count == 0:
        if norm_reading != "empty":
            return ("partial", cov("coverage_unknown"), ["COVERAGE_UNKNOWN: no explicit empty reading"])
        return ("complete", cov("known_empty", empty_input=True), [])
    if claims_count > 0 or concepts_count > 0:
        return ("complete", cov("extracted_content"), [])
    if page_count >= 2:
        return (
            "partial",
            cov("missing_extraction"),
            [f"MISSING_PAPER_EXTRACTION: readable {page_count}-page paper ({words} words) published with 0 claims and 0 concepts"],
        )
    if page_count == 1 and norm_reading == "complete":
        return ("complete", cov("extracted_content"), [])
    return (
        "partial",
        cov("coverage_unknown"),
        [f"COVERAGE_UNKNOWN: readable 1-page input ({words} words) published with 0 claims, 0 concepts, and no confirmed reading completion"],
    )


def build_paper_receipt(
    *,
    status: str,
    published: bool,
    graph_id: str | None,
    graph_label: str | None,
    document_id: str | None,
    cite_as: str | None,
    source_identity: dict[str, Any],
    counts: dict[str, Any],
    content_coverage: dict[str, Any],
    paper_database: str | None,
    previous_paper_database: str | None,
    status_reasons: list[str] | None = None,
    refusal_code: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a schema-conformant v1.2 paper-import receipt."""
    return {
        "receipt_version": RECEIPT_VERSION,
        "receipt_kind": "paper_import",
        "status": status,
        "published": published,
        "graph_id": graph_id,
        "graph_label": graph_label,
        "document_id": document_id,
        "cite_as": cite_as,
        "source_identity": source_identity,
        "counts": counts,
        "content_coverage": content_coverage,
        "paper_database": paper_database,
        "previous_paper_database": previous_paper_database,
        "status_reasons": list(status_reasons or []),
        "refusal_code": refusal_code,
        "reason": reason,
    }


def build_refusal_receipt(
    receipt_kind: str,
    refusal_code: str,
    reason: str,
    *,
    graph_id: str | None = None,
    label: str | None = None,
    source_identity: dict[str, Any] | None = None,
    previous_paper_database: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid refused receipt with zero writes."""
    if receipt_kind == "graph_building":
        return build_graph_receipt(
            status="refused",
            graph_id=graph_id,
            label=label,
            snapshot_id=None,
            parser_version=parser_version_info(),
            coverage={
                "status": "refused",
                "files_total": 0,
                "files_parsed": 0,
                "files_unparsed": 0,
                "empty_input": False,
                "unparsed_files": [],
            },
            changed_entity_ids={
                "basis": "none_refused",
                "previous_snapshot_id": None,
                "added": [],
                "changed": [],
                "deleted": [],
            },
            counts={
                "entities": 0,
                "relationships": 0,
                "evidence": 0,
                "documentary_incidences": 0,
                "files_total": 0,
                "files_parsed": 0,
                "files_unparsed": 0,
            },
            written=False,
            refusal_code=refusal_code,
            reason=reason,
        )
    if receipt_kind == "paper_import":
        return build_paper_receipt(
            status="refused",
            published=False,
            graph_id=graph_id,
            graph_label=label,
            document_id=None,
            cite_as=None,
            source_identity=source_identity or {
                "file_path": None,
                "original_path": None,
                "source_sha256": None,
                "artifact_sha256": None,
                "authorship": None,
                "source_note_id": None,
            },
            counts={
                "documents_total": 0,
                "sections": 0,
                "claims": 0,
                "concepts": 0,
                "defines_concepts": 0,
                "mentions_concepts": 0,
                "page_count": None,
            },
            content_coverage={
                "basis": "refused",
                "page_count_known": False,
                "readable_words": 0,
                "empty_input": False,
                "reading_status": None,
            },
            paper_database=None,
            previous_paper_database=previous_paper_database,
            status_reasons=[f"{refusal_code}: {reason}"],
            refusal_code=refusal_code,
            reason=reason,
        )
    raise ValueError(f"Unknown receipt_kind: {receipt_kind!r}")


def build_not_applicable_receipt(
    receipt_kind: str,
    reason: str,
    *,
    graph_id: str | None = None,
    label: str | None = None,
    source_identity: dict[str, Any] | None = None,
    previous_paper_database: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid not_applicable receipt when nothing applies."""
    if receipt_kind == "graph_building":
        return build_graph_receipt(
            status="not_applicable",
            graph_id=graph_id,
            label=label,
            snapshot_id=None,
            parser_version=parser_version_info(),
            coverage={
                "status": "not_applicable",
                "files_total": 0,
                "files_parsed": 0,
                "files_unparsed": 0,
                "empty_input": False,
                "unparsed_files": [],
            },
            changed_entity_ids={
                "basis": "not_applicable",
                "previous_snapshot_id": None,
                "added": [],
                "changed": [],
                "deleted": [],
            },
            counts={
                "entities": 0,
                "relationships": 0,
                "evidence": 0,
                "documentary_incidences": 0,
                "files_total": 0,
                "files_parsed": 0,
                "files_unparsed": 0,
            },
            written=False,
            refusal_code=None,
            reason=reason,
        )
    if receipt_kind == "paper_import":
        return build_paper_receipt(
            status="not_applicable",
            published=False,
            graph_id=graph_id,
            graph_label=label,
            document_id=None,
            cite_as=None,
            source_identity=source_identity or {
                "file_path": None,
                "original_path": None,
                "source_sha256": None,
                "artifact_sha256": None,
                "authorship": None,
                "source_note_id": None,
            },
            counts={
                "documents_total": 0,
                "sections": 0,
                "claims": 0,
                "concepts": 0,
                "defines_concepts": 0,
                "mentions_concepts": 0,
                "page_count": None,
            },
            content_coverage={
                "basis": "not_applicable",
                "page_count_known": False,
                "readable_words": 0,
                "empty_input": False,
                "reading_status": None,
            },
            paper_database=None,
            previous_paper_database=previous_paper_database,
            status_reasons=[reason],
            refusal_code=None,
            reason=reason,
        )
    raise ValueError(f"Unknown receipt_kind: {receipt_kind!r}")


def load_receipt_schema(receipt_kind: str) -> dict[str, Any]:
    """Load a v1.2 receipt JSON Schema from bundled contracts."""
    rel = _SCHEMA_FILES.get(receipt_kind)
    if rel is None:
        raise ValueError(f"Unknown receipt_kind: {receipt_kind!r}")
    return json.loads((resource_root() / rel).read_text(encoding="utf-8"))


def validate_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Validate a receipt against its v1.2 JSON Schema and return it."""
    if not isinstance(receipt, dict):
        raise jsonschema.ValidationError("Receipt must be a JSON object")
    kind = receipt.get("receipt_kind")
    if kind not in _SCHEMA_FILES:
        raise jsonschema.ValidationError(f"Unsupported receipt_kind: {kind!r}")
    validator = _VALIDATORS.get(kind)
    if validator is None:
        schema = load_receipt_schema(kind)
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        _VALIDATORS[kind] = validator
    validator.validate(receipt)
    return receipt
