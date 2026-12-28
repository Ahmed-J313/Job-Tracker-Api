import os
import re
from dataclasses import dataclass, field
from typing import List, Literal, Optional

from pydantic import BaseModel

from app.gmail_client import is_ats_sender

CLAUDE_MODEL = "claude-haiku-4-5"

PLATFORM_SENDER_DOMAINS = {
    "dice.com",
    "indeed.com",
    "linkedin.com",
    "ziprecruiter.com",
    "glassdoor.com",
    "monster.com",
    "simplyhired.com",
    "careerbuilder.com",
    "jobcase.com",
}

STATUS_KEYWORDS = {
    "rejected": [
        "unfortunately",
        "regret to inform",
        "will not be moving forward",
        "decided to move forward with other candidates",
        "not been selected",
        "pursuing other candidates",
    ],
    "offer": [
        "pleased to offer",
        "job offer",
        "offer letter",
        "excited to extend an offer",
        "extend an offer",
    ],
    "interviewing": [
        "schedule an interview",
        "interview invitation",
        "phone screen",
        "set up a call",
        "next steps in our process",
        "move forward to the interview",
        "technical interview",
    ],
}


@dataclass
class EmailResult:
    application_id: Optional[int]
    status: Optional[str]
    confident: bool
    reason: str
    suggested_company: Optional[str] = None
    suggested_role: Optional[str] = None
    auto_create: bool = False
    # Review-item context, populated on paths that fall through to a human
    # review rather than an auto-resolved outcome - never consulted by the
    # classification decisions above, purely for the review UI/API.
    candidate_application_ids: List[int] = field(default_factory=list)
    suggested_status: Optional[str] = None
    reason_code: Optional[str] = None


