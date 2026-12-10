"""Initialize a workspace into disjoint partitions."""
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

DISK_RESERVE_BYTES = 5 * 1024 * 1024 * 1024

from geographer import source
from geographer.model import digest
from .credentials import credential_path, refuse_credentials
from . import folder_inventory
from . import __version__

# Source files whose code Geo-Grapher extracts (source.SUPPORTED, less prose). A folder is code
# for a graph only when its graph will hold code: C, Rust or Go is read for its docs alone
# (2026-11-17: no tree-sitter grammar for them is installed).
CODE_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".ipynb")


PLAN_VERSION = "workspace-init-v1"
HYGIENE_DIRS = source.EXCLUDED | {
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build",
    "target", ".idea", ".vscode", "wheel-env", "site-packages", "output", "tmp",
    "test-results", "librarian-app", "ghostunnel_static_build"
}


# Roles whose content is someone else's work: cited, never published as our own. Roles whose licence
# status is worth showing: code-like third-party folders (a paper has no licence file to look for).
REFERENCE_ROLES = frozenset({'third_party', 'external_reference', 'research_docs'})
LICENCE_ROLES = frozenset({'third_party', 'external_reference'})
# Every role a part can be given. The scan suggests one; a person may override it in the review sheet.
ROLES = ('current', 'legacy', 'docs', 'transcripts', 'data', 'third_party', 'external_reference', 'research_docs')


def role_policy() -> dict:
    """What each role means for publication and licence labels: one source for the scan and the review sheet."""
    return {r: {'publication': 'reference' if r in REFERENCE_ROLES else 'own', 'licence_applicable': r in LICENCE_ROLES}
            for r in ROLES}


def stratum_defaults(archetype: str) -> tuple:
    """(trust tier, modality) a part gets when its role says nothing more specific."""
    code = archetype in ('software_engineering', 'research_lab')
    return ('gold' if code else 'silver'), ('code' if code else 'doc')


def stratum_for(role: str, file_counts: dict, archetype: str) -> dict:
    """The federation stratum of one part, from its role, its content and the project archetype."""
    default_trust_tier, default_modality = stratum_defaults(archetype)
    rules = {
        'current': (default_trust_tier, default_modality),
        'legacy': ('bronze', default_modality),
        'external_reference': ('silver', default_modality),
        'transcripts': ('bronze_transcript', 'transcript'),
        'docs': ('silver', 'doc'),
        'third_party': ('bronze', default_modality),
        'research_docs': ('bronze', 'paper'),
        'data': ('bronze', 'doc'),
    }
    trust_tier, modality = rules.get(role, (default_trust_tier, default_modality))
    # A third-party folder's modality is its own content, never the project's archetype
    # (2026-11-17: a notes-vault root made every third-party repository "doc", code or not).
    if role == 'third_party':
        if file_counts.get('.pdf', 0) > sum(file_counts.values()) / 2:
            modality = 'paper'
        elif any(file_counts.get(s, 0) for s in CODE_SUFFIXES):
            modality = 'code'
        else:
            modality = 'doc'
    return {'role': role, 'trust_tier': trust_tier, 'modality': modality}


def _is_licence_name(name: str) -> bool:
    return name.lower().startswith(('license', 'licence', 'copying'))


