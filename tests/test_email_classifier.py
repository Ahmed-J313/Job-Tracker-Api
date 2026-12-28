from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

import app.email_classifier as email_classifier
from app.email_classifier import (
    REQUISITION_RE,
    EmailAnalysis,
    _is_ats_vendor_name,
    _is_stale_status_email,
    _is_unexplained_ats_status_change,
    _match_role,
    _normalize_company,
    analyze_email,
    is_incomplete_application,
    is_marketing_followup,
    is_platform_sender,
    llm_classify_and_match,
    pattern_classify_status,
    pattern_match_application,
)


@pytest.fixture(autouse=True)
def reset_cached_client():
    # llm_classify_and_match now caches the Anthropic client at module level
    # (reused across calls in production) - reset it so each test's patch
    # of anthropic.Anthropic actually takes effect instead of reusing
    # whatever a previous test cached.
    email_classifier._client = None
    yield
    email_classifier._client = None


class FakeApplication:
    def __init__(self, id, company, role_title="Engineer", status="applied", status_email_at=None):
        self.id = id
        self.company = company
        self.role_title = role_title
        self.status = status
        self.status_email_at = status_email_at


# ---------- pattern_classify_status ----------


def test_pattern_classify_status_single_match():
    status, confident = pattern_classify_status(
        "We regret to inform you that unfortunately we will not be moving forward."
    )
    assert status == "rejected"
    assert confident is True


def test_pattern_classify_status_no_match():
    status, confident = pattern_classify_status("Just checking in, nothing special here.")
    assert status is None
    assert confident is False


def test_pattern_classify_status_conflicting_signals():
    text = "Unfortunately we'd like to schedule an interview with you."
    status, confident = pattern_classify_status(text)
    assert confident is False


# ---------- pattern_match_application ----------


def test_pattern_match_application_single():
    apps = [FakeApplication(1, "Acme Corp"), FakeApplication(2, "Globex")]
    app, confident = pattern_match_application("Update on your Acme Corp application", apps)
    assert confident is True
    assert app.id == 1


def test_pattern_match_application_none():
    apps = [FakeApplication(1, "Acme Corp")]
    app, confident = pattern_match_application("Your weekly newsletter digest", apps)
    assert app is None
    assert confident is False


def test_pattern_match_application_multiple():
    apps = [FakeApplication(1, "Acme"), FakeApplication(2, "Globex")]
    app, confident = pattern_match_application("Update from Acme regarding your Globex interview", apps)
    assert app is None
    assert confident is False


def test_pattern_match_application_same_company_role_narrows_match():
    apps = [
        FakeApplication(1, "Citizens", role_title="Citizens Teller - Part Time-50199"),
        FakeApplication(2, "Citizens", role_title="Citizens Teller - Part Time-50038"),
    ]
    app, confident = pattern_match_application("Next steps for Citizens Teller - Part Time-50038", apps)
    assert confident is True
    assert app.id == 2


def test_pattern_match_application_same_company_no_role_text_stays_ambiguous():
    apps = [
        FakeApplication(1, "Citizens", role_title="Citizens Teller - Part Time-50199"),
        FakeApplication(2, "Citizens", role_title="Citizens Teller - Part Time-50038"),
    ]
    app, confident = pattern_match_application("Your Citizens interview link is ready", apps)
    assert app is None
    assert confident is False


# ---------- requisition extraction false positives ----------


def test_requisition_re_ignores_phone_numbers():
    # "555-1234" shouldn't be read as a requisition id - the hyphen is
    # preceded by a digit, not a letter.
    assert REQUISITION_RE.findall("Call us at 555-1234 for questions.") == []


def test_requisition_re_ignores_dates():
    assert REQUISITION_RE.findall("Interview scheduled for 07-12-2027.") == []


def test_requisition_re_ignores_footer_addresses():
    assert REQUISITION_RE.findall("2884 Sand Hill Road, Suite 200, Menlo Park, CA 94025") == []


def test_requisition_re_still_matches_role_title_requisitions():
    assert REQUISITION_RE.findall("Part-Time Universal Banker-26100679") == ["26100679"]


def test_match_role_footer_phone_number_does_not_force_no_match():
    # A footer phone number shouldn't be mistaken for a requisition id that
    # rules out the one real candidate.
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111")]
    text = "Thanks for applying to Acme. Questions? Call us at 555-1234."
    app, outcome = _match_role(text, apps)
    assert outcome == "matched"
    assert app.id == 1


def test_match_role_single_active_candidate_unstated_role_still_matches():
    # Preserves the original rule c behavior for an ACTIVE application.
    apps = [FakeApplication(1, "Citi", role_title="Universal Banker", status="applied")]
    app, outcome = _match_role("Thank you for your interest!", apps)
    assert outcome == "matched"
    assert app.id == 1


def test_match_role_single_terminal_candidate_unstated_role_does_not_match():
    # A different, unstated role could just as easily be a new role at the
    # same company - don't assume it's a reapplication to the closed one.
    apps = [FakeApplication(1, "Metro Transit Authority", role_title="Bus Operator", status="rejected")]
    app, outcome = _match_role("Your application for Transit Supervisor has been successfully submitted.", apps)
    assert outcome == "no_match"
    assert app is None


