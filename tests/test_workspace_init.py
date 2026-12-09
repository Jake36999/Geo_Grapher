"""geographer init-workspace: disjoint partitions, hygiene sieve, archetype, plan/apply (workspace-init-v1)."""
import json
import os
import sys
from pathlib import Path

import pytest

from geographer.graph_catalog import GraphCatalog
from geographer.workspace_init import PLAN_VERSION, apply, scan


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "ws"
    files = {
        "src/a.py": "def a():\n    return 1\n",
        "src/old/b.py": "def b():\n    return 2\n",
        "docs/guide.md": "# Guide\nRead me.\n",
        "legacy/old.py": "def legacy():\n    return 0\n",
        "legacy/docs/x.md": "# X\n",
        "node_modules/z.js": "var z=1;\n",
        ".venv/lib/site.py": "x=1\n",
        "build/out.py": "x=2\n",
        "src/__pycache__/a.cpython-311.pyc": "",
        "papers/p.pdf": "%PDF-1.4",
        "data.csv": "a,b\n",
        "README.md": "# Workspace\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def keyed(plan):
    return {p["key"]: p for p in plan["partitions"]}


def test_scan_proposes_disjoint_partitions_and_excludes_noise(tree):
    plan = scan(tree)
    assert plan["plan_version"] == PLAN_VERSION == "workspace-init-v1"
    parts = keyed(plan)
    assert set(parts) == {"residual", "docs", "legacy", "src__old", "papers"}
    assert parts["legacy"]["subtrees"] == ["legacy"] and parts["legacy"]["role"] == "legacy"
    assert parts["legacy"]["stratum"] == {"role": "legacy", "trust_tier": "bronze", "modality": "code"}
    assert parts["docs"]["stratum"] == {"role": "docs", "trust_tier": "silver", "modality": "doc"}
    assert parts["residual"]["subtrees"] == [] and parts["residual"]["stratum"]["trust_tier"] == "gold"
    excluded = {e["rel"]: e["reason"] for e in plan["excluded"]}
    assert {"node_modules", ".venv", "build", "src/__pycache__"} <= set(excluded)
    subtrees = [s for p in plan["partitions"] for s in p["subtrees"]]
    assert all(not a.startswith(b + "/") for a in subtrees for b in subtrees if a != b)
    assert [p["key"] for p in plan["partitions"]] == sorted(p["key"] for p in plan["partitions"])


def test_legacy_docs_fold_into_legacy(tree):
    parts = keyed(scan(tree))
    assert "legacy__docs" not in parts and parts["legacy"]["file_counts"] == {".md": 1, ".py": 1}


def test_residual_excludes_other_partitions_and_hygiene(tree):
    globs = set(keyed(scan(tree))["residual"]["exclude_globs"])
    assert {"legacy", "legacy/*", "docs", "docs/*", "src/old", "src/old/*", "build", "build/*"} <= globs


def test_counts_unsupported_and_manual_paper_step(tree):
    plan = scan(tree)
    assert plan["unsupported_by_suffix"].get(".csv") == 1 and ".pdf" not in plan["unsupported_by_suffix"]
    step = plan["manual_steps"][0]
    assert step["kind"] == "paper_corpus" and step["dir"] == "papers" and step["pdf_count"] == 1
    assert "--dry-run" in step["command"] and "run_pipeline.py" in step["command"]
    assert keyed(plan)["papers"]["file_counts"].get(".pdf") == 1


@pytest.mark.parametrize("files,archetype", [
    ({"a.py": "x=1\n", "b.md": "# b\n"}, "software_engineering"),
    ({"a.pdf": "%PDF", "b.pdf": "%PDF", "c.md": "# c\n"}, "academic_literature"),
    ({"a.py": "x=1\n", "a.pdf": "%PDF", **{f"n{i}.md": "# n\n" for i in range(6)}}, "research_lab"),
    ({f"n{i}.md": "# n\n" for i in range(5)}, "notes_vault"),
    ({}, "notes_vault"),
])
def test_archetype_rule(tmp_path, files, archetype):
    root = tmp_path / "w"; root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    assert scan(root)["archetype"] == archetype


def test_plan_is_deterministic_and_has_stable_id(tree):
    a, b = scan(tree), scan(tree)
    assert a == b and len(a["plan_id"]) == 64


def test_plain_init_writes_plan_and_ingests_nothing(tree, tmp_path, monkeypatch):
    from geographer import cli
    out = tmp_path / "p.json"
    monkeypatch.setattr(sys, "argv", ["geographer", "init-workspace", "--root", str(tree), "--catalog", str(tmp_path / "c.sqlite"), "--plan-out", str(out)])
    cli.main()
    assert json.loads(out.read_text(encoding="utf-8"))["plan_version"] == "workspace-init-v1"
    assert GraphCatalog(tmp_path / "c.sqlite").graphs() == []


def test_apply_creates_one_graph_per_partition_with_strata(tree, tmp_path):
    catalog = GraphCatalog(tmp_path / "c.sqlite"); plan = scan(tree)
    reports = apply(catalog, plan, approved_keys={p["key"] for p in plan["partitions"]})
    assert len(reports) == 5 and len(catalog.graphs()) == 5
    residual = next(g for g in catalog.graphs() if Path(g["root_path"]) == tree.resolve())
    profile = json.loads(residual["profile_json"])
    assert "legacy" in profile["exclude_globs"] and profile["stratum"]["trust_tier"] == "gold"
    legacy = next(r for r in reports if r["key"] == "legacy")
    assert json.loads(catalog.graph(legacy["graph_id"])["profile_json"])["stratum"]["trust_tier"] == "bronze"


def test_apply_only_ingests_approved_keys(tree, tmp_path):
    catalog = GraphCatalog(tmp_path / "c.sqlite")
    reports = apply(catalog, scan(tree), approved_keys={"docs"})
    assert [r["key"] for r in reports] == ["docs"] and len(catalog.graphs()) == 1


def test_apply_refuses_stale_plan(tree, tmp_path):
    plan = scan(tree); (tree / "src" / "c.py").write_text("x=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="^PLAN_STALE"):
        apply(GraphCatalog(tmp_path / "c.sqlite"), plan, approved_keys={"residual"})


def test_scan_marks_already_registered_root(tree, tmp_path):
    catalog = GraphCatalog(tmp_path / "c.sqlite"); plan = scan(tree)
    apply(catalog, plan, approved_keys={"residual"})
    assert scan(tree, catalog)["existing_graph_id"] is not None and scan(tree)["existing_graph_id"] is None


def test_symlinked_directory_is_excluded(tree, tmp_path):
    target = tmp_path / "elsewhere"; target.mkdir(); (target / "e.py").write_text("x=1\n", encoding="utf-8")
    try:
        os.symlink(target, tree / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    excluded = {e["rel"]: e["reason"] for e in scan(tree)["excluded"]}
    assert excluded.get("linked") in {"symlink", "reparse_point"}


def test_scan_rejects_missing_root(tmp_path):
    with pytest.raises(ValueError):
        scan(tmp_path / "nope")


def test_partition_globs_are_relative_to_their_own_root(tree):
    (tree / "legacy" / "build").mkdir(); (tree / "legacy" / "build" / "gen.py").write_text("x=1\n", encoding="utf-8")
    legacy = keyed(scan(tree))["legacy"]
    assert legacy["exclude_globs"] == ["build", "build/*"]


def test_homogeneous_nested_papers_and_third_party_roll_up_bottom_up(tmp_path):
    root = tmp_path / "rollup"
    for rel, content in {
        "papers/2024/a.pdf": "%PDF-1.4\n",
        "papers/2025/sub/b.pdf": "%PDF-1.4\n",
        "third_party/lib_a/LICENSE": "MIT\n",
        "third_party/lib_a/a.py": "x=1\n",
        "third_party/lib_b/LICENSE": "MIT\n",
        "third_party/lib_b/b.py": "y=2\n",
        "design/guide.md": "# Own Guide\n",
        "design/refs/p1.pdf": "%PDF-1.4\n",
        "design/refs/p2.pdf": "%PDF-1.4\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    parts = keyed(scan(root))
    assert "papers" in parts
    assert parts["papers"]["subtrees"] == ["papers"]
    assert parts["papers"]["role"] == "research_docs"
    assert parts["papers"]["file_counts"] == {".pdf": 2}
    assert not any(k.startswith("papers__") for k in parts)

    assert "third_party" in parts
    assert parts["third_party"]["subtrees"] == ["third_party"]
    assert parts["third_party"]["role"] == "third_party"
    assert not any(k.startswith("third_party__") for k in parts)

    # Mixed parent with direct own-file keeps its own file in residual while refs stay distinct.
    assert "design" not in parts
    assert "design__refs" in parts
    assert parts["residual"]["file_counts"].get(".md") == 1


def test_apply_enforces_disk_reserve(tree, tmp_path, monkeypatch):
    import geographer.workspace_init as wi
    from collections import namedtuple
    Usage = namedtuple("Usage", ["total", "used", "free"])
    catalog = GraphCatalog(tmp_path / "c.sqlite")
    plan = scan(tree)
    monkeypatch.setattr(wi.shutil, "disk_usage", lambda _p: Usage(10**11, 9**11, wi.DISK_RESERVE_BYTES - 1))
    with pytest.raises(ValueError, match="^DISK_RESERVE"):
        apply(catalog, plan, approved_keys={"docs"})


def test_root_hygiene_never_emits_wildcard_and_design_theory_conflict_escalates(tmp_path):
    root = tmp_path / "techno"
    for rel, content in {
        "Design Theory/Raw reading list suggestion printout.md": "# Reading list ideas\n",
        "Design Theory/academic research papers/p1.pdf": "%PDF-1.4\n",
        "Design Theory/academic research papers/p2.pdf": "%PDF-1.4\n",
        "Design Theory/Reading List/p3.pdf": "%PDF-1.4\n",
        "archive/old_notes.txt": "legacy dump\n",
        "node_modules/pkg/index.js": "module.exports = 1;\n",
        "output/phase67-gates/fake_bundle_01.py": "# build output\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    plan = scan(root)
    excluded_rels = {e["rel"] for e in plan["excluded"]}
    assert "" not in excluded_rels
    assert {"node_modules", "output"} <= excluded_rels

    parts = keyed(plan)
    residual_globs = set(parts["residual"]["exclude_globs"])
    assert "" not in residual_globs
    assert "/*" not in residual_globs
    assert {"node_modules", "node_modules/*", "output", "output/*", "Design Theory", "Design Theory/*"} <= residual_globs

    # Design Theory escalates as 1 conflicting parent card with 0 child cards emitted.
    assert "Design Theory" in parts
    assert not any(k.startswith("Design Theory__") for k in parts)
    dt = parts["Design Theory"]
    assert dt["conflict"] is True
    assert dt["ambiguous"] is True
    assert dt["auto_classified_children"] == [
        "Design Theory/Reading List",
        "Design Theory/academic research papers",
    ]
    assert dt["suggestion"]["conflict"] is True
    assert dt["suggestion"]["auto_classified_children"] == dt["auto_classified_children"]
    assert dt["file_counts"] == {".md": 1, ".pdf": 3}

    # archive without README flags ambiguous=True.
    assert parts["archive"]["ambiguous"] is True


def test_a_root_that_is_itself_a_partition_gets_sane_globs(tmp_path):
    """Slice finding #1 edge (V3 closeout 2026-12-09): when the scanned root's own name is a
    role signal (an 'archive' folder), the root starts a partition with subtree ''. No glob
    may be '' or '/*', and hygiene exclusions must still apply inside that partition."""
    root = tmp_path / "archive"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (root / "main.py").write_text("print(1)\n", encoding="utf-8")
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "index.js").write_text("1\n", encoding="utf-8")
    plan = scan(root)
    for part in plan["partitions"]:
        assert "" not in part["exclude_globs"] and "/*" not in part["exclude_globs"], part
    assert all(p["subtrees"] != [""] for p in plan["partitions"])      # the root is the residual
    residual = keyed(plan)["residual"]
    assert residual["role"] == "legacy" and "node_modules" in residual["exclude_globs"]
    assert residual["file_counts"] == {".py": 2}
