// Unit tests for static/viewport-heal.js — run with `node --test tests/js/`
// (also driven by tests/test_viewport_heal.py under pytest).
//
// The driver is exercised against FakeWebKit: a deterministic model of a
// phone browser with the iOS 26 bug — after the keyboard closes, the fixed
// layer stays at the keyboard-up height until a scroll forces a viewport
// recompute. A manual clock makes every timer/frame deterministic.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const VH = require(path.join(__dirname, '..', '..', 'static', 'viewport-heal.js'));
const { assessViewport, createViewportHealer, isEditable, constants: C } = VH;

const SCREEN_H = 956;     // iPhone visual viewport height (pt)
const KEYBOARD_H = 346;   // keyboard height (pt) — matches the bug screenshots

// ---------------------------------------------------------------- fake clock

class Clock {
    constructor() { this.t = 0; this.seq = 0; this.timers = new Map(); }
    setTimeout(fn, ms) {
        const id = ++this.seq;
        this.timers.set(id, { at: this.t + Math.max(0, ms || 0), fn, every: null });
        return id;
    }
    setInterval(fn, ms) {
        const id = ++this.seq;
        this.timers.set(id, { at: this.t + ms, fn, every: ms });
        return id;
    }
    clear(id) { this.timers.delete(id); }
    advance(ms) {
        const end = this.t + ms;
        for (;;) {
            let nextId = null, next = null;
            for (const [id, tm] of this.timers) {
                if (tm.at <= end && (next == null || tm.at < next.at)) { next = tm; nextId = id; }
            }
            if (!next) break;
            this.t = next.at;
            if (next.every) next.at += next.every; else this.timers.delete(nextId);
            next.fn();
        }
        this.t = end;
    }
}

// ------------------------------------------------------- simulated WebKit

class FakeWebKit {
    /**
     * @param {object} opts
     *   bug:             fixed layer stays shrunk after keyboard close
     *   healsAfterScrolls: how many scrollTo() calls it takes to recompute
     *                      (1 = any scroll fixes it; Infinity = never)
     *   scrollMax:        maximum scrollY
     */
    constructor(opts = {}) {
        this.clock = new Clock();
        this.bug = opts.bug !== false;
        this.healsAfterScrolls = opts.healsAfterScrolls ?? 1;
        this.scrollMax = opts.scrollMax ?? 3000;
        this.scrollCalls = [];
        this.listeners = {};
        this.docListeners = {};
        this.vvListeners = {};

        this.innerHeight = SCREEN_H;
        this.scrollX = 0;
        this.scrollY = opts.scrollY ?? 0;
        this.fixedHeight = SCREEN_H;     // what WebKit gives position:fixed
        this.fixedTop = 0;
        this.stuckScrollsSeen = 0;

        const self = this;
        this.visualViewport = {
            height: SCREEN_H, offsetTop: 0, scale: 1,
            addEventListener(type, fn) { (self.vvListeners[type] ||= []).push(fn); },
        };
        this.document = {
            activeElement: null,
            visibilityState: 'visible',
            scrollingElement: {
                get scrollHeight() { return self.scrollMax + self.innerHeight; },
                get clientHeight() { return self.innerHeight; },
            },
            addEventListener(type, fn) { (self.docListeners[type] ||= []).push(fn); },
        };
        this.performance = { now: () => this.clock.t };
        this.probe = { getBoundingClientRect: () => ({ top: self.fixedTop, height: self.fixedHeight }) };
    }

