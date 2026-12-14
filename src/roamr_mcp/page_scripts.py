# ruff: noqa: E501, RUF001 - the JavaScript source must stay byte-identical
"""Page-side scripts injected into the page to inspect and interact with it.

``DESCRIBE`` is the JS ``describe`` arrow function, ``COLLECT_FN`` the ``collect``
function and ``CONTROLS`` the selector string. They must stay byte-identical to
the originals (apart from what Python string literals require) so the CDP
evaluation behaves consistently. Any change there has to be reflected here.

``COLLECT`` is the expression actually evaluated in the page: it inlines both
functions and the JSON-encoded selector, exactly like the template literal
``(${collect})(${describe}, ${JSON.stringify(CONTROLS)})``.
"""

import json

# ``describe`` is the arrow function source only (the ``const describe = `` prefix
# and the trailing ``;`` of the statement are not part of the function).
DESCRIBE = """element => {
  const role = element.getAttribute('role');
  const checkable = element.matches('input[type=checkbox],input[type=radio]') || ['switch', 'checkbox', 'radio'].includes(role);
  const byId = (element.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => id && element.ownerDocument.getElementById(id)?.innerText).filter(Boolean).join(' ');
  // Icon-Zeichen aus Webfonts (Unicode Private Use Area) tragen keine Bedeutung und kosten nur Tokens.
  // Gleiche Regel wie stripIcons; hier eingebettet, weil describe im Browser läuft und keine Modulvariablen sieht.
  const clean = text => text.replace(/[\\uE000-\\uF8FF\\u{F0000}-\\u{FFFFD}\\u{100000}-\\u{10FFFD}]/gu, '').trim();
  const label = clean(element.getAttribute('aria-label') || byId || element.labels?.[0]?.innerText || element.innerText || element.getAttribute('placeholder') || element.title || '').slice(0, 180);
  // Schalter und unbeschriftete Elemente: Text der nächsten umgebenden Zeile als Kontext,
  // weil Beschriftungen wie aria-label="Switch" (Cloudflare) nichts über die Einstellung sagen.
  let context;
  if (!label || checkable) for (let node = element.parentElement, depth = 0; node && depth < 6; node = node.parentElement, depth++) {
    const text = clean(node.innerText || '');
    if (text) { context = text.replace(/\\s+/g, ' ').slice(0, 180); break; }
  }
  return {
    tag: element.tagName.toLowerCase(),
    label,
    type: element.getAttribute('type'),
    ...(role ? { role } : {}),
    ...(context ? { context } : {}),
    ...(checkable ? { checked: element.matches('input') ? element.checked : element.getAttribute('aria-checked') === 'true' } : {}),
    value: element.matches('input:not([type=password]):not([type=hidden]):not([type=file]):not([type=checkbox]):not([type=radio]),textarea,select') ? element.value.slice(0, 250) : undefined,
  };
}"""

# ``collect`` is the arrow function source only, as above.
COLLECT_FN = """(describe, selector) => {
  const shown = e => {
    const style = getComputedStyle(e); const rect = e.getBoundingClientRect();
    return e.checkVisibility() && style.visibility === 'visible' && rect.width > 0 && rect.height > 0;
  };
  const elements = []; const items = [];
  for (const e of document.querySelectorAll(selector)) {
    if (!shown(e) && !e.matches('input[type=file]')) continue;
    // UI-Bibliotheken (Base UI, Radix) spiegeln einen Schalter in ein verstecktes 1×1-Eingabefeld; nur den echten Schalter liefern.
    if (e.matches('input[type=checkbox],input[type=radio]') && e.parentElement?.querySelector('[role=switch],[role=checkbox],[role=radio]')) continue;
    elements.push(e); items.push(describe(e));
  }
  return { href: location.href, text: document.body?.innerText ?? '', elements, items };
}"""

CONTROLS = "button,a[href],input:not([type=hidden]),textarea,select,summary,[role=button],[role=radio],[role=checkbox],[role=switch],[role=tab],[role=menuitem],[contenteditable=true]"

COLLECT = f"({COLLECT_FN})({DESCRIBE}, {json.dumps(CONTROLS)})"

