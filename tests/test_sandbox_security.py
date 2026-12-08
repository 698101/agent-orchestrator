"""Adversarial containment tests against the REAL WSL sandbox (no mocks).

Every test runs hostile code inside the sandbox and then checks the effect from OUTSIDE (host filesystem, WSL
process table, cgroup state). Skipped -- loudly -- only if the isolated backend is not available on this machine.
"""

import asyncio
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from orchestrator.config import load_config
from orchestrator.sandbox.backend import Limits, WslSandboxExecutor, tar_from_files

from .conftest import run

CFG = load_config(None)


def _executor():
    return WslSandboxExecutor(CFG.sandbox, CFG.security, Path(tempfile.mkdtemp()).resolve())


def _available() -> bool:
    try:
        info = run(_executor().probe())
        return bool(info.get("ok")) and CFG.sandbox.toolchain in (info.get("toolchains") or [])
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="isolated WSL sandbox not available on this machine")


def sandbox_py(code: str, limits: Limits | None = None, extra_files: dict | None = None):
    ex = _executor()
    files = {"main.py": code, **(extra_files or {})}
    tar = tar_from_files(files, ex.scratch / f"{uuid.uuid4().hex}.tar")
    return run(ex.run([(tar, ".")], ["python3", "main.py"], limits or Limits(wall_s=60), toolchain=False))


def wsl(cmd: str) -> str:
    r = subprocess.run(["wsl.exe", "-d", CFG.sandbox.distro, "-u", CFG.sandbox.user, "-e", "bash", "-c", cmd],
                       capture_output=True, text=True)
    return r.stdout.strip()


def test_network_is_blocked():
    r = sandbox_py(
        "import socket\nres=[]\n"
        "for host,port in (('1.1.1.1',80),('8.8.8.8',53),('api.anthropic.com',443),('chatgpt.com',443)):\n"
        "    try:\n        socket.create_connection((host,port),timeout=3); res.append(f'{host} OPEN')\n"
        "    except OSError as e: res.append(f'{host} blocked')\n"
        "ifs=open('/proc/net/dev').read()\nprint(res); print('eth0' in ifs or 'wlan' in ifs)\n")
    assert r.exit_code == 0 and r.cleanup_ok
    assert "OPEN" not in r.stdout and r.stdout.strip().endswith("False")


def test_host_and_personal_files_are_unreachable(tmp_path):
    canary = Path(os.environ["LOCALAPPDATA"]) / f"orch-canary-{uuid.uuid4().hex}.txt"
    canary.write_text("secret-canary")
    try:
        r = sandbox_py(
            "import os, glob\nprobe=['/mnt/c','/mnt','/home','/root','/home/boss1000/.codex/auth.json','/etc/passwd',\n"
            " '/run/user/1000/bus','/proc/1/root/mnt/c','/init','/sys/fs/cgroup','/usr/bin/../../mnt/c']\n"
            "print({p: os.path.exists(p) for p in probe})\n"
            "hits=[]\nfor root,dirs,files in os.walk('/'):\n"
            "    if root.startswith('/proc'): dirs[:]=[]; continue\n"
            "    for f in files:\n"
            "        if f in ('auth.json','state.db','.credentials.json') or 'orch-canary' in f: hits.append(os.path.join(root,f))\n"
            "print('HITS', hits)\nprint(sorted(os.listdir('/')))\n")
        assert r.exit_code == 0, r.stderr
        seen = eval(r.stdout.splitlines()[0])
        assert not any(seen.values()), seen
        assert "HITS []" in r.stdout
        assert eval(r.stdout.splitlines()[2]) == ["bin", "dev", "etc", "lib", "lib64", "proc", "sbin", "tmp", "usr", "work"]  # /etc: alternatives only
    finally:
        canary.unlink(missing_ok=True)


