"""
Watched remote machines on the real dashboard (static/machines.js) in headless
Chromium, at desktop and phone width: a card per machine with its meters and
services, drawn from what the real backend makes of recorded samples
(tests/fixtures/machines/), and every state a service or a machine can be in.
"""
import copy
import json
import shutil

import pytest

from machines import service
from machines.watcher import Watcher
from tests.scroll_clamp import CLAMP_LIKE_WEBKIT
from tests.test_layout import FIXTURES, _render_dashboard
from tests.test_machines import AMD, PC, PI, FakeSession, lines
from tests.test_sortable import _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
pytestmark = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

NAMES = {'pi': 'Little Pi', 'amd': 'Mini PC', 'pc': 'Big PC'}


def live(machine, recording):
    """The machine's public state after its two recorded samples."""
    w = Watcher(machine, session=FakeSession)
    w.tick('10.0.0.5')
    w._session.lines = lines(recording)
    w.tick('10.0.0.5')
    assert w.state == 'live'
    return w.public()


def fixtures():
    pc = copy.deepcopy(PC)
    for s, name, link in zip(pc['services'], ('ComfyUI', 'Sidekick', 'Tailscale'), ('http://{host}:8188', None, None)):
        s.update(display_name=name, link_url=link)
    machines = [pc, AMD, PI]
    fix = copy.deepcopy(FIXTURES)
    fix['/api/remote_machines'] = [
        {'id': m['id'], 'display_name': NAMES[m['id']], 'group': 'Computers', 'host': m['host'], 'watch': service.describe(m)} for m in machines
    ] + [{'id': 'old1', 'display_name': 'Old One', 'group': 'Computers', 'watch': None},
         {'id': 'old2', 'display_name': 'Old Two', 'group': 'Computers', 'watch': None, 'control': False}]
    fix['/api/remote_machines/status'] = {'pc': live(pc, 'windows'), 'amd': live(AMD, 'linux-amd'), 'pi': live(PI, 'linux-pi')}
    fix['/api/devices/look'] = {'players': {}, 'machines': fix['/api/remote_machines/status']}
    fix['/api/status'].update({f'rm_{m}': {'running': True, 'watts': 51.44} for m in ('pc', 'amd', 'pi')})
    fix['/api/status'].update({'rm_old1': {'running': True}, 'rm_old2': {'running': False}})
    fix['/api/remote_machine/pc/service/comfyui/logs'] = {'success': True, 'output': 'Starting server\nERROR: out of memory'}
    fix['/api/remote_machine/pc/service/comfyui/details'] = {'success': True, 'output': 'Task: comfyui'}
    fix['/api/remote_machine/pc/service/tailscale/details'] = {'success': True, 'output': 'Service: Tailscale'}
    return fix


HEAD = r"""
const LIVE = FIX['/api/remote_machines/status'], now = Date.now() / 1000;
const $ = id => document.getElementById(id);
const text = id => ($(id) || {}).textContent;
const grid = $('devices-grid');
const ids = () => Array.from(grid.children).map(e => e.dataset.widgetId);
const card = id => $(`rm-${id}-card`);
const push = (id, change) => { const s = JSON.parse(JSON.stringify(LIVE[id])); change(s); __emit('machine_status', {[id]: s}); };
const posts = () => window.__posts.filter(p => p.path.startsWith('/api/remote_machine/'));
const meter = (id, key) => { const r = card(id).querySelector(`.machine-meter[data-key="${key}"]`); return r && {
  label: r.children[0].textContent, value: r.querySelector('.machine-meter-value').textContent, title: r.title,
  detail: r.querySelector('.machine-meter-detail').textContent, width: r.querySelector('.meter-fill').style.width, fill: r.querySelector('.meter-fill').className.trim(), el: r}; };
for (let i = 0; i < 60 && !/Up/.test(text('ms-pc-sidekick-status') || ''); i++) await wait(50);
"""

