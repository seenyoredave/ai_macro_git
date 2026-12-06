"""Narrow deterministic improvements to the existing editorial validator.

This is not a semantic fact checker. It checks explicit metric-label claims,
unit equivalence and explicitly grounded two-metric percentage-point arithmetic.
Unrecognized phrasing still receives the normal cited-number check. No invented
combinations of all available values are admitted as arithmetic support.
"""
from __future__ import annotations
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from analytics.editorial_numeric_claims import percentage_number_support
from analytics.read_validation import validate_editorial_synthesis, _negative_direction_near_number

_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_SCALE = {"k": 1000, "thousand": 1000, "m": 10**6, "mn": 10**6, "mil": 10**6, "million": 10**6,
          "b": 10**9, "bn": 10**9, "bil": 10**9, "billion": 10**9, "t": 10**12, "tn": 10**12,
          "tril": 10**12, "trillion": 10**12}
_Q = re.compile(rf"(?<![\w.])(?P<sign>[+−-]?)\s*(?P<currency>\$|USD\s+)?(?P<num>{_NUMBER})"
                r"(?:\s*(?P<scale>trillion|billion|million|thousand|tril|bil|mil|tn|bn|mn|[tkmb])(?![\w]))?"
                r"(?:[\s-]*(?P<unit>percentage[\s-]+points?|percent(?:age)?|pp|%|dollars?|USD|GW|MW|GWh|MWh|kWh|TWh|years?|months?|days?|miles?|times|[x×])(?![A-Za-z]))?"
                r"(?![\w])", re.I)
# Explicit label followed by a number. Do not try to infer a metric from
# arbitrary semantic similarity or repair the prose automatically.
_LINK = re.compile(r"\s*(?:(?:is|are|was|were|stood|stands?|remains?|remained|reached|at|of|equals?|came in|registered)\s+)*(?:(?:roughly|about|around|approximately|nearly)\s+)?[:=,(]?\s*", re.I)
_APPROX = re.compile(r"\b(?:roughly|about|around|approximately|nearly)\b", re.I)
_GAP = re.compile(r"\b(?:difference|gap|spread|differential|margin|exceed(?:s|ed)?|above|below|higher|lower|more|less)\b", re.I)

@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: str
    start: int
    end: int
    number_start: int
    number_end: int
    resolution: Decimal
    text: str


def quantities(text: str) -> list[Quantity]:
    out = []
    for m in _Q.finditer(str(text or "")):
        try:
            raw = m['num'].replace(',', '')
            v = Decimal(raw)
            scale = Decimal(_SCALE.get((m['scale'] or '').casefold(), 1))
            res = Decimal(1).scaleb(-len(raw.partition('.')[2])) * scale
            if m['sign'] in {'-', '−'}:
                v = -v
            v *= scale
            u = (m['unit'] or '').casefold().replace('-', ' ')
            if m['currency'] or u in {'dollar', 'dollars', 'usd'}:
                unit = 'usd'
            elif u in {'%', 'percent', 'percentage'}:
                unit = 'percent'
            elif u.startswith('percentage point') or u == 'pp':
                unit = 'pp'
            elif u in {'x', '×', 'times'}:
                unit = 'multiple'
            elif u in {'gw', 'mw'}:
                unit = 'mw'
                if u == 'gw': v *= 1000; res *= 1000
            elif u in {'gwh', 'mwh', 'kwh', 'twh'}:
                unit = 'mwh'; factor = Decimal({'gwh':1000,'mwh':1,'kwh':'.001','twh':1000000}[u]);v *= factor;res *= factor
            else:
                unit = u.rstrip('s')
            out.append(Quantity(v, unit, m.start(), m.end(), m.start('num'), m.end('num'), res, m.group().strip()))
        except (ValueError, InvalidOperation):
            continue
    return out


def _same(a: Quantity, b: Quantity, *, text: str, approximate=False, explicit=False) -> bool:
    # Generic untyped claims may use the normal number-presence fallback.
    # Explicit labels may omit a unit in prose but cannot assert a wrong one.
    if a.unit and b.unit and a.unit != b.unit:
        return False
    if a.unit and not b.unit and (explicit or a.unit in {'usd','percent','pp','multiple','mw','mwh'}):
        return False
    if a.value == b.value:
        return True
    if a.value >= 0 and a.value == -b.value and _negative_direction_near_number(text, a.text):
        return True
    if approximate:
        try:
            return (b.value / a.resolution).quantize(Decimal(1), rounding=ROUND_HALF_UP) * a.resolution == a.value
        except InvalidOperation:
            return False
    return False


def _label_pattern(label: str):
    tokens = re.findall(r"[A-Za-z0-9]+", label)
    if len(tokens) < 2:
        return None
    return re.compile(r"(?<!\w)" + r"[\s\-–—/]+".join(re.escape(t) for t in tokens) + r"(?!\w)", re.I)


