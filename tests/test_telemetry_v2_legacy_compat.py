# -*- coding: utf-8 -*-
"""Compatibilidade com a telemetria legada durante a migração.

1. Capturas UART REAIS (.swraw, firmware atual, sem v2): o parser com suporte v2 tem de produzir
   exatamente os mesmos frames 7B/16B e as mesmas linhas ASCII que o parser de referência
   (commit 076f7e3), e nenhum frame v2.
   Diretório das capturas: variável SWARMLOC_CAPTURES_DIR, ou data/raw_captures do repositório.
   Sem capturas disponíveis, o teste é ignorado (skip) — nunca substituído por dados sintéticos.
2. Perfil 2 (SINTÉTICO): legado e v2 em paralelo no mesmo fluxo.
"""
import glob
import importlib.util
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from binary_protocol import BinaryStreamParser, encode_binary_tdoa_frame, encode_binary_mini_frame  # noqa: E402
from raw_capture import iter_records  # noqa: E402
from telemetry_v2 import encode_rx, encode_state  # noqa: E402

REF_COMMIT = "076f7e3"


def _load_reference_parser():
    try:
        src = subprocess.run(["git", "show", f"{REF_COMMIT}:python/binary_protocol.py"], cwd=ROOT,
                             capture_output=True, check=True).stdout
    except Exception:
        pytest.skip("parser de referência indisponível (git)")
    path = os.path.join(ROOT, "tests", "_ref_binary_protocol_076f7e3.py")
    with open(path, "wb") as fh:
        fh.write(src)
    spec = importlib.util.spec_from_file_location("ref_binary_protocol", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.remove(path)
    return mod.BinaryStreamParser


def _captures():
    d = os.environ.get("SWARMLOC_CAPTURES_DIR") or os.path.join(ROOT, "data", "raw_captures")
    return sorted(glob.glob(os.path.join(d, "*.swraw")))


def _norm(kind, item):
    if kind == "ascii":
        return ("ascii", item)
    if kind in ("binary", "mini"):
        return (kind, bytes(item.raw_bytes))
    return (kind, None)


@pytest.mark.parametrize("cap", _captures() or [None])
def test_real_capture_legacy_output_identical(cap):
    if cap is None:
        pytest.skip("sem capturas reais .swraw (definir SWARMLOC_CAPTURES_DIR)")
    Ref = _load_reference_parser()
    new_p, ref_p = {}, {}
    out_new, out_ref = [], []
    nbytes = 0
    for rec in iter_records(cap):
        port = rec["port"]
        new_p.setdefault(port, BinaryStreamParser())
        ref_p.setdefault(port, Ref())
        nbytes += len(rec["data"])
        out_new += [(port,) + _norm(k, x) for k, x in new_p[port].feed(rec["data"])]
        out_ref += [(port,) + _norm(k, x) for k, x in ref_p[port].feed(rec["data"])]
    v2 = [o for o in out_new if o[1] == "v2"]
    assert nbytes > 0
    # (a) Frames legados 7B/16B: idênticos byte a byte e pela mesma ordem.
    bin_new = [o for o in out_new if o[1] in ("binary", "mini")]
    bin_ref = [o for o in out_ref if o[1] in ("binary", "mini")]
    assert bin_new == bin_ref, f"{os.path.basename(cap)}: frames legados divergem"
    # (b) Linhas ASCII legítimas (só bytes < 0x80, como as do firmware, §12): todas preservadas.
    #     §12 passo 1 faz o texto terminar também em 0xA8; isso só altera a segmentação de
    #     sequências corrompidas que contêm 0xA8 (bytes ≥ 0x80), que já não eram texto do firmware.
    from collections import Counter
    asc_new = Counter(o for o in out_new if o[1] == "ascii")
    asc_ref_clean = Counter(o for o in out_ref if o[1] == "ascii" and all(ord(c) < 0x80 for c in o[2]))
    missing = asc_ref_clean - asc_new
    assert not missing, f"{os.path.basename(cap)}: linhas ASCII legítimas perdidas: {list(missing)[:3]}"
    # (c) Nenhum frame v2 aceite numa captura de firmware sem v2 (falsa aceitação observada = 0).
    assert v2 == []


def test_profile2_parallel_legacy_and_v2_synthetic():
    p = BinaryStreamParser()
    stream = b""
    for i in range(300):
        stream += encode_binary_tdoa_frame(i, 1.0 + i * 1e-3)
        stream += encode_rx(4, i, 1, 1000 + i)
        if i % 50 == 0:
            stream += b"[TL:1.0s|TG:1.0s] Slave 0x0004 RX ok\r\n" + encode_state(4, 10000 + i, n_slots=6)
        stream += encode_binary_mini_frame(4, i, 1.0, i, i)
    out = list(p.feed(stream))
    kinds = [k for k, _ in out]
    assert kinds.count("binary") == 300 and kinds.count("mini") == 300
    assert kinds.count("v2") == 300 + 6 and kinds.count("ascii") == 6
