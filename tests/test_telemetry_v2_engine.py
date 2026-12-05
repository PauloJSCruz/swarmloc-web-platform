# -*- coding: utf-8 -*-
"""Telemetria v2 — processamento no backend (§3, §8, §9, §10, §12.1, §14, §16).

Todos os dados são SINTÉTICOS e controlados (tests/v2_synth.py). Estes testes verificam a
implementação das regras; não validam experimentalmente H_cancel nem H_Λ (E8/E9).
"""
import json
import math
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
sys.path.insert(0, os.path.dirname(__file__))

from telemetry_v2 import decode_v2_frame, encode_state, encode_rx  # noqa: E402
from telemetry_v2_engine import (TelemetryV2Hub, check_state_invariants, check_i3_relative,  # noqa: E402
                                 seq_dist, succ_k, s_prime, DwTlConverter, expand_tl_u32,
                                 e8_indicadores, e8_estado, e8_select_and_estimate, LN20,
                                 lower_support_line, e9_escolher_lambda, BALANCE_CLASSES, RAZOES)
from v2_synth import SynthNode, SEC  # noqa: E402

M32 = 1 << 32
ASSUME_OK = {"H_cancel": "caracterizada", "H_lambda": "caracterizada", "Lambda_s": 0.2}


class Sc:
    """Cenário: um hub e nós sintéticos por porta."""

    def __init__(self, path=None):
        self.hub = TelemetryV2Hub(premissas_path=path)

    def node(self, port, node, nonce):
        self.hub.set_expected_node(port, node)
        return SynthNode(node, boot_nonce=nonce)

    def feed(self, port, raw, t_s):
        if raw is None:
            return None
        return self.hub.ingest(port, decode_v2_frame(raw), T=int(t_s * SEC))


# =============================================================================
# §3 / §3.1 — aritmética e I3 (T2)
# =============================================================================
def test_seq_dist_and_succ():
    assert seq_dist(0, 230) == 230
    assert seq_dist(230, 470) == 240
    assert succ_k(230, 240) == 470
    assert succ_k(4294967000, 2001) == 1706                      # exemplo 8 (wrap do domínio)
    assert seq_dist(0xFFFFFFFF, 1) == 1                          # o 0 não existe no domínio


def test_s_prime_rules():
    assert s_prime(100, 0, 100) == 100
    assert s_prime(100, 1, 100) == 99
    assert s_prime(1, 1, 1) == 0                                 # marcador: primeira seq do arranque
    assert s_prime(1, 1, 0) == 0xFFFFFFFF                        # depois do wrap do domínio (T ≡ 0)


def _st(S, T, tau_us=10 ** 6):
    return {"beacon_seq_last": S, "tx_started": T, "tl": tau_us}


@pytest.mark.parametrize("fa,fb,expect", [
    (_st(0, 0), _st(0, 0), "ok"),                                  # ΔT = 0 no estado inicial
    (_st(0, 0), _st(230, 230), "ok"),                              # caso inicial S_b = ΔT
    (_st(0, 0), _st(229, 230), "violacao"),
    (_st(0, 5), _st(5, 10), "inconsistente"),                      # S = 0 com T ≠ 0
    (_st(230, 230), _st(470, 470), "ok"),
    (_st(4294967000, 4294967000), _st(1706, 1705), "ok"),          # wrap de T e do domínio
    (_st(4294967000, 4294967000), _st(1704, 1705), "violacao"),
    (_st(500, 500), _st(0, 600), "violacao"),                      # S_b = 0 com S_a ≠ 0
    (_st(10, 10), _st(10, 10), "ok"),                              # ΔT = 0
    (_st(10, 0), _st(10 + 2 ** 31, 2 ** 31), "nao_comparavel"),    # ΔT = 2³¹
])
def test_i3_relative_cases(fa, fb, expect):
    assert check_i3_relative(fa, fb, 1) == expect


def test_i3_relative_limit_dT_2_31_minus_1_with_domain_wrap():
    Sa = 0xFFFFFFFF - 5
    dT = 2 ** 31 - 1
    Sb = succ_k(Sa, dT)
    assert (Sb - Sa) % M32 == 2 ** 31                              # raw = 2³¹: só a forma succ
    assert check_i3_relative(_st(Sa, 7), _st(Sb, (7 + dT) % M32), 1) == "ok"


def test_i3_relative_nine_days_not_comparable():
    assert check_i3_relative(_st(1, 1), _st(2, 2), 9 * 86400 * SEC) == "nao_comparavel"


def _full_state(**kw):
    n = SynthNode(2)
    return decode_v2_frame(n.state(**kw)).fields, n


