"""Static parser extracting concrete AlphaLab HTTP endpoints from Conexus JS tool definitions."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import _REPO_ROOT

TOOL_FILES = ("Project-Files.tool.json", "Project-Run.tool.json")
_ASSIGNMENT = re.compile(r"(?:^|[;,({\n])\s*(?:const\s+|let\s+|var\s+)?([A-Za-z_$][\w$]*)\s*=(?!=)")


def tools_dir() -> Path:
    return _REPO_ROOT / "integrations" / "conexus" / "alphalab-research-agent" / "tools"


def _tool_runner_path() -> Path:
    return _REPO_ROOT / "integrations" / "opencode" / "tool_runner.mjs"


def load_tool_jsons(names: Tuple[str, ...] = TOOL_FILES, base_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    base = Path(base_dir) if base_dir is not None else tools_dir()
    loaded: Dict[str, Dict[str, Any]] = {}
    for name in names:
        path = base / name
        if not path.exists():
            raise FileNotFoundError(f"Cannot load required tool file: {path}")
        loaded[name] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _call_end(code: str, open_index: int) -> int:
    depth, quote, escaped, i = 0, None, False, open_index
    while i < len(code):
        ch = code[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(code)


def _split_top_level(text: str, separator: str = ",") -> List[str]:
    parts, current, depth, quote, escaped = [], [], 0, None, False
    for ch in text:
        if quote is not None:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
            current.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == separator and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _read_expression(code: str, start: int) -> str:
    depth, quote, escaped, i = 0, None, False, start
    while i < len(code):
        ch = code[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and ch in ";,\n":
            break
        i += 1
    return code[start:i].strip()


def _assignment_match(code: str, name: str, before: int) -> Optional[Tuple[int, str]]:
    found: Optional[Tuple[int, int]] = None
    for match in _ASSIGNMENT.finditer(code[:before]):
        if match.group(1) == name:
            found = (match.start(), match.end())
    if found is None:
        return None
    return found[0], _read_expression(code, found[1])


def _literal_text(part: str) -> Optional[str]:
    match = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"|`([^`]*)`", part.strip())
    return None if match is None else next(g for g in match.groups() if g is not None)


def _resolve_includes_slice(rhs: str, code: str, assign_pos: int) -> Optional[List[str]]:
    """Resolve `var.slice('prefix.'.length)` or `var.slice(N)` guarded by `[...].includes(var)`."""
    slice_match = re.fullmatch(
        r"([A-Za-z_$][\w$]*)\.slice\(\s*(?:(['\"])([^'\"]*)\2\.length|(\d+))\s*\)",
        rhs.strip(),
    )
    if slice_match is None:
        return None
    target_var = slice_match.group(1)
    prefix = slice_match.group(3)
    offset = len(prefix) if prefix is not None else int(slice_match.group(4))
    guard_pattern = re.compile(rf"\[([^\]]+)\]\.includes\(\s*{re.escape(target_var)}\s*\)")
    matches = list(guard_pattern.finditer(code[:assign_pos]))
    if not matches:
        return None
    raw_items = _split_top_level(matches[-1].group(1), ",")
    resolved: List[str] = []
    for item in raw_items:
        literal = _literal_text(item)
        if literal is None or (prefix is not None and not literal.startswith(prefix)):
            continue
        resolved.append(literal[offset:])
    return sorted(set(resolved)) if resolved else None


def _top_level_index(text: str, character: str) -> Optional[int]:
    depth, quote, escaped = 0, None, False
    for index, ch in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == character and depth == 0:
            return index
    return None


def _resolve_fragments(part: str, code: str, position: int, depth: int = 0) -> List[str]:
    part = part.strip()
    if not part or depth > 5:
        return [""] if not part else ["{arg}"]
    text = _literal_text(part)
    if text is not None:
        return [text]
    if part.startswith("(") and _call_end(part, 0) == len(part):
        return _resolve_fragments(part[1:-1], code, position, depth + 1)
    question = _top_level_index(part, "?")
    if question is not None:
        colon = _top_level_index(part[question + 1 :], ":")
        if colon is not None:
            rest = part[question + 1 :]
            return _resolve_fragments(rest[:colon], code, position, depth + 1) + _resolve_fragments(
                rest[colon + 1 :], code, position, depth + 1
            )
    parts = _split_top_level(part, "+")
    if len(parts) > 1:
        templates = [""]
        for piece in parts:
            options = _resolve_fragments(piece, code, position, depth + 1)
            templates = [prefix + opt for prefix in templates for opt in options]
        return sorted(set(templates))
    if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
        assigned = _assignment_match(code, part, position)
        if assigned is not None:
            assign_pos, rhs = assigned
            sliced = _resolve_includes_slice(rhs, code, assign_pos)
            if sliced:
                return sliced
            resolved = _resolve_fragments(rhs, code, assign_pos, depth + 1)
            if resolved:
                return sorted(set(resolved))
    return ["{arg}"]


def _resolve_paths(expression: str, code: str, position: int, depth: int = 0) -> set[str]:
    if depth > 5:
        return set()
    expression = expression.strip()
    if not expression:
        return set()
    if re.fullmatch(r"[A-Za-z_$][\w$]*", expression):
        assigned = _assignment_match(code, expression, position)
        return set() if assigned is None else _resolve_paths(assigned[1], code, assigned[0], depth + 1)
    if expression.startswith("(") and _call_end(expression, 0) == len(expression):
        return _resolve_paths(expression[1:-1], code, position, depth + 1)
    kept: List[str] = []
    for part in _split_top_level(expression, "+"):
        text = _literal_text(part)
        if text is not None and "?" in text:
            prefix = text.partition("?")[0]
            kept.append("'" + prefix.replace("\\", "\\\\").replace("'", "\\'") + "'")
            break
        kept.append(part)
    templates = [""]
    for part in kept:
        options = _resolve_fragments(part, code, position, depth)
        templates = [prefix + opt for prefix in templates for opt in options]
    return {re.sub(r"/{2,}", "/", item).rstrip("/") or "/" for item in templates if item.startswith("/api/")}


def extract_tool_endpoints(
    tool_files: Optional[Tuple[str, ...]] = None,
    base_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Parse call()/request() definitions in Conexus tool JSONs into normalized endpoint templates."""
    loaded = load_tool_jsons(tool_files or TOOL_FILES, base_dir)
    endpoints = set()
    for data in loaded.values():
        code = data.get("code") or ""
        for match in re.finditer(r"\b(call|request)\s*\(", code):
            open_idx = match.end() - 1
            invocation = code[open_idx + 1 : _call_end(code, open_idx) - 1]
            arguments = _split_top_level(invocation)
            if not arguments:
                continue
            method_match = re.search(r"method\s*:\s*['\"]([A-Z]+)['\"]", invocation)
            method = method_match.group(1) if method_match else "GET"
            for endpoint in _resolve_paths(arguments[0], code, match.start()):
                endpoints.add((endpoint, method))
    return [{"endpoint": ep, "method": m} for ep, m in sorted(endpoints)]
