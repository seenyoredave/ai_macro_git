"""Event-first discovery and editorial selection for the parallel Read trial.

These rules nominate and order candidates; they do not establish a fact or
remove the existing source, date, or grounding contract. No political or ESG
word blacklist is used. A single action category and bounded scale signal
replace accumulation of technical keywords. The writer makes the final choice.
"""
from __future__ import annotations

from collections import Counter
from difflib import SequenceMatcher
from dataclasses import dataclass
import math
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, unquote

from config.current_context_policy import (
    CURRENT_CONTEXT_QUALIFICATION_TIERS, current_context_tier_index,
    CURRENT_CONTEXT_PREFERRED_WINDOW_DAYS, CURRENT_CONTEXT_HARD_WINDOW_DAYS,
    assess_source,
)
from loaders.current_context_news import DOMAIN_KEYS

# A small set of observable event types, not a weighted vocabulary inventory.
# The ordering is provisional. Do not treat a score as proof of significance.
_ACTIONS = (
    ("implementation", 34, r"\b(?:beg[ai]n(?:s|ning)? (?:production|operations|construction)|commission(?:ed|s|ing)?|went online|enter(?:ed|s) service|open(?:ed|s) (?:a |its )?(?:new )?(?:plant|factory|facility|(?:semiconductor |chip )?fab|data cent[er]+)|complet(?:ed|es|ion)|enact(?:ed|s)|signed into law|effective immediately|impos(?:ed|es)|banned|revok(?:ed|es)|approv(?:ed|es)|grant(?:ed|s)|awarded|deployed|launched production)\b"),
    ("capital_or_contract", 30, r"\b(?:invest(?:s|ed|ment|ing)?|spend(?:s|ing)?|capex|capital expenditure|buildout|build-out|financ(?:es|ed)|(?:secur(?:es|ed)|clos(?:es|ed)|rais(?:es|ed|ing)) .{0,65}(?:funding|financing|capital|billion|million|round)|bond (?:sale|offering)|acquir(?:es|ed|ing)|acquisition|merg(?:es|ed|er)|(?:sign(?:s|ed)|award(?:s|ed)|win(?:s|ning)|won) .{0,65}(?:contract|agreement|order)|commit(?:s|ted) .{0,65}(?:capital|billion|million|investment)|expan(?:ds|ded|sion)|adds? .{0,60}(?:billion|million|\bGW\b|\bMW\b))\b"),
    ("measured_outcome", 25, r"\b(?:earnings|revenue|profit|output|production|shipments|sales|utilization|employment|layoffs?|hiring|adoption|productivity|electricity demand|capacity|prices?)\b.{0,80}\b(?:rose|fell|grew|declin(?:ed|es)|increas(?:ed|es)|decreas(?:ed|es)|surged|reached|record|report(?:ed|s)|\d+(?:\.\d+)?\s*%)|\b(?:report(?:ed|s)|cut(?:s)?|raises?|raised|lifts?|lifted|pull(?:s|ed|ing)|withdraw(?:s|n|ing)?|lower(?:s|ed)|logs?)\b.{0,80}\b(?:earnings|revenue|guidance|forecasts?|production|jobs|capacity)\b"),
    ("policy_action", 26, r"\b(?:bill|legislation|rule|regulation|tariffs?|export controls?|sanctions?|permits?|permitting|subsid(?:y|ies)|tax credit|investigation|lawsuit|settlement|fine|FERC|zoning board)\b.{0,90}\b(?:pass(?:ed|es)|introduc(?:ed|es)|propos(?:ed|es)|chang(?:ed|es)|cut|rais(?:es|ed)|restrict(?:s|ed)|filed|launched|approved|denied|rules? against|block(?:ed|s)|would|to (?:cut|raise|reduce|change|reprice))\b|\b(?:pass(?:ed|es)|introduc(?:ed|es)|propos(?:ed|es)|tighten(?:s|ed)|strengthen(?:s|ed)|impos(?:es|ed)|eas(?:es|ed)|sign(?:ed|s)|unveil(?:ed|s))\b.{0,90}\b(?:bill|legislation|rule|regulation|tariffs?|export controls?|sanctions?|permits?|permitting|subsid(?:y|ies)|tax credit)\b"),
    ("project_proposal", 18, r"\b(?:propos(?:es|ed)|plans?|files? to develop|seeks? approval)\b.{0,90}\b(?:campus|facility|plant|factory|fab|buildings?|data cent(?:er|re))\b"),
    ("commercial_technology", 18, r"\b(?:launch(?:ed|es)|releas(?:ed|es)|introduc(?:ed|es)|unveil(?:ed|s)|commercializ(?:ed|es)|deploy(?:s|ed)|roll(?:s|ed) out|ships?|shipments)\b"),
)
_ACTIONS = tuple((name, weight, re.compile(pattern, re.I)) for name, weight, pattern in _ACTIONS)
# A proposal is still potentially important, but not a realized outcome.
_FORWARD = re.compile(r"\b(?:plans?|propos(?:al|ed|es)|consider(?:s|ing)?|may|could|would|seeks?|aims?|in talks|forecast(?:s|ed)?|expects?|reportedly)\b", re.I)
_OPINION = re.compile(r"^(?:opinion|editorial|commentary|analysis|letters? to the editor)\s*[:|–—-]|\b(?:why you should|what you need to know|what we think|how to (?:invest|buy)|is it time to buy)\b", re.I)
_FORECAST_ONLY = re.compile(r"\b(?:market size|market forecast|projected market|CAGR)\b.{0,120}\b(?:to reach|by 20\d{2}|forecast|projected|expected|CAGR)\b|\b(?:forecast|predicts?|projection)\b.{0,100}\b(?:market size|CAGR)\b", re.I)
_MARKET_CHURN = re.compile(r"\b(?:stock|shares?)\b.{0,35}\b(?:rise|rose|fall|fell|slid|slide|jump|soar|drop|plunge|rally|gains?|decline|down|up)\b", re.I)
_TECH_EXPLAINER = re.compile(r"^(?:designing|understanding|explaining|how to|a guide to|a look at|the future of)\b", re.I)
_MONEY = re.compile(r"(?<!\w)(?:US\s*)?\$\s*([\d,.]+)\s*(trillion|billion|million|tn|bn|bil|mn|mil|[tbm])\b", re.I)
_CAPACITY = re.compile(r"(?<!\w)([\d,.]+)\s*(GW|MW)\b", re.I)
# Sparse domain phrases cover real industrial transactions missed by the
# original terminology. They only nominate a concrete development, not every
# mention of a company. Preserve the existing domain and topical checks for
# ordinary candidates.
_SUBJECTS = {
    "compute": r"\b(?:TSMC|chipmak(?:er|ing)|semiconductor fab|chip fab|wafer fab|chip manufacturing|advanced packaging|accelerators?|semiconductor manufacturing)\b",
    "finance": r"\b(?:AI (?:lab|startup|company|infrastructure)|data cent(?:er|re)s?|hyperscaler|OpenAI|Anthropic|Nvidia|TSMC|CoreWeave|chipmak(?:er|ing))\b",
    "market": r"\b(?:AI (?:stock|shares|equities|market)|Nvidia|TSMC|semiconductor (?:stock|shares)|AI chip(?:s|maker))\b",
    "data_center": r"\b(?:data cent(?:er|re)s?|hyperscale campus|server campus|colocation facilit(?:y|ies))\b",
    "connectivity": r"\b(?:submarine cable|subsea cable|fiber (?:network|optic)|internet exchange|interconnection facilit(?:y|ies)|optical network)\b",
    "power": r"\b(?:power plant|generation capacity|electricity (?:generation|demand|supply|cost)|data cent(?:er|re).{0,70}(?:power|electricity)|nuclear reactor)\b",
    "grid_storage": r"\b(?:transmission (?:lines?|costs?|capacity|grid)|interconnection queue|grid connection|battery storage|grid permitting)\b",
    "water": r"\b(?:data cent(?:er|re).{0,70}(?:water|cooling)|water supply|water permit|water consumption)\b",
    "adoption": r"\b(?:AI (?:adoption|deployment|use|users)|generative AI (?:adoption|use)|enterprise AI)\b",
    "workforce": r"\b(?:AI.{0,40}(?:jobs|employment|workers|layoffs)|semiconductor (?:jobs|employment|workers)|data cent(?:er|re).{0,40}(?:jobs|employment|workers))\b",
    "economic_impact": r"\b(?:AI.{0,45}(?:GDP|productivity|economic growth|capital spending)|information.processing investment)\b",
}
_SUBJECTS = {domain: re.compile(pattern, re.I) for domain, pattern in _SUBJECTS.items()}