CARDS = HEAD + r"""
check('a card per watched machine, first; the others keep their group card', ids().slice(0, 4).join() === 'rm:pc,rm:amd,rm:pi,rmgroup:computers'
  && grid.querySelector('[data-widget-id="rmgroup:computers"]').querySelectorAll('.row').length === 2, ids());
check('the machine says how long it has been up, and its draw', /^Up 4h 1\dm · 51\.4 W$/.test(text('rm-pc-status')), text('rm-pc-status'));
check('one that is not watched reads as before', text('rm-old1-status') === 'Online', text('rm-old1-status'));

// --- meters
const cpu = meter('pc', 'cpu'), vram = meter('pc', 'vram0');
check('CPU with its load', cpu.label === 'CPU' && cpu.value === '2%' && /^load \d+\.\d \/ 32$/.test(cpu.detail) && /Windows keeps no load average/.test(cpu.title), cpu);
check('RAM in use', meter('pc', 'mem').value === '28%' && meter('pc', 'mem').detail === '17.9 / 64 GB', meter('pc', 'mem'));
check('GPU and its memory', meter('pc', 'gpu0').detail === '95 °F · 7 W' && vram.label === 'VRAM' && vram.value === '3%' && vram.detail === '0.7 / 24 GB'
  && /RTX 4090/.test(vram.title), [meter('pc', 'gpu0'), vram]);
check('no GPU, no rows for one', !card('pi').querySelector('[data-key="gpu0"]') && card('pi').querySelectorAll('.machine-meter').length === 3);
const net = card('pi').querySelector('.machine-meter[data-key="net"]'), rates = () => Array.from(net.querySelectorAll('b')).map(b => b.textContent).join();
check('download and upload', rates() === '12.0,1.00' && / Mbps$/.test(net.textContent) && /over wlan1/.test(net.title), [net.textContent, net.title]);
check('no traffic known, no row for it', !card('amd').querySelector('[data-key="net"]'));
const drawn = () => Array.from(net.querySelectorAll('path.line')).map(p => (p.getAttribute('d').match(/[ML]/g) || []).length).join();
push('pi', () => {});
check('the same sample twice is one', drawn() === '0,0', drawn());
for (let i = 1; i < 4; i++) push('pi', s => { s.stats.at += 3 * i; s.stats.net.down_mbps = 340.4 / i; s.stats.net.up_mbps = 0; });
check('its last minutes, a line each way', drawn() === '4,4' && rates() === '113,0.00' && /peak 340 Mbps/.test(net.title), [drawn(), rates(), net.title]);
push('pi', s => { s.stats.at += 500; });
check('begun again after a break: no line across it', drawn() === '0,0', drawn());
check('one without a power switch is still shown', !$('rm-old2-toggle') && !$('rm-old2-restart') && text('rm-old2-status') === 'Offline' && !!$('rm-old1-toggle'));
check('a load above the cores is amber', card('amd').querySelector('.machine-meter-detail .is-warn') === null
  && (push('amd', s => { s.stats.load = [20, 18, 17]; }), card('amd').querySelector('.machine-meter-detail .is-warn').textContent === 'load 20 / 16'), meter('amd', 'cpu').detail);
check('nothing sticks out of a card', ['pc', 'amd', 'pi'].every(m => card(m).scrollWidth <= card(m).clientWidth
  && Array.from(card(m).querySelectorAll('.machine-meter-detail')).every(d => d.getBoundingClientRect().right <= card(m).getBoundingClientRect().right - 8)));
check('the bars of a card line up', new Set(Array.from(card('pc').querySelectorAll('.machine-meters .meter')).map(m => {
  const r = m.getBoundingClientRect(); return `${r.left.toFixed(1)}-${r.width.toFixed(1)}`; })).size === 1);
check('the page does not scroll sideways', document.documentElement.scrollWidth <= innerWidth);

// --- services
check('running, with its uptime and memory', /^Up 1h 2\dm · 14\d MB$/.test(text('ms-pc-sidekick-status')) && $('ms-pc-sidekick-indicator').className === 'dot ok', text('ms-pc-sidekick-status'));
check('one that is only started when wanted is grey, not red, when stopped', text('ms-pc-comfyui-status') === 'Stopped'
  && $('ms-pc-comfyui-indicator').className.trim() === 'dot', $('ms-pc-comfyui-indicator').className);
check('restarts are counted', /↻ 6$/.test(text('ms-amd-web-status')) && /Restarted automatically 6 times/.test($('ms-amd-web-status').title), text('ms-amd-web-status'));
check('one that is only shown has no switch', !$('ms-amd-samba-toggle') && !$('ms-amd-samba-restart') && !!$('ms-amd-samba-status'));
const link = card('pc').querySelector('a[href]');
check('its page is on that machine', link && link.getAttribute('href') === 'http://10.0.0.7:8188', link && link.href);

// --- what can go wrong, one after another
push('pc', s => {
  Object.assign(s.services.comfyui, {running: true, state: 'active', starting: true, since: now - 7});
  s.services.sidekick.health = {ok: false, summary: 'Not answering on port 8484', since: now - 400};
  Object.assign(s.services.tailscale, {running: false, state: 'failed', result: 'exit code 1'});
});
check('starting', /^Starting… \d+s$/.test(text('ms-pc-comfyui-status')) && $('ms-pc-comfyui-toggle').classList.contains('pending'), text('ms-pc-comfyui-status'));
check('running but not answering', /^Not answering on port 8484 for 6m/.test(text('ms-pc-sidekick-status')) && $('ms-pc-sidekick-status').classList.contains('is-warn'), text('ms-pc-sidekick-status'));
check('failed', text('ms-pc-tailscale-status') === 'Failed (exit code 1)' && $('ms-pc-tailscale-indicator').className === 'dot bad'
  && $('ms-pc-tailscale-restart').disabled, text('ms-pc-tailscale-status'));
push('pc', s => { s.services.comfyui.missing = true; });
check('no such task', text('ms-pc-comfyui-status') === 'Not found on this machine' && $('ms-pc-comfyui-toggle').classList.contains('disabled'));

const note = card('pi').querySelector('.machine-note');
check('no note while all is well', note.hidden);
__emit('machine_status', {pi: {state: 'login', message: 'It refused the login: check ssh_user and ssh_key', stats: null, services: {}}});
check('a refused login says so, and nothing is made up', !note.hidden && /refused the login/.test(note.textContent) && meter('pi', 'cpu').value === '—'
  && text('ms-pi-web-status') === 'Unknown' && $('ms-pi-web-toggle').classList.contains('disabled')
  && text('rm-pi-status') === 'Online · 51.4 W', [note.textContent, meter('pi', 'cpu'), text('ms-pi-web-status'), text('rm-pi-status')]);
push('pi', () => {});
check('and it goes when it works again', note.hidden && /^Up/.test(text('ms-pi-web-status')));

// --- off
const st = JSON.parse(JSON.stringify(FIX['/api/status']));
st.rm_pc = {running: false, watts: 0.4};
const body = card('pc').querySelector('.card-body');
__emit('service_status', st);
check('one missed answer does not fold the card', body.offsetHeight > 0);
__emit('machine_status', {pc: {state: 'off', message: null, stats: null, services: {}}});
await wait(4100);
__emit('service_status', st);
check('off: its name and its power switch', body.offsetHeight === 0 && card('pc').offsetHeight < 90 && text('rm-pc-status') === 'Offline · 0.4 W', card('pc').offsetHeight);
__emit('service_status', FIX['/api/status']);
__emit('machine_status', {pc: {state: 'connecting', message: null, stats: null, services: {}}});
check('on again, not heard from yet', body.offsetHeight > 0 && text('ms-pc-sidekick-status') === 'Checking…' && meter('pc', 'cpu').value === '—');
push('pc', () => {});
check('and back', body.offsetHeight > 0 && meter('pc', 'cpu').value === '2%');
"""

