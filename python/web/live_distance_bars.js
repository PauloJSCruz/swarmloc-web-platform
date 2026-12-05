/* =============================================================================
 * SwarmLoc — Gráfico Live: Coerência dos Links RF (distância 1D)
 * -----------------------------------------------------------------------------
 * Objetivo: um painel live orientado a ESTUDO que mostra, por cada par de nós,
 * a SÉRIE REAL da distância 1D dos últimos segundos, a sua média (μ), a banda de
 * dispersão (±σ) e o nº de amostras (N). Assim o utilizador avalia de imediato
 * a ESTABILIDADE e a FIABILIDADE de cada link — não apenas um valor instantâneo.
 *
 * Princípios:
 *  - Fidelidade 1:1 UART: desenha exclusivamente as amostras reais recebidas
 *    (LiveState.channelBuffers); não inventa, interpola nem suaviza valores.
 *  - Invariante à rotação de Master: cada painel é indexado ao PAR não-ordenado
 *    (Nó A ↔ Nó B); juntar ambas as direções é físico (mesmo vão) e densifica N.
 *  - Catálogo estrito {0001..0006}: no máximo 15 links reais, sem nós fantasma.
 *  - Estatística honesta: μ, σ (desvio-padrão amostral), N e span (máx−mín)
 *    calculados sobre a janela temporal visível; a cor do σ sinaliza coerência.
 *
 * Canvas único (grelha de small-multiples desenhada por código).
 * API: window.LiveDistanceBars.init(canvasId, countId, subId) / .update() / .clear()
 * ========================================================================== */