def _scale(text: str) -> tuple[float, str]:
    # Scale is a modest, saturating tie-breaker. A currency figure is not
    # necessarily investment, and MW is not interchangeable with dollars.
    amounts = []
    for match in _MONEY.finditer(text):
        try:
            value = float(match[1].replace(",", ""))
        except ValueError:
            continue
        unit = match[2].lower()
        mult = 1000 if unit in {"trillion", "tn", "t"} else 0.001 if unit in {"million", "mn", "mil", "m"} else 1
        amounts.append(value * mult)
    capacities = []
    for match in _CAPACITY.finditer(text):
        try:
            capacities.append(float(match[1].replace(",", "")) * (1 if match[2].lower() == "gw" else .001))
        except ValueError:
            continue
    best = max([0., *amounts, *capacities])
    return min(12., 4 * math.log10(1 + best)), ("reported_magnitude" if best else "no_explicit_magnitude")


@dataclass(frozen=True)
class EventSignals:
    category: str
    score: float
    concrete: bool
    subject: bool
    forward: bool
    magnitude: str


def event_signals(title: str, domain: str, *, description: str = "") -> EventSignals:
    title = " ".join(str(title or "").split())
    # Description can establish a relevant subject, but must not inflate the
    # event score merely by containing a long list of technical terms.
    surface = f"{title} {description}"
    subject = bool(_SUBJECTS.get(domain) and _SUBJECTS[domain].search(surface))
    matches = [(name, weight) for name, weight, pattern in _ACTIONS if pattern.search(title)]
    category, score = max(matches, key=lambda pair: pair[1], default=("unclassified", 0))
    forward = bool(_FORWARD.search(title))
    if forward and category == "implementation":
        category, score = "proposed_or_announced", 25
    elif forward and matches:
        score -= 4
    scale, magnitude = _scale(title)
    if matches:
        score += scale
    if _MARKET_CHURN.search(title) and category not in {"implementation", "capital_or_contract", "policy_action", "measured_outcome"}:
        category, score = "routine_market_move", 4
    if _FORECAST_ONLY.search(title):
        category, score = "market_size_forecast", min(score, 7)
    if _TECH_EXPLAINER.search(title) or _OPINION.search(title):
        category, score = "analysis_or_opinion", min(score, 3)
    concrete = bool(matches and category not in {"analysis_or_opinion", "routine_market_move", "market_size_forecast"})
    return EventSignals(category, round(float(score), 3), concrete, subject, forward, magnitude)


