"""Local Streamable HTTP + OAuth 2.1 MCP server for Gemini App remote access.

Listens strictly on 127.0.0.1 (intended to sit behind a VPS HTTPS reverse proxy
reached via SSH reverse tunnel, or Cloudflare Tunnel).
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import uvicorn
from mcp.server import MCPServer
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import task_board
from config import WorkspaceConfig, ensure_layout, load_allowed_roots, load_config
from remote_auth import DEFAULT_SCOPES, LocalOAuthProvider
from server import SERVER_DESCRIPTION, SERVER_INSTRUCTIONS, SERVER_VERSION, register_workspace_capabilities

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 18865


def _render_consent_html(
    *,
    request_id: str,
    csrf_token: str,
    client_name: str,
    client_id: str,
    redirect_host: str,
    workspace_root: str,
    scopes: list[str],
    error_message: str = "",
) -> str:
    err_html = (
        f'<div class="err">{html.escape(error_message)}</div>' if error_message else ""
    )
    scopes_str = html.escape(", ".join(scopes))
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>授权访问本机 MCP 工作区</title>
<style>
  body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; background: #0f172a; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh; margin: 0; padding: 16px; }}
  .card {{ width: 100%; max-width: 460px; background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 24px; box-shadow: 0 20px 50px rgba(0,0,0,.4); }}
  h1 {{ font-size: 18px; margin: 0 0 12px; color: #f8fafc; }}
  .meta {{ background: #0f172a; border-radius: 8px; padding: 12px; font-size: 13px; line-height: 1.6; margin-bottom: 16px; word-break: break-all; }}
  .meta b {{ color: #94a3b8; }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #cbd5e1; }}
  input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 14px; }}
  .err {{ background: #450a0a; border: 1px solid #ef4444; color: #fecaca; padding: 10px; border-radius: 8px; font-size: 13px; margin-bottom: 12px; }}
  .actions {{ display: flex; gap: 10px; margin-top: 16px; }}
  button {{ flex: 1; padding: 10px 14px; border: 0; border-radius: 8px; font-size: 14px; font-weight: 600; cursor: pointer; }}
  .approve {{ background: #2563eb; color: #fff; }}
  .deny {{ background: #334155; color: #e2e8f0; }}
</style>
</head>
<body>
  <div class="card">
    <h1>授权访问 Windows 本机工作区</h1>
    <div class="meta">
      <div><b>客户端：</b>{html.escape(client_name)} ({html.escape(client_id)})</div>
      <div><b>回调域名：</b>{html.escape(redirect_host)}</div>
      <div><b>授权范围：</b>{scopes_str}</div>
      <div><b>限定目录：</b>{html.escape(workspace_root)}</div>
    </div>
    {err_html}
    <form method="post" action="/consent">
      <input type="hidden" name="req" value="{html.escape(request_id)}" />
      <input type="hidden" name="csrf" value="{html.escape(csrf_token)}" />
      <label for="passcode">请输入本机管理员授权口令（Owner Passcode）</label>
      <input id="passcode" name="passcode" type="password" autocomplete="off" required />
      <div class="actions">
        <button class="approve" type="submit" name="decision" value="approve">确认授权</button>
        <button class="deny" type="submit" name="decision" value="deny" formnovalidate>拒绝</button>
      </div>
    </form>
  </div>
</body>
</html>"""


def _consent_headers() -> dict[str, str]:
    google_targets = (
        "https://oauth-redirect.googleusercontent.com "
        "https://oauth-redirect-sandbox.googleusercontent.com "
        "https://oauth-redirect-test.googleusercontent.com "
        "https://vertexaisearch.cloud.google.com "
        "https://gemini.google.com"
    )
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {google_targets}; frame-ancestors 'none'"
        ),
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
    }