(function () {
    'use strict';

    const VALID_NODES = new Set(['0001', '0002', '0003', '0004', '0005', '0006']);

    const WINDOW_MS = 10000;   // janela temporal de estudo (10 s)
    const MAX_SAMPLES = 2000;  // teto de amostras por link para estatística/desenho
    const STALE_MS = 4000;     // sem RF há mais do que isto → painel esbatido
    const DROP_MS = 30000;     // sem RF há mais do que isto → link extinto (não desenha)

    const CANONICAL_PAIRS = [
        '0001-0002', '0001-0003', '0001-0004', '0001-0005', '0001-0006',
        '0002-0003', '0002-0004', '0002-0005', '0002-0006',
        '0003-0004', '0003-0005', '0003-0006',
        '0004-0005', '0004-0006',
        '0005-0006'
    ];
    const PAIR_COLOR = {};
    CANONICAL_PAIRS.forEach(function (pk, i) {
        const hue = Math.round((i / CANONICAL_PAIRS.length) * 360);
        PAIR_COLOR[pk] = {
            solid: 'hsl(' + hue + ', 80%, 64%)',
            soft: 'hsla(' + hue + ', 80%, 60%, 0.16)',
            band: 'hsla(' + hue + ', 80%, 60%, 0.14)'
        };
    });

    const State = {
        canvas: null,
        ctx: null,
        countEl: null,
        subEl: null,
        lastData: []
    };

    function pairKey(a, b) { return (a < b) ? (a + '-' + b) : (b + '-' + a); }
    function colorFor(pk) { return PAIR_COLOR[pk] || { solid: '#38bdf8', soft: 'rgba(56,189,248,0.16)', band: 'rgba(56,189,248,0.14)' }; }

    /** Cor do σ: verde (coerente) → âmbar → vermelho (instável). σ em metros. */
    function sigmaColor(sigmaM, stale) {
        if (stale) return '#64748b';
        const mm = sigmaM * 1000;
        if (mm < 30) return '#34d399';
        if (mm < 150) return '#fbbf24';
        return '#f87171';
    }

    /**
     * Agrega, por par válido, as amostras (dist, t) das duas direções dentro da
     * janela temporal, e calcula estatística real (μ, σ, mín, máx, N, taxa, idade).
     */
    function collectLinks() {
        const LS = window.LiveState;
        if (!LS || !LS.channelBuffers || typeof LS.channelBuffers.forEach !== 'function') return [];
        const nowMs = Date.now();
        const cutoff = nowMs - WINDOW_MS;
        const byPair = {};

        LS.channelBuffers.forEach(function (arr) {
            if (!arr || arr.length === 0) return;
            // Identifica o par pela última amostra (src/dst são estáveis no canal)
            const tail = arr[arr.length - 1];
            const src = String(tail.src || '').toUpperCase().replace(/^0X/, '').padStart(4, '0');
            const dst = String(tail.dst || '').toUpperCase().replace(/^0X/, '').padStart(4, '0');
            if (!VALID_NODES.has(src) || !VALID_NODES.has(dst) || src === dst) return;
            const pk = pairKey(src, dst);
            if (!byPair[pk]) byPair[pk] = { pk: pk, samples: [], lastEpoch: 0, lastRate: null, proto: tail.protocol || tail.lastProto || '—' };
            const bucket = byPair[pk];

            // Varre do fim para o início dentro da janela (até MAX_SAMPLES)
            for (let i = arr.length - 1; i >= 0; i--) {
                const p = arr[i];
                const t = (p.epoch != null) ? Number(p.epoch) : nowMs;
                if (t < cutoff) break;
                const d = (p.dist_m != null) ? Number(p.dist_m) : NaN;
                if (!isFinite(d) || d < 0) continue;
                bucket.samples.push({ t: t, d: d });
                if (t > bucket.lastEpoch) {
                    bucket.lastEpoch = t;
                    if (p.rate_hz != null && isFinite(p.rate_hz)) bucket.lastRate = Number(p.rate_hz);
                    bucket.proto = p.protocol || p.lastProto || bucket.proto;
                }
                if (bucket.samples.length >= MAX_SAMPLES) break;
            }
        });

        const list = [];
        Object.keys(byPair).forEach(function (pk) {
            const b = byPair[pk];
            if (b.samples.length === 0) return;
            b.samples.sort(function (x, y) { return x.t - y.t; });

            let sum = 0, min = Infinity, max = -Infinity;
            for (let i = 0; i < b.samples.length; i++) {
                const v = b.samples[i].d;
                sum += v; if (v < min) min = v; if (v > max) max = v;
            }
            const n = b.samples.length;
            const mean = sum / n;
            let varSum = 0;
            for (let i = 0; i < n; i++) { const dv = b.samples[i].d - mean; varSum += dv * dv; }
            const sigma = n > 1 ? Math.sqrt(varSum / (n - 1)) : 0;

            const ageMs = Math.max(0, nowMs - b.lastEpoch);
            if (ageMs > DROP_MS) return;

            list.push({
                pk: pk,
                a: pk.split('-')[0],
                b: pk.split('-')[1],
                samples: b.samples,
                n: n,
                mean: mean,
                sigma: sigma,
                min: min,
                max: max,
                last: b.samples[b.samples.length - 1].d,
                rate: b.lastRate,
                proto: b.proto,
                ageMs: ageMs,
                stale: ageMs >= STALE_MS
            });
        });

        list.sort(function (x, y) { return CANONICAL_PAIRS.indexOf(x.pk) - CANONICAL_PAIRS.indexOf(y.pk); });
        return list;
    }

    function fmtRate(hz) {
        if (hz == null || !isFinite(hz) || hz <= 0) return null;
        return (hz >= 100 ? Math.round(hz) : hz.toFixed(1)) + ' Hz';
    }

    function roundRect(ctx, x, y, w, h, r) {
        if (w < 2 * r) r = w / 2; if (h < 2 * r) r = h / 2; r = Math.max(0, r);
        ctx.beginPath();
        ctx.moveTo(x + r, y);
        ctx.arcTo(x + w, y, x + w, y + h, r);
        ctx.arcTo(x + w, y + h, x, y + h, r);
        ctx.arcTo(x, y + h, x, y, r);
        ctx.arcTo(x, y, x + w, y, r);
        ctx.closePath();
    }

    function draw(list) {
        const ctx = State.ctx, canvas = State.canvas;
        if (!ctx || !canvas) return;

        const dpr = window.devicePixelRatio || 1;
        const cssW = canvas.clientWidth || 600;

        // Layout responsivo de colunas
        const cols = cssW > 1000 ? 3 : (cssW > 600 ? 2 : 1);
        const gap = 10;
        const cellW = (cssW - gap * (cols - 1)) / cols;
        const cellH = 128;
        const rows = Math.max(1, Math.ceil(Math.max(list.length, 1) / cols));
        const cssH = rows * cellH + (rows - 1) * gap;

        if (canvas.style.height !== cssH + 'px') canvas.style.height = cssH + 'px';
        if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
            canvas.width = Math.round(cssW * dpr);
            canvas.height = Math.round(cssH * dpr);
        }
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, cssW, cssH);

        if (State.countEl) State.countEl.textContent = list.length + ' / 15 links';
        if (State.subEl) {
            const active = list.filter(function (p) { return !p.stale; }).length;
            const totalN = list.reduce(function (s, p) { return s + p.n; }, 0);
            State.subEl.textContent = list.length === 0
                ? 'A aguardar telemetria UART…'
                : ('Janela ' + (WINDOW_MS / 1000) + ' s · ' + active + ' link(s) com RF ativo · ' + totalN.toLocaleString('pt-PT') + ' amostras no estudo');
        }

        if (list.length === 0) {
            ctx.fillStyle = '#64748b';
            ctx.font = '12px ui-sans-serif, system-ui, sans-serif';
            ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
            ctx.fillText('Sem medições de distância recebidas ainda — liga os módulos e inicia a telemetria.', cssW / 2, cssH / 2);
            return;
        }

        list.forEach(function (p, idx) {
            const cx = (idx % cols) * (cellW + gap);
            const cy = Math.floor(idx / cols) * (cellH + gap);
            drawCell(ctx, cx, cy, cellW, cellH, p);
        });
    }

    function drawCell(ctx, x, y, w, h, p) {
        const col = colorFor(p.pk);
        const stale = p.stale;
        const pad = 10;

        // Moldura do painel
        ctx.fillStyle = 'rgba(148,163,184,0.04)';
        roundRect(ctx, x, y, w, h, 8); ctx.fill();
        ctx.strokeStyle = stale ? 'rgba(100,116,139,0.18)' : 'rgba(148,163,184,0.16)';
        ctx.lineWidth = 1;
        roundRect(ctx, x + 0.5, y + 0.5, w - 1, h - 1, 8); ctx.stroke();

        const aN = parseInt(p.a, 10), bN = parseInt(p.b, 10);

        // Linha 1: ponto do par + título + taxa/idade (à direita)
        ctx.beginPath();
        ctx.arc(x + pad + 4, y + pad + 5, 4, 0, Math.PI * 2);
        ctx.fillStyle = stale ? '#475569' : col.solid; ctx.fill();

        ctx.textAlign = 'left'; ctx.textBaseline = 'alphabetic';
        ctx.font = '700 12px ui-sans-serif, system-ui, sans-serif';
        ctx.fillStyle = stale ? '#64748b' : '#e2e8f0';
        ctx.fillText('Nó ' + aN + ' ↔ Nó ' + bN, x + pad + 14, y + pad + 10);

        ctx.textAlign = 'right';
        ctx.font = '9px ui-monospace, monospace';
        ctx.fillStyle = stale ? '#475569' : '#94a3b8';
        let tag = p.proto;
        const r = fmtRate(p.rate);
        if (stale) tag = (p.ageMs / 1000).toFixed(1) + ' s sem RF';
        else if (r) tag = p.proto + ' · ' + r;
        ctx.fillText(tag, x + w - pad, y + pad + 10);

        // Linha 2: valor atual grande + estatística (μ, σ, N, span)
        ctx.textAlign = 'left';
        ctx.font = '700 20px ui-monospace, monospace';
        ctx.fillStyle = stale ? '#64748b' : '#f8fafc';
        ctx.fillText(p.last.toFixed(3) + ' m', x + pad, y + pad + 34);

        // Chips estatísticos (μ, σ com cor de coerência, N, Δ span)
        const statsY = y + pad + 50;
        ctx.font = '10px ui-monospace, monospace';
        ctx.textBaseline = 'alphabetic';
        let sx = x + pad;
        function chip(label, value, valColor) {
            ctx.textAlign = 'left';
            ctx.fillStyle = '#64748b';
            ctx.fillText(label, sx, statsY);
            const lw = ctx.measureText(label).width;
            ctx.fillStyle = valColor;
            ctx.font = '700 10px ui-monospace, monospace';
            ctx.fillText(value, sx + lw + 3, statsY);
            const vw = ctx.measureText(value).width;
            ctx.font = '10px ui-monospace, monospace';
            sx += lw + 3 + vw + 12;
        }
        chip('μ ', p.mean.toFixed(3), stale ? '#64748b' : '#cbd5e1');
        chip('σ ', (p.sigma * 1000).toFixed(0) + 'mm', sigmaColor(p.sigma, stale));
        chip('n ', String(p.n), stale ? '#64748b' : '#cbd5e1');
        chip('Δ ', ((p.max - p.min) * 1000).toFixed(0) + 'mm', stale ? '#64748b' : '#94a3b8');

        // Sparkline da série real com banda ±σ e linha da média
        const sparkX = x + pad;
        const sparkY = y + pad + 58;
        const sparkW = w - pad * 2;
        const sparkH = h - (pad + 58) - pad + 4;
        drawSparkline(ctx, sparkX, sparkY, sparkW, sparkH, p, col, stale);
    }

    function drawSparkline(ctx, x, y, w, h, p, col, stale) {
        const samples = p.samples;
        const nowMs = Date.now();
        // Escala Y centrada na média, mínimo visual de ±25 mm para que um link
        // estável apareça como linha reta (coerente) em vez de ruído amplificado.
        let yMin = p.min, yMax = p.max;
        const minSpan = 0.05; // 50 mm total
        if ((yMax - yMin) < minSpan) {
            const c = p.mean;
            yMin = c - minSpan / 2; yMax = c + minSpan / 2;
        } else {
            const padY = (yMax - yMin) * 0.12;
            yMin -= padY; yMax += padY;
        }
        const yRange = (yMax - yMin) || 1;

        // Escala X por tempo real na janela (amostras mais densas à direita = recentes)
        const t1 = nowMs;
        const t0 = nowMs - WINDOW_MS;
        const tRange = (t1 - t0) || 1;
        const sx = function (t) { return x + ((t - t0) / tRange) * w; };
        const sy = function (d) { return y + h - ((d - yMin) / yRange) * h; };

        // Fundo do sparkline
        ctx.fillStyle = 'rgba(2,6,23,0.35)';
        roundRect(ctx, x, y, w, h, 4); ctx.fill();

        // Banda ±σ em torno da média
        const bandTop = sy(Math.min(yMax, p.mean + p.sigma));
        const bandBot = sy(Math.max(yMin, p.mean - p.sigma));
        ctx.fillStyle = stale ? 'rgba(100,116,139,0.12)' : col.band;
        ctx.fillRect(x, bandTop, w, Math.max(1, bandBot - bandTop));

        // Linha da média (tracejada)
        const my = sy(p.mean);
        ctx.strokeStyle = stale ? 'rgba(100,116,139,0.5)' : 'rgba(226,232,240,0.55)';
        ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(x, my); ctx.lineTo(x + w, my); ctx.stroke();
        ctx.setLineDash([]);

        // Envelope min/máx por coluna de pixel (preserva ruído/espigas com fidelidade)
        const buckets = new Array(Math.max(1, Math.round(w))).fill(null);
        for (let i = 0; i < samples.length; i++) {
            const s = samples[i];
            let bi = Math.round(sx(s.t) - x);
            if (bi < 0) bi = 0; if (bi >= buckets.length) bi = buckets.length - 1;
            const b = buckets[bi];
            if (!b) buckets[bi] = { min: s.d, max: s.d, last: s.d, tLast: s.t };
            else { if (s.d < b.min) b.min = s.d; if (s.d > b.max) b.max = s.d; b.last = s.d; b.tLast = s.t; }
        }
        // Intervalo temporal acima do qual NÃO se liga a linha (par não medido nesse
        // troço, tipicamente entre turnos de master) — evita rampas artificiais.
        const GAP_BREAK_MS = 1500;

        // Envelope (faixa fina do intervalo real por coluna)
        ctx.strokeStyle = stale ? 'rgba(100,116,139,0.45)' : col.solid;
        ctx.globalAlpha = stale ? 0.5 : 0.35;
        ctx.lineWidth = 1;
        ctx.beginPath();
        for (let bi = 0; bi < buckets.length; bi++) {
            const b = buckets[bi];
            if (!b) continue;
            const px = x + bi + 0.5;
            ctx.moveTo(px, sy(b.min));
            ctx.lineTo(px, sy(b.max));
        }
        ctx.stroke();
        ctx.globalAlpha = 1;

        // Linha principal ligando o último valor de cada coluna preenchida,
        // quebrando em intervalos temporais grandes (troços reais separados).
        ctx.strokeStyle = stale ? '#64748b' : col.solid;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        let started = false, prevT = null;
        for (let bi = 0; bi < buckets.length; bi++) {
            const b = buckets[bi];
            if (!b) continue;
            const px = x + bi + 0.5;
            const py = sy(b.last);
            if (!started || (prevT != null && (b.tLast - prevT) > GAP_BREAK_MS)) {
                ctx.moveTo(px, py); started = true;
            } else {
                ctx.lineTo(px, py);
            }
            prevT = b.tLast;
        }
        ctx.stroke();

        // Marcador do ponto mais recente
        if (!stale && samples.length > 0) {
            const lastS = samples[samples.length - 1];
            ctx.fillStyle = col.solid;
            ctx.beginPath();
            ctx.arc(Math.min(x + w - 2, sx(lastS.t)), sy(lastS.d), 2.6, 0, Math.PI * 2);
            ctx.fill();
        }

        // Moldura do sparkline
        ctx.strokeStyle = 'rgba(148,163,184,0.14)';
        ctx.lineWidth = 1;
        roundRect(ctx, x + 0.5, y + 0.5, w - 1, h - 1, 4); ctx.stroke();
    }

    const Api = {
        init: function (canvasId, countElId, subElId) {
            try {
                State.canvas = document.getElementById(canvasId || 'live-distance-bars-canvas');
                if (!State.canvas) return false;
                State.ctx = State.canvas.getContext('2d');
                State.countEl = countElId ? document.getElementById(countElId) : document.getElementById('live-dist-bars-count');
                State.subEl = subElId ? document.getElementById(subElId) : document.getElementById('live-dist-bars-sub');
                window.addEventListener('resize', function () { if (State.lastData) draw(State.lastData); });
                draw([]);
                return true;
            } catch (e) { console.warn('[LiveDistanceBars] init falhou:', e); return false; }
        },
        update: function () {
            try {
                if (!State.ctx) return;
                const list = collectLinks();
                State.lastData = list;
                draw(list);
            } catch (e) { console.warn('[LiveDistanceBars] update falhou:', e); }
        },
        clear: function () { State.lastData = []; draw([]); }
    };

    window.LiveDistanceBars = Api;
})();
