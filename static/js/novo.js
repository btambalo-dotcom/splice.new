/* Visual novo: tema, idioma, tela Lançar e painel da caixa no mapa */
(function () {
  document.addEventListener('click', function (e) {
    if (!e.target.closest('.js-tema')) return;
    var escuro = document.documentElement.getAttribute('data-bs-theme') !== 'dark';
    document.documentElement.setAttribute('data-bs-theme', escuro ? 'dark' : 'light');
    document.cookie = 'tema=' + (escuro ? 'escuro' : 'claro') + ';path=/;max-age=31536000;samesite=lax';
    document.querySelectorAll('.js-tema').forEach(function (b) { b.textContent = escuro ? 'Tema claro' : 'Tema escuro'; });
  });
  document.addEventListener('DOMContentLoaded', function () {
    var lg = localStorage.getItem('ui_lang') || 'pt';
    document.querySelectorAll('.js-idioma').forEach(function (s) { s.value = lg; });

    // Lançar: FT IN / FT OUT ficam recolhidos
    var ft = document.getElementById('single-ft-wrap');
    if (ft && !Array.from(ft.querySelectorAll('input')).some(function (i) { return i.value; })) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'nv-maiscampos'; b.textContent = 'Mais campos (FT IN, FT OUT)';
      b.addEventListener('click', function () { ft.classList.remove('nv-oculto'); b.remove(); ft.querySelector('input').focus(); });
      ft.classList.add('nv-oculto'); ft.before(b);
      var ver = function () { b.style.display = ft.style.display === 'none' ? 'none' : ''; };
      ver(); new MutationObserver(ver).observe(ft, { attributes: true, attributeFilter: ['style'] });
    }
  });

  // Mapa: as informações da caixa abrem num painel, não no balão
  var CORES = [['Azul', '#1F5FBF', '#fff'], ['Laranja', '#F07C1B', '#111'], ['Verde', '#1E8A3C', '#fff'], ['Marrom', '#7A4A21', '#fff'],
    ['Cinza', '#7C8590', '#111'], ['Branca', '#FFFFFF', '#111'], ['Vermelha', '#C4202B', '#fff'], ['Preta', '#111111', '#fff'],
    ['Amarela', '#F5D000', '#111'], ['Violeta', '#6B3FA0', '#fff'], ['Rosa', '#F29BB7', '#111'], ['Aqua', '#5CC8D6', '#111']];
  function fibras(txt) {
    var out = [];
    String(txt).split(/[,;\s]+/).forEach(function (p) {
      var n = p.split('-').map(Number).filter(function (x) { return x > 0 && x <= 864; });
      if (n.length === 2 && n[1] > n[0] && n[1] - n[0] < 24) { for (var i = n[0]; i <= n[1]; i++) out.push(i); } else out = out.concat(n);
    });
    return out.slice(0, 24);
  }
  window.addEventListener('load', function () {
    var wrap = document.querySelector('.mv-map-wrap');
    if (!wrap) return;
    var p = document.createElement('aside');
    p.className = 'mp-painel'; p.hidden = true; p.setAttribute('aria-label', 'Caixa selecionada');
    p.innerHTML = '<button type="button" class="btn-close mp-fechar" aria-label="Fechar"></button><div class="mp-corpo"></div>';
    wrap.appendChild(p);
    var corpo = p.querySelector('.mp-corpo'), tentativas = 0;
    function ligar() {
      var m; try { m = leafletMap; } catch (e) { m = null; }
      if (!m || !m.on) { if (tentativas++ < 100) setTimeout(ligar, 100); return; }
      p.querySelector('.mp-fechar').addEventListener('click', function () { m.closePopup(); p.hidden = true; });
      function abrir(pop) {
        var c = pop.getContent();
        if (typeof c === 'function') c = c(pop._source || pop);
        if (typeof c !== 'string' || c.indexOf('device-popup') < 0) { p.hidden = true; return; }
        corpo.innerHTML = c; p.hidden = false; p.scrollTop = 0;
        corpo.querySelectorAll('div').forEach(function (d) {
          if (d.children.length && /Fibras/.test(d.firstChild.textContent || '') && !d.querySelector('div')) {
            var b = d.querySelector('b'), f = b && /^[\d\s,;-]+$/.test(b.textContent) ? fibras(b.textContent) : [];
            if (!f.length) return;
            var g = document.createElement('div'); g.className = 'mp-fibras';
            f.forEach(function (n) { var k = CORES[(n - 1) % 12], s = document.createElement('span'), i = document.createElement('i'); i.style.cssText = 'background:' + k[1] + ';color:' + k[2]; i.textContent = n; s.append(i, k[0]); g.appendChild(s); });
            d.after(g);
          }
        });
        corpo.querySelectorAll('.btn').forEach(function (b) { b.textContent = b.textContent.replace(/^[^\wÀ-ÿ]+/, ''); });
        if (window.innerWidth < 992) wrap.scrollIntoView({ block: 'start', behavior: 'instant' });
        if (window.innerWidth < 992) setTimeout(function () {   // no celular o painel cobre a parte de baixo: sobe o pin
          var y = m.latLngToContainerPoint(pop.getLatLng()).y, livre = m.getSize().y - 0; var topo = m.getContainer().getBoundingClientRect().top;
          var limite = window.innerHeight - p.getBoundingClientRect().height - 90 - topo;
          if (y > limite) m.panBy([0, y - Math.max(60, limite / 2)], { animate: true });
        }, 60);
      }
      m.on('popupopen', function (e) { abrir(e.popup); });
      m.on('popupclose', function () { p.hidden = true; });
      if (m._popup && m.hasLayer(m._popup)) abrir(m._popup);
    }
    ligar();
  });
})();
