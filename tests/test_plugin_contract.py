"""The plugin contract a Librarian Core checks before trusting this service (Librarian AM-03,
contract 5, 2026-12-10): one manifest, served to the token holder and printed by the CLI."""
import json
import subprocess
import sys

import geographer
from geographer.contract import CONTRACT_VERSION, manifest

from test_per_library_service import TOKEN, _client


def test_manifest_names_this_build_and_the_core_range():
    m = manifest()
    assert m["plugin_id"] == "geo-grapher" and m["kind"] == "sidecar"
    assert m["plugin_version"] == geographer.__version__
    assert m["contract_version"] == CONTRACT_VERSION == "1"
    assert m["core_version_range"].startswith(">=3.0.0")
    assert m["mcp_path"] == "/mcp" and "graph_mcp" in m["capabilities"]


def test_the_contract_route_is_token_guarded_like_every_route(tmp_path):
    client, catalog = _client(tmp_path, access_token=TOKEN)
    try:
        assert client.get("/api/contract").status_code == 401
        reply = client.get("/api/contract", headers={"X-Geo-Token": TOKEN})
        assert reply.status_code == 200 and reply.json() == manifest()
    finally:
        catalog.close()


def test_the_cli_prints_the_same_manifest():
    out = subprocess.run([sys.executable, "-m", "geographer.cli", "contract"], capture_output=True,
                         text=True, timeout=120, check=True)
    assert json.loads(out.stdout) == manifest()
