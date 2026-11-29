"""Stream decoder and builders against real captured frames."""

import json

import pytest
from conftest import FIXTURES, fixture_bytes

from app import mqtt_codec as mc
from app.acks import build_acks, extract_json_objects

CONNECT_RAW = bytes.fromhex(
    "102800044d51545404c2003c000c3036323032353132313230380006636c69656e740006636c69656e74")


def test_connect_real_frame():
    pkts = mc.StreamDecoder().feed(CONNECT_RAW)
    assert len(pkts) == 1 and pkts[0].type == mc.CONNECT and pkts[0].raw == CONNECT_RAW
    info = mc.parse_connect(pkts[0].body)
    assert info["client_id"] == "062025121208"
    assert info["keepalive"] == 60 and info["user"] == "client" and info["password"] == "client"


def test_builder_matches_module_connect():
    assert mc.build_connect("062025121208", "client", "client", 60) == CONNECT_RAW


@pytest.mark.parametrize("name", ["upstream_session.hex", "downstream_session.hex"])
def test_capture_one_byte_at_a_time_equals_whole(name):
    data = fixture_bytes(name)
    whole = mc.StreamDecoder().feed(data)
    dec = mc.StreamDecoder()
    split = [p for i in range(len(data)) for p in dec.feed(data[i:i + 1])]
    assert [p.raw for p in split] == [p.raw for p in whole]
    assert b"".join(p.raw for p in whole) == data
    assert len(whole) >= 3


def test_upstream_capture_content():
    pkts = mc.StreamDecoder().feed(fixture_bytes("upstream_session.hex"))
    assert pkts[0].type == mc.CONNECT
    pubs = [mc.parse_publish(p.flags, p.body) for p in pkts if p.type == mc.PUBLISH]
    assert pubs and all(t.startswith("jowoiot/toServer/v2/06") and q == 1 for t, q, _, _ in pubs)
    subs = [mc.parse_subscribe(p.body) for p in pkts if p.type == mc.SUBSCRIBE]
    assert subs[0][1][0][0].startswith("jowoiot/toEdge/06")


def test_many_packets_in_one_chunk_and_partial_tail():
    chunk = mc.build_puback(1) + mc.PINGREQ_BYTES + mc.build_publish("a/b", b"x" * 300, 1, 7)
    dec = mc.StreamDecoder()
    pkts = dec.feed(chunk + b"\x30\x05\x00")
    assert [p.type for p in pkts] == [mc.PUBACK, mc.PINGREQ, mc.PUBLISH]
    assert mc.parse_publish(pkts[2].flags, pkts[2].body) == ("a/b", 1, 7, b"x" * 300)
    assert dec.feed(b"\x01a12") [0].raw == b"\x30\x05\x00\x01a12"


@pytest.mark.parametrize("bad", [b"\x00\x00", b"\xf0\x00", b"\x30\xff\xff\xff\x7f"])
def test_desync(bad):
    with pytest.raises(mc.DesyncError):
        mc.StreamDecoder().feed(bad)


def test_garbage_payloads():
    samples = json.loads((FIXTURES / "garbage_payloads.json").read_text())
    alone = bytes.fromhex(samples[0]["hex"])
    assert extract_json_objects(alone) == []
    for s in samples[1:]:
        objs = extract_json_objects(bytes.fromhex(s["hex"]))
        assert len(objs) >= 1 and all("data" in o for o in objs)
    mixed = b'{"meta":{"t":1},"data":[{"k":"p6","v":5}]}HF42B6AT+SEND=68\r{"meta":{"t":2},"data":[{"k":"f1","v":"1"}]}'
    objs = extract_json_objects(mixed)
    assert len(objs) == 2
    acks = build_acks(objs, 99)
    assert acks == [
        {"type": "save", "value": "5", "tsend": 99, "trecv": 1, "interval": 30},
        {"type": "err", "value": "1", "tsend": 99, "trecv": 2, "interval": 30},
    ]


def test_register_ack():
    g = b'{"meta":{"expire":30,"t":18000},"data":[{"k":"g1","v":"1"},{"k":"g2","v":"869"},{"k":"g7","v":"2500"}]}'
    assert build_acks(extract_json_objects(g), 5) == [
        {"type": "register", "value": "2500", "tsend": 5, "trecv": 18000, "interval": 30}]
    periodic = b'{"meta":{"t":1},"data":[{"k":"pa1","v":14},{"k":"p1","v":218}]}'
    assert build_acks(extract_json_objects(periodic), 5) == []