    // window API used by the healer
    setTimeout(fn, ms) { return this.clock.setTimeout(fn, ms); }
    clearTimeout(id) { this.clock.clear(id); }
    setInterval(fn, ms) { return this.clock.setInterval(fn, ms); }
    clearInterval(id) { this.clock.clear(id); }
    requestAnimationFrame(fn) { return this.clock.setTimeout(fn, 16); }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }

    scrollTo(x, y) {
        y = Math.max(0, Math.min(this.scrollMax, y));
        const moved = y !== this.scrollY;
        this.scrollCalls.push(y);
        this.scrollX = x;
        this.scrollY = y;
        // A scroll that actually moves makes WebKit recompute its viewport.
        if (moved && this.isStuck()) {
            this.stuckScrollsSeen++;
            if (this.stuckScrollsSeen >= this.healsAfterScrolls) this.unstick();
        }
        this.fire(this.listeners, 'scroll');
    }

    fire(map, type, extra) { (map[type] || []).forEach((fn) => fn({ type, ...extra })); }

    isStuck() { return this.fixedHeight !== this.visualViewport.height || this.fixedTop !== 0; }
    unstick() { this.fixedHeight = this.visualViewport.height; this.fixedTop = 0; }

    // ---- user actions
    focusInput() {
        this.document.activeElement = { tagName: 'INPUT', type: 'text' };
        this.visualViewport.height = SCREEN_H - KEYBOARD_H;
        this.innerHeight = SCREEN_H - KEYBOARD_H;
        this.fixedHeight = SCREEN_H - KEYBOARD_H;
        this.fire(this.vvListeners, 'resize');
    }
    dismissKeyboard() {
        const field = this.document.activeElement || { tagName: 'INPUT', type: 'text' };
        this.document.activeElement = null;
        this.visualViewport.height = SCREEN_H;
        this.innerHeight = SCREEN_H;
        // THE BUG: the fixed layer is left at the keyboard-up height.
        if (!this.bug) this.fixedHeight = SCREEN_H;
        this.fire(this.listeners, 'focusout', { target: field });
        this.fire(this.vvListeners, 'resize');
    }
    // iOS rubber band: pulling past the bottom. scrollY goes beyond the max
    // and the fixed layer moves WITH the page (so the probe reads offset),
    // with no WebKit bug involved at all.
    pullPastBottom(px) {
        this.scrollY = this.scrollMax + px;
        this.fixedTop = -px;
        this.fire(this.listeners, 'scroll');
        this.fire(this.vvListeners, 'scroll');
    }
    bounceBack() {
        this.scrollY = this.scrollMax;
        this.fixedTop = 0;
        this.fire(this.listeners, 'scroll');
    }
    // A finger drag: the page follows the finger, firing scroll events, while
    // async scrolling leaves the probe's rect lagging the visual viewport (the
    // kind of disagreement the healer used to act on).
    touchStart() { this.fire(this.listeners, 'touchstart', { touches: [{}] }); }
    drag(dy) {
        this.scrollY = Math.max(0, Math.min(this.scrollMax, this.scrollY + dy));
        this.fixedTop = -dy;
        this.fire(this.listeners, 'scroll');
        this.fire(this.vvListeners, 'scroll');
    }
    touchEnd() { this.fixedTop = 0; this.fire(this.listeners, 'touchend', { touches: [] }); }
    pinchZoom(scale) {
        this.visualViewport.scale = scale;
        this.visualViewport.height = SCREEN_H / scale;
        this.fire(this.vvListeners, 'resize');
    }
}

function setup(opts) {
    const wk = new FakeWebKit(opts);
    const healer = createViewportHealer(wk, wk.probe);
    return { wk, healer };
}

// ------------------------------------------------- assessViewport (pure)

const HEALTHY = {
    vvHeight: 956, vvOffsetTop: 0, vvScale: 1, innerHeight: 956,
    fixedTop: 0, fixedHeight: 956, editing: false,
};

test('assess: consistent viewport is ok', () => {
    assert.deepEqual(assessViewport(HEALTHY), { state: 'ok', reason: 'consistent' });
});

test('assess: the screenshot state (fixed layer one keyboard short) is stuck', () => {
    const r = assessViewport({ ...HEALTHY, fixedHeight: 956 - KEYBOARD_H });
    assert.equal(r.state, 'stuck');
    assert.equal(r.reason, 'fixed-layer-height');
});

test('assess: lingering visualViewport.offsetTop is stuck', () => {
    assert.equal(assessViewport({ ...HEALTHY, vvOffsetTop: 24 }).reason, 'visual-viewport-offset');
});

test('assess: innerHeight vs visualViewport mismatch is stuck', () => {
    assert.equal(assessViewport({ ...HEALTHY, vvHeight: 932, fixedHeight: 932 }).reason,
        'inner-vs-visual-height');
});

test('assess: offset fixed layer is stuck', () => {
    assert.equal(assessViewport({ ...HEALTHY, fixedTop: -40 }).reason, 'fixed-layer-offset');
});