# ---------- is_incomplete_application ----------


def test_is_incomplete_application_saved_draft():
    text = (
        "We saved a draft of your job application for the job Junior Helpdesk Support. "
        "We invite you to complete and submit your job application."
    )
    assert is_incomplete_application(text) is True


def test_is_incomplete_application_not_confused_with_assessment():
    # "complete" overlaps with draft language, but an assessment/interview
    # step is real pipeline progress, never incomplete-application noise.
    text = "Complete your assessment to move forward - this is a HireVue virtual job tryout, the next step in our process."
    assert is_incomplete_application(text) is False


def test_is_incomplete_application_confirmation_overrides_generic_reminder():
    text = "Your application has been received. Reminder to submit your application if anything else is needed."
    assert is_incomplete_application(text) is False


def test_is_incomplete_application_explicit_draft_wins_over_confirmation_wording():
    text = "Your application has been received, but it is still incomplete application - not yet submitted."
    assert is_incomplete_application(text) is True


# ---------- is_marketing_followup ----------


def test_is_marketing_followup_robert_half_style():
    text = (
        "Alex, find your next opportunity with us. Thanks again for applying to the Help Desk/Desktop "
        "Support Analyst position. Check out our website for even more jobs. Search jobs now."
    )
    assert is_marketing_followup(text) is True


def test_is_marketing_followup_not_confused_with_real_confirmation():
    text = "Thank you for applying to Revivn. Your application has been received and we will review it right away."
    assert is_marketing_followup(text) is False


def test_is_marketing_followup_not_confused_with_rejection():
    text = "Unfortunately, after careful consideration, we will not be moving forward. Find your next opportunity with us."
    assert is_marketing_followup(text) is False


# ---------- ats vendor / company normalization ----------


def test_is_ats_vendor_name_oracle():
    assert _is_ats_vendor_name("Oracle") is True


def test_is_ats_vendor_name_with_legal_suffix():
    assert _is_ats_vendor_name("Oracle Corporation") is True


def test_is_ats_vendor_name_modern_hire_variants():
    assert _is_ats_vendor_name("Modern Hire") is True
    assert _is_ats_vendor_name("ModernHire") is True


def test_is_ats_vendor_name_real_employer_not_flagged():
    assert _is_ats_vendor_name("Cantor Fitzgerald/BGC") is False
    assert _is_ats_vendor_name("Goldman Sachs") is False


def test_normalize_company_strips_legal_suffix():
    assert _normalize_company("Robert Half Inc") == _normalize_company("Robert Half")


def test_normalize_company_citi_citibank_variant():
    assert _normalize_company("Citi") == _normalize_company("Citibank")


def test_normalize_company_citizens_bank_variant():
    assert _normalize_company("Citizens") == _normalize_company("Citizens Bank")


def test_normalize_company_citi_and_citizens_do_not_collide():
    # The known-variant handling must not fall back to loose substring
    # matching - "Citi" is literally a substring of "Citizens" but they are
    # different companies.
    assert _normalize_company("Citi") != _normalize_company("Citizens")


# ---------- is_platform_sender ----------


def test_is_platform_sender_bare_address():
    assert is_platform_sender("no-reply@dice.com") is True


def test_is_platform_sender_name_and_address():
    assert is_platform_sender("Dice <no-reply@dice.com>") is True


def test_is_platform_sender_subdomain():
    assert is_platform_sender("alerts@connect.dice.com") is True


def test_is_platform_sender_ats_domain_not_platform():
    assert is_platform_sender("Acme Corp <no-reply@greenhouse.io>") is False


def test_is_platform_sender_direct_employer():
    assert is_platform_sender("hr@acme.com") is False


def test_is_platform_sender_missing_address():
    assert is_platform_sender("not an email address") is False


# ---------- analyze_email ----------


def test_analyze_email_platform_sender_skips_without_llm_call():
    email = {
        "subject": "Verify your Dice account",
        "sender": "Dice <no-reply@dice.com>",
        "snippet": "Please verify your candidate email.",
        "body": "Please verify your candidate email.",
    }
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, [])
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id is None
    assert result.status is None


def test_analyze_email_draft_nudge_skips_without_llm_call():
    # Real text from the goldman/oracle draft-nudge eval case - caught by
    # the deterministic pattern check, never reaches the LLM at all.
    email = {
        "subject": "Continue to apply for the job Junior Helpdesk Support",
        "sender": "hdow.fa.sender@workflow.email.us-ashburn-1.ocs.oraclecloud.com",
        "snippet": "We saved a draft of your job application.",
        "body": (
            "We saved a draft of your job application for the job Junior Helpdesk Support. "
            "We invite you to complete and submit your job application."
        ),
    }
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, [])
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id is None
    assert result.auto_create is False
    assert result.suggested_company is None


