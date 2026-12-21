#!/usr/bin/env python3
"""Open-source Coding Agent Orchestrator & OpenAI/Anthropic API Gateway.

Manages 3 single-GPU coding agents (RTX 5090, H100, H200) across the lab
cluster with:
  - On-demand wake on incoming OpenAI (/v1/chat/completions, /v1/completions)
    or Anthropic (/v1/messages) API requests (works with Claude Code, OpenCode,
    Cline, Roo Code, Continue.dev, Aider, etc.)
  - Idle auto-unload back to 0 MiB VRAM so GPUs return to lab compute
  - Compute-priority auto-yield: immediately unloads if a non-agent compute
    process appears on the same GPU or a lab reservation claims the node
  - Per-user Bearer / x-api-key authentication backed by ClusterMonitor's SQLite DB
  - Live monitoring & manual Wake / Yield controls for compute.oliverlaboratory.com
"""

import hashlib
import json
import os
import secrets
import shlex
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from flask import Blueprint, Response, jsonify, request, stream_with_context
from flask_login import current_user, login_required


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "agents_config.json"
WORKER_SCRIPT = BASE_DIR / "scripts" / "agent_worker.sh"

# Valid states for each agent
STATE_IDLE = "idle"
STATE_WAKING = "waking"
STATE_READY = "ready"
STATE_YIELDING = "yielding"
STATE_YIELDED = "yielded"
STATE_ERROR = "error"
STATE_DISABLED = "disabled"