test('assess: sub-tolerance rounding is ok', () => {
    const r = assessViewport({ ...HEALTHY, fixedHeight: 956 + C.TOLERANCE_PX, vvOffsetTop: 0.5 });
    assert.equal(r.state, 'ok');
});

test('assess: keyboard up (editing) is never judged', () => {
    const r = assessViewport({ ...HEALTHY, vvHeight: 610, innerHeight: 610, fixedHeight: 956, editing: true });
    assert.deepEqual(r, { state: 'skip', reason: 'editing' });
});

test('assess: pinch zoom is never judged', () => {
    const r = assessViewport({ ...HEALTHY, vvScale: 2, vvHeight: 478, vvOffsetTop: 300 });
    assert.deepEqual(r, { state: 'skip', reason: 'zoomed' });
});

test('assess: no visualViewport API is skipped', () => {
    assert.equal(assessViewport({ ...HEALTHY, vvHeight: null }).state, 'skip');
});

test('isEditable: text fields raise the keyboard, buttons/checkboxes do not', () => {
    assert.equal(isEditable({ tagName: 'INPUT', type: 'text' }), true);
    assert.equal(isEditable({ tagName: 'INPUT', type: 'number' }), true);
    assert.equal(isEditable({ tagName: 'INPUT' }), true);
    assert.equal(isEditable({ tagName: 'TEXTAREA' }), true);
    assert.equal(isEditable({ tagName: 'DIV', isContentEditable: true }), true);
    assert.equal(isEditable({ tagName: 'INPUT', type: 'checkbox' }), false);
    assert.equal(isEditable({ tagName: 'INPUT', type: 'color' }), false);
    assert.equal(isEditable({ tagName: 'BUTTON' }), false);
    assert.equal(isEditable(null), false);
});

// ------------------------------------------------- driver vs buggy WebKit

test('reproduces the bug: without the healer the page stays broken', () => {
    const wk = new FakeWebKit({ scrollY: 1200 });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(60_000);
    assert.equal(wk.fixedHeight, SCREEN_H - KEYBOARD_H, 'fixed layer should remain shrunk');
});

test('heals the stuck fixed layer after the keyboard is dismissed', () => {
    const { wk, healer } = setup({ scrollY: 1200 });
    wk.focusInput();
    wk.clock.advance(1000);
    assert.equal(healer.stats.heals, 0, 'must not act while the keyboard is up');

    wk.dismissKeyboard();
    assert.equal(wk.fixedHeight, SCREEN_H - KEYBOARD_H, 'bug present right after dismissal');
    wk.clock.advance(2000);

    assert.equal(wk.fixedHeight, SCREEN_H, 'fixed layer restored to full height');
    assert.equal(healer.stats.heals, 1);
    assert.equal(healer.stats.recoveries, 1);
    assert.equal(wk.scrollY, 1200, 'scroll position restored exactly');
    assert.equal(healer.stats.lastAssessment.state, 'ok');
});

test('waits CONFIRM_MS before acting (rides out keyboard/toolbar animation)', () => {
    const { wk, healer } = setup({ scrollY: 500 });
    wk.focusInput();
    wk.dismissKeyboard();
    // focusout settle + first sighting, but not yet confirmed
    wk.clock.advance(C.FOCUSOUT_SETTLE_MS + C.CONFIRM_MS - 1);
    assert.equal(healer.stats.heals, 0);
    // transient mismatch resolves on its own -> no heal ever happens
    wk.unstick();
    wk.clock.advance(5000);
    assert.equal(healer.stats.heals, 0);
    assert.deepEqual(wk.scrollCalls, []);
});

test('nudge works at the very top of the page (not clamped to a no-op)', () => {
    const { wk, healer } = setup({ scrollY: 0 });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(2000);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.equal(wk.scrollY, 0);
    assert.equal(healer.stats.recoveries, 1);
});

test('nudge works at the very bottom of the page (where the video was)', () => {
    const { wk, healer } = setup({ scrollY: 3000, scrollMax: 3000 });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(2000);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.equal(wk.scrollY, 3000);
    assert.equal(healer.stats.recoveries, 1);
});

test('escalates when a 1px nudge does not take', () => {
    const { wk, healer } = setup({ scrollY: 800, healsAfterScrolls: 3 });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(5000);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.ok(healer.stats.heals >= 2, 'needed more than one attempt');
    assert.equal(healer.stats.giveUps, 0);
    assert.equal(wk.scrollY, 800);
});

