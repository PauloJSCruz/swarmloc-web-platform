#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_acquisition_health.py
Testes do contador de perda de dados por porta e da localização firmware/RF vs PC:
1. BinaryStreamParser contabiliza frames válidos e ressincronizações por checksum
   inválido num 0xA5 (= bytes perdidos/corrompidos no caminho UART/USB/driver, lado PC).
2. LiveTelemetryEngine._track_port_seq soma corretamente as lacunas de sequência (beacon),
   trata rollover de 16 bits e ignora saltos enormes/fora de ordem.
3. LiveTelemetryEngine._build_acquisition_health emite o veredito correto:
   "clean" (sem perda), "upstream" (lacunas sem ressync) e "pc" (há ressync de checksum).
"""

import os
import sys
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PYTHON_DIR = os.path.join(REPO_ROOT, "python")
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import binary_protocol
import data_analysis


# ---------------------------------------------------------------------------
# 1. Contadores do parser de stream (sinal de perda do lado PC)
# ---------------------------------------------------------------------------
def _frame(seq, dist_m=1.234):
    return binary_protocol.encode_binary_tdoa_frame(seq, dist_m=dist_m, sync_ok=True)


def test_parser_clean_stream_no_resync():
    """Um stream de frames 7B válidos não gera qualquer ressincronização."""
    parser = binary_protocol.BinaryStreamParser()
    stream = _frame(1) + _frame(2) + _frame(3)
    out = list(parser.feed(stream))
    binaries = [i for k, i in out if k == 'binary']
    assert len(binaries) == 3
    assert parser.frames_ok == 3
    assert parser.csum_resyncs == 0
    assert parser.resync_bytes == 0


def test_parser_counts_checksum_resync_on_byte_loss():
    """Um frame com checksum partido (perda de bytes) conta como ressync do lado PC."""
    parser = binary_protocol.BinaryStreamParser()
    bad = bytearray(_frame(2))
    bad[6] ^= 0xFF  # corrompe o checksum → limite de frame partido
    stream = _frame(1) + bytes(bad) + _frame(3)
    out = list(parser.feed(stream))
    binaries = [i for k, i in out if k == 'binary']
    # Os dois frames íntegros são recuperados; o corrompido é descartado via ressync.
    assert len(binaries) == 2
    assert parser.frames_ok == 2
    assert parser.csum_resyncs >= 1
    assert parser.resync_bytes >= 1


# ---------------------------------------------------------------------------
# 2. Contagem de lacunas de sequência por porta
# ---------------------------------------------------------------------------
def test_track_port_seq_consecutive_no_gap():
    eng = data_analysis.LiveTelemetryEngine()
    for s in (100, 101, 102, 103):
        eng._track_port_seq("COM6", s)
    st = eng.port_seq_stats["COM6"]
    assert st["frames"] == 4
    assert st["seq_gap_total"] == 0
    assert st["seq_regress"] == 0


def test_track_port_seq_counts_gaps():
    eng = data_analysis.LiveTelemetryEngine()
    # 10 → 11 (ok) → 15 (faltam 12,13,14 = 3) → 16 (ok)
    for s in (10, 11, 15, 16):
        eng._track_port_seq("COM7", s)
    st = eng.port_seq_stats["COM7"]
    assert st["frames"] == 4
    assert st["seq_gap_total"] == 3
    assert st["max_gap"] == 3
    assert st["gap_events"] == 1


def test_track_port_seq_handles_rollover():
    """0xFFFF → 0x0000 é um incremento de 1, não uma lacuna gigante."""
    eng = data_analysis.LiveTelemetryEngine()
    for s in (0xFFFE, 0xFFFF, 0x0000, 0x0001):
        eng._track_port_seq("COM4", s)
    st = eng.port_seq_stats["COM4"]
    assert st["seq_gap_total"] == 0
    assert st["seq_regress"] == 0


def test_track_port_seq_ignores_huge_jump():
    """Um salto acima do limiar (reconexão/fora de ordem) não é contado como perda."""
    eng = data_analysis.LiveTelemetryEngine()
    eng._track_port_seq("COM5", 100)
    eng._track_port_seq("COM5", 100 + eng.SEQ_GAP_MAX + 500)
    st = eng.port_seq_stats["COM5"]
    assert st["seq_gap_total"] == 0
    assert st["seq_regress"] == 1


# ---------------------------------------------------------------------------
# 3. Veredito agregado de localização da perda
# ---------------------------------------------------------------------------
def test_health_verdict_clean():
    eng = data_analysis.LiveTelemetryEngine()
    for s in (1, 2, 3, 4):
        eng._track_port_seq("COM6", s)
    h = eng._build_acquisition_health()
    assert h["verdict"] == "clean"
    assert h["seq_gap_total"] == 0
    assert h["pc_side_loss"] is False


def test_health_seq_gaps_are_informational_not_loss():
    """Lacunas de sequência (contador global de beacon) são informativas, NÃO perda.
    Com os bytes íntegros (0 ressync), o veredito é 'clean' apesar das lacunas."""
    eng = data_analysis.LiveTelemetryEngine()
    for s in (1, 2, 8, 9):  # faltam 3..7 = 5 no beacon global
        eng._track_port_seq("COM6", s)
    h = eng._build_acquisition_health()
    assert h["seq_gap_total"] == 5
    assert h["beacon_sampling_pct"] > 0      # amostragem esparsa, informativa
    assert h["csum_resync_total"] == 0
    assert h["queue_dropped"] == 0
    assert h["verdict"] == "clean"           # bytes íntegros → sem perda no PC
    assert h["pc_side_loss"] is False
    assert h["bytes_ok"] is True


def test_health_verdict_pc_when_checksum_resync_present():
    """Ressync de checksum presente → perda de bytes do lado PC/driver."""
    eng = data_analysis.LiveTelemetryEngine()
    for s in (1, 2, 3):
        eng._track_port_seq("COM6", s)
    eng.port_seq_stats["COM6"]["csum_resync"] = 4  # simula ressync detetado pelo parser
    h = eng._build_acquisition_health()
    assert h["csum_resync_total"] == 4
    assert h["pc_side_loss"] is True
    assert h["verdict"] == "pc"
    assert h["ports"]["COM6"]["pc_side_loss"] is True


def test_health_empty_engine_is_clean():
    eng = data_analysis.LiveTelemetryEngine()
    h = eng._build_acquisition_health()
    assert h["ports"] == {}
    assert h["verdict"] == "clean"
    assert h["frames_total"] == 0
