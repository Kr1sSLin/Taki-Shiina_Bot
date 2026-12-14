"""Check working-tree or Git index contents without printing secrets; no third-party packages.

This is a focused guard for known private paths and credential signatures,
not a replacement for a full repository/history security audit.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys


SCRIPT_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

PRIVATE_RUNTIME = {
    ".aitest", ".t1", ".t2", ".e2e", ".dbg", ".home", ".probe-home",
}
PRIVATE_NAMES = {
    "credentials.json", "credentials.enc", "keystore.properties",
    "chat_history.json", "user_memories.json", "current_city.txt", "memory_db.json",
    "chat_timeline.json", "memory_timeline.json", "refresh_tokens.json",
    "points_account.json", "progress_data.json",
    "SingletonCookie", "SingletonLock", "SingletonSocket",
}
PRIVATE_SUFFIXES = {
    ".jks", ".keystore", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo",
}
SKIP_WORKTREE_DIRS = {
    ".git", "node_modules", ".venv", "venv", "build", "dist", "out",
    "bin", "obj", "__pycache__", ".kotlin", ".idea", ".vs",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".android-home", ".xdg-home", ".jdk-home", ".gradle",
}
PATTERNS = {
    "private-key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    "provider-key": re.compile(rb"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b"),
    "jwt": re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    "telegram-token": re.compile(rb"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    "webhook-secret": re.compile(rb"https?://[^\s\"']+/(?:hook|webhooks)/[A-Za-z0-9_-]{20,}"),
    "personal-windows-path": re.compile(rb"(?i)[a-z]:[\\/]+Users[\\/]+(?!(?:user|username|public|default)(?:[\\/]|\b))[^\\/\s\"'<>]+"),
    "personal-linux-path": re.compile(
        rb"(?<![A-Za-z0-9._/])/home/"
        rb"(?!(?:user|username|x|example|your_user|runner|ubuntu|debian|tks|tks-dev|taki|git|app|dev|ci|docker)/)"
        rb"[A-Za-z0-9._-]+/"
    ),
    "root-home-path": re.compile(rb"(?<![A-Za-z0-9._/])/root/[A-Za-z0-9_.<>-]+"),
    "default-credential": re.compile(
        rb"(?i)(?:"
        rb"(?:KEYSTORE_PASS|KEY_PASS|storePassword|keyPassword|AUTH_PASSWORD)"
        rb"[^\r\n]{0,50}?"
        + rb"(?:123" + rb"456|pass" + rb"word123|change" + rb"me)"
        + rb"|(?:~|\$HOME|%USERPROFILE%|\$env:USERPROFILE)[\\/]+1\.jks"
        + rb")"
    ),
}


def private_path(path: str) -> bool:
    p = pathlib.PurePosixPath(path)
    name = p.name
    if name.startswith(".env") and (name == ".env" or name.startswith(".env.")):
        return not (name == ".env.example" or name.endswith(".example"))
    return (
        name in PRIVATE_NAMES
        or name.endswith(".bak") or ".bak." in name
        or p.suffix.lower() in PRIVATE_SUFFIXES
        or (".claude" in p.parts and name == "settings.local.json")
        or ("TKS_Bot_Linux" in p.parts and any(x in PRIVATE_RUNTIME for x in p.parts))
    )


def content_findings(data: bytes) -> list[tuple[str, int]]:
    return [(kind, data.count(b"\n", 0, match.start()) + 1)
            for kind, pattern in PATTERNS.items() for match in pattern.finditer(data)]


def git(*args: str, cwd: pathlib.Path | None = None) -> bytes:
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    return subprocess.check_output(cmd)


def _git_toplevel(directory: pathlib.Path) -> pathlib.Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    return pathlib.Path(raw).resolve() if raw else None


def _should_skip_dir(name: str) -> bool:
    return name in SKIP_WORKTREE_DIRS or name.startswith(".gradle") or name.startswith(".venv")


def _scan_git_index(repo_dir: pathlib.Path, *, staged_only: bool) -> int:
    entries = git("ls-files", "--stage", "-z", cwd=repo_dir).split(b"\0")
    changed = None
    if staged_only:
        changed = set(git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z", cwd=repo_dir).split(b"\0"))
    failed = False
    count = 0
    batch = subprocess.Popen(
        ["git", "-C", str(repo_dir), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert batch.stdin is not None and batch.stdout is not None
    for entry in entries:
        if not entry:
            continue
        metadata, path_bytes = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if changed is not None and path_bytes not in changed:
            continue
        path = path_bytes.decode("utf-8", "replace")
        count += 1
        if private_path(path):
            print(f"BLOCKED private-path: {path}")
            failed = True
        if stage != b"0":
            print(f"BLOCKED unmerged-index: {path}")
            failed = True
            continue
        if mode == b"160000":
            continue
        batch.stdin.write(oid + b"\n")
        batch.stdin.flush()
        header = batch.stdout.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise RuntimeError("Cannot read indexed blob")
        data = batch.stdout.read(int(header[2]))
        batch.stdout.read(1)
        for kind, line in content_findings(data):
            print(f"BLOCKED {kind}: {path}:{line}")
            failed = True
    batch.stdin.close()
    batch.stdout.close()
    if batch.wait() != 0:
        raise RuntimeError("Git blob reader failed")
    print(f"Privacy check: {count} indexed files; {'FAILED' if failed else 'passed'}.")
    return 1 if failed else 0


def _iter_worktree_files(target: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    git_root = _git_toplevel(target)
    if git_root is not None and git_root == target:
        raw_paths = git("ls-files", "--cached", "--others", "--exclude-standard", "-z", cwd=target).split(b"\0")
        items: list[tuple[str, pathlib.Path]] = []
        for rel_bytes in raw_paths:
            if not rel_bytes:
                continue
            rel = rel_bytes.decode("utf-8", "replace")
            full_path = target / rel
            if not os.path.lexists(full_path):
                continue
            if full_path.is_dir() and not full_path.is_symlink():
                continue
            items.append((rel, full_path))
        return items

    items = []
    for directory, dirs, files in os.walk(target, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not _should_skip_dir(d))
        dir_path = pathlib.Path(directory)
        for name in sorted(files):
            full_path = dir_path / name
            rel = full_path.relative_to(target).as_posix()
            items.append((rel, full_path))
    return items


def _scan_worktree(target: pathlib.Path) -> int:
    if not target.is_dir():
        print(f"ERROR: target directory does not exist: {target}", file=sys.stderr)
        return 2
    failed = False
    count = 0
    for rel, full_path in _iter_worktree_files(target):
        count += 1
        if private_path(rel):
            print(f"BLOCKED private-path: {rel}")
            failed = True
        if full_path.is_symlink() or not full_path.is_file():
            continue
        data = full_path.read_bytes()
        for kind, line in content_findings(data):
            print(f"BLOCKED {kind}: {rel}:{line}")
            failed = True
    print(f"Privacy check: {count} worktree files; {'FAILED' if failed else 'passed'}.")
    return 1 if failed else 0


def _resolve_worktree_target(explicit_dir: str | None) -> pathlib.Path:
    if explicit_dir:
        return pathlib.Path(explicit_dir).resolve()
    cwd = pathlib.Path.cwd().resolve()
    cwd_git = _git_toplevel(cwd)
    if cwd_git is not None:
        return cwd_git
    script_git = _git_toplevel(SCRIPT_REPO_ROOT)
    if script_git is not None:
        return script_git
    return cwd


def _resolve_index_dir() -> pathlib.Path:
    cwd = pathlib.Path.cwd().resolve()
    if _git_toplevel(cwd) is not None:
        return cwd
    if _git_toplevel(SCRIPT_REPO_ROOT) is not None:
        return SCRIPT_REPO_ROOT
    return cwd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="only check staged changes in Git index")
    mode.add_argument("--index", action="store_true", help="check all tracked blobs in Git index")
    mode.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help="scan working-tree files directly on disk (supports non-Git directories)",
    )
    args = parser.parse_args(argv)
    if args.staged or args.index:
        return _scan_git_index(_resolve_index_dir(), staged_only=args.staged)
    return _scan_worktree(_resolve_worktree_target(args.worktree or None))


if __name__ == "__main__":
    sys.exit(main())