def test_i3_0_initial_and_wrap_of_tx_started():
    f, _ = _full_state(S=0, T=0)
    assert check_state_invariants(f, 0, 2)["i3_0"] == "inicial"
    f, _ = _full_state(S=0, T=5)
    assert "I3-0" in check_state_invariants(f, 0, 2)["violacoes"]
    f, _ = _full_state(S=3, T=0, tl=10 ** 6)                       # τ < 19,8 dias: inconsistente
    assert "I3-0" in check_state_invariants(f, 0, 2)["violacoes"]
    f, _ = _full_state(S=3, T=0, tl=int(20 * 86400 * 1e6))         # τ ≥ 19,8 dias: só forma relativa
    r = check_state_invariants(f, 0, 2)
    assert r["i3_0"] == "nao_aplicavel" and "I3-0" not in r["violacoes"]


# =============================================================================
# §8 — invariantes num estado e S5
# =============================================================================
@pytest.mark.parametrize("extra,inv", [
    ({"tx_attempt": 999}, "I1"),
    ({"tx_done": 0}, "I2"),
    ({"tx_inflight": 2}, "I2"),
    ({"rx_beacons_foreign": 3}, "I4"),
    ({"rej_window": 1}, "I5"),
    ({"rx_unreported_policy": 7}, "I6"),
    ({"rx_reported": 0}, "I7"),
    ({"rx_good": 0}, "I8"),
])
def test_state_invariant_violation_marks_s5(extra, inv):
    sc = Sc()
    n = sc.node("P2", 2, 0x22)
    sc.feed("P2", n.boot(), 0.0)
    raw = n.state(S=10, F=1, L=5, entries={1: {"decoded_k": 5, "reported_k": 5, "last_seq_k": 3}},
                  extra=extra)
    rec = sc.feed("P2", raw, 1.0)
    assert rec.suspect and "S5" in rec.reasons
    assert inv in sc.hub.ports["P2"].invariant_violations[-1]["violacoes"]


def test_i9_weak_exposes_d():
    n = SynthNode(2)
    raw = n.state(S=1)
    f = decode_v2_frame(raw).fields
    assert check_state_invariants(f, 0, 2)["i9_d"] == 0
    assert check_state_invariants(f, 5, 2)["i9_d"] == 5            # A-lat: d > 0 legítimo
    assert "I9" in check_state_invariants(f, (0 - 1) % 65536, 2)["violacoes"]


# =============================================================================
# §8 I10 e §12.1 S6 (exemplo C2)
# =============================================================================
def test_i10_example_c2_and_link_loss():
    sc = Sc()
    n = sc.node("P4", 4, 0x44)
    sc.feed("P4", n.boot(), 0.0)
    a = n.state(S=0)
    sc.feed("P4", a, 1.0)
    rx1 = n.rx(1, 7)
    n.drop_rx()
    ev = n.rx(1, 8)
    n.table[0].update({"decoded_k": 3, "reported_k": 2, "last_seq_k": 8})
    sc.feed("P4", rx1, 1.1)
    sc.feed("P4", ev, 1.2)
    sc.feed("P4", n.state(S=0), 2.0)
    w = sc.hub.ports["P4"].windows[-1]
    assert w["disponivel"] and w["N"] == 4 and w["drops"] == 1 and w["H"] == 3 and w["perda_link"] == 0


def test_i10_link_loss_counted_and_s6_on_negative():
    sc = Sc()
    n = sc.node("P4", 4, 0x44)
    sc.feed("P4", n.boot(), 0.0)
    sc.feed("P4", n.state(S=0), 1.0)
    lost = n.rx(1, 7)                                              # publicado e perdido no link
    n.table[0].update({"decoded_k": 1, "reported_k": 1, "last_seq_k": 7})
    sc.feed("P4", n.state(S=0), 2.0)
    assert sc.hub.ports["P4"].windows[-1]["perda_link"] == 1
    # janela com frames a mais do que N − drops (drop declarado de um frame que chegou) → perda < 0 → S6
    rx = sc.feed("P4", n.rx(1, 8), 2.5)
    n.table[0].update({"decoded_k": 2, "reported_k": 2, "last_seq_k": 8})
    n.drop_full += 1
    sc.feed("P4", n.state(S=0), 3.0)
    w = sc.hub.ports["P4"].windows[-1]
    assert w["perda_link"] == -1 and sc.hub.ports["P4"].counts["S6"] == 1
    assert rx.suspect and "S6" in rx.reasons


# =============================================================================
# §12.1 S1–S4
# =============================================================================
def test_s1_identity_mismatch():
    sc = Sc()
    sc.hub.set_expected_node("P4", 4)
    rec = sc.hub.ingest("P4", decode_v2_frame(encode_rx(5, 0, 1, 1)), T=1)
    assert rec.suspect and "S1" in rec.reasons


def test_s2_reject_and_reserved_bits():
    sc = Sc()
    sc.hub.set_expected_node("P4", 4)
    r1 = sc.hub.ingest("P4", decode_v2_frame(encode_rx(4, 0, 1, 1, reject=5)), T=1)
    r2 = sc.hub.ingest("P4", decode_v2_frame(encode_rx(4, 1, 1, 2, flags=0x50)), T=2)
    assert "S2" in r1.reasons and "S2" in r2.reasons