def _hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def init_agent_db(db_fn: Callable):
    """Create agent-related tables in ClusterMonitor's SQLite database."""
    with db_fn() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                label TEXT,
                created_at INTEGER NOT NULL,
                last_used_at INTEGER,
                revoked_at INTEGER
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id, revoked_at)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                model TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                status_code INTEGER NOT NULL DEFAULT 200,
                created_at INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_usage_created ON agent_usage(created_at, agent_id)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_settings (
                agent_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                auto_wake INTEGER NOT NULL DEFAULT 1,
                idle_timeout_sec INTEGER NOT NULL DEFAULT 900,
                updated_at INTEGER NOT NULL
            )"""
        )


@dataclass
class AgentRuntime:
    agent_id: str
    config: Dict[str, Any]
    state: str = STATE_IDLE
    host: Optional[str] = None
    gpu_index: Optional[int] = None
    gpu_uuid: Optional[str] = None
    gpu_name: Optional[str] = None
    remote_pid: Optional[int] = None
    vram_mb: int = 0
    started_at: Optional[float] = None
    last_activity_at: Optional[float] = None
    in_flight: int = 0
    status_message: str = "Idle — GPU available for compute"
    last_error: Optional[str] = None
    tunnel_proc: Optional[subprocess.Popen] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    wake_lock: threading.Lock = field(default_factory=threading.Lock)


class AgentManager:
    """Coordinates vLLM workers across SSH hosts with idle unload & compute priority."""

    def __init__(
        self,
        db_fn: Callable,
        collect_all_fn: Callable,
        admin_users: set,
        config: Optional[Dict[str, Any]] = None,
        ssh_runner: Optional[Callable] = None,
        http_session: Optional[requests.Session] = None,
        relay_mode: bool = False,
        relay_agents_getter: Optional[Callable] = None,
    ):
        self.db = db_fn
        self.collect_all = collect_all_fn
        self.admin_users = admin_users
        self.config = config or _load_config()
        self._ssh_runner = ssh_runner or self._default_ssh_run
        self._http = http_session or requests.Session()
        self.relay_mode = relay_mode
        self._relay_agents_getter = relay_agents_getter

        self.hostname = socket.gethostname().split(".")[0]
        self.controller_host = os.environ.get(
            "AGENT_CONTROLLER_HOST",
            self.config.get("controller_host", "augustine"),
        )
        # Only run background watchdog on the primary controller host unless forced
        env_enable = os.environ.get("AGENT_CONTROLLER_ENABLE")
        if self.relay_mode:
            self.is_controller = False
        elif env_enable is not None:
            self.is_controller = env_enable == "1"
        else:
            self.is_controller = (self.hostname == self.controller_host)

        self.runtimes: Dict[str, AgentRuntime] = {}
        self.alias_map: Dict[str, str] = {}
        for acfg in self.config.get("agents", []):
            aid = acfg["id"]
            self.runtimes[aid] = AgentRuntime(agent_id=aid, config=acfg)
            self.alias_map[aid.lower()] = aid
            self.alias_map[acfg["model_id"].lower()] = aid
            for alias in acfg.get("aliases", []):
                self.alias_map[alias.lower()] = aid

        self._ensure_settings_rows()
        self._watchdog_started = False
        self._stop_event = threading.Event()

    def _ensure_settings_rows(self):
        now = int(time.time())
        default_idle = int(self.config.get("default_idle_timeout_sec", 900))
        with self.db() as conn:
            for aid, rt in self.runtimes.items():
                idle = int(rt.config.get("idle_timeout_sec", default_idle))
                conn.execute(
                    "INSERT OR IGNORE INTO agent_settings "
                    "(agent_id, enabled, auto_wake, idle_timeout_sec, updated_at) "
                    "VALUES (?, 1, 1, ?, ?)",
                    (aid, idle, now),
                )

    def get_settings(self, agent_id: str) -> Dict[str, Any]:
        with self.db() as conn:
            row = conn.execute(
                "SELECT * FROM agent_settings WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        if not row:
            return {"enabled": True, "auto_wake": True, "idle_timeout_sec": 900}
        return {
            "enabled": bool(row["enabled"]),
            "auto_wake": bool(row["auto_wake"]),
            "idle_timeout_sec": int(row["idle_timeout_sec"]),
            "updated_at": int(row["updated_at"]),
        }

    def update_settings(
        self,
        agent_id: str,
        enabled: Optional[bool] = None,
        auto_wake: Optional[bool] = None,
        idle_timeout_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        cur = self.get_settings(agent_id)
        new_enabled = cur["enabled"] if enabled is None else bool(enabled)
        new_auto_wake = cur["auto_wake"] if auto_wake is None else bool(auto_wake)
        new_idle = (
            cur["idle_timeout_sec"]
            if idle_timeout_sec is None
            else max(60, min(86400, int(idle_timeout_sec)))
        )
        now = int(time.time())
        with self.db() as conn:
            conn.execute(
                "UPDATE agent_settings SET enabled=?, auto_wake=?, idle_timeout_sec=?, updated_at=? "
                "WHERE agent_id=?",
                (int(new_enabled), int(new_auto_wake), new_idle, now, agent_id),
            )
        if not new_enabled:
            self.unload_agent(agent_id, reason="Disabled by admin", target_state=STATE_DISABLED)
        else:
            rt = self.runtimes[agent_id]
            with rt.lock:
                if rt.state == STATE_DISABLED:
                    rt.state = STATE_IDLE
                    rt.status_message = "Idle — GPU available for compute"
        return self.get_settings(agent_id)

    def resolve_agent_id(self, requested_model: Optional[str]) -> Optional[str]:
        if not requested_model:
            return None
        key = requested_model.strip().lower()
        if key in self.alias_map:
            return self.alias_map[key]
        # Strip provider prefixes like "oliverlab/coder-h200" or "openai/coder-5090"
        if "/" in key:
            tail = key.split("/")[-1]
            if tail in self.alias_map:
                return self.alias_map[tail]
        # Fuzzy match for Claude Code model families if versions bump
        if "haiku" in key and "coder-5090" in self.runtimes:
            return "coder-5090"
        if "sonnet" in key and "coder-h100" in self.runtimes:
            return "coder-h100"
        if "opus" in key and "coder-h200" in self.runtimes:
            return "coder-h200"
        return None

    # ---- SSH helper ----

    def _default_ssh_run(self, host: str, cmd: str, timeout: int = 20) -> Tuple[int, str, str]:
        """Execute a command on a cluster host (or locally if host == self.hostname)."""
        if host == self.hostname:
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return proc.returncode, proc.stdout, proc.stderr
        proc = subprocess.run(
            [
                "ssh",
                "-o", "ConnectTimeout=6",
                "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                host,
                cmd,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr

    # ---- GPU probing & reservation awareness ----

    def _get_active_reserved_gpus(self) -> Dict[str, int]:
        """Return {server_name: total_reserved_gpus} for reservations active right now."""
        now = int(time.time())
        reserved: Dict[str, int] = {}
        try:
            with self.db() as conn:
                rows = conn.execute(
                    "SELECT server_name, SUM(gpus) AS total_gpus FROM reservations "
                    "WHERE cancelled_at IS NULL "
                    "AND starts_at <= ? "
                    "AND (ends_at IS NULL OR ends_at > ?) "
                    "AND gpus > 0 "
                    "GROUP BY server_name",
                    (now, now),
                ).fetchall()
            for r in rows:
                reserved[r["server_name"]] = int(r["total_gpus"] or 0)
        except Exception:
            pass
        return reserved

    def probe_host_gpus(self, host: str) -> List[Dict[str, Any]]:
        """Query live GPU state and compute processes on a single host."""
        script = (
            "nvidia-smi --query-gpu=index,uuid,name,memory.used,memory.total,utilization.gpu "
            "--format=csv,noheader,nounits 2>/dev/null; "
            "echo '===APPS==='; "
            "nvidia-smi --query-compute-apps=pid,gpu_uuid,used_gpu_memory "
            "--format=csv,noheader,nounits 2>/dev/null | while IFS= read -r line; do "
            "  pid=$(echo \"$line\" | cut -d',' -f1 | tr -d ' '); "
            "  if [ -n \"$pid\" ]; then "
            "    u=$(ps -o user= -p \"$pid\" 2>/dev/null | tr -d ' '); "
            "    c=$(ps -o args= -p \"$pid\" 2>/dev/null | head -c 200); "
            "    echo \"$line, $u, $c\"; "
            "  fi; "
            "done"
        )
        try:
            rc, out, _ = self._ssh_runner(host, script, timeout=12)
        except Exception:
            return []
        if rc != 0 and not out.strip():
            return []
        parts = out.split("===APPS===")
        gpu_lines = parts[0].strip().splitlines() if parts else []
        app_lines = parts[1].strip().splitlines() if len(parts) > 1 else []

        apps_by_uuid: Dict[str, List[Dict[str, Any]]] = {}
        for line in app_lines:
            if not line.strip():
                continue
            cols = [c.strip() for c in line.split(",", 4)]
            if len(cols) >= 4:
                try:
                    pid = int(cols[0])
                except ValueError:
                    continue
                uuid = cols[1]
                try:
                    mem = int(float(cols[2]))
                except ValueError:
                    mem = 0
                apps_by_uuid.setdefault(uuid, []).append({
                    "pid": pid,
                    "mem_mb": mem,
                    "user": cols[3],
                    "cmd": cols[4] if len(cols) > 4 else "",
                })

        gpus = []
        for line in gpu_lines:
            cols = [c.strip() for c in line.split(",")]
            if len(cols) < 6:
                continue
            try:
                idx = int(cols[0])
                mem_used = int(float(cols[3]))
                mem_total = int(float(cols[4]))
                util = int(float(cols[5]))
            except ValueError:
                continue
            uuid = cols[1]
            gpus.append({
                "host": host,
                "index": idx,
                "uuid": uuid,
                "name": cols[2],
                "mem_used_mb": mem_used,
                "mem_total_mb": mem_total,
                "util_pct": util,
                "apps": apps_by_uuid.get(uuid, []),
            })
        return gpus

    def _claimed_slots(self) -> set:
        """Return {(host, gpu_index)} currently claimed by any waking/ready agent."""
        slots = set()
        for rt in self.runtimes.values():
            if rt.state in (STATE_WAKING, STATE_READY, STATE_YIELDING) and rt.host is not None and rt.gpu_index is not None:
                slots.add((rt.host, rt.gpu_index))
        return slots

    def select_free_gpu(self, agent_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Find the best free, unreserved GPU in this agent's host pool.

        Prefers highest GPU index on multi-GPU servers (e.g. GPU 7 on bf65,
        GPU 3 on bf64) so default CUDA_VISIBLE_DEVICES=0 lab jobs don't collide.
        """
        rt = self.runtimes[agent_id]
        hosts = rt.config.get("hosts", [])
        prefer_high = bool(rt.config.get("prefer_high_gpu_index", False))
        mem_thresh = int(self.config.get("gpu_free_mem_threshold_mb", 500))
        reserved = self._get_active_reserved_gpus()
        claimed = self._claimed_slots()

        reasons = []
        for host in hosts:
            gpus = self.probe_host_gpus(host)
            if not gpus:
                reasons.append(f"{host}: offline/unreachable")
                continue

            total_gpus = len(gpus)
            res_count = reserved.get(host, 0)
            free_gpus = [
                g for g in gpus
                if (host, g["index"]) not in claimed
                and len(g["apps"]) == 0
                and g["mem_used_mb"] <= mem_thresh
            ]
            # Leave at least `res_count` GPUs untouched for active reservations
            unreserved_free_budget = len(free_gpus) - res_count
            if unreserved_free_budget <= 0:
                if res_count > 0:
                    reasons.append(
                        f"{host}: {len(free_gpus)}/{total_gpus} free, {res_count} reserved"
                    )
                else:
                    users = sorted({
                        a["user"] for g in gpus for a in g["apps"] if a.get("user")
                    })
                    who = ", ".join(users) if users else "in use"
                    reasons.append(f"{host}: all {total_gpus} GPUs busy ({who})")
                continue

            if prefer_high:
                free_gpus.sort(key=lambda g: g["index"], reverse=True)
            else:
                free_gpus.sort(key=lambda g: g["index"])
            return free_gpus[0], ""

        return None, "; ".join(reasons) if reasons else "no free GPUs available"

    # ---- Tunnel management ----

    def _start_tunnel(self, rt: AgentRuntime, host: str, local_port: int, remote_port: int):
        self._stop_tunnel(rt)
        if host == self.hostname and local_port == remote_port:
            return
        cmd = [
            "ssh",
            "-N",
            "-T",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            host,
        ]
        rt.tunnel_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Brief pause so tunnel binds local port
        time.sleep(0.5)

    def _stop_tunnel(self, rt: AgentRuntime):
        proc = rt.tunnel_proc
        rt.tunnel_proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ---- Remote vLLM lifecycle ----

    def _build_start_command(self, rt: AgentRuntime, gpu_index: int) -> str:
        acfg = rt.config
        env_map = {
            "AGENT_ID": rt.agent_id,
            "AGENT_GPU_INDEX": str(gpu_index),
            "AGENT_PORT": str(acfg["remote_port"]),
            "AGENT_MODEL": acfg["model_id"],
            "AGENT_SERVED_NAME": rt.agent_id,
            "AGENT_MAX_MODEL_LEN": str(acfg.get("max_model_len", 65536)),
            "AGENT_GPU_MEM_UTIL": str(acfg.get("gpu_memory_utilization", 0.90)),
            "HF_HOME": self.config.get("hf_cache_dir", "/home/gonzc11/llm_agents/hf_cache"),
            "VLLM_VENV": self.config.get("vllm_venv", "/home/gonzc11/llm_agents/venv"),
        }
        env_map.update(acfg.get("env", {}))
        env_prefix = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env_map.items())
        extra = " ".join(shlex.quote(str(a)) for a in acfg.get("vllm_extra_args", []))
        script = shlex.quote(str(WORKER_SCRIPT))
        return f"{env_prefix} bash {script} start -- {extra}"

    def _build_stop_command(self, agent_id: str) -> str:
        script = shlex.quote(str(WORKER_SCRIPT))
        return f"AGENT_ID={shlex.quote(agent_id)} bash {script} stop"

    def _check_vllm_health(self, local_port: int, timeout: float = 2.5) -> bool:
        try:
            resp = self._http.get(f"http://127.0.0.1:{local_port}/health", timeout=timeout)
            return resp.status_code == 200
        except Exception:
            return False

    def wake_agent(self, agent_id: str, wait: bool = True) -> Tuple[bool, str]:
        """Start an agent's vLLM server on a free GPU in its tier pool."""
        if agent_id not in self.runtimes:
            return False, f"Unknown agent {agent_id!r}"

        settings = self.get_settings(agent_id)
        if not settings["enabled"]:
            return False, f"Agent {agent_id} is disabled by admin"

        rt = self.runtimes[agent_id]
        with rt.wake_lock:
            with rt.lock:
                if rt.state == STATE_READY:
                    if self._check_vllm_health(rt.config["local_port"], timeout=2.0):
                        rt.last_activity_at = time.time()
                        return True, f"Already ready on {rt.host} GPU {rt.gpu_index}"
                    # Process died unexpectedly; fall through to re-launch
                    rt.state = STATE_IDLE

            gpu, reason = self.select_free_gpu(agent_id)
            if gpu is None:
                with rt.lock:
                    rt.state = STATE_YIELDED
                    rt.host = None
                    rt.gpu_index = None
                    rt.gpu_uuid = None
                    rt.status_message = f"No free GPU — {reason}"
                return False, f"No free GPU for {agent_id}: {reason}"

            host = gpu["host"]
            gpu_idx = gpu["index"]
            with rt.lock:
                rt.state = STATE_WAKING
                rt.host = host
                rt.gpu_index = gpu_idx
                rt.gpu_uuid = gpu["uuid"]
                rt.gpu_name = gpu["name"]
                rt.started_at = time.time()
                rt.last_activity_at = time.time()
                rt.last_error = None
                rt.status_message = f"Loading {rt.config['display_model']} on {host} GPU {gpu_idx}..."

            cmd = self._build_start_command(rt, gpu_idx)
            try:
                rc, out, err = self._ssh_runner(host, cmd, timeout=30)
            except Exception as e:
                with rt.lock:
                    rt.state = STATE_ERROR
                    rt.last_error = str(e)
                    rt.status_message = f"Launch failed on {host}: {e}"
                return False, f"Failed to start {agent_id} on {host}: {e}"

            if rc != 0:
                msg = (err or out or f"exit code {rc}").strip()[:300]
                with rt.lock:
                    rt.state = STATE_ERROR
                    rt.last_error = msg
                    rt.status_message = f"Launch failed on {host}: {msg}"
                return False, f"Failed to start {agent_id} on {host}: {msg}"

            # Parse remote PID if printed as "PID=12345"
            remote_pid = None
            for line in out.splitlines():
                if line.startswith("PID="):
                    try:
                        remote_pid = int(line.split("=", 1)[1].strip())
                    except ValueError:
                        pass
            with rt.lock:
                rt.remote_pid = remote_pid

            self._start_tunnel(
                rt,
                host=host,
                local_port=int(rt.config["local_port"]),
                remote_port=int(rt.config["remote_port"]),
            )

            if not wait:
                threading.Thread(
                    target=self._wait_until_ready,
                    args=(agent_id,),
                    name=f"wake-{agent_id}",
                    daemon=True,
                ).start()
                return True, f"Waking {agent_id} on {host} GPU {gpu_idx}"

            return self._wait_until_ready(agent_id)

    def _wait_until_ready(self, agent_id: str) -> Tuple[bool, str]:
        rt = self.runtimes[agent_id]
        timeout_sec = int(self.config.get("wake_timeout_sec", 300))
        local_port = int(rt.config["local_port"])
        deadline = time.time() + timeout_sec
        attempt = 0

        while time.time() < deadline:
            attempt += 1
            with rt.lock:
                if rt.state != STATE_WAKING:
                    return False, f"Wake interrupted (state={rt.state})"
                host = rt.host
                gpu_idx = rt.gpu_index

            if self._check_vllm_health(local_port, timeout=2.5):
                with rt.lock:
                    rt.state = STATE_READY
                    rt.last_activity_at = time.time()
                    rt.status_message = f"Serving on {host} GPU {gpu_idx}"
                return True, f"Ready on {host} GPU {gpu_idx}"

            # Every ~6s verify the remote worker hasn't crashed during startup
            if host and attempt % 3 == 0:
                rc, out, _ = self._ssh_runner(
                    host,
                    f"AGENT_ID={shlex.quote(agent_id)} bash {shlex.quote(str(WORKER_SCRIPT))} status",
                    timeout=10,
                )
                if rc != 0 or "STOPPED" in out:
                    tail = self.get_agent_logs(agent_id, host=host, lines=25)
                    with rt.lock:
                        rt.state = STATE_ERROR
                        rt.last_error = tail[-400:] if tail else "vLLM exited during startup"
                        rt.status_message = f"vLLM exited during startup on {host}"
                    self._stop_tunnel(rt)
                    return False, f"vLLM exited during startup on {host}"

            time.sleep(2.0)

        self.unload_agent(
            agent_id,
            reason=f"Startup timed out after {timeout_sec}s",
            target_state=STATE_ERROR,
        )
        return False, f"Timed out waiting for {agent_id} after {timeout_sec}s"

    def unload_agent(
        self,
        agent_id: str,
        reason: str = "Unloaded — GPU available for compute",
        target_state: str = STATE_IDLE,
        drain: bool = True,
    ) -> Tuple[bool, str]:
        """Cleanly stop the remote vLLM process so VRAM returns to 0 MiB."""
        if agent_id not in self.runtimes:
            return False, f"Unknown agent {agent_id!r}"

        rt = self.runtimes[agent_id]
        with rt.lock:
            host = rt.host
            if rt.state in (STATE_IDLE, STATE_DISABLED) and not host:
                if target_state == STATE_DISABLED:
                    rt.state = STATE_DISABLED
                    rt.status_message = reason
                return True, "Already unloaded"
            rt.state = STATE_YIELDING
            rt.status_message = f"Unloading ({reason})..."

        # Gracefully drain in-flight requests up to yield_drain_timeout_sec
        if drain:
            drain_deadline = time.time() + int(self.config.get("yield_drain_timeout_sec", 15))
            while time.time() < drain_deadline:
                with rt.lock:
                    if rt.in_flight <= 0:
                        break
                time.sleep(0.5)

        if host:
            try:
                self._ssh_runner(host, self._build_stop_command(agent_id), timeout=20)
            except Exception as e:
                print(f"[agents] stop error on {host} for {agent_id}: {e}", flush=True)

        self._stop_tunnel(rt)

        with rt.lock:
            rt.state = target_state
            rt.host = None
            rt.gpu_index = None
            rt.gpu_uuid = None
            rt.gpu_name = None
            rt.remote_pid = None
            rt.vram_mb = 0
            rt.started_at = None
            rt.status_message = reason

        return True, reason

    def get_agent_logs(self, agent_id: str, host: Optional[str] = None, lines: int = 80) -> str:
        rt = self.runtimes.get(agent_id)
        if not rt:
            return ""
        target_host = host or rt.host or (rt.config.get("hosts") or [None])[0]
        if not target_host:
            return ""
        cmd = (
            f"AGENT_ID={shlex.quote(agent_id)} "
            f"bash {shlex.quote(str(WORKER_SCRIPT))} logs {int(lines)}"
        )
        try:
            _, out, err = self._ssh_runner(target_host, cmd, timeout=10)
            return out or err or "(no logs yet)"
        except Exception as e:
            return f"Failed to fetch logs from {target_host}: {e}"

    # ---- Background Watchdog: Idle Auto-Unload + Compute-Priority Auto-Yield ----

    def watchdog_tick(self):
        """Run one pass of idle timeout and compute-priority checks."""
        now = time.time()
        reserved = self._get_active_reserved_gpus()

        for aid, rt in self.runtimes.items():
            settings = self.get_settings(aid)
            with rt.lock:
                state = rt.state
                host = rt.host
                gpu_idx = rt.gpu_index
                gpu_uuid = rt.gpu_uuid
                in_flight = rt.in_flight
                last_act = rt.last_activity_at or rt.started_at or now

            if state != STATE_READY or not host:
                continue

            # 1. Idle timeout check -> drop to 0 MiB VRAM
            idle_limit = int(settings["idle_timeout_sec"])
            if in_flight == 0 and (now - last_act) >= idle_limit:
                self.unload_agent(
                    aid,
                    reason=f"Auto-unloaded after {idle_limit // 60}m idle — GPU free for compute",
                    target_state=STATE_IDLE,
                    drain=False,
                )
                continue

            # 2. Compute-priority check via live nvidia-smi on the host
            gpus = self.probe_host_gpus(host)
            if not gpus:
                continue

            # Find our GPU
            my_gpu = next(
                (g for g in gpus if (gpu_uuid and g["uuid"] == gpu_uuid) or g["index"] == gpu_idx),
                None,
            )
            if not my_gpu:
                continue

            # Detect non-agent compute processes on the same GPU
            intruders = []
            agent_vram = 0
            for app_info in my_gpu["apps"]:
                cmd_str = app_info.get("cmd", "")
                is_agent_proc = (
                    "vllm" in cmd_str
                    or "EngineCore" in cmd_str
                    or f"olab-agent-{aid}" in cmd_str
                    or (rt.remote_pid and app_info["pid"] == rt.remote_pid)
                )
                if is_agent_proc:
                    agent_vram += int(app_info.get("mem_mb", 0))
                else:
                    intruders.append(app_info)

            with rt.lock:
                rt.vram_mb = agent_vram or my_gpu["mem_used_mb"]

            if intruders:
                who = ", ".join(sorted({i["user"] for i in intruders if i.get("user")})) or "compute job"
                pids = ",".join(str(i["pid"]) for i in intruders[:3])
                self.unload_agent(
                    aid,
                    reason=f"Yielded to compute ({who}, PID {pids}) on {host} GPU {gpu_idx}",
                    target_state=STATE_YIELDED,
                    drain=True,
                )
                continue

            # 3. Reservation check: if active reservations on `host` need all remaining GPUs
            res_count = reserved.get(host, 0)
            if res_count > 0:
                mem_thresh = int(self.config.get("gpu_free_mem_threshold_mb", 500))
                other_free = sum(
                    1 for g in gpus
                    if g["index"] != gpu_idx and len(g["apps"]) == 0 and g["mem_used_mb"] <= mem_thresh
                )
                if other_free < res_count:
                    self.unload_agent(
                        aid,
                        reason=f"Yielded to active reservation on {host} ({res_count} GPU reserved)",
                        target_state=STATE_YIELDED,
                        drain=True,
                    )
                    continue

            # 4. Health check: if vLLM crashed or disappeared
            if not self._check_vllm_health(int(rt.config["local_port"]), timeout=3.0):
                self.unload_agent(
                    aid,
                    reason=f"vLLM process exited unexpectedly on {host}",
                    target_state=STATE_IDLE,
                    drain=False,
                )

    def start_watchdog(self):
        if self._watchdog_started or not self.is_controller:
            return
        if os.environ.get("COMPUTE_MONITOR_BG_WORKER") == "0":
            return
        self._watchdog_started = True
        interval = int(self.config.get("watchdog_interval_sec", 8))

        def _loop():
            time.sleep(4)
            while not self._stop_event.is_set():
                try:
                    self.watchdog_tick()
                except Exception as e:
                    print(f"[agent-watchdog] {type(e).__name__}: {e}", flush=True)
                self._stop_event.wait(interval)

        t = threading.Thread(target=_loop, name="agent-watchdog", daemon=True)
        t.start()

    # ---- Status & telemetry for dashboard ----

    def _compute_pool_availability(self, servers_snapshot: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Summarize GPU pool availability per agent using ClusterMonitor's cached snapshot."""
        by_name = {s["name"]: s for s in servers_snapshot if isinstance(s, dict) and s.get("name")}
        reserved = self._get_active_reserved_gpus()
        mem_thresh = int(self.config.get("gpu_free_mem_threshold_mb", 500))
        result = {}
        for aid, rt in self.runtimes.items():
            total_gpus = 0
            free_gpus = 0
            reserved_gpus = 0
            online_hosts = 0
            for h in rt.config.get("hosts", []):
                srv = by_name.get(h)
                if not srv or not srv.get("online"):
                    continue
                online_hosts += 1
                gpus = srv.get("gpus", [])
                total_gpus += len(gpus)
                res = reserved.get(h, 0)
                reserved_gpus += res
                host_free = sum(1 for g in gpus if (g.get("mem_used_mb") or 0) <= mem_thresh)
                free_gpus += max(0, host_free - res)
            result[aid] = {
                "total_gpus": total_gpus,
                "free_gpus": free_gpus,
                "reserved_gpus": reserved_gpus,
                "online_hosts": online_hosts,
                "total_hosts": len(rt.config.get("hosts", [])),
            }
        return result

    def _usage_24h(self) -> Dict[str, Dict[str, int]]:
        cutoff = int(time.time()) - 86400
        out: Dict[str, Dict[str, int]] = {}
        try:
            with self.db() as conn:
                rows = conn.execute(
                    "SELECT agent_id, COUNT(*) AS reqs, "
                    "COALESCE(SUM(prompt_tokens), 0) AS pt, "
                    "COALESCE(SUM(completion_tokens), 0) AS ct "
                    "FROM agent_usage WHERE created_at >= ? GROUP BY agent_id",
                    (cutoff,),
                ).fetchall()
            for r in rows:
                out[r["agent_id"]] = {
                    "requests_24h": int(r["reqs"]),
                    "prompt_tokens_24h": int(r["pt"]),
                    "completion_tokens_24h": int(r["ct"]),
                }
        except Exception:
            pass
        return out

    def get_status_payload(self) -> Dict[str, Any]:
        if self.relay_mode and self._relay_agents_getter:
            pushed = self._relay_agents_getter()
            if isinstance(pushed, dict) and pushed.get("agents"):
                out = dict(pushed)
                out["relay_mode"] = True
                return out
        now = time.time()
        try:
            servers_snapshot = self.collect_all()
        except Exception:
            servers_snapshot = []
        pool_avail = self._compute_pool_availability(servers_snapshot)
        usage_24h = self._usage_24h()

        agents_out = []
        for aid, rt in self.runtimes.items():
            settings = self.get_settings(aid)
            with rt.lock:
                state = STATE_DISABLED if not settings["enabled"] else rt.state
                idle_sec = None
                idle_remaining_sec = None
                if state == STATE_READY and rt.last_activity_at:
                    idle_sec = int(max(0, now - rt.last_activity_at))
                    idle_remaining_sec = int(max(0, settings["idle_timeout_sec"] - idle_sec))
                agents_out.append({
                    "id": aid,
                    "name": rt.config["name"],
                    "tier": rt.config["tier"],
                    "gpu_label": rt.config["gpu_label"],
                    "description": rt.config["description"],
                    "model_id": rt.config["model_id"],
                    "display_model": rt.config["display_model"],
                    "aliases": rt.config.get("aliases", []),
                    "hosts": rt.config.get("hosts", []),
                    "max_model_len": rt.config.get("max_model_len", 65536),
                    "state": state,
                    "host": rt.host,
                    "gpu_index": rt.gpu_index,
                    "gpu_name": rt.gpu_name,
                    "vram_mb": rt.vram_mb,
                    "in_flight": rt.in_flight,
                    "started_at": int(rt.started_at) if rt.started_at else None,
                    "last_activity_at": int(rt.last_activity_at) if rt.last_activity_at else None,
                    "idle_sec": idle_sec,
                    "idle_remaining_sec": idle_remaining_sec,
                    "status_message": rt.status_message,
                    "last_error": rt.last_error,
                    "settings": settings,
                    "pool": pool_avail.get(aid, {}),
                    "stats": usage_24h.get(aid, {
                        "requests_24h": 0,
                        "prompt_tokens_24h": 0,
                        "completion_tokens_24h": 0,
                    }),
                })

        return {
            "controller_host": self.controller_host,
            "this_host": self.hostname,
            "is_controller": self.is_controller,
            "agents": agents_out,
        }

    # ---- API Keys ----

    def create_api_key(self, user_id: int, label: str = "") -> Dict[str, Any]:
        raw = "olab-" + secrets.token_urlsafe(30)
        prefix = raw[:12]
        h = _hash_api_key(raw)
        now = int(time.time())
        clean_label = (label or "").strip()[:80] or "default"
        with self.db() as conn:
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, key_prefix, key_hash, label, created_at) "
                "VALUES (?,?,?,?,?)",
                (user_id, prefix, h, clean_label, now),
            )
            kid = cur.lastrowid
        return {
            "id": kid,
            "key": raw,
            "key_prefix": prefix,
            "label": clean_label,
            "created_at": now,
        }

    def list_api_keys(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.db() as conn:
            if user_id is None:
                rows = conn.execute(
                    "SELECT k.id, k.user_id, u.username, k.key_prefix, k.label, "
                    "k.created_at, k.last_used_at "
                    "FROM api_keys k JOIN users u ON u.id = k.user_id "
                    "WHERE k.revoked_at IS NULL "
                    "ORDER BY k.created_at DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT k.id, k.user_id, u.username, k.key_prefix, k.label, "
                    "k.created_at, k.last_used_at "
                    "FROM api_keys k JOIN users u ON u.id = k.user_id "
                    "WHERE k.user_id = ? AND k.revoked_at IS NULL "
                    "ORDER BY k.created_at DESC",
                    (user_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def resolve_user_id(self, username: str) -> Optional[int]:
        with self.db() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
        return int(row["id"]) if row else None

    def revoke_api_key(self, key_id: int, user_id: int, is_admin: bool = False) -> bool:
        now = int(time.time())
        with self.db() as conn:
            if is_admin:
                cur = conn.execute(
                    "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                    (now, key_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE api_keys SET revoked_at = ? "
                    "WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                    (now, key_id, user_id),
                )
        return cur.rowcount > 0

    def authenticate_api_request(self) -> Optional[Dict[str, Any]]:
        """Authenticate an API request via Bearer token or x-api-key header."""
        raw_key = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            raw_key = auth[7:].strip()
        if not raw_key:
            raw_key = (request.headers.get("x-api-key") or "").strip()
        if not raw_key:
            return None

        h = _hash_api_key(raw_key)
        with self.db() as conn:
            row = conn.execute(
                "SELECT k.id AS key_id, k.user_id, u.username "
                "FROM api_keys k JOIN users u ON u.id = k.user_id "
                "WHERE k.key_hash = ? AND k.revoked_at IS NULL",
                (h,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                    (int(time.time()), row["key_id"]),
                )
        return dict(row) if row else None

    def record_usage(
        self,
        user_id: int,
        username: str,
        agent_id: str,
        model: str,
        endpoint: str,
        prompt_tokens: int,
        completion_tokens: int,
        duration_ms: int,
        status_code: int,
    ):
        try:
            with self.db() as conn:
                conn.execute(
                    "INSERT INTO agent_usage "
                    "(user_id, username, agent_id, model, endpoint, prompt_tokens, "
                    "completion_tokens, duration_ms, status_code, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        user_id, username, agent_id, model, endpoint,
                        prompt_tokens, completion_tokens, duration_ms, status_code,
                        int(time.time()),
                    ),
                )
        except Exception:
            pass

    # ---- OpenAI & Anthropic Gateway Proxy ----

    def proxy_inference(self, upstream_path: str, anthropic_mode: bool = False):
        if self.relay_mode:
            msg = "This public relay is monitoring-only (no inbound tunnel into VU). Point your IDE/CLI to augustine.csb.vanderbilt.edu:5111 over campus network or VU VPN."
            err = (
                {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
                if anthropic_mode
                else {"error": {"message": msg, "type": "service_unavailable"}}
            )
            return jsonify(err), 503
        caller = self.authenticate_api_request()
        if not caller:
            err = (
                {"type": "error", "error": {"type": "authentication_error", "message": "Invalid or missing API key. Create one at compute.oliverlaboratory.com."}}
                if anthropic_mode
                else {"error": {"message": "Invalid or missing API key. Create one at compute.oliverlaboratory.com.", "type": "authentication_error"}}
            )
            return jsonify(err), 401

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": {"message": "Invalid JSON body"}}), 400

        req_model = payload.get("model")
        agent_id = self.resolve_agent_id(req_model)
        if not agent_id:
            available = list(self.runtimes.keys())
            msg = f"Unknown model {req_model!r}. Available lab agents: {', '.join(available)}"
            err = (
                {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
                if anthropic_mode
                else {"error": {"message": msg, "type": "invalid_request_error"}}
            )
            return jsonify(err), 400

        rt = self.runtimes[agent_id]
        settings = self.get_settings(agent_id)
        if not settings["enabled"]:
            msg = f"Agent {agent_id} is currently disabled by admin."
            return jsonify({"error": {"message": msg, "type": "service_unavailable"}}), 503

        # Auto-wake if not ready
        need_wake = False
        with rt.lock:
            if rt.state != STATE_READY:
                need_wake = True

        if need_wake:
            if not settings["auto_wake"]:
                msg = (
                    f"Agent {agent_id} is idle and auto-wake is disabled. "
                    f"Wake it at https://compute.oliverlaboratory.com."
                )
                return jsonify({"error": {"message": msg, "type": "service_unavailable"}}), 503
            ok, wake_msg = self.wake_agent(agent_id, wait=True)
            if not ok:
                # Suggest alternative ready/available agents
                alts = [
                    a["id"]
                    for a in self.get_status_payload()["agents"]
                    if a["id"] != agent_id
                    and a["settings"]["enabled"]
                    and (a["state"] == STATE_READY or a["pool"].get("free_gpus", 0) > 0)
                ]
                alt_hint = f" Available alternatives: {', '.join(alts)}." if alts else ""
                msg = f"{wake_msg}.{alt_hint} Check https://compute.oliverlaboratory.com."
                err = (
                    {"type": "error", "error": {"type": "overloaded_error", "message": msg}}
                    if anthropic_mode
                    else {"error": {"message": msg, "type": "service_unavailable"}}
                )
                return jsonify(err), 503

        # Rewrite model to vLLM's served model name (= agent_id)
        fwd_payload = dict(payload)
        fwd_payload["model"] = agent_id
        # vLLM Anthropic API rejects max_tokens=0 (Claude Code cache warmup sends 0)
        if anthropic_mode and fwd_payload.get("max_tokens") == 0:
            fwd_payload["max_tokens"] = 1

        is_stream = bool(fwd_payload.get("stream"))
        url = f"http://127.0.0.1:{rt.config['local_port']}{upstream_path}"
        fwd_headers = {"Content-Type": "application/json"}
        for hdr in ("anthropic-version", "anthropic-beta"):
            if hdr in request.headers:
                fwd_headers[hdr] = request.headers[hdr]

        start_t = time.time()
        with rt.lock:
            rt.in_flight += 1
            rt.last_activity_at = start_t

        try:
            upstream = self._http.post(
                url,
                json=fwd_payload,
                headers=fwd_headers,
                stream=is_stream,
                timeout=(15, 600),
            )
        except Exception as e:
            with rt.lock:
                rt.in_flight = max(0, rt.in_flight - 1)
            msg = f"Upstream error contacting {agent_id}: {e}"
            return jsonify({"error": {"message": msg, "type": "api_error"}}), 502

        if not is_stream:
            try:
                body = upstream.content
                status_code = upstream.status_code
                pt, ct = 0, 0
                try:
                    j = upstream.json()
                    usage = j.get("usage") or {}
                    pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                    ct = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                except Exception:
                    pass
                self.record_usage(
                    caller["user_id"], caller["username"], agent_id, rt.config["model_id"],
                    upstream_path, pt, ct, int((time.time() - start_t) * 1000), status_code,
                )
                return Response(
                    body,
                    status=status_code,
                    content_type=upstream.headers.get("Content-Type", "application/json"),
                )
            finally:
                with rt.lock:
                    rt.in_flight = max(0, rt.in_flight - 1)
                    rt.last_activity_at = time.time()

        # Streaming SSE response
        def _generate():
            pt, ct = 0, 0
            status_code = upstream.status_code
            try:
                for chunk in upstream.iter_content(chunk_size=None):
                    if chunk:
                        with rt.lock:
                            rt.last_activity_at = time.time()
                        # Best-effort parse usage from final SSE event
                        if b'"usage"' in chunk:
                            try:
                                for raw_line in chunk.decode("utf-8", errors="ignore").splitlines():
                                    if raw_line.startswith("data: "):
                                        obj = json.loads(raw_line[6:])
                                        u = obj.get("usage") or (obj.get("message") or {}).get("usage")
                                        if isinstance(u, dict):
                                            pt = max(pt, int(u.get("prompt_tokens") or u.get("input_tokens") or 0))
                                            ct = max(ct, int(u.get("completion_tokens") or u.get("output_tokens") or 0))
                            except Exception:
                                pass
                        yield chunk
            finally:
                upstream.close()
                with rt.lock:
                    rt.in_flight = max(0, rt.in_flight - 1)
                    rt.last_activity_at = time.time()
                self.record_usage(
                    caller["user_id"], caller["username"], agent_id, rt.config["model_id"],
                    upstream_path, pt, ct, int((time.time() - start_t) * 1000), status_code,
                )

        return Response(
            stream_with_context(_generate()),
            status=upstream.status_code,
            content_type=upstream.headers.get("Content-Type", "text/event-stream"),
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )


def create_agents_blueprint(manager: AgentManager) -> Blueprint:
    bp = Blueprint("agents", __name__)

    # ---- Dashboard Control & Monitoring API (session login required) ----

    @bp.route("/api/agents", methods=["GET"])
    @login_required
    def api_agents_status():
        return jsonify(manager.get_status_payload())

    @bp.route("/api/agents/<agent_id>/wake", methods=["POST"])
    @login_required
    def api_agent_wake(agent_id):
        if manager.relay_mode:
            return jsonify({"ok": False, "message": "Dashboard is in push-only relay mode. Connect via VU network/VPN to wake agents on augustine:5111."}), 409
        if agent_id not in manager.runtimes:
            return jsonify({"error": f"Unknown agent {agent_id!r}"}), 404
        ok, msg = manager.wake_agent(agent_id, wait=False)
        return jsonify({"ok": ok, "message": msg}), (202 if ok else 409)

    @bp.route("/api/agents/<agent_id>/unload", methods=["POST"])
    @login_required
    def api_agent_unload(agent_id):
        if manager.relay_mode:
            return jsonify({"ok": False, "message": "Dashboard is in push-only relay mode. Connect via VU network/VPN to yield agents on augustine:5111."}), 409
        if agent_id not in manager.runtimes:
            return jsonify({"error": f"Unknown agent {agent_id!r}"}), 404
        reason = f"Yielded for compute by {current_user.username}"
        ok, msg = manager.unload_agent(agent_id, reason=reason, target_state=STATE_IDLE)
        return jsonify({"ok": ok, "message": msg})

    @bp.route("/api/agents/<agent_id>/settings", methods=["POST"])
    @login_required
    def api_agent_settings(agent_id):
        if agent_id not in manager.runtimes:
            return jsonify({"error": f"Unknown agent {agent_id!r}"}), 404
        if current_user.username not in manager.admin_users:
            return jsonify({"error": "Admin privileges required to change agent settings"}), 403
        data = request.get_json(silent=True) or {}
        try:
            updated = manager.update_settings(
                agent_id,
                enabled=data.get("enabled"),
                auto_wake=data.get("auto_wake"),
                idle_timeout_sec=data.get("idle_timeout_sec"),
            )
        except (TypeError, ValueError) as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "settings": updated})

    @bp.route("/api/agents/<agent_id>/logs", methods=["GET"])
    @login_required
    def api_agent_logs(agent_id):
        if agent_id not in manager.runtimes:
            return jsonify({"error": f"Unknown agent {agent_id!r}"}), 404
        lines = min(300, max(10, int(request.args.get("lines", 80))))
        return jsonify({"agent_id": agent_id, "logs": manager.get_agent_logs(agent_id, lines=lines)})

    # ---- API Key management (admin-only) ----

    @bp.route("/api/agent-keys", methods=["GET"])
    @login_required
    def api_keys_list():
        if current_user.username not in manager.admin_users:
            return jsonify({"error": "Admin privileges required to manage API keys"}), 403
        return jsonify(manager.list_api_keys(user_id=None))

    @bp.route("/api/agent-keys", methods=["POST"])
    @login_required
    def api_keys_create():
        if current_user.username not in manager.admin_users:
            return jsonify({"error": "Admin privileges required to create API keys"}), 403
        data = request.get_json(silent=True) or {}
        label = data.get("label") or ""
        target_username = (data.get("username") or current_user.username).strip().lower()
        target_uid = manager.resolve_user_id(target_username)
        if target_uid is None:
            return jsonify({"error": f"Unknown user {target_username!r}"}), 404
        created = manager.create_api_key(target_uid, label=label)
        created["username"] = target_username
        return jsonify(created), 201

    @bp.route("/api/agent-keys/<int:key_id>/revoke", methods=["POST"])
    @login_required
    def api_keys_revoke(key_id):
        if current_user.username not in manager.admin_users:
            return jsonify({"error": "Admin privileges required to revoke API keys"}), 403
        ok = manager.revoke_api_key(key_id, int(current_user.id), is_admin=True)
        if not ok:
            return jsonify({"error": "Key not found"}), 404
        return jsonify({"ok": True})

    # ---- OpenAI-Compatible API Gateway ----

    @bp.route("/v1/models", methods=["GET"])
    def v1_models():
        caller = manager.authenticate_api_request()
        if not caller:
            return jsonify({"error": {"message": "Invalid or missing API key", "type": "authentication_error"}}), 401
        now = int(time.time())
        models = []
        for aid, rt in manager.runtimes.items():
            settings = manager.get_settings(aid)
            if not settings["enabled"]:
                continue
            models.append({
                "id": aid,
                "object": "model",
                "created": now,
                "owned_by": "oliver-lab",
                "meta": {
                    "name": rt.config["name"],
                    "model_id": rt.config["model_id"],
                    "gpu_label": rt.config["gpu_label"],
                    "state": rt.state,
                    "max_model_len": rt.config.get("max_model_len", 65536),
                },
            })
        return jsonify({"object": "list", "data": models})

    @bp.route("/v1/chat/completions", methods=["POST"])
    def v1_chat_completions():
        return manager.proxy_inference("/v1/chat/completions", anthropic_mode=False)

    @bp.route("/v1/completions", methods=["POST"])
    def v1_completions():
        return manager.proxy_inference("/v1/completions", anthropic_mode=False)

    # ---- Anthropic Messages API Gateway (for Claude Code!) ----

    @bp.route("/v1/messages", methods=["POST"])
    def v1_messages():
        return manager.proxy_inference("/v1/messages", anthropic_mode=True)

    @bp.route("/v1/messages/count_tokens", methods=["POST"])
    def v1_messages_count_tokens():
        return manager.proxy_inference("/v1/messages/count_tokens", anthropic_mode=True)

    return bp
