"""Submission-side RPC server. Runs inside the SUBMISSION sandbox next to the untrusted code.

It is not trusted (the submission can modify or replace it); its only power is answering calls, and every answer
is just data that the trusted harness judges. Usage: python3 rpc_server.py <pkg>[,<pkg>...]

Protocol: one JSON object per line.
  in : {"id": n, "op": "call", "target": "pkg.mod.fn", "args": [...], "kwargs": [[k, v], ...]}
       {"id": n, "op": "describe", "target": "pkg.mod.name"}
  out: {"id": n, "ok": <value>} | {"id": n, "error": {...}} | {"id": n, "describe": {...}}
"""

from __future__ import annotations

import builtins
import importlib
import inspect
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wire import decode, encode  # noqa: E402


def resolve(target: str, packages: set[str]):
    parts = target.split(".")
    if not parts or parts[0] not in packages or any(not p.isidentifier() or p.startswith("__") for p in parts):
        raise LookupError(f"target {target!r} not allowed")
    obj = None
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
            rest = parts[i:]
            break
        except ImportError:
            continue
    if obj is None:
        raise LookupError(f"cannot import {target!r}")
    for name in rest:
        obj = getattr(obj, name)
    return obj


def err_info(exc: BaseException) -> dict:
    t = type(exc)
    return {"type": t.__name__, "module": t.__module__, "qualname": t.__qualname__,
            "builtin": t.__module__ == "builtins" and isinstance(getattr(builtins, t.__name__, None), type),
            "message": str(exc)[:2000]}


def describe(obj) -> dict:
    if inspect.ismodule(obj):
        return {"kind": "module"}
    if inspect.isclass(obj) and issubclass(obj, BaseException):
        return {"kind": "exception_class", "name": obj.__name__, "module": obj.__module__,
                "qualname": obj.__qualname__,
                "builtin": obj.__module__ == "builtins"}
    if callable(obj):
        return {"kind": "callable"}
    return {"kind": "value", "value": encode(obj)}


def main() -> None:
    packages = set(sys.argv[1].split(",")) if len(sys.argv) > 1 else set()
    sys.path.insert(0, os.getcwd())
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)  # submission prints go to stderr, never into the protocol stream
    sys.stdout = sys.stderr
    for line in sys.stdin:
        try:
            req = json.loads(line)
            rid = req["id"]
        except Exception:
            continue
        try:
            obj = resolve(req["target"], packages)
            if req.get("op") == "describe":
                resp = {"id": rid, "describe": describe(obj)}
            else:
                args = decode(req.get("args", []))
                kwargs = {k: decode(v) for k, v in req.get("kwargs", [])}
                resp = {"id": rid, "ok": encode(obj(*args, **kwargs))}
        except BaseException as exc:  # noqa: BLE001 - everything becomes data for the harness to judge
            resp = {"id": rid, "error": err_info(exc)}
        proto.write(json.dumps(resp, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