def scan(root, catalog=None, *, inventory=None) -> dict:
    """Scan a directory and return a plan."""
    root = Path(root).resolve()
    refuse_credentials(root)
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")

    inventory = folder_inventory.validate(root, inventory) if inventory is not None else folder_inventory.collect(root, HYGIENE_DIRS)
    metadata = {r[0]: r[1:] for r in inventory['entries']}
    excluded = [{'rel': name.rstrip('/'), 'reason': 'survey_exclusion' if size == -2 else 'symlink'}
                for name, size, _ in inventory['entries'] if size in (-1, -2)]
    credential_refusals = list(inventory.get('credential_refusals', {}).get('paths', []))
    unsupported_by_suffix = {}
    manual_steps = []
    partitions = {}
    
    # Track which directories start partitions
    partition_roots = {}
    root_role, root_reasons = None, []          # the scanned root's own folder-name signal
    dir_direct_files: dict[str, int] = {}
    dir_direct_counts: dict[str, dict[str, int]] = {}
    dir_direct_bytes: dict[str, int] = {}
    dir_children: dict[str, list[str]] = {}
    
    # Role mapping
    role_map = {
        "legacy": {"legacy", "archive", "old", "deprecated", "attic"},
        "external_reference": {"vendor", "third_party", "external", "refs"},
        "transcripts": {"transcripts", "chats", "logs"},
        "docs": {"docs", "doc", "notes", "wiki"},
    }

    # First pass: identify partitions
    for dirpath, dirnames, filenames in folder_inventory.walk(root, inventory):
        dir_path = Path(dirpath)
        dir_rel = dir_path.relative_to(root).as_posix()
        if dir_rel == ".":
            dir_rel = ""
        if dir_rel and not dirnames and not filenames and metadata.get(dir_rel + '/', [0])[0] == 0:
            excluded.append({'rel': dir_rel, 'reason': 'empty folder'})
            continue

        # Check for exclusions
        excluded_reason = None
        dirname = dir_path.name
        if dirname in HYGIENE_DIRS:
            excluded_reason = "hygiene"
        elif dirname.endswith(".egg-info"):
            excluded_reason = "hygiene"
        elif dirname.lower().endswith("cache"):
            excluded_reason = "hygiene"
        elif os.path.islink(dirpath):
            excluded_reason = "symlink"
        else:
            try:
                st = os.lstat(dirpath)
                if getattr(st, "st_file_attributes", 0) & 0x400:
                    excluded_reason = "reparse_point"
            except (AttributeError, OSError):
                pass

        if excluded_reason:
            excluded.append({"rel": dir_rel, "reason": excluded_reason})
            dirnames[:] = []
            continue

        # Determine role
        dir_name_lower = dir_path.name.lower()
        role = "current"
        for r, names in role_map.items():
            if dir_name_lower in names:
                role = r
                break
        reasons = []
        if (dir_name_lower.startswith(('third_party', 'vendor', 'external'))
                or dir_name_lower in {'repos', 'refs'} or dir_name_lower.endswith(('-master', '-main'))):
            role = 'third_party'; reasons.append('third-party folder-name signal')
        if dir_rel and (dir_rel + '/.git/' in metadata or dir_rel + '/.git' in metadata):
            role = 'third_party'; reasons.append('nested Git repository; ownership unconfirmed (remote credentials are not read)')
        has_licence_file = bool(dir_rel) and any(_is_licence_name(name) for name in filenames)
        if has_licence_file:
            reasons.append('licence file; review upstream ownership')
            if role == 'current': role = 'third_party'
        suffixes = [Path(name).suffix.lower() for name in filenames if not credential_path(name)]
        if dir_rel and suffixes and role == 'current':
            if suffixes.count('.pdf') > len(suffixes) / 2:
                role = 'research_docs'; reasons.append('PDF-dominant folder')
            elif sum(s in {'.csv', '.pcap', '.pcapng', '.parquet', '.h5', '.npy'} for s in suffixes) > len(suffixes) / 2:
                role = 'data'; reasons.append('bulk data files')

        # Check if this directory should start a partition
        ancestors = []
        if dir_rel:
            parts = dir_rel.split("/")
            ancestors = ["/".join(parts[:i+1]) for i in range(len(parts)-1)]

        # Find if any ancestor already started a partition
        parent_partition_started = False
        for anc in ancestors:
            if anc in partition_roots:
                parent_partition_started = True
                break

        partition_key = None
        if not dir_rel and role != "current":
            # The scanned root never starts a partition of its own (subtree '' gave the
            # residual the globs '' and '/*' and split nothing - V3 closeout 2026-12-09); its
            # folder-name signal becomes the residual's role instead.
            root_role, root_reasons = role, list(reasons or [f'folder-name signal: {role}'])
        elif role != "current" and not parent_partition_started:
            # This directory starts its own partition
            partition_key = dir_rel.replace("/", "__") if dir_rel else ""
            has_readme = any(name.lower().startswith("readme") for name in filenames)
            is_ambiguous = role == "legacy" and not has_readme
            part_reasons = list(reasons or [f'folder-name signal: {role}'])
            if is_ambiguous and "no README" not in " ".join(part_reasons):
                part_reasons.append("legacy folder lacks README; review relevance")
            partition_roots[dir_rel] = {
                "key": partition_key,
                "subtrees": [dir_rel],
                "role": role,
                "suggestion_reasons": part_reasons,
                "licence_files": 0,
                "file_counts": {},
                "bytes": 0,
                "exclude_globs": [],
                "conflict": False,
                "ambiguous": is_ambiguous,
                "auto_classified_children": [],
            }
        elif parent_partition_started:
            # Find which ancestor started the partition
            for anc in reversed(ancestors):
                if anc in partition_roots:
                    partition_key = partition_roots[anc]["key"]
                    break
        if partition_key and any(_is_licence_name(name) for name in filenames):
            # counted anywhere in the partition's subtree: a folder of repositories is "found" if any has one
            next(p for p in partition_roots.values() if p["key"] == partition_key)["licence_files"] += 1

        # Process files in this directory
        for fname in filenames:
            fpath = dir_path / fname
            if credential_path(fpath.relative_to(root)):
                credential_refusals.append(fpath.relative_to(root).as_posix())
                continue
            suffix = fpath.suffix.lower()
            if suffix in {'.blend', '.blend1', '.blend2', '.log', '.bak', '.exe', '.dll', '.so', '.bin'}:
                excluded.append({'rel': fpath.relative_to(root).as_posix(), 'reason': 'binary, backup or log'})
                continue
            if dir_rel:
                dir_direct_files[dir_rel] = dir_direct_files.get(dir_rel, 0) + 1
                if suffix:
                    counts_for_dir = dir_direct_counts.setdefault(dir_rel, {})
                    counts_for_dir[suffix] = counts_for_dir.get(suffix, 0) + 1
                    try:
                        dir_direct_bytes[dir_rel] = dir_direct_bytes.get(dir_rel, 0) + int(
                            metadata[fpath.relative_to(root).as_posix()][0]
                        )
                    except (KeyError, OSError, TypeError, ValueError):
                        pass
            
            # Count unsupported files
            if suffix not in source.SUPPORTED and suffix not in {".pdf", ".tex", ".bib"}:
                suffix_key = suffix if suffix else ""
                unsupported_by_suffix[suffix_key] = unsupported_by_suffix.get(suffix_key, 0) + 1
            
            # Manual steps for PDFs
            if suffix == ".pdf":
                parent_rel = dir_rel
                existing = next((s for s in manual_steps if s["dir"] == parent_rel), None)
                if existing:
                    existing["pdf_count"] += 1
                else:
                    abs_dir = str(fpath.parent)
                    manual_steps.append({
                        "kind": "paper_corpus",
                        "dir": parent_rel or ".",
                        "pdf_count": 1,
                        "command": f'python pipeline/run_pipeline.py --library "{abs_dir}" --dry-run'
                    })
            
            # Count files for partitions
            target_partition = None
            if partition_key:
                # We're in a named partition
                for part in partition_roots.values():
                    if part["key"] == partition_key:
                        target_partition = part
                        break
            elif not parent_partition_started:
                # We're in residual (but not under another partition)
                if "residual" not in partition_roots:
                    partition_roots["residual"] = {
                        "key": "residual",
                        "subtrees": [],
                        "role": "current",
                        "file_counts": {},
                        "bytes": 0,
                        "exclude_globs": [],
                    }
                target_partition = partition_roots["residual"]
            
            if target_partition:
                # Count supported and paper files
                if suffix:
                    target_partition["file_counts"][suffix] = target_partition["file_counts"].get(suffix, 0) + 1
                
                # Count bytes for supported files
                if suffix:
                    try:
                        target_partition["bytes"] += metadata[fpath.relative_to(root).as_posix()][0]
                    except OSError:
                        pass

        # Prune dirnames for excluded directories
        pruned_dirs = []
        for dname in list(dirnames):
            dpath = dir_path / dname
            drel = (Path(dir_rel) / dname).as_posix() if dir_rel else dname
            dname_lower = dname.lower()
            if metadata.get(drel + '/', [0])[0] == -2:
                dirnames.remove(dname)
                continue
            if credential_path(drel):
                credential_refusals.append(drel)
                dirnames.remove(dname)
                continue

            # Skip excluded dirs
            skip = False
            reason = "hygiene"
            if dname in HYGIENE_DIRS:
                skip = True
            elif dname.endswith(".egg-info"):
                skip = True
            elif dname_lower.endswith("cache"):
                skip = True
            elif os.path.islink(dpath):
                skip = True
                reason = "symlink"
            else:
                try:
                    st = os.lstat(dpath)
                    if getattr(st, "st_file_attributes", 0) & 0x400:
                        skip = True
                        reason = "reparse_point"
                except (AttributeError, OSError):
                    pass

            if skip:
                excluded.append({"rel": drel, "reason": reason})
                pruned_dirs.append(dname)
                dirnames.remove(dname)

        if dir_rel:
            dir_children[dir_rel] = [(Path(dir_rel) / d).as_posix() for d in dirnames]

    # Bottom-up homogeneous subtree roll-up: collapse folders with 0 direct files whose
    # active non-empty children all belong to the exact same non-residual partition role.
    excluded_rels = {e["rel"] for e in excluded}
    non_empty_dirs: set[str] = {d for d, count in dir_direct_files.items() if count > 0} | (
        set(partition_roots.keys()) - {"residual"}
    )
    for d in sorted(dir_children, key=lambda rel: (-rel.count("/"), rel)):
        active_children = [
            c for c in dir_children[d]
            if c not in excluded_rels and c in non_empty_dirs
        ]
        if active_children:
            non_empty_dirs.add(d)
        if d in partition_roots or not active_children:
            continue
        if not all(c in partition_roots for c in active_children):
            continue
        child_roles = {partition_roots[c]["role"] for c in active_children}
        if len(child_roles) != 1:
            continue
        common_role = next(iter(child_roles))
        if common_role == "current":
            continue
        has_direct = dir_direct_files.get(d, 0) > 0
        if has_direct and common_role not in ("research_docs", "data", "transcripts"):
            continue
        merged_counts: dict[str, int] = {}
        merged_bytes = 0
        merged_licence = 0
        for c in active_children:
            cp = partition_roots.pop(c)
            merged_bytes += int(cp.get("bytes") or 0)
            merged_licence += int(cp.get("licence_files") or 0)
            for s, cnt in (cp.get("file_counts") or {}).items():
                merged_counts[s] = merged_counts.get(s, 0) + cnt
        if has_direct:
            direct_counts = dir_direct_counts.get(d, {})
            direct_bytes = int(dir_direct_bytes.get(d, 0) or 0)
            merged_bytes += direct_bytes
            for s, cnt in direct_counts.items():
                merged_counts[s] = merged_counts.get(s, 0) + cnt
            residual = partition_roots.get("residual")
            if residual is not None:
                residual["bytes"] = max(0, int(residual.get("bytes") or 0) - direct_bytes)
                res_counts = residual.get("file_counts") or {}
                for s, cnt in direct_counts.items():
                    rem = int(res_counts.get(s, 0)) - cnt
                    if rem > 0:
                        res_counts[s] = rem
                    else:
                        res_counts.pop(s, None)
            reasons_list = [
                f"mixed-parent conflict: direct files conflict with {len(active_children)} auto-classified {common_role} subfolder(s)"
            ]
        else:
            reasons_list = [
                f"homogeneous subtree roll-up ({len(active_children)} subfolders -> {common_role})"
            ]
        partition_roots[d] = {
            "key": d.replace("/", "__"),
            "subtrees": [d],
            "role": common_role,
            "suggestion_reasons": reasons_list,
            "licence_files": merged_licence,
            "file_counts": merged_counts,
            "bytes": merged_bytes,
            "exclude_globs": [],
            "conflict": bool(has_direct),
            "ambiguous": bool(has_direct),
            "auto_classified_children": sorted(active_children) if has_direct else [],
        }

    # Convert partition_roots to final partitions format
    partitions = {}
    for part in partition_roots.values():
        partitions[part["key"]] = part
    
    # Ensure residual exists
    if "residual" not in partitions:
        partitions["residual"] = {
            "key": "residual",
            "subtrees": [],
            "role": "current",
            "file_counts": {},
            "bytes": 0,
            "exclude_globs": [],
        }
    if root_role is not None:
        partitions["residual"]["role"] = root_role
        partitions["residual"].setdefault("suggestion_reasons", []).extend(root_reasons)
    
    # Build exclude_globs for each partition
    # First, collect all excluded directories and other partitions
    all_exclusions = []
    for excl in excluded:
        rel = str(excl.get("rel") or "").strip("/")
        if not rel:
            continue
        all_exclusions.append(rel)
        all_exclusions.append(rel + "/*")
    
    # Add other partition subtrees to residual exclusions
    for key, part in partitions.items():
        if key != "residual":
            subtree_root = part["subtrees"][0]
            all_exclusions.append(subtree_root)
            all_exclusions.append(subtree_root + "/*")
    
    # Sort all exclusions
    all_exclusions.sort()
    
    # Assign exclusions to partitions
    for key, part in partitions.items():
        if key == "residual":
            # Residual gets all exclusions
            part["exclude_globs"] = all_exclusions[:]
        else:
            # Other partitions get just their own subtree exclusions plus hygiene
            # Globs are relative to this partition's own root; it never excludes itself.
            prefix = part["subtrees"][0] + "/"
            part["exclude_globs"] = []
            for excl in excluded:
                if excl["rel"].startswith(prefix):
                    inner = excl["rel"][len(prefix):]
                    part["exclude_globs"].extend([inner, inner + "/*"])
            part["exclude_globs"].sort()

    # Sort file counts
    for part in partitions.values():
        part["file_counts"] = dict(sorted(part["file_counts"].items()))

    # Collect all file counts for archetype determination
    all_file_counts = {}
    for part in partitions.values():
        for suffix, count in part["file_counts"].items():
            all_file_counts[suffix] = all_file_counts.get(suffix, 0) + count

    # Archetype determination
    code_count = sum(all_file_counts.get(s, 0) for s in CODE_SUFFIXES)
    paper_count = sum(all_file_counts.get(s, 0) for s in (".pdf", ".tex", ".bib"))
    doc_count = sum(all_file_counts.get(s, 0) for s in (".md", ".txt"))
    total = code_count + paper_count + doc_count

    archetype = "notes_vault"
    if total > 0:
        if code_count / total >= 0.40:
            archetype = "software_engineering"
        elif paper_count / total >= 0.40:
            archetype = "academic_literature"
        elif code_count / total >= 0.10 and paper_count / total >= 0.10:
            archetype = "research_lab"

    # Stratum assignment
    for part in partitions.values():
        role = part["role"]
        part["stratum"] = stratum_for(role, part["file_counts"], archetype)
        purposes = {'current': 'own-current', 'legacy': 'own-legacy', 'docs': 'own-docs',
                    'third_party': 'third-party', 'research_docs': 'research-docs', 'data': 'data',
                    'transcripts': 'logs/transcripts', 'external_reference': 'third-party'}
        reasons = part.pop('suggestion_reasons', ['residual content; ownership requires review'])
        licence_files = part.pop('licence_files', 0)
        # A labelling policy, never a gate (owner decision 2026-11-19): a source without a licence file is
        # still ingested, copied and graphed like any other. It is only kept out of what is published as our
        # own work, where it is cited. So these two fields are informational: they do not change `accepted`,
        # the trust tier or what apply() ingests.
        licence = 'not_applicable' if role not in LICENCE_ROLES else ('found' if licence_files else 'none_found')
        if licence == 'none_found':
            reasons = reasons + ['no licence file found; ingested and copied as usual, cited and not published as our own work']
        part['suggestion'] = dict(purpose=purposes[role], reasons=reasons, accepted=False,
                                  publication='reference' if role in REFERENCE_ROLES else 'own', licence=licence,
                                  licence_files=licence_files,
                                  conflict=bool(part.get('conflict', False)),
                                  ambiguous=bool(part.get('ambiguous', False)),
                                  auto_classified_children=list(part.get('auto_classified_children') or []))

    # Finalize partitions list
    partitions_list = sorted(partitions.values(), key=lambda x: x["key"])

    # Existing graph ID
    existing_graph_id = None
    if catalog:
        root_key_norm = os.path.normcase(str(root))
        for graph in catalog.graphs():
            if graph["root_key"] == root_key_norm:
                existing_graph_id = graph["graph_id"]
                break

    # Plan assembly
    plan_dict = {
        "plan_version": PLAN_VERSION,
        "root": str(root),
        "archetype": archetype,
        "partitions": partitions_list,
        "excluded": sorted({e['rel']:e for e in excluded}.values(), key=lambda x: x["rel"]),
        "unsupported_by_suffix": dict(sorted(unsupported_by_suffix.items())),
        "manual_steps": sorted(manual_steps, key=lambda x: x["dir"]),
        "existing_graph_id": existing_graph_id,
        "geographer_version": __version__,
        "shared_survey_fingerprint": inventory['fingerprint'],
        "inventory_fingerprint": digest(inventory['entries']),
        "credential_refusals": {"count": len(credential_refusals), "paths": sorted(credential_refusals)},
        "role_policy": role_policy(),
    }

    # Add plan_id
    plan_dict["plan_id"] = digest({k: v for k, v in plan_dict.items() if k not in ("plan_id", "existing_graph_id")})

    return plan_dict


