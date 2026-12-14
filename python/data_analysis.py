#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
SwarmLoc UWB - Scientific Engineering Analysis & Metrology Platform
===============================================================================
Plataforma completa adaptada para funcionamento local e remoto via SSH/Web:
  - Catálogo experimental de ensaios com integridade e metadados metrológicos.
  - Análise aprofundada por ensaio (Resumo, Exploração Temporal, Estatística, Clock).
  - Tabela de dados crus com inspeção profunda bit-a-bit dos 54B e timestamps DW3000.
  - Área de Comparação Multi-Ensaio de primeira classe.
  - Anotações persistentes de laboratório e Ground-Truth nominal (trial_metadata.json).
  - Suporte total a Drag & Drop de ficheiros .bin e .csv no navegador.
  - Modo CLI (--cli) para relatórios rápidos e gráficos no terminal.

Compatível com Windows, Linux e macOS.
===============================================================================
"""

import sys
sys.dont_write_bytecode = True
import os

_CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
_PARENT_DIR = os.path.dirname(_CURRENT_DIR)
for _p in (_CURRENT_DIR, _PARENT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import time
import re
import csv
import json
import struct
import bisect
from collections import deque
import argparse
import datetime
import math
import socket
import threading
import queue
import http.server
import urllib.parse
import subprocess
try:
    from raw_session_loader import parse_raw_session_dir
except ImportError:
    from python.raw_session_loader import parse_raw_session_dir

try:
    from scientific_metrics import (
        DWT_TIME_UNITS,
        SPEED_OF_LIGHT,
        CANONICAL_ALGO_VERSION,
        PROVENANCE_CATALOG,
        normalize_node_id,
        normalize_link_direction,
        ts_diff_40bit_signed,
        calculate_tof_from_timestamps,
        classify_physical_measurement_model,
        filter_records_by_entity,
        compute_descriptive_stats,
        unwrap_sequence_numbers,
        compute_timing_and_rates,
        compute_linear_drift_regression,
    )
except ImportError:
    from SwarmLoc.python.scientific_metrics import (
        DWT_TIME_UNITS,
        SPEED_OF_LIGHT,
        CANONICAL_ALGO_VERSION,
        PROVENANCE_CATALOG,
        normalize_node_id,
        normalize_link_direction,
        ts_diff_40bit_signed,
        calculate_tof_from_timestamps,
        classify_physical_measurement_model,
        filter_records_by_entity,
        compute_descriptive_stats,
        unwrap_sequence_numbers,
        compute_timing_and_rates,
        compute_linear_drift_regression,
    )
import numpy as np

# Módulo de Protocolo e Conversão Binária 7B Independente
try:
    from binary_protocol import (
        BinaryStreamParser,
        BinaryTdoaFrame,
        decode_binary_tdoa_frame,
        encode_binary_tdoa_frame,
        SequenceUnwrapper,
        PhysicalTimestampReconstructor,
        SwarmTimelineReconstructor,
    )
except ImportError:
    from python.binary_protocol import (
        BinaryStreamParser,
        BinaryTdoaFrame,
        decode_binary_tdoa_frame,
        encode_binary_tdoa_frame,
        SequenceUnwrapper,
        PhysicalTimestampReconstructor,
        SwarmTimelineReconstructor,
    )

# Módulo de Captura Silenciosa da UART (gravação crua + reprodução fiel)
try:
    from raw_capture import RawUartCapture, list_captures as list_raw_captures, summarize as summarize_capture, CAPTURE_EXT
except ImportError:
    try:
        from python.raw_capture import RawUartCapture, list_captures as list_raw_captures, summarize as summarize_capture, CAPTURE_EXT
    except ImportError:
        RawUartCapture = None
        list_raw_captures = None
        summarize_capture = None
        CAPTURE_EXT = ".swraw"

# Importar validador de integridade e checksum FNV-1a
try:
    from download_raw import compute_fnv1a, verify_binary_dump
except ImportError:
    try:
        from python.download_raw import compute_fnv1a, verify_binary_dump
    except ImportError:
        def compute_fnv1a(data: bytes, init_val: int = 0x55AA55AA) -> int:
            chk = init_val & 0xFFFFFFFF
            for b in data:
                chk = ((chk ^ b) * 16777619) & 0xFFFFFFFF
            return chk
        verify_binary_dump = None

# Garantir UTF-8 na consola do Windows
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SWARMLOC_BIN_MAGIC = 0x53574C42  # 'SWLB'
SWARMLOC_BIN_END   = 0x454E4442  # 'ENDB'

HEADER_FORMAT = "<IHBBIII"  # 20 bytes
HEADER_SIZE   = struct.calcsize(HEADER_FORMAT)

RECORD_FORMAT = "<IIHHiHBBH5s5s5s5s5s5sh"  # uint16 round_duration_us
RECORD_SIZE   = struct.calcsize(RECORD_FORMAT)

# =============================================================================
# 1. IDENTIFICAÇÃO E PARSING DE DADOS BINÁRIOS (SWLB 54B) E TABULARES (CSV)
# =============================================================================

def extract_trial_info(filename: str) -> tuple:
    """Extrai o identificador único e o carimbo legível do ensaio a partir do nome do ficheiro."""
    m = re.search(r'(\d{8}_\d{6})', filename)
    if m:
        ts_str = m.group(1)
        try:
            dt = datetime.datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
            fmt = dt.strftime("%Y-%m-%d %H:%M:%S")
            return ts_str, fmt
        except Exception:
            return ts_str, ts_str
    # Fallback para ficheiros sem timestamp padrão
    base = os.path.splitext(os.path.basename(filename))[0]
    return base, base

def ts_bytes_to_uint64(raw_bytes: bytes) -> int:
    """Converte 5 bytes Little-Endian num inteiro sem sinal de 40 bits."""
    if len(raw_bytes) < 5:
        return 0
    return int.from_bytes(raw_bytes[:5], byteorder="little", signed=False)

def _ts_diff_40bit_signed(t_later: int, t_earlier: int) -> int:
    return ts_diff_40bit_signed(t_later, t_earlier)

def calculate_tof_meters(t1: int, t2: int, t3: int, t4: int, t5: int = 0, t6: int = 0) -> tuple:
    """Calcula a distância ToF direta a partir dos timestamps de 40 bits (DS-TWR e SS-TWR)
    usando a função canónica partilhada."""
    res = calculate_tof_from_timestamps(t1, t2, t3, t4, t5, t6)
    return res["raw_tof_ds_m"], res["raw_tof_ss_m"]


def normalize_sequence_records(records: list) -> list:
    """Normaliza a entidade da sequência para ser a mesma escala unificada de ciclos
    do algoritmo independentemente do protocolo (TWR vs TDoA), preservando seq_raw."""
    if not records:
        return records

    has_huge_jump = False
    seq_vals = [r.get("seq") for r in records if r.get("seq") is not None]
    if seq_vals and (max(seq_vals) - min(seq_vals) > 10000 or min(seq_vals) == 0):
        has_huge_jump = True

    if has_huge_jump:
        current_cycle = 1
        last_raw_by_proto = {}
        for idx, r in enumerate(records):
            if "seq_raw" not in r:
                r["seq_raw"] = r.get("seq")
            raw_s = r.get("seq_raw")
            proto = (r.get("packet_type") or r.get("protocol") or "TWR").upper()
            prev_raw = last_raw_by_proto.get(proto)

            if raw_s is not None and prev_raw is not None:
                delta = int(raw_s) - int(prev_raw)
                if 0 < delta < 10000:
                    current_cycle += delta
                elif delta != 0:
                    current_cycle += 1
            else:
                if idx > 0:
                    current_cycle += 1

            if raw_s is not None:
                last_raw_by_proto[proto] = int(raw_s)
            r["seq"] = current_cycle
            r["algo_cycle"] = current_cycle
    else:
        for r in records:
            if "seq_raw" not in r:
                r["seq_raw"] = r.get("seq")
            r["algo_cycle"] = r.get("seq")

    return records

# Catálogo estrito de nós do enxame SwarmLoc (0x0001..0x0006) e broadcast (0xFFFF)
VALID_SWARM_NODE_IDS = {0x0001, 0x0002, 0x0003, 0x0004, 0x0005, 0x0006}
VALID_SWARM_DST_IDS = VALID_SWARM_NODE_IDS | {0xFFFF}
VALID_SWARM_NODE_STRS = {f"0x{nid:04X}" for nid in VALID_SWARM_NODE_IDS}
VALID_SWARM_DST_STRS = {f"0x{nid:04X}" for nid in VALID_SWARM_DST_IDS}


def is_valid_54b_record_at(buf: bytes, off: int, check_frame_integrity: bool = True) -> bool:
    """Valida se os 54 bytes em `buf[off:off+54]` formam um registo SWLB estruturalmente íntegro.
    Rejeita imediata e estritamente qualquer `src_addr` fora de {0x0001..0x0006} ou `dst_addr`
    fora de {0x0001..0x0006, 0xFFFF}, bem como frames desalinhadas durante perdas de bytes UART.
    """
    if off < 0 or off + RECORD_SIZE > len(buf):
        return False
    try:
        (seq, timestamp_ms, src_addr, dst_addr, distance_mm,
         dur_us, r_role, status, err_code,
         t1_b, t2_b, t3_b, t4_b, t5_b, t6_b, drift_x100) = struct.unpack_from(RECORD_FORMAT, buf, off)
    except struct.error:
        return False

    # 1. Validação estrita do catálogo de nós do enxame
    if src_addr not in VALID_SWARM_NODE_IDS:
        return False
    if dst_addr not in VALID_SWARM_DST_IDS:
        return False
    if r_role not in (0, 1, 2):
        return False
    if status not in (0, 1, 2, 3, 4, 5):
        return False
    if err_code > 255:
        return False

    if check_frame_integrity:
        # 2. Validação de invariantes físicos de frame (deteção de desync / bytes perdidos na UART)
        if seq == 0 or seq > 50_000_000:
            return False
        if timestamp_ms > 172_800_000:  # máx 48h em ms
            return False
        if distance_mm < -100_000 or distance_mm > 500_000:
            return False
        if abs(drift_x100) > 5_000:  # |drift| <= 50.00 ppm
            return False
        # Num registo TDoA/OWR real do firmware (dst == 0xFFFF ou 0 < dur_us <= 5), t3..t6 são preenchidos
        # a zeros (ou iguais a t1 em mocks sintéticos de teste). Se houver perda de bytes UART a meio
        # do registo, os bytes do registo seguinte invadem t5/t6 de forma assimétrica (t3 == 0 mas t6 != 0).
        is_tdoa = (dst_addr == 0xFFFF) or (0 < dur_us <= 5)
        if is_tdoa:
            z5 = b"\x00\x00\x00\x00\x00"
            all_zero = (t3_b == z5 and t4_b == z5 and t5_b == z5 and t6_b == z5)
            all_same_mock = (t3_b == t1_b and t4_b == t1_b and t5_b == t1_b and t6_b == t1_b)
            if not (all_zero or all_same_mock):
                return False

    return True


def parse_binary_data(data: bytes, filename: str = "dados.bin") -> tuple:
    """Desempacota bytes binários no formato SWLB de 54B por registo com deteção de desync e
    ressincronização byte-a-byte quando ocorrem perdas de bytes na captura UART."""
    if len(data) < HEADER_SIZE:
        return [], {}

    magic, node_id, role, rec_size, count, dur_ms, chk = struct.unpack_from(HEADER_FORMAT, data, 0)
    if magic != SWARMLOC_BIN_MAGIC or rec_size != RECORD_SIZE:
        return [], {}

    trial_key, trial_time_str = extract_trial_info(filename)
    role_str = "Master" if role == 1 else "Slave"

    # Validação de integridade FNV-1a e marcador de rodapé ENDB na posição nominal
    expected_payload_bytes = count * rec_size
    expected_with_footer = HEADER_SIZE + expected_payload_bytes + 4
    chk_valid = None
    endb_valid = None
    computed_chk = None

    if len(data) >= HEADER_SIZE + expected_payload_bytes:
        payload = data[HEADER_SIZE : HEADER_SIZE + expected_payload_bytes]
        computed_chk = compute_fnv1a(payload)
        chk_valid = (computed_chk == chk)

        if len(data) >= expected_with_footer:
            end_marker, = struct.unpack_from('<I', data, HEADER_SIZE + expected_payload_bytes)
            endb_valid = (end_marker == SWARMLOC_BIN_END)
        else:
            endb_valid = False

    # Determinar o limite real do payload binário:
    # Se o ENDB não estiver na posição nominal (ex.: perda de bytes UART encurtou o stream e entrou
    # texto ASCII da consola após o ENDB real), localizar o marcador ENDB real no buffer.
    endb_bytes = struct.pack('<I', SWARMLOC_BIN_END)
    actual_endb_offset = None
    if endb_valid:
        actual_endb_offset = HEADER_SIZE + expected_payload_bytes
        payload_limit = actual_endb_offset
    else:
        found_endb = data.find(endb_bytes, HEADER_SIZE)
        if found_endb != -1:
            actual_endb_offset = found_endb
            payload_limit = found_endb
        else:
            payload_limit = min(len(data), HEADER_SIZE + expected_payload_bytes)

    # Ativar verificação estrita de invariantes de frame se o dump falhar FNV-1a ou ENDB nominal
    strict_frame_check = not (chk_valid is True and endb_valid is True)

    records = []
    offset = HEADER_SIZE
    desync_events = 0
    discarded_bytes = 0
    resync_details = []

    while offset + RECORD_SIZE <= payload_limit and len(records) < count:
        if not is_valid_54b_record_at(data, offset, check_frame_integrity=strict_frame_check):
            desync_events += 1
            desync_start = offset
            resynced = False
            # Procurar byte-a-byte o próximo alinhamento válido de 54B
            search_off = offset + 1
            while search_off + RECORD_SIZE <= payload_limit:
                if is_valid_54b_record_at(data, search_off, check_frame_integrity=True):
                    # Confirmar alinhamento verificando que o registo seguinte também é válido
                    # ou que chegámos exatamente ao marcador ENDB (payload_limit)
                    next_off = search_off + RECORD_SIZE
                    if next_off == payload_limit or (
                        next_off + RECORD_SIZE <= payload_limit
                        and is_valid_54b_record_at(data, next_off, check_frame_integrity=True)
                    ):
                        skipped = search_off - desync_start
                        discarded_bytes += skipped
                        resync_details.append({
                            "desync_offset": desync_start,
                            "resync_offset": search_off,
                            "discarded_bytes": skipped,
                            "after_valid_records": len(records),
                        })
                        offset = search_off
                        resynced = True
                        break
                search_off += 1

            if not resynced:
                # Sem ressincronização possível até ao fim do payload: descartar cauda corrompida
                tail_skipped = payload_limit - desync_start
                discarded_bytes += max(0, tail_skipped)
                resync_details.append({
                    "desync_offset": desync_start,
                    "resync_offset": None,
                    "discarded_bytes": max(0, tail_skipped),
                    "after_valid_records": len(records),
                })
                break

        unpacked = struct.unpack_from(RECORD_FORMAT, data, offset)
        offset += RECORD_SIZE

        (seq, timestamp_ms, src_addr, dst_addr, distance_mm,
         dur_us, r_role, status, err_code,
         t1_b, t2_b, t3_b, t4_b, t5_b, t6_b, drift_x100) = unpacked

        t1 = ts_bytes_to_uint64(t1_b)
        t2 = ts_bytes_to_uint64(t2_b)
        t3 = ts_bytes_to_uint64(t3_b)
        t4 = ts_bytes_to_uint64(t4_b)
        t5 = ts_bytes_to_uint64(t5_b)
        t6 = ts_bytes_to_uint64(t6_b)

        dist_m = round(distance_mm / 1000.0, 3) if distance_mm >= 0 else None
        drift_ppm = round(drift_x100 / 100.0, 2)
        raw_ds_m, raw_ss_m = calculate_tof_meters(t1, t2, t3, t4, t5, t6)

        # Classificação correta de protocolo:
        # Beacons TDoA/OWR são transmitidos para broadcast (0xFFFF) ou registados pelo recetor com dur_us entre 1 e 5 µs.
        # Rondas direcionadas a um escravo específico (dst_addr != 0xFFFF) são DS-TWR (mesmo quando falham com dur_us == 0).
        if dst_addr == 0xFFFF or (0 < dur_us <= 5):
            pkt_type = "TDOA"
        else:
            pkt_type = "TWR"
        ranging_method = "OWR_SYNC_TOF" if pkt_type == "TDOA" else ("SS_TWR_CFO" if r_role == 1 else "DS_TWR_FILTERED")
        rec_status = "OK" if status == 1 else "FAIL"
        inv_reason = None if status == 1 else f"firmware_status_{status}_err_{err_code}"
        if dist_m is not None and (dist_m < -20.0 or dist_m > 100.0):
            rec_status = "ERR_BOUNDS"
            inv_reason = "out_of_physical_bounds"
            dist_m = None
        if abs(drift_ppm) > 50.0:
            drift_ppm = None
            if inv_reason is None:
                inv_reason = "out_of_bounds_clock_drift"

        rec = {
            "seq": seq,
            "timestamp_ms": timestamp_ms,
            "src_addr": f"0x{src_addr:04X}",
            "dst_addr": f"0x{dst_addr:04X}",
            "role": "Master" if r_role == 1 else "Slave",
            "status": rec_status,
            "invalidation_reason": inv_reason,
            "error_code": err_code,
            "distance_m": dist_m,
            "distance_mm": distance_mm,
            "round_duration_us": dur_us,
            "packet_type": pkt_type,
            "ranging_method": ranging_method,
            "clock_drift_ppm": drift_ppm,
            "t1": f"0x{t1:010X}",
            "t2": f"0x{t2:010X}",
            "t3": f"0x{t3:010X}",
            "t4": f"0x{t4:010X}",
            "t5": f"0x{t5:010X}",
            "t6": f"0x{t6:010X}",
            "raw_tof_ds_m": raw_ds_m,
            "raw_tof_ss_m": raw_ss_m,
            "t_global_us": int(round(t2 * (1.0 / (499.2e6 * 128.0)) * 1e6)) if (pkt_type == "TDOA" and t2 > 0) else (int(round(t1 * (1.0 / (499.2e6 * 128.0)) * 1e6)) if t1 > 0 else None),
            "rssi_dbm": None,
            "fp_rssi_dbm": None,
            "provenance": "module_flash_54b",
            "clock_domain": "hardware_dw3000",
            "source_file": filename,
            "trial_id": trial_key,
            "trial_time": trial_time_str,
            "subslot": (src_addr & 0x07) if pkt_type == "TDOA" else 0,
            "slot_idx": (src_addr & 0x07) if pkt_type == "TDOA" else 0
        }
        records.append(rec)

    if desync_events > 0:
        print(
            f"[AVISO] Desync binário detetado em {filename}: {desync_events} evento(s), "
            f"{discarded_bytes} bytes corrompidos descartados, {len(records)}/{count} registos íntegros recuperados."
        )

    meta = {
        "filename": filename,
        "node_id": f"{node_id:04X}",
        "role": role_str,
        "record_count": len(records),
        "header_record_count": count,
        "duration_ms": dur_ms,
        "checksum": f"0x{chk:08X}",
        "computed_checksum": f"0x{computed_chk:08X}" if computed_chk is not None else None,
        "checksum_valid": chk_valid,
        "end_marker_valid": endb_valid,
        "actual_endb_offset": actual_endb_offset,
        "desync_events": desync_events,
        "discarded_bytes": discarded_bytes,
        "resync_details": resync_details,
        "trial_id": trial_key,
        "trial_time": trial_time_str
    }
    records = normalize_sequence_records(records)
    meta['record_count'] = len(records)
    return records, meta

def parse_binary_file(filepath: str) -> tuple:
    """Lê um ficheiro .bin do disco e grava automaticamente a versão .csv equivalente (apenas registos íntegros)."""
    if not os.path.exists(filepath):
        return [], {}
    with open(filepath, "rb") as f:
        data = f.read()

    fn = os.path.basename(filepath)
    records, meta = parse_binary_data(data, fn)
    meta["filepath"] = filepath

    base_no_ext, _ = os.path.splitext(filepath)
    csv_out = f"{base_no_ext}.csv"
    if records:
        needs_write = not os.path.exists(csv_out)
        if not needs_write and meta.get("desync_events", 0) > 0:
            # Verificar se o CSV existente no disco foi gerado antes da proteção de desync
            try:
                with open(csv_out, "r", encoding="utf-8", errors="replace") as cf:
                    head_lines = [cf.readline() for _ in range(12)]
                declared_csv_recs = None
                for hl in head_lines:
                    if hl.startswith("# Records:"):
                        declared_csv_recs = int(hl.split(":", 1)[1].strip())
                        break
                if declared_csv_recs != len(records):
                    needs_write = True
            except Exception:
                needs_write = True
        if needs_write:
            save_records_to_csv(records, meta, csv_out)

    return records, meta

def parse_csv_file(filepath: str) -> tuple:
    """Lê um ficheiro CSV convertido e extrai os registos numéricos."""
    if not os.path.exists(filepath):
        return [], {}

    fn = os.path.basename(filepath)
    trial_key, trial_time_str = extract_trial_info(fn)

    metadata = {
        "filepath": filepath,
        "filename": fn,
        "node_id": "Desconhecido",
        "role": "Node",
        "duration_ms": 0,
        "trial_id": trial_key,
        "trial_time": trial_time_str
    }
    records = []

    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f)
        header = None
        for row in reader:
            if not row:
                continue
            if row[0].startswith("#"):
                comment = ",".join(row).lstrip("#").strip()
                if ":" in comment:
                    k, v = comment.split(":", 1)
                    metadata[k.strip().lower().replace(" ", "_")] = v.strip()
                continue

            if header is None:
                header = [col.strip() for col in row]
                continue

            row_dict = {}
            for i, val in enumerate(row):
                if i < len(header):
                    row_dict[header[i]] = val.strip()

            try:
                row_dict["seq"] = int(row_dict.get("seq", 0))
                row_dict["timestamp_ms"] = int(row_dict.get("timestamp_ms", 0))
                dist_str = row_dict.get("distance_m", "")
                row_dict["distance_m"] = float(dist_str) if dist_str and dist_str != "None" else None
                drift_str = row_dict.get("clock_drift_ppm", "0")
                row_dict["clock_drift_ppm"] = float(drift_str) if drift_str and drift_str != "None" else 0.0
                dur_str = row_dict.get("round_duration_us", "0")
                try:
                    row_dict["round_duration_us"] = int(dur_str)
                except ValueError:
                    row_dict["round_duration_us"] = 0
                # Validar catálogo de endereços src_addr e dst_addr para impedir poluição por linhas desalinhadas
                raw_src = str(row_dict.get("src_addr", "")).strip().upper()
                raw_dst = str(row_dict.get("dst_addr", "")).strip().upper()
                if raw_src and not raw_src.startswith("0X"):
                    raw_src = "0X" + raw_src.zfill(4)
                if raw_dst and not raw_dst.startswith("0X"):
                    raw_dst = "0X" + raw_dst.zfill(4)
                try:
                    src_int = int(raw_src, 16)
                    dst_int = int(raw_dst, 16)
                except ValueError:
                    continue
                if src_int not in VALID_SWARM_NODE_IDS or dst_int not in VALID_SWARM_DST_IDS:
                    continue
                row_dict["src_addr"] = f"0x{src_int:04X}"
                row_dict["dst_addr"] = f"0x{dst_int:04X}"

                row_dict["packet_type"] = "TDOA" if (row_dict["dst_addr"] == "0xFFFF" or row_dict["round_duration_us"] <= 5) else "TWR"
                row_dict["source_file"] = fn
                row_dict["trial_id"] = trial_key
                row_dict["trial_time"] = trial_time_str

                # Classificação explícita do método de medição física
                src_clean = str(row_dict.get("src_addr", "")).upper().replace("0X", "").zfill(4)
                if row_dict["packet_type"] == "TDOA":
                    row_dict["ranging_method"] = "OWR_SYNC_TOF"
                elif src_clean == "0001":
                    row_dict["ranging_method"] = "SS_TWR_CFO"
                else:
                    row_dict["ranging_method"] = "DS_TWR_FILTERED"

                # Validação de limites físicos plausíveis UWB [0.0, 100.0] m e deriva [-50.0, 50.0] ppm
                if row_dict["distance_m"] is not None and (row_dict["distance_m"] < 0.0 or row_dict["distance_m"] > 100.0):
                    row_dict["status"] = "ERR_BOUNDS"
                    row_dict["invalidation_reason"] = "out_of_physical_bounds"
                    row_dict["distance_m"] = None
                if row_dict.get("clock_drift_ppm") is not None and abs(row_dict["clock_drift_ppm"]) > 50.0:
                    row_dict["clock_drift_ppm"] = None
                    row_dict["invalidation_reason"] = row_dict.get("invalidation_reason") or "out_of_bounds_clock_drift"

                if "raw_tof_ds_m" in row_dict and row_dict["raw_tof_ds_m"]:
                    try:
                        row_dict["raw_tof_ds_m"] = float(row_dict["raw_tof_ds_m"])
                    except ValueError:
                        row_dict["raw_tof_ds_m"] = None
                else:
                    row_dict["raw_tof_ds_m"] = None

                if "raw_tof_ss_m" in row_dict and row_dict["raw_tof_ss_m"]:
                    try:
                        row_dict["raw_tof_ss_m"] = float(row_dict["raw_tof_ss_m"])
                    except ValueError:
                        row_dict["raw_tof_ss_m"] = None
                else:
                    row_dict["raw_tof_ss_m"] = None

                # Se t1..t6 estiverem presentes no CSV, reconstrói distância instantânea (não filtrada) DS-TWR e SS-TWR (40 bits)
                if row_dict["packet_type"] == "TWR" and row_dict["raw_tof_ds_m"] is None and "t1" in row_dict:
                    try:
                        t1 = int(str(row_dict.get("t1") or "0"), 0)
                        t2 = int(str(row_dict.get("t2") or "0"), 0)
                        t3 = int(str(row_dict.get("t3") or "0"), 0)
                        t4 = int(str(row_dict.get("t4") or "0"), 0)
                        t5 = int(str(row_dict.get("t5") or "0"), 0)
                        t6 = int(str(row_dict.get("t6") or "0"), 0)
                        tof_res = calculate_tof_from_timestamps(t1, t2, t3, t4, t5, t6)
                        if tof_res["raw_tof_ss_m"] is not None:
                            row_dict["raw_tof_ss_m"] = tof_res["raw_tof_ss_m"]
                        if tof_res["raw_tof_ds_m"] is not None:
                            row_dict["raw_tof_ds_m"] = tof_res["raw_tof_ds_m"]
                    except (ValueError, TypeError):
                        pass

                row_dict.setdefault("t_global_us", None)
                row_dict.setdefault("rssi_dbm", None)
                row_dict.setdefault("fp_rssi_dbm", None)
                row_dict.setdefault("provenance", "module_csv_converted")
                if "subslot" in row_dict and row_dict["subslot"] is not None and str(row_dict["subslot"]).strip() != "":
                    try:
                        row_dict["subslot"] = int(row_dict["subslot"])
                    except ValueError:
                        row_dict["subslot"] = 0
                else:
                    try:
                        s_addr = int(str(row_dict.get("src_addr", "0")), 16)
                        row_dict["subslot"] = (s_addr & 0x07) if row_dict.get("packet_type") == "TDOA" else 0
                    except Exception:
                        row_dict["subslot"] = 0
                row_dict["slot_idx"] = row_dict["subslot"]
                records.append(row_dict)
            except ValueError:
                continue

    metadata["record_count"] = len(records)
    if records and "src_addr" in records[0]:
        metadata["node_id"] = records[0]["src_addr"].replace("0x", "")
    if records and "role" in records[0]:
        metadata["role"] = records[0]["role"]

    records = normalize_sequence_records(records)
    metadata['record_count'] = len(records)
    return records, metadata

def save_records_to_csv(records: list, meta: dict, output_csv: str):
    """Guarda apenas registos válidos em ficheiro CSV padronizado, garantindo coerência de # Records."""
    try:
        clean_records = [
            r for r in (records or [])
            if str(r.get("src_addr", "")).upper() in {s.upper() for s in VALID_SWARM_NODE_STRS}
            and str(r.get("dst_addr", "")).upper() in {s.upper() for s in VALID_SWARM_DST_STRS}
        ]
        os.makedirs(os.path.dirname(os.path.abspath(output_csv)), exist_ok=True)
        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            f.write("# SWARMLOC UWB CONVERTED DATASET\n")
            f.write(f"# Node_ID: {meta.get('node_id', '0000')}\n")
            f.write(f"# Role: {meta.get('role', 'Node')}\n")
            f.write(f"# Records: {len(clean_records)}\n")
            if meta.get("header_record_count") is not None and meta.get("header_record_count") != len(clean_records):
                f.write(f"# Header_Declared_Records: {meta.get('header_record_count')}\n")
            if meta.get("desync_events"):
                f.write(f"# Desync_Events: {meta.get('desync_events')}\n")
                f.write(f"# Discarded_Bytes: {meta.get('discarded_bytes', 0)}\n")
            f.write(f"# Duration_ms: {meta.get('duration_ms', 0)}\n")
            f.write(f"# Checksum: {meta.get('checksum', '0x0')}\n")
            f.write(f"# Trial_ID: {meta.get('trial_id', '')}\n")
            if clean_records:
                keys = [k for k in clean_records[0].keys() if k not in ["source_file", "trial_id", "trial_time"]]
                writer = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(clean_records)
    except Exception as e:
        print(f"[ERRO] Falha ao gravar CSV {output_csv}: {e}")

def parse_jsonl_file(filepath: str) -> tuple:
    """Carrega ficheiro de sessao de telemetria gravada em tempo real (.jsonl)."""
    records = []
    filename = os.path.basename(filepath)
    m = re.search(r'(\d{8}_\d{6})', filename)
    trial_id = f"stream_{m.group(1)}" if m else os.path.splitext(filename)[0]
    trial_time = trial_id
    if m:
        try:
            dt = datetime.datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
            trial_time = dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass

    metadata = {
        "trial_id": trial_id,
        "trial_time": trial_time,
        "filename": filename,
        "filepath": filepath,
        "node_id": "0001",
        "role": "Live Stream",
        "format": "JSONL",
        "record_count": 0
    }

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    r["source_file"] = filename
                    r["trial_id"] = trial_id
                    r["trial_time"] = trial_time
                    if "round_duration_us" not in r:
                        r["round_duration_us"] = 1 if (r.get("protocol") or "").upper() == "TDOA" else 1000
                    
                    # Normalizar enderecos TDoA (corrigir caso historico onde src == dst)
                    if (r.get("protocol") or "").upper() == "TDOA":
                        parsed_dict = r.get("parsed") or {}
                        p_src = parsed_dict.get("src") or "0001"
                        p_dst = parsed_dict.get("dst") or r.get("node_id") or "0002"
                        if r.get("src_addr") == r.get("dst_addr") or (r.get("src_addr") != "0x0001" and "[TDOA:RX" in r.get("text", "")):
                            r["src_addr"] = f"0x{str(p_src).upper().zfill(4)}"
                            r["dst_addr"] = f"0x{str(p_dst).upper().zfill(4)}"
                            r["peer_id"] = str(p_src).upper().zfill(4)
                        else:
                            r["src_addr"] = str(r.get("src_addr") or "0x0001")
                            r["dst_addr"] = str(r.get("dst_addr") or "0x0002")
                    else:
                        r["src_addr"] = str(r.get("src_addr") or "0x0001")
                        r["dst_addr"] = str(r.get("dst_addr") or "0x0002")
                    if "subslot" not in r:
                        p_sub = (r.get("parsed") or {}).get("subslot")
                        if p_sub is not None:
                            r["subslot"] = p_sub
                        else:
                            try:
                                s_addr = int(str(r.get("src_addr", "0")), 16)
                                r["subslot"] = (s_addr & 0x07) if (r.get("protocol") or "").upper() == "TDOA" else 0
                            except Exception:
                                r["subslot"] = 0
                    r["slot_idx"] = r.get("slot_idx", r["subslot"])
                    records.append(r)
                except Exception:
                    continue
    except Exception as e:
        print(f"[ERRO] Falha ao ler {filepath}: {e}")

    metadata["record_count"] = len(records)
    records = normalize_sequence_records(records)
    return records, metadata

