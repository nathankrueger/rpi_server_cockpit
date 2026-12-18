"""
The media player's rate-limited volume slider (setupVolumeSlew in
static/dashboard.js) on the REAL dashboard template in headless Chromium,
with the library browser test's stubbed fetch and fake socket.io.

While dragging, the thumb stays where the finger put it and the volume (fill,
label, POSTs) climbs toward it by at most `volume_max_step` per tick; a status
from the player can't move the thumb. On release the climb stops and the thumb
flies back to the real volume over ~0.5 s, eased out (not a jump), aimed at
the live value, so a status arriving mid-flight steers the landing. Grabbing
it mid-flight stops the flight; a release off the slider still ends the drag;
reduced motion lands at once.

requestAnimationFrame doesn't run under --virtual-time-budget, so the page's
rAF is a 16 ms timer here (timers and performance.now() follow virtual time).
"""
import shutil

import pytest

from tests.test_media_library_ui import _render
from tests.test_sortable import _run, _assert_all

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

RAF = """
<script>
window.requestAnimationFrame = fn => setTimeout(() => fn(performance.now()), 16);
window.cancelAnimationFrame = id => clearTimeout(id);
</script>
"""

TEST = r"""
const $ = id => document.getElementById(id);
const sl = $('device-stereo-volume');
const lab = $('device-stereo-vol-val');
const MAX = 60;
const volPosts = () => window.__posts.filter(p => p.path.endsWith('/command') && p.body.action === 'volume')
  .map(p => p.body.value);
const pct = v => (v / MAX * 100).toFixed(2) + '%';
const prop = n => sl.style.getPropertyValue(n);
const status = vol => window.__emit('device_status', {stereo: {online: true, playing: false, state: 'pause',
  title: 'So What', artist: 'Miles Davis', album: 'Kind of Blue', volume: vol, secs: 10, totlen: 563,
  can_seek: true, image: null}});
const at = () => center(sl);
function grab(v) {
  ptr('pointerdown', sl, at().x, at().y);
  sl.value = String(v);
  sl.dispatchEvent(new Event('input', {bubbles: true}));
}
// Sample the thumb every 16 ms for `ms` (relative times from the first sample).
async function sample(ms) {
  const out = [];
  const t0 = performance.now();
  while (performance.now() - t0 < ms) {
    out.push({t: performance.now() - t0, v: parseFloat(sl.value)});
    await wait(16);
  }
  return out;
}

await wait(200);
check('starts at the player volume', sl.value === '20' && lab.textContent === '20', [sl.value, lab.textContent]);
check('at rest the fill has no reaching stretch', prop('--fill-lo') === prop('--fill-hi') && prop('--fill') === pct(20),
  [prop('--fill'), prop('--fill-lo'), prop('--fill-hi')]);

// --- drag far up: the thumb stays under the finger, the volume crawls
grab(50);
const seen = [];
for (let i = 0; i < 5; i++) {
  await wait(250);
  seen.push({thumb: sl.value, label: lab.textContent});
  if (i === 2) status(55);   // a poll mid-drag must not move anything
}
check('the thumb stays under the finger while the volume climbs', seen.every(s => s.thumb === '50'), seen);
const climbed = parseInt(lab.textContent, 10);
check('the label shows the real volume, climbing', climbed > 20 && climbed < 50, seen);
const posts = volPosts();
const steps = posts.map((v, i) => v - (i ? posts[i - 1] : 20));
check('every volume send is within the step limit', posts.length >= 3 && steps.every(d => d > 0 && d <= 2), posts);
check('the last send is the label', posts[posts.length - 1] === climbed, [posts, climbed]);
check('solid fill = the real volume, faint stretch up to the thumb',
  prop('--fill-lo') === pct(climbed) && prop('--fill-hi') === pct(50) && prop('--fill') === pct(climbed),
  [prop('--fill-lo'), prop('--fill-hi'), climbed]);

// --- release: the climb stops and the thumb flies back, eased, in ~0.5 s
const sentBefore = volPosts().length;
ptr('pointerup', sl, at().x, at().y);
const fly = await sample(800);
const A = climbed;
const prog = s => (50 - s.v) / (50 - A);
check('released: no further volume sends', volPosts().length === sentBefore, volPosts());
check('released: the label keeps the real volume', lab.textContent === String(A), lab.textContent);
check('the thumb does not jump on release', prog(fly[0]) < 0.35, fly.slice(0, 3));
const mono = fly.every((s, i) => !i || s.v <= fly[i - 1].v + 1e-9);
check('it moves only toward the real volume', mono, fly);
const mid = fly.find(s => s.t >= 240);
check('eased out: well past halfway by mid-flight', mid && prog(mid) > 0.6 && prog(mid) < 1, mid && prog(mid));
const landedAt = fly.find(s => Math.abs(s.v - A) < 1e-6);
check('lands on the real volume in about half a second', landedAt && landedAt.t >= 350 && landedAt.t <= 750,
  landedAt || fly.slice(-3));
check('landed: whole-step slider again, no reaching stretch',
  sl.value === String(A) && sl.step === '1' && prop('--fill-lo') === prop('--fill-hi'),
  [sl.value, sl.step, prop('--fill-lo'), prop('--fill-hi')]);

// --- a status mid-flight steers the landing
grab(10);
await wait(700);
ptr('pointerup', sl, at().x, at().y);
await wait(150);
status(30);
await wait(800);
check('a status mid-flight steers the landing', sl.value === '30' && lab.textContent === '30' && sl.step === '1',
  [sl.value, lab.textContent, sl.step]);

// --- grabbing it mid-flight stops the flight
grab(50);
await wait(600);
ptr('pointerup', sl, at().x, at().y);
await wait(120);
ptr('pointerdown', sl, at().x, at().y);
const held = sl.value;
await wait(300);
check('grabbing mid-flight stops it where it is', sl.value === held && sl.step === '1', [held, sl.value, sl.step]);
ptr('pointerup', sl, at().x, at().y);
await wait(800);
check('and letting go flies it home', sl.value === lab.textContent, [sl.value, lab.textContent]);

// --- a release off the slider still ends the drag
const homeVol = parseInt(lab.textContent, 10);
grab(homeVol + 20);
await wait(400);
ptr('pointerup', document.body, 5, 5);
const n = volPosts().length;
await wait(800);
check('a release anywhere stops the climb', volPosts().length === n && parseInt(lab.textContent, 10) < homeVol + 20,
  [volPosts().slice(-4), lab.textContent]);
check('... and flies the thumb back', sl.value === lab.textContent, [sl.value, lab.textContent]);

// --- reduced motion: no flight, it lands at once
const realMM = window.matchMedia.bind(window);
window.matchMedia = q => /reduced-motion/.test(q) ? {matches: true, media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}} : realMM(q);
grab(parseInt(lab.textContent, 10) + 15);
await wait(400);
ptr('pointerup', sl, at().x, at().y);
check('reduced motion: lands at once', sl.value === lab.textContent && prop('--fill-lo') === prop('--fill-hi'),
  [sl.value, lab.textContent]);
window.matchMedia = realMM;
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_volume_slider_flies_back(tmp_path):
    _assert_all(_run(_render(tmp_path, test=TEST, head=RAF), 1240, 900))