def validate_role_overrides(plan: dict, approved_keys: set, role_overrides) -> dict:
    """Overrides are a person's correction of a suggested role: known parts, known roles, nothing else."""
    if role_overrides in (None, {}):
        return {}
    if not isinstance(role_overrides, dict):
        raise ValueError('role_overrides must be an object of part key to role')
    keys = {p['key'] for p in plan['partitions']}
    clean = {}
    for key, role in role_overrides.items():
        if key not in keys:
            raise ValueError(f'role_overrides names an unknown part: {str(key)[:80]!r}')
        if role not in ROLES:
            raise ValueError(f'Unknown role {str(role)[:40]!r}; choose one of {", ".join(ROLES)}')
        if key in approved_keys:
            clean[key] = role
    return clean


def apply(catalog, plan: dict, *, approved_keys: set[str], inventory=None, role_overrides=None) -> list[dict]:
    """Apply an approved plan to ingest partitions.

    `role_overrides` maps a part key to the role a person chose instead of the suggested one. The part is
    ingested the same way; only its federation stratum (role, trust tier, modality) follows the chosen role."""
    overrides = validate_role_overrides(plan, approved_keys, role_overrides)
    # Rescan and check staleness
    if inventory is not None:folder_inventory.check_current(Path(plan['root']).resolve(), inventory)
    new_plan = scan(plan["root"], inventory=inventory)
    if plan["plan_id"] != new_plan["plan_id"]:
        raise ValueError("PLAN_STALE: the folder changed since the plan was made; scan again")

    results = []
    root_path = Path(plan["root"])
    root_label = root_path.name

    for partition in plan["partitions"]:
        key = partition["key"]
        if key not in approved_keys:
            continue

        subtrees = partition["subtrees"]
        if key == "residual":
            part_root = root_path
            label = root_label
        else:
            part_root = root_path / subtrees[0]
            label = f"{root_label}/{subtrees[0]}"

        repo = source.Repository.from_directory(
            part_root,
            label,
            exclude_globs=tuple(partition["exclude_globs"])
        )
        raw_bytes = sum(len(b) for b in repo.files.values())
        peak_estimated = 100 * 1024 * 1024 + 20 * raw_bytes
        if shutil.disk_usage(catalog.path.parent).free - peak_estimated < DISK_RESERVE_BYTES:
            raise ValueError("DISK_RESERVE: estimated peak write would leave less than 5 GiB")
        report = catalog.import_project(part_root, repo, label=label, decision="keep_separate")
        stratum = partition["stratum"]
        if key in overrides:
            stratum = stratum_for(overrides[key], partition["file_counts"], plan["archetype"])
        catalog.set_stratum(
            report["graph_id"],
            stratum["role"],
            stratum["trust_tier"],
            stratum["modality"]
        )
        results.append({
            "key": key,
            "graph_id": report["graph_id"],
            "root": str(part_root),
            "snapshot_id": report["ingestion"]["snapshot_id"],
            "role": stratum["role"],
            "role_suggested": partition["role"],
        })

    return results
