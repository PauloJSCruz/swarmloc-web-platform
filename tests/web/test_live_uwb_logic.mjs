// tests/web/test_live_uwb_logic.mjs — lógica pura da página Monitorização UWB.
// Executar: node --test tests/web/
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const L = require("../../python/web/live_uwb_logic.js");

test("F3: tabela e gráfico do offset usam a mesma série; TG=TL excluído do gráfico (F2)", () => {
  const series = [
    { epoch: 10, offset_ms: null, offset_raw_ms: 0, offset_state: "tg_eq_tl_no_sync", reign_master: "0004" },
    { epoch: 11, offset_ms: -120.5, offset_raw_ms: -120.5, offset_state: "measured", reign_master: "0004" },
    { epoch: 12, offset_ms: null, offset_raw_ms: 0, offset_state: "tg_eq_tl_no_sync", reign_master: "0005" },
  ];
  const S = L.offsetSummary(series, 0);
  assert.deepEqual(S.chartPts, [[11, -120.5]]);
  assert.equal(S.lastMeasured.epoch, 11);                 // a tabela mostra o último ponto do gráfico
  assert.equal(S.last.offset_state, "tg_eq_tl_no_sync");  // e o estado atual, sem o converter em 0
  assert.deepEqual(S.counts, { measured: 1, tg_eq_tl_no_sync: 2, master_reference: 0 });
  assert.equal(S.chartPts.at(-1)[1], S.lastMeasured.offset_ms);
});

test("F5: reinados a partir das transições recebidas; sem anúncio prévio → desconhecido", () => {
  const tr = [{ t: 100, assumed: "0003" }, { t: 105, assumed: "0004" }, { t: 107, ceded: "0004", assumed: null }];
  assert.equal(L.reignAt(99, tr), null);
  assert.equal(L.reignAt(103, tr).master, "0003");
  assert.equal(L.reignAt(106, tr).master, "0004");
  const iv = L.reignIntervals(tr, 90, 110);
  assert.deepEqual(iv.map(r => [r.master, r.t0, r.t1, r.source]),
    [[null, 90, 100, "none"], ["0003", 100, 105, "rx"], ["0004", 105, 110, "rx"]]);
  const g = L.groupByReign([[99, 1], [101, 2], [106, 3]], tr, () => "0002");
  assert.deepEqual(g.map(x => [x.master, x.source, x.pts.length]), [["0002", "inf", 1], ["0003", "rx", 1], ["0004", "rx", 1]]);
});

const rx = (src, dst, outcome, extra = {}) => ({ src, dst, outcome, leader: true, ...extra });

test("F8/F9: desfechos por ligação, rejeição sistemática e censura em 0,05 m", () => {
  const lines = [];
  for (let i = 0; i < 6; i++) lines.push([10 + i, rx("0001", "0002", "rejected_window", { tof_raw_ns: -1.2 + i * 0.01 })]);
  lines.push([11, rx("0001", "0006", "valid", { dist_m: 0.40 })]);
  lines.push([12, rx("0001", "0006", "valid", { dist_m: 0.60 })]);
  lines.push([13, rx("0001", "0006", "rejected_window", { tof_raw_ns: 0.094 })]);
  lines.push([14, rx("0001", "0006", "awaiting_calibration")]);
  lines.push([1, rx("0001", "0006", "valid", { dist_m: 9.9 })]);           // fora da janela temporal
  const [a, b] = L.linkStats(lines, 5);
  assert.equal(a.dst + a.src, "00020001");
  assert.equal(a.systematic, true);
  assert.equal(a.rejTofNeg, 6);
  assert.ok(Math.abs(a.rejTofMedian - (-1.175)) < 1e-9);
  assert.equal(a.mu, null);
  assert.equal(b.systematic, false);
  assert.equal(b.n, 2);
  assert.ok(Math.abs(b.mu - 0.5) < 1e-12);
  assert.ok(Math.abs(b.sigma - 0.1) < 1e-12);                             // σ populacional
  assert.equal(b.censored, 1);                                             // μ/σ calculados sobre dados censurados
  assert.deepEqual(b.outcomes, { valid: 2, rejected_window: 1, rejected_sync_age: 0, awaiting_calibration: 1, rejected_other: 0, invalid_backend: 0 });
});