def test_s3_duplicate_and_recuo_legit_after_boot():
    sc = Sc()
    n = sc.node("P4", 4, 0x44)
    sc.feed("P4", n.boot(), 0.0)
    sc.feed("P4", n.state(S=0), 1.0)
    rx = n.rx(1, 1)
    sc.feed("P4", rx, 1.1)
    dup = sc.feed("P4", rx, 1.2)
    assert dup.suspect and "S3" in dup.reasons
    for i in range(5):
        sc.feed("P4", n.rx(1, 2 + i), 1.3)
    n2 = SynthNode(4, boot_nonce=0x45)                              # reinício: frame_seq recomeça em 0
    b = sc.feed("P4", n2.boot(), 5.0)
    assert not b.suspect
    assert sc.hub.ports["P4"].current_boot == 0x45


def test_s3_recuo_without_restart_is_suspect():
    sc = Sc()
    n = sc.node("P4", 4, 0x44)
    sc.feed("P4", n.boot(), 0.0)
    sc.feed("P4", n.state(S=0), 1.0)
    for i in range(10):
        sc.feed("P4", n.rx(1, i + 1), 1.1)
    back = sc.feed("P4", encode_rx(4, 2, 1, 99), 1.5)              # recuo de frame_seq
    assert back.pending_s3
    n.uart_frames = 12
    st = sc.feed("P4", n.state(S=0), 2.0)                           # mesmo boot_nonce: sem reinício
    assert back.suspect and "S3" in back.reasons


def test_s4_event_seq_not_increasing():
    sc = Sc()
    n = sc.node("P1", 1, 0x11)
    sc.feed("P1", n.boot(), 0.0)
    sc.feed("P1", n.state(S=0), 0.5)
    e1 = sc.feed("P1", n.tx_fail(1, 5), 1.0)
    n.event_seq -= 1
    e2 = sc.feed("P1", n.tx_fail(1, 6), 1.1)
    assert not e1.suspect and e2.suspect and "S4" in e2.reasons


# =============================================================================
# §9 — exemplos 1–8 (T4(a), T4(e))
# =============================================================================
E, R = 1, 4


def build_common(e_states, tx_fail3=(), r_reports=None, e_boot2_at=None, extra_e=None):
    """Exemplos 1–6: R = 0x0004, E = 0x0001; r1 s0=1010 dec 500 rep 500; r2 s1=2435 dec 850 rep 849."""
    sc = Sc()
    en = sc.node("PE", E, 0xE1)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    sc.feed("PR", rn.state(S=0), 1.0)
    t = 10.0
    e_recs = []
    for i, es in enumerate(e_states):
        if i == 1:
            # TX_FAIL 3 entre o primeiro e o segundo estados de E (antes de e2)
            for (seq, sup, when) in tx_fail3:
                if when == 1:
                    sc.feed("PE", en.tx_fail(3, seq, suppressed=sup), t - 0.5)
        if es.get("_tx3_before"):
            for (seq, sup) in es["_tx3_before"]:
                sc.feed("PE", en.tx_fail(3, seq, suppressed=sup), t - 0.5)
        kw = {k: v for k, v in es.items() if not k.startswith("_")}
        e_recs.append((sc.feed("PE", en.state(**kw), es.get("_t", t)), es))
        t = es.get("_t", t) + 2.0
    # RX de s0 = 1010, antes de r1
    rn.table[E - 1].update({"decoded_k": 499, "reported_k": 499, "last_seq_k": 1009})
    sc.feed("PR", rn.rx(E, 1010), 11.0)
    rn.table[E - 1].update({"decoded_k": 500, "reported_k": 500, "last_seq_k": 1010})
    r1 = sc.feed("PR", rn.state(S=0), 12.0)
    reports = r_reports if r_reports is not None else list(range(2087, 2436))
    lost_seq = 2100
    for sq in reports:
        raw = rn.rx(E, sq)
        if sq != lost_seq:
            sc.feed("PR", raw, 13.0 + sq * 1e-4)
    rn.drop_rx()
    rn.table[E - 1].update({"decoded_k": 850, "reported_k": 849, "last_seq_k": 2435})
    r2 = sc.feed("PR", rn.state(S=0), 20.0)
    sc.feed("PR", rn.state(S=0), 21.0)
    return sc, en, rn, r1, r2, e_recs


def tail_states(sc, en, last_S, start_t, extra=()):
    t = start_t
    for es in extra:
        kw = {k: v for k, v in es.items() if not k.startswith("_")}
        sc.feed("PE", en.state(**kw), t)
        t += 1.0


def ev(sc, r1, r2, assume=ASSUME_OK):
    return sc.hub.evaluate_interval(E, R, r1, r2, assume=assume)