test('gives up after MAX_ATTEMPTS instead of scroll-jittering forever', () => {
    const { wk, healer } = setup({ scrollY: 800, healsAfterScrolls: Infinity });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(60_000);
    assert.equal(healer.stats.heals, C.MAX_ATTEMPTS);
    assert.equal(healer.stats.giveUps, 1);
    assert.equal(wk.scrollY, 800, 'page left where the user had it');
});

test('a fresh trigger after giving up starts a new episode', () => {
    const { wk, healer } = setup({ scrollY: 800, healsAfterScrolls: Infinity });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(60_000);
    assert.equal(healer.stats.heals, C.MAX_ATTEMPTS);
    wk.healsAfterScrolls = 1;
    wk.stuckScrollsSeen = 0;
    wk.fire(wk.listeners, 'pageshow');
    wk.clock.advance(2000);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.equal(healer.stats.recoveries, 1);
});

test('unarmed, it never scrolls: no poll, and a scroll or resize never starts an episode', () => {
    const { wk, healer } = setup({ scrollY: 400 });
    // Metrics that read as stuck, with no keyboard/rotation/pageshow trigger.
    wk.fixedHeight = SCREEN_H - KEYBOARD_H;
    wk.clock.advance(60_000);
    wk.fire(wk.listeners, 'scroll');
    wk.fire(wk.vvListeners, 'resize');
    wk.clock.advance(10_000);
    assert.equal(healer.stats.heals, 0);
    assert.deepEqual(wk.scrollCalls, []);
});

test('focus leaving a button does not arm it', () => {
    const { wk, healer } = setup({ scrollY: 400 });
    wk.fixedHeight = SCREEN_H - KEYBOARD_H;
    wk.fire(wk.listeners, 'focusout', { target: { tagName: 'BUTTON' } });
    wk.clock.advance(10_000);
    assert.equal(healer.stats.heals, 0);
});

test('the arm expires: a mismatch that appears later is left alone', () => {
    const { wk, healer } = setup({ scrollY: 400, bug: false });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.clock.advance(C.FOCUSOUT_SETTLE_MS + C.ARM_MS + 100);
    wk.fixedHeight = SCREEN_H - KEYBOARD_H;
    wk.fire(wk.vvListeners, 'resize');
    wk.clock.advance(10_000);
    assert.equal(healer.stats.heals, 0);
});

test('returning to the tab heals immediately', () => {
    const { wk, healer } = setup({ scrollY: 400 });
    wk.fixedHeight = SCREEN_H - KEYBOARD_H;
    wk.document.visibilityState = 'visible';
    wk.fire(wk.docListeners, 'visibilitychange');
    wk.clock.advance(C.CONFIRM_MS + C.VERIFY_MS + 100);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.equal(healer.stats.recoveries, 1);
});

test('healthy browser: no scrolls ever, through keyboard cycles and zoom', () => {
    const { wk, healer } = setup({ scrollY: 700, bug: false });
    for (let i = 0; i < 5; i++) {
        wk.focusInput();
        wk.clock.advance(800);
        wk.dismissKeyboard();
        wk.clock.advance(800);
    }
    wk.pinchZoom(2);
    wk.clock.advance(10_000);
    wk.pinchZoom(1);
    wk.clock.advance(10_000);
    assert.equal(healer.stats.heals, 0);
    assert.deepEqual(wk.scrollCalls, []);
    assert.ok(healer.stats.checks > 0);
});

test('never acts while a field keeps focus with the keyboard up', () => {
    const { wk, healer } = setup({ scrollY: 700 });
    wk.focusInput();
    wk.fixedHeight = SCREEN_H; // any mismatch while typing is legitimate
    wk.clock.advance(30_000);
    assert.equal(healer.stats.heals, 0);
    assert.deepEqual(wk.scrollCalls, []);
});

test('does no work while the tab is hidden (there is no poll)', () => {
    const { wk, healer } = setup();
    wk.document.visibilityState = 'hidden';
    wk.clock.advance(15_000);
    assert.equal(healer.stats.checks, 0);
});