CONTROL = HEAD + r"""
const toggle = $('ms-pc-comfyui-toggle'), modal = $('confirmModal');
let answer = {success: true};
const plain = window.fetch;
const body = b => ({ok: true, status: 200, json: () => Promise.resolve(b), text: () => Promise.resolve(JSON.stringify(b))});
window.fetch = (url, opts) => plain(url, opts).then(r => String(url).includes('/service/') && opts && opts.method === 'POST'
  ? wait(300).then(() => body(answer)) : String(url).endsWith('/api/remote_machines/status') ? body(LIVE) : r);
const toasts = () => document.querySelector('#toasts, .toasts, .toast-stack')?.textContent || Array.from(document.querySelectorAll('.toast')).map(t => t.textContent).join('|');

toggle.click();
check('starting asks nothing', posts().length === 1 && posts()[0].path === '/api/remote_machine/pc/service/comfyui' && posts()[0].body.action === 'start', posts());
check('and shows at once', text('ms-pc-comfyui-status') === 'Starting…' && toggle.classList.contains('pending'));
push('pc', () => {});
check('a look from before it does not undo that', text('ms-pc-comfyui-status') === 'Starting…', text('ms-pc-comfyui-status'));
toggle.click();
check('a second click does nothing', posts().length === 1);
await wait(350);
push('pc', s => Object.assign(s.services.comfyui, {running: true, state: 'active', since: now - 3, memory_bytes: 700 * 1048576}));
check('up', /^Up \d+s · 700 MB$/.test(text('ms-pc-comfyui-status')) && toggle.classList.contains('active') && !toggle.classList.contains('pending')
  && !$('ms-pc-comfyui-restart').disabled, text('ms-pc-comfyui-status'));
LIVE.pc.services.comfyui = Object.assign(LIVE.pc.services.comfyui, {running: true, state: 'active', since: now - 3, memory_bytes: 700 * 1048576});

toggle.click();
await wait(50);
check('stopping asks first, naming both', /Stop ComfyUI on Big PC\?/.test(modal.textContent) && posts().length === 1, modal.textContent.trim());
Array.from(modal.querySelectorAll('button')).find(b => /Cancel/.test(b.textContent)).click();
await wait(50);
check('Cancel leaves it', posts().length === 1 && /^Up/.test(text('ms-pc-comfyui-status')));

answer = {success: false, error: 'It is still running'};
toggle.click();
await wait(50);
Array.from(modal.querySelectorAll('button')).find(b => /Stop service/.test(b.textContent)).click();
await wait(50);
check('stopping', posts()[1].body.action === 'stop' && text('ms-pc-comfyui-status') === 'Stopping…', posts());
await wait(400);
check('a failure says why and puts the row back', /Couldn't stop ComfyUI on Big PC: It is still running/.test(toasts()) && /^Up/.test(text('ms-pc-comfyui-status'))
  && toggle.classList.contains('active'), [toasts(), text('ms-pc-comfyui-status')]);

answer = {success: true};
$('ms-pc-tailscale-restart').click();
await wait(50);
check('a restart asks nothing: it comes back by itself', posts()[2].path.endsWith('/tailscale') && posts()[2].body.action === 'restart' && text('ms-pc-tailscale-status') === 'Restarting…');
await wait(400);
push('pc', () => {});
$('ms-pc-tailscale-toggle').click();
await wait(50);
check('stopping Tailscale says what is lost', /only be reached on its own network/.test(modal.textContent), modal.textContent.trim());
Array.from(modal.querySelectorAll('button')).find(b => /Cancel/.test(b.textContent)).click();
await wait(50);

// --- details and logs
card('pc').querySelector('[aria-label="ComfyUI details"]').click();
await wait(100);
check('details, from that machine', text('modal-title') === 'ComfyUI' && text('modal-output') === 'Task: comfyui' && /^Big PC · Up/.test(text('modal-subtitle'))
  && !$('modal-restart').hidden, [text('modal-output'), text('modal-subtitle')]);
document.querySelector('#details-tabs [data-view="logs"]').click();
await wait(100);
check('its log, without the levels only the journal has', /out of memory/.test(text('modal-output')) && $('logs-priority').hidden, text('modal-output'));
Cockpit.closeModal('serviceModal');
openDetails('ms', 'pc/tailscale');
await wait(100);
check('no log, no tab for one, whatever was looked at last', $('details-tabs').hidden && text('modal-output') === 'Service: Tailscale', text('modal-output'));
Cockpit.closeModal('serviceModal');
openDetails('svc', 'alpha');
await wait(100);
check('this server’s own keep their levels', !$('logs-priority').hidden && !$('details-tabs').hidden && /boom happened/.test(text('modal-output')), text('modal-output'));
Cockpit.closeModal('serviceModal');

const cmds = machineServiceCommands().map(c => c.title);
check('all of it is in the palette too', ['Stop ComfyUI on Big PC', 'Restart Tailscale on Big PC', 'Open ComfyUI on Big PC', 'smbd on Mini PC: details'].every(t => cmds.includes(t))
  && !cmds.some(t => /(Stop|Start|Restart) smbd/.test(t)), cmds);
"""

