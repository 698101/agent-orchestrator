"""Run a Linux CLI inside WSL from the Windows orchestrator.

Responsibilities:
* distribution / Linux user selection (`wsl.exe -d <distro> -u <user>`)
* Windows -> Linux path translation (drvfs mounts, e.g. C:\\x -> /mnt/c/x)
* git worktree compatibility (Windows worktrees store a `C:/...` gitdir that Linux
  git cannot follow, so GIT_DIR/GIT_WORK_TREE are passed explicitly)
* environment isolation (`env -i` with an explicit allowlist; the Windows PATH and
  WSLENV-forwarded variables never reach the Linux process)
* subprocess management (Linux-side `timeout` owns a process group; cancel/timeout
  kills that group through a pid file, not just the Windows-side wsl.exe)
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path, PureWindowsPath

from ..config import WslConfig

_DRIVE = re.compile(r"^([A-Za-z]):[\\/]?(.*)$")
# Wrapper runs as `sh -c SCRIPT pidfile cmd...`: positional args only, so nothing is shell-interpolated.
_WRAPPER = 'echo $$ > "$0" && exec "$@"'
# dash's builtin `kill` rejects `-- -PGID` ("Illegal number"), so use procps /bin/kill explicitly and verify the
# whole process group is gone; exit non-zero (recovery keeps the record) if it is not.
_KILLER = (
    'p=$(cat "$0" 2>/dev/null) || exit 0; [ -n "$p" ] || exit 0; '
    'K=/bin/kill; [ -x "$K" ] || K=/usr/bin/kill; '
    'kill -TERM "$p" 2>/dev/null; '
    'i=0; while "$K" -0 -- "-$p" 2>/dev/null && [ $i -lt 10 ]; do sleep 0.3; i=$((i+1)); done; '
    '"$K" -KILL -- "-$p" 2>/dev/null; sleep 0.2; '
    'if "$K" -0 -- "-$p" 2>/dev/null; then echo "process group $p still alive"; exit 1; fi; exit 0'
)


class WslPathError(ValueError):
    pass


def to_linux_path(path: str | Path, mount_root: str = "/mnt/") -> str:
    """Translate an absolute Windows drive path to its WSL drvfs path."""
    s = str(path)
    if s.startswith("/"):
        return s  # already Linux
    if s.startswith("\\\\"):
        raise WslPathError(f"UNC paths are not supported for WSL workers: {s}")
    m = _DRIVE.match(s)
    if not m:
        raise WslPathError(f"not an absolute Windows drive path: {s}")
    drive, rest = m.group(1).lower(), m.group(2)
    parts = [p for p in PureWindowsPath(rest).parts if p not in ("\\", "/")] if rest else []
    root = mount_root.rstrip("/") + "/" + drive
    return "/".join([root, *parts])


def git_env_for_worktree(workdir: str | Path, mount_root: str = "/mnt/") -> dict[str, str]:
    """Env that lets Linux git operate on a worktree created by Windows git."""
    wd = Path(workdir)
    env = {
        # drvfs reports every file as 0777; without this every file looks modified.
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.filemode", "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "safe.directory", "GIT_CONFIG_VALUE_1": "*",
    }
    dotgit = wd / ".git"
    if dotgit.is_file():
        text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            gitdir = text[len("gitdir:"):].strip()
            if not Path(gitdir).is_absolute():
                gitdir = str((wd / gitdir).resolve())
            env["GIT_DIR"] = to_linux_path(gitdir, mount_root)
            env["GIT_WORK_TREE"] = to_linux_path(wd, mount_root)
    return env


def fs_isolation_argv(home: str, rw: list[str], ro: list[str]) -> list[str]:
    """Outer bubblewrap mount namespace for a WORKER process (Codex) that needs the network and its own login,
    but nothing else of the user's machine. Read-only view of the Linux system; hidden: every Windows drive
    (/mnt), the Linux home directory, /run (D-Bus, systemd and WSL-interop sockets), /tmp. Only the explicitly
    listed paths are bound back in. The network namespace is shared (the worker must reach its API)."""
    # --unshare-pid (+ a fresh /proc): the worker can neither see nor signal any process outside its own tree
    # (other workers, sandbox helpers, the user's processes). --unshare-ipc: no SysV/POSIX IPC with outsiders.
    a = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--ro-bind", "/", "/", "--dev", "/dev",
         "--proc", "/proc",
         "--tmpfs", "/mnt", "--tmpfs", "/run", "--tmpfs", "/tmp",
         # Every home is hidden (not only the configured one); `home` is the passwd-verified account home and gets
         # its own fresh tmpfs even when it lives outside /home or /root.
         "--tmpfs", "/home", "--tmpfs", "/root", "--tmpfs", home]
    # DNS: in WSL /etc/resolv.conf -> /mnt/wsl/resolv.conf (bound back read-only; skipped if absent)
    a += ["--ro-bind-try", "/mnt/wsl/resolv.conf", "/mnt/wsl/resolv.conf"]
    for p in ro:
        a += ["--ro-bind-try", p, p]
    for p in rw:
        a += ["--bind", p, p]
    return a + ["--"]


class WslRuntime:
    def __init__(self, cfg: WslConfig):
        self.cfg = cfg
        # Filled by `set_identity` from a probe when user/home are not configured, so the isolated env never
        # guesses (e.g. HOME=/root for a distro whose default user is not root).
        self.resolved_user: str | None = cfg.user
        self.resolved_home: str | None = cfg.home

    def needs_identity(self) -> bool:
        # A configured user implies /home/<user> (or `home` if set); only an unknown user needs the probe.
        return self.resolved_user is None

    def identity_probe(self) -> list[str]:
        return [*self.base(), "-e", "sh", "-c", 'id -un; printf "%s\\n" "$HOME"']

    def set_identity(self, probe_stdout: str) -> None:
        lines = [l.strip() for l in probe_stdout.splitlines() if l.strip()]
        if len(lines) < 2 or not lines[1].startswith("/"):
            raise WslPathError(f"could not determine WSL user/home from {probe_stdout!r}")
        self.resolved_user = self.resolved_user or lines[0]
        self.resolved_home = self.resolved_home or lines[1]

    def linux(self, path: str | Path) -> str:
        return to_linux_path(path, self.cfg.mount_root)

    def base(self) -> list[str]:
        argv = [self.cfg.wsl_exe]
        if self.cfg.distro:
            argv += ["-d", self.cfg.distro]
        if self.cfg.user:
            argv += ["-u", self.cfg.user]
        return argv

    def linux_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        user = self.resolved_user
        home = self.resolved_home or (f"/home/{user}" if user and user != "root" else ("/root" if user == "root" else None))
        if home is None or user is None:
            raise WslPathError("WSL user/home unknown: configure workers.codex.wsl.user or run the identity probe")
        env = {
            "HOME": home,
            "USER": user,
            "LOGNAME": user,
            "PATH": ":".join(self.cfg.linux_path),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
        }
        if self.cfg.codex_home:
            env["CODEX_HOME"] = self.cfg.codex_home
        for k, v in (extra or {}).items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                raise ValueError(f"invalid env var name {k!r}")
            env[k] = v
        return env

    def command(self, cmd: list[str], *, cwd_linux: str | None, timeout_s: float | None,
                pidfile_linux: str | None, env_extra: dict[str, str] | None = None,
                scope_unit: str | None = None, fs_rw: list[str] | None = None,
                fs_ro: list[str] | None = None) -> list[str]:
        """argv for wsl.exe that runs `cmd` in Linux with an isolated env and a Linux-side timeout.

        With `scope_unit`, the process runs in its own transient systemd user scope (cgroup): every descendant,
        including ones that call setsid(), stays inside it and is killed with it (verified by the helper)."""
        argv = self.base()
        if cwd_linux:
            argv += ["--cd", cwd_linux]
        argv += ["-e"]
        inner = ["env", "-i", *[f"{k}={v}" for k, v in self.linux_env(env_extra).items()], *cmd]
        if timeout_s:
            inner = ["timeout", "-k", "15", f"{int(timeout_s)}s", *inner]
        if fs_rw is not None:
            inner = [*fs_isolation_argv(self.linux_env()["HOME"], fs_rw, fs_ro or []), *inner]
        if scope_unit:
            if not (scope_unit.startswith("orch-wrk-") and scope_unit.endswith(".scope")):
                raise ValueError(f"bad scope unit {scope_unit!r}")
            inner = ["systemd-run", "--user", "--scope", "--quiet", "--slice=orchwrk.slice", f"--unit={scope_unit}",
                     "--", *inner]
        if pidfile_linux:
            argv += ["sh", "-c", _WRAPPER, pidfile_linux, *inner]
        else:
            argv += inner
        return argv

    def helper_argv(self) -> list[str]:
        """The trusted Linux helper (verified cgroup kill / listing), the same one the sandbox uses."""
        helper = to_linux_path(Path(__file__).resolve().parent.parent / "sandbox" / "helper.py", self.cfg.mount_root)
        return [*self.base(), "-e", "/usr/bin/python3", "-I", helper]

    def kill_command(self, pidfile_linux: str) -> list[str]:
        return [*self.base(), "-e", "sh", "-c", _KILLER, pidfile_linux]

    def describe(self) -> str:
        return f"wsl distro={self.cfg.distro or '(default)'} user={self.cfg.user or '(default)'} exe={self.cfg.executable}"


def quote_for_log(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)