def load_file(path: str) -> tuple:
    """Deteta e carrega ficheiro .bin ou .csv."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".bin":
        return parse_binary_file(path)
    elif ext == ".csv":
        return parse_csv_file(path)
    elif ext == ".jsonl":
        return parse_jsonl_file(path)
    return [], {}

# =============================================================================
# 2. MOTOR DE ESTATÍSTICAS E ANÁLISE DE CORRELAÇÕES
# =============================================================================

def compute_group_metrics(records: list, ref_distances: dict = None, default_ref_m: float = None) -> list:
    """Calcula estatísticas avançadas agrupadas estritamente por link e protocolo (TWR vs TDoA).
    Utiliza o motor canónico de métricas científicas (scientific_metrics.py)."""
    ref_distances = ref_distances or {}
    groups = {}
    for r in records:
        proto = "TWR" if (r.get("packet_type") == "TWR" or float(r.get("round_duration_us", 0) or 0) > 5) else "TDoA"
        r["protocol"] = proto
        src = str(r.get("src_addr") or "Origem")
        dst = str(r.get("dst_addr") or "Destino")
        fn = str(r.get("source_file") or "")
        key = (src, dst, proto, fn)
        if key not in groups:
            groups[key] = []
        groups[key].append(r)

    results = []
    for (src, dst, proto, fn), recs in sorted(groups.items()):
        n_total = len(recs)
        valid_dists = [r["distance_m"] for r in recs if r.get("status") == "OK" and r["distance_m"] is not None]
        n_ok = len(valid_dists)
        n_invalid = max(0, n_total - n_ok)
        success_rate = (n_ok / n_total * 100.0) if n_total > 0 else 0.0

        base_label = f"{src} -> {dst}"
        link_label = f"{src} -> {dst} [{proto}]"
        ref_val = ref_distances.get(link_label) or ref_distances.get(base_label) or default_ref_m

        drifts = [r["clock_drift_ppm"] for r in recs if r.get("status") == "OK" and r.get("clock_drift_ppm") is not None and abs(r["clock_drift_ppm"]) <= 50.0]
        drift_stats = compute_descriptive_stats(drifts)
        mean_drift = round(drift_stats["mean"], 2) if drift_stats else 0.0

        dist_stats = compute_descriptive_stats(valid_dists, ref_val=ref_val, total_raw_count=n_total)
        if dist_stats:
            mean_d = round(dist_stats["mean"], 3)
            std_d = round(dist_stats["std"], 4)
            std_mm = round(dist_stats["std_mm"], 2)
            min_d = round(dist_stats["min"], 3)
            max_d = round(dist_stats["max"], 3)
            median_d = round(dist_stats["median"], 3)
            iqr_d = round(dist_stats["iqr"], 3)
            iqr_mm = round(dist_stats["iqr_mm"], 2)
            mad_mm = round(dist_stats["mad_mm"], 2)
            mad_sigma_mm = round(dist_stats["mad_sigma_mm"], 2)
            p5_d = round(dist_stats["p5"], 3)
            q1_d = round(dist_stats["q1"], 3)
            q3_d = round(dist_stats["q3"], 3)
            p95_d = round(dist_stats["p95"], 3)
            p99_d = round(dist_stats["p99"], 3)
            ci95_d = [round(dist_stats["ci95"][0], 4), round(dist_stats["ci95"][1], 4)]
            bias_mm = round(dist_stats["bias_mm"], 2) if dist_stats["bias_mm"] is not None else None
            rmse_mm = round(dist_stats["rmse_mm"], 2) if dist_stats["rmse_mm"] is not None else None
            has_gt = dist_stats["has_ground_truth"]
        else:
            mean_d = std_d = std_mm = min_d = max_d = median_d = iqr_d = iqr_mm = mad_mm = mad_sigma_mm = p5_d = q1_d = q3_d = p95_d = p99_d = 0.0
            ci95_d = [0.0, 0.0]
            bias_mm = None
            rmse_mm = None
            has_gt = False

        # Estatísticas separadas para distância instantânea não-filtrada (raw_tof_ds_m / raw_tof_ss_m)
        raw_ds_vals = [r["raw_tof_ds_m"] for r in recs if r.get("status") == "OK" and r.get("raw_tof_ds_m") is not None]
        raw_ss_vals = [r["raw_tof_ss_m"] for r in recs if r.get("status") == "OK" and r.get("raw_tof_ss_m") is not None]
        raw_ds_stats = compute_descriptive_stats(raw_ds_vals)
        raw_ss_stats = compute_descriptive_stats(raw_ss_vals)

        src_clean = str(src).upper().replace("0X", "").zfill(4)
        ranging_method = "OWR_SYNC_TOF" if proto == "TDoA" else ("SS_TWR_CFO" if src_clean == "0001" else "DS_TWR_FILTERED")
        phys_model = classify_physical_measurement_model(recs[0] if recs else {"src_addr": src, "protocol": proto})

        # Cálculo da Frequência Experimental e Intervalos dt via scientific_metrics
        ts_list = [r["timestamp_ms"] / 1000.0 for r in recs if r.get("timestamp_ms") is not None]
        seq_list = [r.get("seq") for r in recs if r.get("timestamp_ms") is not None]
        timing = compute_timing_and_rates(ts_list, seq_list)

        # Regressão linear de deriva para esta ligação
        t0_ms = min([r["timestamp_ms"] for r in recs if r.get("timestamp_ms") is not None], default=0)
        drift_t_s = [(r["timestamp_ms"] - t0_ms) / 1000.0 for r in recs if r.get("status") == "OK" and r.get("timestamp_ms") is not None and r.get("clock_drift_ppm") is not None]
        drift_v_ppm = [r["clock_drift_ppm"] for r in recs if r.get("status") == "OK" and r.get("timestamp_ms") is not None and r.get("clock_drift_ppm") is not None]
        drift_reg = compute_linear_drift_regression(drift_t_s, drift_v_ppm)

        results.append({
            "source_file": fn,
            "src": src,
            "dst": dst,
            "protocol": proto,
            "ranging_method": ranging_method,
            "physical_model": phys_model,
            "base_label": base_label,
            "link_label": link_label,
            "n_total": n_total,
            "n_ok": n_ok,
            "n_invalid": n_invalid,
            "success_rate": round(success_rate, 1),
            "mean_dist": mean_d,
            "std_mm": std_mm,
            "mad_mm": mad_mm,
            "mad_sigma_mm": mad_sigma_mm,
            "iqr_mm": iqr_mm,
            "min_dist": min_d,
            "max_dist": max_d,
            "median_dist": median_d,
            "iqr_dist": iqr_d,
            "p5_dist": p5_d,
            "q1_dist": q1_d,
            "q3_dist": q3_d,
            "p95_dist": p95_d,
            "p99_dist": p99_d,
            "ci95_dist": ci95_d,
            "ref_distance_m": ref_val,
            "has_ground_truth": has_gt,
            "bias_mm": bias_mm,
            "rmse_mm": rmse_mm,
            "raw_ds_mean_dist": round(raw_ds_stats["mean"], 3) if raw_ds_stats else None,
            "raw_ds_std_mm": round(raw_ds_stats["std_mm"], 2) if raw_ds_stats else None,
            "raw_ss_mean_dist": round(raw_ss_stats["mean"], 3) if raw_ss_stats else None,
            "raw_ss_std_mm": round(raw_ss_stats["std_mm"], 2) if raw_ss_stats else None,
            "mean_drift": mean_drift,
            "drift_regression": drift_reg,
            "freq_hz": timing["freq_observed_hz"],
            "freq_rf_hz": timing["freq_radio_rf_hz"],
            "mean_dt_ms": timing["dt_mean_ms"],
            "median_dt_ms": timing["dt_median_ms"],
            "jitter_ms": timing["jitter_ms"],
            "span_s": timing["span_s"],
            # Gaps de seq = AMOSTRAGEM do contador global de beacon (decimacao), nao perda RF.
            "beacon_sampling_gaps": timing["dropped_packets_rf"],
            "dropped_packets_rf": 0,            # perda RF real nao mensuravel via seq decimado
            "duplicate_packets": timing.get("duplicate_packets", 0),
            "out_of_order_packets": timing.get("out_of_order_packets", 0),
            "packet_loss_rate": 0.0,
            "algo_version": CANONICAL_ALGO_VERSION,
            "records": recs
        })
    return results

def compute_all_pairwise_symmetry(records: list) -> dict:
    """Calcula a análise completa de simetria, emparelhamento e concordância de Bland-Altman
    para pares de nós com comunicação bidirecional registrada (estritamente TWR bidirecional)."""
    from collections import defaultdict
    pair_recs = defaultdict(list)
    for r in records:
        is_twr = (r.get("packet_type") == "TWR" or float(r.get("round_duration_us", 0) or 0) > 5)
        if is_twr and r.get("status") == "OK" and r.get("distance_m") is not None:
            pair_recs[(r["src_addr"], r["dst_addr"])].append(r)

    pairs_result = {}
    seen_pairs = set()

    for (src, dst) in list(pair_recs.keys()):
        if (dst, src) in pair_recs and (dst, src) not in seen_pairs and (src, dst) not in seen_pairs:
            seen_pairs.add((src, dst))
            seen_pairs.add((dst, src))

            # Ordenar canonicamente: colocar o Master (0001) como A, se existir
            if "0001" in dst and "0001" not in src:
                nA, nB = dst, src
            else:
                nA, nB = src, dst

            pair_label = f"{nA} <-> {nB}"
            dir_a_to_b = f"{nA} -> {nB}"
            dir_b_to_a = f"{nB} -> {nA}"

            recs_a = pair_recs[(nA, nB)]
            recs_b = pair_recs[(nB, nA)]

            mapA = {r["seq"]: r["distance_m"] for r in recs_a}
            mapB = {r["seq"]: r["distance_m"] for r in recs_b}

            common_seqs = sorted(set(mapA.keys()) & set(mapB.keys()))
            n_paired = len(common_seqs)

            if n_paired < 2:
                continue

            dA = np.array([mapA[s] for s in common_seqs])
            dB = np.array([mapB[s] for s in common_seqs])
            diffs = dA - dB
            diffs_mm = diffs * 1000.0

            mean_diff = float(np.mean(diffs_mm))
            std_diff = float(np.std(diffs_mm, ddof=1)) if n_paired > 1 else 0.0
            se_diff = std_diff / np.sqrt(n_paired) if n_paired > 0 else 0.0
            t_val = 1.99 if n_paired > 30 else 2.05
            ci95 = [round(mean_diff - t_val * se_diff, 2), round(mean_diff + t_val * se_diff, 2)]
            
            med_diff = float(np.median(diffs_mm))
            mad_diff = float(np.median(np.abs(diffs_mm - med_diff)))
            loa_lower = round(mean_diff - 1.96 * std_diff, 2)
            loa_upper = round(mean_diff + 1.96 * std_diff, 2)

            means_m = ((dA + dB) / 2.0).round(4).tolist()
            corr = float(np.corrcoef(dA, dB)[0, 1]) if np.std(dA) > 0 and np.std(dB) > 0 else 0.0

            # ECDF dos resíduos da simetria
            sorted_diffs = np.sort(diffs_mm)
            ecdf_x = sorted_diffs.round(2).tolist()
            ecdf_y = [round((i + 1) / n_paired, 4) for i in range(n_paired)]

            pairs_result[pair_label] = {
                "pair_label": pair_label,
                "node_a": nA,
                "node_b": nB,
                "dir_a_to_b": dir_a_to_b,
                "dir_b_to_a": dir_b_to_a,
                "n_paired": n_paired,
                "n_unpaired_a": len(mapA) - n_paired,
                "n_unpaired_b": len(mapB) - n_paired,
                "total_a": len(mapA),
                "total_b": len(mapB),
                "pairing_rate_a_pct": round(n_paired / len(mapA) * 100.0, 1) if len(mapA) > 0 else 0.0,
                "pairing_rate_b_pct": round(n_paired / len(mapB) * 100.0, 1) if len(mapB) > 0 else 0.0,
                "seqs": common_seqs,
                "d_a": dA.round(4).tolist(),
                "d_b": dB.round(4).tolist(),
                "diffs_mm": diffs_mm.round(2).tolist(),
                "mean_diff_mm": round(mean_diff, 2),
                "std_diff_mm": round(std_diff, 2),
                "se_diff_mm": round(se_diff, 2),
                "ci95_diff_mm": ci95,
                "median_diff_mm": round(med_diff, 2),
                "mad_diff_mm": round(mad_diff, 2),
                "loa_lower_mm": loa_lower,
                "loa_upper_mm": loa_upper,
                "means_m": means_m,
                "correlation": round(corr, 3),
                "ecdf_x": ecdf_x,
                "ecdf_y": ecdf_y
            }

    return pairs_result

def compute_clock_drift_analysis(records: list) -> dict:
    """Analisa o desvio de frequência de relógio (CFO) medido por nó e por link,
    separando medições reais de modelos teóricos de erro."""
    from collections import defaultdict
    link_drifts = defaultdict(list)
    for r in records:
        if r.get("status") == "OK" and r.get("clock_drift_ppm") is not None:
            link = f"{r['src_addr']} -> {r['dst_addr']}"
            link_drifts[link].append((r["clock_drift_ppm"], r["src_addr"], r["dst_addr"]))

    measured_links = []
    for link, items in link_drifts.items():
        vals = np.array([x[0] for x in items])
        src = items[0][1]
        dst = items[0][2]
        n = len(vals)
        mean_v = float(np.mean(vals))
        std_v = float(np.std(vals, ddof=1)) if n > 1 else 0.0
        se = std_v / np.sqrt(n) if n > 0 else 0.0
        ci95 = [round(mean_v - 1.96 * se, 3), round(mean_v + 1.96 * se, 3)]
        
        measured_links.append({
            "link_label": link,
            "transmitter": src,
            "receiver": dst,
            "n_samples": n,
            "mean_ppm": round(mean_v, 3),
            "std_ppm": round(std_v, 3),
            "ci95_ppm": ci95,
            "min_ppm": round(float(np.min(vals)), 2),
            "max_ppm": round(float(np.max(vals)), 2),
            "instrument": "DW3000 Carrier Integrator (CFO)",
            "is_zero_instrumented": bool(np.all(vals == 0))
        })

    # Modelos Teóricos de Propagação de Erro TWR
    c_light = SPEED_OF_LIGHT # m/s (unificado com firmware include/uwb.h)
    t_reply_default_us = 500.0 # 500 us padrão de firmware DW3000
    
    theoretical = []
    for ml in measured_links:
        drift_val = ml["mean_ppm"]
        # SS-TWR erro: delta_d = c * (drift / 2) * T_reply
        err_ss_m = c_light * (drift_val * 1e-6 / 2.0) * (t_reply_default_us * 1e-6)
        # DS-TWR erro de segunda ordem com skew residual ~ 10 ppm
        err_ds_m = c_light * (drift_val * 1e-6) * (10e-6) * (t_reply_default_us * 1e-6)
        
        theoretical.append({
            "link_label": ml["link_label"],
            "drift_used_ppm": drift_val,
            "t_reply_us": t_reply_default_us,
            "ss_twr_error_mm": round(err_ss_m * 1000.0, 2),
            "ds_twr_error_mm": round(err_ds_m * 1000.0, 4),
            "ds_twr_suppression_factor": "Redução quadrática (~1000x menor)",
            "equation_ss": "ε_SS = c · (Δf / 2f) · T_reply",
            "equation_ds": "ε_DS ≈ c · (e_A · e_B) · T_reply / 4 (2.ª ordem)"
        })

    # 3. Análise Científica de Sincronização de Relógio Global por Nó
    nodes_sync_stats = {}
    time_series_by_node = {}

    recs_by_node = defaultdict(list)
    for r in records:
        if r.get("status") == "OK":
            node_key = r.get("src_addr")
            if node_key:
                recs_by_node[node_key].append(r)

    for node_addr, nrecs in recs_by_node.items():
        sorted_recs = sorted(nrecs, key=lambda x: x.get("timestamp_ms", 0))
        if not sorted_recs:
            continue

        t0_ms = sorted_recs[0].get("timestamp_ms", 0)
        t_end_ms = sorted_recs[-1].get("timestamp_ms", 0)
        dur_s = max(0.001, (t_end_ms - t0_ms) / 1000.0)

        # Drifts válidos
        drifts = [float(r["clock_drift_ppm"]) for r in sorted_recs if r.get("clock_drift_ppm") is not None and r["clock_drift_ppm"] != 0.0]
        mean_drift = float(np.mean(drifts)) if drifts else 0.0
        std_drift = float(np.std(drifts, ddof=1)) if len(drifts) > 1 else 0.0

        twr_recs = [r for r in sorted_recs if (r.get("packet_type") or "").upper() == "TWR" or (r.get("round_duration_us") or 0) > 100]
        tdoa_recs = [r for r in sorted_recs if (r.get("packet_type") or "").upper() == "TDOA" or (r.get("round_duration_us") or 0) <= 5]

        # Intervalo entre sincronizações (k)
        twr_ms_list = [r["timestamp_ms"] for r in twr_recs]
        diffs_s = [(twr_ms_list[i] - twr_ms_list[i-1]) / 1000.0 for i in range(1, len(twr_ms_list))]
        sync_k_s = float(np.mean(diffs_s)) if diffs_s else (0.5 if len(twr_recs) > 0 else 0.0)

        dists = [r["distance_m"] for r in sorted_recs if r.get("distance_m") is not None and r["distance_m"] > 0]
        mean_dist = float(np.mean(dists)) if dists else 0.0
        std_dist = float(np.std(dists, ddof=1)) if len(dists) > 1 else 0.0

        drift_rate_ns_s = mean_drift * 1000.0
        drift_rate_m_s = mean_drift * 1e-6 * c_light
        uncomp_tot_m = abs(drift_rate_m_s * dur_s)
        sawtooth_peak_ns = abs(drift_rate_ns_s * (sync_k_s if sync_k_s > 0 else 0.5))
        sawtooth_peak_mm = sawtooth_peak_ns * 1e-9 * c_light * 1000.0

        # Eficácia da supressão do desvio
        if uncomp_tot_m > 0:
            suppr_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - (std_dist / uncomp_tot_m)))), 2)
        else:
            suppr_pct = 100.0

        role_str = sorted_recs[0].get("role", "Slave")

        nodes_sync_stats[node_addr] = {
            "node_addr": node_addr,
            "role": role_str,
            "total_records": len(sorted_recs),
            "twr_count": len(twr_recs),
            "tdoa_count": len(tdoa_recs),
            "duration_s": round(dur_s, 2),
            "mean_drift_ppm": round(mean_drift, 3),
            "std_drift_ppm": round(std_drift, 3),
            "alpha_estimated": round(1.0 + (mean_drift * 1e-6), 9),
            "drift_rate_ns_s": round(drift_rate_ns_s, 2),
            "drift_rate_m_s": round(drift_rate_m_s, 3),
            "sync_interval_k_s": round(sync_k_s, 3),
            "sawtooth_peak_ns": round(sawtooth_peak_ns, 2),
            "sawtooth_peak_mm": round(sawtooth_peak_mm, 1),
            "uncomp_error_total_m": round(uncomp_tot_m, 2),
            "residual_rms_ns": round((std_dist / c_light) * 1e9, 3),
            "residual_rms_mm": round(std_dist * 1000.0, 1),
            "error_suppression_pct": suppr_pct,
            "mean_distance_m": round(mean_dist, 3)
        }

        # Série Temporal Otimizada para Chart.js
        stride = max(1, len(sorted_recs) // 800)
        t_series = []
        last_twr_t_sec = 0.0

        for idx, r in enumerate(sorted_recs):
            is_twr = (r.get("packet_type") or "").upper() == "TWR" or (r.get("round_duration_us") or 0) > 100
            if not is_twr and (idx % stride != 0):
                continue

            t_sec = max(0.0, (r.get("timestamp_ms", 0) - t0_ms) / 1000.0)
            if is_twr:
                last_twr_t_sec = t_sec

            # Deriva bruta contínua (se não houvesse sincronismo afim)
            uncomp_ns = drift_rate_ns_s * t_sec
            uncomp_m = drift_rate_m_s * t_sec

            # Sawtooth (acumula desde a última calibração TWR e cai para 0 no burst)
            sawtooth_ns = 0.0 if is_twr else (drift_rate_ns_s * max(0.0, t_sec - last_twr_t_sec))
            sawtooth_m = sawtooth_ns * 1e-9 * c_light

            # Resíduo do relógio global compensado (centrado em 0 ns)
            dist = r.get("distance_m")
            res_ns = 0.0
            if dist is not None and mean_dist > 0:
                res_ns = ((dist - mean_dist) / c_light) * 1e9

            t_series.append({
                "t_sec": round(t_sec, 4),
                "seq": r.get("seq", idx),
                "is_twr": is_twr,
                "packet_type": "TWR" if is_twr else "TDOA",
                "uncomp_ns": round(uncomp_ns, 2),
                "uncomp_m": round(uncomp_m, 3),
                "sawtooth_ns": round(sawtooth_ns, 2),
                "sawtooth_m": round(sawtooth_m, 3),
                "residual_ns": round(res_ns, 2),
                "distance_m": round(dist, 3) if dist is not None else None,
                "uncomp_dist_m": round(mean_dist + uncomp_m, 3) if mean_dist > 0 else None,
                "drift_ppm": round(float(r.get("clock_drift_ppm") or mean_drift), 2)
            })

        time_series_by_node[node_addr] = t_series

    return {
        "measured_links": measured_links,
        "theoretical_models": theoretical,
        "nodes_sync_stats": nodes_sync_stats,
        "time_series_by_node": time_series_by_node,
        "c_light_mps": c_light,
        "t_reply_nominal_us": t_reply_default_us,
        "notes": [
            "O drift de relógio foi medido em hardware pelo registo dwt_readcarrierintegrator() do DW3000 durante a receção de pacotes.",
            "Valores medidos iguais a 0.00 ppm indicam que o firmware do transmissor/recetor correspondente não tinha a recolha de CFO ativa.",
            "As previsões de erro SS-TWR e DS-TWR são MODELOS TEÓRICOS DE PROPAGAÇÃO e não representam erros medidos experimentalmente."
        ]
    }

def compute_cross_link_correlation(link1_recs: list, link2_recs: list) -> dict:
    """Calcula a correlação cruzada e regressão linear entre dois links."""
    m1 = {r["seq"]: r["distance_m"] for r in link1_recs if r.get("status") == "OK" and r["distance_m"] is not None}
    m2 = {r["seq"]: r["distance_m"] for r in link2_recs if r.get("status") == "OK" and r["distance_m"] is not None}

    common_seqs = sorted(set(m1.keys()) & set(m2.keys()))
    if len(common_seqs) < 3:
        n = min(len(link1_recs), len(link2_recs))
        v1 = [r["distance_m"] for r in link1_recs[:n] if r.get("status") == "OK" and r["distance_m"] is not None]
        v2 = [r["distance_m"] for r in link2_recs[:n] if r.get("status") == "OK" and r["distance_m"] is not None]
        m = min(len(v1), len(v2))
        x = np.array(v1[:m])
        y = np.array(v2[:m])
    else:
        x = np.array([m1[s] for s in common_seqs])
        y = np.array([m2[s] for s in common_seqs])

    if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
        return {}

    r = float(np.corrcoef(x, y)[0, 1])
    poly = np.polyfit(x, y, 1)
    slope = float(poly[0])
    intercept = float(poly[1])
    y_pred = slope * x + intercept
    ss_tot = np.sum((y - np.mean(y)) ** 2)
    ss_res = np.sum((y - y_pred) ** 2)
    r_squared = float(1 - (ss_res / ss_tot)) if ss_tot > 0 else 0.0

    return {
        "x": x.tolist(),
        "y": y.tolist(),
        "r": round(r, 3),
        "r_squared": round(r_squared, 3),
        "slope": round(slope, 3),
        "intercept": round(intercept, 3),
        "n_samples": len(x)
    }

def analyze_dataset_subset(
    records: list,
    trial_label: str = "Geral",
    ref_distances: dict = None,
    default_ref_m: float = None,
) -> dict:
    """Calcula estatísticas completas, KPIs e correlações para um subconjunto de registos."""
    groups = compute_group_metrics(records, ref_distances=ref_distances, default_ref_m=default_ref_m)
    n_total = len(records)
    valid_dists = [r["distance_m"] for r in records if r.get("status") == "OK" and r["distance_m"] is not None]
    n_ok = len(valid_dists)
    n_invalid = max(0, n_total - n_ok)
    success_rate = (n_ok / n_total * 100.0) if n_total > 0 else 0.0
    drifts = [r["clock_drift_ppm"] for r in records if r.get("status") == "OK" and r.get("clock_drift_ppm") is not None]
    mean_drift = float(np.mean(drifts)) if len(groups) == 1 and drifts else (groups[0]["mean_drift"] if len(groups) == 1 else 0.0)
    mean_jitter = float(np.mean([g["std_mm"] for g in groups])) if groups else 0.0
    unique_nodes = len(set([r["src_addr"] for r in records if r.get("src_addr")] + [r["dst_addr"] for r in records if r.get("dst_addr") and r.get("dst_addr") != "0xFFFF"]))
    # Soma das lacunas de amostragem de beacon (informativo); a perda RF real nao
    # e derivada dos gaps de seq num stream decimado (ver KPI mais abaixo).
    dropped_total = sum(int(g.get("beacon_sampling_gaps", 0) or 0) for g in groups)
    dup_total = sum(int(g.get("duplicate_packets", 0) or 0) for g in groups)
    ooo_total = sum(int(g.get("out_of_order_packets", 0) or 0) for g in groups)

    # Análise de Frequências Segmentada por Protocolo (TDoA vs TWR) com Média Ponderada por Amostras
    tdoa_groups = [g for g in groups if g.get("protocol") == "TDoA"]
    twr_groups = [g for g in groups if g.get("protocol") == "TWR"]

    tdoa_valid = [g for g in tdoa_groups if (g.get("freq_hz") or 0.0) > 0]
    if tdoa_valid:
        tdoa_weights = [max(1, g.get("n_ok", 1)) for g in tdoa_valid]
        tdoa_freq_hz = round(float(np.average([g["freq_hz"] for g in tdoa_valid], weights=tdoa_weights)), 1)
        tdoa_mean_dt = round(float(np.average([(g.get("mean_dt_ms") or 0.0) for g in tdoa_valid], weights=tdoa_weights)), 2)
    else:
        tdoa_freq_hz = 0.0
        tdoa_mean_dt = 0.0

    twr_valid = [g for g in twr_groups if (g.get("freq_hz") or 0.0) > 0]
    if twr_valid:
        twr_weights = [max(1, g.get("n_ok", 1)) for g in twr_valid]
        twr_freq_hz = round(float(np.average([g["freq_hz"] for g in twr_valid], weights=twr_weights)), 1)
        twr_mean_dt = round(float(np.average([(g.get("mean_dt_ms") or 0.0) for g in twr_valid], weights=twr_weights)), 2)
    else:
        twr_freq_hz = 0.0
        twr_mean_dt = 0.0

    kpi = {
        "total_samples": n_total,
        "valid_samples": n_ok,
        "invalid_samples": n_invalid,
        # Lacunas no contador global de beacon: AMOSTRAGEM, nao perda RF. A telemetria
        # regista uma fracao dos beacons emitidos (o contador avanca a centenas de Hz,
        # a telemetria a dezenas), por isso os "gaps" de seq medem decimacao, nao perda.
        # Alinhado com a camada de aquisicao (ver test_health_seq_gaps_are_informational_not_loss).
        "beacon_sampling_gaps": dropped_total,
        "beacon_sampling_pct": round(100.0 * n_total / (n_total + dropped_total), 2) if (n_total + dropped_total) > 0 else 0.0,
        # Perda RF real: NAO e mensuravel a partir de telemetria decimada via gaps de seq.
        # O sinal autoritativo de perda e a integridade de bytes (resyncs de checksum /
        # queue drops) da camada de aquisicao (acquisition_health.pc_side_loss), nao o seq.
        "dropped_packets_rf": 0,
        "rf_loss_measurable": False,
        "duplicate_packets": dup_total,
        "out_of_order_packets": ooo_total,
        "success_rate": round(success_rate, 1),
        "unique_nodes": unique_nodes,
        "is_multi_link": len(groups) > 1,
        "mean_jitter_mm": round(mean_jitter, 1),
        "mean_drift_ppm": round(mean_drift, 2) if len(groups) == 1 else None,
        "tdoa_freq_hz": tdoa_freq_hz,
        "tdoa_mean_dt_ms": tdoa_mean_dt,
        "twr_freq_hz": twr_freq_hz,
        "twr_mean_dt_ms": twr_mean_dt,
        "algo_version": CANONICAL_ALGO_VERSION,
    }

    # Análise completa de simetria por pares independentes
    pairwise_sym = compute_all_pairwise_symmetry(records)
    default_sym = list(pairwise_sym.values())[0] if pairwise_sym else {}

    # Análise completa de clock drift medido vs teórico
    clock_drift_analysis = compute_clock_drift_analysis(records)

    # Correlação Cruzada entre Links
    cross = {}
    if len(groups) >= 2:
        cross = compute_cross_link_correlation(groups[0]["records"], groups[1]["records"])

    # Relatório de Texto
    rep = f"=== RELATÓRIO ESTATÍSTICO SWARMLOC - {trial_label.upper()} ===\n"
    rep += f"Data: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
    rep += f"Total de Rondas: {n_total} | Taxa de Sucesso: {success_rate:.1f}% | Jitter Médio: {mean_jitter:.1f} mm\n"
    rep += "-" * 90 + "\n"
    for g in groups:
        rep += f"Link {g['link_label']} ({g['source_file']}):\n"
        rep += f"  Amostras: {g['n_total']} (OK: {g['n_ok']}, {g['success_rate']}%) | Dist Média: {g['mean_dist']:.3f} m (σ = {g['std_mm']} mm)\n"
        rep += f"  Intervalo: [{g['min_dist']:.3f} m .. {g['max_dist']:.3f} m] | Clock Drift Médio: {g['mean_drift']:+.2f} ppm\n"

    return {
        "kpi": kpi,
        "groups": groups,
        "symmetry": default_sym,
        "pairwise_symmetry": pairwise_sym,
        "clock_drift_analysis": clock_drift_analysis,
        "cross_correlation": cross,
        "report_text": rep,
        "records": records
    }

# =============================================================================
# 3. GESTÃO DE METADADOS EXPERIMENTAIS E BASE DE DADOS DE ENSAIOS
# =============================================================================

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
METADATA_FILE = os.path.join(PROJECT_ROOT, "trial_metadata.json")

def load_trial_metadata() -> dict:
    """Carrega metadados experimentais introduzidos pelo utilizador sem alterar os dados binários originais."""
    if os.path.exists(METADATA_FILE):
        try:
            with open(METADATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_trial_metadata(data: dict):
    """Guarda anotações, campanhas e distâncias nominais de referência em JSON persistente."""
    try:
        with open(METADATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[ERRO] Falha ao gravar metadados em {METADATA_FILE}: {e}")

GLOBAL_STATE = {
    "loaded_files": {},      # filename -> {"records": [...], "meta": {...}}
    "trials": {},            # trial_id -> trial_data_dict
    "catalog": [],           # list of trial summaries for the catalog UI
    "files_meta": {},        # filename -> meta
    "latest_trial_id": None
}

DATA_DIR = os.path.join(PROJECT_ROOT, "data")

MODULE_IDENTITY_CACHE_FILE = os.path.join(DATA_DIR, ".modules_identity.json")
MODULE_IDENTITY_CACHE = {}

def load_module_identity_cache():
    global MODULE_IDENTITY_CACHE
    if os.path.exists(MODULE_IDENTITY_CACHE_FILE):
        try:
            with open(MODULE_IDENTITY_CACHE_FILE, "r", encoding="utf-8") as f:
                MODULE_IDENTITY_CACHE = json.load(f)
        except Exception as e:
            print(f"[AVISO] Falha ao ler cache de modulos: {e}")

def save_module_identity_cache():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(MODULE_IDENTITY_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(MODULE_IDENTITY_CACHE, f, indent=2)
    except Exception as e:
        print(f"[AVISO] Falha ao guardar cache de modulos: {e}")

load_module_identity_cache()

def probe_module_identity(port: str, baud: int = 115200, timeout_sec: float = 0.25) -> dict:
    """
    Sonda a porta serie e deteta dinamicamente o node_id e o papel (Master / Slave)
    sem recurso a mapeamentos estaticos ou portas COM hardcoded.
    """
    global MODULE_IDENTITY_CACHE
    cached = MODULE_IDENTITY_CACHE.get(port)
    if cached and cached.get("node_id") and cached.get("role"):
        return cached

    ser = None
    try:
        import serial
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.timeout = timeout_sec
        ser.dtr = False
        ser.rts = False
        ser.open()
        
        ser.reset_input_buffer()
        ser.write(b"\r\ni\r\nl\r\n")
        ser.flush()
        time.sleep(0.12)
        resp = ser.read(512).decode("utf-8", errors="replace")
        
        node_id = ""
        role = ""
        
        m = re.search(r"\[SWARMLOC:ID\]\s+NODE:0x([0-9A-Fa-f]+)\s+ROLE:([A-Za-z]+)", resp)
        if m:
            node_id = m.group(1).upper()
            role = m.group(2).capitalize()
        else:
            m_time = re.search(r"\[TL:([\d\.]+)s\|TG:([\d\.]+)s\]", resp)
            if m_time:
                tl = float(m_time.group(1))
                tg = float(m_time.group(2))
                if abs(tl - tg) < 0.00001:
                    role = "Master"
                else:
                    role = "Slave"
            
            if cached:
                node_id = cached.get("node_id", "")
                if not role:
                    role = cached.get("role", "")
        
        role_hint = ""
        if role and node_id:
            role_hint = f"{role} ({node_id})"
        elif role:
            role_hint = role
        elif node_id:
            role_hint = f"Node {node_id}"
            
        info = {
            "device": port,
            "node_id": node_id,
            "role": role,
            "role_hint": role_hint,
            "is_identified": bool(role or node_id)
        }
        
        if role or node_id:
            MODULE_IDENTITY_CACHE[port] = info
            save_module_identity_cache()
            
        return info
    except Exception as e:
        return cached or {"device": port, "node_id": "", "role": "", "role_hint": "", "is_identified": False}
    finally:
        if ser and ser.is_open:
            try:
                ser.close()
            except Exception:
                pass


def organize_existing_files_into_subdirs():
    """
    Organiza ficheiros de log (.bin e .csv) existentes em subdiretorias por secção de teste.
    Move ficheiros dispersos na raiz ou subpastas antigas para 'data/<trial_id>/'.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    ignored_dirs = {".git", "build", ".vscode", "components", "Documentation", "docs", "help", "src", "include", "data"}

    for root_dir, dirs, files in os.walk(PROJECT_ROOT):
        dirs[:] = [d for d in dirs if d not in ignored_dirs]
        for f in files:
            if f.startswith("raw_") and f.lower().endswith((".bin", ".csv")):
                src_path = os.path.join(root_dir, f)
                norm_src = os.path.abspath(src_path)
                norm_data = os.path.abspath(DATA_DIR)
                if norm_src.startswith(norm_data):
                    continue

                trial_id, _ = extract_trial_info(f)
                target_sub = os.path.join(DATA_DIR, trial_id)
                os.makedirs(target_sub, exist_ok=True)
                dest_path = os.path.join(target_sub, f)

                try:
                    import shutil
                    if os.path.exists(dest_path):
                        if os.path.getsize(src_path) == os.path.getsize(dest_path):
                            os.remove(src_path)
                        else:
                            shutil.move(src_path, dest_path)
                    else:
                        shutil.move(src_path, dest_path)
                    print(f"[ORGANIZADOR] Ficheiro organizado em subdiretoria: {dest_path}")
                except Exception as e:
                    print(f"[AVISO] Falha ao organizar {src_path} -> {dest_path}: {e}")

def scan_server_directory_files() -> int:
    """Descobre e carrega automaticamente ficheiros de ensaios existentes na árvore de diretorias."""
    found = 0
    candidate_files = []
    ignored_dirs = {".git", "build", ".vscode", "components", "Documentation", "docs", "help", "src", "include"}
    for root_dir, dirs, files in os.walk(PROJECT_ROOT):
        dirs[:] = [d for d in dirs if d not in ignored_dirs]
        for f in sorted(files):
            if f.startswith("raw_") and f.lower().endswith((".bin", ".csv")):
                p = os.path.join(root_dir, f)
                candidate_files.append((p, f))

    # Descobrir também todas as sessões de telemetria gravadas em tempo real (.jsonl)
    sessions_dir = os.path.join(DATA_DIR, "live_sessions")
    if os.path.isdir(sessions_dir):
        for f in sorted(os.listdir(sessions_dir)):
            if f.endswith(".jsonl"):
                p = os.path.join(sessions_dir, f)
                candidate_files.append((p, f))

    # Descobrir também todas as sessões de validação RAW com múltiplos canais (raw_COM*.bin)
    val_sessions_dir = os.path.join(DATA_DIR, "validation_sessions")
    if os.path.isdir(val_sessions_dir):
        for s_entry in sorted(os.listdir(val_sessions_dir)):
            s_path = os.path.join(val_sessions_dir, s_entry)
            if os.path.isdir(s_path) and not s_entry.startswith("."):
                has_raw = any(fn.startswith("raw_") and fn.endswith(".bin") for fn in os.listdir(s_path))
                if has_raw and s_entry not in GLOBAL_STATE["trials"]:
                    recs, meta = parse_raw_session_dir(s_path)
                    if recs:
                        GLOBAL_STATE["loaded_files"][s_entry] = {"meta": meta, "records": recs}
                        found += 1

    # Priorizar .bin sobre .csv para evitar duplicação do mesmo ensaio/nó
    by_base = {}
    for p, f in candidate_files:
        base, ext = os.path.splitext(f)
        ext = ext.lower()
        if base not in by_base:
            by_base[base] = (p, f, ext)
        else:
            if ext == ".bin" and by_base[base][2] == ".csv":
                by_base[base] = (p, f, ext)

    for p, f, ext in by_base.values():
        if f not in GLOBAL_STATE["loaded_files"]:
            recs, meta = load_file(p)
            if recs:
                GLOBAL_STATE["loaded_files"][f] = {"meta": meta, "records": recs}
                found += 1
    return found