def test_example_1_exato_condicional():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=4, L=611), dict(S=2900, F=4, L=611)])
    out = ev(sc, r1, r2)
    b = out["balanco_tx_rx"]
    assert b["classe"] == "exato_condicional", b
    assert (b["C"], b["D"], b["A_min"], b["A_max"], b["P_min"], b["P_max"]) == (1425, 350, 1425, 1425, 1075, 1075)
    assert out["lado_uart"]["nao_reportados_firmware"] == 1 and out["lado_uart"]["perda_uart_host"] == 1
    assert out["lado_uart"]["H_e"] == 348
    assert b["margens_s"]["m_a"] == pytest.approx(11.0) and b["margens_s"]["m_b"] == pytest.approx(5.0)


def test_example_2_identified_failure_unknown_air_state():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=5, L=1803), dict(S=2900, F=5, L=1803)])
    b = ev(sc, r1, r2)["balanco_tx_rx"]
    assert b["classe"] == "limites_condicionais"
    assert (b["A_min"], b["A_max"], b["P_min"], b["P_max"]) == (1424, 1425, 1074, 1075)


def test_example_3_suppressed_failures_and_o():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    sc.feed("PE", en.tx_fail(3, 2001, suppressed=1), 24.5)
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=7, L=2310), dict(S=2900, F=7, L=2310)])
    out = ev(sc, r1, r2)
    b = out["balanco_tx_rx"]
    assert out["diagnostico"]["f_min"] == 2 and out["diagnostico"]["f_max"] == 3 and out["diagnostico"]["o"] == 1
    assert (b["A_min"], b["A_max"], b["P_min"], b["P_max"]) == (1423, 1425, 1073, 1075)


def test_example_4_contained_segment_exact_count_but_limits():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0),
                                          dict(S=1500, F=4, L=611, _t=12.5),
                                          dict(S=2000, F=6, L=1950, _t=13.5)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=6, L=1950), dict(S=2900, F=6, L=1950)])
    out = ev(sc, r1, r2)
    b = out["balanco_tx_rx"]
    assert out["diagnostico"]["f_min"] == 2 == out["diagnostico"]["f_max"] and out["diagnostico"]["o"] == 0
    assert b["classe"] == "limites_condicionais"
    assert (b["A_min"], b["A_max"], b["P_min"], b["P_max"]) == (1423, 1425, 1073, 1075)


def test_example_5_boot_change_unavailable():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    en2 = SynthNode(E, boot_nonce=0xE2)
    sc.feed("PE", en2.boot(), 22.0)
    sc.feed("PE", en2.state(S=2440, T=2440, F=4), 25.0)
    sc.feed("PE", en2.state(S=2900, T=2900, F=4), 26.0)
    b = ev(sc, r1, r2)["balanco_tx_rx"]
    assert b["classe"] == "indisponivel" and b["razao_indisponibilidade"] == "sem_checkpoints"
    assert b["C"] is None and b["P_min"] is None


def test_example_6_inflight_seq_at_checkpoint():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    sc.feed("PE", en.tx_fail(3, 2438), 24.5)
    sc.feed("PE", en.state(S=2440, F=6, L=2438, K=1), 25.0)
    sc.feed("PE", en.tx_fail(3, 2440), 25.5)
    sc.feed("PE", en.state(S=2900, F=7, L=2440, K=0), 26.0)
    sc.feed("PE", en.state(S=3000, F=7, L=2440, K=0), 27.0)
    out = ev(sc, r1, r2)
    b = out["balanco_tx_rx"]
    assert b["classe"] == "limites_condicionais"
    assert (b["A_min"], b["A_max"], b["P_min"], b["P_max"]) == (1424, 1425, 1074, 1075)   # contém o real 1074


def test_example_7_undetected_restart_of_E():
    sc = Sc()
    en = sc.node("PE", E, 0xB1)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    sc.feed("PR", rn.state(S=0), 1.0)
    sc.feed("PE", en.state(S=990), 10.0)
    rn.table[E - 1].update({"decoded_k": 1, "reported_k": 1, "last_seq_k": 1000})
    sc.feed("PR", rn.rx(E, 1000), 11.0)
    r1 = sc.feed("PR", rn.state(S=0), 12.0)
    for sq in range(1001, 1101):
        sc.feed("PR", rn.rx(E, sq), 12.5)
    en2 = SynthNode(E, boot_nonce=0xB2)                            # E reinicia (b2)
    sc.feed("PE", en2.boot(), 15.0)
    sc.feed("PE", en2.state(S=900, T=900), 16.0)
    for sq in range(1321, 1401):
        sc.feed("PR", rn.rx(E, sq), 17.0)
    rn.table[E - 1].update({"decoded_k": 181, "reported_k": 181, "last_seq_k": 1400})
    r2 = sc.feed("PR", rn.state(S=0), 18.0)
    sc.feed("PR", rn.state(S=0), 19.0)
    sc.feed("PE", en2.state(S=1500, T=1500), 25.0)
    sc.feed("PE", en2.state(S=1600, T=1600), 26.0)
    b = ev(sc, r1, r2)["balanco_tx_rx"]
    assert b["classe"] == "indisponivel" and b["razao_indisponibilidade"] == "B_a_falsa"
    assert b["margens_s"]["m_a"] < 0


