#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SwarmLoc — Captura Silenciosa da UART (formato .swraw) e Reprodução Fiel
========================================================================

Esta funcionalidade grava, byte-a-byte, exatamente o que chega das portas série
(UART), com um carimbo temporal monotónico por chunk, para que a sessão possa
ser REPRODUZIDA MAIS TARDE COM FIDELIDADE TOTAL — sem atrasos acrescentados, sem
reamostragem e sem extrapolações. É deliberadamente independente do parser e da
telemetria viva: só recebe e guarda.

Porquê um formato próprio (.swraw) e não CSV à cabeça?
------------------------------------------------------
A UART transporta bytes crus (frames binários de 7 B/54 B + linhas ASCII). Um
CSV de texto não os representa sem perdas nem preserva o timing real de chegada.
O `.swraw` é um contentor binário auto-descritivo, compacto e sem perdas, com o
tempo monotónico (`perf_counter`) de cada chunk — a base honesta para replay fiel.
Para estudo/inspeção, há exportação para CSV e JSONL (ver `export_csv`/`export_jsonl`).

Layout do ficheiro .swraw (little-endian):
------------------------------------------
    MAGIC      9 bytes   b"SWRAWUART"
    VERSION    uint8     = 1
    HLEN       uint32    comprimento do cabeçalho JSON
    HEADER     HLEN      JSON utf-8: {created_iso, epoch0, perf0, ports, baud,
                                      note, app_version, capture_only}
    <registos...>  até EOF, cada um:
        RTYPE  uint8     0 = dados, 1 = registo-de-porta
      RTYPE==1 (registo de porta descoberta durante a captura):
        port_idx uint8
        name_len uint16
        name     name_len bytes (utf-8, ex.: "COM6")
      RTYPE==0 (chunk de dados cru recebido da UART):
        port_idx uint8     índice da porta (ver registos de porta)
        t_mono   float64   segundos monotónicos desde o início (perf_counter)
        t_epoch  float64   epoch de parede (time.time) do instante da leitura
        length   uint32    nº de bytes do payload
        payload  length    bytes crus EXATAMENTE como lidos da porta

Uso em linha de comando:
------------------------
    python raw_capture.py info       <ficheiro.swraw>
    python raw_capture.py export-csv <ficheiro.swraw> [saida.csv]
    python raw_capture.py export-jsonl <ficheiro.swraw> [saida.jsonl]
    python raw_capture.py replay     <ficheiro.swraw> [--speed 1.0] [--instant]
