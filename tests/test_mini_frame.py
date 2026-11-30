#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_mini_frame.py
Frame MÍNIMO aditivo 0xA6 (16B): protocolo + tempos medidos (TL/TG) + sequência +
distância + ID do módulo. Testa encode/decode, checksum e a coexistência no parser
de stream com o frame 7B (0xA5) e as linhas ASCII — sem quebrar nada do existente.
"""

import os
import sys
import struct
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PYTHON_DIR = os.path.join(REPO_ROOT, "python")
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import binary_protocol as bp


def test_mini_frame_size_and_marker():
    f = bp.encode_binary_mini_frame(0x03, seq=1234, dist_m=1.234, tl_us=1000, tg_us=2000)
    assert len(f) == bp.MINI_FRAME_SIZE == 16
    assert f[0] == bp.MINI_SYNC_BYTE == 0xA6


def test_mini_frame_roundtrip_all_fields():
    f = bp.encode_binary_mini_frame(
        module_id=0x05, seq=40000, dist_m=2.718,
        tl_us=123456789, tg_us=987654321,
        is_valid_dist=True, sync_ok=True, is_twr=True)
    d = bp.decode_binary_mini_frame(f)
    assert d is not None
    assert d.module_id == 0x05
    assert d.seq16 == 40000
    assert d.dist_mm == 2718
    assert d.dist_m == pytest.approx(2.718, abs=1e-6)
    assert d.tl_us == 123456789
    assert d.tg_us == 987654321
    assert d.sync_ok is True
    assert d.is_twr is True
    assert d.is_valid_dist is True
    assert d.to_dict()["protocol"] == "TWR"


def test_mini_frame_invalid_distance_sentinel():
    f = bp.encode_binary_mini_frame(0x01, seq=5, dist_m=None, tl_us=0, tg_us=0,
                                    is_valid_dist=False)
    d = bp.decode_binary_mini_frame(f)
    assert d is not None
    assert d.is_valid_dist is False
    assert d.dist_mm == bp.INVALID_DIST_SENTINEL
    assert d.dist_m is None
    assert d.to_dict()["protocol"] == "TDoA"


def test_mini_frame_bad_checksum_rejected():
    f = bytearray(bp.encode_binary_mini_frame(0x02, seq=10, dist_m=1.0, tl_us=1, tg_us=2))
    f[15] ^= 0xFF  # corrompe o checksum
    assert bp.decode_binary_mini_frame(bytes(f)) is None


def test_mini_frame_wrong_length_or_marker_rejected():
    assert bp.decode_binary_mini_frame(b"\xA6" * 10) is None       # curto
    good = bp.encode_binary_mini_frame(0x02, 10, 1.0, 1, 2)
    assert bp.decode_binary_mini_frame(b"\xA5" + good[1:]) is None  # marca errada


def test_stream_parser_demuxes_mini_7b_and_ascii_together():
    """O parser reconhece 0xA6 (mini), 0xA5 (7B) e ASCII no mesmo fluxo, em ordem."""
    f7b = bp.encode_binary_tdoa_frame(seq=100, dist_m=1.5, sync_ok=True)
    fmini = bp.encode_binary_mini_frame(0x04, seq=101, dist_m=1.6, tl_us=10, tg_us=20)
    ascii_line = b"[TL:1.0|TG:2.0] diagnostico\n"
    stream = f7b + ascii_line + fmini + f7b

    parser = bp.BinaryStreamParser()
    out = list(parser.feed(stream))
    kinds = [k for k, _ in out]
    assert kinds.count('binary') == 2      # dois frames 7B
    assert kinds.count('mini') == 1        # um frame mínimo
    assert kinds.count('ascii') == 1       # uma linha
    # Ordem preservada: 7B, ascii, mini, 7B
    assert kinds == ['binary', 'ascii', 'mini', 'binary']
    assert parser.frames_ok == 2
    assert parser.mini_frames_ok == 1
    assert parser.csum_resyncs == 0

    mini = [i for k, i in out if k == 'mini'][0]
    assert mini.module_id == 0x04 and mini.seq16 == 101 and mini.tl_us == 10 and mini.tg_us == 20


def test_engine_processes_mini_frame_into_state():
    """O motor live descodifica e guarda o estado do frame mínimo por porta (aditivo)."""
    import data_analysis
    eng = data_analysis.LiveTelemetryEngine()
    f = bp.encode_binary_mini_frame(0x05, seq=321, dist_m=1.75, tl_us=111, tg_us=222,
                                    is_valid_dist=True, sync_ok=True, is_twr=False)
    mini = bp.decode_binary_mini_frame(f)
    eng._process_mini_frame("COM13", mini)
    st = eng.mini_frame_state["COM13"]
    assert st["module_id"] == 0x05
    assert st["node_id"] == "0005"
    assert st["protocol"] == "TDoA"
    assert st["seq"] == 321
    assert st["dist_m"] == pytest.approx(1.75, abs=1e-6)
    assert st["tl_us"] == 111 and st["tg_us"] == 222
    assert st["valid"] is True and st["sync_ok"] is True
    assert st["count"] == 1
    assert eng.counters["mini_received"] == 1


def test_stream_parser_mini_split_across_chunks():
    """Um frame mínimo partido entre dois chunks é remontado corretamente."""
    fmini = bp.encode_binary_mini_frame(0x06, seq=7, dist_m=3.0, tl_us=111, tg_us=222)
    parser = bp.BinaryStreamParser()
    out1 = list(parser.feed(fmini[:9]))   # metade
    assert out1 == []                      # aguarda o resto
    out2 = list(parser.feed(fmini[9:]))    # resto
    assert [k for k, _ in out2] == ['mini']
    assert out2[0][1].module_id == 0x06 and out2[0][1].tg_us == 222