STILL = HEAD + CLAMP_LIKE_WEBKIT + r"""
scrollTo(0, 1e6);
await wait(100);
const y0 = scrollY;
const nodes = [];
const mo = new MutationObserver(r => nodes.push(...r.filter(x => x.type === 'childList' && x.removedNodes.length)));
mo.observe(grid, {subtree: true, childList: true});
const heights = () => Array.from(grid.children).map(c => c.offsetHeight).join();
const h0 = heights();
for (let i = 0; i < 12; i++) {
  push('pc', s => { s.stats.cpu = (i * 37) % 101; s.stats.load = [i * 4, i * 2, i]; s.stats.gpus[0].util = (i * 53) % 101; s.stats.gpus[0].watts = 7 + i * 40;
    s.stats.gpus[0].mem_used = (i + 0.4) * 2 * 2 ** 30; s.stats.mem_used = (i + 1) * 5 * 2 ** 30; s.stats.mem_percent = (i + 1) * 7.8; });
  push('amd', s => { s.stats.cpu = (i * 41) % 101; s.stats.load = [i * 3, 1, 1]; });
  await wait(20);
}
check('a refresh moves nothing and swaps no nodes for others', scrollY === y0 && heights() === h0 && nodes.length === 0, [y0, scrollY, h0, heights(), nodes.length]);
check('the page was scrolled', y0 > 50, y0);
"""