"""

import os
import io
import json
import time
import struct
import threading
import queue
import datetime

MAGIC = b"SWRAWUART"
VERSION = 1

# Formatos struct (little-endian)
_HDR_PREFIX = struct.Struct("<9sBI")          # MAGIC, VERSION, HLEN
_REC_DATA = struct.Struct("<BBddI")            # RTYPE=0, port_idx, t_mono, t_epoch, length
_REC_PORT_PREFIX = struct.Struct("<BBH")       # RTYPE=1, port_idx, name_len

RTYPE_DATA = 0
RTYPE_PORT = 1

CAPTURE_EXT = ".swraw"


# =============================================================================
# ESCRITOR — Captura não-bloqueante (fila + thread de disco dedicada)
# =============================================================================
class RawUartCapture:
    """
    Escritor de captura silenciosa da UART.

    O método `write()` é chamado a partir dos workers de leitura série e NUNCA
    bloqueia em disco: apenas coloca o chunk numa fila. Uma thread dedicada
    esvazia a fila e escreve no `.swraw`. Assim garante-se "sem atrasos" no
    caminho de receção da UART.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self.active = False
        self.capture_only = False
        self.filepath = None
        self.note = None
        self._fh = None
        self._q = None
        self._thread = None
        self._stop_evt = None
        self._port_idx = {}          # {port_name: idx}
        self._perf0 = None
        self._epoch0 = None
        # Estatísticas (atualizadas pela thread de escrita)
        self._bytes = 0
        self._chunks = 0
        self._bytes_by_port = {}
        self._dropped = 0            # chunks perdidos (só se a fila falhar)

    # ---- ciclo de vida ------------------------------------------------------
    def start(self, out_dir, ports=None, baud=115200, note=None,
              capture_only=False, app_version=None):
        with self._lock:
            if self.active:
                return self.status()
            os.makedirs(out_dir, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            self.filepath = os.path.join(out_dir, f"uart_raw_{ts}{CAPTURE_EXT}")
            self.note = note
            self.capture_only = bool(capture_only)
            self._port_idx = {}
            self._bytes = 0
            self._chunks = 0
            self._bytes_by_port = {}
            self._dropped = 0
            self._perf0 = time.perf_counter()
            self._epoch0 = time.time()

            header = {
                "format": "swraw",
                "version": VERSION,
                "created_iso": datetime.datetime.now().isoformat(),
                "epoch0": self._epoch0,
                "perf0": 0.0,  # o relógio monotónico arranca em 0 no ficheiro
                "ports": list(ports) if ports else [],
                "baud": baud,
                "note": note,
                "app_version": app_version,
                "capture_only": self.capture_only,
            }
            self._fh = open(self.filepath, "wb", buffering=1024 * 256)
            hbytes = json.dumps(header, ensure_ascii=False).encode("utf-8")
            self._fh.write(_HDR_PREFIX.pack(MAGIC, VERSION, len(hbytes)))
            self._fh.write(hbytes)

            # Pré-regista as portas conhecidas (para idx determinísticos)
            for p in (ports or []):
                self._ensure_port_idx_locked(p, write=True)

            self._q = queue.Queue()
            self._stop_evt = threading.Event()
            self._thread = threading.Thread(target=self._writer_loop, daemon=True)
            self.active = True
            self._thread.start()
            return self.status()

    def stop(self):
        with self._lock:
            if not self.active:
                return {"status": "not_capturing"}
            self.active = False
            stop_evt = self._stop_evt
            q = self._q
            th = self._thread
        # Sinaliza fim e espera a fila esvaziar (fora do lock para não bloquear writes)
        if q is not None:
            q.put(None)  # sentinela
        if stop_evt is not None:
            stop_evt.set()
        if th is not None:
            th.join(timeout=5.0)
        with self._lock:
            try:
                if self._fh:
                    self._fh.flush()
                    self._fh.close()
            except Exception:
                pass
            self._fh = None
            res = {
                "status": "capture_stopped",
                "filepath": self.filepath,
                "filename": os.path.basename(self.filepath) if self.filepath else None,
                "bytes": self._bytes,
                "chunks": self._chunks,
                "duration_s": round(time.perf_counter() - self._perf0, 3) if self._perf0 else 0.0,
                "bytes_by_port": dict(self._bytes_by_port),
            }
            return res

    # ---- caminho quente: chamado pelos workers série -----------------------
    def write(self, port, data, t_mono=None, t_epoch=None):
        """Enfileira um chunk cru. Não bloqueia em disco. Seguro entre threads."""
        if not self.active or not data:
            return
        q = self._q
        if q is None:
            return
        tm = (t_mono if t_mono is not None else time.perf_counter()) - (self._perf0 or 0.0)
        te = t_epoch if t_epoch is not None else time.time()
        try:
            q.put_nowait((port, tm, te, data))
        except Exception:
            self._dropped += 1

    # ---- interno ------------------------------------------------------------
    def _ensure_port_idx_locked(self, port, write=False):
        idx = self._port_idx.get(port)
        if idx is None:
            idx = len(self._port_idx)
            self._port_idx[port] = idx
            if write and self._fh:
                name = (port or "").encode("utf-8")[:65535]
                self._fh.write(_REC_PORT_PREFIX.pack(RTYPE_PORT, idx, len(name)))
                self._fh.write(name)
        return idx

    def _writer_loop(self):
        q = self._q
        fh = self._fh
        while True:
            item = q.get()
            if item is None:
                break
            try:
                port, tm, te, data = item
                with self._lock:
                    idx = self._ensure_port_idx_locked(port, write=True)
                    fh.write(_REC_DATA.pack(RTYPE_DATA, idx, tm, te, len(data)))
                    fh.write(data)
                    self._bytes += len(data)
                    self._chunks += 1
                    self._bytes_by_port[port] = self._bytes_by_port.get(port, 0) + len(data)
            except Exception as e:
                print(f"[RAW CAPTURE] Erro a escrever chunk: {e}")
        # Drena o que restar sem bloquear
        try:
            while True:
                item = q.get_nowait()
                if item is None:
                    continue
                port, tm, te, data = item
                with self._lock:
                    idx = self._ensure_port_idx_locked(port, write=True)
                    fh.write(_REC_DATA.pack(RTYPE_DATA, idx, tm, te, len(data)))
                    fh.write(data)
                    self._bytes += len(data)
                    self._chunks += 1
                    self._bytes_by_port[port] = self._bytes_by_port.get(port, 0) + len(data)
        except queue.Empty:
            pass

    def status(self):
        with self._lock:
            dur = round(time.perf_counter() - self._perf0, 2) if (self.active and self._perf0) else 0.0
            rate = round(self._bytes / dur, 1) if (self.active and dur > 0.3) else 0.0
            return {
                "is_capturing": self.active,
                "capture_only": self.capture_only,
                "filepath": self.filepath,
                "filename": os.path.basename(self.filepath) if self.filepath else None,
                "bytes": self._bytes,
                "bytes_formatted": _fmt_bytes(self._bytes),
                "chunks": self._chunks,
                "duration_s": dur,
                "byte_rate_s": rate,
                "ports": list(self._port_idx.keys()),
                "bytes_by_port": dict(self._bytes_by_port),
                "dropped": self._dropped,
                "note": self.note,
            }


# =============================================================================
# LEITOR / REPRODUÇÃO — iteração, replay fiel, exportação
# =============================================================================
def read_header(fh):
    """Lê e valida o cabeçalho; devolve (header_dict). Deixa fh no 1.º registo."""
    prefix = fh.read(_HDR_PREFIX.size)
    if len(prefix) < _HDR_PREFIX.size:
        raise ValueError("Ficheiro .swraw truncado (sem cabeçalho)")
    magic, version, hlen = _HDR_PREFIX.unpack(prefix)
    if magic != MAGIC:
        raise ValueError("Assinatura .swraw inválida (não é uma captura SwarmLoc UART)")
    hbytes = fh.read(hlen)
    if len(hbytes) < hlen:
        raise ValueError("Cabeçalho .swraw truncado")
    header = json.loads(hbytes.decode("utf-8"))
    header["_version"] = version
    return header


def iter_records(filepath):
    """
    Gera, em ordem, os registos de dados do ficheiro como dicts:
        {"i", "port", "t_mono", "t_epoch", "data": bytes}
    Resolve os registos de porta automaticamente. Robusto a ficheiros truncados
    (uma captura interrompida a meio continua legível até ao ponto de corte).
    """
    with open(filepath, "rb") as fh:
        header = read_header(fh)
        idx_to_port = {}
        for i, p in enumerate(header.get("ports") or []):
            idx_to_port[i] = p  # pista; registos RTYPE_PORT confirmam/estendem
        i = 0
        while True:
            rtype_b = fh.read(1)
            if not rtype_b:
                break
            rtype = rtype_b[0]
            if rtype == RTYPE_PORT:
                rest = fh.read(_REC_PORT_PREFIX.size - 1)
                if len(rest) < _REC_PORT_PREFIX.size - 1:
                    break
                _, port_idx, name_len = _REC_PORT_PREFIX.unpack(rtype_b + rest)
                name = fh.read(name_len)
                if len(name) < name_len:
                    break
                idx_to_port[port_idx] = name.decode("utf-8", errors="replace")
            elif rtype == RTYPE_DATA:
                rest = fh.read(_REC_DATA.size - 1)
                if len(rest) < _REC_DATA.size - 1:
                    break
                _, port_idx, t_mono, t_epoch, length = _REC_DATA.unpack(rtype_b + rest)
                data = fh.read(length)
                if len(data) < length:
                    break  # truncado
                yield {
                    "i": i,
                    "port": idx_to_port.get(port_idx, f"#{port_idx}"),
                    "t_mono": t_mono,
                    "t_epoch": t_epoch,
                    "data": data,
                }
                i += 1
            else:
                break  # desconhecido → para em segurança


def summarize(filepath):
    """Resumo estatístico de uma captura (para estudo/listagem)."""
    with open(filepath, "rb") as fh:
        header = read_header(fh)
    n = 0
    total_bytes = 0
    by_port = {}
    t_first = None
    t_last = None
    for rec in iter_records(filepath):
        n += 1
        total_bytes += len(rec["data"])
        by_port[rec["port"]] = by_port.get(rec["port"], 0) + len(rec["data"])
        if t_first is None:
            t_first = rec["t_mono"]
        t_last = rec["t_mono"]
    duration = (t_last - t_first) if (t_first is not None and t_last is not None) else 0.0
    return {
        "filepath": filepath,
        "filename": os.path.basename(filepath),
        "header": header,
        "chunks": n,
        "bytes": total_bytes,
        "bytes_formatted": _fmt_bytes(total_bytes),
        "duration_s": round(duration, 3),
        "byte_rate_s": round(total_bytes / duration, 1) if duration > 0 else 0.0,
        "bytes_by_port": by_port,
        "created_iso": header.get("created_iso"),
        "note": header.get("note"),
        "capture_only": header.get("capture_only"),
    }


def replay(filepath, callback, speed=1.0, instant=False):
    """
    Reproduz a captura chamando callback(port, t_mono, t_epoch, data) por chunk,
    respeitando os intervalos reais de chegada (sem reamostrar nem extrapolar).

    - instant=True  → sem pausas (máxima velocidade, para reprocessamento/estudo).
    - speed         → fator de velocidade (2.0 = 2x mais rápido) quando não instant.
    Devolve o nº de chunks reproduzidos.
    """
    sp = speed if speed and speed > 0 else 1.0
    first_mono = None
    wall_start = 0.0
    n = 0
    for rec in iter_records(filepath):
        if not instant:
            if first_mono is None:
                first_mono = rec["t_mono"]
                wall_start = time.perf_counter()
            else:
                # Alinha cada chunk ao relógio de parede a partir do início, para
                # reproduzir o intervalo real sem acumular desvio (fiel, sem extrapolar).
                target = wall_start + (rec["t_mono"] - first_mono) / sp
                sleep_s = target - time.perf_counter()
                if sleep_s > 0:
                    time.sleep(sleep_s)
        callback(rec["port"], rec["t_mono"], rec["t_epoch"], rec["data"])
        n += 1
    return n


def export_csv(filepath, out_path=None):
    """Exporta a captura para CSV (uma linha por chunk) para inspeção/estudo."""
    if out_path is None:
        out_path = os.path.splitext(filepath)[0] + ".csv"
    with open(out_path, "w", encoding="utf-8", newline="") as out:
        out.write("idx,t_mono_s,t_epoch,iso_time,port,n_bytes,hex_payload\n")
        for rec in iter_records(filepath):
            iso = datetime.datetime.fromtimestamp(rec["t_epoch"]).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            out.write("%d,%.6f,%.6f,%s,%s,%d,%s\n" % (
                rec["i"], rec["t_mono"], rec["t_epoch"], iso, rec["port"],
                len(rec["data"]), rec["data"].hex()
            ))
    return out_path


def export_jsonl(filepath, out_path=None):
    """Exporta a captura para JSONL (uma linha JSON por chunk)."""
    if out_path is None:
        out_path = os.path.splitext(filepath)[0] + ".jsonl"
    with open(out_path, "w", encoding="utf-8") as out:
        for rec in iter_records(filepath):
            out.write(json.dumps({
                "i": rec["i"],
                "t_mono": round(rec["t_mono"], 6),
                "t_epoch": round(rec["t_epoch"], 6),
                "port": rec["port"],
                "len": len(rec["data"]),
                "hex": rec["data"].hex(),
            }, ensure_ascii=False) + "\n")
    return out_path


def _fmt_bytes(n):
    try:
        n = float(n)
    except Exception:
        return str(n)
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def list_captures(captures_dir):
    """Lista as capturas .swraw de um diretório com metadados (ordenadas, recente→antigo)."""
    if not os.path.isdir(captures_dir):
        return []
    items = []
    for fn in os.listdir(captures_dir):
        if not fn.endswith(CAPTURE_EXT):
            continue
        fp = os.path.join(captures_dir, fn)
        try:
            st = os.stat(fp)
            info = {"filename": fn, "size_bytes": st.st_size, "size_formatted": _fmt_bytes(st.st_size)}
            try:
                with open(fp, "rb") as fh:
                    header = read_header(fh)
                info["created_iso"] = header.get("created_iso")
                info["ports"] = header.get("ports")
                info["note"] = header.get("note")
                info["capture_only"] = header.get("capture_only")
            except Exception:
                info["created_iso"] = datetime.datetime.fromtimestamp(st.st_mtime).isoformat()
            items.append(info)
        except Exception:
            continue
    items.sort(key=lambda x: x["filename"], reverse=True)
    return items


# =============================================================================
# CLI
# =============================================================================
def _main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    if cmd == "info" and len(argv) >= 3:
        s = summarize(argv[2])
        print(json.dumps(s, indent=2, ensure_ascii=False))
        return 0
    if cmd == "export-csv" and len(argv) >= 3:
        out = export_csv(argv[2], argv[3] if len(argv) >= 4 else None)
        print(f"CSV escrito: {out}")
        return 0
    if cmd == "export-jsonl" and len(argv) >= 3:
        out = export_jsonl(argv[2], argv[3] if len(argv) >= 4 else None)
        print(f"JSONL escrito: {out}")
        return 0
    if cmd == "replay" and len(argv) >= 3:
        speed = 1.0
        instant = "--instant" in argv
        if "--speed" in argv:
            try:
                speed = float(argv[argv.index("--speed") + 1])
            except Exception:
                speed = 1.0
        count = {"n": 0, "bytes": 0}

        def cb(port, t_mono, t_epoch, data):
            count["n"] += 1
            count["bytes"] += len(data)

        n = replay(argv[2], cb, speed=speed, instant=instant)
        print(f"Reproduzidos {n} chunks ({_fmt_bytes(count['bytes'])}) "
              f"[{'instantâneo' if instant else f'{speed}x fiel'}]")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv))
