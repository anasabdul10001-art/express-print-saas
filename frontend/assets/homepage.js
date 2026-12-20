// NettoDesk homepage variant B: hero acts, Artikel-Gewinn panel, FAQ, scroll reveal.
(function(){
  var stage = document.getElementById('stage');
  var actText = document.getElementById('actText');
  var actHeadline = document.getElementById('actHeadline');
  var actSub = document.getElementById('actSub');
  var timeline = document.getElementById('timeline');
  var steps = Array.prototype.slice.call(document.querySelectorAll('.tl-step'));
  var acts = {
    1: { h: 'Ein Shop oder <span class="hl">gleich mehrere?</span>',
         p: 'Ob ein Konto oder viele – <b>eBay, Amazon, Shopify, Kaufland und TikTok Shop</b> verkaufen nebeneinander her.' },
    2: { h: 'NettoDesk <span class="hl">sammelt alles ein.</span>',
         p: 'Jede Bestellung, jeder Bestand, jedes Etikett fließt <b>automatisch in NettoDesk</b>.' },
    3: { h: 'Verwalte alles <span class="hl">von einem Ort.</span>',
         p: 'Bestellungen, Lager, Etiketten, Buchhaltung und dein <b>echter Gewinn</b> – in einem Dashboard.' }
  };
  var durations = {1: 3800, 2: 3800, 3: 6000};
  var timer = null, fillRaf = null;
  var reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function animateFill(from, to, dur){
    cancelAnimationFrame(fillRaf);
    if (reduced || dur <= 0 || from === to) {
      timeline.style.setProperty('--fill', to + '%');
      return;
    }
    var start = null;
    function frame(ts){
      if (!start) start = ts;
      var t = Math.min((ts - start) / dur, 1);
      timeline.style.setProperty('--fill', (from + (to - from) * t) + '%');
      if (t < 1) fillRaf = requestAnimationFrame(frame);
    }
    timeline.style.setProperty('--fill', from + '%');
    fillRaf = requestAnimationFrame(frame);
  }

  function setAct(n){
    stage.classList.remove('act1','act2','act3');
    void stage.offsetWidth; /* restart packet / chip animations */
    stage.classList.add('act' + n);
    actHeadline.innerHTML = acts[n].h;
    actSub.innerHTML = acts[n].p;
    actText.classList.remove('swap');
    void actText.offsetWidth;
    actText.classList.add('swap');
    steps.forEach(function(s){
      var a = +s.dataset.act;
      s.classList.toggle('on', a === n);
      s.classList.toggle('done', a < n);
    });
    /* fill runs from this step toward the next during the act */
    animateFill((n - 1) * 50, Math.min(n * 50, 100), durations[n]);
  }
  function playFrom(n){
    clearTimeout(timer);
    setAct(n);
    if (reduced) return;
    timer = setTimeout(function(){ playFrom(n === 3 ? 1 : n + 1); }, durations[n]);
  }
  steps.forEach(function(s){
    s.addEventListener('click', function(){ playFrom(+s.dataset.act); });
  });
  document.getElementById('replay').addEventListener('click', function(){ playFrom(1); });

  /* live order ticker inside the dashboard */
  var tickerText = document.getElementById('tickerText');
  var orders = [
    'eBay · USB-C Adapter 3,5 mm · 6,49 € · gerade eben',
    'Amazon · Handyhülle MagSafe · 14,99 € · vor 1 Min.',
    'Shopify · Bluetooth-Kopfhörer · 24,90 € · vor 2 Min.',
    'Kaufland · Ladekabel USB-C, 2 m · 7,99 € · vor 3 Min.',
    'TikTok Shop · LED-Streifen 5 m RGB · 19,99 € · vor 4 Min.'
  ];
  var oi = 0;
  if (!reduced) {
    setInterval(function(){
      tickerText.classList.add('out');
      setTimeout(function(){
        oi = (oi + 1) % orders.length;
        tickerText.textContent = orders[oi];
        tickerText.classList.remove('out');
      }, 320);
    }, 2300);
  }

  if (reduced) { setAct(3); } else { playFrom(1); }
  /* ===== Sections below hero ===== */
  var fmtEUR = function(v){
    return v.toLocaleString('de-DE',{minimumFractionDigits:2, maximumFractionDigits:2}) + ' €';
  };
  var fmtInt = function(v){ return Math.round(v).toLocaleString('de-DE'); };

  function countTo(el, from, to, dur, render){
    if (reduced || dur <= 0){ render(to); return; }
    var start = null;
    function frame(ts){
      if (!start) start = ts;
      var t = Math.min((ts - start) / dur, 1);
      var e = 1 - Math.pow(1 - t, 3);
      render(from + (to - from) * e);
      if (t < 1) requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  /* --- profit panel: period toggle + sort --- */
  var ppRowsEl = document.getElementById('ppRows');
  if (ppRowsEl){
    var ppRows = Array.prototype.slice.call(ppRowsEl.querySelectorAll('.pp-row'));
    var periodBtns = Array.prototype.slice.call(document.querySelectorAll('.seg button[data-period]'));
    var totalLbl = document.getElementById('ppTotalLbl');
    var totalVal = document.getElementById('ppTotalVal');
    var totalSub = document.getElementById('ppTotalSub');
    var savedEl = document.getElementById('ppSaved');
    var savedSub = document.getElementById('ppSavedSub');
    var periodNames = {'7':'7 Tage','30':'30 Tage','365':'12 Monate'};
    var current = {period:'30', total:0, sold:0, saved:0};
    ppRows.forEach(function(r){ r._sold = +r.dataset.sold30; r._total = r._sold * (+r.dataset.profit); });
    current.total = ppRows.reduce(function(s,r){return s + r._total;},0);
    current.sold = ppRows.reduce(function(s,r){return s + r._sold;},0);
    current.saved = -ppRows.filter(function(r){return +r.dataset.profit < 0;})
                           .reduce(function(s,r){return s + r._total;},0);

    function renderPeriod(period, animate){
      var key = 'sold' + period;
      var newTotal = 0, newSold = 0, newSaved = 0;
      ppRows.forEach(function(r){
        var sold = +r.dataset[key];
        var tot = sold * (+r.dataset.profit);
        newTotal += tot; newSold += sold;
        if (+r.dataset.profit < 0) newSaved += -tot;
        var soldEl = r.querySelector('.sold-num');
        var totEl = r.querySelector('.row-total');
        var fromSold = r._sold, fromTot = r._total;
        (function(soldEl, totEl, fromSold, sold, fromTot, tot){
          countTo(soldEl, fromSold, sold, animate ? 650 : 0, function(v){
            soldEl.textContent = fmtInt(v) + '×';
          });
          countTo(totEl, fromTot, tot, animate ? 650 : 0, function(v){
            totEl.textContent = (v < 0 ? '−' : '+') + fmtEUR(Math.abs(v)) + ' gesamt';
          });
        })(soldEl, totEl, fromSold, sold, fromTot, tot);
        r._sold = sold; r._total = tot;
      });
      totalLbl.textContent = 'Gesamtgewinn · ' + periodNames[period];
      countTo(totalVal, current.total, newTotal, animate ? 750 : 0, function(v){
        totalVal.textContent = fmtEUR(v);
      });
      countTo(totalSub, current.sold, newSold, animate ? 750 : 0, function(v){
        totalSub.textContent = 'aus ' + fmtInt(v) + ' verkauften Artikeln auf 4 Plattformen';
      });
      var perLabel = period === '7' ? '/Woche' : (period === '30' ? '/Monat' : '/Jahr');
      countTo(savedEl, current.saved, newSaved, animate ? 750 : 0, function(v){
        savedEl.textContent = fmtInt(v) + ' €' + perLabel + ' gerettet';
      });
      savedSub.textContent = period === '365'
        ? 'So viel frisst der Verlust in einem Jahr – Preis anpassen oder auslisten.'
        : 'Preis anpassen oder auslisten – NettoDesk zeigt dir genau, wo es sich lohnt.';
      current = {period:period, total:newTotal, sold:newSold, saved:newSaved};
    }
    periodBtns.forEach(function(b){
      b.addEventListener('click', function(){
        if (b.dataset.period === current.period) return;
        periodBtns.forEach(function(x){ x.setAttribute('aria-pressed', x === b ? 'true' : 'false'); });
        renderPeriod(b.dataset.period, true);
      });
    });

    var sortBtn = document.getElementById('sortBtn');
    var sorted = false;
    sortBtn.addEventListener('click', function(){
      sorted = !sorted;
      sortBtn.setAttribute('aria-pressed', sorted ? 'true' : 'false');
      var ordered = ppRows.slice().sort(function(a,b){
        return sorted
          ? (+a.dataset.profit) - (+b.dataset.profit)
          : (+a.dataset.order) - (+b.dataset.order);
      });
      if (reduced){
        ordered.forEach(function(r){ ppRowsEl.appendChild(r); });
        return;
      }
      /* FLIP reorder */
      var first = {};
      ppRows.forEach(function(r){ first[r.dataset.order] = r.getBoundingClientRect().top; });
      ordered.forEach(function(r){ ppRowsEl.appendChild(r); });
      ppRows.forEach(function(r){
        var dy = first[r.dataset.order] - r.getBoundingClientRect().top;
        if (!dy) return;
        r.style.transition = 'none';
        r.style.transform = 'translateY(' + dy + 'px)';
        requestAnimationFrame(function(){
          r.style.transition = 'transform .55s cubic-bezier(.2,.8,.3,1)';
          r.style.transform = '';
          setTimeout(function(){ r.style.transition = ''; }, 600);
        });
      });
    });
  }

  /* --- FAQ: one open at a time --- */
  var faqItems = Array.prototype.slice.call(document.querySelectorAll('.faq details'));
  faqItems.forEach(function(d){
    d.addEventListener('toggle', function(){
      if (!d.open) return;
      faqItems.forEach(function(o){ if (o !== d) o.open = false; });
    });
  });

  /* --- scroll reveal --- */
  var revealEls = Array.prototype.slice.call(document.querySelectorAll('.reveal'));
  if (reduced || !('IntersectionObserver' in window)){
    revealEls.forEach(function(el){ el.classList.add('in'); });
  } else {
    var io = new IntersectionObserver(function(entries){
      entries.forEach(function(en){
        if (en.isIntersecting){
          en.target.classList.add('in');
          io.unobserve(en.target);
        }
      });
    }, {threshold: 0.08, rootMargin: '0px 0px 140px 0px'});
    revealEls.forEach(function(el){ io.observe(el); });
  }
})();
