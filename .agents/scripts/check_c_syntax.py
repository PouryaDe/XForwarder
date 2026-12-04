#!/usr/bin/env python3
"""
XForwarder C Syntax, Strict Warnings & Static Analysis Checker.
Runs cross-platform C syntax checks (-fsyntax-only -Wall -Wextra -Werror),
Clang Static Analyzer (--analyze) bug detection, and domain safety checks.
On non-Linux hosts (e.g. Windows), supplies .agents/c_linux_stubs via -idirafter
so Linux-only TUN/epoll/socket sources type-check cleanly without false positives.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional

sys.dont_write_bytecode = True

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STUBS_DIR = os.path.join(REPO_ROOT, ".agents", "c_linux_stubs")
COMPAT_HDR = os.path.join(STUBS_DIR, "posix_compat.h")

# Avoid matching inside .agents/c_linux_stubs itself
_EXCLUDED_DIRS = {".git", "__pycache__", ".agents", "graphify-out"}

_UNSAFE_C_PATTERNS = [
    (re.compile(r"\bIFF_NOPI\b"), "Typo 'IFF_NOPI' detected; Linux <linux/if_tun.h> requires 'IFF_NO_PI'"),
    (re.compile(r"\bgets\s*\("), "Forbidden unbounded gets() call; use fgets()"),
    (re.compile(r"\bstrcpy\s*\("), "Forbidden unbounded strcpy() call; use snprintf()/memcpy() with bounds"),
]


def discover_c_files(repo_root: str, modified_only: bool = False) -> List[str]:
    """Finds all C source/header files outside .agents/ or only git-modified ones."""
    if modified_only:
        try:
            res = subprocess.run(
                ["git", "-C", repo_root, "status", "--porcelain", "-uall"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            found: List[str] = []
            for raw_line in res.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split(maxsplit=1)
                if len(parts) != 2 or parts[0] == "D":
                    continue
                rel = parts[1].strip('"').replace("\\", "/")
                if rel.startswith(".agents/c_linux_stubs/"):
                    continue
                if rel.endswith((".c", ".h")):
                    full = os.path.normpath(os.path.join(repo_root, rel))
                    if os.path.isfile(full):
                        found.append(full)
            return sorted(set(found))
        except Exception:
            pass

    discovered: List[str] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_DIRS]
        for fname in sorted(files):
            if fname.endswith((".c", ".h")):
                discovered.append(os.path.join(root, fname))
    return sorted(discovered)


def _platform_compile_flags() -> List[str]:
    """Returns Linux stub include flags only on non-Linux hosts so native Linux headers never shadow."""
    flags = ["-std=gnu11", "-Wall", "-Wextra", "-Werror"]
    if not sys.platform.startswith("linux") and os.path.isdir(STUBS_DIR):
        flags.extend(["-idirafter", STUBS_DIR])
        if os.path.isfile(COMPAT_HDR):
            flags.extend(["-include", COMPAT_HDR])
    return flags


def check_c_file_hygiene(path: str) -> List[str]:
    """Checks UTF-8 decoding, LF-only line endings under tunnels/, and unsafe C anti-patterns."""
    errors: List[str] = []
    rel = os.path.relpath(path, REPO_ROOT).replace("\\", "/")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        return [f"{rel}: unable to read file ({exc})"]

    if rel.startswith("tunnels/") and b"\r\n" in raw:
        errors.append(f"{rel}: CRLF line endings detected (must use LF '\\n' for Linux scripts/compilers)")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return errors + [f"{rel}: invalid UTF-8 ({exc})"]

    for idx, line in enumerate(text.splitlines(), 1):
        for pat, msg in _UNSAFE_C_PATTERNS:
            if pat.search(line):
                errors.append(f"{rel}:{idx}: {msg}")
    return errors


def check_c_files(
    files: List[str],
    *,
    run_analyzer: bool = False,
    run_clangd: bool = False,
    compilers: Optional[List[str]] = None,
) -> Dict[str, object]:
    """Runs hygiene, compiler syntax checks (clang/gcc), optional Static Analyzer, and optional clangd."""
    errors: List[str] = []
    warnings: List[str] = []
    used_tools: List[str] = []

    if not files:
        return {"errors": errors, "warnings": warnings, "tools": used_tools}

    if compilers is None:
        compilers = [c for c in ("clang", "gcc") if shutil.which(c)]

    if not compilers:
        warnings.append("Neither 'clang' nor 'gcc' found in PATH; ran static hygiene checks only.")

    base_flags = _platform_compile_flags()
    clang_bin = shutil.which("clang") if run_analyzer else None
    clangd_bin = shutil.which("clangd") if run_clangd else None

    for c_path in files:
        rel = os.path.relpath(c_path, REPO_ROOT).replace("\\", "/")
        errors.extend(check_c_file_hygiene(c_path))

        # Headers are validated directly when included; skip standalone -fsyntax-only on .h unless desired
        if not c_path.endswith(".c"):
            continue

        for comp in compilers:
            used_tools.append(comp)
            cmd = [comp, "-fsyntax-only", *base_flags, c_path]
            res = subprocess.run(cmd, cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
                errors.append(f"[{comp}] {rel}:\n{detail}")

        if clang_bin:
            used_tools.append("clang-analyze")
            analyze_flags = [f for f in base_flags if f != "-Werror"]
            with tempfile.TemporaryDirectory() as tmpdir:
                out_plist = os.path.join(tmpdir, "analyze.plist")
                cmd = [
                    clang_bin, "--analyze", "-Xclang", "-analyzer-output=text",
                    "-Werror", *analyze_flags, "-o", out_plist, c_path,
                ]
                res = subprocess.run(cmd, cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                if res.returncode != 0:
                    detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
                    errors.append(f"[clang --analyze] {rel}:\n{detail}")

        if clangd_bin:
            used_tools.append("clangd")
            res = subprocess.run(
                [clangd_bin, f"--check={rel}"],
                cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            combined = (res.stdout or "") + "\n" + (res.stderr or "")
            if res.returncode != 0 or ("All checks completed, 0 errors" not in combined):
                err_lines = [ln for ln in combined.splitlines() if ln.startswith("E[")][:15]
                snippet = "\n".join(err_lines) if err_lines else combined[-1000:]
                errors.append(f"[clangd] {rel}:\n{snippet}")

    return {"errors": errors, "warnings": warnings, "tools": sorted(set(used_tools))}


def _read_hook_stdin() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read().strip()
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    is_stop = "--stop-check" in args
    is_pre = "--pre-check" in args
    modified_only = "--modified-only" in args or is_stop or is_pre
    debug_mode = "--debug" in args
    run_analyze = "--analyze" in args or debug_mode
    run_clangd = "--clangd" in args or debug_mode

    explicit_files = [
        os.path.abspath(os.path.join(REPO_ROOT, a)) if not os.path.isabs(a) else a
        for a in args if not a.startswith("--")
    ]

    if is_stop:
        payload = _read_hook_stdin()
        if payload.get("continuationActive"):
            print("{}")
            return 0

    targets = explicit_files if explicit_files else discover_c_files(REPO_ROOT, modified_only=modified_only)
    if not targets:
        if is_stop:
            print("{}")
        elif not is_pre:
            print("[OK] No C source files to verify.")
        return 0

    result = check_c_files(targets, run_analyzer=run_analyze, run_clangd=run_clangd)
    errors: List[str] = result["errors"]  # type: ignore[assignment]
    warnings: List[str] = result["warnings"]  # type: ignore[assignment]
    tools: List[str] = result["tools"]  # type: ignore[assignment]

    if is_stop:
        if errors:
            print(json.dumps({"decision": "continue", "reason": "C check error(s): " + "; ".join(errors)}))
        else:
            print("{}")
        return 0

    for w in warnings:
        print(f"[WARN] {w}", file=sys.stderr)

    if errors:
        print("\n=======================================================", file=sys.stderr)
        print("  [ERROR] C Syntax / Static Analysis Errors Detected!", file=sys.stderr)
        print("=======================================================", file=sys.stderr)
        for err in errors:
            print(f"  * {err}", file=sys.stderr)
        print("=======================================================\n", file=sys.stderr)
        return 1 if not is_pre else 0

    if not is_pre:
        tool_str = ", ".join(tools) if tools else "hygiene-only"
        print(f"[OK] C syntax & static checks passed across {len(targets)} file(s) ({tool_str}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
