"""Apply explicit human folder decisions through the existing immutable ingester."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import uuid

from . import __version__
from .lineage import sweep
from .locks import bounded_concurrency_slot, catalog_write_lock, group_write_lock
from .model import canonical, digest
from .pipeline import ingest
from .receipts import (
    build_graph_receipt,
    build_not_applicable_receipt,
    compute_changed_entity_ids,
    validate_receipt,
)
from .source import Repository, valid_path
from .store import SnapshotStore

DISK_RESERVE_BYTES = 5 * 1024**3


def _profile_roots(profile: dict) -> set[Path]:
    return {
        Path(src['root']).resolve()
        for src in (*profile.get('source_roots_reviewed', []), *profile.get('retained_sources', []))
    }


def _next_created_at(prior_created_at: str | None) -> str:
    now_iso = datetime.now(timezone.utc).isoformat()
    if prior_created_at and now_iso <= prior_created_at:
        return (datetime.fromisoformat(prior_created_at) + timedelta(microseconds=1)).isoformat()
    return now_iso


def _db_peak_footprint(db_path: Path) -> int:
    total = 0
    for suffix in ('', '-wal', '-shm'):
        target = db_path.with_name(db_path.name + suffix)
        if target.is_file():
            total += target.stat().st_size
    return total


def _entity_local_key(kind: str, rel_path: str, qualified_name: str, start_line: int) -> tuple | None:
    if kind in ('module', 'file'):
        return (kind, start_line)
    for sep in ('.', '/'):
        marker = rel_path + sep
        idx = qualified_name.find(marker)
        if idx >= 0:
            local = qualified_name[idx + len(marker):]
            return (kind, local, start_line)
    local = qualified_name.rsplit('/', 1)[-1]
    return (kind, local, start_line)


def _rename_entity_mappings(store: SnapshotStore, prior_sid: str | None, new_sid: str, renamed_files: list[dict]) -> list[tuple[str, str, str, str]]:
    if not prior_sid or not renamed_files or prior_sid == new_sid:
        return []
    mappings = []
    for entry in renamed_files:
        old_rows = store.connection.execute(
            "SELECT entity_id,kind,qualified_name,start_line FROM entities WHERE snapshot_id=? AND repo_id=? AND rel_path=?",
            (prior_sid, entry['from_repo_id'], entry['from_path']),
        ).fetchall()
        new_rows = store.connection.execute(
            "SELECT entity_id,kind,qualified_name,start_line FROM entities WHERE snapshot_id=? AND repo_id=? AND rel_path=?",
            (new_sid, entry['to_repo_id'], entry['to_path']),
        ).fetchall()
        old_by_key = defaultdict(list)
        for r in old_rows:
            old_by_key[_entity_local_key(r['kind'], entry['from_path'], r['qualified_name'], r['start_line'])].append(r['entity_id'])
        new_by_key = defaultdict(list)
        for r in new_rows:
            new_by_key[_entity_local_key(r['kind'], entry['to_path'], r['qualified_name'], r['start_line'])].append(r['entity_id'])
        for k, oids in sorted(old_by_key.items(), key=lambda kv: str(kv[0])):
            nids = new_by_key.get(k, [])
            if len(oids) == 1 and len(nids) == 1:
                mappings.append((oids[0], nids[0], entry.get('match_kind', 'unique_content_hash'), entry['sha256']))
    return mappings


def _dependants_for(catalog, graph_id: str) -> list[dict]:
    with catalog.lock:
        states = {r[0]: r[1] for r in catalog.connection.execute("SELECT artifact_id,state FROM artifact_states")}
        bridge_rows = catalog.connection.execute(
            "SELECT bridge_id,source_graph,source_ref,target_graph,target_ref,kind FROM bridges WHERE source_graph=? OR target_graph=? ORDER BY bridge_id",
            (graph_id, graph_id),
        ).fetchall()
        ext_rows = catalog.connection.execute(
            "SELECT DISTINCT artifact_id,ref,contract FROM artifact_justifications WHERE graph_id=? AND premise_kind='ground' ORDER BY artifact_id,ref",
            (graph_id,),
        ).fetchall()
    out = {}
    for r in bridge_rows:
        aid = r['bridge_id']
        out[aid] = {
            'artifact_id': aid,
            'kind': 'bridge',
            'bridge_kind': r['kind'],
            'state': states.get(aid, 'accepted'),
            'source_graph': r['source_graph'],
            'target_graph': r['target_graph'],
        }
    for r in ext_rows:
        aid = r['artifact_id']
        if aid not in out:
            out[aid] = {
                'artifact_id': aid,
                'kind': 'justified_artifact',
                'ref': r['ref'],
                'contract': r['contract'],
                'state': states.get(aid, 'accepted'),
            }
    return [out[k] for k in sorted(out)]


def prune_snapshots(catalog, graph_id: str, *, keep_last: int | None = None, allow_prune: bool = False) -> dict:
    """Explicit opt-in snapshot pruning (disabled by default until retention policy is approved)."""
    if not allow_prune or keep_last is None:
        return {'pruned': [], 'retained': [], 'disabled': True, 'reason': 'retention_policy_disabled_by_default'}
    if type(keep_last) is not int or keep_last < 1:
        raise ValueError('PRUNE_POLICY: keep_last must be a positive integer')
    row = catalog.graph(graph_id)
    db_path = Path(row['code_database'])
    protected = catalog.protected_snapshot_ids(graph_id)
    pruned = []
    retained = []
    with group_write_lock(catalog.locks_dir, graph_id, blocking=False), SnapshotStore(db_path) as store:
        rows = store.connection.execute(
            "SELECT snapshot_id, status FROM snapshot_sets ORDER BY created_at DESC, snapshot_id DESC"
        ).fetchall()
        keep_ids = set(protected)
        for r in rows[:keep_last]:
            keep_ids.add(r['snapshot_id'])
        # Drop runtime immutability triggers ONLY inside an explicit, caller-authorized prune of unpinned stale snapshots.
        for r in rows:
            sid = r['snapshot_id']
            if sid in keep_ids:
                retained.append(sid)
                continue
            pruned.append(sid)
        if pruned:
            with store.connection:
                for trig in store.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'immutable_%'"
                ).fetchall():
                    store.connection.execute(f"DROP TRIGGER IF EXISTS {trig[0]}")
                for sid in pruned:
                    for table in (
                        'quotient_witness_map', 'level_scc_condensations', 'quotient_projections',
                        'partition_members', 'view_representatives', 'analysis_views', 'analysis_results',
                        'layouts', 'documentary_incidences', 'entity_fingerprints', 'evidence',
                        'relationships', 'entities', 'snapshots', 'snapshot_sets',
                    ):
                        store.connection.execute(f"DELETE FROM {table} WHERE snapshot_id=?", (sid,))
            # Re-install immutability triggers via SnapshotStore init on next open
    with SnapshotStore(db_path):
        pass
    return {'pruned': pruned, 'retained': retained, 'protected': sorted(protected), 'disabled': False}

STRATA = {
    'own-current': ('current', 'gold', 'code'), 'own-legacy': ('legacy', 'bronze', 'code'),
    'own-docs': ('docs', 'silver', 'doc'), 'research-docs': ('third_party', 'bronze', 'paper'),
    'third-party': ('third_party', 'bronze', 'code'), 'data': ('data', 'bronze', 'doc'),
    'logs/transcripts': ('transcripts', 'bronze_transcript', 'transcript'),
}


def stratum_for(card):
    role, trust, modality = STRATA[card['decision']['purpose']]
    if role == 'third_party' and card['decision']['purpose'] == 'third-party':
        observed = card.get('partition', {}).get('stratum', {}).get('modality')
        if observed in {'code', 'doc', 'paper'}: modality = observed
    return role, trust, modality


def authorship_for(card):
    decision = card['decision']
    derived = {'own-current': 'owner_created', 'own-legacy': 'owner_created',
               'own-docs': 'owner_created', 'research-docs': 'third_party',
               'third-party': 'third_party'}.get(decision['purpose'])
    explicit = decision.get('authorship')
    if derived and explicit and explicit != derived:
        raise ValueError('FOLDER_AUTHORSHIP: purpose and authorship disagree')
    result = derived or explicit
    if result not in {'owner_created', 'generated', 'third_party'}:
        raise ValueError('FOLDER_AUTHORSHIP: data/transcripts require explicit authorship')
    return result


def _reviewed(decision):
    """A person's decision, or the owning Librarian Core's agent-mode policy decision.

    The Core records accepted_by='agent-policy' with policy.mode='agent' only after checking
    the library's promotion.mode; this CLI is invoked by that Core alone.
    """
    if decision.get('accepted_by') == 'person':
        return True
    policy = decision.get('policy')
    return (decision.get('accepted_by') == 'agent-policy' and isinstance(policy, dict)
            and policy.get('mode') == 'agent')


def apply_review(
    catalog,
    request,
    *,
    _before_group_lock=None,
    _before_publish=None,
    _before_retire=None,
    _after_group_publish=None,
):
    library = str(Path(request['library']).resolve()); groups = defaultdict(list)
    decisions = request['decisions']; roots = []
    target_groups = request.get('target_groups')
    if target_groups is not None:
        if (not isinstance(target_groups, list) or not target_groups
                or not all(isinstance(t, str) and t.strip() for t in target_groups)):
            raise ValueError('TARGET_GROUP_INVALID: target_groups must be a non-empty list of graph labels or IDs')
    # Folders the Librarian still withholds (undecided, or held for a person's review). They are
    # never read into any graph until decided (2026-11-17: accepting a parent walked into them).
    if not isinstance(request.get('withheld', []), list) or not all(isinstance(p, str) for p in request.get('withheld', [])):
        raise ValueError('FOLDER_WITHHELD: withheld folders are a list of paths')
    withheld = [Path(p).resolve() for p in request.get('withheld', [])]
    new_root_assignment = {}
    for card in decisions:
        decision = card['decision']; relative = card['path']
        if (card.get('status') != 'accepted' or not _reviewed(decision)
                or (relative != '.' and not valid_path(relative))):
            raise ValueError('FOLDER_REVIEW_REQUIRED: explicit person decisions with safe folder paths')
        root = Path(card['source_root']).resolve(); target = root if relative == '.' else root / relative
        if target.is_symlink() or not target.resolve().is_relative_to(root):
            raise ValueError('FOLDER_SCOPE: source folder escaped its reviewed root')
        purpose = decision['purpose']
        if purpose not in STRATA and purpose != 'exclude':raise ValueError('FOLDER_PURPOSE')
        resolved_target = target.resolve()
        roots.append((resolved_target, card))
        new_root_assignment[resolved_target] = None if purpose == 'exclude' else decision['graph']
        if purpose != 'exclude':groups[decision['graph']].append((resolved_target, card))
    # Validate the entire assignment before creating a graph or reading source bodies.
    existing_by_label = defaultdict(list)
    existing_by_id = {}
    for graph in catalog.graphs():
        existing_by_label[graph['label'].casefold()].append(graph)
        existing_by_id[graph['graph_id']] = graph
    for label, members in groups.items():
        if len({authorship_for(c) for _, c in members}) != 1:
            raise ValueError('GROUP_STRATUM_CONFLICT: different authorship cannot share a graph')
        if len({stratum_for(c) for _, c in members}) != 1:
            raise ValueError('GROUP_STRATUM_CONFLICT: own and external content cannot share a graph')
        choices = existing_by_label[label.casefold()]
        if len(choices) > 1:raise ValueError('GRAPH_LABEL_AMBIGUOUS: choose a unique graph label')
        if choices:
            if not catalog.owns_store(choices[0]):raise ValueError('GRAPH_ASSIGNMENT_READ_ONLY: registered external stores cannot be expanded')
            prior = json.loads(choices[0]['profile_json'])
            wanted = stratum_for(members[0][1])
            original = prior.get('stratum', dict(role='current', trust_tier='gold', modality='code'))
            if tuple(original.get(k) for k in ('role','trust_tier','modality')) != wanted:
                raise ValueError('GROUP_STRATUM_CONFLICT: the existing graph has another stratum; choose a separate graph')

    # Detect folder moves and exclusions affecting previously built groups for this library.
    membership_transitions = []
    affected_by_transition_gids = set()
    for graph in catalog.graphs():
        prof = json.loads(graph['profile_json'])
        if prof.get('graph_kind') != 'reviewed_folder_group' or prof.get('library') != library:
            continue
        for src in prof.get('source_roots_reviewed', []):
            old_path = Path(src['root']).resolve()
            if old_path in new_root_assignment:
                new_label = new_root_assignment[old_path]
                if new_label is None or new_label.casefold() != graph['label'].casefold():
                    membership_transitions.append({
                        'path': str(old_path),
                        'from_graph_id': graph['graph_id'],
                        'from_label': graph['label'],
                        'to_graph': new_label,
                    })
                    affected_by_transition_gids.add(graph['graph_id'])

    reconstructed_donor_labels = set()
    if target_groups is not None:
        wanted_lower = {t.strip().casefold() for t in target_groups}
        wanted_ids = {t.strip() for t in target_groups} | affected_by_transition_gids
        for label_cf in list(wanted_lower):
            for g in existing_by_label.get(label_cf, ()):
                wanted_ids.add(g['graph_id'])
        # If a transition affected a prior group whose label isn't in `groups` (partial delta moved/excluded one
        # of its folders while other unmoved folders remain in that prior group), reconstruct remaining folders so
        # stale membership is removed instead of left in the prior group's active snapshot.
        for gid in sorted(affected_by_transition_gids):
            old_g = existing_by_id[gid]
            old_label = old_g['label']
            if old_label in groups:
                continue
            old_prof = json.loads(old_g['profile_json'])
            stratum = old_prof.get('stratum') or {}
            synth_purpose = next(
                (p for p, (r, t, m) in STRATA.items()
                 if (r, t, m) == (stratum.get('role'), stratum.get('trust_tier'), stratum.get('modality'))),
                'third-party',
            )
            synth_decision = dict(
                purpose=synth_purpose,
                graph=old_label,
                authorship=stratum.get('authorship'),
                accepted_by='person',
            )
            remaining_members = []
            for src in old_prof.get('source_roots_reviewed', []):
                src_path = Path(src['root']).resolve()
                reassigned = src_path in new_root_assignment and (
                    new_root_assignment[src_path] is None
                    or new_root_assignment[src_path].casefold() != old_label.casefold()
                )
                if not reassigned and src_path.exists():
                    remaining_members.append((src_path, dict(source_root=str(src_path), path='.', status='accepted', decision=synth_decision)))
            if remaining_members:
                groups[old_label] = remaining_members
                reconstructed_donor_labels.add(old_label)
        target_labels = [
            label for label in sorted(groups)
            if label.casefold() in wanted_lower
            or any(g['graph_id'] in wanted_ids for g in existing_by_label[label.casefold()])
        ]
        # Also include prior reviewed groups for this library that lost folders (move/exclude) and now have 0 active members.
        empty_affected_graphs = [
            existing_by_id[gid] for gid in sorted(affected_by_transition_gids)
            if existing_by_id[gid]['label'] not in groups
        ]
    else:
        target_labels = sorted(groups)
        empty_affected_graphs = []

    result = []
    expected_snapshots = request.get('expected_snapshots')
    max_concurrent = int(request.get('max_concurrent_groups', 4))
    for label in target_labels:
        prior_graph_pre = next(iter(existing_by_label[label.casefold()]), None)
        gid = prior_graph_pre['graph_id'] if prior_graph_pre else 'g_' + digest('reviewed-folder-group-v1', library, label)[:24]
        pre_exists = prior_graph_pre is not None
        pre_profile = json.loads(prior_graph_pre['profile_json']) if prior_graph_pre else {}
        pre_roots = _profile_roots(pre_profile)
        pre_disabled = bool(pre_profile.get('disabled'))
        if _before_group_lock is not None:
            _before_group_lock(gid, label)
        published_snap_id = None
        with bounded_concurrency_slot(catalog.locks_dir, max_concurrent=max_concurrent), group_write_lock(catalog.locks_dir, gid, blocking=False):
            with catalog_write_lock(catalog.locks_dir):
                fresh_graphs = catalog.graphs()
                interrupted_tickets = catalog.reconcile_tickets(gid)
            fresh_choices = [g for g in fresh_graphs if g['label'].casefold() == label.casefold()]
            if len(fresh_choices) > 1:
                raise ValueError('GRAPH_LABEL_AMBIGUOUS: choose a unique graph label')
            prior_graph = fresh_choices[0] if fresh_choices else None
            if prior_graph is not None and prior_graph['graph_id'] != gid:
                raise ValueError('GROUP_STALE_CONFLICT: graph_id changed concurrently during preparation')
            baseline_exists = prior_graph is not None
            prior_snapshot_id = prior_graph['snapshot_id'] if prior_graph else None
            prior_profile_json = prior_graph['profile_json'] if prior_graph else None
            prior_created_at = prior_graph['created_at'] if prior_graph else None
            prior_profile = json.loads(prior_profile_json) if prior_graph else {}
            if isinstance(expected_snapshots, dict):
                if gid in expected_snapshots and prior_snapshot_id != expected_snapshots[gid]:
                    raise ValueError('GROUP_STALE_CONFLICT: active snapshot does not match expected baseline')
                if label in expected_snapshots and prior_snapshot_id != expected_snapshots[label]:
                    raise ValueError('GROUP_STALE_CONFLICT: active snapshot does not match expected baseline')
            if baseline_exists != pre_exists:
                raise ValueError('GROUP_STALE_CONFLICT: graph existence changed concurrently before lock')
            fresh_roots = _profile_roots(prior_profile)
            fresh_disabled = bool(prior_profile.get('disabled'))
            if baseline_exists and (fresh_roots != pre_roots or fresh_disabled != pre_disabled):
                raise ValueError('GROUP_STALE_CONFLICT: group membership or state changed concurrently before lock')

            if prior_graph is not None and not catalog.owns_store(prior_graph):
                raise ValueError('GRAPH_ASSIGNMENT_READ_ONLY: registered external stores cannot be expanded')
            if label in reconstructed_donor_labels and prior_graph is not None:
                stratum = prior_profile.get('stratum') or {}
                synth_purpose = next(
                    (p for p, (r, t, m) in STRATA.items()
                     if (r, t, m) == (stratum.get('role'), stratum.get('trust_tier'), stratum.get('modality'))),
                    'third-party',
                )
                synth_decision = dict(
                    purpose=synth_purpose,
                    graph=label,
                    authorship=stratum.get('authorship'),
                    accepted_by='person',
                )
                members = []
                for src in prior_profile.get('source_roots_reviewed', []):
                    src_path = Path(src['root']).resolve()
                    reassigned = src_path in new_root_assignment and (
                        new_root_assignment[src_path] is None
                        or new_root_assignment[src_path].casefold() != label.casefold()
                    )
                    if not reassigned and src_path.exists():
                        members.append((src_path, dict(source_root=str(src_path), path='.', status='accepted', decision=synth_decision)))
                if not members:
                    if all(g['graph_id'] != prior_graph['graph_id'] for g in empty_affected_graphs):
                        empty_affected_graphs.append(prior_graph)
                    continue
            else:
                members = list(groups[label])

            if prior_graph is not None:
                wanted = stratum_for(members[0][1])
                original = prior_profile.get('stratum', dict(role='current', trust_tier='gold', modality='code'))
                if tuple(original.get(k) for k in ('role', 'trust_tier', 'modality')) != wanted:
                    raise ValueError('GROUP_STRATUM_CONFLICT: the existing graph has another stratum; choose a separate graph')

            retained = prior_profile.get('retained_sources', [])
            if prior_graph and prior_profile.get('graph_kind', 'project') in {'project', 'derived'}:
                retained = [dict(root=prior_graph['root_path'], repo_id=gid,
                    exclude_globs=prior_profile.get('exclude_globs', []), source_roots=prior_profile.get('source_roots', ['']),
                    include_globs=prior_profile.get('include_globs', ['*']))]
            for old in retained:
                target = Path(old['root']).resolve()
                # Drop previously retained folders that were moved to another group or explicitly excluded.
                reassigned = target in new_root_assignment and (
                    new_root_assignment[target] is None or new_root_assignment[target].casefold() != label.casefold()
                )
                if reassigned:
                    continue
                if not any(path == target for path, _ in members):
                    members.append((target, dict(decision=members[0][1]['decision'])))
            retained_updated = [
                old for old in retained
                if not (Path(old['root']).resolve() in new_root_assignment and (
                    new_root_assignment[Path(old['root']).resolve()] is None
                    or new_root_assignment[Path(old['root']).resolve()].casefold() != label.casefold()
                ))
            ]
            repositories = []; sources = []; raw_bytes = 0
            for target, card in sorted(members, key=lambda item: str(item[0])):
                children = [child for child, _ in roots if child != target and child.is_relative_to(target)]
                children += [child for child in withheld if child != target and child.is_relative_to(target)]
                excludes = [value for child in children
                            for value in (child.relative_to(target).as_posix(), child.relative_to(target).as_posix() + '/*')]
                # The survey's own partition excludes: a parent's partition leaves out its sibling
                # partitions, each a separate decision (relative to this partition's own root).
                excludes += [g for g in (card.get('partition') or {}).get('exclude_globs', []) if isinstance(g, str)]
                excludes += ['librarian-app', 'librarian-app/*', 'test-results', 'test-results/*', '*.log', '*.blend*']
                original = next((r for r in retained if Path(r['root']).resolve() == target), {})
                excludes += original.get('exclude_globs', [])
                member_id = original.get('repo_id', gid + ':' + digest(str(target))[:12])
                repo = Repository.from_directory(target, member_id, exclude_globs=tuple(excludes),
                    source_roots=tuple(original.get('source_roots', [''])), include_globs=tuple(original.get('include_globs', ['*'])))
                raw_bytes += sum(len(b) for b in repo.files.values())
                repositories.append(repo); sources.append(dict(root=str(target), repo_id=member_id, exclude_globs=excludes))
            database = Path(prior_graph['code_database']) if prior_graph else catalog.path.parent / 'graphs' / gid / 'code.sqlite'
            peak_estimated = 100 * 1024 * 1024 + _db_peak_footprint(database) + (64 * 1024 * 1024 if database.is_file() else 0) + 20 * raw_bytes
            if shutil.disk_usage(catalog.path.parent).free - peak_estimated < DISK_RESERVE_BYTES:
                raise ValueError('DISK_RESERVE: estimated peak write would leave less than 5 GiB')
            database.parent.mkdir(parents=True, exist_ok=True)

            ticket_id = 't_' + uuid.uuid4().hex
            with catalog_write_lock(catalog.locks_dir):
                catalog.open_publication_ticket(ticket_id, gid, prior_snapshot_id, detail={'label': label, 'library': library})
            prior_parser_version = None
            rename_mappings = []
            inc_meta = {}
            try:
                with SnapshotStore(database) as store:
                    if prior_snapshot_id:
                        prior_row = store.connection.execute(
                            "SELECT result_json FROM analysis_results WHERE snapshot_id=? AND analysis_id='build:receipt-v1'",
                            (prior_snapshot_id,),
                        ).fetchone()
                        if prior_row:
                            prior_parser_version = json.loads(prior_row[0]).get('parser_version')
                    report = ingest(
                        store,
                        repositories,
                        stage=3,
                        previous_snapshot_id=prior_snapshot_id,
                        reuse_complete=True,
                        previous_parser_version=prior_parser_version,
                        atomic=True,
                    )
                    changed_entity_ids = compute_changed_entity_ids(store, prior_snapshot_id, report['snapshot_id'])
                    if prior_snapshot_id and prior_snapshot_id != report['snapshot_id']:
                        inc_row = store.connection.execute(
                            "SELECT result_json FROM analysis_results WHERE snapshot_id=? AND analysis_id=?",
                            (report['snapshot_id'], 'incremental:' + digest(prior_snapshot_id)),
                        ).fetchone()
                        if inc_row:
                            inc_meta = json.loads(inc_row[0])
                        rename_mappings = _rename_entity_mappings(store, prior_snapshot_id, report['snapshot_id'], inc_meta.get('renamed_files', []))
                    # Historical snapshots keep their ownership; current scope is the published snapshot.
                    owners = [r[0] for r in store.connection.execute("SELECT DISTINCT repo_id FROM snapshots WHERE repo_id<>'@workspace' ORDER BY repo_id")]
                parser_version = dict(report['parser_version'])
                if prior_parser_version is not None and prior_parser_version.get('version_id') != parser_version.get('version_id'):
                    parser_version['previous_parser_version'] = prior_parser_version
                receipt = validate_receipt(build_graph_receipt(
                    status=report['status'],
                    graph_id=gid,
                    label=label,
                    snapshot_id=report['snapshot_id'],
                    parser_version=parser_version,
                    coverage=report['coverage'],
                    changed_entity_ids=changed_entity_ids,
                    counts=report['counts'],
                    written=True,
                    refusal_code=None,
                    reason=None,
                ))
                role, trust, modality = stratum_for(members[0][1])
                profile = dict(prior_profile)
                profile.update(graph_kind='reviewed_folder_group', owner_repo_ids=owners, retained_sources=retained_updated, disabled=False,
                               source_roots_reviewed=sources, library=library, read_only=True,
                               stratum=dict(role=role, trust_tier=trust, modality=modality,
                                            authorship=authorship_for(members[0][1])))
                if _before_publish is not None:
                    _before_publish(gid, label, prior_snapshot_id, report['snapshot_id'])
                with catalog_write_lock(catalog.locks_dir), catalog.lock:
                    catalog.connection.execute('BEGIN IMMEDIATE')
                    try:
                        now_iso = _next_created_at(prior_created_at)
                        if not baseline_exists:
                            cur = catalog.connection.execute(
                                'INSERT OR IGNORE INTO graphs VALUES(?,?,?,?,?,NULL,?,?,?)',
                                (gid, 'folder-group:' + gid, library, label, str(database),
                                 report['snapshot_id'], canonical(profile), now_iso),
                            )
                            if cur.rowcount != 1:
                                raise ValueError('GROUP_STALE_CONFLICT: graph row was created concurrently during preparation')
                        else:
                            cur = catalog.connection.execute(
                                'UPDATE graphs SET snapshot_id=?, profile_json=?, created_at=? '
                                'WHERE graph_id=? AND snapshot_id IS ? AND profile_json=? AND created_at IS ?',
                                (report['snapshot_id'], canonical(profile), now_iso, gid, prior_snapshot_id, prior_profile_json, prior_created_at),
                            )
                            if cur.rowcount != 1:
                                raise ValueError('GROUP_STALE_CONFLICT: graph catalog row changed since preparation baseline')
                        if rename_mappings:
                            catalog.connection.executemany(
                                "INSERT OR REPLACE INTO entity_identity_map(graph_id,from_snapshot_id,to_snapshot_id,old_entity_id,new_entity_id,match_kind,content_sha256) VALUES(?,?,?,?,?,?,?)",
                                ((gid, prior_snapshot_id, report['snapshot_id'], old_eid, new_eid, kind, sha) for old_eid, new_eid, kind, sha in rename_mappings),
                            )
                        catalog.connection.execute(
                            "UPDATE publication_tickets SET candidate_snapshot_id=?, status='committed', updated_at=? WHERE ticket_id=?",
                            (report['snapshot_id'], now_iso, ticket_id),
                        )
                        catalog.connection.commit()
                    except BaseException:
                        if catalog.connection.in_transaction:
                            catalog.connection.rollback()
                        raise
            except BaseException:
                with catalog_write_lock(catalog.locks_dir):
                    catalog.complete_publication_ticket(ticket_id, None, status='aborted', detail={'label': label, 'library': library, 'aborted': True})
                raise

            published_snap_id = report['snapshot_id']
            lineage_report = None
            if prior_snapshot_id and prior_snapshot_id != report['snapshot_id']:
                try:
                    lineage_report = sweep(catalog, gid, prior_snapshot_id, report['snapshot_id'])
                except (ValueError, OSError, sqlite3.Error) as exc:
                    lineage_report = {'error': f'LINEAGE_SWEEP_FAILED: {str(exc)[:300]}'}
            dependants = _dependants_for(catalog, gid)
            result.append(dict(
                graph_id=gid, label=label, snapshot_id=report['snapshot_id'],
                previous_snapshot_id=prior_snapshot_id,
                status=receipt['status'], parser_version=receipt['parser_version'],
                coverage=receipt['coverage'], changed_entity_ids=receipt['changed_entity_ids'],
                counts=receipt['counts'], receipt=receipt,
                coverage_note='supported code and text; PDFs use the existing paper ingestion workflow',
                stratum=profile['stratum'], folders=[str(p) for p, _ in members],
                renames=[{'old_entity_id': o, 'new_entity_id': n, 'match_kind': k, 'sha256': s} for o, n, k, s in rename_mappings],
                ambiguous_renames=inc_meta.get('ambiguous_renames', []),
                tombstones=inc_meta.get('deleted_tombstones', []),
                parser_version_changed=bool(inc_meta.get('parser_version_changed', False)),
                dependants=dependants,
                lineage=lineage_report,
                interrupted_tickets=interrupted_tickets,
            ))
        if published_snap_id is not None and _after_group_publish is not None:
            _after_group_publish(gid, label, published_snap_id)

    # Exclude, never delete: retire empty reviewed groups from research visibility.
    # Under targeted apply, leave unaffected sibling groups and their assignments intact.
    # Protect each retirement with its per-group lock, full baseline CAS, and full-review preservation.
    active = {g['graph_id'] for g in result}
    retired_graphs = []
    retirement_skipped = []
    candidates_to_retire = list(empty_affected_graphs) if target_groups is not None else list(existing_by_id.values())
    seen_retire_ids = set()
    for graph in candidates_to_retire:
        rgid = graph['graph_id']
        if rgid in seen_retire_ids or rgid in active:
            continue
        seen_retire_ids.add(rgid)
        base_graph = existing_by_id.get(rgid, graph)
        base_sid = base_graph['snapshot_id']
        base_pjson = base_graph['profile_json']
        base_created_at = base_graph['created_at']
        pre_prof = json.loads(base_pjson)
        if (pre_prof.get('graph_kind') != 'reviewed_folder_group'
                or pre_prof.get('library') != library
                or pre_prof.get('disabled')):
            continue
        if _before_retire is not None:
            _before_retire(rgid, base_graph['label'])
        with group_write_lock(catalog.locks_dir, rgid, blocking=False):
            with catalog_write_lock(catalog.locks_dir), catalog.lock:
                catalog.connection.execute('BEGIN IMMEDIATE')
                try:
                    fresh = catalog.connection.execute(
                        'SELECT snapshot_id, profile_json, created_at FROM graphs WHERE graph_id=?',
                        (rgid,),
                    ).fetchone()
                    if fresh is None:
                        catalog.connection.rollback()
                        continue
                    fresh_sid = fresh['snapshot_id']
                    fresh_pjson = fresh['profile_json']
                    fresh_created_at = fresh['created_at']
                    if (fresh_sid, fresh_pjson, fresh_created_at) != (base_sid, base_pjson, base_created_at):
                        catalog.connection.rollback()
                        raise ValueError('GROUP_STALE_CONFLICT: group changed concurrently before retirement')
                    fresh_prof = json.loads(fresh_pjson)
                    if (fresh_prof.get('graph_kind') != 'reviewed_folder_group'
                            or fresh_prof.get('library') != library
                            or fresh_prof.get('disabled')):
                        catalog.connection.rollback()
                        continue
                    if target_groups is not None:
                        remaining_live = []
                        seen_roots = set()
                        for src in (*fresh_prof.get('source_roots_reviewed', []), *fresh_prof.get('retained_sources', [])):
                            src_path = Path(src['root']).resolve()
                            if src_path in seen_roots:
                                continue
                            seen_roots.add(src_path)
                            reassigned = src_path in new_root_assignment and (
                                new_root_assignment[src_path] is None
                                or new_root_assignment[src_path].casefold() != base_graph['label'].casefold()
                            )
                            if not reassigned and src_path.exists():
                                remaining_live.append(str(src_path))
                        if remaining_live:
                            catalog.connection.rollback()
                            retirement_skipped.append({
                                'graph_id': rgid,
                                'label': base_graph['label'],
                                'reason': 'remaining_members',
                                'remaining_roots': remaining_live,
                            })
                            continue
                    retire_iso = _next_created_at(fresh_created_at)
                    fresh_prof.update(disabled=True, exclusion_reason='no accepted non-excluded folders')
                    cur = catalog.connection.execute(
                        'UPDATE graphs SET profile_json=?, created_at=? WHERE graph_id=? AND snapshot_id IS ? AND profile_json=? AND created_at IS ?',
                        (canonical(fresh_prof), retire_iso, rgid, fresh_sid, fresh_pjson, fresh_created_at),
                    )
                    if cur.rowcount != 1:
                        raise ValueError('GROUP_STALE_CONFLICT: retirement baseline changed concurrently')
                    catalog.connection.commit()
                    retired_graphs.append(rgid)
                except BaseException:
                    if catalog.connection.in_transaction:
                        catalog.connection.rollback()
                    raise
    if not result:
        na_receipt = validate_receipt(build_not_applicable_receipt(
            'graph_building',
            'no accepted non-excluded folders',
        ))
        return dict(
            geographer_version=__version__, status='not_applicable', graphs=result,
            receipt=na_receipt, membership_transitions=membership_transitions,
            retired_graphs=retired_graphs, retirement_skipped=retirement_skipped,
        )
    top_status = 'partial' if any(g['status'] == 'partial' for g in result) else 'complete'
    return dict(
        geographer_version=__version__, status=top_status, graphs=result,
        membership_transitions=membership_transitions,
        retired_graphs=retired_graphs, retirement_skipped=retirement_skipped,
    )