def _normalize(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


# Legal suffixes don't carry meaning for dedupe purposes ("Robert Half Inc"
# is "Robert Half"). Stripped with word boundaries so "Co" doesn't eat
# "Company Name" style strings mid-word.
COMPANY_LEGAL_SUFFIXES_RE = re.compile(
    r"\b(incorporated|corporation|corp|company|holdings|limited|ltd|llc|llp|lp|plc|inc|co)\b\.?",
    re.IGNORECASE,
)

# Known brand variants legal-suffix stripping alone can't resolve - curated
# and exact on purpose. Loose substring matching here would also wrongly
# collapse unrelated companies ("Citi" is a literal substring of "Citizens").
COMPANY_NAME_ALIASES = {
    "citibank": "citi",
    "citizensbank": "citizens",
}


def _normalize_company(company):
    if not company:
        return ""
    stripped = COMPANY_LEGAL_SUFFIXES_RE.sub("", company)
    norm = _normalize(stripped)
    return COMPANY_NAME_ALIASES.get(norm, norm)


# ATS/recruiting platform vendors - never the real employer, no matter who
# the email was sent through.
ATS_VENDOR_NAMES = (
    "oracle",
    "workday",
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "icims",
    "taleo",
    "dayforce",
    "modern hire",
    "modernhire",
    "hirevue",
    "jobvite",
    "applytojob",
)


def _is_ats_vendor_name(company):
    if not company:
        return False
    norm = _normalize_company(company)
    return any(norm == _normalize_company(vendor) for vendor in ATS_VENDOR_NAMES)


def pattern_classify_status(text):
    text_lower = text.lower()
    matched = [status for status, keywords in STATUS_KEYWORDS.items() if any(kw in text_lower for kw in keywords)]
    if len(matched) == 1:
        return matched[0], True
    return None, False


def _has_status_keyword(text_lower):
    return any(kw in text_lower for keywords in STATUS_KEYWORDS.values() for kw in keywords)


# An explicit receipt/submission confirmation beats generic reminder or
# marketing language below, unless the email also explicitly says
# draft / not submitted.
APPLICATION_RECEIVED_PHRASES = (
    "application has been received",
    "application received",
    "we have received your application",
    "received your application",
    "your application has been submitted",
    "successfully submitted",
    "thank you for submitting",
)

# High-precision phrases for a saved-but-unsubmitted application - these
# never get suggested or auto-created, regardless of company/role signal.
INCOMPLETE_APPLICATION_PHRASES = (
    "saved a draft",
    "saved your draft",
    "saved your progress",
    "complete and submit your",
    "continue your application",
    "complete your application",
    "complete the remaining questions",
    "finish your application",
    "resume your application",
    "pick up where you left off",
    "almost done applying",
    "did not get to the end",
    "application is incomplete",
    "incomplete application",
    "not yet submitted",
    "haven't submitted your application",
    "reminder to submit your application",
    "unfinished application",
)

# These always win over the incomplete-application phrases above - real
# pipeline progress (an assessment/interview step), not a stalled draft,
# even when the wording also happens to say "complete" something.
PIPELINE_PROGRESS_OVERRIDE_PHRASES = (
    "complete your assessment",
    "hirevue",
    "virtual job tryout",
    "interview",
    "next step",
)

EXPLICIT_DRAFT_PHRASES = (
    "saved a draft",
    "saved your draft",
    "saved your progress",
    "not yet submitted",
    "haven't submitted",
    "application is incomplete",
    "incomplete application",
    "unfinished application",
)


def is_incomplete_application(text):
    text_lower = text.lower()
    if any(p in text_lower for p in PIPELINE_PROGRESS_OVERRIDE_PHRASES):
        return False
    if any(p in text_lower for p in APPLICATION_RECEIVED_PHRASES) and not any(
        p in text_lower for p in EXPLICIT_DRAFT_PHRASES
    ):
        return False
    return any(p in text_lower for p in INCOMPLETE_APPLICATION_PHRASES)


# Marketing follow-ups that reference a prior application while actually
# promoting more jobs - primary purpose is marketing, not a touchpoint.
MARKETING_FOLLOWUP_PHRASES = (
    "find your next opportunity",
    "search jobs",
    "check out our website for even more jobs",
    "these great opportunities",
    "browse more jobs",
    "recommended jobs for you",
    "more jobs for you",
)


def is_marketing_followup(text):
    text_lower = text.lower()
    if _has_status_keyword(text_lower):
        return False
    if any(p in text_lower for p in APPLICATION_RECEIVED_PHRASES):
        return False
    return any(p in text_lower for p in MARKETING_FOLLOWUP_PHRASES)


# ATS role titles put the requisition id right after the role name, joined by
# a hyphen ("Universal Banker-26100679", "Teller - Part Time-50199") - that's
# the one unambiguous signal multi-role-same-company mail can give us. The
# letter-before-hyphen requirement keeps phone numbers (555-1234) and dates
# (07-12-2027) from being read as requisition ids.
REQUISITION_RE = re.compile(r"[A-Za-z]\s?[-–]\s*(\d{4,})\b")
TRAILING_REQUISITION_RE = re.compile(r"(\d{4,})\s*$")


def _extract_requisition(role_title):
    if not role_title:
        return None
    match = TRAILING_REQUISITION_RE.search(role_title.strip())
    return match.group(1) if match else None


def _match_role(text, candidates):
    """Resolve which of several same-company applications (if any) this
    email is about.

    Returns (application_or_None, outcome):
    - "matched": exactly one candidate corresponds to this email
    - "no_match": the email names a specific requisition that belongs to
      none of the candidates - a different role entirely, not one of these
    - "ambiguous": more than one candidate remains and nothing narrows it
      down - never guess which one
    """
    text_requisitions = set(REQUISITION_RE.findall(text))
    if text_requisitions:
        req_matched = [a for a in candidates if _extract_requisition(a.role_title) in text_requisitions]
        if len(req_matched) == 1:
            return req_matched[0], "matched"
        if not req_matched:
            return None, "no_match"
        return None, "ambiguous"

    text_norm = _normalize(text)
    role_matched = [a for a in candidates if _normalize(a.role_title) and _normalize(a.role_title) in text_norm]
    if len(role_matched) == 1:
        return role_matched[0], "matched"
    if len(candidates) == 1:
        candidate = candidates[0]
        if candidate.status in ("offer", "rejected"):
            # The one record for this company is already closed out and
            # nothing in the text actually ties back to it - don't assume
            # a reapplication to the closed role when this could just as
            # easily be a different, new role at the same company.
            return None, "no_match"
        # Role unstated and only one ACTIVE application for this company -
        # nothing contradicts it, so it's the match.
        return candidate, "matched"
    return None, "ambiguous"


def pattern_match_application(text, applications):
    text_norm = _normalize(text)
    company_matched = [a for a in applications if _normalize(a.company) and _normalize(a.company) in text_norm]

    if not company_matched:
        return None, False

    application, outcome = _match_role(text, company_matched)
    return (application, True) if outcome == "matched" else (None, False)


# Deterministic interview-reschedule guard, independent of the LLM. Fires
# only when an interview is clearly being moved or offered a new time - a
# bare cancellation with nothing else offered matches none of these and
# falls through to the existing review path instead.
INTERVIEW_RESCHEDULE_PHRASES = (
    "move your interview",
    "moving your interview",
    "need to move your",
    "new interview time",
    "new time for your interview",
    "alternate time for your interview",
    "different time for your interview",
    "interview has been moved",
    "updated interview time",
    "pick a new time",
    "choose a new time",
    "select a new time",
    "work instead",
    "originally planned",
)

# A bare "reschedule" is too loose on its own - "we'll follow up if the
# team decides to reschedule" is a conditional hedge tacked onto a
# cancellation, not a reschedule notice. A genuine one names the word
# right next to the interview it's about, so require that proximity
# instead of trusting the word alone.
RESCHEDULE_NEAR_INTERVIEW_RE = re.compile(
    r"reschedul\w*.{0,60}interview|interview.{0,60}reschedul\w*",
    re.IGNORECASE | re.DOTALL,
)


def is_interview_reschedule_signal(text):
    text_lower = text.lower()
    if "interview" not in text_lower:
        return False
    if any(p in text_lower for p in INTERVIEW_RESCHEDULE_PHRASES):
        return True
    return bool(RESCHEDULE_NEAR_INTERVIEW_RE.search(text))


def _sender_domain(sender):
    # Handles both "Name <addr@domain.com>" and a bare "addr@domain.com".
    match = re.search(r"@([\w.-]+)", sender or "")
    return match.group(1).lower() if match else None


# An ATS sends this kind of "your status changed" nudge with zero specifics
# all the time - it's real applicant-tracking mail (never marketing), but
# with nothing to act on it reads as noise unless this phrase list catches
# it, so it still reaches a human instead of being silently dropped.
STATUS_CHANGED_NO_DETAIL_PHRASES = (
    "status has changed",
    "status change",
    "application status has been updated",
    "application status update",
    "your status has been updated",
    "there has been an update to your application status",
    "your application status has changed",
)


def _is_unexplained_ats_status_change(sender, match_text):
    return is_ats_sender(sender) and any(p in match_text.lower() for p in STATUS_CHANGED_NO_DETAIL_PHRASES)


def is_platform_sender(sender):
    domain = _sender_domain(sender)
    if not domain:
        return False
    domain_parts = domain.split(".")
    for platform in PLATFORM_SENDER_DOMAINS:
        platform_parts = platform.split(".")
        if domain_parts[-len(platform_parts):] == platform_parts:
            return True
    return False


class EmailAnalysis(BaseModel):
    is_job_related: bool
    application_id: Optional[int]
    application_match_confidence: Literal["high", "medium", "low"]
    status: Optional[Literal["applied", "interviewing", "offer", "rejected"]]
    status_confidence: Literal["high", "medium", "low"]
    suggest_new_application: bool
    suggested_company: Optional[str]
    suggested_role: Optional[str]
    mentions_multiple_roles: bool
    is_noise: bool
    noise_confidence: Literal["high", "medium", "low"]
    is_incomplete_application: bool
    incomplete_application_confidence: Literal["high", "medium", "low"]
    is_unmappable_update: bool
    unmappable_update_confidence: Literal["high", "medium", "low"]
    reason: str


_client = None


def _get_client():
    # Built once and reused for the life of the worker process, not once
    # per email - a sync run can hit this dozens of times, and a fresh
    # Anthropic() (own connection pool) per call adds up fast on a 512MB
    # Render instance.
    global _client
    if _client is not None:
        return _client
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    from anthropic import Anthropic

    _client = Anthropic(api_key=api_key)
    return _client


def llm_classify_and_match(subject, sender, body, applications):
    client = _get_client()
    if client is None:
        return None

    application_list = "\n".join(
        f"{a.id}: {a.company} - {a.role_title} - currently {a.status}" for a in applications
    ) or "(no applications on file)"

    prompt = f"""An email landed in a job seeker's inbox. Decide whether it relates to one of their in-progress job applications and, if so, what it signals about status.

Email:
From: {sender}
Subject: {subject}
Body: {body}

Applications on file (id: company - role - current status):
{application_list}

Status changes only ever move forward: applied -> interviewing -> offer OR rejected. Never suggest moving an application backward, and never suggest a status change for an application that's already offer or rejected - but if the email is a fresh application-received confirmation for that same employer/role despite the record already being closed out, still report status as "applied" (that's a signal of a possible reapplication, which the system handles separately) rather than suppressing it to null.

If this doesn't match any application on file, decide separately whether it represents a real hiring-process touchpoint with a specific employer not on file - an application confirmation, an interview invite or scheduled interview, a rejection, an offer, or an event/info session the person has personally registered for or been invited to as part of an application already in progress - as opposed to something that isn't tied to a specific employer's hiring process (a job platform/board notification, a newsletter, a job alert digest, a generic/broadly-advertised hiring event, open house, or workshop invitation that merely invites the reader to register, or recruiter cold outreach). A recruiter describing a concrete action they've already taken on this person's behalf (e.g. submitted their profile to a client) is a real touchpoint even if the employer isn't named yet - don't suggest a new application for it (the employer is unknown), but it is job-related and not noise. Conversely, a recruiter pitching a potential opportunity who explicitly says no action has been taken yet (e.g. "I haven't submitted you for anything yet") is cold outreach, not a touchpoint, even when they name a specific employer and role.

Separately, judge whether this email itself is noise: a newsletter, a job-alert digest, a job platform/board notification, generic recruiting marketing, a generic/broadly-advertised hiring event or workshop invitation, or recruiter cold outreach pitching their service - including a marketing follow-up that references a prior application (e.g. "thanks again for applying") while its primary purpose is promoting more jobs, a search tool, or a newsletter. Judge by the email's PRIMARY purpose, not merely whether it mentions an application. An application confirmation, interview, assessment, rejection, offer, an event the person is personally registered for or invited to as part of an existing application, a recruiter describing a concrete action already taken on this person's behalf, or mail you're genuinely unsure about is never noise - only mark it noise when you're confident it's one of the marketing/outreach categories above and nothing else.

Also judge separately whether this is a saved-draft or incomplete-application reminder: "complete/continue/finish your application", "saved your progress", "almost done applying", "resume where you left off", "your application is incomplete", "not yet submitted", or a reminder to submit or finish. This is never true for an actual received/submitted confirmation, an interview or assessment step (HireVue, a virtual job tryout, "complete your assessment", a "next step" in the process), a rejection, or an offer. An incomplete/unsubmitted application is never a candidate for suggest_new_application either, even if it names a different role than one already on file for that employer - nothing has actually been submitted, so there is nothing yet to track.

Finally, if this matches an application on file but describes something that doesn't fit the applied/interviewing/offer/rejected status model - a withdrawal, an interview cancellation or rescheduling, or an explicit delay (e.g. "taking longer than expected," a pushed-back timeline, a promise to follow up again later) with no decision yet - set status to null (never repeat the application's current status as if it were newly confirmed) and flag is_unmappable_update true, so a person can see it instead of it being silently treated as nothing happened. This is never true for a routine "still reviewing, nothing new" confirmation or receipt that states no delay or revised timeline and has genuinely nothing to report.

Respond with:
- is_job_related: true only if this is clearly about one of these applications or the person's job search
- application_id: the id of the matching application, or null if unclear or unrelated
- application_match_confidence: how confident you are in that match
- status: what this email signals about status, or null if it doesn't indicate one
- status_confidence: how confident you are in that status signal
- suggest_new_application: true only if application_id is null AND this is a real hiring-process touchpoint with a specific employer not on file (application confirmation, interview, rejection, offer, or a hiring event/info session the person is personally registered for or invited to) - false for job platforms/boards, newsletters, job alerts, marketing follow-ups, generic/broadly-advertised event or workshop invitations, recruiter cold outreach, or a saved-draft/incomplete-application reminder
- suggested_company: if suggest_new_application is true, the actual employer's name - never an ATS/recruiting platform vendor (Oracle, Workday, Greenhouse, Lever, Ashby, SmartRecruiters, iCIMS, Taleo, Dayforce, Modern Hire/HireVue, Jobvite, ApplyToJob) even if that's who the email was sent through - if the real employer can't be identified from the subject, body, or sender display name, leave this null and set suggest_new_application to false
- suggested_role: if a SPECIFIC role/title for this employer is clearly named anywhere in the email, your best guess at it - this applies whether or not it matches an existing application (a matched application's role might only be learned from a later email), not just when suggest_new_application is true - null if no role is stated, if more than one role is mentioned without saying which one applies, or if you're otherwise not confident of a single specific role - never invent or default to "Unknown" yourself, just leave it null
- mentions_multiple_roles: true only if the email explicitly names more than one specific role/position with this same employer without making clear which single one this particular message is about (e.g. "your applications for X and Y") - false if only one role is named, or if no specific role is named at all
- is_noise: true only if this is a newsletter, job-alert digest, job platform/board notification, generic recruiting marketing, a marketing follow-up, a generic/broadly-advertised hiring event or workshop invitation, or recruiter cold outreach pitching their service - never true for a confirmation, interview, assessment, rejection, offer, an event the person is personally registered for or invited to, a recruiter describing a concrete action already taken on this person's behalf, or anything you're genuinely unsure about
- noise_confidence: how confident you are in that is_noise judgment
- is_incomplete_application: true only for a saved-draft or not-yet-submitted application reminder - never true for a confirmation, an interview/assessment step, a rejection, or an offer
- incomplete_application_confidence: how confident you are in that is_incomplete_application judgment
- is_unmappable_update: true only if this matches an application on file and describes a withdrawal, interview cancellation/rescheduling, or indefinite delay/no-decision update that doesn't fit the status model - false for a routine "still reviewing, nothing new" message or anything that does fit a status
- unmappable_update_confidence: how confident you are in that is_unmappable_update judgment
- reason: one sentence explaining your reasoning"""

    try:
        response = client.messages.parse(
            model=CLAUDE_MODEL,
            max_tokens=300,
            # This SDK version's messages.parse() doesn't expose temperature
            # as a typed param - extra_body merges it into the raw request.
            extra_body={"temperature": 0},
            messages=[{"role": "user", "content": prompt}],
            output_format=EmailAnalysis,
        )
        return response.parsed_output
    except Exception as e:
        print(f"[email classifier] LLM call failed: {e}", flush=True)
        return None


def _is_contradictory_noise(analysis, status):
    # High-confidence noise should never also carry a real status signal -
    # if it does, trust neither claim blindly (don't write the status, but
    # don't silently skip it either, since narrowing to a single thread-
    # linked candidate can't tell real noise from a real update).
    return status is not None and analysis.is_noise and analysis.noise_confidence == "high"


def _is_reapplication_after_terminal(application, status):
    # A fresh "applied" signal hitting a role that's already offer/rejected
    # looks like someone reapplied, not a status update - reopening a closed
    # record silently would be wrong, so this always needs a human/new-app
    # decision instead.
    return status == "applied" and application.status in ("offer", "rejected")


def _is_stale_status_email(application, status, email_at):
    # A status-bearing email that arrived (or was discovered) late, dated
    # before the last status email already recorded for this application,
    # must never override it or read as a reapplication - it's a delayed
    # duplicate, not new information.
    return (
        status is not None
        and email_at is not None
        and getattr(application, "status_email_at", None) is not None
        and email_at < application.status_email_at
    )


def _is_unmappable_update(analysis, status):
    # A withdrawal, interview cancellation, or indefinite delay touches a
    # known application but doesn't fit applied/interviewing/offer/rejected -
    # that's worth a human look, not a silent "nothing changed" skip.
    return status is None and analysis.is_unmappable_update and analysis.unmappable_update_confidence == "high"


def _role_fill(application, analysis):
    # The application's role was never known at creation time - now that a
    # later email confidently names one, fill it in rather than leaving it
    # stuck as "Unknown" forever. Never overwrites a role already on file.
    if application.role_title == "Unknown" and analysis.suggested_role:
        return analysis.suggested_role
    return None


def analyze_email(email, applications):
    if is_platform_sender(email["sender"]):
        return EmailResult(None, None, True, "Job platform notification, not an employer email.")

    text = f"{email['subject']} {email['snippet']}"
    match_text = f"{email['subject']} {email['snippet']} {email.get('body', '')}"

    if is_incomplete_application(match_text):
        return EmailResult(None, None, True, "Saved draft / incomplete application, never submitted.")

    if is_marketing_followup(match_text):
        return EmailResult(None, None, True, "Marketing follow-up referencing a prior application, not a new touchpoint.")

    email_at = email.get("email_at")
    status, status_confident = pattern_classify_status(text)
    application, match_confident = pattern_match_application(match_text, applications)

    if match_confident and _is_stale_status_email(application, status, email_at):
        return EmailResult(None, None, True, "Status update is older than a status change already recorded for this application.")

    if (
        match_confident
        and application.status in ("applied", "interviewing")
        and is_interview_reschedule_signal(match_text)
    ):
        return EmailResult(application.id, "interviewing", True, "Interview is being rescheduled or offered a new time.")

    if status_confident and match_confident:
        return EmailResult(application.id, status, True, "Matched by company name and status keywords.")

    analysis = llm_classify_and_match(email["subject"], email["sender"], email["body"], applications)
    if analysis is None:
        return EmailResult(None, None, False, "Pattern match was ambiguous and LLM classification is not configured.")

    # LLM-derived auto-actions require HIGH confidence - medium is a real
    # signal, just not a trustworthy one, so it goes to review rather than
    # being silently treated the same as "no signal at all."
    if not status_confident:
        if analysis.status is not None and analysis.status_confidence != "high":
            return EmailResult(None, None, False, analysis.reason)
        status = analysis.status if analysis.status_confidence == "high" else None

    if not match_confident:
        if analysis.is_job_related and analysis.application_match_confidence == "high" and analysis.application_id is not None:
            valid_ids = {a.id for a in applications}
            candidate = next((a for a in applications if a.id == analysis.application_id), None) if analysis.application_id in valid_ids else None
            if candidate is not None:
                # The LLM's self-reported "high" confidence isn't enough on
                # its own when there's more than one application for this
                # company - re-verify against the actual text instead of
                # trusting an arbitrary pick among equally-plausible roles.
                same_company = [a for a in applications if _normalize_company(a.company) == _normalize_company(candidate.company)]
                if len(same_company) > 1:
                    resolved, outcome = _match_role(match_text, same_company)
                    application = resolved if outcome == "matched" else None
                else:
                    application = candidate
            else:
                application = None
        else:
            application = None

    if application is None:
        if status is None and not analysis.is_job_related and analysis.application_match_confidence == "low":
            return EmailResult(None, None, True, "Not related to any application on file.")

        if status is None and analysis.is_incomplete_application and analysis.incomplete_application_confidence == "high":
            return EmailResult(None, None, True, analysis.reason)

        if analysis.suggest_new_application and analysis.suggested_company:
            if _is_ats_vendor_name(analysis.suggested_company):
                return EmailResult(
                    None,
                    None,
                    False,
                    "Suggested employer looks like an ATS/platform vendor, not the real employer - needs a human to identify who this is actually from.",
                    candidate_application_ids=[],
                    reason_code="unknown_employer",
                )

            # Dedupe before create - same company alone isn't enough to call
            # this an update: same role/requisition is an update, a clearly
            # different role is a separate application, an unstated role
            # with several candidates needs a human, and a role that's
            # already closed out never gets silently reopened or treated as
            # a routine auto-create.
            same_company = [a for a in applications if _normalize_company(a.company) == _normalize_company(analysis.suggested_company)]
            if same_company:
                matched_app, outcome = _match_role(match_text, same_company)
                if outcome == "ambiguous":
                    return EmailResult(
                        None,
                        None,
                        False,
                        analysis.reason,
                        candidate_application_ids=[a.id for a in same_company],
                        suggested_status=status,
                        reason_code="ambiguous_company_match",
                    )
                if outcome == "matched" and _is_contradictory_noise(analysis, status):
                    return EmailResult(None, None, False, analysis.reason)
                if outcome == "matched" and _is_stale_status_email(matched_app, status, email_at):
                    # A late-arriving older confirmation/status email for an
                    # application we've since moved past - never a fresh
                    # reapplication signal and never reopens anything.
                    return EmailResult(None, None, True, "Status update is older than a status change already recorded for this application.")
                if outcome == "matched":
                    if _is_reapplication_after_terminal(matched_app, status):
                        return EmailResult(
                            None,
                            None,
                            False,
                            analysis.reason,
                            suggested_company=analysis.suggested_company,
                            suggested_role=analysis.suggested_role or "Unknown",
                            candidate_application_ids=[matched_app.id],
                            suggested_status="applied",
                            reason_code="terminal_reapplication",
                        )
                    if _is_unmappable_update(analysis, status):
                        return EmailResult(
                            None,
                            None,
                            False,
                            analysis.reason,
                            candidate_application_ids=[matched_app.id],
                            suggested_status=None,
                            reason_code="unmappable_update",
                        )
                    # The existing record's role was never known - now that
                    # a later email confidently names one, fill it in rather
                    # than leaving it stuck as "Unknown" forever. _match_role
                    # already ruled out this being a separate role/requisition
                    # before we got here.
                    role_fill = _role_fill(matched_app, analysis)
                    if status is None:
                        return EmailResult(
                            matched_app.id,
                            None,
                            True,
                            "Matched to an application, but no status change was signaled.",
                            suggested_role=role_fill,
                        )
                    return EmailResult(matched_app.id, status, True, analysis.reason, suggested_role=role_fill)
                # outcome == "no_match" - a genuinely different role for an
                # employer already on file, falls through to the
                # auto-create-or-suggest decision below like any other new
                # employer.

            # Genuinely new - no application for this company at all, or a
            # clearly different role. Auto-create only for an explicit,
            # confident submitted/received confirmation (status is only
            # ever "applied" here with high confidence, by construction
            # above) for a single, specific role - "Unknown" is a fine
            # placeholder when the email simply never states a role, but a
            # confirmation that names more than one role for this employer
            # without saying which one applies stays a suggestion instead,
            # since auto-creating would only capture one of them (or the
            # wrong one).
            if status == "applied" and not analysis.mentions_multiple_roles:
                return EmailResult(
                    None,
                    status,
                    True,
                    analysis.reason,
                    suggested_company=analysis.suggested_company,
                    suggested_role=analysis.suggested_role or "Unknown",
                    auto_create=True,
                )
            if status == "applied" and analysis.mentions_multiple_roles:
                return EmailResult(
                    None,
                    None,
                    False,
                    analysis.reason,
                    suggested_company=analysis.suggested_company,
                    suggested_role=analysis.suggested_role or "Unknown",
                    suggested_status="applied",
                    reason_code="multiple_roles",
                )
            # A confident interview/assessment/rejection/offer signal for a
            # genuinely new employer, with the role explicitly named (never
            # invented), is unambiguous enough to track on its own - sending
            # every such touchpoint to review just to have a human confirm
            # what the email already states plainly is unnecessary burden.
            # An unnamed role stays ambiguous and falls through to review.
            if status is not None and analysis.suggested_role and not analysis.mentions_multiple_roles:
                return EmailResult(
                    None,
                    status,
                    True,
                    analysis.reason,
                    suggested_company=analysis.suggested_company,
                    suggested_role=analysis.suggested_role,
                    auto_create=True,
                )
            return EmailResult(
                None,
                None,
                False,
                analysis.reason,
                suggested_company=analysis.suggested_company,
                suggested_role=analysis.suggested_role or "Unknown",
                suggested_status=status,
                reason_code="unknown_application",
            )
        if (
            status is None
            and analysis.is_noise
            and analysis.noise_confidence == "high"
            and not _is_unexplained_ats_status_change(email["sender"], match_text)
        ):
            # Explicit noise signal, not inferred from match confidence - low
            # application-match confidence alone can also mean genuine
            # uncertainty about a real email, and silently skipping that could
            # drop a rejection or interview update nobody ever sees.
            return EmailResult(None, None, True, analysis.reason)
        return EmailResult(None, None, False, analysis.reason, candidate_application_ids=[], reason_code="unknown_employer")

    if _is_contradictory_noise(analysis, status):
        return EmailResult(None, None, False, analysis.reason)

    if _is_stale_status_email(application, status, email_at):
        return EmailResult(None, None, True, "Status update is older than a status change already recorded for this application.")

    if _is_reapplication_after_terminal(application, status):
        return EmailResult(
            None,
            None,
            False,
            f"{application.company} application is already {application.status}, but this looks like a fresh "
            "application-received confirmation - treating it as a possible reapplication rather than reopening it.",
            suggested_company=application.company,
            suggested_role=application.role_title,
            candidate_application_ids=[application.id],
            suggested_status="applied",
            reason_code="terminal_reapplication",
        )

    if _is_unmappable_update(analysis, status):
        return EmailResult(
            None,
            None,
            False,
            analysis.reason,
            candidate_application_ids=[application.id],
            suggested_status=None,
            reason_code="unmappable_update",
        )

    role_fill = _role_fill(application, analysis)
    if status is None:
        return EmailResult(
            application.id,
            None,
            True,
            "Matched to an application, but no status change was signaled.",
            suggested_role=role_fill,
        )

    return EmailResult(application.id, status, True, analysis.reason, suggested_role=role_fill)