# Python-only addition (not in the JS original):
# serializes the live DOM with hidden/password input values removed.
SOURCE = """(() => {
  const clone = document.documentElement.cloneNode(true);
  for (const input of clone.querySelectorAll('input[type=hidden],input[type=password]')) {
    input.removeAttribute('value');
  }
  return { href: location.href, html: clone.outerHTML };
})()"""

# Visible-text extractor (best effort, flag-only signal, never a security boundary).
# Rebuilds innerText-like text from the composed tree without mutating the page and
# reports the text that CSS tricks hide. Runs in an isolated world when possible.
VISIBLE_TEXT = r"""(() => {
  const MAX_ELEMENTS = 20000, MAX_MS = 300, SAMPLE_CAP = 50000;
  const MIN_PX = 1, FONT_MIN = 2, CONTRAST_MIN = 1.05;
  const t0 = performance.now();
  const result = { href: location.href, docId: performance.timeOrigin, text: '', hiddenTextRemoved: 0, hiddenSrOnly: 0, hiddenSample: '', detectionCapped: false };
  const body = document.body;
  if (!body) return result;
  const de = document.documentElement;
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'INPUT', 'TEXTAREA', 'HEAD', 'TITLE', 'META', 'LINK', 'SVG', 'CANVAS', 'IFRAME', 'OBJECT', 'EMBED', 'VIDEO', 'AUDIO']);
  const DEG_BLOCK = new Set(['DIV', 'P', 'LI', 'UL', 'OL', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'SECTION', 'ARTICLE', 'HEADER', 'FOOTER', 'NAV', 'MAIN', 'ASIDE', 'TABLE', 'TR', 'PRE', 'BLOCKQUOTE', 'FORM', 'FIELDSET', 'FIGURE', 'FIGCAPTION', 'DL', 'DT', 'DD', 'HR', 'ADDRESS', 'DETAILS', 'SUMMARY', 'OPTION']);
  const hasCV = typeof body.checkVisibility === 'function';
  const WS = /[ \t\n\r\f]+/g;
  const sx = window.scrollX, sy = window.scrollY;
  const DR = Math.max(de.scrollWidth, body.scrollWidth), DH = Math.max(de.scrollHeight, body.scrollHeight);
  const DL = getComputedStyle(de).direction === 'rtl' ? -DR : 0;
  const range = document.createRange();
  let count = 0, capped = false, pending = 0;
  const pieces = [];
  const lastChar = () => { const p = pieces[pieces.length - 1]; return p ? p[p.length - 1] : ''; };
  const trimTail = () => {
    while (pieces.length) {
      const s = pieces[pieces.length - 1].replace(/ +$/, '');
      if (s === '') { pieces.pop(); continue; }
      pieces[pieces.length - 1] = s;
      break;
    }
  };
  const flush = () => {
    if (pending > 0 && pieces.length) { trimTail(); pieces.push('\n'.repeat(pending)); }
    pending = 0;
  };
  const emit = (s, collapse) => {
    if (collapse && s[0] === ' ') {
      const l = lastChar();
      if (!pieces.length || pending > 0 || l === '\n' || l === '\t' || l === ' ') s = s.slice(1);
    }
    if (!s) return;
    flush();
    pieces.push(s);
  };
  // Colors
  const clamp01 = v => Math.min(1, Math.max(0, v));
  const parseColor = s => {
    if (!s) return null;
    let m = /^rgba?\(\s*([\d.]+)(%?)[\s,]+([\d.]+)(%?)[\s,]+([\d.]+)(%?)\s*(?:[,/]\s*([\d.]+%?))?\s*\)$/i.exec(s);
    if (m) {
      const ch = (v, p) => p ? parseFloat(v) * 2.55 : parseFloat(v);
      const a = m[7] === undefined ? 1 : (m[7].endsWith('%') ? parseFloat(m[7]) / 100 : parseFloat(m[7]));
      return [ch(m[1], m[2]), ch(m[3], m[4]), ch(m[5], m[6]), clamp01(a)];
    }
    m = /^color\(\s*srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*(?:\/\s*([\d.]+%?))?\s*\)$/i.exec(s);
    if (m) {
      const a = m[4] === undefined ? 1 : (m[4].endsWith('%') ? parseFloat(m[4]) / 100 : parseFloat(m[4]));
      return [parseFloat(m[1]) * 255, parseFloat(m[2]) * 255, parseFloat(m[3]) * 255, clamp01(a)];
    }
    return null;
  };
  const over = (c, b) => { const a = c[3]; return [c[0] * a + b[0] * (1 - a), c[1] * a + b[1] * (1 - a), c[2] * a + b[2] * (1 - a), 1]; };
  const lum = c => {
    const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
  };
  const parentOf = e => e.assignedSlot || e.parentElement || (e.parentNode && e.parentNode.host) || null;
  const bgCache = new Map();
  const rootBase = (getComputedStyle(de).colorScheme || '').includes('dark') ? null : [255, 255, 255, 1];
  // Opaque background behind an element, or null when it cannot be resolved.
  const bgOf = start => {
    const chain = [];
    let e = start, base = rootBase;
    while (e) {
      if (bgCache.has(e)) { base = bgCache.get(e); break; }
      chain.push(e);
      e = parentOf(e);
    }
    for (let i = chain.length - 1; i >= 0; i--) {
      const s = getComputedStyle(chain[i]);
      if (s.backgroundImage !== 'none') base = null;
      else {
        const c = parseColor(s.backgroundColor);
        if (!c) base = null;
        else if (c[3] >= 1) base = c;
        else if (c[3] > 0) base = base ? over(c, base) : null;
      }
      bgCache.set(chain[i], base);
    }
    return base;
  };
  // Clip geometry (viewport coordinates)
  const intersect = (a, b, abs) => {
    if (!a) return { left: b.left, top: b.top, right: b.right, bottom: b.bottom, abs };
    const r = { left: Math.max(a.left, b.left), top: Math.max(a.top, b.top), right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom), abs };
    if (r.left === a.left && r.top === a.top && r.right === a.right && r.bottom === a.bottom) return a;
    return r;
  };
  const len = (tok, ref) => tok.endsWith('%') ? parseFloat(tok) * ref / 100 : (/^-?[\d.]+(px)?$/.test(tok) ? parseFloat(tok) : NaN);
  const clipPathBox = (cp, B) => {
    let m = /^inset\((.*)\)$/.exec(cp);
    if (m) {
      const v = m[1].split(/\s+round\s+/)[0].trim().split(/\s+/);
      if (v.length < 1 || v.length > 4) return null;
      const [t, r, b, l] = v.length === 1 ? [v[0], v[0], v[0], v[0]] : v.length === 2 ? [v[0], v[1], v[0], v[1]] : v.length === 3 ? [v[0], v[1], v[2], v[1]] : v;
      const T = len(t, B.height), R = len(r, B.width), Bo = len(b, B.height), L = len(l, B.width);
      if ([T, R, Bo, L].some(Number.isNaN)) return null;
      return { left: B.left + L, top: B.top + T, right: B.right - R, bottom: B.bottom - Bo };
    }
    if (/^(?:circle|ellipse)\(\s*0(?:px|%)?(?=[\s)])/.test(cp)) return { left: B.left, top: B.top, right: B.left, bottom: B.top };
    m = /^polygon\((.*)\)$/.exec(cp);
    if (m) {
      const pts = m[1].replace(/^\s*(?:nonzero|evenodd)\s*,/, '').split(',').map(p => p.trim().split(/\s+/));
      if (!pts.length || pts.some(p => p.length !== 2)) return null;
      const xs = pts.map(p => len(p[0], B.width)), ys = pts.map(p => len(p[1], B.height));
      if (xs.some(Number.isNaN) || ys.some(Number.isNaN)) return null;
      const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
      if (x1 - x0 <= MIN_PX || y1 - y0 <= MIN_PX) return { left: B.left + x0, top: B.top + y0, right: B.left + x1, bottom: B.top + y1 };
    }
    return null;
  };
  const childState = (el, st, cl) => {
    let B = null;
    const box = () => B || (B = el.getBoundingClientRect());
    const pos = st.position, absPos = pos === 'absolute' || pos === 'fixed';
    let cs = cl.cs;
    if (pos === 'fixed') cs = null; else if (pos === 'absolute') cs = cl.csPos;
    const clips = v => v === 'hidden' || v === 'clip';
    // Overflow on body/html propagates to the viewport, not to the element box.
    if ((clips(st.overflowX) || clips(st.overflowY)) && el !== body && el !== de) cs = intersect(cs, box(), absPos);
    if (absPos && st.clip && st.clip !== 'auto') {
      const m = /^rect\(\s*(-?[\d.]+)(?:px)?[\s,]+(-?[\d.]+)(?:px)?[\s,]+(-?[\d.]+)(?:px)?[\s,]+(-?[\d.]+)(?:px)?\s*\)$/.exec(st.clip);
      if (m) {
        const b = box(), [t, r, bo, l] = m.slice(1).map(parseFloat);
        cs = intersect(cs, { left: b.left + l, top: b.top + t, right: b.left + r, bottom: b.top + bo }, true);
      }
    }
    if (st.clipPath && st.clipPath !== 'none') {
      const cb = clipPathBox(st.clipPath, box());
      if (cb) cs = intersect(cs, cb, absPos);
    }
    const positioned = pos !== 'static' || (st.transform && st.transform !== 'none');
    return { cs, csPos: positioned ? cs : cl.csPos };
  };
  // Hidden decision for a text node: null (visible), 'silent' (not shown, not counted) or { sr }.
  const judge = (n, owner, st, cl) => {
    range.selectNodeContents(n);
    const rects = Array.from(range.getClientRects());
    if (!rects.length) return 'silent';
    if (hasCV) {
      if (!owner.checkVisibility({ visibilityProperty: true, checkVisibilityCSS: true })) return 'silent';
      if (!owner.checkVisibility({ opacityProperty: true, checkOpacity: true })) return { sr: false };
    }
    if (parseFloat(st.fontSize) < FONT_MIN) return { sr: false };
    const color = parseColor(st.webkitTextFillColor || st.color);
    if (color && color[3] === 0) return { sr: false };
    const cs = cl.cs;
    if (cs && rects.every(r => Math.min(r.right, cs.right) - Math.max(r.left, cs.left) <= MIN_PX || Math.min(r.bottom, cs.bottom) - Math.max(r.top, cs.top) <= MIN_PX)) return { sr: cs.abs };
    if (rects.every(r => r.width <= MIN_PX || r.height <= MIN_PX)) return { sr: cs ? cs.abs : (st.position === 'absolute' || st.position === 'fixed') };
    if (rects.every(r => r.right + sx <= DL || r.left + sx >= DR || r.bottom + sy <= 0 || r.top + sy >= DH)) return { sr: false };
    if (!st.display.startsWith('inline') && rects.length === 1 && rects[0].width > 0) {
      const ob = owner.getBoundingClientRect(), ti = st.textIndent;
      const t = ti.endsWith('%') ? parseFloat(ti) * ob.width / 100 : parseFloat(ti);
      if (Number.isFinite(t) && t !== 0 && Math.abs(t) >= ob.width) return { sr: false };
    }
    if (color) {
      const bg = bgOf(owner);
      if (bg) {
        const fg = color[3] < 1 ? over(color, bg) : color;
        const a = lum(fg), b = lum(bg);
        if ((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) < CONTRAST_MIN) return { sr: false };
      }
    }
    return null;
  };
  const visitText = (n, cl) => {
    const data = n.data;
    const owner = n.parentElement || (n.parentNode && n.parentNode.host) || null;
    if (!owner || !data) return;
    const blank = /^[ \t\n\r\f]*$/.test(data);
    if (capped) {
      const pre = !!owner.closest('pre');
      emit(pre ? data : data.replace(WS, ' '), !pre);
      return;
    }
    const st = getComputedStyle(owner);
    let s = data;
    if (!blank) {
      const verdict = judge(n, owner, st, cl);
      if (verdict === 'silent') return;
      if (verdict) {
        const run = data.replace(/\s+/g, ' ').trim();
        if (!run) return;
        result.hiddenTextRemoved += run.length;
        if (verdict.sr) result.hiddenSrOnly += run.length;
        if (result.hiddenSample.length < SAMPLE_CAP) result.hiddenSample = (result.hiddenSample + run + '\n').slice(0, SAMPLE_CAP);
        return;
      }
    }
    const ws = st.whiteSpace;
    const collapse = ws === 'normal' || ws === 'nowrap';
    if (collapse) s = s.replace(WS, ' ');
    else if (ws === 'pre-line') s = s.replace(/[ \t\r\f]+/g, ' ');
    const tt = st.textTransform;
    if (tt === 'uppercase') s = s.toUpperCase();
    else if (tt === 'lowercase') s = s.toLowerCase();
    else if (tt === 'capitalize') s = s.replace(/(^|\s)(\S)/g, (m, a, b) => a + b.toUpperCase());
    emit(s, collapse || ws === 'pre-line');
  };
  const root = { cs: null, csPos: null };
  const stack = [[body, root]];
  while (stack.length) {
    const it = stack.pop();
    if (typeof it === 'function') { it(); continue; }
    const [n, cl] = it;
    if (n.nodeType === 3) { visitText(n, cl); continue; }
    if (n.nodeType !== 1) continue;
    const el = n, tag = el.localName.toUpperCase();
    if (SKIP.has(tag)) continue;
    count++;
    if (!capped && (count > MAX_ELEMENTS || ((count & 63) === 0 && performance.now() - t0 > MAX_MS))) capped = true;
    const st = capped ? null : getComputedStyle(el);
    const disp = st ? st.display : '';
    const cv = hasCV ? el.checkVisibility() : true;
    if (!cv && (capped ? tag !== 'SLOT' : disp !== 'contents')) continue;
    if (tag === 'BR') { flush(); trimTail(); pieces.push('\n'); continue; }
    let before = 0, after = 0, tab = false;
    if (capped) {
      if (DEG_BLOCK.has(tag)) before = after = tag === 'P' ? 2 : 1;
      else if (tag === 'TD' || tag === 'TH') tab = !!el.nextElementSibling;
    } else if (disp.startsWith('inline') || disp === 'contents') {
      // no break
    } else if (tag === 'P') before = after = 2;
    else if (disp === 'table-cell') { const nx = el.nextElementSibling; tab = !!nx && getComputedStyle(nx).display === 'table-cell'; }
    else if (disp === 'table-row') after = 1;
    else before = after = 1;
    if (before > pending) pending = before;
    stack.push(() => {
      if (after > pending) pending = after;
      if (tab && pieces.length) { pending = 0; trimTail(); pieces.push('\t'); }
    });
    const child = capped || disp === 'contents' ? cl : childState(el, st, cl);
    let kids;
    if (el.shadowRoot) kids = el.shadowRoot.childNodes;
    else if (tag === 'SLOT') { const a = el.assignedNodes({ flatten: true }); kids = a.length ? a : el.childNodes; }
    else kids = el.childNodes;
    for (let i = kids.length - 1; i >= 0; i--) stack.push([kids[i], child]);
  }
  result.text = pieces.join('').replace(/[ \t\n\r\f]+$/, '').replace(/^\n+/, '');
  result.hiddenSample = result.hiddenSample.replace(/\n$/, '');
  result.detectionCapped = capped;
  return result;
})()"""

