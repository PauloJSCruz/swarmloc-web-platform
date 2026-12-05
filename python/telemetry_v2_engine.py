#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SwarmLoc — Telemetria UWB v2 (contrato v2.3.2): processamento no backend (B1/B2).

Referência normativa: "Telemetria UWB v2.3.2 — contrato de implementação".
  §3/§3.1  aritmética de beacon_seq, I3
  §4.2/4.3 deteção de violações e estados de H_cancel
  §8       invariantes I1–I10
  §9       balanço TX→RX (segmentos, falhas, atribuição a arranques, classificação)
  §10      conversão DW→TL
  §12.1    regras semânticas S1–S6
  §14      contrato da API (objeto balanco_tx_rx)
  §16      E8 (indicadores estimados) e E9 (Λ empírico)

Proveniência: tudo o que este módulo produz é Calc-be (calculado no backend) ou
Inf-be (inferido no backend); os campos recebidos ficam com Rec-fw / Calc-fw (§5/§6).
Nada aqui é simulado: os dados vêm exclusivamente dos frames recebidos.
"""

import json
import math
import os
import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from telemetry_v2 import (TYPE_RX, TYPE_STATE, TYPE_EVENT, EV_BOOT, EV_TX_FAIL, EV_MARK,
                              EVENT_ARGS_LAYOUT, V2Frame, semantic_view)
except ImportError:  # pragma: no cover
    from python.telemetry_v2 import (TYPE_RX, TYPE_STATE, TYPE_EVENT, EV_BOOT, EV_TX_FAIL, EV_MARK,
                                     EVENT_ARGS_LAYOUT, V2Frame, semantic_view)

# ---------------------------------------------------------------------------
# Constantes normativas
# ---------------------------------------------------------------------------
M32 = 1 << 32
HALF32 = 1 << 31
M16 = 1 << 16
HALF16 = 1 << 15
DOMAIN = M32 - 1                     # domínio de beacon_seq: 1..2³²−1 (0 reservado)
R_MAX = 2500                         # s⁻¹ (§3, limite conservador)
NINE_DAYS_NS = 9 * 86400 * 10 ** 9   # §3: limite de comparabilidade em tempo de host
TAU_WRAP_US = (M32 / R_MAX) * 1e6    # ≈ 19,8 dias em µs (I3-0)
S3_HOST_GAP_NS = 2 * 10 ** 9         # §12.1 S3: 2 s
LN20 = math.log(20.0)
E8_MIN_CANCELAMENTOS = 1000

BALANCE_CLASSES = ("exato_condicional", "limites_condicionais", "pendente", "indisponivel")
RAZOES = ("H_cancel_nao_caracterizada", "H_cancel_violada", "H_lambda_nao_caracterizada",
          "excedencia_lambda", "rx_s0_nao_reportado", "B_a_falsa", "B_b_falsa", "limite_9_dias",
          "sem_checkpoints", "seg_ou_arranque_de_R", "s0_zero", "segmento_inconsistente")


# ---------------------------------------------------------------------------
# §3 Aritmética de sequência (domínio sem 0)
# ---------------------------------------------------------------------------
def seq_raw(a: int, b: int) -> int:
    return (b - a) % M32


def seq_dist(a: int, b: int) -> int:
    """§3: seq_dist(a, b) = raw − [b < a]; seq_dist(0, b) = b (marcador, só na 1.ª volta)."""
    if a == 0:
        return b
    raw = (b - a) % M32
    return raw - (1 if b < a else 0)


def succ_k(s: int, k: int) -> int:
    """succᵏ(s) = ((s − 1 + k) mod (2³² − 1)) + 1, para s ≠ 0 (§3.1)."""
    return ((s - 1 + k) % DOMAIN) + 1


def seq_pred(s: int) -> int:
    """Seq anterior no domínio sem 0 (§9.2): s − 1; 0xFFFFFFFF se s = 1 (wrap)."""
    return 0xFFFFFFFF if s == 1 else s - 1


def s_prime(S: int, K: int, tx_started: int) -> int:
    """§9.2 fronteira efetiva S′: S se K = 0; com K = 1, marcador 0 se S = 1 e tx_started = 1
    (primeiro início), senão a seq anterior a S."""
    if K == 0:
        return S
    if S == 1 and tx_started == 1:
        return 0
    return seq_pred(S)


class SeqAxis:
    """Posições de seqs num arranque, relativas a uma base B (S′ de um checkpoint ≤ s0).
    pos(x) = seq_dist(B, x); válido enquanto as distâncias forem < 2³¹ (garantido por < 9 dias)."""

    def __init__(self, base: int):
        self.base = base

    def pos(self, x: int) -> int:
        return seq_dist(self.base, x)


# ---------------------------------------------------------------------------
# §8 Invariantes num estado
# ---------------------------------------------------------------------------
def check_state_invariants(f: Dict[str, Any], frame_seq: int, node: int) -> Dict[str, Any]:
    """I1, I2, I3-0, I4–I8 e I9 (forma fraca, a que o backend verifica). Devolve
    {'violacoes': [...], 'i9_d': d, 'i3_0': 'inicial'|'ok'|'inconsistente'|'nao_aplicavel'}."""
    v: List[str] = []
    m = lambda x: x % M32
    if m(f["tx_attempt"]) != m(f["tx_started"] + f["tx_late"] + f["tx_txerr"]):
        v.append("I1")
    inflight = f["tx_inflight"]
    if inflight not in (0, 1) or m(f["tx_started"]) != m(f["tx_done"] + f["tx_no_txfrs"] + inflight):
        v.append("I2")
    S, T, tau = f["beacon_seq_last"], f["tx_started"], f["tl"]
    if S == 0:
        i3_0 = "inicial" if T == 0 else "inconsistente"
    elif tau < TAU_WRAP_US:
        i3_0 = "ok" if S == T else "inconsistente"
    else:
        i3_0 = "nao_aplicavel"          # τ ≥ 19,8 dias: só a forma relativa
    if i3_0 == "inconsistente":
        v.append("I3-0")
    tab = [e for e in f["tabela"]]
    own = node - 1
    sum_dec = sum(e["decoded_k"] for k, e in enumerate(tab) if k != own)
    sum_val = sum(e["valid_k"] for k, e in enumerate(tab) if k != own)
    sum_rep = sum(e["reported_k"] for k, e in enumerate(tab) if k != own)
    if m(f["rx_beacons"]) != m(sum_dec + f["rx_beacons_foreign"]):
        v.append("I4")
    if m(f["rx_beacons"]) != m(sum_val + f["rx_valid_foreign"] + f["rej_window"] + f["rej_stale"]
                               + f["rej_no_model"] + f["rej_unusable"]):
        v.append("I5")
    if m(f["rx_beacons"]) != m(f["rx_reported"] + f["rx_unreported_policy"] + f["rx_drop_full"]
                               + f["rx_drop_dump"]):
        v.append("I6")
    if any(e["reported_k"] > e["decoded_k"] for e in tab) or sum_rep > f["rx_reported"]:
        v.append("I7")
    if f["rx_good"] < f["rx_beacons"] + f["rx_beacon_malformed"]:
        v.append("I8")
    d = (frame_seq - f["uart_frames"]) % M16
    if d >= HALF16:
        v.append("I9")
    return {"violacoes": v, "i9_d": d, "i3_0": i3_0}


def check_i3_relative(fa: Dict[str, Any], fb: Dict[str, Any], host_dt_ns: Optional[int]) -> str:
    """§3.1 I3 relativa entre estados a, b do mesmo arranque (b posterior).
    Devolve 'ok', 'violacao', 'inconsistente' (caso inicial com T_a ≠ 0) ou 'nao_comparavel'."""
    if host_dt_ns is not None and host_dt_ns >= NINE_DAYS_NS:
        return "nao_comparavel"
    dT = (fb["tx_started"] - fa["tx_started"]) % M32
    if dT >= HALF32:
        return "nao_comparavel"
    Sa, Sb, Ta = fa["beacon_seq_last"], fb["beacon_seq_last"], fa["tx_started"]
    if Sa == 0:
        if Ta != 0:
            return "inconsistente"
        return "ok" if Sb == dT else "violacao"
    if Sb == 0:
        return "violacao"
    return "ok" if Sb == succ_k(Sa, dT) else "violacao"


# ---------------------------------------------------------------------------
# §10 Conversão DW→TL
# ---------------------------------------------------------------------------
F0_DTU_PER_US = 63897.6
W_DTU = 1 << 40
W_US = W_DTU / F0_DTU_PER_US                  # 17,2074 s em µs
RHO_MAX_PER_S = 0.01e-6                       # 0,01 ppm/s
L_MAX_US = 20_000.0                           # 20 ms
U_OK_US = 50.0
EPS_MAX = 100e-6                              # 100 ppm com uma só âncora
E_LIMIT_US = 7.60e6                           # E < 7,60 s
ANCHOR_WINDOW_US = 30e6                       # últimos 30 s


def dw_tl_uncertainty_us(u_a: float, dt_s: float, delta_eps: float) -> float:
    """U(Δt) = u_a + 1 + 0,004 + |Δt|·δε + ½·ρ_max·Δt²  (µs; Δt em s)."""
    return u_a + 1.0 + 0.004 + abs(dt_s) * delta_eps * 1e6 + 0.5 * RHO_MAX_PER_S * dt_s * dt_s * 1e6


class DwTlConverter:
    """Âncoras DW↔TL de um arranque (dos estados com âncora) e conversão de rx_dw → TL (§10)."""

    MAX_ANCHORS = 64                                   # só as dos últimos 30 s são usadas (1/s)

    def __init__(self):
        self.anchors: List[Tuple[int, int, int]] = []  # (anchor_tl µs, anchor_dw desenrolado, spread µs)
        self._fit_cache: Optional[Tuple[int, float, float]] = None   # (anchor_tl da última, ε̂, δε)

    def add_anchor(self, anchor_tl: int, anchor_dw: int, spread_us: int) -> None:
        if spread_us == 0xFFFF:
            return                                     # sem âncora neste arranque
        if self.anchors and anchor_tl <= self.anchors[-1][0]:
            if anchor_tl == self.anchors[-1][0]:
                return                                 # mesma âncora repetida noutro estado
            return
        dw = anchor_dw
        if self.anchors:
            ptl, pdw, _ = self.anchors[-1]
            pred = pdw + (anchor_tl - ptl) * F0_DTU_PER_US
            k = round((pred - anchor_dw) / W_DTU)
            dw = anchor_dw + k * W_DTU
        self.anchors.append((anchor_tl, dw, spread_us))
        if len(self.anchors) > self.MAX_ANCHORS:
            del self.anchors[:len(self.anchors) - self.MAX_ANCHORS]
        self._fit_cache = None

    def convert(self, rx_dw: int, t_us: Optional[int]) -> Dict[str, Any]:
        """Converte rx_dw (u40) no instante TL t_us (TL do RX expandido). Desfechos:
        precisa / degradada / dw_nao_resolvido / dw_inconsistente."""
        if t_us is None:
            return {"desfecho": "dw_nao_resolvido", "motivo": "tl_nao_expansivel"}
        prior = [a for a in self.anchors if a[0] <= t_us]
        if not prior:
            return {"desfecho": "dw_nao_resolvido", "motivo": "sem_ancora_deste_arranque"}
        a_tl, a_dw, u_a = prior[-1]
        if self._fit_cache is not None and self._fit_cache[0] == a_tl:
            eps, delta_eps = self._fit_cache[1], self._fit_cache[2]
            win = None
        else:
            win = [a for a in prior if a[0] >= a_tl - ANCHOR_WINDOW_US]
        if win is None:
            pass
        elif len(win) >= 2:
            n = len(win)
            mx = sum(a[0] for a in win) / n
            my = sum(a[1] for a in win) / n
            sxx = sum((a[0] - mx) ** 2 for a in win)
            sxy = sum((a[0] - mx) * (a[1] - my) for a in win)
            slope = sxy / sxx if sxx > 0 else F0_DTU_PER_US
            eps = slope / F0_DTU_PER_US - 1.0
            B_s = (win[-1][0] - win[0][0]) / 1e6
            u_max = max(a[2] for a in win)
            delta_eps = (2.0 * u_max * 1e-6) / B_s if B_s > 0 else EPS_MAX
        else:
            eps = 0.0
            delta_eps = EPS_MAX
        if win is not None:
            self._fit_cache = (a_tl, eps, delta_eps)
        dt_s = (t_us - a_tl) / 1e6
        U = dw_tl_uncertainty_us(u_a, dt_s, delta_eps)
        E = U + L_MAX_US
        if not (E < W_US / 2.0) or E >= E_LIMIT_US:
            return {"desfecho": "dw_nao_resolvido", "motivo": "E_excede", "U_us": U, "E_us": E}
        rate = F0_DTU_PER_US * (1.0 + eps)
        d_hat = a_dw + (t_us - a_tl) * rate
        k = round((d_hat - rx_dw) / W_DTU)
        tl_rx = a_tl + (rx_dw + k * W_DTU - a_dw) / rate
        resid = tl_rx - t_us
        if not (-(L_MAX_US + U) <= resid <= U):
            return {"desfecho": "dw_inconsistente", "U_us": U, "residuo_us": resid}
        return {"desfecho": "precisa" if U <= U_OK_US else "degradada", "tl_rx_us": tl_rx,
                "U_us": U, "E_us": E, "eps_hat": eps}


def expand_tl_u32(tl32: int, ref_tl64: Optional[int]) -> Optional[int]:
    """Expande o tl u32 (µs) de um RX para 64 bits junto de uma referência u64 do mesmo arranque."""
    if ref_tl64 is None:
        return None
    base = ref_tl64 - (ref_tl64 % M32)
    best = None
    for cand in (base - M32 + tl32, base + tl32, base + M32 + tl32):
        if cand < 0:
            continue
        if best is None or abs(cand - ref_tl64) < abs(best - ref_tl64):
            best = cand
    if best is None or abs(best - ref_tl64) >= HALF32:
        return None
    return best


# ---------------------------------------------------------------------------
# §16 E8 — indicadores estimados (estimativas de engenharia, sem limite de confiança)
# ---------------------------------------------------------------------------
def e8_select_and_estimate(pares_pre: Dict[Any, Tuple[int, int]],
                           pares_pos: Dict[Any, Tuple[int, int]]) -> Dict[str, Any]:
    """Escolha de R*ᵢ na metade anterior e p̂ᵢ na metade posterior (amostras disjuntas).
    pares_*: {R: (pares com ambas reportadas, pares iniciados)}."""
    best_r, best_frac = None, -1.0
    for r, (both, tot) in sorted(pares_pre.items(), key=lambda kv: str(kv[0])):
        if tot > 0 and both / tot > best_frac:
            best_r, best_frac = r, both / tot
    if best_r is None:
        return {"R_star": None, "p_hat": 0.0, "n_pares": 0}
    both, tot = pares_pos.get(best_r, (0, 0))
    return {"R_star": best_r, "p_hat": (both / tot) if tot > 0 else 0.0, "n_pares": tot}


def e8_indicadores(p_hat: Iterable[float], n_total: int) -> Dict[str, Any]:
    """Π, k₉₅ʳᵒᵇ e k₉₅ⁱⁿᵈ estimados (§16 E8). Os n − n_seq cancelamentos sem seq têm p̂ = 0.
    São estimativas de engenharia por substituição: não preservam nenhuma garantia de 95 %."""
    ps = [float(p) for p in p_hat]
    n_seq = len(ps)
    if n_total < n_seq:
        raise ValueError("n_total < n_seq")
    allp = sorted(ps + [0.0] * (n_total - n_seq))
    Pi = sum(allp)
    k_rob = None
    for k, p in enumerate(allp, start=1):
        if p >= 0.95:
            k_rob = k
            break
    k_ind = None
    acc = 0.0
    for k, p in enumerate(allp, start=1):
        acc += p
        if acc >= LN20:
            k_ind = k
            break
    return {"Pi_estimada": Pi, "k95_rob_estimado": k_rob, "k95_ind_estimado": k_ind,
            "n_cancelamentos": n_total, "n_com_seq": n_seq}


def e8_estado(n_cancelamentos: int, Pi_estimada: float, n_violacoes: int) -> str:
    """Estados do E8 (§16): violações > 0 → violada; n < 1000 → não caracterizada;
    Π < ln 20 → não caracterizada (critério operacional); senão caracterizada."""
    if n_violacoes > 0:
        return "violada"
    if n_cancelamentos < E8_MIN_CANCELAMENTOS:
        return "nao_caracterizada"
    if Pi_estimada < LN20:
        return "nao_caracterizada"
    return "caracterizada"


# ---------------------------------------------------------------------------
# §16 E9 — λ̂ e escolha de Λ (margem de engenharia, sem nível de confiança)
# ---------------------------------------------------------------------------
def lower_support_line(points: List[Tuple[float, float]], t_ref: float) -> Optional[Tuple[float, float]]:
    """Reta de apoio inferior (abaixo de todos os pontos) do invólucro convexo inferior, na aresta
    que contém t_ref. Devolve (declive, ordenada) ou None. Implementação do "envelope inferior
    linear" do E9 (método não fixado pela especificação; ver relatório)."""
    pts = sorted(points)
    if not pts:
        return None
    if len(pts) == 1:
        return (0.0, pts[0][1])
    hull: List[Tuple[float, float]] = []
    for p in pts:
        while len(hull) >= 2:
            (x1, y1), (x2, y2) = hull[-2], hull[-1]
            if (x2 - x1) * (p[1] - y1) - (y2 - y1) * (p[0] - x1) <= 0:
                hull.pop()
            else:
                break
        hull.append(p)
    if len(hull) == 1:
        return (0.0, hull[0][1])
    for (x1, y1), (x2, y2) in zip(hull, hull[1:]):
        if x1 <= t_ref <= x2 or (x2, y2) == hull[-1]:
            if x2 == x1:
                return (0.0, min(y1, y2))
            a = (y2 - y1) / (x2 - x1)
            return (a, y1 - a * x1)
    (x1, y1), (x2, y2) = hull[0], hull[1]
    a = (y2 - y1) / (x2 - x1) if x2 != x1 else 0.0
    return (a, y1 - a * x1)


