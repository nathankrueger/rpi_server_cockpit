"""
Make headless Chromium clamp the scroll position the way iOS WebKit does,
for the no-jump tests (Monitor, Dashboard, Charts).

On the phone, a refresh that empties a container and refills it in the same
task moves a reader at the bottom of the page: the scroll position is clamped
to the page's momentarily shorter height, and stays there once the content is
back (2026-12-20: every Monitor report landed at exactly y=1480, the bottom
of the page minus the Claude card's rows, in the task that rebuilt them; the
page's height before and after was the same). Chromium only lays out when
something asks, so a clear-then-refill never moved anything in these tests.
CLAMP_LIKE_WEBKIT asks after every removal; insert it into a test's script
before it scrolls to the bottom.
"""

CLAMP_LIKE_WEBKIT = r"""
{
  const settle = () => { void document.documentElement.scrollHeight; void scrollY; };
  for (const [proto, name] of [[Node.prototype, 'removeChild'], [Node.prototype, 'replaceChild'], [Element.prototype, 'remove'],
                               [Element.prototype, 'replaceChildren'], [CharacterData.prototype, 'remove']]) {
    const orig = proto[name];
    proto[name] = function (...args) { const r = orig.apply(this, args); settle(); return r; };
  }
  // innerHTML = / textContent = on an element with element children: empty it first, then lay out
  for (const [proto, prop] of [[Element.prototype, 'innerHTML'], [Node.prototype, 'textContent']]) {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    Object.defineProperty(proto, prop, {configurable: true, get: d.get, set(v) {
      if (this.nodeType === 1 && this.firstElementChild) { while (this.firstChild) this.removeChild(this.firstChild); }
      d.set.call(this, v);
      settle();
    }});
  }
}
"""
