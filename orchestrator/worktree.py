"""Git worktree management. Each task gets an isolated branch + worktree created
from the orchestrator-owned integration branch; accepted work is merged there.
The user's base branch is only touched by an explicit, approved `promote`.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

GIT_ID = ["-c", "user.name=orchestrator", "-c", "user.email=orchestrator@localhost", "-c", "core.autocrlf=false"]


class GitError(RuntimeError):
    pass


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)


GIT_OUTPUT_LIMIT = 8_000_000  # bytes; worker-controlled content (diffs, file lists) never exceeds this in memory


class GitOutputTooLarge(GitError):
    """Git produced more output than the limit (e.g. a huge worker-created diff): rejected, never truncated."""


GIT_TIMEOUT_S = 600.0
GIT_STDERR_LIMIT = 200_000


def _drain(stream, limit: int, keep: list, over) -> None:
    """Read a pipe to EOF, keeping at most `limit` bytes (the rest is discarded, never buffered); set `over`
    once the limit is crossed."""
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            return
        total += len(chunk)
        if total <= limit:
            keep.append(chunk)
        elif over is not None:
            over.set()


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the process AND its descendants (a git alias / hook may spawn children that hold the pipes)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:  # pragma: no cover - posix: the child runs in its own session
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_bounded(argv: list[str], cwd: str | Path, *, out_limit: int, err_limit: int, timeout: float,
                out_sink=None) -> tuple[int, bytes, bytes, bool]:
    """Run a command with stdout/stderr drained CONCURRENTLY into bounded buffers (or `out_sink` for stdout),
    a wall-clock timeout covering the whole call, and tree-kill on overflow or timeout.
    Returns (returncode, stdout_kept, stderr_kept, stdout_overflowed). Raises GitError on timeout or if the
    process tree cannot be reaped."""
    import threading
    kw = {"start_new_session": True} if os.name != "nt" else {}
    proc = subprocess.Popen(argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, **kw)
    out_keep: list = []
    err_keep: list = []
    over = threading.Event()
    errors = []
    failed = threading.Event()

    def guarded(fn, *args):
        try:
            fn(*args)
        except BaseException as exc:
            errors.append(exc)
            failed.set()

    if out_sink is None:
        t_out = threading.Thread(target=guarded, args=(_drain, proc.stdout, out_limit, out_keep, over), daemon=True)
    else:
        t_out = threading.Thread(target=guarded, args=(out_sink, proc.stdout, over), daemon=True)
    t_err = threading.Thread(target=guarded, args=(_drain, proc.stderr, err_limit, err_keep, None), daemon=True)
    t_out.start()
    t_err.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    while True:
        if over.is_set() or failed.is_set():
            break
        if proc.poll() is not None and not t_out.is_alive() and not t_err.is_alive():
            break
        if time.monotonic() > deadline:
            timed_out = True
            break
        time.sleep(0.01)
    if over.is_set() or failed.is_set() or timed_out:
        _kill_tree(proc)
    # pipes held by surviving descendants must not hang us: bounded joins, then fail closed
    for t in (t_out, t_err):
        t.join(timeout=10)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise GitError(f"{argv[1] if len(argv) > 1 else argv[0]}: process could not be reaped")
    if t_out.is_alive() or t_err.is_alive():
        _kill_tree(proc)
        raise GitError(f"{' '.join(argv[:3])}: output pipes still held after the process exited (descendants)")
    if errors:
        raise GitError(f"command output capture failed: {type(errors[0]).__name__}: {errors[0]}") from errors[0]
    if timed_out:
        raise GitError(f"{' '.join(argv[:3])} timed out after {timeout:.0f}s in {cwd}")
    # the overflow flag is checked AFTER the readers finished: a fast exit can never hide an overflow
    return proc.returncode, b"".join(out_keep), b"".join(err_keep), over.is_set()


def git(cwd: str | Path, *args: str, check: bool = True, strip: bool = True, limit: int = GIT_OUTPUT_LIMIT,
        timeout: float | None = None) -> str:
    """Run git with bounded capture (see run_bounded). stdout beyond `limit` bytes is a hard error
    (GitOutputTooLarge), never a silently truncated result."""
    rc, out_b, err_b, overflowed = run_bounded(["git", *GIT_ID, *args], cwd, out_limit=limit,
                                               err_limit=GIT_STDERR_LIMIT,
                                               timeout=GIT_TIMEOUT_S if timeout is None else timeout)
    if overflowed:
        raise GitOutputTooLarge(f"git {' '.join(args)[:80]} output exceeds {limit} bytes in {cwd}")
    out = out_b.decode("utf-8", errors="replace")
    if check and rc != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: "
                       f"{err_b.decode('utf-8', 'replace').strip() or out.strip()[:2000]}")
    return out.strip() if strip else out


_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def safe_relpath(rel: str) -> str:
    """Validate an untrusted repository-relative path (no absolute, drive, UNC or '..' components)."""
    if not rel or "\0" in rel:
        raise PermissionError(f"invalid path {rel!r}")
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or _DRIVE_RE.match(norm) or any(p in ("..",) for p in norm.split("/")):
        raise PermissionError(f"path {rel!r} must be relative and stay inside the repository")
    return norm


def safe_join(root: Path, rel: str) -> Path:
    """Join an untrusted relative path to `root`, refusing escapes and symlinked components."""
    norm = safe_relpath(rel)
    root = Path(root).resolve()
    cur = root
    for part in [p for p in norm.split("/") if p and p != "."]:
        cur = cur / part
        if cur.is_symlink() or (hasattr(cur, "is_junction") and cur.is_junction()):
            raise PermissionError(f"path {rel!r} passes through a symlink or junction ({cur})")
    final = cur.resolve()
    if final != root and root not in final.parents:
        raise PermissionError(f"path {rel!r} escapes {root}")
    return cur


class WorktreeManager:
    def __init__(self, repo: str | Path, worktrees_dir: str | Path, integration_branch: str, base_branch: str | None = None):
        self.repo = Path(repo).resolve()
        self.dir = Path(worktrees_dir).resolve()
        self.integration_branch = integration_branch
        self.base_branch = base_branch or git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        self.lock = asyncio.Lock()  # serialise git metadata operations

    # ------------------------------------------------------------- setup

    def ensure_integration(self) -> Path:
        path = self.dir / "_integration"
        if path.exists() and (path / ".git").exists():
            return path
        self.dir.mkdir(parents=True, exist_ok=True)
        exists = git(self.repo, "branch", "--list", self.integration_branch)
        if exists:
            git(self.repo, "worktree", "add", str(path), self.integration_branch)
        else:
            git(self.repo, "worktree", "add", "-b", self.integration_branch, str(path), self.base_branch)
        return path

    def integration_path(self) -> Path:
        return self.dir / "_integration"

    def task_branch(self, project_id: str, task_id: str) -> str:
        return f"orch/{_safe(project_id)}/{_safe(task_id)}"

    def task_path(self, project_id: str, task_id: str) -> Path:
        return self.dir / _safe(project_id) / _safe(task_id)

    def ensure_task(self, project_id: str, task_id: str) -> tuple[str, Path]:
        branch = self.task_branch(project_id, task_id)
        path = self.task_path(project_id, task_id)
        if path.exists() and (path / ".git").exists():
            # Reuse only a checkout that really is this task's branch (guards against id collisions and
            # anything else that may have put a different checkout at this path).
            actual = git(path, "rev-parse", "--abbrev-ref", "HEAD")
            if actual != branch:
                raise GitError(f"worktree {path} is on {actual!r}, expected {branch!r}; refusing to reuse it")
            return branch, path
        path.parent.mkdir(parents=True, exist_ok=True)
        if git(self.repo, "branch", "--list", branch):
            git(self.repo, "worktree", "add", str(path), branch)
        else:
            git(self.repo, "worktree", "add", "-b", branch, str(path), self.integration_branch)
        return branch, path

    # ------------------------------------------------------------- inspection

    def head(self, path: Path) -> str:
        return git(path, "rev-parse", "HEAD")

    def status_porcelain(self, path: Path) -> list[str]:
        """Changed/untracked paths, exactly as stored (NUL-delimited: no quoting, newlines or renames lost)."""
        out = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", strip=False)
        entries = out.split("\0")
        files: list[str] = []
        i = 0
        while i < len(entries):
            e = entries[i]
            i += 1
            if len(e) < 4:
                continue
            code, name = e[:2], e[3:]
            files.append(name)
            if code[0] in "RC" or code[1] in "RC":  # rename/copy: next entry is the source path
                if i < len(entries) and entries[i]:
                    files.append(entries[i])
                i += 1
        return files

    def changed_files(self, path: Path, base: str, head: str = "HEAD") -> list[str]:
        out = git(path, "diff", "--name-only", "-z", "--no-renames", f"{base}..{head}", strip=False)
        return [f for f in out.split("\0") if f]

    def diff(self, path: Path, base: str, head: str = "HEAD") -> str:
        return git(path, "diff", f"{base}..{head}")

    # ------------------------------------------------------------- mutation

    def commit_all(self, path: Path, message: str) -> str | None:
        git(path, "add", "-A")
        if not git(path, "diff", "--cached", "--name-only"):
            return None
        git(path, "commit", "-q", "--no-verify", "-m", message)
        return self.head(path)

    def discard_uncommitted(self, path: Path, ref: str = "HEAD") -> None:
        git(path, "reset", "-q", "--hard", ref)
        git(path, "clean", "-q", "-fd")

    def restore_paths(self, path: Path, files: list[str], ref: str) -> None:
        """Revert specific files to `ref` (removing files that did not exist there).

        Paths are untrusted (they come from worker-controlled git state): each must be relative, stay inside
        the worktree after resolution, and must not pass through a symlink."""
        root = Path(path).resolve()
        for f in files:
            target = safe_join(root, f)
            exists = subprocess.run(["git", "cat-file", "-e", f"{ref}:{f}"], cwd=str(root), capture_output=True).returncode == 0
            if exists:
                git(root, "checkout", ref, "--", f)
            elif target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            elif target.is_dir():
                shutil.rmtree(target, ignore_errors=True)

    @contextmanager
    def scratch_checkout(self, ref: str, scratch_root: Path) -> Iterator[Path]:
        """Disposable detached checkout of exactly `ref` (validation never touches the task worktree)."""
        scratch_root.mkdir(parents=True, exist_ok=True)
        path = (scratch_root / f"v-{uuid.uuid4().hex[:10]}").resolve()
        git(self.repo, "worktree", "add", "-q", "--detach", str(path), ref)
        try:
            yield path
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=str(self.repo), capture_output=True)
            shutil.rmtree(path, ignore_errors=True)

    def prune_scratch(self, scratch_root: Path) -> int:
        """Remove scratch checkouts left behind by a crash."""
        n = 0
        if scratch_root.exists():
            for d in scratch_root.glob("v-*"):
                subprocess.run(["git", "worktree", "remove", "--force", str(d)], cwd=str(self.repo), capture_output=True)
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        subprocess.run(["git", "worktree", "prune"], cwd=str(self.repo), capture_output=True)
        return n

    def merge_into_integration(self, branch: str, message: str) -> str:
        integ = self.ensure_integration()
        res = subprocess.run(["git", *GIT_ID, "merge", "--no-ff", "-m", message, branch], cwd=str(integ),
                             capture_output=True, text=True)
        if res.returncode != 0:
            subprocess.run(["git", "merge", "--abort"], cwd=str(integ), capture_output=True)
            raise GitError(f"merge of {branch} failed: {res.stdout.strip()} {res.stderr.strip()}")
        return self.head(integ)

    def rebase_task_on_integration(self, path: Path) -> bool:
        """Bring a task branch up to date with integration (merge, not rebase, to keep history simple)."""
        res = subprocess.run(["git", *GIT_ID, "merge", "--no-edit", self.integration_branch], cwd=str(path),
                             capture_output=True, text=True)
        if res.returncode != 0:
            subprocess.run(["git", "merge", "--abort"], cwd=str(path), capture_output=True)
            return False
        return True

    def promote(self, sha: str) -> str:
        """Merge exactly `sha` (the assessed integration commit) into the user's base branch (after approval)."""
        status = git(self.repo, "status", "--porcelain", "--untracked-files=no")
        if status:
            raise GitError("base checkout has uncommitted changes; refusing to promote")
        current = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        if current != self.base_branch:
            raise GitError(f"repo is on {current}, expected {self.base_branch}")
        git(self.repo, "merge", "--no-ff", "-m", f"orchestrator: promote integration {sha[:10]}", sha)
        return self.head(self.repo)

    def remove_task(self, project_id: str, task_id: str) -> None:
        path = self.task_path(project_id, task_id)
        if path.exists():
            git(self.repo, "worktree", "remove", "--force", str(path))
