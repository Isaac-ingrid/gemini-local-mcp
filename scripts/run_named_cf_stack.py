"""Single-command supervisor for Cloudflare Named Tunnel + local OAuth 2.1 MCP server."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOME_STATE = Path.home() / ".gemini-local-mcp"
VENV_PY = REPO_ROOT / "mcp_server" / ".venv" / "Scripts" / "python.exe"
REMOTE_SERVER = REPO_ROOT / "mcp_server" / "remote_server.py"
MANAGE_REMOTE = REPO_ROOT / "mcp_server" / "manage_remote.py"
TOKEN_RE = re.compile(r"(eyJ[A-Za-z0-9+/_\-=.]+)")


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
        "cloudflared.exe not found. Place it in ~/.gemini-local-mcp/bin/cloudflared.exe "
        "or install cloudflared on PATH."
    )


def _load_token(token_path: Path) -> str:
    env_token = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "").strip()
    if env_token:
        match = TOKEN_RE.search(env_token)
        if match:
            return match.group(1)
    if not token_path.exists():
        raise FileNotFoundError(f"Tunnel token file not found: {token_path}")
    for line in token_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = TOKEN_RE.search(stripped)
        if match:
            return match.group(1)
    raise ValueError(
        f"No valid Cloudflare Tunnel token (starting with 'eyJ') found in {token_path}."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Cloudflare Named Tunnel + local remote MCP.")
    parser.add_argument("--runtime-config", default="", help="Optional path to runtime.json.")
    parser.add_argument("--public-url", default="", help="Public HTTPS base URL (e.g. https://mcp.example.com).")
    parser.add_argument("--port", type=int, default=0, help="Local loopback port (default: 18865).")
    parser.add_argument("--protocol", default="", choices=["", "http2", "quic"])
    parser.add_argument("--workspace", default="", help="Default workspace directory.")
    parser.add_argument("--data-dir", default="", help="Private state/data directory (kept outside project roots).")
    parser.add_argument("--token-file", default="", help="Path to cf_tunnel_token.txt.")
    args = parser.parse_args()

    rt = _load_runtime_json(args.runtime_config)

    public_url = (
        args.public_url.strip()
        or os.environ.get("GEMINI_MCP_PUBLIC_BASE_URL", "").strip()
        or str(rt.get("public_url", "")).strip()
    ).rstrip("/")
    if not public_url:
        raise ValueError(
            "Missing public URL. Pass --public-url https://mcp.example.com or configure ~/.gemini-local-mcp/runtime.json."
        )

    port = args.port or int(rt.get("port", 18865))
    protocol = args.protocol or str(rt.get("protocol", "http2")).strip() or "http2"

    default_data_dir = (
        DEFAULT_HOME_STATE / "data"
        if (DEFAULT_HOME_STATE / "data").exists()
        else REPO_ROOT / "data"
    )
    data_dir = Path(
        args.data_dir.strip()
        or os.environ.get("GEMINI_TASK_DATA_DIR", "").strip()
        or str(rt.get("data_dir", "")).strip()
        or str(default_data_dir)
    ).expanduser().resolve()

    default_ws_dir = (
        DEFAULT_HOME_STATE / "workspace"
        if (DEFAULT_HOME_STATE / "workspace").exists()
        else REPO_ROOT / "workspace"
    )
    workspace_dir = Path(
        args.workspace.strip()
        or os.environ.get("GEMINI_TASK_WORKSPACE_ROOT", "").strip()
        or str(rt.get("workspace_dir", "")).strip()
        or str(default_ws_dir)
    ).expanduser().resolve()

    token_file = Path(
        args.token_file.strip()
        or str(rt.get("token_file", "")).strip()
        or str(data_dir / "cf_tunnel_token.txt")
    ).expanduser().resolve()

    data_dir.mkdir(parents=True, exist_ok=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    cf_exe = _find_cloudflared(str(rt.get("cloudflared_exe", "")))
    token = _load_token(token_file)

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

    cf_env = os.environ.copy()
    cf_env["TUNNEL_TOKEN"] = token
    cf_log = (data_dir / "cloudflared_named.log").open("w", encoding="utf-8", errors="replace")
    cf_proc = subprocess.Popen(
        [
            str(cf_exe),
            "tunnel",
            "--protocol",
            protocol,
            "--no-autoupdate",
            "run",
        ],
        stdout=cf_log,
        stderr=subprocess.STDOUT,
        env=cf_env,
    )
    (data_dir / "cloudflared.pid").write_text(f"{cf_proc.pid}\n", encoding="ascii")
    (data_dir / "public_url.txt").write_text(public_url + "\n", encoding="utf-8")
    print(f"[stack] Local MCP (PID {mcp_proc.pid}) + Cloudflare Named Tunnel (PID {cf_proc.pid}) started.", flush=True)
    print(f"[stack] Data Dir: {data_dir}", flush=True)
    print(f"[stack] Default Workspace: {workspace_dir}", flush=True)
    print(f"[stack] Public MCP Endpoint: {public_url}/mcp", flush=True)

    def _shutdown(*_a: object) -> None:
        for p in (cf_proc, mcp_proc):
            if p.poll() is None:
                p.terminate()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        while True:
            if mcp_proc.poll() is not None:
                print(f"[remote-mcp] exited with code {mcp_proc.returncode}", flush=True)
                break
            if cf_proc.poll() is not None:
                print(f"[cloudflared] exited with code {cf_proc.returncode}", flush=True)
                break
            time.sleep(1.0)
    finally:
        _shutdown()
        for p in (cf_proc, mcp_proc):
            try:
                p.wait(timeout=5.0)
            except Exception:
                p.kill()
        cf_log.close()
        for name in ("cloudflared.pid", "remote_mcp.pid"):
            (data_dir / name).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
