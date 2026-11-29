"""Trusted acceptance harness. Runs inside the HARNESS sandbox, which holds the supervisor's hidden tests and
never contains submission code.

Hidden tests import the project as usual (`from pricestats.risk import max_drawdown`); those imports resolve to
PROXY modules whose callables forward each call over the protocol stream to the submission's RPC server (via the
orchestrator broker). Assertions, expected values and the verdict therefore all live here; the submission can
only supply return values / exceptions.

A small `pytest` shim provides the subset hidden tests may use: approx, raises, fail, skip, mark.parametrize,
mark.skip. Usage: python3 harness.py <manifest.json>
manifest: {"packages": ["pricestats"], "tests": ["tests/acceptance_hidden/test_x.py", ...]}

Protocol (one JSON object per line): harness -> broker: {"id":..,"op":"call"|"describe",...} and finally
{"verdict": [...]}; broker -> harness: the server's reply for that id.
"""

from __future__ import annotations

import builtins
import importlib.abc
import importlib.machinery
import inspect
import json
import math
import os
import re
import sys
import traceback
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wire import decode, encode  # noqa: E402

_proto_out = None
_proto_in = None
_next_id = 0


class RemoteFailure(Exception):
    """The submission side failed to answer (crash, timeout, malformed reply)."""


def rpc(op: str, target: str, args=(), kwargs=None):
    global _next_id
    _next_id += 1
    rid = _next_id
    msg = {"id": rid, "op": op, "target": target}
    if op == "call":
        msg["args"] = encode(list(args))
        msg["kwargs"] = [[k, encode(v)] for k, v in (kwargs or {}).items()]
    _proto_out.write(json.dumps(msg, allow_nan=False) + "\n")
    _proto_out.flush()
    line = _proto_in.readline()
    if not line:
        raise RemoteFailure("submission channel closed")
    try:
        resp = json.loads(line)
    except json.JSONDecodeError:
        raise RemoteFailure("malformed reply from submission") from None
    if not isinstance(resp, dict) or resp.get("id") != rid:
        raise RemoteFailure("reply does not match request")
    return resp


_exc_cache: dict[str, type] = {}


def remote_exception_class(info: dict) -> type:
    name = str(info.get("type") or info.get("name") or "RemoteError")
    if info.get("builtin") and isinstance(getattr(builtins, name, None), type) \
            and issubclass(getattr(builtins, name), BaseException):
        return getattr(builtins, name)
    key = f"{info.get('module')}.{info.get('qualname') or name}"
    if key not in _exc_cache:
        _exc_cache[key] = type(name if name.isidentifier() else "RemoteError", (Exception,),
                               {"__module__": str(info.get("module") or "remote")})
    return _exc_cache[key]


class RemoteCallable:
    def __init__(self, target: str):
        self._target = target

    def __call__(self, *args, **kwargs):
        resp = rpc("call", self._target, args, kwargs)
        if "error" in resp:
            info = resp["error"] if isinstance(resp["error"], dict) else {}
            raise remote_exception_class(info)(str(info.get("message", "")))
        if "ok" not in resp:
            raise RemoteFailure("reply has no result")
        return decode(resp["ok"])

    def __repr__(self):
        return f"<remote {self._target}>"


class ProxyModule(types.ModuleType):
    def __init__(self, name: str):
        super().__init__(name)
        self.__path__ = []  # behaves as a package so submodules import through the finder

    def __getattr__(self, attr: str):
        if attr.startswith("__"):
            raise AttributeError(attr)
        target = f"{self.__name__}.{attr}"
        resp = rpc("describe", target)
        if "error" in resp:
            raise AttributeError(f"{target}: {resp['error'].get('message') if isinstance(resp['error'], dict) else ''}")
        d = resp.get("describe") or {}
        kind = d.get("kind")
        if kind == "module":
            mod = importlib.import_module(target)
        elif kind == "exception_class":
            mod = remote_exception_class({"type": d.get("name"), "module": d.get("module"),
                                          "qualname": d.get("qualname"), "builtin": d.get("builtin")})
        elif kind == "callable":
            mod = RemoteCallable(target)
        elif kind == "value":
            mod = decode(d.get("value"))
        else:
            raise AttributeError(target)
        object.__setattr__(self, attr, mod)
        return mod


class ProxyFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, packages: set[str]):
        self.packages = packages

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self.packages:
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec):
        return ProxyModule(spec.name)

    def exec_module(self, module):
        if "." not in module.__name__:
            return
        # Submodule must exist on the submission side.
        parent, _, leaf = module.__name__.rpartition(".")
        resp = rpc("describe", module.__name__)
        if "error" in resp or (resp.get("describe") or {}).get("kind") != "module":
            raise ImportError(f"No module named {module.__name__!r} in the submission")


# ---------------------------------------------------------------- pytest shim


class Skipped(Exception):
    pass


class Failed(AssertionError):
    pass


class _Approx:
    def __init__(self, expected, rel=None, abs=None):
        self.expected, self.rel, self.abs = expected, rel, abs

    def _close(self, a, b) -> bool:
        if isinstance(b, (list, tuple)):
            return isinstance(a, (list, tuple)) and len(a) == len(b) and all(self._close(x, y) for x, y in zip(a, b))
        if isinstance(b, dict):
            return isinstance(a, dict) and a.keys() == b.keys() and all(self._close(a[k], b[k]) for k in b)
        if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            return a == b
        if math.isnan(b):
            return False
        if math.isinf(b) or math.isinf(a):
            return a == b
        rel = 1e-6 if self.rel is None else self.rel
        ab = 1e-12 if self.abs is None else self.abs
        return abs(a - b) <= max(rel * abs(b), ab)

    def __eq__(self, actual):
        return self._close(actual, self.expected)

    def __repr__(self):
        return f"approx({self.expected!r})"


