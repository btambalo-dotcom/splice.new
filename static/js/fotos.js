/* v211: a foto abre por cima da própria tela. ESC, X ou toque fora fecha; setas ou arrastar trocam de foto. */
(function () {
  var d, img, cont, baixar, ant, prox, lista = [], i = 0, x0 = null;
  function montar() {
    d = document.createElement('dialog');
    d.className = 'foto-tela'; d.setAttribute('aria-label', 'Foto');
    d.innerHTML = '<style>.foto-tela{width:100vw;height:100vh;height:100dvh;max-width:none;max-height:none;margin:0;padding:0;border:0;background:rgba(5,10,18,.94);color:#fff;overflow:hidden}' +
      '.foto-tela::backdrop{background:transparent}.foto-tela .ft-img{position:absolute;inset:60px 12px 20px;display:flex;align-items:center;justify-content:center}' +
      '.foto-tela img{max-width:100%;max-height:100%;object-fit:contain;display:block}' +
      '.foto-tela .ft-topo{position:absolute;inset:env(safe-area-inset-top) 0 auto;z-index:2;display:flex;align-items:center;gap:8px;padding:8px 12px;font:600 16px system-ui,sans-serif}' +
      '.foto-tela .ft-n{margin-right:auto;color:#fff!important}.foto-tela button,.foto-tela a{min-width:44px;min-height:44px;display:inline-flex;align-items:center;justify-content:center;padding:0 12px;border:1px solid rgba(255,255,255,.4);border-radius:8px;background:rgba(5,10,18,.75);color:#fff!important;font:600 16px system-ui,sans-serif;text-decoration:none;cursor:pointer}' +
      '.foto-tela .ft-s{position:absolute;top:50%;transform:translateY(-50%);z-index:2;width:48px;height:64px;padding:0}.foto-tela .ft-a{left:12px}.foto-tela .ft-p{right:12px}.foto-tela [hidden]{display:none!important}</style>' +
      '<div class="ft-topo"><span class="ft-n" aria-live="polite"></span><a class="ft-b" download>Baixar</a><button type="button" class="ft-x">Fechar</button></div>' +
      '<div class="ft-img"><img alt=""></div>' +
      '<button type="button" class="ft-s ft-a" aria-label="Foto anterior"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg></button>' +
      '<button type="button" class="ft-s ft-p" aria-label="Próxima foto"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg></button>';
    document.body.appendChild(d);
    img = d.querySelector('img'); cont = d.querySelector('.ft-n'); baixar = d.querySelector('.ft-b'); ant = d.querySelector('.ft-a'); prox = d.querySelector('.ft-p');
    d.addEventListener('click', function (e) {
      e.stopPropagation();
      if (e.target.closest('.ft-a')) return ir(-1);
      if (e.target.closest('.ft-p')) return ir(1);
      if (e.target.closest('.ft-x') || (e.target !== img && !e.target.closest('.ft-topo'))) d.close();
    });
    d.addEventListener('keydown', function (e) {
      e.stopPropagation();
      if (e.key === 'ArrowLeft') ir(-1); else if (e.key === 'ArrowRight') ir(1);
    });
    d.addEventListener('close', function () { img.removeAttribute('src'); });
    d.addEventListener('touchstart', function (e) { x0 = e.touches.length === 1 ? e.touches[0].clientX : null; }, { passive: true });
    d.addEventListener('touchend', function (e) { if (x0 === null) return; var dx = e.changedTouches[0].clientX - x0; x0 = null; if (Math.abs(dx) > 60) ir(dx < 0 ? 1 : -1); });
  }
  function ver() {
    var f = lista[i];
    img.src = f.url; img.alt = f.nome; baixar.href = f.url; baixar.setAttribute('download', 'foto-' + f.url.split('/').pop() + '.jpg');
    cont.textContent = lista.length > 1 ? (i + 1) + ' de ' + lista.length : '';
    ant.hidden = prox.hidden = lista.length < 2;
  }
  function ir(n) { if (lista.length > 1) { i = (i + n + lista.length) % lista.length; ver(); } }
  function endereco(a) {
    var u = a.getAttribute('data-full') || a.getAttribute('href') || '';
    return /^\/(photo|montagem\/lista\/foto)\/\d+$/.test(u) ? u : null;
  }
  document.addEventListener('click', function (e) {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
    var a = e.target.closest('a[href]');
    if (!a || a.hasAttribute('download') || !a.querySelector('img') || !endereco(a) || !window.HTMLDialogElement) return;
    e.preventDefault(); e.stopPropagation();
    var area = a.closest('.device-popup, .mp-corpo, #fotosG, .carousel-inner, .modal-body, main, .container') || document.body;
    var vistos = {}; lista = [];
    area.querySelectorAll('a[href]').forEach(function (x) { var u = x.querySelector('img') && endereco(x); if (u && !vistos[u]) { vistos[u] = 1; lista.push({ url: u, nome: x.querySelector('img').alt || 'Foto' }); } });
    i = Math.max(0, lista.findIndex(function (f) { return f.url === endereco(a); }));
    if (!d) montar();
    ver(); d.showModal();
  }, true);
})();

/* v215: diminui a foto no aparelho antes de enviar (o servidor já guardava nesse tamanho). Se algo falhar, envia a original. */
window.encolherFoto = async function (f) {
  var lado = window.FOTO_LADO || 1600;
  if (!f || !/^image\//.test(f.type || '') || f.size < 400000) return f;
  var url = null;
  try {
    var im;
    try { im = await createImageBitmap(f, { imageOrientation: 'from-image' }); }
    catch (e) {
      url = URL.createObjectURL(f); im = new Image();
      await new Promise(function (ok, no) { im.onload = ok; im.onerror = no; im.src = url; });
    }
    var w = im.naturalWidth || im.width, h = im.naturalHeight || im.height, k = Math.min(1, lado / Math.max(w, h));
    var c = document.createElement('canvas'); c.width = Math.round(w * k); c.height = Math.round(h * k);
    var x = c.getContext('2d'); x.fillStyle = '#fff'; x.fillRect(0, 0, c.width, c.height);
    x.imageSmoothingQuality = 'high'; x.drawImage(im, 0, 0, c.width, c.height);
    if (im.close) im.close();
    var b = await new Promise(function (ok) { c.toBlob(ok, 'image/jpeg', 0.9); });
    c.width = c.height = 0;
    if (!b || b.size >= f.size || b.size < 5000) return f;
    return new File([b], (f.name || 'foto').replace(/\.[^.]*$/, '') + '.jpg', { type: 'image/jpeg', lastModified: f.lastModified });
  } catch (e) { return f; } finally { if (url) URL.revokeObjectURL(url); }
};