def e9_lambda_hat(d_x: float, t_x: float, window_points: List[Tuple[float, float]],
                  rtt_mark_window: Optional[float]) -> Optional[float]:
    """λ̂(x) = e(x) + RTT_MARK da mesma janela (§16 E9; estimativa, não limite)."""
    if rtt_mark_window is None:
        return None
    line = lower_support_line(window_points, t_x)
    if line is None:
        return None
    a, b = line
    return (d_x - (a * t_x + b)) + rtt_mark_window


def e9_escolher_lambda(lambda_hats: Iterable[float]) -> float:
    """Λ = max(2·max λ̂, 200 ms) (s)."""
    vals = [x for x in lambda_hats if x is not None]
    return max(2.0 * max(vals), 0.200) if vals else 0.200


# ---------------------------------------------------------------------------
# Persistência das premissas (H_cancel, H_Λ) — §4.3, §9.4, §14
# ---------------------------------------------------------------------------
class PremissasStore:
    """Estado global e persistente de H_cancel e H_Λ. 'violada' não é volátil (§4.3)."""

    def __init__(self, path: Optional[str]):
        self.path = path
        self.lock = threading.RLock()
        self.data = {
            "versao": 0,                 # incrementa em cada alteração; gravada em cada avaliação
            "historico": [],             # só acréscimo: nenhuma alteração às premissas é silenciosa
            "H_cancel": {"estado": "nao_caracterizada", "E8": None, "violacoes": [],
                         "decisao_saida": None},
            "H_lambda": {"estado": "nao_caracterizada", "natureza": "empirico", "Lambda_s": None,
                         "E9": None, "excedencias": 0},
        }
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                for k in ("H_cancel", "H_lambda"):
                    if isinstance(loaded.get(k), dict):
                        self.data[k].update(loaded[k])
                self.data["versao"] = int(loaded.get("versao", 0))
                self.data["historico"] = list(loaded.get("historico", []))
            except Exception as e:  # ficheiro corrompido: não se inventa estado
                raise RuntimeError(f"Ficheiro de premissas ilegível ({path}): {e}")

    @property
    def version(self) -> int:
        return self.data["versao"]

    def resumo(self) -> Dict[str, Any]:
        hc, hl = self.data["H_cancel"], self.data["H_lambda"]
        return {"versao": self.data["versao"],
                "H_cancel": {"estado": hc["estado"], "E8_id": (hc.get("E8") or {}).get("id"),
                             "n_violacoes": len(hc.get("violacoes", []))},
                "H_lambda": {"estado": hl["estado"], "Lambda_s": hl.get("Lambda_s"),
                             "E9_id": (hl.get("E9") or {}).get("id"), "excedencias": hl.get("excedencias", 0)}}

    def _save(self, operacao: str, detalhes: Optional[Dict[str, Any]], antes: Dict[str, Any]) -> None:
        """Grava e acrescenta ao histórico; `antes` é o resumo capturado ANTES da mutação."""
        self.data["versao"] += 1
        depois = self.resumo()
        self.data["historico"].append({"versao": self.data["versao"],
                                       "instante_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                       "operacao": operacao, "detalhes": detalhes or {},
                                       "antes": antes, "depois": depois})
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.data))

    @property
    def h_cancel(self) -> str:
        return self.data["H_cancel"]["estado"]

    @property
    def h_lambda(self) -> str:
        return self.data["H_lambda"]["estado"]

    @property
    def Lambda_s(self) -> Optional[float]:
        return self.data["H_lambda"]["Lambda_s"]

    def registar_violacao(self, evidencia: Dict[str, Any]) -> None:
        with self.lock:
            antes = self.resumo()
            hc = self.data["H_cancel"]
            hc["violacoes"].append(evidencia)
            hc["estado"] = "violada"
            self._save(antes=antes, operacao="violacao_H_cancel", detalhes={"emissor": evidencia.get("emissor"), "seq": evidencia.get("seq"),
                                             "tipo": evidencia.get("tipo")})

    def registar_e8(self, e8: Dict[str, Any], n_violacoes: int,
                    decisao_saida: Optional[Dict[str, Any]] = None) -> str:
        """Regista um E8 (§16). Sair de 'violada' exige justificação escrita E um novo E8 que
        cumpra 'caracterizada' (§4.3); sem os dois, o estado mantém-se."""
        required = ("id", "data", "n_cancelamentos", "n_com_seq", "Pi_estimada",
                    "k95_rob_estimado", "k95_ind_estimado")
        for k in required:
            if k not in e8:
                raise ValueError(f"E8 sem o campo {k}")
        rec = {
            "id": e8["id"], "data": e8["data"], "n_cancelamentos": int(e8["n_cancelamentos"]),
            "n_com_seq": int(e8["n_com_seq"]), "natureza": "estimativa_engenharia",
            "limite_confianca": None, "Pi_estimada": float(e8["Pi_estimada"]),
            "k95_rob_estimado": e8["k95_rob_estimado"], "k95_ind_estimado": e8["k95_ind_estimado"],
            "criterio_informatividade": "operacional",
            "premissas_estatisticas": {"Pi_estimada": ["H_rep"], "k95_rob_estimado": ["H_rep"],
                                       "k95_ind_estimado": ["H_rep", "H_ind"]},
        }
        novo = e8_estado(rec["n_cancelamentos"], rec["Pi_estimada"], n_violacoes)
        with self.lock:
            antes = self.resumo()
            hc = self.data["H_cancel"]
            if novo == "violada":
                hc["E8"] = rec
                hc["estado"] = "violada"
                hc["violacoes"].append({"origem": "E8", "E8_id": rec["id"], "n_violacoes": n_violacoes})
            elif hc["estado"] == "violada":
                if not decisao_saida or not decisao_saida.get("justificacao") or novo != "caracterizada":
                    self._save(antes=antes, operacao="registo_E8_sem_saida_de_violada", detalhes={"E8_id": rec["id"], "estado_E8": novo,
                                                                    "justificacao": bool(decisao_saida and decisao_saida.get("justificacao"))})
                    return hc["estado"]       # permanece violada
                hc["E8"] = rec
                hc["estado"] = "caracterizada"
                hc["decisao_saida"] = {"justificacao": decisao_saida["justificacao"],
                                       "novo_E8_id": rec["id"]}
            else:
                hc["E8"] = rec
                hc["estado"] = novo
            self._save(antes=antes, operacao="registo_E8", detalhes={"E8_id": rec["id"], "n_violacoes": n_violacoes,
                                      "decisao_saida": decisao_saida})
            return hc["estado"]

    def registar_e9(self, e9_id: str, data: str, config_host: str, Lambda_s: float) -> None:
        with self.lock:
            antes = self.resumo()
            hl = self.data["H_lambda"]
            hl["E9"] = {"id": e9_id, "data": data, "config_host": config_host}
            hl["Lambda_s"] = float(Lambda_s)
            hl["estado"] = "caracterizada"
            self._save(antes=antes, operacao="registo_E9", detalhes={"E9_id": e9_id, "config_host": config_host, "Lambda_s": float(Lambda_s)})

    def invalidar_e9(self, motivo: str) -> None:
        """Mudança de host → H_Λ volta a não caracterizada (§16 E9). O motivo fica no histórico."""
        if not str(motivo).strip():
            raise ValueError("invalidar o E9 exige um motivo")
        with self.lock:
            antes = self.resumo()
            hl = self.data["H_lambda"]
            hl["estado"] = "nao_caracterizada"
            self._save(antes=antes, operacao="invalidacao_E9", detalhes={"motivo": str(motivo)})

    def registar_excedencia(self) -> None:
        with self.lock:
            antes = self.resumo()
            hl = self.data["H_lambda"]
            hl["excedencias"] = int(hl.get("excedencias", 0)) + 1
            hl["estado"] = "excedencia_detetada"
            self._save(antes=antes, operacao="excedencia_Lambda", detalhes={})


