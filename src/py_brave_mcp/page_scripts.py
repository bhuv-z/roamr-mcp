# ruff: noqa: E501, RUF001 - the JavaScript source must stay byte-identical to brave-mcp
"""Page-side scripts copied verbatim from brave-mcp/src/browser.mjs.

``DESCRIBE`` is the JS ``describe`` arrow function, ``COLLECT_FN`` the ``collect``
function and ``CONTROLS`` the selector string. They must stay byte-identical to
the originals (apart from what Python string literals require) so the CDP
evaluation behaves exactly like the Node server. Any change there has to be
reflected here.

``COLLECT`` is the expression actually evaluated in the page: it inlines both
functions and the JSON-encoded selector, exactly like the Node template literal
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

# Python-only addition (NOT from the Node original brave-mcp/src/browser.mjs):
# serializes the live DOM with hidden/password input values removed.
SOURCE = """(() => {
  const clone = document.documentElement.cloneNode(true);
  for (const input of clone.querySelectorAll('input[type=hidden],input[type=password]')) {
    input.removeAttribute('value');
  }
  return { href: location.href, html: clone.outerHTML };
})()"""