def rebuild_trials_database():
    """Agrupa todos os registos por Ensaio (Trial) e calcula métricas completas para catálogo e análise."""
    trial_groups = {}
    files_meta = {}
    user_notes = load_trial_metadata()

    for fn, item in GLOBAL_STATE["loaded_files"].items():
        recs = item["records"]
        meta = item["meta"]
        files_meta[fn] = meta

        t_id = meta.get("trial_id", "Geral")
        if t_id not in trial_groups:
            trial_groups[t_id] = {
                "id": t_id,
                "label": meta.get("trial_time", t_id),
                "time": meta.get("trial_time", t_id),
                "files": [],
                "records": []
            }
        trial_groups[t_id]["files"].append(fn)
        trial_groups[t_id]["records"].extend(recs)

    trials = {}
    catalog = []
    sorted_trial_ids = sorted(trial_groups.keys(), reverse=True)

    for tid in sorted_trial_ids:
        t_info = trial_groups[tid]
        notes_item = dict(user_notes.get('global_defaults', {}))
        notes_item.update(user_notes.get(tid, {}))
        if 'ref_distances' not in user_notes.get(tid, {}) and 'ref_distances' in user_notes.get('global_defaults', {}):
            notes_item['ref_distances'] = user_notes['global_defaults']['ref_distances']
        raw_recs = sorted(t_info["records"], key=lambda r: (r.get("seq", 0), r.get("timestamp_ms", 0)))
        analysis = analyze_dataset_subset(
            raw_recs,
            trial_label=f"Ensaio {t_info['label']}",
            ref_distances=notes_item.get("ref_distances", {}),
            default_ref_m=notes_item.get("ref_distance_m", None),
        )

        # Identificar nós envolvidos
        nodes = sorted(list(set([r["src_addr"].replace("0x", "") for r in raw_recs if "src_addr" in r])))

        # Agrupar por fluxo de nó para cálculo temporal independente
        stream_groups = {}
        for r in raw_recs:
            src = r.get("src_addr", "Node")
            if src not in stream_groups:
                stream_groups[src] = []
            stream_groups[src].append(r)

        # Duração temporal e frequência de amostragem pelo fluxo principal
        duration_s = 0.0
        sample_rate_hz = 0.0
        if stream_groups:
            main_stream = max(stream_groups.values(), key=len)
            if len(main_stream) >= 2:
                t_first = main_stream[0].get("timestamp_ms", 0)
                t_last = main_stream[-1].get("timestamp_ms", 0)
                if t_last > t_first:
                    duration_s = round((t_last - t_first) / 1000.0, 2)
                    sample_rate_hz = round(len(main_stream) / duration_s, 1) if duration_s > 0 else 0.0

        # Deteção de lacunas temporais (gaps > 200 ms) dentro de cada fluxo
        gap_count = 0
        for src, stream_recs in stream_groups.items():
            sorted_stream = sorted(stream_recs, key=lambda r: r.get("seq", 0))
            for i in range(1, len(sorted_stream)):
                dt = sorted_stream[i].get("timestamp_ms", 0) - sorted_stream[i-1].get("timestamp_ms", 0)
                if dt > 200:
                    gap_count += 1

        kpi = analysis["kpi"]
        success_rate = kpi.get("success_rate", 0.0)

        # Avaliação de integridade
        if success_rate >= 95.0 and gap_count <= 2:
            integrity_status = "VALID"
            integrity_note = "Íntegro (100% Válido)"
        else:
            integrity_status = "WARNING"
            integrity_note = f"Gaps Detetados ({gap_count})" if gap_count > 2 else f"Perda de Pacotes ({100.0 - success_rate:.1f}%)"

        # Resumo metrológico rigoroso por Link individual (evita misturar nós/links distintos)
        link_summaries = []
        for g in analysis["groups"]:
            link_summaries.append({
                "link_label": g["link_label"],
                "protocol": g.get("protocol", "TWR"),
                "ranging_method": g.get("ranging_method", ""),
                "src": g["src"],
                "dst": g["dst"],
                "source_file": g.get("source_file", ""),
                "n_ok": g["n_ok"],
                "n_invalid": g.get("n_invalid", 0),
                "n_total": g["n_total"],
                "mean_dist": g["mean_dist"],
                "std_mm": g["std_mm"],
                "mad_mm": g.get("mad_mm", 0.0),
                "iqr_mm": g.get("iqr_mm", 0.0),
                "median_dist": g["median_dist"],
                "min_dist": g["min_dist"],
                "max_dist": g["max_dist"],
                "has_ground_truth": g.get("has_ground_truth", False),
                "bias_mm": g.get("bias_mm"),
                "rmse_mm": g.get("rmse_mm"),
                "dropped_packets_rf": g.get("dropped_packets_rf", 0)
            })

        valid_dists = [r["distance_m"] for r in raw_recs if r.get("status") == "OK" and r["distance_m"] is not None]
        sync_cnt = sum(1 for r in raw_recs if r.get("round_duration_us", 0) > 5)
        meas_cnt = sum(1 for r in raw_recs if r.get("round_duration_us", 0) <= 5)
        methods = []
        if sync_cnt > 0:
            methods.append("DS-TWR (Sync)")
        if meas_cnt > 0:
            methods.append("TDoA (Broadcast)")
        if not methods:
            methods = ["DS-TWR"]
        # Se existir apenas 1 link, apresentar a sua distância; se existirem múltiplos links, NUNCA calcular uma média global falsa
        mean_dist = link_summaries[0]["mean_dist"] if len(link_summaries) == 1 else None

        # Deteção do Período de Sincronismo (k) do ensaio gravado
        twr_recs = [r for r in raw_recs if r.get("round_duration_us", 0) > 5 or (r.get("packet_type") or "").upper() == "TWR"]
        sync_period_s = 0.0
        sync_period_ms = 0
        if len(twr_recs) >= 2:
            twr_by_node = {}
            for r in twr_recs:
                twr_by_node.setdefault(r.get("src_addr"), []).append(r)
            all_diffs_s = []
            for node_recs in twr_by_node.values():
                node_sorted = sorted(node_recs, key=lambda x: x.get("timestamp_ms", 0))
                for i in range(1, len(node_sorted)):
                    dt = (node_sorted[i].get("timestamp_ms", 0) - node_sorted[i-1].get("timestamp_ms", 0)) / 1000.0
                    if 0.05 <= dt <= 60.0:
                        all_diffs_s.append(dt)
            if all_diffs_s:
                sync_period_s = round(float(np.mean(all_diffs_s)), 3)
                sync_period_ms = int(round(sync_period_s * 1000))
        elif len(twr_recs) == 0:
            sync_period_s = 0.0
            sync_period_ms = 0

        trial_summary = {
            "id": tid,
            "time": t_info["time"],
            "files": t_info["files"],
            "nodes": nodes,
            "ranging_methods": methods,
            "sync_count": sync_cnt,
            "meas_count": meas_cnt,
            "sync_period_s": sync_period_s,
            "sync_period_ms": sync_period_ms,
            "tdoa_freq_hz": kpi.get("tdoa_freq_hz", 0.0),
            "tdoa_mean_dt_ms": kpi.get("tdoa_mean_dt_ms", 0.0),
            "twr_freq_hz": kpi.get("twr_freq_hz", 0.0),
            "twr_mean_dt_ms": kpi.get("twr_mean_dt_ms", 0.0),
            "total_records": len(raw_recs),
            "valid_records": len(valid_dists),
            "invalid_records": len(raw_recs) - len(valid_dists),
            "dropped_packets_rf": kpi.get("dropped_packets_rf", 0),
            "gap_count": gap_count,
            "success_rate": success_rate,
            "duration_s": duration_s,
            "sample_rate_hz": sample_rate_hz,
            "mean_distance_m": mean_dist,
            "links": link_summaries,
            "jitter_mm": kpi.get("mean_jitter_mm", 0.0),
            "mean_drift_ppm": kpi.get("mean_drift_ppm"),
            "integrity_status": integrity_status,
            "integrity_note": integrity_note,
            "user_title": notes_item.get("title", ""),
            "campaign": notes_item.get("campaign", ""),
            "ref_distance_m": notes_item.get("ref_distance_m", None),
            "ref_distances": notes_item.get("ref_distances", {})
        }
        catalog.append(trial_summary)

        trials[tid] = {
            "id": tid,
            "label": t_info["label"],
            "time": t_info["time"],
            "trial_info": trial_summary,
            "files": t_info["files"],
            "kpi": {**kpi, "mean_distance_m": mean_dist, "sync_period_s": sync_period_s, "sync_period_ms": sync_period_ms, "gap_count": gap_count},
            "groups": analysis["groups"],
            "symmetry": analysis["symmetry"],
            "pairwise_symmetry": analysis.get("pairwise_symmetry", {}),
            "clock_drift_analysis": analysis.get("clock_drift_analysis", {}),
            "cross_correlation": analysis["cross_correlation"],
            "report_text": analysis["report_text"],
            "records": raw_recs,
            "user_notes": notes_item,
            "provenance_catalog": PROVENANCE_CATALOG,
            "algo_version": CANONICAL_ALGO_VERSION
        }

    GLOBAL_STATE["trials"] = trials
    GLOBAL_STATE["catalog"] = catalog
    GLOBAL_STATE["files_meta"] = files_meta
    GLOBAL_STATE["latest_trial_id"] = sorted_trial_ids[0] if sorted_trial_ids else None

def preview_files_to_delete(scope: str = "all", trial_id: str = None) -> dict:
    """Retorna a lista de ficheiros .bin e .csv que serão eliminados fisicamente."""
    ignored_dirs = {".git", "build", ".vscode", "components", "Documentation", "docs", "help", "src", "include"}
    targets = set()

    if scope == "trial" and trial_id:
        trial_data = GLOBAL_STATE.get("trials", {}).get(trial_id)
        if trial_data:
            for fn in trial_data.get("files", []):
                meta = GLOBAL_STATE.get("files_meta", {}).get(fn, {})
                fp = meta.get("filepath")
                if fp and os.path.exists(fp):
                    targets.add(os.path.abspath(fp))
                base_no_ext, _ = os.path.splitext(fn)
                for ext in [".bin", ".csv"]:
                    sibling_name = f"{base_no_ext}{ext}"
                    for d in [os.path.dirname(fp) if fp else ".", ".", "python", "scripts"]:
                        sib_path = os.path.join(d, sibling_name)
                        if os.path.exists(sib_path):
                            targets.add(os.path.abspath(sib_path))

        for root_dir, dirs, files in os.walk(PROJECT_ROOT):
            dirs[:] = [d for d in dirs if d not in ignored_dirs]
            for f in files:
                if trial_id in f and f.lower().endswith((".bin", ".csv")):
                    targets.add(os.path.abspath(os.path.join(root_dir, f)))

    elif scope == "all":
        for fn, item in GLOBAL_STATE.get("loaded_files", {}).items():
            meta = item.get("meta", {})
            fp = meta.get("filepath")
            if fp and os.path.exists(fp):
                targets.add(os.path.abspath(fp))
            base_no_ext, _ = os.path.splitext(fn)
            for ext in [".bin", ".csv"]:
                for d in [os.path.dirname(fp) if fp else ".", ".", "python", "scripts"]:
                    sib_path = os.path.join(d, f"{base_no_ext}{ext}")
                    if os.path.exists(sib_path):
                        targets.add(os.path.abspath(sib_path))

        for root_dir, dirs, files in os.walk(PROJECT_ROOT):
            dirs[:] = [d for d in dirs if d not in ignored_dirs]
            for f in files:
                f_lower = f.lower()
                if f.startswith("raw_") and f_lower.endswith((".bin", ".csv")):
                    targets.add(os.path.abspath(os.path.join(root_dir, f)))
                elif (f_lower.startswith("upload") or f_lower.startswith("test_upload")) and f_lower.endswith((".bin", ".csv")):
                    targets.add(os.path.abspath(os.path.join(root_dir, f)))

    file_list = []
    total_bytes = 0
    for p in sorted(targets):
        if os.path.isfile(p):
            sz = os.path.getsize(p)
            total_bytes += sz
            file_list.append({
                "path": p,
                "filename": os.path.basename(p),
                "bytes": sz,
                "ext": os.path.splitext(p)[1].lower()
            })

    return {
        "files": file_list,
        "count": len(file_list),
        "total_bytes": total_bytes,
        "scope": scope,
        "trial_id": trial_id
    }

def delete_log_files(scope: str = "all", trial_id: str = None) -> dict:
    """
    Remove fisicamente do disco os ficheiros de log (.bin e .csv).
    Garante a eliminação rigorosa de ambos os formatos (binários brutos e convertidos CSV).
    Pode eliminar todos os logs ('all') ou apenas os associados a um ensaio ('trial').
    """
    preview = preview_files_to_delete(scope=scope, trial_id=trial_id)
    deleted_files = []
    freed_bytes = 0

    for item in preview["files"]:
        file_path = item["path"]
        try:
            if os.path.isfile(file_path):
                sz = item["bytes"]
                os.remove(file_path)
                deleted_files.append(item["filename"])
                freed_bytes += sz
                print(f"[REMOVER] Ficheiro eliminado fisicamente do disco: {file_path} ({sz} bytes)")
        except Exception as e:
            print(f"[ERRO] Falha ao eliminar {file_path}: {e}")

    # Limpar subdiretórios vazios em data/
    if os.path.exists(DATA_DIR):
        for sub in os.listdir(DATA_DIR):
            sub_path = os.path.join(DATA_DIR, sub)
            if os.path.isdir(sub_path):
                try:
                    if not os.listdir(sub_path):
                        os.rmdir(sub_path)
                except Exception:
                    pass

    # Atualizar estado interno em memória
    if scope == "all":
        GLOBAL_STATE["loaded_files"] = {}
        GLOBAL_STATE["trials"] = {}
        GLOBAL_STATE["catalog"] = []
        GLOBAL_STATE["files_meta"] = {}
        GLOBAL_STATE["latest_trial_id"] = None
        save_trial_metadata({})
    else:
        deleted_names = set(deleted_files)
        keys_to_remove = [k for k in list(GLOBAL_STATE["loaded_files"].keys()) if k in deleted_names or os.path.basename(k) in deleted_names]
        for k in keys_to_remove:
            del GLOBAL_STATE["loaded_files"][k]
        
        if trial_id:
            notes = load_trial_metadata()
            if trial_id in notes:
                del notes[trial_id]
                save_trial_metadata(notes)
        rebuild_trials_database()

    return {
        "status": "success",
        "deleted_files": deleted_files,
        "count": len(deleted_files),
        "freed_bytes": freed_bytes,
        "scope": scope,
        "trial_id": trial_id,
        "remaining_trials": len(GLOBAL_STATE.get("catalog", []))
    }

# =============================================================================
# 3.5. MOTOR DE TELEMETRIA EM TEMPO REAL E CONTROLO BIDIRECIONAL UART
# =============================================================================

