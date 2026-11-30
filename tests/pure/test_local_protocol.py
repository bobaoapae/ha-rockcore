"""Tests of the MQTT payload parser, with payloads captured on the reference plant."""

from __future__ import annotations

import pytest

from _load import load

proto = load("local_protocol")

LIVE = (
    b'{"meta":{"expire":90,"t":1795988803291},"data":[{"k":"pa1","v":29},{"k":"pa2","v":74},'
    b'{"k":"pb1","v":22},{"k":"pb2","v":74},{"k":"pc1","v":17},{"k":"pc2","v":73},'
    b'{"k":"pd1","v":17},{"k":"pd2","v":73},{"k":"p1","v":221},{"k":"p2","v":6001},'
    b'{"k":"p3","v":0},{"k":"p4","v":53},{"k":"p7","v":94},{"k":"p8","v":0}]}'
)
ENERGY = (
    b'{"meta":{"expire":900,"t":1795988857291},"data":[{"k":"p5","v":88},{"k":"p6","v":809588},'
    b'{"k":"pa3","v":191784},{"k":"pb3","v":235612},{"k":"pc3","v":157036},{"k":"pd3","v":225156}]}'
)
BOOT = (
    b'{"meta":{"expire":30,"t":28000},"data":[{"k":"g1","v":"2"},{"k":"g2","v":"869"},'
    b'{"k":"g3","v":"221"},{"k":"g4","v":"129"},{"k":"g5","v":"320"},{"k":"g6","v":"1"},'
    b'{"k":"g7","v":"2500"},{"k":"g8","v":"76"}]}'
)
FAULT = (
    b'{"meta":{"expire":30,"t":1795990317185},"data":[{"k":"f1","v":"1"},{"k":"fa3","v":"1"},'
    b'{"k":"fb3","v":"1"},{"k":"fc3","v":"1"},{"k":"fd3","v":"1"}]}'
)
# Captured verbatim from 062025121158: a live message, UART chatter, a fault message.
TWO_WITH_JUNK = bytes.fromhex(
    "7b226d657461223a7b22657870697265223a39302c2274223a313739353938393938373931307d2c2264617461"
    "223a5b7b226b223a22706131222c2276223a307d2c7b226b223a22706132222c2276223a37387d2c7b226b223a"
    "22706231222c2276223a307d2c7b226b223a22706232222c2276223a37387d2c7b226b223a22706331222c2276"
    "223a307d2c7b226b223a22706332222c2276223a37377d2c7b226b223a22706431222c2276223a307d2c7b226b"
    "223a22706432222c2276223a37377d2c7b226b223a227031222c2276223a3231397d2c7b226b223a227032222c"
    "2276223a363030327d2c7b226b223a227033222c2276223a307d2c7b226b223a227034222c2276223a33397d2c"
    "7b226b223a227037222c2276223a32317d2c7b226b223a227038222c2276223a317d5d7d48463432423641542b"
    "53454e443d36380d7b226d657461223a7b22657870697265223a33302c2274223a313739353938393938373137"
    "377d2c2264617461223a5b7b226b223a226631222c2276223a2230227d5d7d"
)
JUNK_ONLY = bytes.fromhex("48463432423641542b53454e443d3330360d")


def test_client_id_for_serial() -> None:
    assert proto.client_id_for_serial("012025121208") == "062025121208"
    assert proto.client_id_for_serial(" 012025120782 ") == "062025120782"


def test_client_id_from_topic() -> None:
    assert proto.client_id_from_topic("jowoiot/toServer/v2/062025121208") == "062025121208"
    assert proto.client_id_from_topic("jowoiot/toEdge/062025121208") is None
    assert proto.client_id_from_topic("jowoiot/toServer/v2/") is None


@pytest.mark.parametrize(
    ("payload", "kind"),
    [
        (LIVE, proto.KIND_LIVE),
        (ENERGY, proto.KIND_ENERGY),
        (BOOT, proto.KIND_BOOT),
        (FAULT, proto.KIND_FAULT),
    ],
)
def test_classify(payload: bytes, kind: str) -> None:
    (values,) = proto.parse_payload(payload)
    assert proto.classify(values) == kind


def test_parse_live_values() -> None:
    (values,) = proto.parse_payload(LIVE)
    assert values["pa1"] == 29
    assert proto.input_voltage(values[proto.input_key(1, 2)]) == 37.0
    assert proto.grid_frequency(values["p2"]) == pytest.approx(60.01)
    assert values["p1"] == 221
    assert values["p4"] == 53
    assert values["p7"] == 94


def test_parse_boot_strings() -> None:
    (values,) = proto.parse_payload(BOOT)
    assert values["g2"] == "869"
    assert proto.as_number(values["g7"]) == 2500.0


def test_two_documents_and_junk_in_one_payload() -> None:
    documents = proto.parse_payload(TWO_WITH_JUNK)
    assert [proto.classify(doc) for doc in documents] == [proto.KIND_LIVE, proto.KIND_FAULT]
    assert documents[0]["p8"] == 1
    assert documents[1] == {"f1": "0"}


@pytest.mark.parametrize(
    "payload",
    [JUNK_ONLY, b"", b"{", b'{"meta":{}}', b"not json {also not", b'{"data":"x"}', b"\xff\xfe{"],
)
def test_garbage_yields_nothing(payload: bytes) -> None:
    assert proto.parse_payload(payload) == []


def test_junk_before_document() -> None:
    assert proto.parse_payload(JUNK_ONLY + ENERGY)[0]["p6"] == 809588


def test_str_payload() -> None:
    assert proto.parse_payload(LIVE.decode())[0]["pa1"] == 29


def test_input_current() -> None:
    assert proto.input_current(29, 37.0) == pytest.approx(29 / 37)
    assert proto.input_current(5, 0.0) == 0.0
    assert proto.input_current(None, 37.0) is None
    assert proto.input_current(5, None) is None


def test_unknown_kind() -> None:
    assert proto.classify({"zz": 1}) == proto.KIND_UNKNOWN