test("F8: rejeição sistemática exige N mínimo", () => {
  const lines = [1, 2, 3, 4].map(t => [t, rx("0005", "0004", "rejected_window", { tof_raw_ns: -0.4 })]);
  assert.equal(L.linkStats(lines, 0)[0].systematic, false);
});

test("P3: rótulos distintos para ausência de amostras, insuficientes, rejeitadas e degradado", () => {
  const lab = s => L.rangingLabel({ state: s }, false, true).txt;
  assert.equal(lab("VALID_CONSISTENT"), "MEDIÇÕES VÁLIDAS CONSISTENTES");
  assert.equal(lab("DEGRADED"), "RANGING DEGRADADO");
  assert.equal(lab("REJECTED"), "MEDIÇÕES REJEITADAS");
  assert.equal(lab("INSUFFICIENT_SAMPLES"), "AMOSTRAS INSUFICIENTES");
  assert.match(lab("NO_SAMPLES"), /DESCONHECIDO/);
  assert.match(lab("NOT_RECENT"), /DESCONHECIDO/);
  assert.equal(lab("AWAITING_SYNC"), "A AGUARDAR SINCRONIZAÇÃO");
  assert.notEqual(lab("NO_SAMPLES"), lab("INSUFFICIENT_SAMPLES"));
  assert.notEqual(lab("INSUFFICIENT_SAMPLES"), lab("REJECTED"));
  assert.match(lab("ESTADO_NOVO"), /DESCONHECIDO/);                     // estado não mapeado → desconhecido
  assert.equal(L.rangingLabel({ state: "VALID_CONSISTENT" }, true, true).cls, "master");
  assert.equal(L.rangingLabel({ state: "VALID_CONSISTENT" }, false, false).txt, "INDISPONÍVEL");
});

const m = (epoch, state, off, master) => ({ epoch, offset_state: state, offset_ms: state === "measured" ? off : null, reign_master: master });

test("P1: mediana atual só com o reinado e a referência do Master atual, N ≥ 5, intervalo e idade", () => {
  const s = [
    m(100, "measured", -500, "0003"), m(101, "measured", -510, "0003"), m(102, "measured", -505, "0003"),
    m(103, "measured", -520, "0003"), m(104, "measured", -515, "0003"),      // reinado anterior (ref. 0x0003)
    m(105.1, "tg_eq_tl_no_sync", null, "0004"),
    m(106.2, "measured", 120, "0004"), m(106.4, "measured", 121, "0004"), m(106.6, "measured", 119, "0004"),
  ];
  const c = L.currentReignOffset(s, "0004", 105.0, 5, 107.0);
  assert.equal(c.n, 3); assert.equal(c.insufficient, true); assert.equal(c.median, null);
  assert.equal(c.nNoSync, 1); assert.equal(c.master, "0004"); assert.equal(c.source, "rx");
  const s2 = s.concat([m(106.8, "measured", 122, "0004"), m(107.0, "measured", 118, "0004")]);
  const c2 = L.currentReignOffset(s2, "0004", 105.0, 5, 107.5);
  assert.equal(c2.n, 5); assert.equal(c2.median, 120);                     // nunca mistura −500…−520 da ref. 0x0003
  assert.equal(c2.t0, 106.2); assert.equal(c2.t1, 107.0); assert.ok(Math.abs(c2.newestAgeS - 0.5) < 1e-9);
  // amostra com reign_master diferente, mesmo depois do anúncio, é excluída
  const c3 = L.currentReignOffset(s2.concat([m(107.2, "measured", 999, "0003")]), "0004", 105.0, 5, 108);
  assert.equal(c3.median, 120);
});

test("Auditoria: recomeço do backend — anúncio anterior à quebra não delimita o reinado atual", () => {
  // reinado de 0x0005 antes do recomeço (100–105) e de novo 0x0005 depois (130–131); quebra em 120
  const s = [];
  for (let i = 0; i < 10; i++) s.push(m(100 + i * 0.5, "measured", -27, "0005"));
  for (let i = 0; i < 6; i++) s.push(m(130 + i * 0.2, "measured", -23, "0005"));
  const bad = L.currentReignOffset(s, "0005", 100, 5, 131.5);              // sem limite: mistura (reproduz o bug)
  assert.equal(bad.n, 16); assert.ok(bad.t1 - bad.t0 > 30);
  const c = L.currentReignOffset(s, "0005", 100, 5, 131.5, 120);
  assert.equal(c.source, "inf"); assert.equal(c.n, 6); assert.equal(c.median, -23);
  assert.ok(c.t0 >= 120 && c.t1 - c.t0 < 5.1);
  // anúncio recebido depois da quebra volta a delimitar normalmente
  const c2 = L.currentReignOffset(s, "0005", 129.9, 5, 131.5, 120);
  assert.equal(c2.source, "rx"); assert.equal(c2.n, 6);
});

