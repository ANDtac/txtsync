
from __future__ import annotations

import argparse
import difflib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable
from unittest import mock

APP_NAME = "txtsync"
BUNDLE_VERSION = "1"
DEFAULT_BASELINE_PREFIX = "txtsync"
DEFAULT_AUTO_BASELINE_NAME = "default"
LOSSLESS_ENCODING = "utf-8"
LOSSLESS_ERRORS = "surrogateescape"

HARD_EXCLUDED_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "venv",
    ".venv",
    "env",
    "ENV",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".next",
    ".nuxt",
    ".svelte-kit",
    "dist",
    "build",
    "coverage",
    ".coverage",
    ".idea",
    ".vscode",
    ".cache",
    ".turbo",
    ".parcel-cache",
    ".gradle",
    "target",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def die(message: str, code: int = 2) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def run(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        env=full_env,
        text=True,
        capture_output=capture_output,
        check=check,
    )


def run_binary(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        env=full_env,
        text=False,
        capture_output=capture_output,
        check=check,
    )


def prompt_directory(title: str) -> Path:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError(f"GUI prompt unavailable: {exc}") from exc

    root = tk.Tk()
    root.withdraw()
    selected = filedialog.askdirectory(title=title, mustexist=True)
    root.destroy()
    if not selected:
        raise SystemExit("Cancelled.")
    return Path(selected).resolve()


def prompt_save_file(
    title: str,
    default_name: str,
    *,
    defaultextension: str = ".txt",
    filetypes: list[tuple[str, str]] | None = None,
) -> Path:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError(f"GUI prompt unavailable: {exc}") from exc

    root = tk.Tk()
    root.withdraw()
    selected = filedialog.asksaveasfilename(
        title=title,
        initialfile=default_name,
        defaultextension=defaultextension,
        filetypes=filetypes or [("Text files", "*.txt"), ("All files", "*.*")],
    )
    root.destroy()
    if not selected:
        raise SystemExit("Cancelled.")
    return Path(selected).resolve()


def prompt_open_file(title: str) -> Path:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError(f"GUI prompt unavailable: {exc}") from exc

    root = tk.Tk()
    root.withdraw()
    selected = filedialog.askopenfilename(
        title=title,
        filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
    )
    root.destroy()
    if not selected:
        raise SystemExit("Cancelled.")
    return Path(selected).resolve()


