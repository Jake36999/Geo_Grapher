"""The plugin contract this Geo-Grapher offers a Librarian Core (Librarian AM-03, contract 5).

A library's Core probes it after the service is ready (`GET /api/contract`, with the
per-library token) and checks it against its own contract version and range, instead of
trusting a plugin state sent to it. `geographer contract` prints the same manifest, so an
install can be checked without starting a service.
"""
from __future__ import annotations

from typing import Any

from . import __version__

CONTRACT_VERSION = "1"
# Librarian Core releases this Geo-Grapher is built and tested against.
CORE_VERSION_RANGE = ">=3.0.0,<4.0.0"
CAPABILITIES = ("graph_mcp", "graph_ui", "paper_corpus", "code_graphs", "workspace_init",
                "folder_review", "library_papers")


def manifest() -> dict[str, Any]:
    """This build's plugin manifest, in the shape Librarian's `evaluate_handshake` reads."""
    return {"plugin_id": "geo-grapher", "plugin_version": __version__, "kind": "sidecar",
            "contract_version": CONTRACT_VERSION, "core_version_range": CORE_VERSION_RANGE,
            "library_types": [], "capabilities": list(CAPABILITIES),
            "transports": ["stdio", "http"], "mcp_path": "/mcp"}
