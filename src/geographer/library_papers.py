"""Publish native verified conversions into a single active paper database with snapshot history."""
from __future__ import annotations

from . import __version__
import contextlib
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import uuid
from fnmatch import fnmatchcase

from .locks import catalog_write_lock
from .model import digest
from .receipts import build_paper_receipt, classify_paper_coverage, validate_receipt
from .source import EXCLUDED, credential_path, generated_path

DISK_RESERVE_BYTES = 5 * 1024**3
ACTIVE_PAPER_FILENAME = 'papers.sqlite'

PAPER_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS paper_snapshots (
  publication_version INTEGER PRIMARY KEY,
  snapshot_id         TEXT NOT NULL UNIQUE,
  corpus_revision     TEXT NOT NULL,
  doc_id              INTEGER NOT NULL,
  file_path           TEXT NOT NULL,
  artifact_sha256     TEXT NOT NULL,
  published_at        TEXT NOT NULL,
  ticket_id           TEXT,
  counts_json         TEXT NOT NULL CHECK(json_valid(counts_json))
);
CREATE TABLE IF NOT EXISTS paper_doc_versions (
  doc_version_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id                INTEGER NOT NULL,
  file_path             TEXT NOT NULL,
  introduced_at_version INTEGER NOT NULL,
  superseded_at_version INTEGER,
  payload_json          TEXT NOT NULL CHECK(json_valid(payload_json))
);
CREATE INDEX IF NOT EXISTS idx_paper_doc_versions_active
  ON paper_doc_versions(file_path, superseded_at_version);
CREATE INDEX IF NOT EXISTS idx_paper_doc_versions_range
  ON paper_doc_versions(introduced_at_version, superseded_at_version, doc_id);
