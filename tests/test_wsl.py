"""WSL runtime tests (subprocess layer stubbed; no WSL needed)."""

import json
import os
import subprocess

import pytest

from orchestrator.config import CodexWorkerConfig, SecurityConfig, WslConfig, load_config
from orchestrator.models import WorkerRequest, WorkerRole
from orchestrator.prompts import REVIEW_SCHEMA
from orchestrator.workers import codex
from orchestrator.workers.base import ProcResult
from orchestrator.workers.wsl import WslPathError, WslRuntime, git_env_for_worktree, to_linux_path

from .conftest import run
from .test_codex_isolation import pin

WSL = WslConfig(distro="Ubuntu", user="boss1000", executable="/home/boss1000/.local/bin/codex")
HOMED = WslConfig(**{**WSL.model_dump(), "codex_home": "/home/boss1000/.codex-orch"})  # F3 dedicated home
DEVINO = ProcResult(0, "ACCOUNT_HOME=/home/boss1000\nDEVINO=2080:4242\n", "", 0.1, False)  # stubbed in-WSL CODEX_HOME verification


def test_path_translation():
    assert to_linux_path(r"C:\Users\bossb\agent-orchestrator") == "/mnt/c/Users/bossb/agent-orchestrator"
    assert to_linux_path("D:/data/x y/z.txt") == "/mnt/d/data/x y/z.txt"
    assert to_linux_path("C:\\") == "/mnt/c"
    assert to_linux_path(r"E:\a", mount_root="/") == "/e/a"
    assert to_linux_path("/home/u") == "/home/u"
    for bad in (r"\\wsl$\Ubuntu\home", "relative\\path"):
        with pytest.raises(WslPathError):
            to_linux_path(bad)


def test_git_env_for_windows_worktree(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(g + ["init", "-q"], cwd=repo, check=True)
    (repo / "f").write_text("x")
    subprocess.run(g + ["add", "-A"], cwd=repo, check=True)
    subprocess.run(g + ["commit", "-qm", "i"], cwd=repo, check=True)
    subprocess.run(g + ["worktree", "add", "-q", "-b", "b", str(wt)], cwd=repo, check=True)
    env = git_env_for_worktree(wt)
    assert env["GIT_DIR"].startswith("/mnt/") and env["GIT_DIR"].endswith("/.git/worktrees/wt")
    assert env["GIT_WORK_TREE"] == to_linux_path(wt)
    assert env["GIT_CONFIG_KEY_0"] == "core.filemode" and env["GIT_CONFIG_VALUE_0"] == "false"
    assert "GIT_DIR" not in git_env_for_worktree(repo)  # normal repo: .git is a directory


def test_command_isolates_env_and_wraps_timeout_and_pidfile():
    rt = WslRuntime(WSL)
    argv = rt.command(["/home/boss1000/.local/bin/codex", "exec", "-"], cwd_linux="/mnt/c/w", timeout_s=600,
                      pidfile_linux="/mnt/c/t/x.pid", env_extra={"GIT_DIR": "/mnt/c/r/.git"})
    assert argv[:7] == ["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "--cd", "/mnt/c/w"]
    e = argv.index("-e")
    assert argv[e + 1:e + 3] == ["sh", "-c"] and argv[e + 4] == "/mnt/c/t/x.pid"
    inner = argv[e + 5:]
    assert inner[:4] == ["timeout", "-k", "15", "600s"] and inner[4:6] == ["env", "-i"]
    envs = [a for a in inner if "=" in a and not a.startswith("/")]
    assert "HOME=/home/boss1000" in envs and "PATH=/usr/local/bin:/usr/bin:/bin" in envs
    assert "GIT_DIR=/mnt/c/r/.git" in envs
    assert not any(a.startswith(("WSLENV", "ANTHROPIC", "OPENAI")) for a in envs)
    assert inner[-3:] == ["/home/boss1000/.local/bin/codex", "exec", "-"]
    with pytest.raises(ValueError):
        rt.command(["x"], cwd_linux=None, timeout_s=None, pidfile_linux=None, env_extra={"BAD;rm": "1"})


def test_kill_command_targets_process_group():
    k = WslRuntime(WSL).kill_command("/mnt/c/t/x.pid")
    assert k[:5] == ["wsl.exe", "-d", "Ubuntu", "-u", "boss1000"] and k[-1] == "/mnt/c/t/x.pid"
    # procps kill with group syntax (dash's builtin rejects `-- -PGID`), and the group is verified gone
    assert '"$K" -KILL -- "-$p"' in k[-2] and 'K=/bin/kill' in k[-2] and 'still alive' in k[-2]


@pytest.fixture
def stub(monkeypatch):
    calls = []

    def install(results):
        async def fake_run(argv, *, cwd, env, stdin_text=None, timeout_s=0, log_path=None, on_kill=None, **_):
            calls.append({"argv": argv, "env": env, "stdin": stdin_text, "on_kill": on_kill, "timeout": timeout_s})
            r = results.pop(0)
            return r(argv) if callable(r) else r
        monkeypatch.setattr(codex, "run_process", fake_run)
        return calls
    return install


@pytest.mark.skipif(os.name != "nt", reason="asserts Windows-to-WSL /mnt/<drive> path translation; fixtures live under /tmp on Linux")
def test_codex_wsl_run_translates_paths_and_parses(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-never")
    cfg = CodexWorkerConfig(runtime="wsl", wsl=HOMED)
    w = codex.CodexWorker(cfg, SecurityConfig())
    pin(w, "2080:4242")  # as pinned by preflight
    assert w.test_hint and "python3" in w.test_hint

    def respond(argv):
        # the -o / --output-schema paths are Linux paths; write the message where Windows sees it
        lin = argv[argv.index("-o") + 1]
        win = lin.replace("/mnt/c", "C:", 1).replace("/", "\\")
        open(win, "w", encoding="utf-8").write(json.dumps({"approved": True, "summary": "ok", "issues": []}))
        assert argv[argv.index("--output-schema") + 1].startswith("/mnt/")
        return ProcResult(0, json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}}), "", 3.0, False)

    calls = stub([respond])
    wd = tmp_path.resolve()
    req = WorkerRequest(task_id="t", attempt=1, role=WorkerRole.REVIEW, read_only=True, prompt="review",
                        workdir=str(wd), output_schema=REVIEW_SCHEMA, timeout_s=100)
    res = run(w.run(req))
    a = calls[0]["argv"]
    assert a[0] == "wsl.exe" and a[a.index("-C") + 1] == to_linux_path(wd)
    assert a[a.index("--sandbox") + 1] == "read-only"
    assert calls[0]["stdin"] == "review" and calls[0]["on_kill"] is not None and calls[0]["timeout"] == 130
    assert "OPENAI_API_KEY" not in calls[0]["env"]
    assert res.ok and res.structured["approved"] is True and res.usage.output_tokens == 2