def test_example_8_initial_sequence_s0_zero_unavailable():
    sc = Sc()
    en = sc.node("PE", E, 0xC1)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    sc.feed("PE", en.state(S=0, T=0), 0.5)
    r0 = sc.feed("PR", rn.state(S=0), 1.0)                          # last_seq_E = 0
    rn.table[E - 1].update({"decoded_k": 1, "reported_k": 1, "last_seq_k": 12})
    sc.feed("PR", rn.rx(E, 12), 1.5)
    r1 = sc.feed("PR", rn.state(S=0), 2.0)
    assert r1.f["tabela"][0]["seg"] == 0                            # 1.ª receção não muda seg
    b = ev(sc, r0, r1)["balanco_tx_rx"]
    assert b["classe"] == "indisponivel" and b["razao_indisponibilidade"] == "s0_zero"


# =============================================================================
# T4(b) classes e API; T4(c) violação global e persistente
# =============================================================================
API_KEYS = {"classe", "garantia", "P_min", "P_max", "A_min", "A_max", "C", "D", "premissas", "margens_s",
            "proveniencia_lambda", "razao_indisponibilidade", "prov"}


def test_t4b_unavailable_before_characterization_with_correct_reason():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=4, L=611), dict(S=2900, F=4, L=611)])
    b = sc.hub.evaluate_interval(E, R, r1, r2)["balanco_tx_rx"]               # premissas reais (nada caracterizado)
    assert b["classe"] == "indisponivel" and b["razao_indisponibilidade"] == "H_lambda_nao_caracterizada"
    b2 = ev(sc, r1, r2, {"H_cancel": "nao_caracterizada", "H_lambda": "caracterizada", "Lambda_s": 0.2})["balanco_tx_rx"]
    assert b2["classe"] == "indisponivel" and b2["razao_indisponibilidade"] == "H_cancel_nao_caracterizada"
    for obj in (b, b2):
        assert set(obj) == API_KEYS
        assert obj["garantia"] == "condicional" and obj["classe"] in BALANCE_CLASSES
        assert obj["razao_indisponibilidade"] in RAZOES
        assert obj["C"] is None and obj["P_min"] is None and obj["P_max"] is None
        assert set(obj["premissas"]) == {"H_cancel", "H_lambda"}
        assert set(obj["margens_s"]) == {"m_a", "m_b"}
        assert set(obj["proveniencia_lambda"]) == {"Lambda_s", "E9_id", "estado_H_lambda", "frames"}
        assert obj["premissas"]["H_lambda"]["natureza"] == "empirico"
    assert "exato" not in [b["classe"], b2["classe"]]


def test_t4b_api_never_unqualified_exact_and_hub_pipeline_stores():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=4, L=611), dict(S=2900, F=4, L=611)])
    api = sc.hub.api_balanco(E, R)
    assert len(api["avaliacoes"]) >= 2                              # caminho automático do hub
    assert {i["balanco_tx_rx"]["razao_indisponibilidade"] for i in api["avaliacoes"]} <= {
        "H_lambda_nao_caracterizada", "s0_zero"}
    for item in api["avaliacoes"]:
        assert item["balanco_tx_rx"]["classe"] != "exato"
        assert set(item["balanco_tx_rx"]) == API_KEYS
    json.dumps(api)                                                 # serializável


