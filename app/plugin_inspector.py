"""Safe static AST validator and metadata extractor for NoteDiscovery Python plugins."""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_VERSION_TOKEN_RE = re.compile(r"\d+|[a-zA-Z]+")


@dataclass
class PluginInspection:
    valid: bool
    has_plugin_class: bool = False
    plugin_class_name: str = ""
    name: str = ""
    version: str = ""
    enabled_default: Optional[bool] = None
    description: str = ""
    docstring: str = ""
    hooks: List[str] = field(default_factory=list)
    has_routes: bool = False
    env_vars: List[str] = field(default_factory=list)
    sha256: str = ""
    line_count: int = 0
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "hasPluginClass": self.has_plugin_class,
            "pluginClassName": self.plugin_class_name,
            "name": self.name,
            "version": self.version,
            "enabledDefault": self.enabled_default,
            "description": self.description,
            "docstring": self.docstring,
            "hooks": self.hooks,
            "hasRoutes": self.has_routes,
            "envVars": self.env_vars,
            "sha256": self.sha256,
            "lineCount": self.line_count,
            "error": self.error,
        }


def compute_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def compute_file_sha256(path: Path) -> str:
    return compute_sha256(path.read_bytes())


def _const_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip()
    return None


def _const_bool(node: ast.AST) -> Optional[bool]:
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    return None


def _first_meaningful_line(docstring: str) -> str:
    if not docstring:
        return ""
    lines = [line.strip() for line in docstring.splitlines()]
    # Collect first non-empty, non-underline line
    candidates: List[str] = []
    for line in lines:
        if not line:
            if candidates:
                break
            continue
        if set(line) <= {"=", "-", "*", "#"}:
            continue
        candidates.append(line)
    if not candidates:
        return ""
    # If the first block is a title and there is a second paragraph, prefer a concise summary
    return " ".join(candidates)[:280]


def _extract_env_vars(tree: ast.AST, docstring: str) -> List[str]:
    found: List[str] = []
    seen = set()

    def add(name: str) -> None:
        clean = name.strip()
        if clean and clean.isupper() and len(clean) >= 3 and clean not in seen:
            seen.add(clean)
            found.append(clean)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            # os.getenv("VAR") or os.environ.get("VAR")
            if isinstance(func, ast.Attribute) and func.attr in ("getenv", "get"):
                if node.args:
                    val = _const_str(node.args[0])
                    if val:
                        # Only count .get() if receiver mentions environ
                        if func.attr == "getenv":
                            add(val)
                        elif isinstance(func.value, ast.Attribute) and func.value.attr == "environ":
                            add(val)
                        elif isinstance(func.value, ast.Name) and func.value.id == "environ":
                            add(val)
        elif isinstance(node, ast.Subscript):
            # os.environ["VAR"]
            if isinstance(node.value, ast.Attribute) and node.value.attr == "environ":
                sl = node.slice
                val = _const_str(sl)
                if val:
                    add(val)

    # Also pick up uppercase env-style tokens documented as `- `VAR_NAME`` in docstring
    if docstring:
        for match in re.finditer(r"`([A-Z][A-Z0-9_]{3,})`", docstring):
            add(match.group(1))

    return found