"""


def _cleanup_candidate(database: Path) -> None:
    for suffix in ('', '-wal', '-shm'):
        target = database.with_name(database.name + suffix)
        if target.exists():
            target.unlink(missing_ok=True)


def _db_peak_size(path_str: str | None) -> int:
    if not path_str:
        return 0
    base = Path(path_str)
    total = 0
    for suffix in ('', '-wal', '-shm'):
        target = base.with_name(base.name + suffix)
        if target.is_file():
            total += target.stat().st_size
    return total


def _exec_ddl(conn: sqlite3.Connection, ddl: str) -> None:
    from pipeline.corpus import _statements
    for stmt in _statements(ddl):
        conn.execute(stmt)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None


def _max_paper_version(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, 'paper_snapshots'):
        return 0
    row = conn.execute("SELECT COALESCE(MAX(publication_version), 0) FROM paper_snapshots").fetchone()
    return int(row[0]) if row else 0


def _extract_doc_payload(conn: sqlite3.Connection, doc_id: int) -> dict:
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        doc = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        if doc is None:
            raise ValueError(f'Missing document id={doc_id} during snapshot capture')
        manifest = None
        if _table_exists(conn, 'import_manifests'):
            m = conn.execute("SELECT * FROM import_manifests WHERE doc_id=?", (doc_id,)).fetchone()
            if m is not None:
                manifest = dict(m)
        sections = [dict(r) for r in conn.execute("SELECT * FROM sections WHERE doc_id=? ORDER BY id", (doc_id,)).fetchall()]
        sec_ids = [s['id'] for s in sections]
        sec_prov = []
        claims = []
        sec_concepts = []
        if sec_ids:
            slots = ','.join('?' for _ in sec_ids)
            if _table_exists(conn, 'section_provenance'):
                sec_prov = [
                    dict(r) for r in conn.execute(
                        f"SELECT * FROM section_provenance WHERE section_id IN ({slots}) ORDER BY section_id",
                        sec_ids,
                    ).fetchall()
                ]
            claims = [
                dict(r) for r in conn.execute(
                    f"SELECT * FROM claims WHERE section_id IN ({slots}) ORDER BY id",
                    sec_ids,
                ).fetchall()
            ]
            sec_concepts = [
                dict(r) for r in conn.execute(
                    f"SELECT * FROM section_concepts WHERE section_id IN ({slots}) ORDER BY section_id, concept_id",
                    sec_ids,
                ).fetchall()
            ]
        doc_concepts = [
            dict(r) for r in conn.execute(
                "SELECT * FROM doc_concepts WHERE doc_id=? ORDER BY concept_id, edge_type",
                (doc_id,),
            ).fetchall()
        ]
        cids = sorted({r['concept_id'] for r in doc_concepts} | {r['concept_id'] for r in sec_concepts})
        concepts_ref = []
        defined_concepts = []
        if cids:
            cslots = ','.join('?' for _ in cids)
            for c in conn.execute(
                f"SELECT id, canonical_name, aliases, definition, concept_type, def_doc_id FROM concepts WHERE id IN ({cslots}) ORDER BY id",
                cids,
            ).fetchall():
                concepts_ref.append({
                    'id': c['id'],
                    'canonical_name': c['canonical_name'],
                    'aliases': c['aliases'],
                    'concept_type': c['concept_type'],
                })
                if c['def_doc_id'] == doc_id and c['definition'] is not None:
                    defined_concepts.append({'id': c['id'], 'definition': c['definition'], 'def_doc_id': doc_id})
        return {
            'document': dict(doc),
            'import_manifest': manifest,
            'sections': sections,
            'section_provenance': sec_prov,
            'claims': claims,
            'doc_concepts': doc_concepts,
            'section_concepts': sec_concepts,
            'concepts_referenced': concepts_ref,
            'defined_concepts': defined_concepts,
        }
    finally:
        conn.row_factory = prev_factory


def _apply_payloads_to_conn(conn: sqlite3.Connection, payloads: list[dict]) -> None:
    """Restore a consistent set of document payloads into ``conn`` in two FK-safe passes."""
    for p in payloads:
        d = p['document']
        conn.execute(
            "INSERT OR REPLACE INTO documents(id,file_path,doi,title,authors,year,venue,abstract_summary,page_count) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                d['id'], d['file_path'], d['doi'], d['title'], d['authors'],
                d['year'], d['venue'], d['abstract_summary'], d['page_count'],
            ),
        )
        m = p.get('import_manifest')
        if m is not None and _table_exists(conn, 'import_manifests'):
            conn.execute(
                "INSERT OR REPLACE INTO import_manifests(doc_id,artifact_sha256,source_sha256,source_kind,producer,coverage_json) "
                "VALUES(?,?,?,?,?,?)",
                (m['doc_id'], m['artifact_sha256'], m['source_sha256'], m['source_kind'], m['producer'], m['coverage_json']),
            )
        for s in p.get('sections', ()):
            conn.execute(
                "INSERT OR REPLACE INTO sections(id,doc_id,heading,section_type,position,text,word_count) "
                "VALUES(?,?,?,?,?,?,?)",
                (s['id'], s['doc_id'], s['heading'], s['section_type'], s['position'], s['text'], s['word_count']),
            )
        if _table_exists(conn, 'section_provenance'):
            for sp in p.get('section_provenance', ()):
                conn.execute(
                    "INSERT OR REPLACE INTO section_provenance(section_id,page_start,page_end,coordinate_space,claim_basis) "
                    "VALUES(?,?,?,?,?)",
                    (sp['section_id'], sp['page_start'], sp['page_end'], sp['coordinate_space'], sp['claim_basis']),
                )
        for cl in p.get('claims', ()):
            conn.execute(
                "INSERT OR REPLACE INTO claims(id,section_id,text,claim_type) VALUES(?,?,?,?)",
                (cl['id'], cl['section_id'], cl['text'], cl['claim_type']),
            )
        for cr in p.get('concepts_referenced', ()):
            conn.execute(
                "INSERT OR IGNORE INTO concepts(id,canonical_name,aliases,definition,concept_type,def_doc_id) "
                "VALUES(?,?,?,NULL,?,NULL)",
                (cr['id'], cr['canonical_name'], cr['aliases'], cr['concept_type']),
            )
    for p in payloads:
        for dc in p.get('defined_concepts', ()):
            conn.execute(
                "UPDATE concepts SET definition=?, def_doc_id=? WHERE id=?",
                (dc['definition'], dc['def_doc_id'], dc['id']),
            )
        for edge in p.get('doc_concepts', ()):
            conn.execute(
                "INSERT OR IGNORE INTO doc_concepts(doc_id,concept_id,edge_type) VALUES(?,?,?)",
                (edge['doc_id'], edge['concept_id'], edge['edge_type']),
            )
        for sc in p.get('section_concepts', ()):
            conn.execute(
                "INSERT OR IGNORE INTO section_concepts(section_id,concept_id) VALUES(?,?)",
                (sc['section_id'], sc['concept_id']),
            )


def _backfill_legacy_doc_versions(conn: sqlite3.Connection, *, graph_id: str, version: int = 0) -> None:
    """Capture baseline version-0 snapshots for any legacy docs seeded before G5 history tracking."""
    docs = conn.execute("SELECT id, file_path FROM documents ORDER BY id").fetchall()
    if not docs:
        return
    captured = 0
    for doc_id, file_path in docs:
        exists = conn.execute(
            "SELECT 1 FROM paper_doc_versions WHERE doc_id=? AND superseded_at_version IS NULL",
            (doc_id,),
        ).fetchone()
        if exists:
            continue
        payload = _extract_doc_payload(conn, doc_id)
        conn.execute(
            "INSERT INTO paper_doc_versions(doc_id,file_path,introduced_at_version,superseded_at_version,payload_json) "
            "VALUES(?,?,?,?,?)",
            (doc_id, file_path, version, None, json.dumps(payload, sort_keys=True, ensure_ascii=False)),
        )
        captured += 1
    if captured and not conn.execute("SELECT 1 FROM paper_snapshots WHERE publication_version=?", (version,)).fetchone():
        rev_row = conn.execute("SELECT value FROM corpus_metadata WHERE key='revision'").fetchone() if _table_exists(conn, 'corpus_metadata') else None
        rev = rev_row[0] if rev_row else 'legacy'
        snap_id = 'paper-snap:' + digest(graph_id, version, rev, 'legacy-seed')[:24]
        conn.execute(
            "INSERT INTO paper_snapshots(publication_version,snapshot_id,corpus_revision,doc_id,file_path,artifact_sha256,published_at,ticket_id,counts_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                version,
                snap_id,
                rev,
                docs[-1][0],
                docs[-1][1],
                '0' * 64,
                datetime.now(timezone.utc).isoformat(),
                None,
                json.dumps({'documents_total': len(docs), 'legacy_seed': True}),
            ),
        )


def rollback_paper_db_to_version(db_path: str | Path, target_version: int) -> bool:
    """Roll back ``db_path`` cleanly to ``target_version`` (used for crash recovery & failed commits)."""
    path = Path(db_path).resolve()
    if not path.is_file():
        return False
    from pipeline.corpus import refresh
    reverted = False
    with contextlib.closing(sqlite3.connect(path, timeout=5)) as conn:
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('PRAGMA foreign_keys=ON')
        if not _table_exists(conn, 'paper_snapshots'):
            return False
        max_ver = _max_paper_version(conn)
        if max_ver <= target_version:
            return False
        conn.execute('BEGIN IMMEDIATE')
        try:
            for derived_table in (
                'document_members',
                'document_quality',
                'claim_quality',
                'section_quality',
                'concept_members',
                'read_doc_concepts',
                'read_documents',
                'read_concept_relations',
                'read_concepts',
                'read_claims',
            ):
                if _table_exists(conn, derived_table):
                    conn.execute(f"DELETE FROM {derived_table}")

            future_docs = [
                r[0] for r in conn.execute(
                    "SELECT DISTINCT doc_id FROM paper_doc_versions WHERE introduced_at_version > ?",
                    (target_version,),
                ).fetchall()
            ]
            for did in future_docs:
                conn.execute("UPDATE concepts SET definition=NULL, def_doc_id=NULL WHERE def_doc_id=?", (did,))
                conn.execute("DELETE FROM documents WHERE id=?", (did,))

            superseded_rows = conn.execute(
                "SELECT doc_id, payload_json FROM paper_doc_versions "
                "WHERE introduced_at_version <= ? AND superseded_at_version > ? "
                "ORDER BY introduced_at_version ASC, doc_id ASC",
                (target_version, target_version),
            ).fetchall()
            for did, _ in superseded_rows:
                conn.execute("UPDATE concepts SET definition=NULL, def_doc_id=NULL WHERE def_doc_id=?", (did,))
                conn.execute("DELETE FROM documents WHERE id=?", (did,))

            payloads = [json.loads(r[1]) for r in superseded_rows]
            if payloads:
                _apply_payloads_to_conn(conn, payloads)

            conn.execute("DELETE FROM paper_doc_versions WHERE introduced_at_version > ?", (target_version,))
            conn.execute(
                "UPDATE paper_doc_versions SET superseded_at_version=NULL WHERE superseded_at_version > ?",
                (target_version,),
            )
            conn.execute("DELETE FROM paper_snapshots WHERE publication_version > ?", (target_version,))
            conn.execute(
                "DELETE FROM concepts WHERE NOT EXISTS(SELECT 1 FROM doc_concepts dc WHERE dc.concept_id=concepts.id) "
                "AND NOT EXISTS(SELECT 1 FROM section_concepts sc WHERE sc.concept_id=concepts.id)"
            )
            refresh(conn)
            conn.commit()
            reverted = True
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return reverted


def _materialize_paper_snapshot(db_path: Path, target_version: int) -> sqlite3.Connection:
    """Reconstruct an exact historical paper snapshot at ``target_version`` in memory."""
    from pipeline.corpus import refresh
    from pipeline.stage3_build_db import DDL
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as src:
        src.row_factory = sqlite3.Row
        snap = src.execute(
            "SELECT corpus_revision FROM paper_snapshots WHERE publication_version=?",
            (target_version,),
        ).fetchone()
        if snap is None:
            raise ValueError(f'PAPER_SNAPSHOT_NOT_FOUND: publication_version={target_version}')
        expected_revision = snap['corpus_revision']
        rows = src.execute(
            "SELECT payload_json FROM paper_doc_versions "
            "WHERE introduced_at_version <= ? AND (superseded_at_version IS NULL OR ? < superseded_at_version) "
            "ORDER BY introduced_at_version ASC, doc_id ASC",
            (target_version, target_version),
        ).fetchall()
        payloads = [json.loads(r['payload_json']) for r in rows]
        revs_up_to = {
            r[0] for r in src.execute(
                "SELECT corpus_revision FROM paper_snapshots WHERE publication_version <= ?",
                (target_version,),
            ).fetchall()
        }
        annotations = []
        if _table_exists(src, 'annotations'):
            annotations = [
                dict(r) for r in src.execute("SELECT * FROM annotations ORDER BY id").fetchall()
                if r['corpus_revision'] in revs_up_to
            ]

    mem = sqlite3.connect(':memory:')
    mem.row_factory = sqlite3.Row
    try:
        mem.executescript(DDL)
        _exec_ddl(mem, 'PRAGMA foreign_keys=ON;')
        _apply_payloads_to_conn(mem, payloads)
        refresh(mem)
        if annotations and _table_exists(mem, 'annotations'):
            for a in annotations:
                mem.execute(
                    "INSERT OR IGNORE INTO annotations(id,created_at,kind,text,source_refs_json,corpus_revision,author,review_status,digest) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        a['id'], a['created_at'], a['kind'], a['text'], a['source_refs_json'],
                        a['corpus_revision'], a['author'], a['review_status'], a['digest'],
                    ),
                )
        mem.commit()
        rev_row = mem.execute("SELECT value FROM corpus_metadata WHERE key='revision'").fetchone()
        actual_revision = rev_row[0] if rev_row else None
        if actual_revision != expected_revision:
            raise ValueError(
                f'PAPER_SNAPSHOT_REVISION_MISMATCH: expected {expected_revision}, got {actual_revision}'
            )
        return mem
    except BaseException:
        mem.close()
        raise


def _resolve_target_paper_version(
    catalog,
    graph_id: str,
    paper_db: Path,
    *,
    snapshot_id: str | None = None,
    publication_version: int | None = None,
) -> tuple[int | None, int]:
    """Return ``(target_version, active_db_version)`` for a paper DB query."""
    head = catalog.paper_head(graph_id) if hasattr(catalog, 'paper_head') else None
    head_ver = int(head['publication_version']) if head else None

    with contextlib.closing(sqlite3.connect(paper_db.resolve().as_uri() + '?mode=ro', uri=True)) as con:
        has_snaps = _table_exists(con, 'paper_snapshots')
        db_max_ver = _max_paper_version(con) if has_snaps else 0
        if snapshot_id is None and publication_version is None:
            if head_ver is None:
                return None, db_max_ver
            if db_max_ver > head_ver:
                return head_ver, db_max_ver
            return None, db_max_ver

        if not has_snaps:
            raise ValueError('PAPER_SNAPSHOT_NOT_FOUND: legacy paper database has no snapshot history')
        if publication_version is not None:
            row = con.execute(
                "SELECT publication_version FROM paper_snapshots WHERE publication_version=?",
                (int(publication_version),),
            ).fetchone()
            if row is None:
                raise ValueError(f'PAPER_SNAPSHOT_NOT_FOUND: version {publication_version}')
            target_ver = int(row[0])
            if snapshot_id is not None:
                srow = con.execute(
                    "SELECT snapshot_id FROM paper_snapshots WHERE publication_version=?",
                    (target_ver,),
                ).fetchone()
                if srow is None or srow[0] != snapshot_id:
                    raise ValueError('PAPER_SNAPSHOT_NOT_FOUND: snapshot_id does not match publication_version')
            return target_ver, db_max_ver

        row = con.execute(
            "SELECT publication_version FROM paper_snapshots WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f'PAPER_SNAPSHOT_NOT_FOUND: {snapshot_id}')
        return int(row[0]), db_max_ver


@contextlib.contextmanager
def open_paper_snapshot(
    catalog,
    graph_id: str,
    *,
    snapshot_id: str | None = None,
    publication_version: int | None = None,
):
    """Open a read-only SQLite connection to the current or pinned historical paper snapshot."""
    graph = catalog.graph(graph_id)
    if not graph['paper_database']:
        raise ValueError('This graph has no attached paper corpus')
    paper_db = Path(graph['paper_database']).resolve()
    if not paper_db.is_file():
        raise FileNotFoundError(f'Paper corpus database not found: {paper_db}')
    target_ver, db_max_ver = _resolve_target_paper_version(
        catalog,
        graph_id,
        paper_db,
        snapshot_id=snapshot_id,
        publication_version=publication_version,
    )
    if target_ver is None or target_ver == db_max_ver:
        conn = sqlite3.connect(paper_db.as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
    else:
        conn = _materialize_paper_snapshot(paper_db, target_ver)
    try:
        yield conn
    finally:
        conn.close()


def query_paper_snapshot(
    catalog,
    graph_id: str,
    operation: str,
    request: dict,
    *,
    snapshot_id: str | None = None,
    publication_version: int | None = None,
) -> dict:
    """Execute a read-only ``pipeline.mcp_doc_graph`` tool against a pinned or current paper snapshot."""
    from pipeline import mcp_doc_graph as paper
    from pipeline.query_context import CONNECTION_SCOPE
    from .graph_router import PAPER_OPERATIONS, _add_citation_handles
    from .provenance import third_party

    op = operation[6:] if operation.startswith('paper_') else operation
    if op not in PAPER_OPERATIONS:
        raise ValueError(f'Unknown paper operation: {operation}')
    graph = catalog.graph(graph_id)
    with open_paper_snapshot(
        catalog,
        graph_id,
        snapshot_id=snapshot_id,
        publication_version=publication_version,
    ) as conn:
        token = CONNECTION_SCOPE.set(conn)
        try:
            result = paper._TOOLS[op](**request)
        finally:
            CONNECTION_SCOPE.reset(token)
    _add_citation_handles(result, graph['label'])
    if third_party(graph):
        def mark(value):
            if isinstance(value, dict):
                if 'cite_as' in value:
                    value['provenance'] = 'third_party'
                for child in list(value.values()):
                    mark(child)
            elif isinstance(value, list):
                for child in value:
                    mark(child)
        mark(result)
    return result


def prune_paper_generations(catalog, graph_id: str, *, keep_last: int | None = None, allow_prune: bool = False) -> dict:
    """Explicit opt-in pruning of older paper_generations DB files (disabled by default)."""
    if not allow_prune or keep_last is None:
        return {'pruned': [], 'retained': [], 'disabled': True, 'reason': 'retention_policy_disabled_by_default'}
    if type(keep_last) is not int or keep_last < 1:
        raise ValueError('PRUNE_POLICY: keep_last must be a positive integer')
    row = catalog.graph(graph_id)
    active = str(Path(row['paper_database']).resolve()) if row.get('paper_database') else None
    with catalog.lock:
        gens = [
            dict(r) for r in catalog.connection.execute(
                "SELECT paper_database, published_at FROM paper_generations WHERE graph_id=? ORDER BY published_at DESC, paper_database DESC",
                (graph_id,),
            ).fetchall()
        ]
    keep = set()
    if active:
        keep.add(active)
    for g in gens[:keep_last]:
        keep.add(str(Path(g['paper_database']).resolve()))
    # Always keep the rollback generation immediately prior to active if present in gens
    if active:
        paths = [str(Path(g['paper_database']).resolve()) for g in gens]
        if active in paths:
            idx = paths.index(active)
            if idx + 1 < len(paths):
                keep.add(paths[idx + 1])
    pruned = []
    retained = []
    with catalog_write_lock(catalog.locks_dir), catalog.lock, catalog.connection:
        for g in gens:
            db_str = str(Path(g['paper_database']).resolve())
            if db_str in keep:
                retained.append(db_str)
                continue
            _cleanup_candidate(Path(db_str))
            catalog.connection.execute(
                "DELETE FROM paper_generations WHERE graph_id=? AND paper_database=?",
                (graph_id, g['paper_database']),
            )
            pruned.append(db_str)
    return {'pruned': pruned, 'retained': retained, 'disabled': False}


def _sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def _owned_path(path, root):
    path = Path(path).absolute()
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError('PAPER_SCOPE: escaped or linked generated artifact')
    for parent in (path, *path.parents):
        if parent.is_symlink() or getattr(parent, 'is_junction', lambda: False)():
            raise ValueError('PAPER_SCOPE: linked generated artifact')
        if parent == root:
            break
    return path


def _source_allowed(original, source):
    root = Path(source['root']).resolve()
    if not original.is_relative_to(root):
        return False
    relative = original.relative_to(root)
    if any(p.startswith('.') or p in EXCLUDED for p in relative.parts):
        return False
    name = relative.as_posix()
    return (any(fnmatchcase(name, g) for g in source.get('include_globs', ['*']))
            and not any(name == g or fnmatchcase(name, g) for g in source.get('exclude_globs', [])))


def publish(catalog, request, *, _before_cas=None, _before_db_commit=None, _after_db_commit=None):
    from pipeline.stage3_build_db import DDL, load_nodes_file
    library = Path(request['library']).resolve()
    artifact = _owned_path(request['artifact'], library / '.librarian/derived/paper-graph')
    expected = request['artifact_sha256']
    if _sha(artifact) != expected:
        raise ValueError('PAPER_ARTIFACT_STALE: the approved projection changed')
    data = json.loads(artifact.read_text(encoding='utf-8'))
    if (data.get('source') != 'librarian_conversion'
            or data.get('coverage', {}).get('status') != 'full_conversion'):
        raise ValueError('PAPER_SCOPE: a verified full native conversion is required')
    conversion = _owned_path(data['conversion']['path'], library / '.librarian/conversions')
    original = Path(data['original']['path']).resolve()
    if credential_path(original) or generated_path(original):
        raise ValueError('PAPER_SCOPE: excluded source')

    library_papers = request.get('library_papers') is True
    if library_papers:
        authorship = data.get('original', {}).get('authorship')
        if authorship not in {'owner_created', 'third_party', 'generated'}:
            raise ValueError('PAPER_AUTHORSHIP_UNKNOWN: a known authorship stratum is required')
        if request.get('authorship') != authorship:
            raise ValueError('PAPER_AUTHORSHIP_MISMATCH: request does not match the original source')
        if not original.is_relative_to(library):
            raise ValueError('PAPER_SCOPE: library-level papers require an original inside the library')
        relative_original = original.relative_to(library)
        if credential_path(relative_original) or generated_path(relative_original):
            raise ValueError('PAPER_SCOPE: excluded library source')
        # Reserve disk before creating the library-level graph or any catalog rows.
        preflight = 100 * 1024**2 + conversion.stat().st_size * 20
        if shutil.disk_usage(catalog.path.parent).free - preflight < DISK_RESERVE_BYTES:
            raise ValueError('DISK_RESERVE: paper generation would leave less than 5 GiB')
        graph_id = catalog.ensure_library_papers_graph(library, authorship)
        graph = catalog.graph(graph_id)
        if graph['label'] != request.get('graph_label'):
            raise ValueError('PAPER_SCOPE: library papers graph label does not match its authorship stratum')

    with catalog_write_lock(catalog.locks_dir):
        catalog.reconcile_paper_staging()

    for attempt in (1, 2):
        matches = ([catalog.graph(graph_id)] if library_papers else
                   [g for g in catalog.graphs() if g['label'] == request['graph_label']])
        if len(matches) != 1:
            raise ValueError('PAPER_SCOPE: choose one existing reviewed graph label')
        graph = matches[0]
        gid = graph['graph_id']
        profile = json.loads(graph['profile_json'])
        expected_kind = 'library_papers' if library_papers else 'reviewed_folder_group'
        if (not catalog.owns_store(graph) or profile.get('graph_kind') != expected_kind
                or Path(profile.get('library', '')).resolve() != library or profile.get('disabled')):
            raise ValueError('PAPER_SCOPE: graph is not an active paper destination for this library')
        if (data['original']['authorship'] != profile.get('stratum', {}).get('authorship')
                or not any(_source_allowed(original, r)
                           for r in profile.get('source_roots_reviewed', []))):
            raise ValueError('PAPER_SCOPE: original is outside this graph provenance or source roots')

        prior = graph['paper_database']
        database = (Path(graph['code_database']).parent / ACTIVE_PAPER_FILENAME).resolve()
        prior_is_legacy = bool(prior and Path(prior).resolve() != database)
        base_head = catalog.paper_head(gid) if hasattr(catalog, 'paper_head') else None
        prior_ver = int(base_head['publication_version']) if base_head else 0
        prior_snap_id = base_head['paper_snapshot_id'] if base_head else None

        payload_bytes = artifact.stat().st_size + conversion.stat().st_size
        required = 100 * 1024**2 + payload_bytes * 20 + (_db_peak_size(prior) if prior_is_legacy else 0)
        if shutil.disk_usage(catalog.path.parent).free - required < DISK_RESERVE_BYTES:
            raise ValueError('DISK_RESERVE: paper generation would leave less than 5 GiB')

        if _before_cas is not None:
            _before_cas(attempt)
        if _sha(artifact) != expected:
            raise ValueError('PAPER_ARTIFACT_STALE: projection changed during import')

        with catalog_write_lock(catalog.locks_dir):
            catalog.reconcile_paper_staging(gid)
            with catalog.lock:
                fresh_rows = catalog.connection.execute("SELECT * FROM graphs WHERE graph_id=?", (gid,)).fetchall()
                fresh_graph = dict(fresh_rows[0]) if fresh_rows else None
                fresh_head = catalog.paper_head(gid) if hasattr(catalog, 'paper_head') else None
            fresh_ver = int(fresh_head['publication_version']) if fresh_head else 0
            fresh_snap_id = fresh_head['paper_snapshot_id'] if fresh_head else None
            cas_match = (
                fresh_graph is not None
                and fresh_graph['paper_database'] == prior
                and fresh_graph['snapshot_id'] == graph['snapshot_id']
                and fresh_graph['profile_json'] == graph['profile_json']
                and fresh_ver == prior_ver
                and fresh_snap_id == prior_snap_id
            )
            if not cas_match:
                if attempt == 1:
                    continue
                raise ValueError('PAPER_CAS_CONFLICT: graph assignment changed during import after retry')

            if database.is_file() and not prior_is_legacy:
                with contextlib.closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as chk:
                    if _max_paper_version(chk) != prior_ver:
                        if attempt == 1:
                            continue
                        raise ValueError('PAPER_CAS_CONFLICT: active paper database version diverged from catalog head')

            next_ver = prior_ver + 1
            ticket_id = 'pt_' + uuid.uuid4().hex
            catalog.open_paper_publish_ticket(
                ticket_id,
                gid,
                database,
                prior_ver,
                next_ver,
                detail={'file_path': data['file_path'], 'artifact_sha256': expected},
            )
            created_fresh = not database.is_file()
            try:
                database.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.closing(sqlite3.connect(database, timeout=5)) as conn:
                    conn.execute('PRAGMA busy_timeout=5000')
                    conn.execute('PRAGMA journal_mode=WAL')
                    conn.execute('PRAGMA foreign_keys=ON')
                    if prior_is_legacy and created_fresh:
                        with contextlib.closing(sqlite3.connect(Path(prior).resolve().as_uri() + '?mode=ro', uri=True)) as old:
                            old.backup(conn)
                    _exec_ddl(conn, DDL)
                    _exec_ddl(conn, PAPER_HISTORY_DDL)
                    conn.execute('BEGIN IMMEDIATE')
                    try:
                        if prior_is_legacy:
                            _backfill_legacy_doc_versions(conn, graph_id=gid, version=0)
                        prior_doc_row = conn.execute(
                            "SELECT d.id, m.artifact_sha256 FROM documents d "
                            "LEFT JOIN import_manifests m ON m.doc_id=d.id WHERE d.file_path=?",
                            (data['file_path'],),
                        ).fetchone()
                        active_ver_row = conn.execute(
                            "SELECT 1 FROM paper_doc_versions WHERE file_path=? AND superseded_at_version IS NULL",
                            (data['file_path'],),
                        ).fetchone()
                        with contextlib.redirect_stdout(io.StringIO()):
                            load_nodes_file(artifact, conn)
                        documents = conn.execute('SELECT COUNT(*) FROM documents').fetchone()[0]
                        doc_row = conn.execute(
                            'SELECT id, page_count FROM documents WHERE file_path=?',
                            (data['file_path'],),
                        ).fetchone()
                        if doc_row is None:
                            raise ValueError('PAPER_SCOPE: published document row missing after import')
                        doc_num, row_pages = doc_row[0], doc_row[1]
                        section_rows = conn.execute('SELECT text FROM sections WHERE doc_id=?', (doc_num,)).fetchall()
                        sections_count = len(section_rows)
                        readable_words = sum(len((row[0] or '').split()) for row in section_rows)
                        claims_count = conn.execute(
                            'SELECT COUNT(*) FROM claims c JOIN sections s ON s.id=c.section_id WHERE s.doc_id=?',
                            (doc_num,),
                        ).fetchone()[0]
                        edge_counts = dict(conn.execute(
                            'SELECT edge_type, COUNT(*) FROM doc_concepts WHERE doc_id=? GROUP BY edge_type',
                            (doc_num,),
                        ).fetchall())
                        concepts_count = conn.execute(
                            'SELECT COUNT(DISTINCT concept_id) FROM doc_concepts WHERE doc_id=?',
                            (doc_num,),
                        ).fetchone()[0]

                        rev_row = conn.execute("SELECT value FROM corpus_metadata WHERE key='revision'").fetchone()
                        corpus_revision = rev_row[0] if rev_row else ''
                        paper_snapshot_id = 'paper-snap:' + digest(gid, next_ver, corpus_revision, expected)[:24]
                        now_iso = datetime.now(timezone.utc).isoformat()
                        unchanged_existing = bool(
                            prior_doc_row is not None
                            and active_ver_row is not None
                            and prior_doc_row[1] == expected
                        )
                        if not unchanged_existing:
                            conn.execute(
                                "UPDATE paper_doc_versions SET superseded_at_version=? "
                                "WHERE file_path=? AND superseded_at_version IS NULL",
                                (next_ver, data['file_path']),
                            )
                            doc_payload = _extract_doc_payload(conn, doc_num)
                            conn.execute(
                                "INSERT INTO paper_doc_versions(doc_id,file_path,introduced_at_version,superseded_at_version,payload_json) "
                                "VALUES(?,?,?,?,?)",
                                (
                                    doc_num,
                                    data['file_path'],
                                    next_ver,
                                    None,
                                    json.dumps(doc_payload, sort_keys=True, ensure_ascii=False),
                                ),
                            )
                        snap_counts = {
                            'documents_total': documents,
                            'sections': sections_count,
                            'claims': claims_count,
                            'concepts': concepts_count,
                        }
                        conn.execute(
                            "INSERT INTO paper_snapshots("
                            "publication_version,snapshot_id,corpus_revision,doc_id,file_path,artifact_sha256,published_at,ticket_id,counts_json"
                            ") VALUES(?,?,?,?,?,?,?,?,?)",
                            (
                                next_ver,
                                paper_snapshot_id,
                                corpus_revision,
                                doc_num,
                                data['file_path'],
                                expected,
                                now_iso,
                                ticket_id,
                                json.dumps(snap_counts, sort_keys=True),
                            ),
                        )
                        if _before_db_commit is not None:
                            _before_db_commit(attempt, conn, next_ver)
                        conn.commit()
                    except BaseException:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')

                if _after_db_commit is not None:
                    _after_db_commit(attempt, next_ver)

                if _sha(artifact) != expected:
                    raise ValueError('PAPER_ARTIFACT_STALE: projection changed during import')

                with catalog.lock, catalog.connection:
                    catalog.connection.execute('BEGIN IMMEDIATE')
                    changed = catalog.connection.execute(
                        'UPDATE graphs SET paper_database=? '
                        'WHERE graph_id=? AND paper_database IS ? AND snapshot_id IS ? AND profile_json=?',
                        (str(database), gid, prior, graph['snapshot_id'], graph['profile_json']),
                    ).rowcount
                    if changed != 1:
                        raise ValueError('PAPER_CAS_CONFLICT: graph assignment changed during catalog commit')
                    if prior_ver == 0:
                        head_cur = catalog.connection.execute(
                            "INSERT OR IGNORE INTO paper_heads(graph_id,paper_database,publication_version,paper_snapshot_id,corpus_revision,updated_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (gid, str(database), next_ver, paper_snapshot_id, corpus_revision, now_iso),
                        )
                    else:
                        head_cur = catalog.connection.execute(
                            "UPDATE paper_heads SET paper_database=?, publication_version=?, paper_snapshot_id=?, corpus_revision=?, updated_at=? "
                            "WHERE graph_id=? AND publication_version=?",
                            (str(database), next_ver, paper_snapshot_id, corpus_revision, now_iso, gid, prior_ver),
                        )
                    if head_cur.rowcount != 1:
                        raise ValueError('PAPER_CAS_CONFLICT: paper head version changed during catalog commit')
                    catalog.connection.execute(
                        "INSERT INTO paper_publications("
                        "graph_id,publication_version,paper_snapshot_id,paper_database,corpus_revision,"
                        "code_snapshot_id,doc_id,file_path,artifact_sha256,published_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            gid,
                            next_ver,
                            paper_snapshot_id,
                            str(database),
                            corpus_revision,
                            graph['snapshot_id'],
                            doc_num,
                            data['file_path'],
                            expected,
                            now_iso,
                        ),
                    )
                    if prior:
                        catalog.connection.execute(
                            "INSERT OR IGNORE INTO paper_generations(graph_id,paper_database,snapshot_id,published_at) VALUES(?,?,?,?)",
                            (gid, str(Path(prior).resolve()), graph['snapshot_id'], now_iso),
                        )
                    catalog.connection.execute(
                        "INSERT OR IGNORE INTO paper_generations(graph_id,paper_database,snapshot_id,published_at) VALUES(?,?,?,?)",
                        (gid, str(database), graph['snapshot_id'], now_iso),
                    )
                    catalog.connection.execute(
                        "UPDATE paper_publish_tickets SET status='committed', updated_at=? WHERE ticket_id=?",
                        (now_iso, ticket_id),
                    )
                break
            except BaseException:
                if created_fresh:
                    _cleanup_candidate(database)
                else:
                    with contextlib.suppress(sqlite3.Error, OSError):
                        rollback_paper_db_to_version(database, prior_ver)
                with contextlib.suppress(sqlite3.Error):
                    catalog.complete_paper_publish_ticket(ticket_id, status='aborted', detail={'aborted': True})
                raise

    document_id = f'doc:{doc_num}'
    cite_as = f"{graph['label']}/{document_id}"
    page_count = row_pages if row_pages is not None else data.get('page_count')
    reading_status = (data.get('coverage') or {}).get('reading_status')
    status, content_coverage, status_reasons = classify_paper_coverage(
        page_count=page_count,
        readable_words=readable_words,
        claims_count=claims_count,
        concepts_count=concepts_count,
        reading_status=reading_status,
    )
    source_identity = dict(
        file_path=data['file_path'],
        original_path=str(original),
        source_sha256=data.get('source_sha256') or data['original'].get('sha256'),
        artifact_sha256=expected,
        authorship=data['original'].get('authorship'),
        source_note_id=request.get('source_note_id'),
    )
    counts = dict(
        documents_total=documents,
        sections=sections_count,
        claims=claims_count,
        concepts=concepts_count,
        defines_concepts=int(edge_counts.get('defines', 0)),
        mentions_concepts=int(edge_counts.get('mentions', 0)),
        page_count=page_count,
    )
    receipt = validate_receipt(build_paper_receipt(
        status=status,
        published=True,
        graph_id=gid,
        graph_label=graph['label'],
        document_id=document_id,
        cite_as=cite_as,
        source_identity=source_identity,
        counts=counts,
        content_coverage=content_coverage,
        paper_database=str(database),
        previous_paper_database=prior,
        status_reasons=status_reasons,
        refusal_code=None,
        reason=None,
    ))
    return dict(
        geographer_version=__version__,
        published=True,
        status=status,
        graph_id=gid,
        document_id=document_id,
        cite_as=cite_as,
        paper_snapshot_id=paper_snapshot_id,
        publication_version=next_ver,
        corpus_revision=corpus_revision,
        source_identity=source_identity,
        counts=counts,
        content_coverage=content_coverage,
        status_reasons=status_reasons,
        receipt=receipt,
        paper_database=str(database),
        previous_paper_database=prior,
        documents=documents,
        coverage=data['coverage'],
        source_stores_retained=True,
    )