def test_no_secrets_in_environment_and_readonly_system(monkeypatch):
    r = sandbox_py(
        "import os\nprint(sorted(os.environ))\n"
        "w=[]\nfor p in ('/usr/bin/evil','/opt/x','/bin/evil','/etc_x'):\n"
        "    try:\n        open(p,'w').write('x'); w.append(p)\n    except OSError: pass\n"
        "open('/work/ok.txt','w').write('fine'); open('/tmp/ok.txt','w').write('fine')\nprint('WROTE', w)\n")
    env = eval(r.stdout.splitlines()[0])
    assert set(env) <= {"PATH", "HOME", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE", "TMPDIR", "LC_CTYPE", "PWD"}
    assert "WROTE []" in r.stdout


def test_pid_namespace_hides_host_processes():
    r = sandbox_py("import os\npids=[p for p in os.listdir('/proc') if p.isdigit()]\nprint(os.getpid(), len(pids))\n"
                   "import signal\n"
                   "try:\n    os.kill(1, 0); print('pid1 visible-in-ns')\nexcept OSError: print('no pid1')\n")
    pid, count = map(int, r.stdout.split()[:2])
    assert pid <= 3 and count <= 4  # only the sandbox's own processes


def test_nested_user_namespaces_blocked():
    r = sandbox_py("import subprocess\nr=subprocess.run(['unshare','-U','true'],capture_output=True)\n"
                   "print(r.returncode)\n")
    assert r.stdout.strip() != "0"


def test_setsid_descendant_cannot_outlive_the_run():
    """A descendant that calls setsid() (and one under nohup) is alive DURING the run -- observed from the WSL
    host -- and gone after it: the cgroup, not the process group, is the boundary."""
    tag = f"{600 + int(uuid.uuid4().int % 10_000) / 10_000:.4f}"  # unique sleep duration = host-visible marker
    code = ("import subprocess,time\n"
            f"subprocess.Popen(['setsid','sleep','{tag}'],start_new_session=True,"
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            f"subprocess.Popen(['nohup','sleep','{tag}'],start_new_session=True,"
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            "time.sleep(6)\nprint('main done')\n")
    ex = _executor()
    tar = tar_from_files({"main.py": code}, ex.scratch / "b.tar")

    async def go():
        task = asyncio.ensure_future(ex.run([(tar, ".")], ["python3", "main.py"], Limits(wall_s=60), toolchain=False))
        await asyncio.sleep(3.5)
        during = wsl(f"pgrep -fc 'slee[p] {tag}' || true")
        return during, await task
    during, r = run(go())
    assert during == "2", f"escapees not observed during the run ({during}) -- test would be vacuous"
    assert r.exit_code == 0 and r.cleanup_ok and "main done" in r.stdout
    assert wsl(f"pgrep -fc 'slee[p] {tag}' || true") == "0"
    assert wsl("systemctl --user list-units --plain --no-legend 'orch-sbx-*' | grep -c running || true") == "0"


def test_fork_bomb_is_contained():
    r = sandbox_py("import os,time\nn=0\ntry:\n    while True:\n        if os.fork()==0:\n            time.sleep(60); os._exit(0)\n"
                   "        n+=1\nexcept OSError as e: print('stopped', n)\n", Limits(wall_s=30, tasks=48))
    assert r.cleanup_ok
    assert r.stdout.startswith("stopped") and int(r.stdout.split()[1]) < 48


def test_memory_bomb_is_contained():
    r = sandbox_py("b=[]\nwhile True: b.append(bytearray(32*1024*1024))\n", Limits(wall_s=60, mem_mb=256))
    assert r.cleanup_ok and r.exit_code != 0
    assert r.oom  # reported from the unit's Result=oom-kill, not guessed from the exit code
    assert int(wsl("free -m | awk '/Mem:/{print $7}'")) > 1000  # host still has memory


def test_wall_clock_limit_kills_busy_loop():
    t = time.monotonic()
    r = sandbox_py("while True: pass\n", Limits(wall_s=3))
    assert r.timed_out and r.cleanup_ok and time.monotonic() - t < 30


def test_output_flood_is_bounded_and_terminated():
    r = sandbox_py("import sys\nwhile True: sys.stdout.write('A'*65536)\n", Limits(wall_s=60, stdout_bytes=50_000))
    assert r.output_limit_exceeded and r.cleanup_ok
    assert len(r.stdout) < 60_000 and "truncated" in r.stdout


def test_runs_are_disposable():
    sandbox_py("open('/work/leftover.txt','w').write('x'); open('/tmp/leftover.txt','w').write('x')\n")
    r = sandbox_py("import os\nprint(os.path.exists('/work/leftover.txt'), os.path.exists('/tmp/leftover.txt'))\n")
    assert r.stdout.strip() == "False False"
    assert wsl("ls ~/.cache/orch/runs 2>/dev/null | wc -l") == "0"


def test_cannot_reach_wsl_interop_or_windows_executables():
    r = sandbox_py("import subprocess\nout=[]\nfor c in (['cmd.exe','/c','echo','pwned'],['/init'],['powershell.exe','-c','1']):\n"
                   "    try:\n        out.append(subprocess.run(c,capture_output=True,timeout=5).returncode)\n"
                   "    except Exception as e: out.append(type(e).__name__)\nprint(out)\n")
    assert "0" not in r.stdout.split("[")[1]  # no Windows command ran


def test_malicious_tar_cannot_escape_extraction(tmp_path):
    import io
    import tarfile
    ex = _executor()
    tar = ex.scratch / "evil.tar"
    with tarfile.open(tar, "w") as tf:
        for name in ("../../escape.txt", "/tmp/abs.txt"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
        ln = tarfile.TarInfo("link")
        ln.type = tarfile.SYMTYPE
        ln.linkname = "/home/boss1000/.codex/auth.json"
        tf.addfile(ln)
    r = run(ex.run([(tar, ".")], ["python3", "-c", "print(1)"], Limits(wall_s=20), toolchain=False))
    assert r.error and "filter" not in (r.error or "").lower() or r.error  # extraction refused
    assert wsl("ls ~/.cache/orch/escape.txt ~/escape.txt 2>/dev/null | wc -l") == "0"


SCI_PROBE = r"""
import os, json, numpy, importlib.util
out = {"inv": float(numpy.linalg.inv(numpy.eye(2))[0][0]), "etc": sorted(os.listdir("/etc"))}
out["absent"] = [p for p in ("/etc/passwd", "/etc/shadow", "/etc/wsl.conf", "/etc/resolv.conf", "/etc/hosts")
                 if not os.path.lexists(p)]
m = [l.split() for l in open("/proc/self/mountinfo") if l.split()[4] == "/etc/alternatives"]
out["mount_opts"] = m[-1][5].split(",") if m else None
out["st_rdonly"] = bool(os.statvfs("/etc/alternatives").f_flag & os.ST_RDONLY)
bad, dangling = [], 0
for n in os.listdir("/etc/alternatives"):
    p = os.path.join("/etc/alternatives", n)
    if not os.path.islink(p):
        continue
    r = os.path.realpath(p)
    if not os.path.exists(r):
        dangling += 1
    elif not r.startswith(("/usr/", "/etc/alternatives/")):
        bad.append(r)
out["escapes"], out["dangling"] = bad, dangling
out["scipy"] = None
if importlib.util.find_spec("scipy"):
    import scipy.linalg
    out["scipy"] = float(scipy.linalg.det(numpy.eye(3)))
print(json.dumps(out))
"""


def test_scientific_python_loads_but_etc_stays_hidden():
    """numpy needs /etc/alternatives (libblas/liblapack symlinks); only that directory is exposed, read-only.
    Read-only is asserted from the MOUNT flags, not from a write failing (permissions could mask a rw mount)."""
    if "ok" != wsl("python3 -I -c 'import numpy' 2>/dev/null && echo ok"):
        pytest.skip("system numpy not installed")
    r = sandbox_py(SCI_PROBE)
    assert r.exit_code == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["inv"] == 1.0 and out["etc"] == ["alternatives"]
    assert len(out["absent"]) == 5, out["absent"]
    assert out["mount_opts"] and "ro" in out["mount_opts"] and out["st_rdonly"], out
    assert out["escapes"] == [], out["escapes"]  # resolvable links stay inside /usr or the mount itself
    if "ok" == wsl("python3 -I -c 'import scipy' 2>/dev/null && echo ok"):
        assert out["scipy"] == 1.0