def test_codex_wsl_linux_timeout_reported(tmp_path, stub):
    stub([ProcResult(124, "", "", 1.0, False)])
    w = codex.CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=HOMED), SecurityConfig())
    pin(w, "2080:4242")
    res = run(w.run(WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p",
                                  workdir=str(tmp_path.resolve()))))
    assert not res.ok and res.timed_out


def test_codex_wsl_check_available(stub, monkeypatch):
    monkeypatch.setattr(codex.shutil, "which", lambda x: "C:/Windows/System32/wsl.exe")
    w = codex.CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=HOMED), SecurityConfig())
    lst = ProcResult(0, "Ubuntu-22.04\x00\nUbuntu\x00\n", "", 0.1, False)
    stub([lst, DEVINO, ProcResult(0, "codex-cli 0.153.4\nLogged in using ChatGPT\n", "", 0.5, False)])
    ok, info = run(w.check_available())
    assert ok and "0.153.4" in info and (w._verified.devino, w._verified.account_home) == ("2080:4242", "/home/boss1000")
    stub([lst, DEVINO, ProcResult(0, "codex-cli 0.153.4\nLogged in using an API key\n", "", 0.5, False)])
    assert run(w.check_available())[0] is False
    stub([ProcResult(0, "Debian\n", "", 0.1, False)])
    ok, info = run(w.check_available())
    assert not ok and "not installed" in info


def test_machine_profile_layering(tmp_path):
    prof = tmp_path / "local.toml"
    prof.write_text('[workers.codex]\nruntime = "wsl"\n[workers.codex.wsl]\ndistro = "Ubuntu"\nuser = "u"\n')
    proj = tmp_path / "config.toml"
    proj.write_text('max_concurrency = 1\n[workers.codex.wsl]\nuser = "other"\n')
    cfg = load_config(proj, profile=prof)
    assert cfg.workers.codex.runtime == "wsl" and cfg.workers.codex.wsl.distro == "Ubuntu"
    assert cfg.workers.codex.wsl.user == "other" and cfg.max_concurrency == 1
    assert load_config(None, profile=None).workers.codex.runtime == "native"