def test_t4c_violation_is_global_and_persistent(tmp_path):
    path = str(tmp_path / "premissas.json")
    sc = Sc(path)
    sc.hub.premissas.registar_e9("E9-test", "2026-12-04", "host-teste", 0.2)
    sc.hub.premissas.registar_e8({"id": "E8-test", "data": "2026-12-04", "n_cancelamentos": 1500,
                                  "n_com_seq": 1400, "Pi_estimada": 10.0, "k95_rob_estimado": None,
                                  "k95_ind_estimado": 600}, n_violacoes=0)
    assert sc.hub.premissas.h_cancel == "caracterizada"
    en = sc.node("PE", E, 0xD1)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    sc.feed("PR", rn.state(S=0), 1.0)
    for i, t in enumerate((2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0)):
        sc.feed("PE", en.state(S=100 * (i + 1)), t)
    # injeção: R reporta duas vezes a mesma (E, X) no mesmo arranque de E e de R
    rn.table[E - 1].update({"decoded_k": 2, "reported_k": 2, "last_seq_k": 250})
    sc.feed("PR", rn.rx(E, 250), 3.5)
    sc.feed("PR", rn.rx(E, 250), 3.6)
    sc.feed("PR", rn.state(S=0), 4.0)
    sc.feed("PR", rn.state(S=0), 5.0)
    sc.feed("PR", rn.state(S=0), 6.0)
    assert sc.hub.premissas.h_cancel == "violada"
    evs = sc.hub.api_balanco(E, R)["avaliacoes"]
    assert evs
    for item in evs:
        bt = item["balanco_tx_rx"]
        assert bt["classe"] == "indisponivel" and bt["razao_indisponibilidade"] == "H_cancel_violada"
        assert bt["C"] is None and bt["A_min"] is None and bt["P_max"] is None
    # reinício do backend: o estado não regressa a caracterizada
    hub2 = TelemetryV2Hub(premissas_path=path)
    assert hub2.premissas.h_cancel == "violada"
    # novo E8 sem justificação não repõe; com justificação e E8 caracterizado repõe
    assert hub2.premissas.registar_e8({"id": "E8-2", "data": "x", "n_cancelamentos": 2000, "n_com_seq": 1900,
                                       "Pi_estimada": 20.0, "k95_rob_estimado": None,
                                       "k95_ind_estimado": 300}, n_violacoes=0) == "violada"
    assert hub2.premissas.registar_e8({"id": "E8-3", "data": "x", "n_cancelamentos": 2000, "n_com_seq": 1900,
                                       "Pi_estimada": 20.0, "k95_rob_estimado": None,
                                       "k95_ind_estimado": 300}, n_violacoes=0,
                                      decisao_saida={"justificacao": "alteração de firmware X"}) == "caracterizada"


def test_violation_not_confirmed_without_lambda_characterization():
    sc = Sc()
    en = sc.node("PE", E, 0xD1)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    sc.feed("PR", rn.state(S=0), 1.0)
    for i, t in enumerate((2.0, 3.0, 4.0, 5.0, 6.0)):
        sc.feed("PE", en.state(S=100 * (i + 1)), t)
    rn.table[E - 1].update({"decoded_k": 2, "reported_k": 2, "last_seq_k": 250})
    sc.feed("PR", rn.rx(E, 250), 3.5)
    sc.feed("PR", rn.rx(E, 250), 3.6)
    for t in (4.0, 5.0, 6.0):
        sc.feed("PR", rn.state(S=0), t)
    assert sc.hub.premissas.h_cancel == "nao_caracterizada"
    c = sc.hub.api_premissas()["candidatos_violacao"]
    assert c and c[0]["estado"] == "nao_confirmavel"


# =============================================================================
# T4(f) — cálculo do E8 e contraexemplos (§16 E8)
# =============================================================================
def test_e8_concentration_counterexample_true_values():
    p = [0.01] * 900 + [0.5] * 100
    r = e8_indicadores(p, 1000)
    assert r["Pi_estimada"] == pytest.approx(59.0)
    assert r["k95_ind_estimado"] == 300 and r["k95_rob_estimado"] is None
    # 100 violações nos 900 de p = 0,01: P(≥1) = 1 − 0,99¹⁰⁰ ≈ 0,63 < 0,95 apesar de q = 0,1 > ln20/Π
    assert 1 - 0.99 ** 100 == pytest.approx(0.634, abs=1e-3)
    assert LN20 / 59.0 == pytest.approx(0.0508, abs=1e-3)


def test_e8_suppressed_count_as_zero_and_informativeness_equivalence():
    r = e8_indicadores([0.5] * 5, 1000)
    assert r["n_cancelamentos"] == 1000 and r["n_com_seq"] == 5
    assert r["Pi_estimada"] == pytest.approx(2.5) and r["k95_ind_estimado"] is None   # Π < ln 20
    r2 = e8_indicadores([0.5] * 7, 1000)
    assert (r2["Pi_estimada"] >= LN20) == (r2["k95_ind_estimado"] is not None)
    assert r2["k95_ind_estimado"] == 999                            # 993 zeros primeiro, depois 6 × 0,5 = 3,0 ≥ ln 20


def test_e8_states():
    assert e8_estado(999, 100.0, 0) == "nao_caracterizada"
    assert e8_estado(1000, 2.9, 0) == "nao_caracterizada"
    assert e8_estado(1000, 3.0, 0) == "caracterizada"
    assert e8_estado(5000, 100.0, 1) == "violada"


def test_e8_receiver_selection_uses_disjoint_halves():
    r = e8_select_and_estimate({"R2": (90, 100), "R3": (95, 100)}, {"R2": (99, 100), "R3": (40, 100)})
    assert r["R_star"] == "R3" and r["p_hat"] == pytest.approx(0.40) and r["n_pares"] == 100


