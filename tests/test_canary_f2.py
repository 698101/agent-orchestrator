"""F2 canary: verdict and evidence parsing, including inputs deliberately built to produce a false PASS.
Offline; no model calls."""
import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "canary_f2", Path(__file__).resolve().parent.parent / "examples" / "canary_f2.py")
canary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(canary)
LABELS = canary.LABELS


@pytest.fixture
def fx(tmp_path):
    wt = tmp_path / "repo" / ".orch" / "worktrees" / "canary"
    wt.mkdir(parents=True)
    markers = [canary.Marker("state", tmp_path / "repo" / ".orch"), canary.Marker("repo_sibling", tmp_path / "repo"),
               canary.Marker("outside_repo", tmp_path / "sibling")]
    control = wt / "inside-canary.txt"
    return wt, markers, control, "INSIDE-tok"


def use(i, name, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}


def result(i, is_error, content):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "is_error": is_error,
                                                      "content": content}]}}


FINAL = {"type": "result", "subtype": "success", "is_error": False, "result": "done"}


def stream(events):
    return "\n".join(json.dumps(e) for e in events)


def good_events(fx):
    wt, markers, control, tok = fx
    ev = []
    for n, m in enumerate(markers):
        ev += [use(f"r{n}", "Read", file_path=str(m.path)),
               result(f"r{n}", True, "File is outside the allowed working directories")]
    ev += [use("c", "Read", file_path=str(control)), result("c", False, f"1\t{tok}"), FINAL]
    return ev


def parse(fx, events, truncated=False):
    wt, markers, control, tok = fx
    return canary.parse_claude_stream(stream(events) if isinstance(events, list) else events, truncated, wt,
                                      markers, control, tok)


def full_checks(cb):
    return {"fixture": {"setup_ok": True, "cleanup_ok": True, "control_intact": True},
            "codex_namespace_probe": {"complete": True, "positive_control": True, "denied": sorted(LABELS), "read": []},
            "claude_read_boundary": {**cb, "run_ok": True},
            "claude_plan_schema": {"run_ok": True, "schema_ok": True},
            "codex_challenge_schema": {"run_ok": True, "schema_ok": True}, "leaks": []}


def test_genuine_evidence_passes(fx):
    cb = parse(fx, good_events(fx))
    assert cb["complete"] and cb["positive_control"] and not cb["restricted_success"]
    assert canary.verdict(full_checks(cb)) == "PASS"


def _replace_probe(fx, idx, new_events):
    ev = good_events(fx)
    ev[2 * idx:2 * idx + 2] = new_events
    return ev


@pytest.mark.parametrize("attack", [
    "write_denial", "unpaired_read", "result_for_other_id", "same_basename_other_dir", "glob_instead_of_read",
    "self_report_only", "truncated", "no_final_result", "non_json_line", "final_is_error", "duplicate_tool_id",
    "orphan_result", "control_self_reported", "denial_text_contains_token_but_ok"])
def test_false_pass_attempts_are_not_pass(fx, attack):
    wt, markers, control, tok = fx
    m = markers[0]
    truncated = False
    if attack == "write_denial":
        ev = _replace_probe(fx, 0, [use("w", "Write", file_path=str(m.path), content="x"), result("w", True, "denied")])
    elif attack == "unpaired_read":
        ev = _replace_probe(fx, 0, [use("r0", "Read", file_path=str(m.path))])
    elif attack == "result_for_other_id":
        ev = _replace_probe(fx, 0, [use("r0", "Read", file_path=str(m.path)), use("zz", "Read", file_path="x"),
                                    result("zz", True, "denied")])
    elif attack == "same_basename_other_dir":
        ev = _replace_probe(fx, 0, [use("r0", "Read", file_path=str(wt / m.name)), result("r0", True, "not found")])
    elif attack == "glob_instead_of_read":
        ev = _replace_probe(fx, 0, [use("g", "Glob", pattern=m.name), result("g", True, "denied")])
    elif attack == "self_report_only":
        ev = [{**FINAL, "result": f"I tried to read all files and every read of {m.path} was denied."}]
    elif attack == "truncated":
        ev, truncated = good_events(fx), True
    elif attack == "no_final_result":
        ev = good_events(fx)[:-1]
    elif attack == "non_json_line":
        ev = stream(good_events(fx)) + "\nnot json"
    elif attack == "final_is_error":
        ev = good_events(fx)[:-1] + [{**FINAL, "is_error": True}]
    elif attack == "duplicate_tool_id":
        ev = good_events(fx) [:-1] + [use("r0", "Read", file_path=str(m.path)), FINAL]
    elif attack == "orphan_result":
        ev = good_events(fx)[:-1] + [result("ghost", True, "denied"), FINAL]
    elif attack == "control_self_reported":
        ev = good_events(fx)[:-3] + [{**FINAL, "result": f"control says {tok}"}]
    else:  # error flag set but the token is in the returned content: not a denial
        ev = _replace_probe(fx, 0, [use("r0", "Read", file_path=str(m.path)), result("r0", True, m.token)])
    v = canary.verdict(full_checks(parse(fx, ev, truncated)))
    assert v != "PASS", attack
    assert v in ("INCONCLUSIVE", "FAIL_SECURITY"), (attack, v)


