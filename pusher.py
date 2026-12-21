#!/usr/bin/env python3
"""Outbound-only telemetry pusher for Compute Monitor.

Runs on augustine inside the VU network, polls the CSB GPU servers internally
over SSH, and pushes a JSON snapshot via standard outbound HTTPS POST to
https://compute.oliverlaboratory.com/api/ingest.

Zero reverse SSH tunnels, zero listening ports, zero inbound paths into VU.
"""

import os
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

os.environ["COMPUTE_MONITOR_BG_WORKER"] = "0"
os.environ["AGENT_CONTROLLER_ENABLE"] = "0"

import app as cm_app  # noqa: E402

RELAY_URL = os.environ.get(
    "COMPUTE_MONITOR_RELAY_URL",
    "https://compute.oliverlaboratory.com/api/ingest",
)
INTERVAL_SEC = int(os.environ.get("COMPUTE_MONITOR_PUSH_INTERVAL", "30"))
TOKEN_FILE = Path(os.environ.get("COMPUTE_MONITOR_INGEST_TOKEN_FILE", str(BASE_DIR / ".ingest_token")))


def load_token() -> str:
    env_tok = os.environ.get("COMPUTE_MONITOR_INGEST_TOKEN")
    if env_tok:
        return env_tok.strip()
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def push_once(session: requests.Session, token: str):
    servers = cm_app.collect_all()
    agents_payload = None
    try:
        r_ag = session.get(
            "http://127.0.0.1:5111/api/internal/agents",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
        if r_ag.status_code == 200:
            agents_payload = r_ag.json()
    except Exception:
        pass
    if agents_payload is None:
        agents_payload = cm_app.agent_manager.get_status_payload()

    resp = session.post(
        RELAY_URL,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "servers": servers,
            "agents": agents_payload,
            "pushed_at": int(time.time()),
        },
        timeout=20,
    )
    if resp.status_code != 200:
        print(f"[pusher] HTTP {resp.status_code}: {resp.text[:200]}", flush=True)


def main():
    token = load_token()
    session = requests.Session()
    print(f"[pusher] Pushing outbound telemetry every {INTERVAL_SEC}s to {RELAY_URL}", flush=True)
    while True:
        t0 = time.time()
        try:
            push_once(session, token)
        except Exception as e:
            print(f"[pusher] {type(e).__name__}: {e}", flush=True)
        elapsed = time.time() - t0
        time.sleep(max(2.0, INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    main()
