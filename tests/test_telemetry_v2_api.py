# -*- coding: utf-8 -*-
"""Telemetria v2 — contrato HTTP da API (§14), servidor em processo, porta efémera.

Os frames injetados são SINTÉTICOS e entram só no hub deste processo de teste (nunca na Live).
Também verifica o caminho real da aquisição: bytes → BinaryStreamParser → _processing_loop → hub.
"""
import http.server
import json
import os
import queue
import sys
import threading
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
sys.path.insert(0, os.path.dirname(__file__))

import data_analysis as da  # noqa: E402
from telemetry_v2_engine import TelemetryV2Hub  # noqa: E402
from v2_synth import SynthNode  # noqa: E402

API_KEYS = {"classe", "garantia", "P_min", "P_max", "A_min", "A_max", "C", "D", "premissas", "margens_s",
            "proveniencia_lambda", "razao_indisponibilidade", "prov"}
E8_KEYS = {"id", "data", "n_cancelamentos", "n_com_seq", "natureza", "limite_confianca", "Pi_estimada",
           "k95_rob_estimado", "k95_ind_estimado", "criterio_informatividade", "premissas_estatisticas"}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    hub = TelemetryV2Hub(premissas_path=str(tmp_path / "premissas.json"))
    monkeypatch.setattr(da, "TELEMETRY_V2_HUB", hub)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), da.SwarmLocHttpHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield hub, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _run_processing(engine, port, chunks):
    """Executa o _processing_loop real da aquisição com os bytes dados."""
    engine.rx_queues[port] = queue.Queue()
    engine.port_acq[port] = {"bytes_processed": 0}
    engine.active_serials[port] = object()
    engine.running = True
    for c in chunks:
        engine.rx_queues[port].put((c, 0.0, 0.0))
    engine.rx_queues[port].put(None)
    engine._processing_loop(port)


def test_api_endpoints_contract_via_acquisition_path(server):
    hub, base = server
    eng = da.LiveTelemetryEngine()
    en, rn = SynthNode(1, boot_nonce=0xE1), SynthNode(4, boot_nonce=0xA4)
    e_bytes = en.boot() + en.state(S=10)
    r_bytes = rn.boot() + rn.state(S=0) + rn.rx(1, 10)
    rn.table[0].update({"decoded_k": 1, "reported_k": 1, "last_seq_k": 10})   # contadores depois do RX
    r_bytes += rn.state(S=0) + rn.state(S=0) + rn.state(S=0)
    _run_processing(eng, "COMTESTE1", [e_bytes, b"linha ascii legada\n"])
    _run_processing(eng, "COMTESTE4", [r_bytes[:100], r_bytes[100:]])

    st, status = get(base + "/api/v2/telemetry/status")
    assert st == 200 and status["versao_contrato"] == "v2.3.2"
    p4 = status["portas"]["COMTESTE4"]
    assert p4["node"] == 4 and p4["parser"]["v2_frames_ok"] == 6 and p4["parser"]["v2_crc_fail"] == 0
    assert p4["ultimo_estado"]["calculado_backend"]["invariantes"]["violacoes"] == []
    assert p4["ultimo_estado"]["calculado_backend"]["prov"] == "Calc-be"
    assert p4["ultimo_estado"]["inferido_backend"]["prov"] == "Inf-be"
    assert p4["ultimo_estado"]["recebido"]["prov"]["tx_started"] == "Calc-fw"
    assert status["telemetria_v2"]["estado"] == "disponivel"

    st, prem = get(base + "/api/v2/telemetry/premissas")
    assert prem["premissas"]["H_cancel"]["estado"] == "nao_caracterizada"
    assert prem["premissas"]["H_lambda"]["natureza"] == "empirico"

    st, bal = get(base + "/api/v2/telemetry/balanco?emissor=0x0001&recetor=0x0004")
    assert st == 200 and bal["avaliacoes"]
    for item in bal["avaliacoes"]:
        bt = item["balanco_tx_rx"]
        assert set(bt) == API_KEYS
        assert bt["garantia"] == "condicional" and bt["classe"] == "indisponivel"
        assert bt["razao_indisponibilidade"] in ("H_lambda_nao_caracterizada", "s0_zero")
        assert bt["C"] is None and bt["P_min"] is None
        assert item["lado_uart"] is None or item["lado_uart"]["garantia"] == "analitica"


def test_api_e8_object_fields_and_null_confidence(server):
    hub, base = server
    hub.premissas.registar_e8({"id": "E8-x", "data": "2026-12-04", "n_cancelamentos": 1200, "n_com_seq": 1100,
                               "Pi_estimada": 4.2, "k95_rob_estimado": None, "k95_ind_estimado": 900},
                              n_violacoes=0)
    st, prem = get(base + "/api/v2/telemetry/premissas")
    e8 = prem["premissas"]["H_cancel"]["E8"]
    assert set(e8) == E8_KEYS
    assert e8["natureza"] == "estimativa_engenharia" and e8["limite_confianca"] is None
    assert e8["criterio_informatividade"] == "operacional"
    assert e8["premissas_estatisticas"] == {"Pi_estimada": ["H_rep"], "k95_rob_estimado": ["H_rep"],
                                            "k95_ind_estimado": ["H_rep", "H_ind"]}
    assert e8["k95_rob_estimado"] is None and prem["premissas"]["H_cancel"]["estado"] == "caracterizada"


def test_api_bad_params(server):
    hub, base = server
    try:
        urllib.request.urlopen(base + "/api/v2/telemetry/balanco?emissor=x", timeout=5)
        assert False
    except urllib.error.HTTPError as e:
        assert e.code == 400
