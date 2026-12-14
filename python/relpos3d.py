"""
relpos3d - posicoes relativas 3D dos modulos a partir das distancias por par.

Pipeline (por atualizacao, ~2 Hz):
  1. Arestas: por par de nos, distancias DS-TWR e de uma via pelo Tempo Global (TDoA
     1-via) numa janela curta. A uma-via tem um vies fixo por par (calibracao de
     antena / TG por par), aprendido contra o DS-TWR numa janela longa e subtraido.
     Fusao por par com pesos 1/sigma^2. Os dois servidores (PC e Pi) veem metade dos
     nos cada um: as arestas do servidor par sao pedidas por HTTP e fundidas.
  2. Geometria: MDS classico (so no primeiro frame) + SMACOF ponderado (pesos
     1/sigma^2; pares em falta com peso 0), com arranque quente na solucao anterior.
  3. Referencial: no primeiro frame, menor ID na origem, 2.o em +x, 3.o no plano xy,
     4.o com z >= 0 (o espelho nao e observavel so com distancias: e uma convencao).
     Depois, cada solucao e alinhada a anterior (Procrustes: rotacao, reflexao e
     translacao, sem escala) para o referencial nao rodar nem espelhar.
  4. Kalman por no (posicao + velocidade por eixo).
  5. Qualidade: stress, residuo por aresta, valores singulares (planaridade).

Validacao: validate(truth) alinha a solucao as coordenadas medidas (Procrustes com
reflexao) e devolve o erro por no e o erro de distancia por par.
"""
import json
import math
import os
import statistics
import threading
import time
from urllib.request import urlopen

try:
    import numpy as np
except Exception:  # pragma: no cover - o servidor do Pi so precisa de edges()
    np = None

WINDOW_S = 1.5            # janela das medianas por par
BIAS_WINDOW_S = 20.0      # janela para aprender o vies uma-via - DS-TWR
SIGMA_FLOOR_M = 0.01
MIN_SAMPLES = 3
Q_ACC = 0.2               # m/s^2: aceleracao do modelo de velocidade constante
SMACOF_ITERS = 200


def _norm_id(x):
    s = str(x or "").upper().replace("0X", "").strip()
    if not s or not all(c in "0123456789ABCDEF" for c in s):
        return None
    v = int(s, 16)
    return v if 0 < v < 0xFFFF else None


def _robust(vals):
    """mediana e sigma da mediana (MAD) de uma lista."""
    n = len(vals)
    med = statistics.median(vals)
    mad = statistics.median([abs(v - med) for v in vals]) if n > 1 else 0.0
    sd = 1.4826 * mad
    return med, max(sd * 1.2533 / math.sqrt(n), SIGMA_FLOOR_M / 4.0), sd


def edges_from_messages(messages, now=None):
    """Arestas locais a partir das mensagens do motor de telemetria (sem numpy)."""
    now = time.time() if now is None else now
    short, longw = {}, {}
    for m in reversed(messages):
        ep = m.get("t_rx_host_epoch") or m.get("epoch")
        if ep is None:
            continue
        age = now - float(ep)
        if age > BIAS_WINDOW_S:
            break
        if age < 0:
            continue
        d = m.get("dist_m")
        if d is None or not m.get("is_valid"):
            continue
        proto = m.get("protocol")
        if proto not in ("TDoA", "Sync TWR"):
            continue
        a, b = _norm_id(m.get("node_id")), _norm_id(m.get("peer_id"))
        if a is None or b is None or a == b:
            continue
        d = float(d)
        if not (0.02 < d < 100.0):
            continue
        k = (min(a, b), max(a, b))
        kind = "owr" if proto == "TDoA" else "twr"
        longw.setdefault(k, {"owr": [], "twr": []})[kind].append(d)
        if age <= WINDOW_S:
            short.setdefault(k, {"owr": [], "twr": []})[kind].append(d)
    out = []
    for k, s in short.items():
        lw = longw.get(k, {"owr": [], "twr": []})
        bias = None
        if len(lw["owr"]) >= 20 and len(lw["twr"]) >= 10:
            bias = statistics.median(lw["owr"]) - statistics.median(lw["twr"])
        parts = []
        e = {"a": k[0], "b": k[1], "n_twr": len(s["twr"]), "n_owr": len(s["owr"]),
             "bias_owr_m": None if bias is None else round(bias, 4)}
        if len(s["twr"]) >= MIN_SAMPLES:
            med, sig, sd = _robust(s["twr"])
            e["twr_m"] = round(med, 4); e["twr_sd_m"] = round(sd, 4)
            parts.append((med, sig))
        if len(s["owr"]) >= MIN_SAMPLES and bias is not None:
            med, sig, sd = _robust(s["owr"])
            e["owr_m"] = round(med - bias, 4); e["owr_sd_m"] = round(sd, 4)
            # o vies aprendido tem a sua propria incerteza
            parts.append((med - bias, math.hypot(sig, SIGMA_FLOOR_M)))
        if not parts:
            continue
        w = [1.0 / (p[1] ** 2) for p in parts]
        e["d_m"] = round(sum(p[0] * wi for p, wi in zip(parts, w)) / sum(w), 4)
        e["sigma_m"] = round(max(1.0 / math.sqrt(sum(w)), SIGMA_FLOOR_M), 4)
        out.append(e)
    return out


