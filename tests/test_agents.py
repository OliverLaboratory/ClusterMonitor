#!/usr/bin/env python3
"""Unit and integration tests for Oliver Lab Coding Agents orchestrator & gateway."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

os.environ["COMPUTE_MONITOR_BG_WORKER"] = "0"
os.environ["COMPUTE_MONITOR_INSECURE_COOKIE"] = "1"
os.environ["AGENT_CONTROLLER_ENABLE"] = "0"

import agents  # noqa: E402
import app as cm_app  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, chunks=None, content_type="application/json"):
        self.status_code = status_code
        self._json_data = json_data or {}
        self._chunks = chunks
        self.content = json.dumps(self._json_data).encode("utf-8") if chunks is None else b"".join(chunks)
        self.headers = {"Content-Type": content_type}
        self.closed = False

    def json(self):
        return self._json_data

    def iter_content(self, chunk_size=None):
        for c in (self._chunks or []):
            yield c

    def close(self):
        self.closed = True


class CodingAgentsTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_users.db"
        self._orig_db_path = cm_app.DB_PATH
        cm_app.DB_PATH = self.db_path
        cm_app.init_db()
        agents.init_agent_db(cm_app.db)

        # Create an admin user and a regular lab user
        now = int(time.time())
        with cm_app.db() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
                ("gonzc11", cm_app.generate_password_hash("password123"), now),
            )
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
                ("alex", cm_app.generate_password_hash("password123"), now),
            )

        self.ssh_calls = []
        self.gpu_outputs = {
            "aquinas": "0, GPU-A0, NVIDIA GeForce RTX 5090, 0, 32607, 0\n===APPS===\n",
            "augustine": "0, GPU-G0, NVIDIA GeForce RTX 5090, 10700, 32607, 98\n===APPS===\n999, GPU-G0, 10700, shik2, python af2.py\n",
            "ignatius": "0, GPU-I0, NVIDIA GeForce RTX 5090, 10600, 32607, 95\n===APPS===\n888, GPU-I0, 10600, shik2, python af2.py\n",
            "chesterton": "0, GPU-C0, NVIDIA GeForce RTX 5090, 10600, 32607, 95\n===APPS===\n777, GPU-C0, 10600, shik2, python af2.py\n",
            "origen": "0, GPU-O0, NVIDIA GeForce RTX 5090, 10600, 32607, 95\n===APPS===\n666, GPU-O0, 10600, shik2, python af2.py\n",
            "bf65": (
                "0, GPU-H0, NVIDIA H100 80GB HBM3, 4, 81559, 0\n"
                "1, GPU-H1, NVIDIA H100 80GB HBM3, 4, 81559, 0\n"
                "7, GPU-H7, NVIDIA H100 80GB HBM3, 4, 81559, 0\n"
                "===APPS===\n"
            ),
            "bf64": (
                "0, GPU-200-0, NVIDIA H200, 0, 143771, 0\n"
                "1, GPU-200-1, NVIDIA H200, 15549, 143771, 40\n"
                "3, GPU-200-3, NVIDIA H200, 106671, 143771, 60\n"
                "===APPS===\n"
                "501, GPU-200-1, 15549, shik2, python train.py\n"
                "503, GPU-200-3, 106671, wangx86, vllm serve qwen4\n"
            ),
        }
        self.health_ready = set()
        self.mock_http = MagicMock()
        self.mock_http.get.side_effect = self._fake_http_get
        self.mock_http.post.side_effect = self._fake_http_post

        self.mgr = agents.AgentManager(
            db_fn=cm_app.db,
            collect_all_fn=lambda: [],
            admin_users=cm_app.ADMIN_USERS,
            ssh_runner=self._fake_ssh,
            http_session=self.mock_http,
        )
        # Don't actually spawn ssh tunnel subprocesses in unit tests
        self.mgr._start_tunnel = lambda rt, host, local_port, remote_port: None
        self.mgr._stop_tunnel = lambda rt: None

        # Wire test manager into a fresh Flask app for route testing
        self.flask_app = cm_app.app
        # Swap the blueprint manager by updating module-level reference on a dedicated test app
        self.test_app = cm_app.Flask(
            __name__,
            template_folder=str(REPO_ROOT / "templates"),
            static_folder=str(REPO_ROOT / "static"),
        )
        self.test_app.config.update(SECRET_KEY="test-secret", TESTING=True)
        lm = cm_app.LoginManager(self.test_app)
        lm.user_loader(cm_app.load_user)
        self.test_app.register_blueprint(agents.create_agents_blueprint(self.mgr))
        self.client = self.test_app.test_client()

    def tearDown(self):
        cm_app.DB_PATH = self._orig_db_path
        self.tmpdir.cleanup()

    def _fake_ssh(self, host, cmd, timeout=20):
        self.ssh_calls.append((host, cmd))
        if "nvidia-smi" in cmd:
            return 0, self.gpu_outputs.get(host, ""), ""
        if "agent_worker.sh" in cmd and " start " in cmd:
            # Extract port to mark healthy
            for token in cmd.split():
                if token.startswith("AGENT_PORT="):
                    port = int(token.split("=", 1)[1].strip("'\""))
                    self.health_ready.add(port)
            return 0, "PID=42424\n", ""
        if "agent_worker.sh" in cmd and " stop" in cmd:
            return 0, "STOPPED\n", ""
        if "agent_worker.sh" in cmd and " logs " in cmd:
            return 0, "INFO: Uvicorn running on http://127.0.0.1:18402\n", ""
        return 0, "", ""

    def _fake_http_get(self, url, timeout=2.5):
        for port in self.health_ready:
            if f":{port}/health" in url:
                return FakeResponse(200, {"status": "ok"})
        return FakeResponse(503, {"status": "loading"})

    def _fake_http_post(self, url, json=None, headers=None, stream=False, timeout=None):
        self.last_upstream_call = {"url": url, "json": json, "headers": headers, "stream": stream}
        if stream:
            chunks = [
                b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
                b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":5}}\n\n',
                b'data: [DONE]\n\n',
            ]
            return FakeResponse(200, chunks=chunks, content_type="text/event-stream")
        return FakeResponse(
            200,
            json_data={
                "id": "msg_1",
                "model": json.get("model"),
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            },
        )

    def test_alias_resolution(self):
        self.assertEqual(self.mgr.resolve_agent_id("coder-5090"), "coder-5090")
        self.assertEqual(self.mgr.resolve_agent_id("oliver-lab/coder-h200"), "coder-h200")
        self.assertEqual(self.mgr.resolve_agent_id("claude-opus-4-6"), "coder-h200")
        self.assertEqual(self.mgr.resolve_agent_id("claude-sonnet-4-5"), "coder-h100")
        self.assertEqual(self.mgr.resolve_agent_id("claude-haiku-4-5"), "coder-5090")
        self.assertEqual(self.mgr.resolve_agent_id("muse-glimmer-1.5-30b"), "muse-glimmer")
        self.assertIsNone(self.mgr.resolve_agent_id("nonexistent-model"))

    def test_gpu_selection_prefers_highest_free_and_respects_reservations(self):
        # bf65 has GPUs 0, 1, 7 free -> should pick GPU 7!
        gpu, reason = self.mgr.select_free_gpu("coder-h100")
        self.assertIsNotNone(gpu)
        self.assertEqual(gpu["host"], "bf65")
        self.assertEqual(gpu["index"], 7)

        # bf64 has GPU 0 free, GPUs 1 & 3 busy -> should pick GPU 0
        gpu2, _ = self.mgr.select_free_gpu("coder-h200")
        self.assertIsNotNone(gpu2)
        self.assertEqual(gpu2["host"], "bf64")
        self.assertEqual(gpu2["index"], 0)

        # 5090 pool: aquinas is free, other 4 are busy -> should pick aquinas GPU 0
        gpu3, _ = self.mgr.select_free_gpu("coder-5090")
        self.assertIsNotNone(gpu3)
        self.assertEqual(gpu3["host"], "aquinas")
        self.assertEqual(gpu3["index"], 0)

        # Now add an active reservation for 1 GPU on bf64 -> bf64 has only 1 free GPU, so agent MUST NOT claim it!
        now = int(time.time())
        with cm_app.db() as conn:
            conn.execute(
                "INSERT INTO reservations (user_id, server_name, gpus, cpus, starts_at, ends_at, created_at) "
                "VALUES (1, 'bf64', 1, 0, ?, ?, ?)",
                (now - 60, now + 3600, now),
            )
        gpu4, reason4 = self.mgr.select_free_gpu("coder-h200")
        self.assertIsNone(gpu4)
        self.assertIn("reserved", reason4)

    def test_api_key_lifecycle_and_openai_anthropic_proxy(self):
        created = self.mgr.create_api_key(user_id=2, label="vscode")
        raw_key = created["key"]
        self.assertTrue(raw_key.startswith("olab-"))

        # Unauthorized request -> 401
        r = self.client.get("/v1/models")
        self.assertEqual(r.status_code, 401)

        # Authorized /v1/models -> returns all 4 agents
        r = self.client.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})
        self.assertEqual(r.status_code, 200)
        ids = [m["id"] for m in r.get_json()["data"]]
        self.assertEqual(ids, ["coder-5090", "coder-h100", "muse-glimmer", "coder-h200"])

        # OpenAI chat completion auto-wakes coder-h100 on bf65 GPU 7 & streams!
        r = self.client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={"model": "coder-h100", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("data: [DONE]", body)
        self.assertEqual(self.mgr.runtimes["coder-h100"].state, agents.STATE_READY)
        self.assertEqual(self.mgr.runtimes["coder-h100"].host, "bf65")
        self.assertEqual(self.mgr.runtimes["coder-h100"].gpu_index, 7)

        # Anthropic /v1/messages (Claude Code): maps claude-opus-4-6 -> coder-h200 and fixes max_tokens=0 -> 1!
        r = self.client.post(
            "/v1/messages",
            headers={"x-api-key": raw_key, "anthropic-version": "2023-06-01"},
            json={"model": "claude-opus-4-6", "max_tokens": 0, "messages": [{"role": "user", "content": "ping"}]},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.last_upstream_call["json"]["model"], "coder-h200")
        self.assertEqual(self.last_upstream_call["json"]["max_tokens"], 1)
        self.assertEqual(self.mgr.runtimes["coder-h200"].host, "bf64")
        self.assertEqual(self.mgr.runtimes["coder-h200"].gpu_index, 0)

        # Verify usage was recorded in SQLite
        with cm_app.db() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM agent_usage").fetchone()[0]
        self.assertEqual(cnt, 2)

        # Revoke key -> 401
        self.assertTrue(self.mgr.revoke_api_key(created["id"], user_id=2))
        r = self.client.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})
        self.assertEqual(r.status_code, 401)

    def test_api_key_endpoints_are_admin_only(self):
        # Log in as non-admin user (id=2, username=alex)
        with self.client.session_transaction() as sess:
            sess["_user_id"] = "2"
        self.assertEqual(self.client.get("/api/agent-keys").status_code, 403)
        self.assertEqual(
            self.client.post("/api/agent-keys", json={"label": "nope"}).status_code,
            403,
        )
        self.assertEqual(self.client.post("/api/agent-keys/1/revoke").status_code, 403)

        # Log in as admin user (id=1, username=gonzc11)
        with self.client.session_transaction() as sess:
            sess["_user_id"] = "1"
        r = self.client.post("/api/agent-keys", json={"username": "alex", "label": "alex-vscode"})
        self.assertEqual(r.status_code, 201)
        created = r.get_json()
        self.assertEqual(created["username"], "alex")

        r_list = self.client.get("/api/agent-keys")
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.get_json()), 1)
        self.assertEqual(r_list.get_json()[0]["username"], "alex")

        r_rev = self.client.post(f"/api/agent-keys/{created['id']}/revoke")
        self.assertEqual(r_rev.status_code, 200)
        self.assertEqual(self.client.get("/api/agent-keys").get_json(), [])

    def test_idle_auto_unload_and_compute_priority_yield(self):
        # Wake coder-h100 (lands on bf65 GPU 7)
        ok, _ = self.mgr.wake_agent("coder-h100", wait=True)
        self.assertTrue(ok)
        rt = self.mgr.runtimes["coder-h100"]
        self.assertEqual(rt.state, agents.STATE_READY)

        # Simulate idle timeout exceeded
        rt.last_activity_at = time.time() - 1200
        self.mgr.watchdog_tick()
        self.assertEqual(rt.state, agents.STATE_IDLE)
        self.assertIsNone(rt.host)
        self.assertEqual(rt.vram_mb, 0)

        # Wake again, then simulate another lab member starting a PyTorch job on bf65 GPU 7!
        ok, _ = self.mgr.wake_agent("coder-h100", wait=True)
        self.assertTrue(ok)
        self.gpu_outputs["bf65"] = (
            "0, GPU-H0, NVIDIA H100 80GB HBM3, 4, 81559, 0\n"
            "7, GPU-H7, NVIDIA H100 80GB HBM3, 48000, 81559, 95\n"
            "===APPS===\n"
            "42424, GPU-H7, 40000, gonzc11, vllm serve Qwen/Qwen3.5-35B-A3B-FP8\n"
            "55555, GPU-H7, 8000, brownbp1, python train_protein_model.py\n"
        )
        self.mgr.watchdog_tick()
        self.assertEqual(rt.state, agents.STATE_YIELDED)
        self.assertIn("brownbp1", rt.status_message)
        self.assertIsNone(rt.host)
        self.assertEqual(rt.vram_mb, 0)

        # Wake coder-h200 on bf64 GPU 0, then add an active reservation claiming 1 GPU on bf64 -> auto-yields!
        ok2, _ = self.mgr.wake_agent("coder-h200", wait=True)
        self.assertTrue(ok2)
        rt2 = self.mgr.runtimes["coder-h200"]
        self.assertEqual(rt2.state, agents.STATE_READY)
        now = int(time.time())
        with cm_app.db() as conn:
            conn.execute(
                "INSERT INTO reservations (user_id, server_name, gpus, cpus, starts_at, ends_at, created_at) "
                "VALUES (2, 'bf64', 1, 0, ?, ?, ?)",
                (now - 30, now + 3600, now),
            )
        self.mgr.watchdog_tick()
        self.assertEqual(rt2.state, agents.STATE_YIELDED)
        self.assertIn("reservation", rt2.status_message)


if __name__ == "__main__":
    unittest.main()
