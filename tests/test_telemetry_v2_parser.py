# -*- coding: utf-8 -*-
"""Telemetria v2 — codec e parser (§2, §5–§7, §12). Dados SINTÉTICOS controlados."""
import os
import random
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
sys.path.insert(0, os.path.dirname(__file__))

from telemetry_v2 import (crc16_ccitt_false, decode_v2_frame, encode_rx, encode_state, encode_event,  # noqa: E402
                          LEN_RX, LEN_EVENT, state_len_for, TYPE_RX, TYPE_STATE, TYPE_EVENT,
                          EV_TX_FAIL, EV_BOOT, EV_MARK, V2_MAGIC)
from binary_protocol import (BinaryStreamParser, encode_binary_tdoa_frame,  # noqa: E402
                             encode_binary_mini_frame)


def kinds(items):
    return [k for k, _ in items]


# ------------------------------ CRC e layouts --------------------------------
def test_crc_reference_vector():
    assert crc16_ccitt_false(b"123456789") == 0x29B1          # §2


def test_lengths_rx_event_state():
    assert len(encode_rx(4, 0, 1, 10)) == LEN_RX == 45
    assert len(encode_event(4, 0, EV_MARK, args={"tag": 7})) == LEN_EVENT == 52
    for n in (1, 6, 14):
        assert len(encode_state(4, 0, n_slots=n)) == state_len_for(n) == 232 + 20 * n
    assert state_len_for(6) == 352


def test_rx_roundtrip_fields_and_offsets():
    raw = encode_rx(0x0004, 0x1234, 0x0001, 0xDEADBEEF, flags=0x1F, reject=0, master=1, epoch=7,
                    round_=9, tof_dtu=-5, rx_dw=0xFFFFFFFFFE, tl=123456, tg=654321)
    assert raw[0] == V2_MAGIC and raw[3] == 0x13
    assert struct.unpack_from("<H", raw, 1)[0] == 45
    assert struct.unpack_from("<H", raw, 6)[0] == 0x1234                  # frame_seq offset 6
    assert struct.unpack_from("<I", raw, 12)[0] == 0xDEADBEEF             # beacon_seq offset 12
    fr = decode_v2_frame(raw)
    assert fr is not None and fr.frame_type == TYPE_RX and fr.node == 4 and fr.frame_seq == 0x1234
    f = fr.fields
    assert (f["emitter"], f["beacon_seq"], f["rx_dw"], f["tl"], f["tg"], f["tof_dtu"]) == \
        (1, 0xDEADBEEF, 0xFFFFFFFFFE, 123456, 654321, -5)
    assert f["seq_present"] and f["dist_valida"] and f["modelo_valido"] and f["flag_lider"]
    assert fr.reserved_violations == []


def test_state_roundtrip_table_and_counters():
    tab = [{"emitter": k + 1, "seg": k, "decoded_k": 10 * k, "valid_k": 10 * k, "reported_k": k,
            "last_seq_k": 100 + k} for k in range(6)]
    raw = encode_state(2, 77, n_slots=6, values={"tl": 2 ** 40, "boot_nonce": 0xCAFEBABE,
                                                 "tx_started": 5, "beacon_seq_last": 5,
                                                 "uart_frames": 77, "anchor_dw": 2 ** 39,
                                                 "anchor_spread_us": 12}, table=tab)
    fr = decode_v2_frame(raw)
    f = fr.fields
    assert fr.frame_type == TYPE_STATE and f["n_slots"] == 6 and len(f["tabela"]) == 6
    assert f["tl"] == 2 ** 40 and f["boot_nonce"] == 0xCAFEBABE and f["uart_frames"] == 77
    assert f["anchor_dw"] == 2 ** 39 and f["anchor_spread_us"] == 12
    assert f["tabela"][3] == {"emitter": 4, "seg": 3, "decoded_k": 30, "valid_k": 30,
                              "reported_k": 3, "last_seq_k": 103}


def test_event_tx_fail_args():
    raw = encode_event(1, 3, EV_TX_FAIL, event_seq=9, cause=3,
                       args={"beacon_seq": 2438, "suppressed": 2, "sys_status_lo": 0x10,
                             "sched_dw": 0x123456789A})
    f = decode_v2_frame(raw).fields
    assert f["type"] == EV_TX_FAIL and f["cause"] == 3 and f["event_seq"] == 9
    assert f["args"] == {"beacon_seq": 2438, "suppressed": 2, "sys_status_lo": 0x10,
                         "sched_dw": 0x123456789A}


