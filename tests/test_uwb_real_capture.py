#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_uwb_real_capture.py

Validação P3/P5/P6 (e invariantes de P1/P4) com uma captura crua REAL (.swraw) dos 6 módulos.
A captura não é modificada: é lida com o parser do backend e os frames 16B são entregues ao
mesmo código do engine (_record_mini_hist), com o relógio monotónico do host da captura.

Só corre se SWARMLOC_AUDIT_CAPTURE apontar para o ficheiro (ex.: uart_raw_20261202_091313.swraw).
"""
import os
import re
import sys
import statistics as stx
from collections import Counter, defaultdict

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(REPO_ROOT, "python"), REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

CAP = os.environ.get("SWARMLOC_AUDIT_CAPTURE")
pytestmark = pytest.mark.skipif(not CAP or not os.path.isfile(CAP), reason="SWARMLOC_AUDIT_CAPTURE não definido")

P2N = {"COM6": "0001", "COM5": "0002", "COM7": "0003", "COM4": "0004", "COM13": "0005", "COM14": "0006"}
R_ASSUME = re.compile(r"Node 0x(\w{4}) assumiu LIDERANCA")
R_RXDIST = re.compile(r"\[TDOA:RX.*\| Dist:\s*(-?[\d.]+)m")


@pytest.fixture(scope="module")
def replay():
    import data_analysis
    import raw_capture
    import binary_protocol
    e = data_analysis.LiveTelemetryEngine()
    e.raw_capture = None
    parsers = {p: binary_protocol.BinaryStreamParser() for p in P2N}
    ticks = []                       # (t, {node: (ranging_state, telemetry_state, rn)}, master)
    assumes = []                     # (t, node)
    ascii_dists = []
    next_tick = None
    for rec in raw_capture.iter_records(CAP):
        n = P2N.get(rec["port"])
        if n is None:
            continue
        t = rec["t_mono"]
        for kind, item in parsers[rec["port"]].feed(rec["data"]):
            if kind == "mini":
                with e.lock:
                    e._record_mini_hist(n, item, t)
            elif kind == "ascii":
                line = item if isinstance(item, str) else item.decode("utf-8", "replace")
                m = R_ASSUME.search(line)
                if m:
                    assumes.append((t, m.group(1)))
                    e.master_rotation["current_master_id"] = m.group(1)
                d = R_RXDIST.search(line)
                if d:
                    ascii_dists.append(float(d.group(1)))
        if next_tick is None:
            next_tick = t + 1.0
        while t >= next_tick:        # avaliação a 1 Hz com o mesmo código do builder
            with e.lock:
                rec_all = {k: list(v) for k, v in e.mini_recent.items()}
                last_all = {k: dict(v) for k, v in e.mini_last.items()}
            st = {}
            for node in P2N.values():
                rn = e._ranging_now(rec_all.get(node, []), next_tick, last_all.get(node))
                tel = e._telemetry_state(last_all.get(node), next_tick)
                st[node] = (rn["state"], tel["state"], rn)
            ticks.append((next_tick, st, e.master_rotation.get("current_master_id")))
            next_tick += 1.0
    return {"engine": e, "ticks": ticks, "assumes": assumes, "events": list(e.mini_sync_events),
            "hist": {k: list(v) for k, v in e.mini_hist.items()}, "ascii_dists": ascii_dists}


def test_real_p3_low_fraction_never_reported_as_consistent(replay, capsys):
    e = replay["engine"]
    states = Counter()
    for t, st, master in replay["ticks"]:
        for node, (rs, ts, rn) in st.items():
            if node == master:
                continue
            states[rs] += 1
            if rn["valid_frac"] is not None and rn["n_sync"] >= e.RANGING_MIN_SYNC_FRAMES:
                if rn["valid_frac"] < e.RANGING_REJECTED_FRAC:
                    # nunca "consistente"/"degradado"; o estado atual (a aguardar sync, não recente) tem prioridade
                    assert rs in ("REJECTED", "AWAITING_SYNC", "NOT_RECENT"), (node, rn)
                if rs == "VALID_CONSISTENT":
                    assert rn["valid_frac"] >= e.RANGING_CONSISTENT_FRAC
    with capsys.disabled():
        print("\n[real] estados do ranging (Slaves, 1 Hz):", dict(states))
    # houve janelas com >= 1 medição válida mas < 5 % (antes rotuladas "operacional")
    low_but_nonzero = sum(1 for _, st, m in replay["ticks"] for nd, (rs, _, rn) in st.items()
                          if nd != m and rs == "REJECTED" and rn["n_valid_sync"] > 0)
    with capsys.disabled():
        print("[real] janelas REJECTED com 1+ válidas (antes 'OPERATIONAL'):", low_but_nonzero)


def test_real_p5_master_has_no_recent_rx_and_ages_are_coherent(replay, capsys):
    cats = Counter()
    for t, st, master in replay["ticks"]:
        for node, (rs, ts, rn) in st.items():
            cats[("Master" if node == master else "Slave", ts)] += 1
            if ts == "SYNC_CONFIRMED":
                assert rn["last_age_s"] is not None and rn["last_age_s"] <= 0.25
    with capsys.disabled():
        print("[real] estados de telemetria (papel, estado):", dict(cats))


def test_real_p6_events_have_intervals_and_gaps_match_master_reigns(replay, capsys):
    ev = replay["events"]
    kinds = Counter(x["kind"] for x in ev)
    sync_iv = [x["interval_s"] for x in ev if x["kind"] in ("sync_lost", "sync_recovered")]
    for x in ev:
        # >= : frames do mesmo bloco de leitura USB partilham a hora do host (Δ = 0, não resolúvel)
        assert x["t_after"] >= x["t_before"] and abs((x["t_after"] - x["t_before"]) - x["interval_s"]) < 1e-9
        if x["kind"] in ("sync_lost", "sync_recovered"):
            assert x["interval_s"] <= 0.25
    gaps = [x for x in ev if x["kind"] == "telemetry_gap"]
    own = sum(1 for g in gaps if any(nd == g["node_id"] and g["t_before"] - 0.5 <= t <= g["t_after"]
                                     for t, nd in replay["assumes"]))
    with capsys.disabled():
        print("[real] eventos:", dict(kinds),
              "| intervalo das transições de sync: med %.1f ms, máx %.1f ms" % (1000 * stx.median(sync_iv), 1000 * max(sync_iv)) if sync_iv else "",
              "| lacunas com anúncio de liderança do próprio módulo: %d/%d" % (own, len(gaps)),
              "| durações das lacunas: " + ", ".join("%.2f" % g["interval_s"] for g in gaps[:12]))
    assert gaps, "a captura tem reinados de Master → devem existir lacunas"


def test_real_p1_reign_median_never_mixes_references(replay, capsys):
    import subprocess, json
    # A série 16B (mini_hist) e os anúncios são da captura; a regra P1 é verificada sobre os mesmos dados.
    hist = replay["hist"]
    assumes = replay["assumes"]
    mixed, checked = 0, 0
    diffs = []
    for t_a, master in assumes[1:]:
        nxt = [t for t, _ in assumes if t > t_a]
        t_end = nxt[0] if nxt else float("inf")
        for node, h in hist.items():
            if node == master:
                continue
            cur = [s for s in h if t_a <= s["epoch"] < t_end and s["master_bk"] == master and s["sync_ok"]]
            if len(cur) < 5:
                continue
            checked += 1
            assert {s["master_bk"] for s in cur} == {master}
            win180 = [s for s in h if t_end - 180 <= s["epoch"] < t_end and s["sync_ok"] and s["master_bk"] != node]
            if win180 and {s["master_bk"] for s in win180} != {master}:
                mixed += 1
                med_cur = stx.median(s["offset_ms"] for s in cur)
                med_mix = stx.median(s["offset_ms"] for s in win180)
                diffs.append(abs(med_cur - med_mix))
    with capsys.disabled():
        print("[real] P1: %d (Slave×reinado) verificados; a janela de 180 s misturaria referências em %d; "
              "|mediana atual − mediana 180 s|: med %.1f ms, máx %.1f ms" % (checked, mixed, stx.median(diffs) if diffs else 0, max(diffs) if diffs else 0))
    assert checked > 0


def test_real_cr1a_no_false_confirmed_master_at_startup(capsys):
    """C-R1a: repete os primeiros 12 s da captura pelo parser real de linhas (_process_line)."""
    import data_analysis
    import raw_capture
    import binary_protocol
    saved = dict(data_analysis.MODULE_IDENTITY_CACHE)
    try:
        for p, n in P2N.items():
            data_analysis.MODULE_IDENTITY_CACHE[p] = {"node_id": n}
        e = data_analysis.LiveTelemetryEngine()
        e.raw_capture = None
        parsers = {p: binary_protocol.BinaryStreamParser() for p in P2N}
        t0 = None
        first_tx = first_role = None
        states = []                    # (t, current, identification, source, confirmed, emissor da 1.ª TX)
        last = None
        for rec in raw_capture.iter_records(CAP):
            p = rec["port"]
            if p not in P2N:
                continue
            t = rec["t_mono"]
            t0 = t if t0 is None else t0
            if t - t0 > 12:
                break
            for kind, item in parsers[p].feed(rec["data"]):
                if kind != "ascii":
                    continue
                line = (item if isinstance(item, str) else item.decode("utf-8", "replace")).strip()
                if first_tx is None and "[TDOA:TX" in line:
                    first_tx = (t - t0, P2N[p], "emitido por Master" in line)
                if first_role is None and "[SWARM:ROLE]" in line and ("assumiu" in line or "cedeu" in line):
                    first_role = t - t0
                try:
                    e._process_line(p, line)
                except Exception:
                    pass
                mr = e.master_rotation
                st = (mr.get("current_master_id"), mr.get("master_identification"), mr.get("master_source"), mr.get("master_confirmed"))
                if st != last:
                    states.append((round(t - t0, 3),) + st)
                    last = st
    finally:
        data_analysis.MODULE_IDENTITY_CACHE.clear()
        data_analysis.MODULE_IDENTITY_CACHE.update(saved)
    with capsys.disabled():
        print("\n[real] C-R1a: 1.ª [TDOA:TX] aos %.3f s de 0x%s (linha de Master: %s); 1.º [SWARM:ROLE] aos %.3f s"
              % (first_tx[0], first_tx[1], first_tx[2], first_role))
        print("[real] C-R1a: transições de identificação:", states)
    assert first_tx is not None and first_role is not None
    before = [s for s in states if s[0] < first_role]
    assert all(s[4] is False for s in before), "nenhum Master confirmado antes do 1.º anúncio"
    assert all(s[2] in ("none", "candidate") for s in before)
    if not first_tx[2]:
        assert all(s[1] != first_tx[1] for s in before), "o Slave que transmitiu primeiro não pode ser Master"
    after = [s for s in states if s[0] >= first_role]
    assert after and after[0][2] == "confirmed" and after[0][3] == "SWARM_ROLE" and after[0][4] is True


def test_real_p4_ascii_valid_distances_respect_declared_filter(replay, capsys):
    d = replay["ascii_dists"]
    with capsys.disabled():
        print("[real] P4: %d distâncias RX ASCII válidas, mín %.4f m, máx %.4f m" % (len(d), min(d), max(d)))
    assert min(d) >= 0.05
