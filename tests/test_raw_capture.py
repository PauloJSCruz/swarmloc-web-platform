#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Testes da Captura Silenciosa da UART (python/raw_capture.py)
============================================================
Valida fidelidade byte-a-byte, resiliência a ficheiros truncados, timing de
replay, exportações CSV/JSONL e a integração mínima no servidor.
"""

import os
import sys
import time
import json
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
PYTHON_DIR = ROOT_DIR / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import raw_capture as rc  # noqa: E402


class TestRawCaptureRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="swraw_test_")

    def _make_capture(self, capture_only=True, note="t"):
        cap = rc.RawUartCapture()
        cap.start(self.tmp, ports=["COM4", "COM6"], baud=115200,
                  note=note, capture_only=capture_only, app_version="vtest")
        return cap

    def test_01_byte_exact_roundtrip(self):
        cap = self._make_capture()
        payloads = [
            ("COM6", b"\xaa\xbb\x01\x02\x03"),
            ("COM4", b"HELLO WORLD\r\n"),
            ("COM6", bytes(range(54))),       # frame de 54 B simulado
            ("COM4", b"\x00\xff" * 100),
        ]
        for port, data in payloads:
            cap.write(port, data, t_mono=time.perf_counter(), t_epoch=time.time())
            time.sleep(0.005)
        res = cap.stop()
        self.assertEqual(res["chunks"], len(payloads))
        fp = res["filepath"]

        recs = list(rc.iter_records(fp))
        self.assertEqual(len(recs), len(payloads))
        for (port, data), rec in zip(payloads, recs):
            self.assertEqual(rec["port"], port)
            self.assertEqual(rec["data"], data, "payload deve ser idêntico byte-a-byte")

    def test_02_header_preserves_metadata(self):
        cap = self._make_capture(capture_only=True, note="ensaio-rotacao")
        cap.write("COM4", b"x", t_mono=time.perf_counter(), t_epoch=time.time())
        res = cap.stop()
        with open(res["filepath"], "rb") as fh:
            header = rc.read_header(fh)
        self.assertEqual(header["format"], "swraw")
        self.assertEqual(header["baud"], 115200)
        self.assertTrue(header["capture_only"])
        self.assertEqual(header["note"], "ensaio-rotacao")
        self.assertIn("COM4", header["ports"])

    def test_03_monotonic_timestamps_nondecreasing(self):
        cap = self._make_capture()
        for i in range(10):
            cap.write("COM6", bytes([i]), t_mono=time.perf_counter(), t_epoch=time.time())
            time.sleep(0.003)
        fp = cap.stop()["filepath"]
        tms = [r["t_mono"] for r in rc.iter_records(fp)]
        self.assertEqual(tms, sorted(tms), "t_mono deve ser monotónico não-decrescente")
        self.assertGreaterEqual(tms[0], 0.0, "o relógio do ficheiro arranca em ~0")

    def test_04_faithful_replay_timing(self):
        cap = self._make_capture()
        # 3 chunks espaçados ~40 ms cada → duração alvo ~80 ms
        base = time.perf_counter()
        cap.write("COM6", b"a", t_mono=base, t_epoch=time.time())
        cap.write("COM6", b"b", t_mono=base + 0.04, t_epoch=time.time())
        cap.write("COM6", b"c", t_mono=base + 0.08, t_epoch=time.time())
        fp = cap.stop()["filepath"]

        got = []
        t0 = time.perf_counter()
        n = rc.replay(fp, lambda port, tm, te, data: got.append(data), speed=1.0)
        elapsed = time.perf_counter() - t0
        self.assertEqual(n, 3)
        self.assertEqual(got, [b"a", b"b", b"c"])
        # Deve respeitar ~80 ms (tolerância ampla para CI)
        self.assertGreater(elapsed, 0.05, "replay fiel deve respeitar os intervalos reais")
        self.assertLess(elapsed, 0.8)

    def test_05_instant_replay_no_sleep(self):
        cap = self._make_capture()
        base = time.perf_counter()
        for i in range(5):
            cap.write("COM6", bytes([i]), t_mono=base + i * 0.5, t_epoch=time.time())
        fp = cap.stop()["filepath"]
        t0 = time.perf_counter()
        n = rc.replay(fp, lambda *a: None, instant=True)
        self.assertEqual(n, 5)
        self.assertLess(time.perf_counter() - t0, 0.3, "modo instantâneo não deve dormir 2.5s")

    def test_06_truncated_file_is_resilient(self):
        cap = self._make_capture()
        for i in range(6):
            cap.write("COM6", b"\x11\x22\x33\x44", t_mono=time.perf_counter(), t_epoch=time.time())
        fp = cap.stop()["filepath"]
        # Trunca o ficheiro a meio de um registo
        full = open(fp, "rb").read()
        with open(fp, "wb") as fh:
            fh.write(full[: len(full) - 3])
        # Não deve rebentar; lê os registos íntegros até ao corte
        recs = list(rc.iter_records(fp))
        self.assertGreaterEqual(len(recs), 1)
        for r in recs:
            self.assertEqual(r["data"], b"\x11\x22\x33\x44")

    def test_07_export_csv_and_jsonl(self):
        cap = self._make_capture()
        cap.write("COM6", b"\xde\xad", t_mono=time.perf_counter(), t_epoch=time.time())
        cap.write("COM4", b"\xbe\xef", t_mono=time.perf_counter(), t_epoch=time.time())
        fp = cap.stop()["filepath"]

        csvp = rc.export_csv(fp)
        lines = [l for l in open(csvp, encoding="utf-8").read().splitlines() if l]
        self.assertEqual(lines[0], "idx,t_mono_s,t_epoch,iso_time,port,n_bytes,hex_payload")
        self.assertEqual(len(lines), 3)  # cabeçalho + 2
        self.assertIn("dead", lines[1])  # hex do payload

        jsp = rc.export_jsonl(fp)
        jlines = [json.loads(l) for l in open(jsp, encoding="utf-8").read().splitlines() if l]
        self.assertEqual(len(jlines), 2)
        self.assertEqual(jlines[0]["hex"], "dead")
        self.assertEqual(jlines[1]["port"], "COM4")

    def test_08_summarize_and_list(self):
        cap = self._make_capture(note="estudo")
        for _ in range(4):
            cap.write("COM6", b"\x01\x02\x03", t_mono=time.perf_counter(), t_epoch=time.time())
            time.sleep(0.002)
        fp = cap.stop()["filepath"]

        s = rc.summarize(fp)
        self.assertEqual(s["chunks"], 4)
        self.assertEqual(s["bytes"], 12)
        self.assertEqual(s["note"], "estudo")

        items = rc.list_captures(self.tmp)
        self.assertTrue(any(it["filename"] == os.path.basename(fp) for it in items))

    def test_09_ports_discovered_mid_capture(self):
        # Uma porta não declarada no início deve ser registada dinamicamente
        cap = rc.RawUartCapture()
        cap.start(self.tmp, ports=["COM4"], baud=115200, capture_only=True)
        cap.write("COM4", b"a", t_mono=time.perf_counter(), t_epoch=time.time())
        cap.write("COM9", b"b", t_mono=time.perf_counter(), t_epoch=time.time())  # nova
        fp = cap.stop()["filepath"]
        ports = [r["port"] for r in rc.iter_records(fp)]
        self.assertEqual(ports, ["COM4", "COM9"])


class TestRawCaptureEngineIntegration(unittest.TestCase):
    """Confirma que o motor expõe os controlos de captura e salta o parsing em modo cru."""

    def test_engine_exposes_capture_api(self):
        import data_analysis as da
        eng = da.LiveTelemetryEngine()
        self.assertTrue(hasattr(eng, "start_raw_capture"))
        self.assertTrue(hasattr(eng, "stop_raw_capture"))
        self.assertTrue(hasattr(eng, "get_raw_capture_status"))
        st = eng.get_raw_capture_status()
        self.assertIn("is_capturing", st)
        self.assertFalse(st["is_capturing"])
        # Sem portas ligadas, iniciar captura deve recusar com mensagem clara
        res = eng.start_raw_capture()
        self.assertEqual(res.get("status"), "error")

    def test_reader_worker_skips_parsing_in_capture_only(self):
        import data_analysis as da
        src = (PYTHON_DIR / "data_analysis.py").read_text(encoding="utf-8", errors="replace")
        # A captura crua é feita ANTES do parsing e salta-o quando capture_only
        self.assertIn("cap.write(port, chunk", src)
        self.assertIn("if cap.capture_only:", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
