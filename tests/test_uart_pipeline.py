#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_uart_pipeline.py

Testes da pipeline de aquisição UART desacoplada (reader <-> processing) do
LiveTelemetryEngine (data_analysis.py), feature/uart-acquisition-pipeline.

Cobre (simulado, SEM hardware):
  1. Receção contínua sem perda entre reader e processing (bytes_received == enqueued == processed).
  2. Receção simultânea em 6 portas com isolamento total.
  3. Absorção de picos temporários sem overflow (fila dimensionada).
  4. Overflow da fila contabilizado e observável (NÃO silencioso).
  5. Recuperação do parser após bytes corrompidos (frames válidos continuam a passar).
  6. Isolamento entre módulos (métricas e parser por porta).
  7. Atualização correta das métricas de aquisição (_build_acquisition_health).
  8. Preservação dos formatos: 0xA6 (16B), 0xA5 (7B) e ASCII.
  9. Encerramento limpo (sentinela) da processing thread via disconnect.

A validação com UART/DMA real dos 6 módulos é feita à parte (ver relatório).
"""

import os
import sys
import time
import queue
import threading

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PYTHON_DIR = os.path.join(REPO_ROOT, "python")
for p in (PYTHON_DIR, REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import binary_protocol
import data_analysis


# --------------------------------------------------------------------------- #
# Infra de simulação
# --------------------------------------------------------------------------- #
class FakeSerial:
    """Porta série simulada: entrega `data` em leituras de até max_chunk bytes."""
    def __init__(self, data: bytes, max_chunk: int = 256):
        self._data = data
        self._pos = 0
        self.max_chunk = max_chunk
        self.is_open = True

    @property
    def in_waiting(self):
        return max(0, len(self._data) - self._pos)

    def read(self, n):
        if self._pos >= len(self._data):
            time.sleep(0.005)      # repouso: sem busy-loop
            return b""
        end = min(len(self._data), self._pos + min(n, self.max_chunk))
        out = self._data[self._pos:end]
        self._pos = end
        return out

    def close(self):
        self.is_open = False


def mini(seq, mod=1, dist=1.5):
    return binary_protocol.encode_binary_mini_frame(mod, seq, dist, 1000 + seq, 2000 + seq)


def seven(seq, dist=1.5):
    return binary_protocol.encode_binary_tdoa_frame(seq, dist_m=dist, sync_ok=True)


def ascii_line(n):
    return f"[TL:0.0000000s|TG:0.0000000s] [TDOA:RX  ] Beacon #{n:06d}\r\n".encode()


def make_engine():
    eng = data_analysis.LiveTelemetryEngine()
    eng.raw_capture = None          # sem disco no teste
    return eng


def install_counting_processors(eng):
    counts = {"mini": 0, "binary": 0, "ascii": 0}
    eng._process_mini_frame = lambda port, item: counts.__setitem__("mini", counts["mini"] + 1)
    eng._process_binary_tdoa_frame = lambda port, item: counts.__setitem__("binary", counts["binary"] + 1)
    eng._process_line = lambda port, item: counts.__setitem__("ascii", counts["ascii"] + 1)
    return counts


def setup_port(eng, port, data, maxchunks=None):
    fake = FakeSerial(data)
    eng.active_serials[port] = fake
    eng.port_acq[port] = eng._new_port_acq()
    eng.rx_queues[port] = queue.Queue(maxsize=maxchunks or eng.RX_QUEUE_MAXCHUNKS)
    return fake


def run_until_drained(eng, port, fake, timeout=6.0):
    """Arranca reader+processing, espera consumo total, encerra de forma limpa.
    A sentinela é emitida pelo PRÓPRIO reader ao sair (não aqui) — testa o caminho real."""
    eng.running = True
    pt = threading.Thread(target=eng._processing_loop, args=(port,), daemon=True)
    rt = threading.Thread(target=eng._reader_loop, args=(port, fake), daemon=True)
    pt.start(); rt.start()
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fake._pos >= len(fake._data) and eng.rx_queues[port].empty():
            break
        time.sleep(0.01)
    time.sleep(0.15)                      # assentar o último item em processamento
    eng.running = False                   # reader sai e emite a sentinela (finally)
    rt.join(timeout=2); pt.join(timeout=2)
    return not rt.is_alive() and not pt.is_alive()


# --------------------------------------------------------------------------- #
# 1. Sem perda entre reader e processing
# --------------------------------------------------------------------------- #
def test_continuous_no_loss_reader_to_processing():
    eng = make_engine()
    counts = install_counting_processors(eng)
    port = "COM_T1"
    stream = b"".join(mini(i, mod=1) + seven(i) + ascii_line(i) for i in range(1, 51))
    fake = setup_port(eng, port, stream)

    assert run_until_drained(eng, port, fake)
    acq = eng.port_acq[port]
    assert acq["bytes_received"] == len(stream)
    assert acq["bytes_enqueued"] == len(stream)
    assert acq["bytes_processed"] == len(stream)      # zero perda interna
    assert acq["queue_overflows"] == 0
    assert counts["mini"] == 50 and counts["binary"] == 50 and counts["ascii"] == 50


# --------------------------------------------------------------------------- #
# 2 + 6. Seis portas em simultâneo, isoladas
# --------------------------------------------------------------------------- #
def test_six_ports_simultaneous_isolation():
    eng = make_engine()
    counts = install_counting_processors(eng)
    ports = [f"COM_P{i}" for i in range(6)]
    streams = {}
    threads = []
    fakes = {}
    for idx, port in enumerate(ports):
        n = 20 + idx * 5                            # contagens distintas por porta
        data = b"".join(mini(i, mod=idx + 1) for i in range(1, n + 1))
        streams[port] = (data, n)
        fakes[port] = setup_port(eng, port, data)

    eng.running = True
    pts = {p: threading.Thread(target=eng._processing_loop, args=(p,), daemon=True) for p in ports}
    rts = {p: threading.Thread(target=eng._reader_loop, args=(p, fakes[p]), daemon=True) for p in ports}
    for p in ports:
        pts[p].start(); rts[p].start()
    t0 = time.time()
    while time.time() - t0 < 8.0:
        if all(fakes[p]._pos >= len(streams[p][0]) and eng.rx_queues[p].empty() for p in ports):
            break
        time.sleep(0.01)
    time.sleep(0.2)
    eng.running = False                   # cada reader sai e emite a sua sentinela
    for p in ports:
        rts[p].join(timeout=2); pts[p].join(timeout=2)

    # Isolamento: cada porta processou EXATAMENTE os seus bytes.
    for port in ports:
        data, n = streams[port]
        assert eng.port_acq[port]["bytes_processed"] == len(data), port
        assert eng.port_acq[port]["queue_overflows"] == 0, port
    assert counts["mini"] == sum(n for _, n in streams.values())


# --------------------------------------------------------------------------- #
# 3. Absorção de picos sem overflow
# --------------------------------------------------------------------------- #
def test_burst_absorbed_without_overflow():
    eng = make_engine()
    install_counting_processors(eng)
    port = "COM_BURST"
    # Rajada grande de uma só vez (pico): ~120 KB.
    stream = b"".join(mini(i) for i in range(1, 7500))
    fake = setup_port(eng, port, stream)
    assert run_until_drained(eng, port, fake, timeout=10)
    acq = eng.port_acq[port]
    assert acq["queue_overflows"] == 0
    assert acq["bytes_processed"] == len(stream)
    assert acq["queue_high_watermark"] >= 1           # a fila foi efetivamente usada


# --------------------------------------------------------------------------- #
# 4. Overflow contabilizado (não silencioso)
# --------------------------------------------------------------------------- #
def test_queue_overflow_counted_not_silent():
    eng = make_engine()
    port = "COM_OVF"
    stream = b"".join(mini(i) for i in range(1, 400))
    fake = setup_port(eng, port, stream, maxchunks=3)   # fila minúscula
    # Só o reader (SEM processing) -> a fila enche e transborda.
    eng.running = True
    rt = threading.Thread(target=eng._reader_loop, args=(port, fake), daemon=True)
    rt.start()
    t0 = time.time()
    while time.time() - t0 < 4.0 and fake._pos < len(stream):
        time.sleep(0.01)
    time.sleep(0.1)
    eng.running = False
    rt.join(timeout=2)
    acq = eng.port_acq[port]
    assert acq["queue_overflows"] > 0                  # overflow observável
    assert acq["bytes_received"] > acq["bytes_enqueued"]  # perda explícita, não silenciosa


# --------------------------------------------------------------------------- #
# 5. Recuperação do parser após corrupção
# --------------------------------------------------------------------------- #
def test_parser_recovery_after_corruption():
    eng = make_engine()
    counts = install_counting_processors(eng)
    port = "COM_CORR"
    good = b"".join(mini(i) for i in range(1, 11))
    garbage = bytes([0x13, 0x37, 0x00, 0xFF, 0xA6, 0x01, 0x02])   # ruído + sync falso
    more = b"".join(mini(i) for i in range(11, 21))
    stream = good + garbage + more
    fake = setup_port(eng, port, stream)
    assert run_until_drained(eng, port, fake)
    # Os 20 frames válidos continuam a ser entregues apesar do ruído no meio.
    assert counts["mini"] >= 20
    acq = eng.port_acq[port]
    assert acq["bytes_processed"] == len(stream)        # tudo processado
    assert acq["resync_bytes"] >= 0                     # métrica de ressync exposta


# --------------------------------------------------------------------------- #
# 7. Métricas de aquisição no health
# --------------------------------------------------------------------------- #
def test_acquisition_health_metrics_present():
    eng = make_engine()
    install_counting_processors(eng)
    port = "COM_HLT"
    stream = b"".join(mini(i) + seven(i) for i in range(1, 31))
    fake = setup_port(eng, port, stream)
    assert run_until_drained(eng, port, fake)
    with eng.lock:
        health = eng._build_acquisition_health()
    assert port in health["ports"]
    acqm = health["ports"][port]["acquisition"]
    for key in ("bytes_received", "bytes_enqueued", "bytes_processed",
                "queue_overflows", "queue_high_watermark", "in_waiting_max",
                "read_gap_max_ms", "read_gap_over_count", "read_errors"):
        assert key in acqm, key
    assert acqm["bytes_received"] == len(stream)
    assert acqm["in_waiting_max"] >= 1
    # Agregados, veredito (retrocompatível) e camada de perda presentes.
    for key in ("bytes_received_total", "bytes_processed_total",
                "queue_overflows_total", "verdict", "loss_layer"):
        assert key in health, key
    assert health["verdict"] in ("clean", "pc")
    assert health["loss_layer"] in ("none", "app_queue", "pc_bytes", "disk_queue")


# --------------------------------------------------------------------------- #
# 8. Compatibilidade de formatos (16B / 7B / ASCII)
# --------------------------------------------------------------------------- #
def test_format_compatibility_preserved():
    parser = binary_protocol.BinaryStreamParser()
    stream = mini(1) + seven(1) + ascii_line(1)
    kinds = [k for k, _ in parser.feed(stream)]
    assert "mini" in kinds and "binary" in kinds and "ascii" in kinds


# --------------------------------------------------------------------------- #
# 9. Encerramento limpo da processing thread (sentinela via disconnect)
# --------------------------------------------------------------------------- #
def test_disconnect_stops_processing_cleanly_no_silent_loss():
    """disconnect() fecha o serial -> o reader sai e emite a sentinela -> o processor
    drena o que recebeu e termina. Sem threads órfãs e sem perda silenciosa: todos
    os bytes RECEBIDOS foram processados."""
    eng = make_engine()
    install_counting_processors(eng)
    port = "COM_DC"
    data = b"".join(mini(i) for i in range(1, 400))   # fluxo em curso
    fake = setup_port(eng, port, data)
    eng.running = True
    q_ref = eng.rx_queues[port]                        # referência capturada (como as threads)
    pt = threading.Thread(target=eng._processing_loop, args=(port,), daemon=True)
    rt = threading.Thread(target=eng._reader_loop, args=(port, fake), daemon=True)
    pt.start(); rt.start()
    time.sleep(0.05)                                   # deixa fluir a meio do stream
    eng.disconnect([port])                             # fecha serial + remove porta (sem sentinela)
    rt.join(timeout=2); pt.join(timeout=2)
    assert not rt.is_alive() and not pt.is_alive()     # sem threads órfãs
    assert port not in eng.rx_queues                   # referência removida do engine
    acq = eng.port_acq[port]
    # Tudo o que foi recebido foi processado (nada ficou órfão na fila = sem perda silenciosa).
    assert acq["bytes_processed"] == acq["bytes_received"]
    assert q_ref.empty()                               # fila drenada (só restaria a sentinela, já consumida)


# --------------------------------------------------------------------------- #
# 10. Fila cheia no encerramento: o reader NÃO bloqueia (sentinela best-effort)
# --------------------------------------------------------------------------- #
def test_reader_not_blocked_when_queue_full_at_shutdown():
    eng = make_engine()
    install_counting_processors(eng)
    port = "COM_FULL_DC"
    stream = b"".join(mini(i) for i in range(1, 500))
    fake = setup_port(eng, port, stream, maxchunks=3)   # fila minúscula
    eng.running = True
    # SÓ o reader (sem processor) -> a fila enche e fica cheia.
    rt = threading.Thread(target=eng._reader_loop, args=(port, fake), daemon=True)
    rt.start()
    t0 = time.time()
    while time.time() - t0 < 2.0 and eng.port_acq[port]["queue_overflows"] == 0:
        time.sleep(0.01)
    assert eng.port_acq[port]["queue_overflows"] > 0     # fila realmente cheia
    # Encerra: o reader deve sair RÁPIDO mesmo com a fila cheia (put_nowait, não bloqueia).
    eng.running = False
    t_join = time.time()
    rt.join(timeout=2)
    assert not rt.is_alive()                              # sem thread órfã
    assert (time.time() - t_join) < 1.0                   # saída rápida, sem bloqueio de 1 s


# --------------------------------------------------------------------------- #
# 11. Exceção no processor não deixa o reader bloqueado nem mata o processor
# --------------------------------------------------------------------------- #
def test_processor_exception_does_not_block_reader():
    eng = make_engine()
    counts = {"mini": 0}
    calls = {"n": 0}

    def flaky_mini(port, item):
        calls["n"] += 1
        if calls["n"] % 5 == 0:
            raise RuntimeError("falha simulada no processamento do frame")
        counts["mini"] += 1

    eng._process_mini_frame = flaky_mini
    eng._process_binary_tdoa_frame = lambda port, item: None
    eng._process_line = lambda port, item: None

    port = "COM_FLAKY"
    stream = b"".join(mini(i) for i in range(1, 61))     # 60 frames; 1 em cada 5 falha
    fake = setup_port(eng, port, stream)
    ok = run_until_drained(eng, port, fake)
    assert ok                                             # ambas as threads terminaram (sem bloqueio/órfã)
    acq = eng.port_acq[port]
    assert acq["bytes_processed"] == len(stream)          # processor sobreviveu às exceções
    assert counts["mini"] >= 40                           # a maioria dos frames foi processada


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
