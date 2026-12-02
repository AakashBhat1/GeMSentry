/* ==========================================================================
   GeMSentry Two-Window Confidential Vendor Portal (Dylog Drone Feed & Shortlist)
   Supports:
     - Window 1 ("selected"): ⭐ Selected / AI-Shortlisted Tenders
     - Window 2 ("scraped"):  📡 All Scraped Category Tenders (e.g. Drone / UAV)
     - Optional Side-by-Side Split View showing both windows simultaneously!
   Security: Strictly uses crmEl / crmClear / textContent. Zero innerHTML.
   ========================================================================== */
(function () {
    'use strict';

    const el = window.crmEl;
    const clear = window.crmClear;

    function formatValue(val, isEstimated) {
        if (window.CRMVendorPackPanel && typeof window.CRMVendorPackPanel.formatInr === 'function') {
            return window.CRMVendorPackPanel.formatInr(val, isEstimated);
        }
        return val ? `₹${Number(val).toLocaleString('en-IN')}` : '';
    }

    const CRMVendorPortalView = {
        activeWindow: 'selected',
        searchTimer: null,

        async activate(windowName) {
            const state = window.CRMState;
            if (!state.initialized) {
                await state.loadBootstrap();
            }
            if (windowName === 'scraped' || windowName === 'selected') {
                this.activeWindow = windowName;
            }
            if (!state.isAdmin() && state.currentUser && state.currentUser.company_id) {
                state.vendorPortal.selectedCompanyId = state.currentUser.company_id;
            } else if (!state.vendorPortal.selectedCompanyId) {
                state.vendorPortal.selectedCompanyId = 'rajiv_mital';
            }
            this.renderShell();
            await this.loadFeeds();
        },

        renderShell() {
            const root = document.getElementById('crmVendorPortalWorkspace');
            if (!root) return;
            clear(root);

            const state = window.CRMState;
            const isAdmin = state.isAdmin();
            const vp = state.vendorPortal;
            const vendorCompanies = (state.companies || []).filter((c) => c.type === 'vendor');
            const activeComp = state.getCompanyById(vp.selectedCompanyId) || vendorCompanies[0] || { id: 'rajiv_mital', name: 'Dylog ITES', category: 'Drone / UAV' };

            const winSelBtn = el('button', {
                type: 'button',
                className: `crm-shortlist-chip ${!vp.splitView && this.activeWindow === 'selected' ? 'active' : ''}`,
                onClick: () => {
                    vp.splitView = false;
                    this.activeWindow = 'selected';
                    if (!isAdmin) state.activeMode = 'vendor_selected';
                    this.renderShell();
                    this.renderWindows();
                }
            }, [
                el('span', { text: '⭐ Selected Tenders' }),
                el('span', { id: 'vpHeaderSelCount', className: 'crm-chip-count', text: String(vp.counts.selected_total || 0) })
            ]);

            const winScrBtn = el('button', {
                type: 'button',
                className: `crm-shortlist-chip ${!vp.splitView && this.activeWindow === 'scraped' ? 'active' : ''}`,
                onClick: () => {
                    vp.splitView = false;
                    this.activeWindow = 'scraped';
                    if (!isAdmin) state.activeMode = 'vendor_scraped';
                    this.renderShell();
                    this.renderWindows();
                }
            }, [
                el('span', { text: '📡 All Scraped Tenders' }),
                el('span', { id: 'vpHeaderScrCount', className: 'crm-chip-count', text: String(vp.counts.scraped_total || 0) })
            ]);

            const splitToggleBtn = el('button', {
                type: 'button',
                className: `crm-shortlist-chip ${vp.splitView ? 'active' : ''}`,
                title: 'Show All Scraped Tenders and Selected Tenders side-by-side in two windows',
                text: '◫ Two-Window Split View',
                onClick: () => {
                    vp.splitView = !vp.splitView;
                    this.renderShell();
                    this.renderWindows();
                }
            });

            const companySelect = isAdmin ? el('select', {
                className: 'crm-select-sm',
                title: 'Preview Vendor Portal as Company',
                onChange: (e) => {
                    vp.selectedCompanyId = e.target.value;
                    this.renderShell();
                    this.loadFeeds();
                }
            }, vendorCompanies.map((c) => el('option', {
                value: c.id,
                selected: c.id === activeComp.id,
                text: `👁️ Preview as: ${c.name}`
            }))) : null;

            const searchInput = el('input', {
                type: 'search',
                className: 'crm-shortlist-search',
                value: vp.searchQuery || '',
                placeholder: 'Search by Ref Code (VP-...), title, brief, ministry/department, state...',
                onInput: (e) => {
                    vp.searchQuery = e.target.value;
                    clearTimeout(this.searchTimer);
                    this.searchTimer = setTimeout(() => this.loadFeeds(), 220);
                }
            });

            const decisionSelect = el('select', {
                className: 'crm-select-sm',
                onChange: (e) => {
                    vp.decisionFilter = e.target.value;
                    this.loadFeeds();
                }
            }, [
                el('option', { value: '', selected: !vp.decisionFilter, text: 'All Responses' }),
                el('option', { value: 'PENDING', selected: vp.decisionFilter === 'PENDING', text: '⏳ Pending Review' }),
                el('option', { value: 'YES', selected: vp.decisionFilter === 'YES', text: '✅ Participate' }),
                el('option', { value: 'NO', selected: vp.decisionFilter === 'NO', text: '❌ Skip' }),
                el('option', { value: 'CLARIFICATION', selected: vp.decisionFilter === 'CLARIFICATION', text: '💬 Clarification' })
            ]);

            const activeDl = vp.deadlineFilter || 'realistic';
            const deadlineSelect = el('select', {
                className: 'crm-select-sm',
                title: 'Filter tenders by realistic remaining bid deadline',
                onChange: (e) => {
                    vp.deadlineFilter = e.target.value;
                    this.loadFeeds();
                }
            }, [
                el('option', { value: 'realistic', selected: activeDl === 'realistic', text: '🎯 Realistic Deadlines (5+ Days)' }),
                el('option', { value: 'open', selected: activeDl === 'open', text: '🟢 All Open (Not Expired)' }),
                el('option', { value: 'closing_soon', selected: activeDl === 'closing_soon', text: '🔥 Closing Soon (< 5 Days)' }),
                el('option', { value: 'all', selected: activeDl === 'all', text: '🗂️ Include Closed / Archive' })
            ]);

            const exportBtn = el('button', {
                type: 'button',
                className: 'btn-crm-toolbar',
                text: '📊 Export Excel (.xlsx)',
                onClick: async (e) => {
                    const b = e.currentTarget;
                    b.disabled = true;
                    try {
                        await window.CRMApi.downloadCompanyExcel(activeComp.id, null, vp.deadlineFilter || 'realistic');
                        window.crmToast('Downloaded Vendor Requirements Excel.', 'success');
                    } catch (err) {
                        window.crmToast(err.message || 'Export failed', 'error');
                    } finally {
                        b.disabled = false;
                    }
                }
            });

            const refreshBtn = el('button', {
                type: 'button',
                className: 'btn-crm-toolbar',
                text: '🔄 Refresh',
                onClick: () => this.loadFeeds()
            });

            const header = el('div', { className: 'crm-shortlist-header' }, [
                el('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '1rem', flexWrap: 'wrap' } }, [
                    el('div', { className: 'crm-shortlist-titleblock' }, [
                        el('h2', { text: `${activeComp.name} · ${activeComp.category || 'Technical'} Tender Portal` }),
                        el('p', {
                            text: isAdmin
                                ? 'Admin Preview of the two-window vendor portal: Main RFP PDFs, GeM Bid Numbers, EMD, and Turnover gates are hidden from the vendor.'
                                : 'Review technical briefs, specifications, BOQ schedules, and operational ATC documents. Click any requirement to inspect documents and submit your response.'
                        })
                    ]),
                    el('div', { style: { display: 'flex', gap: '0.45rem', alignItems: 'center', flexWrap: 'wrap' } }, [
                        companySelect,
                        exportBtn,
                        refreshBtn
                    ])
                ]),
                el('div', { className: 'crm-shortlist-toolbar' }, [
                    el('div', { className: 'crm-shortlist-chips' }, [winSelBtn, winScrBtn, splitToggleBtn]),
                    el('div', { className: 'crm-shortlist-controls' }, [searchInput, deadlineSelect, decisionSelect])
                ])
            ]);

            const bodyHost = el('div', { id: 'crmVendorWindowsHost', className: vp.splitView ? 'crm-vp-split-grid' : 'crm-vp-single-grid' });
            root.appendChild(el('div', { className: 'crm-shortlist-shell' }, [header, bodyHost]));
        },

        async loadFeeds() {
            const state = window.CRMState;
            const vp = state.vendorPortal;
            const host = document.getElementById('crmVendorWindowsHost');
            if (host) {
                clear(host);
                host.appendChild(el('div', { className: 'crm-shortlist-empty', text: 'Loading technical requirements...' }));
            }
            try {
                const baseParams = {
                    company_id: state.isAdmin() ? vp.selectedCompanyId : '',
                    q: vp.searchQuery || '',
                    vendor_decision: vp.decisionFilter || '',
                    deadline_scope: vp.deadlineFilter || 'realistic'
                };
                const [selRes, scrRes] = await Promise.all([
                    window.CRMApi.getVendorFeed(Object.assign({}, baseParams, { window: 'selected' })),
                    window.CRMApi.getVendorFeed(Object.assign({}, baseParams, { window: 'scraped' }))
                ]);
                vp.selectedItems = selRes.tenders || [];
                vp.scrapedItems = scrRes.tenders || [];
                vp.counts = scrRes.counts || selRes.counts || { selected_total: vp.selectedItems.length, scraped_total: vp.scrapedItems.length };
                state.updateVendorFeedBadges();
                const hSel = document.getElementById('vpHeaderSelCount');
                const hScr = document.getElementById('vpHeaderScrCount');
                if (hSel) hSel.textContent = String(vp.counts.selected_total || 0);
                if (hScr) hScr.textContent = String(vp.counts.scraped_total || 0);
                this.renderWindows();
            } catch (err) {
                if (host) {
                    clear(host);
                    host.appendChild(el('div', { className: 'crm-shortlist-empty', style: { color: 'var(--failed-color)' }, text: err.message || 'Could not load vendor feed' }));
                }
            }
        },

        renderWindows() {
            const host = document.getElementById('crmVendorWindowsHost');
            if (!host) return;
            clear(host);
            const vp = window.CRMState.vendorPortal;
            host.className = vp.splitView ? 'crm-vp-split-grid' : 'crm-vp-single-grid';

            if (vp.splitView) {
                host.appendChild(this.buildWindowColumn('📡 Window 1 · All Scraped Tenders', vp.scrapedItems, 'scraped'));
                host.appendChild(this.buildWindowColumn('⭐ Window 2 · Selected / Shortlisted Tenders', vp.selectedItems, 'selected'));
            } else if (this.activeWindow === 'scraped') {
                host.appendChild(this.buildWindowColumn('📡 All Scraped Category Tenders', vp.scrapedItems, 'scraped'));
            } else {
                host.appendChild(this.buildWindowColumn('⭐ Selected / Shortlisted Tenders', vp.selectedItems, 'selected'));
            }
        },

        buildWindowColumn(title, items, winKey) {
            const list = items || [];
            const vp = window.CRMState.vendorPortal;
            const hiddenArchived = Number((vp.counts && vp.counts.archived_hidden) || 0);
            let colBody;
            if (list.length === 0) {
                colBody = el('div', { className: 'crm-shortlist-empty' }, [
                    el('div', { text: winKey === 'selected' ? 'No shortlisted tenders match the current realistic deadline filter.' : 'No scraped tenders match the current realistic deadline filter.' }),
                    (hiddenArchived > 0 && vp.deadlineFilter !== 'all') ? el('button', {
                        type: 'button',
                        className: 'btn-crm-toolbar',
                        style: { marginTop: '0.65rem' },
                        text: `🗂️ Show Closed / Archive (${hiddenArchived})`,
                        onClick: () => {
                            vp.deadlineFilter = 'all';
                            this.renderShell();
                            this.loadFeeds();
                        }
                    }) : null
                ]);
            } else {
                colBody = el('div', { className: 'crm-shortlist-list' }, list.map((item) => this.buildTenderCard(item, list, winKey)));
            }

            return el('div', { className: 'crm-vp-window-col' }, [
                el('div', { className: 'crm-vp-window-bar' }, [
                    el('strong', { text: title }),
                    el('span', { className: 'badge-count', text: String(list.length) })
                ]),
                colBody
            ]);
        },

        buildTenderCard(item, sourceList, winKey) {
            const isAdmin = window.CRMState.isAdmin();
            const dec = String(item.vendor_decision || 'PENDING').toUpperCase();
            const decCls = dec === 'YES' ? 'crm-pill-pursue' : (dec === 'NO' ? 'crm-pill-drop' : (dec === 'CLARIFICATION' ? 'crm-pill-review' : 'crm-pill-neutral'));
            const decLbl = dec === 'YES' ? '✅ Participate' : (dec === 'NO' ? '❌ Skip' : (dec === 'CLARIFICATION' ? '💬 Clarification' : '⏳ Pending'));
            const estText = formatValue(item.est_value_inr, Boolean(item.est_value_estimated));

            const daysLeft = (item.days_left !== undefined && item.days_left !== null)
                ? Number(item.days_left)
                : (typeof window.gemDaysToDeadline === 'function' ? window.gemDaysToDeadline(item.end_date) : null);
            let daysBadge = null;
            if (daysLeft !== null && !Number.isNaN(daysLeft)) {
                const dCls = daysLeft <= 0 ? 'crm-pill-drop' : (daysLeft < 5 ? 'crm-pill-review' : 'crm-pill-pursue');
                const dTxt = daysLeft <= 0 ? '⌛ Closed' : `⏳ ${daysLeft}d left`;
                daysBadge = el('span', { className: `crm-pill ${dCls}`, text: dTxt });
            }

            const badges = [
                item.sl_no ? el('span', { className: 'crm-pill crm-pill-synced', text: `SL #${item.sl_no}` }) : null,
                el('span', { className: 'crm-row-bid', text: item.ref_code || 'VP-REF' }),
                (isAdmin && item.bid_no) ? el('span', { className: 'crm-pill crm-pill-neutral', title: 'Visible to Admin only', text: `🔒 ${item.bid_no}` }) : null,
                item.is_selected ? el('span', { className: 'crm-pill crm-pill-pursue', text: (item.selection_badges && item.selection_badges[0]) ? `⭐ ${item.selection_badges[0]}` : '⭐ Selected' }) : null,
                daysBadge,
                item.extraction_source === 'agy' ? el('span', { className: 'crm-pill crm-pill-spec', text: '✨ AI Brief' }) : null,
                el('span', { className: `crm-pill ${decCls}`, text: decLbl })
            ].filter(Boolean);

            const buyer = [item.department, item.organisation].filter(Boolean);
            const buyerStr = buyer.filter((v, i) => buyer.indexOf(v) === i).join(' · ');

            const metaItems = [
                buyerStr ? el('span', { text: `🏛️ ${buyerStr}` }) : null,
                item.location ? el('span', { text: `📍 ${item.location}` }) : null,
                estText ? el('span', { style: { fontWeight: '700', color: 'var(--text-primary)' }, text: `💰 ${estText}` }) : null,
                item.end_date ? el('span', { style: { fontWeight: '600' }, text: `📅 ${item.end_date}` }) : null,
                el('span', { text: `📎 ${item.file_count || 0} Tech/ATC Doc(s)` })
            ].filter(Boolean);

            const quickDecBtn = (label, val, activeCls) => el('button', {
                type: 'button',
                className: `btn-crm-toolbar crm-shortlist-btn ${dec === val ? activeCls : ''}`,
                text: label,
                onClick: async (e) => {
                    e.stopPropagation();
                    try {
                        await window.CRMApi.submitVendorFeedDecision({
                            ref_code: item.ref_code,
                            company_id: isAdmin ? window.CRMState.vendorPortal.selectedCompanyId : undefined,
                            vendor_decision: val,
                            vendor_remarks: item.vendor_remarks || ''
                        });
                        window.crmToast(`Saved response: ${label}`, 'success', 2400);
                        await this.loadFeeds();
                    } catch (err) {
                        window.crmToast(err.message || 'Could not save response', 'error');
                    }
                }
            });

            return el('div', {
                className: `crm-shortlist-card ${item.is_selected ? 'is-shortlisted' : ''}`,
                onClick: () => this.openTender(item, sourceList, winKey)
            }, [
                el('div', { className: 'crm-shortlist-main' }, [
                    el('div', { className: 'crm-shortlist-badges' }, badges),
                    el('div', { className: 'crm-shortlist-nameline', text: item.title || 'Procurement Requirement' }),
                    item.summary_brief ? el('div', { className: 'crm-vp-card-brief', text: item.summary_brief }) : null,
                    el('div', { className: 'crm-shortlist-subline' }, metaItems)
                ]),
                el('div', { className: 'crm-shortlist-actions' }, [
                    quickDecBtn('✅ Participate', 'YES', 'active'),
                    quickDecBtn('💬 Clarify', 'CLARIFICATION', 'active'),
                    quickDecBtn('❌ Skip', 'NO', 'crm-shortlist-reject')
                ])
            ]);
        },

        openTender(item, list, winKey) {
            const idx = list.findIndex((x) => x.ref_code === item.ref_code);
            window.CRMTenderPage.open({
                list: idx >= 0 ? list : [item],
                index: Math.max(idx, 0),
                backLabel: winKey === 'scraped' ? 'All Scraped Tenders' : 'Selected Tenders',
                toInspectOptions: (entry) => ({
                    tender: entry,
                    crmTender: entry.crm_tender_id ? Object.assign({ id: entry.crm_tender_id }, entry) : null,
                    mode: 'vendor_portal',
                    onMoved: () => this.loadFeeds(),
                    onUpdated: () => this.loadFeeds()
                })
            });
        }
    };

    window.CRMVendorPortalView = CRMVendorPortalView;
})();
