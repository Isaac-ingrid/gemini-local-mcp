"""Local Skill discovery and progressive loader for Gemini Task Workspace.

Reads owner-configured skill source roots from ``data/skill_sources.json``
(live on each call, never writable by remote MCP tools), discovers ``SKILL.md``
packages, parses YAML frontmatter without external dependencies, and exposes
full ``SKILL.md`` plus absolute paths to companion ``references/``, ``assets/``,
and ``scripts/`` directories so models can load templates and run helper scripts
even while working inside a different target project directory.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from config import WorkspaceConfig, _is_unsafe_root
from workspace_fs import decode_bytes

_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        "evals",
        "tests",
        "dist",
        "build",
    }
)

_SKIP_FILE_SUFFIXES = frozenset({".pyc", ".pyo"})
MAX_SKILL_MD_CHARS = 48_000
MAX_COMPANION_FILES_PER_BUCKET = 120


def load_skill_source_dirs(cfg: WorkspaceConfig) -> list[Path]:
    """Load owner-configured skill source directories from ``data/skill_sources.json``."""
    raw_candidates: list[str] = []
    if cfg.skill_sources_file.exists():
        try:
            payload = json.loads(cfg.skill_sources_file.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict) and isinstance(payload.get("sources"), list):
                for item in payload["sources"]:
                    if isinstance(item, str) and item.strip():
                        raw_candidates.append(item.strip())
            elif isinstance(payload, list):
                for item in payload:
                    if isinstance(item, str) and item.strip():
                        raw_candidates.append(item.strip())
        except Exception:
            pass

    env_raw = os.environ.get("GEMINI_TASK_SKILL_SOURCES", "").strip()
    if env_raw:
        for chunk in env_raw.split(";"):
            if chunk.strip():
                raw_candidates.append(chunk.strip())

    sources: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_candidates:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved in seen or _is_unsafe_root(resolved, cfg.data_dir):
            continue
        seen.add(resolved)
        sources.append(resolved)
    return sources


def parse_frontmatter(text: str) -> dict[str, str]:
    """Parse simple YAML frontmatter (single-line and folded/literal block scalars)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}

    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {}

    fm_lines = lines[1:end_idx]
    result: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0].isspace():
            i += 1
            continue
        if ":" not in line:
            i += 1
            continue

        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()

        if val in (">", ">-", ">+", "|", "|-", "|+"):
            is_folded = val.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.strip() == "":
                    block_lines.append("")
                    i += 1
                    continue
                if nxt[0].isspace():
                    block_lines.append(nxt.strip())
                    i += 1
                    continue
                break
            if is_folded:
                paragraphs: list[str] = []
                cur: list[str] = []
                for bl in block_lines:
                    if bl == "":
                        if cur:
                            paragraphs.append(" ".join(cur))
                            cur = []
                    else:
                        cur.append(bl)
                if cur:
                    paragraphs.append(" ".join(cur))
                result[key] = "\n".join(paragraphs).strip()
            else:
                result[key] = "\n".join(block_lines).strip()
            continue

        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
        i += 1

    return result


def _collect_companion_files(skill_dir: Path, source_root: Path, data_dir: Path) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {
        "references": [],
        "assets": [],
        "scripts": [],
        "other": [],
    }
    data_resolved = data_dir.resolve()
    skill_resolved = skill_dir.resolve()

    for dirpath, dirnames, filenames in os.walk(skill_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SCAN_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            if fname == "SKILL.md" and cur_dir == skill_resolved:
                continue
            fpath = cur_dir / fname
            if fpath.suffix.lower() in _SKIP_FILE_SUFFIXES:
                continue
            try:
                resolved_file = fpath.resolve()
                if (
                    not resolved_file.is_relative_to(skill_resolved)
                    or not resolved_file.is_relative_to(source_root)
                    or resolved_file.is_relative_to(data_resolved)
                    or not resolved_file.is_file()
                ):
                    continue
            except OSError:
                continue

            rel_parts = resolved_file.relative_to(skill_resolved).parts
            top = rel_parts[0].lower() if len(rel_parts) > 1 else ""
            if top in ("references", "reference", "docs"):
                bucket = "references"
            elif top in ("assets", "templates", "template", "resources", "examples"):
                bucket = "assets"
            elif top in ("scripts", "script", "bin"):
                bucket = "scripts"
            else:
                bucket = "other"

            if len(buckets[bucket]) < MAX_COMPANION_FILES_PER_BUCKET:
                buckets[bucket].append(str(resolved_file))

    return buckets


def _discover_skills(cfg: WorkspaceConfig) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    sources = load_skill_source_dirs(cfg)
    data_resolved = cfg.data_dir.resolve()
    source_meta: list[dict[str, Any]] = []
    discovered: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for src in sources:
        exists = src.is_dir()
        source_meta.append({"path": str(src), "exists": exists})
        if not exists:
            continue

        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SCAN_DIRS)
            if "SKILL.md" not in filenames:
                continue

            skill_md = Path(dirpath) / "SKILL.md"
            try:
                resolved_md = skill_md.resolve()
                resolved_dir = resolved_md.parent
                if (
                    not resolved_md.is_relative_to(src)
                    or resolved_md.is_relative_to(data_resolved)
                    or not resolved_md.is_file()
                ):
                    continue
                raw = resolved_md.read_bytes()
            except OSError:
                continue

            text, _ = decode_bytes(raw)
            fm = parse_frontmatter(text)
            name = (fm.get("name") or resolved_dir.name).strip()
            key = name.lower()
            if not name or key in seen_names:
                continue
            seen_names.add(key)

            resource_dirs = sorted(
                d.name
                for d in resolved_dir.iterdir()
                if d.is_dir() and d.name not in _SKIP_SCAN_DIRS
            )
            discovered.append(
                {
                    "name": name,
                    "description": fm.get("description", ""),
                    "compatibility": fm.get("compatibility", ""),
                    "skill_dir": str(resolved_dir),
                    "skill_md_path": str(resolved_md),
                    "source_root": str(src),
                    "resource_dirs": resource_dirs,
                }
            )

    discovered.sort(key=lambda item: item["name"].lower())
    return discovered, source_meta