test("Auditoria: intervalos de reinado quebram no recomeço; reinado desconhecido não tem estatística", () => {
  const tr = [{ t: 100, assumed: "0003" }, { t: 105, assumed: "0004" }, { t: 140, assumed: "0006" }];
  const iv = L.reignIntervals(tr, 90, 150, [120]);
  assert.deepEqual(iv.map(r => [r.master, r.t0, r.t1]),
    [[null, 90, 100], ["0003", 100, 105], ["0004", 105, 120], [null, 120, 140], ["0006", 140, 150]]);
  const m16 = [m(91, "measured", 10, "0001"), m(95, "measured", 99, "0002"),        // dois reinados diferentes
               m(106, "measured", -5, "0004"), m(106.2, "measured", -6, "0004"),
               m(106.4, "measured", 500, "0003")];                                   // referência antiga
  assert.equal(L.reignStats(iv[0], m16, [], "0005"), null);                          // desconhecido → sem mediana
  const st = L.reignStats(iv[2], m16, [[106, 1.0, "twr_sync", "0004"], [106.1, 9.0, "twr_sync", "0003"], [106.3, 2.0, "alpha", null]], "0005");
  assert.equal(st.nOff, 2); assert.equal(st.offMedian, -5.5);                         // exclui a amostra ref. 0x0003
  assert.equal(st.nDrift, 2); assert.equal(st.driftMedian, 1.5);                      // exclui drift com ref. 0x0003
  assert.deepEqual(L.reignStats(iv[2], m16, [], "0004"), { isMaster: true });
});

test("C-R1a: liderança candidata é apresentada como por confirmar (Inf); só [SWARM:ROLE] confirma (Rec)", () => {
  const none = L.leaderView({ current_master_id: null, master_confirmed: false, master_identification: "none" });
  assert.equal(none.state, "none"); assert.equal(none.tag, null); assert.equal(none.label, "sem identificação");
  const cand = L.leaderView({ current_master_id: "0006", master_confirmed: false, master_identification: "candidate", master_source: "TX_MASTER_LINE" });
  assert.equal(cand.state, "candidate"); assert.equal(cand.confirmed, false); assert.equal(cand.tag, "inf");
  assert.equal(cand.suffix, " (por confirmar)"); assert.match(cand.label, /candidato, por confirmar/); assert.match(cand.label, /emitido por Master/);
  const conf = L.leaderView({ current_master_id: "0001", master_confirmed: true, master_identification: "confirmed", master_source: "SWARM_ROLE" });
  assert.equal(conf.state, "confirmed"); assert.equal(conf.tag, "rx"); assert.equal(conf.suffix, ""); assert.match(conf.label, /SWARM:ROLE/);
  // resposta antiga sem o campo novo: não confirmado → candidato (nunca confirmado por omissão)
  assert.equal(L.leaderView({ current_master_id: "0002", master_confirmed: false }).state, "candidate");
  assert.equal(L.leaderView(null).state, "none");
});

test("P1: sem anúncio de início de reinado usa só a sequência final contínua (Inf)", () => {
  const s = [m(1, "measured", 10, "0002"), m(2, "measured", 50, "0001"), m(3, "measured", 51, "0001")];
  const c = L.currentReignOffset(s, "0001", null, 2, 4);
  assert.equal(c.source, "inf"); assert.equal(c.n, 2); assert.equal(c.median, 50.5);
});

test("P2: módulo que passou a Master mostra o último offset enquanto Slave com a referência antiga", () => {
  const s = [m(10, "measured", 159.982, "0001"), m(11, "master_reference", null, "0002")];
  const ls = L.lastOffsetAsSlave(s, "0002");
  assert.equal(ls.offset_ms, 159.982); assert.equal(ls.reign_master, "0001");
  assert.equal(L.lastOffsetAsSlave([m(11, "master_reference", null, "0002")], "0002"), null);
});