class LiveTelemetryEngine:
    """Gere ligações série contínuas, streaming de telemetria e envio de comandos."""
    def __init__(self):
        self.lock = threading.RLock()
        self.active_serials = {}  # {port: serial.Serial}
        self.reader_threads = {}  # {port: Thread} (leitura UART pura)
        self.processing_threads = {}  # {port: Thread} (parsing/estado da app)
        self.running = False

        # --- Pipeline de aquisição desacoplada (reader <-> processing) -----------
        # Reader thread: SÓ lê a porta e enfileira (chunk, t_mono, t_epoch).
        # Processing thread: desenfileira, faz raw-capture, parsing e estado da app.
        # Isolamento total por porta (fila + 2 threads + métricas dedicadas).
        self.rx_queues = {}        # {port: queue.Queue de (bytes, float, float) | None(sentinela)}
        self.port_acq = {}         # {port: métricas de aquisição por porta (ver _new_port_acq)}
        # Leitura limitada a RX_MAX_READ por chamada -> chunks de tamanho LIMITADO
        # (previsível): a capacidade da fila e o high-watermark passam a ser
        # interpretáveis em bytes (<= maxchunks * RX_MAX_READ).
        self.RX_MAX_READ = 4096
        # Capacidade da fila por porta (em chunks de <=RX_MAX_READ). ~32 MiB máx/porta;
        # normalmente quase vazia — queue_high_watermark revela enchimento real.
        self.RX_QUEUE_MAXCHUNKS = 8192
        # Limiar de diagnóstico de intervalo entre leituras (NÃO é prova de perda).
        self.READ_GAP_THRESHOLD_MS = 20.0
        self.messages = []        # Ring buffer de mensagens
        self.max_messages = 20000
        self.seq_unwrap_state = {} # {port: full_seq_32bit}
        # Contador de perda por porta: lacunas no nº de sequência (beacon) de cada frame 7B.
        # Usa a seq16 CRUA por porta (independente do realinhamento ao Master) para medir
        # perda real e localizá-la: lado PC (checksum/ressync/fila) vs. upstream (RF/firmware).
        self.port_seq_stats = {}   # {port: {frames, last_seq16, seq_gap_total, csum_resync, ...}}
        # Estado do frame MÍNIMO 0xA6 (16B) por porta: último {module_id, protocolo, seq,
        # dist, TL, TG, ...} descodificado. Aditivo ao 7B, não substitui nada.
        self.mini_frame_state = {}  # {port: {...}}
        # Histórico 16B por módulo (Monitorização UWB, só leitura pela página):
        #   mini_hist   — 1 frame 16B REAL a cada >= MINI_HIST_MIN_DT_S (subamostragem, sem
        #                 interpolação), todos os estados de sync incluídos; ~180 s.
        #   mini_recent — (epoch_host, sync_ok, dist_valid) de TODOS os frames 16B, ~3 s,
        #                 para contagens exatas na janela curta do ranging operacional (F6).
        self.mini_hist = {}         # {node_id: deque[dict]}
        self.mini_recent = {}       # {node_id: deque[(epoch, sync_ok, dist_valid, is_twr)]}
        #   mini_last        — último frame 16B RX (não TWR) por módulo + epochs da última
        #                      confirmação sync_ok=1 e da última distância válida (P5).
        #   mini_sync_events — transições do flag sync e lacunas de telemetria detetadas em
        #                      TODOS os frames 16B RX, com o intervalo [último antes, primeiro depois] (P6).
        self.mini_last = {}
        self.mini_sync_events = deque(maxlen=500)
        self._mini_evt_seq = 0
        # Identidade da sequência de ids (mensagens e eventos): muda em cada arranque do processo
        # (boot) e em cada clear_data(), quando os ids recomeçam. Os clientes que deduplicam por id
        # usam-na para detetar o recomeço e não ignorar os ids novos (mais baixos).
        import uuid
        self._stream_boot = uuid.uuid4().hex[:12]
        self._stream_seq = 0
        self._stream_started_epoch = time.time()
        self.msg_counter = 0
        self.node_states = {}     # {node_id: {role, port, last_seen, last_dist_m, ...}}
        self.ref_distances = {}   # {node_id: ref_dist_m do ultimo TWR calibrado}
        self.last_twr_dist = {}   # {node_id: distancia medida por TWR de ground-truth}
        self.swarm_timeline = SwarmTimelineReconstructor() # Linha temporal unificada do enxame UWB
        self.t0_hardware_us = None  # Origem de tempo do hardware DW3000 do modulo
        self.last_known_tg_us = None
        self.base_tg_us = None
        self.base_tg_epoch = None
        self.connected_ports = []
        # Baud por omissão alinhado com o firmware (460800). O arranque (--baud) também
        # usa 460800; evita o mismatch vestigial de 115200 em connect() sem baud explícito.
        self.baudrate = 460800
        self.sync_period_s = 0.5
        self.sync_period_ms = 500
        self.twr_freq_hz = 2.0
        self.tdoa_target_freq_hz = 0.0  # 0.0 = Taxa máxima física (~550 Hz)
        self.leds_enabled = True
        self.node_leds = {}  # {node_id: bool}
        self.t0_epoch = None
        self.session_recording = False
        self.session_file = None
        self.session_filepath = None
        self.session_start_epoch = 0.0
        self.session_record_count = 0
        # Captura silenciosa da UART (gravação crua byte-a-byte para reprodução fiel)
        self.raw_capture = RawUartCapture() if RawUartCapture is not None else None
        self.last_seq_by_stream = {}
        self.algo_cycle_counter = 0
        self.stream_last_raw_seq = {}
        self.counters = {
            "uart_received": 0,
            "decoded_success": 0,
            "invalid_corrupt": 0,
            "dropped_packets_rf": 0,
            "duplicate_packets": 0,
            "out_of_order_packets": 0,
            "dropped_buffer_full": 0,
            "persisted_disk": 0
        }

        # Estado dinâmico de coordenação e rotação de Master (SwarmLoc E8.40)
        # Fidelidade 1:1 com hardware: não assume Master nem Sucessor até receber pacote UART
        self.master_rotation = {
            "current_master_id": None,
            "prev_master_id": None,
            "next_master_id": None,
            "master_confirmed": False,
            "last_change_epoch": 0,
            "last_change_reason": "A aguardar telemetria UART",
            "active_master_source": "TELEMETRIA_UART",
            # C-R1a: nível de identificação do Master atual e evidência que o originou.
            #   "none"      — sem identificação
            #   "candidate" — inferido de telemetria que não é um anúncio de liderança
            #                 (ex.: linha [TDOA:TX] "emitido por Master"); NÃO confirmado
            #   "confirmed" — anúncio [SWARM:ROLE] recebido do firmware
            "master_identification": "none",
            "master_source": None,
        }

        # Pré-inicializar nós simétricos do enxame SwarmLoc (sem papel fixo pré-assumido)
        self._init_default_swarm_nodes()

    def _init_default_swarm_nodes(self):
        defaults = [
            ("0001", None),
            ("0002", None),
            ("0003", None),
            ("0004", None),
            ("0005", None),
            ("0006", None)
        ]
        for nid, role in defaults:
            self.node_states[nid] = {
                "node_id": nid,
                "role": role,
                "port": "",
                "last_seen": 0,
                "last_dist_m": None,
                "last_tdoa": None,
                "packet_count": 0,
                "is_online": False
            }

    def start_session_recording(self, session_name=None):
        with self.lock:
            if self.session_recording:
                return {"status": "already_recording", "filepath": self.session_filepath, "count": self.session_record_count}
            sessions_dir = os.path.join(DATA_DIR, "live_sessions")
            os.makedirs(sessions_dir, exist_ok=True)
            ts_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            prefix = f"{session_name}_" if session_name else ""
            self.session_filepath = os.path.join(sessions_dir, f"stream_{prefix}{ts_str}.jsonl")
            self.session_file = open(self.session_filepath, "a", encoding="utf-8")
            self.session_recording = True
            self.session_start_epoch = time.time()
            self.session_record_count = 0
            self.add_system_log(f"Gravação de sessão em tempo real iniciada: {os.path.basename(self.session_filepath)}", msg_type="system")
            return {
                "status": "recording_started",
                "filepath": self.session_filepath,
                "filename": os.path.basename(self.session_filepath),
                "start_time": datetime.datetime.now().isoformat()
            }

    def stop_session_recording(self):
        with self.lock:
            if not self.session_recording:
                return {"status": "not_recording"}
            if self.session_file:
                try:
                    self.session_file.flush()
                    self.session_file.close()
                except Exception:
                    pass
                self.session_file = None
            self.session_recording = False
            duration_s = round(time.time() - self.session_start_epoch, 2)
            filepath = self.session_filepath
            count = self.session_record_count
            self.add_system_log(f"Gravação de sessão concluída: {count} registos em {duration_s}s ({os.path.basename(filepath)})", msg_type="system")
            return {
                "status": "recording_stopped",
                "filepath": filepath,
                "filename": os.path.basename(filepath) if filepath else None,
                "count": count,
                "duration_s": duration_s
            }

    def get_session_recording_status(self):
        with self.lock:
            return {
                "is_recording": self.session_recording,
                "filepath": self.session_filepath,
                "filename": os.path.basename(self.session_filepath) if self.session_filepath else None,
                "count": self.session_record_count,
                "duration_s": round(time.time() - self.session_start_epoch, 1) if self.session_recording else 0.0
            }

    # ---- Captura Silenciosa da UART (gravação crua + reprodução fiel) -------
    def start_raw_capture(self, note=None, capture_only=False):
        if self.raw_capture is None:
            return {"status": "error", "message": "Módulo raw_capture indisponível"}
        if not self.active_serials:
            return {"status": "error", "message": "Nenhuma porta UART ligada para capturar"}
        captures_dir = os.path.join(DATA_DIR, "raw_captures")
        ports = list(self.active_serials.keys())
        res = self.raw_capture.start(
            captures_dir,
            ports=ports,
            baud=self.baudrate,
            note=note,
            capture_only=bool(capture_only),
            app_version=CANONICAL_ALGO_VERSION,
        )
        mode = "crua (só receber e guardar)" if capture_only else "crua (em paralelo com a telemetria)"
        self.add_system_log(
            f"Captura silenciosa da UART iniciada [{mode}]: {res.get('filename')} ({len(ports)} portas)",
            msg_type="system",
        )
        return {"status": "capture_started", **res}

    def stop_raw_capture(self):
        if self.raw_capture is None:
            return {"status": "error", "message": "Módulo raw_capture indisponível"}
        res = self.raw_capture.stop()
        if res.get("status") == "capture_stopped":
            self.add_system_log(
                f"Captura silenciosa concluída: {res.get('filename')} "
                f"({res.get('chunks')} chunks, {res.get('bytes')} bytes, {res.get('duration_s')}s)",
                msg_type="system",
            )
        return res

    def get_raw_capture_status(self):
        if self.raw_capture is None:
            return {"is_capturing": False, "available": False}
        st = self.raw_capture.status()
        st["available"] = True
        return st

    def get_available_ports(self):
        ports = []
        try:
            import serial.tools.list_ports
            for p in serial.tools.list_ports.comports():
                hwid = str(p.hwid or "")
                desc = str(p.description or "")
                mfg = str(p.manufacturer or "")
                is_jlink = ("1366" in hwid or "jlink" in desc.lower() or "segger" in mfg.lower())
                ident = MODULE_IDENTITY_CACHE.get(p.device, {})
                ports.append({
                    "port": p.device,
                    "description": desc,
                    "is_jlink": is_jlink,
                    "ident": ident
                })
        except Exception as e:
            print(f"[TELEMETRIA] Erro ao listar portas: {e}")
        return ports

    def connect(self, target_ports=None, baud=460800):
        import serial
        self.baudrate = baud
        avail = self.get_available_ports()
        avail_devs = [p["port"] for p in avail]
        jlink_devs = [p["port"] for p in avail if p["is_jlink"]]

        if not target_ports or target_ports == "all":
            selected = jlink_devs if jlink_devs else avail_devs
        elif isinstance(target_ports, str):
            if "," in target_ports:
                selected = [p.strip() for p in target_ports.split(",") if p.strip()]
            else:
                selected = [target_ports.strip()]
        else:
            selected = list(target_ports)

        success_ports = []
        with self.lock:
            self.running = True
            for port in selected:
                if port in self.active_serials and self.active_serials[port].is_open:
                    success_ports.append(port)
                    continue
                try:
                    ser = serial.Serial()
                    ser.port = port
                    ser.baudrate = baud
                    ser.timeout = 0.05
                    ser.dtr = False
                    ser.rts = False
                    ser.open()

                    # Buffer de receção do SO maior (absorve picos). Nem todos os
                    # drivers/SO suportam -> tratar e registar o valor efetivo.
                    rx_buf_applied = None
                    try:
                        ser.set_buffer_size(rx_size=1024 * 1024)
                        rx_buf_applied = 1024 * 1024
                    except Exception as _be:
                        rx_buf_applied = None  # não suportado neste driver/SO

                    self.active_serials[port] = ser

                    # Métricas de aquisição + fila dedicada por porta (isolamento).
                    acq = self._new_port_acq()
                    acq["rx_buffer_requested"] = 1024 * 1024
                    acq["rx_buffer_applied"] = rx_buf_applied
                    acq["baud"] = baud
                    self.port_acq[port] = acq
                    self.rx_queues[port] = queue.Queue(maxsize=self.RX_QUEUE_MAXCHUNKS)

                    success_ports.append(port)

                    # Associar à porta o nó já cacheado
                    info = MODULE_IDENTITY_CACHE.get(port, {})
                    nid = info.get("node_id")
                    if nid:
                        role = info.get("role", "Master" if nid in ["0001", "1"] else "Slave")
                        self._update_node_state(nid, role=role, port=port)

                    # Enviar pedido de identificação imediato para confirmar nó
                    try:
                        ser.write(b"\r\ni\r\n")
                        ser.flush()
                    except Exception:
                        pass

                    # Processing thread (parsing/estado) ANTES da reader, para que
                    # a fila seja consumida assim que a leitura comece.
                    pt = threading.Thread(target=self._processing_loop, args=(port,), daemon=True)
                    self.processing_threads[port] = pt
                    pt.start()

                    t = threading.Thread(target=self._reader_loop, args=(port, ser), daemon=True)
                    self.reader_threads[port] = t
                    t.start()

                    rxlog = f"{rx_buf_applied//1024} KiB" if rx_buf_applied else "default (não suportado)"
                    self.add_system_log(f"Aquisição {port}: buffer RX {rxlog}, baud {baud}, pipeline reader/processing", msg_type="system")
                except Exception as e:
                    print(f"[TELEMETRIA] Erro ao abrir {port}: {e}")
                    # Se a processing thread chegou a arrancar mas a reader falhou,
                    # liberta-a com a sentinela (evita thread órfã bloqueada em get()).
                    if port in self.processing_threads and port not in self.reader_threads:
                        q = self.rx_queues.get(port)
                        if q is not None:
                            try:
                                q.put_nowait(None)
                            except Exception:
                                pass

            self.connected_ports = list(self.active_serials.keys())

        if success_ports:
            self.add_system_log(f"Ligação estabelecida a {len(success_ports)} porta(s): {', '.join(success_ports)} @ {baud} baud", msg_type="system")
        else:
            self.add_system_log(f"Falha ao conectar às portas solicitadas ({selected}). Verifique se as portas estão livres.", msg_type="err")

        return success_ports

    def disconnect(self, ports=None):
        with self.lock:
            if ports is None:
                to_close = list(self.active_serials.keys())
            elif isinstance(ports, str):
                if "," in ports:
                    to_close = [p.strip() for p in ports.split(",") if p.strip()]
                else:
                    to_close = [ports.strip()]
            else:
                to_close = list(ports)

            for p in to_close:
                ser = self.active_serials.pop(p, None)
                if ser:
                    try:
                        ser.close()
                    except Exception:
                        pass
                # Fechar o serial + remover do active_serials faz o READER sair; é ele
                # que emite a sentinela (após o último enqueue), evitando perda silenciosa.
                # O disconnect NÃO emite sentinela (evitaria a corrida produtor->sentinela).
                self.reader_threads.pop(p, None)
                self.rx_queues.pop(p, None)      # as threads mantêm a sua referência à fila
                self.processing_threads.pop(p, None)

            self.connected_ports = list(self.active_serials.keys())
            if not self.active_serials:
                self.running = False

        # Se todas as portas ficaram desligadas, encerra uma captura em curso
        # para garantir que o ficheiro .swraw é fechado de forma íntegra.
        if not self.active_serials and self.raw_capture is not None and self.raw_capture.active:
            try:
                self.stop_raw_capture()
            except Exception:
                pass

        if to_close:
            self.add_system_log(f"Desconectado de: {', '.join(to_close)}", msg_type="system")
        return True

    def set_simulation_mode(self, enabled=True, scenario="nominal"):
        with self.lock:
            self.master_rotation["simulation_mode"] = enabled
            self.master_rotation["sim_scenario"] = scenario
            return dict(self.master_rotation)

    def step_simulation_rotation(self):
        with self.lock:
            curr = self.master_rotation.get("current_master_id") or "0001"
            prev = curr
            order = ["0001", "0002", "0003", "0004", "0005", "0006"]
            try:
                curr_idx = order.index(curr)
            except ValueError:
                curr_idx = 0
            new_curr = order[(curr_idx + 1) % len(order)]
            new_next = order[(curr_idx + 2) % len(order)]
            self.master_rotation["prev_master_id"] = prev
            self.master_rotation["current_master_id"] = new_curr
            self.master_rotation["next_master_id"] = new_next
            self.master_rotation["last_change_epoch"] = time.time()
            self.master_rotation["last_change_reason"] = "Passo de Simulação"
            return dict(self.master_rotation)

    def clear_data(self):
        with self.lock:
            self.messages = []
            self.msg_counter = 0
            # Os ids das mensagens recomeçam: novo stream_id para os clientes reiniciarem os cursores.
            self._stream_seq = getattr(self, "_stream_seq", 0) + 1
            self._stream_started_epoch = time.time()
            self.t0_epoch = None
            self.t0_hardware_us = None
            self.base_tg_us = None
            self.base_tg_epoch = None
            if hasattr(self, "swarm_timeline") and self.swarm_timeline is not None:
                self.swarm_timeline.reset()
            if hasattr(self, "_tdoa_reconstructors"):
                self._tdoa_reconstructors.clear()
            if hasattr(self, "seq_unwrap_state"):
                self.seq_unwrap_state.clear()
            if hasattr(self, "port_seq_stats"):
                self.port_seq_stats.clear()
            # Reinicia contadores de aquisição preservando config (buffer/baud) e threads vivas.
            if hasattr(self, "port_acq"):
                for p, acq in self.port_acq.items():
                    for k in ("bytes_received", "bytes_enqueued", "bytes_processed",
                              "queue_overflows", "queue_overflow_bytes", "queue_high_watermark",
                              "queue_high_watermark_bytes", "in_waiting_max",
                              "read_gap_over_count", "read_errors", "csum_resync", "resync_bytes"):
                        acq[k] = 0
                    acq["read_gap_max_ms"] = 0.0
            if hasattr(self, "mini_frame_state"):
                self.mini_frame_state.clear()
            if hasattr(self, "mini_hist"):
                self.mini_hist.clear()
            if hasattr(self, "mini_recent"):
                self.mini_recent.clear()
            if hasattr(self, "mini_last"):
                self.mini_last.clear()
            if hasattr(self, "mini_sync_events"):
                self.mini_sync_events.clear()
            if hasattr(self, "last_twr_dist"):
                self.last_twr_dist.clear()
            if hasattr(self, "counters"):
                self.counters = {
                    "uart_received": 0,
                    "decoded_success": 0,
                    "invalid_corrupt": 0,
                    "dropped_packets_rf": 0,
                    "duplicate_packets": 0,
                    "out_of_order_packets": 0,
                    "dropped_buffer_full": 0,
                    "persisted_disk": 0
                }
            for nid, st in self.node_states.items():
                st["twr_ts"] = []
                st["tdoa_ts"] = []
                st["packet_count"] = 0
        self.add_system_log("Histórico de telemetria e linha temporal do enxame reiniciados.", msg_type="system")
        return True

    def send_command(self, cmd_text, target="all"):
        cmd_text = cmd_text.strip()
        if not cmd_text:
            return {"status": "error", "message": "Comando vazio"}

        raw_cmd = (cmd_text + "\r\n").encode("utf-8")
        ports_sent = []

        is_k_cmd = bool(re.match(r"^(?:k|sync)\b", cmd_text, re.I))
        is_f_cmd = bool(re.match(r"^(?:f|freq|rate)\b", cmd_text, re.I))
        m_led = re.match(r"^led(?:\s*=?\s*(on|off|toggle|status|1|0))?$", cmd_text, re.I)

        with self.lock:
            ports_to_write = []
            if target == "all" or (is_k_cmd and target in ["all", "master"]):
                ports_to_write = list(self.active_serials.keys())
            elif target == "master" or (is_f_cmd and target in ["all", "master"]):
                for p in self.active_serials.keys():
                    info = MODULE_IDENTITY_CACHE.get(p, {})
                    if info.get("role", "").lower() == "master" or info.get("node_id") in ["1", "0001", "0x0001"]:
                        ports_to_write.append(p)
                        break
                if not ports_to_write and self.connected_ports:
                    ports_to_write = [self.connected_ports[0]]
            elif target in self.active_serials:
                ports_to_write = [target]
            else:
                try:
                    import serial
                    with serial.Serial(target, self.baudrate, timeout=0.3) as ser:
                        ser.write(raw_cmd)
                        ser.flush()
                        ports_sent.append(target)
                except Exception as e:
                    return {"status": "error", "message": f"Falha ao aceder a {target}: {e}"}

            for p in ports_to_write:
                ser = self.active_serials.get(p)
                if ser and ser.is_open:
                    try:
                        ser.write(raw_cmd)
                        ser.flush()
                        ports_sent.append(p)
                    except Exception as e:
                        print(f"[TELEMETRIA] Erro ao enviar comando para {p}: {e}")

            # Fallback momentâneo para comando LED quando a telemetria Live não está ligada
            if m_led and target == "all" and not ports_to_write:
                avail = self.get_available_ports()
                jlink_devs = [p["port"] for p in avail if p.get("is_jlink")]
                fallback_devs = jlink_devs if jlink_devs else [p["port"] for p in avail]
                for dev in fallback_devs:
                    ser = None
                    try:
                        import serial
                        ser = serial.Serial()
                        ser.port = dev
                        ser.baudrate = self.baudrate
                        ser.timeout = 0.3
                        ser.dtr = False
                        ser.rts = False
                        ser.open()
                        ser.write(raw_cmd)
                        ser.flush()
                        ports_sent.append(dev)
                    except Exception as e:
                        print(f"[TELEMETRIA] Erro ao enviar comando LED para {dev}: {e}")
                    finally:
                        if ser and ser.is_open:
                            try:
                                ser.close()
                            except Exception:
                                pass
                if not ports_sent:
                    return {
                        "status": "error",
                        "message": "Nenhum módulo conectado para controlar os LEDs.",
                        "command": cmd_text,
                        "ports": [],
                        "target": target,
                        "leds_enabled": self.leds_enabled
                    }

        dest_name = "Todos os Módulos" if target == "all" else (f"Master ({', '.join(ports_sent)})" if target == "master" else target)
        self.add_system_log(f"> [CMD] '{cmd_text}' enviado para {dest_name}", msg_type="cmd")

        # Detetar se é comando k para atualizar a frequência/período de sincronismo no motor de telemetria
        m_k = re.match(r"^(?:k|sync)\s*=?\s*([\d\.]+)\s*(s|sec|ms|msec|hz)?$", cmd_text, re.I)
        if m_k:
            val = float(m_k.group(1))
            unit = (m_k.group(2) or "").lower()
            if "ms" in unit:
                ms = int(val)
                s = val / 1000.0
                f_hz = round(1000.0 / ms, 2) if ms > 0 else 0.0
            elif "hz" in unit:
                f_hz = val
                if val <= 0.0:
                    s = 0.0
                    ms = 0
                else:
                    ms = max(10, int(round(1000.0 / val)))
                    s = ms / 1000.0
            else:
                # Unidade padrão: segundos (s)
                s = val
                ms = int(round(val * 1000))
                f_hz = round(1.0 / s, 2) if s > 0 else 0.0
            self.sync_period_s = s
            self.sync_period_ms = ms
            self.twr_freq_hz = f_hz

        # Detetar se é comando f para atualizar a taxa de Beacons TDoA
        m_f = re.match(r"^(?:f|freq|rate)\s*=?\s*(max|auto|[\d\.]+)\s*(hz)?$", cmd_text, re.I)
        if m_f:
            val_str = m_f.group(1).lower()
            if val_str in ("max", "auto", "0"):
                self.tdoa_target_freq_hz = 0.0
            else:
                self.tdoa_target_freq_hz = float(val_str)

        # Atualizar estado esperado dos LEDs dos módulos
        if m_led:
            led_arg = (m_led.group(1) or "").lower()
            with self.lock:
                if led_arg in ("on", "1"):
                    self.leds_enabled = True
                    for k in list(self.node_leds.keys()):
                        self.node_leds[k] = True
                elif led_arg in ("off", "0"):
                    self.leds_enabled = False
                    for k in list(self.node_leds.keys()):
                        self.node_leds[k] = False
                elif led_arg == "toggle":
                    self.leds_enabled = not self.leds_enabled
                    for k in list(self.node_leds.keys()):
                        self.node_leds[k] = self.leds_enabled
        elif cmd_text.lower() == "r":
            with self.lock:
                self.leds_enabled = True
                self.node_leds.clear()

        return {
            "status": "success",
            "command": cmd_text,
            "ports": ports_sent,
            "target": target,
            "sync_period_s": self.sync_period_s,
            "sync_period_ms": self.sync_period_ms,
            "sync_freq_hz": getattr(self, "twr_freq_hz", 2.0),
            "tdoa_target_freq_hz": getattr(self, "tdoa_target_freq_hz", 0.0),
            "leds_enabled": self.leds_enabled
        }

    def add_system_log(self, text, msg_type="system"):
        with self.lock:
            self.msg_counter += 1
            now_epoch = time.time()
            if self.t0_epoch is None:
                self.t0_epoch = now_epoch
            elapsed_s = max(0.0, now_epoch - self.t0_epoch)
            now_str = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            msg = {
                "id": self.msg_counter,
                "time": now_str,
                "epoch": now_epoch,
                "elapsed_s": round(elapsed_s, 2),
                "port": "SYS",
                "node_id": None,
                "role": "System",
                "text": text,
                "type": msg_type,
                "parsed": {},
                "sync_period_s": self.sync_period_s,
                "sync_period_ms": self.sync_period_ms
            }
            self.messages.append(msg)
            if len(self.messages) > self.max_messages + 2000:
                del self.messages[:len(self.messages) - self.max_messages]



    def _new_port_acq(self):
        """Métricas de aquisição por porta (escritas sem lock partilhado: cada campo
        tem um único escritor — reader OU processing — evitando corridas)."""
        return {
            # escritos pela READER thread:
            "bytes_received": 0,        # total lido da porta
            "bytes_enqueued": 0,        # total colocado na fila de processamento
            "queue_overflows": 0,       # chunks descartados por fila cheia (NÃO silencioso)
            "queue_overflow_bytes": 0,  # bytes descartados por overflow (contagem exata)
            "queue_high_watermark": 0,  # ocupação máxima da fila (em chunks)
            "queue_high_watermark_bytes": 0,  # ocupação máxima aproximada em bytes
            "in_waiting_max": 0,        # máx. de bytes pendentes no buffer série do SO
            "read_gap_max_ms": 0.0,     # maior intervalo entre leituras consecutivas
            "read_gap_over_count": 0,   # nº de intervalos > READ_GAP_THRESHOLD_MS
            "read_errors": 0,           # erros de leitura da porta
            "rx_buffer_requested": 0,
            "rx_buffer_applied": None,
            "baud": 0,
            # escritos pela PROCESSING thread:
            "bytes_processed": 0,       # total efetivamente processado (desenfileirado)
            "csum_resync": 0,           # recuperações por checksum (perda de bytes lado PC)
            "resync_bytes": 0,          # bytes descartados na ressincronização do parser
        }

    def _reader_loop(self, port, ser):
        """READER: SÓ lê a porta e enfileira (chunk, t_mono, t_epoch). Sem parsing,
        sem disco, sem self.lock — nunca bloqueia por processamento/HTTP/interface.

        O READER é dono da sentinela de fim-de-stream: emite EXATAMENTE um None na
        fila ao sair (try/finally), SEMPRE depois do seu último enqueue. Isto garante
        ordem FIFO (dados antes da sentinela) e elimina a perda silenciosa no
        disconnect() — o disconnect não emite sentinela (evita corrida produtor)."""
        acq = self.port_acq.get(port)
        q = self.rx_queues.get(port)
        last_read_mono = time.perf_counter()
        overflow_noticed = False
        try:
            while self.running and port in self.active_serials and ser.is_open:
                try:
                    now = time.perf_counter()
                    gap_ms = (now - last_read_mono) * 1000.0
                    last_read_mono = now
                    if acq is not None:
                        if gap_ms > acq["read_gap_max_ms"]:
                            acq["read_gap_max_ms"] = gap_ms
                        if gap_ms > self.READ_GAP_THRESHOLD_MS:
                            acq["read_gap_over_count"] += 1

                    iw = 0
                    try:
                        iw = ser.in_waiting
                    except Exception:
                        iw = 0
                    if acq is not None and iw > acq["in_waiting_max"]:
                        acq["in_waiting_max"] = iw

                    # Drena o buffer do SO em chunks LIMITADOS (RX_MAX_READ) -> tamanho
                    # de chunk previsível. Em repouso (iw==0) bloqueia até 50 ms sem busy-loop.
                    to_read = min(iw, self.RX_MAX_READ) if iw > 0 else 1
                    chunk = ser.read(to_read)
                    if not chunk:
                        continue

                    clen = len(chunk)
                    if acq is not None:
                        acq["bytes_received"] += clen

                    item = (chunk, now, time.time())
                    if q is not None:
                        try:
                            q.put_nowait(item)
                            if acq is not None:
                                acq["bytes_enqueued"] += clen
                                qs = q.qsize()
                                if qs > acq["queue_high_watermark"]:
                                    acq["queue_high_watermark"] = qs
                                    acq["queue_high_watermark_bytes"] = qs * self.RX_MAX_READ
                        except queue.Full:
                            # Overflow EXPLÍCITO e observável (não silencioso): conta
                            # eventos E bytes. Aviso lock-free (print), sem self.lock no reader.
                            if acq is not None:
                                acq["queue_overflows"] += 1
                                acq["queue_overflow_bytes"] += clen
                            if not overflow_noticed:
                                overflow_noticed = True
                                print(f"[TELEMETRIA] Aquisição {port}: fila de processamento cheia "
                                      f"— chunk descartado (overflow). Processamento não acompanha a receção.")
                except Exception as e:
                    if acq is not None:
                        acq["read_errors"] += 1
                    if not self.running or port not in self.active_serials:
                        print(f"[TELEMETRIA] Reader da porta {port} encerrado: {e}")
                        break
                    time.sleep(0.5)
                    try:
                        if not ser.is_open:
                            ser.open()
                    except Exception:
                        time.sleep(0.5)
        finally:
            # Fecha o canal: sentinela best-effort (NÃO bloqueante) após o último
            # enqueue. Se a fila estiver cheia, não bloqueia o reader — o processor
            # termina na mesma pela verificação porta-ausente/engine-parado (ver
            # _processing_loop), pelo que a sentinela nunca é condição necessária.
            if q is not None:
                try:
                    q.put_nowait(None)
                except Exception:
                    pass

    def _processing_loop(self, port):
        """PROCESSING: desenfileira, faz raw-capture (com o carimbo de leitura),
        parsing dos formatos e atualização do estado da app. Uma instância de parser
        por porta (isolamento). Termina quando recebe a sentinela None."""
        parser = BinaryStreamParser()
        q = self.rx_queues.get(port)
        acq = self.port_acq.get(port)
        if q is None:
            return
        while True:
            try:
                # get com timeout: drena os itens pendentes; ao esgotar, decide o fim.
                item = q.get(timeout=0.3)
            except queue.Empty:
                # Fila vazia: só termina se a porta já saiu (reader parou) ou o engine
                # parou -> nessa altura NÃO há mais produção, logo nada fica por processar.
                if (port not in self.active_serials) or (not self.running):
                    break
                continue
            except Exception:
                break
            if item is None:
                break  # sentinela de encerramento (caminho normal)
            try:
                chunk, t_mono, t_epoch = item
                if acq is not None:
                    acq["bytes_processed"] += len(chunk)

                # Captura silenciosa com o carimbo EXATO da leitura (fidelidade total).
                cap = self.raw_capture
                if cap is not None and cap.active:
                    cap.write(port, chunk, t_mono=t_mono, t_epoch=t_epoch)
                    if cap.capture_only:
                        continue  # modo "apenas receber e guardar": sem parsing

                for kind, pitem in parser.feed(chunk):
                    if kind == 'binary':
                        try:
                            self._process_binary_tdoa_frame(port, pitem)
                        except Exception as be:
                            print(f"[TELEMETRIA] Erro ao processar frame binário na porta {port}: {be}")
                    elif kind == 'mini':
                        try:
                            self._process_mini_frame(port, pitem)
                        except Exception as fe:
                            print(f"[TELEMETRIA] Erro ao processar frame mínimo 0xA6 na porta {port}: {fe}")
                    elif kind == 'ascii':
                        try:
                            self._process_line(port, pitem)
                        except Exception as le:
                            print(f"[TELEMETRIA] Erro ao processar linha na porta {port}: {le}")

                # Propaga os contadores byte-a-byte do parser (checksum/ressync = perda
                # lado PC) para a saúde de aquisição desta porta.
                if parser.csum_resyncs or parser.frames_ok or parser.mini_frames_ok:
                    if acq is not None:
                        acq["csum_resync"] = parser.csum_resyncs
                        acq["resync_bytes"] = parser.resync_bytes
                    with self.lock:
                        st = self.port_seq_stats.get(port)
                        if st is None:
                            st = {
                                "frames": 0, "first_seq16": 0, "last_seq16": 0,
                                "seq_gap_total": 0, "gap_events": 0, "max_gap": 0,
                                "seq_regress": 0, "first_mono": time.perf_counter(),
                                "last_mono": time.perf_counter(),
                                "csum_resync": 0, "resync_bytes": 0,
                            }
                            self.port_seq_stats[port] = st
                        st["csum_resync"] = parser.csum_resyncs
                        st["resync_bytes"] = parser.resync_bytes
                        st["mini_frames"] = parser.mini_frames_ok
            except Exception as e:
                print(f"[TELEMETRIA] Processing da porta {port}: erro {e}")

    def _is_master_port(self, port):
        curr_master = self.master_rotation.get("current_master_id")
        nid = MODULE_IDENTITY_CACHE.get(port, {}).get("node_id")
        if nid and curr_master:
            return nid == curr_master
        role = MODULE_IDENTITY_CACHE.get(port, {}).get("role")
        if role:
            return role == "Master"
        return False

    # Limiar de delta de sequência acima do qual um salto NÃO é contado como perda
    # (reconexão, silêncio longo, rollover ou pacote muito fora de ordem → ruído, não perda).
    SEQ_GAP_MAX = 4096

    def _track_port_seq(self, port, seq16):
        """
        Atualiza o contador de lacunas de sequência da porta a partir da seq16 crua do frame.
        Deve ser chamado por frame 7B válido, já sob self.lock (serializado).

        A seq16 é o nº de beacon do enxame; frames consecutivos na mesma porta devem
        incrementar de 1. Um delta > 1 (até SEQ_GAP_MAX) significa frames em falta — soma
        de perda RF + firmware-TX + linha + PC (limite superior). A componente PC/driver é
        isolada à parte pelos contadores de checksum/ressync do parser e da fila de captura.
        """
        now = time.perf_counter()
        st = self.port_seq_stats.get(port)
        if st is None:
            st = {
                "frames": 0, "first_seq16": seq16, "last_seq16": seq16,
                "seq_gap_total": 0, "gap_events": 0, "max_gap": 0, "seq_regress": 0,
                "first_mono": now, "last_mono": now,
                "csum_resync": 0, "resync_bytes": 0,
            }
            self.port_seq_stats[port] = st
            st["frames"] = 1
            st["last_mono"] = now
            return

        prev = st["last_seq16"]
        d = (seq16 - prev) & 0xFFFF   # delta com rollover 0xFFFF→0x0000 natural
        if d == 0:
            st["seq_regress"] += 1            # duplicado
        elif d == 1:
            pass                              # consecutivo perfeito (sem perda)
        elif d <= self.SEQ_GAP_MAX:
            missing = d - 1
            st["seq_gap_total"] += missing
            st["gap_events"] += 1
            if missing > st["max_gap"]:
                st["max_gap"] = missing
        else:
            st["seq_regress"] += 1            # salto enorme / fora de ordem → não é perda

        st["last_seq16"] = seq16
        st["frames"] += 1
        st["last_mono"] = now

    def _build_acquisition_health(self):
        """
        Resumo de saúde da aquisição por porta + veredito de localização da perda.
        Deve ser chamado sob self.lock.

        O veredito assenta APENAS no sinal fiável de perda — a integridade de bytes
        (ressync de checksum + descartes da fila). A `seq16` é um contador GLOBAL de beacon
        amostrado de forma esparsa por porta, por isso `seq_gap_total` mede a esparsidade de
        amostragem (`beacon_sampling_pct`), NÃO perda de dados — fica como campo informativo.

        verdict:
          - "pc"    → há perda de bytes no lado PC/driver (ressync de checksum > 0 ou fila a
                      descartar): o PC/buffer não acompanha → subir buffer/latência ou baud.
          - "clean" → o fluxo de bytes chega íntegro ao PC (0 ressync, 0 descartes). Perda a
                      montante (RF/firmware) NÃO é observável a partir do payload 7B (não há
                      contador de frame por porta), apenas a integridade de bytes o é.
        """
        ports = {}
        agg_frames = agg_gap = agg_csum = 0
        for port, st in self.port_seq_stats.items():
            frames = st.get("frames", 0)
            gap = st.get("seq_gap_total", 0)
            csum = st.get("csum_resync", 0)
            total = frames + gap
            sampling_pct = round(100.0 * gap / total, 3) if total > 0 else 0.0
            dur = st.get("last_mono", 0.0) - st.get("first_mono", 0.0)
            fps = round(frames / dur, 1) if dur > 0.2 else 0.0
            ports[port] = {
                "frames": frames,
                "frames_per_s": fps,
                "seq_gap_total": gap,            # informativo (amostragem do beacon global)
                "beacon_sampling_pct": sampling_pct,  # informativo, NÃO é perda
                "gap_events": st.get("gap_events", 0),
                "max_gap": st.get("max_gap", 0),
                "seq_regress": st.get("seq_regress", 0),
                "csum_resync": csum,            # perda de bytes do lado PC (fiável)
                "resync_bytes": st.get("resync_bytes", 0),
                "pc_side_loss": bool(csum > 0),
                "bytes_ok": bool(csum == 0),
            }
            agg_frames += frames
            agg_gap += gap
            agg_csum += csum

        # Anexa as métricas da pipeline de aquisição (reader/fila/processing) por porta
        # e agrega. Distingue camadas: fila da app (queue_overflows) vs. bytes lado
        # PC/driver (csum_resync) vs. captura em disco (queue_dropped).
        agg_rx = agg_enq = agg_proc = agg_qovf = agg_rerr = 0
        agg_qovf_bytes = 0
        agg_in_wait_max = 0
        agg_read_gap_max = 0.0
        for port, acq in self.port_acq.items():
            entry = ports.get(port)
            csum_p = acq.get("csum_resync", 0)
            if entry is None:
                entry = {
                    "frames": 0, "frames_per_s": 0.0, "seq_gap_total": 0,
                    "beacon_sampling_pct": 0.0, "gap_events": 0, "max_gap": 0,
                    "seq_regress": 0, "csum_resync": csum_p,
                    "resync_bytes": acq.get("resync_bytes", 0),
                    "pc_side_loss": bool(csum_p > 0), "bytes_ok": bool(csum_p == 0),
                }
                ports[port] = entry
            entry["acquisition"] = {
                "bytes_received": acq.get("bytes_received", 0),
                "bytes_enqueued": acq.get("bytes_enqueued", 0),
                "bytes_processed": acq.get("bytes_processed", 0),
                "queue_overflows": acq.get("queue_overflows", 0),
                "queue_overflow_bytes": acq.get("queue_overflow_bytes", 0),
                "queue_high_watermark": acq.get("queue_high_watermark", 0),
                "queue_high_watermark_bytes": acq.get("queue_high_watermark_bytes", 0),
                "in_waiting_max": acq.get("in_waiting_max", 0),
                "read_gap_max_ms": round(acq.get("read_gap_max_ms", 0.0), 2),
                "read_gap_over_count": acq.get("read_gap_over_count", 0),
                "read_errors": acq.get("read_errors", 0),
                "rx_buffer_applied": acq.get("rx_buffer_applied"),
                "rx_buffer_requested": acq.get("rx_buffer_requested", 0),
                "baud": acq.get("baud", 0),
            }
            agg_rx += acq.get("bytes_received", 0)
            agg_enq += acq.get("bytes_enqueued", 0)
            agg_proc += acq.get("bytes_processed", 0)
            agg_qovf += acq.get("queue_overflows", 0)
            agg_qovf_bytes += acq.get("queue_overflow_bytes", 0)
            agg_rerr += acq.get("read_errors", 0)
            if acq.get("in_waiting_max", 0) > agg_in_wait_max:
                agg_in_wait_max = acq.get("in_waiting_max", 0)
            if acq.get("read_gap_max_ms", 0.0) > agg_read_gap_max:
                agg_read_gap_max = acq.get("read_gap_max_ms", 0.0)

        q_drop = 0
        try:
            if self.raw_capture is not None and getattr(self.raw_capture, "active", False):
                q_drop = self.raw_capture.status().get("dropped", 0) or 0
        except Exception:
            q_drop = 0

        agg_total = agg_frames + agg_gap
        agg_sampling_pct = round(100.0 * agg_gap / agg_total, 3) if agg_total > 0 else 0.0
        # Veredito (contrato retrocompatível: "clean"/"pc" — consumido pela UI e testes).
        pc_side = bool(agg_csum > 0 or q_drop > 0 or agg_qovf > 0)
        verdict = "pc" if pc_side else "clean"
        # LOCALIZAÇÃO da camada de perda (campo novo, aditivo). Quando não há sinal
        # fiável, a camada é "none" (não determinada — não se afirma onde ocorreu):
        #   app_queue  -> a fila interna da app transbordou (processamento não acompanha)
        #   pc_bytes   -> perda de bytes no lado PC/driver/link (ressync de checksum)
        #   disk_queue -> a fila de captura em disco descartou
        if agg_qovf > 0:
            loss_layer = "app_queue"
        elif agg_csum > 0:
            loss_layer = "pc_bytes"
        elif q_drop > 0:
            loss_layer = "disk_queue"
        else:
            loss_layer = "none"

        return {
            "ports": ports,
            "frames_total": agg_frames,
            "seq_gap_total": agg_gap,                 # informativo
            "beacon_sampling_pct": agg_sampling_pct,  # informativo, NÃO é perda
            "csum_resync_total": agg_csum,            # perda de bytes do lado PC (fiável)
            "queue_dropped": q_drop,                  # captura em disco (raw_capture)
            # Agregados da pipeline de aquisição:
            "bytes_received_total": agg_rx,
            "bytes_enqueued_total": agg_enq,
            "bytes_processed_total": agg_proc,
            "queue_overflows_total": agg_qovf,        # perda na fila interna da app (eventos)
            "queue_overflow_bytes_total": agg_qovf_bytes,  # bytes descartados por overflow
            "read_errors_total": agg_rerr,
            "in_waiting_max": agg_in_wait_max,
            "read_gap_max_ms": round(agg_read_gap_max, 2),
            "pc_side_loss": pc_side,
            "bytes_ok": bool(agg_csum == 0 and q_drop == 0 and agg_qovf == 0),
            "verdict": verdict,          # "clean" | "pc" (retrocompatível)
            "loss_layer": loss_layer,    # "none" | "app_queue" | "pc_bytes" | "disk_queue"
        }

    # ---- Monitorização UWB: agregado leve, SÓ DE LEITURA, sobre o buffer de mensagens ----
    # Padrões de linhas fixas do firmware (texto recebido; não é estimativa).
    _RE_BETA = re.compile(r"Offset \(Beta\):\s*(-?\d+)\s*ticks\s*\((-?[\d.]+)\s*ms\)")
    _RE_SYNC_ROUND = re.compile(r"Ronda de Sincronizacao #(\d+)")
    _RE_ROLE_EPOCH = re.compile(r"Epoch:\s*(\d+),\s*Ronda:\s*(\d+)")
    _RE_CLOCK_STATE = re.compile(r"Estado do Relogio:\s*(.+)$")
    # uwb_tasks.c: "... | REJEITADO: ToF bruto=%+.3fns <motivo> | Deriva: ..."
    _RE_RX_REJECT = re.compile(r"REJEITADO:\s*ToF bruto=\s*([+\-]?[\d.]+)\s*ns\s+([^|]+?)\s*(?:\||$)")

    # Parâmetros da Monitorização UWB (expostos em `meta` para a página os mostrar).
    ASCII_TS_MAX_ABS_OFFSET_S = 10.0     # |TG−TL| acima disto é implausível (observado: < 1 s)
    ASCII_TS_XCHECK_MAX_DT_S = 1.0       # frame 16B usado na verificação cruzada: <= 1 s (host) da linha
    ASCII_TS_XCHECK_TOL_US = 1_500_000   # tolerância TL/TG ASCII vs 16B extrapolado pelo relógio do host
    ASCII_TS_MONO_TOL_S = 2.0            # |ΔTL − Δt_host| entre linhas ASCII consecutivas aceites
    RANGING_OP_WIN_S = 1.0               # janela do estado do ranging (F6/P3)
    # Critérios DA APLICAÇÃO (não do firmware), configuráveis, expostos em `meta`. Fundamentação
    # (captura real de 74 s, 6 módulos): a fração válida por janela de 1 s é bimodal (< 5 % ou
    # >= 90 % na maioria das janelas) e o intervalo entre frames 16B RX tem p99,9 de 64–73 ms, com
    # lacunas > 0,25 s apenas durante o reinado do próprio módulo como Master.
    TELEMETRY_FRESH_S = 0.25             # P5: telemetria "recente" = último 16B RX há <= 0,25 s
    RANGING_MIN_SYNC_FRAMES = 50         # P3: abaixo disto → amostras insuficientes (~14 % de 360/s)
    RANGING_CONSISTENT_FRAC = 0.90       # P3: fração válida >= 90 % → medições válidas consistentes
    RANGING_REJECTED_FRAC = 0.05         # P3: fração válida < 5 % → medições rejeitadas
    RX16_RATE_WIN_S = 2.0                # janela da taxa RX 16B contada no host (F11)
    MON_MINI_SAMPLES = 75                # amostras 16B devolvidas por pedido (~15 s a 5/s)

    @staticmethod
    def _offset_state(sync_ok, node_id, master_id):
        """
        F2 — estado do offset TG−TL de um frame 16B.
          tg_eq_tl_no_sync — flag sync_ok=0: o firmware faz TG = TL (logger.c); o 0 NÃO é medido.
          master_reference — o módulo é o Master (TG = TL por definição; é a referência).
          measured         — Slave com sync válida: TG−TL é a correção aplicada pelo módulo.
        """
        if not sync_ok:
            return "tg_eq_tl_no_sync"
        if master_id and node_id == master_id:
            return "master_reference"
        return "measured"

    def _rx_outcome(self, text, parsed, is_valid):
        """F8 — desfecho de uma linha [TDOA:RX] a partir do TEXTO recebido do firmware."""
        m = self._RE_RX_REJECT.search(text)
        if m:
            reason = m.group(2).strip()
            tof = float(m.group(1))
            if "antigo" in reason:
                return "rejected_sync_age", tof, reason
            if "fora de" in reason:
                return "rejected_window", tof, reason
            return "rejected_other", tof, reason
        if "aguardar calibracao" in text.lower():
            return "awaiting_calibration", None, None
        if parsed.get("dist_m") is not None and is_valid:
            return "valid", None, None
        return "invalid_backend", None, None

    def _check_ascii_ts(self, s, prev_ok, hist16, eps16=None):
        """
        F1 — plausibilidade de um timestamp ASCII [TL|TG] (as linhas ASCII não têm checksum).
        Não corrige nem descarta: devolve a lista de verificações falhadas.
          abs_offset_gt_10s   — |TG−TL| > 10 s
          tl_non_monotonic    — TL recua face à última linha aceite do mesmo módulo
          tl_jump_vs_host     — |ΔTL − Δt_host| > 2 s face à última linha aceite
          tl_mismatch_16b / tg_mismatch_16b — difere > 1,5 s do frame 16B (com checksum) mais
                                próximo, extrapolado pelo relógio do host
        Devolve (falhas, estado_verificação_cruzada: "ok" | "failed" | "no_16b_reference").
        """
        fails = []
        tl, tg, ep = s["t_local_us"], s["t_global_us"], s["epoch"]
        if abs(tg - tl) > self.ASCII_TS_MAX_ABS_OFFSET_S * 1e6:
            fails.append("abs_offset_gt_10s")
        if prev_ok is not None and ep is not None and prev_ok.get("epoch") is not None:
            d_tl = (tl - prev_ok["t_local_us"]) / 1e6
            d_ep = ep - prev_ok["epoch"]
            if d_tl < -1e-3:
                fails.append("tl_non_monotonic")
            elif abs(d_tl - d_ep) > self.ASCII_TS_MONO_TOL_S:
                fails.append("tl_jump_vs_host")
        xc = "no_16b_reference"
        if hist16 and ep is not None:
            eps = eps16 if eps16 is not None else [h["epoch"] for h in hist16]
            i = bisect.bisect_left(eps, ep)
            best = None
            for j in (i - 1, i):
                if 0 <= j < len(hist16) and abs(hist16[j]["epoch"] - ep) <= self.ASCII_TS_XCHECK_MAX_DT_S:
                    if best is None or abs(hist16[j]["epoch"] - ep) < abs(best["epoch"] - ep):
                        best = hist16[j]
            if best is not None:
                dt_us = (ep - best["epoch"]) * 1e6
                e_tl = self._signed32((int(tl) & 0xFFFFFFFF) - best["tl_us"] - int(round(dt_us)))
                e_tg = self._signed32((int(tg) & 0xFFFFFFFF) - best["tg_us"] - int(round(dt_us)))
                xc = "ok"
                if abs(e_tl) > self.ASCII_TS_XCHECK_TOL_US:
                    fails.append("tl_mismatch_16b"); xc = "failed"
                if abs(e_tg) > self.ASCII_TS_XCHECK_TOL_US:
                    fails.append("tg_mismatch_16b"); xc = "failed"
        return fails, xc

    def _telemetry_state(self, last, now):
        """
        P5 — estado de sincronização com frescura, todas as idades relativas ao MESMO `now`.
          SYNC_CONFIRMED          — último 16B RX recente (<= TELEMETRY_FRESH_S) com sync_ok=1
          SYNC_INVALID            — último 16B RX recente com sync_ok=0
          LAST_SYNCED_NOT_RECENT  — último 16B tinha sync_ok=1 mas não é recente (estado atual desconhecido)
          LAST_INVALID_NOT_RECENT — último 16B tinha sync_ok=0 e não é recente (estado atual desconhecido)
          NO_INFO                 — nenhum frame 16B RX recebido
        """
        age = lambda t: (now - t) if t is not None else None
        if not last:
            return {"state": "NO_INFO", "fresh": False, "fresh_s": self.TELEMETRY_FRESH_S,
                    "last_16b_age_s": None, "last_sync_ok": None, "last_sync1_age_s": None,
                    "last_valid_age_s": None, "last_seq": None, "last_dist_valid": None, "last_dist_m": None}
        a = age(last["epoch"])
        fresh = a <= self.TELEMETRY_FRESH_S
        if fresh:
            state = "SYNC_CONFIRMED" if last["sync_ok"] else "SYNC_INVALID"
        else:
            state = "LAST_SYNCED_NOT_RECENT" if last["sync_ok"] else "LAST_INVALID_NOT_RECENT"
        return {"state": state, "fresh": fresh, "fresh_s": self.TELEMETRY_FRESH_S,
                "last_16b_age_s": a, "last_sync_ok": last["sync_ok"],
                "last_sync1_age_s": age(last.get("sync1_epoch")), "last_valid_age_s": age(last.get("valid_epoch")),
                "last_seq": last.get("seq"), "last_dist_valid": last.get("dist_valid"), "last_dist_m": last.get("dist_m")}

    def _ranging_now(self, recent, now, last=None):
        """
        P3 — estado do ranging (Calc, critérios da aplicação) com TODOS os frames 16B RX (não TWR)
        dos últimos RANGING_OP_WIN_S. Medição válida = flags do próprio frame (Rec).
        Fração válida = n_valid_sync / n_sync, com denominador = frames com sync_ok=1 na janela.
          NO_SAMPLES           — nenhum frame RX na janela (estado desconhecido)
          NOT_RECENT           — há frames na janela mas o último tem > TELEMETRY_FRESH_S (desconhecido)
          AWAITING_SYNC        — último frame com sync_ok=0
          INSUFFICIENT_SAMPLES — sync confirmada, mas < RANGING_MIN_SYNC_FRAMES frames com sync na janela
          VALID_CONSISTENT     — fração válida >= RANGING_CONSISTENT_FRAC
          DEGRADED             — RANGING_REJECTED_FRAC <= fração < RANGING_CONSISTENT_FRAC
          REJECTED             — fração válida < RANGING_REJECTED_FRAC (medições efetivamente rejeitadas)
        """
        lim = now - self.RANGING_OP_WIN_S
        fr = [x for x in recent if x[0] >= lim and not x[3]]
        flags = {"11": 0, "10": 0, "01": 0, "00": 0}
        for x in fr:
            flags[("1" if x[1] else "0") + ("1" if x[2] else "0")] += 1
        n_sync = flags["11"] + flags["10"]
        frac = (flags["11"] / n_sync) if n_sync else None
        tel = self._telemetry_state(last, now)
        out = {"win_s": self.RANGING_OP_WIN_S, "n": len(fr), "n_sync": n_sync,
               "n_valid": flags["11"] + flags["01"], "n_valid_sync": flags["11"],
               "valid_frac": frac, "denominator": "frames 16B RX (não TWR) com sync_ok=1 na janela",
               "flags": flags,
               "last_epoch": fr[-1][0] if fr else None,
               "last_age_s": (now - fr[-1][0]) if fr else tel["last_16b_age_s"],
               "last_sync_ok": fr[-1][1] if fr else None,
               "last_valid_age_s": tel["last_valid_age_s"], "last_sync1_age_s": tel["last_sync1_age_s"]}
        if not fr:
            out["state"] = "NO_SAMPLES"
        elif now - fr[-1][0] > self.TELEMETRY_FRESH_S:
            out["state"] = "NOT_RECENT"
        elif not fr[-1][1]:
            out["state"] = "AWAITING_SYNC"
        elif n_sync < self.RANGING_MIN_SYNC_FRAMES:
            out["state"] = "INSUFFICIENT_SAMPLES"
        elif frac >= self.RANGING_CONSISTENT_FRAC:
            out["state"] = "VALID_CONSISTENT"
        elif frac < self.RANGING_REJECTED_FRAC:
            out["state"] = "REJECTED"
        else:
            out["state"] = "DEGRADED"
        return out

    def _build_uwb_monitor(self):
        """
        Agregado leve para a página de Monitorização UWB (/api/live/uwb_monitor).

        Copia apenas as REFERÊNCIAS sob self.lock e processa FORA do lock, para não
        atrasar as processing threads. Não altera estado, não estima, não interpola:
        devolve contagens na janela do buffer, últimos valores e amostras recebidas, cada
        uma com o `id` da mensagem (ou o epoch, no 16B) para deduplicação no cliente.

        Classes (por node_id = módulo da porta onde a linha/frame chegou):
          rx_bin7   — RX binário 7B por beacon (OWR_SYNC_BINARY_7B, type tdoa).
                      O 7B NÃO transporta o emissor (o src do backend é o Master atual, inferido).
          twr_bin7  — 7B de ronda TWR de sincronização.
          rx_ascii  — linha [TDOA:RX] throttled: emissor RECEBIDO no texto (parsed.src).
          tx_notice — linha [TDOA:TX] do próprio módulo (anúncio de emissão, não é medição).
          twr_ascii — linha [SYNC:TWR] (DS-TWR).
          sync / raw / swarm_role / other.

        Correções da auditoria (ver docstrings dos auxiliares): F1 plausibilidade dos timestamps
        ASCII e série de offset a partir do 16B; F2 estado TG=TL; F6 ranging operacional;
        F7 flags 7B separados; F8 desfecho das linhas RX; F10 referência TWR (`twr_ref_m`);
        F11 frequências por fonte; F12 validade do PDR do firmware.
        """
        with self.lock:
            msgs = list(self.messages)
            mr = dict(self.master_rotation)
            port_of = {nid: st.get("port") for nid, st in self.node_states.items()}
            hist16_all = {nid: list(dq) for nid, dq in getattr(self, "mini_hist", {}).items()}
            recent_all = {nid: list(dq) for nid, dq in getattr(self, "mini_recent", {}).items()}
            last_all = {nid: dict(v) for nid, v in getattr(self, "mini_last", {}).items()}
            sync_events = list(getattr(self, "mini_sync_events", []))[-100:]
        # Referência temporal comum (P5): todas as idades devolvidas usam este `now`.
        now = time.time()
        t_first = (msgs[0].get("epoch") or now) if msgs else now
        t_last = (msgs[-1].get("epoch") or now) if msgs else now
        span = max(1e-3, t_last - t_first)

        node_ids = ["0001", "0002", "0003", "0004", "0005", "0006"]
        nodes = {nid: {
            "port": port_of.get(nid), "counts": {},
            "rx_bin7_valid": 0, "rx_bin7_invalid": 0, "rx_bin7_invalid_status": {},
            "rx_bin7_invalid_reason": {}, "rx_bin7_flags": {"11": 0, "10": 0, "01": 0, "00": 0},
            "seq_delta_hist": {"eq1": 0, "gt1": 0, "le0": 0, "none": 0}, "seq_anomaly": 0,
            "last_rx_bin7": None, "rx_bin7_valid_samples": [],
            "rx_ascii": [], "tx_last": None, "tx_master_lines": [], "ascii_ts": [],
            "drift": [], "beta": [],
            "clock_state": None, "sync_ok_lines": [], "sync_round_last": None,
        } for nid in node_ids}
        roles = []

        for m in msgs:
            nid = m.get("node_id")
            n = nodes.get(nid)
            if n is None:
                continue
            mtype = m.get("type")
            method = m.get("ranging_method")
            text = str(m.get("text") or "")
            p = m.get("parsed") or {}
            mid = m.get("id")
            ep = m.get("epoch")

            if method == "OWR_SYNC_BINARY_7B":
                cls = "rx_bin7" if mtype == "tdoa" else "twr_bin7"
            elif method == "OWR_SYNC_TOF":
                cls = "rx_ascii"
            elif mtype == "tdoa" and "[TDOA:TX" in text:
                cls = "tx_notice"
            elif mtype == "twr":
                cls = "twr_ascii"
            elif mtype in ("sync", "raw", "swarm_role"):
                cls = mtype
            else:
                cls = "other"
            n["counts"][cls] = n["counts"].get(cls, 0) + 1

            if cls == "rx_bin7":
                valid = bool(m.get("is_valid"))
                fs, fd = m.get("fw_sync_ok"), m.get("fw_dist_valid")
                if fs is not None and fd is not None:
                    n["rx_bin7_flags"][("1" if fs else "0") + ("1" if fd else "0")] += 1
                if valid:
                    n["rx_bin7_valid"] += 1
                    n["rx_bin7_valid_samples"].append({
                        "id": mid, "epoch": ep, "dist_m": m.get("dist_m"),
                        "raw_dist_m": m.get("raw_dist_m"), "twr_ref_m": m.get("ref_dist_m")})
                else:
                    n["rx_bin7_invalid"] += 1
                    st = m.get("status") or "?"
                    n["rx_bin7_invalid_status"][st] = n["rx_bin7_invalid_status"].get(st, 0) + 1
                    rs = m.get("invalid_reason") or "?"
                    n["rx_bin7_invalid_reason"][rs] = n["rx_bin7_invalid_reason"].get(rs, 0) + 1
                sd = m.get("seq_delta")
                if sd is None:
                    n["seq_delta_hist"]["none"] += 1
                elif sd == 1:
                    n["seq_delta_hist"]["eq1"] += 1
                elif sd > 1:
                    n["seq_delta_hist"]["gt1"] += 1
                else:
                    n["seq_delta_hist"]["le0"] += 1
                if m.get("seq_anomaly"):
                    n["seq_anomaly"] += 1
                n["last_rx_bin7"] = {
                    "id": mid, "epoch": ep, "seq": m.get("seq"), "seq_raw": m.get("seq_raw"),
                    "valid": valid, "status": m.get("status"), "invalid_reason": m.get("invalid_reason"),
                    "fw_sync_ok": fs, "fw_dist_valid": fd,
                    "dist_m": m.get("dist_m") if valid else None,
                    "raw_dist_m": m.get("raw_dist_m") if valid else None,
                    "twr_ref_m": m.get("ref_dist_m")}
            elif cls == "rx_ascii":
                outcome, tof_raw, reason_txt = self._rx_outcome(text, p, bool(m.get("is_valid")))
                leader = "Origem: LIDER" in text
                valid = outcome == "valid"
                n["rx_ascii"].append({
                    "id": mid, "epoch": ep, "src": p.get("src"), "seq": p.get("seq"),
                    "dist_m": p.get("dist_m") if valid else None,
                    "raw_dist_m": p.get("raw_dist_m") if valid else None,
                    "twr_ref_m": p.get("ref_dist_m"),
                    "valid": valid, "outcome": outcome, "reject_reason_fw": reason_txt,
                    "tof_ns": p.get("tof_ns"), "tof_raw_ns": tof_raw,
                    "drift_ppm": p.get("clock_drift_ppm"),
                    "rf_freq_hw": p.get("rf_freq_hw"), "pdr_pct": p.get("pdr_pct"),
                    "sync_state": p.get("sync_state"), "leader": leader})
                if p.get("clock_drift_ppm") is not None:
                    n["drift"].append({"id": mid, "epoch": ep, "ppm": p.get("clock_drift_ppm"),
                                       "kind": "rx_ascii", "ref": p.get("src") if leader else None})
            elif cls == "tx_notice":
                is_master_line = "emitido por Master" in text
                n["tx_last"] = {"id": mid, "epoch": ep, "seq": p.get("seq"), "emitter": p.get("src"),
                                "is_master_line": is_master_line,
                                "rf_tx_hz": p.get("rf_freq_hw"), "slot": p.get("slot_idx")}
                if is_master_line:
                    n["tx_master_lines"].append({"id": mid, "epoch": ep, "seq": p.get("seq"),
                                                 "emitter": p.get("src"), "rf_tx_hz": p.get("rf_freq_hw"),
                                                 "t_local_us": p.get("t_local_us")})
            elif cls == "twr_ascii":
                if "BEM-SUCEDIDA" in text:
                    n["sync_ok_lines"].append({"id": mid, "epoch": ep, "master": p.get("dst"),
                                               "dist_m": p.get("dist_m")})
                    if p.get("clock_drift_ppm") is not None:
                        n["drift"].append({"id": mid, "epoch": ep, "ppm": p.get("clock_drift_ppm"),
                                           "kind": "twr_sync", "ref": p.get("dst")})
            elif cls == "sync":
                if p.get("clock_drift_ppm") is not None:
                    n["drift"].append({"id": mid, "epoch": ep, "ppm": p.get("clock_drift_ppm"),
                                       "kind": "alpha", "ref": None})
                mround = self._RE_SYNC_ROUND.search(text)
                if mround:
                    n["sync_round_last"] = {"id": mid, "epoch": ep, "round": int(mround.group(1))}
            elif cls == "raw":
                mb = self._RE_BETA.search(text)
                if mb:
                    n["beta"].append({"id": mid, "epoch": ep, "ticks": int(mb.group(1)), "ms": float(mb.group(2))})
                mc = self._RE_CLOCK_STATE.search(text)
                if mc:
                    n["clock_state"] = {"id": mid, "epoch": ep, "text": mc.group(1).strip()}
            elif cls == "swarm_role":
                me = self._RE_ROLE_EPOCH.search(text)
                roles.append({"id": mid, "epoch": ep, "node_id": nid, "port": m.get("port"),
                              "assumed": "assumiu" in text, "ceded": "cedeu" in text,
                              "current_master": p.get("current_master"), "next_master": p.get("next_master"),
                              "swarm_epoch": int(me.group(1)) if me else None,
                              "round": int(me.group(2)) if me else None, "text": text[:220]})

            # Timestamps RECEBIDOS: só linhas ASCII com cabeçalho [TL|TG]. O 7B não transporta
            # timestamps (o backend anexa o último conhecido), por isso fica excluído.
            if text.startswith("[TL:") and cls in ("tx_notice", "rx_ascii", "twr_ascii", "swarm_role"):
                tl = p.get("t_local_us") if p.get("t_local_us") is not None else m.get("t_local_us")
                tg = p.get("t_global_us") if p.get("t_global_us") is not None else m.get("t_global_us")
                if tl is not None and tg is not None:
                    n["ascii_ts"].append({"id": mid, "epoch": ep, "t_local_us": tl, "t_global_us": tg,
                                          "kind": cls, "text": text[:60]})

        rot_epochs = sorted(r["epoch"] for r in roles if r["assumed"] and r["epoch"] is not None)

        def rotation_between(t0, t1):
            if t0 is None or t1 is None:
                return False
            i = bisect.bisect_right(rot_epochs, t0)
            return i < len(rot_epochs) and rot_epochs[i] <= t1

        for nid, n in nodes.items():
            hist16 = hist16_all.get(nid, [])
            recent = recent_all.get(nid, [])

            # F1 — plausibilidade dos timestamps ASCII (nenhuma amostra é removida)
            prev_ok = None
            n_rej = 0
            eps16 = [h["epoch"] for h in hist16]
            for s in n["ascii_ts"]:
                fails, xc = self._check_ascii_ts(s, prev_ok, hist16, eps16)
                s["checks_failed"] = fails
                s["xcheck_16b"] = xc
                s["plausible"] = not fails
                if fails:
                    n_rej += 1
                else:
                    prev_ok = s
            n["ascii_ts_implausible"] = n_rej

            # F12 — validade do PDR do firmware: o fw calcula rx_count / (seq_atual − seq_da_impressão
            # anterior); é inválido se o emissor mudou, se houve rotação, ou se a seq não avançou
            # (o fw mantém então o valor anterior).
            prev = None
            for r in n["rx_ascii"]:
                reasons = []
                if prev is None:
                    reasons.append("no_previous_line_in_window")
                else:
                    if rotation_between(prev["epoch"], r["epoch"]):
                        reasons.append("rotation_between_prints")
                    if prev.get("src") != r.get("src"):
                        reasons.append("emitter_changed")
                    if r.get("seq") is not None and prev.get("seq") is not None and r["seq"] <= prev["seq"]:
                        reasons.append("seq_not_advanced_value_stale")
                r["pdr_check"] = {"valid": None if reasons == ["no_previous_line_in_window"] else not reasons,
                                  "reasons": reasons}
                prev = r

            # F2/F5 — série de offset a partir do 16B (checksum), com estado e Master do reinado
            samples = []
            for h in hist16[-self.MON_MINI_SAMPLES:]:
                stt = self._offset_state(h["sync_ok"], nid, h.get("master_bk"))
                samples.append({
                    "epoch": h["epoch"], "seq": h["seq"], "is_twr": h["is_twr"],
                    "offset_raw_ms": h["offset_ms"],
                    "offset_ms": h["offset_ms"] if stt == "measured" else None,
                    "offset_state": stt, "sync_ok": h["sync_ok"], "dist_valid": h["dist_valid"],
                    "reign_master": h.get("master_bk")})
            n["mini16"] = samples

            # F6 — ranging operacional (janela curta, todos os frames)
            n["ranging_now"] = self._ranging_now(recent, now, last_all.get(nid))
            n["telemetry"] = self._telemetry_state(last_all.get(nid), now)

            # F11 — frequências por fonte
            lim2 = now - self.RX16_RATE_WIN_S
            n_rx16 = sum(1 for x in recent if x[0] >= lim2 and not x[3])
            have_full_win = bool(recent) and recent[0][0] <= lim2
            seq_rate = None
            run = []
            for t in n["tx_master_lines"]:
                if run and (t["emitter"] != run[-1]["emitter"] or rotation_between(run[-1]["epoch"], t["epoch"])
                            or t.get("t_local_us") is None or run[-1].get("t_local_us") is None
                            or t["t_local_us"] <= run[-1]["t_local_us"]
                            or abs((t["t_local_us"] - run[-1]["t_local_us"]) / 1e6 - (t["epoch"] - run[-1]["epoch"])) > self.ASCII_TS_MONO_TOL_S):
                    run = []
                run.append(t)
            if len(run) >= 2 and run[-1]["seq"] is not None and run[0]["seq"] is not None:
                d_tl = (run[-1]["t_local_us"] - run[0]["t_local_us"]) / 1e6
                if d_tl > 0:
                    seq_rate = {"hz": (run[-1]["seq"] - run[0]["seq"]) / d_tl, "n_lines": len(run),
                                "span_s": d_tl, "emitter": run[-1]["emitter"], "epoch": run[-1]["epoch"]}
            last_tx = n["tx_master_lines"][-1] if n["tx_master_lines"] else None
            last_rxf = next((r for r in reversed(n["rx_ascii"]) if r.get("rf_freq_hw") is not None), None)
            n["rates"] = {
                "tx_master_fw": ({"hz": last_tx["rf_tx_hz"], "epoch": last_tx["epoch"], "emitter": last_tx["emitter"]}
                                 if last_tx and last_tx.get("rf_tx_hz") is not None else None),
                "master_seq_advance": seq_rate,
                "rx_fw": ({"hz": last_rxf["rf_freq_hw"], "epoch": last_rxf["epoch"], "src": last_rxf["src"],
                           "pdr_pct": last_rxf.get("pdr_pct"), "pdr_check": last_rxf.get("pdr_check")}
                          if last_rxf else None),
                "rx16_host": {"hz": (n_rx16 / self.RX16_RATE_WIN_S) if have_full_win else None,
                              "n": n_rx16, "win_s": self.RX16_RATE_WIN_S, "full_window": have_full_win},
                "rx7_host_window": {"hz": n["counts"].get("rx_bin7", 0) / span, "win_s": round(span, 3)},
            }
            del n["tx_master_lines"]

        for n in nodes.values():   # só as amostras mais recentes; o cliente acumula por id
            n["rx_bin7_valid_samples"] = n["rx_bin7_valid_samples"][-60:]
            n["rx_ascii"] = n["rx_ascii"][-40:]
            n["ascii_ts"] = n["ascii_ts"][-40:]
            n["drift"] = n["drift"][-40:]
            n["beta"] = n["beta"][-20:]
            n["sync_ok_lines"] = n["sync_ok_lines"][-20:]

        return {
            "server_epoch": now,
            "stream_id": "%s-%d" % (getattr(self, "_stream_boot", "?"), getattr(self, "_stream_seq", 0)),
            "stream_started_epoch": getattr(self, "_stream_started_epoch", None),
            "window": {"t_first": t_first, "t_last": t_last, "span_s": round(span, 3), "n_messages": len(msgs)},
            "master_rotation": mr,
            "nodes": nodes,
            "swarm_role": roles[-50:],
            "sync_events": sync_events,
            "meta": {
                "ranging_op_win_s": self.RANGING_OP_WIN_S,
                "telemetry_fresh_s": self.TELEMETRY_FRESH_S,
                "ranging_min_sync_frames": self.RANGING_MIN_SYNC_FRAMES,
                "ranging_consistent_frac": self.RANGING_CONSISTENT_FRAC,
                "ranging_rejected_frac": self.RANGING_REJECTED_FRAC,
                "criteria_origin": "application (configurable); not firmware properties",
                "rx16_rate_win_s": self.RX16_RATE_WIN_S,
                "mini_hist_min_dt_s": self.MINI_HIST_MIN_DT_S,
                "ascii_ts_max_abs_offset_s": self.ASCII_TS_MAX_ABS_OFFSET_S,
                "ascii_ts_xcheck_max_dt_s": self.ASCII_TS_XCHECK_MAX_DT_S,
                "ascii_ts_xcheck_tol_us": self.ASCII_TS_XCHECK_TOL_US,
                "ascii_ts_mono_tol_s": self.ASCII_TS_MONO_TOL_S,
                "tdoa_window_m": [0.05, 30.0],
                "beta_domain": "DW3000 40-bit counter (wrap ~17.2 s); not comparable with TG-TL",
            },
        }

    def _process_mini_frame(self, port, frame):
        """
        Processa um frame MÍNIMO 0xA6 (BinaryMiniFrame) — aditivo ao 7B.
        Guarda o último estado descodificado por porta: protocolo, tempos medidos (TL/TG),
        sequência, distância e ID do módulo. Não interfere com o pipeline do 7B.
        """
        node_id = "%04X" % (int(frame.module_id) & 0xFFFF)
        with self.lock:
            self.counters["mini_received"] = self.counters.get("mini_received", 0) + 1
            st = self.mini_frame_state.get(port)
            if st is None:
                st = {"count": 0}
                self.mini_frame_state[port] = st
            st.update({
                "port": port,
                "module_id": frame.module_id,
                "node_id": node_id,
                "protocol": "TWR" if frame.is_twr else "TDoA",
                "seq": frame.seq16,
                "dist_mm": frame.dist_mm,
                "dist_m": frame.dist_m,
                "tl_us": frame.tl_us,
                "tg_us": frame.tg_us,
                "valid": frame.is_valid_dist,
                "sync_ok": frame.sync_ok,
                "ts": time.time(),
                "count": st.get("count", 0) + 1,
            })
            self._record_mini_hist(node_id, frame, st["ts"])

    MINI_HIST_MIN_DT_S = 0.2     # subamostragem do histórico 16B (1 frame real a cada >= 200 ms)
    MINI_HIST_MAXLEN = 900       # ~180 s a 5 amostras/s
    MINI_RECENT_MAXLEN = 1200    # >= 3 s a ~360 frames/s

    @staticmethod
    def _signed32(d):
        """Diferença com sinal de dois contadores uint32 (robusta ao wrap de 71,6 min em µs)."""
        return ((int(d) + 0x80000000) & 0xFFFFFFFF) - 0x80000000

    def _track_mini_last(self, node_id, frame, epoch, sync_ok, dist_valid):
        """
        Chamado sob self.lock para CADA frame 16B RX (não TWR).
        P5: guarda o último estado e os epochs da última confirmação sync_ok=1 / distância válida.
        P6: regista, entre dois frames consecutivos do mesmo módulo, (a) mudança do flag sync e/ou
        (b) lacuna > TELEMETRY_FRESH_S. O instante da transição NÃO é conhecido: guarda-se só a
        última observação anterior e a primeira posterior. Uma lacuna (ex.: reinado como Master,
        em que o módulo não recebe beacons) é registada como lacuna, não como perda de sync.
        """
        last = self.mini_last.get(node_id)
        if last is None:
            last = self.mini_last[node_id] = {"sync1_epoch": None, "valid_epoch": None}
        else:
            gap = epoch - last["epoch"]
            changed = last["sync_ok"] != sync_ok
            if changed or gap > self.TELEMETRY_FRESH_S:
                if gap > self.TELEMETRY_FRESH_S:
                    kind = "telemetry_gap"
                else:
                    kind = "sync_lost" if last["sync_ok"] else "sync_recovered"
                self._mini_evt_seq += 1
                self.mini_sync_events.append({
                    "id": self._mini_evt_seq, "node_id": node_id, "kind": kind,
                    "t_before": last["epoch"], "t_after": epoch, "interval_s": gap,
                    "sync_before": last["sync_ok"], "sync_after": sync_ok,
                    "seq_before": last.get("seq"), "seq_after": frame.seq16})
        last.update(epoch=epoch, sync_ok=sync_ok, dist_valid=dist_valid, seq=frame.seq16,
                    dist_m=frame.dist_m if dist_valid else None)
        if sync_ok:
            last["sync1_epoch"] = epoch
        if dist_valid:
            last["valid_epoch"] = epoch

    def _record_mini_hist(self, node_id, frame, epoch):
        """
        Chamado sob self.lock. Guarda frames 16B (com checksum) por módulo para a Monitorização UWB.
        Não altera o estado usado pelo resto do pipeline. Offset = signed32(TG_lo − TL_lo) µs → ms.
        Sem sync válida o firmware faz TG = TL (logger.c), logo o offset 0 desses frames NÃO é um
        offset medido: o estado fica explícito em `offset_state` (F2).
        """
        sync_ok = bool(frame.sync_ok)
        dist_valid = bool(frame.is_valid_dist)
        rec = self.mini_recent.get(node_id)
        if rec is None:
            rec = self.mini_recent[node_id] = deque(maxlen=self.MINI_RECENT_MAXLEN)
        rec.append((epoch, sync_ok, dist_valid, bool(frame.is_twr)))
        if not frame.is_twr:
            self._track_mini_last(node_id, frame, epoch, sync_ok, dist_valid)
        hist = self.mini_hist.get(node_id)
        if hist is None:
            hist = self.mini_hist[node_id] = deque(maxlen=self.MINI_HIST_MAXLEN)
        if hist and (epoch - hist[-1]["epoch"]) < self.MINI_HIST_MIN_DT_S:
            return
        off_us = self._signed32(int(frame.tg_us) - int(frame.tl_us))
        hist.append({
            "epoch": epoch, "seq": frame.seq16, "is_twr": bool(frame.is_twr),
            "tl_us": int(frame.tl_us), "tg_us": int(frame.tg_us),
            "offset_ms": off_us / 1000.0,
            "sync_ok": sync_ok, "dist_valid": dist_valid,
            "dist_m": frame.dist_m if dist_valid else None,
            # Master segundo o backend no instante do frame (inferido de [SWARM:ROLE]).
            "master_bk": self.master_rotation.get("current_master_id"),
        })

    @staticmethod
    def _classify_7b_status(fw_sync_ok, fw_dist_valid, accepted):
        """
        F7 — Classificação de um frame 7B a partir dos flags RECEBIDOS (bit1 sync_ok, bit0 valid_dist).
        Alteração documentada: antes, tudo o que não fosse OK era "AWAITING_SYNC", fundindo
        "sem sincronização" com "sincronizado mas distância rejeitada pelo firmware".
          OK            — aceite (flags 1/1 e dentro do gate [0.05, 30) m do backend)
          SYNC_INVALID  — flag sync_ok = 0 (o firmware não tem modelo de relógio válido/fresco)
          DIST_REJECTED — flag sync_ok = 1 e valid_dist = 0 (o firmware rejeitou: fora de
                          [0.05, 30) m ou sync demasiado antiga — o 7B não diz qual), ou
                          flags 1/1 mas rejeitado pelo gate do backend (invalid_reason distingue).
        Devolve (status, invalid_reason).
        """
        if accepted:
            return "OK", None
        if not fw_sync_ok:
            return "SYNC_INVALID", "fw_sync_flag_0"
        if not fw_dist_valid:
            return "DIST_REJECTED", "fw_dist_flag_0"
        return "DIST_REJECTED", "backend_window_gate"

    def _process_binary_tdoa_frame(self, port, frame):
        # Registar que a porta possui fluxo binário 7B ativo (550 Hz)
        if not hasattr(self, "has_binary_stream"):
            self.has_binary_stream = {}
        self.has_binary_stream[port] = time.time()

        # Desempacotar frame usando o descodificador independente BinaryTdoaFrame
        if isinstance(frame, BinaryTdoaFrame):
            frame_obj = frame
        else:
            frame_obj = decode_binary_tdoa_frame(frame)
            if not frame_obj:
                return

        seq16 = frame_obj.seq16
        dist_m = frame_obj.dist_m
        is_valid_dist = frame_obj.is_valid_dist
        sync_ok = frame_obj.sync_ok
        # Flags RECEBIDOS do firmware, preservados antes do gate do backend (F7).
        fw_sync_ok = bool(frame_obj.sync_ok)
        fw_dist_valid = bool(frame_obj.is_valid_dist)

        # Gating estrito de sanidade fisica: no banco estatico, distancias fora de [0.05, 30.0] m
        # ou medicoes sem sincronismo convergido sao rejeitadas para evitar picos na transicao de lideranca
        if dist_m is not None and (dist_m < 0.05 or dist_m >= 30.0 or not sync_ok):
            is_valid_dist = False

        # Desenrolar sequência de 16 bits para 32 bits contínuos
        # Alinhar à base de 32 bits do Master (fonte única da verdade de sequência do enxame)
        m_master_seq = getattr(self, "swarm_master_seq32", None)
        if m_master_seq is not None:
            # Fórmula analítica sem ramificações: encontra o múltiplo de 64k exato mais próximo do Master
            diff = (seq16 - (m_master_seq & 0xFFFF) + 32768) % 65536 - 32768
            full_seq = max(0, m_master_seq + diff)
        else:
            last_seq = self.seq_unwrap_state.get(port, seq16)
            last_low = last_seq & 0xFFFF
            high = last_seq & ~0xFFFF
            if seq16 < last_low and (last_low - seq16) > 32768:
                high += 0x10000
            elif seq16 > last_low and (seq16 - last_low) > 32768:
                if high >= 0x10000:
                    high -= 0x10000
            full_seq = high | seq16

        self.seq_unwrap_state[port] = full_seq
        if self._is_master_port(port):
            self.swarm_master_seq32 = full_seq

        # Identificar o Slave recetor da porta COM
        curr_master = self.master_rotation.get("current_master_id", "0001")
        ident = MODULE_IDENTITY_CACHE.get(port, {})
        dst = ident.get("node_id")
        if not dst:
            for nid, st in self.node_states.items():
                if st.get("port") == port and nid != curr_master:
                    dst = nid
                    break
        if not dst:
            if port in ("COM6", "COM12"): dst = "0001"
            elif port == "COM5": dst = "0002"
            elif port in ("COM7", "COM11"): dst = "0003"
            elif port == "COM4": dst = "0004"
            elif port == "COM13": dst = "0005"
            elif port == "COM14": dst = "0006"
            else: dst = "0002"

        with self.lock:
            self.msg_counter += 1
            self.counters["uart_received"] = self.counters.get("uart_received", 0) + 1
            # Contador de perda por porta (lacunas de sequência do beacon por frame 7B válido)
            self._track_port_seq(port, seq16)
            now_epoch = time.time()
            if self.t0_epoch is None:
                self.t0_epoch = now_epoch

            # Linha temporal unificada do Enxame UWB (Swarm Master Timeline):
            # Garante que todos os nós que recebem o mesmo Beacon #N do Master partilham
            # o mesmo t_global_us e elapsed_s absoluto, alinhando as curvas perfeitamente no gráfico.
            if not hasattr(self, "swarm_timeline") or self.swarm_timeline is None:
                self.swarm_timeline = SwarmTimelineReconstructor()

            base_tg = getattr(self, "base_tg_us", None) or getattr(self, "t0_hardware_us", None)
            cur_tg_us, elapsed_s = self.swarm_timeline.get_timestamp(full_seq, now_epoch, base_tg)

            # Imunidade física estrita: se cur_tg_us divergir > 2s do tempo de hardware ancorado do Master, fixa no tempo real
            if self.base_tg_us is not None and getattr(self, "base_tg_epoch", None) is not None:
                expected_tg = self.base_tg_us + int(round((now_epoch - self.base_tg_epoch) * 1e6))
                if abs(cur_tg_us - expected_tg) > 2_000_000:
                    cur_tg_us = expected_tg

            self.last_known_tg_us = cur_tg_us
            if not hasattr(self, "port_last_known_tg_us"):
                self.port_last_known_tg_us = {}
            self.port_last_known_tg_us[port] = cur_tg_us

            now_str = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]

            if not hasattr(self, "last_twr_dist"):
                self.last_twr_dist = {}

            is_twr = getattr(frame_obj, "is_twr", False)
            status_7b, invalid_reason_7b = self._classify_7b_status(
                fw_sync_ok, fw_dist_valid, bool(is_valid_dist and sync_ok))
            if is_twr:
                if dist_m is not None and is_valid_dist and 0.05 <= dist_m <= 50.0:
                    self.last_twr_dist[dst] = dist_m
                ref_dist_m = self.last_twr_dist.get(dst, dist_m)
                dist_comp_m = dist_m
                parsed = {
                    "type": "twr",
                    "src": dst,
                    "dst": curr_master,
                    "measurer": dst,
                    "dist_m": dist_m,
                    "raw_dist_m": dist_m,
                    "dist_comp_m": dist_comp_m,
                    "ref_dist_m": ref_dist_m,
                    "seq": full_seq,
                    "is_valid_measurement": (dist_m is not None and is_valid_dist and sync_ok and 0.05 <= dist_m <= 30.0),
                    "mode": "Sync TWR",
                    "ranging_method": "DS_TWR_BINARY_7B",
                    "sync_state": "synchronized" if sync_ok else "awaiting_sync"
                }
                self._update_node_state(
                    dst,
                    role="Slave",
                    port=port,
                    last_dist_m=dist_m,
                    ref_dist_m=ref_dist_m,
                    status=status_7b,
                    mode="Sync TWR",
                    seq=full_seq
                )
            else:
                ref_dist_m = self.last_twr_dist.get(dst)
                dist_comp_m = ref_dist_m if ref_dist_m is not None else dist_m
                subslot = (int(curr_master, 16) & 0x07) if curr_master else 0
                parsed = {
                    "type": "tdoa",
                    "src": curr_master,
                    "dst": dst,
                    "measurer": dst,
                    "beacon_src": curr_master,
                    "dist_m": dist_m,
                    "raw_dist_m": dist_m,
                    "dist_comp_m": dist_comp_m,
                    "ref_dist_m": ref_dist_m,
                    "seq": full_seq,
                    "subslot": subslot,
                    "slot_idx": subslot,
                    "is_valid_measurement": (dist_m is not None and is_valid_dist and sync_ok and 0.05 <= dist_m <= 30.0),
                    "mode": "TDoA",
                    "ranging_method": "OWR_SYNC_BINARY_7B",
                    "sync_state": "synchronized" if sync_ok else "awaiting_sync"
                }
                self._update_node_state(
                    dst,
                    role="Slave",
                    port=port,
                    last_dist_m=dist_m,
                    ref_dist_m=ref_dist_m,
                    status=status_7b,
                    mode="TDoA",
                    seq=full_seq
                )

            msg = {
                "id": self.msg_counter,
                "trial_id": "live",
                "seq": full_seq,
                "seq_raw": seq16,
                "algo_cycle": full_seq,
                "seq_delta": 1,
                "seq_anomaly": None,
                "node_id": dst,
                "peer_id": curr_master,
                "src_addr": f"0x{dst}" if is_twr else f"0x{curr_master}",
                "dst_addr": f"0x{curr_master}" if is_twr else f"0x{dst}",
                "protocol": "Sync TWR" if is_twr else "TDoA",
                "ranging_method": "DS_TWR_BINARY_7B" if is_twr else "OWR_SYNC_BINARY_7B",
                "time": now_str,
                "epoch": now_epoch,
                "t_rx_host_epoch": now_epoch,
                "t_local_us": cur_tg_us,
                "t_global_us": cur_tg_us,
                "distance_m": dist_m,
                "dist_m": dist_m,
                "raw_dist_m": dist_m,
                "dist_comp_m": dist_comp_m,
                "ref_dist_m": ref_dist_m,
                "status": status_7b,
                "is_valid": bool(is_valid_dist and sync_ok),
                # F7: flags recebidos do firmware e motivo da invalidação (classificação do backend)
                "fw_sync_ok": fw_sync_ok,
                "fw_dist_valid": fw_dist_valid,
                "invalid_reason": invalid_reason_7b,
                "provenance": "hardware_uart_binary_7b",
                "elapsed_s": round(elapsed_s, 4),
                "port": port,
                "role": "Slave",
                "text": f"[BIN:7B] Beacon #{full_seq:06d} de Master 0x{curr_master} | Dist: {dist_m:.4f}m" if dist_m is not None else f"[BIN:7B] Beacon #{full_seq:06d} de Master 0x{curr_master} | A aguardar sinc",
                "type": "twr" if is_twr else "tdoa",
                "parsed": parsed,
                "subslot": (int(curr_master, 16) & 0x07) if curr_master else 0,
                "slot_idx": (int(curr_master, 16) & 0x07) if curr_master else 0,
                "sync_period_s": self.sync_period_s,
                "sync_period_ms": self.sync_period_ms
            }

            self.messages.append(msg)
            if len(self.messages) > self.max_messages + 2000:
                dropped = len(self.messages) - self.max_messages
                self.counters["dropped_buffer_full"] = self.counters.get("dropped_buffer_full", 0) + dropped
                del self.messages[:dropped]

    def _process_line(self, port, line):
        with self.lock:
            self.msg_counter += 1
            self.counters["uart_received"] = self.counters.get("uart_received", 0) + 1
            now_epoch = time.time()
            if self.t0_epoch is None:
                self.t0_epoch = now_epoch
            elapsed_s = max(0.0, now_epoch - self.t0_epoch)
            now_str = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            parsed = self._parse_telemetry_line(port, line, now_epoch)
            if not parsed:
                return None

            # Rastrear o Tempo Global do hardware do modulo
            m_hw_ts_hdr = re.search(r"\[TL:\s*([\d\.]+)s\|TG:\s*([\d\.]+)s\]", line)
            hw_tg_us = int(round(float(m_hw_ts_hdr.group(2)) * 1e6)) if m_hw_ts_hdr else None
            hw_tl_us = int(round(float(m_hw_ts_hdr.group(1)) * 1e6)) if m_hw_ts_hdr else None

            # Sincronismo da Linha Temporal Unificada do Enxame (Swarm Master Timeline):
            msg_seq = parsed.get("seq")
            is_master = (self._is_master_port(port) or parsed.get("src") == self.master_rotation.get("current_master_id", "0001") or parsed.get("role") == "Master")

            if hw_tg_us is not None:
                # O hardware DW3000 forneceu diretamente o TG verdadeiro
                # Imunidade a deriva de Slave não sincronizado: se Slave divergir > 5s do Master, fixa na base do Master
                if not is_master and self.base_tg_us is not None and getattr(self, "base_tg_epoch", None) is not None:
                    expected_tg = self.base_tg_us + int(round((now_epoch - self.base_tg_epoch) * 1e6))
                    if abs(hw_tg_us - expected_tg) > 5_000_000:
                        hw_tg_us = expected_tg

                t_glob_us = hw_tg_us
                self.last_known_tg_us = hw_tg_us
                self.last_known_tg_epoch = now_epoch

                if is_master:
                    self.base_tg_us = hw_tg_us
                    self.base_tg_epoch = now_epoch
                    if msg_seq is not None and msg_seq > 100:
                        self.swarm_master_seq32 = msg_seq
                        self.swarm_timeline.set_master_anchor(msg_seq, hw_tg_us)
                elif msg_seq is not None and msg_seq > 100:
                    if getattr(self.swarm_timeline, "t0_seq", None) is None:
                        self.swarm_timeline.set_master_anchor(msg_seq, hw_tg_us)

                if self.t0_hardware_us is None:
                    self.t0_hardware_us = hw_tg_us
                elapsed_s = max(0.0, (hw_tg_us - self.t0_hardware_us) / 1e6)
            elif msg_seq is not None and getattr(self.swarm_timeline, "t0_seq", None) is not None:
                cur_tg_us, swarm_elapsed = self.swarm_timeline.get_timestamp(msg_seq, now_epoch, self.base_tg_us)
                t_glob_us = cur_tg_us
                elapsed_s = swarm_elapsed
            elif hasattr(self, "swarm_timeline") and self.swarm_timeline.last_seq is not None:
                cur_tg_us, swarm_elapsed = self.swarm_timeline.get_current_timestamp(now_epoch)
                t_glob_us = cur_tg_us
                elapsed_s = swarm_elapsed
            elif self.last_known_tg_us is not None and getattr(self, "last_known_tg_epoch", None) is not None:
                dt = max(0.0, now_epoch - self.last_known_tg_epoch)
                t_glob_us = self.last_known_tg_us + int(round(dt * 1e6))
                elapsed_s = max(0.0, now_epoch - self.t0_epoch)
            else:
                t_glob_us = 0
                elapsed_s = max(0.0, now_epoch - self.t0_epoch)

            # Atualizar periodo de sincronismo dinamico se a mensagem contiver
            if parsed.get("sync_period_s") is not None:
                self.sync_period_s = parsed["sync_period_s"]
                self.sync_period_ms = parsed.get("sync_period_ms", int(round(self.sync_period_s * 1000)))

            msg_type = parsed.get("type", "raw")
            dist_val = parsed.get("distance_m") if parsed.get("distance_m") is not None else parsed.get("dist_m")
            raw_dist_val = parsed.get("raw_dist_m") if parsed.get("raw_dist_m") is not None else dist_val
            drift_val = parsed.get("raw_clock_drift_ppm") if parsed.get("raw_clock_drift_ppm") is not None else parsed.get("clock_drift_ppm")
            is_valid = (msg_type not in ["raw", "corrupt"])
            inv_reason = parsed.get("invalidation_reason") if parsed.get("invalidation_reason") else (None if is_valid else "Linha UART em texto livre nao estruturada")

            # Rejeitar medições com distância fora dos limites físicos UWB [0.0, 100.0] m ou deriva fora de [-50.0, 50.0] ppm
            if raw_dist_val is not None and (raw_dist_val < 0.0 or raw_dist_val > 100.0):
                is_valid = False
                inv_reason = f"out_of_physical_bounds ({raw_dist_val} m not in [0.0, 100.0] m)"
            elif drift_val is not None and (math.isnan(drift_val) or math.isinf(drift_val) or abs(drift_val) > 50.0):
                is_valid = False
                inv_reason = f"out_of_bounds_clock_drift ({drift_val} ppm not in [-50.0, 50.0] ppm)"
            elif parsed.get("is_valid_measurement") is False:
                is_valid = False
                if not inv_reason:
                    inv_reason = "incomplete_or_unsynchronized_measurement"

            # Se a porta já possui um fluxo binário 7B de alta frequência ativo (< 2.0s),
            # linhas ASCII de TDoA ([TDOA:RX] / [TDOA:TX]) são logs de diagnóstico da UART e não medições primárias.
            # Marcar is_valid_measurement=False evita duplicar ou contaminar os canais de alta frequência no gráfico.
            last_bin_t = getattr(self, "has_binary_stream", {}).get(port, 0)
            if (now_epoch - last_bin_t) < 2.0 and parsed.get("type") == "tdoa":
                parsed["is_valid_measurement"] = False

            if is_valid:
                self.counters["decoded_success"] = self.counters.get("decoded_success", 0) + 1
            else:
                self.counters["invalid_corrupt"] = self.counters.get("invalid_corrupt", 0) + 1

            # Determinar no e role da mensagem
            ident = MODULE_IDENTITY_CACHE.get(port, {})
            node_id = ident.get("node_id") or parsed.get("node_id")
            if not node_id:
                if parsed.get("type") == "tdoa" and "[TDOA:RX" in line:
                    node_id = parsed.get("dst")
                elif parsed.get("type") == "tdoa" and "[TDOA:TX" in line:
                    node_id = parsed.get("src")
                else:
                    node_id = parsed.get("src")
            if node_id:
                node_id = str(node_id).upper().zfill(4)

            role = ident.get("role") or parsed.get("role")
            if not role:
                if node_id in ["0001", "1"]:
                    role = "Master"
                elif node_id:
                    role = "Slave"
                else:
                    role = ""

            peer_id = parsed.get("dst") or parsed.get("peer")
            if peer_id:
                peer_id = str(peer_id).upper().zfill(4)

            m_hw_ts = re.search(r"\[TL:\s*([\d\.]+)s\|TG:\s*([\d\.]+)s\]", line)
            t_loc_us = int(round(float(m_hw_ts.group(1)) * 1e6)) if m_hw_ts else parsed.get("t_local_us")
            
            # Preservar o t_glob_us estritamente unificado na Swarm Master Timeline
            # (evita desfasamentos de 18000s causados pelo uptime interno de boot de cada escravo)
            if t_glob_us is None:
                if m_hw_ts and (self._is_master_port(port) or self.last_known_tg_us is None):
                    t_glob_us = int(round(float(m_hw_ts.group(2)) * 1e6))
                elif self.last_known_tg_us is not None:
                    t_glob_us = self.last_known_tg_us
                else:
                    t_glob_us = int(round(now_epoch * 1e6))

            if t_glob_us is not None:
                if not hasattr(self, "port_last_known_tg_us"):
                    self.port_last_known_tg_us = {}
                self.port_last_known_tg_us[port] = t_glob_us
            if t_loc_us is not None:
                parsed["t_local_us"] = t_loc_us
                parsed["clock_domain"] = "mcu_nrf52_systick"
            if t_glob_us is not None:
                parsed["t_global_us"] = t_glob_us

            # Rastreio de continuidade e normalização unificada da sequência como Ciclos do Algoritmo
            raw_seq = parsed.get("seq")
            norm_seq = None
            seq_delta = None
            seq_anomaly = None

            if msg_type in ("tdoa", "twr", "sync") and node_id:
                # Com a variável única partilhada no firmware, a sequência é contínua a nível do enxame/nó
                stream_key = node_id
                prev_raw = self.stream_last_raw_seq.get(stream_key)

                if raw_seq is not None:
                    try:
                        raw_int = int(raw_seq)
                        if raw_int == 0 and self.algo_cycle_counter > 10:
                            raw_int = self.algo_cycle_counter + 1
                    except (ValueError, TypeError):
                        raw_int = self.algo_cycle_counter + 1

                    if prev_raw is not None:
                        seq_delta = raw_int - int(prev_raw)
                        if seq_delta == 0:
                            seq_anomaly = "duplicate"
                            self.counters["duplicate_packets"] = self.counters.get("duplicate_packets", 0) + 1
                        elif seq_delta < 0:
                            seq_anomaly = "out_of_order"
                            self.counters["out_of_order_packets"] = self.counters.get("out_of_order_packets", 0) + 1
                        elif seq_delta > 1 and seq_delta < 10000:
                            seq_anomaly = "gap"
                            self.counters["dropped_packets_rf"] = self.counters.get("dropped_packets_rf", 0) + (seq_delta - 1)
                        else:
                            seq_anomaly = "OK"
                    else:
                        seq_anomaly = "OK"

                    self.stream_last_raw_seq[stream_key] = raw_int
                    norm_seq = raw_int
                    self.algo_cycle_counter = max(self.algo_cycle_counter, norm_seq)
                else:
                    self.algo_cycle_counter += 1
                    norm_seq = self.algo_cycle_counter
            elif raw_seq is not None:
                try:
                    norm_seq = int(raw_seq)
                    if norm_seq == 0 and self.algo_cycle_counter > 10:
                        norm_seq = self.algo_cycle_counter + 1
                except (ValueError, TypeError):
                    norm_seq = self.algo_cycle_counter + 1
            else:
                self.algo_cycle_counter = (self.algo_cycle_counter + 1) if self.algo_cycle_counter > 0 else self.msg_counter
                norm_seq = self.algo_cycle_counter

            parsed["seq"] = norm_seq
            parsed["seq_raw"] = raw_seq
            parsed["algo_cycle"] = norm_seq

            # Ajustar src_addr e dst_addr para manter consistência Direcional UWB:
            if msg_type == "tdoa" or parsed.get("type") == "tdoa":
                if "[TDOA:RX" in line:
                    src_s = parsed.get("src") or "0001"
                    dst_s = parsed.get("dst") or node_id or "0002"
                    src_addr = f"0x{str(src_s).upper().zfill(4)}"
                    dst_addr = f"0x{str(dst_s).upper().zfill(4)}"
                    peer_id = str(src_s).upper().zfill(4)
                elif "[TDOA:TX" in line:
                    src_addr = "0x0001"
                    dst_addr = "0x000*"
                    peer_id = "*"
                else:
                    src_addr = f"0x{node_id}" if node_id else "0x0001"
                    dst_addr = f"0x{peer_id}" if (peer_id and peer_id != "*") else peer_id
            else:
                src_addr = f"0x{node_id}" if node_id else None
                dst_addr = f"0x{peer_id}" if (peer_id and peer_id != "*") else peer_id

            msg = {
                "id": self.msg_counter,
                "trial_id": self.session_filepath or "live",
                "seq": norm_seq,
                "seq_raw": raw_seq,
                "algo_cycle": norm_seq,
                "seq_delta": seq_delta,
                "seq_anomaly": seq_anomaly,
                "node_id": node_id,
                "peer_id": peer_id,
                "src_addr": src_addr,
                "dst_addr": dst_addr,
                "protocol": parsed.get("mode") or ("TDoA" if msg_type == "tdoa" else ("Sync TWR" if msg_type == "twr" else "UART")),
                "ranging_method": parsed.get("ranging_method", "DS_TWR" if msg_type == "twr" else None),
                "time": now_str,
                "epoch": now_epoch,
                "t_rx_host_epoch": now_epoch,
                "t_local_us": t_loc_us,
                "t_global_us": t_glob_us,
                "t_local_ms": round(t_loc_us / 1000.0, 3) if t_loc_us is not None else None,
                "t_global_ms": round(t_glob_us / 1000.0, 3) if t_glob_us is not None else None,
                "timestamp_ms": round(t_loc_us / 1000.0, 3) if t_loc_us is not None else round(elapsed_s * 1000.0, 3),
                "clock_domain": "mcu_nrf52_systick" if (t_loc_us is not None) else "host_computer",
                "distance_m": dist_val,
                "dist_m": dist_val,
                "raw_dist_m": raw_dist_val,
                "dist_comp_m": dist_val,
                "tof_ns": parsed.get("tof_ns"),
                "clock_drift_ppm": parsed.get("clock_drift_ppm"),
                "ref_dist_m": parsed.get("ref_dist_m") or dist_val,
                "sync_elapsed_ms": parsed.get("sync_elapsed_ms"),
                "real_error_m": parsed.get("real_error_m"),
                "real_error_rate_mps": parsed.get("real_error_rate_mps"),
                "rssi_dbm": parsed.get("rssi_dbm") if parsed.get("rssi_dbm") is not None else parsed.get("prx_dbm"),
                "fp_rssi_dbm": parsed.get("fp_rssi_dbm") if parsed.get("fp_rssi_dbm") is not None else parsed.get("fp_dbm"),
                "status": "OK" if is_valid else "FAIL",
                "is_valid": is_valid,
                "invalidation_reason": inv_reason,
                "provenance": "hardware_uart",
                "elapsed_s": round(elapsed_s, 6),
                "port": port,
                "role": role,
                "text": line,
                "type": msg_type,
                "subslot": parsed.get("subslot"),
                "slot_idx": parsed.get("slot_idx", parsed.get("subslot")),
                "parsed": parsed,
                "sync_period_s": self.sync_period_s,
                "sync_period_ms": self.sync_period_ms
            }
            self.messages.append(msg)
            if len(self.messages) > self.max_messages + 2000:
                dropped = len(self.messages) - self.max_messages
                self.counters["dropped_buffer_full"] = self.counters.get("dropped_buffer_full", 0) + dropped
                del self.messages[:dropped]

            if self.session_recording and self.session_file:
                try:
                    self.session_file.write(json.dumps(msg, default=str) + "\n")
                    self.session_file.flush()
                    self.session_record_count += 1
                    self.counters["persisted_disk"] = self.counters.get("persisted_disk", 0) + 1
                except Exception:
                    pass

    def _parse_telemetry_line(self, port, line, now_epoch):
        parsed = {"type": "raw"}

        # Extração de timestamps de hardware DW3000 [TL: ...s | TG: ...s]
        m_hw_ts = re.search(r"\[TL:\s*([\d\.]+)s\|TG:\s*([\d\.]+)s\]", line)
        t_loc_us = int(round(float(m_hw_ts.group(1)) * 1e6)) if m_hw_ts else None
        t_glob_us = int(round(float(m_hw_ts.group(2)) * 1e6)) if m_hw_ts else None
        if m_hw_ts:
            parsed["t_local_us"] = t_loc_us
            parsed["t_global_us"] = t_glob_us
            parsed["clock_domain"] = "mcu_nrf52_systick"

        # 0. Deteção de Ronda de Sincronização Periódica Master
        # Ex: [SYNC:TWR ] Ronda de Sincronizacao #14 (Periodo: 10.000 s / 10000 ms | 3 Slaves)
        m_sync_hdr = re.search(r"Ronda de Sincronizacao\s+#?(\d+)\s*\(Periodo:\s*([\d\.]+)\s*s\s*/\s*(\d+)\s*ms", line, re.I)
        if m_sync_hdr:
            rnd_num = int(m_sync_hdr.group(1))
            k_s = float(m_sync_hdr.group(2))
            k_ms = int(m_sync_hdr.group(3))
            self.sync_period_s = k_s
            self.sync_period_ms = k_ms
            parsed = {
                "type": "sync",
                "seq": rnd_num,
                "sync_period_s": k_s,
                "sync_period_ms": k_ms,
                "mode": "Sync TWR"
            }
            ident = MODULE_IDENTITY_CACHE.get(port, {})
            src = ident.get("node_id", "0001").upper().zfill(4)
            self._update_node_state(src, role="Master", leader_evidence="SYNC_ROUND_LINE", port=port, last_seen=now_epoch, sync_period_s=k_s, sync_period_ms=k_ms)
            return parsed

        # Detetar mensagens de configuração de sincronismo:
        # Ex: [SWARMLOC:SYNC] MODO 0 ATIVADO (k = 0 s)...
        # Ex: [SWARMLOC:SYNC] Sincronizacao DESATIVADA (k = 0 s)...
        # Ex: [SWARMLOC:SYNC] Periodo: 0.500 s (500 ms) ou [SWARMLOC:SYNC] Intervalo de sincronizacao atualizado para 0.500 s (500 ms).
        if "modo 0 ativado" in line.lower() or "sincronizacao desativada" in line.lower() or "sync: desativado" in line.lower() or "sync desativado" in line.lower() or "frequencia twr: 0 hz" in line.lower():
            self.sync_period_s = 0.0
            self.sync_period_ms = 0
            self.twr_freq_hz = 0.0
            parsed = {
                "type": "sync_config",
                "sync_period_s": 0.0,
                "sync_period_ms": 0,
                "twr_freq_hz": 0.0
            }
            return parsed

        m_sync_freq = re.search(r"\[SWARMLOC:SYNC\]\s+(?:Frequencia TWR(?:\s+configurada para)?\s*:?)\s*([\d\.]+)\s*Hz(?:\s*\(Periodo:\s*([\d\.]+)\s*s\s*/\s*(\d+)\s*ms\))?", line, re.I)
        if m_sync_freq:
            f_hz = float(m_sync_freq.group(1))
            k_s = float(m_sync_freq.group(2)) if m_sync_freq.group(2) else (1.0 / f_hz if f_hz > 0 else 0.0)
            k_ms = int(m_sync_freq.group(3)) if m_sync_freq.group(3) else int(round(k_s * 1000))
            self.twr_freq_hz = f_hz
            self.sync_period_s = k_s
            self.sync_period_ms = k_ms
            parsed = {
                "type": "sync_config",
                "twr_freq_hz": f_hz,
                "sync_period_s": k_s,
                "sync_period_ms": k_ms
            }
            return parsed

        m_sync_cfg = re.search(r"\[SWARMLOC:SYNC\]\s+(?:Periodo\s*:?|Intervalo de sincronizacao atualizado para\s*:?)\s*([\d\.]+)\s*s\s*(?:\((\d+)\s*ms\))?", line, re.I)
        if m_sync_cfg:
            k_s = float(m_sync_cfg.group(1))
            k_ms = int(m_sync_cfg.group(2)) if m_sync_cfg.group(2) else int(round(k_s * 1000))
            self.sync_period_s = k_s
            self.sync_period_ms = k_ms
            self.twr_freq_hz = round(1.0 / k_s, 2) if k_s > 0 else 0.0
            parsed = {
                "type": "sync_config",
                "twr_freq_hz": self.twr_freq_hz,
                "sync_period_s": k_s,
                "sync_period_ms": k_ms
            }
            return parsed

        # Detetar mensagens de configuração de taxa de Beacons TDoA:
        # Ex: [SWARMLOC:FREQ] Frequencia Beacons TDoA: MAXIMA DO HARDWARE (~550 Hz, Periodo: ~1.8 ms)
        # Ex: [SWARMLOC:FREQ] Frequencia Beacons TDoA configurada para 100 Hz (Periodo: 10.00 ms).
        m_tdoa_freq = re.search(r"\[SWARMLOC:FREQ\]\s+Frequencia Beacons TDoA(?:\s+configurada para)?\s*:?\s*(MAXIMA|[\d\.]+)\s*(?:Hz)?", line, re.I)
        if m_tdoa_freq:
            f_val = m_tdoa_freq.group(1).upper()
            if "MAX" in f_val:
                self.tdoa_target_freq_hz = 0.0
            else:
                self.tdoa_target_freq_hz = float(f_val)
            parsed = {
                "type": "tdoa_freq_config",
                "tdoa_target_freq_hz": self.tdoa_target_freq_hz
            }
            return parsed

        # 0. Transições Dinâmicas de Liderança do Enxame (Rotating Master)
        if "[SWARM:ROLE]" in line:
            m_lead = re.search(r"Node\s+0x([0-9A-Fa-f]+)\s+assumiu\s+LIDERANCA.*?Proximo:\s*0x([0-9A-Fa-f]+)", line, re.I)
            if m_lead:
                curr_id = m_lead.group(1).upper().zfill(4)
                next_id = m_lead.group(2).upper().zfill(4)
                prev_id = self.master_rotation.get("current_master_id")
                if prev_id != curr_id:
                    self.master_rotation["prev_master_id"] = prev_id
                self.master_rotation["current_master_id"] = curr_id
                self.master_rotation["next_master_id"] = next_id
                self.master_rotation["master_confirmed"] = True
                self.master_rotation["master_identification"] = "confirmed"
                self.master_rotation["master_source"] = "SWARM_ROLE"
                self.master_rotation["last_change_epoch"] = int(time.time() * 1000)
                self.master_rotation["last_change_reason"] = "Transição Dinâmica de Liderança (Hardware)"
                self.master_rotation["active_master_source"] = "TELEMETRIA_UART"
                for nid, ns in self.node_states.items():
                    if nid == curr_id:
                        ns["role"] = "Master"
                    else:
                        ns["role"] = "Slave"
                if port in MODULE_IDENTITY_CACHE:
                    MODULE_IDENTITY_CACHE[port]["role"] = "Master" if MODULE_IDENTITY_CACHE[port].get("node_id") == curr_id else "Slave"
                return {"type": "swarm_role", "current_master": curr_id, "next_master": next_id}

            m_cede = re.search(r"Node\s+0x([0-9A-Fa-f]+)\s+cedeu\s+lideranca\s+a\s+Node\s+0x([0-9A-Fa-f]+)", line, re.I)
            if m_cede:
                prev_id = m_cede.group(1).upper().zfill(4)
                curr_id = m_cede.group(2).upper().zfill(4)
                self.master_rotation["prev_master_id"] = prev_id
                self.master_rotation["current_master_id"] = curr_id
                self.master_rotation["next_master_id"] = None
                self.master_rotation["master_confirmed"] = True
                self.master_rotation["master_identification"] = "confirmed"
                self.master_rotation["master_source"] = "SWARM_ROLE"
                self.master_rotation["last_change_epoch"] = int(time.time() * 1000)
                self.master_rotation["last_change_reason"] = "Transição Dinâmica de Liderança (Hardware)"
                for nid, ns in self.node_states.items():
                    if nid == curr_id:
                        ns["role"] = "Master"
                    else:
                        ns["role"] = "Slave"
                for p, mod in MODULE_IDENTITY_CACHE.items():
                    if mod.get("node_id") == curr_id:
                        mod["role"] = "Master"
                    elif mod.get("node_id") == prev_id:
                        mod["role"] = "Slave"
                return {"type": "swarm_role", "current_master": curr_id, "prev_master": prev_id}

            m_watch = re.search(r"Watchdog timeout:\s*Node\s+0x([0-9A-Fa-f]+)\s+assumiu\s+LIDERANCA", line, re.I)
            if m_watch:
                curr_id = m_watch.group(1).upper().zfill(4)
                prev_id = self.master_rotation.get("current_master_id")
                if prev_id != curr_id:
                    self.master_rotation["prev_master_id"] = prev_id
                self.master_rotation["current_master_id"] = curr_id
                self.master_rotation["next_master_id"] = None
                self.master_rotation["master_confirmed"] = True
                self.master_rotation["master_identification"] = "confirmed"
                self.master_rotation["master_source"] = "SWARM_ROLE"
                self.master_rotation["last_change_epoch"] = int(time.time() * 1000)
                self.master_rotation["last_change_reason"] = "Transição Dinâmica de Liderança (Watchdog Eleição)"
                self.master_rotation["active_master_source"] = "TELEMETRIA_UART"
                for nid, ns in self.node_states.items():
                    if nid == curr_id:
                        ns["role"] = "Master"
                    else:
                        ns["role"] = "Slave"
                for p, mod in MODULE_IDENTITY_CACHE.items():
                    if mod.get("node_id") == curr_id:
                        mod["role"] = "Master"
                    else:
                        mod["role"] = "Slave"
                return {"type": "swarm_role", "current_master": curr_id, "next_master": self.master_rotation["next_master_id"]}

        # 0.5 Estado dos LEDs físicos reportado pelo firmware
        m_led_resp = re.search(r"\[SWARMLOC:LED\]\s+NODE:0x([0-9A-Fa-f]+)\s+LEDS:(ON|OFF)", line, re.I)
        if m_led_resp:
            led_nid = m_led_resp.group(1).upper().zfill(4)
            led_on = m_led_resp.group(2).upper() == "ON"
            self.node_leds[led_nid] = led_on
            self.leds_enabled = any(self.node_leds.values())
            return {"type": "led", "node_id": led_nid, "leds_enabled": led_on}

        # 1. Identificação de nó
        m_id = re.search(r"\[SWARMLOC:ID\]\s+NODE:0x([0-9A-Fa-f]+)\s+ROLE:([A-Za-z]+)", line)
        if not m_id:
            m_id = re.search(r"\[SWARMLOC:SLAVES\]\s+Este no e\s+(SLAVE|MASTER)\s+\(0x([0-9A-Fa-f]+)\)", line, re.I)
            if m_id:
                nid = m_id.group(2).upper().zfill(4)
                role = m_id.group(1).capitalize()
                m_id = True
        if m_id and not isinstance(m_id, bool):
            nid = m_id.group(1).upper().zfill(4)
            role = m_id.group(2).capitalize()
        if m_id:
            parsed = {"type": "id", "node_id": nid, "role": role}
            MODULE_IDENTITY_CACHE[port] = {
                "device": port,
                "node_id": nid,
                "role": role,
                "role_hint": f"{role} ({nid})",
                "is_identified": True
            }
            save_module_identity_cache()
            self._update_node_state(nid, role=role, port=port, last_seen=now_epoch,
                                   leader_evidence="SWARMLOC_ID_LINE" if role == "Master" else None)
            return parsed

        # 2. TDoA Beacon RX (Receção passiva de Beacon 1-via nos Slaves)
        # Ex: [TDOA:RX  ] Beacon #007706 de Master 0x0001 | Dist: 0.094m | ToF: +0.31ns | Deriva: -0.84ppm | Sinc: OK (ha 6 s)
        # Ou: [TDOA:RX  ] Beacon #007706 de Master 0x0001 | SINAL DETETADO | A aguardar calibracao TWR aos 10s...
        if "[TDOA:RX" in line:
            m_seq = re.search(r"Beacon\s+#?(\d+)", line, re.I)
            m_mstr = re.search(r"de\s+(?:Master|Node)\s+0x([0-9A-Fa-f]+)", line, re.I)
            m_slot = re.search(r"\((?:Sub)?slot:\s*(\d+)", line, re.I)
            m_d = re.search(r"Dist:\s*([\d\.\-]+)\s*m", line, re.I)
            m_tof = re.search(r"ToF:\s*([\+\-]?[\d\.]+)\s*ns", line, re.I)
            m_drift = re.search(r"Deriva:\s*([\+\-]?[\d\.]+)\s*ppm", line, re.I)
            m_freq = re.search(r"Freq\s*(?:RF)?:\s*([\d\.]+)\s*Hz", line, re.I)
            m_pdr = re.search(r"PDR:\s*([\d\.]+)\s*%", line, re.I)
            rf_freq_hw = float(m_freq.group(1)) if m_freq else None
            pdr_pct = float(m_pdr.group(1)) if m_pdr else None

            seq = int(m_seq.group(1)) if m_seq else None
            src = m_mstr.group(1).upper().zfill(4) if m_mstr else "0001"
            if src not in {"0000", "0001", "0002", "0003", "0004", "0005", "0006"}:
                return None
            subslot = int(m_slot.group(1)) if m_slot else (int(src, 16) & 0x07 if src else 0)

            # Identificar o Slave recetor da porta COM
            ident = MODULE_IDENTITY_CACHE.get(port, {})
            dst = ident.get("node_id")
            if not dst or (dst == src and ident.get("role") != "Slave"):
                for nid, st in self.node_states.items():
                    if st.get("port") == port and nid != src:
                        dst = nid
                        break
            if not dst:
                if port == "COM5": dst = "0002"
                elif port in ("COM7", "COM11"): dst = "0003"
                elif port == "COM4": dst = "0004"
                elif port == "COM13": dst = "0005"
                elif port == "COM14": dst = "0006"
                else: dst = "0002" if src == "0001" else "0001"
            dst = dst.upper().zfill(4)

            dist = float(m_d.group(1)) if m_d else None
            tof = float(m_tof.group(1)) if m_tof else None
            drift = float(m_drift.group(1)) if m_drift else None

            awaiting_sync = ("aguardar calibracao" in line.lower() or "sinal detetado" in line.lower()) and (dist is None)
            out_of_bounds = (dist is not None) and (dist < -20.0 or dist > 100.0)
            drift_invalid = (drift is not None) and (abs(drift) > 50.0)
            valid_drift = drift if (drift is not None and not drift_invalid) else None

            m_elapsed = re.search(r"ha\s*(\d+)\s*ms", line, re.I)
            sync_elapsed_ms = int(m_elapsed.group(1)) if m_elapsed else None

            # Calculo de Erro Real Observado em relacao a referencia TWR calibrada
            ref_dist = self.ref_distances.get(dst)
            if ref_dist is None and dist is not None and not out_of_bounds and (sync_elapsed_ms is not None and sync_elapsed_ms <= 100):
                self.ref_distances[dst] = dist
                ref_dist = dist

            real_error_m = None
            real_error_rate_mps = None
            if dist is not None and not out_of_bounds and ref_dist is not None:
                real_error_m = round(dist - ref_dist, 4)
                if sync_elapsed_ms is not None and sync_elapsed_ms > 0:
                    real_error_rate_mps = round(real_error_m / (sync_elapsed_ms / 1000.0), 3)

            dist_comp = ref_dist if ref_dist is not None else (round(dist - real_error_m, 4) if (dist is not None and real_error_m is not None) else dist)

            parsed = {
                "type": "tdoa",
                "seq": seq,
                "subslot": subslot,
                "slot_idx": subslot,
                "src": src,
                "dst": dst,
                "measurer": dst,
                "beacon_src": src,
                "dist_m": dist if not out_of_bounds else None,
                "raw_dist_m": dist,
                "dist_comp_m": dist_comp if not out_of_bounds else None,
                "tof_ns": tof,
                "tdoa_diff": tof,
                "clock_drift_ppm": valid_drift,
                "raw_clock_drift_ppm": drift,
                "rf_freq_hw": rf_freq_hw,
                "pdr_pct": pdr_pct,
                "ref_dist_m": ref_dist,
                "sync_elapsed_ms": sync_elapsed_ms,
                "real_error_m": real_error_m,
                "real_error_rate_mps": real_error_rate_mps,
                "mode": "TDoA",
                "ranging_method": "OWR_SYNC_TOF",
                "sync_state": "awaiting_sync" if awaiting_sync else ("out_of_bounds" if (out_of_bounds or drift_invalid) else "synchronized"),
                "is_valid_measurement": (not awaiting_sync and not out_of_bounds and not drift_invalid and dist is not None),
                "invalidation_reason": "awaiting_clock_sync" if awaiting_sync else ("out_of_physical_bounds" if out_of_bounds else ("out_of_bounds_clock_drift" if drift_invalid else None))
            }

            valid_dist = dist if (dist is not None and 0.0 <= dist <= 100.0 and not drift_invalid) else None
            t_glob = t_glob_us
            t_loc = t_loc_us
            parsed["t_local_us"] = t_loc_us
            parsed["t_global_us"] = t_glob_us
            if valid_dist is not None:
                self._update_node_state(dst, role="Slave", port=port, last_seen=now_epoch,
                                       last_dist_m=valid_dist, last_tdoa=tof, clock_drift_ppm=valid_drift, mode="TDoA",
                                       t_global_us=t_glob, t_local_us=t_loc, ref_dist_m=ref_dist,
                                       sync_elapsed_ms=sync_elapsed_ms, real_error_m=real_error_m, real_error_rate_mps=real_error_rate_mps)
            else:
                self._update_node_state(dst, role="Slave", port=port, last_seen=now_epoch,
                                       last_tdoa=tof if (not out_of_bounds and not drift_invalid) else None,
                                       clock_drift_ppm=valid_drift if (not out_of_bounds and not awaiting_sync) else None, mode="TDoA",
                                       t_global_us=t_glob, t_local_us=t_loc)
            # C-R1a: o emissor do beacon só é tratado como Master quando a linha o diz
            # ("Origem: LIDER" ou o formato antigo "de Master 0x…"). "Origem: SLAVE" e as linhas
            # sem origem ("a aguardar calibracao") podem vir de um Slave — não afirmar o papel Master.
            if re.search(r"Origem:\s*LIDER", line, re.I):
                self._update_node_state(src, role="Master", leader_evidence="RX_LIDER_LINE",
                                       last_seen=now_epoch, t_global_us=t_glob, t_local_us=t_loc)
            elif re.search(r"de\s+Master\s+0x", line, re.I):
                self._update_node_state(src, role="Master", leader_evidence="RX_MASTER_LINE",
                                       last_seen=now_epoch, t_global_us=t_glob, t_local_us=t_loc)
            else:
                self._update_node_state(src, last_seen=now_epoch, t_global_us=t_glob, t_local_us=t_loc)
            return parsed

        # 3. TDoA Beacon TX (Transmissão de Beacon de 1-via no Master)
        # Ex: [TDOA:TX  ] Beacon #007706 emitido (Broadcast 1-via) | Proximo Sync TWR em 4 s
        if "[TDOA:TX" in line:
            m_seq = re.search(r"Beacon\s+#?(\d+)", line, re.I)
            seq = int(m_seq.group(1)) if m_seq else None
            m_freq = re.search(r"Taxa\s*(?:RF)?:\s*([\d\.]+)\s*Hz", line, re.I)
            rf_freq_hw = float(m_freq.group(1)) if m_freq else None
            m_mstr = re.search(r"(?:Master|Node)\s+0x([0-9A-Fa-f]+)", line, re.I)
            if m_mstr:
                src = m_mstr.group(1).upper().zfill(4)
            else:
                ident = MODULE_IDENTITY_CACHE.get(port, {})
                src = ident.get("node_id", "0001").upper().zfill(4)
            m_slot = re.search(r"\((?:Sub)?slot:\s*(\d+)", line, re.I)
            subslot = int(m_slot.group(1)) if m_slot else (int(src, 16) & 0x07 if src else 0)
            parsed = {
                "type": "tdoa",
                "seq": seq,
                "subslot": subslot,
                "slot_idx": subslot,
                "src": src,
                "dst": "*",
                "mode": "TDoA",
                "rf_freq_hw": rf_freq_hw
            }
            parsed["t_local_us"] = t_loc_us
            parsed["t_global_us"] = t_glob_us
            # C-R1a: só a linha "emitido por Master" é evidência de liderança (candidato, não
            # confirmado). Um beacon "emitido por Node" é de um Slave e não afirma o papel Master.
            if re.search(r"emitido\s+por\s+Master", line, re.I):
                self._update_node_state(src, role="Master", leader_evidence="TX_MASTER_LINE",
                                       port=port, last_seen=now_epoch, mode="TDoA",
                                       t_global_us=t_glob_us, t_local_us=t_loc_us)
            else:
                self._update_node_state(src, port=port, last_seen=now_epoch, mode="TDoA",
                                       t_global_us=t_glob_us, t_local_us=t_loc_us)
            return parsed

        # 4b. Sincronização DS-TWR reportada pelo Slave (quando k > 0)
        # Ex: [TL:19219.7538730s|TG:19252.2160630s] [SYNC:TWR ] #1656660 Sincronizacao com Master 0x0001: BEM-SUCEDIDA! | Dist:   0.6285m | Deriva: +1.233ppm
        m_slv_sync = re.search(r"\[SYNC:TWR\s*\]\s*#?(\d+)?\s*Sincronizacao com Master\s+0x([0-9A-Fa-f]+):?\s*BEM-SUCEDIDA!\s*\|\s*Dist:\s*([\d\.\-]+)\s*m(?:\s*\|\s*Deriva:\s*([\+\-]?[\d\.]+)\s*ppm)?", line, re.I)
        if m_slv_sync and not self._is_master_port(port):
            seq_val = int(m_slv_sync.group(1)) if m_slv_sync.group(1) else None
            mstr_id = m_slv_sync.group(2).upper().zfill(4)
            dist = float(m_slv_sync.group(3))
            drift = float(m_slv_sync.group(4)) if m_slv_sync.group(4) else None
            ident_tmp = MODULE_IDENTITY_CACHE.get(port, {})
            s_id = ident_tmp.get("node_id")
            if not s_id:
                for nid, st in self.node_states.items():
                    if st.get("port") == port and nid != mstr_id:
                        s_id = nid
                        break
            if not s_id:
                s_id = "0001" if port == "COM6" else ("0002" if port == "COM5" else ("0003" if port == "COM7" else "0004"))
            s_id = s_id.upper().zfill(4)
            if 0.0 <= dist <= 100.0:
                self.ref_distances[s_id] = dist
                if not hasattr(self, "last_twr_dist"):
                    self.last_twr_dist = {}
                self.last_twr_dist[s_id] = dist
            parsed = {
                "type": "twr",
                "seq": seq_val,
                "src": s_id,
                "dst": mstr_id,
                "measurer": s_id,
                "dist_m": dist,
                "raw_dist_m": dist,
                "dist_comp_m": dist,
                "ref_dist_m": dist,
                "clock_drift_ppm": drift,
                "raw_clock_drift_ppm": drift,
                "mode": "Sync TWR",
                "ranging_method": "DS_TWR",
                "is_valid_measurement": (0.0 <= dist <= 100.0),
                "t_local_us": t_loc_us,
                "t_global_us": t_glob_us
            }
            self._update_node_state(s_id, port=port, role="Slave", last_seen=now_epoch, last_dist_m=dist,
                                   ref_dist_m=dist, clock_drift_ppm=drift, real_error_m=0.0, real_error_rate_mps=0.0, sync_elapsed_ms=0,
                                   t_global_us=t_glob_us, t_local_us=t_loc_us, mode="Sync TWR")
            self._update_node_state(mstr_id, role="Master", leader_evidence="SYNC_TWR_SLAVE_LINE", last_seen=now_epoch)
            return parsed

        if "Distancia Medida:" in line and not self._is_master_port(port):
            # Ignorado para telemetria primária (já capturado na linha de cabeçalho [SYNC:TWR] com timestamp de hardware exato)
            return None

        if "Deriva (Alpha):" in line and not self._is_master_port(port):
            m_alpha = re.search(r"Deriva\s*\(Alpha\):\s*([\d\.]+)\s*\(\s*([\+\-]?[\d\.]+)\s*ppm\)", line)
            if m_alpha:
                drift = float(m_alpha.group(2))
                ident = MODULE_IDENTITY_CACHE.get(port, {})
                s_id = ident.get("node_id")
                if not s_id:
                    for nid, st in self.node_states.items():
                        if st.get("port") == port and nid != "0001":
                            s_id = nid
                            break
                if not s_id:
                    s_id = "0002" if port == "COM5" else ("0003" if port == "COM7" else ("0004" if port == "COM4" else "0002"))
                s_id = s_id.upper().zfill(4)
                parsed = {
                    "type": "sync",
                    "src": s_id,
                    "dst": "0001",
                    "clock_drift_ppm": drift,
                    "mode": "Sync TWR"
                }
                self._update_node_state(s_id, port=port, role="Slave", last_seen=now_epoch, clock_drift_ppm=drift)
                return parsed

        # 4. Sincronização Master -> Slave (DS-TWR)
        # Ex:   -> Slave 0x0002: Sincronizado OK | Dist:  0.120 m
        m_sync_slave = re.search(r"(?:#(\d+)\s*)?->\s*Slave\s+0x([0-9A-Fa-f]+):?\s*Sincronizado\s+OK\s*\|\s*Dist:\s*([\d\.\-]+)\s*m", line, re.I)
        if m_sync_slave:
            seq_val = int(m_sync_slave.group(1)) if m_sync_slave.group(1) else None
            dst = m_sync_slave.group(2).upper().zfill(4)
            dist = float(m_sync_slave.group(3))
            ident = MODULE_IDENTITY_CACHE.get(port, {})
            src = ident.get("node_id", "0001").upper().zfill(4)

            if 0.0 <= dist <= 100.0:
                self.ref_distances[dst] = dist
                if not hasattr(self, "last_twr_dist"):
                    self.last_twr_dist = {}
                self.last_twr_dist[dst] = dist
            parsed = {
                "type": "twr",
                "src": src,
                "dst": dst,
                "measurer": src,
                "dist_m": dist,
                "raw_dist_m": dist,
                "dist_comp_m": dist,
                "ref_dist_m": dist,
                "seq": seq_val,
                "real_error_m": 0.0,
                "real_error_rate_mps": 0.0,
                "sync_elapsed_ms": 0,
                "mode": "Sync TWR",
                "ranging_method": "DS_TWR",
                "is_valid_measurement": (0.0 <= dist <= 100.0)
            }
            self._update_node_state(dst, role="Slave", last_seen=now_epoch, last_dist_m=dist,
                                   ref_dist_m=dist, real_error_m=0.0, real_error_rate_mps=0.0, sync_elapsed_ms=0,
                                   t_global_us=parsed.get("t_global_us"), t_local_us=parsed.get("t_local_us"), mode="Sync TWR")
            self._update_node_state(src, role="Master", leader_evidence="SYNC_TWR_MASTER_LINE", port=port, last_seen=now_epoch)
            return parsed

        # 5. Formato tabular padrão do logger SwarmLoc:
        # [TL: ...] [TWR:ROUND ] #000042 M01->S02 | ... | d= 1.234m | +1.23ppm
        # [TWR:ROUND] #000042 S02<-M01 | d= 1.234m | +1.23ppm
        if "[TWR:ROUND" in line:
            m_round = re.search(r"#(\d+)\s+([MS][0-9A-Fa-f]+)\s*(?:->|<-)\s*([MS][0-9A-Fa-f]+|\*|\?+)", line)
            m_d = re.search(r"d=\s*([\d\.\-]+)\s*m", line)
            m_drift = re.search(r"([\+\-]?[\d\.]+)\s*ppm", line)
            m_rf = re.search(r"Prx=([\-\d\.]+)\s+Fp=([\-\d\.]+)", line)

            seq = int(m_round.group(1)) if (m_round and m_round.group(1)) else None
            raw_s = m_round.group(2) if m_round else ""
            raw_d = m_round.group(3) if m_round else ""

            if len(raw_s) == 3:
                src = "00" + raw_s[1:].upper()
            else:
                src = raw_s[1:].upper().zfill(4) if len(raw_s) > 1 else "0001"

            if len(raw_d) == 3 and raw_d[0] in "MSms":
                dst = "00" + raw_d[1:].upper()
            elif len(raw_d) > 1 and raw_d[0] in "MSms":
                dst = raw_d[1:].upper().zfill(4)
            else:
                dst = "0002" if src == "0001" else "0001"
            if src not in {"0000", "0001", "0002", "0003", "0004", "0005", "0006"} or dst not in {"0000", "0001", "0002", "0003", "0004", "0005", "0006"}:
                return None

            # NOTA CRÍTICA: DS-TWR é 100% BIDIRECIONAL!
            # M01->S02: Master (0001) mediu distância até Slave 2 (0002) => link 0001->0002
            # S02<-M01: Slave 2 (0002) mediu distância até Master (0001) => link 0002->0001
            # NÃO inverter src e dst! Mantém a proveniência exata de quem calculou a distância.

            dist = float(m_d.group(1)) if m_d else None
            drift = float(m_drift.group(1)) if m_drift else None
            prx = float(m_rf.group(1)) if m_rf else None
            fp = float(m_rf.group(2)) if m_rf else None

            out_of_bounds = (dist is not None) and (dist < -20.0 or dist > 100.0)
            drift_invalid = (drift is not None) and (abs(drift) > 50.0)
            valid_dist = dist if (dist is not None and not out_of_bounds) else None
            valid_drift = drift if (drift is not None and not drift_invalid) else None

            parsed = {
                "type": "twr",
                "seq": seq,
                "src": src,
                "dst": dst,
                "dist_m": valid_dist,
                "raw_dist_m": dist,
                "clock_drift_ppm": valid_drift,
                "raw_clock_drift_ppm": drift,
                "prx_dbm": prx,
                "fp_dbm": fp,
                "t_local_us": t_loc_us,
                "t_global_us": t_glob_us,
                "mode": "TWR",
                "ranging_method": "SS_TWR_CFO" if (self._is_master_port(port) or src == self.master_rotation.get("current_master_id", "0001")) else "DS_TWR_FILTERED",
                "is_valid_measurement": (valid_dist is not None and not drift_invalid),
                "invalidation_reason": "out_of_physical_bounds" if out_of_bounds else ("out_of_bounds_clock_drift" if drift_invalid else None)
            }
            if valid_dist is not None and not drift_invalid:
                is_src_master = (raw_s.startswith("M") or src in ["0000", "0001"] or self.node_states.get(src, {}).get("role") == "Master")
                if is_src_master:
                    # [TWR:ROUND] no Master só é emitido em Modo 0 (k = 0, Puro TWR Contínuo)
                    self.sync_period_s = 0.0
                    self.sync_period_ms = 0
                    # Master é o Hub Coordenador de referência: não atribuir distância própria a si mesmo
                    self._update_node_state(src, port=port, role="Master", leader_evidence="TWR_LEGACY_LINE", last_seen=now_epoch, dst=dst, mode="TWR")
                    self._update_node_state(dst, role="Slave", last_seen=now_epoch, last_dist_m=valid_dist, clock_drift_ppm=valid_drift, mode="TWR")
                else:
                    # Medição direta computada pelo Slave no canal bidirecional DS-TWR
                    self._update_node_state(src, port=port, role="Slave", last_seen=now_epoch, last_dist_m=valid_dist, clock_drift_ppm=valid_drift, mode="TWR")
                    self._update_node_state(dst, role="Master", leader_evidence="TWR_LEGACY_LINE", last_seen=now_epoch)
            return parsed

        # 6. Ranging TWR: [TWR:0x0001->0x0002] DIST: 1.234m
        m_twr = re.search(r"(?:\[TWR:0x([0-9A-Fa-f]+)->0x([0-9A-Fa-f]+)\]|\[TWR\]).*?DIST:\s*([\d\.\-]+)\s*m", line)
        if m_twr:
            src = m_twr.group(1).upper().zfill(4) if m_twr.group(1) else "0001"
            dst = m_twr.group(2).upper().zfill(4) if m_twr.group(2) else ""
            dist = float(m_twr.group(3))
            m_seq = re.search(r"(?:SEQ|#):?\s*#?(\d+)", line, re.I)
            m_drift = re.search(r"(?:DRIFT|PPM):?\s*([\+\-]?[\d\.]+)\s*(?:ppm)?", line, re.I)
            seq = int(m_seq.group(1)) if m_seq else None
            drift = float(m_drift.group(1)) if m_drift else None

            parsed = {
                "type": "twr",
                "src": src,
                "dst": dst,
                "dist_m": dist,
                "seq": seq,
                "clock_drift_ppm": drift,
                "mode": "TWR"
            }
            if src == "0001":
                self._update_node_state(src, port=port, role="Master", leader_evidence="TWR_LEGACY_LINE", last_seen=now_epoch, dst=dst, clock_drift_ppm=drift, mode="TWR")
                if dst:
                    self._update_node_state(dst, role="Slave", last_seen=now_epoch, last_dist_m=dist, clock_drift_ppm=drift, mode="TWR")
            else:
                self._update_node_state(src, port=port, role="Slave", last_seen=now_epoch, last_dist_m=dist, dst=dst, clock_drift_ppm=drift, mode="TWR")
                if dst:
                    self._update_node_state(dst, role="Master", leader_evidence="TWR_LEGACY_LINE", last_seen=now_epoch)
            return parsed

        # 7. Fallback TWR: DIST: X.XXXm
        m_dist = re.search(r"DIST:\s*([\d\.\-]+)\s*m", line)
        if m_dist:
            dist = float(m_dist.group(1))
            ident = MODULE_IDENTITY_CACHE.get(port, {})
            nid = ident.get("node_id", port).upper().zfill(4) if len(ident.get("node_id", "")) <= 4 else ident.get("node_id", port)
            parsed = {"type": "twr", "node_id": nid, "dist_m": dist, "mode": "TWR"}
            if nid == "0001":
                self._update_node_state(nid, port=port, role="Master", leader_evidence="TWR_LEGACY_LINE", last_seen=now_epoch, mode="TWR")
            else:
                self._update_node_state(nid, port=port, role="Slave", last_seen=now_epoch, last_dist_m=dist, mode="TWR")
            return parsed

        # 8. Sincronização / Relógio genérico
        if "[SWARMLOC:SYNC]" in line or "Alpha=" in line:
            m_ms = re.search(r"\((\d+)\s*ms\)", line)
            m_s = re.search(r"([\d\.]+)\s*s", line)
            parsed = {"type": "sync"}
            if m_ms:
                parsed["period_ms"] = int(m_ms.group(1))
            if m_s:
                parsed["period_s"] = float(m_s.group(1))
            return parsed

        # 9. Boot / Reset
        if "SWARMLOC" in line and any(w in line for w in ["BOOT", "START", "INIT", "RESET"]):
            parsed = {"type": "boot"}
            return parsed

        return parsed

    def _update_node_state(self, node_id, leader_evidence=None, **kwargs):
        if not node_id:
            return
        node_id = str(node_id).upper().replace("0X", "").zfill(4) if len(str(node_id)) <= 4 else str(node_id)
        # Rejeitar estritamente nós fantasma fora do catálogo físico de 6 nós (0001..0006), ex: 000E de linha UART truncada
        if node_id not in {"0001", "0002", "0003", "0004", "0005", "0006"}:
            return
        now = time.time()

        # Garantir unicidade: uma porta COM só pode estar associada a 1 único nó ativo
        port_kw = kwargs.get("port")
        if port_kw:
            for oid, ost in list(self.node_states.items()):
                if oid != node_id and ost.get("port") == port_kw:
                    if ost.get("packet_count", 0) <= 2 or oid in ["0000", "0"]:
                        del self.node_states[oid]
                    else:
                        ost["port"] = "" 
        if kwargs.get("last_dist_m") is not None and kwargs.get("last_tdoa") is None:
            try:
                kwargs["last_tdoa"] = round(float(kwargs["last_dist_m"]) / (SPEED_OF_LIGHT * 1e-9), 3)
            except Exception:
                pass
        if node_id not in self.node_states:
            role = kwargs.get("role")
            self.node_states[node_id] = {
                "node_id": node_id,
                "role": role,
                "port": kwargs.get("port", ""),
                "last_seen": kwargs.get("last_seen", now),
                "last_dist_m": kwargs.get("last_dist_m"),
                "last_tdoa": kwargs.get("last_tdoa"),
                "clock_drift_ppm": kwargs.get("clock_drift_ppm"),
                "t_global_us": kwargs.get("t_global_us"),
                "t_local_us": kwargs.get("t_local_us"),
                "ref_dist_m": kwargs.get("ref_dist_m"),
                "sync_elapsed_ms": kwargs.get("sync_elapsed_ms"),
                "real_error_m": kwargs.get("real_error_m"),
                "real_error_rate_mps": kwargs.get("real_error_rate_mps"),
                "mode": kwargs.get("mode", "TDoA/TWR"),
                "packet_count": 1,
                "tdoa_ts": [],
                "twr_ts": [],
                "tdoa_freq_hz": 0.0,
                "twr_freq_hz": 0.0
            }
        else:
            st = self.node_states[node_id]
            st["last_seen"] = kwargs.get("last_seen", now)
            st["packet_count"] = st.get("packet_count", 0) + 1
            for k, v in kwargs.items():
                if v is not None:
                    st[k] = v
        st = self.node_states[node_id]
        # FIDELIDADE ESTRITA: O papel (role) e o Master so sao alterados quando
        # explicitamente reportados pelo hardware via mensagens UART dedicadas ([SWARM:ROLE] ou ID).
        # Nao deduzir rotacoes nem inventar transicoes de lideranca com base em respostas TWR/TDoA.
        if kwargs.get('role') == 'Master':
            st['role'] = 'Master'
            curr_m = self.master_rotation.get('current_master_id')
            if curr_m is None and leader_evidence:
                # C-R1a: sem anúncio [SWARM:ROLE] a liderança é apenas um CANDIDATO (inferido),
                # nunca confirmada. Só os ramos [SWARM:ROLE] fazem master_confirmed = True.
                # Sem evidência explícita (ex.: papel guardado em cache de uma sessão anterior,
                # associado à porta no connect) não se cria candidato.
                self.master_rotation['current_master_id'] = node_id
                self.master_rotation['master_confirmed'] = False
                self.master_rotation['master_identification'] = 'candidate'
                self.master_rotation['master_source'] = leader_evidence
                self.master_rotation['last_change_epoch'] = int(now * 1000)
                self.master_rotation['last_change_reason'] = 'Candidato inferido de telemetria (a aguardar [SWARM:ROLE])'
        elif kwargs.get('role') == 'Slave':
            st['role'] = 'Slave'
        mode = kwargs.get("mode") or st.get("mode", "")
        if "tdoa_ts" not in st: st["tdoa_ts"] = []
        if "twr_ts" not in st: st["twr_ts"] = []

        if mode == "TDoA":
            ts_list = st["tdoa_ts"]
            ts_list.append(now)
            cutoff = now - 3.0
            if ts_list[0] < cutoff:
                cut = bisect.bisect_left(ts_list, cutoff)
                if cut > 0:
                    del ts_list[:cut]
            if len(ts_list) > 1:
                dt_span = ts_list[-1] - ts_list[0]
                if dt_span > 1e-4:
                    st["tdoa_freq_hz"] = round((len(ts_list) - 1) / dt_span, 1)
        elif mode in ["TWR", "Sync TWR"]:
            ts_list = st["twr_ts"]
            ts_list.append(now)
            cutoff = now - 10.0
            if ts_list[0] < cutoff:
                cut = bisect.bisect_left(ts_list, cutoff)
                if cut > 0:
                    del ts_list[:cut]
            if len(ts_list) > 1:
                dt_span = ts_list[-1] - ts_list[0]
                if dt_span > 1e-4:
                    st["twr_freq_hz"] = round((len(ts_list) - 1) / dt_span, 1)

    def get_status(self, since_id=0):
        with self.lock:
            # Purgar qualquer nó fantasma fora do catálogo {0001..0006} (ex: 0000, 000E)
            for ghost_id in [k for k in list(self.node_states.keys()) if k not in {"0001", "0002", "0003", "0004", "0005", "0006"}]:
                del self.node_states[ghost_id]

            msgs_rev = []
            for m in reversed(self.messages):
                if m["id"] > since_id:
                    msgs_rev.append(m)
                else:
                    break
            msgs_rev.reverse()
            msgs = msgs_rev
            now = time.time()
            nodes_copy = {}

            # Cálculo de Frequência Real Observada no canal Série (varredura rápida pela cauda)
            cutoff_2s = now - 2.0
            cutoff_3s = now - 3.0
            recent_2s_rev = []
            recent_3s_rev = []
            for m in reversed(self.messages):
                ep = m.get("epoch", 0)
                if ep < cutoff_3s:
                    break
                recent_3s_rev.append(m)
                if ep >= cutoff_2s:
                    recent_2s_rev.append(m)
            recent_3s_rev.reverse()
            recent_2s_rev.reverse()
            recent_2s = recent_2s_rev
            recent_3s = recent_3s_rev
            tdoa_recent = [m for m in recent_2s if m.get("type") == "tdoa" or "[TDOA:RX" in m.get("text", "")]
            twr_recent = [m for m in recent_2s if m.get("type") == "twr" or "Sincronizado OK" in m.get("text", "") or "[TWR" in m.get("text", "")]

            # Medição dinâmica da Taxa Física Real de Rádio dos módulos sem limites artificiais
            radio_phy_freq_hz = None
            f_rf_by_node = {}
            f_rf_domain_by_node = {}

            active_proto_type = "twr" if self.sync_period_s == 0 else "tdoa"

            # Calcular taxa RF por nó via avanço de contadores de sequência over-the-air (d_seq / dt)
            # Prioriza o domínio temporal de hardware do MCU (t_local_us) sobre o tempo de chegada ao PC (epoch).
            for nid in sorted(set(["0001", "0002", "0003", "0004", "0005", "0006"]).union(k for k in self.node_states.keys() if k != "0000")):
                n_msgs = [
                    m for m in recent_3s
                    if m.get("node_id") == nid and m.get("seq") is not None and m.get("type") == active_proto_type
                ]
                if len(n_msgs) < 2:
                    n_msgs = [m for m in recent_3s if m.get("node_id") == nid and m.get("seq") is not None]

                # Isolar segmento monotónico mais recente caso tenha ocorrido reinício de contador seq
                if len(n_msgs) >= 2:
                    mono_start = 0
                    for k_idx in range(1, len(n_msgs)):
                        if n_msgs[k_idx]["seq"] < n_msgs[k_idx - 1]["seq"]:
                            mono_start = k_idx
                    n_msgs = n_msgs[mono_start:]

                if len(n_msgs) >= 2:
                    seq_span = n_msgs[-1]["seq"] - n_msgs[0]["seq"]
                    t0_hw = n_msgs[0].get("t_local_us")
                    t1_hw = n_msgs[-1].get("t_local_us")
                    if t0_hw is not None and t1_hw is not None and t1_hw > t0_hw:
                        t_span = (t1_hw - t0_hw) / 1e6
                        domain = "mcu_nrf52_systick"
                    else:
                        t_span = n_msgs[-1]["epoch"] - n_msgs[0]["epoch"]
                        domain = "host_computer"

                    hw_freq = n_msgs[-1].get("parsed", {}).get("rf_freq_hw") or n_msgs[-1].get("rf_freq_hw")
                    if hw_freq and 0 < hw_freq <= 2500.0:
                        calc_rate = round(hw_freq, 1)
                        f_rf_by_node[nid] = calc_rate
                        f_rf_domain_by_node[nid] = "mcu_rf_hardware_timer"
                        if radio_phy_freq_hz is None or calc_rate > radio_phy_freq_hz:
                            radio_phy_freq_hz = calc_rate
                    elif t_span >= 0.15 and len(n_msgs) >= 2:
                        if seq_span is not None and 0 < seq_span <= (t_span * 2500.0):
                            num_events = seq_span
                        else:
                            num_events = len(n_msgs) - 1
                        calc_rate = round(min(num_events / t_span, 2500.0), 1)
                        f_rf_by_node[nid] = calc_rate
                        f_rf_domain_by_node[nid] = domain
                        if radio_phy_freq_hz is None or calc_rate > radio_phy_freq_hz:
                            radio_phy_freq_hz = calc_rate

            f_phy_configured_hz = radio_phy_freq_hz if radio_phy_freq_hz is not None else 250.0
            f_host_rx_hz = round(len(recent_2s) / 2.0, 1) if recent_2s else 0.0
            f_protocol_sync_hz = (
                radio_phy_freq_hz if self.sync_period_s == 0
                else (round(1.0 / self.sync_period_s, 2) if (self.sync_period_s and self.sync_period_s > 0) else None)
            )

            if self.sync_period_s == 0:
                tdoa_obs_hz = 0.0
                twr_obs_hz = radio_phy_freq_hz or (round(len(twr_recent) / 2.0, 1) if twr_recent else (0.0 if bool(self.active_serials) else None))
            elif self.sync_period_s is not None and self.sync_period_s > 0:
                tdoa_obs_hz = radio_phy_freq_hz or (round(len(tdoa_recent) / 2.0, 1) if recent_2s else 0.0)
                twr_obs_hz = round(1.0 / self.sync_period_s, 2)
            else:
                tdoa_obs_hz = radio_phy_freq_hz or (round(len(tdoa_recent) / 2.0, 1) if recent_2s else 0.0)
                twr_obs_hz = radio_phy_freq_hz or (round(len(twr_recent) / 2.0, 1) if recent_2s else 0.0)

            for nid, st in self.node_states.items():
                item = dict(st)
                item.pop("tdoa_ts", None)
                item.pop("twr_ts", None)
                last_seen = item.get("last_seen", 0) or 0
                dt = now - last_seen
                is_conn = bool(self.active_serials)
                item["is_online"] = (dt < 4.5 and last_seen > 0 and is_conn)
                item["dt_sec"] = round(dt, 1) if last_seen > 0 else None

                # Estado observável de comunicação (nunca afirma estado energético do hardware sem telemetria)
                if last_seen <= 0:
                    comm_state_code = "NO_DATA_SESSION"
                    comm_state_label = "Sem dados na sessão"
                elif not is_conn:
                    comm_state_code = "PORT_DISCONNECTED"
                    comm_state_label = "Porta série desconectada"
                elif dt < 2.0:
                    comm_state_code = "ACTIVE_RX"
                    comm_state_label = "Receção ativa"
                elif dt < 6.0:
                    comm_state_code = "NO_RECENT_DATA"
                    comm_state_label = "Sem dados recentes"
                else:
                    comm_state_code = "COMM_INTERRUPTED"
                    comm_state_label = "Comunicação interrompida"

                item["comm_state_code"] = comm_state_code
                item["comm_state_label"] = comm_state_label
                item["sync_period_s"] = self.sync_period_s
                item["sync_period_ms"] = self.sync_period_ms
                node_rf_rate = f_rf_by_node.get(nid) or radio_phy_freq_hz
                node_rf_domain = f_rf_domain_by_node.get(nid) or ("mcu_nrf52_systick" if f_rf_domain_by_node else "host_computer")
                item["f_phy_configured_hz"] = node_rf_rate
                item["radio_phy_freq_hz"] = node_rf_rate
                item["rate_clock_domain"] = node_rf_domain

                # Taxas semânticas explícitas das 5 camadas da plataforma (sem limites artificiais)
                pkt_cnt = st.get("packet_count", 0)
                if not item["is_online"] or pkt_cnt < 2:
                    item["f_uart_observed_hz"] = None
                    item["f_tx_observed_hz"] = None
                    item["f_rf_event_hz"] = None
                    item["f_protocol_sync_hz"] = None
                    item["f_uart_tx_hz"] = None
                else:
                    uart_rate = st.get("twr_freq_hz" if self.sync_period_s == 0 else "tdoa_freq_hz")
                    item["f_uart_observed_hz"] = uart_rate
                    item["f_tx_observed_hz"] = node_rf_rate
                    item["f_rf_event_hz"] = node_rf_rate
                    item["f_protocol_sync_hz"] = f_protocol_sync_hz
                    item["f_uart_tx_hz"] = uart_rate

                # Frequencias e Modo especificos do no (Fidedignos com a Realidade Fisica)
                real_twr_rate = st.get("twr_freq_hz")
                if not real_twr_rate and self.sync_period_s and self.sync_period_s > 0:
                    # Limite fisico estrito de DS-TWR: cada ronda demora ~6.5 ms (~150 Hz maximo fisico possivel)
                    theo_rate = round(1.0 / self.sync_period_s, 2)
                    real_twr_rate = min(theo_rate, 150.0)

                if self.sync_period_s == 0:
                    item["mode"] = "TWR"
                    item["tdoa_freq_hz"] = 0.0
                    item["twr_freq_hz"] = (real_twr_rate or node_rf_rate or twr_obs_hz or 0.0) if item["is_online"] else 0.0
                else:
                    item["mode"] = "TDoA"
                    # Frequencia TDoA real: Taxa fisica de beacons transmitidos/recebidos por radio UWB (>1 kHz)
                    real_tdoa_rate = min(node_rf_rate or radio_phy_freq_hz or tdoa_obs_hz or 0.0, 2500.0)
                    item["tdoa_freq_hz"] = real_tdoa_rate if item["is_online"] else 0.0
                    item["twr_freq_hz"] = (real_twr_rate or 0.0) if item["is_online"] else 0.0

                nodes_copy[nid] = item

            return {
                "is_connected": bool(self.active_serials),
                "connected_ports": list(self.active_serials.keys()),
                "baudrate": self.baudrate,
                "nodes": nodes_copy,
                "messages": msgs,
                "last_id": self.msg_counter,
                "available_ports": self.get_available_ports(),
                "counters": dict(self.counters),
                "sync_period_s": self.sync_period_s,
                "sync_period_ms": self.sync_period_ms,
                "sync_freq_hz": getattr(self, "twr_freq_hz", 2.0),
                "tdoa_target_freq_hz": getattr(self, "tdoa_target_freq_hz", 0.0),
                "leds_enabled": getattr(self, "leds_enabled", True),
                "node_leds": dict(getattr(self, "node_leds", {})),
                "tdoa_freq_hz": min(radio_phy_freq_hz or tdoa_obs_hz or 0.0, 2500.0),
                "twr_freq_hz": (min(twr_obs_hz, 150.0) if twr_obs_hz else 0.0),
                "f_phy_configured_hz": f_phy_configured_hz,
                "radio_phy_freq_hz": radio_phy_freq_hz,
                "f_rf_event_hz": radio_phy_freq_hz,
                "f_protocol_sync_hz": f_protocol_sync_hz,
                "f_host_rx_hz": f_host_rx_hz,
                "f_ui_render_hz": 20.0,
                "t0_epoch": self.t0_epoch,
                "elapsed_s": round(now - self.t0_epoch, 2) if self.t0_epoch else 0.0,
                "swarm_master_seq32": getattr(self, "swarm_master_seq32", None),
                "swarm_timeline_t0_seq": getattr(self.swarm_timeline, "t0_seq", None) if hasattr(self, "swarm_timeline") else None,
                "swarm_timeline_t0_us": getattr(self.swarm_timeline, "t0_us", None) if hasattr(self, "swarm_timeline") else None,
                "provenance_catalog": PROVENANCE_CATALOG,
                "algo_version": CANONICAL_ALGO_VERSION,
                "master_rotation": dict(self.master_rotation),
                "current_master_id": self.master_rotation.get("current_master_id"),
                "next_master_id": self.master_rotation.get("next_master_id"),
                "master_confirmed": self.master_rotation.get("master_confirmed"),
                "recording": self.get_session_recording_status(),
                "raw_capture": self.get_raw_capture_status(),
                "acquisition_health": self._build_acquisition_health(),
                "mini_frames": {p: dict(s) for p, s in self.mini_frame_state.items()}
            }

