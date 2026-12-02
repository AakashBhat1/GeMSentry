/* ==========================================================================
   GeMSentry CRM Vendor Technical Pack Panel & Admin "What Vendor Sees" Card
   Builds:
     1. Confidential Vendor Left Column (Brief, Key Details, Specs, Below-ATC, Response)
     2. Printable Technical Brief & Spec Sheet in Document Viewer
     3. Admin "📦 Vendor Pack (What Vendor Sees)" Card with AI Extract & File Visibility
   Security: Strictly uses crmEl / crmClear / textContent. Zero innerHTML.
   ========================================================================== */
(function () {
    'use strict';

    const el = window.crmEl;
    const clear = window.crmClear;
    const EMPTY_SET = new Set(['', 'na', 'n/a', 'none', 'null', 'undefined']);

    function hasVal(v) {
        return v !== undefined && v !== null && !EMPTY_SET.has(String(v).trim().toLowerCase());
    }

    function formatInr(val, isEstimated) {
        const num = Number(val);
        if (!num || isNaN(num) || num <= 0) return '';
        let txt = '';
        if (num >= 10000000) txt = `₹${(num / 10000000).toFixed(2)} Cr`;
        else if (num >= 100000) txt = `₹${(num / 100000).toFixed(2)} Lakh`;
        else txt = `₹${num.toLocaleString('en-IN')}`;
        return isEstimated ? `~${txt} (Est.)` : txt;
    }

    function deadlineLabel(endDate) {
        if (!endDate) return '';
        const raw = String(endDate);
        const days = typeof window.gemDaysToDeadline === 'function' ? window.gemDaysToDeadline(endDate) : null;
        if (days === null || days === undefined) return raw;
        if (days < 0) return `${raw} · expired`;
        return `${raw} · ${days} day${days === 1 ? '' : 's'} left`;
    }

    function sectionCard(title, children, extraClass) {
        return el('section', { className: `crm-tp-card${extraClass ? ' ' + extraClass : ''}` }, [
            title ? el('h3', { className: 'crm-tp-card-title', text: title }) : null,
            ...children.filter(Boolean)
        ]);
    }

    function safeHref(url) {
        const s = String(url || '').trim();
        if (s.startsWith('/api/crm/')) return s;
        if (/^https?:\/\//i.test(s)) return s;
        return '#';
    }

    const CRMVendorPackPanel = {
        formatInr,

        /** Build the confidential Vendor Left Column (never exposes Bid No, EMD, or Turnover). */
        buildVendorSideSections(inspector, base) {
            const pack = (inspector.context && inspector.context.previewData && inspector.context.previewData.vendor_pack)
                || base.vendor_pack || {};
            const refCode = pack.ref_code || base.ref_code || (inspector.context && inspector.context.refCode) || 'VP-TENDER';
            const pills = [
                el('span', { className: 'crm-row-bid', text: refCode })
            ];
            if (base.sl_no) pills.push(el('span', { className: 'crm-pill crm-pill-synced', text: `SL #${base.sl_no}` }));
            if (base.is_selected || pack.is_ai_shortlisted) {
                pills.push(el('span', { className: 'crm-pill crm-pill-pursue', text: '⭐ Selected Tender' }));
            }
            if (pack.extraction_source === 'agy') {
                pills.push(el('span', { className: 'crm-pill crm-pill-spec', text: '✨ AI Technical Pack' }));
            }

            const buyerParts = [base.department, base.organisation].filter(hasVal);
            const buyerLine = buyerParts.filter((v, i) => buyerParts.indexOf(v) === i).join(' · ');

            const headNode = el('div', { className: 'crm-tp-head' }, [
                el('div', { className: 'crm-tp-pills' }, pills),
                el('h2', { className: 'crm-tp-title', text: base.title || 'Procurement Requirement' }),
                buyerLine ? el('div', { className: 'crm-tp-buyer', text: buyerLine }) : null
            ]);

            const briefText = pack.summary_brief || base.summary_brief || '';
            const scopeItems = Array.isArray(pack.scope_items) ? pack.scope_items : [];
            const briefCard = (briefText || scopeItems.length > 0) ? sectionCard('Tender Brief & Scope', [
                briefText ? el('p', { className: 'crm-vp-brief-text', text: briefText }) : null,
                scopeItems.length > 0 ? el('ul', { className: 'crm-vp-list' }, scopeItems.map((it) =>
                    el('li', {}, [
                        el('strong', { text: `${it.item || 'Item'}` }),
                        hasVal(it.quantity) ? el('span', { className: 'crm-vp-qty', text: ` · Qty: ${it.quantity}` }) : null,
                        hasVal(it.notes) ? el('div', { className: 'crm-tp-muted', text: it.notes }) : null
                    ])
                )) : null
            ]) : null;

            const facts = [];
            const addFact = (label, value, wide) => {
                if (hasVal(value)) facts.push({ label, value: String(value), wide: Boolean(wide) });
            };
            addFact('Deadline', deadlineLabel(base.end_date));
            addFact('Published', base.start_date);
            const estStr = formatInr(base.est_value_inr, Boolean(base.est_value_estimated));
            addFact('Estimated Bid Value', estStr);
            addFact('Quantity', base.quantity);
            addFact('Ministry / Department', base.department, true);
            if (hasVal(base.organisation) && base.organisation !== base.department) {
                addFact('Organisation / Buyer', base.organisation, true);
            }
            addFact('City / State', base.location);
            addFact('Category', base.work_category);
            addFact('Warranty / Support', pack.warranty_summary, true);
            addFact('Delivery Timeline', pack.delivery_summary, true);

            const factsCard = facts.length > 0 ? sectionCard('Key Tender Details', [
                el('dl', { className: 'crm-tp-facts' }, facts.map((r) => el('div', { className: `crm-tp-fact${r.wide ? ' is-wide' : ''}` }, [
                    el('dt', { text: r.label }),
                    el('dd', { text: r.value })
                ])))
            ]) : null;

            const specs = Array.isArray(pack.technical_specs) ? pack.technical_specs : [];
            const specsCard = specs.length > 0 ? sectionCard(`Technical Specifications (${specs.length})`, [
                el('div', { className: 'crm-vp-kv-list' }, specs.slice(0, 18).map((s) =>
                    el('div', { className: 'crm-vp-kv-row' }, [
                        el('span', { className: 'crm-vp-kv-key', text: s.parameter || 'Parameter' }),
                        el('span', { className: 'crm-vp-kv-val', text: s.requirement || '' })
                    ])
                ))
            ]) : null;

            const atcTerms = Array.isArray(pack.atc_terms) ? pack.atc_terms : [];
            const atcCard = atcTerms.length > 0 ? sectionCard(`Additional Terms & Conditions (${atcTerms.length})`, [
                el('ul', { className: 'crm-vp-list' }, atcTerms.slice(0, 16).map((t) =>
                    el('li', {}, [
                        el('strong', { text: `${t.topic || 'ATC'}: ` }),
                        el('span', { text: t.detail || '' })
                    ])
                ))
            ]) : null;

            const responseCard = inspector.buildParticipationCard(base, false);
            return [headNode, briefCard, factsCard, specsCard, atcCard, responseCard];
        },

        /** Render a printable, structured Technical Brief & Spec Sheet inside the right-hand viewer. */
        buildVendorBriefViewer(inspector, viewerArea, base, crmFiles) {
            const pack = (inspector.context && inspector.context.previewData && inspector.context.previewData.vendor_pack)
                || base.vendor_pack || {};
            const refCode = pack.ref_code || base.ref_code || 'VP-TENDER';
            const printBtn = el('button', {
                type: 'button',
                className: 'crm-viewer-btn',
                text: '🖨️ Print Spec Sheet',
                onClick: () => window.print()
            });
            viewerArea.appendChild(inspector.buildViewerToolbar(`📋 Technical Brief & Operational Terms · ${refCode}`, [printBtn], viewerArea));

            const specs = Array.isArray(pack.technical_specs) ? pack.technical_specs : [];
            const atcTerms = Array.isArray(pack.atc_terms) ? pack.atc_terms : [];
            const nonRfpFiles = (crmFiles || []).filter((f) => f.file_kind !== 'rfp');
            const estStr = formatInr(base.est_value_inr, Boolean(base.est_value_estimated));

            const metaGrid = el('div', { className: 'crm-vp-sheet-meta' }, [
                hasVal(base.department) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Ministry / Dept' }), el('strong', { text: base.department })]) : null,
                hasVal(base.organisation) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Organisation' }), el('strong', { text: base.organisation })]) : null,
                hasVal(base.location) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Location' }), el('strong', { text: base.location })]) : null,
                hasVal(estStr) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Estimated Bid Value' }), el('strong', { text: estStr })]) : null,
                hasVal(base.end_date) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Bid End Date' }), el('strong', { text: deadlineLabel(base.end_date) })]) : null,
                hasVal(base.quantity) ? el('div', {}, [el('span', { className: 'crm-vp-meta-lbl', text: 'Quantity' }), el('strong', { text: String(base.quantity) })]) : null
            ].filter(Boolean));

            const docSheet = el('div', { className: 'crm-vp-sheet' }, [
                el('div', { className: 'crm-vp-sheet-head' }, [
                    el('div', { style: { display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap' } }, [
                        el('span', { className: 'crm-row-bid', text: refCode }),
                        base.sl_no ? el('span', { className: 'crm-pill crm-pill-synced', text: `SL #${base.sl_no}` }) : null,
                        el('span', { className: 'crm-pill crm-pill-neutral', text: base.work_category || 'Technical Procurement' })
                    ]),
                    el('h2', { className: 'crm-vp-sheet-title', text: base.title || 'Procurement Requirement' }),
                    metaGrid
                ]),
                (pack.summary_brief || base.summary_brief) ? el('div', { className: 'crm-vp-sheet-sec' }, [
                    el('h4', { text: '1. Requirement Brief' }),
                    el('p', { text: pack.summary_brief || base.summary_brief })
                ]) : null,
                nonRfpFiles.length > 0 ? el('div', { className: 'crm-vp-sheet-sec' }, [
                    el('h4', { text: `2. Attached Technical, BOQ & ATC Documents (${nonRfpFiles.length} Unique)` }),
                    el('div', { className: 'crm-vp-doc-cards' }, nonRfpFiles.map((f) => {
                        const dlUrl = safeHref(f.download_url || `/api/crm/files/${encodeURIComponent(f.id)}`);
                        return el('div', { className: 'crm-vp-doc-item' }, [
                            el('div', { style: { minWidth: '0', flex: '1' } }, [
                                el('div', { style: { fontWeight: '700', fontSize: '0.84rem' }, text: f.filename || 'Document' }),
                                f.ai_description ? el('div', { className: 'crm-tp-muted', text: f.ai_description }) : null
                            ]),
                            el('div', { style: { display: 'flex', gap: '0.4rem', alignItems: 'center' } }, [
                                el('button', {
                                    type: 'button',
                                    className: 'btn-crm-toolbar',
                                    text: '👁️ Open Tab',
                                    onClick: () => inspector.setActiveTab({ type: 'crm_file', id: f.id, file: f })
                                }),
                                el('a', { href: dlUrl, download: f.filename || 'document', className: 'btn btn-secondary', style: { padding: '0.28rem 0.6rem', fontSize: '0.75rem', textDecoration: 'none' }, text: '⬇️ Download' })
                            ])
                        ]);
                    }))
                ]) : null,
                specs.length > 0 ? el('div', { className: 'crm-vp-sheet-sec' }, [
                    el('h4', { text: '3. Technical Specifications' }),
                    el('table', { className: 'crm-csv-table' }, [
                        el('thead', {}, [el('tr', {}, [el('th', { text: 'Parameter' }), el('th', { text: 'Requirement' })])]),
                        el('tbody', {}, specs.map((s) => el('tr', {}, [
                            el('td', { style: { fontWeight: '600', width: '34%' }, text: s.parameter || 'Specification' }),
                            el('td', { text: s.requirement || '' })
                        ])))
                    ])
                ]) : null,
                (atcTerms.length > 0 || pack.warranty_summary || pack.delivery_summary) ? el('div', { className: 'crm-vp-sheet-sec' }, [
                    el('h4', { text: '4. Operational Additional Terms & Conditions (Warranty, Testing & Delivery)' }),
                    pack.warranty_summary ? el('p', { style: { fontSize: '0.82rem', marginBottom: '0.35rem' }, text: `🛡️ Warranty / CMC: ${pack.warranty_summary}` }) : null,
                    pack.delivery_summary ? el('p', { style: { fontSize: '0.82rem', marginBottom: '0.35rem' }, text: `🚚 Delivery: ${pack.delivery_summary}` }) : null,
                    atcTerms.length > 0 ? el('ul', { className: 'crm-vp-list' }, atcTerms.map((t) =>
                        el('li', {}, [el('strong', { text: `${t.topic || 'ATC'}: ` }), el('span', { text: t.detail || '' })])
                    )) : null
                ]) : null
            ].filter(Boolean));

            const scrollWrap = el('div', { className: 'crm-vp-sheet-wrap' }, [docSheet]);
            viewerArea.appendChild(scrollWrap);
        },

        /** Build Admin's "📦 Vendor Pack — What Vendor Sees" inspection & control card. */
        buildAdminPackCard(inspector, base) {
            const p = (inspector.context && inspector.context.previewData) || {};
            const adminPack = p.admin_vendor_pack || base.admin_vendor_pack;
            if (!adminPack) return null;

            const bidNo = inspector.context.bidNo || base.bid_no || adminPack.ref_code;
            const isAi = adminPack.extraction_source === 'agy';
            const files = Array.isArray(adminPack.files) ? adminPack.files : [];
            const warnings = Array.isArray(adminPack.admin_warnings) ? adminPack.admin_warnings : [];

            const extractBtn = el('button', {
                type: 'button',
                className: 'btn-crm-toolbar is-accent',
                style: { marginLeft: 'auto', padding: '0.26rem 0.58rem', fontSize: '0.73rem' },
                title: 'Run headless Antigravity CLI (gemini-4-hydrogen-high) to extract & deduplicate technical pack',
                text: isAi ? '🔄 Re-Extract AI Pack' : '✨ Extract with AI',
                onClick: async () => {
                    extractBtn.disabled = true;
                    extractBtn.textContent = '⏳ Running AI...';
                    try {
                        await window.CRMApi.extractVendorPack(bidNo, { use_agy: true, force: true });
                        await inspector.refreshPreview();
                        window.crmToast('Vendor Technical Pack extracted & updated.', 'success');
                        inspector.renderSide();
                        inspector.renderDoc(true);
                    } catch (err) {
                        window.crmToast(err.message || 'AI extraction failed', 'error');
                    } finally {
                        if (extractBtn.isConnected) {
                            extractBtn.disabled = false;
                            extractBtn.textContent = '🔄 Re-Extract AI Pack';
                        }
                    }
                }
            });

            const dellDec = String(adminPack.dell_decision || '').toUpperCase();
            const dellNode = dellDec ? el('div', { className: 'crm-vp-dell-box' }, [
                el('div', { style: { display: 'flex', alignItems: 'center', gap: '0.4rem', flexWrap: 'wrap' } }, [
                    el('span', {
                        className: `crm-pill ${dellDec.startsWith('BID') ? 'crm-pill-pursue' : (dellDec === 'DO_NOT_BID' ? 'crm-pill-drop' : 'crm-pill-review')}`,
                        text: `🤖 Office Dell Verdict: ${dellDec}`
                    }),
                    adminPack.is_ai_shortlisted ? el('span', { className: 'crm-pill crm-pill-synced', text: '⭐ Shown in Selected Window' }) : null
                ]),
                adminPack.dell_one_line ? el('div', { className: 'crm-tp-muted', text: adminPack.dell_one_line }) : null
            ]) : null;

            const fileNodes = files.map((pf) => {
                const leaks = Array.isArray(pf.leak_flags) ? pf.leak_flags : [];
                const visCheck = el('input', {
                    type: 'checkbox',
                    checked: pf.vendor_visible !== 0 && pf.vendor_visible !== false,
                    onChange: async (e) => {
                        try {
                            await window.CRMApi.setPackFileVisibility(pf.id, e.target.checked);
                            await inspector.refreshPreview();
                            window.crmToast(`${e.target.checked ? 'Shared' : 'Hidden'} "${pf.clean_filename}" for vendor.`, 'info', 2400);
                            inspector.renderSide();
                        } catch (err) {
                            e.target.checked = !e.target.checked;
                            window.crmToast(err.message || 'Could not update visibility', 'error');
                        }
                    }
                });
                return el('div', { className: 'crm-vp-admin-file' }, [
                    el('label', { className: 'crm-tp-check', style: { fontWeight: '600', color: 'var(--text-primary)' } }, [
                        visCheck,
                        el('span', { text: pf.clean_filename || 'Document' })
                    ]),
                    el('div', { style: { display: 'flex', gap: '0.3rem', flexWrap: 'wrap', paddingLeft: '1.35rem' } }, [
                        el('span', { className: 'crm-pill crm-pill-neutral', text: pf.file_kind || 'doc' }),
                        pf.duplicate_count > 1 ? el('span', { className: 'crm-pill crm-pill-synced', title: 'Identical multi-order links collapsed', text: `🔁 ${pf.duplicate_count}x links → 1 file` }) : null,
                        leaks.length > 0 ? el('span', { className: 'crm-pill crm-pill-review', title: leaks.join(', '), text: '⚠️ Check Bid ID / Turnover in Doc' }) : null
                    ])
                ]);
            });

            const specs = Array.isArray(adminPack.technical_specs) ? adminPack.technical_specs : [];
            const atc = Array.isArray(adminPack.atc_terms) ? adminPack.atc_terms : [];

            return sectionCard('📦 Vendor Pack (What Dylog Sees)', [
                el('div', { className: 'crm-tp-row' }, [
                    el('span', { className: 'crm-row-bid', text: adminPack.ref_code || 'VP-REF' }),
                    el('span', { className: `crm-pill ${isAi ? 'crm-pill-pursue' : 'crm-pill-neutral'}`, text: isAi ? '✨ Antigravity AI' : '⚡ Instant Parser' }),
                    extractBtn
                ]),
                dellNode,
                warnings.length > 0 ? el('ul', { className: 'crm-tp-flags' }, warnings.slice(0, 4).map((w) => el('li', { text: `⚠️ ${w}` }))) : null,
                files.length > 0 ? el('div', { className: 'crm-vp-admin-files' }, [
                    el('div', { style: { fontSize: '0.73rem', fontWeight: '700', color: 'var(--text-secondary)' }, text: `Deduplicated Vendor Documents (${files.filter((f) => f.vendor_visible !== 0).length}/${files.length} shared):` }),
                    ...fileNodes
                ]) : el('div', { className: 'crm-tp-muted', text: 'Main RFP hidden from vendor. Inline brief & extracted terms shared.' }),
                el('details', { className: 'crm-vp-preview-details' }, [
                    el('summary', { text: `👁️ Preview Vendor Brief, ${specs.length} Specs & ${atc.length} Below-ATC Clauses` }),
                    el('div', { className: 'crm-vp-preview-body' }, [
                        adminPack.summary_brief ? el('p', { text: adminPack.summary_brief }) : null,
                        adminPack.warranty_summary ? el('div', { className: 'crm-tp-muted', text: `🛡️ ${adminPack.warranty_summary}` }) : null,
                        specs.slice(0, 6).map((s) => el('div', { className: 'crm-tp-bd-detail', text: `• ${s.parameter}: ${s.requirement}` })),
                        atc.slice(0, 5).map((t) => el('div', { className: 'crm-tp-bd-detail', text: `• [${t.topic}] ${t.detail}` }))
                    ].filter(Boolean))
                ])
            ], 'crm-vp-admin-card');
        }
    };

    window.CRMVendorPackPanel = CRMVendorPackPanel;
})();