SENSITIVE_JSON_KEYS = frozenset(
    {"client_secret", "access_token", "refresh_token", "passcode", "code", "code_verifier"}
)


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("<REDACTED>" if str(k).lower() in SENSITIVE_JSON_KEYS else _redact_obj(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj(x) for x in obj]
    return obj


def _strip_trailing_slash_metadata(data: dict[str, Any]) -> dict[str, Any]:
    """Ensure RFC 8414 / RFC 9728 issuer URLs have no Pydantic-added trailing slash."""
    out = dict(data)
    if isinstance(out.get("issuer"), str):
        out["issuer"] = out["issuer"].rstrip("/")
    if isinstance(out.get("authorization_servers"), list):
        out["authorization_servers"] = [
            s.rstrip("/") if isinstance(s, str) else s for s in out["authorization_servers"]
        ]
    return out


def _preview_mcp_json_response(raw_resp: bytes) -> Any:
    try:
        parsed_rpc = json.loads(raw_resp.decode("utf-8", errors="replace"))
    except Exception:
        return f"<non-json len={len(raw_resp)}>"
    if not isinstance(parsed_rpc, dict):
        return None
    if "error" in parsed_rpc:
        return {"error": parsed_rpc["error"]}
    res_obj = parsed_rpc.get("result")
    if not isinstance(res_obj, dict):
        return None
    if isinstance(res_obj.get("tools"), list):
        return {
            "tools_count": len(res_obj["tools"]),
            "sample": [t.get("name") for t in res_obj["tools"][:5] if isinstance(t, dict)],
        }
    if "protocolVersion" in res_obj:
        return {
            "protocolVersion": res_obj.get("protocolVersion"),
            "serverInfo": res_obj.get("serverInfo"),
        }
    if "content" in res_obj:
        return {
            "isError": bool(res_obj.get("isError", False)),
            "content_items": len(res_obj.get("content", [])),
        }
    return {"result_keys": sorted(res_obj.keys())}


def _transform_response_body(
    path: str,
    raw_resp: bytes,
    req_body_preview: Any,
) -> tuple[bytes, Any, str | None]:
    """Normalize OAuth discovery/DCR JSON or summarize MCP JSON without changing SSE streams."""
    if path.startswith("/.well-known/"):
        try:
            parsed = json.loads(raw_resp.decode("utf-8"))
            normalized = _strip_trailing_slash_metadata(parsed)
            new_body = json.dumps(normalized, separators=(",", ":")).encode("utf-8")
            return new_body, normalized, "application/json"
        except Exception:
            return raw_resp, None, None

    if path == "/register":
        try:
            parsed_resp = json.loads(raw_resp.decode("utf-8", errors="replace"))
            # Do not inject OIDC `application_type: "native"` when the client omitted it.
            if (
                isinstance(parsed_resp, dict)
                and isinstance(req_body_preview, dict)
                and "application_type" not in req_body_preview
                and "application_type" in parsed_resp
            ):
                parsed_resp.pop("application_type", None)
                raw_resp = json.dumps(parsed_resp, separators=(",", ":")).encode("utf-8")
            return raw_resp, _redact_obj(parsed_resp), None
        except Exception:
            return raw_resp, f"<non-json len={len(raw_resp)}>", None

    return raw_resp, _preview_mcp_json_response(raw_resp), None


class OAuthCompatAndTraceMiddleware:
    """Pure ASGI middleware to normalize OAuth JSON and trace redacted wire metrics.

    Avoids Starlette BaseHTTPMiddleware so long-lived SSE GET /mcp streams pass
    through without extra background task wrappers.
    """

    def __init__(self, app: ASGIApp, *, trace_log_path: Path) -> None:
        self.app = app
        self.trace_log_path = trace_log_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        t0 = time.perf_counter()
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        query = (scope.get("query_string") or b"").decode("latin-1", errors="replace")
        req_headers = Headers(scope=scope)
        should_trace = path.startswith(("/.well-known/", "/register", "/authorize", "/token", "/mcp"))

        req_body_preview: Any = None
        app_receive: Receive = receive
        if should_trace and method in ("POST", "PUT"):
            req_chunks: list[bytes] = []
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    break
                if msg["type"] == "http.request":
                    body_part = msg.get("body", b"")
                    if body_part:
                        req_chunks.append(body_part)
                    if not msg.get("more_body", False):
                        break
            raw_req = b"".join(req_chunks)
            if raw_req:
                try:
                    req_body_preview = _redact_obj(json.loads(raw_req.decode("utf-8", errors="replace")))
                except Exception:
                    req_body_preview = f"<non-json len={len(raw_req)}>"

            body_sent = False

            async def replay_receive() -> Message:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": raw_req, "more_body": False}
                return await receive()

            app_receive = replay_receive

        status_code = 0
        www_auth = ""
        resp_bytes = 0
        resp_body_preview: Any = None
        buffer_response = False
        pending_start: Message | None = None
        resp_chunks: list[bytes] = []
        canceled = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, www_auth, resp_bytes, resp_body_preview
            nonlocal buffer_response, pending_start

            msg_type = message["type"]
            if msg_type == "http.response.start":
                status_code = int(message.get("status", 200))
                hdrs = MutableHeaders(scope=message)
                www_auth = hdrs.get("www-authenticate", "")
                resp_ct = hdrs.get("content-type", "").lower()
                buffer_response = (
                    (path.startswith("/.well-known/") and status_code == 200)
                    or (path == "/register")
                    or (
                        path == "/mcp"
                        and method == "POST"
                        and status_code == 200
                        and resp_ct.startswith("application/json")
                    )
                )
                if buffer_response:
                    pending_start = message
                    return
                await send(message)
                return

            if msg_type == "http.response.body":
                chunk = message.get("body", b"")
                if not buffer_response:
                    resp_bytes += len(chunk)
                    await send(message)
                    return

                if chunk:
                    resp_chunks.append(chunk)
                if message.get("more_body", False):
                    return

                raw_resp = b"".join(resp_chunks)
                out_bytes, resp_body_preview, media_override = _transform_response_body(
                    path, raw_resp, req_body_preview
                )
                resp_bytes = len(out_bytes)
                assert pending_start is not None
                out_headers = MutableHeaders(scope=pending_start)
                out_headers["content-length"] = str(len(out_bytes))
                if media_override:
                    out_headers["content-type"] = media_override
                await send(pending_start)
                await send({"type": "http.response.body", "body": out_bytes, "more_body": False})
                return

            await send(message)

        try:
            await self.app(scope, app_receive, send_wrapper)
        except BaseException as exc:
            if type(exc).__name__ == "CancelledError":
                canceled = True
            raise
        finally:
            if should_trace:
                dur_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                entry = {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "method": method,
                    "path": path,
                    "query": query,
                    "ua": req_headers.get("user-agent", ""),
                    "host": req_headers.get("host", ""),
                    "accept": req_headers.get("accept", ""),
                    "content_type": req_headers.get("content-type", ""),
                    "status": status_code,
                    "dur_ms": dur_ms,
                    "resp_bytes": resp_bytes,
                    "canceled": canceled,
                    "www_auth": www_auth,
                    "req": req_body_preview,
                    "resp": resp_body_preview,
                }
                try:
                    self.trace_log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.trace_log_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                except Exception:
                    pass


def build_remote_app(
    cfg: WorkspaceConfig,
    *,
    public_base_url: str,
    bind_host: str = DEFAULT_BIND_HOST,
    bind_port: int = DEFAULT_BIND_PORT,
    allow_local_redirects: bool = False,
    include_scheduler_and_notify: bool = True,
) -> tuple[Starlette, LocalOAuthProvider]:
    """Construct the Streamable HTTP + OAuth 2.1 Starlette ASGI app."""
    ensure_layout(cfg)
    task_board.init_db(cfg)

    base = public_base_url.rstrip("/")
    parsed_public = urlparse(base)
    if parsed_public.scheme not in ("https", "http") or not parsed_public.netloc:
        raise ValueError(f"Invalid public_base_url: '{public_base_url}'.")

    issuer = AnyHttpUrl(base)
    resource_url = AnyHttpUrl(f"{base}/mcp")

    oauth_db = cfg.data_dir / "oauth.db"
    provider = LocalOAuthProvider(
        oauth_db,
        issuer_url=base,
        canonical_issuer=base,
        default_resource_url=str(resource_url),
        allow_local_redirects=allow_local_redirects,
    )
    provider.ensure_owner_and_static_client()

    reg_opts = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=list(DEFAULT_SCOPES),
        default_scopes=list(DEFAULT_SCOPES),
    )
    rev_opts = RevocationOptions(enabled=True)

    auth_settings = AuthSettings(
        issuer_url=issuer,
        resource_server_url=resource_url,
        validate_token_resource=True,
        client_registration_options=reg_opts,
        revocation_options=rev_opts,
        required_scopes=list(DEFAULT_SCOPES),
    )

    mcp = MCPServer(
        name="gemini-task-workspace",
        title="Gemini Task Workspace (Remote)",
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
        version=SERVER_VERSION,
        auth_server_provider=provider,
        auth=auth_settings,
    )
    register_workspace_capabilities(
        mcp,
        cfg,
        include_scheduler_and_notify=include_scheduler_and_notify,
        remote_mode=True,
    )

    oauth_metadata = build_metadata(
        issuer_url=issuer,
        service_documentation_url=None,
        client_registration_options=reg_opts,
        revocation_options=rev_opts,
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        tools = await mcp.list_tools()
        return JSONResponse(
            {
                "status": "ok",
                "mode": "remote-streamable-http",
                "version": mcp.version,
                "tool_count": len(tools),
            },
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/.well-known/openid-configuration", methods=["GET"])
    async def openid_config_alias(_request: Request) -> Response:
        raw_meta = oauth_metadata.model_dump(exclude_none=True, mode="json")
        return JSONResponse(
            _strip_trailing_slash_metadata(raw_meta),
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def root_prm_alias(_request: Request) -> Response:
        return JSONResponse(
            {
                "resource": str(resource_url),
                "authorization_servers": [base],
                "scopes_supported": list(DEFAULT_SCOPES),
                "bearer_methods_supported": ["header"],
            },
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/consent", methods=["GET", "POST"])
    async def consent(request: Request) -> Response:
        if request.method == "GET":
            req_id = request.query_params.get("req", "").strip()
            pending = provider.get_pending_authorization(req_id)
            if not pending:
                return HTMLResponse(
                    "<h3>授权请求无效或已过期，请返回 Gemini App 重新发起连接。</h3>",
                    status_code=400,
                    headers=_consent_headers(),
                )
            redirect_host = urlparse(pending["redirect_uri"]).hostname or ""
            allowed_summary = "; ".join(f"{k}={v}" for k, v in load_allowed_roots(cfg).items())
            return HTMLResponse(
                _render_consent_html(
                    request_id=req_id,
                    csrf_token=pending["csrf_token"],
                    client_name=pending["client_name"],
                    client_id=pending["client_id"],
                    redirect_host=redirect_host,
                    workspace_root=allowed_summary,
                    scopes=pending["scopes"],
                ),
                headers=_consent_headers(),
            )

        form = await request.form()
        req_id = str(form.get("req", "")).strip()
        csrf = str(form.get("csrf", "")).strip()
        decision = str(form.get("decision", "")).strip()
        passcode = str(form.get("passcode", ""))

        pending = provider.get_pending_authorization(req_id)
        if not pending or not hmac.compare_digest(csrf, pending["csrf_token"]):
            return HTMLResponse(
                "<h3>授权请求无效或已过期，请返回 Gemini App 重新发起连接。</h3>",
                status_code=400,
                headers=_consent_headers(),
            )

        if decision != "approve":
            target_url = provider.complete_pending_authorization(req_id, approved=False)
            return RedirectResponse(url=target_url, status_code=302, headers={"Cache-Control": "no-store"})

        ok, msg = provider.verify_owner_passcode(passcode)
        if not ok:
            redirect_host = urlparse(pending["redirect_uri"]).hostname or ""
            allowed_summary = "; ".join(f"{k}={v}" for k, v in load_allowed_roots(cfg).items())
            return HTMLResponse(
                _render_consent_html(
                    request_id=req_id,
                    csrf_token=pending["csrf_token"],
                    client_name=pending["client_name"],
                    client_id=pending["client_id"],
                    redirect_host=redirect_host,
                    workspace_root=allowed_summary,
                    scopes=pending["scopes"],
                    error_message=msg,
                ),
                status_code=401,
                headers=_consent_headers(),
            )

        target_url = provider.complete_pending_authorization(req_id, approved=True)
        return RedirectResponse(url=target_url, status_code=302, headers={"Cache-Control": "no-store"})

    allowed_hosts = {
        parsed_public.netloc,
        f"{bind_host}:{bind_port}",
        f"127.0.0.1:{bind_port}",
        f"localhost:{bind_port}",
        "127.0.0.1",
        "localhost",
    }
    if parsed_public.hostname:
        allowed_hosts.add(parsed_public.hostname)

    allowed_origins = [
        f"{parsed_public.scheme}://{parsed_public.netloc}",
        "https://gemini.google.com",
        f"http://127.0.0.1:{bind_port}",
        f"http://localhost:{bind_port}",
    ]

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(allowed_hosts),
        allowed_origins=allowed_origins,
    )

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
        host=bind_host,
    )
    app.add_middleware(
        OAuthCompatAndTraceMiddleware,
        trace_log_path=cfg.data_dir / "wire_trace.log",
    )
    return app, provider


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Gemini Task Workspace Streamable HTTP MCP server with OAuth 2.1."
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GEMINI_MCP_BIND_HOST", DEFAULT_BIND_HOST),
        help="Local bind address (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GEMINI_MCP_BIND_PORT", str(DEFAULT_BIND_PORT))),
        help="Local bind port (default: 18765).",
    )
    parser.add_argument(
        "--public-url",
        default=os.environ.get("GEMINI_MCP_PUBLIC_BASE_URL", ""),
        help="Public HTTPS base URL (e.g. https://mcp.example.com).",
    )
    parser.add_argument(
        "--allow-local-redirects",
        action="store_true",
        default=os.environ.get("GEMINI_MCP_ALLOW_LOCAL_REDIRECT", "") == "1",
        help="Allow localhost/127.0.0.1 redirect URIs (for local testing only).",
    )
    args = parser.parse_args()

    public_url = args.public_url.strip() or f"http://{args.host}:{args.port}"
    cfg = load_config()
    app, _ = build_remote_app(
        cfg,
        public_base_url=public_url,
        bind_host=args.host,
        bind_port=args.port,
        allow_local_redirects=args.allow_local_redirects,
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_keep_alive=75,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
