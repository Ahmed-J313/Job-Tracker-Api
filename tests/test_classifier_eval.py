"""Labeled eval harness for the email classifier.

Unlike the rest of the test suite, this hits the real Anthropic API instead of
mocking it - it's a check on classification *accuracy* against real-ish mail,
not a check on the surrounding code logic. Skipped automatically if
ANTHROPIC_API_KEY isn't set, since it costs real money and isn't needed for
"does the code work."

Seeded with 5 anonymized examples covering the main buckets (rejection,
interview invite, platform noise, new-application confirmation, ambiguous
newsletter). Ahmed will add ~45 more pulled from his real inbox - just append
to EVAL_CASES, each one runs as its own pass/fail test case.

There are two larger sets below, both loaded from gitignored, local-only
JSON files (never committed) with the same case shape - each test is skipped
with an empty parameter set whenever its file is absent, so CI stays green
without either of them:
- test_classifier_eval_real_mail loads tests/eval_cases.json - real,
  anonymized mail Ahmed pulled from his own inbox. This is the authoritative
  eval; never repurpose this loader or path for another case set.
- test_classifier_eval_tuning loads tests/eval_cases_expanded_tuning.json -
  a larger synthetic set used to tune the classifier before it sees new real
  mail.
"""

import json
import os
from pathlib import Path

import pytest

from app.email_classifier import EmailResult, _normalize, analyze_email

requires_anthropic_key = pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"),
    reason="eval harness calls the real Anthropic API - set ANTHROPIC_API_KEY to run it",
)

REAL_MAIL_CASES_PATH = Path(__file__).parent / "eval_cases.json"
TUNING_CASES_PATH = Path(__file__).parent / "eval_cases_expanded_tuning.json"

ACTION_TO_KIND = {
    "create_application": "new_application",
    "update_status": "update",
    "skip": "skip",
    "review": "review",
}


def _load_cases(path):
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def _company_matches(a, b):
    if not a or not b:
        return False
    norm_a, norm_b = _normalize(a), _normalize(b)
    return norm_a in norm_b or norm_b in norm_a


REAL_MAIL_CASES = _load_cases(REAL_MAIL_CASES_PATH)
TUNING_CASES = _load_cases(TUNING_CASES_PATH)


class EvalApplication:
    def __init__(self, id, company, role_title, status):
        self.id = id
        self.company = company
        self.role_title = role_title
        self.status = status


EVAL_CASES = [
    {
        "name": "clear_rejection",
        "sender": "careers@lighthouseanalytics.com",
        "subject": "Your application to Lighthouse Analytics",
        "body": (
            "Thank you for taking the time to interview with us. After careful "
            "consideration, we've decided to move forward with other candidates "
            "for this role. We wish you the best in your search."
        ),
        "applications_on_file": [
            {"id": 1, "company": "Lighthouse Analytics", "role_title": "Data Analyst", "status": "interviewing"},
        ],
        "expected_kind": "update",
        "expected_application": 1,
        "expected_status": "rejected",
    },
    {
        "name": "interview_invite",
        "sender": "recruiting@bramblewoodretail.com",
        "subject": "Next steps for your application",
        "body": (
            "Hi, thanks for applying to the Supply Chain Coordinator role at "
            "Bramblewood Retail. We'd like to schedule a 30-minute technical "
            "interview with our team lead sometime next week. Let us know what "
            "times work for you."
        ),
        "applications_on_file": [
            {"id": 1, "company": "Bramblewood Retail", "role_title": "Supply Chain Coordinator", "status": "applied"},
        ],
        "expected_kind": "update",
        "expected_application": 1,
        "expected_status": "interviewing",
    },
    {
        "name": "platform_noise",
        "sender": "alerts@indeed.com",
        "subject": "5 new jobs match your search",
        "body": (
            "Here are some new job postings that match your recent searches on "
            "Indeed. Browse now to see roles hiring in your area."
        ),
        "applications_on_file": [],
        "expected_kind": "skip",
        "expected_application": None,
        "expected_status": None,
    },
    {
        "name": "new_application_confirmation",
        "sender": "no-reply@northfieldrobotics.com",
        "subject": "We've received your application to Northfield Robotics",
        "body": (
            "Thanks for applying to the Embedded Systems Engineer position at "
            "Northfield Robotics. Our team will review your application and "
            "reach out if there's a match."
        ),
        "applications_on_file": [
            {"id": 1, "company": "Some Other Company", "role_title": "Engineer", "status": "applied"},
        ],
        "expected_kind": "new_application",
        "expected_application": None,
        "expected_status": None,
    },
    {
        "name": "ambiguous_newsletter",
        "sender": "newsletter@careercompass.io",
        "subject": "5 tips to ace your next interview",
        "body": (
            "This week's newsletter covers how to prepare for behavioral "
            "interviews, salary negotiation tactics, and resume formatting "
            "tips. Read on for more career advice."
        ),
        "applications_on_file": [
            {"id": 1, "company": "Some Other Company", "role_title": "Engineer", "status": "applied"},
        ],
        "expected_kind": "review",
        "expected_application": None,
        "expected_status": None,
    },
]


