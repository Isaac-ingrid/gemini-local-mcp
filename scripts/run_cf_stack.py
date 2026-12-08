"""Single-command supervisor for Cloudflare Quick Tunnel + local OAuth 2.1 MCP server."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOME_STATE = Path.home() / ".gemini-local-mcp"
VENV_PY = REPO_ROOT / "mcp_server" / ".venv" / "Scripts" / "python.exe"
REMOTE_SERVER = REPO_ROOT / "mcp_server" / "remote_server.py"
MANAGE_REMOTE = REPO_ROOT / "mcp_server" / "manage_remote.py"
URL_RE = re.compile(r"(https://[a-z0-9-]+\.trycloudflare\.com)")


def _load_runtime_json(runtime_config_arg: str) -> dict[str, Any]:
    candidates: list[Path] = []
    if runtime_config_arg.strip():
        candidates.append(Path(runtime_config_arg).expanduser())
    else:
        candidates.append(DEFAULT_HOME_STATE / "runtime.json")
        candidates.append(REPO_ROOT / "data" / "runtime.json")
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


def _find_cloudflared(configured_exe: str = "") -> Path:
    candidates: list[Path] = []
    if configured_exe.strip():
        candidates.append(Path(configured_exe).expanduser())
    which_cf = shutil.which("cloudflared")
    if which_cf:
        candidates.append(Path(which_cf))
    candidates.extend(
        [
            DEFAULT_HOME_STATE / "bin" / "cloudflared.exe",
            REPO_ROOT / "bin" / "cloudflared.exe",
            Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
            Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
        ]
    )
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(
        "cloudflared.exe not found. Install it with 'winget install --id Cloudflare.cloudflared -e' "
        "or place cloudflared.exe in ~/.gemini-local-mcp/bin/cloudflared.exe."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Cloudflare Quick Tunnel (no domain/account needed) + local remote MCP.")
    parser.add_argument("--runtime-config", default="", help="Optional path to runtime.json.")
    parser.add_argument("--port", type=int, default=0, help="Local loopback port (default: 18865).")
    parser.add_argument("--protocol", default="", choices=["", "http2", "quic"])
    parser.add_argument("--workspace", default="", help="Default workspace directory.")
    parser.add_argument("--data-dir", default="", help="Private state/data directory (default: ~/.gemini-local-mcp/data).")
    args = parser.parse_args()

    rt = _load_runtime_json(args.runtime_config)
    port = args.port or int(rt.get("port", 18865))
    protocol = args.protocol or str(rt.get("protocol", "http2")).strip() or "http2"

    data_dir = Path(
        args.data_dir.strip()
        or os.environ.get("GEMINI_TASK_DATA_DIR", "").strip()
        or str(rt.get("data_dir", "")).strip()
        or str(DEFAULT_HOME_STATE / "data")
    ).expanduser().resolve()
    workspace_dir = Path(
        args.workspace.strip()
        or os.environ.get("GEMINI_TASK_WORKSPACE_ROOT", "").strip()
        or str(rt.get("workspace_dir", "")).strip()
        or str(DEFAULT_HOME_STATE / "workspace")
    ).expanduser().resolve()

    data_dir.mkdir(parents=True, exist_ok=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    cf_exe = _find_cloudflared(str(rt.get("cloudflared_exe", "")))

    cf_proc = subprocess.Popen(
        [
            str(cf_exe),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{port}",
            "--protocol",
            protocol,
            "--no-autoupdate",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    found_url: list[str] = []
    ready_evt = threading.Event()
    cf_log = data_dir / "cloudflared.log"

    def _drain_cf() -> None:
        assert cf_proc.stdout is not None
        with cf_log.open("w", encoding="utf-8", errors="replace") as fh:
            for line in cf_proc.stdout:
                fh.write(line)
                fh.flush()
                if not found_url:
                    m = URL_RE.search(line)
                    if m:
                        found_url.append(m.group(1))
                        ready_evt.set()

    t = threading.Thread(target=_drain_cf, daemon=True)
    t.start()

    if not ready_evt.wait(timeout=30.0):
        cf_proc.terminate()
        print("[error] Timed out waiting for trycloudflare.com URL.", flush=True)
        return 1

    public_url = found_url[0]
    (data_dir / "public_url.txt").write_text(public_url + "\n", encoding="utf-8")
    (data_dir / "cloudflared.pid").write_text(f"{cf_proc.pid}\n", encoding="ascii")
    print(f"[cloudflared] Public URL: {public_url}", flush=True)
    print(f"[cloudflared] MCP Endpoint: {public_url}/mcp", flush=True)
    print(f"[state] Data Dir: {data_dir}", flush=True)
    print(f"[state] Workspace Dir: {workspace_dir}", flush=True)

    env = os.environ.copy()
    env["GEMINI_TASK_REPO_ROOT"] = str(REPO_ROOT)
    env["GEMINI_TASK_WORKSPACE_ROOT"] = str(workspace_dir)
    env["GEMINI_TASK_DATA_DIR"] = str(data_dir)
    env["GEMINI_MCP_PUBLIC_BASE_URL"] = public_url
    env["GEMINI_MCP_BIND_HOST"] = "127.0.0.1"
    env["GEMINI_MCP_BIND_PORT"] = str(port)

    subprocess.run(
        [str(VENV_PY), str(MANAGE_REMOTE), "--public-url", public_url, "init"],
        env=env,
        check=True,
    )

    mcp_proc = subprocess.Popen(
        [
            str(VENV_PY),
            str(REMOTE_SERVER),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--public-url",
            public_url,
        ],
        cwd=str(REPO_ROOT),
        env=env,
    )
    (data_dir / "remote_mcp.pid").write_text(f"{mcp_proc.pid}\n", encoding="ascii")

    def _shutdown(*_a: object) -> None:
        for p in (mcp_proc, cf_proc):
            if p.poll() is None:
                p.terminate()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        while True:
            if cf_proc.poll() is not None:
                print(f"[cloudflared] exited with code {cf_proc.returncode}", flush=True)
                break
            if mcp_proc.poll() is not None:
                print(f"[remote-mcp] exited with code {mcp_proc.returncode}", flush=True)
                break
            time.sleep(1.0)
    finally:
        _shutdown()
        for p in (mcp_proc, cf_proc):
            try:
                p.wait(timeout=5.0)
            except Exception:
                p.kill()
        for name in ("cloudflared.pid", "remote_mcp.pid"):
            (data_dir / name).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
