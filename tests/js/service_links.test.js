// Unit tests for static/service-links.js (LINK button URL resolution).
// Run with `node --test tests/js/` (also driven by tests/test_service_links.py).
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const L = require(path.join(__dirname, '..', '..', 'static', 'service-links.js'));
const T = 'http://{hostname}.local:5001';

test('LAN access keeps the configured .local address', () => {
    assert.equal(L.resolve(T, 'manserv', '192.168.1.164'), 'http://manserv.local:5001');
    assert.equal(L.resolve(T, 'manserv', 'manserv.local'), 'http://manserv.local:5001');
    assert.equal(L.resolve(T, 'manserv', 'localhost'), 'http://manserv.local:5001');
});

test('Tailscale MagicDNS name is reused', () => {
    assert.equal(L.resolve(T, 'manserv', 'manserv.tailc9bbb3.ts.net'),
                 'http://manserv.tailc9bbb3.ts.net:5001');
});

test('Tailscale 100.64/10 address is reused; other 100.x is not', () => {
    assert.equal(L.resolve(T, 'manserv', '100.73.91.18'), 'http://100.73.91.18:5001');
    assert.equal(L.resolve(T, 'manserv', '100.127.0.1'), 'http://100.127.0.1:5001');
    assert.equal(L.resolve(T, 'manserv', '100.63.0.1'), 'http://manserv.local:5001');
    assert.equal(L.resolve(T, 'manserv', '100.128.0.1'), 'http://manserv.local:5001');
});

test('Tailscale IPv6 is reused and bracketed', () => {
    assert.equal(L.resolve(T, 'manserv', '[fd7a:115c:a1e0::4601:5b39]'),
                 'http://[fd7a:115c:a1e0::4601:5b39]:5001');
});

test('bare MagicDNS short name is reused', () => {
    assert.equal(L.resolve(T, 'manserv', 'manserv'), 'http://manserv:5001');
});

test('template without .local still resolves both ways', () => {
    assert.equal(L.resolve('http://{hostname}/admin', 'pi', '192.168.1.5'), 'http://pi/admin');
    assert.equal(L.resolve('http://{hostname}/admin', 'pi', 'pi.tail1.ts.net'), 'http://pi.tail1.ts.net/admin');
});

test('works before stats arrive only when the page host is usable', () => {
    assert.equal(L.resolve(T, undefined, '100.73.91.18'), 'http://100.73.91.18:5001');
    assert.equal(L.resolve(T, undefined, '192.168.1.164'), null);
});

test('fixed URLs pass through untouched', () => {
    assert.equal(L.resolve('https://example.com/x', 'manserv', '100.73.91.18'), 'https://example.com/x');
    assert.equal(L.resolve(null, 'manserv', '100.73.91.18'), null);
});

test('a service on a remote machine: its LAN address, or its Tailscale name for someone coming that way', () => {
    const U = 'http://{host}:8188', pc = { host: '192.168.1.20', tailscale: 'big-pc' };
    assert.equal(L.resolveMachine(U, pc, '192.168.1.5'), 'http://192.168.1.20:8188');
    assert.equal(L.resolveMachine(U, pc, 'pi.local'), 'http://192.168.1.20:8188');
    assert.equal(L.resolveMachine(U, pc, 'pi.tail1.ts.net'), 'http://big-pc:8188');
    assert.equal(L.resolveMachine(U, pc, '100.73.91.18'), 'http://big-pc:8188');
    assert.equal(L.resolveMachine(U, { host: '192.168.1.20' }, '100.73.91.18'), 'http://192.168.1.20:8188');
    assert.equal(L.resolveMachine('http://big-pc/', pc, '192.168.1.5'), 'http://big-pc/');
    assert.equal(L.resolveMachine(null, pc, '192.168.1.5'), null);
});
