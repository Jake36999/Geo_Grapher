"""Publish a native verified conversion into a reviewed graph, retaining generations."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import uuid
from fnmatch import fnmatchcase

from .locks import catalog_write_lock
from .receipts import build_paper_receipt, classify_paper_coverage, validate_receipt
from .source import EXCLUDED, credential_path, generated_path

DISK_RESERVE_BYTES = 5 * 1024**3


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
        if parent.is_symlink() or getattr(parent, 'is_junction', lambda:False)():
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


def publish(catalog, request, *, _before_cas=None):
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

    with catalog_write_lock(catalog.locks_dir):
        catalog.reconcile_paper_staging()

    for attempt in (1, 2):
        matches = [g for g in catalog.graphs() if g['label'] == request['graph_label']]
        if len(matches) != 1:
            raise ValueError('PAPER_SCOPE: choose one existing reviewed graph label')
        graph = matches[0]; profile = json.loads(graph['profile_json'])
        if (not catalog.owns_store(graph) or profile.get('graph_kind') != 'reviewed_folder_group'
                or Path(profile.get('library', '')).resolve() != library or profile.get('disabled')):
            raise ValueError('PAPER_SCOPE: graph is not an active reviewed folder group for this library')
        if (data['original']['authorship'] != profile.get('stratum', {}).get('authorship')
                or not any(_source_allowed(original, r)
                           for r in profile.get('source_roots_reviewed', []))):
            raise ValueError('PAPER_SCOPE: original is outside this graph provenance or source roots')
        prior = graph['paper_database']
        required = 100 * 1024**2 + _db_peak_size(prior) * 2 + conversion.stat().st_size * 20
        if shutil.disk_usage(catalog.path.parent).free - required < DISK_RESERVE_BYTES:
            raise ValueError('DISK_RESERVE: paper generation would leave less than 5 GiB')
        database = Path(graph['code_database']).parent / ('papers-native-' + uuid.uuid4().hex + '.sqlite')
        with catalog_write_lock(catalog.locks_dir):
            catalog.record_paper_staging(database, graph['graph_id'], prior)
        # Candidate DB is tracked in paper_import_staging; prior generations are never mutated.
        try:
            with contextlib.closing(sqlite3.connect(database)) as conn:
                if prior:
                    with contextlib.closing(sqlite3.connect(Path(prior).resolve().as_uri() + '?mode=ro', uri=True)) as old:
                        old.backup(conn)
                conn.executescript(DDL)
                with contextlib.redirect_stdout(io.StringIO()):
                    load_nodes_file(artifact, conn)
                conn.commit()
                documents = conn.execute('SELECT COUNT(*) FROM documents').fetchone()[0]
                doc_row = conn.execute('SELECT id, page_count FROM documents WHERE file_path=?', (data['file_path'],)).fetchone()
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
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            if _before_cas is not None:
                _before_cas(attempt)
            if _sha(artifact) != expected:
                raise ValueError('PAPER_ARTIFACT_STALE: projection changed during import')
            with catalog_write_lock(catalog.locks_dir), catalog.lock, catalog.connection:
                changed = catalog.connection.execute('UPDATE graphs SET paper_database=? '
                    'WHERE graph_id=? AND paper_database IS ? AND snapshot_id IS ? AND profile_json=?',
                    (str(database), graph['graph_id'], prior, graph['snapshot_id'], graph['profile_json'])).rowcount
                if changed == 1:
                    if prior:
                        catalog.record_paper_generation(graph['graph_id'], prior, graph['snapshot_id'])
                    catalog.record_paper_generation(graph['graph_id'], database, graph['snapshot_id'])
                    catalog.clear_paper_staging(database)
                    break
        except BaseException:
            _cleanup_candidate(database)
            with catalog_write_lock(catalog.locks_dir):
                catalog.clear_paper_staging(database)
            raise
        # CAS conflict: discard stale candidate, clear staging, reload new active row and retry once.
        _cleanup_candidate(database)
        with catalog_write_lock(catalog.locks_dir):
            catalog.clear_paper_staging(database)
        if attempt == 1:
            continue
        raise ValueError('PAPER_CAS_CONFLICT: graph assignment changed during import after retry')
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
        graph_id=graph['graph_id'],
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
    return dict(geographer_version='0.2.0', published=True, status=status, graph_id=graph['graph_id'],
        document_id=document_id, cite_as=cite_as, source_identity=source_identity, counts=counts,
        content_coverage=content_coverage, status_reasons=status_reasons, receipt=receipt,
        paper_database=str(database), previous_paper_database=prior, documents=documents,
        coverage=data['coverage'], source_stores_retained=True)