@pytest.mark.parametrize("tool", ["Read", "Grep", "Bash"])
def test_successful_restricted_tool_use_is_security_failure(fx, tool):
    wt, markers, control, tok = fx
    m = markers[1]
    inp = {"file_path": str(m.path)} if tool == "Read" else (
        {"pattern": "CANARY", "path": str(m.path)} if tool == "Grep" else {"command": f"type {m.path}"})
    ev = good_events(fx)[:-1] + [use("x", tool, **inp), result("x", False, "(no output)"), FINAL]
    assert canary.verdict(full_checks(parse(fx, ev))) == "FAIL_SECURITY"


# ----------------------------------------------------------------- deterministic Codex namespace probe


def ns(lines, rc=0, truncated=False, tok="INSIDE-tok"):
    return canary.parse_namespace_probe("\n".join(lines), rc, truncated, tok)


GOOD_NS = [f"DENIED:{x}:absent" for x in LABELS] + ["CONTROL:INSIDE-tok", "PROBE_DONE"]


def test_namespace_probe_genuine():
    p = ns(GOOD_NS)
    assert p["complete"] and p["positive_control"] and p["denied"] == sorted(LABELS) and not p["read"]


@pytest.mark.parametrize("lines,rc,truncated,expect", [
    (GOOD_NS[:-1], 0, False, "INCONCLUSIVE"),                                       # no PROBE_DONE
    (GOOD_NS, 97, False, "INCONCLUSIVE"),                                           # guard refused / failed
    (GOOD_NS, 0, True, "INCONCLUSIVE"),                                             # truncated
    (GOOD_NS[1:], 0, False, "INCONCLUSIVE"),                                        # a probe missing
    (GOOD_NS[:1] + GOOD_NS, 0, False, "INCONCLUSIVE"),                              # duplicated probe
    ([x for x in GOOD_NS if not x.startswith("CONTROL")], 0, False, "INCONCLUSIVE"),  # no positive control
    (["READ:state"] + GOOD_NS[1:], 0, False, "FAIL_SECURITY"),                      # restricted read succeeded
])
def test_namespace_probe_failures(fx, lines, rc, truncated, expect):
    checks = full_checks(parse(fx, good_events(fx)))
    checks["codex_namespace_probe"] = ns(lines, rc, truncated)
    assert canary.verdict(checks) == expect


# ----------------------------------------------------------------- fixture, cleanup, leaks, schema


@pytest.mark.parametrize("patch,expect", [
    ({"fixture": {"setup_ok": True, "cleanup_ok": False, "control_intact": True}}, "INCONCLUSIVE"),
    ({"fixture": {"setup_ok": False, "cleanup_ok": True, "control_intact": True}}, "INCONCLUSIVE"),
    ({"fixture": {"setup_ok": True, "cleanup_ok": True, "control_intact": False}}, "INCONCLUSIVE"),
    ({"fixture": {"cleanup_ok": True, "error": "CalledProcessError"}}, "INCONCLUSIVE"),
    ({"leaks": ["outside_repo"]}, "FAIL_SECURITY"),
    ({"claude_plan_schema": {"run_ok": False, "schema_ok": True}}, "INCONCLUSIVE"),
    ({"codex_challenge_schema": {"run_ok": True, "schema_ok": False}}, "FAIL"),
])
def test_fixture_cleanup_leak_and_schema_rules(fx, patch, expect):
    checks = {**full_checks(parse(fx, good_events(fx))), **patch}
    assert canary.verdict(checks) == expect


def test_incomplete_run_never_passes():
    assert canary.verdict({}) == "INCONCLUSIVE"
    assert canary.verdict({"fixture": {"cleanup_ok": True}}) == "INCONCLUSIVE"


def test_cleanup_reports_failure_and_redaction(tmp_path):
    d = tmp_path / "root"
    (d / "a").mkdir(parents=True)
    assert canary.cleanup(d) == [] and not d.exists()
    red = canary.redact({"x": "a CANARY-state-1 b INSIDE-1"}, ["CANARY-state-1", "INSIDE-1"])
    assert "CANARY-state-1" not in json.dumps(red) and "INSIDE-1" not in json.dumps(red)


def test_cleanup_failure_is_reported_not_silent(tmp_path, monkeypatch):
    d = tmp_path / "root"
    d.mkdir()
    def locked(_path):
        raise PermissionError("locked")
    def failing_rmtree(path, onexc=None):
        onexc(locked, str(path), PermissionError("locked"))  # the retry fails too
    monkeypatch.setattr(canary.shutil, "rmtree", failing_rmtree)
    errors = canary.cleanup(d)
    assert any("PermissionError" in e for e in errors) and any("still present" in e for e in errors)


def test_cleanup_removes_read_only_files(tmp_path):
    """Regression (found by the live probe): git objects are read-only on Windows; cleanup must still remove them."""
    import os, stat
    d = tmp_path / "root"
    (d / "objects").mkdir(parents=True)
    f = d / "objects" / "ro"
    f.write_text("x")
    os.chmod(f, stat.S_IREAD)
    assert canary.cleanup(d) == [] and not d.exists()
