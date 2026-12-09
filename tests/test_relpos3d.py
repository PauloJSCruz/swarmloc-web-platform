import os
import random
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
import relpos3d  # noqa: E402

TRUTH = {1: [0.0, 0.0, 0.0], 2: [0.80, 0.0, 0.10], 3: [0.90, 0.70, 0.45],
         4: [0.10, 0.80, 0.25], 5: [0.45, 0.35, 0.80], 6: [0.30, 1.10, 0.05]}


def fake_messages(now, missing=(), twr_sd=0.03, owr_sd=0.20, owr_bias=None, seed=1):
    rnd = random.Random(seed)
    owr_bias = owr_bias or {}
    msgs = []
    ids = sorted(TRUTH)
    for a in ids:
        for b in ids:
            if a >= b or (a, b) in missing:
                continue
            d = float(np.linalg.norm(np.array(TRUTH[a]) - np.array(TRUTH[b])))
            for k in range(200):                      # 20 s de historia
                ep = now - 20.0 + k * 0.1
                msgs.append({"epoch": ep, "protocol": "Sync TWR", "node_id": "%04X" % a, "peer_id": "%04X" % b,
                             "dist_m": d + rnd.gauss(0, twr_sd), "is_valid": True})
                for _ in range(3):
                    msgs.append({"epoch": ep, "protocol": "TDoA", "node_id": "%04X" % b, "peer_id": "%04X" % a,
                                 "dist_m": d + owr_bias.get((a, b), 0.0) + rnd.gauss(0, owr_sd), "is_valid": True})
    msgs.sort(key=lambda m: m["epoch"])
    return msgs


def test_edges_learn_owr_bias():
    now = time.time()
    msgs = fake_messages(now, owr_bias={(1, 4): -0.35})
    e = {(x["a"], x["b"]): x for x in relpos3d.edges_from_messages(msgs, now)}
    assert abs(e[(1, 4)]["bias_owr_m"] + 0.35) < 0.05
    true14 = float(np.linalg.norm(np.array(TRUTH[1]) - np.array(TRUTH[4])))
    assert abs(e[(1, 4)]["d_m"] - true14) < 0.03


def test_solution_matches_truth_with_missing_pair():
    now = time.time()
    msgs = fake_messages(now, missing={(2, 4)})
    rp = relpos3d.RelPos3D(lambda: msgs)
    out = None
    for _ in range(5):
        out = rp.update(peer_url="", min_interval=0)
    assert out["ok"], out.get("reason")
    assert out["missing"] == ["2-4"]
    v = rp.validate({str(k): v for k, v in TRUTH.items()}, use="raw")
    assert v["ok"] and v["rmse_m"] < 0.03, v
    assert not out["planar"]


def test_frame_is_stable_between_updates():
    now = time.time()
    msgs = fake_messages(now)
    rp = relpos3d.RelPos3D(lambda: msgs)
    a = rp.update(peer_url="", min_interval=0)
    pa = np.array([n["raw"] for n in a["nodes"]])
    msgs2 = fake_messages(now, seed=7)
    rp._get_messages = lambda: msgs2
    b = rp.update(peer_url="", min_interval=0)
    pb = np.array([n["raw"] for n in b["nodes"]])
    assert np.abs(pa - pb).max() < 0.05          # sem rodar nem espelhar entre frames


def test_planar_layout_is_flagged():
    global TRUTH
    saved = dict(TRUTH)
    try:
        TRUTH = {k: [v[0], v[1], 0.0] for k, v in saved.items()}
        globals()["TRUTH"] = TRUTH
        now = time.time()
        msgs = fake_messages(now, twr_sd=0.005)
        out = relpos3d.RelPos3D(lambda: msgs).update(peer_url="", min_interval=0)
        assert out["planar"]
    finally:
        globals()["TRUTH"] = saved
