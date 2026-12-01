/* SPLICER v149/v150 — Impressão de etiquetas na NIIMBOT D110 (rolo contínuo 12 mm)
   - Só tela: não mexe em lançamentos, valores ou banco.
   - Imprime direto por Bluetooth (Web Bluetooth). No iPad/iPhone isso só funciona
     dentro do navegador Bluefy (o Safari não tem Bluetooth para sites).
   - Sem Bluetooth: gera a imagem da etiqueta para compartilhar com o app NIIMBOT.
   Biblioteca: niimbluelib (MIT) carregada do unpkg na primeira impressão. */
(function () {
  'use strict';

  const LIB_URL = 'https://unpkg.com/@mmote/niimbluelib@0.49.1/dist/umd/niimbluelib.min.js';
  const DOTS_PER_MM = 8;          // 203 dpi
  const HEAD_PX = 96;             // largura da cabeça da D110 = 12 mm
  const CFG_KEY = 'splicer_etiqueta_cfg';

  const CFG_VER = 157;
  const DEFAULT_CFG = {
    paper: 'gaps',         // continuous | gaps  (v156: começa em etiqueta cortada 12x30)
    lengthMm: 30,          // 0 = automático (só contínuo)
    density: 3,
    copies: 3,             // v157: cópias da etiqueta da caixa (cabo sai 1 só)
    marginMm: 3,
    printer: 'niimbot',   // v169: niimbot | escpos (POTONO)
    widthDots: 384,       // v169: largura ESC/POS (384=58mm, 576=80mm)
  };

  let cfg = loadCfg();
  let client = null;
  let currentRec = null;

  // ---------- configuração ----------
  function loadCfg() {
    try {
      const c = JSON.parse(localStorage.getItem(CFG_KEY) || '{}');
      if ((c.ver || 0) < 156) { c.paper = DEFAULT_CFG.paper; c.lengthMm = DEFAULT_CFG.lengthMm; }
      if ((c.ver || 0) < 157) { c.copies = DEFAULT_CFG.copies; c.ver = CFG_VER; }
      return Object.assign({}, DEFAULT_CFG, c);
    }
    catch (e) { return Object.assign({}, DEFAULT_CFG); }
  }
  function saveCfg() {
    try { cfg.ver = CFG_VER; localStorage.setItem(CFG_KEY, JSON.stringify(cfg)); } catch (e) { /* sem storage */ }
  }

  // ---------- leitura do nome do dispositivo ----------
  // "OLT07_85P_6S_SBNGFL / OLT07_85P_7S_SBNGFL" -> [{olt:'OLT07', p:'85P', s:6}, ...]
  function parseSplitters(name) {
    return String(name || '')
      .split('/')
      .map((t) => t.trim())
      .filter(Boolean)
      .map((tok) => {
        const m = tok.match(/OLT\s*0*(\d+)[\s_-]+(\d+)\s*P(?:[\s_-]+(\d+)\s*S)?/i);
        if (!m) return { raw: tok };
        return {
          olt: 'OLT' + String(m[1]).padStart(2, '0'),
          p: m[2] + 'P',
          s: m[3] ? parseInt(m[3], 10) : null,
        };
      });
  }
  function ports(s) { return (4 * s - 3) + '-' + (4 * s); }
  function lineFull(sp) {      // "OLT07 85P 6S 21-24" (1x4) / "OLT07 84P" (1x8)
    if (sp.raw) return sp.raw;
    return sp.s ? `${sp.olt} ${sp.p} ${sp.s}S ${ports(sp.s)}` : `${sp.olt} ${sp.p}`;
  }
  function lineShort(sp) {     // "OLT07 85P 6S"
    if (sp.raw) return sp.raw;
    return sp.s ? `${sp.olt} ${sp.p} ${sp.s}S` : `${sp.olt} ${sp.p}`;
  }

  // v150 — cabo e fibras gravados na informação do pin ("CABO ... | FIBRAS ...")
  // v165 — caixa pode ter vários cabos: cada "CABO x" leva o "FIBRAS y" que vem logo depois
  function cablesInfo(rec) {
    const parts = String((rec && rec.info) || '').split('|').map((t) => t.trim());
    const out = [];
    parts.forEach((t) => {
      let m = t.match(/^CABO\s+(.+)$/i);
      if (m) { out.push({ cabo: m[1].trim(), fibras: '' }); return; }
      m = t.match(/^FIBRAS\s+(.+)$/i);
      if (m && out.length && !out[out.length - 1].fibras) out[out.length - 1].fibras = m[1].trim();
    });
    return out;
  }
  function cableInfo(rec) {
    const all = cablesInfo(rec);
    return all[0] || { cabo: '', fibras: '' };
  }
  function shortFibras(f) {          // "OLT07_85P_SBNGFL 6-8; OLT07_86P_SBNGFL 1" -> ["OLT07 85P F6-8", ...]
    const fis = String(f || '').match(/^([\d][\d\s,;-]*)\(/);   // v167: "29-30 (73P 5-6)" -> fibra física no cabo
    if (fis) return ['F' + fis[1].trim().replace(/\s*[;,]\s*/g, ', F')];
    return String(f || '').split(';').map((t) => t.trim()).filter(Boolean).map((t) => {
      const m = t.match(/OLT\s*0*(\d+)(?:_(\d+P))?_SBNGFL\s+([\d-]+)/i);
      if (!m) return t;
      const olt = 'OLT' + String(m[1]).padStart(2, '0');
      return m[2] ? `${olt} ${m[2]} F${m[3]}` : `${olt} F${m[3]}`;
    });
  }

  function twoLines(items) {
    if (items.length <= 2) return items;
    const n1 = Math.floor(items.length / 2);
    return [items.slice(0, n1).join('/'), items.slice(n1).join('/')];
  }

  // Modelos (as opções das fotos de campo)
  function buildText(mode, rec) {
    const sps = parseSplitters(rec.device);
    if (mode === 'fusao') {               // v174/180 — nome da caixa + mapa de fusão (2 linhas por etiqueta)
      const src = String((rec && (rec.info || rec.device_info)) || '');
      const parts = src.split('|').map((x) => x.trim()).filter(Boolean);
      const pairs = [];
      const nome = String((rec && rec.device) || '').trim();
      if (nome) pairs.push(nome);          // 1a etiqueta = nome da caixa
      for (let i = 0; i < parts.length; i += 2) pairs.push(parts.slice(i, i + 2).join('\n'));
      return pairs.join('\n\n');
    }
    if (mode === 'cabo') {               // nome do cabo + fibras usadas na caixa (1 etiqueta por cabo)
      const seen = new Set();   // cabo com o mesmo nome (entra e sai) = 1 etiqueta só
      return cablesInfo(rec).filter((ci) => {
        const k = ci.cabo.toUpperCase().replace(/\s+/g, ' ').replace(/F$/, '').trim();
        if (!ci.cabo || seen.has(k)) return false;
        seen.add(k); return true;
      }).map((ci) => {
        const fs = shortFibras(ci.fibras).map((f, i) => (i ? f.replace(/^OLT\d+\s+/, '') : f));
        return [ci.cabo.replace(/\s+(\d+)$/, ' $1F'), fs.join(' + ').replace(/\//g, '-')].filter(Boolean).join('\n');
      }).join('\n\n');
    }
    if (mode === 'tampa') {                // 1 etiqueta, no máximo 2 linhas (3+ splitters: "A" / "B/C", como na foto)
      if (!sps.length) return String(rec.device || '').replace(/\s*\/\s*/g, '\n');   // splice point / butt splice: nome da caixa
      return twoLines(sps.map(lineFull)).join('\n');
    }
    if (mode === 'completa') {             // etiqueta do cabo + etiqueta da tampa
      const cab = buildText('cabo', rec);
      const tam = buildText('tampa', rec);
      return [cab, tam].filter(Boolean).join('\n\n');
    }
    if (mode === 'splitter') {             // 1 etiqueta por splitter (bandeja)
      return sps.map(lineShort).join('\n\n');
    }
    if (mode === 'splitter_portas') {      // 1 etiqueta por splitter com portas
      return sps.map(lineFull).join('\n\n');
    }
    return (rec.device || '').replace(/\s*\/\s*/g, '\n');   // nome do dispositivo
  }

  // Texto -> lista de etiquetas (linha em branco separa etiquetas)
  function textToLabels(text) {
    const blocks = String(text || '')
      .split(/\n\s*\n/)
      .map((b) => b.split('\n').map((l) => l.trim()).filter(Boolean))
      .filter((l) => l.length);
    if (cfg.paper !== 'gaps') return blocks;
    // v156 — etiqueta cortada: separa o que estava junto com "/" e põe no máximo 2 linhas por etiqueta
    const out = [];
    blocks.forEach((lines) => {
      const items = [];
      lines.forEach((l) => l.split('/').map((x) => x.trim()).filter(Boolean).forEach((x) => items.push(x)));
      for (let i = 0; i < items.length; i += 2) out.push(items.slice(i, i + 2));
    });
    return out;
  }

  // ---------- desenho ----------
  function renderLabel(lines) {
    const n = lines.length;
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    const pad = 4;                                   // px acima/abaixo
    let font = Math.min(64, Math.floor((HEAD_PX - pad * 2) / n * 0.92));
    const fontStr = (px) => `bold ${px}px Arial, Helvetica, sans-serif`;
    ctx.font = fontStr(font);
    let textW = Math.max(...lines.map((l) => ctx.measureText(l).width));

    const margin = Math.round(cfg.marginMm * DOTS_PER_MM);
    let lengthPx;
    if (cfg.paper === 'gaps' || cfg.lengthMm > 0) {
      lengthPx = Math.round((cfg.lengthMm > 0 ? cfg.lengthMm : 40) * DOTS_PER_MM);
      const maxText = lengthPx - margin * 2;
      if (textW > maxText) {                         // encolhe a letra para caber
        font = Math.max(10, Math.floor(font * maxText / textW));
        ctx.font = fontStr(font);
        textW = Math.max(...lines.map((l) => ctx.measureText(l).width));
      }
    } else {
      lengthPx = Math.max(20 * DOTS_PER_MM, Math.ceil(textW) + margin * 2);
    }
    lengthPx = Math.ceil(lengthPx / 8) * 8;

    canvas.width = lengthPx;
    canvas.height = HEAD_PX;
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#000';
    ctx.font = fontStr(font);
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'center';
    const lineH = (HEAD_PX - pad * 2) / n;
    lines.forEach((l, i) => ctx.fillText(l, lengthPx / 2, pad + lineH * (i + 0.5)));
    return canvas;
  }

  // v157 — ordem de impressão: no modelo "Caixa completa" a etiqueta do cabo sai 1 vez
  // e o jogo de etiquetas da caixa sai "cópias" vezes (padrão 3 por OTE).
  function printSequence(labels) {
    const copies = Math.max(1, parseInt(cfg.copies, 10) || 1);
    const mode = (document.getElementById('etq-mode') || {}).value;
    const seq = [];
    let rest = labels;
    if (mode === 'fusao') { return labels.slice(); }   // v180 — Wire 3: um de cada, sem repetir
    if (mode === 'completa' && labels.length > 1) {
      // etiquetas de cabo saem 1x cada; as da caixa saem "copies" vezes
      let nCab = 1;
      try { if (currentRec) nCab = textToLabels(buildText('cabo', currentRec)).length || 1; } catch (e) {}
      nCab = Math.min(nCab, labels.length - 1);
      labels.slice(0, nCab).forEach((l) => seq.push(l));
      rest = labels.slice(nCab);
    }
    for (let k = 0; k < copies; k++) rest.forEach((l) => seq.push(l));
    return seq;
  }

  function renderPreview() {
    const box = document.getElementById('etq-preview');
    if (!box) return;
    box.innerHTML = '';
    const labels = textToLabels(document.getElementById('etq-text').value);
    labels.forEach((lines) => {
      const c = renderLabel(lines);
      c.style.cssText = 'display:block;max-width:100%;height:auto;margin:0 auto 8px;border:1px dashed #888;background:#fff;image-rendering:pixelated;';
      box.appendChild(c);
    });
    const copies = Math.max(1, parseInt(cfg.copies, 10) || 1);
    const mode = document.getElementById('etq-mode').value;
    const total = printSequence(labels).length;
    document.getElementById('etq-count').textContent = !labels.length ? 'Nenhuma etiqueta' :
      (mode === 'completa' && labels.length > 1
        ? (() => { let nc = 1; try { nc = Math.min(textToLabels(buildText('cabo', currentRec || {})).length || 1, labels.length - 1); } catch (e) {} return (nc > 1 ? nc + ' cabos 1× cada' : 'cabo 1×') + ` + caixa ${copies}× = ${total} etiqueta(s)`; })()
        : `${labels.length} etiqueta(s) × ${copies} = ${total}`);
  }

  // ---------- impressora ----------
  function hasBluetooth() { return !!(navigator.bluetooth && navigator.bluetooth.requestDevice); }

  function loadLib() {
    if (window.niimbluelib) return Promise.resolve(window.niimbluelib);
    return new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = LIB_URL;
      s.onload = () => (window.niimbluelib ? resolve(window.niimbluelib) : reject(new Error('Biblioteca não carregou')));
      s.onerror = () => reject(new Error('Sem internet para carregar a biblioteca da impressora'));
      document.head.appendChild(s);
    });
  }

  function setStatus(msg, kind) {
    const el = document.getElementById('etq-status');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'small mt-2 ' + (kind === 'err' ? 'text-danger' : kind === 'ok' ? 'text-success' : 'text-info');
  }

  async function connect(all) {
    const lib = await loadLib();
    if (client && client.isConnected && client.isConnected()) return client;
    client = new lib.NiimbotBluetoothClient();
    client.on('disconnect', () => { updateConnLabel(); });
    if (all) {
      // v155 — mostra todos os aparelhos Bluetooth (caso o filtro não ache a impressora)
      const dev = await navigator.bluetooth.requestDevice({
        acceptAllDevices: true,
        optionalServices: ['e7810a71-73ae-499d-8c15-faa9aef0c3f2'],
      });
      await client.connect({ authorizedDevice: dev });
    } else {
      await client.connect();
    }
    updateConnLabel();
    return client;
  }

  function updateConnLabel() {
    const el = document.getElementById('etq-conn');
    if (!el) return;
    const ok = client && client.isConnected && client.isConnected();
    let name = '';
    try { const m = ok && client.getModelMetadata(); name = m ? m.model : ''; } catch (e) { /* */ }
    el.textContent = ok ? `Conectada ${name}` : 'Desconectada';
    el.className = 'badge ' + (ok ? 'bg-success' : 'bg-secondary');
  }

  async function printAll() {
    if (cfg.printer === 'escpos') return printEscpos();
    if (cfg.printer === 'polono') return printPolono();
    const labels = textToLabels(document.getElementById('etq-text').value);
    if (!labels.length) { setStatus('Escreva o texto da etiqueta.', 'err'); return; }
    if (!hasBluetooth()) { noBluetoothHelp(); return; }

    const btn = document.getElementById('etq-print');
    btn.disabled = true;
    try {
      setStatus('Conectando na impressora...');
      const c = await connect();
      const lib = window.niimbluelib;
      const taskName = c.getPrintTaskType() || 'D110';
      const seq = printSequence(labels);
      const labelType = cfg.paper === 'gaps' ? lib.LabelType.WithGaps : lib.LabelType.Continuous;
      let meta = null;
      try { meta = c.getModelMetadata(); } catch (e) { /* */ }
      const dir = (meta && meta.printDirection) || 'left';

      const task = c.protocol.newPrintTask(taskName, {
        totalPages: seq.length,
        labelType,
        density: parseInt(cfg.density, 10) || 3,
        statusPollIntervalMs: 100,
        statusTimeoutMs: 8000,
      });
      try {
        await task.printInit();
        for (let i = 0; i < seq.length; i++) {
          setStatus(`Imprimindo ${i + 1}/${seq.length}...`);
          const encoded = lib.ImageEncoder.encodeCanvas(renderLabel(seq[i]), 0, dir);
          await task.printPage(encoded, 1);
          await task.waitForPageFinished();
        }
        await task.waitForFinished();
      } finally {
        try { await task.printEnd(); } catch (e) { /* */ }
      }
      setStatus('Pronto! Etiqueta(s) impressa(s).', 'ok');
    } catch (e) {
      console.error('[etiqueta]', e);
      setStatus('Erro: ' + (e && e.message ? e.message : e), 'err');
    } finally {
      btn.disabled = false;
      updateConnLabel();
    }
  }

  // v170 — impressão POLONO P31S (TSPL)
  function polonoOpt() {
    const dmap = { 1: 6, 2: 10, 3: 15 };
    return { gaps: cfg.paper === 'gaps', lengthMm: cfg.lengthMm || 40, gapMm: 2, density: dmap[parseInt(cfg.density, 10)] || 10, headDots: 96 };
  }
  async function printPolono() {
    const labels = textToLabels(document.getElementById('etq-text').value);
    if (!labels.length) { setStatus('Escreva o texto da etiqueta.', 'err'); return; }
    if (!hasBluetooth()) { noBluetoothHelp(); return; }
    if (!window.Polono) { setStatus('Módulo POLONO não carregou.', 'err'); return; }
    const btn = document.getElementById('etq-print'); btn.disabled = true;
    try {
      setStatus('Conectando na impressora...');
      await window.Polono.connect(true);
      const seq = printSequence(labels);
      for (let i = 0; i < seq.length; i++) {
        setStatus(`Imprimindo ${i + 1}/${seq.length}...`);
        await window.Polono.printCanvas(renderLabel(seq[i]), polonoOpt());
      }
      setStatus('Pronto! Etiqueta(s) impressa(s).', 'ok');
    } catch (e) { console.error('[polono]', e); setStatus('Erro: ' + (e && e.message ? e.message : e), 'err'); }
    finally { btn.disabled = false; }
  }
  async function testPolono() {
    if (!hasBluetooth()) { noBluetoothHelp(); return; }
    if (!window.Polono) { setStatus('Módulo POLONO não carregou.', 'err'); return; }
    try {
      setStatus('Conectando e sondando a impressora...');
      await window.Polono.connect(true);
      if (window.Polono.probe) await window.Polono.probe();     // v180 — descobre protocolo da X1
      await window.Polono.printTest(polonoOpt());
      setStatus('Teste enviado. Saiu etiqueta? (se não, me avise)', 'ok');
    } catch (e) { setStatus('Erro: ' + (e && e.message ? e.message : e), 'err'); }
  }

  // v169 — impressão ESC/POS (POTONO e afins)
  async function printEscpos() {
    const labels = textToLabels(document.getElementById('etq-text').value);
    if (!labels.length) { setStatus('Escreva o texto da etiqueta.', 'err'); return; }
    if (!hasBluetooth()) { noBluetoothHelp(); return; }
    if (!window.Escpos) { setStatus('Módulo ESC/POS não carregou.', 'err'); return; }
    const btn = document.getElementById('etq-print'); btn.disabled = true;
    try {
      setStatus('Conectando na impressora...');
      await window.Escpos.connect(true);          // mostra todos (POTONO não filtra bem)
      const seq = printSequence(labels);
      for (let i = 0; i < seq.length; i++) {
        setStatus(`Imprimindo ${i + 1}/${seq.length}...`);
        await window.Escpos.printCanvas(renderLabel(seq[i]), parseInt(cfg.widthDots, 10) || 384);
      }
      setStatus('Pronto! Etiqueta(s) impressa(s).', 'ok');
    } catch (e) {
      console.error('[escpos]', e);
      setStatus('Erro: ' + (e && e.message ? e.message : e), 'err');
    } finally { btn.disabled = false; }
  }

  async function testEscpos() {
    if (!hasBluetooth()) { noBluetoothHelp(); return; }
    if (!window.Escpos) { setStatus('Módulo ESC/POS não carregou.', 'err'); return; }
    try {
      setStatus('Conectando e testando...');
      await window.Escpos.connect(true);
      await window.Escpos.printTest(parseInt(cfg.widthDots, 10) || 384);
      setStatus('Teste enviado. Saiu "SPLICER OK"?', 'ok');
    } catch (e) { setStatus('Erro: ' + (e && e.message ? e.message : e), 'err'); }
  }

  function noBluetoothHelp() {
    setStatus('Este navegador não tem Bluetooth. No iPad abra o SPLICER no app Bluefy para imprimir direto — ou use "Compartilhar imagem" e imprima pelo app NIIMBOT.', 'err');
  }

  // Plano B: imagem PNG para o app NIIMBOT (ou salvar)
  async function shareImage() {
    const labels = textToLabels(document.getElementById('etq-text').value);
    if (!labels.length) { setStatus('Escreva o texto da etiqueta.', 'err'); return; }
    const files = [];
    for (let i = 0; i < labels.length; i++) {
      const canvas = renderLabel(labels[i]);
      const blob = await new Promise((r) => canvas.toBlob(r, 'image/png'));
      const nome = labels[i][0].replace(/[^A-Za-z0-9_-]+/g, '_').slice(0, 40) || 'etiqueta';
      files.push(new File([blob], `${nome}.png`, { type: 'image/png' }));
    }
    try {
      if (navigator.canShare && navigator.canShare({ files })) {
        await navigator.share({ files, title: 'Etiqueta' });
        return;
      }
    } catch (e) { if (e && e.name === 'AbortError') return; }
    files.forEach((f) => {                 // sem compartilhar: baixa os arquivos
      const a = document.createElement('a');
      a.href = URL.createObjectURL(f);
      a.download = f.name;
      document.body.appendChild(a); a.click(); a.remove();
    });
  }

  // ---------- tela ----------
  function syncCfgInputs() {
    document.getElementById('etq-paper').value = cfg.paper;
    document.getElementById('etq-length').value = String(cfg.lengthMm);
    document.getElementById('etq-density').value = String(cfg.density);
    document.getElementById('etq-copies').value = String(cfg.copies);
    var pr = document.getElementById('etq-printer'); if (pr) pr.value = cfg.printer;
    var wd = document.getElementById('etq-width'); if (wd) wd.value = String(cfg.widthDots);
    applyPrinter();
  }

  function applyPrinter() {
    var isE = cfg.printer === 'escpos';
    var box = document.getElementById('etq-width-box'); if (box) box.style.display = isE ? '' : 'none';
    var t = document.getElementById('etq-test'); if (t) t.style.display = (isE || cfg.printer === 'polono') ? '' : 'none';
  }

  function applyMode() {
    const mode = document.getElementById('etq-mode').value;
    document.getElementById('etq-text').value = buildText(mode, currentRec || {});
    renderPreview();
  }

  window.openLabelPrint = function (rec) {
    currentRec = rec || null;
    if (!currentRec) {
      // aberto pela janela do dispositivo: usa o que está nos campos (mesmo sem salvar)
      const id = document.getElementById('device-record-id').value;
      const all = window._mapRecords || window.allRecords || [];
      currentRec = Object.assign({}, all.find((r) => String(r.id) === String(id)) || {});
      const nameField = document.getElementById('device-name');
      if (nameField && nameField.value) currentRec.device = nameField.value;
      const inf = document.getElementById('device-info');
      if (inf && inf.value) currentRec.info = inf.value;
    }
    document.getElementById('etq-device').textContent = currentRec.device || '';
    syncCfgInputs();
    const sps = parseSplitters(currentRec.device);
    const has1x4 = sps.some((s) => s.s);
    const hasCabo = !!cableInfo(currentRec).cabo;
    const _info = String(currentRec.info || currentRec.device_info || '');
    const isFusao = _info.includes('|') && /\bto\b/i.test(_info);   // v174 — mapa de fusão
    document.getElementById('etq-mode').value = isFusao ? 'fusao' : (hasCabo ? 'completa' : (has1x4 ? 'tampa' : 'splitter'));
    applyMode();
    setStatus(hasBluetooth() ? '' : 'Sem Bluetooth neste navegador (no iPad use o Bluefy) — dá para usar "Compartilhar imagem".', hasBluetooth() ? '' : 'err');
    updateConnLabel();

    const dev = bootstrap.Modal.getInstance(document.getElementById('deviceModal'));
    if (dev) dev.hide();
    bootstrap.Modal.getOrCreateInstance(document.getElementById('labelModal')).show();
  };

  // v154 — botão "Etiqueta" direto no balão do pin
  window.printLabelFromMap = function (id) {
    const all = window._mapRecords || [];
    const rec = all.find((r) => String(r.id) === String(id));
    try { if (window.leafletMap) window.leafletMap.closePopup(); } catch (e) { /* */ }
    window.openLabelPrint(rec || null);
  };

  document.addEventListener('DOMContentLoaded', () => {
    const $ = (id) => document.getElementById(id);
    if (!$('labelModal')) return;
    $('etq-mode').addEventListener('change', applyMode);
    $('etq-text').addEventListener('input', renderPreview);
    $('etq-paper').addEventListener('change', (e) => { cfg.paper = e.target.value; if (cfg.paper === 'gaps' && !cfg.lengthMm) { cfg.lengthMm = 40; $('etq-length').value = '40'; } saveCfg(); renderPreview(); });
    $('etq-length').addEventListener('change', (e) => { cfg.lengthMm = parseInt(e.target.value, 10) || 0; saveCfg(); renderPreview(); });
    $('etq-density').addEventListener('change', (e) => { cfg.density = parseInt(e.target.value, 10) || 3; saveCfg(); });
    $('etq-copies').addEventListener('change', (e) => { cfg.copies = Math.max(1, parseInt(e.target.value, 10) || 1); saveCfg(); renderPreview(); });
    $('etq-print').addEventListener('click', printAll);
    if ($('etq-printer')) $('etq-printer').addEventListener('change', (e) => { cfg.printer = e.target.value; saveCfg(); applyPrinter(); });
    if ($('etq-width')) $('etq-width').addEventListener('change', (e) => { cfg.widthDots = parseInt(e.target.value, 10) || 384; saveCfg(); });
    if ($('etq-test')) $('etq-test').addEventListener('click', () => (cfg.printer === 'polono' ? testPolono() : testEscpos()));
    $('etq-share').addEventListener('click', shareImage);
    $('etq-connect').addEventListener('click', async () => {
      if (!hasBluetooth()) { noBluetoothHelp(); return; }
      try { setStatus('Procurando impressora...'); await connect(false); setStatus('Impressora conectada.', 'ok'); }
      catch (e) { setStatus('Erro: ' + (e && e.message ? e.message : e), 'err'); }
    });
    const all = $('etq-connect-all');
    if (all) all.addEventListener('click', async () => {
      if (!hasBluetooth()) { noBluetoothHelp(); return; }
      try { setStatus('Procurando todos os aparelhos...'); await connect(true); setStatus('Impressora conectada.', 'ok'); }
      catch (e) { setStatus('Erro: ' + (e && e.message ? e.message : e), 'err'); }
    });
  });
})();
