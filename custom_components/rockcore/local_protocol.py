"""Pure helpers for the MQTT protocol spoken by the Rockcore Wi-Fi modules.

Nothing here imports Home Assistant, so it can be tested with plain pytest.

Each microinverter carries an HF-LPT270 Wi-Fi module that connects to an MQTT
3.1.1 broker with the client id ``06`` + the printed serial without its first
two digits (``012025121208`` -> ``062025121208``). It publishes QoS 1 on
``jowoiot/toServer/v2/<client id>`` a JSON document shaped like::

    {"meta": {"expire": 90, "t": 1795988803291},
     "data": [{"k": "pa1", "v": 29}, {"k": "pa2", "v": 74}, ...]}

Four kinds of message were observed:

* **live**, every 30 s: ``pa1..pd1`` (W of each PV input), ``pa2..pd2`` (twice
  the input voltage), ``p1`` (grid V), ``p2`` (grid Hz x 100), ``p4`` (deg C),
  ``p7`` (Wi-Fi %), plus ``p3``/``p8`` of unknown meaning;
* **energy**, every ~10 min: ``p5`` (AC W), ``p6`` (lifetime Wh, which goes
  back when the module reboots) and ``pa3..pd3`` (lifetime Wh of each input);
* **boot**: ``g1..g8`` as strings, ``g2`` being the firmware and ``g7`` the
  nominal power;
* **fault**: ``f1`` and/or ``fa3..fd3`` with "0"/"1".

The module's UART bridge sometimes leaks AT chatter into the payload, either
alone (``HF42B6AT+SEND=306\r``) or between two JSON documents of the same
PUBLISH, so :func:`parse_payload` scans for every decodable object.
"""

from __future__ import annotations

import json
from typing import Any, Final

TOPIC_PREFIX: Final = "jowoiot/toServer/v2/"
TOPIC_SUBSCRIBE: Final = TOPIC_PREFIX + "+"

#: Letters of the PV inputs in the key names (``pa1`` is input 1's power).
INPUT_LETTERS: Final = "abcd"
INPUT_COUNT: Final = len(INPUT_LETTERS)

KIND_LIVE: Final = "live"
KIND_ENERGY: Final = "energy"
KIND_BOOT: Final = "boot"
KIND_FAULT: Final = "fault"
KIND_UNKNOWN: Final = "unknown"

_DECODER = json.JSONDecoder()


def client_id_for_serial(serial: str) -> str:
    """Return the MQTT client id a module uses for a printed serial number."""
    serial = str(serial).strip()
    return "06" + serial[2:]


def client_id_from_topic(topic: str) -> str | None:
    """Extract the client id from an upstream topic, or None for other topics."""
    if not topic.startswith(TOPIC_PREFIX):
        return None
    client_id = topic[len(TOPIC_PREFIX) :]
    return client_id or None


def _values(document: Any) -> dict[str, Any] | None:
    """Flatten the ``data`` list of one document into a ``{k: v}`` dict."""
    if not isinstance(document, dict):
        return None
    data = document.get("data")
    if not isinstance(data, list):
        return None
    values: dict[str, Any] = {}
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("k"), str):
            values[item["k"]] = item.get("v")
    return values or None


def parse_payload(payload: bytes | str) -> list[dict[str, Any]]:
    """Return the ``{k: v}`` dict of every valid document found in a payload.

    Garbage around or between the documents is skipped; a payload with no
    usable document yields an empty list.
    """
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    else:
        text = payload
    found: list[dict[str, Any]] = []
    pos = 0
    while True:
        start = text.find("{", pos)
        if start < 0:
            break
        try:
            document, end = _DECODER.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        values = _values(document)
        if values is not None:
            found.append(values)
        pos = end
    return found


def classify(values: dict[str, Any]) -> str:
    """Tell which kind of message a ``{k: v}`` dict is."""
    keys = set(values)
    if keys & {"p5", "p6"} or any(f"p{letter}3" in keys for letter in INPUT_LETTERS):
        return KIND_ENERGY
    if "p1" in keys or any(f"p{letter}1" in keys for letter in INPUT_LETTERS):
        return KIND_LIVE
    if any(key.startswith("g") and key[1:].isdigit() for key in keys):
        return KIND_BOOT
    if "f1" in keys or any(f"f{letter}3" in keys for letter in INPUT_LETTERS):
        return KIND_FAULT
    return KIND_UNKNOWN


def as_number(value: Any) -> float | None:
    """Coerce a protocol value (int, float or numeric string) to a float."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def input_key(index: int, field: int) -> str:
    """Key of a PV input field: ``input_key(1, 1)`` is ``pa1`` (1-based index)."""
    return f"p{INPUT_LETTERS[index - 1]}{field}"


def input_voltage(raw: Any) -> float | None:
    """``paN2`` is twice the input voltage."""
    number = as_number(raw)
    return None if number is None else number / 2


def grid_frequency(raw: Any) -> float | None:
    """``p2`` is the grid frequency in hundredths of a hertz."""
    number = as_number(raw)
    return None if number is None else number / 100


def input_current(power: Any, voltage: float | None) -> float | None:
    """Input current derived from its power and voltage (0 when V is 0)."""
    watts = as_number(power)
    if watts is None or voltage is None:
        return None
    if voltage <= 0:
        return 0.0
    return watts / voltage