def read_text_lossless(path: Path) -> str:
    with path.open("r", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        return fh.read()


def write_text_lossless(path: Path, text: str) -> None:
    with path.open("w", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        fh.write(text)


def parse_range(value: str) -> tuple[int, int]:
    left, sep, right = value.partition("-")
    if not sep:
        raise ValueError(f"Bad range: {value}")
    return int(left), int(right)


@dataclass(frozen=True)
class IgnoreRule:
    base_dir: Path
    pattern: str
    negated: bool
    directory_only: bool
    anchored: bool
    has_slash: bool
    order: int


class FallbackGitignoreMatcher:
    def __init__(self, source_root: Path) -> None:
        self.source_root = source_root.resolve()
        self.rules: list[IgnoreRule] = []
        self._load_gitignore_files()

    def _load_gitignore_files(self) -> None:
        order = 0
        stack = [self.source_root]

        while stack:
            current = stack.pop()
            try:
                entries = list(current.iterdir())
            except OSError:
                continue

            for entry in entries:
                if entry.is_dir() and not entry.is_symlink():
                    if entry.name in HARD_EXCLUDED_NAMES:
                        continue
                    stack.append(entry)

            gi = current / ".gitignore"
            if not gi.is_file():
                continue

            try:
                lines = gi.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue

            for raw in lines:
                line = raw.rstrip("\n")
                if not line or line.lstrip().startswith("#"):
                    continue
                if line.startswith(r"\#") or line.startswith(r"\!"):
                    line = line[1:]
                negated = line.startswith("!")
                if negated:
                    line = line[1:]
                if not line:
                    continue
                directory_only = line.endswith("/")
                if directory_only:
                    line = line[:-1]
                anchored = line.startswith("/")
                if anchored:
                    line = line[1:]
                if not line:
                    continue
                self.rules.append(
                    IgnoreRule(
                        base_dir=current,
                        pattern=line,
                        negated=negated,
                        directory_only=directory_only,
                        anchored=anchored,
                        has_slash="/" in line,
                        order=order,
                    )
                )
                order += 1

        self.rules.sort(key=lambda r: (len(r.base_dir.parts), r.order))

    def is_ignored(self, path: Path) -> bool:
        ignored = False
        is_dir = path.is_dir() and not path.is_symlink()

        for rule in self.rules:
            try:
                rel = path.resolve().relative_to(rule.base_dir.resolve()).as_posix()
            except ValueError:
                continue
            if rel == ".":
                continue
            if self._matches(rule, rel, is_dir):
                ignored = not rule.negated
        return ignored

    @staticmethod
    def _matches(rule: IgnoreRule, rel_posix: str, is_dir: bool) -> bool:
        if rule.directory_only and not is_dir:
            return False

        candidate = PurePosixPath(rel_posix)

        if rule.anchored:
            return candidate.match(rule.pattern) or rel_posix == rule.pattern

        if rule.has_slash:
            return candidate.match(rule.pattern) or rel_posix == rule.pattern

        return (
            candidate.match(rule.pattern)
            or candidate.match(f"**/{rule.pattern}")
            or candidate.name == rule.pattern
        )


class IgnoreMatcher:
    def __init__(self, source_root: Path, extra_excluded_roots: Iterable[Path] = ()) -> None:
        self.source_root = source_root.resolve()
        self.extra_excluded_roots = tuple(p.resolve() for p in extra_excluded_roots)
        self.git_root = self._find_git_root(self.source_root)
        self.fallback = None if self.git_root else FallbackGitignoreMatcher(self.source_root)

    @staticmethod
    def _find_git_root(start: Path) -> Path | None:
        try:
            cp = run(["git", "-C", str(start), "rev-parse", "--show-toplevel"])
            return Path(cp.stdout.strip()).resolve()
        except Exception:
            return None

    def is_excluded(self, path: Path) -> bool:
        path = path.resolve()

        if any(ex == path or ex in path.parents for ex in self.extra_excluded_roots):
            return True

        if any(part in HARD_EXCLUDED_NAMES for part in path.parts):
            return True

        if self.git_root is not None:
            try:
                rel = path.relative_to(self.git_root).as_posix()
            except ValueError:
                return False
            return self._git_check_ignore(rel)

        return self.fallback.is_ignored(path)

    @lru_cache(maxsize=200_000)
    def _git_check_ignore(self, rel_to_repo: str) -> bool:
        try:
            cp = subprocess.run(
                ["git", "-C", str(self.git_root), "check-ignore", "-q", "--no-index", rel_to_repo],
                text=True,
                capture_output=True,
            )
            return cp.returncode == 0
        except FileNotFoundError:
            return False


@dataclass
class RepoInventory:
    root: Path
    dirs: list[Path]
    files: list[Path]


def collect_inventory(root: Path, ignore: IgnoreMatcher) -> RepoInventory:
    root = root.resolve()
    dirs: list[Path] = []
    files: list[Path] = []
    stack = [root]

    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            continue

        child_dirs: list[Path] = []
        for entry in entries:
            if ignore.is_excluded(entry):
                continue
            if entry.is_symlink():
                files.append(entry)
            elif entry.is_dir():
                dirs.append(entry)
                child_dirs.append(entry)
            elif entry.is_file():
                files.append(entry)
        stack.extend(reversed(child_dirs))

    dirs.sort(key=lambda p: p.relative_to(root).as_posix())
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    return RepoInventory(root=root, dirs=dirs, files=files)


def relpath(root: Path, path: Path) -> str:
    rp = path.resolve().relative_to(root.resolve()).as_posix()
    return "." if rp == "." else rp


def read_file_lossless(path: Path) -> list[str]:
    if path.is_symlink():
        try:
            target = os.readlink(path)
        except OSError as exc:
            target = f"<unreadable symlink: {exc}>"
        return [f"[symlink] {target}\n"]

    return read_text_lossless(path).splitlines(keepends=True)


@dataclass
class DiffHunk:
    start: int
    end: int
    removed: list[str]
    added: list[str]


def make_hunks(old_lines: list[str], new_lines: list[str]) -> list[DiffHunk]:
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    hunks: list[DiffHunk] = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            start = i1 + 1
            end = i1
        else:
            start = i1 + 1
            end = i2
        hunks.append(
            DiffHunk(
                start=start,
                end=end,
                removed=old_lines[i1:i2],
                added=new_lines[j1:j2],
            )
        )
    return hunks


def format_tree_lines(inv: RepoInventory) -> list[str]:
    lines = ["[D] ./\n"]
    for d in inv.dirs:
        lines.append(f"[D] {relpath(inv.root, d)}/\n")
    for f in inv.files:
        suffix = " [symlink]" if f.is_symlink() else ""
        lines.append(f"[F] {relpath(inv.root, f)}{suffix}\n")
    return lines


@dataclass
class ZipDiffSelection:
    dir_entries: list[str]
    file_entries: list[tuple[str, Path]]
    removed_files: list[str]
    removed_dirs: list[str]


def directory_archive_name(rel_dir: str) -> str:
    return rel_dir.rstrip("/") + "/"


def parent_dir_entries(rel_file: str, current_dirs: set[str]) -> set[str]:
    result: set[str] = set()
    parts = rel_file.split("/")
    for i in range(1, len(parts)):
        candidate = "/".join(parts[:i]) + "/"
        if candidate in current_dirs:
            result.add(candidate)
    return result


def base_dir_listing(base_files: set[str]) -> set[str]:
    base_dirs: set[str] = set()
    for file_path in base_files:
        parts = file_path.split("/")
        for i in range(1, len(parts)):
            base_dirs.add("/".join(parts[:i]) + "/")
    return base_dirs


def write_zip_archive(
    output_file: Path,
    *,
    dir_entries: Iterable[str],
    file_entries: Iterable[tuple[str, Path]],
) -> tuple[int, int]:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    written_dirs = 0
    written_files = 0

    with zipfile.ZipFile(output_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        seen_dirs: set[str] = set()
        for rel_dir in sorted(dir_entries):
            archive_name = directory_archive_name(rel_dir)
            if archive_name in seen_dirs:
                continue
            info = zipfile.ZipInfo(archive_name)
            info.external_attr = (0o40755 << 16) | 0x10
            info.compress_type = zipfile.ZIP_STORED
            zf.writestr(info, b"")
            seen_dirs.add(archive_name)
            written_dirs += 1

        for rel_file, file_path in file_entries:
            zf.write(file_path, arcname=rel_file)
            written_files += 1

    return written_dirs, written_files


def export_snapshot_zip(
    repo_root: Path,
    output_file: Path,
    inventory: RepoInventory,
) -> tuple[int, int]:
    dir_entries = [relpath(repo_root, d) for d in inventory.dirs]
    file_entries = [(relpath(repo_root, f), f) for f in inventory.files]
    return write_zip_archive(output_file, dir_entries=dir_entries, file_entries=file_entries)


def load_commit_tree_listing(repo_root: Path, refname: str) -> dict[str, str]:
    try:
        cp = run(["git", "-C", str(repo_root), "ls-tree", "-r", refname])
    except subprocess.CalledProcessError:
        return {}

    result: dict[str, str] = {}
    for line in cp.stdout.splitlines():
        head, _, path = line.partition("\t")
        if not head or not path:
            continue
        parts = head.split()
        if len(parts) >= 3:
            result[path] = parts[2]
    return result


def git_show_lines(repo_root: Path, refname: str, rel_file: str) -> list[str]:
    cp = run_binary(["git", "-C", str(repo_root), "show", f"{refname}:{rel_file}"])
    return cp.stdout.decode(LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS).splitlines(keepends=True)


def tree_changes_against_baseline(current: RepoInventory, repo_root: Path, baseline_ref: str) -> list[str]:
    current_files = {relpath(current.root, p) for p in current.files}
    current_dirs = {relpath(current.root, p) + "/" for p in current.dirs}

    base_files = set(load_commit_tree_listing(repo_root, baseline_ref).keys())
    base_dirs: set[str] = set()
    for file_path in base_files:
        parts = file_path.split("/")
        for i in range(1, len(parts)):
            base_dirs.add("/".join(parts[:i]) + "/")

    lines: list[str] = []
    for d in sorted(base_dirs - current_dirs):
        lines.append(f"[REMOVED DIR] {d}\n")
    for d in sorted(current_dirs - base_dirs):
        lines.append(f"[ADDED DIR] {d}\n")
    for f in sorted(base_files - current_files):
        lines.append(f"[REMOVED FILE] {f}\n")
    for f in sorted(current_files - base_files):
        lines.append(f"[ADDED FILE] {f}\n")

    shared = sorted(current_files & base_files)
    for f in shared:
        old_lines = git_show_lines(repo_root, baseline_ref, f)
        new_lines = read_file_lossless(current.root / f)
        if old_lines != new_lines:
            lines.append(f"[CHANGED FILE] {f}\n")
    return lines


def write_line_block(fh, lines: list[str]) -> None:
    fh.write(f"LINES: {len(lines)}\n")
    for line in lines:
        fh.write(line)


def write_bundle_header(
    fh,
    *,
    kind: str,
    repo_root: Path,
    baseline: str | None,
    tree_included: bool,
) -> None:
    fh.write(f"{APP_NAME.upper()} BUNDLE v{BUNDLE_VERSION}\n")
    fh.write(f"KIND: {kind}\n")
    fh.write(f"GENERATED_AT: {utc_now_iso()}\n")
    fh.write(f"ROOT_NAME: {repo_root.name}\n")
    fh.write(f"BASELINE: {baseline or 'none'}\n")
    fh.write(f"TREE_INCLUDED: {'yes' if tree_included else 'no'}\n")
    fh.write("END_HEADER\n")


def write_section(fh, name: str, lines: list[str]) -> None:
    fh.write(f"SECTION: {name}\n")
    write_line_block(fh, lines)
    fh.write("END_SECTION\n")


def export_snapshot_bundle(
    repo_root: Path,
    output_file: Path,
    inventory: RepoInventory,
    *,
    include_tree: bool,
    baseline_ref: str | None,
) -> None:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        write_bundle_header(
            fh,
            kind="snapshot",
            repo_root=repo_root,
            baseline=baseline_ref,
            tree_included=include_tree,
        )

        if include_tree:
            write_section(fh, "TREE_CURRENT", format_tree_lines(inventory))

        for file_path in inventory.files:
            rp = relpath(repo_root, file_path)
            fh.write(f"FILE: {rp}\n")
            fh.write("ACTION: full\n")
            lines = read_file_lossless(file_path)
            write_line_block(fh, lines)
            fh.write("END_FILE\n")


def export_tree_bundle(
    repo_root: Path,
    output_file: Path,
    inventory: RepoInventory,
    *,
    baseline_ref: str | None,
) -> None:
    if baseline_ref and not IgnoreMatcher._find_git_root(repo_root):
        die("Baseline tree comparison requires a Git repo.")

    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        write_bundle_header(
            fh,
            kind="tree",
            repo_root=repo_root,
            baseline=baseline_ref,
            tree_included=True,
        )
        write_section(fh, "TREE_CURRENT", format_tree_lines(inventory))
        if baseline_ref:
            changes = tree_changes_against_baseline(inventory, repo_root, baseline_ref)
            write_section(fh, "TREE_CHANGES", changes)


def export_diff_bundle(
    repo_root: Path,
    output_file: Path,
    inventory: RepoInventory,
    *,
    baseline_ref: str,
    include_tree: bool,
) -> None:
    repo_git_root = IgnoreMatcher._find_git_root(repo_root)
    if not repo_git_root:
        die("Diff export requires a Git repo.")
    if repo_git_root != repo_root.resolve():
        die("Diff export expects --repo to point at the Git repo root.")

    current_files = {relpath(repo_root, p): p for p in inventory.files}
    base_files = load_commit_tree_listing(repo_root, baseline_ref)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        write_bundle_header(
            fh,
            kind="diff",
            repo_root=repo_root,
            baseline=baseline_ref,
            tree_included=include_tree,
        )

        if include_tree:
            write_section(fh, "TREE_CURRENT", format_tree_lines(inventory))
            write_section(fh, "TREE_CHANGES", tree_changes_against_baseline(inventory, repo_root, baseline_ref))

        for removed_file in sorted(set(base_files) - set(current_files)):
            fh.write(f"FILE: {removed_file}\n")
            fh.write("ACTION: remove\n")
            fh.write("END_FILE\n")

        for added_file in sorted(set(current_files) - set(base_files)):
            fh.write(f"FILE: {added_file}\n")
            fh.write("ACTION: full\n")
            lines = read_file_lossless(current_files[added_file])
            write_line_block(fh, lines)
            fh.write("END_FILE\n")

        for shared_file in sorted(set(current_files) & set(base_files)):
            old_lines = git_show_lines(repo_root, baseline_ref, shared_file)
            new_lines = read_file_lossless(current_files[shared_file])
            if old_lines == new_lines:
                continue
            hunks = make_hunks(old_lines, new_lines)
            fh.write(f"FILE: {shared_file}\n")
            fh.write("ACTION: diff\n")
            fh.write(f"HUNKS: {len(hunks)}\n")
            for hunk in hunks:
                fh.write(f"RANGE: {hunk.start}-{hunk.end}\n")
                fh.write("-\n")
                fh.write(f"REMOVED_LINES: {len(hunk.removed)}\n")
                for line in hunk.removed:
                    fh.write(line)
                fh.write("+\n")
                fh.write(f"ADDED_LINES: {len(hunk.added)}\n")
                for line in hunk.added:
                    fh.write(line)
            fh.write("END_FILE\n")


def select_diff_zip_entries(repo_root: Path, inventory: RepoInventory, baseline_ref: str) -> ZipDiffSelection:
    repo_git_root = IgnoreMatcher._find_git_root(repo_root)
    if not repo_git_root:
        die("Diff ZIP export requires a Git repo.")
    if repo_git_root != repo_root.resolve():
        die("Diff ZIP export expects --repo to point at the Git repo root.")

    current_files = {relpath(repo_root, p): p for p in inventory.files}
    current_dirs = {relpath(repo_root, p) + "/" for p in inventory.dirs}
    base_files = set(load_commit_tree_listing(repo_root, baseline_ref).keys())
    base_dirs = base_dir_listing(base_files)

    file_entries: list[tuple[str, Path]] = []
    for added_file in sorted(set(current_files) - base_files):
        file_entries.append((added_file, current_files[added_file]))

    for shared_file in sorted(set(current_files) & base_files):
        old_lines = git_show_lines(repo_root, baseline_ref, shared_file)
        new_lines = read_file_lossless(current_files[shared_file])
        if old_lines != new_lines:
            file_entries.append((shared_file, current_files[shared_file]))

    dir_entries = set(current_dirs - base_dirs)
    for rel_file, _ in file_entries:
        dir_entries.update(parent_dir_entries(rel_file, current_dirs))

    return ZipDiffSelection(
        dir_entries=sorted(dir_entries),
        file_entries=file_entries,
        removed_files=sorted(base_files - set(current_files)),
        removed_dirs=sorted(base_dirs - current_dirs),
    )


def export_diff_zip(
    repo_root: Path,
    output_file: Path,
    inventory: RepoInventory,
    *,
    baseline_ref: str,
) -> ZipDiffSelection:
    selection = select_diff_zip_entries(repo_root, inventory, baseline_ref)
    write_zip_archive(
        output_file,
        dir_entries=selection.dir_entries,
        file_entries=selection.file_entries,
    )
    return selection


def git_ref_exists(repo_root: Path, refname: str) -> bool:
    cp = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", refname],
        text=True,
        capture_output=True,
    )
    return cp.returncode == 0


def normalize_baseline_ref(name: str) -> str:
    if name.startswith("refs/heads/"):
        return name[len("refs/heads/"):]
    if "/" in name:
        return name
    return f"{DEFAULT_BASELINE_PREFIX}/{name}"


def default_baseline_ref(repo_root: Path) -> str:
    return load_default_baseline(repo_root) or normalize_baseline_ref(DEFAULT_AUTO_BASELINE_NAME)


def resolve_export_baseline_ref(repo_root: Path, provided: str | None) -> str:
    if provided:
        return normalize_baseline_ref(provided)
    return default_baseline_ref(repo_root)


def store_default_baseline(repo_root: Path, refname: str) -> None:
    run(["git", "-C", str(repo_root), "config", f"{APP_NAME}.defaultBaseline", refname])


def load_default_baseline(repo_root: Path) -> str | None:
    cp = subprocess.run(
        ["git", "-C", str(repo_root), "config", "--get", f"{APP_NAME}.defaultBaseline"],
        text=True,
        capture_output=True,
    )
    if cp.returncode != 0:
        return None
    value = cp.stdout.strip()
    return value or None


def maybe_update_baseline_after_export(
    repo_root: Path,
    inventory: RepoInventory,
    baseline_ref: str | None,
    *,
    auto_update: bool,
    set_default: bool,
) -> str | None:
    if baseline_ref is None:
        return None

    commit_hash = None
    if auto_update:
        commit_hash = update_baseline_branch(repo_root, inventory, baseline_ref)
    if set_default:
        store_default_baseline(repo_root, baseline_ref)
    return commit_hash


def create_git_snapshot_commit(repo_root: Path, inventory: RepoInventory, message: str) -> str:
    repo_root = repo_root.resolve()
    temp_dir = Path(tempfile.gettempdir())
    index_path = temp_dir / f"txtsync-index-{os.getpid()}-{next(tempfile._get_candidate_names())}"
    try:
        index_path.unlink(missing_ok=True)
    except Exception:
        pass
    env = {"GIT_INDEX_FILE": str(index_path)}
    try:
        for file_path in inventory.files:
            rp = relpath(repo_root, file_path)
            if file_path.is_symlink():
                target = os.readlink(file_path)
                proc = subprocess.run(
                    ["git", "-C", str(repo_root), "hash-object", "-w", "--stdin"],
                    input=target,
                    text=True,
                    capture_output=True,
                    check=True,
                    env={**os.environ, **env},
                )
                blob_hash = proc.stdout.strip()
                mode = "120000"
            else:
                cp = run(
                    ["git", "-C", str(repo_root), "hash-object", "-w", "--path", rp, str(file_path)],
                    env=env,
                )
                blob_hash = cp.stdout.strip()
                mode = "100755" if os.access(file_path, os.X_OK) else "100644"
            run(
                ["git", "-C", str(repo_root), "update-index", "--add", "--cacheinfo", f"{mode},{blob_hash},{rp}"],
                env=env,
            )

        tree_hash = run(["git", "-C", str(repo_root), "write-tree"], env=env).stdout.strip()

        parents: list[str] = []
        head_cp = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", "HEAD"],
            text=True,
            capture_output=True,
        )
        if head_cp.returncode == 0:
            parents = ["-p", head_cp.stdout.strip()]

        commit_proc = subprocess.run(
            ["git", "-C", str(repo_root), "commit-tree", tree_hash, *parents, "-m", message],
            text=True,
            capture_output=True,
            check=True,
            env={**os.environ, **env},
        )
        return commit_proc.stdout.strip()
    finally:
        try:
            index_path.unlink(missing_ok=True)
        except Exception:
            pass


def update_baseline_branch(repo_root: Path, inventory: RepoInventory, baseline_ref: str) -> str:
    message = f"{APP_NAME} baseline snapshot {baseline_ref} {utc_now_iso()}"
    commit_hash = create_git_snapshot_commit(repo_root, inventory, message)
    full_ref = baseline_ref if baseline_ref.startswith("refs/") else f"refs/heads/{baseline_ref}"
    run(["git", "-C", str(repo_root), "update-ref", full_ref, commit_hash])
    return commit_hash


@dataclass
class ParsedSection:
    name: str
    lines: list[str]


@dataclass
class ParsedFileEntry:
    path: str
    action: str
    lines: list[str] | None = None
    hunks: list[DiffHunk] | None = None


@dataclass
class ParsedBundle:
    kind: str
    baseline: str | None
    tree_included: bool
    sections: dict[str, ParsedSection]
    files: list[ParsedFileEntry]


def _read_counted_lines(iterator, count: int) -> list[str]:
    lines: list[str] = []
    for _ in range(count):
        try:
            lines.append(next(iterator))
        except StopIteration as exc:
            raise ValueError("Unexpected end of bundle.") from exc
    return lines


def parse_bundle(bundle_file: Path) -> ParsedBundle:
    raw_lines = read_text_lossless(bundle_file).splitlines(keepends=True)
    it = iter(raw_lines)

    first = next(it, None)
    if first != f"{APP_NAME.upper()} BUNDLE v{BUNDLE_VERSION}\n":
        raise ValueError("Not a supported bundle.")

    header: dict[str, str] = {}
    for line in it:
        if line == "END_HEADER\n":
            break
        key, _, value = line.partition(":")
        if not _:
            raise ValueError(f"Bad header line: {line!r}")
        header[key.strip()] = value.strip()
    else:
        raise ValueError("Missing END_HEADER.")

    sections: dict[str, ParsedSection] = {}
    files: list[ParsedFileEntry] = []

    while True:
        line = next(it, None)
        if line is None:
            break
        if line.startswith("SECTION: "):
            name = line.split(": ", 1)[1].strip()
            count_line = next(it)
            if not count_line.startswith("LINES: "):
                raise ValueError("Missing LINES for section.")
            count = int(count_line.split(": ", 1)[1].strip())
            data = _read_counted_lines(it, count)
            end_line = next(it)
            if end_line != "END_SECTION\n":
                raise ValueError("Missing END_SECTION.")
            sections[name] = ParsedSection(name=name, lines=data)
            continue

        if line.startswith("FILE: "):
            path = line.split(": ", 1)[1].strip()
            action_line = next(it)
            if not action_line.startswith("ACTION: "):
                raise ValueError("Missing ACTION.")
            action = action_line.split(": ", 1)[1].strip()

            if action == "remove":
                end_line = next(it)
                if end_line != "END_FILE\n":
                    raise ValueError("Missing END_FILE.")
                files.append(ParsedFileEntry(path=path, action=action))
                continue

            if action == "full":
                count_line = next(it)
                if not count_line.startswith("LINES: "):
                    raise ValueError("Missing LINES.")
                count = int(count_line.split(": ", 1)[1].strip())
                data = _read_counted_lines(it, count)
                end_line = next(it)
                if end_line != "END_FILE\n":
                    raise ValueError("Missing END_FILE.")
                files.append(ParsedFileEntry(path=path, action=action, lines=data))
                continue

            if action == "diff":
                hunk_line = next(it)
                if not hunk_line.startswith("HUNKS: "):
                    raise ValueError("Missing HUNKS.")
                hcount = int(hunk_line.split(": ", 1)[1].strip())
                hunks: list[DiffHunk] = []
                for _ in range(hcount):
                    range_line = next(it)
                    if not range_line.startswith("RANGE: "):
                        raise ValueError("Missing RANGE.")
                    start, end = parse_range(range_line.split(": ", 1)[1].strip())
                    minus_line = next(it)
                    if minus_line != "-\n":
                        raise ValueError("Missing - marker.")
                    removed_count_line = next(it)
                    if not removed_count_line.startswith("REMOVED_LINES: "):
                        raise ValueError("Missing REMOVED_LINES.")
                    removed_count = int(removed_count_line.split(": ", 1)[1].strip())
                    removed = _read_counted_lines(it, removed_count)
                    plus_line = next(it)
                    if plus_line != "+\n":
                        raise ValueError("Missing + marker.")
                    added_count_line = next(it)
                    if not added_count_line.startswith("ADDED_LINES: "):
                        raise ValueError("Missing ADDED_LINES.")
                    added_count = int(added_count_line.split(": ", 1)[1].strip())
                    added = _read_counted_lines(it, added_count)
                    hunks.append(DiffHunk(start=start, end=end, removed=removed, added=added))
                end_line = next(it)
                if end_line != "END_FILE\n":
                    raise ValueError("Missing END_FILE.")
                files.append(ParsedFileEntry(path=path, action=action, hunks=hunks))
                continue

            raise ValueError(f"Unknown action: {action}")

        raise ValueError(f"Unexpected bundle line: {line!r}")

    baseline = header.get("BASELINE")
    if baseline == "none":
        baseline = None
    return ParsedBundle(
        kind=header["KIND"],
        baseline=baseline,
        tree_included=header.get("TREE_INCLUDED", "no").lower() == "yes",
        sections=sections,
        files=files,
    )


@dataclass
class ApplyFailure:
    file_path: str
    detail: str
    exc_type: str | None = None
    hunk: DiffHunk | None = None
    actual_slice: list[str] | None = None


@dataclass
class ApplyReport:
    applied_files: list[str]
    removed_files: list[str]
    created_dirs: list[str]
    failures: list[ApplyFailure]


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def apply_hunks_to_lines(existing: list[str], hunks: list[DiffHunk], file_path: str) -> tuple[list[str], list[ApplyFailure]]:
    result = existing[:]
    failures: list[ApplyFailure] = []

    for hunk in reversed(hunks):
        start, end = hunk.start, hunk.end
        if start <= end:
            sidx = start - 1
            eidx = end
        else:
            sidx = start - 1
            eidx = start - 1

        actual = result[sidx:eidx]
        if actual != hunk.removed:
            failures.append(
                ApplyFailure(
                    file_path=file_path,
                    detail=f"Expected exact old text at lines {start}-{end}, but target file did not match.",
                    hunk=hunk,
                    actual_slice=actual,
                )
            )
            continue

        result[sidx:eidx] = hunk.added

    return result, failures


def write_apply_failure_log(log_path: Path, report: ApplyReport) -> None:
    with log_path.open("w", encoding=LOSSLESS_ENCODING, errors=LOSSLESS_ERRORS, newline="") as fh:
        fh.write("txtsync apply failure log\n")
        fh.write(f"generated_at: {utc_now_iso()}\n\n")

        for failure in report.failures:
            fh.write(f"FILE: {failure.file_path}\n")
            fh.write(f"DETAIL: {failure.detail}\n")
            if failure.exc_type:
                fh.write(f"EXCEPTION: {failure.exc_type}\n")
            if failure.hunk:
                fh.write(f"RANGE: {failure.hunk.start}-{failure.hunk.end}\n")
                fh.write("-\n")
                for line in failure.hunk.removed:
                    fh.write(line)
                fh.write("+\n")
                for line in failure.hunk.added:
                    fh.write(line)
                fh.write("\n")
            if failure.actual_slice is not None:
                fh.write("ACTUAL_TARGET_SLICE\n")
                for line in failure.actual_slice:
                    fh.write(line)
                fh.write("\n")
            fh.write("-" * 72 + "\n\n")


def bundle_has_tree(bundle: ParsedBundle) -> bool:
    return "TREE_CURRENT" in bundle.sections


def bundle_is_diff(bundle: ParsedBundle) -> bool:
    return bundle.kind == "diff"


def bundle_is_full_export(bundle: ParsedBundle) -> bool:
    return bundle.kind == "snapshot" and all(entry.action == "full" for entry in bundle.files)


def normalize_bundle_relpath(raw_path: str) -> PurePosixPath:
    if not raw_path:
        raise ValueError("Bundle entry path is empty.")

    posix_candidate = PurePosixPath(raw_path.replace("\\", "/"))
    windows_candidate = PureWindowsPath(raw_path)
    if posix_candidate.is_absolute() or windows_candidate.is_absolute() or windows_candidate.drive:
        raise ValueError("Bundle entry path must be relative to the destination root.")

    parts = posix_candidate.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Bundle entry path must stay within the destination root.")

    return posix_candidate


def resolve_bundle_target(destination_root: Path, raw_path: str) -> Path:
    rel_path = normalize_bundle_relpath(raw_path)
    target = (destination_root / Path(*rel_path.parts)).resolve()
    try:
        target.relative_to(destination_root)
    except ValueError as exc:
        raise ValueError("Bundle entry path escapes the destination root.") from exc
    return target


def destination_has_relevant_content(destination_root: Path) -> bool:
    if not destination_root.exists() or not destination_root.is_dir():
        return False

    stack = [destination_root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name in HARD_EXCLUDED_NAMES:
                continue
            if entry.is_dir() and not entry.is_symlink():
                stack.append(entry)
                continue
            return True
    return False


def finalize_apply_report(destination_root: Path, report: ApplyReport) -> ApplyReport:
    if report.failures:
        log_path = destination_root / "txtsync_apply_errors.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        write_apply_failure_log(log_path, report)
    return report


def plan_bundle_targets(
    bundle: ParsedBundle,
    destination_root: Path,
) -> tuple[list[tuple[str, Path]], list[tuple[ParsedFileEntry, Path]], list[ApplyFailure]]:
    directory_targets: list[tuple[str, Path]] = []
    file_targets: list[tuple[ParsedFileEntry, Path]] = []
    failures: list[ApplyFailure] = []

    if bundle_has_tree(bundle):
        for line in bundle.sections["TREE_CURRENT"].lines:
            if not line.startswith("[D] "):
                continue
            rel = line[4:].strip()
            if rel == "./":
                continue
            try:
                directory_targets.append((rel, resolve_bundle_target(destination_root, rel[:-1])))
            except ValueError as exc:
                failures.append(ApplyFailure(file_path=rel, detail=str(exc)))

    for entry in bundle.files:
        try:
            file_targets.append((entry, resolve_bundle_target(destination_root, entry.path)))
        except ValueError as exc:
            failures.append(ApplyFailure(file_path=entry.path, detail=str(exc)))

    return directory_targets, file_targets, failures


def preflight_diff_apply(
    bundle: ParsedBundle,
    destination_root: Path,
    file_targets: list[tuple[ParsedFileEntry, Path]],
) -> list[ApplyFailure]:
    if not destination_has_relevant_content(destination_root):
        return [
            ApplyFailure(
                file_path=".",
                detail=(
                    "Diff bundles require an already populated destination matching the prior "
                    "exported baseline state."
                ),
            )
        ]

    failures: list[ApplyFailure] = []
    for entry, target in file_targets:
        if entry.action not in {"diff", "remove"}:
            continue
        if not (target.exists() or target.is_symlink()):
            failures.append(
                ApplyFailure(
                    file_path=entry.path,
                    detail=(
                        "Diff bundles require an already populated destination matching the prior "
                        "exported baseline state. Missing target path."
                    ),
                )
            )
            continue
        if target.is_dir():
            failures.append(
                ApplyFailure(
                    file_path=entry.path,
                    detail="Diff bundle expected a file target, but found a directory.",
                )
            )
    return failures


def unpack_bundle(bundle_file: Path, destination_root: Path) -> ApplyReport:
    bundle = parse_bundle(bundle_file)
    destination_root = destination_root.resolve()
    applied_files: list[str] = []
    removed_files: list[str] = []
    created_dirs: list[str] = []
    failures: list[ApplyFailure] = []

    if destination_root.exists() and not destination_root.is_dir():
        report = ApplyReport(
            applied_files=applied_files,
            removed_files=removed_files,
            created_dirs=created_dirs,
            failures=[
                ApplyFailure(
                    file_path=".",
                    detail="Destination root exists and is not a directory.",
                )
            ],
        )
        return finalize_apply_report(destination_root.parent, report)

    if bundle_is_full_export(bundle):
        destination_root.mkdir(parents=True, exist_ok=True)

    directory_targets, file_targets, target_failures = plan_bundle_targets(bundle, destination_root)
    failures.extend(target_failures)

    if not failures and bundle_is_diff(bundle):
        failures.extend(preflight_diff_apply(bundle, destination_root, file_targets))

    if failures:
        report = ApplyReport(
            applied_files=applied_files,
            removed_files=removed_files,
            created_dirs=created_dirs,
            failures=failures,
        )
        return finalize_apply_report(destination_root, report)

    for rel, target in directory_targets:
        try:
            target.mkdir(parents=True, exist_ok=True)
            created_dirs.append(rel)
        except Exception as exc:
            failures.append(
                ApplyFailure(
                    file_path=rel,
                    detail="Failed to create directory from tree section.",
                    exc_type=type(exc).__name__,
                )
            )

    for entry, target in file_targets:
        try:
            if entry.action == "remove":
                if target.exists() or target.is_symlink():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                removed_files.append(entry.path)
                continue

            if entry.action == "full":
                ensure_parent(target)
                write_text_lossless(target, "".join(entry.lines or []))
                applied_files.append(entry.path)
                continue

            if entry.action == "diff":
                existing = read_text_lossless(target).splitlines(keepends=True)
                updated, hunk_failures = apply_hunks_to_lines(existing, entry.hunks or [], entry.path)
                if hunk_failures:
                    failures.extend(hunk_failures)
                    continue
                write_text_lossless(target, "".join(updated))
                applied_files.append(entry.path)
                continue

            failures.append(
                ApplyFailure(
                    file_path=entry.path,
                    detail=f"Unknown entry action: {entry.action}",
                )
            )
        except Exception as exc:
            failures.append(
                ApplyFailure(
                    file_path=entry.path,
                    detail="Unhandled exception while applying bundle entry.",
                    exc_type=type(exc).__name__,
                )
            )

    report = ApplyReport(
        applied_files=applied_files,
        removed_files=removed_files,
        created_dirs=created_dirs,
        failures=failures,
    )
    return finalize_apply_report(destination_root, report)


def resolve_repo_path(args) -> Path:
    if getattr(args, "repo", None):
        return Path(args.repo).resolve()
    try:
        return prompt_directory("Select the source repository or directory")
    except RuntimeError as exc:
        die(f"Missing --repo and GUI prompt unavailable: {exc}")


def resolve_output_path(
    args,
    default_name: str,
    *,
    title: str = "Choose output text bundle",
    defaultextension: str = ".txt",
    filetypes: list[tuple[str, str]] | None = None,
) -> Path:
    if getattr(args, "out", None):
        return Path(args.out).resolve()
    try:
        return prompt_save_file(
            title,
            default_name,
            defaultextension=defaultextension,
            filetypes=filetypes,
        )
    except RuntimeError as exc:
        die(f"Missing --out and GUI prompt unavailable: {exc}")


def resolve_root_path(args) -> Path:
    if getattr(args, "root", None):
        return Path(args.root).resolve()
    try:
        return prompt_directory("Select the destination root directory")
    except RuntimeError as exc:
        die(f"Missing --root and GUI prompt unavailable: {exc}")


def resolve_bundle_path(args) -> Path:
    if getattr(args, "bundle", None):
        return Path(args.bundle).resolve()
    try:
        return prompt_open_file("Select the txtsync bundle file")
    except RuntimeError as exc:
        die(f"Missing --bundle and GUI prompt unavailable: {exc}")


def require_git_repo(repo_root: Path) -> None:
    git_root = IgnoreMatcher._find_git_root(repo_root)
    if not git_root:
        die("This command requires a Git repository.")
    if git_root != repo_root.resolve():
        die("--repo must point to the Git repo root for this command.")


def resolve_baseline(repo_root: Path, provided: str | None) -> str:
    ref = resolve_export_baseline_ref(repo_root, provided)
    if not git_ref_exists(repo_root, ref):
        die(f"Baseline ref does not exist: {ref}")
    return ref


def command_snapshot(args) -> int:
    repo_root = resolve_repo_path(args)
    output_path = resolve_output_path(args, f"{repo_root.name}_snapshot.txt")
    baseline_ref = None
    if not args.no_baseline_update or args.set_default or args.baseline:
        require_git_repo(repo_root)
        baseline_ref = resolve_export_baseline_ref(repo_root, args.baseline)

    ignore = IgnoreMatcher(repo_root, extra_excluded_roots=[output_path])
    inventory = collect_inventory(repo_root, ignore)

    export_snapshot_bundle(
        repo_root,
        output_path,
        inventory,
        include_tree=args.tree,
        baseline_ref=baseline_ref,
    )

    print(f"Snapshot bundle written to: {output_path}")
    commit_hash = maybe_update_baseline_after_export(
        repo_root,
        inventory,
        baseline_ref,
        auto_update=not args.no_baseline_update,
        set_default=args.set_default,
    )
    if commit_hash:
        print(f"Baseline updated: {baseline_ref}")
        print(f"Commit: {commit_hash}")
    elif args.set_default and baseline_ref:
        print(f"Default baseline set: {baseline_ref}")
    return 0


def command_tree(args) -> int:
    repo_root = resolve_repo_path(args)
    output_path = resolve_output_path(args, f"{repo_root.name}_tree.txt")
    compare_baseline_ref = None
    update_baseline_ref = None
    if args.baseline or not args.no_baseline_update or args.set_default:
        require_git_repo(repo_root)
        update_baseline_ref = resolve_export_baseline_ref(repo_root, args.baseline)
        if args.baseline:
            if git_ref_exists(repo_root, update_baseline_ref):
                compare_baseline_ref = update_baseline_ref
            elif args.no_baseline_update:
                die(f"Baseline ref does not exist: {update_baseline_ref}")

    ignore = IgnoreMatcher(repo_root, extra_excluded_roots=[output_path])
    inventory = collect_inventory(repo_root, ignore)

    export_tree_bundle(repo_root, output_path, inventory, baseline_ref=compare_baseline_ref)

    print(f"Tree bundle written to: {output_path}")
    commit_hash = maybe_update_baseline_after_export(
        repo_root,
        inventory,
        update_baseline_ref,
        auto_update=not args.no_baseline_update,
        set_default=args.set_default,
    )
    if commit_hash:
        print(f"Baseline updated: {update_baseline_ref}")
        print(f"Commit: {commit_hash}")
    elif args.set_default and update_baseline_ref:
        print(f"Default baseline set: {update_baseline_ref}")
    return 0


def command_baseline_set(args) -> int:
    repo_root = resolve_repo_path(args)
    require_git_repo(repo_root)
    ref = normalize_baseline_ref(args.name)
    ignore = IgnoreMatcher(repo_root)
    inventory = collect_inventory(repo_root, ignore)
    commit_hash = update_baseline_branch(repo_root, inventory, ref)
    if args.default:
        store_default_baseline(repo_root, ref)
    print(f"Baseline updated: {ref}")
    print(f"Commit: {commit_hash}")
    return 0


def command_baseline_show(args) -> int:
    repo_root = resolve_repo_path(args)
    require_git_repo(repo_root)
    ref = load_default_baseline(repo_root)
    print(ref or "")
    return 0


def command_diff(args) -> int:
    repo_root = resolve_repo_path(args)
    require_git_repo(repo_root)
    baseline_ref = resolve_export_baseline_ref(repo_root, args.baseline)
    output_path = resolve_output_path(args, f"{repo_root.name}_diff.txt")
    ignore = IgnoreMatcher(repo_root, extra_excluded_roots=[output_path])
    inventory = collect_inventory(repo_root, ignore)
    baseline_exists = git_ref_exists(repo_root, baseline_ref)

    if baseline_exists:
        export_diff_bundle(
            repo_root,
            output_path,
            inventory,
            baseline_ref=baseline_ref,
            include_tree=args.tree,
        )
        print(f"Diff bundle written to: {output_path}")
        print("Bundle kind: diff")
    else:
        if args.no_baseline_update:
            die(f"Baseline ref does not exist for diff export: {baseline_ref}")
        export_snapshot_bundle(
            repo_root,
            output_path,
            inventory,
            include_tree=args.tree,
            baseline_ref=baseline_ref,
        )
        print(f"Snapshot bootstrap bundle written to: {output_path}")
        print("Bundle kind: snapshot")

    commit_hash = maybe_update_baseline_after_export(
        repo_root,
        inventory,
        baseline_ref,
        auto_update=not args.no_baseline_update,
        set_default=args.set_default,
    )
    if commit_hash:
        print(f"Baseline updated: {baseline_ref}")
        print(f"Commit: {commit_hash}")
    elif args.set_default:
        print(f"Default baseline set: {baseline_ref}")
    return 0


def command_snapshot_zip(args) -> int:
    repo_root = resolve_repo_path(args)
    output_path = resolve_output_path(
        args,
        f"{repo_root.name}_snapshot.zip",
        title="Choose output ZIP archive",
        defaultextension=".zip",
        filetypes=[("ZIP archives", "*.zip"), ("All files", "*.*")],
    )
    baseline_ref = None
    if not args.no_baseline_update or args.set_default or args.baseline:
        require_git_repo(repo_root)
        baseline_ref = resolve_export_baseline_ref(repo_root, args.baseline)

    ignore = IgnoreMatcher(repo_root, extra_excluded_roots=[output_path])
    inventory = collect_inventory(repo_root, ignore)
    written_dirs, written_files = export_snapshot_zip(repo_root, output_path, inventory)

    print(f"ZIP archive written to: {output_path}")
    print("Archive kind: snapshot-zip")
    print(f"Dirs archived: {written_dirs}")
    print(f"Files archived: {written_files}")

    commit_hash = maybe_update_baseline_after_export(
        repo_root,
        inventory,
        baseline_ref,
        auto_update=not args.no_baseline_update,
        set_default=args.set_default,
    )
    if commit_hash:
        print(f"Baseline updated: {baseline_ref}")
        print(f"Commit: {commit_hash}")
    elif args.set_default and baseline_ref:
        print(f"Default baseline set: {baseline_ref}")
    return 0


def command_diff_zip(args) -> int:
    repo_root = resolve_repo_path(args)
    require_git_repo(repo_root)
    baseline_ref = resolve_export_baseline_ref(repo_root, args.baseline)
    output_path = resolve_output_path(
        args,
        f"{repo_root.name}_diff.zip",
        title="Choose output ZIP archive",
        defaultextension=".zip",
        filetypes=[("ZIP archives", "*.zip"), ("All files", "*.*")],
    )
    ignore = IgnoreMatcher(repo_root, extra_excluded_roots=[output_path])
    inventory = collect_inventory(repo_root, ignore)
    baseline_exists = git_ref_exists(repo_root, baseline_ref)

    if baseline_exists:
        selection = export_diff_zip(repo_root, output_path, inventory, baseline_ref=baseline_ref)
        print(f"ZIP archive written to: {output_path}")
        print("Archive kind: diff-zip")
        print(f"Dirs archived: {len(selection.dir_entries)}")
        print(f"Files archived: {len(selection.file_entries)}")
        print(f"Removed files not included: {len(selection.removed_files)}")
        print(f"Removed dirs not included: {len(selection.removed_dirs)}")
    else:
        if args.no_baseline_update:
            die(f"Baseline ref does not exist for diff ZIP export: {baseline_ref}")
        written_dirs, written_files = export_snapshot_zip(repo_root, output_path, inventory)
        print(f"ZIP archive written to: {output_path}")
        print("Archive kind: snapshot-zip")
        print("Reason: baseline missing; wrote full snapshot ZIP")
        print(f"Dirs archived: {written_dirs}")
        print(f"Files archived: {written_files}")

    commit_hash = maybe_update_baseline_after_export(
        repo_root,
        inventory,
        baseline_ref,
        auto_update=not args.no_baseline_update,
        set_default=args.set_default,
    )
    if commit_hash:
        print(f"Baseline updated: {baseline_ref}")
        print(f"Commit: {commit_hash}")
    elif args.set_default:
        print(f"Default baseline set: {baseline_ref}")
    return 0


def command_unpack(args) -> int:
    bundle_file = resolve_bundle_path(args)
    root = resolve_root_path(args)
    report = unpack_bundle(bundle_file, root)
    print(f"Applied files: {len(report.applied_files)}")
    print(f"Removed files: {len(report.removed_files)}")
    print(f"Created dirs: {len(report.created_dirs)}")
    print(f"Failures: {len(report.failures)}")
    if report.failures:
        print(f"Failure log: {root / 'txtsync_apply_errors.log'}")
        return 1
    return 0


class TxtsyncSmokeTests(unittest.TestCase):
    def _init_repo(self, repo: Path) -> None:
        run(["git", "init"], cwd=repo)
        run(["git", "config", "user.name", "txtsync-test"], cwd=repo)
        run(["git", "config", "user.email", "txtsync@example.com"], cwd=repo)

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")

    def _write_bytes(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _run_cli(self, argv: list[str]) -> int:
        args = build_parser().parse_args(argv)
        with mock.patch("builtins.print"):
            return args.func(args)

    def test_snapshot_auto_baseline_and_full_unpack_into_empty_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            dst = td_path / "dest"
            repo.mkdir()
            dst.mkdir()

            self._init_repo(repo)
            self._write(repo / ".gitignore", "ignored_dir/\n*.log\nnode_modules/\n")
            self._write_bytes(repo / "src" / "app.py", b"def hi():\r\n    return 'one'\r\n")
            self._write_bytes(repo / "blob.bin", bytes([0x80, 0x81, 0xFF, 0x0D, 0x0A]))
            self._write(repo / "ignored_dir" / "skip.txt", "skip\n")
            self._write(repo / "node_modules" / "x.js", "skip\n")

            snapshot = repo / "snapshot.txt"
            self.assertEqual(
                self._run_cli(["snapshot", "--repo", str(repo), "--out", str(snapshot), "--tree"]),
                0,
            )
            self.assertTrue(git_ref_exists(repo, default_baseline_ref(repo)))

            unpack_report = unpack_bundle(snapshot, dst)
            self.assertFalse(unpack_report.failures)
            self.assertEqual((dst / "src" / "app.py").read_bytes(), (repo / "src" / "app.py").read_bytes())
            self.assertEqual((dst / "blob.bin").read_bytes(), (repo / "blob.bin").read_bytes())
            self.assertFalse((dst / "ignored_dir" / "skip.txt").exists())
            self.assertFalse((dst / "node_modules" / "x.js").exists())
            self.assertTrue((dst / "src").is_dir())

    def test_snapshot_zip_auto_baseline_and_structure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            repo.mkdir()

            self._init_repo(repo)
            self._write(repo / ".gitignore", "ignored_dir/\n*.log\nnode_modules/\n")
            self._write(repo / "src" / "app.py", "print('zip')\n")
            self._write(repo / "keep.txt", "keep\n")
            (repo / "emptydir").mkdir()
            self._write(repo / "ignored_dir" / "skip.txt", "skip\n")
            self._write(repo / "node_modules" / "x.js", "skip\n")
            self._write(repo / "debug.log", "skip\n")

            archive = repo / "snapshot.zip"
            self.assertEqual(
                self._run_cli(["snapshot-zip", "--repo", str(repo), "--out", str(archive)]),
                0,
            )
            self.assertTrue(git_ref_exists(repo, default_baseline_ref(repo)))

            with zipfile.ZipFile(archive) as zf:
                names = set(zf.namelist())
                self.assertIn("src/", names)
                self.assertIn("src/app.py", names)
                self.assertIn("emptydir/", names)
                self.assertIn("keep.txt", names)
                self.assertNotIn("ignored_dir/skip.txt", names)
                self.assertNotIn("node_modules/x.js", names)
                self.assertNotIn("debug.log", names)
                self.assertNotIn("snapshot.zip", names)
                self.assertEqual(zf.read("src/app.py"), b"print('zip')\n")

    def test_baseline_not_updated_if_export_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            bad_out = td_path / "occupied"
            repo.mkdir()
            bad_out.mkdir()

            self._init_repo(repo)
            self._write(repo / "a.txt", "one\n")

            args = build_parser().parse_args(
                ["snapshot", "--repo", str(repo), "--out", str(bad_out), "--baseline", "broken"]
            )
            with self.assertRaises(OSError):
                args.func(args)
            self.assertFalse(git_ref_exists(repo, normalize_baseline_ref("broken")))

    def test_diff_bundle_into_empty_directory_fails_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            empty_dst = td_path / "empty"
            snapshot = td_path / "snapshot.txt"
            diff_bundle = td_path / "diff.txt"
            repo.mkdir()
            empty_dst.mkdir()

            self._init_repo(repo)
            self._write(repo / "src" / "app.py", "def hi():\n    return 'one'\n")

            self.assertEqual(
                self._run_cli(["snapshot", "--repo", str(repo), "--out", str(snapshot), "--tree"]),
                0,
            )

            self._write(repo / "src" / "app.py", "def hi():\n    return 'two'\n")
            self.assertEqual(
                self._run_cli(["diff", "--repo", str(repo), "--out", str(diff_bundle), "--tree"]),
                0,
            )

            bundle = parse_bundle(diff_bundle)
            self.assertEqual(bundle.kind, "diff")

            report = unpack_bundle(diff_bundle, empty_dst)
            self.assertTrue(report.failures)
            self.assertIn("Diff bundles require an already populated destination", report.failures[0].detail)
            self.assertFalse(report.applied_files)
            self.assertTrue((empty_dst / "txtsync_apply_errors.log").exists())
            log_text = read_text_lossless(empty_dst / "txtsync_apply_errors.log")
            self.assertIn("Diff bundles require an already populated destination", log_text)

    def test_diff_command_bootstraps_snapshot_when_baseline_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            bundle_path = td_path / "bundle.txt"
            repo.mkdir()

            self._init_repo(repo)
            self._write(repo / "src" / "app.py", "print('bootstrap')\n")

            self.assertEqual(
                self._run_cli(["diff", "--repo", str(repo), "--out", str(bundle_path), "--tree"]),
                0,
            )
            self.assertEqual(parse_bundle(bundle_path).kind, "snapshot")
            self.assertTrue(git_ref_exists(repo, default_baseline_ref(repo)))

    def test_diff_zip_only_includes_changed_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            first_zip = td_path / "first.zip"
            diff_zip = td_path / "diff.zip"
            repo.mkdir()

            self._init_repo(repo)
            self._write(repo / ".gitignore", "ignored_dir/\n")
            self._write(repo / "src" / "app.py", "print('one')\n")
            self._write(repo / "keep.txt", "same\n")
            self._write(repo / "old.txt", "old\n")
            self._write(repo / "ignored_dir" / "skip.txt", "skip\n")

            self.assertEqual(
                self._run_cli(["snapshot-zip", "--repo", str(repo), "--out", str(first_zip)]),
                0,
            )

            self._write(repo / "src" / "app.py", "print('two')\n")
            self._write(repo / "newdir" / "child.txt", "child\n")
            (repo / "fresh-empty").mkdir()
            (repo / "old.txt").unlink()

            self.assertEqual(
                self._run_cli(["diff-zip", "--repo", str(repo), "--out", str(diff_zip)]),
                0,
            )

            with zipfile.ZipFile(diff_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("src/", names)
                self.assertIn("src/app.py", names)
                self.assertIn("newdir/", names)
                self.assertIn("newdir/child.txt", names)
                self.assertIn("fresh-empty/", names)
                self.assertNotIn("keep.txt", names)
                self.assertNotIn("old.txt", names)
                self.assertNotIn("ignored_dir/skip.txt", names)
                self.assertEqual(zf.read("src/app.py"), b"print('two')\n")

    def test_path_selection_helpers_and_cli_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = (td_path / "repo").resolve()
            out = (td_path / "bundle.txt").resolve()
            root = (td_path / "dest").resolve()
            bundle = (td_path / "incoming.txt").resolve()

            explicit_args = argparse.Namespace(repo=str(repo), out=str(out), root=str(root), bundle=str(bundle))
            with mock.patch(f"{__name__}.prompt_directory") as ask_dir, mock.patch(
                f"{__name__}.prompt_save_file"
            ) as ask_save, mock.patch(f"{__name__}.prompt_open_file") as ask_open:
                self.assertEqual(resolve_repo_path(explicit_args), repo)
                self.assertEqual(resolve_output_path(explicit_args, "x.txt"), out)
                self.assertEqual(resolve_root_path(explicit_args), root)
                self.assertEqual(resolve_bundle_path(explicit_args), bundle)
                ask_dir.assert_not_called()
                ask_save.assert_not_called()
                ask_open.assert_not_called()

            missing_args = argparse.Namespace(repo=None, out=None, root=None, bundle=None)
            with mock.patch(
                f"{__name__}.prompt_directory",
                side_effect=[repo, root],
            ) as ask_dir, mock.patch(
                f"{__name__}.prompt_save_file",
                return_value=out,
            ) as ask_save, mock.patch(
                f"{__name__}.prompt_open_file",
                return_value=bundle,
            ) as ask_open:
                self.assertEqual(resolve_repo_path(missing_args), repo)
                self.assertEqual(resolve_output_path(missing_args, "x.txt"), out)
                self.assertEqual(resolve_root_path(missing_args), root)
                self.assertEqual(resolve_bundle_path(missing_args), bundle)
                self.assertEqual(ask_dir.call_count, 2)
                ask_save.assert_called_once()
                ask_open.assert_called_once()

    def test_tree_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "repo"
            repo.mkdir()

            self._init_repo(repo)
            self._write(repo / "a.txt", "one\n")
            ignore = IgnoreMatcher(repo)
            inv = collect_inventory(repo, ignore)
            baseline_ref = normalize_baseline_ref("baseline")
            update_baseline_branch(repo, inv, baseline_ref)

            self._write(repo / "b.txt", "two\n")
            (repo / "a.txt").unlink()

            inv2 = collect_inventory(repo, ignore)
            changes = tree_changes_against_baseline(inv2, repo, baseline_ref)
            joined = "".join(changes)
            self.assertIn("[ADDED FILE] b.txt", joined)
            self.assertIn("[REMOVED FILE] a.txt", joined)


def command_selftest(args) -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TxtsyncSmokeTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Export repo snapshots/tree/diffs to text bundles or ZIP archives and apply text bundles elsewhere.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_snapshot = sub.add_parser("snapshot", help="Export full file contents.")
    p_snapshot.add_argument("--repo")
    p_snapshot.add_argument("--out")
    p_snapshot.add_argument("--tree", action="store_true", help="Include tree section.")
    p_snapshot.add_argument("--baseline", metavar="NAME", help="Baseline name or ref to use for source-side tracking.")
    p_snapshot.add_argument(
        "--advance-baseline",
        dest="baseline",
        metavar="NAME",
        help=argparse.SUPPRESS,
    )
    p_snapshot.add_argument(
        "--no-baseline-update",
        action="store_true",
        help="Do not create/update the source-side baseline after export.",
    )
    p_snapshot.add_argument("--set-default", action="store_true", help="Set the advanced baseline as default.")
    p_snapshot.set_defaults(func=command_snapshot)

    p_tree = sub.add_parser("tree", help="Export only the included file tree.")
    p_tree.add_argument("--repo")
    p_tree.add_argument("--out")
    p_tree.add_argument("--baseline", help="Compare tree against, and optionally update, a baseline branch.")
    p_tree.add_argument(
        "--advance-baseline",
        dest="baseline",
        metavar="NAME",
        help=argparse.SUPPRESS,
    )
    p_tree.add_argument(
        "--no-baseline-update",
        action="store_true",
        help="Do not create/update the source-side baseline after export.",
    )
    p_tree.add_argument("--set-default", action="store_true", help="Set the advanced baseline as default.")
    p_tree.set_defaults(func=command_tree)

    p_baseline = sub.add_parser("baseline", help="Manage baseline branches.")
    baseline_sub = p_baseline.add_subparsers(dest="baseline_command", required=True)

    p_baseline_set = baseline_sub.add_parser("set", help="Snapshot current repo state into a baseline branch.")
    p_baseline_set.add_argument("name", help="Baseline name or ref.")
    p_baseline_set.add_argument("--repo")
    p_baseline_set.add_argument("--default", action="store_true", help="Also set as default baseline.")
    p_baseline_set.set_defaults(func=command_baseline_set)

    p_baseline_show = baseline_sub.add_parser("show", help="Show default baseline.")
    p_baseline_show.add_argument("--repo")
    p_baseline_show.set_defaults(func=command_baseline_show)

    p_diff = sub.add_parser("diff", help="Export diffs against a baseline branch.")
    p_diff.add_argument("--repo")
    p_diff.add_argument("--out")
    p_diff.add_argument("--baseline", help="Baseline name or ref. Defaults to the configured or auto baseline.")
    p_diff.add_argument(
        "--advance-baseline",
        dest="baseline",
        metavar="NAME",
        help=argparse.SUPPRESS,
    )
    p_diff.add_argument("--tree", action="store_true", help="Include current tree and tree changes.")
    p_diff.add_argument(
        "--no-baseline-update",
        action="store_true",
        help="Do not create/update the source-side baseline after export.",
    )
    p_diff.add_argument("--set-default", action="store_true", help="Set the advanced baseline as default.")
    p_diff.set_defaults(func=command_diff)

    p_snapshot_zip = sub.add_parser("snapshot-zip", help="Export a ZIP archive of the full included directory tree.")
    p_snapshot_zip.add_argument("--repo")
    p_snapshot_zip.add_argument("--out")
    p_snapshot_zip.add_argument("--baseline", metavar="NAME", help="Baseline name or ref to use for source-side tracking.")
    p_snapshot_zip.add_argument(
        "--advance-baseline",
        dest="baseline",
        metavar="NAME",
        help=argparse.SUPPRESS,
    )
    p_snapshot_zip.add_argument(
        "--no-baseline-update",
        action="store_true",
        help="Do not create/update the source-side baseline after export.",
    )
    p_snapshot_zip.add_argument("--set-default", action="store_true", help="Set the advanced baseline as default.")
    p_snapshot_zip.set_defaults(func=command_snapshot_zip)

    p_diff_zip = sub.add_parser("diff-zip", help="Export a ZIP archive containing only added/changed files.")
    p_diff_zip.add_argument("--repo")
    p_diff_zip.add_argument("--out")
    p_diff_zip.add_argument("--baseline", help="Baseline name or ref. Defaults to the configured or auto baseline.")
    p_diff_zip.add_argument(
        "--advance-baseline",
        dest="baseline",
        metavar="NAME",
        help=argparse.SUPPRESS,
    )
    p_diff_zip.add_argument(
        "--no-baseline-update",
        action="store_true",
        help="Do not create/update the source-side baseline after export.",
    )
    p_diff_zip.add_argument("--set-default", action="store_true", help="Set the advanced baseline as default.")
    p_diff_zip.set_defaults(func=command_diff_zip)

    p_unpack = sub.add_parser("unpack", help="Apply a snapshot or diff bundle into a destination root.")
    p_unpack.add_argument("--bundle")
    p_unpack.add_argument("--root")
    p_unpack.set_defaults(func=command_unpack)

    p_selftest = sub.add_parser("selftest", help="Run built-in smoke tests.")
    p_selftest.set_defaults(func=command_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
