#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_uwb_audit_corrections.py

Correções da auditoria UWB (F1–F12) no backend da Monitorização UWB:
  - classificação 7B pelos 4 estados dos flags sync/dist (F7);
  - histórico 16B: estado TG = TL sem sync, referência do Master, mudança de referência
    nas rotações (F2, F5) e série única para tabela e gráfico (F3);
  - plausibilidade de timestamps ASCII corrompidos/implausíveis (F1);
  - β separado de TG−TL (F4);
  - medição válida vs ranging operacional (F6);
  - desfechos das linhas RX por ligação e janela [0.05, 30) m (F8/F9);
  - semântica de dist_comp_m → twr_ref_m (F10);
  - fontes das frequências (F11) e validade do PDR nas transições de Master (F12).
"""
import os
import sys
import struct
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(REPO_ROOT, "python"), REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import data_analysis
import binary_protocol as bp


def _eng():
    e = data_analysis.LiveTelemetryEngine()
    e.raw_capture = None
    return e


def _mini(module_id, seq, tl_us, tg_us, sync_ok, dist_m=None, is_twr=False):
    raw = bp.encode_binary_mini_frame(module_id, seq, dist_m, tl_us, tg_us,
                                      is_valid_dist=dist_m is not None, sync_ok=sync_ok, is_twr=is_twr)
    return bp.decode_binary_mini_frame(raw)


def _raw7(seq, flags, dist_mm):
    buf = bytearray(7)
    buf[0] = bp.SYNC_BYTE
    buf[1], buf[2] = seq & 0xFF, (seq >> 8) & 0xFF
    buf[3:5] = struct.pack("<h", dist_mm)
    buf[5] = flags
    buf[6] = bp.compute_checksum(buf[:6])
    return bytes(buf)


def _feed16(e, node, frames):
    """frames: lista de (epoch, BinaryMiniFrame) — grava como o _process_mini_frame faz."""
    with e.lock:
        for ep, fr in frames:
            e._record_mini_hist(node, fr, ep)


# ------------------------------------------------------------------ F7
def test_7b_four_flag_states_classification():
    C = data_analysis.LiveTelemetryEngine._classify_7b_status
    assert C(True, True, True) == ("OK", None)
    assert C(False, False, False) == ("SYNC_INVALID", "fw_sync_flag_0")
    assert C(False, True, False) == ("SYNC_INVALID", "fw_sync_flag_0")   # nunca observado, mas classificável
    assert C(True, False, False) == ("DIST_REJECTED", "fw_dist_flag_0")
    assert C(True, True, False) == ("DIST_REJECTED", "backend_window_gate")


def test_7b_frames_end_to_end_keep_fw_flags():
    e = _eng()
    e.master_rotation["current_master_id"] = "0001"
    port = "COM5"   # 0x0002
    e._process_binary_tdoa_frame(port, _raw7(10, 0x03, 1200))      # sync=1 dist=1 → OK
    e._process_binary_tdoa_frame(port, _raw7(11, 0x02, -32768))    # sync=1 dist=0 → DIST_REJECTED
    e._process_binary_tdoa_frame(port, _raw7(12, 0x00, -32768))    # sync=0 dist=0 → SYNC_INVALID
    e._process_binary_tdoa_frame(port, _raw7(13, 0x01, 1200))      # sync=0 dist=1 → SYNC_INVALID
    e._process_binary_tdoa_frame(port, _raw7(14, 0x03, 20))        # 1/1 mas 0,02 m → gate do backend
    st = [(m["status"], m["invalid_reason"], m["fw_sync_ok"], m["fw_dist_valid"]) for m in e.messages[-5:]]
    assert st == [("OK", None, True, True),
                  ("DIST_REJECTED", "fw_dist_flag_0", True, False),
                  ("SYNC_INVALID", "fw_sync_flag_0", False, False),
                  ("SYNC_INVALID", "fw_sync_flag_0", False, True),
                  ("DIST_REJECTED", "backend_window_gate", True, True)]
    assert "AWAITING_SYNC" not in {m["status"] for m in e.messages}
    n = e._build_uwb_monitor()["nodes"]["0002"]
    assert n["rx_bin7_flags"] == {"11": 2, "10": 1, "01": 1, "00": 1}
    assert n["rx_bin7_invalid_status"] == {"DIST_REJECTED": 2, "SYNC_INVALID": 2}


# ------------------------------------------------------------------ F2 / F3 / F5
def test_tg_eq_tl_without_sync_is_a_state_not_zero_offset():
    e = _eng()
    e.master_rotation["current_master_id"] = "0001"
    t = time.time()
    _feed16(e, "0003", [
        (t - 2.0, _mini(3, 1, 5_000_000, 5_000_000, sync_ok=False)),            # TG = TL sem sync
        (t - 1.5, _mini(3, 2, 5_500_000, 5_500_000 - 234_500, sync_ok=True, dist_m=0.8)),
    ])
    s = e._build_uwb_monitor()["nodes"]["0003"]["mini16"]
    assert s[0]["offset_state"] == "tg_eq_tl_no_sync" and s[0]["offset_ms"] is None
    assert s[0]["offset_raw_ms"] == 0.0                         # o valor recebido continua visível
    assert s[1]["offset_state"] == "measured" and abs(s[1]["offset_ms"] + 234.5) < 1e-9


def test_master_reference_and_reference_change_on_rotation():
    e = _eng()
    t = time.time()
    e.master_rotation["current_master_id"] = "0003"
    _feed16(e, "0003", [(t - 3.0, _mini(3, 1, 1_000_000, 1_000_000, sync_ok=True))])
    e.master_rotation["current_master_id"] = "0004"          # rotação (backend)
    _feed16(e, "0003", [(t - 2.0, _mini(3, 2, 2_000_000, 2_000_000, sync_ok=False)),
                        (t - 1.0, _mini(3, 3, 3_000_000, 3_000_000 + 120_000, sync_ok=True))])
    s = e._build_uwb_monitor()["nodes"]["0003"]["mini16"]
    assert [x["offset_state"] for x in s] == ["master_reference", "tg_eq_tl_no_sync", "measured"]
    assert [x["reign_master"] for x in s] == ["0003", "0004", "0004"]
    assert [x["offset_ms"] for x in s] == [None, None, 120.0]


def test_16b_offset_signed32_wrap():
    e = _eng()
    t = time.time()
    _feed16(e, "0002", [(t - 1.0, _mini(2, 1, 0x0000_0100, 0xFFFF_FF00, sync_ok=True, dist_m=1.0))])
    s = e._build_uwb_monitor()["nodes"]["0002"]["mini16"][0]
    assert s["offset_raw_ms"] == -0.512                         # wrap de 32 bits tratado com sinal


def test_16b_history_subsampled_real_frames_only():
    e = _eng()
    t = time.time()
    _feed16(e, "0002", [(t - 1.0 + i * 0.05, _mini(2, i, i * 50_000, i * 50_000, sync_ok=False)) for i in range(10)])
    s = e._build_uwb_monitor()["nodes"]["0002"]["mini16"]
    eps = [x["epoch"] for x in s]
    assert len(s) == 3 and all(b - a >= 0.2 - 1e-9 for a, b in zip(eps, eps[1:]))
    assert {x["seq"] for x in s} <= set(range(10))             # nenhuma amostra sintetizada


# ------------------------------------------------------------------ F1
def _ascii_msg(i, ep, node, tl_s, tg_s):
    text = f"[TL:{tl_s:.7f}s|TG:{tg_s:.7f}s] [SYNC:TWR ] #{i} Sincronizacao com Master 0x0006: BEM-SUCEDIDA! | Dist:   0.5769m | Deriva: +0.453ppm"
    return {"id": i, "epoch": ep, "node_id": node, "port": "COMX", "type": "twr", "ranging_method": "DS_TWR",
            "text": text, "is_valid": True, "status": "OK",
            "parsed": {"dst": "0006", "dist_m": 0.5769, "clock_drift_ppm": 0.453,
                       "t_local_us": int(round(tl_s * 1e6)), "t_global_us": int(round(tg_s * 1e6))}}


def test_corrupted_ascii_line_is_flagged_not_hidden():
    e = _eng()
    t = time.time() - 5
    tl0 = 151666.0
    # 16B de referência (com checksum) a cada 0,2 s
    _feed16(e, "0005", [(t + k * 0.2, _mini(5, k, int((tl0 + k * 0.2) * 1e6), int((tl0 + k * 0.2) * 1e6) - 300_000, sync_ok=True))
                        for k in range(20)])
    e.messages = [
        _ascii_msg(1, t + 1.0, "0005", tl0 + 1.0, tl0 + 1.0 - 0.3),
        # Linha real da captura com um "5" perdido no TL: TG−TL ≈ +140 000 s
        _ascii_msg(2, t + 2.0, "0005", 11666.0 + 2.0, tl0 + 2.0 - 0.3),
        _ascii_msg(3, t + 3.0, "0005", tl0 + 3.0, tl0 + 3.0 - 0.3),
    ]
    n = e._build_uwb_monitor()["nodes"]["0005"]
    ts = n["ascii_ts"]
    assert [x["plausible"] for x in ts] == [True, False, True]
    assert "abs_offset_gt_10s" in ts[1]["checks_failed"]
    assert "tl_mismatch_16b" in ts[1]["checks_failed"] and ts[1]["xcheck_16b"] == "failed"
    assert ts[0]["xcheck_16b"] == "ok" and ts[2]["xcheck_16b"] == "ok"
    assert n["ascii_ts_implausible"] == 1 and len(ts) == 3      # identificada, não removida


def test_ascii_non_monotonic_and_no_16b_reference():
    e = _eng()
    t = time.time() - 5
    e.messages = [_ascii_msg(1, t, "0004", 100.0, 99.9),
                  _ascii_msg(2, t + 1.0, "0004", 90.0, 89.9),      # TL recua 10 s
                  _ascii_msg(3, t + 2.0, "0004", 102.0, 101.9)]
    ts = e._build_uwb_monitor()["nodes"]["0004"]["ascii_ts"]
    assert ts[1]["checks_failed"] == ["tl_non_monotonic"]
    assert ts[2]["plausible"] is True                           # comparado com a última ACEITE
    assert {x["xcheck_16b"] for x in ts} == {"no_16b_reference"}


# ------------------------------------------------------------------ F4
def test_beta_kept_separate_from_tg_tl():
    e = _eng()
    e.messages = [{"id": 1, "epoch": time.time(), "node_id": "0004", "type": "raw", "text":
                   "            Offset (Beta):     -61976453397 ticks (-969.934 ms)", "parsed": {}}]
    out = e._build_uwb_monitor()
    n = out["nodes"]["0004"]
    assert n["beta"][0]["ms"] == -969.934 and n["ascii_ts"] == [] and n["mini16"] == []
    assert "DW3000" in out["meta"]["beta_domain"]


# ------------------------------------------------------------------ F6
def _frames(now, n, frac_valid, sync=True, span=0.9, twr=False):
    """n frames 16B RX igualmente espaçados em [now−span, now−0.01]; os primeiros frac·n com dist válida."""
    k = int(round(frac_valid * n))
    return [(now - span + i * (span - 0.01) / max(1, n - 1), sync, i < k, twr) for i in range(n)]


def test_measurement_validity_vs_ranging_state():
    R = _eng()._ranging_now
    now = 1000.0
    # medições válidas há mais de 1 s não contam na janela atual
    old_valid = [(998.5, True, True, False)] + _frames(now, 100, 0.0)
    assert R(old_valid, now)["state"] == "REJECTED"
    assert R([(999.5, True, True, False), (999.9, False, False, False)], now)["state"] == "AWAITING_SYNC"
    assert R([(998.0, True, True, False)], now)["state"] == "NO_SAMPLES"
    assert R([(999.9, True, True, True)], now)["state"] == "NO_SAMPLES"          # frames TWR não contam


# ------------------------------------------------------------------ P3
def test_p3_states_and_denominator():
    e = _eng()
    R = e._ranging_now
    now = 1000.0
    ok = R(_frames(now, 350, 0.95), now)
    assert ok["state"] == "VALID_CONSISTENT" and ok["n_sync"] == 350 and ok["n_valid_sync"] == 332
    assert abs(ok["valid_frac"] - 332 / 350) < 1e-12 and "sync_ok=1" in ok["denominator"]
    # caso real da revisão: 7 válidas em 348 frames sincronizados → não é "operacional"
    low = R(_frames(now, 348, 7 / 348), now)
    assert low["state"] == "REJECTED" and low["n_valid_sync"] == 7 and low["n_sync"] == 348
    assert R(_frames(now, 350, 0.5), now)["state"] == "DEGRADED"
    assert R(_frames(now, 350, 0.05), now)["state"] == "DEGRADED"               # limite inferior inclusivo
    assert R(_frames(now, 350, 0.90), now)["state"] == "VALID_CONSISTENT"       # limite superior inclusivo
    # ausência de amostras ≠ amostras insuficientes ≠ medições rejeitadas
    assert R([], now)["state"] == "NO_SAMPLES" and R([], now)["valid_frac"] is None
    few = R(_frames(now, 20, 1.0), now)
    assert few["state"] == "INSUFFICIENT_SAMPLES" and few["valid_frac"] == 1.0
    # último frame com mais de 0,25 s → estado desconhecido, não "consistente"
    stale = R(_frames(now - 0.5, 300, 1.0, span=0.45), now)
    assert stale["state"] == "NOT_RECENT"


def test_p3_criteria_are_configurable_application_constants():
    e = _eng()
    e.RANGING_CONSISTENT_FRAC = 0.80
    assert e._ranging_now(_frames(1000.0, 350, 0.85), 1000.0)["state"] == "VALID_CONSISTENT"
    meta = _eng()._build_uwb_monitor()["meta"]
    assert meta["ranging_consistent_frac"] == 0.90 and meta["ranging_rejected_frac"] == 0.05
    assert meta["ranging_min_sync_frames"] == 50 and meta["telemetry_fresh_s"] == 0.25
    assert "not firmware" in meta["criteria_origin"]


def test_p3_ages_of_last_valid_and_last_sync_beyond_window():
    e = _eng()
    t = time.time()
    _feed16(e, "0003", [(t - 4.0, _mini(3, 1, 1, 1, sync_ok=True, dist_m=0.8)),
                        (t - 2.0, _mini(3, 2, 2, 2, sync_ok=True)),
                        (t - 0.1, _mini(3, 3, 3, 3, sync_ok=False))])
    rn = e._build_uwb_monitor()["nodes"]["0003"]["ranging_now"]
    assert rn["state"] == "AWAITING_SYNC"
    assert 3.9 < rn["last_valid_age_s"] < 4.5 and 1.9 < rn["last_sync1_age_s"] < 2.5


# ------------------------------------------------------------------ P5
def test_p5_telemetry_state_with_common_reference():
    e = _eng()
    T = e._telemetry_state
    now = 500.0
    assert T(None, now)["state"] == "NO_INFO"
    base = {"sync1_epoch": 499.9, "valid_epoch": 499.9, "seq": 1, "dist_valid": True, "dist_m": 1.0}
    assert T(dict(base, epoch=499.9, sync_ok=True), now)["state"] == "SYNC_CONFIRMED"
    assert T(dict(base, epoch=499.9, sync_ok=False), now)["state"] == "SYNC_INVALID"
    s = T(dict(base, epoch=497.0, sync_ok=True, sync1_epoch=497.0), now)
    assert s["state"] == "LAST_SYNCED_NOT_RECENT" and s["fresh"] is False and abs(s["last_16b_age_s"] - 3.0) < 1e-9
    assert T(dict(base, epoch=497.0, sync_ok=False), now)["state"] == "LAST_INVALID_NOT_RECENT"
    # idades no builder: todas relativas ao mesmo server_epoch
    e2 = _eng()
    t = time.time()
    _feed16(e2, "0002", [(t - 3.0, _mini(2, 1, 1, 1, sync_ok=True, dist_m=1.0))])
    out = e2._build_uwb_monitor()
    tel = out["nodes"]["0002"]["telemetry"]
    assert tel["state"] == "LAST_SYNCED_NOT_RECENT"
    assert abs((out["server_epoch"] - tel["last_16b_age_s"]) - (t - 3.0)) < 1e-6


# ------------------------------------------------------------------ Auditoria final: recomeço dos ids
def test_stream_id_changes_when_message_ids_restart():
    e = _eng()
    a = e._build_uwb_monitor()
    assert a["stream_id"] and a["stream_started_epoch"] is not None
    e.master_rotation["current_master_id"] = "0001"
    e._process_binary_tdoa_frame("COM5", _raw7(1, 0x03, 900))
    first_id = e.messages[-1]["id"]
    e.clear_data()                                     # ids recomeçam
    e._process_binary_tdoa_frame("COM5", _raw7(2, 0x03, 900))
    b = e._build_uwb_monitor()
    assert first_id in {m["id"] for m in e.messages}    # o mesmo id volta a ser usado após o recomeço
    assert b["stream_id"] != a["stream_id"]            # o cliente consegue detetar o recomeço
    assert b["stream_started_epoch"] >= a["stream_started_epoch"]
    assert _eng()._build_uwb_monitor()["stream_id"] != a["stream_id"]   # novo processo/engine → novo id


# ------------------------------------------------------------------ P6
def test_p6_transitions_on_every_frame_with_uncertainty_interval():
    e = _eng()
    t0 = time.time() - 10
    frames = [(t0 + i * 0.003, _mini(4, i, i, i, sync_ok=(i < 5), dist_m=None)) for i in range(10)]
    _feed16(e, "0004", frames)                         # transição entre o 5.º e o 6.º frame (3 ms)
    ev = e._build_uwb_monitor()["sync_events"]
    assert len(ev) == 1
    x = ev[0]
    assert x["kind"] == "sync_lost" and x["node_id"] == "0004"
    assert abs(x["t_before"] - frames[4][0]) < 1e-9 and abs(x["t_after"] - frames[5][0]) < 1e-9
    assert abs(x["interval_s"] - 0.003) < 1e-6
    assert "t" not in x and "epoch" not in x           # nenhum instante exato da transição


def test_p6_master_reign_gap_is_not_a_sync_loss():
    e = _eng()
    t0 = time.time() - 20
    _feed16(e, "0005", [(t0, _mini(5, 1, 1, 1, sync_ok=True, dist_m=1.0)),
                        (t0 + 5.29, _mini(5, 2, 2, 2, sync_ok=False)),      # após reinado como Master
                        (t0 + 5.30, _mini(5, 3, 3, 3, sync_ok=False)),
                        (t0 + 6.40, _mini(5, 4, 4, 4, sync_ok=True))])       # lacuna de 1,1 s + recuperação
    ev = e._build_uwb_monitor()["sync_events"]
    assert [x["kind"] for x in ev] == ["telemetry_gap", "telemetry_gap"]
    assert ev[0]["sync_before"] is True and ev[0]["sync_after"] is False and abs(ev[0]["interval_s"] - 5.29) < 1e-6
    assert "sync_lost" not in {x["kind"] for x in ev}


def test_p6_twr_frames_do_not_create_events():
    e = _eng()
    t0 = time.time() - 5
    _feed16(e, "0002", [(t0, _mini(2, 1, 1, 1, sync_ok=True, dist_m=1.0)),
                        (t0 + 0.5, _mini(2, 2, 2, 2, sync_ok=False, is_twr=True)),
                        (t0 + 0.1, _mini(2, 3, 3, 3, sync_ok=True, dist_m=1.0))])
    assert e._build_uwb_monitor()["sync_events"] == []


# ------------------------------------------------------------------ F8 / F9 / F10
def _rx(i, ep, node, src, body, valid, parsed_extra=None):
    text = f"[TL:{10+i:.7f}s|TG:{10+i:.7f}s] [TDOA:RX  ] Beacon #{100+i:06d} de Node 0x{src} (Slot: 1) | Origem: LIDER | {body}"
    p = {"src": src, "seq": 100 + i, "rf_freq_hw": 363.5, "pdr_pct": 25.2,
         "t_local_us": int((10 + i) * 1e6), "t_global_us": int((10 + i) * 1e6)}
    p.update(parsed_extra or {})
    return {"id": i, "epoch": ep, "node_id": node, "type": "tdoa", "ranging_method": "OWR_SYNC_TOF",
            "text": text, "is_valid": valid, "status": "OK", "parsed": p}


def test_rx_outcomes_window_and_dist_comp_semantics():
    e = _eng()
    t = time.time() - 10
    e.messages = [
        _rx(1, t + 1, "0002", "0001", "Freq RF:  363.5 Hz (PDR:  25.2%) | REJEITADO: ToF bruto=-1.236ns fora de [0.05, 30) m | Deriva: +0.1ppm | Sinc: OK (ha 30 ms)", False),
        _rx(2, t + 2, "0002", "0001", "Freq RF:  363.5 Hz (PDR:  25.2%) | REJEITADO: ToF bruto=+0.900ns sincronismo demasiado antigo | Deriva: +0.1ppm", False),
        _rx(3, t + 3, "0002", "0001", "Freq RF:  363.5 Hz (PDR:  25.2%) | SINAL DETETADO | A aguardar calibracao...", False),
        _rx(4, t + 4, "0002", "0006", "Dist:   0.8630m | Freq RF:  363.5 Hz (PDR:  25.2%) | ToF:  +2.880ns | Deriva: +1.4ppm", True,
            {"dist_m": 0.863, "raw_dist_m": 0.863, "dist_comp_m": 0.5769, "ref_dist_m": 0.5769, "tof_ns": 2.88}),
    ]
    rx = e._build_uwb_monitor()["nodes"]["0002"]["rx_ascii"]
    assert [r["outcome"] for r in rx] == ["rejected_window", "rejected_sync_age", "awaiting_calibration", "valid"]
    assert rx[0]["tof_raw_ns"] == -1.236 and rx[0]["reject_reason_fw"] == "fora de [0.05, 30) m"
    assert rx[0]["dist_m"] is None and rx[0]["valid"] is False   # rejeitada não expõe distância
    v = rx[3]
    assert v["dist_m"] == 0.863 and v["raw_dist_m"] == 0.863
    assert v["twr_ref_m"] == 0.5769 and "dist_comp_m" not in v   # F10: referência TWR, não compensação


def test_twr_ref_none_when_no_reference_7b():
    e = _eng()
    e.master_rotation["current_master_id"] = "0001"
    e._process_binary_tdoa_frame("COM5", _raw7(1, 0x03, 900))
    m = e.messages[-1]
    assert m["ref_dist_m"] is None and m["dist_comp_m"] == 0.9   # o backend repete a distância recebida
    n = e._build_uwb_monitor()["nodes"]["0002"]
    assert n["rx_bin7_valid_samples"][0]["twr_ref_m"] is None     # a página não o mostra como compensada


# ------------------------------------------------------------------ F11 / F12
def _tx_master(i, ep, node, seq, tl_s, hz=1436.0):
    text = f"[TL:{tl_s:.7f}s|TG:{tl_s:.7f}s] [TDOA:TX  ] Beacon #{seq:06d} emitido por Master 0x{node} (Slot: 1, Taxa RF: {hz:6.1f} Hz) | Proximo Sync em  500 ms"
    return {"id": i, "epoch": ep, "node_id": node, "type": "tdoa", "ranging_method": None, "text": text,
            "is_valid": True, "status": "OK",
            "parsed": {"src": node, "seq": seq, "rf_freq_hw": hz, "t_local_us": int(tl_s * 1e6), "t_global_us": int(tl_s * 1e6)}}


def test_frequency_sources_are_separate():
    e = _eng()
    t = time.time()
    e.messages = [_tx_master(1, t - 3, "0001", 10000, 50.0), _tx_master(2, t - 1, "0001", 12884, 52.0),
                  _rx(3, t - 1, "0002", "0001", "Dist:   0.8630m | Freq RF:  363.5 Hz (PDR:  25.2%) | ToF:  +2.880ns", True,
                      {"dist_m": 0.863})]
    # 200 frames/s de t−2,5 s até ~t (o builder conta os dos últimos 2 s)
    _feed16(e, "0002", [(t - 2.5 + k * 0.005, _mini(2, k, k, k, sync_ok=True, dist_m=1.0)) for k in range(500)])
    out = e._build_uwb_monitor()
    r1, r2 = out["nodes"]["0001"]["rates"], out["nodes"]["0002"]["rates"]
    assert r1["tx_master_fw"]["hz"] == 1436.0                                   # Rec (fw TX)
    assert abs(r1["master_seq_advance"]["hz"] - 1442.0) < 1e-6                  # Calc: Δseq/ΔTL
    assert r2["rx_fw"]["hz"] == 363.5 and r2["rx_fw"]["src"] == "0001"          # Rec (fw RX)
    assert r2["rx16_host"]["win_s"] == 2.0 and r2["rx16_host"]["full_window"] is True
    assert abs(r2["rx16_host"]["hz"] - 200.0) < 5.0                           # Calc: frames 16B / 2 s (host)
    assert r2["tx_master_fw"] is None and r1["rx_fw"] is None


def test_master_seq_advance_does_not_span_rotations():
    e = _eng()
    t = time.time()
    role = {"id": 2, "epoch": t - 2, "node_id": "0002", "type": "swarm_role", "parsed": {"current_master": "0002"},
            "text": "[TL:51.0000000s|TG:51.0000000s] [SWARM:ROLE] Node 0x0002 assumiu LIDERANCA do enxame (Epoch: 4, Ronda: 9, Proximo: 0x0003)"}
    e.messages = [_tx_master(1, t - 4, "0001", 10000, 50.0), role, _tx_master(3, t - 1, "0001", 15000, 53.0)]
    assert e._build_uwb_monitor()["nodes"]["0001"]["rates"]["master_seq_advance"] is None


def test_pdr_validity_on_master_transitions():
    e = _eng()
    t = time.time() - 10
    ok = "Dist:   0.8630m | Freq RF:  363.5 Hz (PDR:  25.2%) | ToF:  +2.880ns"
    role = {"id": 10, "epoch": t + 2.5, "node_id": "0002", "type": "swarm_role", "parsed": {},
            "text": "[TL:1.0000000s|TG:1.0000000s] [SWARM:ROLE] Node 0x0002 assumiu LIDERANCA do enxame (Epoch: 4, Ronda: 9, Proximo: 0x0003)"}
    e.messages = [
        _rx(1, t + 1, "0004", "0001", ok, True, {"dist_m": 0.863}),
        _rx(2, t + 2, "0004", "0001", ok, True, {"dist_m": 0.863}),
        role,
        _rx(3, t + 3, "0004", "0002", ok, True, {"dist_m": 0.863}),
        _rx(4, t + 4, "0004", "0002", ok, True, {"dist_m": 0.863, "seq": 50}),
    ]
    rx = e._build_uwb_monitor()["nodes"]["0004"]["rx_ascii"]
    assert rx[0]["pdr_check"] == {"valid": None, "reasons": ["no_previous_line_in_window"]}
    assert rx[1]["pdr_check"]["valid"] is True
    assert rx[2]["pdr_check"]["valid"] is False
    assert set(rx[2]["pdr_check"]["reasons"]) == {"rotation_between_prints", "emitter_changed"}
    assert rx[3]["pdr_check"]["reasons"] == ["seq_not_advanced_value_stale"]
