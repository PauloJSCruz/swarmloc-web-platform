# -*- coding: utf-8 -*-
"""Telemetria v2 — proveniência/indisponibilidade, E9 em operação, sessão E8, independência de
módulos, fragmentação e endpoints E8/E9. Dados SINTÉTICOS controlados (não experimentais)."""
import http.server
import json
import os
import sys
import threading
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
sys.path.insert(0, os.path.dirname(__file__))

from telemetry_v2 import (decode_v2_frame, encode_rx, encode_state, encode_event, semantic_view,  # noqa: E402
                          EV_MARK, INT32_MIN)
from telemetry_v2_engine import TelemetryV2Hub  # noqa: E402
from binary_protocol import BinaryStreamParser  # noqa: E402
from v2_synth import SynthNode, SEC  # noqa: E402
from test_telemetry_v2_engine import build_common, tail_states, ev, E, R, Sc  # noqa: E402


# ------------------------ ausência ≠ zero; proveniência ------------------------
def test_semantic_view_absence_is_not_zero():
    rx = semantic_view(decode_v2_frame(encode_rx(4, 0, 1, 0, flags=0x00, tof_dtu=INT32_MIN, tg=0)))
    assert rx["valores"]["beacon_seq"] is None and "seq_ausente" in rx["indisponivel"]["beacon_seq"]
    assert rx["valores"]["tof_dtu"] is None and rx["valores"]["distancia_m"] is None
    assert rx["valores"]["tg"] is None
    assert rx["prov"]["emitter"] == "Rec-fw" and rx["prov"]["reject"] == "Calc-fw"
    assert rx["prov"]["distancia_m"] == "Calc-be" and rx["t_host_prov"] == "Calc-be"
    ok = semantic_view(decode_v2_frame(encode_rx(4, 0, 1, 5, flags=0x19, tof_dtu=213, tg=7)))
    assert ok["valores"]["beacon_seq"] == 5 and ok["valores"]["tg"] == 7
    assert ok["valores"]["distancia_m"] == pytest.approx(213 * 299792458 / 63897600000)
    st = semantic_view(decode_v2_frame(encode_state(2, 0, values={"tx_late": 0})))
    assert st["valores"]["tx_late"] == 0 and "tx_late" not in st["indisponivel"]        # zero é zero
    for k in ("anchor_tl", "anchor_dw", "alpha_ppb", "model_age_ms", "temp_c", "last_fail_seq",
              "beacon_seq_last", "last_foreign_emitter", "tg"):
        assert st["valores"][k] is None and k in st["indisponivel"], k
    assert st["valores"]["tabela"][0]["last_seq_k"] is None


# ------------------------------ módulos independentes ------------------------------
def test_modules_independent_state_and_frame_seq():
    sc = Sc()
    a, b = sc.node("PA", 2, 0xA2), sc.node("PB", 3, 0xB3)
    sc.feed("PA", a.boot(), 0.0)
    sc.feed("PB", b.boot(), 0.0)
    for i in range(5):
        sc.feed("PA", a.state(S=0), 1.0 + i)
        sc.feed("PB", b.state(S=0), 1.0 + i)
    pa, pb = sc.hub.ports["PA"], sc.hub.ports["PB"]
    assert pa.current_boot == 0xA2 and pb.current_boot == 0xB3
    assert pa.counts["suspeitos"] == 0 and pb.counts["suspeitos"] == 0
    b2 = SynthNode(3, boot_nonce=0xB4)                              # reinício só do módulo B
    sc.feed("PB", b2.boot(), 7.0)
    sc.feed("PB", b2.state(S=0), 8.0)
    assert pa.current_boot == 0xA2 and pb.current_boot == 0xB4 and pb.boots[0xB3].finished
    assert not pa.boots[0xA2].finished


