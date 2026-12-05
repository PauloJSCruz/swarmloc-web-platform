#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_uwb_monitor.py

Testes do agregado só-de-leitura LiveTelemetryEngine._build_uwb_monitor()
(rota /api/live/uwb_monitor, página de Monitorização UWB).

Valida com mensagens sintéticas no formato produzido pelo backend:
  1. Classificação por tipo (RX 7B, RX ASCII, TX, TWR, sync, raw, swarm_role).
  2. Anúncios [TDOA:TX] NÃO contam como medições.
  3. RX 7B inválidos não expõem distâncias (nem o placeholder 0.0 de dist_comp_m).
  4. Timestamps só de linhas ASCII com [TL|TG]; o 7B (timestamps anexados) fica excluído.
  5. Drift, β, estado do relógio, ronda de sincronização e anúncios de rotação extraídos.
  6. Não altera o estado do engine (só leitura) e funciona com buffer vazio.
"""
import os
import sys
import copy

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(REPO_ROOT, "python"), REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import data_analysis


def _eng():
    e = data_analysis.LiveTelemetryEngine()
    e.raw_capture = None
    return e


def _m(i, node, typ, text="", method=None, valid=True, status="OK", parsed=None, **kw):
    d = {"id": i, "epoch": 1000.0 + i * 0.01, "node_id": node, "port": "COMX", "type": typ,
         "ranging_method": method, "text": text, "is_valid": valid, "status": status,
         "parsed": parsed or {}}
    d.update(kw)
    return d


def _fixture():
    return [
        _m(1, "0004", "tdoa", "[BIN:7B] Beacon #1 de Master 0x0003 | Dist: 3.4940m", "OWR_SYNC_BINARY_7B",
           True, "OK", {}, dist_m=3.494, raw_dist_m=3.494, dist_comp_m=1.66, ref_dist_m=1.66, seq=100, seq_raw=100,
           seq_delta=1, t_local_us=5, t_global_us=5, fw_sync_ok=True, fw_dist_valid=True, invalid_reason=None),
        _m(2, "0004", "tdoa", "[BIN:7B] Beacon #2 de Master 0x0003 | A aguardar sinc", "OWR_SYNC_BINARY_7B",
           False, "SYNC_INVALID", {}, dist_m=None, raw_dist_m=None, dist_comp_m=0.0, seq=101, seq_raw=101, seq_delta=1,
           fw_sync_ok=False, fw_dist_valid=False, invalid_reason="fw_sync_flag_0"),
        _m(3, "0004", "tdoa",
           "[TL:10.0000000s|TG:9.5000000s] [TDOA:RX  ] Beacon #3 de Node 0x0002 (Slot: 2) | Origem: LIDER | Dist:   0.8630m | Freq RF:  360.8 Hz (PDR:  25.0%) | ToF:  +2.880ns | Deriva: +1.437ppm",
           "OWR_SYNC_TOF", True, "OK",
           {"src": "0002", "dist_m": 0.863, "raw_dist_m": 0.863, "dist_comp_m": 0.863, "tof_ns": 2.88,
            "clock_drift_ppm": 1.437, "rf_freq_hw": 360.8, "pdr_pct": 25.0, "sync_state": "synchronized",
            "t_local_us": 10_000_000, "t_global_us": 9_500_000}),
        _m(4, "0002", "tdoa", "[TL:20.0000000s|TG:20.7000000s] [TDOA:TX  ] Beacon #4 emitido por Node 0x0002 (Slot: 2)",
           None, True, "OK", {"src": "0002", "seq": 4, "slot_idx": 2, "t_local_us": 20_000_000, "t_global_us": 20_700_000},
           src_addr="0x0001"),
        _m(5, "0004", "twr",
           "[TL:11.0000000s|TG:10.5000000s] [SYNC:TWR ] #5 Sincronizacao com Master 0x0003: BEM-SUCEDIDA! | Dist:   0.5769m | Deriva: +0.453ppm",
           "DS_TWR", True, "OK", {"src": "0004", "dst": "0003", "dist_m": 0.5769, "clock_drift_ppm": 0.453,
                                  "t_local_us": 11_000_000, "t_global_us": 10_500_000}),
        _m(6, "0004", "sync", "            Deriva (Alpha):    1.00000045 ( +0.45 ppm)", None, True, "OK",
           {"clock_drift_ppm": 0.45}),
        _m(7, "0003", "sync", "[SYNC:TWR ] Ronda de Sincronizacao #18094 (Periodo: 1.000 s / 1000 ms | 5 Slaves)"),
        _m(8, "0004", "raw", "            Offset (Beta):     -61976453397 ticks (-969.934 ms)"),
        _m(9, "0004", "raw", "            Estado do Relogio: SINCRONIZADO COM SUCESSO (4 pares de calibracao)"),
        _m(10, "0004", "swarm_role",
           "[TL:12.0000000s|TG:12.3000000s] [SWARM:ROLE] Node 0x0004 assumiu LIDERANCA do enxame (Epoch: 4, Ronda: 21723, Proximo: 0x0005)",
           None, True, "OK", {"current_master": "0004", "next_master": "0005",
                              "t_local_us": 12_000_000, "t_global_us": 12_300_000}),
        _m(11, "0003", "swarm_role",
           "[TL:12.0100000s|TG:12.3100000s] [SWARM:ROLE] Node 0x0003 cedeu lideranca a Node 0x0004 (Epoch: 4, Ronda: 21723, confirmado em 41 ms)"),
    ]


def test_empty_buffer_is_valid():
    e = _eng()
    out = e._build_uwb_monitor()
    assert out["window"]["n_messages"] == 0
    assert set(out["nodes"].keys()) == {"0001", "0002", "0003", "0004", "0005", "0006"}
    assert out["swarm_role"] == []


def test_classification_and_tx_not_a_measurement():
    e = _eng()
    e.messages = _fixture()
    out = e._build_uwb_monitor()
    n4, n2 = out["nodes"]["0004"], out["nodes"]["0002"]
    assert n4["counts"]["rx_bin7"] == 2
    assert n4["counts"]["rx_ascii"] == 1
    assert n4["counts"]["twr_ascii"] == 1
    assert n4["counts"]["sync"] == 1 and n4["counts"]["raw"] == 2
    assert n2["counts"] == {"tx_notice": 1}          # anúncio TX não é RX nem medição
    assert n2["rx_bin7_valid"] == 0 and n2["rx_ascii"] == []
    assert n2["tx_last"]["emitter"] == "0002"         # emissor do parsed, não o src_addr de topo (0x0001)


def test_invalid_7b_exposes_no_distance():
    e = _eng()
    e.messages = _fixture()
    n4 = e._build_uwb_monitor()["nodes"]["0004"]
    assert n4["rx_bin7_valid"] == 1 and n4["rx_bin7_invalid"] == 1
    assert n4["rx_bin7_invalid_status"] == {"SYNC_INVALID": 1}
    assert n4["rx_bin7_invalid_reason"] == {"fw_sync_flag_0": 1}
    assert n4["rx_bin7_flags"] == {"11": 1, "10": 0, "01": 0, "00": 1}
    last = n4["last_rx_bin7"]
    assert last["valid"] is False
    assert last["dist_m"] is None and last["raw_dist_m"] is None
    assert "dist_comp_m" not in last                 # F10: não há distância "compensada"
    assert last["twr_ref_m"] is None                 # sem referência TWR → None (nunca 0)
    assert [s["dist_m"] for s in n4["rx_bin7_valid_samples"]] == [3.494]


def test_timestamps_only_from_ascii_headers():
    e = _eng()
    e.messages = _fixture()
    n4 = e._build_uwb_monitor()["nodes"]["0004"]
    kinds = [t["kind"] for t in n4["ascii_ts"]]
    assert "rx_ascii" in kinds and "twr_ascii" in kinds and "swarm_role" in kinds
    assert all(t["id"] != 1 for t in n4["ascii_ts"])  # o 7B (id 1) não fornece timestamps
    rx = [t for t in n4["ascii_ts"] if t["kind"] == "rx_ascii"][0]
    assert rx["t_global_us"] - rx["t_local_us"] == -500_000


def test_sync_drift_beta_clock_round_and_roles():
    e = _eng()
    e.messages = _fixture()
    out = e._build_uwb_monitor()
    n4 = out["nodes"]["0004"]
    kinds = {(d["kind"], d["ppm"]) for d in n4["drift"]}
    assert ("rx_ascii", 1.437) in kinds and ("twr_sync", 0.453) in kinds and ("alpha", 0.45) in kinds
    assert [d["ref"] for d in n4["drift"] if d["kind"] == "twr_sync"] == ["0003"]
    assert n4["beta"][0]["ticks"] == -61976453397 and abs(n4["beta"][0]["ms"] + 969.934) < 1e-9
    assert n4["clock_state"]["text"].startswith("SINCRONIZADO COM SUCESSO")
    assert n4["sync_ok_lines"][0]["master"] == "0003"
    assert out["nodes"]["0003"]["sync_round_last"]["round"] == 18094
    r = {(x["node_id"], x["assumed"], x["ceded"], x["swarm_epoch"], x["round"]) for x in out["swarm_role"]}
    assert ("0004", True, False, 4, 21723) in r and ("0003", False, True, 4, 21723) in r
    rx = n4["rx_ascii"][0]
    assert rx["src"] == "0002" and rx["leader"] is True and rx["rf_freq_hw"] == 360.8 and rx["valid"] is True


def test_read_only_does_not_mutate_engine():
    e = _eng()
    e.messages = _fixture()
    before = copy.deepcopy(e.messages)
    mr_before = dict(e.master_rotation)
    e._build_uwb_monitor()
    assert e.messages == before
    assert e.master_rotation == mr_before