# ---------------------------------------------------------------------------
# Registos de frames
# ---------------------------------------------------------------------------
class FrameRec:
    """Registo de um frame recebido. Para RX, o frame completo é libertado depois do
    processamento (memória limitada); ficam o emissor, a seq e o frame_seq."""
    __slots__ = ("idx", "port", "frame", "T", "boot", "suspect", "reasons", "window_closed",
                 "pending_s3", "lambda_hat", "fs", "ftype", "emitter", "seq", "window_rx",
                 "mark_tag")

    def __init__(self, idx: int, port: str, frame: V2Frame, T: int):
        self.idx = idx
        self.port = port
        self.frame = frame
        self.T = T
        self.boot: Optional[int] = None        # boot_nonce com pertença provada (§9.4) ou None
        self.suspect = False
        self.reasons: Optional[List[str]] = None
        self.window_closed = False             # janela I10 a que pertence já fechada (S6 decidida)
        self.pending_s3 = False
        self.lambda_hat: Optional[float] = None
        self.fs = frame.frame_seq
        self.ftype = frame.frame_type
        self.emitter = frame.fields.get("emitter") if frame.frame_type == TYPE_RX else None
        self.seq = frame.fields.get("beacon_seq") if frame.frame_type == TYPE_RX else None
        self.window_rx: Optional[List["FrameRec"]] = None   # (estados) RX da janela que abre
        self.mark_tag: Optional[int] = None    # MARK da janela usado em λ̂ (proveniência, §9.4)

    def mark(self, reason: str) -> None:
        self.suspect = True
        if self.reasons is None:
            self.reasons = []
        if reason not in self.reasons:
            self.reasons.append(reason)

    @property
    def f(self) -> Dict[str, Any]:
        return self.frame.fields


class Boot:
    def __init__(self, nonce: int):
        self.nonce = nonce
        self.T_first: Optional[int] = None
        self.T_last: Optional[int] = None
        self.finished = False
        self.states: List[FrameRec] = []
        self.tx_fail3: List[FrameRec] = []
        self.tx_fail12: List[FrameRec] = []
        self.last_event_seq: Optional[int] = None
        self.dwtl = DwTlConverter()

    def touch(self, T: int) -> None:
        if self.T_first is None:
            self.T_first = T
        self.T_last = T


class PortV2:
    """Estado por porta (um nó por porta)."""

    def __init__(self, port: str):
        self.port = port
        self.node: Optional[int] = None
        self.expected_node: Optional[int] = None
        self.current_boot: Optional[int] = None   # arranque do último marcador (BOOT/estado)
        self.membership_open = False              # False depois de um recuo de frame_seq (S3)
        self.boots: Dict[int, Boot] = {}
        self.last_fs: Optional[int] = None
        self.last_fs_T: Optional[int] = None
        self.pending_recuo: List[FrameRec] = []
        self.window_start: Optional[FrameRec] = None
        self.window_frames: List[FrameRec] = []
        self.windows: deque = deque(maxlen=600)   # resultados I10
        self.counts = {"frames": 0, "rx": 0, "estado": 0, "evento": 0, "suspeitos": 0,
                       "S1": 0, "S2": 0, "S3": 0, "S4": 0, "S5": 0, "S6": 0,
                       "lacunas_frame_seq": 0, "lacunas_indeterminadas": 0,
                       "s1_nao_verificavel": 0, "i3_relativa": {"ok": 0, "violacao": 0,
                                                               "inconsistente": 0,
                                                               "nao_comparavel": 0}}
        self.invariant_violations: deque = deque(maxlen=200)
        self.last_state: Optional[FrameRec] = None
        self.prev_state: Optional[FrameRec] = None
        self.all_states: deque = deque(maxlen=7200)   # todos os estados (incl. suspeitos), por ordem
        # Índice de relatos RX deste recetor: (emissor, seq) → [FrameRec], limitado por contagem
        # por emissor (RX_INDEX_CAP_PER_EMITTER) e não por tempo.
        self.rx_index: Dict[Tuple[int, int], List[FrameRec]] = {}
        self.rx_order: Dict[int, deque] = {}
        self.rx_evicted: int = 0
        self.dup_pending: List[Tuple[FrameRec, FrameRec]] = []
        self.parser_counters: Dict[str, int] = {}
        self.last_events: deque = deque(maxlen=20)
        # E9 (monitorização de Λ): MARK enviados/recebidos, envelope, λ̂, excedências
        self.mark_tag_next = 1
        self.mark_sent: Dict[int, int] = {}            # tag → T(envio) ns
        self.mark_last_sent_ns: Optional[int] = None
        self.marks: deque = deque(maxlen=2000)         # (T_evento ns, RTT s, tag)
        self.e9_buckets: Dict[int, float] = {}         # bucket de 10 ms → min d(x) (s)
        self.e9_bucket_order: deque = deque()
        self.e9_line: Optional[Tuple[float, float]] = None
        self.e9_line_T: Optional[int] = None
        self.e9_samples: deque = deque(maxlen=200_000)  # (tipo, λ̂ s)
        self.e9_no_mark = 0                            # frames elegíveis sem MARK na janela
        self.e9_ineligible_rx = 0                      # RX sem conversão DW→TL "precisa"
        self.exceed_T: deque = deque(maxlen=10_000)

    def boot(self, nonce: int) -> Boot:
        b = self.boots.get(nonce)
        if b is None:
            b = Boot(nonce)
            self.boots[nonce] = b
        return b