def list_skills(cfg: WorkspaceConfig, *, query: str = "") -> dict[str, Any]:
    """List discovered local skills (metadata only) from ``data/skill_sources.json``."""
    skills, sources = _discover_skills(cfg)
    needle = (query or "").strip().lower()
    if needle:
        skills = [
            s
            for s in skills
            if needle in s["name"].lower() or needle in s["description"].lower()
        ]

    public_skills = [
        {
            "name": s["name"],
            "description": s["description"],
            "compatibility": s["compatibility"],
            "skill_dir": s["skill_dir"],
            "skill_md_path": s["skill_md_path"],
            "resource_dirs": s["resource_dirs"],
        }
        for s in skills
    ]
    return {
        "sources_config": str(cfg.skill_sources_file),
        "sources": sources,
        "count": len(public_skills),
        "skills": public_skills,
    }


def load_skill(
    cfg: WorkspaceConfig,
    name: str,
    *,
    include_file_list: bool = True,
    max_chars: int = MAX_SKILL_MD_CHARS,
) -> dict[str, Any]:
    """Load a local skill's full ``SKILL.md`` and categorized companion resource paths."""
    target_name = (name or "").strip()
    if not target_name:
        raise ValueError("name must not be empty.")
    if max_chars < 500 or max_chars > MAX_SKILL_MD_CHARS:
        raise ValueError(f"max_chars must be between 500 and {MAX_SKILL_MD_CHARS}.")

    skills, _ = _discover_skills(cfg)
    needle = target_name.lower()

    matched = [s for s in skills if s["name"].lower() == needle]
    if not matched:
        matched = [s for s in skills if needle in s["name"].lower()]
    if not matched:
        available = [s["name"] for s in skills]
        raise KeyError(f"Skill not found: '{target_name}'. Available skills: {available}")
    if len(matched) > 1:
        names = [s["name"] for s in matched]
        raise ValueError(f"Ambiguous skill name '{target_name}', matches: {names}. Specify exact name.")

    entry = matched[0]
    skill_md = Path(entry["skill_md_path"])
    skill_dir = Path(entry["skill_dir"])
    source_root = Path(entry["source_root"])

    raw = skill_md.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    content, encoding = decode_bytes(raw)
    truncated = False
    if len(content) > max_chars:
        content = content[:max_chars] + "\n... [SKILL.md truncated; use workspace_read for remaining lines]"
        truncated = True

    files = (
        _collect_companion_files(skill_dir, source_root, cfg.data_dir)
        if include_file_list
        else {"references": [], "assets": [], "scripts": [], "other": []}
    )

    return {
        "name": entry["name"],
        "description": entry["description"],
        "compatibility": entry["compatibility"],
        "skill_dir": str(skill_dir),
        "skill_md_path": str(skill_md),
        "encoding": encoding,
        "sha256": sha256,
        "truncated": truncated,
        "content": content,
        "files": files,
        "usage_hint": (
            "Read needed files from files.references or files.assets via workspace_read / workspace_read_batch "
            "using their exact absolute paths, and execute helper scripts from files.scripts via run_command_task "
            "using the script's absolute path while keeping cwd on the target project directory."
        ),
    }