# ------------------------------ Parser §12 -----------------------------------
def test_parser_v2_and_legacy_and_ascii_interleaved():
    p = BinaryStreamParser()
    s = (b"[TL:1.0s] boot\n" + encode_rx(4, 0, 1, 10) + encode_binary_tdoa_frame(5, 1.5) +
         b"texto" + encode_event(4, 1, EV_MARK, args={"tag": 1}) +
         encode_binary_mini_frame(4, 6, 1.0, 10, 20) + encode_state(4, 2, n_slots=6) + b"fim\n")
    out = list(p.feed(s))
    assert kinds(out) == ["ascii", "v2", "binary", "ascii", "v2", "mini", "v2", "ascii"]
    assert out[1][1].t_host_ns is not None
    assert p.v2_counters() == {"v2_candidates": 3, "v2_struct_reject": 0, "v2_crc_fail": 0,
                               "v2_frames_ok": 3}


def test_parser_byte_by_byte_and_incomplete_wait():
    p = BinaryStreamParser()
    raw = encode_state(4, 0, n_slots=14)
    out = []
    for i, b in enumerate(raw):
        res = list(p.feed(bytes([b])))
        if i < len(raw) - 1:
            assert res == []                              # frame incompleto: espera
        out += res
    assert kinds(out) == ["v2"] and out[0][1].length == 512


def test_parser_crc_failure_advances_one_byte_and_recovers():
    p = BinaryStreamParser()
    bad = bytearray(encode_rx(4, 0, 1, 10))
    bad[20] ^= 0x01
    good = encode_rx(4, 1, 1, 11)
    out = list(p.feed(bytes(bad) + good))
    v2 = [x for k, x in out if k == "v2"]
    assert [x.frame_seq for x in v2] == [1]
    assert p.v2_crc_fail == 1 and p.v2_frames_ok == 1


@pytest.mark.parametrize("mutate", ["version", "type", "len_rx", "len_state", "nslots"])
def test_parser_structural_rejects(mutate):
    p = BinaryStreamParser()
    if mutate == "version":
        raw = bytearray(encode_rx(4, 0, 1, 10)); raw[3] = 0x12
    elif mutate == "type":
        raw = bytearray(encode_rx(4, 0, 1, 10)); raw[3] = 0x43
    elif mutate == "len_rx":
        raw = bytearray(encode_rx(4, 0, 1, 10)); raw[1] = 46
    elif mutate == "len_state":
        raw = bytearray(encode_state(4, 0, n_slots=6)); struct.pack_into("<H", raw, 1, 353)
    else:
        raw = bytearray(encode_state(4, 0, n_slots=6)); raw[60] = 7   # n_slots incoerente com len
    out = list(p.feed(bytes(raw) + encode_rx(4, 9, 1, 99)))
    assert [x.frame_seq for k, x in out if k == "v2"] == [9]
    assert p.v2_struct_reject >= 1 and p.v2_frames_ok == 1


def test_parser_resyncs_after_arbitrary_corruption_within_bound():
    """§12: depois de qualquer corrupção, realinha em ≤ 512 + 352 B; frames íntegros seguintes lidos."""
    rnd = random.Random(1234)
    frames = [encode_rx(4, i, 1, 100 + i) for i in range(200)]
    stream = bytearray(b"".join(frames))
    for _ in range(40):                                # corrupção pontual
        stream[rnd.randrange(len(stream))] ^= rnd.randrange(1, 256)
    p = BinaryStreamParser()
    out = [x for k, x in p.feed(bytes(stream)) if k == "v2"]
    good = {decode_v2_frame(f).frame_seq for f in frames}
    got = {x.frame_seq for x in out}
    assert got <= good                                  # nenhuma falsa aceitação neste corpus
    assert len(got) >= 200 - 40 * 2                     # cada corrupção afeta ≤ 2 frames de 45 B


def test_parser_misaligned_candidates_corpus_K_counts():
    """T6 (corpus K, parcial): candidatos 0xA8 desalinhados deliberados; contagens separadas."""
    rnd = random.Random(7)
    p = BinaryStreamParser()
    blob = bytearray()
    for _ in range(2000):
        blob += bytes([0xA8]) + bytes(rnd.randrange(256) for _ in range(rnd.randrange(1, 60)))
    blob += encode_rx(4, 5, 1, 5)
    out = list(p.feed(bytes(blob)))
    c = p.v2_counters()
    assert c["v2_frames_ok"] == 1                       # só o frame verdadeiro
    assert c["v2_candidates"] == c["v2_struct_reject"] + c["v2_crc_fail"] + c["v2_frames_ok"]
    assert c["v2_struct_reject"] > 0


def test_parser_ascii_terminates_at_a8():
    p = BinaryStreamParser()
    out = list(p.feed(b"linha sem fim" + encode_rx(4, 0, 1, 1)))
    assert kinds(out) == ["ascii", "v2"] and out[0][1] == "linha sem fim"