# ---------------------------------------------------------------------------
# Hub (todas as portas)
# ---------------------------------------------------------------------------
class TelemetryV2Hub:
    RX_INDEX_CAP_PER_EMITTER = 50_000     # relatos retidos por (recetor, emissor): ≥ 20 s a r_max
    MAX_EVALS_PER_LINK = 500

    # Pertença a um arranque depois de um recuo de frame_seq sem marcador (§9.4/§12.1 S3):
    #  "literal"      — leitura literal de §9.4 (por omissão): o frame pertence ao arranque do último
    #                   marcador BOOT/estado da porta até ao marcador seguinte de outro arranque.
    #  "conservadora" — NÃO normativa; opção para decisão do utilizador: depois de um recuo de
    #                   frame_seq, os frames ficam sem arranque atribuído até ao marcador seguinte.
    REGRAS_PERTENCA = ("literal", "conservadora")

    def __init__(self, premissas_path: Optional[str] = None, regra_pertenca: str = "literal"):
        if regra_pertenca not in self.REGRAS_PERTENCA:
            raise ValueError(f"regra_pertenca inválida: {regra_pertenca}")
        self.regra_pertenca = regra_pertenca
        self.lock = threading.RLock()
        self.premissas = PremissasStore(premissas_path)
        self.ports: Dict[str, PortV2] = {}
        self.node_port: Dict[int, str] = {}
        self._idx = 0
        self.evaluations: Dict[Tuple[int, int], deque] = {}   # (E, R) → avaliações finais
        self.pending: Dict[Tuple[int, int, int, int], Tuple[FrameRec, FrameRec]] = {}
        self.violation_candidates: deque = deque(maxlen=200)
        self._eval_seq = 0
        self.excluded_suspect_intervals = 0
        self.e8_session: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------
    def set_expected_node(self, port: str, node: Optional[int]) -> None:
        with self.lock:
            self._port(port).expected_node = node

    def update_parser_counters(self, port: str, counters: Dict[str, int]) -> None:
        with self.lock:
            self._port(port).parser_counters = dict(counters)

    def _port(self, port: str) -> PortV2:
        p = self.ports.get(port)
        if p is None:
            p = PortV2(port)
            self.ports[port] = p
        return p

    # ------------------------------------------------------------------
    def ingest(self, port: str, frame: V2Frame, T: Optional[int] = None) -> FrameRec:
        """Processa um frame v2 aceite pelo parser (estrutura + CRC) na porta `port`."""
        with self.lock:
            self._idx += 1
            T = T if T is not None else (frame.t_host_ns or time.perf_counter_ns())
            rec = FrameRec(self._idx, port, frame, T)
            p = self._port(port)
            p.counts["frames"] += 1
            p.counts[frame.type_name] = p.counts.get(frame.type_name, 0) + 1
            if p.node is None:
                p.node = frame.node
            self.node_port[frame.node] = port

            self._rule_s1(p, rec)
            self._rule_s2(rec)
            is_marker, marker_nonce = self._marker_of(rec)
            self._rule_s3(p, rec, is_marker, marker_nonce)
            if rec.suspect:
                is_marker = False                 # um frame suspeito não serve de marcador
            if is_marker:
                self._on_marker(p, rec, marker_nonce)
            elif p.membership_open and p.current_boot is not None:
                rec.boot = p.current_boot
                p.boots[p.current_boot].touch(T)
            p.window_frames.append(rec)

            ft = frame.frame_type
            if ft == TYPE_EVENT:
                self._on_event(p, rec)
            elif ft == TYPE_RX:
                self._on_rx(p, rec)
            elif ft == TYPE_STATE:
                self._on_state(p, rec)
            if rec.suspect:
                p.counts["suspeitos"] += 1
            if not rec.suspect:
                self._e9_observe(p, rec)
                if self.e8_session is not None:
                    self._e8_observe(p, rec)
            if ft == TYPE_EVENT:
                p.last_events.append(rec)
            if ft == TYPE_RX:
                rec.frame = None                  # memória: o RX fica só com T, emissor, seq, fs
            return rec

    # ----------------------------- S1–S4 -------------------------------
    def _rule_s1(self, p: PortV2, rec: FrameRec) -> None:
        if p.expected_node is None:
            p.counts["s1_nao_verificavel"] += 1
            return
        if rec.frame.node != p.expected_node:
            rec.mark("S1")
            p.counts["S1"] += 1

    def _rule_s2(self, rec: FrameRec) -> None:
        f, fr = rec.f, rec.frame
        bad = bool(fr.reserved_violations)
        if fr.frame_type == TYPE_RX and f["reject"] > 4:
            bad = True
        if fr.frame_type == TYPE_EVENT and f["type"] not in EVENT_ARGS_LAYOUT:
            bad = True
        if fr.version != 3:
            bad = True
        if bad:
            rec.mark("S2")
            self._port(rec.port).counts["S2"] += 1

    def _marker_of(self, rec: FrameRec) -> Tuple[bool, Optional[int]]:
        fr = rec.frame
        if rec.suspect:
            return False, None
        if fr.frame_type == TYPE_STATE:
            return True, rec.f["boot_nonce"]
        if fr.frame_type == TYPE_EVENT and rec.f["type"] == EV_BOOT:
            return True, rec.f["args"].get("boot_nonce")
        return False, None

    def _rule_s3(self, p: PortV2, rec: FrameRec, is_marker: bool, nonce: Optional[int]) -> None:
        fs = rec.frame.frame_seq
        is_boot = rec.frame.frame_type == TYPE_EVENT and rec.f.get("type") == EV_BOOT
        if p.last_fs is None:
            if not rec.suspect:
                p.last_fs, p.last_fs_T = fs, rec.T
            return
        d = (fs - p.last_fs) % M16
        if d == 0:
            rec.mark("S3")
            p.counts["S3"] += 1
            return
        if d >= HALF16:
            restart_now = is_boot or (is_marker and nonce != p.current_boot)
            if restart_now:
                self._resolve_recuo(p, legit=True)
                p.last_fs, p.last_fs_T = fs, rec.T
                return
            rec.pending_s3 = True
            p.pending_recuo.append(rec)
            if self.regra_pertenca == "conservadora":
                p.membership_open = False   # opção não normativa: sem pertença até ao próximo marcador
            if is_marker:               # estado com o mesmo boot_nonce: sem evidência de reinício
                self._resolve_recuo(p, legit=False)
            return
        if p.pending_recuo and is_marker:
            legit = is_boot or (nonce is not None and nonce != p.current_boot)
            self._resolve_recuo(p, legit=legit)
        if not rec.suspect:
            if 1 < d:
                if rec.T - (p.last_fs_T or rec.T) < S3_HOST_GAP_NS:
                    p.counts["lacunas_frame_seq"] += d - 1
                else:
                    p.counts["lacunas_indeterminadas"] += 1
            p.last_fs, p.last_fs_T = fs, rec.T

    def _resolve_recuo(self, p: PortV2, legit: bool) -> None:
        for r in p.pending_recuo:
            r.pending_s3 = False
            if not legit:
                r.mark("S3")
                p.counts["S3"] += 1
        if legit and p.pending_recuo:
            last = p.pending_recuo[-1]
            p.last_fs, p.last_fs_T = last.fs, last.T          # (RX já libertado: usar fs guardado)
        p.pending_recuo = []

    def _on_marker(self, p: PortV2, rec: FrameRec, nonce: int) -> None:
        if p.current_boot is not None and nonce != p.current_boot:
            prev = p.boots.get(p.current_boot)
            if prev is not None:
                prev.finished = True
            # A janela I10 aberta não fecha (o estado seguinte é de outro arranque): S6 não é
            # decidível para esses frames, que deixam de estar à espera.
            for r in p.window_frames:
                r.window_closed = True
            if p.window_start is not None:
                p.window_start.window_rx = [r for r in p.window_frames if r.ftype == TYPE_RX]
            p.window_start = None
            p.window_frames = []
        p.current_boot = nonce
        p.membership_open = True
        rec.boot = nonce
        p.boot(nonce).touch(rec.T)

    # ----------------------------- eventos -----------------------------
    def _on_event(self, p: PortV2, rec: FrameRec) -> None:
        f = rec.f
        if rec.boot is not None and not rec.suspect:
            b = p.boots[rec.boot]
            es = f["event_seq"]
            if f["type"] == EV_BOOT:
                b.last_event_seq = 0
            elif b.last_event_seq is not None and es <= b.last_event_seq:
                rec.mark("S4")
                p.counts["S4"] += 1
            else:
                b.last_event_seq = es
            if not rec.suspect and f["type"] == EV_TX_FAIL:
                if f["cause"] == 3:
                    b.tx_fail3.append(rec)
                elif f["cause"] in (1, 2):
                    b.tx_fail12.append(rec)

    # ----------------------------- RX ----------------------------------
    def _on_rx(self, p: PortV2, rec: FrameRec) -> None:
        f = rec.f
        if not f["seq_present"] or f["beacon_seq"] == 0:
            return
        key = (f["emitter"], f["beacon_seq"])
        lst = p.rx_index.setdefault(key, [])
        # §4.2: dois relatos da mesma (E, seq) pelo mesmo R no mesmo arranque de R → candidato;
        # confirmado quando os frames tiverem a janela I10 fechada e não forem suspeitos.
        for prev in lst:
            if prev.boot is not None and prev.boot == rec.boot and not prev.suspect and not rec.suspect:
                p.dup_pending.append((prev, rec))
                break
        lst.append(rec)
        order = p.rx_order.setdefault(f["emitter"], deque())
        order.append((key, rec))
        while len(order) > self.RX_INDEX_CAP_PER_EMITTER:
            k, r = order.popleft()
            l2 = p.rx_index.get(k)
            if l2:
                try:
                    l2.remove(r)
                except ValueError:
                    pass
                if not l2:
                    del p.rx_index[k]
            p.rx_evicted += 1

    # ----------------------------- estado -------------------------------
    def _on_state(self, p: PortV2, rec: FrameRec) -> None:
        f = rec.f
        inv = check_state_invariants(f, rec.frame.frame_seq, rec.frame.node)
        rec.lambda_hat = None
        p.all_states.append(rec)
        if inv["violacoes"]:
            rec.mark("S5")
            p.counts["S5"] += 1
            p.invariant_violations.append({"frame_idx": rec.idx, "T": rec.T, "boot_nonce": f["boot_nonce"],
                                           "violacoes": inv["violacoes"], "i9_d": inv["i9_d"]})
        rec_inv = inv
        # I3 relativa com o estado anterior não suspeito do mesmo arranque
        boot = p.boot(f["boot_nonce"]) if rec.boot is not None else None
        if boot is not None and not rec.suspect:
            prevs = [s for s in boot.states if not s.suspect]
            if prevs:
                res = check_i3_relative(prevs[-1].f, f, rec.T - prevs[-1].T)
                p.counts["i3_relativa"][res] += 1
                if res in ("violacao", "inconsistente"):
                    rec.mark("S5")
                    p.counts["S5"] += 1
                    p.invariant_violations.append({"frame_idx": rec.idx, "T": rec.T,
                                                   "boot_nonce": f["boot_nonce"],
                                                   "violacoes": ["I3"], "i9_d": inv["i9_d"]})
            boot.states.append(rec)
            boot.dwtl.add_anchor(f["anchor_tl"], f["anchor_dw"], f["anchor_spread_us"])
        # Janela I10 a → b (mesmo arranque)
        self._close_window(p, rec)
        p.prev_state, p.last_state = p.last_state, rec
        if not rec.suspect and rec.boot is not None:
            self._after_state(p, rec)

    def _close_window(self, p: PortV2, b_rec: FrameRec) -> None:
        a_rec = p.window_start
        frames = p.window_frames
        if a_rec is not None and a_rec.boot is not None and a_rec.boot == b_rec.boot:
            fa, fb = a_rec.f, b_rec.f
            N = (fb["uart_frames"] - fa["uart_frames"]) % M32
            res: Dict[str, Any] = {"a_idx": a_rec.idx, "b_idx": b_rec.idx, "boot_nonce": b_rec.boot,
                                   "N": N, "T_a": a_rec.T, "T_b": b_rec.T}
            if N >= M16:
                res.update({"disponivel": False, "razao": "N_maior_ou_igual_2_16"})
            else:
                lo = fa["uart_frames"] % M16
                fsset = set()
                for r in frames:
                    if r is b_rec:
                        continue
                    if (r.fs - lo) % M16 < N:
                        fsset.add(r.fs)
                H = len(fsset)
                ddrops = sum((fb[k] - fa[k]) % M32 for k in ("rx_drop_full", "rx_drop_dump",
                                                             "drop_status", "drop_event"))
                loss = N - ddrops - H
                res.update({"disponivel": True, "drops": ddrops, "H": H, "perda_link": loss,
                            "garantia": "analitica", "prov": "Calc-be"})
                if loss < 0:
                    p.counts["S6"] += 1
                    for r in frames:
                        if r is not b_rec:
                            r.mark("S6")
            p.windows.append(res)
        for r in frames:
            if r is not b_rec:
                r.window_closed = True
        if a_rec is not None:
            a_rec.window_rx = [r for r in frames if r.ftype == TYPE_RX]
        p.window_start = b_rec
        p.window_frames = [b_rec]

    # ------------------------- H_cancel (§4.2) --------------------------
    def _boot_at(self, E: int, T: int) -> Optional[Boot]:
        port = self.node_port.get(E)
        if port is None:
            return None
        cands = [b for b in self.ports[port].boots.values() if b.T_first is not None and b.T_first <= T]
        if not cands:
            return None
        return max(cands, key=lambda b: b.T_first)

    def _within_boot(self, E: int, T1: int, T2: int, Lam_ns: int) -> Optional[Boot]:
        b = self._boot_at(E, T1)
        if b is None or b.T_first is None or b.T_last is None:
            return None
        if b.T_first + Lam_ns < T1 and T2 < b.T_last - Lam_ns:
            return b
        return None

    def _check_violations(self, p: PortV2, r_prev: FrameRec, r_cur: FrameRec) -> None:
        """Candidatos e confirmação de violações de H_cancel a partir dos frames de R entre dois
        estados (janela já fechada, frames não suspeitos)."""
        R = p.node
        Lam = self.premissas.Lambda_s
        Lam_ns = int(Lam * 1e9) if (Lam is not None and self.premissas.h_lambda == "caracterizada") else None
        # (a) dois relatos da mesma (E, X) pelo mesmo R no mesmo arranque de R (registados na
        # inserção; decididos quando as janelas I10 de ambos fecharam)
        still = []
        for a, b in p.dup_pending:
            if not (a.window_closed and b.window_closed):
                still.append((a, b))
                continue
            if a.suspect or b.suspect:
                continue
            ev = {"tipo": "relato_duplicado", "emissor": a.emitter, "seq": a.seq, "recetores": [R],
                  "instantes": [a.T, b.T], "frames": [a.idx, b.idx]}
            self._confirm_or_candidate(a.emitter, a.T, b.T, Lam_ns, ev)
        p.dup_pending = still
        # (b) seg_E++ no recetor sem mudança do boot_nonce de E
        fa, fb = r_prev.f, r_cur.f
        for k, (ea, eb) in enumerate(zip(fa["tabela"], fb["tabela"])):
            if ea["emitter"] != eb["emitter"] or ea["emitter"] == R:
                continue
            if ea["seg"] != eb["seg"]:
                E = ea["emitter"]
                ev = {"tipo": "seg_incrementado", "emissor": E, "seq": eb["last_seq_k"], "recetores": [R],
                      "instantes": [r_prev.T, r_cur.T], "frames": [r_prev.idx, r_cur.idx]}
                self._confirm_or_candidate(E, r_prev.T, r_cur.T, Lam_ns, ev)

    def _confirm_or_candidate(self, E: int, T1: int, T2: int, Lam_ns: Optional[int], ev: Dict[str, Any]) -> None:
        key = (ev["tipo"], ev["emissor"], ev["seq"], tuple(ev["frames"]))
        if any(c.get("_key") == key for c in self.violation_candidates):
            return
        if Lam_ns is not None and self._within_boot(E, T1, T2, Lam_ns) is not None:
            if self.premissas.h_cancel != "violada" or not any(
                    v.get("frames") == ev["frames"] for v in self.premissas.data["H_cancel"]["violacoes"]):
                self.premissas.registar_violacao(dict(ev))
            ev2 = dict(ev, _key=key, estado="confirmada")
        else:
            ev2 = dict(ev, _key=key, estado="nao_confirmavel",
                       motivo="arranque de E nao atribuivel (H_lambda nao caracterizada ou fora das margens)")
        self.violation_candidates.append(ev2)

    # ------------------------- após cada estado -------------------------
    def _after_state(self, p: PortV2, rec: FrameRec) -> None:
        boot = p.boots[rec.boot]
        good = [s for s in boot.states if not s.suspect and s.window_closed]
        # A janela r_{k-1} → rec acabou de fechar: r_{k-1} tem S6 decidida.
        if len(good) >= 2:
            r1, r2 = good[-2], good[-1]
            self._check_violations(p, r1, r2)
            R = p.node
            for e in r2.f["tabela"]:
                E = e["emitter"]
                if E == R or E == 0:
                    continue
                self.pending[(E, R, r1.idx, r2.idx)] = (r1, r2)
        self._retry_pending()

    def _retry_pending(self) -> None:
        done = []
        for key, (r1, r2) in list(self.pending.items()):
            E, R = key[0], key[1]
            ev = self.evaluate_interval(E, R, r1, r2)
            if ev["balanco_tx_rx"]["classe"] != "pendente":
                self._store_eval(E, R, ev)
                done.append(key)
        for k in done:
            self.pending.pop(k, None)

    def _store_eval(self, E: int, R: int, ev: Dict[str, Any]) -> None:
        dq = self.evaluations.setdefault((E, R), deque(maxlen=self.MAX_EVALS_PER_LINK))
        dq.append(ev)

    # ------------------------- §9 Balanço TX→RX -------------------------
    def evaluate_interval(self, E: int, R: int, r1: FrameRec, r2: FrameRec,
                          assume: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Avalia o intervalo (r1, r2] do recetor R para o emissor E (§9).
        `assume` (só testes/simulação T4): {'H_cancel': estado, 'H_lambda': estado, 'Lambda_s': x}."""
        if r1.suspect or r2.suspect:
            raise ValueError("estados suspeitos não entram em balanços (§12)")
        with self.lock:
            return self._evaluate(E, R, r1, r2, assume or {})

    def _evaluate(self, E: int, R: int, r1: FrameRec, r2: FrameRec, assume: Dict[str, Any]) -> Dict[str, Any]:
        prem = self.premissas.snapshot()
        prem_resumo = self.premissas.resumo()
        hc_state = assume.get("H_cancel", prem["H_cancel"]["estado"])
        hl_state = assume.get("H_lambda", prem["H_lambda"]["estado"])
        Lam = assume.get("Lambda_s", prem["H_lambda"]["Lambda_s"])
        Lam_ns = int(Lam * 1e9) if Lam is not None else None
        self._eval_seq += 1
        out = {"P_min": None, "P_max": None, "A_min": None, "A_max": None, "C": None, "D": None}
        margens = {"m_a": None, "m_b": None}
        prov_frames: List[Dict[str, Any]] = []
        lado_uart = None
        diag: Dict[str, Any] = {}

        def frame_prov(papel: str, r: Optional[FrameRec]) -> None:
            if r is not None:
                prov_frames.append({"papel": papel, "T": r.T, "lambda_hat": r.lambda_hat,
                                    "mark_janela": r.mark_tag})

        def result(classe: str, razao: Optional[str]) -> Dict[str, Any]:
            obj = self._balance_object(classe, razao, out, margens, prov_frames, prem, hc_state,
                                       hl_state, Lam)
            return {"id_avaliacao": self._eval_seq, "emissor": E, "recetor": R,
                    "r1_idx": r1.idx, "r2_idx": r2.idx, "T_r1": r1.T, "T_r2": r2.T,
                    "balanco_tx_rx": obj, "lado_uart": lado_uart, "diagnostico": diag,
                    # Premissas efetivamente usadas nesta avaliação (imutável); "assumidas" só em testes.
                    "premissas_na_avaliacao": dict(prem_resumo, assumidas_em_simulacao=bool(assume))}

        ent1 = self._entry(r1, E)
        ent2 = self._entry(r2, E)
        if ent1 is None or ent2 is None:
            return result("indisponivel", "seg_ou_arranque_de_R")
        if r1.boot != r2.boot or r1.boot is None or ent1["seg"] != ent2["seg"]:
            return result("indisponivel", "seg_ou_arranque_de_R")
        s0, s1 = ent1["last_seq_k"], ent2["last_seq_k"]
        D = (ent2["decoded_k"] - ent1["decoded_k"]) % M32
        dRep = (ent2["reported_k"] - ent1["reported_k"]) % M32
        out["D"] = D
        diag.update({"s0": s0, "s1": s1, "D": D, "delta_reported_E": dRep})
        if s0 == 0:
            return result("indisponivel", "s0_zero")
        pR = self.ports[self.node_port[R]] if R in self.node_port else None
        # Lado UART por ligação (analítico, exato; §9.6)
        if pR is not None:
            He = 0
            ax0 = SeqAxis(s0)
            span = seq_dist(s0, s1) if seq_raw(s0, s1) < HALF32 else -1
            in_range = False
            for st in list(pR.all_states):
                if st is r1:
                    in_range = True
                if st is r2:
                    break
                if in_range:
                    for r in (st.window_rx or []):
                        if r.emitter == E and not r.suspect and r.boot == r1.boot and r1.T < r.T <= r2.T:
                            d = ax0.pos(r.seq)
                            if 1 <= d <= span:
                                He += 1
            lado_uart = {"nao_reportados_firmware": (D - dRep) % M32,
                         "perda_uart_host": (dRep - He) if dRep >= He else -(He - dRep),
                         "H_e": He, "garantia": "analitica", "prov": "Calc-be"}
        if hc_state == "violada":
            return result("indisponivel", "H_cancel_violada")
        # RX de s0 reportado por R, do mesmo arranque de R, anterior a r1
        rx0 = None
        if pR is not None:
            for r in pR.rx_index.get((E, s0), []):
                if r.boot == r1.boot and r.T <= r1.T and not r.suspect:
                    rx0 = r
        frame_prov("RX_s0", rx0)
        frame_prov("r2", r2)
        if rx0 is None:
            return result("indisponivel", "rx_s0_nao_reportado")
        if r2.T - rx0.T >= NINE_DAYS_NS:
            return result("indisponivel", "limite_9_dias")
        if hl_state not in ("caracterizada", "excedencia_detetada") or Lam_ns is None:
            return result("indisponivel", "H_lambda_nao_caracterizada")
        # Atribuição a um arranque b de E (§9.4)
        b = self._boot_at(E, rx0.T)
        if b is None:
            return result("indisponivel", "sem_checkpoints")
        margens["m_a"] = (rx0.T - b.T_first) / 1e9
        prov_frames.append({"papel": "T_first", "T": b.T_first, "lambda_hat": None, "mark_janela": None})
        if not (rx0.T - b.T_first > Lam_ns):
            return result("indisponivel", "B_a_falsa")
        states = [s for s in b.states if not s.suspect]
        if not states:
            return result("indisponivel", "sem_checkpoints")

        def sp(s: FrameRec) -> int:
            return s_prime(s.f["beacon_seq_last"], s.f["tx_inflight"], s.f["tx_started"])

        # e_a: último estado com S′ ≤ s0
        ia = None
        for i, s in enumerate(states):
            x = sp(s)
            if x == s0 or x == 0 or (seq_raw(x, s0) < HALF32 and seq_dist(x, s0) >= 0):
                ia = i
            else:
                break
        if ia is None:
            return result("indisponivel", "sem_checkpoints")
        base = sp(states[ia])
        ax = SeqAxis(base)
        p_s0, p_s1 = ax.pos(s0), ax.pos(s1)
        # e_b: primeiro estado posterior com S′ ≥ s1, janela fechada e margem > Λ
        ib = None
        have_cover = False
        for i in range(ia + 1, len(states)):
            s = states[i]
            if ax.pos(sp(s)) >= p_s1:
                have_cover = True
                if not s.window_closed:
                    break
                if s.T - r2.T > Lam_ns:
                    ib = i
                    break
        if ib is None:
            if not b.finished:
                return result("pendente", None)
            alt = self._value_enclosing_boot(E, s0, s1, exclude=b)
            if alt is not None:
                # Exemplo 7: o arranque que enquadra (s0, s1] pelo valor começou depois do RX de s0
                margens["m_a"] = (rx0.T - alt.T_first) / 1e9
                if not (rx0.T - alt.T_first > Lam_ns):
                    return result("indisponivel", "B_a_falsa")
            return result("indisponivel", "B_b_falsa" if have_cover else "sem_checkpoints")
        e_b = states[ib]
        margens["m_b"] = (e_b.T - r2.T) / 1e9
        frame_prov("e_b", e_b)
        prov_frames.append({"papel": "T_last", "T": b.T_last, "lambda_hat": None, "mark_janela": None})
        # Excedência de Λ (§16 E9): frames usados com λ̂ > Λ, ou excedência detetada num nó usado
        # nos 60 s à volta dos frames desse nó.
        for fp in prov_frames:
            if fp["lambda_hat"] is not None and fp["lambda_hat"] > Lam:
                return result("indisponivel", "excedencia_lambda")
        if self._exceeded(E, b.T_first, e_b.T) or self._exceeded(R, rx0.T, r2.T):
            return result("indisponivel", "excedencia_lambda")
        # Segmentos (§9.2) e I3 entre checkpoints usados
        used = states[ia:ib + 1]
        f_min = 0
        f_max = 0
        identified_in: set = set()
        for j in range(1, len(used)):
            sa, sb = used[j - 1], used[j]
            if check_i3_relative(sa.f, sb.f, sb.T - sa.T) != "ok":
                return result("indisponivel", "segmento_inconsistente")
            lo, hi = sp(sa), sp(sb)
            n_j = (sb.f["tx_no_txfrs"] - sa.f["tx_no_txfrs"]) % M32
            p_lo, p_hi = ax.pos(lo), ax.pos(hi)
            I_j = set()
            if n_j >= 1:
                L = sb.f["last_fail_seq"]
                if not (p_lo < ax.pos(L) <= p_hi) or L == 0:
                    return result("indisponivel", "segmento_inconsistente")
                I_j.add(L)
            for ev in b.tx_fail3:
                x = ev.f["args"].get("beacon_seq", 0)
                if x != 0 and p_lo < ax.pos(x) <= p_hi:
                    I_j.add(x)
            if len(I_j) > n_j:
                return result("indisponivel", "segmento_inconsistente")
            u_j = n_j - len(I_j)
            if p_lo >= p_s0 and p_hi <= p_s1:            # contido
                f_min += n_j
                f_max += n_j
                identified_in |= I_j
            elif p_hi <= p_s0 or p_lo >= p_s1:           # disjunto
                pass
            else:                                        # atravessa
                inside = {x for x in I_j if p_s0 < ax.pos(x) <= p_s1}
                f_min += len(inside)
                f_max += len(inside) + u_j
                identified_in |= inside
        # o: seqs identificadas reportadas num relato atribuído a b (B-o; ou pelo próprio R)
        o = 0
        for X in identified_in:
            ok = False
            if pR is not None:
                ok = any(not r.suspect and r.boot == r1.boot and rx0.T <= r.T <= r2.T
                         for r in pR.rx_index.get((E, X), []))
            if not ok:
                for port, pp in self.ports.items():
                    if pp.node in (R, E):
                        continue
                    for r in pp.rx_index.get((E, X), []):
                        if not r.suspect and b.T_first + Lam_ns < r.T < b.T_last - Lam_ns:
                            ok = True
                            prov_frames.append({"papel": "relato_R_linha", "T": r.T,
                                                "lambda_hat": r.lambda_hat, "mark_janela": r.mark_tag})
                            if self._exceeded(pp.node, r.T, r.T) or (
                                    r.lambda_hat is not None and r.lambda_hat > Lam):
                                return result("indisponivel", "excedencia_lambda")
                            break
                    if ok:
                        break
            if ok:
                o += 1
        C = seq_dist(s0, s1)
        diag.update({"f_min": f_min, "f_max": f_max, "o": o, "C": C})
        if hc_state != "caracterizada":
            return result("indisponivel", "H_cancel_nao_caracterizada")
        out.update({"C": C, "A_max": C, "A_min": C - f_max + o})
        out["P_max"] = C - D
        out["P_min"] = C - f_max + o - D
        return result("exato_condicional" if f_max - o == 0 else "limites_condicionais", None)

    def _value_enclosing_boot(self, E: int, s0: int, s1: int, exclude: Boot) -> Optional[Boot]:
        """Arranque de E (≠ exclude) com checkpoints que enquadram (s0, s1] pelo valor (§9.6 (2))."""
        port = self.node_port.get(E)
        if port is None:
            return None
        for b in self.ports[port].boots.values():
            if b is exclude or b.T_first is None:
                continue
            sps = [s_prime(s.f["beacon_seq_last"], s.f["tx_inflight"], s.f["tx_started"])
                   for s in b.states if not s.suspect]
            lo_ok = any(x == 0 or seq_raw(x, s0) < HALF32 for x in sps)
            hi_ok = any(x != 0 and seq_raw(s1, x) < HALF32 for x in sps)
            if lo_ok and hi_ok:
                return b
        return None

    @staticmethod
    def _entry(r: FrameRec, E: int) -> Optional[Dict[str, int]]:
        tab = r.f["tabela"]
        k = E - 1
        if 0 <= k < len(tab) and tab[k]["emitter"] == E:
            return tab[k]
        return None

    def _balance_object(self, classe, razao, out, margens, prov_frames, prem, hc_state, hl_state, Lam):
        hc = prem["H_cancel"]
        hl = prem["H_lambda"]
        publish_values = classe in ("exato_condicional", "limites_condicionais")
        obj = {
            "classe": classe,
            "garantia": "condicional",
            "P_min": out["P_min"] if publish_values else None,
            "P_max": out["P_max"] if publish_values else None,
            "A_min": out["A_min"] if publish_values else None,
            "A_max": out["A_max"] if publish_values else None,
            "C": out["C"] if publish_values else None,
            "D": out["D"],
            "premissas": {
                "H_cancel": {"estado": hc_state, "E8": hc.get("E8"), "violacoes": hc.get("violacoes", []),
                             "decisao_saida": hc.get("decisao_saida")},
                "H_lambda": {"estado": hl_state, "natureza": "empirico", "Lambda_s": Lam,
                             "E9": hl.get("E9"), "excedencias": hl.get("excedencias", 0)},
            },
            "margens_s": dict(margens),
            "proveniencia_lambda": {
                "Lambda_s": Lam, "E9_id": (hl.get("E9") or {}).get("id"), "estado_H_lambda": hl_state,
                "frames": list(prov_frames),
            },
            "razao_indisponibilidade": razao if classe == "indisponivel" else None,
            "prov": "Calc-be",
        }
        return obj

    # ------------------------- E9: monitorização de Λ -------------------------
    E9_WINDOW_NS = 60 * 10 ** 9
    E9_BUCKET_NS = 10 * 10 ** 6           # mínimo de d(x) por 10 ms (erro do envelope ≤ deriva·10 ms)
    MARK_PERIOD_NS = 10 * 10 ** 9

    def port_has_v2(self, port: str) -> bool:
        p = self.ports.get(port)
        return p is not None and p.current_boot is not None

    def mark_due(self, port: str, now_ns: int) -> Optional[int]:
        """Tag do próximo MARK se a porta já emitiu telemetria v2 e passaram ≥ 10 s (§16 E9).
        Portas sem v2 (firmware legado) nunca recebem o comando."""
        with self.lock:
            p = self.ports.get(port)
            if p is None or p.current_boot is None:
                return None
            if p.mark_last_sent_ns is not None and now_ns - p.mark_last_sent_ns < self.MARK_PERIOD_NS:
                return None
            tag = p.mark_tag_next
            p.mark_tag_next = (p.mark_tag_next % 0xFFFFFFFF) + 1
            return tag

    def register_mark_sent(self, port: str, tag: int, t_send_ns: int) -> None:
        """T(envio) registado ANTES da escrita na porta (§16 E9)."""
        with self.lock:
            p = self._port(port)
            p.mark_sent[tag] = t_send_ns
            p.mark_last_sent_ns = t_send_ns
            if len(p.mark_sent) > 1000:
                for k in sorted(p.mark_sent)[:500]:
                    p.mark_sent.pop(k, None)

    def _d_of(self, p: PortV2, rec: FrameRec) -> Optional[float]:
        """d(x) = T(x) − tl(x) (s); nos RX, TL_rx da conversão DW→TL no desfecho "precisa"."""
        f = rec.f
        if rec.ftype in (TYPE_STATE, TYPE_EVENT):
            return rec.T / 1e9 - f["tl"] / 1e6
        if rec.boot is None:
            p.e9_ineligible_rx += 1
            return None
        b = p.boots[rec.boot]
        ref = None
        for st in reversed(b.states):
            ref = st.f["tl"]
            break
        t_us = expand_tl_u32(f["tl"], ref)
        conv = b.dwtl.convert(f["rx_dw"], t_us)
        if conv.get("desfecho") != "precisa":
            p.e9_ineligible_rx += 1
            return None
        return rec.T / 1e9 - conv["tl_rx_us"] / 1e6

    def _e9_observe(self, p: PortV2, rec: FrameRec) -> None:
        f = rec.f
        if rec.ftype == TYPE_EVENT and f["type"] == EV_MARK:
            tag = f["args"].get("tag")
            t_send = p.mark_sent.pop(tag, None)
            if t_send is not None:
                p.marks.append((rec.T, (rec.T - t_send) / 1e9, tag))
        d = self._d_of(p, rec)
        if d is None:
            return
        lo_bk = (rec.T - self.E9_WINDOW_NS) // self.E9_BUCKET_NS
        while p.e9_bucket_order and p.e9_bucket_order[0] < lo_bk:
            p.e9_buckets.pop(p.e9_bucket_order.popleft(), None)
        # Envelope dos pontos ANTERIORES a x (o ponto mais recente seria sempre vértice do invólucro
        # e daria e(x) = 0); recalculado no máximo 1 vez/s.
        if p.e9_buckets and (p.e9_line is None or p.e9_line_T is None or rec.T - p.e9_line_T >= 10 ** 9):
            pts = [((k * self.E9_BUCKET_NS) / 1e9, v) for k, v in p.e9_buckets.items()]
            p.e9_line = lower_support_line(pts, rec.T / 1e9)
            p.e9_line_T = rec.T
        bk = rec.T // self.E9_BUCKET_NS
        cur = p.e9_buckets.get(bk)
        if cur is None:
            p.e9_buckets[bk] = d
            p.e9_bucket_order.append(bk)
        elif d < cur:
            p.e9_buckets[bk] = d
        # MARK da mesma janela (últimos 60 s até x)
        mark = None
        for (tm, rtt, tag) in reversed(p.marks):
            if tm > rec.T:
                continue
            if tm >= rec.T - self.E9_WINDOW_NS:
                mark = (tm, rtt, tag)
            break
        if mark is None:
            p.e9_no_mark += 1
            return
        if p.e9_line is None:
            return
        a, b0 = p.e9_line
        t_s = rec.T / 1e9
        lam = (d - (a * t_s + b0)) + mark[1]
        rec.lambda_hat = lam
        rec.mark_tag = mark[2]
        p.e9_samples.append((rec.frame.type_name, lam))
        Lam = self.premissas.Lambda_s
        if Lam is not None and self.premissas.h_lambda in ("caracterizada", "excedencia_detetada") and lam > Lam:
            p.exceed_T.append(rec.T)
            self.premissas.registar_excedencia()

    def _exceeded(self, node: Optional[int], T_lo: int, T_hi: int) -> bool:
        port = self.node_port.get(node) if node is not None else None
        if port is None:
            return False
        lo, hi = T_lo - self.E9_WINDOW_NS, T_hi + self.E9_WINDOW_NS
        return any(lo <= t <= hi for t in self.ports[port].exceed_T)

    def e9_relatorio(self) -> Dict[str, Any]:
        """Relatório E9 (§16): distribuição de λ̂ por nó e tipo de frame, RTT_MARK, cobertura.
        Λ sugerido = max(2·max λ̂, 200 ms): margem de engenharia, sem nível de confiança."""
        def pct(xs, q):
            if not xs:
                return None
            k = min(len(xs) - 1, max(0, int(math.ceil(q * len(xs))) - 1))
            return xs[k]
        with self.lock:
            nodes = {}
            allmax = []
            for name, p in self.ports.items():
                by_type: Dict[str, List[float]] = {}
                for t, lam in p.e9_samples:
                    by_type.setdefault(t, []).append(lam)
                dist = {}
                for t, xs in by_type.items():
                    xs = sorted(xs)
                    dist[t] = {"n": len(xs), "p50": pct(xs, 0.5), "p99": pct(xs, 0.99),
                               "p99_99": pct(xs, 0.9999), "max": xs[-1]}
                    allmax.append(xs[-1])
                nodes[name] = {"node": p.node, "lambda_hat_s": dist,
                               "rtt_mark_s": [{"T": tm, "rtt": rtt, "tag": tag} for tm, rtt, tag in list(p.marks)[-50:]],
                               "frames_sem_mark_na_janela": p.e9_no_mark,
                               "rx_sem_conversao_precisa": p.e9_ineligible_rx,
                               "excedencias": len(p.exceed_T)}
            return {"natureza": "estimativa", "nos": nodes,
                    "Lambda_sugerido_s": e9_escolher_lambda(allmax) if allmax else None,
                    "regra": "Lambda = max(2*max(lambda_hat), 0.200 s); margem de engenharia",
                    "premissas": self.premissas.snapshot()["H_lambda"], "prov": "Calc-be"}

    def e9_registar(self, e9_id: str, data: str, config_host: str) -> Dict[str, Any]:
        """Regista o E9 com Λ = max(2·max λ̂, 200 ms) (§16 E9): Λ não é escolhido pelo operador.
        A cobertura exigida (perfis desligado/0/1/2, saturação, ≥ 2 h, ≥ 3 corridas) não é
        verificável por este processo e é da responsabilidade de quem regista."""
        for name, v in (("id", e9_id), ("data", data), ("config_host", config_host)):
            if not str(v).strip():
                raise ValueError(f"campo '{name}' vazio")
        rel = self.e9_relatorio()
        lam = rel["Lambda_sugerido_s"]
        if lam is None:
            raise ValueError("E9 sem amostras de λ̂: não é possível escolher Λ")
        self.premissas.registar_e9(e9_id, data, config_host, lam)
        return self.premissas.snapshot()["H_lambda"]

    # ------------------------- E8: sessão de caracterização ------------------
    E8_HALF_NS = 60 * 10 ** 9

    E8_MIN_DURACAO_S = 2 * 3600            # §16 E8: corrida ≥ 2 h

    def e8_iniciar(self, e8_id: str, data: str) -> Dict[str, Any]:
        for name, v in (("id", e8_id), ("data", data)):
            if not str(v).strip():
                raise ValueError(f"campo '{name}' vazio")
        with self.lock:
            if self.e8_session is not None:
                raise ValueError(f"já existe uma sessão E8 ativa ({self.e8_session['id']})")
            self.e8_session = {"id": e8_id, "data": data, "T_inicio": None, "cancelamentos": [],
                               "pendentes": deque(), "estimativas": [], "relatos": {},
                               "viol_inicio": len(self.premissas.data["H_cancel"]["violacoes"])}
            return {"id": e8_id, "estado": "iniciada"}

    def _e8_observe(self, p: PortV2, rec: FrameRec) -> None:
        s = self.e8_session
        if s["T_inicio"] is None:
            s["T_inicio"] = rec.T
        f = rec.f
        if rec.ftype == TYPE_RX and f["seq_present"] and rec.boot is not None:
            dq = s["relatos"].setdefault((p.node, f["emitter"]), {})
            dq[f["beacon_seq"]] = rec.T
        elif rec.ftype == TYPE_EVENT and f["type"] == EV_TX_FAIL and f["cause"] in (1, 2) and rec.boot is not None:
            X = f["args"].get("beacon_seq", 0)
            c = {"E": p.node, "X": X, "T": rec.T, "boot": rec.boot, "port": p.port}
            s["cancelamentos"].append(c)
            s["pendentes"].append(c)
        # Estimar os cancelamentos cuja metade posterior já terminou
        while s["pendentes"] and rec.T >= s["pendentes"][0]["T"] + self.E8_HALF_NS:
            c = s["pendentes"].popleft()
            s["estimativas"].append(self._e8_estimate(c))
        # Poda dos relatos mais antigos do que o necessário (metade anterior do pendente mais antigo)
        if s["pendentes"]:
            keep_from = s["pendentes"][0]["T"] - self.E8_HALF_NS
        else:
            keep_from = rec.T - self.E8_HALF_NS
        if rec.ftype == TYPE_STATE:
            for key, dq in s["relatos"].items():
                old = [k for k, t in dq.items() if t < keep_from]
                for k in old:
                    del dq[k]

    def _e8_started_pairs(self, b: Boot, t_lo: int, t_hi: int) -> List[Tuple[int, int]]:
        """Pares (k, k+1) de seqs iniciadas por E com os estados que as enquadram dentro de
        [t_lo, t_hi) (pertença à metade provada pelos checkpoints, sem interpolação)."""
        sts = [x for x in b.states if not x.suspect]
        seqs: List[int] = []
        for a, c in zip(sts, sts[1:]):
            if a.T >= t_lo and c.T < t_hi:
                lo = s_prime(a.f["beacon_seq_last"], a.f["tx_inflight"], a.f["tx_started"])
                hi = s_prime(c.f["beacon_seq_last"], c.f["tx_inflight"], c.f["tx_started"])
                n = seq_dist(lo, hi) if (lo == 0 or seq_raw(lo, hi) < HALF32) else 0
                x = lo
                for _ in range(n):
                    x = 1 if x == 0 else succ_k(x, 1)
                    seqs.append(x)
        st = set(seqs)
        return [(k, succ_k(k, 1)) for k in seqs if succ_k(k, 1) in st]

    def _e8_estimate(self, c: Dict[str, Any]) -> Dict[str, Any]:
        s = self.e8_session
        E, T = c["E"], c["T"]
        b = self.ports[c["port"]].boots.get(c["boot"])
        out = {"E": E, "X": c["X"], "T": T, "R_star": None, "p_hat": 0.0, "n_pares": 0,
               "avaliavel": False, "motivo": None}
        if b is None or b.T_first is None or b.T_first > T - self.E8_HALF_NS:
            out["motivo"] = "arranque de E nao cobre a metade anterior"
            return out
        pre = self._e8_started_pairs(b, T - self.E8_HALF_NS, T)
        pos = self._e8_started_pairs(b, T, T + self.E8_HALF_NS)
        pares_pre, pares_pos, taxa = {}, {}, {}
        for (R, em), rel in s["relatos"].items():
            if em != E or R == E:
                continue
            ok = lambda k: k in rel and rel[k] >= T - self.E8_HALF_NS
            pares_pre[R] = (sum(1 for a, z in pre if ok(a) and ok(z)), len(pre))
            pares_pos[R] = (sum(1 for a, z in pos if ok(a) and ok(z)), len(pos))
            started_pos = {a for a, _ in pos} | {z for _, z in pos}
            taxa[R] = (sum(1 for k in started_pos if ok(k)) / len(started_pos)) if started_pos else None
        sel = e8_select_and_estimate(pares_pre, pares_pos)
        out.update({"R_star": sel["R_star"], "p_hat": sel["p_hat"], "n_pares": sel["n_pares"],
                    "avaliavel": sel["R_star"] is not None,
                    "motivo": None if sel["R_star"] is not None else "sem pares na metade anterior"})
        # Estimativas indicativas (§16 E8): PDR² por recetor e independência entre recetores
        pdr2 = {R: (v * v if v is not None else None) for R, v in taxa.items()}
        vals = [v for v in pdr2.values() if v is not None]
        out["indicativo_pdr2_por_recetor"] = pdr2
        out["indicativo_independencia_recetores"] = (1 - math.prod(1 - v for v in vals)) if vals else None
        return out

    def _e8_n_total(self) -> int:
        """n = Σ Δ(tx_late + tx_txerr) dos estados de cada arranque desde o início da sessão."""
        s = self.e8_session
        n = 0
        for p in self.ports.values():
            for b in p.boots.values():
                sts = [x for x in b.states if not x.suspect and s["T_inicio"] is not None and x.T >= s["T_inicio"]]
                if len(sts) >= 2:
                    a, z = sts[0].f, sts[-1].f
                    n += ((z["tx_late"] + z["tx_txerr"]) - (a["tx_late"] + a["tx_txerr"])) % M32
        return n

    def e8_relatorio(self) -> Dict[str, Any]:
        with self.lock:
            s = self.e8_session
            if s is None:
                return {"estado": "sem_sessao", "E8": self.premissas.snapshot()["H_cancel"]["E8"]}
            ests = list(s["estimativas"])
            n_total = self._e8_n_total()
            n_seq = len(s["cancelamentos"])
            p_hat = [e["p_hat"] for e in ests] + [0.0] * (n_seq - len(ests))   # ainda sem metade posterior: 0
            # n vem dos contadores (Δ tx_late + tx_txerr). Se houver mais TX_FAIL 1/2 com seq do que
            # cancelamentos contados, os dados são inconsistentes: reporta-se e o registo é recusado.
            inconsistente = n_total < n_seq
            ind = e8_indicadores(p_hat, max(n_total, n_seq))
            n_viol = len(self.premissas.data["H_cancel"]["violacoes"]) - s["viol_inicio"]
            rel = {"id": s["id"], "data": s["data"], "n_cancelamentos": ind["n_cancelamentos"],
                   "n_com_seq": n_seq, "natureza": "estimativa_engenharia", "limite_confianca": None,
                   "Pi_estimada": ind["Pi_estimada"], "k95_rob_estimado": ind["k95_rob_estimado"],
                   "k95_ind_estimado": ind["k95_ind_estimado"], "criterio_informatividade": "operacional",
                   "premissas_estatisticas": {"Pi_estimada": ["H_rep"], "k95_rob_estimado": ["H_rep"],
                                              "k95_ind_estimado": ["H_rep", "H_ind"]}}
            dur = None
            if s["T_inicio"] is not None:
                last = max((p.last_state.T for p in self.ports.values() if p.last_state is not None), default=None)
                dur = (last - s["T_inicio"]) / 1e9 if last is not None else None
            return {"E8": rel, "estado_resultante": e8_estado(rel["n_cancelamentos"], rel["Pi_estimada"], n_viol),
                    "violacoes_na_sessao": n_viol, "duracao_s": dur,
                    "n_contadores": n_total, "inconsistencia_contagem": inconsistente,
                    "cancelamentos_sem_metade_posterior": n_seq - len(ests),
                    "estimativas": ests[-200:], "prov": "Calc-be",
                    "nota": "estimativas de engenharia por substituição; sem limite de confiança; "
                            "nenhum resultado do E8 demonstra H_cancel"}

    def e8_registar(self, decisao_saida: Optional[Dict[str, Any]] = None) -> str:
        r = self.e8_relatorio()
        if "E8" not in r or r.get("estado") == "sem_sessao":
            raise ValueError("sem sessão E8")
        if r["inconsistencia_contagem"]:
            raise ValueError("contagem inconsistente: mais TX_FAIL 1/2 do que cancelamentos nos contadores")
        if r["violacoes_na_sessao"] == 0 and (r["duracao_s"] is None or r["duracao_s"] < self.E8_MIN_DURACAO_S):
            raise ValueError("E8 incompleto: a corrida tem de durar ≥ 2 h (§16 E8)")
        estado = self.premissas.registar_e8(r["E8"], r["violacoes_na_sessao"], decisao_saida)
        with self.lock:
            self.e8_session = None
        return estado

    # ------------------------------ API --------------------------------
    def api_balanco(self, E: int, R: int, limit: int = 50) -> Dict[str, Any]:
        """Avaliações finais da ligação E→R. Com H_cancel violada, todos os objetos devolvem
        indisponível/H_cancel_violada, sem C, A ou P (§14)."""
        with self.lock:
            evs = list(self.evaluations.get((E, R), []))[-limit:]
            prem = self.premissas.snapshot()
            violada = prem["H_cancel"]["estado"] == "violada"
            res = []
            for ev in evs:
                e2 = json.loads(json.dumps(ev))
                bt = e2["balanco_tx_rx"]
                bt["premissas"]["H_cancel"] = {"estado": prem["H_cancel"]["estado"],
                                               "E8": prem["H_cancel"]["E8"],
                                               "violacoes": prem["H_cancel"]["violacoes"],
                                               "decisao_saida": prem["H_cancel"]["decisao_saida"]}
                if violada:
                    bt["classe"] = "indisponivel"
                    bt["razao_indisponibilidade"] = "H_cancel_violada"
                    for k in ("P_min", "P_max", "A_min", "A_max", "C"):
                        bt[k] = None
                e2.pop("diagnostico", None)
                # As premissas mudaram depois desta avaliação? (nunca silencioso: ver histórico)
                e2["premissas_alteradas_desde_avaliacao"] = (
                    e2.get("premissas_na_avaliacao", {}).get("versao") != prem["versao"])
                res.append(e2)
            pend = sum(1 for k in self.pending if k[0] == E and k[1] == R)
            return {"emissor": E, "recetor": R, "avaliacoes": res, "pendentes": pend,
                    "prov": "Calc-be"}

    def api_premissas(self) -> Dict[str, Any]:
        snap = self.premissas.snapshot()
        cands = [{k: v for k, v in c.items() if k != "_key"} for c in self.violation_candidates]
        return {"premissas": snap, "candidatos_violacao": cands, "prov": "Calc-be"}

    def api_status(self) -> Dict[str, Any]:
        with self.lock:
            ports = {}
            for name, p in self.ports.items():
                boots = []
                for nonce, b in p.boots.items():
                    boots.append({"boot_nonce": nonce, "T_first": b.T_first, "T_last": b.T_last,
                                  "terminado": b.finished, "estados": len(b.states),
                                  "tx_fail3": len(b.tx_fail3), "tx_fail12": len(b.tx_fail12)})
                last = p.last_state
                last_summary = None
                if last is not None:
                    inv = check_state_invariants(last.f, last.frame.frame_seq, last.frame.node)
                    last_summary = {
                        "recebido": semantic_view(last.frame),          # Rec-fw / Calc-fw por campo
                        "calculado_backend": {"frame_idx": last.idx, "T_host_ns": last.T,
                                              "suspeito": last.suspect, "razoes": list(last.reasons or []),
                                              "invariantes": inv, "prov": "Calc-be"},
                        "inferido_backend": {"arranque_atribuido": last.boot, "prov": "Inf-be"},
                    }
                ports[name] = {
                    "node": p.node, "node_esperado": p.expected_node,
                    "parser": dict(p.parser_counters), "contagens": json.loads(json.dumps(p.counts)),
                    "arranques": boots, "arranque_atual": p.current_boot,
                    "pertenca_aberta": p.membership_open,
                    "janelas_I10": list(p.windows)[-20:],
                    "violacoes_invariantes": list(p.invariant_violations)[-20:],
                    "ultimo_estado": last_summary,
                    "ultimos_eventos": [{"recebido": semantic_view(e.frame),
                                         "calculado_backend": {"suspeito": e.suspect,
                                                               "razoes": list(e.reasons or []),
                                                               "prov": "Calc-be"},
                                         "inferido_backend": {"arranque_atribuido": e.boot, "prov": "Inf-be"}}
                                        for e in p.last_events],
                    "e9": {"marks_recebidos": len(p.marks), "excedencias": len(p.exceed_T),
                           "frames_sem_mark_na_janela": p.e9_no_mark,
                           "rx_sem_conversao_precisa": p.e9_ineligible_rx, "prov": "Calc-be"},
                }
            disp = ({"estado": "disponivel", "motivo": None} if any(pp.counts["frames"] for pp in self.ports.values())
                    else {"estado": "indisponivel", "motivo": "nenhum frame v2 (0xA8) recebido; "
                                                              "firmware atual sem telemetria v2"})
            return {"versao_contrato": "v2.3.2", "telemetria_v2": disp, "regra_pertenca": self.regra_pertenca,
                    "portas": ports,
                    "intervalos_pendentes": len(self.pending),
                    "ligacoes_avaliadas": [{"emissor": k[0], "recetor": k[1], "n": len(v)}
                                           for k, v in self.evaluations.items()],
                    "premissas": self.premissas.snapshot(), "prov": "Calc-be"}
