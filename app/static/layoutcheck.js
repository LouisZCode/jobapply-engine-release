/* app/static/layoutcheck.js — RESP-001 page measurement, APP_TEST only.
   Never shipped to a real user: server.py injects this file's contents into a page
   ONLY when APP_TEST=1 AND the URL carries ?layoutcheck=1 (lib of the layout check,
   app/tools/layout_check.py). It measures the rendered page and writes one verdict
   as JSON into <script type="application/json" id="layoutcheck">:

     { url, vw, vh, ok, problems: [{ rule, sel, detail }, …] }

   Rules:
     doc-wider     — the document scrolls sideways (scrollWidth > viewport).
     past-viewport — a visible element's box passes the viewport's right/left edge,
                     unless it lives inside a scroller (overflow-x auto/scroll — a
                     table scrolling inside its card is the design) or inside a
                     hidden/clip container (that element's own clip rule decides).
     past-card     — a visible element passes its nearest .card/.wizard-card's
                     right edge (spilling out of its card) — same scroller escape.
     clipped       — a container with overflow-x hidden/clip cuts content off
                     (scrollWidth > clientWidth) and is not an ellipsis (a designed
                     one-line ellipsis like .cv-title is fine).
     overlap       — two visible sibling .card/.wizard-card boxes intersect.
*/
(function () {
  function measure() {
    var problems = [];
    var de = document.documentElement;
    var vw = de.clientWidth;
    var vh = de.clientHeight;

    function sel(el) {
      if (!el || el === document.body || el === de) { return el.tagName.toLowerCase(); }
      var s = el.tagName.toLowerCase();
      if (el.id) { return s + '#' + el.id; }
      var cls = (el.classList || []).length ? '.' + el.classList[0] : '';
      return s + cls;
    }
    function snippet(el) {
      var t = (el.textContent || '').trim().replace(/\s+/g, ' ');
      return t.length > 34 ? t.slice(0, 34) + '…' : t;
    }
    function add(rule, el, detail) {
      problems.push({ rule: rule, sel: sel(el), text: snippet(el), detail: detail });
    }
    function visible(el) {
      var cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') { return null; }
      return cs;
    }
    /* Nearest ancestor-or-self that clips or scrolls in x.
       Returns 'scroll' | 'hidden' | null and the clipper element. */
    function clipX(el) {
      var n = el;
      while (n && n !== document.body) {
        var cs = getComputedStyle(n);
        var ox = cs.overflowX;
        if (ox === 'auto' || ox === 'scroll') { return { kind: 'scroll', el: n }; }
        if (ox === 'hidden' || ox === 'clip') { return { kind: 'hidden', el: n }; }
        n = n.parentElement;
      }
      return null;
    }

    if (de.scrollWidth > vw + 1) {
      problems.push({ rule: 'doc-wider', sel: 'html', text: '',
                      detail: 'document ' + de.scrollWidth + 'px > viewport ' + vw + 'px' });
    }

    var els = document.body.querySelectorAll('*');
    var cards = [];
    var i, el, r, cs;
    for (i = 0; i < els.length; i++) {
      el = els[i];
      cs = visible(el);
      if (!cs) { continue; }
      if (el.classList.contains('vh')) { continue; }  /* screen-reader-only box */
      r = el.getBoundingClientRect();
      if (r.width < 1 && r.height < 1) { continue; }

      var clip = clipX(el.parentElement);
      var inScroller = clip && clip.kind === 'scroll';
      var inHidden = clip && clip.kind === 'hidden';

      if (el.classList.contains('card') || el.classList.contains('wizard-card')) {
        cards.push(el);
      }

      if (!inScroller && !inHidden) {
        if (r.right > vw + 1) {
          add('past-viewport', el, 'right ' + Math.round(r.right) + 'px > viewport ' + vw + 'px');
        } else if (r.left < -1) {
          add('past-viewport', el, 'left ' + Math.round(r.left) + 'px < 0');
        } else {
          /* past its card (only when the card itself fits — else the first rule fired) */
          var card = el.closest ? el.closest('.card, .wizard-card') : null;
          if (card && card !== el) {
            var cr = card.getBoundingClientRect();
            if (r.right > cr.right + 2) {
              add('past-card', el, 'right ' + Math.round(r.right) + 'px > card ' + Math.round(cr.right) + 'px');
            }
          }
        }
      }

      /* the hidden/clip container itself: is it cutting content off? */
      if (cs.overflowX === 'hidden' || cs.overflowX === 'clip') {
        var ellipsis = cs.textOverflow === 'ellipsis';
        if (!ellipsis && el.scrollWidth > el.clientWidth + 2) {
          add('clipped', el, 'scrollWidth ' + el.scrollWidth + ' > clientWidth ' + el.clientWidth);
        }
      }
    }

    /* sibling card overlap */
    for (i = 0; i < cards.length; i++) {
      for (var j = i + 1; j < cards.length; j++) {
        var a = cards[i], b = cards[j];
        if (a.parentNode !== b.parentNode) { continue; }
        var ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        var ox = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
        var oy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
        if (ox > 2 && oy > 2) {
          add('overlap', a, 'overlaps ' + sel(b) + ' by ' + Math.round(ox) + 'x' + Math.round(oy) + 'px');
        }
      }
    }

    return { url: location.pathname + location.search, vw: vw, vh: vh,
             ok: problems.length === 0, problems: problems };
  }

  function write() {
    var old = document.getElementById('layoutcheck');
    if (old) { old.parentNode.removeChild(old); }
    var tag = document.createElement('script');
    tag.type = 'application/json';
    tag.id = 'layoutcheck';
    /* '</' can never appear in this JSON (selectors/text are names), but be safe */
    tag.textContent = JSON.stringify(measure()).replace(/</g, '\\u003c');
    document.body.appendChild(tag);
  }

  /* After load + one beat: local images (logos) settle; virtual-time-budget in the
     check fast-forwards the timer, so the verdict is always in the dump. */
  if (document.readyState === 'complete') {
    setTimeout(write, 250);
  } else {
    window.addEventListener('load', function () { setTimeout(write, 250); });
  }
})();