GLOBAL_TELEMETRY_ENGINE = LiveTelemetryEngine()

# ---------------------------------------------------------------------------
# Posicoes relativas 3D (relpos3d.py): fusao de distancias por par, MDS + SMACOF
# ponderado, Procrustes e Kalman por no. O servidor do PC junta as arestas do Pi.
# ---------------------------------------------------------------------------
from relpos3d import RelPos3D


def _relpos_messages():
    with GLOBAL_TELEMETRY_ENGINE.lock:
        return list(GLOBAL_TELEMETRY_ENGINE.messages)


def _relpos_default_peer():
    env = os.environ.get("SWARMLOC_RELPOS_PEER")
    if env is not None:
        return env
    return "http://100.88.213.44:8080" if _server_role() == "pc" else ""


RELPOS3D = RelPos3D(_relpos_messages)
RELPOS3D_VALIDATION_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "relpos3d_validacoes.jsonl")

# =============================================================================
# 4. SERVIDOR HTTP REST E SERVIÇO DE FICHEIROS ESTÁTICOS
# =============================================================================


def list_live_recordings():
    """Lista todos os ficheiros de sessao gravados na pasta data/live_sessions com metadados."""
    sessions_dir = os.path.join(DATA_DIR, "live_sessions")
    if not os.path.isdir(sessions_dir):
        return []
    items = []
    for fn in os.listdir(sessions_dir):
        if not fn.endswith(".jsonl"):
            continue
        fp = os.path.join(sessions_dir, fn)
        try:
            stat = os.stat(fp)
            size_bytes = stat.st_size
            if size_bytes < 1024:
                size_fmt = f"{size_bytes} B"
            elif size_bytes < 1024 * 1024:
                size_fmt = f"{size_bytes / 1024:.1f} KB"
            else:
                size_fmt = f"{size_bytes / (1024 * 1024):.2f} MB"
            
            line_count = 0
            first_time = None
            last_time = None
            first_epoch = None
            last_epoch = None
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    line_count += 1
                    if line_count == 1:
                        try:
                            d1 = json.loads(line)
                            first_time = d1.get("time")
                            first_epoch = d1.get("epoch")
                        except Exception:
                            pass
                    last_line = line
                if line_count > 0:
                    try:
                        d2 = json.loads(last_line)
                        last_time = d2.get("time")
                        last_epoch = d2.get("epoch")
                    except Exception:
                        pass

            duration_s = 0.0
            if first_epoch and last_epoch and last_epoch >= first_epoch:
                duration_s = round(last_epoch - first_epoch, 1)

            mtime = datetime.datetime.fromtimestamp(stat.st_mtime)
            items.append({
                "filename": fn,
                "filepath": fp,
                "size_bytes": size_bytes,
                "size_formatted": size_fmt,
                "records_count": line_count,
                "duration_s": duration_s,
                "first_time": first_time,
                "last_time": last_time,
                "created_at": mtime.strftime("%Y-%m-%d %H:%M:%S")
            })
        except Exception as e:
            print(f"[LIVE RECORDINGS] Erro ao ler {fn}: {e}")
    items.sort(key=lambda x: x["filename"], reverse=True)
    return items

