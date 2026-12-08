"""Local owner CLI for managing OAuth 2.1 credentials and emergency revocation."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import ensure_layout, load_config
from remote_auth import LocalOAuthProvider


def _credentials_file(data_dir: Path) -> Path:
    return data_dir / "owner_credentials.json"


def _build_provider(public_url: str | None = None) -> tuple[LocalOAuthProvider, Path]:
    cfg = ensure_layout(load_config())
    issuer = (
        (public_url or os.environ.get("GEMINI_MCP_PUBLIC_BASE_URL") or "https://localhost").strip()
    )
    provider = LocalOAuthProvider(cfg.data_dir / "oauth.db", issuer_url=issuer)
    return provider, cfg.data_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage local remote MCP OAuth credentials.")
    parser.add_argument("--public-url", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Initialize owner passcode and static OAuth client credentials.")
    sub.add_parser("status", help="Show non-secret OAuth status summary.")
    sub.add_parser("rotate-passcode", help="Rotate owner passcode and update local credentials file.")
    sub.add_parser("revoke-all", help="Immediately revoke all active OAuth tokens and codes.")
    args = parser.parse_args()

    provider, data_dir = _build_provider(args.public_url)
    cred_path = _credentials_file(data_dir)

    if args.cmd == "init":
        res = provider.ensure_owner_and_static_client()
        existing = {}
        if cred_path.exists():
            try:
                existing = json.loads(cred_path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        payload = {
            "owner_passcode": res.owner_passcode or existing.get("owner_passcode", "(already initialized; run rotate-passcode to regenerate)"),
            "static_client_id": res.static_client_id,
            "static_client_secret": res.static_client_secret,
            "note": "Keep this file strictly local on Windows. Never upload to VPS or Git.",
        }
        cred_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"initialized": True, "credentials_file": str(cred_path), "static_client_id": res.static_client_id}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "status":
        print(json.dumps(provider.get_summary(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "rotate-passcode":
        new_pass = provider.rotate_owner_passcode()
        existing = {}
        if cred_path.exists():
            try:
                existing = json.loads(cred_path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        res = provider.ensure_owner_and_static_client()
        existing.update(
            {
                "owner_passcode": new_pass,
                "static_client_id": res.static_client_id,
                "static_client_secret": res.static_client_secret,
            }
        )
        cred_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"rotated": True, "credentials_file": str(cred_path)}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "revoke-all":
        counts = provider.revoke_all_tokens()
        print(json.dumps(counts, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
