"""Structured signal extraction from rich Defence, PSU, and GePNIC tender titles.

Portals like DefProc, BEL, HAL, ISRO, BDL, and DPSU GePNIC sites pack the
procurement mode (Indigenisation, Prototype R&D, SITC, Spares, Overhaul),
platform context (Airborne, Naval, Radar, Avionics, LRU), electrical/RF ratings,
and part/drawing numbers directly into the tender title and work description.
"""

from __future__ import annotations

import re
from typing import Any

_INTENT_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "indigenisation",
        "Indigenisation",
        re.compile(
            r"\b(?:indigeni[sz](?:ation|ed|ing)|indigenous(?:\s+development)?|"
            r"import\s+substitution|ab[-\s]?initio|make[-\s]?ii\b|make\s+in\s+india)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "design_dev",
        "Design & Prototype",
        re.compile(
            r"\b(?:design\s*(?:,|&|and)\s*(?:development|fabrication)|"
            r"development\s+of\s+prototype|prototype\s+development|prototype|"
            r"reverse\s+engineering|transfer\s+of\s+technology|\bToT\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "turnkey_sitc",
        "SITC / Turnkey",
        re.compile(
            r"\b(?:sitc|supply\s*,?\s*installation\s*,?\s*testing|"
            r"turnkey|epc\s+of|commissioning\s+of)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "maintenance_repair",
        "Repair / Overhaul",
        re.compile(
            r"\b(?:repair(?:ing)?\s+(?:and|&|of)|overhaul(?:ing)?|refurbishment|"
            r"camc\b|amc\s+of|annual\s+maintenance)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "supply",
        "Supply / Spares",
        re.compile(
            r"\b(?:procurement\s+of|supply\s+of|purchase\s+of|spares?\s+for)\b",
            re.IGNORECASE,
        ),
    ),
)

_PLATFORM_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Airborne", re.compile(r"\b(?:airborne|aircraft|helicopter|su-?30|mig-?\d+|LCA|tejas|dornier|alh)\b", re.I)),
    ("Naval", re.compile(r"\b(?:naval|shipborne|submarine|warship|torpedo|sonar|frigate|corvette)\b", re.I)),
    ("Avionics", re.compile(r"\b(?:avionics|flight\s+control|cockpit|hud\b|mfd\b|inertial\s+navigation)\b", re.I)),
    ("Radar / EW", re.compile(r"\b(?:radar|electronic\s+warfare|\bew\s+system|transceiver|seeker|jammer)\b", re.I)),
    ("LRU / Subsystem", re.compile(r"\b(?:lru\b|line\s+replaceable|pcb\s+assembly|ruggedi[sz]ed|sub[-\s]?assembly|mil[-\s]?std|mil[-\s]?grade)\b", re.I)),
)

_SPEC_TOKEN_RX = re.compile(
    r"\b(?:"
    r"\d+(?:\.\d+)?\s*(?:-\s*\d+(?:\.\d+)?\s*)?(?:GHz|MHz|kHz|kVA|MVA|kW|MW|Wp|kWp|Ah|mAh)\b"
    r"|\d+(?:\.\d+)?\s*V\s*(?:DC|AC)\b"
    r"|MIL-STD-\d+[A-Z]?\b"
    r"|IP[56]\d\b"
    r")",
    re.IGNORECASE,
)

_PART_NO_RX = re.compile(
    r"(?:Part\s*No\.?|P/N|Drg\.?\s*No\.?|Drawing\s*No\.?|NSN|Cat\.?\s*Part\s*No\.?)"
    r"\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/_.\-]{3,28})",
    re.IGNORECASE,
)

_QTY_RX = re.compile(
    r"(?:\bQty\.?\s*[:\-]?\s*(\d{1,6})\s*(?:Nos?\.?|Sets?|Units?|Lots?)?\b"
    r"|\b(\d{1,6})\s*(?:Nos\.?|Sets|Units)\b)",
    re.IGNORECASE,
)


def extract_title_signals(title: str | None, description: str | None = "") -> dict[str, Any]:
    """Extract structured procurement intent, platform tags, ratings, and part numbers."""
    combined = " ".join(p.strip() for p in (title or "", description or "") if p and p.strip())
    if not combined:
        return {
            "intents": [],
            "intent_labels": [],
            "platform_tags": [],
            "technical_specs": [],
            "part_numbers": [],
            "quantity_hint": None,
            "has_high_value_defence_intent": False,
        }

    intents: list[str] = []
    intent_labels: list[str] = []
    for intent_id, label, rx in _INTENT_RULES:
        if rx.search(combined):
            intents.append(intent_id)
            intent_labels.append(label)

    platform_tags: list[str] = []
    for tag, rx in _PLATFORM_RULES:
        if rx.search(combined):
            platform_tags.append(tag)

    specs: list[str] = []
    seen_specs: set[str] = set()
    for m in _SPEC_TOKEN_RX.finditer(combined):
        tok = re.sub(r"\s+", " ", m.group(0).strip())
        key = tok.lower()
        if key not in seen_specs:
            seen_specs.add(key)
            specs.append(tok)
            if len(specs) >= 4:
                break

    parts: list[str] = []
    seen_parts: set[str] = set()
    for m in _PART_NO_RX.finditer(combined):
        pno = m.group(1).strip(" .,:;)")
        if len(pno) >= 4 and pno.lower() not in seen_parts:
            seen_parts.add(pno.lower())
            parts.append(pno)
            if len(parts) >= 3:
                break

    qty_hint: str | None = None
    qm = _QTY_RX.search(combined)
    if qm:
        qty_hint = qm.group(1) or qm.group(2)

    high_value_defence = (
        "indigenisation" in intents
        or "design_dev" in intents
        or bool(platform_tags)
    )

    return {
        "intents": intents,
        "intent_labels": intent_labels,
        "platform_tags": platform_tags,
        "technical_specs": specs,
        "part_numbers": parts,
        "quantity_hint": qty_hint,
        "has_high_value_defence_intent": high_value_defence,
    }


__all__ = ["extract_title_signals"]