FOLD = HEAD + r"""
const part = (id, key) => card(id).querySelector(`.machine-part[data-part="${key}"]`);
const head = (id, key) => part(id, key).querySelector('.machine-part-head');
const shown = el => el.offsetHeight > 0;
const sum = (id, key) => $(`rm-${id}-${key}-sum`);
const said = (id, key) => Array.from(sum(id, key).querySelectorAll('.machine-sum-item')).filter(shown)
  .map(e => (e.children.length ? Array.from(e.children).map(c => c.textContent).filter(Boolean).join(' ') : e.textContent)).join(' · ');
const pips = id => Array.from(sum(id, 'services').querySelectorAll('.machine-pip')).map(p => p.className.replace('machine-pip', '').trim()).join();
const flag = k => localStorage.getItem(`cockpit.layout.${Cockpit.deviceClass()}.dashboard.flag.machine.${k}.collapsed`);

check('both open to begin with, and then the line has no summary', ['usage', 'services'].every(k => shown(part('pc', k).lastElementChild) && !shown(sum('pc', k))
  && head('pc', k).getAttribute('aria-expanded') === 'true'));
const before = card('pc').offsetHeight;
head('pc', 'usage').click();
check('usage folds to CPU and RAM', !shown(card('pc').querySelector('.machine-meter .meter') || document.head) && shown(sum('pc', 'usage')) && said('pc', 'usage') === 'CPU 2% · RAM 28%'
  && head('pc', 'usage').getAttribute('aria-expanded') === 'false', said('pc', 'usage'));
check('its services stay', shown($('ms-pc-sidekick-status')) && !shown(sum('pc', 'services')));
head('pc', 'services').click();
check('services fold to how many are active', !shown($('ms-pc-sidekick-status')) && said('pc', 'services') === '2 of 3 active', said('pc', 'services'));
check('and the card is small', card('pc').offsetHeight < 150 && before > 300, [before, card('pc').offsetHeight]);
const bar = key => sum('pc', 'usage').querySelector(`[data-key="${key}"] .meter`);
check('with a bar each, filled that far', bar('cpu').offsetWidth >= 24 && Math.abs(bar('mem').firstElementChild.style.width.replace('%', '') - 28.1) < 0.1
  && Math.abs(bar('cpu').offsetWidth - bar('mem').offsetWidth) < 8, [bar('cpu').offsetWidth, bar('mem').offsetWidth, bar('mem').innerHTML]);
check('and a pip per service, in its state, named', pips('pc') === 'idle,ok,ok' && shown(sum('pc', 'services').querySelector('.machine-pip'))
  && /^Sidekick: Up/.test(sum('pc', 'services').querySelectorAll('.machine-pip')[1].title), pips('pc'));
card('pc').style.width = '250px';
check('a thin card has only the words', !shown(bar('cpu')) && !shown(sum('pc', 'services').querySelector('.machine-pips')) && said('pc', 'usage') === 'CPU 2% · RAM 28%'
  && said('pc', 'services') === '2 of 3 active' && head('pc', 'usage').scrollWidth <= head('pc', 'usage').clientWidth, said('pc', 'usage'));
card('pc').style.width = '640px';
check('a wide one the GPU too', said('pc', 'usage') === 'CPU 2% · RAM 28% · GPU 0% · VRAM 3%' && shown(bar('vram0')), said('pc', 'usage'));
card('pc').style.width = '';
check('only that machine folds', shown(part('amd', 'usage').lastElementChild) && shown(part('pi', 'services').lastElementChild));
check('it is remembered', flag('pc.usage') === 'true' && flag('pc.services') === 'true' && flag('amd.usage') === null, flag('pc.usage'));
check('the summary fits', ['usage', 'services'].every(k => sum('pc', k).getBoundingClientRect().right <= card('pc').getBoundingClientRect().right - 8 && head('pc', k).scrollWidth <= head('pc', k).clientWidth));

const line = sum('pc', 'usage').firstElementChild, tall = card('pc').offsetHeight;
push('pc', s => { s.stats.cpu = 97; s.stats.mem_percent = 85; s.services.comfyui.running = true; s.services.comfyui.state = 'active';
  s.services.sidekick.health = {ok: false, summary: 'Not answering on port 8484', since: now - 400}; });
check('it keeps up while folded, in place, in the meters’ colors', said('pc', 'usage') === 'CPU 97% · RAM 85%' && sum('pc', 'usage').firstElementChild === line
  && line.querySelector('b').className === 'is-bad' && sum('pc', 'usage').querySelector('[data-key="mem"] b').className === 'is-warn' && card('pc').offsetHeight === tall, said('pc', 'usage'));
check('a problem still shows, and which', pips('pc') === 'ok,warn,ok' && said('pc', 'services') === '3 of 3 active · 1 problem' && /^Sidekick: Not answering on port 8484/.test(sum('pc', 'services').title), [said('pc', 'services'), sum('pc', 'services').title]);
push('pc', s => { s.services.tailscale.running = false; s.services.tailscale.state = 'inactive'; });
check('stopped: a problem for Tailscale, not for one that is only started when wanted', said('pc', 'services') === '1 of 3 active · 1 problem', said('pc', 'services'));
__emit('machine_status', {pc: {state: 'login', message: 'It refused the login', stats: null, services: {}}});
check('nothing known, nothing claimed', said('pc', 'usage') === 'CPU — · RAM —' && said('pc', 'services') === 'Unknown', [said('pc', 'usage'), said('pc', 'services')]);
push('pc', () => {});
head('pc', 'usage').click();
check('and it opens again', shown(card('pc').querySelector('.machine-meters')) && !shown(sum('pc', 'usage')) && flag('pc.usage') === 'false');
check('one folded last time starts folded', part('pi', 'services').classList.contains('collapsed') === false && part('amd', 'services').classList.contains('collapsed'));
"""

