"""JSON wire codec shared by the trusted harness and the submission RPC server (stdlib only).

Only plain data crosses the boundary: None/bool/int/float/str, lists, tuples, dicts, sets, bytes and
materialised iterators. Anything else coming back from the submission becomes an `Opaque` placeholder that
compares unequal to everything, so an untrusted object can never masquerade as a trusted value.
"""

from __future__ import annotations

import base64
import math

MAX_DEPTH = 64
MAX_ITEMS = 1_000_000


class Opaque:
    __slots__ = ("type_name", "text")

    def __init__(self, type_name: str, text: str):
        self.type_name = type_name
        self.text = text

    def __eq__(self, other):  # never equal to a trusted value
        return False

    def __hash__(self):
        return id(self)

    def __repr__(self):
        return f"<opaque {self.type_name}: {self.text[:120]}>"


def encode(v, depth: int = 0):
    if depth > MAX_DEPTH:
        raise ValueError("value nested too deeply")
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if math.isfinite(v):
            return v
        return {"__float__": repr(v)}
    if isinstance(v, list):
        return [encode(x, depth + 1) for x in v]
    if isinstance(v, tuple):
        return {"__tuple__": [encode(x, depth + 1) for x in v]}
    if isinstance(v, (set, frozenset)):
        return {"__set__": [encode(x, depth + 1) for x in v]}
    if isinstance(v, dict):
        return {"__dict__": [[encode(k, depth + 1), encode(x, depth + 1)] for k, x in v.items()]}
    if isinstance(v, (bytes, bytearray)):
        return {"__bytes__": base64.b64encode(bytes(v)).decode()}
    if hasattr(v, "__iter__") and hasattr(v, "__next__"):  # generators / iterators: materialise (bounded)
        items = []
        for x in v:
            items.append(encode(x, depth + 1))
            if len(items) > MAX_ITEMS:
                raise ValueError("iterator too long")
        return {"__iter__": items}
    try:  # numpy-style scalars expose .item()
        item = v.item()
        if isinstance(item, (int, float, bool)):
            return encode(item, depth + 1)
    except Exception:
        pass
    return {"__opaque__": type(v).__name__, "repr": repr(v)[:500]}


def decode(v, depth: int = 0):
    if depth > MAX_DEPTH:
        raise ValueError("value nested too deeply")
    if isinstance(v, list):
        return [decode(x, depth + 1) for x in v]
    if isinstance(v, dict):
        if len(v) == 1 or "__opaque__" in v:
            (k, x), = list(v.items())[:1]
            if k == "__tuple__":
                return tuple(decode(i, depth + 1) for i in x)
            if k == "__set__":
                return set(decode(i, depth + 1) for i in x)
            if k == "__dict__":
                return {decode(a, depth + 1): decode(b, depth + 1) for a, b in x}
            if k == "__bytes__":
                return base64.b64decode(x)
            if k == "__iter__":
                return iter([decode(i, depth + 1) for i in x])
            if k == "__float__":
                return float(x)
            if k == "__opaque__":
                return Opaque(str(v.get("__opaque__")), str(v.get("repr", "")))
        raise ValueError(f"unexpected object on the wire: {list(v)[:3]}")
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    raise ValueError(f"unexpected wire type {type(v).__name__}")