def _source_bonus(source_score: float, evidence_role: str) -> float:
    role = {"official_statement": 8., "company_statement": 5.}.get(evidence_role, 0.)
    # Source remains important, but the pre-existing allowlist is the floor.
    return role + max(0., min(10., float(source_score) / 10))


def score_event(title: str, domain: str, *, source_score: float = 0., evidence_role: str = "", freshness: float = 0., description: str = "") -> float:
    sig = event_signals(title, domain, description=description)
    return round(sig.score + _source_bonus(source_score, evidence_role) + max(0., min(5., freshness)), 3)


# Explicit format markers only. A written news report that quotes a podcast
# is not itself a podcast; do not reject it merely for mentioning the word.
_PODCAST_TITLE = re.compile(r"^\s*(?:\[podcast\]|\(podcast\)|podcast\s*[:|–—-])|(?:\[podcast\]|\(podcast\)|[|–—]\s*podcast)\s*$", re.I)
_PODCAST_PATH = re.compile(r"(?:^|/)(?:podcasts?|audio-podcasts?)(?:/|$)", re.I)


def is_podcast(item: dict) -> bool:
    for key in ("title", "source_title", "display", "verified_fact"):
        if _PODCAST_TITLE.search(str(item.get(key) or "")):
            return True
    for key in ("link", "article_url", "source_url", "source_resolved_url", "evidence_seed_source_url"):
        try:
            url = urlsplit(str(item.get(key) or ""))
            if _PODCAST_PATH.search(unquote(url.path)):
                return True
        except ValueError:
            continue
    return False