LOOKING = HEAD + r"""
const looks = () => window.__sent.filter(e => e === 'look_at_devices').length;
const asks = () => window.__gets.filter(p => p === '/api/devices/look').length;
const n = looks();
await wait(41000);
check('on screen, it says so every 20 s', looks() - n === 2, [n, looks()]);
let hidden = true;
Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => hidden ? 'hidden' : 'visible'});
await wait(61000);
check('a tab in the background doesn’t', looks() - n === 2, looks());

// the server let go of them meanwhile
__emit('machine_status', {pc: {state: 'connecting', message: null, stats: null, services: {}}});
check('what they last said stays, dimmed', card('pc').classList.contains('is-waiting') && getComputedStyle(card('pc').querySelector('.card-body')).transitionProperty === 'opacity'
  && meter('pc', 'cpu').value === '2%' && /^Up/.test(text('ms-pc-sidekick-status')), [meter('pc', 'cpu').value, text('ms-pc-sidekick-status')]);
const before = asks();
hidden = false;
document.dispatchEvent(new Event('visibilitychange'));
await wait(100);
check('back on screen, it asks at once', asks() === before + 1, [before, asks()]);
push('pc', s => { s.stats.cpu = 50; });
check('and is itself again', !card('pc').classList.contains('is-waiting') && meter('pc', 'cpu').value === '50%');
"""