def merge_edges(*lists):
    """Funde arestas de varios servidores (media ponderada por 1/sigma^2)."""
    acc = {}
    for lst in lists:
        for e in lst or []:
            k = (e["a"], e["b"])
            acc.setdefault(k, []).append(e)
    out = []
    for k, es in acc.items():
        w = [1.0 / (e["sigma_m"] ** 2) for e in es]
        d = sum(e["d_m"] * wi for e, wi in zip(es, w)) / sum(w)
        base = dict(es[0])
        base.update(d_m=round(d, 4), sigma_m=round(max(1.0 / math.sqrt(sum(w)), SIGMA_FLOOR_M), 4),
                    sources=len(es), n_twr=sum(e.get("n_twr", 0) for e in es), n_owr=sum(e.get("n_owr", 0) for e in es))
        out.append(base)
    return out


# --------------------------------------------------------------------------- numpy

def _classical_mds(D, W):
    n = D.shape[0]
    Df = np.where(W > 0, D, np.inf)
    np.fill_diagonal(Df, 0.0)
    for k in range(n):                       # pares em falta: caminho mais curto
        Df = np.minimum(Df, Df[:, [k]] + Df[[k], :])
    Df[~np.isfinite(Df)] = np.nanmax(np.where(np.isfinite(Df), Df, np.nan))
    J = np.eye(n) - np.ones((n, n)) / n
    B = -0.5 * J @ (Df ** 2) @ J
    w, V = np.linalg.eigh(B)
    idx = np.argsort(w)[::-1]
    return V[:, idx[:3]] * np.sqrt(np.maximum(w[idx[:3]], 0.0))


def smacof(D, W, X0, iters=SMACOF_ITERS):
    n = D.shape[0]
    Vm = -W.copy()
    np.fill_diagonal(Vm, W.sum(1))
    Vp = np.linalg.pinv(Vm)
    X = X0.copy()
    for _ in range(iters):
        Dx = np.sqrt(((X[:, None, :] - X[None, :, :]) ** 2).sum(-1)) + 1e-12
        Bm = -W * D / Dx
        np.fill_diagonal(Bm, 0.0)
        np.fill_diagonal(Bm, -Bm.sum(1))
        Xn = Vp @ Bm @ X
        if np.abs(Xn - X).max() < 1e-6:
            X = Xn
            break
        X = Xn
    return X


def procrustes(A, B, allow_reflection=True):
    """Rotacao R e translacao t que minimizam |A R + t - B| (sem escala)."""
    ca, cb = A.mean(0), B.mean(0)
    H = (A - ca).T @ (B - cb)
    U, S, Vt = np.linalg.svd(H)
    R = U @ Vt
    if not allow_reflection and np.linalg.det(R) < 0:
        U[:, -1] *= -1
        R = U @ Vt
    return R, cb - ca @ R


def canonical_frame(X):
    """1.o no na origem, 2.o em +x, 3.o no plano xy (+y), 4.o com z >= 0."""
    X = X - X[0]
    ex = X[1] / (np.linalg.norm(X[1]) + 1e-12)
    v = X[2] - (X[2] @ ex) * ex
    ey = v / (np.linalg.norm(v) + 1e-12)
    ez = np.cross(ex, ey)
    X = X @ np.vstack([ex, ey, ez]).T
    if X.shape[0] > 3 and X[3, 2] < 0:
        X[:, 2] *= -1
    return X


