#!/usr/bin/env python3
"""Aoi Private Server Backend API (`web` API Controller — 26-Dyno Isolated Cluster Engine).

Manages 1 API controller (`web`) + 25 isolated 512 MB hosting nodes (`mall1`..`mall25`).
- 100% Isolated Per-Slot Control: deploying, editing, restarting, stopping, or deleting
  one slot NEVER restarts or affects any other running slot!
- Per-slot live pull-config (`GET /api/internal/config/<slot>`)
- Per-slot HTTP reverse proxy (`/mall<1-25>` & `/mall<1-25>/<path>`) for Vercel `/<user>/<app>` URLs
- Real-time RAM/CPU telemetry & strict `Private Server` log sanitization
- Atomic `POST /api/sync-all` for multi-server failover & instant rehosting
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from buildpack_manager import PRESET_CATALOG, parse_apt_packages, parse_buildpack_list
from launcher import MAX_SLOTS, SLOTS, discover_heroku_app_from_key
from sanitizer import sanitize_logs, sanitize_payload, sanitize_text

BASE_DIR = Path(tempfile.gettempdir()) / "mall"
STATE_FILE = BASE_DIR / "mall_api_state.json"
LOCK = threading.RLock()


def log(msg: str) -> None:
    print(f"[Private-Server-API] {sanitize_text(msg)}", flush=True)


def _default_slot_config(slot: int) -> dict[str, Any]:
    env_json_raw = os.getenv(f"ENV_JSON_{slot}", "").strip()
    custom_env: dict[str, str] = {}
    if env_json_raw:
        try:
            parsed = json.loads(env_json_raw)
            if isinstance(parsed, dict):
                custom_env = {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            pass
    return {
        "slot": slot,
        "name": f"node-{slot}",
        "repo": os.getenv(f"REPO_{slot}", "").strip(),
        "github_token": os.getenv(f"GITHUB_TOKEN_{slot}", "").strip(),
        "fallback_archive_url": os.getenv(f"FALLBACK_ARCHIVE_URL_{slot}", "").strip(),
        "start_command": os.getenv(f"START_COMMAND_{slot}", "").strip(),
        "start_file": os.getenv(f"START_FILE_{slot}", "").strip(),
        "requirements_file": os.getenv(f"REQUIREMENTS_FILE_{slot}", "").strip(),
        "web_port": int(os.getenv(f"WEB_PORT_{slot}", str(10000 + slot)) or (10000 + slot)),
        "buildpacks": parse_buildpack_list(os.getenv(f"BUILDPACKS_{slot}", "")),
        "apt_packages": parse_apt_packages(os.getenv(f"APT_PACKAGES_{slot}", "")),
        "custom_env": custom_env,
        "auto_deploy": False,
    }


class PrivateServerClusterHub:
    """Central API controller, isolated per-slot orchestrator, reverse proxy, and auto-rehost engine."""

    def __init__(self) -> None:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        self.started_at = time.time()
        self.api_secret = os.getenv("MALL_API_SECRET", "").strip()
        self.platform_key = os.getenv("HEROKU_API_KEY", "").strip()
        self.platform_app_name = (
            os.getenv("HEROKU_APP_NAME", "").strip()
            or os.getenv("HEROKU_APP_DEFAULT_DOMAIN_NAME", "").replace(".herokuapp.com", "").strip()
        )
        self.platform_app_id = os.getenv("HEROKU_APP_ID", "").strip()
        self.master_url = os.getenv("MALL_MASTER_URL", "").strip().rstrip("/")
        self.github_token = os.getenv("GITHUB_TOKEN", "").strip()
        self.last_host_header = ""
        self.frontend_url = (
            os.getenv("AOI_FRONTEND_URL", "").strip()
            or os.getenv("FRONTEND_URL", "").strip()
            or "https://host-repository.vercel.app"
        ).rstrip("/")
        self._last_frontend_slot_sync: dict[int, float] = {s: 0.0 for s in SLOTS}

        self.configs: dict[int, dict[str, Any]] = {s: _default_slot_config(s) for s in SLOTS}
        self.telemetry: dict[int, dict[str, Any]] = {
            s: {
                "slot": s,
                "state": "stopped",
                "remote_state": "",
                "pid": None,
                "uptime_sec": 0,
                "ram_used_mb": 0.0,
                "ram_limit_mb": 512.0,
                "ram_percent": 0.0,
                "cpu_percent": 0.0,
                "last_seen": 0.0,
                "mode": "private_server",
                "repo_url": self.configs[s]["repo"],
                "commit_sha": "",
                "start_command": self.configs[s]["start_command"],
                "child_web_port": self.configs[s]["web_port"],
                "fallback_web_port": 12000 + s,
                "child_web_listening": False,
                "fallback_web_listening": False,
                "buildpacks": self.configs[s]["buildpacks"],
                "apt_packages": self.configs[s]["apt_packages"],
                "bp_manifest": {"results": [], "binaries": {}},
                "logs": [],
                "stream_logs": [],
                "cmd_history": [],
            }
            for s in SLOTS
        }
        self.pending_actions: dict[int, list[dict[str, Any]]] = {s: [] for s in SLOTS}
        self.pending_http: dict[int, list[dict[str, Any]]] = {s: [] for s in SLOTS}
        self.http_waiters: dict[str, dict[str, Any]] = {}
        self._last_formation_poll = 0.0
        self._formation_cache: dict[str, Any] = {"connected": False, "nodes_up": 0}
        self._last_log_fetch: dict[int, float] = {s: 0.0 for s in SLOTS}

        self._load_persisted_state()
        threading.Thread(target=self._startup_orchestrator, daemon=True).start()

    def _startup_orchestrator(self) -> None:
        time.sleep(1.5)
        if self.platform_key:
            try:
                self.auto_discover_and_sync(host_hint=self.last_host_header)
            except Exception as exc:
                log(f"Startup discovery notice: {exc}")
        try:
            self.bootstrap_configs_from_frontend()
        except Exception as exc:
            log(f"Startup frontend sync notice: {exc}")

    def _apply_frontend_slot_cfg(self, slot: int, cfg: dict[str, Any]) -> None:
        if not isinstance(cfg, dict) or not cfg.get("repo"):
            return
        with LOCK:
            cur = self.configs[slot]
            cur["repo"] = str(cfg.get("repo") or "").strip()
            if "github_token" in cfg:
                tok_val = str(cfg.get("github_token") or "").strip()
                if tok_val:
                    cur["github_token"] = tok_val
            if cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl"):
                cur["fallback_archive_url"] = str(
                    cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl") or ""
                ).strip()
            cur["start_command"] = str(cfg.get("start_command") or "").strip()
            cur["start_file"] = str(cfg.get("start_file") or "").strip()
            cur["requirements_file"] = str(cfg.get("requirements_file") or "").strip()
            cur["buildpacks"] = list(cfg.get("buildpacks") or [])
            cur["apt_packages"] = list(cfg.get("apt_packages") or [])
            if isinstance(cfg.get("custom_env"), dict):
                cur["custom_env"] = {str(k): str(v) for k, v in cfg["custom_env"].items()}
            cur["auto_deploy"] = bool(cfg.get("auto_deploy", cur.get("auto_deploy", False)))
            self.telemetry[slot]["repo_url"] = cur["repo"]
            self.telemetry[slot]["start_command"] = cur["start_command"]
            self.telemetry[slot]["buildpacks"] = cur["buildpacks"]
            self.telemetry[slot]["apt_packages"] = cur["apt_packages"]

    def _frontend_pull_headers(self) -> dict[str, str]:
        headers = {"User-Agent": "Aoi-Private-Server-Cluster/3.3"}
        if self.api_secret:
            headers["X-API-Secret"] = self.api_secret
        if self.master_url:
            headers["X-Backend-Url"] = self.master_url
        return headers

    def bootstrap_configs_from_frontend(self) -> int:
        """Restore all 25 slot configs + fresh GitHub tokens from Vercel after Heroku 24h dyno cycling."""
        if not self.frontend_url:
            return 0
        params: dict[str, str] = {}
        if self.master_url:
            params["backendUrl"] = self.master_url
        if self.platform_app_name:
            params["appName"] = self.platform_app_name
        qs = urllib.parse.urlencode(params)
        url = f"{self.frontend_url}/api/internal/backend-config" + (f"?{qs}" if qs else "")
        req = urllib.request.Request(url, headers=self._frontend_pull_headers())
        with urllib.request.urlopen(req, timeout=22) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok") or not isinstance(data.get("apps"), list):
            return 0
        restored = 0
        for item in data["apps"]:
            try:
                slot = int(item.get("slot", 0))
            except Exception:
                continue
            if 1 <= slot <= MAX_SLOTS and item.get("repo"):
                self._apply_frontend_slot_cfg(slot, item)
                restored += 1
        if restored > 0:
            self.save_state()
            log(f"Bootstrapped {restored} slot config(s) with fresh GitHub tokens from frontend.")
        return restored

    def refresh_slot_from_frontend(self, slot: int, force_refresh: bool = False) -> bool:
        """Pull latest config and freshly refreshed GitHub App token for a single slot."""
        if not self.frontend_url:
            return False
        now = time.time()
        has_repo = bool(self.configs[slot].get("repo"))
        if not force_refresh and has_repo and (now - self._last_frontend_slot_sync.get(slot, 0.0)) < 30.0:
            return False
        self._last_frontend_slot_sync[slot] = now
        params: dict[str, str] = {"slot": str(slot)}
        if force_refresh:
            params["refresh"] = "1"
        if self.master_url:
            params["backendUrl"] = self.master_url
        if self.platform_app_name:
            params["appName"] = self.platform_app_name
        url = f"{self.frontend_url}/api/internal/backend-config?{urllib.parse.urlencode(params)}"
        try:
            req = urllib.request.Request(url, headers=self._frontend_pull_headers())
            with urllib.request.urlopen(req, timeout=22) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and isinstance(data.get("config"), dict) and data["config"].get("repo"):
                self._apply_frontend_slot_cfg(slot, data["config"])
                self.save_state()
                return True
        except Exception as exc:
            log(f"Frontend slot #{slot} refresh notice: {exc}")
        return False

    def _load_persisted_state(self) -> None:
        if not STATE_FILE.is_file():
            return
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            for s in SLOTS:
                saved = data.get("configs", {}).get(str(s))
                if isinstance(saved, dict):
                    for k in (
                        "repo",
                        "github_token",
                        "fallback_archive_url",
                        "start_command",
                        "start_file",
                        "requirements_file",
                        "web_port",
                        "buildpacks",
                        "apt_packages",
                        "custom_env",
                        "auto_deploy",
                    ):
                        if k in saved and (saved[k] or k == "auto_deploy"):
                            self.configs[s][k] = saved[k]
            if data.get("platform_app_name") and not self.platform_app_name:
                self.platform_app_name = data["platform_app_name"]
            if data.get("platform_key") and not self.platform_key:
                self.platform_key = data["platform_key"]
            if data.get("master_url") and not self.master_url:
                self.master_url = data["master_url"]
            if data.get("frontend_url"):
                self.frontend_url = str(data["frontend_url"]).strip().rstrip("/")
        except Exception as exc:
            log(f"State load notice: {exc}")

    def save_state(self) -> None:
        with LOCK:
            payload = {
                "configs": {str(s): self.configs[s] for s in SLOTS},
                "platform_app_name": self.platform_app_name,
                "platform_key": self.platform_key,
                "master_url": self.master_url,
                "frontend_url": self.frontend_url,
                "updated_at": time.time(),
            }
            try:
                STATE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            except OSError as exc:
                log(f"State save notice: {exc}")

    # ------------------------------------------------------------------
    # Upstream Infrastructure Bridge (Internal Only — Isolated Operations)
    # ------------------------------------------------------------------
    def upstream_ready(self) -> bool:
        return bool(self.platform_key and self.platform_app_name)

    def _upstream_request(self, method: str, path: str, body: dict | None = None, app_override: str = "") -> Any:
        if not self.platform_key:
            raise RuntimeError("Server control key is not configured.")
        target_app = app_override or self.platform_app_name
        if not target_app:
            raise RuntimeError("Private Server cluster identifier is not resolved yet.")
        url = f"https://api.heroku.com/apps/{target_app}{path}"
        headers = {
            "Accept": "application/vnd.heroku+json; version=3",
            "Authorization": f"Bearer {self.platform_key}",
            "Content-Type": "application/json",
            "User-Agent": "Aoi-Private-Server-Cluster/3.2",
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def auto_discover_and_sync(self, api_key: str | None = None, host_hint: str = "") -> tuple[bool, str]:
        if api_key is not None and api_key.strip():
            self.platform_key = api_key.strip()
        if not self.platform_key:
            return False, "Server control key is missing."

        info = discover_heroku_app_from_key(
            self.platform_key,
            preferred_app=self.platform_app_name,
            host_hint=host_hint or self.last_host_header,
        )
        if not info.get("name"):
            return False, "Could not auto-discover Private Server cluster with the provided key."

        with LOCK:
            self.platform_app_name = info["name"]
            self.platform_app_id = info.get("id", "")
            if info.get("web_url"):
                self.master_url = info["web_url"].rstrip("/")

        try:
            cvars = self._upstream_request("GET", "/config-vars")
            if isinstance(cvars, dict):
                with LOCK:
                    if cvars.get("GITHUB_TOKEN") and not self.github_token:
                        self.github_token = str(cvars["GITHUB_TOKEN"]).strip()
                    for s in SLOTS:
                        cfg = self.configs[s]
                        if not cfg["repo"] and cvars.get(f"REPO_{s}"):
                            cfg["repo"] = str(cvars[f"REPO_{s}"]).strip()
                            self.telemetry[s]["repo_url"] = cfg["repo"]
                        if not cfg["github_token"] and cvars.get(f"GITHUB_TOKEN_{s}"):
                            cfg["github_token"] = str(cvars[f"GITHUB_TOKEN_{s}"]).strip()
                        if not cfg["start_command"] and cvars.get(f"START_COMMAND_{s}"):
                            cfg["start_command"] = str(cvars[f"START_COMMAND_{s}"]).strip()
                            self.telemetry[s]["start_command"] = cfg["start_command"]
                        if not cfg["start_file"] and cvars.get(f"START_FILE_{s}"):
                            cfg["start_file"] = str(cvars[f"START_FILE_{s}"]).strip()
                        if not cfg["requirements_file"] and cvars.get(f"REQUIREMENTS_FILE_{s}"):
                            cfg["requirements_file"] = str(cvars[f"REQUIREMENTS_FILE_{s}"]).strip()
                        if not cfg["buildpacks"] and cvars.get(f"BUILDPACKS_{s}"):
                            cfg["buildpacks"] = parse_buildpack_list(str(cvars[f"BUILDPACKS_{s}"]))
                            self.telemetry[s]["buildpacks"] = cfg["buildpacks"]
                        if not cfg["apt_packages"] and cvars.get(f"APT_PACKAGES_{s}"):
                            cfg["apt_packages"] = parse_apt_packages(str(cvars[f"APT_PACKAGES_{s}"]))
                            self.telemetry[s]["apt_packages"] = cfg["apt_packages"]
                        if not cfg["custom_env"] and cvars.get(f"ENV_JSON_{s}"):
                            try:
                                parsed_env = json.loads(str(cvars[f"ENV_JSON_{s}"]))
                                if isinstance(parsed_env, dict):
                                    cfg["custom_env"] = {str(k): str(v) for k, v in parsed_env.items()}
                            except Exception:
                                pass
        except Exception as exc:
            log(f"Cluster config read notice: {exc}")

        self.save_state()
        self.refresh_formation(force=True)
        return True, "Connected to Aoi Private Server Cluster."

    def fetch_slot_stream_logs(self, slot: int, force: bool = False) -> list[str]:
        if not self.upstream_ready():
            return []
        now = time.time()
        if not force and (now - self._last_log_fetch.get(slot, 0.0)) < 4.0:
            return self.telemetry[slot].get("stream_logs", [])
        self._last_log_fetch[slot] = now

        try:
            session = self._upstream_request("POST", "/log-sessions", {"lines": 220, "tail": False})
            log_url = session.get("logplex_url")
            if not log_url:
                return []
            req = urllib.request.Request(log_url, headers={"User-Agent": "Aoi-Private-Server-Logs/3.2"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw_text = resp.read().decode("utf-8", errors="ignore")

            all_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
            tag1 = f"[mall{slot}."
            tag2 = f"[mall{slot}]"
            tag3 = f"[private-server-node-{slot}]"
            filtered = [
                ln
                for ln in all_lines
                if (tag1 in ln or tag2 in ln or tag3 in ln or f" mall{slot}." in ln)
            ]
            clean_lines = sanitize_logs(filtered[-200:])
            with LOCK:
                self.telemetry[slot]["stream_logs"] = clean_lines
            return clean_lines
        except Exception as exc:
            log(f"Log stream notice for node-{slot}: {exc}")
            return self.telemetry[slot].get("stream_logs", [])

    def refresh_formation(self, force: bool = False) -> dict[str, Any]:
        if not self.platform_key:
            return {"connected": False, "nodes_up": 0}
        if not self.platform_app_name:
            self.auto_discover_and_sync(host_hint=self.last_host_header)
        if not self.upstream_ready():
            return {"connected": False, "nodes_up": 0}

        now = time.time()
        if not force and (now - self._last_formation_poll) < 5.0:
            return self._formation_cache
        self._last_formation_poll = now

        try:
            dynos = self._upstream_request("GET", "/dynos")
            dyno_list = dynos if isinstance(dynos, list) else []
            by_type: dict[str, str] = {}
            nodes_up = 0
            for d in dyno_list:
                dtype = str(d.get("type") or "")
                dstate = str(d.get("state") or "")
                by_type[dtype] = dstate
                if dtype.startswith("mall") and dstate in ("up", "starting"):
                    nodes_up += 1

            with LOCK:
                for s in SLOTS:
                    self.telemetry[s]["remote_state"] = by_type.get(f"mall{s}", "")

            self._formation_cache = {
                "connected": True,
                "nodes_up": nodes_up,
                "total_slots": MAX_SLOTS,
            }
            return self._formation_cache
        except Exception as exc:
            self._formation_cache = {
                "connected": False,
                "nodes_up": 0,
                "error": sanitize_text(str(exc)),
            }
            return self._formation_cache

    def scale_slot(self, slot: int, quantity: int) -> tuple[bool, str]:
        """Scale ONLY `mall{slot}` (0 or 1). Never touches or restarts any other slot!"""
        if not self.upstream_ready():
            return False, "Private Server cluster control key is not configured."
        try:
            self._upstream_request("PATCH", f"/formation/mall{slot}", {"quantity": quantity})
            self.refresh_formation(force=True)
            state_label = "started" if quantity > 0 else "stopped"
            return True, f"Private Server Node #{slot} {state_label}."
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            return False, sanitize_text(f"Node #{slot} scale error ({exc.code}): {err_body or exc.reason}")
        except Exception as exc:
            return False, sanitize_text(f"Node #{slot} scale error: {exc}")

    def restart_only_slot(self, slot: int) -> tuple[bool, str]:
        """Restart ONLY `mall{slot}` without affecting any other running slot!"""
        if self.is_slot_tunnel_alive(slot):
            self.enqueue_action(slot, "restart", {})
            return True, f"Restarted Private Server Node #{slot} (isolated)."
        if not self.upstream_ready():
            return False, "Private Server cluster control key is not configured."
        try:
            # DELETE /dynos/mall{slot} restarts ONLY that single dyno type!
            self._upstream_request("DELETE", f"/dynos/mall{slot}")
            return True, f"Restarted Private Server Node #{slot}."
        except Exception:
            # If dyno wasn't scaled up yet, scale it up
            return self.scale_slot(slot, 1)

    def clear_slot(self, slot: int) -> tuple[bool, str]:
        """Clear and stop ONLY `mall{slot}`. Never calls PATCH /config-vars!"""
        with LOCK:
            self.configs[slot] = {
                "slot": slot,
                "name": f"node-{slot}",
                "repo": "",
                "github_token": "",
                "fallback_archive_url": "",
                "start_command": "",
                "start_file": "",
                "requirements_file": "",
                "web_port": 10000 + slot,
                "buildpacks": [],
                "apt_packages": [],
                "custom_env": {},
                "auto_deploy": False,
            }
            self.telemetry[slot]["state"] = "stopped"
            self.telemetry[slot]["repo_url"] = ""
            self.telemetry[slot]["ram_used_mb"] = 0.0
            self.telemetry[slot]["ram_percent"] = 0.0
            self.telemetry[slot]["cpu_percent"] = 0.0
            self.telemetry[slot]["uptime_sec"] = 0
            self.telemetry[slot]["pid"] = None
            self.telemetry[slot]["logs"] = []
            self.telemetry[slot]["stream_logs"] = []
        self.save_state()
        if self.is_slot_tunnel_alive(slot):
            self.enqueue_action(slot, "stop_child", {})
        if self.upstream_ready():
            self.scale_slot(slot, 0)
        return True, f"Cleared and stopped Private Server Node #{slot} (other nodes unaffected)."

    # ------------------------------------------------------------------
    # Atomic Sync & Auto-Rehost Engine (`POST /api/sync-all`)
    # ------------------------------------------------------------------
    def sync_all_and_rehost(
        self,
        apps: list[dict[str, Any]],
        platform_key: str = "",
        rehost: bool = True,
    ) -> dict[str, Any]:
        """Syncs all assigned apps for THIS backend server (slots 1..25) without wiping
        unrelated servers, and ensures MALL_MASTER_URL is set so workers pull live configs.
        """
        if platform_key.strip():
            self.platform_key = platform_key.strip()
        if self.platform_key and not self.platform_app_name:
            self.auto_discover_and_sync(api_key=self.platform_key, host_hint=self.last_host_header)

        desired_by_slot: dict[int, dict[str, Any]] = {}
        for app in apps:
            try:
                slot = int(app.get("slot", 0))
            except Exception:
                continue
            if 1 <= slot <= MAX_SLOTS:
                desired_by_slot[slot] = app

        formation_updates: list[dict[str, Any]] = []
        rehosted_slots: list[int] = []
        stopped_slots: list[int] = []

        with LOCK:
            for s in SLOTS:
                app = desired_by_slot.get(s)
                if app and str(app.get("repo") or app.get("repoUrl") or "").strip():
                    repo_url = str(app.get("repo") or app.get("repoUrl") or "").strip()
                    branch = str(app.get("branch") or "").strip()
                    if branch and "/tree/" not in repo_url and "#" not in repo_url:
                        repo_url = f"{repo_url.rstrip('/')}#{branch}"
                    raw_bp = app.get("buildpacks") or []
                    bps = (
                        [str(x).strip() for x in raw_bp if str(x).strip()]
                        if isinstance(raw_bp, list)
                        else parse_buildpack_list(str(raw_bp))
                    )
                    raw_apt = app.get("apt_packages") or app.get("aptPackages") or []
                    apts = (
                        [str(x).strip() for x in raw_apt if str(x).strip()]
                        if isinstance(raw_apt, list)
                        else parse_apt_packages(str(raw_apt))
                    )
                    raw_env = app.get("custom_env") or app.get("envVars") or {}
                    c_env = (
                        {str(k): str(v) for k, v in raw_env.items() if str(k).strip()}
                        if isinstance(raw_env, dict)
                        else {}
                    )

                    self.configs[s] = {
                        "slot": s,
                        "name": f"node-{s}",
                        "repo": repo_url,
                        "github_token": str(app.get("github_token") or app.get("githubToken") or "").strip(),
                        "fallback_archive_url": str(
                            app.get("fallback_archive_url") or app.get("fallbackArchiveUrl") or ""
                        ).strip(),
                        "start_command": str(app.get("start_command") or app.get("startCommand") or "").strip(),
                        "start_file": str(app.get("start_file") or app.get("startFile") or "").strip(),
                        "requirements_file": str(app.get("requirements_file") or app.get("requirementsFile") or "").strip(),
                        "web_port": int(app.get("web_port") or (10000 + s)),
                        "buildpacks": bps,
                        "apt_packages": apts,
                        "custom_env": c_env,
                        "auto_deploy": bool(app.get("auto_deploy") or app.get("autoDeploy")),
                    }
                    self.telemetry[s]["repo_url"] = repo_url
                    desired_state = str(app.get("desired_state") or app.get("status") or "running").lower()
                    should_run = desired_state in ("running", "deploying", "starting", "up")
                    formation_updates.append({"type": f"mall{s}", "quantity": 1 if should_run else 0})
                    if should_run:
                        rehosted_slots.append(s)
                    else:
                        stopped_slots.append(s)
                else:
                    self.configs[s] = {
                        "slot": s,
                        "name": f"node-{s}",
                        "repo": "",
                        "github_token": "",
                        "fallback_archive_url": "",
                        "start_command": "",
                        "start_file": "",
                        "requirements_file": "",
                        "web_port": 10000 + s,
                        "buildpacks": [],
                        "apt_packages": [],
                        "custom_env": {},
                        "auto_deploy": False,
                    }
                    self.telemetry[s]["repo_url"] = ""
                    self.telemetry[s]["state"] = "stopped"
                    formation_updates.append({"type": f"mall{s}", "quantity": 0})
                    stopped_slots.append(s)

        self.save_state()

        errors: list[str] = []
        if self.upstream_ready():
            # Ensure MALL_MASTER_URL is set once so newly booted workers pull configs from web API
            if self.master_url and os.getenv("MALL_MASTER_URL", "").strip() != self.master_url:
                try:
                    self._upstream_request("PATCH", "/config-vars", {"MALL_MASTER_URL": self.master_url})
                except Exception:
                    pass

            if rehost and formation_updates:
                try:
                    self._upstream_request("PATCH", "/formation", {"updates": formation_updates})
                except Exception as exc:
                    log(f"Batch scale fallback: {exc}")
                    for item in formation_updates:
                        try:
                            self._upstream_request(
                                "PATCH",
                                f"/formation/{item['type']}",
                                {"quantity": item["quantity"]},
                            )
                        except Exception as sub_exc:
                            if item["quantity"] > 0:
                                errors.append(sanitize_text(f"{item['type']} start error: {sub_exc}"))

            self.refresh_formation(force=True)
        else:
            errors.append("Server control key not configured on backend; saved state in controller memory only.")

        for s in rehosted_slots:
            if self.is_slot_tunnel_alive(s):
                self.enqueue_action(s, "update_config", {"config": self.configs[s]})
                if rehost:
                    self.enqueue_action(s, "rebuild", {})
        for s in stopped_slots:
            if self.is_slot_tunnel_alive(s):
                self.enqueue_action(s, "stop_child", {})

        return {
            "ok": len(errors) == 0 or len(rehosted_slots) > 0,
            "message": (
                f"Synced & auto-rehosted {len(rehosted_slots)} active app(s) across 25 Private Server nodes."
                if not errors
                else f"Synced {len(rehosted_slots)} active app(s) with {len(errors)} notice(s)."
            ),
            "rehosted_count": len(rehosted_slots),
            "rehosted_slots": rehosted_slots,
            "stopped_count": len(stopped_slots),
            "total_slots": MAX_SLOTS,
            "errors": errors,
            "slots": [self.get_slot_status(s) for s in SLOTS],
        }

    # ------------------------------------------------------------------
    # Tunnel Heartbeat, Status & Per-Slot HTTP Reverse Proxy
    # ------------------------------------------------------------------
    def enqueue_action(self, slot: int, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with LOCK:
            item = {
                "id": uuid.uuid4().hex[:10],
                "action": action,
                "payload": payload or {},
                "created_at": time.time(),
            }
            self.pending_actions[slot].append(item)
            return item

    def is_slot_tunnel_alive(self, slot: int) -> bool:
        with LOCK:
            return (time.time() - self.telemetry[slot].get("last_seen", 0.0)) < 18.0

    def handle_tunnel_report(self, slot: int, data: dict[str, Any]) -> dict[str, Any]:
        with LOCK:
            tel = self.telemetry[slot]
            tel["last_seen"] = time.time()
            tel["state"] = str(data.get("state", tel["state"]))
            tel["pid"] = data.get("pid")
            tel["uptime_sec"] = int(data.get("uptime_sec", 0) or 0)
            tel["ram_used_mb"] = float(data.get("ram_used_mb", 0.0) or 0.0)
            tel["ram_limit_mb"] = float(data.get("ram_limit_mb", 512.0) or 512.0)
            tel["ram_percent"] = float(data.get("ram_percent", 0.0) or 0.0)
            tel["cpu_percent"] = float(data.get("cpu_percent", 0.0) or 0.0)
            tel["child_web_listening"] = bool(data.get("child_web_listening", False))
            tel["mode"] = "private_server"
            if data.get("repo_url"):
                tel["repo_url"] = data["repo_url"]
            if data.get("commit_sha"):
                tel["commit_sha"] = str(data["commit_sha"])[:40]
            if data.get("start_command"):
                tel["start_command"] = data["start_command"]
            if "bp_manifest" in data and isinstance(data["bp_manifest"], dict):
                tel["bp_manifest"] = data["bp_manifest"]
            if "logs" in data and isinstance(data["logs"], list) and data["logs"]:
                tel["logs"] = sanitize_logs(data["logs"][-200:])
            if "cmd_results" in data and isinstance(data["cmd_results"], list):
                for res in data["cmd_results"]:
                    tel["cmd_history"].append(sanitize_payload(res))
                if len(tel["cmd_history"]) > 30:
                    tel["cmd_history"] = tel["cmd_history"][-30:]

            for resp in data.get("http_responses", []):
                req_id = resp.get("id")
                waiter = self.http_waiters.get(req_id)
                if waiter:
                    waiter["response"] = resp
                    waiter["event"].set()

            actions = list(self.pending_actions[slot])
            self.pending_actions[slot].clear()
            http_reqs = list(self.pending_http[slot])
            self.pending_http[slot].clear()
            return {
                "ok": True,
                "config": self.configs[slot],
                "pending_actions": actions,
                "pending_http": http_reqs,
            }

    def proxy_http_to_slot(
        self,
        slot: int,
        method: str,
        subpath: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes] | None:
        if not self.is_slot_tunnel_alive(slot):
            return None
        target_path = "/" + subpath.lstrip("/")
        if query:
            target_path = f"{target_path}?{query}"

        req_id = uuid.uuid4().hex[:12]
        event = threading.Event()
        waiter: dict[str, Any] = {"event": event, "response": None}
        with LOCK:
            self.http_waiters[req_id] = waiter
            self.pending_http[slot].append(
                {
                    "id": req_id,
                    "method": method,
                    "path": target_path,
                    "headers": {
                        k: v
                        for k, v in headers.items()
                        if k.lower() not in ("host", "content-length", "transfer-encoding", "connection")
                    },
                    "body_b64": base64.b64encode(body).decode("ascii") if body else "",
                }
            )
        try:
            if event.wait(timeout=15.0) and waiter["response"]:
                r = waiter["response"]
                raw_body = base64.b64decode(r.get("body_b64", ""))
                return int(r.get("status", 200)), dict(r.get("headers", {})), raw_body
        finally:
            with LOCK:
                self.http_waiters.pop(req_id, None)
        return None

    def get_slot_status(self, slot: int) -> dict[str, Any]:
        with LOCK:
            tel = dict(self.telemetry[slot])
            cfg = dict(self.configs[slot])
            cfg["has_github_token"] = bool(cfg.pop("github_token", ""))
            alive = (time.time() - tel.get("last_seen", 0.0)) < 18.0
            r_state = tel.get("remote_state", "")

            if not alive:
                if r_state == "up":
                    tel["state"] = "running"
                elif r_state == "starting":
                    tel["state"] = "starting"
                elif r_state == "crashed":
                    tel["state"] = "error"
                elif tel["state"] not in ("stopped", "error", "cloning", "installing_deps", "installing_buildpacks"):
                    tel["state"] = "stopped"
                if tel["state"] == "stopped":
                    tel["ram_used_mb"] = 0.0
                    tel["ram_percent"] = 0.0
                    tel["cpu_percent"] = 0.0
                    tel["uptime_sec"] = 0

            combined_logs: list[str] = []
            if tel.get("stream_logs"):
                combined_logs.extend(tel["stream_logs"])
            if tel.get("logs"):
                for ln in tel["logs"]:
                    if ln not in combined_logs:
                        combined_logs.append(ln)
            tel["logs"] = sanitize_logs(combined_logs[-200:])
            tel.pop("stream_logs", None)
            tel.pop("remote_state", None)

            return {
                "slot": slot,
                "node_name": f"Private Server #{slot}",
                "online": alive or r_state in ("up", "starting"),
                "configured": bool(cfg.get("repo")),
                "config": cfg,
                "telemetry": tel,
            }

    def get_cluster_info(self) -> dict[str, Any]:
        formation = self.refresh_formation(force=False)
        slots_data = [self.get_slot_status(s) for s in SLOTS]
        active_count = sum(1 for item in slots_data if item["online"])
        configured_count = sum(1 for item in slots_data if item["configured"])
        total_ram_used = round(sum(item["telemetry"].get("ram_used_mb", 0.0) for item in slots_data), 1)
        return {
            "ok": True,
            "service": "Aoi Private Server Cluster",
            "status": "online",
            "cluster_ready": self.upstream_ready(),
            "uptime_sec": int(time.time() - self.started_at),
            "total_slots": MAX_SLOTS,
            "active_slots": active_count,
            "configured_slots": configured_count,
            "ram_per_slot_mb": 512,
            "total_ram_used_mb": total_ram_used,
            "total_ram_capacity_mb": MAX_SLOTS * 512,
            "nodes_up": formation.get("nodes_up", active_count),
            "presets": sanitize_payload(PRESET_CATALOG),
            "slots": slots_data,
        }


HUB = PrivateServerClusterHub()


class PrivateServerAPIHandler(BaseHTTPRequestHandler):
    """REST API & Per-Slot Reverse Proxy Handler for Aoi Private Server Backend."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.path.startswith("/api/internal/") or self.path in ("/api/status", "/api/info", "/health"):
            return
        log(f"{self.address_string()} - {fmt % args}")

    def _record_host_header(self) -> None:
        host = self.headers.get("Host", "").strip()
        if host and not host.startswith("127.0.0.1") and not host.startswith("localhost"):
            HUB.last_host_header = host
            if not HUB.master_url:
                proto = self.headers.get("X-Forwarded-Proto", "https")
                HUB.master_url = f"{proto}://{host}"
        fe_hdr = self.headers.get("X-Aoi-Frontend-Url", "").strip().rstrip("/")
        if fe_hdr and fe_hdr.startswith(("https://", "http://")) and fe_hdr != HUB.frontend_url:
            HUB.frontend_url = fe_hdr

    def _add_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Secret")

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self._add_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _is_authorized(self) -> bool:
        if not HUB.api_secret:
            return True
        header_secret = self.headers.get("X-API-Secret", "").strip()
        auth_header = self.headers.get("Authorization", "").strip()
        if header_secret == HUB.api_secret:
            return True
        if auth_header.startswith("Bearer ") and auth_header[7:].strip() == HUB.api_secret:
            return True
        return False

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._add_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _dispatch(self, method: str) -> None:
        self._record_host_header()
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path.rstrip("/") or "/"
        query = parsed.query

        # Public health endpoint
        if method == "GET" and path_only in ("/", "/health"):
            self._send_json(
                {
                    "ok": True,
                    "service": "Aoi Private Server Backend API",
                    "status": "online",
                    "total_slots": MAX_SLOTS,
                    "ram_per_slot_mb": 512,
                    "uptime_sec": int(time.time() - HUB.started_at),
                }
            )
            return

        # Internal worker pull-config endpoint (eliminates cross-slot Config Var restarts!)
        m_icfg = re.match(r"^/api/internal/config/(\d+)$", path_only)
        if m_icfg and method == "GET":
            slot = int(m_icfg.group(1))
            if 1 <= slot <= MAX_SLOTS:
                token_stale = (time.time() - HUB._last_frontend_slot_sync.get(slot, 0.0)) > 1800.0
                force_refresh = "refresh=1" in query or not HUB.configs[slot].get("repo") or token_stale
                HUB.refresh_slot_from_frontend(slot, force_refresh=force_refresh)
                with LOCK:
                    cfg_copy = dict(HUB.configs[slot])
                self._send_json({"ok": True, "slot": slot, "config": cfg_copy})
                return

        # Internal cross-node tunnel endpoint (1..25)
        m_tun = re.match(r"^/api/internal/tunnel/(\d+)$", path_only)
        if m_tun and method == "POST":
            slot = int(m_tun.group(1))
            if 1 <= slot <= MAX_SLOTS:
                reply = HUB.handle_tunnel_report(slot, self._read_json())
                self._send_json(reply)
                return

        # Per-slot HTTP Reverse Proxy (`/mall<1-25>` and `/mall<1-25>/<path>`)
        m_proxy = re.match(r"^/mall(\d+)(?:/(.*))?$", parsed.path)
        if m_proxy:
            slot = int(m_proxy.group(1))
            subpath = m_proxy.group(2) or ""
            if 1 <= slot <= MAX_SLOTS:
                req_body = self._read_body() if method not in ("GET", "HEAD") else b""
                proxied = HUB.proxy_http_to_slot(
                    slot, method, subpath, query, {k: v for k, v in self.headers.items()}, req_body
                )
                if proxied is not None:
                    status, resp_headers, resp_body = proxied
                    self.send_response(status)
                    self._add_cors_headers()
                    for hk, hv in resp_headers.items():
                        if hk.lower() in ("transfer-encoding", "content-length", "connection", "server", "date"):
                            continue
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)
                    return
                self._send_json({"ok": False, "error": f"Private Server #{slot} web endpoint is offline."}, status=503)
                return

        # Protect all external /api/* endpoints when MALL_API_SECRET is set
        if path_only.startswith("/api/") and not self._is_authorized():
            self._send_json({"ok": False, "error": "Unauthorized API secret."}, status=401)
            return

        # Cluster Info & Status
        if method == "GET" and path_only in ("/api/info", "/api/status"):
            self._send_json(HUB.get_cluster_info())
            return

        # Atomic Sync & Auto-Rehost Endpoint
        if method == "POST" and path_only == "/api/sync-all":
            body = self._read_json()
            apps = body.get("apps") if isinstance(body.get("apps"), list) else []
            platform_key = str(body.get("platform_key") or body.get("heroku_api_key") or "").strip()
            rehost = bool(body.get("rehost", True))
            result = HUB.sync_all_and_rehost(apps=apps, platform_key=platform_key, rehost=rehost)
            self._send_json(result)
            return

        # Single Slot Status
        m_st = re.match(r"^/api/dyno/(\d+)/status$", path_only)
        if m_st and method == "GET":
            slot = int(m_st.group(1))
            if 1 <= slot <= MAX_SLOTS:
                self._send_json({"ok": True, **HUB.get_slot_status(slot)})
                return

        # Single Slot Sanitized Logs
        m_logs = re.match(r"^/api/dyno/(\d+)/logs$", path_only)
        if m_logs and method == "GET":
            slot = int(m_logs.group(1))
            if 1 <= slot <= MAX_SLOTS:
                force = "force=1" in query
                if HUB.upstream_ready():
                    HUB.fetch_slot_stream_logs(slot, force=force)
                st = HUB.get_slot_status(slot)
                self._send_json(
                    {
                        "ok": True,
                        "slot": slot,
                        "node_name": f"Private Server #{slot}",
                        "state": st["telemetry"]["state"],
                        "ram_used_mb": st["telemetry"]["ram_used_mb"],
                        "ram_limit_mb": st["telemetry"]["ram_limit_mb"],
                        "ram_percent": st["telemetry"]["ram_percent"],
                        "cpu_percent": st["telemetry"]["cpu_percent"],
                        "uptime_sec": st["telemetry"]["uptime_sec"],
                        "logs": st["telemetry"]["logs"],
                    }
                )
                return

        # Single Slot Deploy / Config Update (100% Isolated — ZERO PATCH /config-vars!)
        m_cfg = re.match(r"^/api/dyno/(\d+)/(config|deploy)$", path_only)
        if m_cfg and method == "POST":
            slot = int(m_cfg.group(1))
            mode = m_cfg.group(2)
            if 1 <= slot <= MAX_SLOTS:
                body = self._read_json()
                with LOCK:
                    cfg = HUB.configs[slot]
                    if "repo" in body or "repoUrl" in body:
                        repo_val = str(body.get("repo") or body.get("repoUrl") or "").strip()
                        branch = str(body.get("branch") or "").strip()
                        if branch and "/tree/" not in repo_val and "#" not in repo_val and repo_val:
                            repo_val = f"{repo_val.rstrip('/')}#{branch}"
                        cfg["repo"] = repo_val
                    if "github_token" in body or "githubToken" in body:
                        cfg["github_token"] = str(body.get("github_token") or body.get("githubToken") or "").strip()
                    if "fallback_archive_url" in body or "fallbackArchiveUrl" in body:
                        fb_url = str(
                            body.get("fallback_archive_url") or body.get("fallbackArchiveUrl") or ""
                        ).strip()
                        if fb_url:
                            cfg["fallback_archive_url"] = fb_url
                    if "start_command" in body or "startCommand" in body:
                        cfg["start_command"] = str(body.get("start_command") or body.get("startCommand") or "").strip()
                    if "start_file" in body or "startFile" in body:
                        cfg["start_file"] = str(body.get("start_file") or body.get("startFile") or "").strip()
                    if "requirements_file" in body or "requirementsFile" in body:
                        cfg["requirements_file"] = str(
                            body.get("requirements_file") or body.get("requirementsFile") or ""
                        ).strip()
                    if "custom_env" in body or "envVars" in body:
                        raw_env = body.get("custom_env") if "custom_env" in body else body.get("envVars")
                        if isinstance(raw_env, dict):
                            cfg["custom_env"] = {str(k): str(v) for k, v in raw_env.items() if str(k).strip()}
                    if "buildpacks" in body:
                        raw_bp = body["buildpacks"]
                        cfg["buildpacks"] = (
                            [str(x).strip() for x in raw_bp if str(x).strip()]
                            if isinstance(raw_bp, list)
                            else parse_buildpack_list(str(raw_bp))
                        )
                    if "apt_packages" in body or "aptPackages" in body:
                        raw_apt = body.get("apt_packages") if "apt_packages" in body else body.get("aptPackages")
                        cfg["apt_packages"] = (
                            [str(x).strip() for x in raw_apt if str(x).strip()]
                            if isinstance(raw_apt, list)
                            else parse_apt_packages(str(raw_apt))
                        )
                    if "auto_deploy" in body or "autoDeploy" in body:
                        cfg["auto_deploy"] = bool(
                            body.get("auto_deploy") if "auto_deploy" in body else body.get("autoDeploy")
                        )
                    if body.get("commitSha"):
                        HUB.telemetry[slot]["commit_sha"] = str(body.get("commitSha"))[:40]
                HUB.save_state()

                msg = f"Saved Private Server Node #{slot} configuration."
                if HUB.is_slot_tunnel_alive(slot):
                    HUB.enqueue_action(slot, "update_config", {"config": HUB.configs[slot]})

                should_start = mode == "deploy" or bool(body.get("restart")) or bool(body.get("start"))
                if should_start:
                    if HUB.is_slot_tunnel_alive(slot):
                        HUB.enqueue_action(slot, "rebuild" if mode == "deploy" else "restart", {})
                        msg = f"Deployed & restarted Private Server Node #{slot} (isolated)."
                    elif HUB.upstream_ready():
                        _, scale_msg = HUB.scale_slot(slot, 1)
                        msg = f"{msg} {scale_msg}"

                self._send_json({"ok": True, "message": sanitize_text(msg), "slot": HUB.get_slot_status(slot)})
                return

        # Single Slot Control (`start`, `stop`, `restart`, `rebuild`) — 100% Isolated!
        m_ctrl = re.match(r"^/api/dyno/(\d+)/control$", path_only)
        if m_ctrl and method == "POST":
            slot = int(m_ctrl.group(1))
            if 1 <= slot <= MAX_SLOTS:
                body = self._read_json()
                fb_ctrl = str(body.get("fallback_archive_url") or body.get("fallbackArchiveUrl") or "").strip()
                if fb_ctrl:
                    with LOCK:
                        HUB.configs[slot]["fallback_archive_url"] = fb_ctrl
                action = str(body.get("action", "restart")).strip().lower()
                if action == "start":
                    if HUB.is_slot_tunnel_alive(slot):
                        HUB.enqueue_action(slot, "start", {})
                        self._send_json({"ok": True, "message": f"Started Private Server Node #{slot}."})
                    else:
                        ok, msg = HUB.scale_slot(slot, 1)
                        self._send_json({"ok": ok, "message": sanitize_text(msg)})
                    return
                if action == "stop":
                    if HUB.is_slot_tunnel_alive(slot):
                        HUB.enqueue_action(slot, "stop_child", {})
                    if HUB.upstream_ready():
                        HUB.scale_slot(slot, 0)
                    with LOCK:
                        HUB.telemetry[slot]["state"] = "stopped"
                        HUB.telemetry[slot]["ram_used_mb"] = 0.0
                        HUB.telemetry[slot]["ram_percent"] = 0.0
                    self._send_json({"ok": True, "message": f"Stopped Private Server Node #{slot}."})
                    return
                if action == "restart":
                    ok, msg = HUB.restart_only_slot(slot)
                    self._send_json({"ok": ok, "message": sanitize_text(msg)})
                    return
                if action == "rebuild":
                    if HUB.is_slot_tunnel_alive(slot):
                        HUB.enqueue_action(slot, "rebuild", {})
                        self._send_json({"ok": True, "message": f"Rebuilding Private Server Node #{slot}."})
                    else:
                        ok, msg = HUB.restart_only_slot(slot)
                        self._send_json({"ok": ok, "message": sanitize_text(msg)})
                    return
                self._send_json({"ok": False, "error": f"Unknown action: {action}"}, status=400)
                return

        # Single Slot Clear / Delete (Isolated!)
        m_clr = re.match(r"^/api/dyno/(\d+)/clear$", path_only)
        if m_clr and method == "POST":
            slot = int(m_clr.group(1))
            if 1 <= slot <= MAX_SLOTS:
                ok, msg = HUB.clear_slot(slot)
                self._send_json({"ok": ok, "message": sanitize_text(msg)})
                return

        # Single Slot Exec Command
        m_exec = re.match(r"^/api/dyno/(\d+)/exec$", path_only)
        if m_exec and method == "POST":
            slot = int(m_exec.group(1))
            if 1 <= slot <= MAX_SLOTS:
                cmd = str(self._read_json().get("command", "")).strip()
                if not cmd:
                    self._send_json({"ok": False, "error": "Command is empty."}, status=400)
                    return
                if HUB.is_slot_tunnel_alive(slot):
                    HUB.enqueue_action(slot, "exec_cmd", {"command": cmd})
                    self._send_json({"ok": True, "message": f"Dispatched command to Private Server Node #{slot}."})
                else:
                    self._send_json(
                        {"ok": False, "error": f"Private Server Node #{slot} is offline. Start it first."},
                        status=400,
                    )
                return

        self._send_json({"ok": False, "error": f"Endpoint not found: {path_only}"}, status=404)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")


def run_mall_server(host: str = "0.0.0.0", port: int | None = None) -> int:
    listen_port = port or int(os.getenv("PORT", os.getenv("MALL_WEB_PORT", "8080")))
    server = ThreadingHTTPServer((host, listen_port), PrivateServerAPIHandler)
    log(f"Aoi Private Server Backend API v3.2 listening on http://{host}:{listen_port} (1 API + {MAX_SLOTS} Isolated Nodes)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_mall_server())