# --------------------------- fragmentação e "timeouts" ---------------------------
def test_fragmented_frame_after_long_pause_and_disconnect_discard():
    raw = encode_state(4, 0, n_slots=6)
    p = BinaryStreamParser()
    assert list(p.feed(raw[:200])) == []                            # incompleto: espera, sem perda
    # (a especificação não define timeout: a espera é limitada por bytes, ≤ 512 B)
    out = list(p.feed(raw[200:] + encode_rx(4, 1, 1, 1) + encode_rx(4, 2, 1, 2)))
    assert [k for k, _ in out] == ["v2", "v2", "v2"]
    p2 = BinaryStreamParser()                                       # reconexão: parser novo por porta
    out2 = list(p2.feed(raw[200:]))                                 # resto de um frame: nunca aceite
    assert all(k != "v2" for k, _ in out2)


# --------------------------------- E9 em operação ---------------------------------
def _v2_port_with_marks(hub, port, node, delays_ms, rtt_ms=40.0):
    """Estados a 1 Hz com tl coerente; MARK com RTT conhecido; atraso extra nos frames indicados."""
    n = SynthNode(node, boot_nonce=0x77)
    hub.set_expected_node(port, node)
    t0 = 100.0
    recs = []
    hub.ingest(port, decode_v2_frame(n.boot(tl=0)), T=int(t0 * SEC))
    for i in range(1, 30):
        tl_us = i * 1_000_000
        T = t0 + i + delays_ms.get(i, 0.0) / 1000.0
        if i == 5:
            tag = hub.mark_due(port, int((t0 + 4.9) * SEC))
            hub.register_mark_sent(port, tag, int((t0 + 4.9) * SEC))
            mk = n.uart_frames
            n.event_seq += 1
            raw = encode_event(node, mk % 65536, EV_MARK, event_seq=n.event_seq, tl=int(4.95e6), args={"tag": tag})
            n.uart_frames += 1
            hub.ingest(port, decode_v2_frame(raw), T=int((t0 + 4.9 + rtt_ms / 1000.0) * SEC))
        recs.append(hub.ingest(port, decode_v2_frame(n.state(S=0, tl=tl_us)), T=int(T * SEC)))
    return recs


def test_e9_rtt_lambda_hat_and_exceedance_per_node():
    hub = TelemetryV2Hub(None)
    recs = _v2_port_with_marks(hub, "PE", E, {12: 30.0})
    p = hub.ports["PE"]
    assert len(p.marks) == 1 and p.marks[0][1] == pytest.approx(0.040, abs=1e-6)
    lam = {i + 1: r.lambda_hat for i, r in enumerate(recs)}
    assert lam[3] is None                                            # antes do MARK: sem λ̂
    assert lam[12] == pytest.approx(0.030 + 0.040, abs=2e-3)        # e(x) + RTT_MARK
    assert lam[20] == pytest.approx(0.040, abs=2e-3)
    assert recs[11].mark_tag == 1
    assert hub.premissas.h_lambda == "nao_caracterizada" and len(p.exceed_T) == 0
    hub2 = TelemetryV2Hub(None)
    hub2.premissas.registar_e9("E9-s", "2026-12-04", "host", 0.05)
    _v2_port_with_marks(hub2, "PE", E, {12: 30.0})
    assert hub2.premissas.h_lambda == "excedencia_detetada" and len(hub2.ports["PE"].exceed_T) >= 1
    rel = hub2.e9_relatorio()
    assert rel["natureza"] == "estimativa" and rel["nos"]["PE"]["lambda_hat_s"]["estado"]["max"] > 0.05


def test_exceedance_only_affects_intervals_of_that_node_within_60s():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=4, L=611), dict(S=2900, F=4, L=611)])
    assume = {"H_cancel": "caracterizada", "H_lambda": "excedencia_detetada", "Lambda_s": 0.2}
    assert ev(sc, r1, r2, assume)["balanco_tx_rx"]["classe"] == "exato_condicional"   # nenhuma no nó
    sc.hub.ports["PE"].exceed_T.append(int(500 * SEC))              # longe (> 60 s): não afeta
    assert ev(sc, r1, r2, assume)["balanco_tx_rx"]["classe"] == "exato_condicional"
    sc.hub.ports["PE"].exceed_T.append(int(24 * SEC))               # perto de e_b: afeta
    b = ev(sc, r1, r2, assume)["balanco_tx_rx"]
    assert b["classe"] == "indisponivel" and b["razao_indisponibilidade"] == "excedencia_lambda"


