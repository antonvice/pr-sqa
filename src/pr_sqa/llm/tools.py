"""Read-only repository inspection tools and JSON tool-calling loop for AI stages."""

from __future__ import annotations

import json
from pathlib import Path

from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.llm.provider import LLMProvider

_IGNORED_SEARCH_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pr-sqa",
    "node_modules",
    "dist",
    "build",
}

TOOL_INSTRUCTIONS = """
Optional Read-Only Tools (use only when diff/excerpts leave uncertainty about a caller or test):
Available tools:
- read_file_lines(path: str, start_line: int = 1, end_line: int = 100)
- get_symbol_definition(symbol: str)
- get_callers_and_tests(target: str)   # target can be a file path or symbol name
- search_repo(query: str, ext: str = "")

To invoke a tool, reply with JSON:
{"action": "tool", "tool": "<tool_name>", "args": {...}}

When ready with your final answer, return the required final JSON directly (or {"action": "final", "result": {...}}).
"""


class RepoToolchain:
    """Strictly read-only, sandboxed tools scoped inside `repo_root`."""

    def __init__(self, repo_root: Path, call_graph: CallGraphIndex | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self._call_graph = call_graph

    def _ensure_index(self) -> CallGraphIndex:
        if self._call_graph is None:
            idx = CallGraphIndex()
            idx.index_repository(self.repo_root, use_cache=True)
            self._call_graph = idx
        return self._call_graph

    def _safe_path(self, rel_path: str) -> Path | None:
        if not rel_path or Path(rel_path).is_absolute():
            return None
        candidate = (self.repo_root / rel_path).resolve()
        try:
            candidate.relative_to(self.repo_root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def read_file_lines(self, path: str, start_line: int = 1, end_line: int = 100) -> dict:
        target = self._safe_path(path)
        if target is None:
            return {"error": f"File not found or outside repository: {path}"}
        lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()
        start = max(1, int(start_line))
        end = min(len(lines), max(start, int(end_line)), start + 119)
        numbered = [f"{ln} | {lines[ln - 1]}" for ln in range(start, end + 1)]
        return {"path": path, "start_line": start, "end_line": end, "content": "\n".join(numbered)}

    def get_symbol_definition(self, symbol: str) -> dict:
        idx = self._ensure_index()
        snippet = idx.get_symbol_source(self.repo_root, symbol, max_lines=80)
        if not snippet:
            return {"error": f"Symbol not found in call graph index: {symbol}"}
        return {"symbol": symbol, "source": snippet}

    def get_callers_and_tests(self, target: str) -> dict:
        idx = self._ensure_index()
        if target in idx.all_files or (self.repo_root / target).is_file():
            impact = idx.analyze_impact([target], max_depth=6, repo_root=None)
            return {
                "target": target,
                "seed_symbols": impact.seed_symbols[:25],
                "downstream_callers": impact.downstream_callers,
                "upstream_callees": impact.upstream_callees,
                "impacted_files": impact.impacted_files,
                "affected_test_files": impact.affected_test_files,
            }

        matches = [
            fq for fq in idx.symbol_files if fq == target or fq.endswith(f"::{target}") or fq.split(".")[-1] == target
        ]
        if not matches:
            return {"target": target, "error": "No matching file or symbol found."}
        files = sorted({idx.symbol_files[m] for m in matches})
        impact = idx.analyze_impact(files, max_depth=6, repo_root=None)
        return {
            "target": target,
            "matched_symbols": matches[:10],
            "downstream_callers": impact.downstream_callers,
            "impacted_files": impact.impacted_files,
            "affected_test_files": impact.affected_test_files,
        }

    def search_repo(self, query: str, ext: str = "") -> dict:
        if not query or len(query) < 2:
            return {"error": "Query must be at least 2 characters."}
        hits: list[dict] = []
        for fpath in sorted(self.repo_root.rglob("*")):
            if not fpath.is_file() or any(part in _IGNORED_SEARCH_DIRS for part in fpath.parts):
                continue
            if ext and fpath.suffix != ext:
                continue
            try:
                lines = fpath.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            rel = fpath.relative_to(self.repo_root).as_posix()
            for lineno, line in enumerate(lines, start=1):
                if query in line:
                    hits.append({"path": rel, "line": lineno, "text": line.strip()[:160]})
                    if len(hits) >= 20:
                        return {"query": query, "truncated": True, "matches": hits}
        return {"query": query, "truncated": False, "matches": hits}

    def dispatch(self, name: str, args: dict | None = None) -> dict:
        params = args or {}
        if name == "read_file_lines":
            return self.read_file_lines(
                path=str(params.get("path", "")),
                start_line=int(params.get("start_line", 1)),
                end_line=int(params.get("end_line", 100)),
            )
        if name == "get_symbol_definition":
            return self.get_symbol_definition(symbol=str(params.get("symbol", "")))
        if name == "get_callers_and_tests":
            return self.get_callers_and_tests(target=str(params.get("target", "")))
        if name == "search_repo":
            return self.search_repo(query=str(params.get("query", "")), ext=str(params.get("ext", "")))
        return {"error": f"Unknown tool: {name}"}


def run_json_tool_loop(
    llm: LLMProvider,
    system_prompt: str,
    payload: dict,
    toolchain: RepoToolchain | None = None,
    max_steps: int = 3,
) -> dict:
    """Execute a bounded JSON tool-calling loop, returning final structured JSON."""
    if toolchain is None or max_steps <= 0:
        return llm.complete_json(system_prompt, json.dumps(payload))

    augmented_prompt = system_prompt.rstrip() + "\n" + TOOL_INSTRUCTIONS
    working_payload = dict(payload)
    observations: list[dict] = []

    for _ in range(max_steps):
        if observations:
            working_payload["tool_observations"] = observations
        raw = llm.complete_json(augmented_prompt, json.dumps(working_payload))

        if raw.get("action") == "final" and isinstance(raw.get("result"), dict):
            return raw["result"]

        tool_name = ""
        tool_args: dict = {}
        if raw.get("action") == "tool" and raw.get("tool"):
            tool_name = str(raw["tool"])
            tool_args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
        elif isinstance(raw.get("tool_call"), dict) and raw["tool_call"].get("name"):
            tool_name = str(raw["tool_call"]["name"])
            tool_args = raw["tool_call"].get("args") if isinstance(raw["tool_call"].get("args"), dict) else {}

        if not tool_name:
            return raw

        output = toolchain.dispatch(tool_name, tool_args)
        observations.append({"tool": tool_name, "args": tool_args, "output": output})

    working_payload["tool_observations"] = observations
    working_payload["instruction"] = "Tool budget reached. Return the final JSON answer now without calling tools."
    final_raw = llm.complete_json(system_prompt, json.dumps(working_payload))
    if final_raw.get("action") == "final" and isinstance(final_raw.get("result"), dict):
        return final_raw["result"]
    return final_raw