def stream_session_to_csv_bytes(filepath):
    """Converte um ficheiro stream .jsonl em bytes CSV estruturados."""
    import io, csv
    output = io.StringIO()
    writer = csv.writer(output)
    headers = [
        "seq", "algo_cycle", "time", "epoch", "node_id", "src_addr", "dst_addr",
        "protocol", "ranging_method", "distance_m", "tof_ns", "clock_drift_ppm",
        "real_error_m", "sync_elapsed_ms", "t_local_ms", "t_global_ms",
        "status", "is_valid", "port", "role"
    ]
    writer.writerow(headers)
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                writer.writerow([
                    r.get("seq", ""),
                    r.get("algo_cycle", ""),
                    r.get("time", ""),
                    r.get("epoch", ""),
                    r.get("node_id", ""),
                    r.get("src_addr", ""),
                    r.get("dst_addr", ""),
                    r.get("protocol", ""),
                    r.get("ranging_method", ""),
                    r.get("distance_m", ""),
                    r.get("tof_ns", ""),
                    r.get("clock_drift_ppm", ""),
                    r.get("real_error_m", ""),
                    r.get("sync_elapsed_ms", ""),
                    r.get("t_local_ms", ""),
                    r.get("t_global_ms", ""),
                    r.get("status", ""),
                    r.get("is_valid", ""),
                    r.get("port", ""),
                    r.get("role", "")
                ])
            except Exception:
                continue
    return output.getvalue().encode("utf-8")