def test_mark_only_to_v2_ports_via_processing_path():
    import data_analysis as da
    hub = TelemetryV2Hub(None)
    old = da.TELEMETRY_V2_HUB
    da.TELEMETRY_V2_HUB = hub
    try:
        class FakeSer:
            is_open = True

            def __init__(self):
                self.out = b""

            def write(self, b):
                self.out += b

            def flush(self):
                pass
        eng = da.LiveTelemetryEngine()
        s_v2, s_leg = FakeSer(), FakeSer()
        eng.active_serials = {"COMV2": s_v2, "COMLEG": s_leg}
        n = SynthNode(4, boot_nonce=9)
        hub.ingest("COMV2", decode_v2_frame(n.boot()), T=1)
        eng._send_v2_mark_if_due("COMV2")
        eng._send_v2_mark_if_due("COMV2")                          # < 10 s: não repete
        eng._send_v2_mark_if_due("COMLEG")                         # sem v2: nunca
        assert s_v2.out == b"M 1\r\n" and s_leg.out == b""
        assert 1 in hub.ports["COMV2"].mark_sent
    finally:
        da.TELEMETRY_V2_HUB = old


# --------------------------------- sessão E8 ---------------------------------
def test_e8_session_pair_estimator_from_received_data():
    sc = Sc()
    sc.hub.e8_iniciar("E8-sint", "2026-12-04")
    en = sc.node("PE", E, 0xE8)
    rn = sc.node("PR", R, 0xA4)
    sc.feed("PE", en.boot(), 0.0)
    sc.feed("PR", rn.boot(), 0.0)
    late = 0
    seq = 0
    for i in range(1, 140):
        t = float(i)
        for _ in range(10):                                         # 10 seqs iniciadas por segundo
            seq += 1
            if seq % 10 != 0:                                       # R reporta 9 em cada 10
                sc.feed("PR", rn.rx(E, seq), t - 0.5)
        if i == 70:
            late += 1
            sc.feed("PE", en.tx_fail(1, seq + 1), t - 0.1)          # cancelamento: seq não consumida
        sc.feed("PE", en.state(S=seq, late=late), t)
        rn.table[E - 1].update({"decoded_k": seq - seq // 10, "reported_k": seq - seq // 10, "last_seq_k": seq})
        sc.feed("PR", rn.state(S=0), t)
    rel = sc.hub.e8_relatorio()
    e8 = rel["E8"]
    assert e8["natureza"] == "estimativa_engenharia" and e8["limite_confianca"] is None
    assert e8["n_com_seq"] == 1 and e8["n_cancelamentos"] == 1
    est = rel["estimativas"][0]
    assert est["R_star"] == R and est["p_hat"] == pytest.approx(0.8, abs=0.02)   # 8 pares em 10
    assert rel["estado_resultante"] == "nao_caracterizada"                      # n < 1000
    assert rel["inconsistencia_contagem"] is False and rel["duracao_s"] < 7200
    with pytest.raises(ValueError, match="2 h"):                                 # corrida < 2 h: recusado
        sc.hub.e8_registar()
    assert sc.hub.premissas.snapshot()["H_cancel"]["E8"] is None
    with pytest.raises(ValueError, match="ativa"):                               # não sobrepõe sessões
        sc.hub.e8_iniciar("E8-outro", "x")


# ------------------------------ endpoints E8/E9 ------------------------------
@pytest.fixture()
def server(tmp_path, monkeypatch):
    import data_analysis as da
    hub = TelemetryV2Hub(premissas_path=str(tmp_path / "p.json"))
    monkeypatch.setattr(da, "TELEMETRY_V2_HUB", hub)
    monkeypatch.setattr(da, "SWARMLOC_V2_OP_TOKEN", "token-de-teste")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), da.SwarmLocHttpHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield hub, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _req(url, payload=None, token="token-de-teste"):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SwarmLoc-Token"] = token
    r = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET", headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_e8_e9_endpoints(server):
    hub, base = server
    st, r = _req(base + "/api/v2/telemetry/e8")
    assert st == 200 and r["estado"] == "sem_sessao"
    st, r = _req(base + "/api/v2/telemetry/e8/iniciar", {"id": "E8-a", "data": "2026-12-04"})
    assert st == 200 and r["resultado"]["estado"] == "iniciada"
    st, r = _req(base + "/api/v2/telemetry/e8/iniciar", {"id": "E8-b", "data": "2026-12-04"})
    assert st == 400                                                          # sessão já ativa
    st, r = _req(base + "/api/v2/telemetry/e8")
    assert r["E8"]["limite_confianca"] is None and r["E8"]["criterio_informatividade"] == "operacional"
    st, r = _req(base + "/api/v2/telemetry/e8/registar", {})
    assert st == 400 and "confirmar" in r["message"]                          # sem confirmação
    st, r = _req(base + "/api/v2/telemetry/e8/registar", {"confirmar": True})
    assert st == 400 and "2 h" in r["message"]                                # corrida incompleta
    st, r = _req(base + "/api/v2/telemetry/e9")
    assert st == 200 and r["Lambda_sugerido_s"] is None                       # sem amostras
    st, r = _req(base + "/api/v2/telemetry/e9/registar",
                 {"id": "E9-a", "data": "x", "config_host": "h", "confirmar": True})
    assert st == 400                                                          # sem λ̂: não escolhe Λ
    st, r = _req(base + "/api/v2/telemetry/e9/registar",
                 {"id": "E9-a", "data": "x", "config_host": "h", "Lambda_s": 0.3, "confirmar": True})
    assert st == 400 and "operador" in r["message"]                           # Λ não é escolhido à mão
    st, r = _req(base + "/api/v2/telemetry/e9/invalidar", {"confirmar": True})
    assert st == 400                                                          # sem motivo
    st, r = _req(base + "/api/v2/telemetry/e9/invalidar", {"confirmar": True, "motivo": "mudança de host"})
    assert st == 200 and r["resultado"]["estado"] == "nao_caracterizada"
    assert hub.premissas.h_cancel == "nao_caracterizada" and hub.premissas.h_lambda == "nao_caracterizada"


# ------------------------- segurança das operações -------------------------
def test_operations_require_token_and_record_history(server, monkeypatch):
    import data_analysis as da
    hub, base = server
    st, r = _req(base + "/api/v2/telemetry/e8/iniciar", {"id": "E8-t", "data": "x"}, token=None)
    assert st == 403
    st, r = _req(base + "/api/v2/telemetry/e8/iniciar", {"id": "E8-t", "data": "x"}, token="errado")
    assert st == 403
    monkeypatch.setattr(da, "SWARMLOC_V2_OP_TOKEN", None)                     # sem token configurado
    st, r = _req(base + "/api/v2/telemetry/e8/iniciar", {"id": "E8-t", "data": "x"})
    assert st == 403 and "desativadas" in r["message"]
    assert hub.e8_session is None and hub.premissas.version == 0
    monkeypatch.setattr(da, "SWARMLOC_V2_OP_TOKEN", "token-de-teste")
    hub.premissas.registar_e9("E9-h", "x", "host", 0.25)
    st, r = _req(base + "/api/v2/telemetry/e9/invalidar", {"confirmar": True, "motivo": "mudança de host"})
    assert st == 200
    st, r = _req(base + "/api/v2/telemetry/premissas")                         # GET: sem token
    hist = r["premissas"]["historico"]
    assert [h["operacao"] for h in hist] == ["registo_E9", "invalidacao_E9"]
    assert hist[1]["detalhes"]["motivo"] == "mudança de host" and r["premissas"]["versao"] == 2
    assert hist[1]["antes"]["H_lambda"]["estado"] == "caracterizada"
    assert hist[1]["depois"]["H_lambda"]["estado"] == "nao_caracterizada"


def test_evaluation_records_premises_and_flags_later_changes():
    sc, en, rn, r1, r2, _ = build_common([dict(S=1000, F=4, L=611, _t=10.0)])
    tail_states(sc, en, 2440, 25.0, [dict(S=2440, F=4, L=611), dict(S=2900, F=4, L=611)])
    api = sc.hub.api_balanco(E, R)
    assert api["avaliacoes"]
    for it in api["avaliacoes"]:
        assert it["premissas_na_avaliacao"]["versao"] == 0 and it["premissas_alteradas_desde_avaliacao"] is False
    sc.hub.premissas.registar_e9("E9-x", "x", "h", 0.2)                        # alteração posterior
    for it in sc.hub.api_balanco(E, R)["avaliacoes"]:
        assert it["premissas_na_avaliacao"]["H_lambda"]["estado"] == "nao_caracterizada"   # o que foi usado
        assert it["premissas_alteradas_desde_avaliacao"] is True


# ------------------------- comunicação UART: GET passivo -------------------------
class _FakePortInfo:
    def __init__(self, dev):
        self.device, self.description, self.manufacturer, self.hwid = dev, "JLink CDC UART Port", "SEGGER", "1366"


def test_get_modules_ports_never_opens_serial(server, monkeypatch):
    import data_analysis as da
    import serial
    import serial.tools.list_ports as lp
    hub, base = server
    opened = []

    class Boom:
        def __init__(self, *a, **k):
            opened.append(a)
            raise AssertionError("GET /api/modules/ports abriu uma porta série")
    monkeypatch.setattr(serial, "Serial", Boom)
    monkeypatch.setattr(lp, "comports", lambda: [_FakePortInfo("COMX1"), _FakePortInfo("COMX2")])
    monkeypatch.setitem(da.MODULE_IDENTITY_CACHE, "COMX1", {"device": "COMX1", "node_id": "0002", "role": "Slave",
                                                            "role_hint": "Slave (0002)", "is_identified": True})
    st, r = _req(base + "/api/modules/ports", token=None)
    assert st == 200 and opened == []
    by = {p["device"]: p for p in r["ports"]}
    assert by["COMX1"]["node_id"] == "0002" and by["COMX1"]["identificacao"] == "cache"
    assert by["COMX2"]["node_id"] == "" and by["COMX2"]["identificacao"] == "nao_sondado"


def test_explicit_probe_requires_confirmation_and_skips_active_ports(server, monkeypatch):
    import data_analysis as da
    hub, base = server
    calls = []
    monkeypatch.setattr(da, "probe_module_identity",
                        lambda dev, *a, **k: calls.append(dev) or {"device": dev, "node_id": "0003", "role": "Slave"})
    st, r = _req(base + "/api/modules/probe", {"ports": ["COMX2"]}, token=None)
    assert st == 400 and calls == []                                           # sem confirmação: nada enviado
    monkeypatch.setitem(da.GLOBAL_TELEMETRY_ENGINE.active_serials, "COMX3", object())
    st, r = _req(base + "/api/modules/probe", {"ports": ["COMX2", "COMX3"], "confirmar": True}, token=None)
    assert st == 200 and calls == ["COMX2"]
    res = {x["device"]: x for x in r["resultados"]}
    assert res["COMX2"]["sondado"] is True and res["COMX3"]["sondado"] is False


def test_start_web_server_host_parameter_default_preserved():
    import inspect
    import data_analysis as da
    assert inspect.signature(da.start_web_server).parameters["host"].default == "0.0.0.0"