test('stop() cancels all timers', () => {
    const { wk, healer } = setup();
    healer.stop();
    wk.fixedHeight = 100;
    wk.clock.advance(60_000);
    assert.equal(healer.stats.checks, 0);
});

// --------------------------------------------- scroll gestures (the jump bug)

test('assess: overscroll (rubber-band bounce) is never judged', () => {
    const bouncing = { ...HEALTHY, fixedTop: -120 };
    assert.equal(assessViewport({ ...bouncing, scrollY: 3120, scrollMax: 3000 }).reason, 'overscroll');
    assert.equal(assessViewport({ ...bouncing, scrollY: -60, scrollMax: 3000 }).reason, 'overscroll');
    assert.equal(assessViewport({ ...bouncing, scrollY: 3000, scrollMax: 3000 }).state, 'stuck', 'at rest it is still judged');
});

test('never scrolls the page while it bounces past the bottom', () => {
    const { wk, healer } = setup({ scrollY: 3000, scrollMax: 3000, bug: false });
    wk.fire(wk.listeners, 'pageshow');      // armed, the worst case
    for (let i = 0; i < 20; i++) {          // pull past the bottom...
        wk.pullPastBottom(60 + i * 4);
        wk.clock.advance(100);
    }
    // ...then hold it there: no scroll events, but the 3s safety poll still
    // runs while the page is overscrolled. This is what fired mid-bounce.
    wk.clock.advance(4000);
    assert.equal(healer.stats.heals, 0, 'healer must not fight the bounce');
    assert.deepEqual(wk.scrollCalls, [], 'no programmatic scrolls');
    wk.bounceBack();
    wk.clock.advance(5000);
    assert.equal(healer.stats.heals, 0);
    assert.equal(wk.scrollY, 3000, 'page stays at the bottom');
});

// ----------------------------- user gestures (the 2026-11-29 snap-back bug)

test('scrolling up from the bottom is never undone, even right after a trigger', () => {
    // The recording: at the bottom of Monitor, the user drags the page up and
    // holds; ~1.5s later it slid back to the bottom on its own.
    const { wk, healer } = setup({ scrollY: 3000, scrollMax: 3000, bug: false });
    wk.fire(wk.listeners, 'pageshow');          // arms (as returning to the app does)
    wk.touchStart();
    for (let i = 0; i < 10; i++) { wk.drag(-14); wk.clock.advance(16); }
    wk.clock.advance(1500);                     // finger held still, metrics disagree
    assert.equal(healer.stats.heals, 0, 'no heal while the finger is down');
    assert.deepEqual(wk.scrollCalls, []);
    wk.touchEnd();
    wk.clock.advance(10_000);
    assert.equal(healer.stats.heals, 0);
    assert.deepEqual(wk.scrollCalls, [], 'no programmatic scroll at all');
    assert.equal(wk.scrollY, 2860, 'page stays where the user put it');
});

test('a momentum scroll defers healing until the page is at rest', () => {
    const { wk, healer } = setup({ scrollY: 1200 });
    wk.focusInput();
    wk.dismissKeyboard();                        // stuck for real, and armed
    // momentum: scroll events every frame after the finger lifted (the bug
    // persists through them in this model)
    for (let i = 0; i < 30; i++) {
        wk.scrollY -= 5;
        wk.fire(wk.listeners, 'scroll');
        wk.clock.advance(16);
    }
    wk.clock.advance(C.CONFIRM_MS + 20);       // the check comes due while momentum just ended
    assert.equal(healer.stats.heals, 0, 'never within SCROLL_IDLE_MS of a user scroll');
    assert.ok(healer.stats.deferred > 0);
    wk.clock.advance(2000);
    assert.equal(wk.fixedHeight, SCREEN_H, 'healed once the page came to rest');
    assert.equal(wk.scrollY, 1050, 'at the position the user scrolled to, not before it');
});

test('a touch held down defers healing; it heals after the finger lifts', () => {
    const { wk, healer } = setup({ scrollY: 900 });
    wk.focusInput();
    wk.dismissKeyboard();
    wk.touchStart();
    wk.clock.advance(3000);
    assert.equal(healer.stats.heals, 0);
    wk.fire(wk.listeners, 'touchend', { touches: [] });
    wk.clock.advance(2000);
    assert.equal(wk.fixedHeight, SCREEN_H);
    assert.equal(wk.scrollY, 900);
});
