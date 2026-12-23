/**
 * Data management dialog (Charts page → Data): rename / merge nodes, clear
 * ranges, retention policies, backups and the operation journal.
 *
 * Talks to /api/data/* (timeseries/data_routes.py). Every destructive
 * action shows a server-computed preview first, then asks for confirmation;
 * long operations run as server jobs whose progress is polled here. The
 * server always re-plans (the preview is information, not an instruction).
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const DAY = 86400;
    const LIVE_WINDOW_S = 30 * 60;
    const RETENTION_CHOICES = [
        { days: null, label: 'Forever' },
        { days: 1825, label: '5 years' },
        { days: 730, label: '2 years' },
        { days: 365, label: '1 year' },
        { days: 182, label: '6 months' },
        { days: 91, label: '3 months' },
        { days: 30, label: '1 month' },
    ];

    let overview = null;
    let meta = {};          // series id -> {name, units, category} (built-in + external)
    let tab = 'nodes';
    let jobPoll = null;
    let draftPolicies = null;
    const $ = (id) => document.getElementById(id);

    // ------------------------------------------------------------ format
    const fmtCount = (n) => {
        n = n || 0;
        if (n >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`;
        if (n >= 1e4) return `${Math.round(n / 1e3)}k`;
        return n.toLocaleString();
    };
    const fmtBytes = (b) => C.formatBytes(b);
    const fmtDate = (t) => t ? new Date(t * 1000).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' }) : '—';
    // "Nov 14" this year, "Nov 14, 2025" otherwise
    const fmtShortDate = (t) => {
        if (!t) return '—';
        const d = new Date(t * 1000);
        return d.toLocaleDateString([], d.getFullYear() === new Date().getFullYear() ? { month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' });
    };
    const fmtWhen = (t) => t ? new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '—';
    const retentionLabel = (days) => {
        if (days === null || days === undefined) return 'Forever';
        const hit = RETENTION_CHOICES.find(c => c.days === days);
        return hit ? hit.label : `${days} days`;
    };
    // relative within a week ("4h ago", "Mon 2:04 PM"), a date beyond ("Feb 14, 2026")
    const ago = (t) => (!t ? 'never' : Date.now() / 1000 - t > 6 * DAY ? fmtShortDate(t) : C.formatAgo(t * 1000));
    const isLive = (last) => last && Date.now() / 1000 - last < LIVE_WINDOW_S;

    function seriesName(id) {
        return (meta[id] && meta[id].name) || id;
    }

    // ------------------------------------------------------------ load
    async function load(force) {
        const body = $('data-body');
        if (tab === 'sources' && !overview) render();     // needs no overview: draw now
        if (!overview && tab !== 'sources') {
            C.clear(body).appendChild(h('div.data-loading', h('div.skeleton', { style: { height: '120px' } }),
                h('div.skeleton', { style: { height: '120px' } }), h('div.skeleton', { style: { height: '120px' } })));
        }
        $('data-refresh').classList.add('spinning');
        try {
            const [ov, list] = await Promise.all([
                C.fetchJSON(`/api/data/overview${force ? '?refresh=1' : ''}`, { cache: 'no-store' }, 60000),
                C.fetchJSON('/api/timeseries/list', {}, 15000).catch(() => []),
            ]);
            overview = ov;
            meta = {};
            (list || []).forEach(t => { meta[t.id] = t; });
            Object.values(ov.external || {}).forEach(t => { meta[t.id] = Object.assign({}, meta[t.id], t); });
            if (!draftPolicies) draftPolicies = Object.assign({}, ov.policies);
            renderSummary();
            render();
            if (ov.job) watchJob(ov.job.id);
        } catch (e) {
            if (tab !== 'sources') C.clear(body).appendChild(h('div.empty', icon('alert-triangle'), h('div.empty-title', { text: 'Couldn’t load data' }), h('div', { text: e.message })));
        } finally {
            $('data-refresh').classList.remove('spinning');
        }
    }

    function totals() {
        const stats = overview.stats || {};
        let samples = 0;
        Object.values(stats).forEach(s => { samples += s.count; });
        return { samples, series: Object.keys(stats).length };
    }

    function renderSummary() {
        const el = $('data-summary');
        const t = totals();
        const d = overview.disk;
        const b = overview.backup;
        const stat = (iconName, label, value, title) => h('div.data-stat', { title: title || '' },
            icon(iconName), h('div', h('div.data-stat-val.tnum', { text: value }), h('div.data-stat-label', { text: label })));
        C.clear(el).append(
            stat('activity', 'samples', fmtCount(t.samples), t.samples.toLocaleString()),
            stat('chart', 'series', String(t.series)),
            stat('radio', 'nodes', String((overview.nodes || []).length)),
            stat('database', 'database', fmtBytes(d.db_size)),
            stat('disk', 'free on disk', fmtBytes(d.free), `${fmtBytes(d.free)} free of ${fmtBytes(d.total)}`),
            stat('archive', 'backup', b ? ago(b.created) : 'none', b ? `${fmtBytes(b.size)} · ${b.reason || ''}` : 'No backup yet'));
    }

    // ------------------------------------------------------------ tabs
    function selectTab(name) {
        tab = name;
        document.querySelectorAll('#data-tabs [role="tab"]').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === name ? 'true' : 'false'));
        render();
    }

    function render() {
        // Sources needs nothing from the overview (seconds on a big DB), and
        // draws itself: an overview landing later just refetches its status.
        if (tab === 'sources') {
            if (window.DataSources) window.DataSources.render($('data-body'));
            return;
        }
        if (window.DataSources) window.DataSources.stop();
        if (!overview) return;
        const body = $('data-body');
        C.clear(body);
        ({ nodes: renderNodes, series: renderSeries, retention: renderRetention, activity: renderActivity })[tab](body);
    }

    // ------------------------------------------------------------ nodes
    function renderNodes(body) {
        const nodes = overview.nodes || [];
        if (!nodes.length) {
            body.appendChild(h('div.empty', icon('radio'), h('div.empty-title', { text: 'No sensor nodes yet' }),
                h('div', { text: 'Nodes appear when a gateway pushes readings to this server.' })));
            return;
        }
        let lo = Infinity;
        let hi = -Infinity;
        nodes.forEach(n => { if (n.first) lo = Math.min(lo, n.first); if (n.last) hi = Math.max(hi, n.last); });
        body.appendChild(h('p.data-intro', { text: 'Each node is a sensor board and the series it reports. Rename one to give it a friendly name; rename it to an existing node to merge their history into one set of series.' }));
        const grid = h('div.node-grid');
        nodes.forEach(n => grid.appendChild(nodeCard(n, lo, hi)));
        body.appendChild(grid);
    }

    function measureOf(id, node) {
        const m = meta[id];
        const name = (m && m.name) || id;
        return name.startsWith(node.name + ' ') ? name.slice(node.name.length + 1) : name;
    }

    function nodeCard(node, lo, hi) {
        const live = isLive(node.last);
        const span = hi > lo && node.first ? { left: ((node.first - lo) / (hi - lo)) * 100, width: Math.max(1.5, ((node.last - node.first) / (hi - lo)) * 100) } : null;
        const card = h('div.node-card', { dataset: { node: node.name } },
            h('div.node-head',
                h('span.node-name', { text: node.name, title: node.name }),
                h('div.node-actions',
                    h('button.btn.btn-sm.rename-btn', { type: 'button', onclick: () => openRename(card, node) }, icon('pencil'), 'Rename / merge'),
                    h('button.btn.btn-sm.btn-ghost.btn-icon.node-delete', {
                        type: 'button', 'aria-label': `Delete ${node.name}`, title: 'Delete this node and all its data',
                        onclick: (e) => confirmDeleteNode(node, e.currentTarget),
                    }, icon('trash')))),
            // Own row, full card width: beside the button the chip got clipped
            h('div.node-aliases',
                h('span', { class: `chip node-seen ${live ? 'ok' : ''}` }, h('span', { class: `dot ${live ? 'ok live' : ''}` }), live ? 'Live' : `Last seen ${ago(node.last)}`),
                (node.radio_ids || []).map(r => h('span.chip.node-radio', { title: 'Radio id, as reported by the gateway' }, icon('radio'), r))),
            (node.gateways || []).length > 1 ? h('div.callout.warn.node-gateways', icon('alert-triangle'),
                h('span', { text: `Comes from ${node.gateways.length} gateways: ${node.gateways.join(', ')}. If those are different sensors that share the name, their readings are mixing into one line: rename one on its gateway.` })) : null,
            h('div.node-measures', node.series.map(id => h('span.measure-pill', { title: id }, measureOf(id, node)))),
            h('div.node-stats.tnum',
                h('span', h('b', { text: fmtCount(node.count) }), ' samples'),
                h('span', { text: `${fmtDate(node.first)} → ${live ? 'now' : fmtDate(node.last)}` })),
            span ? h('div.node-span', { title: 'History, relative to all nodes' }, h('div.node-span-bar', { style: { left: `${span.left}%`, width: `${Math.min(span.width, 100 - span.left)}%` } })) : null,
            h('div.node-rename', { hidden: true }));
        return card;
    }

    function openRename(card, node) {
        document.querySelectorAll('.node-card.is-renaming').forEach(c => {
            if (c !== card) { c.classList.remove('is-renaming'); c.querySelector('.node-rename').hidden = true; }
        });
        const panel = card.querySelector('.node-rename');
        if (!panel.hidden) { panel.hidden = true; card.classList.remove('is-renaming'); return; }
        card.classList.add('is-renaming');
        panel.hidden = false;
        C.clear(panel);
        // Same radio first: renaming an old radio-id node into its alias is the common merge
        const myRadios = new Set(node.radios || []);
        const sameRadio = (n) => (n.radios || []).some(r => myRadios.has(r));
        const others = (overview.nodes || []).filter(n => n.name !== node.name)
            .sort((a, b) => (sameRadio(b) - sameRadio(a)) || a.name.localeCompare(b.name));
        const input = h('input.input.rename-input', {
            type: 'text', placeholder: 'New name, or an existing node to merge into', autocomplete: 'off', spellcheck: 'false',
            'aria-label': `New name for ${node.name}`, role: 'combobox', 'aria-autocomplete': 'list',
        });
        const suggestions = h('div.rename-suggest', { role: 'listbox', hidden: true });
        const preview = h('div.rename-preview');
        const actions = h('div.rename-actions');
        panel.append(
            h('label.field-label', { text: `Rename ${node.name} to` }),
            h('div.rename-combo', icon('pencil'), input, suggestions),
            preview, actions);

        const showSuggestions = () => {
            const q = input.value.trim().toLowerCase();
            // an exact pick needs no list (it would cover the preview)
            const matches = others.some(n => n.name.toLowerCase() === q) ? []
                : others.filter(n => !q || n.name.toLowerCase().includes(q)).slice(0, 8);
            C.clear(suggestions);
            matches.forEach(n => {
                const same = sameRadio(n);
                const other = !same && myRadios.size && (n.radios || []).length;
                const item = h('button.suggest-item', { type: 'button', role: 'option' },
                    h('span.suggest-name', { text: n.name }),
                    h('span.chip.accent', icon('merge'), 'merge'),
                    same ? h('span.chip.ok.suggest-radio', { title: `Also radio ${[...myRadios].join(', ')}` }, icon('radio'), 'same radio') : null,
                    other ? h('span.suggest-radio-other', { title: 'A different radio' }, icon('radio'), n.radios.join(', ')) : null,
                    h('span.suggest-meta.tnum', { text: `${n.series.length} series · ${fmtCount(n.count)}` }));
                item.addEventListener('mousedown', (e) => { e.preventDefault(); input.value = n.name; suggestions.hidden = true; plan(); });
                suggestions.appendChild(item);
            });
            suggestions.hidden = !matches.length;
        };
        let seq = 0;
        let timer = null;
        const plan = () => {
            clearTimeout(timer);
            const to = input.value.trim();
            if (!to) { C.clear(preview); C.clear(actions); return; }
            timer = setTimeout(async () => {
                const mine = ++seq;
                C.clear(preview).appendChild(h('div.rename-loading', icon('refresh', 'spin'), 'Working out what would change…'));
                C.clear(actions);
                try {
                    const res = await C.postJSON('/api/data/rename/plan', { from: node.name, to }, 60000);
                    if (mine !== seq) return;
                    renderPlan(res.plan, node, preview, actions);
                } catch (e) {
                    if (mine !== seq) return;
                    C.clear(preview).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
                }
            }, 350);
        };
        input.addEventListener('input', () => { showSuggestions(); plan(); });
        input.addEventListener('focus', showSuggestions);
        input.addEventListener('blur', () => setTimeout(() => { suggestions.hidden = true; }, 120));
        input.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.stopPropagation(); suggestions.hidden = true; } });
        setTimeout(() => input.focus(), 30);
    }

    function renderPlan(plan, node, preview, actions) {
        C.clear(preview);
        C.clear(actions);
        const kinds = new Set(plan.moves.map(m => m.kind));
        const verb = plan.merge_into_existing ? 'merge' : (kinds.has('relabel') && kinds.size === 1 ? 'relabel' : 'rename');
        const head = {
            merge: `Merges ${node.name}'s history into ${plan.to}`,
            rename: `Renames ${node.name} to ${plan.to}`,
            relabel: `Changes how ${node.name} is labelled (the series ids stay the same)`,
        }[verb];
        const rows = h('div.plan-rows', plan.moves.map(mv => h('div.plan-row',
            h('span.plan-from', { text: mv.from_name, title: mv.from_id }),
            icon('arrow-right'),
            h('span.plan-to', { text: mv.to_name, title: mv.to_id }),
            h('span', { class: `chip ${mv.kind === 'merge' ? 'accent' : mv.kind === 'relabel' ? '' : 'info'}` }, mv.kind),
            h('span.plan-n.tnum', { text: mv.kind === 'relabel' ? '—' : fmtCount(mv.samples) }))));
        preview.append(h('div.plan-head', icon(verb === 'merge' ? 'merge' : 'pencil'), h('span', { text: head })), rows);
        if (plan.overlap) {
            preview.appendChild(h('div.callout.info', icon('info'),
                h('span', { text: `${plan.overlap.toLocaleString()} sample${plan.overlap === 1 ? '' : 's'} share a timestamp with ${plan.to}; ${plan.to}'s value is kept for those.` })));
        }
        if (isLive(plan.last_sample) && verb !== 'relabel') {
            preview.appendChild(h('div.callout.warn', icon('alert-triangle'),
                h('span', { text: `${node.name} received data ${ago(plan.last_sample)}. If the gateway still publishes under this name, new readings will recreate it; set the alias on the gateway first.` })));
        }
        const warnings = plan.warnings || [];
        warnings.forEach(w => preview.appendChild(h('div.callout.bad.radio-warning', icon('radio'),
            h('span', h('b', { text: `${w}. ` }), 'These look like two different sensors. Merge only if one replaced the other.'))));
        (plan.problems || []).forEach(p => preview.appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: p }))));
        if (plan.problems && plan.problems.length) return;

        const backupBox = backupCheckbox();
        const risky = warnings.length > 0;
        const go = h(`button.btn.${risky ? 'btn-danger-solid' : 'btn-primary'}`, { type: 'button' }, icon(verb === 'merge' ? 'merge' : 'check'),
            verb === 'merge' ? (risky ? 'Merge anyway' : `Merge into ${plan.to}`) : verb === 'relabel' ? 'Update label' : `Rename to ${plan.to}`);
        go.addEventListener('click', async () => {
            const what = `${plan.samples.toLocaleString()} samples move to ${plan.to}. Charts and sensor tiles that use ${node.name} switch over automatically.${backupBox.checked() ? ' A backup is taken first.' : ' No backup will be taken.'}`;
            const ok = await C.confirm({
                title: verb === 'merge' ? `Merge ${node.name} into ${plan.to}?` : `Rename ${node.name} to ${plan.to}?`,
                body: verb === 'relabel' ? 'Only the display name and tags change.' : (risky ? `${warnings.join('. ')}. ${what}` : what),
                confirmLabel: verb === 'merge' ? (risky ? 'Merge anyway' : 'Merge') : 'Rename',
                danger: risky || !backupBox.checked(),
                tone: risky ? 'bad' : null,
                icon: risky ? 'radio' : 'alert-triangle',
            });
            if (!ok) return;
            go.disabled = true;
            try {
                const res = await C.postJSON('/api/data/rename', { from: node.name, to: plan.to, backup: backupBox.checked() }, 60000);
                watchJob(res.job.id);
            } catch (e) {
                go.disabled = false;
                C.toast(e.message, 'error', 8000);
            }
        });
        actions.append(backupBox.el, h('span.spacer'), go);
    }

    /** "Back up first" checkbox; defaults on unless a backup was taken in the last 15 minutes. */
    function backupCheckbox() {
        const recent = overview.backup && Date.now() / 1000 - overview.backup.created < 15 * 60;
        const canBackup = overview.disk.can_backup;
        const cb = h('input', { type: 'checkbox' });
        cb.checked = canBackup && !recent;
        cb.disabled = !canBackup;
        const note = !canBackup
            ? `not enough disk space (needs ${fmtBytes(overview.disk.backup_needs)})`
            : recent ? `last backup ${ago(overview.backup.created)}` : `${fmtBytes(overview.disk.db_size)}, about ${Math.max(5, Math.round(overview.disk.db_size / 1.3e8))} s`;
        const el = h('label.backup-check', cb,
            h('span.backup-text', h('span', 'Back up the database first'), h('span.subtle', { text: note })));
        return { el, checked: () => cb.checked };
    }

    // ------------------------------------------------------------ delete node
    async function confirmDeleteNode(node, btn) {
        if (btn.disabled) return;
        btn.disabled = true;
        C.clear(btn).append(icon('refresh', 'spin'));
        let plan;
        try {
            // The server resolves the node's series itself, now, not from this (maybe stale) page
            plan = (await C.postJSON('/api/data/delete_node/plan', { name: node.name }, 60000)).plan;
        } catch (e) {
            C.toast(e.message, 'error', 8000);
            return;
        } finally {
            btn.disabled = false;
            C.clear(btn).append(icon('trash'));
        }
        const live = isLive(plan.last);
        const backupBox = backupCheckbox();
        const stat = (value, label) => h('div.delete-stat', h('b.tnum', { text: value }), h('span', { text: label }));
        const note = h('p.delete-note');
        const updateNote = () => {
            note.textContent = backupBox.checked()
                ? 'Charts using these series will show nothing for them. Restoring the backup is the only way back.'
                : 'Charts using these series will show nothing for them. Without a backup this can’t be undone.';
            note.classList.toggle('is-bad', !backupBox.checked());
        };
        backupBox.el.addEventListener('change', updateNote);
        updateNote();
        const content = h('div.delete-node',
            h('div.delete-stats',
                stat(fmtCount(plan.samples), plan.samples === 1 ? 'sample' : 'samples'),
                stat(String(plan.series.length), 'series'),
                stat(plan.first ? `${fmtShortDate(plan.first)} → ${live ? 'now' : fmtShortDate(plan.last)}` : '—', 'history')),
            h('div.delete-list', { role: 'list' }, plan.series.map(s => h('div.delete-series', { role: 'listitem', title: s.id },
                h('span.delete-series-name', { text: measureOf(s.id, node) }),
                h('span.delete-series-meta.tnum', { text: s.samples ? `${fmtCount(s.samples)} · ${s.units || '—'}` : 'no data' })))),
            live ? h('div.callout.warn', icon('alert-triangle'),
                h('span', { text: `${node.name} is still reporting, so it will reappear with new readings. Stop or rename it on the gateway first to keep it gone.` })) : null,
            note,
            backupBox.el);
        const ok = await C.confirm({
            title: `Delete ${node.name}?`, content, icon: 'trash', tone: 'bad', wide: true,
            confirmLabel: plan.samples ? `Delete ${fmtCount(plan.samples)} samples` : 'Delete node',
        });
        if (!ok) return;
        try {
            const res = await C.postJSON('/api/data/delete_node', { name: node.name, backup: backupBox.checked() }, 60000);
            watchJob(res.job.id);
        } catch (e) {
            C.toast(e.message, 'error', 8000);
        }
    }

    // ------------------------------------------------------------ series
    function renderSeries(body) {
        const stats = overview.stats || {};
        const policies = overview.policies || {};
        const ids = Object.keys(Object.assign({}, stats, overview.external || {}));
        const search = h('input.input', { type: 'search', placeholder: 'Filter series…', 'aria-label': 'Filter series' });
        const selected = new Set();
        // Header stays put; only the rows scroll (and fill the dialog's height)
        const rows = h('div.series-rows', { role: 'rowgroup' });
        const list = h('div.series-table', { role: 'table' },
            h('div.series-row.series-header', { role: 'row' },
                h('span'), h('span', { text: 'Series' }), h('span', { text: 'Samples' }), h('span', { text: 'History' }), h('span', { text: 'Keeps' })),
            rows);
        const bar = h('div.selection-bar', { hidden: true });
        const drawer = h('div.clear-drawer', { hidden: true });
        const nodeOf = (id) => {
            const m = overview.external && overview.external[id];
            return m && m.tags && m.tags[0] && id.startsWith(m.tags[0].toLowerCase().replace(/[ -]/g, '_') + '_') ? m.tags[0] : null;
        };
        const effective = (id) => {
            if (`series:${id}` in policies) return policies[`series:${id}`];
            const n = nodeOf(id);
            if (n && `node:${n}` in policies) return policies[`node:${n}`];
            return policies['*'] === undefined ? null : policies['*'];
        };
        const rowsFor = (q) => ids
            .filter(id => !q || `${seriesName(id)} ${id} ${nodeOf(id) || ''}`.toLowerCase().includes(q))
            .sort((a, b) => seriesName(a).localeCompare(seriesName(b)));
        const draw = () => {
            C.clear(rows);
            const q = search.value.trim().toLowerCase();
            const shown = rowsFor(q);
            if (!shown.length) rows.appendChild(h('div.series-empty.subtle', { text: q ? `No series match “${search.value.trim()}”` : 'No series yet' }));
            shown.forEach(id => {
                const st = stats[id] || { count: 0 };
                const cb = h('input', { type: 'checkbox', 'aria-label': `Select ${seriesName(id)}` });
                cb.checked = selected.has(id);
                cb.addEventListener('change', () => { if (cb.checked) selected.add(id); else selected.delete(id); updateBar(); });
                rows.appendChild(h('label.series-row', { role: 'row' },
                    cb,
                    h('span.series-cell',
                        h('span.series-name', { text: seriesName(id) }),
                        h('span.series-id.mono', { text: id })),
                    h('span.tnum', { text: st.count ? fmtCount(st.count) : 'no data', title: (st.count || 0).toLocaleString() }),
                    h('span.tnum.subtle', { text: st.count ? `${fmtDate(st.first)} → ${isLive(st.last) ? 'now' : fmtDate(st.last)}` : '—' }),
                    h('span', h('span.chip', { text: retentionLabel(effective(id)) }))));
            });
        };
        const updateBar = () => {
            C.clear(bar);
            bar.hidden = selected.size === 0;
            if (!selected.size) { drawer.hidden = true; return; }
            const builtins = [...selected].filter(id => !(overview.external || {})[id]);
            bar.append(h('span', h('b', { text: String(selected.size) }), ` series selected`),
                h('span.spacer'),
                h('button.btn.btn-sm', { type: 'button', onclick: () => openClear(drawer, [...selected]) }, icon('scissors'), 'Clear a range…'),
                h('button.btn.btn-sm.btn-danger', { type: 'button', disabled: builtins.length > 0, title: builtins.length ? 'Built-in series can only be cleared' : 'Delete the series and all their samples', onclick: () => deleteSeries([...selected]) }, icon('trash'), 'Delete…'),
                h('button.btn.btn-sm.btn-ghost', { type: 'button', onclick: () => { selected.clear(); draw(); updateBar(); } }, 'Clear selection'));
        };
        search.addEventListener('input', draw);
        body.append(h('div.series-toolbar', h('div.chip-search', icon('search'), search),
            h('span.subtle', { text: 'Select series to clear a range or delete them.' })), bar, drawer, list);
        draw();
    }

    function openClear(drawer, ids) {
        drawer.hidden = false;
        C.clear(drawer);
        const presets = [
            { label: 'Older than 5 years', days: 1825 }, { label: '1 year', days: 365 }, { label: '6 months', days: 182 },
            { label: '1 month', days: 30 }, { label: 'Everything', all: true }, { label: 'Custom range', custom: true },
        ];
        let choice = null;
        const seg = h('div.segmented.clear-presets');
        const custom = h('div.clear-custom', { hidden: true },
            h('input.input.input-sm', { type: 'datetime-local', 'aria-label': 'From' }), icon('arrow-right'),
            h('input.input.input-sm', { type: 'datetime-local', 'aria-label': 'To' }));
        const count = h('div.clear-count');
        const actions = h('div.rename-actions');
        const range = () => {
            if (!choice) return null;
            if (choice.all) return { start: null, end: null };
            if (choice.custom) {
                const [a, b] = custom.querySelectorAll('input');
                if (!a.value || !b.value) return null;
                return { start: new Date(a.value).getTime() / 1000, end: new Date(b.value).getTime() / 1000 };
            }
            return { start: null, end: Date.now() / 1000 - choice.days * DAY };
        };
        let seq = 0;
        const refresh = async () => {
            C.clear(actions);
            const r = range();
            if (!r) { C.clear(count); return; }
            if (r.start !== null && r.end !== null && r.start > r.end) {
                C.clear(count).appendChild(h('div.callout.bad', icon('alert-circle'), 'The start must be before the end'));
                return;
            }
            const mine = ++seq;
            C.clear(count).appendChild(h('div.rename-loading', icon('refresh', 'spin'), 'Counting…'));
            try {
                const res = await C.postJSON('/api/data/clear/plan', { series_ids: ids, start: r.start, end: r.end }, 60000);
                if (mine !== seq) return;
                const n = res.samples;
                C.clear(count).appendChild(h('div', { class: `callout ${n ? 'warn' : ''}` }, icon(n ? 'alert-triangle' : 'info'),
                    h('span', { text: n ? `Deletes ${n.toLocaleString()} sample${n === 1 ? '' : 's'} from ${ids.length} series. This can’t be undone (except from the backup).` : 'Nothing in that range.' })));
                if (!n) return;
                const backupBox = backupCheckbox();
                const go = h('button.btn.btn-danger-solid', { type: 'button' }, icon('trash'), `Delete ${fmtCount(n)} samples`);
                go.addEventListener('click', async () => {
                    const ok = await C.confirm({ title: `Delete ${n.toLocaleString()} samples?`, body: `From ${ids.length} series${r.end ? `, up to ${fmtWhen(r.end)}` : ''}.${backupBox.checked() ? ' A backup is taken first.' : ''}`, confirmLabel: 'Delete' });
                    if (!ok) return;
                    go.disabled = true;
                    try {
                        const job = await C.postJSON('/api/data/clear', { series_ids: ids, start: r.start, end: r.end, backup: backupBox.checked() }, 60000);
                        drawer.hidden = true;
                        watchJob(job.job.id);
                    } catch (e) {
                        go.disabled = false;
                        C.toast(e.message, 'error', 8000);
                    }
                });
                actions.append(backupBox.el, h('span.spacer'), go);
            } catch (e) {
                if (mine !== seq) return;
                C.clear(count).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
            }
        };
        presets.forEach(p => {
            const b = h('button', { type: 'button', 'aria-pressed': 'false' }, p.label);
            b.addEventListener('click', () => {
                choice = p;
                seg.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
                custom.hidden = !p.custom;
                refresh();
            });
            seg.appendChild(b);
        });
        custom.querySelectorAll('input').forEach(i => i.addEventListener('change', refresh));
        drawer.append(h('div.drawer-title', icon('scissors'), h('span', { text: `Clear data from ${ids.length} series` })), seg, custom, count, actions);
    }

    async function deleteSeries(ids) {
        const total = ids.reduce((n, id) => n + ((overview.stats[id] || {}).count || 0), 0);
        const ok = await C.confirm({
            title: `Delete ${ids.length} series?`,
            body: `Removes ${ids.map(seriesName).slice(0, 4).join(', ')}${ids.length > 4 ? '…' : ''} and all ${total.toLocaleString()} of their samples. If a gateway still reports them, they will reappear. A backup is taken first.`,
            confirmLabel: 'Delete series',
        });
        if (!ok) return;
        try {
            const res = await C.postJSON('/api/data/delete_series', { series_ids: ids, backup: overview.disk.can_backup }, 60000);
            watchJob(res.job.id);
        } catch (e) {
            C.toast(e.message, 'error', 8000);
        }
    }

    // ------------------------------------------------------------ retention
    function retentionPicker(value, onPick) {
        const seg = h('div.segmented.retention-seg');
        RETENTION_CHOICES.forEach(c => {
            const b = h('button', { type: 'button', 'aria-pressed': (c.days === value || (c.days === null && (value === null || value === undefined))) ? 'true' : 'false' }, c.label);
            b.addEventListener('click', () => {
                seg.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
                onPick(c.days);
            });
            seg.appendChild(b);
        });
        return seg;
    }

    function renderRetention(body) {
        const sched = overview.schedule || {};
        const last = sched.last_run;
        const nextIn = sched.next_run ? C.formatDuration(sched.next_run - Date.now() / 1000) : '';
        const saved = JSON.stringify(overview.policies || {});
        const dirty = () => JSON.stringify(cleanPolicies(draftPolicies)) !== saved;
        const preview = h('div.retention-preview');
        const saveBtn = h('button.btn.btn-primary', { type: 'button' }, icon('check'), 'Save policy');
        const runBtn = h('button.btn', { type: 'button' }, icon('scissors'), 'Apply now…');
        let seq = 0;
        let timer = null;
        const refreshPreview = () => {
            saveBtn.disabled = !dirty();
            clearTimeout(timer);
            timer = setTimeout(async () => {
                const mine = ++seq;
                C.clear(preview).appendChild(h('div.rename-loading', icon('refresh', 'spin'), 'Checking what would be pruned…'));
                try {
                    const res = await C.postJSON('/api/data/retention/preview', { policies: cleanPolicies(draftPolicies) }, 60000);
                    if (mine !== seq) return;
                    const n = res.samples;
                    C.clear(preview).appendChild(h('div', { class: `callout ${n ? 'warn' : 'ok'}` }, icon(n ? 'alert-triangle' : 'check-circle'),
                        h('span', { text: n ? `With these settings the next run deletes ${n.toLocaleString()} samples from ${res.plan.length} series.` : 'With these settings nothing is old enough to delete.' })));
                } catch (e) {
                    if (mine !== seq) return;
                    C.clear(preview).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
                }
            }, 300);
        };

        const overrides = h('div.override-list');
        const drawOverrides = () => {
            C.clear(overrides);
            const scopes = Object.keys(draftPolicies).filter(s => s !== '*').sort();
            if (!scopes.length) overrides.appendChild(h('div.subtle', { text: 'No overrides: every series follows the default.' }));
            scopes.forEach(scope => {
                const [kind, ...rest] = scope.split(':');
                const target = rest.join(':');
                overrides.appendChild(h('div.override-row',
                    h('span.override-scope', h('span', { class: `chip ${kind === 'node' ? 'accent' : 'info'}` }, kind), h('span', { text: kind === 'series' ? seriesName(target) : target, title: target })),
                    retentionPicker(draftPolicies[scope], (d) => { draftPolicies[scope] = d; refreshPreview(); }),
                    h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', title: 'Remove override', 'aria-label': 'Remove override',
                        onclick: () => { delete draftPolicies[scope]; drawOverrides(); refreshPreview(); } }, icon('x'))));
            });
        };
        const addSel = h('select.select.select-sm', { 'aria-label': 'Add an override for' },
            h('option', { value: '', text: 'Add an override for…' }),
            h('optgroup', { label: 'Nodes' }, (overview.nodes || []).map(n => h('option', { value: `node:${n.name}`, text: n.name }))),
            h('optgroup', { label: 'Series' }, Object.keys(overview.stats || {}).sort((a, b) => seriesName(a).localeCompare(seriesName(b)))
                .map(id => h('option', { value: `series:${id}`, text: seriesName(id) }))));
        addSel.addEventListener('change', () => {
            if (addSel.value && !(addSel.value in draftPolicies)) {
                draftPolicies[addSel.value] = null;
                drawOverrides();
                refreshPreview();
            }
            addSel.value = '';
        });

        saveBtn.addEventListener('click', async () => {
            try {
                const res = await C.fetchJSON('/api/data/retention', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ policies: cleanPolicies(draftPolicies) }) });
                overview.policies = res.policies;
                draftPolicies = Object.assign({}, res.policies);
                C.toast('Retention policy saved; it runs nightly at 3:30 AM', 'success');
                render();
            } catch (e) {
                C.toast(e.message, 'error', 8000);
            }
        });
        runBtn.addEventListener('click', async () => {
            if (dirty()) { C.toast('Save the policy first', 'warning'); return; }
            const ok = await C.confirm({ title: 'Apply retention now?', body: 'Deletes everything older than the saved policy allows, now instead of tonight. A backup is taken first.', confirmLabel: 'Apply now' });
            if (!ok) return;
            try {
                const res = await C.postJSON('/api/data/retention/run', { backup: overview.disk.can_backup }, 60000);
                watchJob(res.job.id);
            } catch (e) {
                C.toast(e.message, 'error', 8000);
            }
        });

        body.append(
            h('section.ret-section',
                h('div.ret-head', icon('clock'), h('div', h('div.ret-title', { text: 'Keep data for' }),
                    h('div.subtle', { text: 'The default for every series. Older samples are deleted by the nightly run.' }))),
                retentionPicker(draftPolicies['*'], (d) => { draftPolicies['*'] = d; refreshPreview(); })),
            h('section.ret-section',
                h('div.ret-head', icon('layers'), h('div', h('div.ret-title', { text: 'Overrides' }),
                    h('div.subtle', { text: 'A series override beats its node’s, which beats the default.' }))),
                overrides, addSel),
            preview,
            h('div.rename-actions', runBtn, h('span.spacer'), saveBtn),
            h('section.ret-section.schedule-card',
                h('div.ret-head', icon('calendar'), h('div',
                    h('div.ret-title', { text: 'Runs every night at 3:30 AM' }),
                    h('div.subtle', { text: `Next run in ${nextIn}. Deleting frees space inside the database for new samples; the file itself doesn't shrink.` }))),
                last ? h('div.last-run', h('span', { class: `chip ${last.status === 'done' ? 'ok' : last.status === 'failed' ? 'bad' : ''}` }, last.status),
                    h('span', { text: `${fmtWhen(last.started)} · ${((last.result || {}).deleted || 0).toLocaleString()} samples deleted${last.finished ? ` in ${Math.max(0.1, last.finished - last.started).toFixed(1)} s` : ''}` }))
                    : h('div.subtle', { text: 'Hasn’t run yet.' })));
        drawOverrides();
        refreshPreview();
    }

    function cleanPolicies(p) {
        const out = {};
        Object.keys(p || {}).forEach(k => {
            if (k === '*' && (p[k] === null || p[k] === undefined)) return;
            out[k] = p[k] === undefined ? null : p[k];
        });
        return out;
    }

    // ------------------------------------------------------------ activity
    const OP_ICONS = { rename: 'merge', clear: 'scissors', delete: 'trash', delete_node: 'trash', split: 'merge', extract: 'merge', prune: 'clock', backup: 'archive' };

    function renderActivity(body) {
        const b = overview.backup;
        const d = overview.disk;
        const usedPct = d.total ? Math.round((1 - d.free / d.total) * 100) : 0;
        const backupBtn = h('button.btn.btn-sm', { type: 'button', disabled: !d.can_backup }, icon('archive'), 'Back up now');
        backupBtn.addEventListener('click', async () => {
            try {
                const res = await C.postJSON('/api/data/backup', {}, 60000);
                watchJob(res.job.id);
            } catch (e) {
                C.toast(e.message, 'error', 8000);
            }
        });
        body.append(
            h('section.ret-section.backup-card',
                h('div.ret-head', icon('archive'), h('div',
                    h('div.ret-title', { text: b ? `Backup from ${fmtWhen(b.created)}` : 'No backup yet' }),
                    h('div.subtle', { text: b ? `${fmtBytes(b.size)} · ${b.reason || 'backup'} · one backup is kept: the state before the latest change` : 'A backup is taken before every rename, merge, clear or manual prune.' })),
                    h('span.spacer'), backupBtn),
                h('div.disk-meter', h('div.meter', h('div', { class: `meter-fill ${C.severity(usedPct, 80, 92)}`, style: { width: `${usedPct}%` } })),
                    h('div.disk-legend.tnum', h('span', { text: `${fmtBytes(d.free)} free` }), h('span', { text: `${fmtBytes(d.total)} disk` }))),
                h('details.restore-help', h('summary', { text: 'How to restore the backup' }),
                    h('ol',
                        h('li', 'Stop the dashboard: ', h('code', { text: 'sudo systemctl stop pi-dashboard' })),
                        h('li', 'In the repo: ', h('code', { text: 'cp timeseries.db.bak timeseries.db && rm -f timeseries.db-wal timeseries.db-shm' })),
                        h('li', 'Start it again: ', h('code', { text: 'sudo systemctl start pi-dashboard' }))))));
        const ops = overview.operations || [];
        body.appendChild(h('div.ret-title.activity-title', { text: 'Activity' }));
        if (!ops.length) {
            body.appendChild(h('div.subtle', { text: 'Nothing yet. Renames, merges, clears, prunes and backups are journaled here.' }));
            return;
        }
        const list = h('ol.timeline');
        ops.forEach(op => {
            const r = op.result || {};
            const what = op.kind === 'rename' ? `${(r.moved || 0).toLocaleString()} moved${r.dropped_duplicates ? `, ${r.dropped_duplicates.toLocaleString()} duplicates dropped` : ''}`
                : op.kind === 'backup' ? (r.size ? fmtBytes(r.size) : '')
                    : r.deleted !== undefined ? `${r.deleted.toLocaleString()} deleted` : '';
            list.appendChild(h('li.timeline-item',
                h('span', { class: `timeline-dot ${op.status}` }, icon(OP_ICONS[op.kind] || 'activity')),
                h('div.timeline-body',
                    h('div.timeline-title', h('span', { text: op.title || op.kind }),
                        h('span', { class: `chip ${op.status === 'done' ? 'ok' : op.status === 'failed' ? 'bad' : op.status === 'running' ? 'info' : 'warn'}` }, op.status),
                        op.resumed ? h('span.chip', { title: 'Interrupted, then finished at the next start' }, 'resumed') : null),
                    h('div.subtle.tnum', { text: [fmtWhen(op.started), op.finished ? `${Math.max(0.1, op.finished - op.started).toFixed(1)} s` : '', what, op.backup ? 'backed up first' : ''].filter(Boolean).join(' · ') }),
                    op.error ? h('div.timeline-error', { text: op.error }) : null)));
        });
        body.appendChild(list);
    }

    // ------------------------------------------------------------ jobs
    function renderJob(job) {
        const el = $('data-job');
        el.hidden = false;
        C.clear(el);
        const done = job.status !== 'running';
        el.className = `data-job ${job.status}`;
        // Native append() would print a null child as the text "null"; h() skips it.
        el.append(...[
            h('div.job-head',
                h('span', { class: `icon-chip ${job.status === 'failed' ? 'bad' : done ? 'ok' : 'accent'}` }, icon(job.status === 'failed' ? 'alert-circle' : done ? 'check' : 'refresh', done ? '' : 'spin')),
                h('div.job-title', h('b', { text: job.title }), h('span.subtle', { text: done ? (job.status === 'done' ? 'Finished' : 'Failed') : 'Working… you can close this; it keeps going.' })),
                done ? h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', 'aria-label': 'Dismiss', onclick: () => { el.hidden = true; } }, icon('x')) : null),
            h('div.job-steps', job.steps.map(s => h('div', { class: `job-step ${s.state}` },
                h('span.job-step-label', { text: s.label }),
                h('div.meter', h('div.meter-fill', { style: { width: `${Math.round((s.state === 'done' ? 1 : s.progress || 0) * 100)}%` } })),
                h('span.job-step-pct.tnum', { text: s.state === 'done' ? 'done' : s.state === 'failed' ? 'failed' : s.state === 'pending' ? '' : `${Math.round((s.progress || 0) * 100)}%` })))),
            job.error ? h('div.callout.bad', icon('alert-circle'), h('span', { text: job.error })) : null,
        ].filter(Boolean));
    }

    function watchJob(id) {
        clearTimeout(jobPoll);
        const poll = async () => {
            let job;
            try {
                job = (await C.fetchJSON(`/api/data/job/${id}`, { cache: 'no-store' }, 10000)).job;
            } catch (e) {
                jobPoll = setTimeout(poll, 2000);
                return;
            }
            renderJob(job);
            if (job.status === 'running') {
                jobPoll = setTimeout(poll, 600);
                return;
            }
            if (job.status === 'done') {
                C.toast(`${job.title}: done`, 'success', 4000);
                if (job.kind === 'rename' || job.kind === 'delete' || job.kind === 'delete_node') {
                    await C.applySeriesRenames();
                    if (typeof window.onSeriesRenamed === 'function') window.onSeriesRenamed();
                }
            } else {
                C.toast(`${job.title} failed: ${job.error}`, 'error', 9000);
            }
            draftPolicies = null;
            load(true);
        };
        poll();
    }

    // Nodes tab with one node's rename open (a station's Rename in Sources)
    async function renameNode(name) {
        selectTab('nodes');
        const find = () => {
            const node = overview && (overview.nodes || []).find(n => n.name === name);
            const card = node && Array.from(document.querySelectorAll('#data-body .node-card')).find(c => c.dataset.node === name);
            return card ? [card, node] : null;
        };
        if (!overview) await load(false);
        let hit = find();
        if (!hit) {                 // a node newer than the (60 s) cached overview
            await load(true);
            hit = find();
        }
        if (hit && tab === 'nodes') {
            openRename(hit[0], hit[1]);
            hit[0].scrollIntoView({ block: 'nearest' });
        }
    }

    // ------------------------------------------------------------ open
    function open(which) {
        if (which) tab = which;
        document.querySelectorAll('#data-tabs [role="tab"]').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === tab ? 'true' : 'false'));
        C.openModal('dataModal');
        overview = null;
        draftPolicies = null;
        load(false);
    }

    function wire() {
        const tabs = $('data-tabs');
        if (!tabs) return;
        tabs.addEventListener('click', (e) => {
            const t = e.target.closest('[role="tab"]');
            if (t) selectTab(t.dataset.tab);
        });
        $('data-refresh').addEventListener('click', () => load(true));
        $('dataModal').addEventListener('modal:close', () => {
            clearTimeout(jobPoll);
            if (window.DataSources) window.DataSources.stop();
        });
        C.registerCommands(() => [
            { group: 'Data', icon: 'database', title: 'Manage data', keywords: 'rename merge retention cleanup', run: () => open('nodes') },
            { group: 'Data', icon: 'pencil', title: 'Rename or merge a node', keywords: 'alias', run: () => open('nodes') },
            { group: 'Data', icon: 'clock', title: 'Data retention policy', keywords: 'prune cleanup delete old', run: () => open('retention') },
            { group: 'Data', icon: 'archive', title: 'Backups & data activity', keywords: 'journal backup', run: () => open('activity') },
            { group: 'Data', icon: 'cloud-sun', title: 'Weather stations', subtitle: 'Data sources: Ambient Weather, Weather Underground', keywords: 'ambient weather awn weather underground wunderground wu pws davis station source connect add', run: () => open('sources') },
        ]);
    }

    window.DataManager = { open, tab: selectTab, renameNode, _state: () => ({ overview, tab }) };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
    else wire();
})();