def load_live_recording(filename):
    """Carrega uma sessao live gravada (.jsonl) para o GLOBAL_STATE[trials] para analise cientifica completa."""
    sessions_dir = os.path.join(DATA_DIR, "live_sessions")
    fp = os.path.join(sessions_dir, os.path.basename(filename))
    if not os.path.isfile(fp):
        raise FileNotFoundError(f"Ficheiro de gravacao nao encontrado: {filename}")
    
    records = []
    with open(fp, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if "round_duration_us" not in r:
                    r["round_duration_us"] = 1 if (r.get("protocol") or "").upper() == "TDOA" else 1000
                r["src_addr"] = str(r.get("src_addr") or "Origem")
                r["dst_addr"] = str(r.get("dst_addr") or "Destino")
                r["source_file"] = os.path.basename(filename)
                records.append(r)
            except Exception:
                continue

    if not records:
        raise ValueError("O ficheiro de gravacao nao contem registos validos.")

    raw_recs = sorted(records, key=lambda r: (r.get("seq", 0), r.get("timestamp_ms", 0)))
    
    m = re.search(r'(\d{8}_\d{6})', filename)
    ts_str = m.group(1) if m else datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    tid = f"stream_{ts_str}"
    label = f"Stream Live ({ts_str})"
    time_fmt = ts_str
    try:
        dt = datetime.datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
        time_fmt = dt.strftime("%Y-%m-%d %H:%M:%S")
        label = f"Stream Live ({time_fmt})"
    except Exception:
        pass

    user_notes = load_trial_metadata()
    notes_item = dict(user_notes.get("global_defaults", {}))
    notes_item.update(user_notes.get(tid, {}))
    if "title" not in notes_item or not notes_item["title"]:
        notes_item["title"] = f"Gravacao Live Stream {time_fmt}"

    analysis = analyze_dataset_subset(
        raw_recs,
        trial_label=label,
        ref_distances=notes_item.get("ref_distances", {}),
        default_ref_m=notes_item.get("ref_distance_m", None),
    )

    nodes = sorted(list(set([r["src_addr"].replace("0x", "") for r in raw_recs if "src_addr" in r])))
    kpi = analysis["kpi"]
    link_summaries = []
    for g in analysis["groups"]:
        link_summaries.append({
            "label": g["link_label"],
            "protocol": g["protocol"],
            "src": g["src"],
            "dst": g["dst"],
            "source_file": g.get("source_file", ""),
            "n_ok": g["n_ok"],
            "n_invalid": g.get("n_invalid", 0),
            "n_total": g["n_total"],
            "mean_dist": g["mean_dist"],
            "std_mm": g["std_mm"],
            "mad_mm": g.get("mad_mm", 0.0),
            "iqr_mm": g.get("iqr_mm", 0.0),
            "median_dist": g["median_dist"],
            "min_dist": g["min_dist"],
            "max_dist": g["max_dist"],
            "has_ground_truth": g.get("has_ground_truth", False),
            "bias_mm": g.get("bias_mm"),
            "rmse_mm": g.get("rmse_mm"),
            "dropped_packets_rf": g.get("dropped_packets_rf", 0)
        })

    valid_dists = [r["distance_m"] for r in raw_recs if r.get("status") == "OK" and r["distance_m"] is not None]
    sync_cnt = sum(1 for r in raw_recs if r.get("round_duration_us", 0) > 5)
    meas_cnt = sum(1 for r in raw_recs if r.get("round_duration_us", 0) <= 5)
    methods = []
    if sync_cnt > 0:
        methods.append("DS-TWR (Sync)")
    if meas_cnt > 0:
        methods.append("TDoA (Broadcast)")
    if not methods:
        methods = ["TDoA"]

    mean_dist = link_summaries[0]["mean_dist"] if len(link_summaries) == 1 else None
    duration_s = round(float(raw_recs[-1].get("epoch", 0) - raw_recs[0].get("epoch", 0)), 2) if len(raw_recs) > 1 and raw_recs[-1].get("epoch") else 0.0
    sample_rate_hz = round(len(raw_recs) / duration_s, 1) if duration_s > 0 else 0.0
    success_rate = round(len(valid_dists) / len(raw_recs) * 100.0, 1) if raw_recs else 0.0

    trial_summary = {
        "id": tid,
        "time": time_fmt,
        "files": [filename],
        "nodes": nodes,
        "ranging_methods": methods,
        "sync_count": sync_cnt,
        "meas_count": meas_cnt,
        "sync_period_s": 0.0,
        "sync_period_ms": 0,
        "tdoa_freq_hz": kpi.get("tdoa_freq_hz", 0.0),
        "tdoa_mean_dt_ms": kpi.get("tdoa_mean_dt_ms", 0.0),
        "twr_freq_hz": kpi.get("twr_freq_hz", 0.0),
        "twr_mean_dt_ms": kpi.get("twr_mean_dt_ms", 0.0),
        "total_records": len(raw_recs),
        "valid_records": len(valid_dists),
        "invalid_records": len(raw_recs) - len(valid_dists),
        "dropped_packets_rf": kpi.get("dropped_packets_rf", 0),
        "gap_count": 0,
        "success_rate": success_rate,
        "duration_s": duration_s,
        "sample_rate_hz": sample_rate_hz,
        "mean_distance_m": mean_dist,
        "links": link_summaries,
        "jitter_mm": kpi.get("mean_jitter_mm", 0.0),
        "mean_drift_ppm": kpi.get("mean_drift_ppm"),
        "integrity_status": "VALID",
        "integrity_note": "Gravacao de Stream em Tempo Real",
        "user_title": notes_item.get("title", ""),
        "campaign": "Live Recording",
        "ref_distance_m": notes_item.get("ref_distance_m", None),
        "ref_distances": notes_item.get("ref_distances", {})
    }

    trial_full = {
        "id": tid,
        "label": label,
        "time": time_fmt,
        "trial_info": trial_summary,
        "files": [filename],
        "kpi": {**kpi, "mean_distance_m": mean_dist, "sync_period_s": 0.0, "sync_period_ms": 0, "gap_count": 0},
        "groups": analysis["groups"],
        "symmetry": analysis["symmetry"],
        "pairwise_symmetry": analysis.get("pairwise_symmetry", {}),
        "clock_drift_analysis": analysis.get("clock_drift_analysis", {}),
        "cross_correlation": analysis["cross_correlation"],
        "report_text": analysis["report_text"],
        "records": raw_recs,
        "user_notes": notes_item,
        "provenance_catalog": PROVENANCE_CATALOG,
        "algo_version": CANONICAL_ALGO_VERSION
    }

    GLOBAL_STATE["trials"][tid] = trial_full
    cat = [c for c in GLOBAL_STATE["catalog"] if c["id"] != tid]
    cat.insert(0, trial_summary)
    GLOBAL_STATE["catalog"] = cat
    GLOBAL_STATE["latest_trial_id"] = tid

    return {
        "status": "success",
        "trial_id": tid,
        "label": label,
        "records_count": len(raw_recs),
        "duration_s": duration_s
    }


def get_documentation_roots():
    """Retorna lista de raizes candidatas para documentacao e grafos AST."""
    current_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        current_root,
        os.path.normpath(r"C:\Users\wkswindows\Desktop\LASET\Paulo\SwarmLoc"),
        os.path.normpath(r"C:\Users\wkswindows\.traycer\worktrees\paulojscruz__swarmloc\traycer-jolly-dolphin-e33ff386edae"),
        os.path.normpath(os.path.join(current_root, "..", "SwarmLoc"))
    ]
    seen = set()
    roots = []
    for c in candidates:
        norm = os.path.normpath(c)
        if norm not in seen and os.path.exists(norm):
            seen.add(norm)
            roots.append(norm)
    return roots


# ============================================================================
# Controlo do processo do servidor (painel on/off + LED de estado no web app)
# ----------------------------------------------------------------------------
# Endpoints: GET /api/server/info, POST /api/server/stop, POST /api/server/restart.
# 'stop' = saída limpa (exit 0): no Pi sob systemd (Restart=on-failure) fica em
# baixo; no PC (shell sem relançamento) fica em baixo. 'restart' = sob systemd
# sai com código de falha para o systemd relançar; caso contrário relança um
# filho destacado após o pai libertar a porta.
# ============================================================================
SERVER_START_EPOCH = time.time()


def _server_role():
    if os.name == "nt":
        return "pc"
    if sys.platform.startswith("linux"):
        return "raspi"
    return "host"