def test_analyze_email_assessment_step_is_not_mistaken_for_draft_nudge():
    # Same "complete"/"next step" vocabulary as a draft nudge, but this is
    # real pipeline progress (HireVue assessment) - must not be skipped.
    email = {
        "subject": "Complete the next step in the hiring process",
        "sender": "noreply@mail.modernhire.com",
        "snippet": "Complete your assessment - HireVue virtual job tryout, the next step.",
        "body": "Complete your assessment - this HireVue virtual job tryout is the next step in our process.",
    }
    apps = [FakeApplication(1, "Citizens", role_title="Teller", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="assessment step, real pipeline progress",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_marketing_followup_skips_without_llm_call():
    # Real text from the robert-half job-alert eval case.
    email = {
        "subject": "Alex, find your next opportunity with us",
        "sender": "no.reply@email.roberthalf.com",
        "snippet": "Thanks again for applying to the Help Desk/Desktop Support Analyst position.",
        "body": (
            "Alex, find your next opportunity with us. Thanks again for applying to the Help "
            "Desk/Desktop Support Analyst position. Check out our website for even more jobs. Search jobs now."
        ),
    }
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, [])
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.auto_create is False
    assert result.suggested_company is None


def test_analyze_email_ats_vendor_suggestion_goes_to_review_not_create():
    email = {
        "subject": "Continue to apply for the job Software Engineer",
        "sender": "GSRecruiting@oracle.com",
        "snippet": "application update",
        "body": "Your application has been submitted successfully.",
    }
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Oracle",
        suggested_role="Software Engineer",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="model mistakenly extracted the ATS vendor as the employer",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, [])
    assert result.confident is False
    assert result.auto_create is False
    assert result.suggested_company is None


def test_analyze_email_dedupe_before_auto_create_updates_instead_of_duplicating():
    # If the dedupe step resolves to an existing application for the same
    # company + role, that must win over auto-create every time - never a
    # duplicate application for a company already on file.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Backend Engineer-1111 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Backend Engineer-1111",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for Acme req 1111",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.auto_create is False
    assert result.application_id == 1
    assert result.confident is True


def test_analyze_email_interview_invite_from_untracked_employer_suggests_creation():
    email = {
        "subject": "Elevate New York - Info Session Confirmation",
        "sender": "events@elevateny.org",
        "snippet": "You're registered for our upcoming info session.",
        "body": "You're registered for our upcoming info session.",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=True,
        suggested_company="Elevate New York",
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="employer-hosted info session the person registered for, not on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.suggested_company == "Elevate New York"
    assert result.suggested_role == "Unknown"


def test_analyze_email_confident_pattern_match_skips_llm():
    email = {
        "subject": "Acme Corp - Interview",
        "sender": "hr@acme.com",
        "snippet": "We'd like to schedule an interview with you.",
        "body": "We'd like to schedule an interview with you.",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, apps)
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_role_narrowing_searches_body_not_just_subject_and_snippet():
    # The requisition only appears in the body - subject/snippet alone
    # wouldn't narrow between the two same-company roles.
    email = {
        "subject": "Citizens next steps",
        "sender": "noreply@mail.modernhire.com",
        "snippet": "We'd like to schedule an interview with you.",
        "body": "This is regarding your application for Citizens Teller - Part Time-50038.",
    }
    apps = [
        FakeApplication(1, "Citizens", role_title="Citizens Teller - Part Time-50199", status="applied"),
        FakeApplication(2, "Citizens", role_title="Citizens Teller - Part Time-50038", status="applied"),
    ]
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, apps)
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id == 2
    assert result.status == "interviewing"


