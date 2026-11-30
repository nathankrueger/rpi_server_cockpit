"""
Dialog chrome never scrolls: in every dialog the body is the one vertical
scroll region. A tab strip scrolls sideways (only when its tabs don't fit) and
never vertically, and no header / tab strip / toolbar / footer is squeezed
below its natural height in a short dialog.

Regression: `.settings-tabs` has `overflow-x: auto`, which forces
`overflow-y: auto`, and a scroll container's flex min-height is 0 — so in a
height-constrained Settings dialog the tab strip shrank and became a little
vertical scroller of its own, detached from the panel under it.

Real templates in headless Chromium (the test_sortable harness), every
`.modal` opened in turn at phone and desktop widths, short and tall windows.
"""
import pathlib
import shutil

import pytest

from tests.test_sortable import _render, _run, _assert_all, SENSOR_SEED

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

TEST = r"""
const modals = Array.from(document.querySelectorAll('.modal')).filter(m => m.querySelector(':scope > .modal-content'));
check('found dialogs', modals.length >= 2, modals.map(m => m.id));
for (const modal of modals) {
  // Fill a body so the dialog is as tall as it can get (worst case for squeezing)
  const body = modal.querySelector('.modal-body');
  const filler = document.createElement('div');
  filler.style.height = '3000px';
  filler.style.flex = 'none';
  if (body) body.appendChild(filler);
  Cockpit.openModal(modal);
  if (modal.id === 'settingsModal') {
    const tabs = modal.querySelectorAll('.settings-tabs [role="tab"]');
    if (tabs.length) Cockpit.openSettings(tabs[tabs.length - 1].dataset.tab);
  }
  await wait(350);
  const content = modal.querySelector(':scope > .modal-content');
  const bad = Array.from(content.children).filter(el => !el.classList.contains('modal-body') && !el.hidden &&
      getComputedStyle(el).display !== 'none').map(el => {
    const cs = getComputedStyle(el);
    return {cls: el.className, h: el.clientHeight, sh: el.scrollHeight, oy: cs.overflowY};
  }).filter(r => r.sh > r.h + 1 && r.oy !== 'visible' && r.oy !== 'hidden' && r.oy !== 'clip');
  check(`${modal.id}: no chrome scrolls vertically`, bad.length === 0, bad);
  content.querySelectorAll(':scope > .settings-tabs').forEach(strip => {
    const cs = getComputedStyle(strip);
    const tab = strip.querySelector('[role="tab"]');
    check(`${modal.id}: tab strip scrolls only sideways, at full height`,
      cs.overflowY === 'hidden' && /auto|scroll/.test(cs.overflowX) && (!tab || strip.clientHeight >= tab.offsetHeight),
      {oy: cs.overflowY, ox: cs.overflowX, h: strip.clientHeight, tab: tab && tab.offsetHeight});
  });
  if (body) {
    check(`${modal.id}: the body is the vertical scroller`, body.scrollHeight > body.clientHeight &&
      /auto|scroll/.test(getComputedStyle(body).overflowY), {h: body.clientHeight, sh: body.scrollHeight});
    filler.remove();
  }
  Cockpit.closeModal(modal);
  await wait(300);
}
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('template', ['index.html', 'monitor.html', 'charts.html'])
@pytest.mark.parametrize('size', [(500, 560), (500, 1000), (1240, 520)])
def test_dialog_chrome_never_scrolls(tmp_path, template, size):
    page = _render(template, SENSOR_SEED, TEST, tmp_path)
    _assert_all(_run(page, *size))
