import asyncio
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from rocketflag import APIError, LocalConfig, NetworkError, create_client
from rocketflag.local import bucket, evaluate_flag_from_map

VECTORS = json.loads((Path(__file__).parent / "evaluation-vectors.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("bv", VECTORS["bucketVectors"])
def test_canonical_bucket_vectors(bv):
    assert bucket(bv["flagId"], bv["key"]) == bv["expectedBucket"]


@pytest.mark.parametrize("ev", VECTORS["evalVectors"], ids=[v["name"] for v in VECTORS["evalVectors"]])
def test_canonical_eval_vectors(ev):
    flag = ev["flag"]
    _, _, enabled, _ = evaluate_flag_from_map({flag["id"]: flag}, flag["id"], ev["context"])
    assert enabled is ev["expected"]


class SnapshotHandler(BaseHTTPRequestHandler):
    snapshot_calls = 0
    hit_batches = []
    status_override = None

    def do_GET(self):
        if self.path.startswith("/api/v1/snapshot"):
            type(self).snapshot_calls += 1
            if self.status_override is not None:
                self.send_response(self.status_override)
                self.end_headers()
                return
            if self.headers.get("If-None-Match") == '"v1"':
                self.send_response(304)
                self.send_header("ETag", '"v1"')
                self.end_headers()
                return
            body = json.dumps(
                {
                    "schemaVersion": 1,
                    "projectId": "proj_1",
                    "projectType": "multi_environment",
                    "environment": "prod",
                    "flags": [
                        {
                            "id": "flag_1",
                            "name": "Checkout",
                            "kind": "groupflag",
                            "environment": "prod",
                            "enabled": True,
                            "trafficPercentage": 100,
                            "cohorts": [],
                            "audience": None,
                        }
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", '"v1"')
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/v1/flags/"):
            body = json.dumps({"id": "flag_1", "name": "Checkout", "enabled": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/api/v1/snapshot/hits":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            type(self).hit_batches.append(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"accepted":1,"skipped":0}')
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return


@pytest.fixture
def snap_server():
    SnapshotHandler.snapshot_calls = 0
    SnapshotHandler.hit_batches = []
    SnapshotHandler.status_override = None
    httpd = HTTPServer(("127.0.0.1", 0), SnapshotHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address
    yield f"http://{host}:{port}", SnapshotHandler
    httpd.shutdown()
    httpd.server_close()


def test_local_eval_context_manager_and_hit_flush(snap_server):
    base, handler = snap_server
    with create_client(
        api_url=base,
        local_eval=LocalConfig(token="rf_testtoken", environment="prod"),
    ) as client:
        client.wait_ready(timeout=5.0)
        flag = client.get_flag("flag_1")
        assert flag.enabled is True
        with pytest.raises(APIError) as exc:
            client.get_flag("missing")
        assert exc.value.status == 404

    assert len(handler.hit_batches) == 1
    assert handler.hit_batches[0]["entries"] == [
        {"flagId": "flag_1", "environment": "prod", "hits": 1, "decisionTrue": 1}
    ]


def test_local_eval_bootstrap_survives_402_and_opts_out_hits(snap_server):
    base, handler = snap_server
    handler.status_override = 402
    errors = []

    bootstrap = {
        "schemaVersion": 1,
        "projectId": "p1",
        "projectType": "single_environment",
        "flags": [
            {
                "id": "f1",
                "name": "Flag 1",
                "kind": "flag",
                "enabled": True,
                "trafficPercentage": 100,
                "cohorts": [],
                "audience": None,
            }
        ],
    }

    with create_client(
        api_url=base,
        local_eval=LocalConfig(
            token="rf_testtoken",
            bootstrap_snapshot=bootstrap,
            report_hits=False,
            on_error=errors.append,
        ),
    ) as client:
        client.wait_ready(timeout=2.0)
        assert client.get_flag("f1").enabled is True

    assert handler.hit_batches == []


def test_local_eval_cold_start_fallback_and_async(snap_server):
    base, handler = snap_server
    handler.status_override = 500

    with create_client(
        api_url=base,
        local_eval=LocalConfig(token="rf_testtoken", fallback_to_remote=True),
    ) as client:
        flag = asyncio.run(client.get_flag_async("flag_1"))
        assert flag.enabled is True


def test_local_eval_no_fallback_raises_when_not_ready(snap_server):
    base, handler = snap_server
    handler.status_override = 500

    with create_client(
        api_url=base,
        local_eval=LocalConfig(token="rf_testtoken", fallback_to_remote=False),
    ) as client:
        with pytest.raises(NetworkError):
            client.get_flag("flag_1")


@pytest.mark.parametrize("bad_timeout", [0, -1, True, math.nan, math.inf])
def test_rejects_invalid_timeout_seconds(bad_timeout):
    with pytest.raises(ValueError, match="timeout_seconds"):
        create_client(timeout_seconds=bad_timeout)

    client = create_client()
    with pytest.raises(ValueError, match="timeout_seconds"):
        client.get_flag("abc", timeout_seconds=bad_timeout)


@pytest.mark.parametrize("bad_float", [math.nan, math.inf, -math.inf])
def test_rejects_non_finite_float_in_context(bad_float):
    client = create_client()
    with pytest.raises(ValueError, match="finite"):
        client.get_flag("abc", {"score": bad_float})
