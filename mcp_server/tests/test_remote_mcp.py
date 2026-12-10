"""End-to-end tests for Remote Streamable HTTP MCP + OAuth 2.1 + PKCE + DCR."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import uvicorn

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import remote_server
import server as mcp_server_mod
from config import WorkspaceConfig


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_cfg(tmp_path: Path) -> WorkspaceConfig:
    repo = tmp_path / "repo"
    return WorkspaceConfig(
        repo_root=repo,
        workspace_root=repo / "workspace",
        data_dir=repo / "data",
        db_path=repo / "data" / "tasks.db",
        inbox_dir=repo / "workspace" / "inbox",
        tasks_dir=repo / "workspace" / "tasks",
        artifacts_dir=repo / "workspace" / "artifacts",
        schedules_dir=repo / "workspace" / "schedules",
        exec_mode="workspace_only",
    )


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier-" + ("a" * 40)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def test_remote_oauth21_pkce_dcr_and_streamable_http_e2e(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app, provider = remote_server.build_remote_app(
        cfg,
        public_base_url=base_url,
        bind_host="127.0.0.1",
        bind_port=port,
        allow_local_redirects=False,
    )
    owner_passcode = provider.rotate_owner_passcode("Owner-Secret-Pass-2026!")

    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait until server responds on /healthz
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = httpx2.get(f"{base_url}/healthz", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        pytest.fail("Remote MCP uvicorn server failed to start.")

    async def _run() -> None:
        async with httpx2.AsyncClient(base_url=base_url, follow_redirects=False) as client:
            # 0. /healthz returns version, dynamic tool_count, and Cache-Control: no-store
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.headers.get("cache-control") == "no-store"
            assert health.json() == {
                "status": "ok",
                "mode": "remote-streamable-http",
                "version": mcp_server_mod.SERVER_VERSION,
                "tool_count": 35,
            }
            assert health.json()["version"] == "0.3.0"

            # 1. Unauthenticated /mcp must reject with 401 + RFC 9728 resource_metadata
            unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert unauth.status_code == 401
            www_auth = unauth.headers.get("www-authenticate", "")
            assert "resource_metadata=" in www_auth

            # 2. Discovery endpoints (RFC 9728 + RFC 8414 + OIDC alias)
            prm = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert prm.status_code == 200
            assert prm.json()["resource"] == f"{base_url}/mcp"

            asm = await client.get("/.well-known/oauth-authorization-server")
            assert asm.status_code == 200
            meta = asm.json()
            canonical_issuer = meta["issuer"]
            assert canonical_issuer == base_url
            assert "S256" in meta.get("code_challenge_methods_supported", [])

            oidc = await client.get("/.well-known/openid-configuration")
            assert oidc.status_code == 200
            assert oidc.json()["token_endpoint"] == meta["token_endpoint"]

            # 3. DCR must block untrusted redirect_uri
            bad_dcr = await client.post(
                "/register",
                json={
                    "client_name": "Evil Client",
                    "redirect_uris": ["https://evil.example/cb"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
            )
            assert bad_dcr.status_code == 400

            # 4. DCR accepts Google Gemini redirect URI
            google_redirect = "https://oauth-redirect.googleusercontent.com/r/gemini-test"
            good_dcr = await client.post(
                "/register",
                json={
                    "client_name": "Gemini App Test",
                    "redirect_uris": [google_redirect],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert good_dcr.status_code == 201, good_dcr.text
            reg = good_dcr.json()
            assert "application_type" not in reg
            client_id = reg["client_id"]
            client_secret = reg["client_secret"]

            # 5. Authorize -> redirects to /consent
            verifier, challenge = _pkce_pair()
            auth_resp = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": google_redirect,
                    "scope": "mcp:tools",
                    "state": "st-123",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": f"{base_url}/mcp",
                },
            )
            assert auth_resp.status_code == 302
            consent_url = auth_resp.headers["location"]
            assert "/consent?req=" in consent_url

            # 6. Load consent page & extract CSRF token
            consent_path = urlparse(consent_url).path + "?" + urlparse(consent_url).query
            page = await client.get(consent_path)
            assert page.status_code == 200
            req_id = parse_qs(urlparse(consent_url).query)["req"][0]
            csrf_match = re.search(r'name="csrf"\s+value="([^"]+)"', page.text)
            assert csrf_match
            csrf = csrf_match.group(1)

            # Wrong passcode must fail with 401
            bad_login = await client.post(
                "/consent",
                data={"req": req_id, "csrf": csrf, "passcode": "wrong-pass", "decision": "approve"},
            )
            assert bad_login.status_code == 401

            # Correct passcode redirects to Google redirect URI with code, state, and RFC 9207 iss
            good_login = await client.post(
                "/consent",
                data={"req": req_id, "csrf": csrf, "passcode": owner_passcode, "decision": "approve"},
            )
            assert good_login.status_code == 302
            cb = urlparse(good_login.headers["location"])
            assert cb.hostname == "oauth-redirect.googleusercontent.com"
            cb_qs = parse_qs(cb.query)
            assert cb_qs["state"] == ["st-123"]
            assert cb_qs["iss"] == [canonical_issuer]
            code = cb_qs["code"][0]

            # 7. Exchange authorization code + PKCE verifier for access + refresh tokens
            tok_resp = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": google_redirect,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": verifier,
                    "resource": f"{base_url}/mcp",
                },
            )
            assert tok_resp.status_code == 200, tok_resp.text
            tok_data = tok_resp.json()
            access_token = tok_data["access_token"]
            refresh_token = tok_data["refresh_token"]

            # 8. Real MCP Streamable HTTP session using Bearer token
            authed_http = httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15.0,
            )
            async with authed_http:
                async with streamable_http_client(f"{base_url}/mcp", http_client=authed_http) as (r, w):
                    async with ClientSession(r, w) as session:
                        init = await session.initialize()
                        assert init.server_info.name == "gemini-task-workspace"

                        tools = await session.list_tools()
                        names = {t.name for t in tools.tools}
                        assert len(tools.tools) == 35
                        assert {
                            "workspace_roots",
                            "workspace_brief",
                            "workspace_code_pack",
                            "workspace_set_dir",
                            "workspace_write",
                            "workspace_write_batch",
                            "workspace_read",
                            "workspace_read_batch",
                            "workspace_patch",
                            "workspace_patch_preview",
                            "workspace_patch_commit",
                            "workspace_patch_batch",
                            "workspace_delete",
                            "git_read",
                            "skill_list",
                            "skill_load",
                            "spec_handoff",
                            "spec_status",
                            "run_command_task",
                        }.issubset(names)
                        assert "git_exec" not in names

                        read_only_tools = {
                            "workspace_roots",
                            "workspace_brief",
                            "workspace_code_pack",
                            "workspace_list",
                            "workspace_read",
                            "workspace_read_batch",
                            "workspace_search",
                            "git_read",
                            "skill_list",
                            "skill_load",
                            "spec_status",
                            "task_list",
                            "task_get",
                            "run_status",
                            "schedule_list",
                        }
                        for tool in tools.tools:
                            dumped = tool.model_dump(by_alias=True, exclude_none=True)
                            assert "outputSchema" not in dumped, f"Unexpected outputSchema on {tool.name}"
                            schema_json = json.dumps(dumped.get("inputSchema", {}))
                            assert "anyOf" not in schema_json, f"Unexpected anyOf on {tool.name}"
                            assert "$defs" not in schema_json, f"Unexpected $defs on {tool.name}"
                            assert "$ref" not in schema_json, f"Unexpected $ref on {tool.name}"
                            ann = dumped.get("annotations", {})
                            assert "readOnlyHint" in ann, f"Missing readOnlyHint on {tool.name}"
                            assert "destructiveHint" in ann, f"Missing destructiveHint on {tool.name}"
                            assert "idempotentHint" in ann, f"Missing idempotentHint on {tool.name}"
                            assert "openWorldHint" in ann, f"Missing openWorldHint on {tool.name}"
                            if tool.name in read_only_tools:
                                assert ann["readOnlyHint"] is True, f"{tool.name} must be readOnlyHint=True"
                                assert ann["destructiveHint"] is False, f"{tool.name} must be destructiveHint=False"
                            if tool.name in {
                                "workspace_set_dir",
                                "workspace_write_batch",
                                "workspace_patch",
                                "workspace_patch_batch",
                                "spec_handoff",
                            }:
                                assert ann["destructiveHint"] is False

                        roots_res = await session.call_tool("workspace_roots", {})
                        roots_data = json.loads(roots_res.content[0].text)
                        assert "active_context" in roots_data

                        brief_res = await session.call_tool("workspace_brief", {"path": "."})
                        brief_data = json.loads(brief_res.content[0].text)
                        assert "allowed_roots" in brief_data
                        assert "entries" in brief_data

                        await session.call_tool(
                            "workspace_write",
                            {"path": "inbox/remote_test.txt", "content": "hello-from-gemini-app"},
                        )
                        read_res = await session.call_tool(
                            "workspace_read",
                            {"path": "inbox/remote_test.txt"},
                        )
                        read_data = json.loads(read_res.content[0].text)
                        assert "hello-from-gemini-app" in read_data["content"]
                        assert len(read_data["sha256"]) == 64

                        patch_res = await session.call_tool(
                            "workspace_patch",
                            {
                                "path": "inbox/remote_test.txt",
                                "expected_sha256": read_data["sha256"],
                                "old_text": "gemini-app",
                                "new_text": "gemini-app-patched",
                            },
                        )
                        patch_data = json.loads(patch_res.content[0].text)
                        assert patch_data["new_sha256"] != read_data["sha256"]
                        assert "+hello-from-gemini-app-patched" in patch_data["diff"]

                        wb_res = await session.call_tool(
                            "workspace_write_batch",
                            {
                                "files": [
                                    {"path": "inbox/batch_a.txt", "content": "line1\nline2\n"},
                                    {"path": "inbox/batch_b.txt", "content": "foo\nbar\n"},
                                ]
                            },
                        )
                        wb_data = json.loads(wb_res.content[0].text)
                        assert wb_data["succeeded"] == 2

                        pb_res = await session.call_tool(
                            "workspace_patch_batch",
                            {
                                "patches": [
                                    {
                                        "path": "inbox/batch_a.txt",
                                        "expected_sha256": wb_data["files"][0]["sha256"],
                                        "old_text": "line1",
                                        "new_text": "LINE1",
                                    },
                                    {
                                        "path": "inbox/batch_a.txt",
                                        "expected_sha256": wb_data["files"][0]["sha256"],
                                        "old_text": "line2",
                                        "new_text": "LINE2",
                                    },
                                ]
                            },
                        )
                        pb_data = json.loads(pb_res.content[0].text)
                        assert pb_data["succeeded"] == 2
                        assert pb_data["failed"] == 0

                        run_res = await session.call_tool(
                            "run_command_task",
                            {"command": "print('remote-exec-ok')", "shell": "python"},
                        )
                        run_data = json.loads(run_res.content[0].text)
                        assert run_data["status"] == "completed"
                        assert "remote-exec-ok" in run_data["output_tail"]

            # 9. Refresh token rotation with grace window for in-flight old access token
            ref_resp = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert ref_resp.status_code == 200, ref_resp.text
            new_access = ref_resp.json()["access_token"]
            assert new_access != access_token

            # Old non-expired access token stays valid briefly so in-flight turns don't 401
            grace_ok = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 90, "method": "tools/list"},
            )
            assert grace_ok.status_code == 200, grace_ok.text

            new_ok = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {new_access}",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 91, "method": "tools/list"},
            )
            assert new_ok.status_code == 200, new_ok.text

            # 10. Emergency revoke-all immediately invalidates both new and grace-window tokens
            revoked = provider.revoke_all_tokens()
            assert revoked["revoked_access_tokens"] >= 2
            for tok in (new_access, access_token):
                rejected = await client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"jsonrpc": "2.0", "id": 2, "method": "initialize"},
                )
                assert rejected.status_code == 401

            # 11. Pure ASGI trace middleware recorded dur_ms and resp_bytes
            trace_file = cfg.data_dir / "wire_trace.log"
            assert trace_file.exists()
            trace_rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            mcp_post_rows = [r for r in trace_rows if r.get("path") == "/mcp" and r.get("method") == "POST" and r.get("status") == 200]
            assert mcp_post_rows
            assert all("dur_ms" in r and "resp_bytes" in r and r["resp_bytes"] > 0 for r in mcp_post_rows)

    try:
        asyncio.run(_run())
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_healthz_tool_count_without_scheduler_and_notify(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    base_url = "http://127.0.0.1:18865"
    app, _ = remote_server.build_remote_app(
        cfg,
        public_base_url=base_url,
        bind_host="127.0.0.1",
        bind_port=18865,
        include_scheduler_and_notify=False,
    )

    async def _run() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=base_url) as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json() == {
                "status": "ok",
                "mode": "remote-streamable-http",
                "version": mcp_server_mod.SERVER_VERSION,
                "tool_count": 29,
            }

    asyncio.run(_run())
