"""Git worktree management. Each task gets an isolated branch + worktree created
from the orchestrator-owned integration branch; accepted work is merged there.
The user's base branch is only touched by an explicit, approved `promote`.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from pathlib import Path

GIT_ID = ["-c", "user.name=orchestrator", "-c", "user.email=orchestrator@localhost", "-c", "core.autocrlf=false"]


class GitError(RuntimeError):
    pass


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)


def git(cwd: str | Path, *args: str, check: bool = True, strip: bool = True) -> str:
    res = subprocess.run(["git", *GIT_ID, *args], cwd=str(cwd), capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    if check and res.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip() if strip else res.stdout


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
        out = git(path, "status", "--porcelain", "--untracked-files=all", strip=False)
        files = []
        for line in out.splitlines():
            if not line.strip():
                continue
            name = line[3:]
            if " -> " in name:  # rename: report both sides
                old, new = name.split(" -> ", 1)
                files += [old.strip().strip('"'), new.strip().strip('"')]
            else:
                files.append(name.strip().strip('"'))
        return files

    def changed_files(self, path: Path, base: str, head: str = "HEAD") -> list[str]:
        out = git(path, "diff", "--name-only", f"{base}..{head}")
        return [l for l in out.splitlines() if l.strip()]

    def diff(self, path: Path, base: str, head: str = "HEAD") -> str:
        return git(path, "diff", f"{base}..{head}")

    # ------------------------------------------------------------- mutation

    def commit_all(self, path: Path, message: str) -> str | None:
        git(path, "add", "-A")
        if not git(path, "diff", "--cached", "--name-only"):
            return None
        git(path, "commit", "-q", "--no-verify", "-m", message)
        return self.head(path)

    def discard_uncommitted(self, path: Path) -> None:
        git(path, "reset", "-q", "--hard", "HEAD")
        git(path, "clean", "-q", "-fd")

    def restore_paths(self, path: Path, files: list[str], ref: str) -> None:
        """Revert specific files to `ref` (removing files that did not exist there)."""
        for f in files:
            exists = subprocess.run(["git", "cat-file", "-e", f"{ref}:{f}"], cwd=str(path), capture_output=True).returncode == 0
            if exists:
                git(path, "checkout", ref, "--", f)
            else:
                p = path / f
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)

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

    def promote(self) -> str:
        """Fast-forward/merge integration into the user's base branch (call only after approval)."""
        status = git(self.repo, "status", "--porcelain", "--untracked-files=no")
        if status:
            raise GitError("base checkout has uncommitted changes; refusing to promote")
        current = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        if current != self.base_branch:
            raise GitError(f"repo is on {current}, expected {self.base_branch}")
        git(self.repo, "merge", "--no-ff", "-m", "orchestrator: promote integration", self.integration_branch)
        return self.head(self.repo)

    def remove_task(self, project_id: str, task_id: str) -> None:
        path = self.task_path(project_id, task_id)
        if path.exists():
            git(self.repo, "worktree", "remove", "--force", str(path))