def _sentence(text, q):
    # Avoid splitting a decimal at its decimal point.
    left = list(re.finditer(r"[!?;]|\.(?=\s+[A-Z]|$)", text[:q.start]))
    right = re.search(r"[!?;]|\.(?=\s+[A-Z]|$)", text[q.end:])
    return text[left[-1].end() if left else 0:q.end + right.start() if right else len(text)]


def _explicit_association(text: str, q: Quantity, facts: list[dict]) -> tuple[list[dict], bool]:
    matches = []
    for fact in facts:
        pattern = _label_pattern(str(fact.get('label') or ''))
        if not pattern:
            continue
        for m in pattern.finditer(text, 0, q.start):
            intervening = text[m.end():q.start]
            if _LINK.fullmatch(intervening):
                matches.append((m.end()-m.start(), fact, bool(_APPROX.search(intervening))))
    if not matches:
        return [], False
    longest = max(x[0] for x in matches)
    return [f for n,f,_ in matches if n == longest], any(a for n,_,a in matches if n == longest)


def _supported_pp_gap(text: str, q: Quantity, facts: list[dict]) -> bool:
    if q.unit != 'pp':
        return False
    sentence = _sentence(text, q)
    if not _GAP.search(sentence):
        return False
    named = []
    for f in facts:
        pattern = _label_pattern(str(f.get('label') or ''))
        displayed = quantities(str(f.get('display') or ''))
        if pattern and pattern.search(sentence) and len(displayed) == 1 and displayed[0].unit == 'percent':
            named.append((pattern.search(sentence).start(), f, displayed[0]))
    if len(named) != 2:
        return False
    named.sort(key=lambda x:x[0]); a,b = named[0][2], named[1][2]
    delta = a.value-b.value
    # Only permit explicitly expressed difference. Directional claims require
    # the named order and correct sign, not a convenient absolute value.
    direction = re.search(r'\b(?:exceed(?:s|ed)?|higher|above|more|lower|below|less)\b', sentence, re.I)
    if direction:
        positive = direction.group().casefold() not in {'lower','below','less'}
        if (positive and delta <= 0) or (not positive and delta >= 0):
            return False
    elif not re.search(r'\b(?:difference|gap|spread|differential|margin)\b', sentence, re.I):
        return False
    return q.value == abs(delta)


def unsupported_numbers(passage, fact_index, event_index, supplied_fact_ids, supplied_event_ids):
    facts = [fact_index[f] for f in dict.fromkeys(passage.fact_ids) if f in supplied_fact_ids and f in fact_index]
    events = [event_index[e] for e in dict.fromkeys(passage.event_ids) if e in supplied_event_ids and e in event_index]
    # For explicitly labelled claims only the metric's displayed value can
    # establish its magnitude, not numbers in its measurement-context prose.
    allowed = [q for f in facts for key in ('label','display','context') for q in quantities(str(f.get(key) or ''))]
    allowed += [q for e in events for key in ('date','development') for q in quantities(str(e.get(key) or ''))]
    scoped = percentage_number_support(passage.text, fact_index, [f for f in passage.fact_ids if f in supplied_fact_ids])
    unsupported = []
    for q in quantities(passage.text):
        # Keep the existing proven, scope-aware percentage comparisons. Its
        # spans refer to the numeric text and can include a sign.
        relation = scoped.get((q.number_start, q.number_end))
        if relation is None and q.value < 0:
            relation = scoped.get((q.number_start-1, q.number_end))
        associated, approx = _explicit_association(passage.text, q, facts)
        if relation is not None:
            ok = relation
        elif _supported_pp_gap(passage.text, q, facts):
            ok = True
        elif associated:
            ok = all(any(_same(q, v, text=passage.text, approximate=approx, explicit=True)
                         for v in quantities(str(f.get('display') or ''))) for f in associated)
        else:
            ok = any(_same(q, v, text=passage.text) for v in allowed)
        if not ok and q.text not in unsupported:
            unsupported.append(q.text)
    return unsupported


def validate_trial(synthesis, packets, *, briefing, candidate_domains, bootstrap=False):
    result = validate_editorial_synthesis(synthesis, packets, briefing=briefing,
                                          candidate_domains=candidate_domains, bootstrap=bootstrap,
                                          allow_cross_domain=True, numeric_checker=unsupported_numbers)
    # Style is editorial judgment; do not flag punctuation by itself.
    result['diagnostics'] = [d for d in result.get('diagnostics', []) if d.get('reason') != 'semicolon']
    result['validator_version'] = 'trial-1.1'
    result['publication_policy'] = 'trial_only_not_publishable'
    return result
