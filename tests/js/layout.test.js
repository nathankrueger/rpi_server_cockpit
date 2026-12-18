// Unit tests for the pure sizing math in static/layout.js.
// Run with `node --test tests/js/` (also driven by tests/test_layout.py).
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const L = require(path.join(__dirname, '..', '..', 'static', 'layout.js'));
const { mediumSpan, spanForWidth, snap, clamp, storageKey } = L.utils;

test('12-column grid', () => {
    assert.equal(L.COLS, 12);
});

test('medium containers map spans to thirds / halves / full', () => {
    assert.equal(mediumSpan(1), 4);
    assert.equal(mediumSpan(3), 4);
    assert.equal(mediumSpan(4), 6);
    assert.equal(mediumSpan(6), 6);
    assert.equal(mediumSpan(7), 6);
    assert.equal(mediumSpan(8), 12);
    assert.equal(mediumSpan(12), 12);
});

test('pointer width snaps to the nearest whole column (gap-aware)', () => {
    // 12 columns of 80px with 10px gaps: span n covers n*80 + (n-1)*10
    const colW = 80;
    const gap = 10;
    const width = n => n * colW + (n - 1) * gap;
    for (let n = 1; n <= 12; n++) {
        assert.equal(spanForWidth(width(n), colW, gap, 1, 12), n, `exact span ${n}`);
        assert.equal(spanForWidth(width(n) + 30, colW, gap, 1, 12), n, `a bit wider still ${n}`);
    }
    assert.equal(spanForWidth(width(3) + 50, colW, gap, 1, 12), 4, 'past the midpoint rounds up');
});

test('spans clamp to the allowed range', () => {
    assert.equal(spanForWidth(5, 80, 10, 2, 12), 2);
    assert.equal(spanForWidth(99999, 80, 10, 2, 12), 12);
    assert.equal(clamp(15, 1, 12), 12);
    assert.equal(clamp(-3, 1, 12), 1);
});

test('heights snap to the step', () => {
    assert.equal(snap(301, 4), 300);
    assert.equal(snap(302, 4), 304);
    assert.equal(snap(0, 4), 0);
});

test('storage keys are namespaced per device class and page', () => {
    // no window.Cockpit under Node -> the full (desktop) class
    assert.equal(storageKey('dashboard', 'services'), 'cockpit.layout.full.dashboard.services');
    assert.equal(storageKey('dashboard', 'services', 'compact'), 'cockpit.layout.compact.dashboard.services');
});

test('a compact device falls back to the full layout; full has no fallback', () => {
    const { fallbackKey } = L.utils;
    assert.equal(fallbackKey('charts', 'charts', 'compact'), 'cockpit.layout.full.charts.charts');
    assert.equal(fallbackKey('charts', 'charts', 'full'), null);
});

test('heights snap to whole rows, never below the minimum', () => {
    const { snapHeight } = L.utils;
    assert.equal(L.ROW_H, 40);
    assert.equal(snapHeight(299), 280);
    assert.equal(snapHeight(301), 320);
    assert.equal(snapHeight(10), 40);
    assert.equal(snapHeight(10, 72), 80, 'minimum rounds up to a whole row');
    assert.equal(snapHeight(118, 72), 120);
    // a legacy 4px-snapped saved height lands on the row grid
    assert.equal(snapHeight(364, 72) % 40, 0);
});

test('a phone-width drag picks half or full, whichever is nearer', () => {
    const { narrowSpan } = L.utils;
    assert.equal(narrowSpan(100, 360), 6);
    assert.equal(narrowSpan(180, 360), 6);
    assert.equal(narrowSpan(269, 360), 6);
    assert.equal(narrowSpan(270, 360), 12, 'three quarters of the way is the switch');
    assert.equal(narrowSpan(360, 360), 12);
    assert.equal(narrowSpan(500, 360), 12, 'dragged past the edge');
});