test("P4: eixo rotula os extremos reais e a margem não passa o limite declarado", () => {
  const ax = L.axisExtent([0.0516, 1.2, 5.3376], 0.05);
  assert.equal(ax.dataLo, 0.0516); assert.equal(ax.dataHi, 5.3376);
  assert.ok(ax.lo >= 0.05, "eixo não pode descer abaixo de 0,05 m: " + ax.lo);
  const raw = L.axisExtent([0.0516, 5.3376], null);
  assert.ok(raw.lo < 0);                                                    // reproduz o problema sem limite
  assert.equal(L.axisExtent([null, NaN], 0.05), null);
  // os dados não são alterados: série com valor inválido mantém-se fora (filtro a montante)
  const series = [[1, 0.06], [2, null], [3, 0.5]];
  assert.deepEqual(L.axisExtent(series.map(p => p[1]), 0.05).dataLo, 0.06);
});

test("P5: Master separado; categorias de Slaves sem confirmar estado sem telemetria recente", () => {
  const t = {
    "0001": { state: "SYNC_CONFIRMED" }, "0002": { state: "LAST_SYNCED_NOT_RECENT" },
    "0003": { state: "SYNC_INVALID" }, "0004": { state: "LAST_INVALID_NOT_RECENT" },
    "0005": null, "0006": { state: "SYNC_CONFIRMED" },
  };
  const S = L.syncSummary(t, "0006", ["0001", "0002", "0003", "0004", "0005", "0006"]);
  assert.deepEqual(S.confirmed, ["0001"]);                                  // o Master 0006 não é contado
  assert.equal(S.master.nid, "0006"); assert.equal(S.slaves, 5);
  assert.deepEqual(S.lastSyncedNotRecent, ["0002"]);
  assert.deepEqual(S.invalid, ["0003"]);
  assert.deepEqual(S.noInfo, ["0004", "0005"]);
});

test("P6: evento inferido mostra intervalo; lacuna no reinado de Master não é perda de sync", () => {
  const lost = L.eventView({ node_id: "0004", kind: "sync_lost", t_before: 10.000, t_after: 10.003, interval_s: 0.003, sync_before: true, sync_after: false }, []);
  assert.match(lost.txt, /inferida/); assert.equal(lost.t_before, 10.0); assert.equal(lost.t_after, 10.003);
  assert.equal(lost.intervalTxt, "3.0 ms");
  // frames no mesmo bloco de leitura: Δ = 0 não pode sugerir instante exato
  const same = L.eventView({ node_id: "0005", kind: "sync_recovered", t_before: 49.899, t_after: 49.899, interval_s: 0, sync_before: false, sync_after: true }, []);
  assert.equal(same.belowRes, true); assert.match(same.intervalTxt, /resolução/);
  const gapEv = { node_id: "0005", kind: "telemetry_gap", t_before: 20, t_after: 25.29, interval_s: 5.29, sync_before: true, sync_after: false };
  const g1 = L.eventView(gapEv, [{ t: 20.02, assumed: "0005" }]);
  assert.match(g1.txt, /lacuna/); assert.doesNotMatch(g1.txt, /perda/);
  assert.match(g1.context, /assumiu a liderança/);
  const g2 = L.eventView(gapEv, [{ t: 20.02, assumed: "0003" }]);
  assert.match(g2.context, /não determinada/);
});

test("F12: PDR — válido, inválido nas transições e indeterminado", () => {
  assert.equal(L.pdrLabel({ valid: true, reasons: [] }).state, "valid");
  const inv = L.pdrLabel({ valid: false, reasons: ["rotation_between_prints", "emitter_changed"] });
  assert.equal(inv.state, "invalid");
  assert.match(inv.txt, /rotação do Master/);
  assert.equal(L.pdrLabel({ valid: null, reasons: ["no_previous_line_in_window"] }).state, "unknown");
  assert.equal(L.pdrLabel(null).state, "unknown");
});

test("faixa de sync a partir de frames reais (sem amostras de polling)", () => {
  const m16 = [{ epoch: 100.1, sync_ok: true }, { epoch: 100.5, sync_ok: false }, { epoch: 101.2, sync_ok: true }];
  const s = L.syncStrip(m16, 100, 103);
  assert.deepEqual(s.map(c => c.v), [0.5, 1, -1]);
});
