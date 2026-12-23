"""Generic posting title classification, role bucketing, and req-level deduplication.

Rule patterns and per-company overrides are loaded from external seed config,
never hardcoded in this module.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

HEADLINE_TIERS = ("1a", "1b")

_ENG_RE = re.compile(
    r"\b(engineer|engineering|developer|architect|scientist|researcher|sre|devops|mlops|"
    r"security|infrastructure|backend|frontend|fullstack|full[- ]stack|data platform|"
    r"software|hardware|robotics|firmware|compiler|systems?)\b",
    re.I,
)
_GTM_RE = re.compile(
    r"\b(sales|account executive|account manager|business development|bdr|sdr|solutions?|"
    r"partner|partnership|channel|alliance|customer success|presales|pre[- ]sales|"
    r"field marketing|marketing|growth|demand gen|revenue|revops|go[- ]to[- ]market|gtm|"
    r"enterprise account|commercial)\b",
    re.I,
)
_OPS_RE = re.compile(
    r"\b(operations|ops|finance|accounting|controller|treasury|legal|counsel|compliance|"
    r"privacy|people|recruiter|recruiting|talent|human resources|hr|workplace|facilities|"
    r"procurement|supply chain|admin|executive assistant|office manager|tax|audit|payroll)\b",
    re.I,
)


class Taxonomy:
    """Compiled rule matcher preserving the exact tiered override semantics."""

    def __init__(self, cfg: Mapping[str, Any]):
        self.version = cfg.get("version", 0)
        self.raw = cfg
        self._t1a = self._compile((cfg.get("tier1a") or {}).get("patterns", []))
        self._t1b = self._compile((cfg.get("tier1b") or {}).get("patterns", []))
        self._t2 = self._compile((cfg.get("tier2") or {}).get("patterns", []))
        self._excl = self._compile((cfg.get("exclusions") or {}).get("patterns", []))
        self.overrides = cfg.get("company_overrides") or {}

    @staticmethod
    def _compile(patterns: Sequence[str]) -> list[re.Pattern[str]]:
        return [re.compile(p, re.I) for p in patterns]

    def decision_for_company(self, company_key: str, *, field: str = "tier1b") -> str:
        """Return 'accept', 'reject', or 'pending' for ambiguous-tier company overrides."""
        rec = self.overrides.get(company_key) or {}
        d = str(rec.get(field, "")).lower()
        return d if d in ("accept", "reject") else "pending"

    def classify(self, title: str, company_key: str) -> dict[str, Any]:
        """Classify a title as {tier, counted, excluded_by, decision}."""
        t = title or ""
        if any(p.search(t) for p in self._t1a):
            return {"tier": "1a", "counted": True, "excluded_by": None, "decision": "auto"}

        hit_excl = next((p.pattern for p in self._excl if p.search(t)), None)

        if any(p.search(t) for p in self._t1b):
            if hit_excl:
                return {"tier": None, "counted": False, "excluded_by": hit_excl, "decision": "excluded"}
            decision = self.decision_for_company(company_key)
            return {
                "tier": "1b",
                "counted": decision == "accept",
                "excluded_by": None,
                "decision": decision,
            }

        if any(p.search(t) for p in self._t2):
            if hit_excl:
                return {"tier": None, "counted": False, "excluded_by": hit_excl, "decision": "excluded"}
            return {"tier": "2", "counted": False, "excluded_by": None, "decision": "auto"}

        return {"tier": None, "counted": False, "excluded_by": None, "decision": "auto"}


_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s/&+]")
_TAIL = re.compile(
    r"\s*[\-–—,(\[]\s*(remote|hybrid|onsite|us|usa|emea|apac|amer|"
    r"new york|nyc|san francisco|sf|seattle|london|singapore|tokyo|"
    r"req\s*#?\d+|\d{4,})\b.*$",
    re.I,
)


def normalize_title(title: str) -> str:
    t = (title or "").lower()
    t = _TAIL.sub("", t)
    t = _PUNCT.sub(" ", t)
    return _WS.sub(" ", t).strip()


def req_key(company_key: str, title: str, department: str = "") -> str:
    """Stable req-level dedupe key: sha1(company_key|norm_title|dept)[:16]."""
    base = f"{company_key}|{normalize_title(title)}|{(department or '').strip().lower()}"
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def role_bucket(title: str, department: str = "") -> str:
    """Coarse role bucket: eng | gtm | ops | other."""
    text = f"{title or ''} {department or ''}"
    if _GTM_RE.search(text) and not re.search(r"\b(software|backend|frontend|ml|robotics)\s+engineer\b", text, re.I):
        return "gtm"
    if _ENG_RE.search(text):
        return "eng"
    if _OPS_RE.search(text):
        return "ops"
    return "other"


def match_categories(
    title: str,
    company_key: str,
    categories: Mapping[str, Taxonomy],
) -> list[str]:
    """Return sorted category IDs where the posting title is counted."""
    matched: list[str] = []
    for cat_id, tax in sorted(categories.items()):
        res = tax.classify(title, company_key)
        if res["counted"]:
            matched.append(cat_id)
    return matched


def summarize_categories(
    postings: Sequence[Mapping[str, Any]],
    category_ids: Sequence[str],
) -> dict[str, int]:
    """Count distinct req_keys per configured category across all postings."""
    reqs_by_cat: dict[str, set[str]] = {cid: set() for cid in category_ids}
    for p in postings:
        rk = str(p.get("req_key") or "")
        for cid in p.get("categories") or ():
            reqs_by_cat.setdefault(str(cid), set()).add(rk)
    return {cid: len(rks) for cid, rks in sorted(reqs_by_cat.items())}

