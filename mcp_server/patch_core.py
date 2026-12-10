"""In-memory local-byte-preserving surgical patch synthesis and syntax prechecks."""

from __future__ import annotations

import bisect
import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

DEFAULT_MAX_PATCH_DIFF_CHARS = 8_000
_ENCODING_NEXT = " Next: use text representable in the original encoding; explicit encoding conversion requires a separate owner-approved operation. Do not overwrite the whole file to bypass this check."
_NEWLINE_NEXT = " Next: re-read the region and use smaller edits within one newline style; request explicit newline normalization if needed."
_SYNTAX_NEXT = " Next: fix the final Python/JSON syntax; for intentional intermediate states use workspace_patch/check_syntax=false (or per-item in batch), then validate the final edit. Preview always validates syntax."


def _decode_strict_for_patch(raw: bytes, rel: str) -> tuple[bytes, bytes, str, str, str]:
    """Split optional UTF-8 BOM and decode lossless text; reject lossy/unknown encodings."""
    bom_bytes = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    body_bytes = raw[len(bom_bytes) :]
    if bom_bytes:
        try:
            return bom_bytes, body_bytes, body_bytes.decode("utf-8"), "utf-8", "utf-8-sig"
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"ENCODING_CONFLICT: File '{rel}' starts with UTF-8 BOM but contains invalid UTF-8 bytes." + _ENCODING_NEXT
            ) from exc
    for codec in ("utf-8", "cp936"):
        try:
            return b"", body_bytes, body_bytes.decode(codec), codec, codec
        except UnicodeDecodeError:
            continue
    raise ValueError(
        f"ENCODING_CONFLICT: File '{rel}' cannot be losslessly decoded as UTF-8 or CP936." + _ENCODING_NEXT
    )


def _resolve_local_newline(
    text: str,
    orig_start: int,
    orig_end: int,
    *,
    match_line: int,
    rel: str,
) -> str:
    """Determine local newline sequence for ``new_text`` without rewriting untouched lines."""
    matched_orig = text[orig_start:orig_end]
    matched_crlf = matched_orig.count("\r\n")
    matched_lf = matched_orig.count("\n") - matched_crlf
    if matched_crlf > 0 and matched_lf > 0:
        raise ValueError(
            f"MIXED_NEWLINE_CONFLICT: Matched region in '{rel}' (around line {match_line}) mixes LF and CRLF line endings." + _NEWLINE_NEXT
        )
    if matched_crlf > 0:
        return "\r\n"
    if matched_lf > 0:
        return "\n"

    next_nl = text.find("\n", orig_end)
    prev_nl = text.rfind("\n", 0, orig_start)
    next_style = (
        ("\r\n" if (next_nl > 0 and text[next_nl - 1] == "\r") else "\n")
        if next_nl != -1
        else ""
    )
    prev_style = (
        ("\r\n" if (prev_nl > 0 and text[prev_nl - 1] == "\r") else "\n")
        if prev_nl != -1
        else ""
    )
    if next_style and prev_style and next_style != prev_style:
        raise ValueError(
            f"MIXED_NEWLINE_CONFLICT: Ambiguous LF/CRLF boundary around line {match_line} in '{rel}'." + _NEWLINE_NEXT
        )
    return next_style or prev_style or "\n"


def _validate_candidate_syntax(
    new_raw: bytes,
    bom_bytes: bytes,
    codec: str,
    rel: str,
) -> None:
    """Run non-executing compile/JSON checks on final serialized bytes before writing."""
    suffix = Path(rel).suffix.lower()
    if suffix == ".py":
        try:
            compile(new_raw, rel, "exec", dont_inherit=True)
        except SyntaxError as exc:
            line_info = f" (line {exc.lineno})" if exc.lineno else ""
            raise ValueError(
                f"SYNTAX_ERROR: Python compile check failed for '{rel}'{line_info}: {exc.msg}" + _SYNTAX_NEXT
            ) from exc
    elif suffix == ".json":
        try:
            decoded_json = new_raw[len(bom_bytes) :].decode(codec)
            json.loads(decoded_json)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"SYNTAX_ERROR: JSON syntax check failed for '{rel}': {exc}" + _SYNTAX_NEXT
            ) from exc


