/* ==========================================================================
   GeMSentry Dedicated External & Defence Portal Shortlist View
   Displays ONLY company-qualified non-GeM tenders (DefProc, HAL, BEL, DPSUs,
   ISRO, BHEL, BDL, RailTel, CPPP, States) in a clean name-first layout.
   Security: Strictly uses crmEl / crmClear / textContent (zero innerHTML).
   ========================================================================== */
(function () {
    'use strict';

    const el = window.crmEl;
    const clear = window.crmClear;

    const PORTAL_GROUPS = [
        { id: 'all', label: 'All Portals', match: () => true },
        { id: 'defproc', label: '🛡️ DefProc', match: (s) => s === 'defproc' },
        { id: 'hal', label: '✈️ HAL', match: (s) => s === 'hal_eproc' },
        { id: 'dpsu', label: '⚓ BEL, BDL & Shipyards', match: (s) => ['bel', 'bdl', 'mdl', 'grse', 'gsl', 'hsl', 'midhani', 'beml'].includes(s) },
        { id: 'isro_bhel', label: '🚀 ISRO & BHEL', match: (s) => ['isro', 'bhel', 'ntpc', 'railtel'].includes(s) },
        { id: 'cppp_states', label: '🏛️ CPPP & States', match: (s) => s.startsWith('cppp') || s.startsWith('state_') }
    ];

    function formatInrShort(inr) {
        const v = Number(inr);
        if (!v || isNaN(v) || v <= 0) return '';
        if (v >= 10000000) return `₹${(v / 10000000).toFixed(2)}Cr`;
        if (v >= 100000) return `₹${(v / 100000).toFixed(2).replace(/\.00$/, '')}L`;
        return `₹${Math.round(v).toLocaleString('en-IN')}`;
    }

    function safeExternalUrl(tender) {
        const raw = String(tender.portal_url || tender.pdf_url || '').trim();
        return (raw.startsWith('https://') || raw.startsWith('http://')) ? raw : '';
    }

    function isCompanyQualifiedExternal(tender, includeArchived) {
        if (!tender) return false;
        const sid = String(tender.source_id || '').toLowerCase();
        if (!sid || sid === 'gem' || tender.status === 'Rejected') return false;
        const an = tender.analysis || {};
        if (!includeArchived && (an.is_expired || an.auto_reject)) return false;
        if (tender.status === 'Shortlisted' || an.recommendation === 'Pursue' || an.high_emd_hold) return true;
        return an.recommendation === 'Review' && Boolean(an.business_line);
    }

    function hasVerifiedEmd(tender) {
        const an = tender.analysis || {};
        return Boolean(
            an.emd_verified || tender.downloaded ||
            an.analysis_status === 'ok' || an.analysis_status === 'detail_html' ||
            (an.emd_amount !== null && an.emd_amount !== undefined)
        );
    }

    function buildEmdBadge(tender) {
        const an = tender.analysis || {};
        if (an.high_emd_hold) {
            return el('span', {
                className: 'crm-pill crm-pill-review',
                title: 'EMD exceeds cap, but Fit & Terms pass — verify MSE/Startup EMD waiver',
                text: `⚡ High EMD (${formatInrShort(an.emd_amount)}) · MSE Check`
            });
        }
        if (an.emd_amount === 0 || an.emd_exemption === 'yes' || String(an.emd_status || '').startsWith('No EMD')) {
            return el('span', { className: 'crm-pill crm-pill-pursue', text: '🟢 No EMD / Exempt' });
        }
        if (an.emd_amount !== null && an.emd_amount !== undefined && Number(an.emd_amount) > 0) {
            const cls = Number(an.emd_amount) <= 200000 ? 'crm-pill-pursue' : 'crm-pill-review';
            return el('span', { className: `crm-pill ${cls}`, text: `EMD: ${formatInrShort(an.emd_amount)}` });
        }
        return el('span', {
            className: 'crm-pill crm-pill-neutral',
            title: 'Listing matched company profile; open portal to verify NIT EMD',
            text: '⚪ Verify EMD on Portal'
        });
    }

    const CRMPortalShortlistView = {
        allExternalItems: [],
        qualifiedItems: [],
        portalGroup: 'all',
        deadlineScope: 'realistic',
        emdVerifiedOnly: false,
        searchQuery: '',

        matchesDeadline(tender) {
            if (this.deadlineScope === 'all') return true;
            const days = typeof window.gemDaysToDeadline === 'function' ? window.gemDaysToDeadline(tender.end_date) : null;
            if (days === null) return false;
            const minDays = typeof window.actionableMinDays === 'function' ? window.actionableMinDays() : 5;
            if (this.deadlineScope === 'open') return days > 0;
            return days >= minDays;
        },

        recomputeQualified() {
            const includeArch = this.deadlineScope === 'all';
            this.qualifiedItems = (this.allExternalItems || [])
                .filter((t) => isCompanyQualifiedExternal(t, includeArch) && this.matchesDeadline(t))
                .sort((a, b) => {
                    const aS = (a.status === 'Shortlisted' || (a.analysis || {}).recommendation === 'Pursue') ? 1 : 0;
                    const bS = (b.status === 'Shortlisted' || (b.analysis || {}).recommendation === 'Pursue') ? 1 : 0;
                    if (bS !== aS) return bS - aS;
                    const aP = Number((a.analysis || {}).priority_score || (a.analysis || {}).fit_score || 0);
                    const bP = Number((b.analysis || {}).priority_score || (b.analysis || {}).fit_score || 0);
                    return bP - aP;
                });
            const badge = document.getElementById('crmShortlistCountBadge');
            if (badge) badge.textContent = String(this.qualifiedItems.length);
        },

        syncFromTenders(allTenders) {
            this.allExternalItems = Array.isArray(allTenders) ? allTenders : [];
            this.recomputeQualified();
            this.refreshIfActive();
        },

        activate() {
            if (window.GeMSentryBridge && typeof window.GeMSentryBridge.getTenders === 'function') {
                this.syncFromTenders(window.GeMSentryBridge.getTenders() || []);
            }
            this.render();
        },

        refreshIfActive() {
            if (window.CRMState && window.CRMState.activeMode === 'shortlist') this.render();
        },

        filteredItems() {
            const grp = PORTAL_GROUPS.find((g) => g.id === this.portalGroup) || PORTAL_GROUPS[0];
            const q = this.searchQuery.trim().toLowerCase();
            return this.qualifiedItems.filter((t) => {
                const sid = String(t.source_id || '').toLowerCase();
                if (!grp.match(sid)) return false;
                if (this.emdVerifiedOnly && !hasVerifiedEmd(t)) return false;
                if (!q) return true;
                const an = t.analysis || {};
                const tsig = an.title_signals || {};
                const hay = [
                    t.title, t.bid_no, t.department, t.source_name,
                    (an.business_line || {}).label,
                    ...(tsig.intent_labels || []), ...(tsig.platform_tags || []), ...(tsig.technical_specs || [])
                ].join(' ').toLowerCase();
                return q.split(/\s+/).every((term) => hay.includes(term));
            });
        },

        render() {
            const root = document.getElementById('crmShortlistWorkspace');
            if (!root) return;
            clear(root);
            const visible = this.filteredItems();
            const listWrap = el('div', { className: 'crm-shortlist-list' });
            this.populateRows(listWrap, visible);

            const header = el('div', { className: 'crm-shortlist-header' }, [
                el('div', { className: 'crm-shortlist-titleblock' }, [
                    el('h2', { text: '🛰️ Defence & External Portal Shortlist' }),
                    el('p', { text: 'Name-first shortlist for DefProc, HAL, BEL, Shipyards, ISRO, BHEL & GePNIC — filtered strictly to tenders matching our business lines, buyer affinity, and EMD rules.' })
                ]),
                this.buildToolbar(visible)
            ]);
            root.appendChild(el('div', { className: 'crm-shortlist-shell' }, [header, listWrap]));
        },

        populateRows(listWrap, visible) {
            clear(listWrap);
            if (visible.length === 0) {
                listWrap.appendChild(el('div', { className: 'crm-shortlist-empty' }, [
                    el('div', { style: { fontSize: '1.8rem' }, text: '🛰️' }),
                    el('h4', { text: 'No shortlisted external portal tenders match the current filter' }),
                    el('p', { text: 'Run a multi-portal scrape or toggle off "EMD / PDF Confirmed Only" to inspect rich-title matches.' })
                ]));
                return;
            }
            visible.forEach((t) => listWrap.appendChild(this.buildRow(t)));
        },

        buildToolbar(visible) {
            const chips = PORTAL_GROUPS.map((g) => {
                const count = this.qualifiedItems.filter((t) => g.match(String(t.source_id || '').toLowerCase())).length;
                return el('button', {
                    type: 'button',
                    className: `crm-shortlist-chip ${this.portalGroup === g.id ? 'active' : ''}`,
                    onClick: () => { this.portalGroup = g.id; this.render(); }
                }, [el('span', { text: g.label }), el('span', { className: 'crm-chip-count', text: String(count) })]);
            });
            const searchInput = el('input', {
                type: 'search',
                className: 'crm-shortlist-search',
                placeholder: 'Filter tender names (e.g. indigenisation, radar, LVPSU, drone)…',
                value: this.searchQuery,
                onInput: (e) => {
                    this.searchQuery = e.target.value || '';
                    const root = document.getElementById('crmShortlistWorkspace');
                    const wrap = root && root.querySelector('.crm-shortlist-list');
                    const sum = root && root.querySelector('.crm-shortlist-summary');
                    const vis = this.filteredItems();
                    if (sum) sum.textContent = `Showing ${vis.length} of ${this.qualifiedItems.length} qualified`;
                    if (wrap) this.populateRows(wrap, vis);
                }
            });
            const deadlineSelect = el('select', {
                className: 'crm-select-sm',
                title: 'Filter shortlisted tenders by remaining bid deadline',
                onChange: (e) => {
                    this.deadlineScope = e.target.value;
                    this.recomputeQualified();
                    this.render();
                }
            }, [
                el('option', { value: 'realistic', selected: this.deadlineScope === 'realistic', text: '🎯 Realistic Deadlines (5+ Days)' }),
                el('option', { value: 'open', selected: this.deadlineScope === 'open', text: '🟢 All Open (Not Expired)' }),
                el('option', { value: 'all', selected: this.deadlineScope === 'all', text: '🗂️ Include Closed / Archive' })
            ]);
            const emdToggle = el('label', { className: 'crm-shortlist-toggle' }, [
                el('input', {
                    type: 'checkbox',
                    checked: this.emdVerifiedOnly,
                    onChange: (e) => { this.emdVerifiedOnly = Boolean(e.target.checked); this.render(); }
                }),
                el('span', { text: 'EMD / PDF Confirmed Only' })
            ]);
            return el('div', { className: 'crm-shortlist-toolbar' }, [
                el('div', { className: 'crm-shortlist-chips' }, chips),
                el('div', { className: 'crm-shortlist-controls' }, [
                    searchInput, deadlineSelect, emdToggle,
                    el('span', { className: 'crm-shortlist-summary', text: `Showing ${visible.length} of ${this.qualifiedItems.length} qualified` })
                ])
            ]);
        },

        buildRow(tender) {
            const an = tender.analysis || {};
            const tsig = an.title_signals || {};
            const bridge = window.GeMSentryBridge || {};
            const isShort = tender.status === 'Shortlisted' || an.recommendation === 'Pursue';
            const inExcel = bridge.isInLiveExcel ? bridge.isInLiveExcel(tender.bid_no) : false;
            const signalTags = [
                ...(tsig.intent_labels || []).map((lbl) => el('span', { className: 'crm-pill crm-pill-intent', text: `✦ ${lbl}` })),
                ...(tsig.platform_tags || []).map((lbl) => el('span', { className: 'crm-pill crm-pill-spec', text: lbl })),
                ...(tsig.technical_specs || []).slice(0, 3).map((lbl) => el('span', { className: 'crm-pill crm-pill-spec', text: lbl }))
            ];
            const estStr = formatInrShort(an.est_value_inr || tender.est_value_inr);
            const days = typeof window.gemDaysToDeadline === 'function' ? window.gemDaysToDeadline(tender.end_date) : null;
            const dlLabel = days !== null && days >= 0 ? `📅 ${days}d left` : String(tender.end_date || '').split(' ')[0];
            const extUrl = safeExternalUrl(tender);

            const actions = [
                extUrl ? el('a', {
                    href: extUrl, target: '_blank', rel: 'noopener noreferrer',
                    className: 'btn btn-secondary crm-shortlist-btn',
                    onClick: (e) => e.stopPropagation(),
                    text: tender.downloaded ? '📄 NIT / Portal ↗' : '🔗 Open Portal ↗'
                }) : null,
                el('button', {
                    type: 'button',
                    className: `btn ${isShort ? 'btn-primary' : 'btn-secondary'} crm-shortlist-btn`,
                    onClick: (e) => { e.stopPropagation(); if (bridge.overrideStatus) bridge.overrideStatus(tender.bid_no, isShort ? 'Pending Review' : 'Shortlisted'); },
                    text: isShort ? '🟢 Shortlisted ✓' : '⭐ Shortlist'
                }),
                el('button', {
                    type: 'button', className: 'btn btn-secondary crm-shortlist-btn',
                    onClick: (e) => { e.stopPropagation(); if (bridge.toggleLiveExcel) bridge.toggleLiveExcel(tender.bid_no); },
                    text: inExcel ? '📊 In Excel ✓' : '➕ Excel'
                }),
                el('button', {
                    type: 'button', className: 'btn btn-secondary crm-shortlist-btn crm-shortlist-reject',
                    title: 'Remove from shortlist (mark Rejected)',
                    onClick: (e) => { e.stopPropagation(); if (bridge.overrideStatus) bridge.overrideStatus(tender.bid_no, 'Rejected'); },
                    text: '✕'
                })
            ];

            return el('article', {
                className: `crm-shortlist-card ${isShort ? 'is-shortlisted' : ''}`,
                onClick: () => {
                    if (window.CRMTenderPage && typeof window.CRMTenderPage.open === 'function') {
                        const vis = this.filteredItems();
                        window.CRMTenderPage.open({ list: vis, index: Math.max(0, vis.findIndex((x) => x.bid_no === tender.bid_no)) });
                    }
                }
            }, [
                el('div', { className: 'crm-shortlist-main' }, [
                    el('div', { className: 'crm-shortlist-nameline', text: tender.title || 'Untitled Tender' }),
                    el('div', { className: 'crm-shortlist-badges' }, [
                        el('span', { className: 'crm-pill crm-pill-portal', text: tender.source_name || tender.source_id }),
                        el('span', { className: 'crm-row-bid', text: tender.bid_no || '' }),
                        an.business_line && an.business_line.label ? el('span', { className: 'crm-pill crm-pill-neutral', text: an.business_line.label }) : null,
                        buildEmdBadge(tender),
                        estStr ? el('span', { className: 'crm-pill crm-pill-neutral', text: `Value: ${estStr}` }) : null,
                        el('span', { className: 'crm-pill crm-pill-neutral', text: `Fit ${an.fit_score ?? '—'}${an.score !== null && an.score !== undefined ? ' · Terms ' + an.score : ''}` }),
                        ...signalTags
                    ]),
                    el('div', { className: 'crm-shortlist-subline' }, [
                        el('span', { text: `🏢 ${tender.department || tender.source_name || ''}` }),
                        dlLabel ? el('span', { text: dlLabel }) : null
                    ])
                ]),
                el('div', { className: 'crm-shortlist-actions' }, actions)
            ]);
        }
    };

    window.CRMPortalShortlistView = CRMPortalShortlistView;
})();