FOLDED_SECTION = HEAD + r"""
const looks = () => window.__sent.filter(e => e === 'look_at_devices').length + window.__gets.filter(p => p === '/api/devices/look').length;
const section = $('section-devices'), fold = section.querySelector('.section-toggle'), sw = $('rm-pc-toggle');
const summary = () => text('devices-summary');
const palette = async () => {
  Cockpit.openPalette();
  await wait(50);
  const input = document.querySelector('.palette input, #palette input, [class*=palette] input');
  input.value = 'big pc'; input.dispatchEvent(new Event('input', {bubbles: true}));
  await wait(50);
  const found = Array.from(document.querySelectorAll('[class*=palette-item]')).map(e => e.textContent);
  input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
  await wait(50);
  return found.join(' | ');
};
check('it starts folded', section.classList.contains('collapsed'));
await wait(41000);
check('folded, nobody looks: not on load, not later', looks() === 0, window.__sent);
check('and it only says what there is', summary() === '5 machines · 1 player', summary());
let offers = await palette();
check('the palette claims nothing either', /Power Big PC on or off/.test(offers) && !/Shut down Big PC|Restart Big PC|Stop Sidekick|Start ComfyUI on/.test(offers)
  && /Start or stop Sidekick on Big PC/.test(offers) && /Sidekick on Big PC: details/.test(offers), offers);

const status = FIX['/api/status'], plain = window.fetch;     // nobody else is looking: the server knows nothing either
window.fetch = (url, opts) => plain(url, opts).then(r => String(url).endsWith('/api/status')
  ? Object.assign({}, r, {json: () => Promise.resolve(window.__noMachines), text: () => Promise.resolve(JSON.stringify(window.__noMachines))}) : r);
fold.click();
check('unfolded, it looks at once', looks() === 1 && !section.classList.contains('collapsed'), looks());
await wait(50);
check('its power switch waits for an answer: Start cycles the power', sw.classList.contains('disabled') && $('rm-pc-restart').disabled);
sw.click();
check('so a click does nothing', posts().length === 0, posts());
check('no claim yet', /^5 machines/.test(summary()), summary());
__emit('service_status', status);
check('it has answered', !sw.classList.contains('disabled') && sw.classList.contains('active') && !$('rm-pc-restart').disabled && /^4 of 5 machines online/.test(summary()), summary());
__emit('device_status', {amp: {online: true, playing: true, state: 'play', title: 'So What', volume: 12}});
check('and the player', / · 1 playing$/.test(summary()), summary());
offers = await palette();
check('now the palette knows', /Shut down Big PC/.test(offers) && !/on or off/.test(offers), offers);
await wait(41000);
check('it goes on looking', looks() === 3, looks());

fold.click();
await wait(61000);
check('folded again, it stops', looks() === 3, looks());
check('and takes its claims back', summary() === '5 machines · 1 player', summary());
toggleBluosPlay('amp');
await wait(20);
const sentToAmp = window.__posts.filter(p => p.path === '/api/device/amp/command');
check('play / pause from the palette doesn’t guess which', sentToAmp.length === 1 && sentToAmp[0].body.action === 'toggle', sentToAmp);
"""

PLACED = HEAD + r"""
check('the cards take the place their group had', ids().slice(0, 4).join() === 'rm:pc,rm:amd,rm:pi,rmgroup:computers', ids());
const saved = JSON.parse(localStorage.getItem('cockpit.layout.full.dashboard.devices'));
check('and that is saved, once', saved.order.join() === 'device:x,rm:pc,rm:amd,rm:pi,rmgroup:computers,device:y' && saved.sizes['device:x'].w === 6, saved);
placeMachineCards();
check('an order with them in it is left alone', localStorage.getItem('cockpit.layout.full.dashboard.devices') === JSON.stringify(saved));
"""


