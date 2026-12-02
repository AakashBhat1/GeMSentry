"""EMD / ePBG / pre-bid yes-no and amount field parsers."""

import re

from gemsentry.parsing.amounts import parse_amount_with_unit
from gemsentry.parsing.text import _first_number, _first_yes_no, _window_after
from gemsentry.textutils import _parse_inr_amount


def parse_yes_no_field(text_clean, label_patterns, window=120):
    """
    Find Yes/No after an English label (BE-15 bilingual-tolerant).
    Also accepts Yes/No immediately BEFORE the label (common GeM layout).
    Returns 'yes'|'no'|None (None = miss → caller maps to unknown).
    """
    for label in label_patterns:
        # Value after label
        snip, m = _window_after(text_clean, label, window=window)
        if m is not None:
            yn = _first_yes_no(snip)
            if yn:
                return yn
            # Value immediately before label (within 12 chars)
            pre = text_clean[max(0, m.start() - 12):m.start()]
            yn = _first_yes_no(pre)
            if yn:
                return yn
    return None


def parse_emd_required(text_clean):
    """EMD Required Yes/No — handles 'EMD Detail ... Required No' bilingual form."""
    # Prefer scoped EMD Detail block
    m = re.search(r'EMD\s+Detail', text_clean, re.IGNORECASE)
    if m:
        block = text_clean[m.start():m.start() + 200]
        # Stop before ePBG Detail if present
        stop = re.search(r'ePBG\s+Detail', block, re.IGNORECASE)
        if stop:
            block = block[:stop.start()]
        yn = _first_yes_no(block)
        # Prefer the Yes/No that follows 'Required' if present
        req = re.search(r'Required.{0,40}?(Yes|No)\b', block, re.IGNORECASE)
        if req:
            return req.group(1).lower()
        if yn:
            return yn
    gem_yn = parse_yes_no_field(text_clean, [r'EMD\s+Required'], window=40)
    if gem_yn:
        return gem_yn

    # Non-GeM NIT / PSU fallback (ISRO, BHEL, HAL, DPSU PDFs)
    nit_m = re.search(
        r'(?:Earnest\s+Money(?:\s+Deposit)?(?:\s*\(EMD\))?|Bid\s+Security(?:\s*/\s*EMD)?)'
        r'\s*[:\-]?\s*([^\n]{1,90})',
        text_clean or "",
        re.IGNORECASE,
    )
    if nit_m:
        tail = nit_m.group(1).strip()
        if re.search(r'\b(?:nil|none|not\s+applicable|not\s+required|n/?a|zero|exempt(?:ed)?)\b', tail, re.I):
            return "no"
        amt, _ = parse_amount_with_unit(tail)
        if amt is not None:
            return "no" if amt == 0 else "yes"
    return None


def parse_epbg_required(text_clean):
    m = re.search(r'ePBG\s+Detail', text_clean, re.IGNORECASE)
    if m:
        block = text_clean[m.start():m.start() + 220]
        # Stop at next major section
        for stopper in (r'MII\s+Purchase', r'MSE\s+Purchase', r'Bid\s+splitting', r'Split'):
            stop = re.search(stopper, block, re.IGNORECASE)
            if stop:
                block = block[:stop.start()]
                break
        req = re.search(r'Required.{0,40}?(Yes|No)\b', block, re.IGNORECASE)
        if req:
            return req.group(1).lower()
        yn = _first_yes_no(block)
        if yn:
            return yn
    gem_epbg = parse_yes_no_field(text_clean, [r'ePBG\s+Required'], window=40)
    if gem_epbg:
        return gem_epbg

    nit_pbg = re.search(
        r'(?:Performance\s+(?:Bank\s+Guarantee|Security)|Security\s+Deposit(?:\s*/\s*PBG)?)'
        r'\s*(?:\([^)]*\))?\s*[:\-]?\s*([^\n]{1,90})',
        text_clean or "",
        re.IGNORECASE,
    )
    if nit_pbg:
        tail = nit_pbg.group(1)
        if re.search(r'\b(?:nil|none|not\s+applicable|not\s+required|n/?a)\b', tail, re.I):
            return "no"
        if re.search(r'\d+(?:\.\d+)?\s*%', tail):
            return "yes"
    return None


def parse_emd_amount(text_clean):
    snip, _ = _window_after(text_clean, r'EMD\s+Amount(?:\s*\(INR\))?', window=60)
    if snip:
        num = _first_number(snip)
        if num:
            return _parse_inr_amount(num)
    # Alternate: "EMD value"
    snip, _ = _window_after(text_clean, r'EMD\s+value', window=60)
    if snip:
        num = _first_number(snip)
        if num:
            return _parse_inr_amount(num)
    # Non-GeM NIT fallback: unit-aware (Rs. 49,000 / 2.5 Lakh / INR 1,00,000)
    for rx in (
        r'Earnest\s+Money(?:\s+Deposit)?(?:\s*\(EMD\))?\s*[:\-]?\s*',
        r'Bid\s+Security(?:\s*/\s*EMD)?\s*[:\-]?\s*',
        r'\bEMD\s*(?:\(in\s+(?:Rs\.?|INR)\))?\s*[:\-]\s*',
    ):
        m = re.search(rx, text_clean or "", re.IGNORECASE)
        if m:
            window = (text_clean or "")[m.end():m.end() + 70]
            if re.search(r'^\s*(?:nil|none|not\s+applicable|n/?a)\b', window, re.I):
                return None
            amt, _ = parse_amount_with_unit(window)
            if amt is not None and amt > 0:
                return int(round(amt))
    return None


def parse_epbg_percentage(text_clean):
    snip, _ = _window_after(text_clean, r'ePBG\s+Percentage\s*(?:\(%\))?', window=40)
    if snip:
        num = _first_number(snip)
        if num:
            try:
                return float(num.replace(",", ""))
            except ValueError:
                return None
    nit_pct = re.search(
        r'(?:Performance\s+(?:Bank\s+Guarantee|Security)|Security\s+Deposit(?:\s*/\s*PBG)?)'
        r'[^\n]{0,70}?(\d{1,2}(?:\.\d+)?)\s*%',
        text_clean or "",
        re.IGNORECASE,
    )
    if nit_pct:
        try:
            val = float(nit_pct.group(1))
            if 0 < val <= 50:
                return val
        except ValueError:
            return None
    return None


def parse_prebid_required(text_clean):
    gem_pb = parse_yes_no_field(
        text_clean,
        [r'Pre-Bid\s+Meeting\s+Required', r'Pre\s*Bid\s+Meeting\s+Required'],
        window=60
    )
    if gem_pb:
        return gem_pb
    nit_pb = re.search(
        r'Pre[-\s]*Bid\s+(?:Meeting|Conference)\s*[:\-]\s*(Yes|No|Nil|Not\s+Applicable|NA|N/A)\b',
        text_clean or "",
        re.IGNORECASE,
    )
    if nit_pb:
        tok = nit_pb.group(1).lower()
        return "yes" if tok == "yes" else "no"
    return None