def compute_surgical_patch(
    raw: bytes,
    current_sha256: str,
    rel: str,
    *,
    expected_sha256: str,
    old_text: str,
    new_text: str,
    start_line: int = 0,
    max_diff_chars: int = DEFAULT_MAX_PATCH_DIFF_CHARS,
    check_syntax: bool = True,
) -> dict[str, Any]:
    """Compute local-byte-preserving surgical patch in memory and optionally validate syntax."""
    if b"\x00" in raw[:4096]:
        raise ValueError(f"Refusing to patch binary file '{rel}'.")

    if current_sha256.lower() != expected_sha256.strip().lower():
        raise ValueError(
            f"SHA256_MISMATCH: SHA-256 mismatch for '{rel}': expected '{expected_sha256.strip()}', "
            f"actual '{current_sha256}'. Call workspace_read again to refresh content and sha256."
        )

    bom_bytes, body_bytes, text, codec, encoding_label = _decode_strict_for_patch(raw, rel)
    parts = text.split("\r\n")
    norm_text = "\n".join(parts)
    crlf_positions: list[int] = []
    cursor = 0
    for part in parts[:-1]:
        cursor += len(part)
        crlf_positions.append(cursor)
        cursor += 1

    norm_old = old_text.replace("\r\n", "\n")
    norm_new = new_text.replace("\r\n", "\n")

    matches: list[tuple[int, int]] = []
    search_from = 0
    while True:
        idx = norm_text.find(norm_old, search_from)
        if idx == -1:
            break
        line_no = norm_text.count("\n", 0, idx) + 1
        matches.append((idx, line_no))
        search_from = idx + 1

    if start_line > 0:
        matches = [m for m in matches if m[1] == start_line]

    if not matches:
        hint = f" starting at line {start_line}" if start_line > 0 else ""
        raise ValueError(f"TARGET_NOT_FOUND: old_text was not found in '{rel}'{hint}.")
    if len(matches) > 1:
        match_lines = [m[1] for m in matches[:10]]
        raise ValueError(
            f"AMBIGUOUS_MATCH: old_text matched {len(matches)} locations in '{rel}' (lines {match_lines}). "
            "Provide more surrounding context or specify an exact start_line."
        )

    match_idx, match_line = matches[0]
    norm_end = match_idx + len(norm_old)
    orig_start = match_idx + bisect.bisect_left(crlf_positions, match_idx)
    orig_end = norm_end + bisect.bisect_left(crlf_positions, norm_end)

    matched_slice = text[orig_start:orig_end]
    m_crlf = matched_slice.count("\r\n")
    m_lf = matched_slice.count("\n") - m_crlf
    if m_crlf > 0 and m_lf > 0:
        raise ValueError(
            f"MIXED_NEWLINE_CONFLICT: Matched region in '{rel}' (around line {match_line}) mixes LF and CRLF line endings." + _NEWLINE_NEXT
        )

    if "\n" in norm_new:
        local_nl = _resolve_local_newline(
            text, orig_start, orig_end, match_line=match_line, rel=rel
        )
        replacement_str = norm_new.replace("\n", local_nl)
    else:
        replacement_str = norm_new

    try:
        replacement_bytes = replacement_str.encode(codec)
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"ENCODING_CONFLICT: Cannot encode replacement text using file encoding '{encoding_label}' for '{rel}'." + _ENCODING_NEXT
        ) from exc

    b_start = len(text[:orig_start].encode(codec))
    b_end = b_start + len(matched_slice.encode(codec))
    if body_bytes[b_start:b_end].decode(codec) != matched_slice:
        raise ValueError(f"ENCODING_CONFLICT: Non-canonical byte boundary in '{rel}'." + _ENCODING_NEXT)

    new_raw = bom_bytes + body_bytes[:b_start] + replacement_bytes + body_bytes[b_end:]
    if check_syntax:
        _validate_candidate_syntax(new_raw, bom_bytes, codec, rel)

    updated_norm = norm_text[:match_idx] + norm_new + norm_text[norm_end:]
    new_sha256 = hashlib.sha256(new_raw).hexdigest()
    old_end_line = match_line + norm_old.count("\n")
    new_end_line = match_line + norm_new.count("\n")

    diff_lines = list(
        difflib.unified_diff(
            norm_text.splitlines(),
            updated_norm.splitlines(),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
            n=3,
        )
    )
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > max_diff_chars:
        diff_text = diff_text[:max_diff_chars] + "\n... [diff truncated]"

    return {
        "new_raw": new_raw,
        "old_sha256": current_sha256,
        "new_sha256": new_sha256,
        "encoding": encoding_label,
        "start_line": match_line,
        "old_end_line": old_end_line,
        "new_end_line": new_end_line,
        "size_bytes": len(new_raw),
        "diff": diff_text,
    }
