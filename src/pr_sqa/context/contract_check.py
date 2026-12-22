"""Deterministic API contract breaking-change detector (OpenAPI/Swagger & Protobuf)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from pr_sqa.models import DiffBundle, Finding

_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
_PROTO_MSG_RE = re.compile(r"^\s*message\s+([A-Za-z0-9_]+)\s*\{")
_PROTO_FIELD_RE = re.compile(r"^\s*(?:repeated\s+|optional\s+|required\s+)?[A-Za-z0-9_.]+\s+([A-Za-z0-9_]+)\s*=\s*(\d+)\s*;")
_PROTO_RPC_RE = re.compile(r"\brpc\s+([A-Za-z0-9_]+)\s*\(")


def _read_git_blob(repo_root: Path, ref: str, rel_path: str) -> str:
    if ref == "WORKING":
        target = repo_root / rel_path
        return target.read_text(encoding="utf-8", errors="ignore") if target.is_file() else ""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{rel_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def _parse_proto_contract(text: str) -> tuple[set[str], dict[tuple[str, int], str]]:
    rpcs: set[str] = set()
    fields: dict[tuple[str, int], str] = {}
    msg_stack: list[str] = []
    for raw in text.splitlines():
        line = raw.split("//", 1)[0]
        msg_m = _PROTO_MSG_RE.match(line)
        if msg_m:
            msg_stack.append(msg_m.group(1))
            continue
        if "}" in line and msg_stack:
            msg_stack.pop()
            continue
        rpc_m = _PROTO_RPC_RE.search(line)
        if rpc_m:
            rpcs.add(rpc_m.group(1))
            continue
        field_m = _PROTO_FIELD_RE.match(line)
        if field_m and msg_stack:
            fields[(msg_stack[-1], int(field_m.group(2)))] = field_m.group(1)
    return rpcs, fields


def _parse_openapi_endpoints(text: str) -> dict[str, set[str]]:
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(text)
            raw_paths = doc.get("paths", {}) if isinstance(doc, dict) else {}
            if isinstance(raw_paths, dict):
                return {
                    str(p): {str(m).lower() for m in methods.keys() if str(m).lower() in _HTTP_METHODS}
                    for p, methods in raw_paths.items()
                    if isinstance(methods, dict)
                }
        except json.JSONDecodeError:
            return {}

    endpoints: dict[str, set[str]] = {}
    in_paths = False
    paths_indent = -1
    current_path = ""
    path_indent = -1
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        key = line.strip().rstrip(":").strip("'\"")
        if not in_paths:
            if key == "paths":
                in_paths = True
                paths_indent = indent
            continue
        if indent <= paths_indent:
            break
        if key.startswith("/") and (path_indent == -1 or indent <= path_indent):
            current_path = key
            path_indent = indent
            endpoints.setdefault(current_path, set())
        elif current_path and indent > path_indent and key.lower() in _HTTP_METHODS:
            endpoints[current_path].add(key.lower())
    return endpoints


def check_proto_diff(file_path: str, base_text: str, head_text: str) -> list[Finding]:
    """Compare base vs head Protobuf definitions for removed RPCs or removed/renamed field tags."""
    if not base_text or not head_text:
        return []
    base_rpcs, base_fields = _parse_proto_contract(base_text)
    head_rpcs, head_fields = _parse_proto_contract(head_text)
    findings: list[Finding] = []

    removed_rpcs = sorted(base_rpcs - head_rpcs)
    if removed_rpcs:
        findings.append(
            Finding(
                category="validity",
                severity="blocking",
                file_path=file_path,
                summary=f"Breaking Protobuf change: removed RPC(s) {', '.join(removed_rpcs)}",
                explanation="Removing existing gRPC/Protobuf methods breaks downstream service consumers.",
                suggestion="Deprecate the RPC first or bump the service package version.",
                source="static",
                rule_id="CONTRACT-PROTO-BREAKING",
            )
        )

    broken_tags = [
        f"{msg}.{fname}={tag}"
        for (msg, tag), fname in sorted(base_fields.items())
        if (msg, tag) not in head_fields or head_fields[(msg, tag)] != fname
    ]
    if broken_tags:
        findings.append(
            Finding(
                category="validity",
                severity="blocking",
                file_path=file_path,
                summary=f"Breaking Protobuf field tag change: {', '.join(broken_tags[:5])}",
                explanation="Removing or repurposing Protobuf field numbers corrupts wire compatibility across services.",
                suggestion="Reserve deleted field numbers (`reserved ...;`) instead of reusing/removing tags.",
                source="static",
                rule_id="CONTRACT-PROTO-BREAKING",
            )
        )
    elif head_rpcs != base_rpcs or head_fields != base_fields:
        findings.append(
            Finding(
                category="necessity",
                severity="advisory",
                file_path=file_path,
                summary="Additive Protobuf contract update",
                explanation="Protobuf schema changed compatibly; downstream service stubs may need regeneration.",
                suggestion="Coordinate stub/SDK regeneration with dependent repositories.",
                source="static",
                rule_id="CONTRACT-API-CHANGED",
            )
        )
    return findings


def check_openapi_diff(file_path: str, base_text: str, head_text: str) -> list[Finding]:
    """Compare base vs head OpenAPI/Swagger specs for removed endpoints or HTTP methods."""
    if not base_text or not head_text:
        return []
    base_eps = _parse_openapi_endpoints(base_text)
    head_eps = _parse_openapi_endpoints(head_text)
    findings: list[Finding] = []
    removed: list[str] = []

    for path, methods in sorted(base_eps.items()):
        if path not in head_eps:
            removed.append(path)
        else:
            for m in sorted(methods - head_eps[path]):
                removed.append(f"{m.upper()} {path}")

    if removed:
        findings.append(
            Finding(
                category="validity",
                severity="blocking",
                file_path=file_path,
                summary=f"Breaking OpenAPI endpoint change: removed {', '.join(removed[:5])}",
                explanation="Removing documented HTTP paths or methods breaks external clients and cross-repo consumers.",
                suggestion="Keep deprecated endpoints for a transition window or introduce a new API version prefix.",
                source="static",
                rule_id="CONTRACT-OPENAPI-BREAKING",
            )
        )
    elif head_eps != base_eps:
        findings.append(
            Finding(
                category="necessity",
                severity="advisory",
                file_path=file_path,
                summary="Additive OpenAPI specification change",
                explanation="New HTTP endpoint/method added; update generated client SDKs if cross-repo consumers use them.",
                suggestion="Verify client/integration specs reflect the updated API schema.",
                source="static",
                rule_id="CONTRACT-API-CHANGED",
            )
        )
    return findings


def run_contract_checks(repo_root: Path, base_ref: str, head_ref: str, diff: DiffBundle) -> list[Finding]:
    """Run deterministic API breaking-change checks across changed Protobuf & OpenAPI files."""
    findings: list[Finding] = []
    for fdiff in diff.files:
        low = Path(fdiff.path).name.lower()
        is_proto = low.endswith(".proto")
        is_openapi = ("openapi" in low or "swagger" in low) and low.endswith((".json", ".yaml", ".yml"))
        if not (is_proto or is_openapi):
            continue
        base_text = _read_git_blob(repo_root, base_ref, fdiff.path)
        head_text = _read_git_blob(repo_root, head_ref, fdiff.path)
        if is_proto:
            findings.extend(check_proto_diff(fdiff.path, base_text, head_text))
        else:
            findings.extend(check_openapi_diff(fdiff.path, base_text, head_text))
    return findings
