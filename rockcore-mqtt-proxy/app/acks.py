"""Application acks the cloud sends to the modules, reproduced for local mode."""

from __future__ import annotations

import json
import re

_FAULT_KEY = re.compile(r"^f(1|[a-d]3)$")
_BOOT_KEY = re.compile(r"^g\d+$")


def extract_json_objects(payload: bytes) -> list[dict]:
    """Return every balanced {...} object in the payload that parses as JSON.

    The modules sometimes leak UART noise into the payload
    ("HF42B6AT+SEND=306\r" alone, or two JSON documents around it).
    """
    text = payload.decode("utf-8", errors="replace")
    out: list[dict] = []
    depth, start, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"' and depth:
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start : i + 1])
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    return out


def _items(obj: dict) -> list[tuple[str, object]]:
    data = obj.get("data")
    if not isinstance(data, list):
        return []
    return [(str(d.get("k")), d.get("v")) for d in data if isinstance(d, dict) and "k" in d]


def build_acks(objects: list[dict], now_ms: int) -> list[dict]:
    """Build register/save/err acks for the given upstream messages."""
    acks: list[dict] = []
    for obj in objects:
        items = _items(obj)
        if not items:
            continue
        values = dict(items)
        meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
        trecv = meta.get("t", 0)

        def ack(kind: str, value: object) -> dict:
            return {"type": kind, "value": str(value), "tsend": now_ms, "trecv": trecv, "interval": 30}

        if any(_BOOT_KEY.match(k) for k in values):
            acks.append(ack("register", values.get("g7", "")))
        if "p6" in values:
            acks.append(ack("save", values["p6"]))
        faults = [v for k, v in items if _FAULT_KEY.match(k)]
        if faults:
            acks.append(ack("err", faults[0]))
    return acks
