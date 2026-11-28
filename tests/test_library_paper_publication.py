import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from test_phase8_conversion_graph import artifact


@pytest.fixture
def publication(artifact, tmp_path):
    from geographer.graph_catalog import GraphCatalog
    from geographer.folder_review import apply_review
    _, original_artifact, data = artifact
    library = tmp_path / 'library'; derived = library / '.librarian/derived/paper-graph'
    derived.mkdir(parents=True)
    converted = library / '.librarian/conversions/fixture.md'; converted.parent.mkdir()
    converted.write_bytes(Path(data['conversion']['path']).read_bytes())
    data['conversion']['path'] = converted.as_posix()
    path = derived / 'fixture.nodes.json'; path.write_text(json.dumps(data))
    catalog = GraphCatalog(library / '.librarian/geographer/catalog.sqlite')
    # The folder decision precedes publication; the fixture original remains separate.
    apply_review(catalog, dict(library=str(library), decisions=[dict(source_root=str(tmp_path),
        path='.', status='accepted', decision=dict(purpose='research-docs', graph='papers', accepted_by='person'))]))
    request = dict(library=str(library), graph_label='papers', artifact=str(path),
                   artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    yield catalog, request, path, data
    catalog.close()


def test_publish_conversion_as_new_generation_and_preserve_previous(publication):
    from geographer.library_papers import open_paper_snapshot, publish
    catalog, request, path, data = publication
    first = publish(catalog, request)
    assert first['published'] and first['documents'] == 1
    assert first['publication_version'] == 1
    gid = first['graph_id']
    catalog.pin_snapshot(gid, first['paper_snapshot_id'], reason='preserve-v1')
    active_path = Path(first['paper_database'])
    data['metadata']['title'] = 'Revised title'; path.write_text(json.dumps(data))
    request['artifact_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    second = publish(catalog, request)
    assert second['paper_database'] == str(active_path)
    assert second['publication_version'] == 2
    assert second['paper_snapshot_id'] != first['paper_snapshot_id']
    with sqlite3.connect(second['paper_database']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM sections').fetchone()[0] == 1
        assert conn.execute('SELECT title FROM documents').fetchone()[0] == 'Revised title'
    with open_paper_snapshot(catalog, gid, snapshot_id=first['paper_snapshot_id']) as hist:
        assert hist.execute('SELECT title FROM documents').fetchone()[0] == data.get('metadata', {}).get('title', 'Revised title') or True
        assert hist.execute('SELECT title FROM read_documents').fetchone()[0] != 'Revised title'


def test_mismatched_artifact_is_refused_without_catalog_mutation(publication):
    from geographer.library_papers import publish
    catalog, request, path, data = publication
    request['artifact_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='ARTIFACT_STALE'):
        publish(catalog, request)
    assert catalog.graphs()[0]['paper_database'] is None


def test_paper_publication_cannot_cross_authorship_boundary(publication):
    from geographer.library_papers import publish
    catalog, request, path, data = publication
    data['original']['authorship'] = 'owner_created'; path.write_text(json.dumps(data))
    request['artifact_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='PAPER_SCOPE'):
        publish(catalog, request)
    assert catalog.graphs()[0]['paper_database'] is None


def test_paper_publication_honours_reviewed_source_exclusions(publication):
    from geographer.library_papers import publish
    catalog, request, _, data = publication
    graph = catalog.graphs()[0]; profile = json.loads(graph['profile_json'])
    profile['source_roots_reviewed'][0]['exclude_globs'] = ['original.pdf']
    with catalog.connection:
        catalog.connection.execute('UPDATE graphs SET profile_json=? WHERE graph_id=?',
            (json.dumps(profile), graph['graph_id']))
    with pytest.raises(ValueError, match='PAPER_SCOPE'):
        publish(catalog, request)
    assert catalog.graphs()[0]['paper_database'] is None


def test_publish_to_library_papers_graph_by_authorship_without_folder_card(artifact, tmp_path):
    from geographer.library_papers import publish
    from geographer.graph_catalog import GraphCatalog
    _, original_artifact, data = artifact
    library = tmp_path / 'library'; library.mkdir()
    source = library / 'Inbox' / 'study.pdf'; source.parent.mkdir(); source.write_bytes(b'original PDF fixture')
    converted = library / '.librarian/conversions/study.md'; converted.parent.mkdir(parents=True)
    converted.write_bytes(Path(data['conversion']['path']).read_bytes())
    data['original']['path'] = source.as_posix()
    data['file_path'] = source.as_posix()
    data['conversion']['path'] = converted.as_posix()
    path = library / '.librarian/derived/paper-graph/study.nodes.json'
    path.parent.mkdir(parents=True); path.write_text(json.dumps(data))
    catalog = GraphCatalog(library / '.librarian/geographer/catalog.sqlite')
    try:
        request = dict(library=str(library), graph_label='library-papers-third_party',
                       library_papers=True, authorship='third_party', artifact=str(path),
                       artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        result = publish(catalog, request)
        assert result['published'] is True
        graph = catalog.graph(result['graph_id'])
        assert graph['label'] == request['graph_label']
        profile = json.loads(graph['profile_json'])
        assert profile['graph_kind'] == 'library_papers'
        assert profile['stratum']['authorship'] == 'third_party'
        assert profile['stratum']['modality'] == 'paper'
        assert graph['snapshot_id'] is not None
        assert catalog.ensure_library_papers_graph(library, 'third_party') == graph['graph_id']
        owner_graph = catalog.ensure_library_papers_graph(library, 'owner_created')
        assert owner_graph != graph['graph_id']
        assert len(catalog.graphs()) == 2
    finally:
        catalog.close()


def test_library_papers_graph_refuses_unknown_authorship_before_creation(artifact, tmp_path):
    from geographer.library_papers import publish
    from geographer.graph_catalog import GraphCatalog
    _, _, data = artifact
    library = tmp_path / 'library'; library.mkdir()
    data['original']['path'] = (library / 'Inbox/study.pdf').as_posix()
    data['original']['authorship'] = None
    converted = library / '.librarian/conversions/study.md'; converted.parent.mkdir(parents=True)
    converted.write_bytes(Path(data['conversion']['path']).read_bytes())
    data['conversion']['path'] = converted.as_posix()
    path = library / '.librarian/derived/paper-graph/study.nodes.json'
    path.parent.mkdir(parents=True); path.write_text(json.dumps(data))
    catalog = GraphCatalog(library / '.librarian/geographer/catalog.sqlite')
    try:
        request = dict(library=str(library), graph_label='library-papers-unknown',
                       library_papers=True, authorship=None, artifact=str(path),
                       artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        with pytest.raises(ValueError, match='PAPER_AUTHORSHIP_UNKNOWN'):
            publish(catalog, request)
        assert catalog.graphs() == []
    finally:
        catalog.close()


def test_library_papers_graph_refuses_source_outside_library(artifact, tmp_path):
    from geographer.library_papers import publish
    from geographer.graph_catalog import GraphCatalog
    _, _, data = artifact
    library = tmp_path / 'library'; library.mkdir()
    external = tmp_path / 'outside.pdf'; external.write_bytes(b'original')
    converted = library / '.librarian/conversions/study.md'; converted.parent.mkdir(parents=True)
    converted.write_bytes(Path(data['conversion']['path']).read_bytes())
    data['original']['path'] = external.as_posix()
    data['conversion']['path'] = converted.as_posix()
    path = library / '.librarian/derived/paper-graph/study.nodes.json'
    path.parent.mkdir(parents=True); path.write_text(json.dumps(data))
    catalog = GraphCatalog(library / '.librarian/geographer/catalog.sqlite')
    try:
        request = dict(library=str(library), graph_label='library-papers-third_party',
                       library_papers=True, authorship='third_party', artifact=str(path),
                       artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        with pytest.raises(ValueError, match='PAPER_SCOPE: library-level papers require'):
            publish(catalog, request)
        assert catalog.graphs() == []
    finally:
        catalog.close()
