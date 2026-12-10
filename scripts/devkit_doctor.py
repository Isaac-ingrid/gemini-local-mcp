"""Read-only diagnostics for Gemini Task Workspace MCP environment, schema budget, and data isolation."""

from __future__ import annotations

import argparse
import asyncio
from importlib import metadata
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_DIR = REPO_ROOT / "mcp_server"
if str(MCP_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_SERVER_DIR))

from data_permissions import check_data_permissions

from config import (
    WorkspaceConfig,
    _is_unsafe_root,
    get_effective_exec_profile,
    is_remote_slim_tools_enabled,
    load_allowed_roots,
    load_config,
)

SCHEMA_BYTE_BUDGET = 36 * 1024
FORBIDDEN_SCHEMA_TOKENS = ("anyOf", "$defs", "$ref", '"null"')
REQUIRED_ANNOTATION_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
ENV_REMEDIATION = (
    "Use Python 3.11+ and the repository interpreter mcp_server/.venv/Scripts/python.exe. "
    "Restore locked dependencies with uv sync --project mcp_server; rerun scripts/devkit_doctor.py --json."
)


def _configuration_warnings(cfg: WorkspaceConfig) -> list[str]:
    """Detect ignored policy keys without importing or applying launcher settings."""
    launcher = cfg.data_dir.parent / "runtime.json"
    if not launcher.is_file():
        return []
    try:
        with launcher.open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            return ["Launcher runtime.json exceeds 64 KiB; policy-key placement could not be checked."]
        payload = json.loads(raw.decode("utf-8-sig"))
        misplaced = sorted({"exec_profile", "remote_slim_tools"}.intersection(payload)) if isinstance(payload, dict) else []
        return ([f"Ignored launcher policy keys: {', '.join(misplaced)}. Move them from "
                 "data_dir.parent/runtime.json to data_dir/runtime.json (server policy); "
                 "leave tunnel/port settings in the launcher file. Environment overrides take precedence."]
                if misplaced else [])
    except (OSError, ValueError):
        return ["Cannot inspect launcher runtime.json; check its permissions/JSON and place server policy only in data_dir/runtime.json."]


async def _inspect_profile_schemas(
    cfg: WorkspaceConfig,
    *,
    remote_mode: bool,
    slim_override: bool | None = None,
) -> dict[str, Any]:
    # Import only after run_doctor has checked Python and SDK metadata.
    from mcp.server import MCPServer
    import server as mcp_server_mod

    prev_env = os.environ.get("GEMINI_TASK_REMOTE_SLIM_TOOLS")
    if slim_override is not None:
        os.environ["GEMINI_TASK_REMOTE_SLIM_TOOLS"] = "1" if slim_override else "0"
    try:
        mcp = MCPServer(name="devkit-doctor-probe")
        mcp_server_mod.register_workspace_capabilities(
            mcp,
            cfg,
            include_scheduler_and_notify=True,
            remote_mode=remote_mode,
        )
        tools = await mcp.list_tools()
    finally:
        if slim_override is not None:
            if prev_env is None:
                os.environ.pop("GEMINI_TASK_REMOTE_SLIM_TOOLS", None)
            else:
                os.environ["GEMINI_TASK_REMOTE_SLIM_TOOLS"] = prev_env

    dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
    serialized_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
    violations: list[str] = []

    for item in dumped:
        tname = item.get("name", "<unknown>")
        if "outputSchema" in item:
            violations.append(f"{tname}: unexpected outputSchema")
        schema_str = json.dumps(item.get("inputSchema", {}))
        for tok in FORBIDDEN_SCHEMA_TOKENS:
            if tok in schema_str:
                violations.append(f"{tname}: forbidden schema token {tok}")
        ann = item.get("annotations") or {}
        for hint in REQUIRED_ANNOTATION_HINTS:
            if hint not in ann:
                violations.append(f"{tname}: missing annotation {hint}")

    if serialized_bytes >= SCHEMA_BYTE_BUDGET:
        violations.append(
            f"serialized tools/list ({serialized_bytes} bytes) exceeds budget ({SCHEMA_BYTE_BUDGET} bytes)"
        )

    return {
        "checked": True,
        "tool_count": len(tools),
        "serialized_bytes": serialized_bytes,
        "budget_bytes": SCHEMA_BYTE_BUDGET,
        "compliant": len(violations) == 0,
        "violations": violations,
    }


