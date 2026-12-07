"""Conservative, citation-scoped percentage comparisons for editorial passages.

Exact numeric checks remain in the existing validator. Only explicit, metric-
label-matched percentage claims are interpreted here. Ambiguous claims are not
approved by approximation. No network or model calls.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

_NUM = r"[+-]?\d+(?:\.\d+)?"
_DISPLAY = re.compile(rf"^\s*({_NUM})\s*%\s*$")
_CLAIM = re.compile(
    rf"(?P<verb>\s+(?:is|are|was|were|stood|stands|stand|remains?|remained|ranged|ranges)\s+|\s+)"
    rf"(?:(?P<range>between)\s+(?P<low>{_NUM})\s*%\s+and\s+(?P<high>{_NUM})\s*%|"
    rf"(?P<op>just above|just below|at least|at most|more than|less than|above|below|over|under|exceeds?|exceeded|approximately|roughly|about|around)\s+(?P<num>{_NUM})\s*%)"
    r"(?P<group>\s+(?:in|for|across|among)\s+(?:both|all)\s+(?:industries|sectors|companies|issuers|categories|groups|channels|measures|series))?",
    re.I,
)
_WORDS = re.compile(r"[A-Za-z0-9]+")


@dataclass(frozen=True)
class PercentageFact:
    fact_id: str
    label: str
    display: str
    value: Decimal
    words: tuple[str, ...]


@dataclass(frozen=True)
class Claim:
    start: int
    end: int
    phrase: str
    verb: str
    facts: tuple[PercentageFact, ...]
    numeric_spans: tuple[tuple[int, int], ...]
    supported: bool
    repairable: bool


def _quantum(text: str) -> Decimal:
    return Decimal(1).scaleb(-len(text.partition('.')[2]))


def _percentage_facts(fact_index, fact_ids):
    for fact_id in dict.fromkeys(fact_ids):
        f = fact_index.get(fact_id) or {}
        display = str(f.get('display') or '')
        label = str(f.get('label') or '')
        match = _DISPLAY.fullmatch(display)
        if not match or not label:
            continue
        shown = Decimal(match.group(1))
        try:
            raw = Decimal(str(f.get('value')))
            if not raw.is_finite():
                continue
            # Existing evidence packets store some percentages as ratios and
            # others as percentage points. Infer only when display verifies scale.
            candidates = {n for n in (raw, raw * 100)
                          if n.quantize(_quantum(match.group(1)), rounding=ROUND_HALF_UP) == shown}
            if len(candidates) != 1:
                continue
            value = candidates.pop()
        except (InvalidOperation, ValueError, TypeError):
            continue
        yield PercentageFact(str(fact_id), label, display.strip(), value,
                             tuple(w.lower() for w in _WORDS.findall(label)))


def _relation(value, op, token):
    n = Decimal(token)
    step = _quantum(token)
    if op == 'just above':
        return n < value <= n + step
    if op == 'just below':
        return n - step <= value < n
    if op in {'above', 'over', 'more than', 'exceed', 'exceeds', 'exceeded'}:
        return value > n
    if op in {'below', 'under', 'less than'}:
        return value < n
    if op == 'at least':
        return value >= n
    if op == 'at most':
        return value <= n
    return value.quantize(step, rounding=ROUND_HALF_UP) == n


def _scope_boundary(prefix):
    """A matched label may not be the suffix of an incompatible subject.

    Permit ordinary sentence/clause introductions (including the actual
    production 'with capacity utilization' clause), not arbitrary adjectives
    or nouns attached to the matched metric. Unsupported scope is not repaired.
    """
    return bool(re.search(r"(?:^|[.!?;:,]\s*|\b(?:with|while|and|but|whereas|that)\s+)(?:the\s+)?$", prefix, re.I))


def percentage_claims(text, fact_index, fact_ids):
    """Resolve explicit claims against cited metric labels, not a bag of numbers.

    A full label or shared label suffix of >=2 words must immediately precede
    the claim. Plural claims require an explicit both/all qualifier. A bare
    label suffix matching several facts is deliberately ambiguous.
    """
    facts = list(_percentage_facts(fact_index, fact_ids))
    groups = {}
    for f in facts:
        for n in range(2, len(f.words) + 1):
            groups.setdefault(f.words[-n:], []).append(f)
    claims = []
    used = set()
    for words in sorted(groups, key=lambda x: (-len(x), x)):
        metric = r'\b' + r'[\s-]+'.join(map(re.escape, words)) + r'\b'
        # The two explicitly named manufacturing series may share the
        # ordinary shorthand "utilization" for capacity utilization.
        if words == ('capacity', 'utilization'):
            metric = r'\b(?:capacity[\s-]+)?utilization\b'
        pattern = re.compile(metric, re.I)
        for m in pattern.finditer(text):
            q = _CLAIM.match(text, m.end())
            if q is None:
                continue
            spans = tuple(q.span(k) for k in ('low', 'high', 'num') if q.group(k) is not None)
            if any(s in used for s in spans):
                continue
            fs = tuple(groups[words])
            group = (q.group('group') or '').lower()
            # Reject negation or unscoped plural. Never use unrelated facts to
            # prove a numerical comparison merely because their values are close.
            before = text[max(0, m.start()-24):m.start()]
            negated = bool(re.search(r'\b(?:not|no|neither)\s*$', before, re.I))
            scoped = (len(fs) == 2 if 'both' in group else len(fs) >= 2 if 'all' in group else len(fs) == 1)
            scoped = scoped and _scope_boundary(text[:m.start()])
            if group:
                # The plural subject must actually be named in the same sentence.
                # A bare 'both industries' does not identify two cited series.
                prefix = re.split(r"(?<=[.!?])\s+", text[:m.start()])[-1]
                context_words = " " + " ".join(w.lower() for w in _WORDS.findall(prefix)) + " "
                subjects = [f.words[:-len(words)] for f in fs]
                scoped = scoped and all(subject and (" " + " ".join(subject) + " ") in context_words
                                        for subject in subjects)
            else:
                scoped = scoped and all(f.words == words for f in fs)
            # A longer explicit label always takes precedence. An incompatible
            # qualifier never inherits the cited metric merely by suffix.
            if q.group('range'):
                low, high = Decimal(q.group('low')), Decimal(q.group('high'))
                supported = scoped and low <= high and all(low <= f.value <= high for f in fs)
            else:
                supported = scoped and all(_relation(f.value, q.group('op').lower(), q.group('num')) for f in fs)
            claims.append(Claim(m.start(), q.end(), m.group(), q.group('verb').strip(), fs,
                                spans, bool(supported and not negated), bool(scoped and not negated)))
            used.update(spans)
    return sorted(claims, key=lambda c: c.start)


def percentage_number_support(text, fact_index, fact_ids):
    return {span: claim.supported for claim in percentage_claims(text, fact_index, fact_ids)
            for span in claim.numeric_spans}


def _replacement(text, claim):
    """Repair only a known clause with unambiguous citations and syntax."""
    if not claim.repairable:
        return None
    prefix = text[:claim.start]
    with_clause = bool(re.search(r'\bwith\s*$', prefix, re.I))
    if not with_clause and claim.verb.lower() not in {'is', 'are', 'was', 'were'}:
        return None
    if len(claim.facts) == 1:
        f = claim.facts[0]
        # Repeat full label if a generic suffix was used, to preserve scope.
        if tuple(_WORDS.findall(claim.phrase.lower())) != f.words:
            return None
        return f"{claim.phrase} {'of' if with_clause else claim.verb} {f.display}"
    # Retain explicit cited subject names, not an inferred aggregate.
    values = [f"{f.display} ({f.label})" for f in claim.facts]
    return f"{claim.phrase} {'of' if with_clause else claim.verb} " + ' and '.join(values)


def repair_percentage_passage(text, fact_index, fact_ids, failed_tokens):
    """One local exact-value rewrite, only if every failed token is covered.

    Caller must run the complete existing editorial validation again before
    publication. No unsupported citation, structural or unknown-grammar repair.
    """
    claims = [c for c in percentage_claims(text, fact_index, fact_ids) if not c.supported]
    if not claims:
        return None
    tokens = {text[a:b].lstrip('+') for c in claims for a,b in c.numeric_spans}
    if not set(failed_tokens).issubset(tokens):
        return None
    changes = []
    for c in claims:
        replacement = _replacement(text, c)
        if replacement is None:
            return None
        changes.append((c.start, c.end, replacement))
    for a,b,value in reversed(changes):
        text = text[:a] + value + text[b:]
    return text


def repair_failed_passages(synthesis, fact_index, validation):
    failures = validation.get('hard_failures') or []
    if not failures or any(f.get('reason') != 'unsupported_numeric_tokens' for f in failures):
        return None, []
    repaired = synthesis.model_copy(deep=True)
    passages = {f'{read.domain}.{field}': getattr(read, field)
                for read in repaired.domain_reads for field in ('headline', 'body')}
    passages['macro.headline'] = repaired.macro_read.headline
    passages.update({f'macro.paragraphs[{i}]': p for i,p in enumerate(repaired.macro_read.paragraphs)})
    journal = []
    for failure in failures:
        label = failure.get('label')
        passage = passages.get(label)
        if passage is None:
            return None, []
        before = passage.text
        after = repair_percentage_passage(before, fact_index, passage.fact_ids,
                                          failure.get('numeric_tokens') or [])
        if not after or before == after:
            return None, []
        passage.text = after
        journal.append({'label': label, 'before': before, 'after': after,
                        'method': 'deterministic_exact_percentage_repair'})
    return repaired, journal
