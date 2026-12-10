"""Bounded read-only code intelligence pack (outlines, slices, literal search, and raw SHA-256)."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import fs_guard
from config import WorkspaceConfig, load_allowed_roots
from path_guards import is_protected_secret_file
from workspace_fs import decode_bytes

TRUST_LEVEL = "untrusted_repo_content"
DEFAULT_MAX_FILES = 400
DEFAULT_MAX_SINGLE_FILE_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_MAX_TOTAL_SCAN_BYTES = 8 * 1024 * 1024  # 8 MiB
DEFAULT_TIME_BUDGET_SEC = 1.5
REMOTE_MAX_RESPONSE_BYTES = 24 * 1024  # 24 KiB
STDIO_MAX_RESPONSE_BYTES = 40 * 1024  # 40 KiB

MAX_REL_PATHS = 8
MAX_SLICE_LINES = 200
MAX_OUTLINE_ITEMS = 50
MAX_IMPORTS_PER_FILE = 40
MAX_QUERY_MATCHES = 40
MAX_MATCH_PREVIEW_CHARS = 140
DEVKIT_CONFIG_MAX_BYTES = 64 * 1024
TRUNCATION_NEXT_ACTION = (
    "Narrow query with rel_paths, a subdirectory project_path or glob; split batches into <=8 files. "
    "For slices, continue at slice.end_line + 1 (one file, <=200 lines); "
    "use workspace_read for <=2000 lines or workspace_list for directory browsing."
)

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "dist", "build",
    "__pycache__", ".next", ".nuxt", "target", "coverage", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tmp_agent", "backups",
})
_TS_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_AUTO_OUTLINE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs"})
_TS_DECL_RE = re.compile(
    r"^\s*(export\s+(?:default\s+)?)?(?:declare\s+)?(async\s+)?"
    r"(function|class|interface|type|const|let|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
)
_TS_IMPORT_RE = re.compile(
    r"""^\s*(?:import|export)\s+(?:type\s+)?(?:[^'"\n;]*?\s+from\s+)?['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_TS_DYNAMIC_IMPORT_RE = re.compile(r"""\bimport\s*\(\s*([^)]+?)\s*\)""")
_PY_BLOCKING_CALLS = frozenset({
    "time.sleep", "subprocess.run", "subprocess.call", "subprocess.check_output",
    "requests.get", "requests.post", "urllib.request.urlopen",
})
_SAFE_DIR_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def _detect_newline_kind(raw: bytes) -> str:
    crlf = raw.count(b"\r\n")
    lf = raw.count(b"\n") - crlf
    return "MIXED" if (crlf > 0 and lf > 0) else ("CRLF" if crlf > 0 else ("LF" if lf > 0 else "NONE"))


def _load_narrowed_ignore_dirs(cfg: WorkspaceConfig, project_root: Path) -> set[str]:
    """Read optional .gemini-devkit.json strictly to add extra ignore directory basenames."""
    ignored = set(DEFAULT_IGNORE_DIRS)
    cfg_path = project_root / ".gemini-devkit.json"
    if not os.path.lexists(cfg_path) or fs_guard.has_reparse_in_chain(cfg_path, project_root):
        return ignored
    try:
        if cfg_path.is_file():
            snap = fs_guard.read_verified_file_snapshot(
                cfg, cfg_path, boundary_root=project_root, max_bytes=DEVKIT_CONFIG_MAX_BYTES
            )
            data = json.loads(snap.raw.decode("utf-8", errors="strict"))
            if isinstance(data, dict) and isinstance(data.get("ignore_dirs"), list):
                for item in data["ignore_dirs"][:64]:
                    if isinstance(item, str) and (name := item.strip()) not in ("", ".", ".."):
                        if _SAFE_DIR_NAME_RE.match(name):
                            ignored.add(name)
    except Exception:
        pass
    return ignored


def _dotted_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _probe_py_module(project_root: Path, file_dir: Path, mod: str, level: int) -> str:
    base = file_dir
    for _ in range(max(0, level - 1)):
        base = base.parent
    if level == 0:
        base = project_root
    rel_parts = [p for p in mod.split(".") if p]
    cand_base = base.joinpath(*rel_parts) if rel_parts else base
    for cand in (cand_base.with_suffix(".py"), cand_base / "__init__.py"):
        try:
            abs_c = Path(os.path.abspath(str(cand)))
            if abs_c.is_relative_to(project_root) and not fs_guard.has_reparse_in_chain(abs_c, project_root) and abs_c.is_file():
                return "resolved"
        except OSError:
            continue
    return "unknown"


def _py_fn_item(node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str, qualname: str) -> dict[str, Any]:
    args = ", ".join(a.arg for a in node.args.args[:6])
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return {
        "kind": kind, "name": qualname, "start_line": int(node.lineno),
        "end_line": int(getattr(node, "end_lineno", node.lineno)),
        "signature": f"{prefix} {node.name}({args})"[:120], "fact_level": "fact",
    }


def _analyze_python_text(
    text: str, project_root: Path, file_dir: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    outline: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    clues: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return outline, imports, [{"kind": "python_syntax_error", "fact_level": "fact", "line": int(exc.lineno or 1), "detail": str(exc.msg)}]

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and len(outline) <= MAX_OUTLINE_ITEMS:
            bases = [ast.unparse(b) for b in node.bases[:4]] if node.bases else []
            sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
            outline.append({
                "kind": "class", "name": node.name, "start_line": int(node.lineno),
                "end_line": int(getattr(node, "end_lineno", node.lineno)), "signature": sig[:120], "fact_level": "fact",
            })
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(outline) <= MAX_OUTLINE_ITEMS:
                    outline.append(_py_fn_item(member, "method", f"{node.name}.{member.name}"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(outline) <= MAX_OUTLINE_ITEMS:
            outline.append(_py_fn_item(node, "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function", node.name))
        elif isinstance(node, ast.Import) and len(imports) <= MAX_IMPORTS_PER_FILE:
            for alias in node.names[:8]:
                imports.append({"module": alias.name, "line": int(node.lineno), "fact_level": "fact", "resolution": _probe_py_module(project_root, file_dir, alias.name, 0)})
        elif isinstance(node, ast.ImportFrom) and len(imports) <= MAX_IMPORTS_PER_FILE:
            mod = node.module or ""
            imports.append({
                "module": ("." * node.level) + mod, "names": [a.name for a in node.names[:8]],
                "line": int(node.lineno), "fact_level": "fact", "resolution": _probe_py_module(project_root, file_dir, mod, node.level),
            })

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and (cname := _dotted_call_name(child.func)) in _PY_BLOCKING_CALLS and len(clues) < 12:
                    clues.append({
                        "kind": "async_blocking_call_clue", "fact_level": "clue", "confidence": "medium",
                        "line": int(getattr(child, "lineno", node.lineno)),
                        "detail": f"Literal '{cname}()' call inside async def '{node.name}'.",
                    })
    return outline, imports, clues


def _resolve_ts_relative_specifier(project_root: Path, file_dir: Path, spec: str) -> tuple[str, str]:
    if not spec.startswith(("./", "../")):
        return "unknown", ""
    raw_base = Path(os.path.abspath(str(file_dir / spec)))
    candidates: list[Path] = [raw_base]
    if raw_base.suffix in (".js", ".jsx", ".mjs"):
        stem = raw_base.with_suffix("")
        candidates.extend([stem.with_suffix(".ts"), stem.with_suffix(".tsx")])
    candidates.extend(Path(str(raw_base) + ext) for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".json"))
    candidates.extend(raw_base / idx for idx in ("index.ts", "index.tsx", "index.js", "index.mjs"))
    for cand in candidates:
        try:
            if not cand.is_relative_to(project_root):
                return "unknown", ""
            if not fs_guard.has_reparse_in_chain(cand, project_root) and cand.is_file() and not is_protected_secret_file(cand):
                return "resolved", cand.relative_to(project_root).as_posix()
        except OSError:
            continue
    return "unknown", ""


def _analyze_ts_text(
    text: str, project_root: Path, file_dir: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    outline = [
        {"kind": m.group(3), "name": m.group(4), "start_line": i, "signature": ln.strip()[:120], "fact_level": "candidate"}
        for i, ln in enumerate(text.splitlines(), 1) if (m := _TS_DECL_RE.match(ln))
    ][:MAX_OUTLINE_ITEMS + 1]
    imports: list[dict[str, Any]] = []
    for m in _TS_IMPORT_RE.finditer(text):
        if len(imports) > MAX_IMPORTS_PER_FILE:
            break
        spec = m.group(1).strip()
        res_state, resolved_rel = _resolve_ts_relative_specifier(project_root, file_dir, spec)
        entry: dict[str, Any] = {"specifier": spec[:120], "line": text.count("\n", 0, m.start()) + 1, "fact_level": "clue", "resolution": res_state}
        if resolved_rel:
            entry["resolved_rel_path"] = resolved_rel
        imports.append(entry)
    for m in _TS_DYNAMIC_IMPORT_RE.finditer(text):
        if len(imports) > MAX_IMPORTS_PER_FILE:
            break
        imports.append({"specifier": f"import({m.group(1).strip()[:80]})", "line": text.count("\n", 0, m.start()) + 1, "fact_level": "clue", "resolution": "unknown"})
    return outline, imports, []


def _build_file_entry(
    snap: fs_guard.VerifiedFileSnapshot, rel_posix: str, project_root: Path, target_dir: Path,
    *, include_outline: bool, start_line: int = 0, line_count: int = 0,
) -> dict[str, Any]:
    text, encoding = decode_bytes(snap.raw)
    lines = text.splitlines()
    entry: dict[str, Any] = {
        "rel_path": rel_posix, "sha256": snap.sha256, "size_bytes": len(snap.raw),
        "encoding": encoding, "newline": _detect_newline_kind(snap.raw), "total_lines": len(lines),
    }
    if line_count > 0:
        s_idx, e_idx = start_line - 1, min(start_line - 1 + line_count, len(lines))
        sliced = lines[s_idx:e_idx]
        entry["slice"] = {
            "start_line": start_line, "end_line": s_idx + len(sliced), "truncated": e_idx < len(lines),
            "content": "\n".join(f"{s_idx + i + 1}: {ln}" for i, ln in enumerate(sliced)),
        }
    if include_outline:
        suffix = Path(rel_posix).suffix.lower()
        if suffix == ".py":
            outline, imports, clues = _analyze_python_text(text, project_root, target_dir)
        elif suffix in _TS_SUFFIXES:
            outline, imports, clues = _analyze_ts_text(text, project_root, target_dir)
        elif suffix == ".md":
            outline = [{"kind": "heading", "start_line": i, "signature": ln.strip()[:100], "fact_level": "fact"} for i, ln in enumerate(lines, 1) if ln.startswith("#")][:MAX_OUTLINE_ITEMS + 1]
            imports, clues = [], []
        else:
            outline, imports, clues = [], [], []
        entry["outline_truncated"] = len(outline) > MAX_OUTLINE_ITEMS
        entry["imports_truncated"] = len(imports) > MAX_IMPORTS_PER_FILE
        entry["outline"] = outline[:MAX_OUTLINE_ITEMS]
        if imports:
            entry["imports"] = imports[:MAX_IMPORTS_PER_FILE]
        if clues:
            entry["clues"] = clues
    return entry


def _enforce_response_byte_budget(payload: dict[str, Any], max_response_bytes: int) -> dict[str, Any]:
    def _measure() -> int:
        # Match MCPServer's unstructured TextContent serializer, including indent.
        from pydantic_core import to_json  # existing mcp dependency
        payload.setdefault("response_bytes", 0)
        payload["quotas"]["candidate_files_returned"] = len(payload.get("candidate_files", []))
        while True:
            size = len(to_json(payload, fallback=str, indent=2))
            if payload["response_bytes"] == size:
                return size
            payload["response_bytes"] = size

    if _measure() > max_response_bytes:
        payload["truncated"] = True
        payload["next_action"] = TRUNCATION_NEXT_ACTION
        prev = str(payload.get("truncate_reason") or "")
        if "response_bytes_budget_exceeded" not in prev:
            payload["truncate_reason"] = f"{prev},response_bytes_budget_exceeded".lstrip(",")
        for key in ("matches", "candidate_files"):
            while payload.get(key) and _measure() > max_response_bytes:
                payload[key].pop()
        for f_entry in reversed(payload.get("files", [])):
            if _measure() <= max_response_bytes:
                break
            for drop_k in ("clues", "imports"):
                if drop_k == "imports" and f_entry.get(drop_k):
                    f_entry["imports_truncated"] = True
                f_entry.pop(drop_k, None)
                if _measure() <= max_response_bytes:
                    break
            while f_entry.get("outline") and _measure() > max_response_bytes:
                f_entry["outline_truncated"] = True
                f_entry["outline"].pop()
            if "slice" in f_entry and _measure() > max_response_bytes:
                sl_lines = str(f_entry["slice"].get("content", "")).splitlines()
                while len(sl_lines) > 1 and _measure() > max_response_bytes:
                    sl_lines.pop()
                    f_entry["slice"]["content"] = "\n".join(sl_lines)
                    f_entry["slice"]["end_line"] = f_entry["slice"]["start_line"] + len(sl_lines) - 1
                    f_entry["slice"]["truncated"] = True
                if len(sl_lines) == 1 and _measure() > max_response_bytes:
                    raw_line = sl_lines[0].encode("utf-8")
                    keep_b = max(64, len(raw_line) - (_measure() - max_response_bytes) - 64)
                    while keep_b >= 16 and _measure() > max_response_bytes:
                        f_entry["slice"]["content"] = raw_line[:keep_b].decode("utf-8", errors="ignore") + "... [truncated]"
                        f_entry["slice"]["truncated"] = True
                        f_entry["slice"]["end_line"] = f_entry["slice"]["start_line"]
                        keep_b //= 2
        while payload.get("files") and _measure() > max_response_bytes:
            payload["files"].pop()

    # Final counters must describe the retained list, before response_bytes converges.
    payload["quotas"]["candidate_files_returned"] = len(payload.get("candidate_files", []))
    if _measure() > max_response_bytes:
        raise ValueError("RESPONSE_BUDGET_TOO_SMALL: Metadata exceeds response byte budget.")
    return payload


def build_code_pack(
    cfg: WorkspaceConfig,
    *,
    project_path: str = ".",
    rel_paths: list[str] | None = None,
    query: str = "",
    case_sensitive: bool = False,
    glob: str = "",
    start_line: int = 0,
    line_count: int = 0,
    include_outline: bool = True,
    max_files: int = DEFAULT_MAX_FILES,
    max_single_file_bytes: int = DEFAULT_MAX_SINGLE_FILE_BYTES,
    max_total_scan_bytes: int = DEFAULT_MAX_TOTAL_SCAN_BYTES,
    time_budget_sec: float = DEFAULT_TIME_BUDGET_SEC,
    max_response_bytes: int = STDIO_MAX_RESPONSE_BYTES,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Build a quota-bounded read-only code pack locked to a single project directory."""
    if start_line < 0 or line_count < 0 or line_count > MAX_SLICE_LINES:
        raise ValueError(f"Invalid slice bounds (require start_line >= 0 and 0 <= line_count <= {MAX_SLICE_LINES}).")
    unique_rels = list(dict.fromkeys(c for r in (rel_paths or []) if (c := (r or "").strip())))
    if len(unique_rels) > MAX_REL_PATHS:
        raise ValueError(f"At most {MAX_REL_PATHS} paths are allowed in rel_paths.")
    if (line_count > 0 or start_line > 0) and not (line_count > 0 and start_line >= 1 and len(unique_rels) == 1):
        raise ValueError("Line slicing requires start_line >= 1, 1 <= line_count <= 200, and exactly 1 file in rel_paths.")

    project_root = fs_guard.resolve_guarded_path(cfg, project_path, must_exist=True)
    if not project_root.is_dir():
        raise NotADirectoryError("project_path must resolve to an existing directory.")
    owner = fs_guard.find_owning_root(project_root, load_allowed_roots(cfg))
    if owner is None:
        raise PermissionError("Access denied: project_path is outside allowlisted roots.")
    fs_guard.verify_no_reparse_ancestors(project_root, owner[1])

    started, data_resolved = clock_fn(), cfg.data_dir.resolve()
    ignore_dirs = _load_narrowed_ignore_dirs(cfg, project_root)
    files_out, matches_out, candidate_files = [], [], []
    scanned_files = scanned_bytes = skipped_large_files = skipped_binary_files = 0
    truncated, truncate_reason = False, ""

    def _set_trunc(reason: str) -> None:
        nonlocal truncated, truncate_reason
        truncated = True
        if reason not in truncate_reason.split(","):
            truncate_reason = ",".join(filter(None, (truncate_reason, reason)))

    def _glob_matches(rel: str) -> bool:
        pattern = glob if case_sensitive else glob.lower()
        candidate = rel if case_sensitive else rel.lower()
        return not pattern or fnmatch.fnmatchcase(candidate, pattern) or fnmatch.fnmatchcase(Path(candidate).name, pattern)

    needle = query if case_sensitive else query.lower()

    def _collect_matches(snap: fs_guard.VerifiedFileSnapshot, rel: str) -> bool:
        text, _ = decode_bytes(snap.raw)
        for ln_no, ln in enumerate(text.splitlines(), 1):
            if needle in (ln if case_sensitive else ln.lower()):
                matches_out.append({"rel_path": rel, "line": ln_no, "sha256": snap.sha256,
                                    "preview": ln.strip()[:MAX_MATCH_PREVIEW_CHARS]})
                if len(matches_out) >= MAX_QUERY_MATCHES:
                    _set_trunc("match_count_budget_exceeded")
                    return True
        return False

    for rel_str in unique_rels:
        if (clock_fn() - started) > time_budget_sec:
            _set_trunc("time_budget_exceeded")
            break
        validated_rel = fs_guard.ensure_strict_relative_path(rel_str)
        target = fs_guard.resolve_guarded_path(cfg, validated_rel, must_exist=True, base_root=project_root)
        if target.is_dir():
            raise IsADirectoryError(f"Target in rel_paths is a directory: '{validated_rel}'")
        if is_protected_secret_file(target) or is_protected_secret_file(validated_rel):
            raise PermissionError("Access denied: protected credential or private-key file.")
        rel_posix = target.relative_to(project_root).as_posix()
        if not _glob_matches(rel_posix):
            continue
        snap = fs_guard.read_verified_file_snapshot(cfg, target, boundary_root=project_root, max_bytes=max_single_file_bytes)
        if b"\x00" in snap.raw[:4096]:
            raise ValueError(f"Refusing to pack binary file: '{validated_rel}'")
        if scanned_bytes + len(snap.raw) > max_total_scan_bytes:
            _set_trunc("scan_bytes_budget_exceeded")
            break
        scanned_bytes += len(snap.raw)
        scanned_files += 1
        files_out.append(_build_file_entry(
            snap, rel_posix, project_root, target.parent,
            include_outline=include_outline, start_line=start_line if line_count > 0 else 0, line_count=line_count,
        ))
        if query and _collect_matches(snap, rel_posix):
            break

    if not unique_rels and not truncated:
        stop_walk = False
        for cur_root, dirs, filenames in os.walk(project_root, topdown=True, followlinks=False):
            if (clock_fn() - started) > time_budget_sec:
                _set_trunc("time_budget_exceeded")
                break
            cur_path = Path(cur_root)
            kept: list[str] = []
            for d in sorted(dirs):
                if d not in ignore_dirs:
                    try:
                        dp = cur_path / d
                        if not fs_guard.has_reparse_in_chain(dp, project_root) and not dp.resolve().is_relative_to(data_resolved):
                            kept.append(d)
                    except OSError:
                        continue
            dirs[:] = kept

            for fname in sorted(filenames):
                if (clock_fn() - started) > time_budget_sec:
                    _set_trunc("time_budget_exceeded")
                    stop_walk = True
                    break
                f_path = cur_path / fname
                rel_posix = f_path.relative_to(project_root).as_posix()
                if not _glob_matches(rel_posix):
                    continue
                if is_protected_secret_file(f_path):
                    continue
                try:
                    if fs_guard.has_reparse_in_chain(f_path, project_root):
                        continue
                    f_size = os.lstat(f_path).st_size
                except OSError:
                    continue
                if f_size > max_single_file_bytes:
                    skipped_large_files += 1
                    continue
                if scanned_files >= max_files:
                    _set_trunc("file_count_budget_exceeded")
                    stop_walk = True
                    break

                rel_posix = f_path.relative_to(project_root).as_posix()
                should_read = bool(query) or (not unique_rels and include_outline and len(files_out) < 6 and f_path.suffix.lower() in _AUTO_OUTLINE_SUFFIXES)
                if not should_read:
                    scanned_files += 1
                    candidate_files.append(rel_posix)
                    continue
                if scanned_bytes + f_size > max_total_scan_bytes:
                    _set_trunc("scan_bytes_budget_exceeded")
                    stop_walk = True
                    break
                try:
                    snap = fs_guard.read_verified_file_snapshot(cfg, f_path, boundary_root=project_root, max_bytes=max_single_file_bytes)
                except (OSError, PermissionError, ValueError):
                    continue

                scanned_files += 1
                scanned_bytes += len(snap.raw)
                if b"\x00" in snap.raw[:4096]:
                    skipped_binary_files += 1
                    continue
                if not unique_rels and not query:
                    candidate_files.append(rel_posix)
                    files_out.append(_build_file_entry(snap, rel_posix, project_root, f_path.parent, include_outline=True))
                elif query:
                    stop_walk = _collect_matches(snap, rel_posix)
                    if stop_walk:
                        break
            if stop_walk:
                break

    if len(candidate_files) > 120:
        _set_trunc("candidate_files_budget_exceeded")
    for entry in files_out:
        if entry.get("outline_truncated"):
            _set_trunc("outline_items_budget_exceeded")
        if entry.get("imports_truncated"):
            _set_trunc("imports_budget_exceeded")
    payload: dict[str, Any] = {
        "trust_level": TRUST_LEVEL, "project_root": project_root.name or str(project_root),
        "truncated": truncated, "truncate_reason": truncate_reason,
        "quotas": {
            "scanned_files": scanned_files, "max_files": max_files,
            "scanned_bytes": scanned_bytes, "max_total_scan_bytes": max_total_scan_bytes,
            "skipped_large_files": skipped_large_files, "skipped_binary_files": skipped_binary_files,
            "max_response_bytes": max_response_bytes,
            "candidate_files_total": len(candidate_files),
            "candidate_files_returned": min(len(candidate_files), 120),
        },
        "files": files_out, "matches": matches_out,
    }
    if candidate_files:
        payload["candidate_files"] = candidate_files[:120]
    if truncated:
        payload["next_action"] = TRUNCATION_NEXT_ACTION
    return _enforce_response_byte_budget(payload, max_response_bytes)
