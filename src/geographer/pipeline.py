"""Stage-gated, immutable ingestion orchestration."""
from __future__ import annotations

import json
import sys
import time

from .extract import PythonExtractor
from .model import EXTRACTOR_VERSION, digest
from .receipts import build_coverage, flatten_parse_failures, parser_version_info
from .source import Repository
from .store import SnapshotStore


def ingest(store: SnapshotStore, repositories: list[Repository], *, snapshot_id: str | None = None,
           publish: bool = True, stage: int = 1, previous_snapshot_id: str | None = None, semantic: dict | None = None,
           reuse_complete: bool = False, previous_parser_version: dict | None = None, atomic: bool = False) -> dict:
    if stage not in (1,2,3):
        raise ValueError("Only Stage 1, Stage 2 or Stage 3 pipelines are available")
    if not repositories or len({r.repo_id for r in repositories})!=len(repositories):raise ValueError('Unique repository namespaces required')
    started = time.perf_counter()
    from .incremental import build_digest,normalizer_build_digest
    parser_ver = parser_version_info()
    config = {"stage": stage, "runtime": sys.version, "grammar": f"{sys.version_info.major}.{sys.version_info.minor}",
              "parser_version": parser_ver,
              "implementation_digest":build_digest(),"normalizer_build_digest":normalizer_build_digest(),
              "extractor_version": EXTRACTOR_VERSION, "normalization_version": "py-ast-v1",
              "source_roots": {r.repo_id: list(r.source_roots) for r in repositories},
              "repository_isolation":{r.repo_id:{"resolution_group":r.resolution_group,"include_globs":list(r.include_globs),"exclude_globs":list(r.exclude_globs)} for r in repositories},
              "default_filter": {"families": ["static"], "statuses": ["exact"], "include_tests": False,
                                 "include_generated": False, "include_vendor": False, "include_external": True},
              "resource_limits": {"max_file_bytes": 4194304},
              "schema_digest": digest(store.connection.execute("SELECT sql FROM sqlite_master WHERE name='entities'").fetchone()[0])}
    normal_forms={};incremental=None
    if previous_snapshot_id:
        from .incremental import previous_normal_forms
        normal_forms, incremental = previous_normal_forms(
            store, previous_snapshot_id, repositories, previous_parser_version=previous_parser_version
        )
    files_total = sum(len(r.files) for r in repositories)
    if reuse_complete:
        existing_sid, manifest_digest = store.snapshot_identity(repositories, config, snapshot_id)
        found = store.connection.execute("SELECT 1 FROM snapshot_sets WHERE snapshot_id=? AND manifest_digest=? AND status='complete'",
                                         (existing_sid, manifest_digest)).fetchone()
        if found:
            counts = {table: store.connection.execute(f"SELECT count(*) FROM {table} WHERE snapshot_id=?", (existing_sid,)).fetchone()[0]
                      for table in ("entities", "relationships", "evidence", "documentary_incidences")}
            parse_failures = {
                r["repo_id"]: json.loads(r["parse_failures_json"])
                for r in store.connection.execute(
                    "SELECT repo_id, parse_failures_json FROM snapshots WHERE snapshot_id=? AND repo_id<>'@workspace'",
                    (existing_sid,),
                )
            }
            unparsed = flatten_parse_failures(parse_failures)
            coverage = build_coverage(files_total, unparsed)
            reused_status = "partial" if unparsed else "complete"
            receipt_row = store.connection.execute(
                "SELECT result_json FROM analysis_results WHERE snapshot_id=? AND analysis_id='build:receipt-v1'",
                (existing_sid,),
            ).fetchone()
            if receipt_row:
                stored_receipt = json.loads(receipt_row[0])
                parser_ver = stored_receipt.get("parser_version", parser_ver)
                coverage = stored_receipt.get("coverage", coverage)
                reused_status = stored_receipt.get("status", reused_status)
            return dict(
                snapshot_id=existing_sid,
                status=reused_status,
                reused=True,
                stage=stage,
                parser_version=parser_ver,
                coverage=coverage,
                counts={
                    **counts,
                    "files_total": coverage["files_total"],
                    "files_parsed": coverage["files_parsed"],
                    "files_unparsed": coverage["files_unparsed"],
                },
                parse_failures=parse_failures,
                repositories=[dict(repo_id=r.repo_id, digest=r.content_digest) for r in repositories],
            )
    def _write_snapshot():
        sid = store.begin(repositories, config, snapshot_id)
        extractor = PythonExtractor(repositories, normal_forms=normal_forms)
        graph = extractor.extract()
        if stage >= 2:
            from .analysis import prepare_analysis
            prepare_analysis(graph)
        else:
            from .fingerprints import complete_fingerprints
            complete_fingerprints(graph)
        if stage >= 3:
            from .analysis import DEFAULT_FILTER
            from .contraction import contract_helpers
            membership, groups, certificate = contract_helpers(graph, sid)
            for eid, cluster in membership.items():
                graph.entities[eid].qi_cluster_id = cluster
            graph.analyses['qi:' + digest(DEFAULT_FILTER, 2)] = dict(
                algorithm_version='helper_tree_balls_v1',
                scope={'filter': DEFAULT_FILTER, 'max_diameter': 2},
                result={'membership': membership, 'groups': {r: sorted(m) for r, m in groups.items()}, 'certificate': certificate},
            )
        if incremental:
            incremental['reused_normal_forms'] = extractor.normal_reuse
            graph.analyses['incremental:' + digest(previous_snapshot_id)] = dict(
                algorithm_version='conservative-rebuild-v1',
                scope={'previous_snapshot_id': previous_snapshot_id},
                result=incremental,
            )
        unparsed = flatten_parse_failures(extractor.failures)
        coverage = build_coverage(files_total, unparsed)
        build_status = ("partial" if unparsed else "complete") if publish else "building"
        graph.analyses["build:receipt-v1"] = dict(
            algorithm_version="build-receipt-v1",
            scope={"snapshot_id": sid},
            result={"status": build_status, "parser_version": parser_ver, "coverage": coverage},
        )
        store.write_graph(sid, graph, extractor.failures)
        if stage >= 2:
            from .analysis import materialize_view
            for grouping in ({"mode": "atomic"}, {"mode": "kind", "kind": "file"}, {"mode": "kind", "kind": "repository"}):
                materialize_view(store, sid, graph, grouping)
        semantic_report = None
        if semantic is not None:
            from .semantic import SemanticCache
            semantic_report = SemanticCache.build(semantic['cache'], graph, sid, semantic['encoder'])
        if publish:
            store.publish(sid)
        return sid, extractor, coverage, build_status, semantic_report

    if atomic:
        with store.atomic_transaction():
            sid, extractor, coverage, build_status, semantic_report = _write_snapshot()
    else:
        sid, extractor, coverage, build_status, semantic_report = _write_snapshot()
    counts = {table: store.connection.execute(f"SELECT count(*) FROM {table} WHERE snapshot_id=?", (sid,)).fetchone()[0]
              for table in ("entities", "relationships", "evidence", "documentary_incidences")}
    counts.update(
        files_total=coverage["files_total"],
        files_parsed=coverage["files_parsed"],
        files_unparsed=coverage["files_unparsed"],
    )
    statuses = dict(store.connection.execute("SELECT resolution_status,count(*) FROM relationships WHERE snapshot_id=? GROUP BY resolution_status", (sid,)))
    return {"snapshot_id": sid, "stage": stage, "status": build_status,
            **({'semantic':semantic_report} if semantic_report is not None else {}),
            "parser_version": parser_ver, "coverage": coverage,
            "counts": counts, "relationship_statuses": statuses, "parse_failures": extractor.failures,
            "elapsed_seconds": round(time.perf_counter() - started, 4), "incremental": incremental,
            "repositories": [{"repo_id": r.repo_id, "revision": r.revision, "digest": r.content_digest} for r in repositories]}
