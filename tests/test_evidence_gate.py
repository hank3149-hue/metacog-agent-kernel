"""Fail-closed advisory assurance regression tests."""
import pytest

from metacog_agent.evidence_gate import Evidence, EvidenceKind, assess_upgrade


def decide(records=(), **flags):
    config = dict(baseline_tests_passed=True, candidate_tests_passed=True,
                  security_checks_passed=True, baseline_preserved=True,
                  independent_review_passed=True, human_approved=True)
    config.update(flags)
    return assess_upgrade(records, **config)


def test_video_only_never_authorizes_upgrade():
    result = decide([Evidence("https://youtu.be/94yDXF3Ld2M", EvidenceKind.VIDEO, "example", True)])
    assert result.status == "BLOCKED"
    assert "no verified official primary source" in result.reasons


def test_unverified_and_non_independent_sources_fail_closed():
    result = decide([Evidence("https://github.com/example/tool", EvidenceKind.OFFICIAL, "tool", False)])
    assert result.status == "BLOCKED"


def test_approval_or_security_failure_blocks_even_with_evidence():
    records = [Evidence("https://github.com/example/project", EvidenceKind.OFFICIAL, "project", True),
               Evidence("https://example.org/independent", EvidenceKind.INDEPENDENT, "review", True)]
    assert decide(records, human_approved=False).status == "BLOCKED"
    assert decide(records, security_checks_passed=False).status == "BLOCKED"
    assert decide(records, baseline_preserved=False).status == "BLOCKED"
    assert decide(records).status == "ELIGIBLE_FOR_REVIEW"


@pytest.mark.parametrize("url", [
    "http://example.com/a", "https://u:p@example.org", "https://localhost/a",
    "https://127.0.0.1", "https://192.168.1.12", "not-url", "file:///etc/passwd",
])
def test_invalid_source_urls_rejected(url):
    with pytest.raises(ValueError):
        Evidence(url, EvidenceKind.OFFICIAL, "x")


def test_malformed_flags_rejected():
    with pytest.raises(ValueError):
        decide([], human_approved="yes")


def test_malformed_records_rejected():
    with pytest.raises(ValueError):
        decide([object()])


def test_same_host_cannot_act_as_independent_corroboration():
    records = [Evidence("https://github.com/company/product", EvidenceKind.OFFICIAL, "product", True),
               Evidence("https://github.com/reviews/independent", EvidenceKind.INDEPENDENT, "review", True)]
    assert decide(records).status == "BLOCKED"