class _NodeKF:
    """Kalman de velocidade constante, 3 eixos independentes."""

    def __init__(self, p, r2):
        self.x = np.concatenate([p, np.zeros(3)])
        self.P = np.diag([r2] * 3 + [0.25] * 3)

    def step(self, z, r2, dt):
        F = np.eye(6); F[:3, 3:] = np.eye(3) * dt
        q = Q_ACC ** 2
        Q1 = np.array([[dt ** 3 / 3, dt ** 2 / 2], [dt ** 2 / 2, dt]]) * q
        Q = np.zeros((6, 6))
        for i in range(3):
            Q[np.ix_([i, i + 3], [i, i + 3])] = Q1
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q
        H = np.hstack([np.eye(3), np.zeros((3, 3))])
        S = H @ self.P @ H.T + np.eye(3) * r2
        K = self.P @ H.T @ np.linalg.inv(S)
        self.x = self.x + K @ (z - H @ self.x)
        self.P = (np.eye(6) - K @ H) @ self.P


class RelPos3D:
    def __init__(self, messages_getter, peer_url=None):
        self._get_messages = messages_getter
        self.peer_url = peer_url
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.ids = []
        self.X = None            # ultima solucao SMACOF alinhada
        self.kf = {}
        self.last_t = None
        self.last_out = None
        self.trail = {}
        self.peer_status = None

    # -- arestas
    def local_edges(self):
        return edges_from_messages(self._get_messages())

    def _peer_edges(self, peer_url):
        if not peer_url:
            self.peer_status = "sem servidor par"
            return []
        try:
            with urlopen(peer_url.rstrip("/") + "/api/live/relpos3d/edges", timeout=1.5) as r:
                data = json.loads(r.read().decode("utf-8"))
            self.peer_status = "ok (%d arestas)" % len(data.get("edges", []))
            return data.get("edges", [])
        except Exception as e:
            self.peer_status = "erro: %s" % e
            return []

    # -- solucao
    def update(self, peer_url=None, min_interval=0.3):
        with self.lock:
            now = time.time()
            if self.last_out is not None and self.last_t is not None and now - self.last_t < min_interval:
                return self.last_out
            peer = peer_url if peer_url is not None else self.peer_url
            edges = merge_edges(self.local_edges(), self._peer_edges(peer))
            out = self._solve(edges, now)
            out["peer"] = {"url": peer, "status": self.peer_status}
            self.last_out = out
            return out

    def _solve(self, edges, now):
        ids = sorted({e["a"] for e in edges} | {e["b"] for e in edges})
        base = {"t": now, "edges": edges, "ids": ids}
        if np is None:
            return dict(base, ok=False, reason="numpy indisponivel")
        if len(ids) < 4:
            return dict(base, ok=False, reason="menos de 4 nos com arestas")
        n = len(ids); ix = {v: i for i, v in enumerate(ids)}
        D = np.zeros((n, n)); W = np.zeros((n, n))
        for e in edges:
            i, j = ix[e["a"]], ix[e["b"]]
            D[i, j] = D[j, i] = e["d_m"]
            W[i, j] = W[j, i] = 1.0 / (e["sigma_m"] ** 2)
        if (W > 0).sum(1).min() < 3:
            return dict(base, ok=False, reason="ha nos com menos de 3 arestas")
        W = W / W[W > 0].mean()
        # arranque quente: solucao anterior para os nos que ja existiam
        if self.X is not None and set(ids) == set(self.ids):
            X0 = self.X.copy()
        else:
            X0 = _classical_mds(D, W)
        X = smacof(D, W, X0)
        if self.X is None or set(ids) != set(self.ids):
            X = canonical_frame(X)
            self.kf = {}
            self.trail = {}
        else:
            R, t = procrustes(X, self.X, allow_reflection=True)
            X = X @ R + t
        self.ids, self.X = ids, X
        # qualidade
        Dx = np.sqrt(((X[:, None, :] - X[None, :, :]) ** 2).sum(-1))
        res = []
        for e in edges:
            i, j = ix[e["a"]], ix[e["b"]]
            res.append(float(Dx[i, j] - D[i, j]))
            e["res_m"] = round(res[-1], 4)
        wts = [1.0 / (e["sigma_m"] ** 2) for e in edges]
        stress = math.sqrt(sum(w * r * r for w, r in zip(wts, res)) / sum(wts))
        sv = np.linalg.svd(X - X.mean(0), compute_uv=False)
        # Kalman por no: ruido de medida a partir do residuo das suas arestas
        dt = 0.5 if self.last_t is None else max(0.05, min(5.0, now - self.last_t))
        self.last_t = now
        nodes = []
        for v, i in ix.items():
            my = [abs(e["res_m"]) for e in edges if v in (e["a"], e["b"])]
            r2 = max(SIGMA_FLOOR_M, (sum(x * x for x in my) / len(my)) ** 0.5) ** 2
            kf = self.kf.get(v)
            if kf is None:
                kf = self.kf[v] = _NodeKF(X[i], r2)
            else:
                kf.step(X[i], r2, dt)
            p = kf.x[:3]
            tr = self.trail.setdefault(v, [])
            tr.append([round(float(c), 4) for c in p])
            del tr[:-60]
            nodes.append({"id": v, "raw": [round(float(c), 4) for c in X[i]], "pos": [round(float(c), 4) for c in p],
                          "sigma": [round(float(math.sqrt(kf.P[k, k])), 4) for k in range(3)],
                          "vel": [round(float(c), 4) for c in kf.x[3:]], "trail": tr})
        all_pairs = [(a, b) for a in ids for b in ids if a < b]
        have = {(e["a"], e["b"]) for e in edges}
        return dict(base, ok=True, nodes=nodes, stress_m=round(stress, 4),
                    sv=[round(float(s), 4) for s in sv], planar=bool(sv[2] < 0.1 * sv[0]),
                    missing=["%d-%d" % p for p in all_pairs if p not in have])

    # -- validacao com as posicoes medidas a fita
    def validate(self, truth, use="pos"):
        """truth: {id: [x, y, z]} em metros. Devolve o erro por no apos o melhor
        alinhamento (rotacao, reflexao, translacao) e o erro de distancia por par."""
        if np is None:
            return {"ok": False, "reason": "numpy indisponivel"}
        out = self.last_out
        if not out or not out.get("ok"):
            return {"ok": False, "reason": "ainda nao ha solucao"}
        T = {int(k): np.array(v, dtype=float) for k, v in truth.items()}
        est = {n["id"]: np.array(n[use]) for n in out["nodes"]}
        common = sorted(set(T) & set(est))
        if len(common) < 3:
            return {"ok": False, "reason": "menos de 3 nos em comum com a verdade"}
        A = np.vstack([est[i] for i in common]); B = np.vstack([T[i] for i in common])
        R, t = procrustes(A, B, allow_reflection=True)
        Al = A @ R + t
        err = np.linalg.norm(Al - B, axis=1)
        per_node = [{"id": i, "est": [round(float(c), 4) for c in Al[k]], "truth": [round(float(c), 4) for c in B[k]],
                     "err_m": round(float(err[k]), 4)} for k, i in enumerate(common)]
        pairs = []
        for e in out["edges"]:
            if e["a"] in T and e["b"] in T:
                dt = float(np.linalg.norm(T[e["a"]] - T[e["b"]]))
                pairs.append({"pair": "%d-%d" % (e["a"], e["b"]), "truth_m": round(dt, 4), "meas_m": e["d_m"],
                              "err_m": round(e["d_m"] - dt, 4),
                              "twr_err_m": None if e.get("twr_m") is None else round(e["twr_m"] - dt, 4)})
        res = {"ok": True, "t": out["t"], "use": use, "n": len(common),
               "rmse_m": round(float(np.sqrt((err ** 2).mean())), 4), "max_m": round(float(err.max()), 4),
               "reflected": bool(np.linalg.det(R) < 0), "nodes": per_node, "pairs": pairs,
               "pair_rmse_m": round(math.sqrt(sum(p["err_m"] ** 2 for p in pairs) / len(pairs)), 4) if pairs else None,
               "stress_m": out["stress_m"], "sv": out["sv"]}
        return res
