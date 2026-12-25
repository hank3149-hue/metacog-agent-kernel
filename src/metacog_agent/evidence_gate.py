"""Advisory, read-only evidence checks for candidate agent upgrades.

No downloads, tool execution, policy mutation, installation, or authorization.
This module cannot replace independent CI or branch protection.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from ipaddress import ip_address
from typing import Iterable
from urllib.parse import urlparse


class EvidenceKind(str, Enum):
    OFFICIAL = "official"
    INDEPENDENT = "independent"
    VIDEO = "video"
    CLAIM = "claim"


@dataclass(frozen=True)
class Evidence:
    source_url: str
    kind: EvidenceKind
    claim: str
    verified: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kind, EvidenceKind):
            raise ValueError("kind must be EvidenceKind")
        if type(self.verified) is not bool:
            raise ValueError("verified must be bool")
        if not isinstance(self.claim, str) or not self.claim.strip() or len(self.claim) > 4096:
            raise ValueError("claim must be nonempty and bounded")
        if not isinstance(self.source_url, str) or len(self.source_url) > 2048:
            raise ValueError("invalid source URL")
        parsed = urlparse(self.source_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("evidence URL must be HTTPS without credentials")
        hostname = parsed.hostname.lower()
        if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
            raise ValueError("local endpoint is not a source")
        try:
            address = ip_address(hostname)
        except ValueError:
            pass  # DNS hostnames are identifiers only; no network request occurs.
        else:
            if not address.is_global:
                raise ValueError("non-public IP address is not a source")


@dataclass(frozen=True)
class AssuranceDecision:
    status: str
    reasons: tuple[str, ...]


def assess_upgrade(
    evidence: Iterable[Evidence], *,
    baseline_tests_passed: bool,
    candidate_tests_passed: bool,
    security_checks_passed: bool,
    baseline_preserved: bool,
    independent_review_passed: bool,
    human_approved: bool,
) -> AssuranceDecision:
    """Fail closed on missing evidence or gate results, without granting permission.

    The caller must independently substantiate each 'verified' claim and test
    result. This advisory decision must never be used as a security boundary.
    """
    flags = {
        "baseline_tests_passed": baseline_tests_passed,
        "candidate_tests_passed": candidate_tests_passed,
        "security_checks_passed": security_checks_passed,
        "baseline_preserved": baseline_preserved,
        "independent_review_passed": independent_review_passed,
        "human_approved": human_approved,
    }
    if any(type(v) is not bool for v in flags.values()):
        raise ValueError("all gate flags must be bool")
    records = tuple(evidence)
    if any(not isinstance(item, Evidence) for item in records):
        raise ValueError("invalid evidence record")
    reasons: list[str] = []
    official_hosts = {urlparse(x.source_url).hostname for x in records
                      if x.verified and x.kind == EvidenceKind.OFFICIAL}
    if not official_hosts:
        reasons.append("no verified official primary source")
    if not any(x.verified and x.kind == EvidenceKind.INDEPENDENT
               and urlparse(x.source_url).hostname not in official_hosts for x in records):
        reasons.append("no separate verified independent corroboration")
    reasons.extend(f"{name} is false" for name, enabled in flags.items() if not enabled)
    return AssuranceDecision("BLOCKED" if reasons else "ELIGIBLE_FOR_REVIEW", tuple(reasons))
