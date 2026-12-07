"""Minimal publication gate for AI Macro generated commentary.

The gate protects factual grounding and basic structural integrity.  Stylistic
patterns are recorded as diagnostics so early runs can be evaluated without
turning every historical model quirk into a publication rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any, Iterable

from analytics.read_briefing import briefing_event_ids, briefing_fact_ids
from analytics.editorial_quality import diagnose_passage
from analytics.editorial_numeric_claims import percentage_number_support
from analytics.read_evidence import evidence_fact_index
from analytics.read_models import GeneratedEditorialSynthesis, SupportedPassage

EDITORIAL_VALIDATOR_VERSION = "6.0.3"

_NEGATIVE_DIRECTION_RE = re.compile(
    r"\b(?:fell|fallen|falling|falls?|decline|declined|declining|declines|decrease|decreased|decreasing|decreases|"
    r"drop|dropped|dropping|drops|contract|contracted|contracting|contracts|contraction|down|lower|below|negative|"
    r"reduce|reduced|reducing|reduction|lost|loss|weakened?|weakening)\b",
    re.IGNORECASE,
)
_CONSECUTIVE_REPEAT_RE = re.compile(r"\b([A-Za-z]{2,})\b(?:\s+\1\b){2,}", re.IGNORECASE)
def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+[\w'’-]*\b", str(text or "")))


def _negative_direction_near_number(text: str, rendered: str) -> bool:
    source = str(text or "")
    for match in re.finditer(re.escape(rendered), source, flags=re.IGNORECASE):
        left = source[max(0, match.start() - 72):match.start()]
        right = source[match.end():min(len(source), match.end() + 24)]
        left = re.split(r"[.!?;]", left)[-1]
        right = re.split(r"[.!?;]", right)[0]
        if _NEGATIVE_DIRECTION_RE.search(left) or _NEGATIVE_DIRECTION_RE.search(right):
            return True
    return False


def _event_index(briefing: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(event.get("event_id") or ""): dict(event)
        for event in briefing.get("recent_developments", []) or []
        if isinstance(event, dict) and event.get("event_id")
    }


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
_APPROX_BEFORE_QUANTITY = re.compile(_APPROX.pattern + r"\s*$", re.I)
_PARTITIVE_INTRO = r"(?:^|[.!?;]\s*)\s*(?:among|within|out of|of)\s+(?:the\s+)?"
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


def _explicit_association(text: str, q: Quantity, facts: list[dict]) -> tuple[list[dict], bool, list[dict]]:
    matches = []
    populations = []
    for fact in facts:
        pattern = _label_pattern(str(fact.get('label') or ''))
        if not pattern:
            continue
        # In "Of the 1,490 campuses with ... , 218 ...", associate the
        # explicit denominator with its following label before checking the subset.
        if not q.unit and re.search(_PARTITIVE_INTRO + r"$", text[:q.number_start], re.I):
            suffix_start = q.number_end
            gap = re.match(r"\s+", text[suffix_start:])
            if gap:
                m = pattern.match(text, suffix_start + gap.end())
                if m and re.match(r"\s*,", text[m.end():]):
                    matches.append((m.end()-m.start(), fact, False))
        for m in pattern.finditer(text, 0, q.start):
            intervening = text[m.end():q.start]
            # An introductory population is the denominator, not the
            # subject of the following count: "Among [population], 218 ...".
            if re.fullmatch(r"\s*,\s*", intervening) and re.search(
                    _PARTITIVE_INTRO + rf"(?:{_NUMBER}\s+)?$",
                    text[:m.start()], re.I):
                populations.append(fact)
                continue
            if _LINK.fullmatch(intervening):
                matches.append((m.end()-m.start(), fact, bool(_APPROX.search(intervening))))
    if not matches:
        return [], False, populations
    longest = max(x[0] for x in matches)
    return [f for n,f,_ in matches if n == longest], any(a for n,_,a in matches if n == longest), populations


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


def _supported_currency_ratio(text, q, facts, events):
    """Check a stated monetary ratio, never arbitrary pairs of cited numbers.

    Both operands must be written and independently supported. An anaphoric
    increment may refer only to the single amount explicitly added in the
    immediately preceding sentence. This is arithmetic, not event deduplication.
    """
    if q.unit != 'percent' or q.value < 0:
        return False
    suffix = text[q.end:]
    of = re.match(r"\s+of\s+(?:the\s+)?", suffix, re.I)
    if not of:
        return False
    denominators = quantities(suffix[of.end():])
    if not denominators or denominators[0].start != 0:
        return False
    denominator = denominators[0]
    if denominator.unit != 'usd' or denominator.value <= 0:
        return False
    prefix = text[:q.start].rstrip()
    approx = _APPROX_BEFORE_QUANTITY.search(prefix)
    if approx:
        prefix = prefix[:approx.start()].rstrip()
    # Explicit operand in the same clause, or the immediately preceding
    # sentence's sole increment. No cross-paragraph or arbitrary ratio search.
    match = re.search(r"\b(?:that|this)\s+increment(?:\s+alone)?\s+(?:is|was|represents|equals)$", prefix, re.I)
    if match:
        prior = prefix[:match.start()].rstrip()
        if not prior.endswith('.'):
            return False
        sentence = re.split(r"[!?;]|\.(?=\s+[A-Z])", prior[:-1])[-1]
        amounts = [v for v in quantities(sentence) if v.unit == 'usd']
        if len(amounts) != 1 or not re.search(r"\badded\s*$", sentence[:amounts[0].start], re.I):
            return False
        numerator = amounts[0]
    else:
        amounts = quantities(prefix)
        if not amounts or not re.fullmatch(r"\s+(?:is|was|represents|equals)", prefix[amounts[-1].end:], re.I):
            return False
        numerator = amounts[-1]
    if numerator.unit != 'usd' or numerator.value < 0:
        return False
    cited = [v for f in facts for v in quantities(str(f.get('display') or '')) if v.unit == 'usd']
    cited += [v for e in events for v in quantities(str(e.get('development') or '')) if v.unit == 'usd']
    if not all(any(v.value == operand.value for v in cited) for operand in (numerator, denominator)):
        return False
    ratio = 100 * numerator.value / denominator.value
    return (ratio.quantize(q.resolution, rounding=ROUND_HALF_UP) if approx else ratio) == q.value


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
        associated, approx, populations = _explicit_association(passage.text, q, facts)
        if relation is not None:
            ok = relation
        elif _supported_pp_gap(passage.text, q, facts):
            ok = True
        elif associated:
            ok = all(any(_same(q, v, text=passage.text, approximate=approx, explicit=True)
                         for v in quantities(str(f.get('display') or ''))) for f in associated)
        else:
            # In a partitive construction the population itself cannot prove
            # the subset's size. Other explicitly cited evidence still can.
            candidates = allowed if not populations else (
                [v for f in facts if f not in populations for key in ('label','display','context')
                 for v in quantities(str(f.get(key) or ''))]
                + [v for e in events for key in ('date','development') for v in quantities(str(e.get(key) or ''))]
            )
            ok = any(_same(q, v, text=passage.text) for v in candidates)
            if not ok:
                ok = _supported_currency_ratio(passage.text, q, facts, events)
            # A paraphrased label can still carry an explicitly rounded quantity.
            # Round only cited displayed values in the same normalized unit;
            # never round a date, a number in context prose, or an uncited value.
            if not ok and q.unit and _APPROX_BEFORE_QUANTITY.search(passage.text[:q.start]):
                ok = any(
                    q.unit == v.unit and _same(q, v, text=passage.text, approximate=True)
                    for f in facts if f not in populations for v in quantities(str(f.get('display') or ''))
                )
        if not ok and q.text not in unsupported:
            unsupported.append(q.text)
    return unsupported


def _failure(label: str, reason: str, message: str, **details: Any) -> dict[str, Any]:
    return {"label": label, "reason": reason, "message": message, **details}


def _validate_passage(
    passage: SupportedPassage,
    *,
    label: str,
    fact_index: dict[str, dict[str, Any]],
    event_index: dict[str, dict[str, Any]],
    supplied_fact_ids: set[str],
    supplied_event_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    hard: list[dict[str, Any]] = []
    diagnostics = [issue.to_dict() for issue in diagnose_passage(passage, scope=label)]
    fact_ids = [str(value) for value in passage.fact_ids]
    event_ids = [str(value) for value in passage.event_ids]

    if not fact_ids and not event_ids:
        hard.append(_failure(label, "missing_support", "Passage contains no supporting fact_ids or event_ids."))

    unknown_facts = [fact_id for fact_id in fact_ids if fact_id not in supplied_fact_ids or fact_id not in fact_index]
    if unknown_facts:
        hard.append(_failure(label, "unknown_fact_ids", "Passage cites facts that were not supplied.", fact_ids=unknown_facts))
    unknown_events = [event_id for event_id in event_ids if event_id not in supplied_event_ids or event_id not in event_index]
    if unknown_events:
        hard.append(_failure(label, "unknown_event_ids", "Passage cites developments that were not supplied.", event_ids=unknown_events))

    unsupported = unsupported_numbers(passage, fact_index, event_index, supplied_fact_ids, supplied_event_ids)
    if unsupported:
        hard.append(_failure(
            label,
            "unsupported_numeric_tokens",
            "Passage contains numbers not present in its cited support.",
            numeric_tokens=unsupported,
        ))

    if _CONSECUTIVE_REPEAT_RE.search(passage.text):
        hard.append(_failure(label, "obviously_broken_prose", "Passage repeats the same word three or more times consecutively."))

    words = _word_count(passage.text)
    if words > 450:
        hard.append(_failure(label, "gross_length", f"Passage contains {words} words; output is clearly outside the product format."))
    return hard, diagnostics


def _iter_macro_passages(synthesis: GeneratedEditorialSynthesis) -> Iterable[tuple[str, SupportedPassage]]:
    yield "macro.headline", synthesis.macro_read.headline
    for index, paragraph in enumerate(synthesis.macro_read.paragraphs):
        yield f"macro.paragraphs[{index}]", paragraph


def validate_editorial_synthesis(
    synthesis: GeneratedEditorialSynthesis,
    packets: dict[str, dict[str, Any]],
    *,
    briefing: dict[str, Any],
    candidate_domains: Iterable[str],
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Return a low-bar factual/sanity publication decision for one candidate."""
    candidates = [str(domain) for domain in candidate_domains]
    model_domains = [str(read.domain) for read in synthesis.domain_reads]
    hard: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []

    if len(model_domains) != len(set(model_domains)):
        hard.append(_failure("editorial_synthesis", "duplicate_domains", "Domain Reads contain duplicate domains."))
    if bootstrap:
        if model_domains != candidates:
            hard.append(_failure(
                "editorial_synthesis",
                "bootstrap_domain_mismatch",
                "The first publication must return every candidate domain in order.",
                candidate_domains=candidates,
                returned_domains=model_domains,
            ))
    else:
        unexpected = [domain for domain in model_domains if domain not in candidates]
        if unexpected:
            hard.append(_failure(
                "editorial_synthesis",
                "unexpected_domains",
                "Domain Reads may only replace sections identified as update candidates.",
                candidate_domains=candidates,
                returned_domains=model_domains,
                unexpected_domains=unexpected,
            ))

    fact_index = evidence_fact_index(packets)
    events = _event_index(briefing)
    supplied_facts = briefing_fact_ids(briefing)
    supplied_events = briefing_event_ids(briefing)

    checked = 0
    for read in synthesis.domain_reads:
        for field, passage in (("headline", read.headline), ("body", read.body)):
            checked += 1
            passage_hard, passage_diagnostics = _validate_passage(
                passage,
                label=f"{read.domain}.{field}",
                fact_index=fact_index,
                event_index=events,
                supplied_fact_ids=supplied_facts,
                supplied_event_ids=supplied_events,
            )
            hard.extend(passage_hard)
            diagnostics.extend(passage_diagnostics)

    macro_words = 0
    for label, passage in _iter_macro_passages(synthesis):
        checked += 1
        macro_words += _word_count(passage.text)
        passage_hard, passage_diagnostics = _validate_passage(
            passage,
            label=label,
            fact_index=fact_index,
            event_index=events,
            supplied_fact_ids=supplied_facts,
            supplied_event_ids=supplied_events,
        )
        hard.extend(passage_hard)
        diagnostics.extend(passage_diagnostics)
    if macro_words > 1000:
        hard.append(_failure("macro", "gross_length", f"Macro Read contains {macro_words} words; output is clearly outside the product format."))

    return {
        "passed": not hard,
        "hard_errors": [str(item.get("message") or item.get("reason") or "") for item in hard],
        "hard_failures": hard,
        "diagnostics": diagnostics,
        "checked_passages": checked,
        "publication_policy": "minimal_grounding_and_sanity_gate",
        "validator_version": EDITORIAL_VALIDATOR_VERSION,
    }


__all__ = ["EDITORIAL_VALIDATOR_VERSION", "validate_editorial_synthesis"]