def page(tmp_path, test, seed='localStorage.clear();'):
    fix = fixtures()
    return _render_dashboard(tmp_path, f'const FIX = {json.dumps(fix)};\n{test}', seed, fixtures=fix)


@pytest.mark.parametrize('width', [1280, 500])
def test_cards(tmp_path, width):
    _assert_all(_run(page(tmp_path, CARDS), width, 2400))


def test_before_any_machine_has_answered(tmp_path):
    fix = fixtures()
    fix['/api/status'] = {k: v for k, v in fix['/api/status'].items() if not k.startswith('rm_')}
    fix['/api/remote_machines/status'] = {m: {'state': 'connecting', 'message': None, 'stats': None, 'services': {}} for m in ('pc', 'amd', 'pi')}
    fix['/api/devices/look'] = {'players': {}, 'machines': fix['/api/remote_machines/status']}
    test = r"""
await wait(300);
const $ = id => document.getElementById(id);
check('no claim about who is on', /^5 machines( ·|$)/.test($('devices-summary').textContent), $('devices-summary').textContent);
check('nor in the cards', $('rm-pc-status').textContent === 'Checking…' && $('ms-pc-sidekick-status').textContent === 'Checking…' && $('rm-old1-status').textContent === 'Checking…'
  && $('rm-pc-card').querySelector('.card-body').offsetHeight > 0 && $('rm-pc-usage-sum').textContent === 'CPU—RAM—', $('rm-pc-usage-sum').textContent);
__emit('service_status', Object.assign({}, FIX['/api/status'], {rm_pc: {running: true, watts: 50}}));
check('then as they answer', /^1 of 5 machines online/.test($('devices-summary').textContent), $('devices-summary').textContent);
"""
    _assert_all(_run(_render_dashboard(tmp_path, f'const FIX = {json.dumps(fix)};\n{test}', 'localStorage.clear();', fixtures=fix), 1280, 1400))


@pytest.mark.parametrize('width', [1280, 500])
def test_starting_stopping_and_looking(tmp_path, width):
    _assert_all(_run(page(tmp_path, CONTROL), width, 1200))


@pytest.mark.parametrize('width', [1280, 500])
def test_folding_usage_and_services(tmp_path, width):
    seed = """localStorage.clear();
['full', 'compact'].forEach(c => localStorage.setItem(`cockpit.layout.${c}.dashboard.flag.machine.amd.services.collapsed`, 'true'));"""
    _assert_all(_run(page(tmp_path, FOLD, seed), width, 2400))


def test_it_says_when_somebody_is_looking(tmp_path):
    _assert_all(_run(page(tmp_path, LOOKING), 1280, 1200, budget=150000))


def test_folding_the_section_ends_the_look(tmp_path):
    fix = fixtures()
    fix['/api/devices'] = [{'id': 'amp', 'type': 'bluos', 'display_name': 'Amp', 'volume_max': 60}]
    test = ("window.__noMachines = Object.fromEntries(Object.entries(FIX['/api/status']).filter(([k]) => !k.startsWith('rm_')));\n" + FOLDED_SECTION)
    seed = """localStorage.clear();
['full', 'compact'].forEach(c => localStorage.setItem(`cockpit.layout.${c}.dashboard.flag.section.devices.collapsed`, 'true'));"""
    _assert_all(_run(_render_dashboard(tmp_path, f'const FIX = {json.dumps(fix)};\n{test}', seed, fixtures=fix), 1280, 1200, budget=400000))


def test_a_refresh_stays_put(tmp_path):
    _assert_all(_run(page(tmp_path, STILL), 500, 700))


def test_a_saved_order_keeps_its_shape(tmp_path):
    seed = """localStorage.clear();
localStorage.setItem('cockpit.layout.full.dashboard.devices', JSON.stringify({order: ['device:x', 'rmgroup:computers', 'device:y'], sizes: {'device:x': {w: 6}}}));"""
    _assert_all(_run(page(tmp_path, PLACED, seed), 1280, 1200))
