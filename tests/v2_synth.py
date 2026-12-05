# -*- coding: utf-8 -*-
"""
Gerador de dados SINTÉTICOS controlados para os testes da telemetria v2.

Não é usado pela aplicação (nem pela Live): só pelos testes em tests/test_telemetry_v2_*.py.
Produz frames v2 (bytes reais, com CRC) com contadores coerentes com I1–I10, de modo a que
os testes exercitem o caminho completo parser → hub → balanço.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

from telemetry_v2 import (encode_rx, encode_state, encode_event, EV_BOOT, EV_TX_FAIL)  # noqa: E402

M32 = 1 << 32
SEC = 10 ** 9


class SynthNode:
    """Nó sintético: mantém uart_frames/frame_seq (§8) e contadores coerentes."""

    def __init__(self, node: int, n_slots: int = 6, boot_nonce: int = 0x1000):
        self.node = node
        self.n_slots = n_slots
        self.boot_nonce = boot_nonce
        self.uart_frames = 0
        self.event_seq = 0
        self.table = [{"emitter": (k + 1) if (k + 1) != node else 0, "seg": 0, "decoded_k": 0,
                       "valid_k": 0, "reported_k": 0, "last_seq_k": 0} for k in range(n_slots)]
        self.drop_full = 0

    def _fs(self) -> int:
        fs = self.uart_frames % 65536
        self.uart_frames += 1
        return fs

    def boot(self, tl: int = 0) -> bytes:
        self.uart_frames = 0
        self.event_seq = 0
        fs = self._fs()
        return encode_event(self.node, fs, EV_BOOT, event_seq=0, tl=tl,
                            args={"boot_nonce": self.boot_nonce, "proto_ver": 3,
                                  "n_slots": self.n_slots})

    def tx_fail(self, cause: int, seq: int, suppressed: int = 0, tl: int = 0) -> bytes:
        self.event_seq += 1
        fs = self._fs()
        return encode_event(self.node, fs, EV_TX_FAIL, event_seq=self.event_seq, cause=cause, tl=tl,
                            args={"beacon_seq": seq, "suppressed": suppressed})

    def drop_rx(self) -> None:
        """RX descartado no firmware por falta de espaço: consome frame_seq, não é publicado."""
        self._fs()
        self.drop_full += 1

    def rx(self, emitter: int, seq: int, tl: int = 0) -> bytes:
        fs = self._fs()
        return encode_rx(self.node, fs, emitter, seq, tl=tl)

    def state(self, *, S: int = 0, T: int = None, F: int = 0, L: int = 0, K: int = 0,
              late: int = 0, txerr: int = 0, tl: int = 10 ** 6, entries=None, extra=None) -> bytes:
        """S = beacon_seq_last, T = tx_started (por omissão = S), F = tx_no_txfrs, L = last_fail_seq,
        K = tx_inflight. entries: {emissor: {last_seq_k, decoded_k, reported_k, seg}}."""
        if T is None:
            T = S
        for em, e in (entries or {}).items():
            self.table[em - 1].update(e)
        for ent in self.table:
            ent["valid_k"] = ent["decoded_k"]          # sem rejeições: I5 com rej_* = 0
        dec = sum(e["decoded_k"] for e in self.table)
        rep = sum(e["reported_k"] for e in self.table)
        U = self.uart_frames
        vals = {
            "tl": tl, "boot_nonce": self.boot_nonce, "tx_inflight": K,
            "tx_attempt": (T + late + txerr) % M32, "tx_late": late, "tx_txerr": txerr,
            "tx_started": T % M32, "tx_done": (T - F - K) % M32, "tx_no_txfrs": F,
            "beacon_seq_last": S, "last_fail_seq": L,
            "rx_good": dec, "rx_beacons": dec, "rx_reported": rep,
            "rx_drop_full": self.drop_full, "rx_unreported_policy": dec - rep - self.drop_full,
            "uart_frames": U, "drop_status": 0, "drop_event": 0,
        }
        vals.update(extra or {})
        fs = self._fs()
        assert fs == U % 65536
        return encode_state(self.node, fs, n_slots=self.n_slots, values=vals, table=self.table)
