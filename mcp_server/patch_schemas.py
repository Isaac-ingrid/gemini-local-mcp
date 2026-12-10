"""Flat Gemini-compatible patch tool schemas."""
from typing import Any
MAX_PREVIEW_EDITS = 8

PATCH_PREVIEW_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "workspace_patch_previewArguments",
    "additionalProperties": False,
    "required": ["edits"],
    "properties": {
        "project_path": {
            "type": "string",
            "title": "Project Path",
            "default": ".",
            "description": "Target project directory (allowlisted path or alias, default '.').",
        },
        "edits": {
            "type": "array",
            "title": "Edits",
            "description": "1-8 files, one edit per file, exactly 4 fields; Python/JSON syntax always checked. Phase 3a: only ONE-file previews can commit. For multiple files, preview/commit each separately or hand-write a local-execution spec.",
            "minItems": 1,
            "maxItems": MAX_PREVIEW_EDITS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "expected_sha256", "old_text", "new_text"],
                "properties": {
                    "path": {"type": "string", "description": "Project-relative file path."},
                    "expected_sha256": {"type": "string", "description": "64-char hex SHA-256 of current raw file bytes."},
                    "old_text": {"type": "string", "description": "Exact unique text block to replace."},
                    "new_text": {"type": "string", "description": "Replacement text block."},
                },
            },
        },
    },
}

PATCH_COMMIT_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "workspace_patch_commitArguments",
    "additionalProperties": False,
    "required": ["preview_id"],
    "properties": {
        "preview_id": {
            "type": "string",
            "title": "Preview Id",
            "description": "Short-lived preview_id returned by workspace_patch_preview.",
        }
    },
}