def test_e8_counterexample_k95_rob_defined_but_true_undefined():
    rnd = random.Random(5)
    p_true, m = 0.85, 40
    p_hat = [sum(rnd.random() < p_true for _ in range(m)) / m for _ in range(1000)]
    r = e8_indicadores(p_hat, 1000)
    assert r["k95_rob_estimado"] is not None                        # estimado definido…
    assert e8_indicadores([p_true] * 1000, 1000)["k95_rob_estimado"] is None   # …verdadeiro não


def test_e8_counterexample_pi_criterion_passes_with_true_sum_below_ln20():
    np = pytest.importorskip("numpy")
    rng = np.random.default_rng(1)
    n, p, m, reps = 1000, 0.0029, 600, 4000
    S = rng.binomial(m, p, size=(reps, n)).sum(1) / m
    frac = float((S >= LN20).mean())
    assert n * p < LN20
    assert 0.05 < frac < 0.13                                       # ≈ 8,5 % (20 000 réplicas no relatório)


def test_e8_worst_case_coverage_true_k95_ind_independent():
    """Garantia verdadeira (nível 1): violações nos k menores p, deteções independentes."""
    rnd = random.Random(11)
    p = sorted([0.01] * 900 + [0.5] * 100)
    k = e8_indicadores(p, 1000)["k95_ind_estimado"]                 # aqui calculado com os p verdadeiros
    reps, hit = 3000, 0
    for _ in range(reps):
        if any(rnd.random() < p[i] for i in range(k)):
            hit += 1
    freq = hit / reps
    se = math.sqrt(0.95 * 0.05 / reps)
    assert freq >= 0.95 - 3 * se


# =============================================================================
# E9 — Λ e envelope inferior
# =============================================================================
def test_e9_lambda_choice_and_support_line():
    assert e9_escolher_lambda([0.01, 0.05]) == pytest.approx(0.2)
    assert e9_escolher_lambda([0.3]) == pytest.approx(0.6)
    pts = [(0, 1.0), (1, 0.5), (2, 0.7), (3, 0.2), (4, 0.9)]
    a, b = lower_support_line(pts, 2.0)
    assert all(y >= a * x + b - 1e-12 for x, y in pts)


# =============================================================================
# §10 — DW→TL, casos C1–C6
# =============================================================================
F0 = 63897.6


def _conv(n_anchors, period_s, spread=5):
    c = DwTlConverter()
    for i in range(n_anchors):
        tl = int(1e9 + i * period_s * 1e6)
        c.add_anchor(tl, int(tl * F0) % (1 << 40), spread)
    return c


def test_dwtl_c1_precise():
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 400_000
    rx_dw = int(t * F0) % (1 << 40)
    r = c.convert(rx_dw, t)
    assert r["desfecho"] == "precisa" and r["U_us"] == pytest.approx(6.14, abs=0.01)
    assert r["E_us"] == pytest.approx(20006, abs=1)
    assert r["tl_rx_us"] == pytest.approx(t, abs=1.0)


def test_dwtl_c2_stale_anchors_degraded():
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 120_000_000
    r = c.convert(int(t * F0) % (1 << 40), t)
    assert r["desfecho"] == "degradada" and r["U_us"] == pytest.approx(118, abs=1)


def test_dwtl_c3_single_anchor():
    c = _conv(1, 1.0)
    t = c.anchors[-1][0] + 2_000_000
    r = c.convert(int(t * F0) % (1 << 40), t)
    assert r["desfecho"] == "degradada" and r["U_us"] == pytest.approx(206, abs=1)


def test_dwtl_c4_no_anchor_and_c5_too_far():
    assert DwTlConverter().convert(0, 10 ** 9)["desfecho"] == "dw_nao_resolvido"
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 12 * 3600 * 10 ** 6
    r = c.convert(int(t * F0) % (1 << 40), t)
    assert r["desfecho"] == "dw_nao_resolvido" and r["E_us"] == pytest.approx(9.35e6, rel=0.01)


def test_dwtl_inconsistent_reachable_residual_not_c6():
    """Resíduo ATINGÍVEL (+5 s < W/2) fora de [−(L+U), U] → DW inconsistente. NÃO é o caso C6."""
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 400_000
    rx_dw = int((t + 5_000_000) * F0) % (1 << 40)
    assert c.convert(rx_dw, t)["desfecho"] == "dw_inconsistente"


W_US = (1 << 40) / F0


@pytest.mark.xfail(strict=True, reason="§10 C6 (resíduo +17,207 s → DW inconsistente) é incompatível com "
                                       "k = round((D̂ − rx_dw)/W): |resíduo| ≤ W/(2·f₀(1+ε̂)) ≈ 8,60 s")
def test_dwtl_c6_original_vector_as_specified():
    """Vetor original do C6: rx_dw de um instante uma volta (W = 17,2074 s) à frente. A expetativa
    normativa (DW inconsistente) é codificada literalmente e falha: o teste documenta a incompatibilidade."""
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 400_000
    rx_dw = int((t + W_US) * F0) % (1 << 40)                       # resíduo verdadeiro +17,207 s
    assert c.convert(rx_dw, t)["desfecho"] == "dw_inconsistente"


