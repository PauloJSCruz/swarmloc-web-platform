#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SwarmLoc — Telemetria UWB v2 (contrato v2.3.2): codec dos frames binários.

Referência normativa: especificação "Telemetria UWB v2.3.2 — contrato de implementação"
(§2 cabeçalho/trailer, §5 RX, §6 estado, §7 evento, §12 parser).

Este módulo é puro (sem servidor, sem threads, sem I/O): CRC, validação estrutural,
descodificação e — apenas para testes com dados sintéticos — codificação.

Convenções:
  * Ordem dos bytes: little-endian em todos os campos multi-byte (incluindo o CRC e os
    campos u40). A especificação não a declara explicitamente; adota-se a convenção dos
    frames binários existentes (0xA5, 0xA6) e do nRF52840. Fica confirmada pelo T1
    (vetores C ↔ Python) quando o firmware v2 existir.
  * Nenhum campo é inventado: os nomes seguem a especificação.
"""

import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# §2 Cabeçalho e trailer comuns (8 + 2 B)
# ---------------------------------------------------------------------------
V2_MAGIC = 0xA8
V2_VERSION = 3
TYPE_RX = 1
TYPE_STATE = 2
TYPE_EVENT = 3
LEN_RX = 45
LEN_EVENT = 52
STATE_BASE_LEN = 232
STATE_ENTRY_LEN = 20
STATE_N_MIN = 1
STATE_N_MAX = 14
V2_MAX_LEN = 512
HEADER_LEN = 8

TYPE_NAMES = {TYPE_RX: "rx", TYPE_STATE: "estado", TYPE_EVENT: "evento"}

# §7 tipos de evento
EV_BOOT = 0x01
EV_ROLE = 0x02
EV_FOLLOW = 0x03
EV_SYNC_STATE = 0x04
EV_MODEL_UPDATE = 0x05
EV_TG_REBASE = 0x06
EV_SYNC_EXCHANGE = 0x07
EV_TX_FAIL = 0x08
EV_MODE = 0x09
EV_MARK = 0x0A

# Layout dos args (offset relativo a 30, 20 B no total; não usados = 0).
# Cada entrada: (nome, código) com código ∈ {B,b,H,h,I,i,Q,q,u40}.
EVENT_ARGS_LAYOUT = {
    EV_BOOT: (("reset_reason", "I"), ("fw_build", "I"), ("boot_nonce", "I"), ("proto_ver", "B"),
              ("role_config", "B"), ("baud_div100", "H"), ("n_slots", "B")),
    EV_ROLE: (("old_role", "B"), ("new_role", "B"), ("peer", "H"), ("epoch", "I"), ("round", "I"),
              ("aux", "I")),
    EV_FOLLOW: (("old", "H"), ("new", "H"), ("epoch", "I"), ("round", "I"), ("trigger_rx_dw", "u40")),
    EV_SYNC_STATE: (("peer", "H"), ("old", "B"), ("new", "B"), ("samples", "H"), ("alpha_ppb", "i"),
                    ("age_ms", "I")),
    EV_MODEL_UPDATE: (("peer", "H"), ("samples", "H"), ("alpha_ppb", "i"), ("beta_dtu", "q")),
    EV_TG_REBASE: (("peer", "H"), ("delta_us", "i"), ("master_base_ms", "I"), ("err_us", "i")),
    EV_SYNC_EXCHANGE: (("peer", "H"), ("role", "B"), ("result", "B"), ("xchg_seq", "I"),
                       ("quality", "i"), ("duration_us", "I")),
    EV_TX_FAIL: (("beacon_seq", "I"), ("suppressed", "H"), ("sys_status_lo", "I"), ("sched_dw", "u40")),
    EV_MODE: (("old", "B"), ("new", "B"), ("stream_flags", "B")),
    EV_MARK: (("tag", "I"),),
}
EVENT_NAMES = {EV_BOOT: "BOOT", EV_ROLE: "ROLE", EV_FOLLOW: "FOLLOW", EV_SYNC_STATE: "SYNC_STATE",
               EV_MODEL_UPDATE: "MODEL_UPDATE", EV_TG_REBASE: "TG_REBASE",
               EV_SYNC_EXCHANGE: "SYNC_EXCHANGE", EV_TX_FAIL: "TX_FAIL", EV_MODE: "MODE",
               EV_MARK: "MARK"}

_SIZES = {"B": 1, "b": 1, "H": 2, "h": 2, "I": 4, "i": 4, "Q": 8, "q": 8, "u40": 5}

# §6 nomes por ordem (blocos de u32)
TX_COUNTERS = ("tx_lock_skip", "tx_attempt", "tx_late", "tx_txerr", "tx_started", "tx_done",
               "tx_no_txfrs", "beacon_seq_last", "last_fail_seq")
RX_COUNTERS = ("rx_enabled_us", "rx_good", "rx_err_phy", "rx_err_crc", "rx_err_sfd", "rx_err_other",
               "rx_timeout", "rx_len_invalid", "rx_beacons", "rx_beacon_malformed",
               "rx_beacons_foreign", "rx_valid_foreign", "rx_reported", "rx_unreported_policy",
               "rx_drop_full", "rx_drop_dump")
REJ_COUNTERS = ("rej_window", "rej_stale", "rej_no_model", "rej_unusable")
UART_COUNTERS = ("uart_frames", "drop_status", "drop_event", "drop_ascii")
CYC_COUNTERS = ("crit_max_cyc", "susp_max_cyc", "tlm_call_max_cyc")


# ---------------------------------------------------------------------------
# CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, sem reflexão, xorout 0)
# ---------------------------------------------------------------------------
def _make_crc_table():
    table = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) if (c & 0x8000) else (c << 1)
        table.append(c & 0xFFFF)
    return table


_CRC_TABLE = _make_crc_table()


def crc16_ccitt_false(data, init: int = 0xFFFF) -> int:
    crc = init
    tbl = _CRC_TABLE
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ tbl[((crc >> 8) ^ b) & 0xFF]
    return crc


# ---------------------------------------------------------------------------
# Helpers de leitura/escrita LE
# ---------------------------------------------------------------------------
def _rd(buf, off: int, code: str) -> int:
    if code == "u40":
        return int.from_bytes(buf[off:off + 5], "little")
    return struct.unpack_from("<" + code, buf, off)[0]


def _wr(buf: bytearray, off: int, code: str, val: int) -> None:
    if code == "u40":
        buf[off:off + 5] = (int(val) & 0xFFFFFFFFFF).to_bytes(5, "little")
        return
    struct.pack_into("<" + code, buf, off, val)


def state_len_for(n: int) -> int:
    return STATE_BASE_LEN + STATE_ENTRY_LEN * n


def expected_len(frame_type: int, n_slots: Optional[int] = None) -> Optional[int]:
    if frame_type == TYPE_RX:
        return LEN_RX
    if frame_type == TYPE_EVENT:
        return LEN_EVENT
    if frame_type == TYPE_STATE and n_slots is not None:
        return state_len_for(n_slots)
    return None


# ---------------------------------------------------------------------------
# Estruturas descodificadas
# ---------------------------------------------------------------------------
@dataclass
class V2Frame:
    """Frame v2 aceite pelo parser (estrutura + CRC). Os campos semânticos ficam em `fields`."""
    frame_type: int
    version: int
    length: int
    node: int
    frame_seq: int
    crc: int
    fields: Dict[str, Any]
    raw: bytes
    t_host_ns: Optional[int] = None          # T(x): perf_counter_ns() no aceite pelo parser (§9.4)
    reserved_violations: List[str] = field(default_factory=list)  # bits/bytes reservados ≠ 0 (S2)

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.frame_type, f"tipo_{self.frame_type}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tipo": self.type_name, "versao": self.version, "len": self.length,
            "node": self.node, "frame_seq": self.frame_seq, "crc": self.crc,
            "t_host_ns": self.t_host_ns, "campos": self.fields,
            "reservados_nao_nulos": list(self.reserved_violations),
            "prov": "Rec-fw",
        }


# ---------------------------------------------------------------------------
# Descodificação de cada tipo (bytes já validados por estrutura + CRC)
# ---------------------------------------------------------------------------
def _decode_rx(b: bytes, rv: List[str]) -> Dict[str, Any]:
    flags = b[10]
    if flags & 0xC0:
        rv.append("rx.flags.b6_b7")
    return {
        "emitter": _rd(b, 8, "H"),
        "flags": flags,
        "dist_valida": bool(flags & 0x01),
        "modelo_valido": bool(flags & 0x02),
        "flag_lider": bool(flags & 0x04),
        "tg_valido": bool(flags & 0x08),
        "seq_present": bool(flags & 0x10),
        "src_ne_emitter": bool(flags & 0x20),
        "reject": b[11],
        "beacon_seq": _rd(b, 12, "I"),
        "master": _rd(b, 16, "H"),
        "epoch": _rd(b, 18, "I"),
        "round": _rd(b, 22, "I"),
        "tof_dtu": _rd(b, 26, "i"),
        "rx_dw": _rd(b, 30, "u40"),
        "tl": _rd(b, 35, "I"),
        "tg": _rd(b, 39, "I"),
    }


def _decode_state(b: bytes, rv: List[str]) -> Dict[str, Any]:
    f: Dict[str, Any] = {}
    f["tl"] = _rd(b, 8, "Q")
    f["tg"] = _rd(b, 16, "Q")
    f["anchor_tl"] = _rd(b, 24, "Q")
    f["anchor_dw"] = _rd(b, 32, "u40")
    f["anchor_spread_us"] = _rd(b, 37, "H")
    flags = b[39]
    if flags & 0x80:
        rv.append("estado.flags.b7")
    f["flags"] = flags
    f["tg_valido"] = bool(flags & 0x01)
    f["sync_valida"] = bool(flags & 0x02)
    f["streaming"] = bool(flags & 0x04)
    f["pausa"] = bool(flags & 0x08)
    f["ensaio"] = bool(flags & 0x10)
    f["ancora_nova"] = bool(flags & 0x20)
    f["dump_ativo"] = bool(flags & 0x40)
    f["role"] = b[40]
    f["mode"] = b[41]
    f["sync_method"] = b[42]
    f["tx_inflight"] = b[43]
    f["master"] = _rd(b, 44, "H")
    f["epoch"] = _rd(b, 46, "I")
    f["round"] = _rd(b, 50, "I")
    f["boot_nonce"] = _rd(b, 54, "I")
    f["period_ms"] = _rd(b, 58, "H")
    f["n_slots"] = b[60]
    if b[61] != 0:
        rv.append("estado.byte61")
    off = 62
    for name in TX_COUNTERS + RX_COUNTERS + REJ_COUNTERS + UART_COUNTERS + CYC_COUNTERS:
        f[name] = _rd(b, off, "I")
        off += 4
    assert off == 206
    f["alpha_ppb"] = _rd(b, 206, "i")
    f["beta_dtu"] = _rd(b, 210, "q")
    f["model_updates"] = _rd(b, 218, "I")
    f["samples"] = b[222]
    f["model_state"] = b[223]
    f["model_age_ms"] = _rd(b, 224, "H")
    f["temp_c"] = _rd(b, 226, "b")
    if b[227] != 0:
        rv.append("estado.byte227")
    f["last_foreign_emitter"] = _rd(b, 228, "H")
    table = []
    for k in range(f["n_slots"]):
        o = 230 + STATE_ENTRY_LEN * k
        if b[o + 3] != 0:
            rv.append(f"estado.tabela[{k}].byte3")
        table.append({
            "emitter": _rd(b, o, "H"),
            "seg": b[o + 2],
            "decoded_k": _rd(b, o + 4, "I"),
            "valid_k": _rd(b, o + 8, "I"),
            "reported_k": _rd(b, o + 12, "I"),
            "last_seq_k": _rd(b, o + 16, "I"),
        })
    f["tabela"] = table
    return f


def _decode_event(b: bytes, rv: List[str]) -> Dict[str, Any]:
    f: Dict[str, Any] = {
        "tl": _rd(b, 8, "Q"),
        "tg": _rd(b, 16, "Q"),
        "event_seq": _rd(b, 24, "I"),
        "type": b[28],
        "cause": b[29],
    }
    layout = EVENT_ARGS_LAYOUT.get(f["type"])
    args: Dict[str, Any] = {}
    used = 0
    if layout is not None:
        off = 30
        for name, code in layout:
            args[name] = _rd(b, off, code)
            off += _SIZES[code]
        used = off - 30
        if any(b[30 + used:50]):
            rv.append("evento.args_nao_usados")
    f["nome"] = EVENT_NAMES.get(f["type"])
    f["args"] = args
    f["args_raw_hex"] = bytes(b[30:50]).hex()
    return f


def decode_v2_frame(raw: bytes) -> Optional[V2Frame]:
    """Valida estrutura (§12 passos 2–3) e CRC (§12 passo 5) e descodifica. None se inválido."""
    n = len(raw)
    if n < HEADER_LEN + 2 or raw[0] != V2_MAGIC:
        return None
    length = _rd(raw, 1, "H")
    tv = raw[3]
    ftype, ver = tv >> 4, tv & 0x0F
    if ver != V2_VERSION or ftype not in (TYPE_RX, TYPE_STATE, TYPE_EVENT):
        return None
    if ftype == TYPE_STATE:
        if n < 61:
            return None
        ns = raw[60]
        if not (STATE_N_MIN <= ns <= STATE_N_MAX) or length != state_len_for(ns):
            return None
    elif length != expected_len(ftype):
        return None
    if n != length:
        return None
    crc = _rd(raw, length - 2, "H")
    if crc16_ccitt_false(raw[1:length - 2]) != crc:
        return None
    rv: List[str] = []
    if ftype == TYPE_RX:
        fields = _decode_rx(raw, rv)
    elif ftype == TYPE_STATE:
        fields = _decode_state(raw, rv)
    else:
        fields = _decode_event(raw, rv)
    return V2Frame(frame_type=ftype, version=ver, length=length, node=_rd(raw, 4, "H"),
                   frame_seq=_rd(raw, 6, "H"), crc=crc, fields=fields, raw=bytes(raw),
                   reserved_violations=rv)


# ---------------------------------------------------------------------------
# Codificação (APENAS para testes com dados sintéticos e vetores do T1)
# ---------------------------------------------------------------------------
def _finish(buf: bytearray, ftype: int, node: int, frame_seq: int) -> bytes:
    buf[0] = V2_MAGIC
    _wr(buf, 1, "H", len(buf))
    buf[3] = (ftype << 4) | V2_VERSION
    _wr(buf, 4, "H", node & 0xFFFF)
    _wr(buf, 6, "H", frame_seq & 0xFFFF)
    _wr(buf, len(buf) - 2, "H", crc16_ccitt_false(buf[1:len(buf) - 2]))
    return bytes(buf)


def encode_rx(node: int, frame_seq: int, emitter: int, beacon_seq: int, *, flags: Optional[int] = None,
              reject: int = 0, master: int = 0, epoch: int = 0, round_: int = 0, tof_dtu: int = 0,
              rx_dw: int = 0, tl: int = 0, tg: int = 0) -> bytes:
    b = bytearray(LEN_RX)
    if flags is None:
        flags = 0x10 if beacon_seq else 0x00
    _wr(b, 8, "H", emitter)
    b[10] = flags & 0xFF
    b[11] = reject & 0xFF
    _wr(b, 12, "I", beacon_seq & 0xFFFFFFFF)
    _wr(b, 16, "H", master)
    _wr(b, 18, "I", epoch & 0xFFFFFFFF)
    _wr(b, 22, "I", round_ & 0xFFFFFFFF)
    _wr(b, 26, "i", tof_dtu)
    _wr(b, 30, "u40", rx_dw)
    _wr(b, 35, "I", tl & 0xFFFFFFFF)
    _wr(b, 39, "I", tg & 0xFFFFFFFF)
    return _finish(b, TYPE_RX, node, frame_seq)


def encode_event(node: int, frame_seq: int, ev_type: int, *, event_seq: int = 0, cause: int = 0,
                 tl: int = 0, tg: int = 0, args: Optional[Dict[str, int]] = None,
                 args_raw: Optional[bytes] = None) -> bytes:
    b = bytearray(LEN_EVENT)
    _wr(b, 8, "Q", tl)
    _wr(b, 16, "Q", tg)
    _wr(b, 24, "I", event_seq & 0xFFFFFFFF)
    b[28] = ev_type & 0xFF
    b[29] = cause & 0xFF
    if args_raw is not None:
        b[30:30 + len(args_raw)] = args_raw[:20]
    else:
        layout = EVENT_ARGS_LAYOUT.get(ev_type, ())
        off = 30
        args = args or {}
        for name, code in layout:
            _wr(b, off, code, int(args.get(name, 0)))
            off += _SIZES[code]
    return _finish(b, TYPE_EVENT, node, frame_seq)


def encode_state(node: int, frame_seq: int, *, n_slots: int = 6, values: Optional[Dict[str, Any]] = None,
                 table: Optional[List[Dict[str, int]]] = None) -> bytes:
    v = dict(values or {})
    b = bytearray(state_len_for(n_slots))
    _wr(b, 8, "Q", v.get("tl", 0))
    _wr(b, 16, "Q", v.get("tg", 0))
    _wr(b, 24, "Q", v.get("anchor_tl", 0))
    _wr(b, 32, "u40", v.get("anchor_dw", 0))
    _wr(b, 37, "H", v.get("anchor_spread_us", 0xFFFF))
    b[39] = v.get("flags", 0) & 0xFF
    b[40] = v.get("role", 0) & 0xFF
    b[41] = v.get("mode", 0) & 0xFF
    b[42] = v.get("sync_method", 1) & 0xFF
    b[43] = v.get("tx_inflight", 0) & 0xFF
    _wr(b, 44, "H", v.get("master", 0))
    _wr(b, 46, "I", v.get("epoch", 0))
    _wr(b, 50, "I", v.get("round", 0))
    _wr(b, 54, "I", v.get("boot_nonce", 0))
    _wr(b, 58, "H", v.get("period_ms", 0))
    b[60] = n_slots & 0xFF
    off = 62
    for name in TX_COUNTERS + RX_COUNTERS + REJ_COUNTERS + UART_COUNTERS + CYC_COUNTERS:
        _wr(b, off, "I", int(v.get(name, 0)) & 0xFFFFFFFF)
        off += 4
    _wr(b, 206, "i", v.get("alpha_ppb", -2 ** 31))
    _wr(b, 210, "q", v.get("beta_dtu", 0))
    _wr(b, 218, "I", v.get("model_updates", 0))
    b[222] = v.get("samples", 0) & 0xFF
    b[223] = v.get("model_state", 0) & 0xFF
    _wr(b, 224, "H", v.get("model_age_ms", 0xFFFF))
    _wr(b, 226, "b", v.get("temp_c", -128))
    _wr(b, 228, "H", v.get("last_foreign_emitter", 0))
    for k, e in enumerate(table or []):
        o = 230 + STATE_ENTRY_LEN * k
        _wr(b, o, "H", e.get("emitter", k + 1))
        b[o + 2] = e.get("seg", 0) & 0xFF
        _wr(b, o + 4, "I", e.get("decoded_k", 0) & 0xFFFFFFFF)
        _wr(b, o + 8, "I", e.get("valid_k", 0) & 0xFFFFFFFF)
        _wr(b, o + 12, "I", e.get("reported_k", 0) & 0xFFFFFFFF)
        _wr(b, o + 16, "I", e.get("last_seq_k", 0) & 0xFFFFFFFF)
    return _finish(b, TYPE_STATE, node, frame_seq)


# ---------------------------------------------------------------------------
# Vista semântica com proveniência por campo (§5/§6/§7; legenda do contrato:
# Rec-fw recebido pelo rádio · Calc-fw calculado pelo firmware · Calc-be calculado pelo
# backend · Inf-be inferido pelo backend). Valores-sentinela do protocolo são apresentados
# como None ("indisponível") com o motivo, nunca como zero.
# ---------------------------------------------------------------------------
INT32_MIN = -2 ** 31
C_M_PER_S = 299_792_458
DTU_PER_S = 63_897_600_000

_RX_PROV = {"emitter": "Rec-fw", "beacon_seq": "Rec-fw", "rx_dw": "Rec-fw", "flag_lider": "Rec-fw",
            "seq_present": "Rec-fw", "src_ne_emitter": "Rec-fw"}


def semantic_view(frame: "V2Frame") -> Dict[str, Any]:
    """{'valores': {campo: valor|None}, 'prov': {campo: tag}, 'indisponivel': {campo: motivo}}."""
    f = frame.fields
    vals: Dict[str, Any] = {}
    prov: Dict[str, str] = {}
    unav: Dict[str, str] = {}

    def put(name, value, tag, missing_reason=None):
        if missing_reason is not None:
            vals[name] = None
            unav[name] = missing_reason
        else:
            vals[name] = value
        prov[name] = tag

    put("node", frame.node, "Calc-fw")
    put("frame_seq", frame.frame_seq, "Calc-fw")
    if frame.frame_type == TYPE_RX:
        for k in ("emitter", "flags", "dist_valida", "modelo_valido", "flag_lider", "tg_valido",
                  "seq_present", "src_ne_emitter", "reject", "master", "epoch", "round", "rx_dw", "tl"):
            put(k, f[k], _RX_PROV.get(k, "Calc-fw"))
        put("beacon_seq", f["beacon_seq"], "Rec-fw", None if f["seq_present"] else "seq_ausente (b4 = 0)")
        tof_missing = "sem_modelo_ou_nao_utilizavel (INT32_MIN)" if f["tof_dtu"] == INT32_MIN else None
        put("tof_dtu", f["tof_dtu"], "Calc-fw", tof_missing)
        put("tg", f["tg"], "Calc-fw", None if f["tg_valido"] else "tg_invalido (b3 = 0)")
        if tof_missing is None:
            put("distancia_m", f["tof_dtu"] * C_M_PER_S / DTU_PER_S, "Calc-be")
        else:
            put("distancia_m", None, "Calc-be", "tof_indisponivel")
    elif frame.frame_type == TYPE_STATE:
        skip = {"tabela", "tg", "anchor_tl", "anchor_dw", "anchor_spread_us", "alpha_ppb", "model_age_ms",
                "temp_c", "last_foreign_emitter", "last_fail_seq", "beacon_seq_last"}
        for k, v in f.items():
            if k not in skip:
                put(k, v, "Calc-fw")
        put("tg", f["tg"], "Calc-fw", None if f["tg_valido"] else "tg_invalido (flags b0 = 0)")
        no_anchor = "sem_ancora_neste_arranque (spread = 0xFFFF)" if f["anchor_spread_us"] == 0xFFFF else None
        for k in ("anchor_tl", "anchor_dw", "anchor_spread_us"):
            put(k, f[k], "Calc-fw", no_anchor)
        put("alpha_ppb", f["alpha_ppb"], "Calc-fw", "sem_modelo (INT32_MIN)" if f["alpha_ppb"] == INT32_MIN else None)
        put("model_age_ms", f["model_age_ms"], "Calc-fw", "n/d (0xFFFF)" if f["model_age_ms"] == 0xFFFF else None)
        put("temp_c", f["temp_c"], "Calc-fw", "n/d (-128)" if f["temp_c"] == -128 else None)
        put("last_foreign_emitter", f["last_foreign_emitter"], "Calc-fw",
            "nenhum (0)" if f["last_foreign_emitter"] == 0 else None)
        put("last_fail_seq", f["last_fail_seq"], "Calc-fw", "nenhum_neste_arranque (0)" if f["last_fail_seq"] == 0 else None)
        put("beacon_seq_last", f["beacon_seq_last"], "Calc-fw",
            "nenhuma_seq_iniciada (0)" if f["beacon_seq_last"] == 0 else None)
        tab = []
        for e in f["tabela"]:
            tab.append({"emitter": e["emitter"], "seg": e["seg"], "decoded_k": e["decoded_k"],
                        "valid_k": e["valid_k"], "reported_k": e["reported_k"],
                        "last_seq_k": e["last_seq_k"] if e["last_seq_k"] != 0 else None,
                        "last_seq_k_indisponivel": "ainda_nao_ouvido (0)" if e["last_seq_k"] == 0 else None})
        put("tabela", tab, "Calc-fw")
    else:
        for k in ("tl", "event_seq", "type", "nome", "cause", "args"):
            put(k, f[k], "Calc-fw")
        put("tg", f["tg"], "Calc-fw", "tg_invalido (0)" if f["tg"] == 0 else None)
    return {"tipo": frame.type_name, "valores": vals, "prov": prov, "indisponivel": unav,
            "t_host_ns": frame.t_host_ns, "t_host_prov": "Calc-be"}