class _Raises:
    def __init__(self, exc, match=None):
        self.exc, self.match = exc, match
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            raise Failed(f"DID NOT RAISE {self.exc}")
        if not issubclass(et, self.exc):
            return False
        if self.match and not re.search(self.match, str(ev)):
            raise Failed(f"exception message {str(ev)!r} does not match {self.match!r}")
        self.value = ev
        return True


def _raises(exc, *args, match=None, **kwargs):
    if args and callable(args[0]):
        with _Raises(exc, match):
            args[0](*args[1:], **kwargs)
        return None
    return _Raises(exc, match)


class _Mark:
    @staticmethod
    def parametrize(names, values, ids=None):
        def deco(fn):
            fn.__dict__.setdefault("_orch_params", []).append((names, list(values), ids))
            return fn
        return deco

    @staticmethod
    def skip(reason=""):
        def deco(fn):
            fn._orch_skip = reason or "skipped"
            return fn
        return deco if not callable(reason) else deco(reason)

    def __getattr__(self, name):  # unknown marks are inert
        return lambda *a, **k: (lambda fn: fn) if not (a and callable(a[0]) and len(a) == 1) else a[0]


def _make_pytest_module() -> types.ModuleType:
    m = types.ModuleType("pytest")
    m.approx = lambda expected, rel=None, abs=None: _Approx(expected, rel, abs)
    m.raises = _raises
    m.fail = lambda msg="": (_ for _ in ()).throw(Failed(msg))
    m.skip = lambda msg="": (_ for _ in ()).throw(Skipped(msg))
    m.mark = _Mark()
    return m


# ---------------------------------------------------------------- runner


def _expand(fn):
    params = getattr(fn, "_orch_params", None)
    if not params:
        return [("", {})]
    cases = [("", {})]
    for names, values, ids in params:
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
        new = []
        for cid, kw in cases:
            for i, val in enumerate(values):
                vals = val if len(names) > 1 else (val,)
                label = ids[i] if ids else "-".join(repr(v)[:20] for v in vals)
                new.append((f"{cid}-{label}" if cid else str(label), {**kw, **dict(zip(names, vals))}))
        cases = new
    return cases


def _run_one(fn, kwargs) -> tuple[str, str]:
    if getattr(fn, "_orch_skip", None):
        return "skipped", fn._orch_skip
    target = getattr(fn, "__func__", fn)
    if inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target) or inspect.isgeneratorfunction(target):
        # Their bodies would not run by calling them: never report an unexecuted test as passed.
        return "failed", "unsupported test type (async/generator test bodies are not executed by this harness)"
    try:
        result = fn(**kwargs)
        if inspect.isawaitable(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
            close = getattr(result, "close", None)
            if close:
                close()
            return "failed", "test returned an awaitable/generator instead of running its assertions"
        return "passed", ""
    except Skipped as e:
        return "skipped", str(e)
    except (AssertionError, Failed) as e:
        return "failed", (str(e) or "assertion failed")[:1500] + "\n" + traceback.format_exc(limit=3)[-1500:]
    except Exception as e:  # noqa: BLE001
        return "failed", f"{type(e).__name__}: {e}"[:1500] + "\n" + traceback.format_exc(limit=3)[-1500:]


def main() -> None:
    global _proto_out, _proto_in
    manifest = json.load(open(sys.argv[1], encoding="utf-8"))
    _proto_out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)  # test prints go to stderr, never into the protocol stream
    sys.stdout = sys.stderr
    _proto_in = sys.stdin
    sys.modules["pytest"] = _make_pytest_module()
    sys.meta_path.insert(0, ProxyFinder(set(manifest["packages"])))
    results = []
    for rel in manifest["tests"]:
        stem = os.path.splitext(os.path.basename(rel))[0]
        mod = types.ModuleType(stem)
        mod.__file__ = os.path.abspath(rel)
        try:
            code = compile(open(rel, encoding="utf-8").read(), rel, "exec")
            exec(code, mod.__dict__)
        except BaseException as e:  # noqa: BLE001 - a module that fails to import fails all its tests
            results.append({"module": stem, "name": "<module>", "outcome": "error",
                            "detail": f"{type(e).__name__}: {e}"[:1500]})
            continue
        for name, obj in list(mod.__dict__.items()):
            if name.startswith("test") and callable(obj) and isinstance(obj, types.FunctionType):
                for cid, kw in _expand(obj):
                    outcome, detail = _run_one(obj, kw)
                    results.append({"module": stem, "name": name, "case": cid, "outcome": outcome, "detail": detail})
            elif name.startswith("Test") and isinstance(obj, type):
                for mname in dir(obj):
                    if mname.startswith("test") and callable(getattr(obj, mname)):
                        meth = getattr(obj, mname)
                        for cid, kw in _expand(meth):
                            try:
                                bound = getattr(obj(), mname)
                                outcome, detail = _run_one(bound, kw)
                            except Exception as e:  # noqa: BLE001
                                outcome, detail = "failed", f"{type(e).__name__}: {e}"
                            results.append({"module": stem, "name": f"{name}.{mname}", "case": cid,
                                            "outcome": outcome, "detail": detail})
    _proto_out.write(json.dumps({"verdict": results}) + "\n")
    _proto_out.flush()


if __name__ == "__main__":
    main()
