"""Tool publication policy, live execution gate, and strict flat-schema adapter."""
from __future__ import annotations
import copy
import functools
import re
from typing import Any
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ConfigDict
from config import get_effective_exec_profile, is_remote_slim_tools_enabled

_CLIENT_ERROR_TYPES = (ValueError, OSError, KeyError)


def client_error_text(exc):
    if isinstance(exc, OSError) and exc.filename is not None:
        return f"FILESYSTEM_ERROR: {type(exc).__name__} (errno={exc.errno})."
    text = str(exc)
    text = re.sub(r"(['\"])(?:[A-Za-z]:[\\/]|/|\\\\)[^'\"]*\1", "'[redacted path]'", text)
    return re.sub(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s'\"]+", "[redacted path]", text)


def make_tool_registrar(mcp, cfg, *, remote_mode=False):
    startup_read_only = get_effective_exec_profile(cfg) == "read_only"
    slim_hidden_tools = (frozenset({"workspace_read_batch", "workspace_search"})
                         if remote_mode and is_remote_slim_tools_enabled(cfg) else frozenset())
    def _tool(*tool_args: Any, **tool_kwargs: Any):
        input_schema_override: dict[str, Any] | None = tool_kwargs.pop("input_schema_override", None)
        annotations: ToolAnnotations | None = tool_kwargs.get("annotations")
        is_ro_tool = bool(annotations and getattr(annotations, "read_only_hint", False))
        tool_name = str(tool_kwargs.get("name") or "")
        if tool_name in slim_hidden_tools:
            def _noop_slim(fn: Any) -> Any:
                return fn

            return _noop_slim
        if startup_read_only and (not is_ro_tool or tool_name.startswith("schedule_")):
            def _noop_decorator(fn: Any) -> Any:
                return fn

            return _noop_decorator

        outer = mcp.tool(*tool_args, **tool_kwargs)

        def _decorator(fn: Any) -> Any:
            @functools.wraps(fn)
            def _wrapped(*fn_args: Any, **fn_kwargs: Any) -> Any:
                try:
                    effective_name = tool_name or fn.__name__
                    if (
                        not is_ro_tool or effective_name.startswith("schedule_")
                    ) and get_effective_exec_profile(cfg) == "read_only":
                        raise PermissionError(
                            f"EXEC_PROFILE_READ_ONLY: Tool '{effective_name}' is disabled while exec_profile is 'read_only'."
                        )
                    return fn(*fn_args, **fn_kwargs)
                except ToolError:
                    raise
                except _CLIENT_ERROR_TYPES as exc:
                    raise ToolError(client_error_text(exc)) from exc

            registered = outer(_wrapped)
            if input_schema_override is not None:
                tool_obj = mcp._tool_manager.get_tool(tool_name or fn.__name__)
                if tool_obj is not None:
                    tool_obj.parameters = copy.deepcopy(input_schema_override)
                    base_arg_model = tool_obj.fn_metadata.arg_model

                    class _StrictArgModel(base_arg_model):  # type: ignore[valid-type, misc]
                        model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

                    _StrictArgModel.model_rebuild(force=True)
                    tool_obj.fn_metadata.arg_model = _StrictArgModel
            return registered

        return _decorator

    return _tool
