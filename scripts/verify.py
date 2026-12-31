#!/usr/bin/env python3
"""Unified deterministic verification CLI for friday-metrics-server."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import time
import tokenize
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_COMMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("COMMENT_WORKAROUND", re.compile(r"#\s*(?:HACK|XXX|WORKAROUND|FIXME\s+hack|TODO\s+retry|sleep\s+because)\b", re.IGNORECASE)),
    ("BARE_NOQA", re.compile(r"#\s*noqa\s*(?:$|\s+#)", re.IGNORECASE)),
    ("BARE_TYPE_IGNORE", re.compile(r"#\s*type:\s*ignore\s*$", re.IGNORECASE)),
)


def _run_step(name: str, cmd: List[str], *, timeout: int = 120) -> Dict[str, Any]:
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-12:]
    return {
        "name": name,
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "elapsed_ms": elapsed_ms,
        "tail": tail,
    }


def _check_static_and_docs() -> Dict[str, Any]:
    t0 = time.monotonic()
    violations: List[str] = []
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", "data"}
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    has_parent_workspace = (ROOT.parent / "ARCHITECTURE.md").exists()

    for md in sorted(ROOT.rglob("*.md")):
        if any(part in skip_dirs for part in md.parts):
            continue
        rel = md.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(md.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for match in link_re.finditer(line):
                target = match.group(1).strip()
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                target_path = target.split("#", 1)[0].strip()
                if not target_path:
                    continue
                if target_path.startswith("../") and not has_parent_workspace:
                    continue
                if not (md.parent / target_path).resolve().exists():
                    violations.append(f"[BROKEN_DOC_LINK] {rel}:{lineno}: '{target}'")

    fmap = ROOT / "docs" / "FEATURE_MAP.md"
    if not fmap.exists():
        violations.append("[FEATURE_MAP_MISSING] docs/FEATURE_MAP.md is missing")
    else:
        fmap_text = fmap.read_text(encoding="utf-8")
        for lineno, line in enumerate(fmap_text.splitlines(), 1):
            if not line.strip().startswith("|") or line.strip().startswith("| :---") or "| Code Paths |" in line:
                continue
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) < 2:
                continue
            for token in re.findall(r"`([^`]+)`", cols[1]):
                if not (ROOT / token.rstrip("/")).exists():
                    violations.append(f"[FEATURE_MAP_PHANTOM_PATH] docs/FEATURE_MAP.md:{lineno}: '{token}' does not exist")
        for py in sorted(ROOT.glob("*.py")):
            if py.name not in fmap_text:
                violations.append(f"[FEATURE_MAP_STALE] '{py.name}' is not indexed in docs/FEATURE_MAP.md")

    for py in sorted(ROOT.rglob("*.py")):
        if any(part in skip_dirs for part in py.parts) or py.relative_to(ROOT).as_posix() == "scripts/verify.py":
            continue
        rel = py.relative_to(ROOT).as_posix()
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    violations.append(f"[BARE_EXCEPT] {rel}:{node.lineno}: catch a specific exception type instead of bare `except:`.")
                if isinstance(node, ast.AsyncFunctionDef):
                    for sub in ast.walk(node):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "sleep"
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id == "time"
                        ):
                            violations.append(f"[ASYNC_BLOCKING_SLEEP] {rel}:{sub.lineno}: use `await asyncio.sleep(...)` inside `async def`.")
            with py.open("rb") as fh:
                for tok in tokenize.tokenize(fh.readline):
                    if tok.type != tokenize.COMMENT:
                        continue
                    for rule, pat in FORBIDDEN_COMMENT_PATTERNS:
                        if pat.search(tok.string):
                            violations.append(f"[{rule}] {rel}:{tok.start[0]}: {tok.string.strip()}")
        except (tokenize.TokenError, OSError, SyntaxError) as exc:
            violations.append(f"[PARSE_ERROR] {rel}: {exc}")

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {
        "name": "static_and_docs",
        "ok": len(violations) == 0,
        "returncode": 0 if not violations else 1,
        "elapsed_ms": elapsed_ms,
        "tail": violations or ["Docs, FEATURE_MAP.md, and comment guardrails passed"],
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Unified verification CLI for friday-metrics-server.")
    parser.add_argument("suite", choices=["static", "tests", "all"])
    args = parser.parse_args(argv)

    steps: List[Dict[str, Any]] = []
    if args.suite in {"static", "all"}:
        steps.append(_check_static_and_docs())
    if args.suite in {"tests", "all"}:
        steps.append(_run_step("pytest", [sys.executable, "-m", "pytest", "-q", "tests/"]))

    ok = all(s["ok"] for s in steps)
    print(json.dumps({"repo": "friday-metrics-server", "suite": args.suite, "ok": ok, "steps": steps}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
