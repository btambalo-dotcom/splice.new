/* SPLICER v175 — POLONO P31S / ORGBRO X1 e similares (TSPL) por Bluetooth.
   Só tela; não mexe em banco. Web Bluetooth (no iPad: Bluefy).
   v175: lista ampla de serviços/caracteristicas + mantem a conexao viva (notify) p/ a ORGBRO X1 nao cair. */
(function () {
  'use strict';
  const B = (s) => (s.length === 4 ? '0000' + s + '-0000-1000-8000-00805f9b34fb' : s);
  // serviços candidatos (impressoras térmicas/etiquetadoras BLE conhecidas)
  const SVC = [
    'ff00','ffe0','fff0','ff80','ffb0','ffd0','ffd5','fee7','fee0','ae00','ae30','ae3a',
    'af00','18f0','fe79','ff10','ff12','ffa0','ffc0','ffd4','ffe5','abf0','e0ff',
    '49535343-fe7d-4ae5-8fa9-9fafd205e455',
    'e7810a71-73ae-499d-8c15-faa9aef0c3f2',
    '38eb4a80-c570-11e3-9507-0002a5d5c51b',
    '0000ff00-0000-1000-8000-00805f9b34fb',
  ].map(B);
  // caracteristicas de escrita conhecidas (preferidas)
  const WCH = [
    'ff02','ff03','ffe1','ffe9','fff1','fff2','fff3','fee8','ae01','ae10','ae3b','2af1','ff01',
    '49535343-8841-43f4-a8d4-ecbe34729bb3',
    'bef8d6c9-9c21-4c9e-b632-bd58c1009f9f',
    '38eb4a82-c570-11e3-9507-0002a5d5c51b',
  ].map(B);
  const DPM = 8;                       // 203 dpi = 8 dots/mm
  let device = null, server = null, ch = null, withResp = false, notifyCh = null, keepTimer = null, forceNoResp = false, _notif = [];
  // controle de fluxo (familia LuckPrinter S1): FF03 credita pacotes / define limite; FF01 responde
  let _credits = 0, _payloadLimit = 192, _reply = null, _abort = null;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  function connected() { return !!(server && server.connected && ch); }

  async function pickChars() {
    let svcs = [];
    try { svcs = await server.getPrimaryServices(); } catch (e) { svcs = []; }
    let best = null, notifs = [];
    for (const s of svcs) {
      let cs; try { cs = await s.getCharacteristics(); } catch (e) { continue; }
      for (const c of cs) {
        if (c.properties.notify || c.properties.indicate) notifs.push(c);
        if (!best && WCH.includes(c.uuid) && (c.properties.write || c.properties.writeWithoutResponse)) { best = c; withResp = !!c.properties.write; }
      }
      if (!best) for (const c of cs) {
        if (c.properties.write) { best = c; withResp = true; break; }
        if (c.properties.writeWithoutResponse) { best = c; withResp = false; break; }
      }
      if (best) break;
    }
    return { best, notif: notifs[0] || null, notifs, nsvc: svcs.length };
  }

  async function _reportBle() {
    const out = { name: device && device.name || '', services: [] };
    let svcs = [];
    try { svcs = await server.getPrimaryServices(); } catch (e) { out.err = String(e); }
    for (const s of svcs) {
      const so = { uuid: s.uuid, chars: [] };
      let cs; try { cs = await s.getCharacteristics(); } catch (e) { so.err = String(e); cs = []; }
      for (const c of cs) {
        const p = c.properties;
        so.chars.push({ uuid: c.uuid, w: !!p.write, wnr: !!p.writeWithoutResponse, n: !!p.notify, ind: !!p.indicate, r: !!p.read });
      }
      out.services.push(so);
    }
    try { await fetch('/api/debug/ble', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(out) }); } catch (e) {}
    return out;
  }

  async function connect(all) {
    if (connected()) return;
    const opts = { acceptAllDevices: true, optionalServices: SVC };
    device = await navigator.bluetooth.requestDevice(opts);
    device.addEventListener('gattserverdisconnected', () => { server = null; ch = null; notifyCh = null; if (keepTimer) { clearInterval(keepTimer); keepTimer = null; } });
    server = await device.gatt.connect();
    try { await _reportBle(); } catch (e) {}
    const r = await pickChars();
    if (!r.best) {
      try { device.gatt.disconnect(); } catch (e) {}
      throw new Error(r.nsvc ? 'Conectou mas não achei por onde enviar (serviços: ' + r.nsvc + ').' : 'Conectou mas o iPad não liberou o canal desta impressora.');
    }
    ch = r.best; notifyCh = r.notif;
    // escuta TODOS os canais de notify (FF01 e FF03), marcando a origem
    const nlist = (r.notifs && r.notifs.length) ? r.notifs : (notifyCh ? [notifyCh] : []);
    for (const nc of nlist) {
      try {
        await nc.startNotifications();
        const tag = (nc.uuid || '').replace(/-.*/, '').slice(-4).toUpperCase();
        nc.addEventListener('characteristicvaluechanged', (e) => {
          const v = e.target.value; const n = v.byteLength; let h = '';
          for (let i = 0; i < n && i < 60; i++) h += ('0' + v.getUint8(i).toString(16)).slice(-2);
          _notif.push(tag + ':' + h);
          if (tag === 'FF03' && n >= 2) {
            const c = v.getUint8(0);
            if (c === 0x01) _credits += v.getUint8(1);                       // +NN creditos
            else if (c === 0x02 && n >= 3) _payloadLimit = v.getUint8(1) | (v.getUint8(2) << 8); // limite de payload
          } else if (tag === 'FF01' && n >= 1) {
            _reply = h;
            if (v.getUint8(0) === 0xff) _abort = h;                          // resposta iniciando em FF = aborta
          }
        });
      } catch (e) {}
    }
  }

  async function writeRaw(bytes) {
    const noResp = forceNoResp || !withResp;
    const CH = noResp ? 128 : 100;
    for (let i = 0; i < bytes.length; i += CH) {
      const part = bytes.slice(i, i + CH);
      try {
        if (noResp && ch.properties.writeWithoutResponse) await ch.writeValueWithoutResponse(part);
        else if (ch.properties.write) await ch.writeValueWithResponse(part);
        else await ch.writeValueWithoutResponse(part);
      } catch (e) {
        try { if (noResp) await ch.writeValueWithResponse(part); else await ch.writeValueWithoutResponse(part); }
        catch (e2) { throw e; }
      }
      if (noResp) await sleep(15);
    }
  }

  function raster(canvas, widthDots) {    // mantido p/ compatibilidade (nao usado no TSPL)
    return canvas;
  }
  const te = new TextEncoder();
  function concat(a) { const n = a.reduce((s, x) => s + x.length, 0); const o = new Uint8Array(n); let p = 0; for (const x of a) { o.set(x, p); p += x.length; } return o; }

  function buildLabel(canvas, opt) {
    const headDots = opt.headDots || 96;
    const rot = document.createElement('canvas');
    rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d');
    rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, cv = rot;
    if (w > headDots) {
      const sc = headDots / w; cv = document.createElement('canvas');
      cv.width = headDots; cv.height = Math.round(h * sc);
      const c = cv.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, cv.width, cv.height); c.drawImage(rot, 0, 0, cv.width, cv.height);
      w = cv.width; h = cv.height;
    }
    const bpr = Math.ceil(w / 8), ctx = cv.getContext('2d'), px = ctx.getImageData(0, 0, w, h).data;
    const data = new Uint8Array(bpr * h).fill(0xff);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 4, a = px[i + 3];
      const lum = a < 128 ? 255 : px[i] * 0.299 + px[i + 1] * 0.587 + px[i + 2] * 0.114;
      if (lum < 128) data[y * bpr + (x >> 3)] &= ~(0x80 >> (x & 7));
    }
    const widthMm = Math.round(bpr * 8 / DPM);
    const lenMm = opt.gaps ? (opt.lengthMm || 40) : Math.max(10, Math.round(h / DPM));
    const gap = opt.gaps ? (opt.gapMm || 2) : 0;
    const dens = opt.density || 10;
    const head = te.encode(`SIZE ${widthMm} mm,${lenMm} mm\r\nGAP ${gap} mm,0 mm\r\nDIRECTION 0,0\r\nDENSITY ${dens}\r\nCLS\r\nBITMAP 0,0,${bpr},${h},1,`);
    return concat([head, data, te.encode('\r\nPRINT 1\r\n')]);
  }
  async function _report(obj) { try { await fetch('/api/debug/ble', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ name: device && device.name || '' }, obj)) }); } catch (e) {} }
  // v181 — Protocolo Niimbot sobre FF00/FF02 (ORGBRO X1 respondeu ao heartbeat Niimbot)
  function niimPkt(cmd, data) {
    data = data || [];
    let chk = cmd ^ data.length; for (const b of data) chk ^= b;
    const n = data.length;
    const o = new Uint8Array(7 + n);                 // 55 55 cmd len [data] chk aa aa
    o[0] = 0x55; o[1] = 0x55; o[2] = cmd; o[3] = n;
    o.set(data, 4); o[4 + n] = chk & 0xff; o[5 + n] = 0xaa; o[6 + n] = 0xaa;
    return o;
  }
  function popc(b) { b = b - ((b >> 1) & 0x55); b = (b & 0x33) + ((b >> 2) & 0x33); return (((b + (b >> 4)) & 0x0f) * 1); }
  function niimRows(canvas, headDots) {
    const rot = document.createElement('canvas'); rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d'); rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, cv = rot;
    if (w > headDots) { const sc = headDots / w; cv = document.createElement('canvas'); cv.width = headDots; cv.height = Math.round(h * sc); const c = cv.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, cv.width, cv.height); c.drawImage(rot, 0, 0, cv.width, cv.height); w = cv.width; h = cv.height; }
    // largura multipla de 8
    const bpr = Math.ceil(w / 8), W = bpr * 8;
    const px = cv.getContext('2d').getImageData(0, 0, w, h).data;
    const rows = [];
    for (let y = 0; y < h; y++) {
      const row = new Uint8Array(bpr);
      for (let x = 0; x < w; x++) { const i = (y * w + x) * 4; const a = px[i + 3]; const lum = a < 128 ? 255 : px[i] * 0.299 + px[i + 1] * 0.587 + px[i + 2] * 0.114; if (lum < 128) row[x >> 3] |= (0x80 >> (x & 7)); }
      rows.push(row);
    }
    return { rows: rows, bpr: bpr, W: W, H: h };
  }
  function buildNiimbot(canvas, opt) {
    const r = niimRows(canvas, opt.headDots || 96);
    const dens = Math.max(1, Math.min(5, Math.round((opt.density || 10) / 3)));
    const pk = [];
    pk.push(niimPkt(0x21, [dens]));          // densidade
    pk.push(niimPkt(0x23, [1]));             // tipo etiqueta (gap)
    pk.push(niimPkt(0x01, [1]));             // inicia impressao
    pk.push(niimPkt(0x03, [1]));             // inicia pagina
    pk.push(niimPkt(0x13, [(r.H >> 8) & 0xff, r.H & 0xff, (r.W >> 8) & 0xff, r.W & 0xff])); // dimensao
    pk.push(niimPkt(0x15, [0, 1]));          // quantidade
    for (let y = 0; y < r.rows.length; y++) {
      const row = r.rows[y];
      const third = Math.ceil(r.bpr / 3); let c = [0, 0, 0];
      for (let k = 0; k < r.bpr; k++) c[Math.min(2, Math.floor(k / third))] += popc(row[k]);
      const hdr = [(y >> 8) & 0xff, y & 0xff, c[0] & 0xff, c[1] & 0xff, c[2] & 0xff, 1];
      pk.push(niimPkt(0x85, hdr.concat(Array.from(row))));
    }
    return pk;   // imagem; fim de pagina/impressao vao com tempo no envio
  }
  function buildNiimbotEnd() { return [niimPkt(0xe3, [1]), niimPkt(0xf3, [1])]; }
  async function sendNiimbot(pkts) {
    for (const p of pkts) {
      try { if (ch.properties.write) await ch.writeValueWithResponse(p); else await ch.writeValueWithoutResponse(p); }
      catch (e) { try { await ch.writeValueWithoutResponse(p); } catch (e2) { throw e; } }
      await sleep(8);
    }
  }

  // v178 — Phomemo/D30 (ORGBRO X1): ESC/POS GS v 0, preto = bit 1
  function buildLabelPhomemo(canvas, opt) {
    const headDots = opt.headDots || 96;
    const rot = document.createElement('canvas');
    rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d');
    rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, cv = rot;
    if (w > headDots) {
      const sc = headDots / w; cv = document.createElement('canvas');
      cv.width = headDots; cv.height = Math.round(h * sc);
      const c = cv.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, cv.width, cv.height); c.drawImage(rot, 0, 0, cv.width, cv.height);
      w = cv.width; h = cv.height;
    }
    const bpr = Math.ceil(w / 8), ctx = cv.getContext('2d'), px = ctx.getImageData(0, 0, w, h).data;
    const data = new Uint8Array(bpr * h);                 // 0 = branco
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 4, a = px[i + 3];
      const lum = a < 128 ? 255 : px[i] * 0.299 + px[i + 1] * 0.587 + px[i + 2] * 0.114;
      if (lum < 128) data[y * bpr + (x >> 3)] |= (0x80 >> (x & 7));   // preto = 1
    }
    const head = new Uint8Array([0x1f,0x11,0x24,0x00, 0x1b,0x40, 0x1b,0x61,0x01,
      0x1d,0x76,0x30,0x00, bpr & 0xff,(bpr>>8)&0xff, h & 0xff,(h>>8)&0xff]);
    const foot = new Uint8Array([0x1b,0x64,0x02, 0x1f,0x11,0x08, 0x1f,0x11,0x0e, 0x1f,0x11,0x07]);
    const out = new Uint8Array(head.length + data.length + foot.length);
    out.set(head,0); out.set(data,head.length); out.set(foot,head.length+data.length);
    return out;
  }

  // v184 — Protocolo MakeID/XeasyLa (ORGBRO X1): framing 10 FF FE + GS v 0, bitmap coluna-major, preto=1
  function buildMakeID(canvas, opt) {
    const headDots = opt.headDots || 96;
    // gira -90 => eixo longo do texto corre no sentido do papel; largura vira <=headDots
    const rot = document.createElement('canvas'); rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d'); rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, src = rot;
    if (w > headDots) { const sc = headDots / w; src = document.createElement('canvas'); src.width = headDots; src.height = Math.round(h * sc); const c = src.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, src.width, src.height); c.drawImage(rot, 0, 0, src.width, src.height); w = src.width; h = src.height; }
    // largura em bytes (multipla de 8); conteudo alinhado a esquerda
    const Wbytes = Math.ceil(w / 8), W = Wbytes * 8, H = h;
    const cv = document.createElement('canvas'); cv.width = W; cv.height = H;
    const cc = cv.getContext('2d'); cc.fillStyle = '#fff'; cc.fillRect(0, 0, W, H); cc.drawImage(src, 0, 0);
    const px = cc.getImageData(0, 0, W, H).data;
    // GS v 0 padrao: linha-a-linha (row-major), MSB primeiro, preto=1
    const bmp = [];
    for (let y = 0; y < H; y++) {
      for (let bx = 0; bx < Wbytes; bx++) {
        let b = 0;
        for (let bit = 0; bit < 8; bit++) {
          const x = bx * 8 + bit; const i = (y * W + x) * 4; const a = px[i + 3];
          const white = (a < 128) || (px[i + 2] >= 250 && px[i + 1] >= 250 && px[i] >= 250);
          if (!white) b |= (0x80 >> bit);
        }
        bmp.push(b);
      }
    }
    const density = (opt.density != null ? opt.density : 0x05);
    // sequencia validada (familia AiYin/MakeID, GATT ff00/ff02, enquadramento 10 FF FE)
    const head = [
      0x10,0xFF,0x10,0x00, density,                 // densidade
      0x10,0xFF,0x84,0x00,                          // tipo de papel (gap/label)
      0,0,0,0,0,0,0,0,0,0,0,0,                       // acordar (12 nulls)
      0x10,0xFF,0xFE,0x01,                          // habilitar
      0x1D,0x76,0x30,0x00, Wbytes&0xFF,(Wbytes>>8)&0xFF, H&0xFF,(H>>8)&0xFF  // GS v 0
    ];
    const tail = [0x1D,0x0C, 0x10,0xFF,0xFE,0x45];   // form feed + parar
    return new Uint8Array(head.concat(bmp).concat(tail));
  }
  async function sendMakeID(bytes) {
    const CH = 128;
    for (let i = 0; i < bytes.length; i += CH) {
      const part = bytes.slice(i, i + CH);
      try { if (ch.properties.writeWithoutResponse) await ch.writeValueWithoutResponse(part); else await ch.writeValueWithResponse(part); }
      catch (e) { try { await ch.writeValueWithResponse(part); } catch (e2) { throw e; } }
      await sleep(14);
    }
  }
  // TSPL para a X1 (familia Luck Jingle) — DIRECTION 1, REFERENCE 0,0, BITMAP modo 0 (bit0=preto)
  function buildLabelX1(canvas, opt) {
    const headDots = opt.headDots || 96;
    const rot = document.createElement('canvas'); rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d'); rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, cv = rot;
    if (w > headDots) { const sc = headDots / w; cv = document.createElement('canvas'); cv.width = headDots; cv.height = Math.round(h * sc); const c = cv.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, cv.width, cv.height); c.drawImage(rot, 0, 0, cv.width, cv.height); w = cv.width; h = cv.height; }
    const bpr = Math.ceil(w / 8), ctx = cv.getContext('2d'), px = ctx.getImageData(0, 0, w, h).data;
    const data = new Uint8Array(bpr * h).fill(0xff);  // 1=branco; preto=0 (BITMAP modo 0)
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 4, a = px[i + 3];
      const lum = a < 128 ? 255 : px[i] * 0.299 + px[i + 1] * 0.587 + px[i + 2] * 0.114;
      if (lum < 128) data[y * bpr + (x >> 3)] &= ~(0x80 >> (x & 7));
    }
    const widthMm = Math.max(1, Math.round(bpr * 8 / DPM));
    const lenMm = opt.lengthMm || Math.max(10, Math.round(h / DPM));
    const gap = (opt.gapMm != null ? opt.gapMm : 2);
    const dens = opt.density || 8;
    const head = te.encode(`SIZE ${widthMm} mm,${lenMm} mm\r\nGAP ${gap} mm,0 mm\r\nDIRECTION 1,0\r\nREFERENCE 0,0\r\nDENSITY ${dens}\r\nSPEED 4\r\nCLS\r\nBITMAP 0,0,${bpr},${h},0,`);
    return concat([head, data, te.encode('\r\nPRINT 1,1\r\n')]);
  }
  // --- Familia LuckPrinter / Luck Jingle S1 (FF00/FF02 + controle de fluxo FF03) ---
  function buildLuck(canvas, opt) {
    const headDots = opt.headDots || 384;
    // gira -90 => eixo longo corre no sentido do papel
    const rot = document.createElement('canvas'); rot.width = canvas.height; rot.height = canvas.width;
    const rx = rot.getContext('2d'); rx.translate(rot.width / 2, rot.height / 2); rx.rotate(-Math.PI / 2);
    rx.drawImage(canvas, -canvas.width / 2, -canvas.height / 2);
    let w = rot.width, h = rot.height, src = rot;
    if (w > headDots) { const sc = headDots / w; src = document.createElement('canvas'); src.width = headDots; src.height = Math.round(h * sc); const c = src.getContext('2d'); c.fillStyle = '#fff'; c.fillRect(0, 0, src.width, src.height); c.drawImage(rot, 0, 0, src.width, src.height); w = src.width; h = src.height; }
    const Wbytes = Math.ceil(w / 8), W = Wbytes * 8, H = h;
    const cv = document.createElement('canvas'); cv.width = W; cv.height = H;
    const cc = cv.getContext('2d'); cc.fillStyle = '#fff'; cc.fillRect(0, 0, W, H); cc.drawImage(src, 0, 0);
    const px = cc.getImageData(0, 0, W, H).data;
    const bmp = [];
    for (let y = 0; y < H; y++) for (let bx = 0; bx < Wbytes; bx++) {
      let b = 0;
      for (let bit = 0; bit < 8; bit++) {
        const x = bx * 8 + bit; const i = (y * W + x) * 4; const a = px[i + 3];
        const white = (a < 128) || (px[i + 2] >= 250 && px[i + 1] >= 250 && px[i] >= 250);
        if (!white) b |= (0x80 >> bit);
      }
      bmp.push(b);
    }
    const density = (opt.density != null ? opt.density : 0x01);
    const head = [
      0x10,0xFF,0x10,0x00, density,          // densidade
      0,0,0,0,0,0,0,0,0,0,0,0,                // acordar (12 nulls)
      0x10,0xFF,0xF1,0x03,                    // iniciar impressao (DP_S1)
      0x1D,0x76,0x30,0x00, Wbytes&0xFF,(Wbytes>>8)&0xFF, H&0xFF,(H>>8)&0xFF  // GS v 0
    ];
    const tail = [0x1B,0x4A,0x70, 0x10,0xFF,0xF1,0x45];  // avanco final + parar
    return new Uint8Array(head.concat(bmp).concat(tail));
  }
  async function sendLuck(bytes) {
    _abort = null; _reply = null;
    const limit = Math.min(_payloadLimit || 192, 192);
    for (let i = 0; i < bytes.length; i += limit) {
      const part = bytes.slice(i, i + limit);
      let waited = 0;
      while (_credits <= 0 && waited < 500) { await sleep(20); waited += 20; }   // espera credito (sem travar)
      try { await ch.writeValueWithResponse(part); }
      catch (e) { try { await ch.writeValueWithoutResponse(part); } catch (e2) { throw e; } }
      if (_credits > 0) _credits--;
      if (_abort) throw new Error('impressora abortou: ' + _abort);
      await sleep(8);
    }
    await sleep(400);
  }
  function isX1(){ return (device && device.name || '').toUpperCase().includes('X1'); }

  function isP31(){ const n=(device&&device.name||'').toUpperCase(); return !n.includes('X1'); }  // tudo menos a X1 = TSPL (P31S)

  async function printCanvas(canvas, opt) {
    const x1 = isX1(); const p31 = isP31(); _notif = [];
    // X1: familia Luck Jingle -> TSPL + controle de fluxo (padrao). opt.x1proto pode forcar luck/makeid.
    const xp = x1 ? (opt.x1proto || 'tspl') : null;
    const proto = x1 ? ('x1-' + xp) : (p31 ? 'tspl' : 'niimbot');
    try {
      if (x1 && xp === 'tspl') {
        _credits = 0; _payloadLimit = 192;
        try { await ch.writeValueWithResponse(new Uint8Array([0x55,0x55,0xdc,0x01,0xff,0xdc,0xaa,0xaa])); } catch (e) {}
        await sleep(350);
        await sendLuck(buildLabelX1(canvas, opt || {}));   // TSPL enviado com controle de fluxo
      }
      else if (x1 && xp === 'luck') {
        _credits = 0; _payloadLimit = 192;
        try { await ch.writeValueWithResponse(new Uint8Array([0x55,0x55,0xdc,0x01,0xff,0xdc,0xaa,0xaa])); } catch (e) {}
        await sleep(350);
        await sendLuck(buildLuck(canvas, opt || {}));
      }
      else if (x1 && xp === 'makeid') { await sendMakeID(buildMakeID(canvas, opt || {})); }
      else if (p31) { forceNoResp = false; await writeRaw(buildLabel(canvas, opt || {})); }
      else { await sendNiimbot(buildNiimbot(canvas, opt || {})); await sleep(1500); await sendNiimbot(buildNiimbotEnd()); }
      await sleep(600);
      await _report({ phase: 'print', ok: true, proto, chUuid: ch && ch.uuid, credits: _credits, plimit: _payloadLimit, reply: _reply, notif: _notif.slice(0, 12) });
    } catch (e) { await _report({ phase: 'print', ok: false, err: String(e), proto, reply: _reply, notif: _notif.slice(0, 12) }); throw e; }
  }
  async function printTest(opt) {
    const cv = document.createElement('canvas'); cv.width = 240; cv.height = 96;
    const x = cv.getContext('2d'); x.fillStyle = '#fff'; x.fillRect(0, 0, 240, 96);
    x.fillStyle = '#000'; x.font = 'bold 30px Arial'; x.textBaseline = 'middle'; x.textAlign = 'center';
    x.fillText('SPLICER OK', 120, 34); x.font = '20px Arial'; x.fillText('ORGBRO / P31S', 120, 68);
    await printCanvas(cv, opt || {});
  }
  async function probe() {
    const Q = {
      'niimbot_heartbeat':   [0x55,0x55,0xdc,0x01,0xff,0xdc,0xaa,0xaa],
      'niimbot_getinfo_01':  [0x55,0x55,0x40,0x01,0x01,0x40,0xaa,0xaa],
      'niimbot_getinfo_0b':  [0x55,0x55,0x40,0x01,0x0b,0x4b,0xaa,0xaa],
      'niimbot_getinfo_0c':  [0x55,0x55,0x40,0x01,0x0c,0x4c,0xaa,0xaa],
      'niimbot_rfid':        [0x55,0x55,0x1a,0x01,0x00,0x1b,0xaa,0xaa],
      'niimbot_getstatus':   [0x55,0x55,0xa3,0x01,0x01,0xa2,0xaa,0xaa],
      'niimbot_getvolt':     [0x55,0x55,0x27,0x01,0x01,0x26,0xaa,0xaa],
      'niimbot_labeltype':   [0x55,0x55,0x21,0x01,0x01,0x20,0xaa,0xaa],
      'escpos_dle_04':       [0x10,0x04,0x04],
      'esc_init':            [0x1b,0x40],
      'luck_getinfo':        [0x10,0xff,0x20,0xf1],
      'tspl_status':         [0x1b,0x21,0x3f,0x0d,0x0a]
    };
    const out = {};
    for (const k in Q) {
      _notif = [];
      try {
        const b = new Uint8Array(Q[k]);
        if (ch.properties.writeWithoutResponse) await ch.writeValueWithoutResponse(b);
        else await ch.writeValueWithResponse(b);
      } catch (e) { out[k] = 'werr'; continue; }
      await sleep(450); out[k] = _notif.slice(0, 8);
    }
    await _report({ phase: 'probe', name: device && device.name, wuuid: ch && ch.uuid, results: out });
    return out;
  }

  window.Polono = { connect, connected, printCanvas, printTest, probe };
})();
