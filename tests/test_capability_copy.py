"""Scene copying uses the real save API and isolated user data; no model calls."""
import copy
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from impl.core import capability_store, materials_store
from impl.server import service
from impl.server.app import create_app

PROJECT = "llm_probe_loop"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def scene_app(tmp_path, monkeypatch):
    monkeypatch.delenv("VERIFIER_INSTANCE_ID", raising=False)
    root = tmp_path / "impl"
    monkeypatch.setattr(capability_store, "ROOT", root)
    monkeypatch.setattr(materials_store, "ROOT", root)
    package = root / "projects" / PROJECT
    package.mkdir(parents=True)
    (package / "materials.yaml").write_text("stores: [capability_map]\n", encoding="utf-8")
    monkeypatch.setattr(service, "projects", lambda: {"projects": [PROJECT]})
    materials_store.save_material(PROJECT, "guide", content="Shared source", title="Guide")
    registry = capability_store.store_path(PROJECT).with_name("knowledge_sources.json")
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"trace-demo": {"type": "agno", "config": {
        "base_url": "http://127.0.0.1:7777", "timeout_seconds": 15,
    }}}), encoding="utf-8")
    source = {
        "capability": "Answer questions using {material://llm_probe_loop/guide}",
        "criterion": "  Preserve requirement text.\n",
        "description": "Background", "downstream": ["consumer"],
        "service": {"url": "http://127.0.0.1:18000/answer", "method": "POST",
                    "timeout_seconds": 90, "headers": {"Authorization": "${BIZ_TOKEN}"},
                    "response_mode": "sse_last_frame", "start_hint": "start target"},
        "mock_body": {"query": "{query}", "null_value": None, "empty_list": [], "empty_object": {},
                      "raw_text": "user-defined business key", "nested": [{"nothing": None}]},
        "business_failure": {"http_status": [503], "body": {"pointer": "/code", "values": ["ERR"]}},
        "business_trace": {"source": "trace-demo", "bindings": {
            "session_id": {"source": "request", "pointer": "/body/session_id"},
            "user_id": {"source": "request", "pointer": "/body/user_id"},
            "business_trace_id": {"source": "response", "pointer": "/trace_id"},
        }},
        "axes": [{"type": "expectations", "enabled": True, "description": ""},
                 {"type": "blocking", "enabled": True, "description": ""},
                 {"type": "fulfillment", "enabled": True, "description": "Check delivery"},
                 {"type": "carryability", "enabled": False, "description": "Keep disabled note"}],
    }
    saved = service.save_capability({"project": PROJECT, "name": "source", "entry": source, "create_only": True})
    app = create_app()
    return app, saved["entry"]


def test_copy_api_roundtrip_and_duplicate_rejection(scene_app):
    app, source = scene_app
    with TestClient(app) as client:
        listed = client.post("/api/capabilities", json={"project": PROJECT}).json()
        assert listed["capabilities"]["source"] == source
        overview = client.post("/api/materials", json={"project": PROJECT}).json()
        section = next(s for s in overview["sections"] if s["kind"] == "capability_map")
        assert section["capabilities"]["source"] == source
        entry = copy.deepcopy(source)
        entry["service"]["url"] = "http://127.0.0.1:18001/variant"
        payload = {"project": PROJECT, "name": "source-copy", "entry": entry, "create_only": True}
        response = client.post("/api/capability/save", json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["entry"] == entry
        before = capability_store.store_path(PROJECT).read_bytes()
        for name in ("source", "source-copy"):
            response = client.post("/api/capability/save", json={**payload, "name": name})
            assert response.status_code == 409
            assert "已存在" in response.json()["error"]
            assert capability_store.store_path(PROJECT).read_bytes() == before
        payload["create_only"] = False
        payload["entry"]["capability"] = "Edited copy"
        assert client.post("/api/capability/save", json=payload).status_code == 200
        stored = capability_store.load_capability_map(PROJECT)
        assert stored["source"] == source
        assert stored["source-copy"]["capability"] == "Edited copy"
        assert stored["source-copy"]["mock_body"] == source["mock_body"]
        invalid = {**payload, "name": "invalid-copy", "create_only": True, "entry": {**source, "boundary": "obsolete"}}
        assert client.post("/api/capability/save", json=invalid).status_code != 200
        assert "invalid-copy" not in capability_store.load_capability_map(PROJECT)


def test_concurrent_creates_do_not_overwrite_or_lose_scenes(scene_app):
    _, source = scene_app
    gate = threading.Barrier(4)

    def create(name):
        gate.wait(timeout=10)
        try:
            capability_store.save_capability(PROJECT, name, source, create_only=True)
            return "created"
        except capability_store.CapabilityExists:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = list(executor.map(create, ["same", "same", "variant-a", "variant-b"]))
    assert outcomes.count("created") == 3 and outcomes.count("conflict") == 1
    assert set(capability_store.load_capability_map(PROJECT)) == {"source", "same", "variant-a", "variant-b"}


def test_scene_copy_browser(scene_app, tmp_path):
    cli = shutil.which("playwright-cli")
    if not cli:
        pytest.skip("requires playwright-cli")
    module = Path(cli).resolve().parent / "node_modules" / "playwright"
    if not module.exists():
        pytest.skip("requires Playwright library")
    app, source = scene_app
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.02)
        assert server.started
        result = subprocess.run(["node", str(ROOT / "tests" / "capability_copy_browser.js")],
            env={**os.environ, "PLAYWRIGHT_MODULE": str(module),
                 "SCENE_TEST_URL": f"http://127.0.0.1:{sock.getsockname()[1]}",
                 "SCENE_SCREENSHOT": str(tmp_path / "copy-scene.png")},
            capture_output=True, text=True, timeout=300)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "scene-copy: passed" in result.stdout
        assert capability_store.load_capability_map(PROJECT)["source"] == source
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
