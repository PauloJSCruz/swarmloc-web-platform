#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_master_identification.py — C-R1a: identificação do Master no arranque.

Linhas no formato exato do firmware (uwb_tasks.c). Só um anúncio [SWARM:ROLE] confirma a
liderança; outra telemetria pode, no máximo, identificar um CANDIDATO não confirmado; um beacon
de Slave nunca identifica Master.
"""
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(REPO_ROOT, "python"), REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import data_analysis

P2N = {"COM6": "0001", "COM5": "0002", "COM7": "0003", "COM4": "0004", "COM13": "0005", "COM14": "0006"}
N2P = {v: k for k, v in P2N.items()}

TX_SLAVE = "[TL:151606.9036350s|TG:151606.2906080s] [TDOA:TX  ] Beacon #37496154 emitido por Node 0x{n} (Slot: 2)"
TX_MASTER = ("[TL:151607.1000000s|TG:151607.1000000s] [TDOA:TX  ] Beacon #37496200 emitido por Master 0x{n} "
             "(Slot: 6, Taxa RF: 1436.0 Hz) | Proximo Sync em  500 ms")
RX_SLAVE_ORIGIN = ("[TL:151607.2000000s|TG:151607.0000000s] [TDOA:RX  ] Beacon #37496210 de Node 0x{n} (Slot: 3) | "
                   "Origem: SLAVE | Dist:   0.8630m | Freq RF:  360.8 Hz (PDR:  25.0%) | ToF:  +2.880ns | Deriva: +1.437ppm | Sinc: OK (ha 30 ms)")
RX_AWAIT = ("[TL:151607.2000000s|TG:151607.2000000s] [TDOA:RX  ] Beacon #37496210 de Node 0x{n} (Slot: 3) | "
            "Freq RF:  360.8 Hz (PDR:  25.0%) | SINAL DETETADO | A aguardar calibracao...")
ROLE_ASSUME = ("[TL:151607.5000000s|TG:151607.5000000s] [SWARM:ROLE] Node 0x{n} assumiu LIDERANCA do enxame "
               "(Epoch: 5, Ronda: 30014, Proximo: 0x0002)")
ROLE_CEDE = ("[TL:151607.5251680s|TG:151608.0651590s] [SWARM:ROLE] Node 0x0006 cedeu lideranca a Node 0x{n} "
             "(Epoch: 5, Ronda: 30014, confirmado em 41 ms)")


_SAVED_CACHE = {}


def setup_module(module):
    _SAVED_CACHE.update(data_analysis.MODULE_IDENTITY_CACHE)


def teardown_module(module):
    data_analysis.MODULE_IDENTITY_CACHE.clear()
    data_analysis.MODULE_IDENTITY_CACHE.update(_SAVED_CACHE)


def _eng():
    for p, n in P2N.items():
        data_analysis.MODULE_IDENTITY_CACHE[p] = {"node_id": n}
    e = data_analysis.LiveTelemetryEngine()
    e.raw_capture = None
    return e


def _feed(e, node, line):
    e._process_line(N2P[node], line)


def _mr(e):
    m = e.master_rotation
    return m.get("current_master_id"), m.get("master_identification"), m.get("master_source"), m.get("master_confirmed")


def test_initial_state_has_no_master():
    assert _mr(_eng()) == (None, "none", None, False)


def test_A_slave_transmits_first_is_not_master():
    e = _eng()
    _feed(e, "0002", TX_SLAVE.format(n="0002"))
    assert _mr(e) == (None, "none", None, False)
    assert e.node_states.get("0002", {}).get("role") != "Master"
    # a página recebe o mesmo estado pelo agregado
    assert e._build_uwb_monitor()["master_rotation"]["master_identification"] == "none"


def test_B_master_transmits_first_is_candidate_until_role():
    e = _eng()
    _feed(e, "0006", TX_MASTER.format(n="0006"))
    assert _mr(e) == ("0006", "candidate", "TX_MASTER_LINE", False)
    _feed(e, "0001", ROLE_ASSUME.format(n="0001"))
    assert _mr(e) == ("0001", "confirmed", "SWARM_ROLE", True)


def test_B2_candidate_confirmed_by_cede_announcement_naming_it():
    e = _eng()
    _feed(e, "0001", TX_MASTER.format(n="0001"))
    assert _mr(e)[1:] == ("candidate", "TX_MASTER_LINE", False)
    _feed(e, "0006", ROLE_CEDE.format(n="0001"))
    assert _mr(e) == ("0001", "confirmed", "SWARM_ROLE", True)


def test_C_normal_start_role_first_is_confirmed():
    e = _eng()
    _feed(e, "0003", ROLE_ASSUME.format(n="0003"))
    assert _mr(e) == ("0003", "confirmed", "SWARM_ROLE", True)
    # telemetria posterior não rebaixa nem substitui a liderança confirmada
    _feed(e, "0002", TX_SLAVE.format(n="0002"))
    _feed(e, "0005", TX_MASTER.format(n="0005"))
    assert _mr(e) == ("0003", "confirmed", "SWARM_ROLE", True)


def test_D_several_slaves_transmit_none_becomes_master():
    e = _eng()
    for n in ("0002", "0003", "0004", "0005"):
        _feed(e, n, TX_SLAVE.format(n=n))
    _feed(e, "0004", RX_SLAVE_ORIGIN.format(n="0003"))      # beacon de Slave recebido
    _feed(e, "0005", RX_AWAIT.format(n="0002"))             # linha sem origem (pode ser Slave)
    assert _mr(e) == (None, "none", None, False)
    assert all(e.node_states.get(n, {}).get("role") != "Master" for n in ("0002", "0003", "0004", "0005"))
    assert e.master_rotation["master_confirmed"] is False


def test_cached_port_role_without_telemetry_is_not_a_candidate():
    """Caso observado ao vivo: no connect, o papel guardado em cache de uma sessão anterior
    (ou 'Master' por omissão no 0x0001) é associado à porta sem qualquer telemetria."""
    e = _eng()
    e._update_node_state("0003", role="Master", port="COM7")      # mesma chamada que connect() faz
    e._update_node_state("0001", role="Master", port="COM6")
    assert _mr(e) == (None, "none", None, False)


def test_id_reply_role_master_is_candidate_not_confirmed():
    e = _eng()
    _feed(e, "0004", "[SWARMLOC:ID] NODE:0x0004 ROLE:MASTER ADDR:4")
    assert _mr(e) == ("0004", "candidate", "SWARMLOC_ID_LINE", False)
    e2 = _eng()
    _feed(e2, "0005", "[SWARMLOC:ID] NODE:0x0005 ROLE:SLAVE ADDR:5")
    assert _mr(e2) == (None, "none", None, False)


def test_E_backend_restart_resets_identification_and_stream():
    e1 = _eng()
    _feed(e1, "0003", ROLE_ASSUME.format(n="0003"))
    a = e1._build_uwb_monitor()
    e2 = _eng()                                             # novo processo/engine
    _feed(e2, "0002", TX_SLAVE.format(n="0002"))
    b = e2._build_uwb_monitor()
    assert a["stream_id"] != b["stream_id"]                 # a página reinicia os cursores (A1)
    assert b["master_rotation"]["master_identification"] == "none"
    assert b["master_rotation"]["master_confirmed"] is False


def test_status_endpoint_exposes_identification_fields():
    e = _eng()
    _feed(e, "0006", TX_MASTER.format(n="0006"))
    mr = e.master_rotation
    assert {"master_identification", "master_source", "master_confirmed", "current_master_id"} <= set(mr)