def run_doctor(cfg: WorkspaceConfig | None = None) -> dict[str, Any]:
    """Run strictly read-only environment, schema, and data-dir isolation checks."""
    active_cfg = cfg or load_config()
    py_ok = tuple(sys.version_info[:2]) >= (3, 11)
    remediation: list[str] = []
    try:
        mcp_version = metadata.version("mcp")
    except metadata.PackageNotFoundError:
        mcp_version = "missing"

    unavailable = {"checked": False, "tool_count": 0, "serialized_bytes": 0,
                   "budget_bytes": SCHEMA_BYTE_BUDGET, "compliant": False, "violations": []}
    remote_std, remote_slim, stdio_std = (dict(unavailable) for _ in range(3))
    if py_ok and mcp_version != "missing":
        try:
            remote_std = asyncio.run(_inspect_profile_schemas(active_cfg, remote_mode=True, slim_override=False))
            remote_slim = asyncio.run(_inspect_profile_schemas(active_cfg, remote_mode=True, slim_override=True))
            stdio_std = asyncio.run(_inspect_profile_schemas(active_cfg, remote_mode=False, slim_override=False))
        except Exception as exc:
            reason = f"Schema inspection unavailable ({type(exc).__name__}); SDK/server import or registration failed."
            remote_std, remote_slim, stdio_std = ({**unavailable, "violations": [reason]} for _ in range(3))
            remediation.append(ENV_REMEDIATION)
    else:
        remediation.append(ENV_REMEDIATION)

    data_dir = active_cfg.data_dir.resolve()
    allowed_roots = load_allowed_roots(active_cfg)
    overlapping_roots = [
        alias
        for alias, root in allowed_roots.items()
        if root == data_dir or data_dir.is_relative_to(root) or root.is_relative_to(data_dir)
    ]
    data_guard_blocks_self = _is_unsafe_root(data_dir, data_dir)

    data_check = {
        **check_data_permissions(data_dir),
        "exists": data_dir.is_dir(),
        "isolated_from_allowed_roots": len(overlapping_roots) == 0,
        "overlapping_aliases": overlapping_roots,
        "unsafe_root_guard_active": data_guard_blocks_self,
        "runtime_json_present": active_cfg.runtime_config_file.is_file(),
        "allowed_roots_count": len(allowed_roots),
    }

    exec_profile = get_effective_exec_profile(active_cfg)
    remote_slim_active = is_remote_slim_tools_enabled(active_cfg)
    config_warnings = _configuration_warnings(active_cfg)
    remediation.extend(config_warnings)
    if not data_check["permissions_checked"] or not data_check["permissions_ok"]:
        remediation.append("Check the configured data_dir ACL as its owner: remove broad Users/Everyone write/control "
                           "access and retain required owner/System access; rerun doctor. If data_dir is missing, "
                           "initialize the server once as the owner. Doctor never repairs ACL or creates state.")
    if not data_check["isolated_from_allowed_roots"]:
        remediation.append("Keep data_dir outside allowed roots; adjust owner-managed allowed_roots.json and rerun doctor.")
    for schema in (remote_std, remote_slim, stdio_std):
        if schema["checked"] and not schema["compliant"]:
            remediation.append("Fix the named tool schema/annotation violations. For size-only violations, compare "
                               "remote_slim and shorten declarations; do not enable slim to hide schema errors.")
            break

    all_ok = (
        py_ok
        and mcp_version != "missing"
        and remote_std["compliant"]
        and remote_slim["compliant"]
        and stdio_std["compliant"]
        and data_check["isolated_from_allowed_roots"]
        and data_check["unsafe_root_guard_active"]
        and data_check["permissions_checked"]
        and data_check["permissions_ok"]
        and not config_warnings
    )

    return {
        "ok": all_ok,
        "python": {
            "version": ".".join(str(v) for v in sys.version_info[:3]),
            "supported": py_ok,
        },
        "mcp_sdk": {
            "version": mcp_version,
            "installed": mcp_version != "missing",
        },
        "runtime_profile": {
            "exec_profile": exec_profile,
            "remote_slim_tools_enabled": remote_slim_active,
        },
        "schemas": {
            "remote_standard": remote_std,
            "remote_slim": remote_slim,
            "stdio": stdio_std,
            "slim_saved_bytes": remote_std["serialized_bytes"] - remote_slim["serialized_bytes"],
        },
        "data_isolation": data_check,
        "configuration": {"warnings": config_warnings},
        "remediation": remediation,
        "profile_guidance": "read_only is a valid audit profile: write/command/schedule tools are unavailable. "
                            "Use data_dir/runtime.json or GEMINI_TASK_EXEC_PROFILE; restart after changing "
                            "profiles to refresh declarations (required to restore tools after read_only startup). "
                            "remote_slim_tools also requires restart/reconnect to refresh declarations.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostics for gemini-local-mcp environment and Gemini Web Schema compliance."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = run_doctor()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status_str = "PASS" if report["ok"] else "FAIL"
        rs = report["schemas"]["remote_standard"]
        rslim = report["schemas"]["remote_slim"]
        print(f"[devkit_doctor] Overall status: {status_str}")
        print(
            f"  Python: {report['python']['version']} | mcp SDK: {report['mcp_sdk']['version']} "
            f"| exec_profile: {report['runtime_profile']['exec_profile']}"
        )
        print(
            f"  Remote tools/list: {rs['tool_count']} tools, {rs['serialized_bytes']} / {rs['budget_bytes']} bytes "
            f"(compliant={rs['compliant']})"
        )
        print(
            f"  Remote slim profile: {rslim['tool_count']} tools, {rslim['serialized_bytes']} bytes "
            f"(saves {report['schemas']['slim_saved_bytes']} bytes; active={report['runtime_profile']['remote_slim_tools_enabled']})"
        )
        print(
            f"  data/ isolation: isolated={report['data_isolation']['isolated_from_allowed_roots']}, "
            f"runtime.json={report['data_isolation']['runtime_json_present']}, "
            f"allowed_roots={report['data_isolation']['allowed_roots_count']}"
        )
        print(f"  permissions_checked={report['data_isolation']['permissions_checked']}, "
              f"permissions_ok={report['data_isolation']['permissions_ok']}")
        for warning in report["data_isolation"]["permission_warnings"]:
            print(f"  [PERMISSION] {warning}")
        for warning in report["configuration"]["warnings"]:
            print(f"  [CONFIG] {warning}")
        print(f"  [PROFILE] {report['profile_guidance']}")
        for mode_name in ("remote_standard", "remote_slim", "stdio"):
            for v in report["schemas"][mode_name]["violations"]:
                print(f"  [VIOLATION:{mode_name}] {v}")
        for action in report["remediation"]:
            print(f"  [FIX] {action}")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