class TrialDiscoveryPolicy:
    """Explicit opt-in selection policy passed to the shared discovery engine."""
    name = "event_significance_trial_v1_1"

    @staticmethod
    def exclusion_reason(item):
        return "podcast format excluded from trial" if is_podcast(item) else ""

    @staticmethod
    def signals(title, domain, description=""):
        return event_signals(title, domain, description=description)

    @staticmethod
    def rank(title, domain, source_score, role, freshness, description=""):
        return score_event(title, domain, source_score=source_score, evidence_role=role, freshness=freshness, description=description)

    @staticmethod
    def nomination(sig):
        # Only a concrete event with a domain-specific subject can rescue an
        # item from a narrow metadata vocabulary. It must still clear source,
        # freshness, URL, and existing independent grounding checks.
        return sig.concrete and sig.subject

    @staticmethod
    def owner_fit(title, domain, original_fit):
        # Specific physical activity takes precedence over a generic issuer
        # mention in a cross-domain capital or market story.
        specificity = 24.0
        if domain == "compute" and re.search(r"\b(?:chipmak(?:ing|er)|fab|chip manufacturing|semiconductor manufacturing)\b", title, re.I):
            specificity += 12.0
        return float(original_fit) + specificity

    @staticmethod
    def select(assigned, retained_domains):
        selected = {domain: [e for e in assigned.get(domain, []) if not is_podcast(e)] for domain in DOMAIN_KEYS}
        chosen = [event for values in selected.values() for event in values]
        domains = sorted(set(retained_domains) | {d for d, rows in selected.items() if rows})
        counts = Counter(str(e.get("qualification_tier") or "A") for e in chosen)
        reached = max((current_context_tier_index(k) for k in counts), default=0)
        return selected, {
            "preferred_window_days": CURRENT_CONTEXT_PREFERRED_WINDOW_DAYS,
            "hard_window_days": CURRENT_CONTEXT_HARD_WINDOW_DAYS,
            "selection_basis": "all_grounded_trial_events",
            "selection_target_min": None, "selection_target_max": None,
            "selection_max_tier": CURRENT_CONTEXT_QUALIFICATION_TIERS[reached].key,
            "selection_max_tier_label": CURRENT_CONTEXT_QUALIFICATION_TIERS[reached].label,
            "selected_event_count": len(chosen), "selected_domain_count": len(domains),
            "selected_domains": [d for d, rows in selected.items() if rows],
            "new_selected_domain_count": sum(bool(rows) for rows in selected.values()),
            "retained_baseline_domain_count": len(retained_domains), "retained_baseline_domains": sorted(retained_domains),
            "reader_domains": domains, "tier_reached": CURRENT_CONTEXT_QUALIFICATION_TIERS[reached].key,
            "tier_reached_label": CURRENT_CONTEXT_QUALIFICATION_TIERS[reached].label,
            "expanded_discovery_required": False, "available_domains_by_tier": {},
            "available_events_by_tier": {}, "selected_domains_by_tier": {}, "selected_events_by_tier": dict(counts),
        }


def _canonical_url(url: str) -> str:
    try:
        p = urlsplit(url)
        if not p.netloc:
            return ""
        query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid"}))
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), query, ""))
    except ValueError:
        return ""


def _normalize(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text).casefold()))


def rank_grounded_event(event: dict) -> float:
    domain = str(event.get("owner_domain") or event.get("domain") or "")
    title = str(event.get("display") or event.get("verified_fact") or event.get("source_title") or "")
    assessment = assess_source(event.get("source_name", ""), event.get("source_url", ""), event.get("source_url", ""))
    return score_event(title, domain, source_score=assessment.score, evidence_role=str(event.get("evidence_role") or assessment.evidence_role))


def select_editorial_news(events: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    """Deduplicate exact event/URL/fact copies globally, with no editorial cap.

    Shared discovery already clusters approximate event duplicates. In the
    briefing avoid aggressive fuzzy deletion of materially different facts.
    Instruct the writer to consolidate paraphrases and preserve novel details.
    """
    ordered = sorted(events, key=lambda e: (rank_grounded_event(e), str(e.get("event_date") or ""), str(e.get("event_id") or "")), reverse=True)
    seen_ids, seen_urls, seen_facts = set(), set(), set()
    out, audit = [], []
    prior_texts = []
    for e in ordered:
        event_id = str(e.get("event_id") or "")
        text = str(e.get("display") or e.get("verified_fact") or "").strip()
        if not event_id or not text or str(e.get("verification_status") or "").casefold() in {"no_match", "unverified_lead"}:
            continue
        if is_podcast(e):
            audit.append({"event_id": event_id, "domain": e.get("domain"), "old_priority": e.get("priority"), "trial_score": rank_grounded_event(e), "category": "podcast", "included": False, "development": text, "source_url": e.get("source_url", ""), "exclusion_reason": "podcast format excluded from trial"})
            continue
        url = _canonical_url(str(e.get("source_url") or ""))
        key = _normalize(text)
        duplicate = bool(event_id in seen_ids or (url and url in seen_urls) or key in seen_facts)
        # Collapse near-verbatim syndicated rewrites only. A change in numbers,
        # date or decision must survive; broad semantic clustering is already
        # handled upstream. Do not treat multiple sources as independent votes.
        numeric = tuple(re.findall(r"\d+(?:[.,]\d+)*", text))
        date = str(e.get("event_date") or "")
        if not duplicate and len(key.split()) >= 8:
            duplicate = any(date == old_date and numeric == old_numbers and
                            SequenceMatcher(None, key, old_key, autojunk=False).ratio() >= .93
                            for old_date, old_numbers, old_key in prior_texts)
        audit.append({"event_id": event_id, "domain": e.get("domain"), "old_priority": e.get("priority"), "trial_score": rank_grounded_event(e), "category": event_signals(str(e.get("source_title") or text), str(e.get("domain") or "")).category, "included": not duplicate, "development": text, "source_url": e.get("source_url", "")})
        if duplicate:
            continue
        seen_ids.add(event_id)
        if url:
            seen_urls.add(url)
        seen_facts.add(key)
        prior_texts.append((date, numeric, key))
        out.append(e)
    return out, audit