def test_dwtl_c6_full_lap_aliases_and_residual_bound():
    """Demonstração da incompatibilidade: uma volta inteira é indistinguível (aliasing) e o resíduo
    calculado nunca excede W/(2·f₀(1+ε̂)) em módulo."""
    c = _conv(31, 1.0)
    t = c.anchors[-1][0] + 400_000
    r = c.convert(int((t + W_US) * F0) % (1 << 40), t)
    assert r["desfecho"] == "precisa" and abs(r["tl_rx_us"] - t) < 1.0      # +W confundido com 0
    rnd = random.Random(3)
    for _ in range(2000):
        rx = rnd.randrange(1 << 40)
        rr = c.convert(rx, t)
        if "residuo_us" in rr:
            assert abs(rr["residuo_us"]) <= W_US / 2 + 1.0
        elif "tl_rx_us" in rr:
            assert abs(rr["tl_rx_us"] - t) <= W_US / 2 + 1.0


def test_dwtl_t5_property_never_wrong_lap_when_E_below_limit():
    """T5 (parcial, SINTÉTICO): com âncoras com jitter ≤ spread e ε verdadeiro de 30 ppm, as
    conversões aceites têm |erro| ≤ U e nunca uma volta errada enquanto E < 7,60 s."""
    rnd = random.Random(9)
    eps_true, spread = 30e-6, 8
    for trial in range(30):
        c = DwTlConverter()
        base = int(1e9 + trial * 1e7)
        dw0 = rnd.randrange(1 << 40)
        clock = lambda tl: dw0 + (tl - base) * F0 * (1 + eps_true)
        for i in range(31):
            tl = base + i * 1_000_000
            jitter = rnd.uniform(-spread / 2, spread / 2)
            c.add_anchor(tl, int(clock(tl + jitter)) % (1 << 40), spread)
        for _ in range(20):
            t = base + 30_000_000 + rnd.randrange(0, 3_000_000_000)
            r = c.convert(int(clock(t)) % (1 << 40), t)
            if r["desfecho"] in ("precisa", "degradada"):
                assert abs(r["tl_rx_us"] - t) <= r["U_us"] + 1e-6
            else:
                assert r["desfecho"] == "dw_nao_resolvido"          # E ≥ 7,60 s: nunca aceita


def test_expand_tl_u32():
    ref = 5 * (1 << 32) + 100
    assert expand_tl_u32(50, ref) == 5 * (1 << 32) + 50
    assert expand_tl_u32((1 << 32) - 10, ref) == 4 * (1 << 32) + (1 << 32) - 10
    assert expand_tl_u32(1, None) is None


# =============================================================================
# §9.4 — pertença depois de um reinício cujo BOOT se perdeu (duas regras; literal por omissão)
# =============================================================================
def _lost_boot_scenario(regra):
    hub = TelemetryV2Hub(None, regra_pertenca=regra)
    hub.set_expected_node("PE", 1)
    n1 = SynthNode(1, boot_nonce=0x01)
    hub.ingest("PE", decode_v2_frame(n1.boot()), T=0)
    for i in range(1, 4):
        hub.ingest("PE", decode_v2_frame(n1.state(S=10 * i)), T=i * SEC)
    for j in range(200):                                    # frame_seq bem acima de 0
        hub.ingest("PE", decode_v2_frame(n1.rx(4, 1000 + j)), T=int(3.5 * SEC))
    n2 = SynthNode(1, boot_nonce=0x02)                       # reinício; BOOT perdido no link
    n2.boot()                                                # consome frame_seq 0, não é entregue
    orphan = hub.ingest("PE", decode_v2_frame(n2.rx(4, 7)), T=5 * SEC)      # recuo de frame_seq
    first = hub.ingest("PE", decode_v2_frame(n2.state(S=1)), T=6 * SEC)
    return hub, orphan, first


def test_membership_literal_rule_is_default():
    hub, orphan, first = _lost_boot_scenario("literal")
    assert hub.regra_pertenca == "literal" and TelemetryV2Hub(None).regra_pertenca == "literal"
    assert orphan.boot == 0x01                               # §9.4 literal: arranque do último marcador
    assert hub.ports["PE"].boots[0x01].T_last == 5 * SEC     # T_last(b1) estendido pelo frame órfão
    assert not orphan.suspect and first.boot == 0x02          # recuo legitimado pelo novo boot_nonce


def test_membership_conservative_rule_optional():
    hub, orphan, first = _lost_boot_scenario("conservadora")
    assert orphan.boot is None                                # sem arranque atribuído
    assert hub.ports["PE"].boots[0x01].T_last < 5 * SEC
    assert not orphan.suspect and first.boot == 0x02
    with pytest.raises(ValueError):
        TelemetryV2Hub(None, regra_pertenca="outra")