def test_analyze_email_escalates_to_llm_when_ambiguous():
    email = {"subject": "Following up", "sender": "someone@example.com", "snippet": "just checking in", "body": "just checking in"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="mentions interview",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_confident_match_no_status_change_is_skipped_not_reviewed():
    email = {"subject": "Re: your application", "sender": "hr@acme.com", "snippet": "We received your application.", "body": "We received your application."}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirms receipt, no status signal",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status is None


def test_analyze_email_unmatched_high_confidence_noise_skips_silently():
    # Explicit, high-confidence noise signal - matches what Haiku actually
    # returns for marketing mail like a careers newsletter.
    email = {"subject": "re: update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="generic career newsletter, not tied to a specific application",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id is None
    assert result.status is None


def test_analyze_email_unmatched_uncertain_not_noise_goes_to_review():
    # Low match confidence and no new-app suggestion isn't automatically
    # noise - the model has to actually say so, with high confidence, or
    # this is genuine uncertainty about a real email and needs a human look.
    email = {"subject": "re: update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="not sure what this is about",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_unmatched_status_signal_never_silently_skipped():
    # Even if the model also flags this as high-confidence noise, a real
    # status signal (rejection, interview, etc.) must never be silently
    # dropped just because the application match itself is unclear.
    email = {"subject": "Status update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="rejected",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="looks like noise but actually signals a rejection",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_contradictory_unrelated_but_status_bearing_goes_to_review():
    # is_job_related=False + low match confidence normally skips silently,
    # but a contradictory analysis that also claims a high-confidence status
    # must never be silently dropped - even noise fields agreeing can't
    # override a real status signal.
    email = {"subject": "re: update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=False,
        application_id=None,
        application_match_confidence="low",
        status="rejected",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="contradictory analysis - claims unrelated but signals rejection",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_llm_confidently_unrelated_skips_silently():
    email = {"subject": "Your Amazon order", "sender": "no-reply@amazon.com", "snippet": "shipped", "body": "shipped"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=False,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="unrelated receipt",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id is None
    assert result.status is None


# ---------- dedupe audit: same company is not enough ----------


def test_analyze_email_dedupe_same_requisition_updates_existing():
    # Rule a: same company + same requisition -> update, never duplicate.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Backend Engineer-1111 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Backend Engineer-1111",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for Acme req 1111",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.application_id == 1
    assert result.confident is True
    assert result.suggested_company is None


def test_analyze_email_dedupe_different_requisition_auto_creates_separate_application():
    # Rule b: same company + clearly different requisition, with an
    # explicit submitted confirmation -> auto-create a separate
    # application, not an update to the existing role.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Frontend Engineer-2222 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Frontend Engineer-2222",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for a different Acme role, req 2222",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.application_id is None
    assert result.suggested_company == "Acme"
    assert result.suggested_role == "Frontend Engineer-2222"


def test_analyze_email_dedupe_unknown_role_single_existing_updates_it():
    # Rule c: same company + unknown role + exactly one existing -> update
    # that one.
    email = {
        "subject": "Thank you for your interest!",
        "sender": "citi@myworkday.com",
        "snippet": "applied",
        "body": "applied",
    }
    apps = [FakeApplication(1, "Citi", role_title="Universal Banker", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="rejected",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Citi",
        suggested_role="Universal Banker",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="rejection for Citi, but matched as a new application by mistake",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.application_id == 1
    assert result.status == "rejected"
    assert result.confident is True
    assert result.suggested_company is None


def test_analyze_email_dedupe_unknown_role_multiple_existing_goes_to_review():
    # Rule d: same company + unknown role + multiple existing -> review
    # with candidates, never pick the first.
    email = {
        "subject": "Thank you for your interest!",
        "sender": "citi@myworkday.com",
        "snippet": "applied",
        "body": "applied",
    }
    apps = [
        FakeApplication(1, "Citi", role_title="Universal Banker", status="applied"),
        FakeApplication(2, "Citi", role_title="Teller", status="applied"),
    ]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Citi",
        suggested_role="Unknown",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for Citi, role unclear",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.suggested_company is None


def test_analyze_email_dedupe_terminal_existing_different_role_auto_creates_separate_application():
    # Rule e: existing is offer/rejected + confirmation for a different
    # role -> a separate application gets auto-created, not a touch to
    # the closed-out one.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Frontend Engineer-2222 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="rejected")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Frontend Engineer-2222",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for a new Acme role, req 2222",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.application_id is None
    assert result.suggested_company == "Acme"
    assert result.suggested_role == "Frontend Engineer-2222"


def test_analyze_email_dedupe_terminal_existing_different_named_role_without_requisition_auto_creates():
    # Same as rule e, but with no requisition number at all on either side -
    # the only signal that it's a different role is the role name itself,
    # which must not fall back to "only one candidate, assume reapplication."
    email = {
        "subject": "We received your application for Transit Supervisor",
        "sender": "notifications@ashbyhq.com",
        "snippet": "applied",
        "body": "Your application for Transit Supervisor at Metro Transit Authority has been successfully submitted.",
    }
    apps = [FakeApplication(1, "Metro Transit Authority", role_title="Bus Operator", status="rejected")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Metro Transit Authority",
        suggested_role="Transit Supervisor",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirmation for a different role at an employer already on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.application_id is None
    assert result.suggested_company == "Metro Transit Authority"
    assert result.suggested_role == "Transit Supervisor"


def test_analyze_email_dedupe_same_role_reapplication_after_terminal_suggests_new():
    # Rule f: same role, reapplying after a terminal status -> treated as
    # its own thing, never silently reopened.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Backend Engineer-1111 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="rejected")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Backend Engineer-1111",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="fresh confirmation for the same req, already rejected on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.suggested_company == "Acme"


def test_analyze_email_matched_application_reapplication_after_terminal_goes_to_review():
    # Rule f, via the normal (non-dedupe) match path: pattern-matched
    # straight to a terminal application, LLM signals a fresh "applied" -
    # must never silently flip a rejected/offer record back to applied.
    email = {
        "subject": "Acme Corp application received",
        "sender": "hr@acme.com",
        "snippet": "Thanks for applying again",
        "body": "Thanks for applying again to Acme Corp.",
    }
    apps = [FakeApplication(1, "Acme Corp", status="rejected")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="applied",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirms the application was received",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.suggested_company == "Acme Corp"


def test_analyze_email_unmappable_update_goes_to_review_not_silent_skip():
    # A withdrawal, cancellation, or indefinite delay doesn't fit the
    # status model, but it's not "nothing happened" either - the person
    # should see it, not have it silently treated as a routine no-op.
    email = {
        "subject": "Your application has been withdrawn",
        "sender": "careers@icims.com",
        "snippet": "withdrawn",
        "body": "As requested, your application has been withdrawn. You will not be considered further for this opening.",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=True,
        unmappable_update_confidence="high",
        reason="application withdrawn at the candidate's request - no status enum fits",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None


def test_analyze_email_routine_no_news_is_still_a_silent_skip():
    # A genuinely routine "nothing new to report" touch must not be
    # escalated just because is_unmappable_update exists as a field.
    email = {
        "subject": "Update on your application",
        "sender": "careers@icims.com",
        "snippet": "still reviewing",
        "body": "Thank you for your patience while we review candidates. We do not have a decision yet.",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="routine still-reviewing update, nothing new",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status is None


def test_analyze_email_matched_application_contradictory_noise_goes_to_review():
    # Guards the thread-narrowing scenario: narrowing to a single
    # thread-linked candidate can make the match confident even when the
    # email is actually noise - a contradictory high-confidence noise +
    # status combo must go to review, never a blind status write.
    email = {
        "subject": "Acme Corp newsletter",
        "sender": "hr@acme.com",
        "snippet": "some update",
        "body": "some update",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="rejected",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="contradictory - flagged as noise but also signals rejection",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None


def test_analyze_email_dedupe_matched_contradictory_noise_goes_to_review():
    # Same guard, via the dedupe/suggest_new_application path.
    email = {
        "subject": "Thank you for applying!",
        "sender": "acme@workday.com",
        "snippet": "applied",
        "body": "Your application for Backend Engineer-1111 has been received.",
    }
    apps = [FakeApplication(1, "Acme", role_title="Backend Engineer-1111", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="rejected",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Backend Engineer-1111",
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="contradictory - flagged as noise but also signals rejection",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.suggested_company is None


def test_analyze_email_new_application_confirmation_auto_creates():
    # Explicit, confident submitted/received confirmation for an employer
    # not on file at all - this is exactly what Phase 3 auto-creates.
    email = {"subject": "Thanks for applying to Stripe!", "sender": "no-reply@stripe.com", "snippet": "received", "body": "received"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Stripe",
        suggested_role="Software Engineer, New Grad",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirms a new application to Stripe, not on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.application_id is None
    assert result.status == "applied"
    assert result.suggested_company == "Stripe"
    assert result.suggested_role == "Software Engineer, New Grad"


def test_analyze_email_zero_existing_unknown_role_confirmation_auto_creates_unknown():
    # An explicit confirmation from a known employer auto-creates even
    # without a named role, as long as there are zero existing same-company
    # applications to disambiguate against - "Unknown" is a fine
    # placeholder here, filled in later if a follow-up names the role.
    email = {"subject": "We received your application", "sender": "no-reply@noom.com", "snippet": "received", "body": "received"}
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Noom",
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="confirms a new application to Noom, role not stated",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.auto_create is True
    assert result.confident is True
    assert result.suggested_company == "Noom"
    assert result.suggested_role == "Unknown"


def test_analyze_email_multiple_roles_mentioned_stays_suggestion_not_auto_create():
    # One email covering two roles for the same employer must not
    # auto-create (it would only capture one of them, or guess wrong) -
    # this is the FreshBox-style case, not an unknown-role case.
    email = {
        "subject": "Your applications with FreshBox Grocery",
        "sender": "recruiting@oracle.com",
        "snippet": "applied",
        "body": "Thanks for applying for Customer Service Representative and Shift Lead.",
    }
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="applied",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="FreshBox Grocery",
        suggested_role=None,
        mentions_multiple_roles=True,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="covers two roles for FreshBox Grocery, unclear which applies",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.auto_create is False
    assert result.confident is False
    assert result.suggested_company == "FreshBox Grocery"


def test_analyze_email_fills_in_unknown_role_on_existing_application():
    # The earlier confirmation created this application with role
    # "Unknown" - a later, confident role mention should fill it in.
    email = {
        "subject": "Your Noom interview",
        "sender": "no-reply@noom.com",
        "snippet": "interview",
        "body": "We'd like to schedule an interview for the Backend Engineer role at Noom.",
    }
    apps = [FakeApplication(1, "Noom", role_title="Unknown", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Noom",
        suggested_role="Backend Engineer",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview invite naming the role for the first time",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"
    assert result.suggested_role == "Backend Engineer"


def test_analyze_email_does_not_overwrite_a_role_that_is_already_known():
    # Only backfills when the stored role is literally "Unknown" - never
    # overwrites a role that's already on record.
    email = {
        "subject": "Your Noom interview",
        "sender": "no-reply@noom.com",
        "snippet": "interview",
        "body": "We'd like to schedule an interview for the Backend Engineer role at Noom.",
    }
    apps = [FakeApplication(1, "Noom", role_title="Frontend Engineer", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Noom",
        suggested_role="Backend Engineer",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview invite naming a role that conflicts with what's on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.suggested_role is None


def test_analyze_email_confident_interview_for_unknown_employer_auto_creates():
    # Phase 5B: an explicit employer + named role + confident status is
    # unambiguous enough to track on its own - this no longer needs a human
    # to confirm what the email already states plainly.
    email = {"subject": "Interview invite", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Engineer",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview invite from an employer not on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.status == "interviewing"
    assert result.suggested_company == "Acme"
    assert result.suggested_role == "Engineer"


def test_analyze_email_interview_for_unknown_employer_without_named_role_stays_suggestion():
    # Same scenario, but the role was never stated - ambiguous enough (what
    # would this application even be called?) that it still needs a human.
    email = {"subject": "Interview invite", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview invite from an employer not on file, role not stated",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.auto_create is False
    assert result.suggested_company == "Acme"
    assert result.reason_code == "unknown_application"


def test_analyze_email_confident_rejection_for_unknown_employer_auto_creates():
    email = {"subject": "Application update", "sender": "hr@initrode.com", "snippet": "unfortunately", "body": "unfortunately"}
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="rejected",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Initrode",
        suggested_role="Data Analyst",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="rejection for a role not on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.auto_create is True
    assert result.status == "rejected"


def test_analyze_email_confident_multiple_roles_unknown_employer_stays_suggestion():
    # Role is named, but the email names more than one - auto-creating
    # would only capture one of them (or the wrong one).
    email = {"subject": "Update", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = []
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=True,
        suggested_company="Acme",
        suggested_role="Engineer",
        mentions_multiple_roles=True,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview invite naming two roles",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.auto_create is False


# ---------- deterministic interview-reschedule guard ----------


def test_analyze_email_interview_reschedule_with_new_times_moves_to_interviewing():
    email = {
        "subject": "Rescheduling your Skyline Hotels interview",
        "sender": "recruiting@myworkday.com",
        "snippet": "We need to move your interview.",
        "body": (
            "We need to move your Front Desk Agent interview originally planned for Monday. "
            "Would Wednesday at 1:00 PM or Thursday at 3:30 PM work instead?"
        ),
    }
    apps = [FakeApplication(1, "Skyline Hotels", role_title="Front Desk Agent", status="applied")]
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, apps)
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_interview_reschedule_while_already_interviewing_stays_interviewing():
    email = {
        "subject": "Interview rescheduled",
        "sender": "recruiting@myworkday.com",
        "snippet": "Your interview has been rescheduled.",
        "body": "We need to reschedule your upcoming Skyline Hotels Front Desk Agent interview. Our team will follow up shortly.",
    }
    apps = [FakeApplication(1, "Skyline Hotels", role_title="Front Desk Agent", status="interviewing")]
    with patch("app.email_classifier.llm_classify_and_match") as mock_llm:
        result = analyze_email(email, apps)
    mock_llm.assert_not_called()
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_interview_cancellation_without_reschedule_stays_review():
    # Cancelled with nothing else offered doesn't match the reschedule
    # phrases at all, so this falls through to the existing (unchanged)
    # is_unmappable_update path rather than being auto-moved forward.
    email = {
        "subject": "Your Skyline Hotels interview has been cancelled",
        "sender": "recruiting@myworkday.com",
        "snippet": "Your interview has been cancelled.",
        "body": (
            "Your Front Desk Agent interview has been cancelled. We are no longer moving "
            "forward with interviews for this opening at this time."
        ),
    }
    apps = [FakeApplication(1, "Skyline Hotels", role_title="Front Desk Agent", status="interviewing")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=True,
        unmappable_update_confidence="high",
        reason="interview cancelled with no reschedule offered",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None


def test_analyze_email_interview_cancellation_with_conditional_reschedule_hedge_stays_review():
    # A vague "we'll follow up if the team decides to reschedule" tacked
    # onto a cancellation is a hedge, not a reschedule notice - the word
    # "reschedule" sits far from "interview" here, unlike a real notice
    # that names the interview right next to the reschedule word.
    email = {
        "subject": "Interview cancellation",
        "sender": "recruiting@applytojob.com",
        "snippet": "We need to cancel your interview.",
        "body": (
            "We need to cancel your interview for Mechanical Engineer at Quantum Robotics "
            "scheduled for tomorrow. We will follow up if the team decides to reschedule. "
            "We apologize for the inconvenience."
        ),
    }
    apps = [FakeApplication(1, "Quantum Robotics", role_title="Mechanical Engineer", status="interviewing")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=True,
        unmappable_update_confidence="high",
        reason="interview canceled with no decision or confirmed new time",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.status != "interviewing"


def test_analyze_email_hiring_event_marketing_does_not_trigger_reschedule_guard():
    # Mentions "interview" and reschedule-ish wording, but the employer
    # name doesn't match anything on file, so the deterministic guard
    # never engages - this is gated by the match, not just phrase absence.
    email = {
        "subject": "Upcoming Hiring Event - Interviews on the Spot!",
        "sender": "events@talentexpo.example.com",
        "snippet": "Join our open hiring event this Saturday.",
        "body": (
            "Join our open hiring event this Saturday. Walk-in interviews available for "
            "multiple roles across our retail locations. Register now to reschedule your "
            "spot if needed."
        ),
    }
    apps = [FakeApplication(1, "Skyline Hotels", role_title="Front Desk Agent", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=False,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="generic broadly-advertised hiring event, not tied to this application",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id is None
    assert result.status is None


def test_analyze_email_interview_reschedule_for_unknown_application_stays_suggestion():
    email = {
        "subject": "Rescheduling your interview",
        "sender": "recruiting@newcohr.example.com",
        "snippet": "We need to move your interview.",
        "body": "We need to move your Data Analyst interview at NovaCloud. Would Thursday at 2:00 PM work instead?",
    }
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=True,
        suggested_company="NovaCloud",
        suggested_role="Data Analyst",
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="interview reschedule for an employer not on file",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None
    assert result.auto_create is False
    assert result.suggested_company == "NovaCloud"


def test_analyze_email_interview_reschedule_for_terminal_application_does_not_reopen():
    # Role is named, so pattern_match_application resolves the terminal
    # record confidently - the guard's own status check (not the matcher)
    # is what stops this from being moved backward into "interviewing".
    email = {
        "subject": "Rescheduling your Skyline Hotels interview",
        "sender": "recruiting@myworkday.com",
        "snippet": "We need to move your interview.",
        "body": (
            "We need to move your Front Desk Agent interview originally planned for Monday. "
            "Would Wednesday at 1:00 PM work instead?"
        ),
    }
    apps = [FakeApplication(1, "Skyline Hotels", role_title="Front Desk Agent", status="rejected")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=True,
        unmappable_update_confidence="high",
        reason="interview reschedule mail for an application already closed out",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.status != "interviewing"
    assert result.application_id is None


def test_analyze_email_no_llm_configured_goes_to_review():
    email = {"subject": "re: update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    with patch("app.email_classifier.llm_classify_and_match", return_value=None):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_medium_match_confidence_goes_to_review_not_auto_update():
    email = {"subject": "Update from Acme", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="medium",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="probably Acme Corp but not fully sure",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None


def test_analyze_email_medium_status_confidence_goes_to_review_not_auto_update():
    email = {"subject": "Update from Acme", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="interviewing",
        status_confidence="medium",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="sounds like an interview but wording is vague",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_high_confidence_both_auto_updates():
    email = {"subject": "Update from Acme", "sender": "hr@acme.com", "snippet": "interview", "body": "interview"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="clear match and clear signal",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


def test_analyze_email_rejects_hallucinated_application_id():
    email = {"subject": "re: update", "sender": "x@y.com", "snippet": "hmm", "body": "hmm"}
    apps = [FakeApplication(1, "Acme Corp", status="applied")]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=999,  # not in the applications list
        application_match_confidence="high",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="hallucinated",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False


def test_analyze_email_llm_high_confidence_pick_rejected_when_same_company_ambiguous():
    # Two Citizens roles on file, neither requisition named in the email -
    # the LLM claiming "high" confidence in one specific pick must not be
    # trusted blindly; this must land in review, matching "unknown role
    # with multiple same-company applications goes to review."
    email = {
        "subject": "Reminder: Complete the next step in the Citizens hiring process",
        "sender": "noreply@mail.modernhire.com",
        "snippet": "complete your next step",
        "body": "We've not received your next step for our Citizens Teller - Part Time role.",
    }
    apps = [
        FakeApplication(1, "Citizens", role_title="Citizens Teller - Part Time-50199", status="applied"),
        FakeApplication(2, "Citizens", role_title="Citizens Teller - Part Time-50038", status="applied"),
    ]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="interviewing",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="claims high confidence in application 1 despite no distinguishing signal in the text",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is False
    assert result.application_id is None


# ---------- stale status email guard ----------


def test_is_stale_status_email_older_than_recorded_is_stale():
    app = FakeApplication(1, "Citizens", status="rejected", status_email_at=datetime(2026, 1, 10))
    assert _is_stale_status_email(app, "applied", datetime(2026, 1, 1)) is True


def test_is_stale_status_email_newer_than_recorded_is_not_stale():
    app = FakeApplication(1, "Citizens", status="rejected", status_email_at=datetime(2026, 1, 10))
    assert _is_stale_status_email(app, "applied", datetime(2026, 1, 15)) is False


def test_is_stale_status_email_no_recorded_status_email_at_is_not_stale():
    app = FakeApplication(1, "Citizens", status="rejected", status_email_at=None)
    assert _is_stale_status_email(app, "applied", datetime(2026, 1, 1)) is False


def test_is_stale_status_email_unknown_email_at_is_not_stale():
    app = FakeApplication(1, "Citizens", status="rejected", status_email_at=datetime(2026, 1, 10))
    assert _is_stale_status_email(app, "applied", None) is False


def test_analyze_email_stale_status_update_ignored_no_reapplication_no_reopen():
    # The exact scenario from the field report: an old "applied"
    # confirmation for Citizens, matched by role, arrives after a rejection
    # that was already recorded - must not suggest a reapplication or
    # reopen the terminal status. "Thank you for applying" has no pattern-
    # layer status keyword, so this is realistically LLM-resolved.
    email = {
        "subject": "Thank you for applying to Citizens",
        "sender": "careers@icims.com",
        "snippet": "thank you for applying",
        "body": "Thank you for applying to Citizens for the Universal Banker role.",
        "email_at": datetime(2026, 1, 1),
    }
    apps = [
        FakeApplication(
            1, "Citizens", role_title="Universal Banker", status="rejected",
            status_email_at=datetime(2026, 1, 10),
        )
    ]
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=1,
        application_match_confidence="high",
        status="applied",
        status_confidence="high",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="application-received confirmation for Citizens Universal Banker",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id is None
    assert result.status is None
    assert result.suggested_company is None
    assert result.reason_code is None


def test_analyze_email_non_stale_status_update_still_applies():
    # Sanity check for the guard above - a genuinely newer status update for
    # the same application must still go through normally.
    email = {
        "subject": "Your Citizens interview",
        "sender": "careers@icims.com",
        "snippet": "schedule an interview",
        "body": "We'd like to schedule an interview for the Universal Banker role.",
        "email_at": datetime(2026, 1, 20),
    }
    apps = [
        FakeApplication(
            1, "Citizens", role_title="Universal Banker", status="applied",
            status_email_at=datetime(2026, 1, 1),
        )
    ]
    result = analyze_email(email, apps)
    assert result.confident is True
    assert result.application_id == 1
    assert result.status == "interviewing"


# ---------- ATS status-changed-with-no-detail guard ----------


def test_is_unexplained_ats_status_change_true_for_ats_sender_and_phrase():
    assert _is_unexplained_ats_status_change("no-reply@applytojob.com", "Your application status has changed.") is True


def test_is_unexplained_ats_status_change_false_for_non_ats_sender():
    assert _is_unexplained_ats_status_change("no-reply@marketing.example.com", "Your application status has changed.") is False


def test_is_unexplained_ats_status_change_false_without_phrase():
    assert _is_unexplained_ats_status_change("no-reply@applytojob.com", "Thanks for applying!") is False


def test_analyze_email_ats_status_changed_no_employer_goes_to_review_not_silent_skip():
    # The holdout miss: an ATS sends a bare "your status has changed" nudge
    # with no employer/role/outcome named - must reach a human, never be
    # silently treated as a noisy job-board notification.
    email = {
        "subject": "Application status update",
        "sender": "notifications@applytojob.com",
        "snippet": "Your application status has changed.",
        "body": "Your application status has changed. Log in to view your updated status.",
    }
    fake_analysis = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="automated status-change notification from a job platform with no specific employer or role identified",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, [])
    assert result.confident is False
    assert result.reason_code == "unknown_employer"


def test_analyze_email_marketing_from_ats_domain_still_skips():
    # Same ATS sender, but no "status changed" wording and the model calls
    # it noise on its own merits (e.g. a newsletter) - must still skip.
    email = {
        "subject": "New roles this week",
        "sender": "newsletter@applytojob.com",
        "snippet": "Check out these jobs",
        "body": "Check out these jobs you might like. Browse more jobs on our site.",
    }
    fake_analysis = EmailAnalysis(
        is_job_related=False,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=True,
        noise_confidence="high",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="job-alert newsletter, not a real touchpoint",
    )
    with patch("app.email_classifier.llm_classify_and_match", return_value=fake_analysis):
        result = analyze_email(email, [])
    assert result.confident is True
    assert result.application_id is None


# ---------- llm_classify_and_match ----------


def test_llm_classify_and_match_without_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result = llm_classify_and_match("subj", "sender", "snippet", [])
    assert result is None


def test_llm_classify_and_match_calls_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake_parsed = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="x",
    )
    mock_response = MagicMock(parsed_output=fake_parsed)
    with patch("anthropic.Anthropic") as MockClient:
        MockClient.return_value.messages.parse.return_value = mock_response
        result = llm_classify_and_match("subj", "sender", "snippet", [])
    assert result == fake_parsed


def test_llm_classify_and_match_pins_temperature_to_zero(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake_parsed = EmailAnalysis(
        is_job_related=True,
        application_id=None,
        application_match_confidence="low",
        status=None,
        status_confidence="low",
        suggest_new_application=False,
        suggested_company=None,
        suggested_role=None,
        mentions_multiple_roles=False,
        is_noise=False,
        noise_confidence="low",
        is_incomplete_application=False,
        incomplete_application_confidence="low",
        is_unmappable_update=False,
        unmappable_update_confidence="low",
        reason="x",
    )
    mock_response = MagicMock(parsed_output=fake_parsed)
    with patch("anthropic.Anthropic") as MockClient:
        MockClient.return_value.messages.parse.return_value = mock_response
        llm_classify_and_match("subj", "sender", "snippet", [])
        call_kwargs = MockClient.return_value.messages.parse.call_args.kwargs
    assert call_kwargs["extra_body"] == {"temperature": 0}


def test_llm_classify_and_match_returns_none_on_api_error(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with patch("anthropic.Anthropic") as MockClient:
        MockClient.return_value.messages.parse.side_effect = Exception("boom")
        result = llm_classify_and_match("subj", "sender", "snippet", [])
    assert result is None
