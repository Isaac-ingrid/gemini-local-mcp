"""Single-command supervisor for Cloudflare Quick Tunnel + local OAuth 2.1 MCP server."""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_CF = REPO_ROOT / "bin" / "cloudflared.exe"
VENV_PY = REPO_ROOT / "mcp_server" / ".venv" / "Scripts" / "python.exe"
REMOTE_SERVER = REPO_ROOT / "mcp_server" / "remote_server.py"
MANAGE_REMOTE = REPO_ROOT / "mcp_server" / "manage_remote.py"
DATA_DIR = REPO_ROOT / "data"
URL_RE = re.compile(r"(https://[a-z0-9-]+\.trycloudflare\.com)")


def _find_cloudflared() -> Path:
    if BIN_CF.exists():
        return BIN_CF
    for p in (
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
    ):
        if p.exists():
            return p
    raise FileNotFoundError(f"cloudflared.exe not found at {BIN_CF}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Cloudflare Quick Tunnel + local remote MCP.")
    parser.add_argument("--port", type=int, default=18865)
    parser.add_argument("--protocol", default="http2", choices=["http2", "quic"])
    parser.add_argument("--workspace", default=str(REPO_ROOT / "workspace"))
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cf_exe = _find_cloudflared()

    cf_proc = subprocess.Popen(
        [
            str(cf_exe),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{args.port}",
            "--protocol",
            args.protocol,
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
    cf_log = DATA_DIR / "cloudflared.log"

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
    (DATA_DIR / "public_url.txt").write_text(public_url + "\n", encoding="utf-8")
    (DATA_DIR / "cloudflared.pid").write_text(f"{cf_proc.pid}\n", encoding="ascii")
    print(f"[cloudflared] Public URL: {public_url}", flush=True)
    print(f"[cloudflared] MCP Endpoint: {public_url}/mcp", flush=True)

    env = os.environ.copy()
    env["GEMINI_TASK_REPO_ROOT"] = str(REPO_ROOT)
    env["GEMINI_TASK_WORKSPACE_ROOT"] = args.workspace
    env["GEMINI_TASK_DATA_DIR"] = str(DATA_DIR)
    env["GEMINI_MCP_PUBLIC_BASE_URL"] = public_url
    env["GEMINI_MCP_BIND_HOST"] = "127.0.0.1"
    env["GEMINI_MCP_BIND_PORT"] = str(args.port)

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
            str(args.port),
            "--public-url",
            public_url,
        ],
        cwd=str(REPO_ROOT),
        env=env,
    )
    (DATA_DIR / "remote_mcp.pid").write_text(f"{mcp_proc.pid}\n", encoding="ascii")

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
            (DATA_DIR / name).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