# Best-effort "is this field sensitive" probe. ``__LOCATOR__`` is replaced with a JSON string (the value of a
# temporary ``data-roamr-probe`` attribute) or ``null`` (check the focused element). Returns a boolean.
SENSITIVE_FOCUS = r"""((locator) => {
  const deepActive = doc => {
    let el = null;
    try { el = doc.activeElement; } catch (e) { return null; }
    for (let i = 0; i < 32 && el; i++) {
      const tag = el.tagName ? String(el.tagName).toLowerCase() : '';
      try {
        if (el.shadowRoot && el.shadowRoot.activeElement) { el = el.shadowRoot.activeElement; continue; }
        if (tag === 'iframe') {
          let innerDoc;
          try { innerDoc = el.contentDocument; } catch (e) { return true; }
          if (!innerDoc) return true;
          const inner = innerDoc.activeElement;
          if (!inner) return el;
          el = inner;
          continue;
        }
      } catch (e) { return el; }
      break;
    }
    return el;
  };
  const find = (root, depth) => {
    if (depth > 8) return null;
    try {
      const hit = root.querySelector('[data-roamr-probe=' + JSON.stringify(locator) + ']');
      if (hit) return hit;
      for (const node of root.querySelectorAll('*')) {
        try {
          if (node.shadowRoot) { const f = find(node.shadowRoot, depth + 1); if (f) return f; }
          if (node.tagName.toLowerCase() === 'iframe' && node.contentDocument) { const f = find(node.contentDocument, depth + 1); if (f) return f; }
        } catch (e) {}
      }
    } catch (e) {}
    return null;
  };
  let el = null;
  try { el = locator === null ? deepActive(document) : find(document, 0); } catch (e) { return false; }
  if (el === true) return true;
  if (!el) return false;
  try {
    const tag = (el.tagName || '').toLowerCase();
    if (tag !== 'input' && tag !== 'select') return false;
    const attr = name => (el.getAttribute(name) || '').toLowerCase();
    if (attr('type') === 'password') return true;
    const tokens = attr('autocomplete').split(/\s+/).filter(Boolean);
    if (tokens.some(t => t === 'current-password' || t === 'new-password' || t === 'one-time-code' || t.startsWith('cc-'))) return true;
    const pattern = /(cardnumber|cardnum|cardno|ccnumber|ccnum|ccno|cvv|cvc|securitycode|cardcode|expiry|expiration|expdate|iban|password|passwd|passcode)/;
    return ['name', 'id', 'autocomplete'].some(name => pattern.test(attr(name).replace(/[^a-z0-9]+/g, '')));
  } catch (e) { return false; }
})(__LOCATOR__)"""

