"""Check that every endpoint the API client calls exists in the stored OpenAPI specs.

The specs live in ``docs/`` (one per supported RomM release). Endpoints Bifrost
only uses on newer servers are listed in ``MIN_VERSION`` and checked against the
specs from that release on.
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "bifrost" / "api" / "client.py"
SPECS = {
    "5.1.0": ROOT / "docs" / "openapi_5.1.0.json",
    "5.4.1": ROOT / "docs" / "openapi_5.4.1.json",
    "5.5.2": ROOT / "docs" / "openapi_5.5.2.json",
}
ORDER = list(SPECS)

# (METHOD, spec path) -> first spec version that has it. Anything not listed
# must exist in every stored spec.
MIN_VERSION: dict[tuple[str, str], str] = {}

REQUEST_METHODS = {"_request", "_request_json", "_request_bytes"}


def _path_template(node: ast.expr) -> str | None:
    """Return an endpoint literal with f-string fields turned into ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def _client_calls() -> set[tuple[str, str]]:
    calls: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(CLIENT.read_text())):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr in REQUEST_METHODS:
            method_node, path_node = node.args[0], node.args[1]
        elif func.attr in {"get", "post", "put", "patch", "delete"}:
            method_node, path_node = ast.Constant(func.attr.upper()), node.args[0]
        else:
            continue
        if not (isinstance(method_node, ast.Constant) and isinstance(method_node.value, str)):
            continue
        path = _path_template(path_node)
        if path and path.startswith("/api/"):
            calls.add((method_node.value.upper(), path))
    return calls


def _spec_operations(version: str) -> set[tuple[str, str]]:
    paths = json.loads(SPECS[version].read_text())["paths"]
    return {
        (method.upper(), re.sub(r"\{[^}]+\}", "{}", path))
        for path, item in paths.items()
        for method in item
        if method in {"get", "post", "put", "patch", "delete"}
    }


CALLS = sorted(_client_calls())


def test_extractor_finds_calls() -> None:
    # Guards the extractor itself: a refactor that hides calls would pass silently.
    assert len(CALLS) >= 20
    assert ("POST", "/api/sync/negotiate") in CALLS


@pytest.mark.parametrize("version", ORDER)
@pytest.mark.parametrize(("method", "path"), CALLS)
def test_endpoint_in_spec(method: str, path: str, version: str) -> None:
    first = MIN_VERSION.get((method, path), ORDER[0])
    if ORDER.index(version) < ORDER.index(first):
        pytest.skip(f"used only on RomM {first}+")
    assert (method, path) in _spec_operations(version), (
        f"{method} {path} is not in the RomM {version} spec"
    )


LIVE_URL = os.environ.get("BIFROST_OPENAPI_URL")


@pytest.mark.skipif(not LIVE_URL, reason="set BIFROST_OPENAPI_URL to check a running RomM")
@pytest.mark.parametrize(("method", "path"), CALLS)
def test_endpoint_in_live_spec(method: str, path: str) -> None:
    """Opt-in: same check against the openapi.json of a real server."""
    assert LIVE_URL
    paths = httpx.get(LIVE_URL, timeout=30).raise_for_status().json()["paths"]
    live = {
        (m.upper(), re.sub(r"\{[^}]+\}", "{}", p))
        for p, item in paths.items()
        for m in item
        if m in {"get", "post", "put", "patch", "delete"}
    }
    assert (method, path) in live, f"{method} {path} is not in the live spec"


# Client model -> response/request schema in the spec.
MODEL_SCHEMAS: dict[str, str] = {
    "PlatformSummary": "PlatformSchema",
    "RomSummary": "SimpleRomSchema",
    "DeviceSyncSchema": "DeviceSyncSchema",
    "SaveSummary": "SaveSchema",
    "StateSummary": "StateSchema",
    "SyncOperationSchema": "SyncOperationSchema",
    "SyncNegotiatePayload": "SyncNegotiatePayload",
    "SyncNegotiateResponse": "SyncNegotiateResponse",
    "SyncSessionSchema": "SyncSessionSchema",
    "SyncCompletePayload": "SyncCompletePayload",
    "SyncCompleteResponse": "SyncCompleteResponse",
    "ClientSaveState": "ClientSaveState",
    "DeviceCreatePayload": "DeviceCreatePayload",
    "DeviceUpdatePayload": "DeviceUpdatePayload",
    "StatsReturn": "StatsReturn",
}

# Model fields that are not in the spec of older releases. They are optional in
# the model, so older servers simply omit them.
FIELD_MIN_VERSION: dict[tuple[str, str], str] = {
    ("StateSummary", "content_hash"): "5.5.2",
    ("SyncNegotiateResponse", "total_delete"): "5.5.2",
}
# Filled in by Bifrost, never sent or received.
LOCAL_FIELDS: dict[str, set[str]] = {"RomSummary": {"game_files"}}


@pytest.mark.parametrize("version", ORDER)
@pytest.mark.parametrize("model_name", MODEL_SCHEMAS)
def test_model_fields_exist_in_spec(model_name: str, version: str) -> None:
    from bifrost.api import models

    schemas = json.loads(SPECS[version].read_text())["components"]["schemas"]
    spec_fields = set(schemas[MODEL_SCHEMAS[model_name]]["properties"])
    fields = set(getattr(models, model_name).model_fields) - LOCAL_FIELDS.get(model_name, set())
    for field in list(fields):
        first = FIELD_MIN_VERSION.get((model_name, field))
        if first and ORDER.index(version) < ORDER.index(first):
            fields.discard(field)
    assert not fields - spec_fields, (
        f"{model_name} has fields missing from {MODEL_SCHEMAS[model_name]} in RomM {version}: "
        f"{sorted(fields - spec_fields)}"
    )
