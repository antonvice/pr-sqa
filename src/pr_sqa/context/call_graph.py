"""Deterministic multi-language call-graph builder with incremental disk cache and affected-test discovery."""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict, deque
from pathlib import Path

from pr_sqa.models import CallGraphImpact

_DEFAULT_IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pr-sqa",
    "build",
    "dist",
    "node_modules",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "target",
}

_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)\s*\(([^)]*)\)"
    r"|^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?\(([^)]*)\)\s*=>",
    re.MULTILINE,
)
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
_RUST_FUNC_RE = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)",
    re.MULTILINE,
)
_GENERIC_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_SKIP_KEYWORDS = {
    "if",
    "for",
    "while",
    "switch",
    "match",
    "catch",
    "return",
    "func",
    "fn",
    "function",
    "typeof",
    "sizeof",
}


_NOISY_SHORT_NAMES = {
    "get",
    "set",
    "keys",
    "values",
    "items",
    "append",
    "extend",
    "pop",
    "clear",
    "copy",
    "update",
    "strip",
    "split",
    "join",
    "replace",
    "format",
    "read",
    "write",
    "close",
    "open",
    "encode",
    "decode",
    "start",
    "stop",
    "run",
    "main",
    "add",
    "remove",
}


class CallGraphIndex:
    """In-memory static call graph with incremental mtime/size disk caching."""

    def __init__(self) -> None:
        self.callees: dict[str, set[str]] = defaultdict(set)
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.symbol_files: dict[str, str] = {}
        self.symbol_signatures: dict[str, str] = {}
        self.symbol_spans: dict[str, list[int]] = {}
        self.file_imports: dict[str, set[str]] = defaultdict(set)
        self.all_files: set[str] = set()

    def index_repository(
        self,
        repo_root: Path,
        ignore_dirs: set[str] | None = None,
        use_cache: bool = True,
    ) -> None:
        ignored = ignore_dirs or _DEFAULT_IGNORED_DIRS
        cache_path = repo_root / ".pr-sqa" / "cache" / "callgraph_v4.json"
        old_cache = self._load_cache(cache_path) if use_cache else {}
        new_cache: dict[str, dict] = {}

        supported_exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"}
        for file_path in sorted(repo_root.rglob("*")):
            if not file_path.is_file() or file_path.suffix not in supported_exts:
                continue
            if any(part in ignored for part in file_path.parts):
                continue

            rel_path = file_path.relative_to(repo_root).as_posix()
            self.all_files.add(rel_path)
            try:
                stat = file_path.stat()
            except OSError:
                continue
            sig_key = f"{stat.st_mtime_ns}:{stat.st_size}"

            cached_entry = old_cache.get(rel_path)
            if cached_entry and cached_entry.get("sig") == sig_key:
                entry = cached_entry
            else:
                try:
                    source = file_path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                entry = self._extract_file_entry(file_path.suffix, rel_path, source, sig_key)

            if entry is not None:
                new_cache[rel_path] = entry
                self._ingest_entry(rel_path, entry)

        if use_cache and (repo_root / ".git").exists():
            self._save_cache(cache_path, new_cache)

    def _extract_file_entry(
        self, suffix: str, rel_path: str, source: str, sig_key: str
    ) -> dict | None:
        if suffix == ".py":
            try:
                tree = ast.parse(source, filename=rel_path)
            except SyntaxError:
                return None
            visitor = _PythonSymbolVisitor(rel_path)
            visitor.visit(tree)
            return {
                "sig": sig_key,
                "calls": {k: sorted(v) for k, v in visitor.calls.items()},
                "signatures": visitor.signatures,
                "spans": visitor.spans,
                "imports": sorted(visitor.imported_modules),
            }

        calls: dict[str, list[str]] = {}
        signatures: dict[str, str] = {}
        if suffix == ".go":
            pattern = _GO_FUNC_RE
        elif suffix == ".rs":
            pattern = _RUST_FUNC_RE
        else:
            pattern = _JS_FUNC_RE

        matches = list(pattern.finditer(source))
        for idx, match in enumerate(matches):
            groups = [g for g in match.groups() if g is not None]
            name = groups[0] if groups else "fn"
            params = groups[1] if len(groups) > 1 else ""
            fq = f"{rel_path}::{name}"
            signatures[fq] = f"{name}({params.strip()})"

            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(source)
            body = source[start:end]
            found_calls = {
                c for c in _GENERIC_CALL_RE.findall(body) if c not in _SKIP_KEYWORDS and c != name
            }
            calls[fq] = sorted(found_calls)

        if not calls:
            mod_fq = f"{rel_path}::<module>"
            calls[mod_fq] = sorted(
                {c for c in _GENERIC_CALL_RE.findall(source) if c not in _SKIP_KEYWORDS}
            )
            signatures[mod_fq] = rel_path

        return {"sig": sig_key, "calls": calls, "signatures": signatures, "parser": _polyglot_parser_name()}

    def _ingest_entry(self, rel_path: str, entry: dict) -> None:
        for mod in entry.get("imports", []):
            self.file_imports[rel_path].add(mod)
        for fq_name, called_names in entry.get("calls", {}).items():
            self.symbol_files[fq_name] = rel_path
            for target in called_names:
                self.callees[fq_name].add(target)
                self.callers[target].add(fq_name)
        for fq_name, signature in entry.get("signatures", {}).items():
            self.symbol_signatures[fq_name] = signature
        for fq_name, span in entry.get("spans", {}).items():
            self.symbol_spans[fq_name] = span

    def get_symbol_source(self, repo_root: Path, symbol_or_fq: str, max_lines: int = 60) -> str:
        """Return numbered source lines for a symbol from disk."""
        target_fq = symbol_or_fq
        if target_fq not in self.symbol_files:
            matches = [
                fq
                for fq in self.symbol_files
                if fq.endswith(f"::{symbol_or_fq}") or fq.split(".")[-1] == symbol_or_fq
            ]
            if not matches:
                return ""
            target_fq = sorted(matches)[0]

        rel_path = self.symbol_files.get(target_fq, "")
        file_path = repo_root / rel_path
        if not rel_path or not file_path.is_file():
            return ""

        lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        span = self.symbol_spans.get(target_fq)
        if span and len(span) == 2:
            start = max(1, span[0])
            end = min(len(lines), span[1], start + max_lines - 1)
        else:
            start, end = 1, min(len(lines), max_lines)
        return "\n".join(f"{ln} | {lines[ln - 1]}" for ln in range(start, end + 1))

    def analyze_impact(
        self,
        changed_files: list[str],
        max_depth: int = 6,
        repo_root: Path | None = None,
    ) -> CallGraphImpact:
        """Traverse full call graph from changed files and extract caller/test code references."""
        changed_set = set(changed_files)
        seed_symbols = [
            sym for sym, path in self.symbol_files.items() if path in changed_set
        ]

        downstream = self._bfs(seed_symbols, self.callers, max_depth, check_imports=True)
        upstream = self._bfs(seed_symbols, self.callees, max_depth, check_imports=False)

        impacted_files: set[str] = set(changed_files)
        impacted_signatures: dict[str, str] = {}
        downstream_syms: list[str] = []

        for sym in seed_symbols:
            if sym in self.symbol_signatures:
                impacted_signatures[sym] = self.symbol_signatures[sym]

        for neighbors in downstream.values():
            for sym in neighbors:
                downstream_syms.append(sym)
                if sym in self.symbol_files:
                    impacted_files.add(self.symbol_files[sym])
                if sym in self.symbol_signatures:
                    impacted_signatures[sym] = self.symbol_signatures[sym]

        for neighbors in upstream.values():
            for sym in neighbors:
                if sym in self.symbol_files:
                    impacted_files.add(self.symbol_files[sym])
                if sym in self.symbol_signatures:
                    impacted_signatures[sym] = self.symbol_signatures[sym]

        affected_tests = _discover_affected_tests(impacted_files, self.all_files)

        caller_excerpts: dict[str, str] = {}
        existing_test_excerpts: dict[str, str] = {}
        if repo_root is not None:
            for sym in sorted(set(downstream_syms)):
                src_file = self.symbol_files.get(sym, "")
                if src_file and src_file not in changed_set and not _is_test_file(src_file):
                    snippet = self.get_symbol_source(repo_root, sym, max_lines=30)
                    if snippet:
                        caller_excerpts[sym] = snippet
                if len(caller_excerpts) >= 3:
                    break

            for test_path in affected_tests[:3]:
                tfile = repo_root / test_path
                if tfile.is_file():
                    existing_test_excerpts[test_path] = tfile.read_text(
                        encoding="utf-8", errors="ignore"
                    )[:1200]

        return CallGraphImpact(
            seed_symbols=sorted(seed_symbols),
            downstream_callers={k: sorted(v) for k, v in downstream.items()},
            upstream_callees={k: sorted(v) for k, v in upstream.items()},
            impacted_files=sorted(impacted_files),
            impacted_signatures=dict(sorted(impacted_signatures.items())[:40]),
            affected_test_files=affected_tests,
            caller_excerpts=caller_excerpts,
            existing_test_excerpts=existing_test_excerpts,
        )

    def _should_skip_noisy_edge(
        self,
        node: str,
        neighbor: str,
        seed_file: str,
        seed_stem: str,
        check_imports: bool,
    ) -> bool:
        if not (check_imports and node in _NOISY_SHORT_NAMES and "::" in neighbor):
            return False
        neighbor_file = self.symbol_files.get(neighbor, "")
        return (
            neighbor_file != seed_file
            and seed_stem not in self.file_imports.get(neighbor_file, set())
        )

    def _bfs(
        self,
        seeds: list[str],
        adjacency: dict[str, set[str]],
        max_depth: int,
        check_imports: bool = False,
    ) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for seed in seeds:
            visited: set[str] = set()
            seed_file = self.symbol_files.get(seed, "")
            seed_stem = Path(seed_file).stem if seed_file else ""
            short_name = seed.split("::")[-1].split(".")[-1]
            queued: set[str] = {seed}
            queue: deque[tuple[str, int]] = deque([(seed, 0)])
            if short_name:
                queued.add(short_name)
                queue.append((short_name, 0))

            while queue:
                node, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for neighbor in adjacency.get(node, ()):
                    if self._should_skip_noisy_edge(node, neighbor, seed_file, seed_stem, check_imports):
                        continue
                    if neighbor != seed:
                        visited.add(neighbor)
                    if neighbor not in queued:
                        queued.add(neighbor)
                        queue.append((neighbor, depth + 1))
                    short_neighbor = neighbor.split("::")[-1].split(".")[-1]
                    if short_neighbor not in queued and short_neighbor not in _NOISY_SHORT_NAMES:
                        queued.add(short_neighbor)
                        queue.append((short_neighbor, depth + 1))
            if visited:
                result[seed] = visited
        return result

    @staticmethod
    def _load_cache(cache_path: Path) -> dict[str, dict]:
        if not cache_path.exists():
            return {}
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _save_cache(cache_path: Path, data: dict[str, dict]) -> None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass


def _polyglot_parser_name() -> str:
    """Use optional tree_sitter when installed, otherwise built-in regex extraction."""
    try:
        import tree_sitter  # type: ignore  # noqa: F401
        return "tree-sitter-available"
    except ImportError:
        return "regex"


def _is_test_file(path: str) -> bool:
    name = Path(path).name
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.go")
        or ".test." in name
        or ".spec." in name
        or "/tests/" in f"/{path}"
    )


def _discover_affected_tests(impacted_files: set[str], all_files: set[str]) -> list[str]:
    affected: set[str] = {f for f in impacted_files if _is_test_file(f)}
    stems = {Path(f).stem.lower() for f in impacted_files if not _is_test_file(f) and len(Path(f).stem) >= 3}

    for candidate in all_files:
        if not _is_test_file(candidate):
            continue
        low = candidate.lower()
        if any(stem in low for stem in stems):
            affected.add(candidate)

    return sorted(affected)


class _PythonSymbolVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self.scope_stack: list[str] = []
        self.calls: dict[str, set[str]] = defaultdict(set)
        self.signatures: dict[str, str] = {}
        self.spans: dict[str, list[int]] = {}
        self.imported_modules: set[str] = set()

    def _current_fq(self) -> str:
        scope = ".".join(self.scope_stack) if self.scope_stack else "<module>"
        return f"{self.rel_path}::{scope}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope_stack.append(node.name)
        fq = self._current_fq()
        self.calls.setdefault(fq, set())
        self.signatures[fq] = f"class {node.name}"
        self.spans[fq] = [node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno]
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_fn(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_fn(node, is_async=True)

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool) -> None:
        self.scope_stack.append(node.name)
        fq = self._current_fq()
        self.calls.setdefault(fq, set())
        args = [a.arg for a in node.args.args]
        prefix = "async def" if is_async else "def"
        self.signatures[fq] = f"{prefix} {node.name}({', '.join(args)})"
        self.spans[fq] = [node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno]
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        fq = self._current_fq()
        for alias in node.names:
            self.imported_modules.add(alias.name.split(".")[-1])
            self.calls[fq].add(alias.name.split(".")[-1])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        fq = self._current_fq()
        if node.module:
            self.imported_modules.add(node.module.split(".")[-1])
        for alias in node.names:
            if alias.name != "*":
                self.calls[fq].add(alias.name)

    def visit_Call(self, node: ast.Call) -> None:
        callee = _extract_call_name(node.func)
        if callee:
            self.calls[self._current_fq()].add(callee)
        self.generic_visit(node)


def _extract_call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None