# Search-result extractor (best effort, flag-only; hidden results are dropped, not a security boundary).
# Read-only: no network, no navigation, no page mutation. Never throws; returns ``results: []`` on error.
# Evaluated on the main frame in an isolated world. A later step intersects the strings with the visible text.
SEARCH_RESULTS = r"""(() => {
  const out = { href: location.href, docId: performance.timeOrigin, results: [] };
  try {
    const MAX_FALLBACK = 30, MAX_RESULTS = 100, MAX_TITLE = 300, MAX_SNIPPET = 500, MAX_URL = 2048;
    const host = location.hostname.toLowerCase(), path = location.pathname.replace(/\/+$/, '') || '/';
    const sx = window.scrollX, sy = window.scrollY;
    const de = document.documentElement, body = document.body;
    if (!body) return out;
    const DW = Math.max(de.scrollWidth, body.scrollWidth), DH = Math.max(de.scrollHeight, body.scrollHeight);
    const collapse = s => String(s || '').replace(/\s+/g, ' ').trim();
    let engine = null;
    if (host === 'search.brave.com' && path === '/search') engine = 'brave';
    else if ((host === 'duckduckgo.com' && path === '/') || (host === 'html.duckduckgo.com' && path === '/html')) engine = 'ddg';
    else if (/^(?:www\.)?google\.[a-z]+(?:\.[a-z]+)?$/.test(host) && path === '/search') engine = 'google';
    else if (host === 'www.bing.com' && path === '/search') engine = 'bing';
    else if (host === 'search.yahoo.com' && path === '/search') engine = 'yahoo';
    // Per engine: result container selector and the title-link selectors tried in order inside it.
    const SPECS = {
      brave: [{ c: '#results .snippet[data-type="web"], #results div.snippet', l: ['a[href].heading', 'a[href]'] }],
      ddg: [
        { c: 'article[data-testid="result"]', l: ['a[data-testid="result-title-a"]', 'h2 a[href]'] },
        { c: '.result, .web-result', l: ['a.result__a', 'h2 a[href]'] },
      ],
      google: [{ c: '#search div.g, #rso div.g, #search div[data-hveid][data-ved]', l: ['a[href]:has(h3)', 'h3 a[href]'] }],
      bing: [{ c: '#b_results > li.b_algo', l: ['h2 a[href]'] }],
      yahoo: [{ c: '#web li, div.algo, div.dd.algo', l: ['h3 a[href]', 'a[href]'] }],
    };
    const hasCV = typeof body.checkVisibility === 'function';
    const shown = e => {
      try {
        if (hasCV && !e.checkVisibility({ visibilityProperty: true, checkVisibilityCSS: true, opacityProperty: true, checkOpacity: true })) return false;
        const st = getComputedStyle(e);
        if (st.display === 'none' || st.visibility !== 'visible' || parseFloat(st.opacity) < 0.05) return false;
        const r = e.getBoundingClientRect();
        if (r.width < 2 || r.height < 2) return false;
        if (r.right + sx <= 0 || r.bottom + sy <= 0 || r.left + sx >= DW || r.top + sy >= DH) return false;
        return true;
      } catch (e2) { return false; }
    };
    const absUrl = href => {
      try {
        const u = new URL(href, location.href);
        if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
        const s = u.href;
        return s.length <= MAX_URL ? s : null;
      } catch (e) { return null; }
    };
    const titleOf = a => {
      const h = a.matches('h1,h2,h3,h4,h5,h6') ? a : a.querySelector('h1,h2,h3,h4,h5,h6');
      return collapse((h && h.innerText) || a.innerText || a.textContent).slice(0, MAX_TITLE);
    };
    const snippetOf = (container, title) => {
      if (!container) return '';
      let text = collapse(container.innerText || container.textContent);
      if (title) { const i = text.indexOf(title); if (i >= 0) text = text.slice(0, i) + ' ' + text.slice(i + title.length); }
      return collapse(text).slice(0, MAX_SNIPPET);
    };
    const seen = new Set();
    const add = (a, container, given) => {
      if (out.results.length >= MAX_RESULTS) return false;
      const url = absUrl(a.getAttribute('href'));
      if (!url || seen.has(url)) return true;
      const title = given || titleOf(a);
      if (!title) return true;
      if (!shown(a) || (container && !shown(container))) return true;
      seen.add(url);
      out.results.push({ title, url, snippet: snippetOf(container, title) });
      return true;
    };
    for (const spec of (engine ? SPECS[engine] : [])) {
      let containers = [];
      try { containers = Array.from(document.querySelectorAll(spec.c)); } catch (e) {}
      for (const c of containers) {
        let a = null;
        for (const sel of spec.l) { try { a = c.querySelector(sel); } catch (e) { a = null; } if (a) break; }
        if (a) add(a, c);
      }
    }
    if (!out.results.length) {
      let n = 0;
      // Internal links (own host, /go/, settings, vertical tabs, altered-query) never reach the candidate budget.
      const WRAP = /^\/(?:url|l|ck\/a)\/?$/;
      const INTERNAL = /^\/(?:go\/|settings|images|videos)/;
      const internal = a => {
        try {
          const u = new URL(a.getAttribute('href'), location.href);
          if (u.hostname.toLowerCase() !== host) return false;
          if (INTERNAL.test(u.pathname) || /alteredQuery/i.test(u.search)) return true;
          return !WRAP.test(u.pathname);
        } catch (e) { return true; }
      };
      // Fallback title: heading text, else the anchor's first non-empty line (breadcrumb/URL lines follow it).
      const fbTitle = a => {
        const h = a.matches('h1,h2,h3,h4,h5,h6') ? a : a.querySelector('h1,h2,h3,h4,h5,h6');
        if (h && h.innerText) return collapse(h.innerText).slice(0, MAX_TITLE);
        const lines = String(a.innerText || a.textContent || '').split(/\n+/).map(collapse).filter(Boolean);
        return (lines[0] || '').slice(0, MAX_TITLE);
      };
      for (const a of document.querySelectorAll('a[href]')) {
        if (n >= MAX_FALLBACK) break;
        if (internal(a)) continue;
        const label = fbTitle(a);
        if (label.replace(/[^\p{L}\p{N}]/gu, '').length < 8) continue;
        let c = a.parentElement;
        for (let d = 0; c && d < 4; d++, c = c.parentElement) {
          if (collapse(c.innerText).length > label.length + 20 || c.matches('li,article,section')) break;
        }
        const before = out.results.length;
        add(a, c, label);
        if (out.results.length > before) n++;
      }
    }
  } catch (e) { out.results = []; }
  return out;
})()"""