def _actual_kind(result):
    if result.auto_create:
        return "new_application"
    if result.confident and result.application_id and result.status:
        return "update"
    if result.confident:
        return "skip"
    if result.suggested_company:
        return "new_application_suggestion"
    return "review"


@requires_anthropic_key
@pytest.mark.parametrize("case", EVAL_CASES, ids=[c["name"] for c in EVAL_CASES])
def test_classifier_eval(case):
    email = {
        "subject": case["subject"],
        "sender": case["sender"],
        "snippet": case["body"][:200],
        "body": case["body"],
    }
    applications = [
        EvalApplication(a["id"], a["company"], a["role_title"], a["status"]) for a in case["applications_on_file"]
    ]

    result = analyze_email(email, applications)
    actual_kind = _actual_kind(result)

    assert actual_kind == case["expected_kind"], (
        f"expected kind={case['expected_kind']!r}, got {actual_kind!r} (reason: {result.reason!r})"
    )
    if case["expected_application"] is not None:
        assert result.application_id == case["expected_application"]
    if case["expected_status"] is not None:
        assert result.status == case["expected_status"]


def _labeled_case_id(case, index):
    label = case.get("expected_company") or case["expected_action"]
    return f"{index:02d}_{case['expected_action']}_{label}"


def _assert_eval_case(case, applications, result):
    actual_kind = _actual_kind(result)
    expected_kind = ACTION_TO_KIND[case["expected_action"]]

    # A pending suggestion still requires human approval before anything
    # gets written, so it satisfies "review" even though the kind label
    # differs - but it must never satisfy "create_application", which
    # requires an actual auto-create decision, not a suggestion awaiting
    # approval. This remap only ever helps the review case; a suggestion
    # graded against create_application stays "new_application_suggestion"
    # and correctly fails below.
    if expected_kind == "review" and actual_kind == "new_application_suggestion":
        actual_kind = "review"

    assert actual_kind == expected_kind, (
        f"expected action={case['expected_action']!r}, got {actual_kind!r} (reason: {result.reason!r})"
    )

    if case["expected_action"] == "create_application":
        assert _company_matches(result.suggested_company, case["expected_company"]), (
            f"expected company={case['expected_company']!r}, got {result.suggested_company!r}"
        )

    if case["expected_action"] == "update_status":
        matched = next((a for a in applications if a.id == result.application_id), None)
        assert matched is not None and _company_matches(matched.company, case["expected_company"]), (
            f"expected company={case['expected_company']!r}, "
            f"got {matched.company if matched else None!r}"
        )
        assert result.status == case["expected_status"]


def _eval_applications(case):
    return [
        EvalApplication(i + 1, a["company"], a.get("role", ""), a["status"])
        for i, a in enumerate(case["applications_on_file"])
    ]


@requires_anthropic_key
@pytest.mark.parametrize(
    "case",
    REAL_MAIL_CASES,
    ids=[_labeled_case_id(c, i) for i, c in enumerate(REAL_MAIL_CASES)],
)
def test_classifier_eval_real_mail(case):
    email = {
        "subject": case["subject"],
        "sender": case["sender"],
        "snippet": case["body"][:200],
        "body": case["body"],
    }
    applications = _eval_applications(case)
    result = analyze_email(email, applications)
    _assert_eval_case(case, applications, result)


@requires_anthropic_key
@pytest.mark.parametrize(
    "case",
    TUNING_CASES,
    ids=[_labeled_case_id(c, i) for i, c in enumerate(TUNING_CASES)],
)
def test_classifier_eval_tuning(case):
    email = {
        "subject": case["subject"],
        "sender": case["sender"],
        "snippet": case["body"][:200],
        "body": case["body"],
    }
    applications = _eval_applications(case)
    result = analyze_email(email, applications)
    _assert_eval_case(case, applications, result)


def test_grading_suggestion_satisfies_review_but_never_create_application():
    # Regression test for the asymmetric equivalence above - pure logic,
    # no API call needed.
    suggestion_result = EmailResult(
        application_id=None,
        status=None,
        confident=False,
        reason="possible reapplication, needs a human decision",
        suggested_company="Acme",
        suggested_role="Engineer",
    )
    review_case = {"expected_action": "review", "expected_company": None, "expected_status": None}
    create_case = {"expected_action": "create_application", "expected_company": "Acme", "expected_status": "applied"}

    # A suggestion still requires approval - that satisfies "review".
    _assert_eval_case(review_case, [], suggestion_result)

    # The identical suggestion must never satisfy "create_application" -
    # that requires an actual auto-create decision.
    with pytest.raises(AssertionError):
        _assert_eval_case(create_case, [], suggestion_result)