def _server_info():
    now = time.time()
    return {
        "status": "ok",
        "role": _server_role(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "started_epoch": SERVER_START_EPOCH,
        "uptime_s": round(now - SERVER_START_EPOCH, 1),
        "systemd": bool(os.environ.get("INVOCATION_ID")),
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _restart_server_process():
    # Pi sob systemd: sair com código de falha -> systemd (Restart=on-failure) relança.
    if os.name != "nt" and os.environ.get("INVOCATION_ID"):
        os._exit(3)
    # Caso geral: relançar o servidor com um shim que espera o pai libertar a
    # porta :8080 (sleep) e só depois arranca.
    try:
        py = sys.executable
        script = os.path.abspath(__file__)
        args = list(sys.argv[1:])
        cwd = os.getcwd()
        shim_src = (
            "import time, os, sys\n"
            "time.sleep(2.0)\n"
            "os.chdir(%r)\n"
            "os.execv(%r, [%r, %r] + %r)\n"
        ) % (cwd, py, py, script, args)
        if os.name == "nt":
            # Sob o Job Object do Traycer, um filho normal (mesmo DETACHED) é morto
            # quando o pai sai. Lançar via WMI (Win32_Process.Create) cria o processo
            # sob o WmiPrvSE, FORA do job, por isso sobrevive.
            import tempfile
            shim_path = os.path.join(tempfile.gettempdir(), "swarmloc_relaunch.py")
            with open(shim_path, "w", encoding="utf-8") as fh:
                fh.write(shim_src)
            cmdline = '"%s" "%s"' % (py, shim_path)
            ps = (
                "Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                "-Arguments @{CommandLine='%s'} | Out-Null"
            ) % cmdline.replace("'", "''")
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                timeout=15, capture_output=True
            )
        else:
            subprocess.Popen([py, "-c", shim_src], close_fds=True, start_new_session=True)
    except Exception:
        pass
    os._exit(0)


class SwarmLocHttpHandler(http.server.BaseHTTPRequestHandler):
    """Handler HTTP para servir a aplicação Web científica e API REST enriquecida."""

    def do_OPTIONS(self):
        # Preflight CORS para controlo cross-origin (painel do PC a comandar o Pi e vice-versa)
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        # Silenciar logs ruidosos para manter terminal legível
        pass

    def send_json_response(self, data, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, default=str).encode("utf-8"))

    def serve_static_file(self, filepath: str, content_type: str):
        if not os.path.exists(filepath):
            self.send_error(404, "Ficheiro não encontrado")
            return
        with open(filepath, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        path = url.path

        # 1. Servir a página principal SPA
        if path in ["/", "/index.html"]:
            idx_path = os.path.join(WEB_DIR, "index.html")
            self.serve_static_file(idx_path, "text/html; charset=utf-8")
            return

        # 2. Servir ficheiros estáticos da pasta web/
        if path.startswith("/web/"):
            rel_path = path[len("/web/"):].lstrip("/\\")
            safe_path = os.path.join(WEB_DIR, rel_path)
            ext = os.path.splitext(rel_path)[1].lower()
            mime_types = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".png": "image/png",
                ".svg": "image/svg+xml"
            }
            c_type = mime_types.get(ext, "application/octet-stream")
            self.serve_static_file(safe_path, c_type)
            return

        # 2.1 Servir documentacao interactiva Doxygen e grafos AST da pasta docs/ (Multi-root fallback)
        if path.startswith("/docs/"):
            rel_path = path[len("/docs/"):].lstrip("/\\")
            ext = os.path.splitext(rel_path)[1].lower()
            mime_types = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".dot": "text/plain; charset=utf-8",
                ".md": "text/plain; charset=utf-8"
            }
            c_type = mime_types.get(ext, "application/octet-stream")
            file_served = False
            for r in get_documentation_roots():
                docs_dir = os.path.normpath(os.path.join(r, "docs"))
                cand_path = os.path.normpath(os.path.join(docs_dir, rel_path))
                if cand_path.startswith(docs_dir) and os.path.isfile(cand_path):
                    self.serve_static_file(cand_path, c_type)
                    file_served = True
                    break
            if not file_served:
                self.send_error(404, "Ficheiro de documentacao nao encontrado")
            return

        if path == "/api/docs/status":
            exists = False
            mtime_str = "Nunca gerada"
            for r in get_documentation_roots():
                idx_file = os.path.join(r, "docs", "doxygen", "html", "index.html")
                if os.path.isfile(idx_file):
                    exists = True
                    mtime = os.path.getmtime(idx_file)
                    mtime_str = datetime.datetime.fromtimestamp(mtime).strftime("%d/%m/%Y %H:%M:%S")
                    break
            self.send_json_response({
                "status": "ok",
                "exists": exists,
                "last_update": mtime_str
            })
            return

        # 3. API REST: Catálogo de Ensaios
        if path == "/api/catalog":
            new_found = scan_server_directory_files()
            if new_found > 0:
                rebuild_trials_database()
            self.send_json_response({
                "trials": GLOBAL_STATE["catalog"],
                "files_meta": GLOBAL_STATE["files_meta"],
                "notes": load_trial_metadata()
            })
            return

        # 4. API REST: Detalhe do Ensaio (suporta filtragem por módulo, ligação, sentido, protocolo e intervalo temporal)
        if path.startswith("/api/trial/"):
            trial_id = urllib.parse.unquote(path[len("/api/trial/"):])
            if trial_id in GLOBAL_STATE["trials"]:
                trial_data = GLOBAL_STATE["trials"][trial_id]
                query = urllib.parse.parse_qs(url.query)
                f_mod = query.get("module_id", [None])[0]
                f_pair = query.get("link_pair", [None])[0]
                f_dir = query.get("direction", [None])[0]
                f_proto = query.get("protocol", [None])[0]
                f_tmin = float(query["t_min_s"][0]) if "t_min_s" in query and query["t_min_s"][0] != "" else None
                f_tmax = float(query["t_max_s"][0]) if "t_max_s" in query and query["t_max_s"][0] != "" else None
                if any([f_mod, f_pair, f_dir, f_proto, f_tmin is not None, f_tmax is not None]):
                    filtered_recs = filter_records_by_entity(
                        trial_data.get("records", []),
                        module_id=f_mod,
                        link_pair=f_pair,
                        direction=f_dir,
                        protocol=f_proto,
                        t_min_s=f_tmin,
                        t_max_s=f_tmax,
                    )
                    notes_item = trial_data.get("user_notes", {})
                    sub_analysis = analyze_dataset_subset(
                        filtered_recs,
                        trial_label=f"Ensaio {trial_id} (Filtrado)",
                        ref_distances=notes_item.get("ref_distances", {}),
                        default_ref_m=notes_item.get("ref_distance_m", None),
                    )
                    resp = dict(trial_data)
                    resp["groups"] = sub_analysis["groups"]
                    resp["kpi"] = {**sub_analysis["kpi"], "sync_period_s": trial_data["kpi"].get("sync_period_s"), "sync_period_ms": trial_data["kpi"].get("sync_period_ms")}
                    resp["symmetry"] = sub_analysis["symmetry"]
                    resp["pairwise_symmetry"] = sub_analysis["pairwise_symmetry"]
                    resp["clock_drift_analysis"] = sub_analysis["clock_drift_analysis"]
                    resp["records"] = filtered_recs
                    resp["active_filters"] = {
                        "module_id": f_mod,
                        "link_pair": f_pair,
                        "direction": f_dir,
                        "protocol": f_proto,
                        "t_min_s": f_tmin,
                        "t_max_s": f_tmax,
                    }
                    self.send_json_response(resp)
                else:
                    self.send_json_response(trial_data)
            else:
                self.send_json_response({"error": "Ensaio não encontrado"}, status_code=404)
            return

        # 5. API REST: Exportação de Dados em CSV (com suporte a filtros científicos)
        if path.startswith("/api/export/"):
            trial_id = urllib.parse.unquote(path[len("/api/export/"):])
            if trial_id in GLOBAL_STATE["trials"]:
                trial_data = GLOBAL_STATE["trials"][trial_id]
                records = trial_data.get("records", [])
                query = urllib.parse.parse_qs(url.query)
                f_mod = query.get("module_id", [None])[0]
                f_pair = query.get("link_pair", [None])[0]
                f_dir = query.get("direction", [None])[0]
                f_proto = query.get("protocol", [None])[0]
                f_tmin = float(query["t_min_s"][0]) if "t_min_s" in query and query["t_min_s"][0] != "" else None
                f_tmax = float(query["t_max_s"][0]) if "t_max_s" in query and query["t_max_s"][0] != "" else None
                if any([f_mod, f_pair, f_dir, f_proto, f_tmin is not None, f_tmax is not None]):
                    records = filter_records_by_entity(
                        records,
                        module_id=f_mod,
                        link_pair=f_pair,
                        direction=f_dir,
                        protocol=f_proto,
                        t_min_s=f_tmin,
                        t_max_s=f_tmax,
                    )
                meta = trial_data.get("trial_info", {})

                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="SwarmLoc_Trial_{trial_id}.csv"')
                self.end_headers()

                out_lines = [
                    f"# SWARMLOC UWB EXPERIMENTAL TRIAL DATASET\n",
                    f"# Trial_ID: {trial_id}\n",
                    f"# Date_Time: {meta.get('time', '')}\n",
                    f"# Title: {meta.get('user_title', '')}\n",
                    f"# Campaign: {meta.get('campaign', '')}\n",
                    f"# Sync_Period_s: {meta.get('sync_period_s', 0.5):.3f}\n",
                    f"# Sync_Period_ms: {meta.get('sync_period_ms', 500)}\n",
                    f"# Active_Filters: module={f_mod or 'all'} pair={f_pair or 'all'} dir={f_dir or 'all'} proto={f_proto or 'all'} t=[{f_tmin},{f_tmax}]\n",
                    f"# Total_Records: {len(records)}\n",
                    f"# Success_Rate: {meta.get('success_rate', 0)}%\n"
                ]
                if records:
                    keys = [k for k in records[0].keys() if k not in ["source_file", "trial_id", "trial_time"]]
                    out_lines.append(",".join(keys) + "\n")
                    for r in records:
                        row_vals = [str(r.get(k, "")) for k in keys]
                        out_lines.append(",".join(row_vals) + "\n")

                self.wfile.write("".join(out_lines).encode("utf-8"))
            else:
                self.send_error(404, "Ensaio não encontrado")
            return

        # 6. API REST: Listar Portas Série / Módulos UWB Conectados Dinamicamente
        if path == "/api/modules/ports":
            ports_info = []
            try:
                import serial.tools.list_ports
                for p in serial.tools.list_ports.comports():
                    hwid_str = str(p.hwid or "")
                    desc_str = str(p.description or "")
                    mfg_str = str(p.manufacturer or "")
                    is_jlink = ("1366" in hwid_str or 
                                "jlink" in desc_str.lower() or 
                                "segger" in mfg_str.lower())
                    
                    ident = probe_module_identity(p.device)

                    ports_info.append({
                        "device": p.device,
                        "description": desc_str,
                        "manufacturer": mfg_str,
                        "hwid": hwid_str,
                        "is_jlink": is_jlink,
                        "node_id": ident.get("node_id", ""),
                        "role": ident.get("role", ""),
                        "role_hint": ident.get("role_hint", "")
                    })
            except Exception as e:
                print(f"[ERRO] Falha ao detetar portas série: {e}")

            self.send_json_response({
                "status": "success",
                "ports": ports_info,
                "count": len(ports_info)
            })
            return

        # 6.45. API REST: Info do próprio servidor (LED de estado do painel on/off)
        if path == "/api/server/info":
            self.send_json_response(_server_info())
            return

        # 6.5. API REST: Telemetria e Estado em Tempo Real
        if path == "/api/live/status":
            query = urllib.parse.parse_qs(url.query)
            since_id = 0
            try:
                since_id = int(query.get("since_id", [0])[0])
            except Exception:
                since_id = 0
            status_data = GLOBAL_TELEMETRY_ENGINE.get_status(since_id=since_id)
            self.send_json_response(status_data)
            return

        # 6.51. API REST: Monitorização UWB — agregado leve, só de leitura (página Live)
        if path == "/api/live/uwb_monitor":
            self.send_json_response(GLOBAL_TELEMETRY_ENGINE._build_uwb_monitor())
            return

        # Posicoes relativas 3D: arestas locais (para o servidor par) e solucao completa
        if path == "/api/live/relpos3d/edges":
            self.send_json_response({"role": _server_role(), "t": time.time(), "edges": RELPOS3D.local_edges()})
            return
        if path == "/api/live/relpos3d":
            qs = urllib.parse.parse_qs(url.query)
            peer = qs["peer"][0] if "peer" in qs else _relpos_default_peer()
            self.send_json_response(RELPOS3D.update(peer_url=peer))
            return

        # 6.55. API REST: Captura Silenciosa da UART — estado, listagem e download
        if path == "/api/capture/status":
            self.send_json_response(GLOBAL_TELEMETRY_ENGINE.get_raw_capture_status())
            return

        if path == "/api/capture/list":
            captures_dir = os.path.join(DATA_DIR, "raw_captures")
            items = list_raw_captures(captures_dir) if list_raw_captures else []
            self.send_json_response({"status": "success", "captures": items, "count": len(items)})
            return

        if path == "/api/capture/info":
            query = urllib.parse.parse_qs(url.query)
            fn = query.get("file", [None])[0]
            if not fn:
                self.send_error(400, "Parametro 'file' obrigatorio")
                return
            fp = os.path.join(DATA_DIR, "raw_captures", os.path.basename(fn))
            if not os.path.isfile(fp) or summarize_capture is None:
                self.send_error(404, "Captura nao encontrada")
                return
            try:
                self.send_json_response({"status": "success", "info": summarize_capture(fp)})
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, code=500)
            return

        if path == "/api/capture/download":
            query = urllib.parse.parse_qs(url.query)
            fn = query.get("file", [None])[0]
            fmt = query.get("format", ["raw"])[0].lower()
            if not fn:
                self.send_error(400, "Parametro 'file' obrigatorio")
                return
            fn_safe = os.path.basename(fn)
            fp = os.path.join(DATA_DIR, "raw_captures", fn_safe)
            if not os.path.isfile(fp):
                self.send_error(404, "Captura nao encontrada")
                return
            stem = os.path.splitext(fn_safe)[0]
            try:
                if fmt in ("csv", "jsonl"):
                    # Gera a exportação em memória a partir dos registos crus (para estudo)
                    try:
                        import raw_capture as _rc
                    except ImportError:
                        from python import raw_capture as _rc
                    import io as _io
                    buf = _io.StringIO()
                    if fmt == "csv":
                        buf.write("idx,t_mono_s,t_epoch,iso_time,port,n_bytes,hex_payload\n")
                        for rec in _rc.iter_records(fp):
                            iso = datetime.datetime.fromtimestamp(rec["t_epoch"]).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                            buf.write("%d,%.6f,%.6f,%s,%s,%d,%s\n" % (
                                rec["i"], rec["t_mono"], rec["t_epoch"], iso, rec["port"], len(rec["data"]), rec["data"].hex()))
                        out_bytes = buf.getvalue().encode("utf-8")
                        ctype = "text/csv; charset=utf-8"
                        out_name = stem + ".csv"
                    else:
                        for rec in _rc.iter_records(fp):
                            buf.write(json.dumps({
                                "i": rec["i"], "t_mono": round(rec["t_mono"], 6), "t_epoch": round(rec["t_epoch"], 6),
                                "port": rec["port"], "len": len(rec["data"]), "hex": rec["data"].hex()}, ensure_ascii=False) + "\n")
                        out_bytes = buf.getvalue().encode("utf-8")
                        ctype = "application/x-ndjson; charset=utf-8"
                        out_name = stem + ".jsonl"
                else:
                    with open(fp, "rb") as f:
                        out_bytes = f.read()
                    ctype = "application/octet-stream"
                    out_name = fn_safe
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, code=500)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{out_name}"')
            self.send_header("Content-Length", str(len(out_bytes)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(out_bytes)
            return

        # 6.6. API REST: Lista de Gravacoes de Telemetria Stream
        if path == "/api/live/recordings":
            items = list_live_recordings()
            self.send_json_response({"status": "success", "recordings": items, "count": len(items)})
            return

        # 6.7. API REST: Download de Gravacao Stream (.jsonl ou .csv)
        if path == "/api/live/recordings/download":
            query = urllib.parse.parse_qs(url.query)
            fn = query.get("file", [None])[0]
            fmt = query.get("format", ["jsonl"])[0].lower()
            if not fn:
                self.send_error(400, "Parametro 'file' obrigatorio")
                return
            fn_safe = os.path.basename(fn)
            fp = os.path.join(DATA_DIR, "live_sessions", fn_safe)
            if not os.path.isfile(fp):
                self.send_error(404, "Ficheiro de gravacao nao encontrado")
                return
            
            if fmt == "csv":
                csv_bytes = stream_session_to_csv_bytes(fp)
                base_name = os.path.splitext(fn_safe)[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{base_name}.csv"')
                self.send_header("Content-Length", str(len(csv_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(csv_bytes)
                return
            else:
                with open(fp, "rb") as f:
                    file_bytes = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fn_safe}"')
                self.send_header("Content-Length", str(len(file_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(file_bytes)
                return

        # 7. API REST: Pré-visualizar Remoção de Ficheiros (.bin e .csv)
        if path == "/api/logs/preview":
            query = urllib.parse.parse_qs(url.query)
            scope = query.get("scope", ["all"])[0]
            trial_id = query.get("trial_id", [None])[0]
            preview = preview_files_to_delete(scope=scope, trial_id=trial_id)
            self.send_json_response(preview)
            return

        self.send_error(404, "Recurso não encontrado")

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        path = url.path

        # 0.00 API REST: Controlo do processo do servidor (painel on/off)
        if path == "/api/server/stop":
            self.send_json_response({"status": "ok", "action": "stop", "role": _server_role(), "pid": os.getpid()})
            try:
                self.wfile.flush()
            except Exception:
                pass
            threading.Timer(0.4, lambda: os._exit(0)).start()
            return

        if path in ("/api/live/relpos3d/validate", "/api/live/relpos3d/reset"):
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                payload = {}
            if path.endswith("/reset"):
                with RELPOS3D.lock:
                    RELPOS3D.reset()
                self.send_json_response({"status": "ok"})
                return
            res = RELPOS3D.validate(payload.get("truth") or {}, use=payload.get("use", "pos"))
            if res.get("ok"):
                try:
                    with open(RELPOS3D_VALIDATION_LOG, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(dict(res, truth=payload.get("truth"), saved_at=time.time())) + "\n")
                except Exception:
                    pass
            self.send_json_response(res)
            return

        if path == "/api/server/restart":
            self.send_json_response({"status": "ok", "action": "restart", "role": _server_role(), "pid": os.getpid()})
            try:
                self.wfile.flush()
            except Exception:
                pass
            threading.Timer(0.4, _restart_server_process).start()
            return

        # 0.0 API REST: Atualizar Documentacao Interativa Doxygen + Graphviz AST Flow
        if path == "/api/docs/update":
            try:
                doxy_cmd = "doxygen"
                target_root = None
                for r in get_documentation_roots():
                    if os.path.isfile(os.path.join(r, "Doxyfile")):
                        target_root = r
                        break
                if not target_root:
                    target_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

                gen_script = os.path.join(target_root, "tools", "generate_algorithm_flowchart.py")

                # 1. Executar Doxygen
                doxy_res = subprocess.run(
                    [doxy_cmd, "Doxyfile"],
                    cwd=target_root,
                    capture_output=True,
                    text=True,
                    check=True
                )

                # 2. Executar Extrator AST e gerador de grafos
                if os.path.isfile(gen_script):
                    ast_res = subprocess.run(
                        [sys.executable, gen_script],
                        cwd=target_root,
                        capture_output=True,
                        text=True,
                        check=True
                    )

                now_str = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
                self.send_json_response({
                    "status": "ok",
                    "message": "Documentacao e grafos AST atualizados com sucesso!",
                    "last_update": now_str
                })
            except Exception as e:
                self.send_json_response({
                    "status": "error",
                    "message": f"Erro ao atualizar documentacao: {str(e)}"
                }, code=500)
            return

        # 0.1 API REST: Conectar Telemetria em Tempo Real
        if path == "/api/live/connect":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            payload = {}
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except Exception:
                    pass
            ports = payload.get("ports")
            port = payload.get("port")
            # Fallback = default configurável do motor (arg --baud), não um valor fixo
            baud = int(payload.get("baud", GLOBAL_TELEMETRY_ENGINE.baudrate))
            target = ports if ports else (port if port else "all")
            connected = GLOBAL_TELEMETRY_ENGINE.connect(target, baud=baud)
            self.send_json_response({
                "status": "success",
                "connected_ports": connected,
                "is_connected": bool(connected)
            })
            return

        # 0.2 API REST: Desconectar Telemetria
        if path == "/api/live/record/start":
            content_length = int(self.headers.get("Content-Length", 0))
            payload = {}
            if content_length > 0:
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except Exception:
                    pass
            sname = payload.get("name")
            res = GLOBAL_TELEMETRY_ENGINE.start_session_recording(sname)
            self.send_json_response(res)
            return

        if path == "/api/live/record/stop":
            res = GLOBAL_TELEMETRY_ENGINE.stop_session_recording()
            self.send_json_response(res)
            return

        # API REST: Captura Silenciosa da UART — iniciar / parar / eliminar
        if path == "/api/capture/start":
            content_length = int(self.headers.get("Content-Length", 0))
            payload = {}
            if content_length > 0:
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except Exception:
                    pass
            res = GLOBAL_TELEMETRY_ENGINE.start_raw_capture(
                note=payload.get("note"),
                capture_only=bool(payload.get("capture_only", False)),
            )
            self.send_json_response(res)
            return

        if path == "/api/capture/stop":
            res = GLOBAL_TELEMETRY_ENGINE.stop_raw_capture()
            self.send_json_response(res)
            return

        if path == "/api/capture/delete":
            content_length = int(self.headers.get("Content-Length", 0))
            payload = {}
            if content_length > 0:
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except Exception:
                    pass
            filename = payload.get("filename")
            if not filename:
                self.send_json_response({"status": "error", "message": "Parametro 'filename' em falta"}, code=400)
                return
            try:
                base = os.path.basename(filename)
                removed = []
                # Remove a captura e quaisquer exportações irmãs (.csv/.jsonl)
                stem = os.path.splitext(base)[0]
                cap_dir = os.path.join(DATA_DIR, "raw_captures")
                for cand in (base, stem + ".csv", stem + ".jsonl"):
                    fp = os.path.join(cap_dir, cand)
                    if os.path.isfile(fp):
                        os.remove(fp)
                        removed.append(cand)
                if removed:
                    self.send_json_response({"status": "success", "removed": removed})
                else:
                    self.send_json_response({"status": "error", "message": "Ficheiro nao encontrado"}, code=404)
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, code=500)
            return

        if path == "/api/live/record/status":
            res = GLOBAL_TELEMETRY_ENGINE.get_session_recording_status()
            self.send_json_response(res)
            return

        # 0.21 API REST: Carregar Gravacao de Stream para SciMetrics
        if path == "/api/live/recordings/load":
            content_length = int(self.headers.get("Content-Length", 0))
            payload = {}
            if content_length > 0:
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except Exception:
                    pass
            filename = payload.get("filename")
            if not filename:
                self.send_json_response({"status": "error", "message": "Parametro 'filename' em falta"}, code=400)
                return
            try:
                res = load_live_recording(filename)
                self.send_json_response(res)
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, code=500)
            return

        # 0.22 API REST: Eliminar Gravacao de Stream
        if path == "/api/live/recordings/delete":
            content_length = int(self.headers.get("Content-Length", 0))
            payload = {}
            if content_length > 0:
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except Exception:
                    pass
            filename = payload.get("filename")
            if not filename:
                self.send_json_response({"status": "error", "message": "Parametro 'filename' em falta"}, code=400)
                return
            try:
                fp = os.path.join(DATA_DIR, "live_sessions", os.path.basename(filename))
                if os.path.isfile(fp):
                    os.remove(fp)
                    self.send_json_response({"status": "success", "message": f"Ficheiro {filename} eliminado"})
                else:
                    self.send_json_response({"status": "error", "message": "Ficheiro nao encontrado"}, code=404)
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, code=500)
            return

        if path == "/api/live/disconnect":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            payload = {}
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except Exception:
                    pass
            ports = payload.get("ports") or payload.get("port")
            GLOBAL_TELEMETRY_ENGINE.disconnect(ports)
            self.send_json_response({"status": "success", "is_connected": False})
            return

        if path == "/api/live/clear":
            GLOBAL_TELEMETRY_ENGINE.clear_data()
            self.send_json_response({"status": "success", "message": "Telemetria e linha temporal do enxame limpas com sucesso"})
            return

        # 0.25 API REST: Informação de Rotação do Master (Hardware 100% Real)
        if path == "/api/live/simulation":
            self.send_json_response({"status": "disabled", "message": "Simulação desativada - Apenas telemetria física real"})
            return

        # 0.3 API REST: Enviar Comando Série para Nós UWB
        if path == "/api/live/command":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            payload = {}
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except Exception:
                    pass
            cmd_text = payload.get("command", "")
            target = payload.get("target", "all")
            res = GLOBAL_TELEMETRY_ENGINE.send_command(cmd_text, target=target)
            self.send_json_response(res)
            return

        # 1. Descarregar Dados dos Módulos UWB Conectados via Serial
        if path == "/api/modules/download":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            payload = {}
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except Exception:
                    payload = {}

            target_ports = payload.get("ports")
            target_port = payload.get("port", "all")
            baud = int(payload.get("baud", 115200))
            timeout_sec = float(payload.get("timeout", 20.0))
            force_release = bool(payload.get("force_release", False))

            try:
                import serial.tools.list_ports
                all_ports = [p.device for p in serial.tools.list_ports.comports()]
                jlink_ports = [p.device for p in serial.tools.list_ports.comports()
                               if "1366" in str(p.hwid) or "jlink" in str(p.description).lower() or "segger" in str(p.manufacturer).lower()]
            except Exception:
                all_ports = []
                jlink_ports = []

            # Suporte a seleção de múltiplos módulos/portas (lista de portas ou 'all')
            if target_ports and isinstance(target_ports, list):
                ports_to_poll = [p.strip() for p in target_ports if isinstance(p, str) and p.strip()]
            elif isinstance(target_port, list):
                ports_to_poll = [p.strip() for p in target_port if isinstance(p, str) and p.strip()]
            elif isinstance(target_port, str) and target_port != "all" and "," in target_port:
                ports_to_poll = [p.strip() for p in target_port.split(",") if p.strip()]
            elif target_port == "all":
                ports_to_poll = jlink_ports if jlink_ports else all_ports
            else:
                ports_to_poll = [target_port] if target_port else (jlink_ports if jlink_ports else all_ports)

            if not ports_to_poll:
                self.send_json_response({
                    "status": "error",
                    "message": "Nenhuma porta série ou módulo UWB detetado no servidor.",
                    "downloaded": []
                }, status_code=400)
                return

            # Pausar temporariamente o motor de telemetria para download exclusivo de binário
            was_live_running = GLOBAL_TELEMETRY_ENGINE.running
            saved_live_ports = list(GLOBAL_TELEMETRY_ENGINE.connected_ports)
            if was_live_running:
                GLOBAL_TELEMETRY_ENGINE.disconnect()
                time.sleep(0.2)

            # Importar funções auxiliares de download_raw
            try:
                from download_raw import download_binary_from_port, release_com_port, SerialPortBusyError
            except ImportError:
                python_dir = os.path.dirname(os.path.abspath(__file__))
                if python_dir not in sys.path:
                    sys.path.insert(0, python_dir)
                from download_raw import download_binary_from_port, release_com_port, SerialPortBusyError

            # Deteção prévia de portas ocupadas (se force_release não tiver sido ainda confirmado)
            if not force_release:
                busy_ports = []
                import serial
                for p in ports_to_poll:
                    try:
                        test_s = serial.Serial()
                        test_s.port = p
                        test_s.baudrate = baud
                        test_s.timeout = 0.1
                        test_s.open()
                        test_s.close()
                    except Exception as se:
                        err_str = str(se)
                        if "PermissionError" in err_str or "Acesso negado" in err_str or "Access is denied" in err_str or "could not open port" in err_str:
                            busy_ports.append(p)
                if busy_ports:
                    busy_names = ", ".join(busy_ports)
                    self.send_json_response({
                        "status": "port_busy",
                        "message": f"A porta {busy_names} está ocupada por outro processo ou ligação anterior.",
                        "busy_ports": busy_ports,
                        "busy_names": busy_names
                    }, status_code=200)
                    return
            else:
                # Se force_release == True, fechar/libertar as portas ocupadas
                for p in ports_to_poll:
                    try:
                        release_com_port(p)
                    except Exception as r_err:
                        print(f"[AVISO] Falha ao tentar libertar {p}: {r_err}")

            downloaded_items = []
            errors = []
            time_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            target_sub = os.path.join(DATA_DIR, time_str)
            os.makedirs(target_sub, exist_ok=True)

            for p in ports_to_poll:
                try:
                    raw_data, meta = download_binary_from_port(p, baud=baud, timeout_sec=timeout_sec)
                    if raw_data and meta:
                        node_id = meta.get("node_id", "0000")
                        role = meta.get("role", "Node")
                        fn_bin = f"raw_{node_id}_{role}_{time_str}.bin"
                        fn_csv = f"raw_{node_id}_{role}_{time_str}.csv"
                        save_bin_path = os.path.join(target_sub, fn_bin)
                        save_csv_path = os.path.join(target_sub, fn_csv)

                        with open(save_bin_path, "wb") as f_out:
                            f_out.write(raw_data)

                        MODULE_IDENTITY_CACHE[p] = {
                            "device": p,
                            "node_id": node_id,
                            "role": role,
                            "role_hint": f"{role} ({node_id})",
                            "is_identified": True
                        }
                        save_module_identity_cache()

                        recs, parsed_meta = parse_binary_data(raw_data, fn_bin)
                        if recs:
                            parsed_meta["filepath"] = save_bin_path
                            save_records_to_csv(recs, parsed_meta, save_csv_path)
                            GLOBAL_STATE["loaded_files"][fn_bin] = {"meta": parsed_meta, "records": recs}

                        downloaded_items.append({
                            "port": p,
                            "node_id": node_id,
                            "role": role,
                            "record_count": meta.get("record_count", len(recs)),
                            "duration_ms": meta.get("duration_ms", 0),
                            "bytes": len(raw_data),
                            "bin_file": fn_bin,
                            "csv_file": fn_csv
                        })
                    else:
                        errors.append(f"Porta {p}: Sem resposta de ensaio ou módulo sem dados.")
                except SerialPortBusyError as sp_err:
                    if not force_release:
                        self.send_json_response({
                            "status": "port_busy",
                            "message": f"A porta {p} está ocupada por outro processo ou ligação anterior.",
                            "busy_ports": [p],
                            "busy_names": p
                        }, status_code=200)
                        return
                    else:
                        errors.append(f"Porta {p}: Bloqueada por outro processo mesmo após libertação ({sp_err})")
                except Exception as ex:
                    errors.append(f"Porta {p}: Falha na comunicação ({ex})")

            rebuild_trials_database()

            if was_live_running and saved_live_ports:
                try:
                    GLOBAL_TELEMETRY_ENGINE.connect(saved_live_ports)
                except Exception as resume_err:
                    print(f"[TELEMETRIA] Erro ao retomar telemetria pós-download: {resume_err}")

            if downloaded_items:
                self.send_json_response({
                    "status": "success",
                    "message": f"Download concluído com sucesso ({len(downloaded_items)} módulo(s) descarregados).",
                    "downloaded": downloaded_items,
                    "errors": errors,
                    "created_trial_id": time_str,
                    "catalog": GLOBAL_STATE["catalog"]
                })
            else:
                self.send_json_response({
                    "status": "warning",
                    "message": "Nenhum módulo devolveu dados de ensaio.",
                    "downloaded": [],
                    "errors": errors
                }, status_code=200)
            return

        # 2. Carregamento de Novos Ficheiros via Upload
        if path == "/api/upload":
            content_type = self.headers.get("Content-Type", "")
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)

            if "multipart/form-data" in content_type:
                boundary = content_type.split("boundary=")[1].encode()
                parts = body.split(b"--" + boundary)
                uploaded_fns = []
                for part in parts:
                    if b"filename=" in part:
                        headers_part, file_data = part.split(b"\r\n\r\n", 1)
                        file_data = file_data.rstrip(b"\r\n")
                        h_str = headers_part.decode("utf-8", errors="replace")
                        fn = "upload.bin"
                        for line in h_str.split("\r\n"):
                            if "filename=" in line:
                                fn = line.split("filename=")[1].strip('"')

                        trial_id, _ = extract_trial_info(fn)
                        target_sub = os.path.join(DATA_DIR, trial_id)
                        os.makedirs(target_sub, exist_ok=True)
                        save_path = os.path.join(target_sub, fn)
                        with open(save_path, "wb") as f:
                            f.write(file_data)

                        if fn.lower().endswith(".bin"):
                            recs, meta = parse_binary_data(file_data, fn)
                            csv_fn = f"{os.path.splitext(fn)[0]}.csv"
                            csv_path = os.path.join(target_sub, csv_fn)
                            save_records_to_csv(recs, meta, csv_path)
                        else:
                            recs, meta = parse_csv_file(save_path)

                        if recs:
                            meta["filepath"] = save_path
                            GLOBAL_STATE["loaded_files"][fn] = {"meta": meta, "records": recs}
                            uploaded_fns.append(fn)

                rebuild_trials_database()
                self.send_json_response({
                    "status": "success",
                    "message": f"{len(uploaded_fns)} ficheiro(s) carregado(s) e indexado(s) com sucesso.",
                    "files": uploaded_fns,
                    "catalog": GLOBAL_STATE["catalog"]
                })
            else:
                self.send_error(400, "Content-Type Inválido")
            return

        # 2. Descoberta e Atualização de Ficheiros no Disco do Servidor
        if path == "/api/load_server_files":
            organize_existing_files_into_subdirs()
            found = scan_server_directory_files()
            rebuild_trials_database()
            self.send_json_response({
                "status": "success",
                "trials": GLOBAL_STATE["catalog"],
                "new_files_found": found
            })
            return

        # 3. Guardar Notas e Ground-Truth do Ensaio
        if path == "/api/notes":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            try:
                payload = json.loads(body.decode("utf-8"))
                tid = payload.get("trial_id")
                if tid:
                    notes = load_trial_metadata()
                    notes[tid] = {
                        "title": payload.get("title", ""),
                        "campaign": payload.get("campaign", ""),
                        "ref_distance_m": payload.get("ref_distance_m", None),
                        "ref_distances": payload.get("ref_distances", {}),
                        "comments": payload.get("comments", "")
                    }
                    save_trial_metadata(notes)
                    rebuild_trials_database()
                    self.send_json_response({"status": "success"})
                    return
            except Exception as e:
                self.send_json_response({"error": str(e)}, status_code=400)
                return

        # 4. Comparação Multi-Ensaio
        if path == "/api/compare":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            try:
                payload = json.loads(body.decode("utf-8"))
                req_trial_ids = payload.get("trial_ids", [])
                compared_trials = []
                for tid in req_trial_ids:
                    if tid in GLOBAL_STATE["trials"]:
                        t_data = GLOBAL_STATE["trials"][tid]
                        compared_trials.append({
                            "id": t_data["id"],
                            "time": t_data["time"],
                            "user_title": t_data["trial_info"].get("user_title", ""),
                            "nodes": t_data["trial_info"].get("nodes", []),
                            "duration_s": t_data["trial_info"].get("duration_s", 0.0),
                            "links": t_data["trial_info"].get("links", []),
                            "kpi": t_data["kpi"],
                            "tdoa_freq_hz": t_data["trial_info"].get("tdoa_freq_hz", 0.0),
                            "twr_freq_hz": t_data["trial_info"].get("twr_freq_hz", 0.0),
                            "sync_period_s": t_data["trial_info"].get("sync_period_s", 0.0),
                            "sync_period_ms": t_data["trial_info"].get("sync_period_ms", 0),
                            "records": t_data["records"]
                        })
                self.send_json_response({
                    "status": "success",
                    "trials": compared_trials
                })
                return
            except Exception as e:
                self.send_json_response({"error": str(e)}, status_code=400)
                return

        # 5. Eliminar / Limpar Ficheiros de Log (.bin e .csv)
        if path in ["/api/logs/clear", "/api/trial/delete"]:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
                scope = payload.get("scope", "all" if path == "/api/logs/clear" else "trial")
                trial_id = payload.get("trial_id")
                res = delete_log_files(scope=scope, trial_id=trial_id)
                self.send_json_response(res)
                return
            except Exception as e:
                self.send_json_response({"error": str(e)}, status_code=500)
                return

        self.send_error(404, "Recurso não encontrado")

def start_web_server(port=8080, initial_files=None):
    """Inicia o servidor Web com suporte a catálogo e análise científica de ensaios para SSH."""
    organize_existing_files_into_subdirs()
    if initial_files:
        for f in initial_files:
            recs, meta = load_file(f)
            if recs:
                GLOBAL_STATE["loaded_files"][os.path.basename(f)] = {"meta": meta, "records": recs}
    else:
        scan_server_directory_files()
    rebuild_trials_database()

    host = "0.0.0.0"
    server = http.server.ThreadingHTTPServer((host, port), SwarmLocHttpHandler)

    ip = "localhost"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass

    print("\n" + "=" * 80)
    print("  [SWARMLOC SCIENTIFIC UI] Servidor Web Cientifico Ativo!")
    print("=" * 80)
    print(f"  Aceda no seu navegador (browser do PC local) em:")
    print(f"    -> http://{ip}:{port}  (Rede local / Tailscale / IP Direto)")
    print(f"    -> http://localhost:{port}  (se usar tunel SSH: ssh -L {port}:localhost:{port} user@host)")
    print("")
    print(f"  Ensaios carregados no Catalogo: {len(GLOBAL_STATE['catalog'])}")
    for t in GLOBAL_STATE["catalog"]:
        print(f"    * Ensaio {t['id']} ({t['time']}): {t['total_records']} amostras | Nos: {t['nodes']}")
    print("=" * 80)
    print("  Prima Ctrl+C no terminal para parar o servidor.\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[SERVIDOR] Servidor Web SwarmLoc encerrado com sucesso.")
        try:
            GLOBAL_TELEMETRY_ENGINE.disconnect()
        except Exception:
            pass
        server.server_close()

# =============================================================================
# 5. EXECUÇÃO EM MODO TERMINAL (CLI)
# =============================================================================

def run_cli(files: list, ref_dist_m: float = None, output_png: str = "analysis_plot.png"):
    """Executa o processamento direto em linha de comandos (sem interface gráfica)."""
    all_records = []
    for f in files:
        recs, meta = load_file(f)
        if recs:
            print(f"[INFO] Carregados {len(recs)} registos de {f} (Nó: {meta.get('node_id', '?')}, Ensaio: {meta.get('trial_time', '?')})")
            all_records.extend(recs)

    if not all_records:
        print("[AVISO] Nenhum registo válido encontrado nos ficheiros fornecidos.")
        return

    groups = compute_group_metrics(all_records)
    print("\n" + "=" * 98)
    print("           RELATÓRIO CIENTÍFICO DE DESEMPENHO E ESTATÍSTICA SWARMLOC")
    print("=" * 98)
    print(f"{'Link / Destino':<16} | {'N':<6} | {'Sucesso':<9} | {'Dist Média':<12} | {'Jitter (std)':<12} | {'Drift Médio':<12}")
    print("-" * 98)

    for g in groups:
        print(f"{g['link_label']:<16} | {g['n_total']:<6} | {g['success_rate']:>7.1f} % | {g['mean_dist']:.3f} m     | {g['std_mm']:>+7.1f} mm   | {g['mean_drift']:>+7.2f} ppm")
    print("=" * 98 + "\n")

    if output_png:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            fig, ax = plt.subplots(figsize=(10, 6))
            for g in groups:
                v = [r["distance_m"] for r in g["records"] if r.get("status") == "OK" and r["distance_m"] is not None]
                s = [r["seq"] for r in g["records"] if r.get("status") == "OK" and r["distance_m"] is not None]
                if v:
                    ax.plot(s, v, "o-", markersize=2.5, alpha=0.7, label=g["link_label"])
            if ref_dist_m is not None:
                ax.axhline(ref_dist_m, color="red", linestyle="--", label=f"Ref ({ref_dist_m} m)")
            ax.set_title("SwarmLoc UWB - Ranging e Dispersão de Enxame")
            ax.set_xlabel("N.º de Sequência")
            ax.set_ylabel("Distância (m)")
            ax.grid(True, linestyle=":", alpha=0.6)
            ax.legend()
            fig.tight_layout()
            fig.savefig(output_png, dpi=200)
            print(f"[GRÁFICO SUCESSO] Imagem gravada: {output_png}")
            plt.close()
        except Exception as e:
            print(f"[AVISO] Não foi possível gerar gráfico CLI: {e}")

# =============================================================================
# 6. ENTRY POINT
# =============================================================================

def main():
    parser = argparse.ArgumentParser(description="SwarmLoc - Conversor e Analisador de Enxames UWB")
    parser.add_argument("inputs", nargs="*", help="Ficheiros .bin ou .csv para analisar")
    parser.add_argument("-p", "--port", type=int, default=8080, help="Porta HTTP para o servidor Web GUI (padrão: 8080)")
    parser.add_argument("-o", "--output", default="analysis_plot.png", help="Caminho da imagem PNG de saída (CLI)")
    parser.add_argument("--ref", type=float, default=None, help="Distância real de referência em metros")
    parser.add_argument("--cli", action="store_true", help="Forçar execução em modo terminal sem abrir GUI nem Web")
    parser.add_argument("--web", action="store_true", help="Forçar abertura do servidor Web GUI")
    parser.add_argument("--baud", type=int, default=460800,
                        help="Baud por omissão da UART para conexões sem baud explícito (115200/230400/460800/921600; padrão oficial: 460800 — 921600 satura o J-Link OB do COM14)")
    args = parser.parse_args()

    # Default de baud configurável no arranque (a UI envia o baud escolhido por conexão;
    # este default serve conexões API sem baud explícito e o estado inicial do motor).
    try:
        GLOBAL_TELEMETRY_ENGINE.baudrate = int(args.baud)
    except Exception:
        pass

    if args.cli:
        if not args.inputs:
            local_files = [f for f in os.listdir(".") if f.startswith("raw_") and f.endswith((".bin", ".csv"))]
            if local_files:
                args.inputs = local_files
            else:
                print("[ERRO] Modo CLI requer ficheiros como argumento ou existentes no diretório.")
                sys.exit(1)
        run_cli(args.inputs, args.ref, args.output)
    else:
        start_web_server(port=args.port, initial_files=args.inputs)

if __name__ == "__main__":
    main()
