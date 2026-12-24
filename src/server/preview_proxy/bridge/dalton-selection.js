// @ts-check
// DALTON-HOOK(selection-bounds): Safari fills a selection of several lines out
// to the nearest positioned box, which in a page with a centered column is the
// window's own edges. While text is selected, the block holding the whole
// selection is that box. Set only then, since it also moves what the page
// positions absolutely inside it.

/** @type {HTMLElement | null} */
var selectionBox = null;

function isSafari() {
  return !!(window.CSS && CSS.supports
    && CSS.supports('hanging-punctuation', 'first') && CSS.supports('font', '-apple-system-body'));
}

/** @returns {HTMLElement | null} */
function selectionBlock() {
  var sel = window.getSelection ? window.getSelection() : null;
  if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
  var node = /** @type {Node | null} */ (sel.getRangeAt(0).commonAncestorContainer);
  for (; node && node !== document.body && node !== document.documentElement; node = node.parentNode) {
    if (!(node instanceof HTMLElement)) continue;
    var display = getComputedStyle(node).display;
    if (display !== 'contents' && !/^(inline|table)/.test(display)) return node;
  }
  return null;
}

function boundSelection() {
  var block = selectionBlock();
  if (block === selectionBox) return;
  if (selectionBox) selectionBox.style.removeProperty('position');
  selectionBox = null;
  if (block && !block.style.position && getComputedStyle(block).position === 'static') {
    block.style.position = 'relative';
    selectionBox = block;
  }
}

if (isSafari()) document.addEventListener('selectionchange', boundSelection);
