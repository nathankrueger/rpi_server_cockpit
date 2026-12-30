/**
 * ServiceLinks — resolve a service's `link_url` template (e.g.
 * "http://{hostname}.local:5001") into a URL the *viewer* can actually reach.
 *
 * `{hostname}` is the server's own hostname, and `.local` names resolve only
 * via mDNS on the server's own LAN. Someone viewing the dashboard over
 * Tailscale (from another network) can't resolve `manserv.local`, so the LINK
 * button was dead for them. The host they loaded the page from, though, is
 * by definition a name/address that reaches this machine — and the linked
 * services run on this same machine — so when the page was reached via
 * Tailscale, the link reuses that host (MagicDNS name or 100.x address).
 * Otherwise (on the LAN) the configured `.local` address is kept.
 *
 * Pure functions, no DOM: loaded in the browser as `window.ServiceLinks`,
 * and under Node via require() for tests/js/service_links.test.js.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    } else {
        root.ServiceLinks = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // Tailscale assigns IPv4 from the CGNAT block 100.64.0.0/10 and IPv6 from
    // fd7a:115c:a1e0::/48; MagicDNS full names end in .ts.net.
    function isTailscaleHost(host) {
        if (!host) return false;
        const h = String(host).toLowerCase().replace(/^\[|\]$/g, '');
        if (h.endsWith('.ts.net')) return true;
        const v4 = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
        if (v4) {
            const a = Number(v4[1]), b = Number(v4[2]);
            return a === 100 && b >= 64 && b <= 127;
        }
        return h.startsWith('fd7a:115c:a1e0:');
    }

    // A dotless name other than localhost (e.g. "manserv") is a MagicDNS
    // short name or a router-DNS name: either way it demonstrably reached this
    // machine, whereas swapping it for "<hostname>.local" might not.
    function isBareName(host) {
        if (!host) return false;
        const h = String(host).toLowerCase();
        return !h.includes('.') && !h.includes(':') && h !== 'localhost';
    }

    function usePageHost(pageHost) {
        return isTailscaleHost(pageHost) || isBareName(pageHost);
    }

    /**
     * @param {string} linkUrl         template from service config
     * @param {string} serverHostname  the server's hostname (system stats)
     * @param {string} pageHost        window.location.hostname
     * @returns {string|null} resolved URL, or null if it can't be built yet
     *   (server hostname not known and the page host isn't usable).
     */
    function resolve(linkUrl, serverHostname, pageHost) {
        if (!linkUrl) return null;
        if (linkUrl.indexOf('{hostname}') === -1) return linkUrl;
        if (usePageHost(pageHost)) {
            let host = String(pageHost).replace(/^\[|\]$/g, '');
            if (host.includes(':')) host = '[' + host + ']';   // IPv6 literal
            return linkUrl.replace(/\{hostname\}(\.local)?/g, host);
        }
        if (!serverHostname) return null;
        return linkUrl.replace(/\{hostname\}/g, serverHostname);
    }

    /**
     * The same for a service on a remote machine: `{host}` is that machine's
     * LAN address, or its Tailscale name (`tailscale` in its config) for
     * someone viewing over Tailscale, who may be on another network.
     */
    function resolveMachine(linkUrl, machine, pageHost) {
        if (!linkUrl) return null;
        const host = (usePageHost(pageHost) && machine.tailscale) || machine.host;
        return host ? linkUrl.replace(/\{host\}/g, host) : null;
    }

    return {
        resolve: resolve,
        resolveMachine: resolveMachine,
        utils: { isTailscaleHost: isTailscaleHost, isBareName: isBareName, usePageHost: usePageHost },
    };
});