def inspect_plugin_source(source: str, filename: str = "<plugin>") -> PluginInspection:
    """Safely parse and validate a NoteDiscovery plugin Python file without executing it."""
    raw_bytes = source.encode("utf-8", errors="replace")
    sha = compute_sha256(raw_bytes)
    lines = source.splitlines()

    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        line_info = f" (line {exc.lineno})" if exc.lineno else ""
        return PluginInspection(
            valid=False,
            sha256=sha,
            line_count=len(lines),
            error=f"Python syntax error{line_info}: {exc.msg}",
        )

    docstring = ast.get_docstring(tree) or ""
    module_vars: Dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            val = _const_str(stmt.value)
            if val is not None:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        module_vars[target.id] = val
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            val = _const_str(stmt.value)
            if val is not None:
                module_vars[stmt.target.id] = val

    # Locate Plugin class (exact name "Plugin" first, else class ending with "Plugin")
    plugin_cls: Optional[ast.ClassDef] = None
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef) and stmt.name == "Plugin":
            plugin_cls = stmt
            break
    if plugin_cls is None:
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef) and stmt.name.endswith("Plugin"):
                plugin_cls = stmt
                break

    name = module_vars.get("PLUGIN_NAME", "")
    version = module_vars.get("__version__", module_vars.get("PLUGIN_VERSION", ""))
    enabled_default: Optional[bool] = None
    description = ""
    hooks: List[str] = []
    has_routes = False

    if plugin_cls is not None:
        cls_doc = ast.get_docstring(plugin_cls) or ""
        if cls_doc and not description:
            description = _first_meaningful_line(cls_doc)

        for item in plugin_cls.body:
            # Class-level assignments: name = "...", version = "...", enabled = True
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name):
                        if target.id == "name":
                            s = _const_str(item.value)
                            if s:
                                name = s
                        elif target.id == "version":
                            s = _const_str(item.value)
                            if s:
                                version = s
                        elif target.id == "description":
                            s = _const_str(item.value)
                            if s:
                                description = s
                        elif target.id == "enabled":
                            b = _const_bool(item.value)
                            if b is not None:
                                enabled_default = b
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fname = item.name
                if fname == "get_routes":
                    has_routes = True
                elif fname == "setup" or fname.startswith("on_"):
                    hooks.append(fname)
                if fname == "__init__":
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Assign):
                            for target in sub.targets:
                                if (
                                    isinstance(target, ast.Attribute)
                                    and isinstance(target.value, ast.Name)
                                    and target.value.id == "self"
                                ):
                                    if target.attr == "name":
                                        s = _const_str(sub.value)
                                        if s:
                                            name = s
                                    elif target.attr == "version":
                                        s = _const_str(sub.value)
                                        if s:
                                            version = s
                                    elif target.attr == "description":
                                        s = _const_str(sub.value)
                                        if s:
                                            description = s
                                    elif target.attr == "enabled":
                                        b = _const_bool(sub.value)
                                        if b is not None:
                                            enabled_default = b
                        elif isinstance(sub, ast.AnnAssign) and sub.value is not None:
                            target = sub.target
                            if (
                                isinstance(target, ast.Attribute)
                                and isinstance(target.value, ast.Name)
                                and target.value.id == "self"
                            ):
                                if target.attr == "name":
                                    s = _const_str(sub.value)
                                    if s:
                                        name = s
                                elif target.attr == "version":
                                    s = _const_str(sub.value)
                                    if s:
                                        version = s
                                elif target.attr == "enabled":
                                    b = _const_bool(sub.value)
                                    if b is not None:
                                        enabled_default = b

    if not description:
        description = _first_meaningful_line(docstring)

    env_vars = _extract_env_vars(tree, docstring)

    return PluginInspection(
        valid=True,
        has_plugin_class=plugin_cls is not None,
        plugin_class_name=plugin_cls.name if plugin_cls else "",
        name=name,
        version=version,
        enabled_default=enabled_default,
        description=description,
        docstring=docstring,
        hooks=hooks,
        has_routes=has_routes,
        env_vars=env_vars,
        sha256=sha,
        line_count=len(lines),
        error="" if plugin_cls is not None else "No Plugin class found in Python file.",
    )


def inspect_plugin_file(path: Path) -> PluginInspection:
    """Inspect a local Python file safely."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        return PluginInspection(valid=False, error=f"Unable to read file: {exc}")
    return inspect_plugin_source(content, filename=path.name)


def _version_key(version: str) -> Tuple[Tuple[int, Any], ...]:
    cleaned = version.strip().lstrip("vV")
    parts = _VERSION_TOKEN_RE.findall(cleaned)
    key: List[Tuple[int, Any]] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


def compare_versions(current: str, remote: str) -> int:
    """Return -1 if current < remote, 0 if equal/uncomparable, 1 if current > remote."""
    c = (current or "").strip()
    r = (remote or "").strip()
    if not c or not r or c == r:
        return 0
    kc = _version_key(c)
    kr = _version_key(r)
    if kc < kr:
        return -1
    if kc > kr:
        return 1
    return 0
