"""Deterministic AST-based Python call-graph builder and blast-radius traversal."""

from __future__ import annotations

import ast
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
}


class CallGraphIndex:
    """In-memory static call graph across Python files in a repository."""

    def __init__(self) -> None:
        self.callees: dict[str, set[str]] = defaultdict(set)
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.symbol_files: dict[str, str] = {}

    def index_repository(self, repo_root: Path, ignore_dirs: set[str] | None = None) -> None:
        ignored = ignore_dirs or _DEFAULT_IGNORED_DIRS
        for py_file in sorted(repo_root.rglob("*.py")):
            if any(part in ignored for part in py_file.parts):
                continue
            rel_path = py_file.relative_to(repo_root).as_posix()
            try:
                source = py_file.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=rel_path)
            except (SyntaxError, UnicodeDecodeError):
                continue
            self._visit_module(tree, rel_path)

    def _visit_module(self, tree: ast.Module, rel_path: str) -> None:
        visitor = _SymbolVisitor(rel_path)
        visitor.visit(tree)
        for fq_name, called_names in visitor.calls.items():
            self.symbol_files[fq_name] = rel_path
            for target in called_names:
                self.callees[fq_name].add(target)
                self.callers[target].add(fq_name)

    def analyze_impact(self, changed_files: list[str], max_depth: int = 3) -> CallGraphImpact:
        """Traverse callers and callees from all symbols defined in changed_files."""
        changed_set = set(changed_files)
        seed_symbols = [
            sym for sym, path in self.symbol_files.items() if path in changed_set
        ]

        downstream = self._bfs(seed_symbols, self.callers, max_depth)
        upstream = self._bfs(seed_symbols, self.callees, max_depth)

        impacted_files: set[str] = set(changed_files)
        for neighbors in list(downstream.values()) + list(upstream.values()):
            for sym in neighbors:
                if sym in self.symbol_files:
                    impacted_files.add(self.symbol_files[sym])

        return CallGraphImpact(
            seed_symbols=sorted(seed_symbols),
            downstream_callers={k: sorted(v) for k, v in downstream.items()},
            upstream_callees={k: sorted(v) for k, v in upstream.items()},
            impacted_files=sorted(impacted_files),
        )

    @staticmethod
    def _bfs(
        seeds: list[str],
        adjacency: dict[str, set[str]],
        max_depth: int,
    ) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for seed in seeds:
            visited: set[str] = set()
            short_name = seed.split("::")[-1].split(".")[-1]
            queued: set[str] = {seed, short_name}
            queue: deque[tuple[str, int]] = deque([(seed, 0), (short_name, 0)])
            while queue:
                node, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for neighbor in adjacency.get(node, ()):
                    if neighbor != seed:
                        visited.add(neighbor)
                    if neighbor not in queued:
                        queued.add(neighbor)
                        queue.append((neighbor, depth + 1))
                    short_neighbor = neighbor.split("::")[-1].split(".")[-1]
                    if short_neighbor not in queued:
                        queued.add(short_neighbor)
                        queue.append((short_neighbor, depth + 1))
            if visited:
                result[seed] = visited
        return result


class _SymbolVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self.scope_stack: list[str] = []
        self.calls: dict[str, set[str]] = defaultdict(set)

    def _current_fq(self) -> str:
        scope = ".".join(self.scope_stack) if self.scope_stack else "<module>"
        return f"{self.rel_path}::{scope}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope_stack.append(node.name)
        self.calls.setdefault(self._current_fq(), set())
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope_stack.append(node.name)
        self.calls.setdefault(self._current_fq(), set())
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scope_stack.append(node.name)
        self.calls.setdefault(self._current_fq(), set())
        self.generic_visit(node)
        self.scope_stack.pop()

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
