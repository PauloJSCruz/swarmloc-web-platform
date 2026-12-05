/*
 * live_uwb_logic.js — lógica pura (sem DOM) da página Monitorização UWB (acquisition_live.html).
 *
 * Só agrega/apresenta valores que o backend já classificou (/api/live/uwb_monitor); não
 * recalcula o que o backend calcula (estado do offset, plausibilidade ASCII, desfecho RX,
 * validade do PDR, ranging operacional). Sem interpolação, extrapolação nem amostras sintéticas.
 * Testado em tests/web/test_live_uwb_logic.mjs (node --test).
 */
(function (root) {
  "use strict";

  const TDOA_MIN_M = 0.05;            // janela do firmware [0.05, 30) m (uwb_tdoa.c)
  const SYSTEMATIC_MIN_LINES = 5;     // F8: N mínimo para sinalizar rejeição sistemática numa ligação
  const HOST_TS_RES_S = 0.001;        // P6: abaixo disto o intervalo não é resolúvel com a hora de chegada ao host

  // ---- F5: reinados a partir das transições RECEBIDAS ([SWARM:ROLE] "assumiu") ----
  // transitions: [{t, assumed}] ordenadas por t. Devolve o Master do reinado que contém t, ou
  // null se t é anterior à primeira transição conhecida (reinado desconhecido — não se adivinha).
  function reignAt(t, transitions) {
    let m = null;
    for (const tr of transitions) {
      if (!tr.assumed) continue;
      if (tr.t <= t) m = { master: tr.assumed, t0: tr.t };
      else break;
    }
    return m;
  }

  // Agrupa amostras [t, valor, ...] por reinado. fallback(sample) → Master inferido pelo backend
  // (ex.: reign_master do 16B) quando não há transição recebida anterior.
  function groupByReign(samples, transitions, fallback) {
    const groups = new Map();
    for (const s of samples) {
      const r = reignAt(s[0], transitions);
      const master = r ? r.master : (fallback ? fallback(s) : null);
      const key = (r ? r.t0 : "pre") + "|" + (master || "?");
      if (!groups.has(key)) groups.set(key, { key, master, t0: r ? r.t0 : null, source: r ? "rx" : (master ? "inf" : "none"), pts: [] });
      groups.get(key).pts.push(s);
    }
    return Array.from(groups.values());
  }

  // Intervalos de reinado [t0, t1) entre sinceT e nowT. Um intervalo inicial sem anúncio recebido
  // fica com master=null e source="none" (não se atribui Master sem evidência).
  // breaks: instantes em que a continuidade dos anúncios se perdeu (ex.: recomeço do stream do backend);
  // após uma quebra o Master é desconhecido até ao anúncio seguinte (não se prolonga o reinado anterior).
  function reignIntervals(transitions, sinceT, nowT, breaks) {
    const evs = transitions.filter(x => x.assumed).map(x => ({ t: x.t, master: x.assumed }))
      .concat((breaks || []).map(t => ({ t, master: null, brk: true })))
      .sort((a, b) => a.t - b.t);
    const out = [];
    let prev = { t: sinceT, master: null };
    for (const x of evs) {
      if (x.t > prev.t) out.push({ master: prev.master, t0: prev.t, t1: x.t, source: prev.master ? "rx" : "none" });
      prev = x;
    }
    out.push({ master: prev.master, t0: prev.t, t1: nowT, source: prev.master ? "rx" : "none", open: true });
    return out.filter(r => r.t1 > sinceT && r.t1 > r.t0);
  }

  // Estatística de um reinado: só para reinados com Master conhecido (anúncio recebido) e só com
  // amostras cuja referência (reign_master do backend) é esse Master. Reinado desconhecido → null
  // (nunca se calcula uma mediana sobre amostras de reinados possivelmente diferentes).
  // drift: [[t, ppm, kind, ref]]; com ref (linha TWR/RX do líder) exige ref === Master do reinado.
  function reignStats(r, m16, drift, node) {
    if (!r.master) return null;
    if (r.master === node) return { isMaster: true };
    const inR = s => s.epoch >= r.t0 && s.epoch < r.t1 && s.reign_master === r.master;
    const off = m16.filter(s => inR(s) && s.offset_state === "measured").map(s => s.offset_ms);
    const noSync = m16.filter(s => inR(s) && s.offset_state === "tg_eq_tl_no_sync").length;
    const dr = drift.filter(x => x[0] >= r.t0 && x[0] < r.t1 && (x[3] == null || x[3] === r.master)).map(x => x[1]);
    return { isMaster: false, nOff: off.length, offMedian: median(off), noSync, nDrift: dr.length, driftMedian: median(dr) };
  }

  function median(a) {
    if (!a.length) return null;
    const s = [...a].sort((x, y) => x - y), k = s.length >> 1;
    return s.length % 2 ? s[k] : (s[k - 1] + s[k]) / 2;
  }

  // ---- F2/F3: tabela e gráfico do offset usam a MESMA série (amostras 16B acumuladas) ----
  // series: [{epoch, offset_ms, offset_raw_ms, offset_state, reign_master}] ordenada por epoch.
  function offsetSummary(series, sinceT) {
    const win = series.filter(s => s.epoch >= sinceT);
    const counts = { measured: 0, tg_eq_tl_no_sync: 0, master_reference: 0 };
    for (const s of win) counts[s.offset_state] = (counts[s.offset_state] || 0) + 1;
    const last = win.length ? win[win.length - 1] : null;
    let lastMeasured = null;
    for (let i = win.length - 1; i >= 0; i--) if (win[i].offset_state === "measured") { lastMeasured = win[i]; break; }
    return { n: win.length, counts, last, lastMeasured,
             chartPts: win.filter(s => s.offset_state === "measured").map(s => [s.epoch, s.offset_ms]) };
  }

  // ---- F8/F9: agregação por ligação emissor→recetor das linhas [TDOA:RX] ----
  // lines: [[t, r]] com r.src, r.outcome, r.dist_m, r.tof_raw_ns, r.leader (desfecho do backend).
  function linkStats(lines, sinceT) {
    const links = new Map();
    for (const [t, r] of lines) {
      if (t < sinceT || !r.src) continue;
      const key = r.src + "→" + r.dst;
      const L = links.get(key) || { src: r.src, dst: r.dst, all: 0, leader: 0,
        outcomes: { valid: 0, rejected_window: 0, rejected_sync_age: 0, awaiting_calibration: 0, rejected_other: 0, invalid_backend: 0 },
        valid: [], rejTof: [], last: null };
      L.all++; if (r.leader) L.leader++;
      L.outcomes[r.outcome] = (L.outcomes[r.outcome] || 0) + 1;
      if (r.outcome === "valid" && r.dist_m != null) L.valid.push([t, r]);
      if (r.outcome === "rejected_window" && r.tof_raw_ns != null) L.rejTof.push(r.tof_raw_ns);
      L.last = [t, r];
      links.set(key, L);
    }
    for (const L of links.values()) {
      const ds = L.valid.map(v => v[1].dist_m), N = ds.length;
      L.n = N;
      L.mu = N >= 1 ? ds.reduce((a, b) => a + b, 0) / N : null;
      L.sigma = N >= 2 ? Math.sqrt(ds.reduce((a, b) => a + (b - L.mu) * (b - L.mu), 0) / N) : null;  // populacional
      L.rejTofMedian = median(L.rejTof);
      L.rejTofNeg = L.rejTof.filter(x => x < 0).length;
      // F9: μ/σ só incluem distâncias >= 0,05 m; qualquer rejeição "fora de janela" na mesma ligação
      // significa que a cauda inferior foi censurada (μ enviesada para cima, σ subestimada).
      L.censored = L.outcomes.rejected_window;
      // F8: sinalização CALCULADA (não é motivo recebido): todas as linhas da ligação na janela
      // foram rejeitadas por estarem fora de [0.05, 30) m, com N mínimo.
      L.systematic = L.all >= SYSTEMATIC_MIN_LINES && L.outcomes.rejected_window === L.all;
    }
    return Array.from(links.values()).sort((a, b) => (a.dst + a.src).localeCompare(b.dst + b.src));
  }

  // ---- P1: offset do reinado ATUAL (mesmo reinado E mesma referência Master) ----
  // reignT0 = início do reinado atual segundo o anúncio [SWARM:ROLE] recebido (null se desconhecido).
  // Sem reignT0, usa-se só a sequência final contínua de amostras cujo reign_master (backend, Inf)
  // é o Master atual. Mediana só com N >= nMin amostras "measured".
  // minT: limite de continuidade (ex.: recomeço do stream do backend). Um anúncio anterior a minT não
  // delimita o reinado atual (podem ter-se perdido anúncios); nesse caso usam-se só amostras >= minT.
  function currentReignOffset(m16, curM, reignT0, nMin, nowT, minT) {
    let samples;
    let source;
    const floorT = minT != null ? minT : -Infinity;
    if (reignT0 != null && reignT0 >= floorT) {
      samples = m16.filter(s => s.epoch >= reignT0 && s.reign_master === curM);
      source = "rx";
    } else {
      samples = [];
      for (let i = m16.length - 1; i >= 0 && m16[i].reign_master === curM && m16[i].epoch >= floorT; i--) samples.unshift(m16[i]);
      source = "inf";
    }
    const meas = samples.filter(s => s.offset_state === "measured");
    const n = meas.length;
    return {
      master: curM, source, n, nMin, insufficient: n < nMin,
      median: n >= nMin ? median(meas.map(s => s.offset_ms)) : null,
      t0: n ? meas[0].epoch : null, t1: n ? meas[n - 1].epoch : null,
      newestAgeS: n ? nowT - meas[n - 1].epoch : null,
      nNoSync: samples.filter(s => s.offset_state === "tg_eq_tl_no_sync").length,
    };
  }

  // ---- P2: último offset medido enquanto Slave (para um módulo que é agora Master) ----
  function lastOffsetAsSlave(m16, nid) {
    for (let i = m16.length - 1; i >= 0; i--) {
      const s = m16[i];
      if (s.offset_state === "measured" && s.reign_master && s.reign_master !== nid) return s;
    }
    return null;
  }

  // ---- P4: extensão do eixo Y. Os rótulos mostram o mínimo/máximo REAIS dos dados; a margem
  // visual não é rotulada e não ultrapassa o limite inferior declarado da série (floor). ----
  function axisExtent(values, floor) {
    const v = values.filter(x => x != null && isFinite(x));
    if (!v.length) return null;
    const dataLo = Math.min(...v), dataHi = Math.max(...v);
    let lo = dataLo, hi = dataHi;
    if (lo === hi) { const d = Math.max(1e-3, Math.abs(lo) * 0.1); lo -= d; hi += d; }
    const pad = (hi - lo) * 0.08;
    lo -= pad; hi += pad;
    if (floor != null && dataLo >= floor && lo < floor) lo = floor;
    return { lo, hi, dataLo, dataHi };
  }

  // ---- P5: resumo global de sincronização (Master atual separado dos Slaves) ----
  function syncSummary(telByNode, curM, nodeIds) {
    const out = { confirmed: [], lastSyncedNotRecent: [], invalid: [], noInfo: [], master: null };
    for (const nid of nodeIds) {
      const t = telByNode[nid];
      if (curM && nid === curM) { out.master = { nid, tel: t || null }; continue; }
      const st = t ? t.state : "NO_INFO";
      if (st === "SYNC_CONFIRMED") out.confirmed.push(nid);
      else if (st === "LAST_SYNCED_NOT_RECENT") out.lastSyncedNotRecent.push(nid);
      else if (st === "SYNC_INVALID") out.invalid.push(nid);
      else out.noInfo.push(nid);            // NO_INFO e LAST_INVALID_NOT_RECENT (estado atual desconhecido)
    }
    out.slaves = nodeIds.filter(n => n !== curM).length;
    return out;
  }
  const TELEMETRY_LABEL = {
    SYNC_CONFIRMED: { cls: "okc", txt: "sync confirmada" },
    SYNC_INVALID: { cls: "bad", txt: "sync inválida" },
    LAST_SYNCED_NOT_RECENT: { cls: "warnc", txt: "último estado: sincronizado (sem telemetria recente — atual desconhecido)" },
    LAST_INVALID_NOT_RECENT: { cls: "warnc", txt: "último estado: sync inválida (sem telemetria recente — atual desconhecido)" },
    NO_INFO: { cls: "na", txt: "sem informação (nenhum frame 16B RX)" },
  };

  // ---- P6: apresentação de eventos inferidos com intervalo de incerteza ----
  // ev: {node_id, kind, t_before, t_after, interval_s, sync_before, sync_after}
  // transitions: [{t, assumed}] recebidas — só como contexto (Inf), nunca como causa.
  function eventView(ev, transitions) {
    const flag = b => (b ? "✓" : "✗");
    let txt;
    if (ev.kind === "sync_lost") txt = "flag sync passou de ✓ a ✗ (perda de sync inferida)";
    else if (ev.kind === "sync_recovered") txt = "flag sync passou de ✗ a ✓ (recuperação inferida)";
    else txt = `lacuna de telemetria 16B RX (flag ${flag(ev.sync_before)} → ${flag(ev.sync_after)}); o estado durante a lacuna é desconhecido`;
    let context = null;
    if (ev.kind === "telemetry_gap") {
      const own = transitions.filter(tr => tr.assumed === ev.node_id && tr.t >= ev.t_before - 0.5 && tr.t <= ev.t_after);
      context = own.length ? "anúncio [SWARM:ROLE] recebido no intervalo: o módulo assumiu a liderança (sem RX de beacons enquanto Master)"
                           : "sem anúncio de liderança do módulo recebido no intervalo — causa da lacuna não determinada";
    }
    // Frames do mesmo bloco de leitura USB têm a mesma hora do host: Δ = 0 não significa instante conhecido.
    const belowRes = ev.interval_s < HOST_TS_RES_S;
    const intervalTxt = belowRes ? "abaixo da resolução da hora do host (frames no mesmo bloco de leitura)"
                                 : (ev.interval_s * 1000).toFixed(ev.interval_s < 1 ? 1 : 0) + " ms";
    return { txt, context, t_before: ev.t_before, t_after: ev.t_after, interval_s: ev.interval_s, belowRes, intervalTxt };
  }

  // ---- C-R1a: nível de identificação do Master (backend: master_rotation) ----
  // confirmed → anúncio [SWARM:ROLE] recebido (Rec); candidate → inferido de outra telemetria (Inf);
  // none → sem identificação. Respostas antigas sem o campo: decide master_confirmed.
  const LEADER_SOURCE_LABEL = {
    SWARM_ROLE: "anúncio [SWARM:ROLE]",
    TX_MASTER_LINE: "linha [TDOA:TX] \"emitido por Master\"",
    RX_LIDER_LINE: "linha [TDOA:RX] \"Origem: LIDER\"",
    RX_MASTER_LINE: "linha [TDOA:RX] \"de Master\"",
    SYNC_ROUND_LINE: "linha \"Ronda de Sincronização\" da porta do módulo",
    SYNC_TWR_SLAVE_LINE: "linha [SYNC:TWR] de um Slave a nomear o Master",
    SYNC_TWR_MASTER_LINE: "linha \"-> Slave … Sincronizado OK\" da porta do módulo",
    SWARMLOC_ID_LINE: "resposta [SWARMLOC:ID] ROLE:MASTER do módulo",
    TWR_LEGACY_LINE: "linha TWR de formato antigo (heurística)",
  };
  function leaderView(mr) {
    const id = mr ? mr.current_master_id : null;
    let state = mr && mr.master_identification;
    if (!state) state = !id ? "none" : (mr.master_confirmed ? "confirmed" : "candidate");
    if (!id) state = "none";
    const src = mr && mr.master_source ? (LEADER_SOURCE_LABEL[mr.master_source] || mr.master_source) : null;
    const confirmed = state === "confirmed";
    return {
      id, state, confirmed, tag: confirmed ? "rx" : state === "candidate" ? "inf" : null,
      suffix: state === "candidate" ? " (por confirmar)" : "",
      label: state === "none" ? "sem identificação" :
             confirmed ? "0x" + id + " — confirmado" + (src ? " (" + src + ")" : "") :
             "0x" + id + " — candidato, por confirmar" + (src ? " (inferido de " + src + ")" : ""),
    };
  }

  // ---- P3: rótulos do estado do ranging (critérios da aplicação, calculados no backend) ----
  const RANGING_LABEL = {
    VALID_CONSISTENT: { cls: "on", txt: "MEDIÇÕES VÁLIDAS CONSISTENTES" },
    DEGRADED: { cls: "warn", txt: "RANGING DEGRADADO" },
    REJECTED: { cls: "bad", txt: "MEDIÇÕES REJEITADAS" },
    INSUFFICIENT_SAMPLES: { cls: "off", txt: "AMOSTRAS INSUFICIENTES" },
    AWAITING_SYNC: { cls: "warn", txt: "A AGUARDAR SINCRONIZAÇÃO" },
    NOT_RECENT: { cls: "off", txt: "DESCONHECIDO (sem telemetria recente)" },
    NO_SAMPLES: { cls: "off", txt: "DESCONHECIDO (sem amostras na janela)" },
  };
  function rangingLabel(rn, isMaster, online) {
    if (!online) return { cls: "off", txt: "INDISPONÍVEL" };
    if (isMaster) return { cls: "master", txt: "MASTER (emite beacons)" };
    if (!rn) return { cls: "off", txt: "DESCONHECIDO" };
    return RANGING_LABEL[rn.state] || { cls: "off", txt: "DESCONHECIDO (" + rn.state + ")" };
  }

  // ---- F12: rótulo do PDR do firmware ----
  const PDR_REASON = {
    rotation_between_prints: "rotação do Master entre impressões",
    emitter_changed: "emissor diferente da impressão anterior (contadores seq diferentes)",
    seq_not_advanced_value_stale: "seq não avançou — o firmware mantém o valor anterior",
    no_previous_line_in_window: "sem linha anterior na janela — validade não determinável",
  };
  function pdrLabel(check) {
    if (!check) return { state: "unknown", txt: "validade não determinada" };
    if (check.valid === true) return { state: "valid", txt: "comparável (mesmo emissor, sem rotação)" };
    const why = (check.reasons || []).map(r => PDR_REASON[r] || r).join("; ");
    if (check.valid === null) return { state: "unknown", txt: why };
    return { state: "invalid", txt: "inválido: " + why };
  }

  const OFFSET_STATE_LABEL = {
    measured: "offset medido (Slave com sync)",
    tg_eq_tl_no_sync: "TG = TL (sem sync válida — não é offset 0)",
    master_reference: "referência (Master: TG = TL por definição)",
  };
  const ASCII_CHECK_LABEL = {
    abs_offset_gt_10s: "|TG−TL| > 10 s",
    tl_non_monotonic: "TL recua face à linha anterior aceite",
    tl_jump_vs_host: "salto de TL incoerente com o relógio do host",
    tl_mismatch_16b: "TL difere do frame 16B (checksum) mais próximo",
    tg_mismatch_16b: "TG difere do frame 16B (checksum) mais próximo",
  };

  // Faixa de sincronização a partir das amostras 16B REAIS (sem amostragem por polling):
  // 1 célula por segundo: 1 = todas sync_ok, 0 = nenhuma, 0.5 = misto, -1 = sem amostras.
  function syncStrip(m16, sinceT, nowT) {
    const n = Math.max(0, Math.ceil(nowT - sinceT)), cells = new Array(n).fill(null).map(() => [0, 0]);
    for (const s of m16) {
      const i = Math.floor(s.epoch - sinceT);
      if (i >= 0 && i < n) cells[i][s.sync_ok ? 0 : 1]++;
    }
    return cells.map(([ok, ko], i) => ({ t: sinceT + i, v: ok + ko === 0 ? -1 : ko === 0 ? 1 : ok === 0 ? 0 : 0.5, ok, ko }));
  }

  const api = { TDOA_MIN_M, SYSTEMATIC_MIN_LINES, reignAt, groupByReign, reignIntervals, reignStats, syncStrip, median, offsetSummary,
                linkStats, rangingLabel, pdrLabel, currentReignOffset, lastOffsetAsSlave, axisExtent,
                syncSummary, TELEMETRY_LABEL, eventView, RANGING_LABEL, leaderView, LEADER_SOURCE_LABEL, OFFSET_STATE_LABEL, ASCII_CHECK_LABEL, PDR_REASON };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.LiveUwbLogic = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
