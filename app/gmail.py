import os
import re
from datetime import datetime
from urllib.parse import urlencode

import requests
from flask import Blueprint, current_app, jsonify, redirect, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import db, limiter
from app.applications import VALID_STATUSES
from app.crypto import TokenEncryptionNotConfigured, decrypt_token, encrypt_token
from app.email_classifier import (
    _match_role,
    _normalize,
    _normalize_company,
    analyze_email,
    is_platform_sender,
)
from app.gmail_client import (
    GmailReauthRequired,
    get_message_summary,
    is_ats_sender,
    list_message_ids_page,
    refresh_access_token,
)
from app.models import Application, EmailReviewItem, ProcessedEmail, User

gmail_bp = Blueprint("gmail", __name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
STATE_SALT = "gmail-connect-state"
STATE_MAX_AGE_SECONDS = 600
STATUS_RANK = {"applied": 0, "interviewing": 1, "offer": 2, "rejected": 2}

# Safety caps for a single /sync call - paging newest-first stops as soon as
# any one of these is hit, regardless of how much more Gmail has to offer.
CANDIDATE_SCAN_CAP = 2000  # total ids seen across list pages (cheap to list)
MESSAGE_FETCH_CAP = 100  # full message fetches attempted (expensive)
# "Max 100 classifier-bound emails per user click" - one /sync call is one
# click, and pagination already continues across Gmail pages within a call,
# so this is the whole per-click budget, not a per-page one.
CLASSIFIER_BOUND_CAP = 100
LIST_PAGE_SIZE = 50
# Bounded, separate from the main fetch cap's intent - opportunistically
# backfills email_at on rows processed before that column existed, without
# letting a big backlog of old rows crowd out this call's real new mail.
EMAIL_AT_BACKFILL_CAP = 20


def _current_user_id():
    return int(get_jwt_identity())


def _state_serializer():
    return URLSafeTimedSerializer(current_app.config["JWT_SECRET_KEY"], salt=STATE_SALT)


def _base_url():
    return (os.environ.get("APP_BASE_URL") or request.host_url).rstrip("/")


def _redirect_uri():
    return f"{_base_url()}/api/gmail/callback"


def _app_redirect(query):
    return redirect(f"{_base_url()}/?{query}")


def exchange_code_for_tokens(code, client_id, client_secret, redirect_uri):
    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


@gmail_bp.route("/connect", methods=["GET"])
@jwt_required()
@limiter.limit("5 per minute")
def connect():
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    if not client_id or not os.environ.get("TOKEN_ENCRYPTION_KEY"):
        return jsonify({"error": "Gmail connect is not configured"}), 500

    state = _state_serializer().dumps({"user_id": _current_user_id()})
    params = {
        "client_id": client_id,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": GMAIL_READONLY_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return jsonify({"auth_url": f"{GOOGLE_AUTH_URL}?{urlencode(params)}"}), 200


@gmail_bp.route("/callback", methods=["GET"])
def callback():
    code = request.args.get("code")
    state = request.args.get("state")

    if request.args.get("error") or not code or not state:
        return _app_redirect("gmail_connect_error=1")

    try:
        payload = _state_serializer().loads(state, max_age=STATE_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return _app_redirect("gmail_connect_error=1")

    user = db.session.get(User, payload.get("user_id"))
    if not user:
        return _app_redirect("gmail_connect_error=1")

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        return _app_redirect("gmail_connect_error=1")

    try:
        tokens = exchange_code_for_tokens(code, client_id, client_secret, _redirect_uri())
    except requests.RequestException:
        return _app_redirect("gmail_connect_error=1")

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        return _app_redirect("gmail_connect_error=1")

    try:
        user.gmail_refresh_token_enc = encrypt_token(refresh_token)
    except TokenEncryptionNotConfigured:
        return _app_redirect("gmail_connect_error=1")
    user.gmail_connected = True
    db.session.commit()

    return _app_redirect("gmail_connected=1")


@gmail_bp.route("/status", methods=["GET"])
@jwt_required()
def status():
    user = db.session.get(User, _current_user_id())
    return jsonify({"connected": bool(user.gmail_connected)}), 200


@gmail_bp.route("/disconnect", methods=["POST"])
@jwt_required()
@limiter.limit("5 per minute")
def disconnect():
    user = db.session.get(User, _current_user_id())
    user.gmail_refresh_token_enc = None
    user.gmail_connected = False
    db.session.commit()
    return jsonify({"connected": False}), 200


def _parse_date(value):
    return datetime.strptime(value, "%Y-%m-%d").date()


def _derive_date_applied(status, email_at):
    # An "applied" confirmation's email date IS the applied date. Anything
    # else (interview/rejection/offer auto-created with no confirmation
    # ever seen) has no real applied date to report - null beats guessing
    # the sync date.
    if status == "applied" and email_at:
        return email_at.date()
    return None


def _backfill_missing_email_dates(user_id, access_token, fetch_budget_remaining):
    # Rows processed before email_at existed have it as null forever
    # otherwise - bounded, best-effort fill-in so date correction below (and
    # future display) has something to work with. Shares the same fetch
    # cap as the main loop, just capped lower so it can't crowd out new mail.
    rows = (
        ProcessedEmail.query.filter_by(user_id=user_id)
        .filter(ProcessedEmail.email_at.is_(None))
        .order_by(ProcessedEmail.processed_at.asc())
        .limit(min(EMAIL_AT_BACKFILL_CAP, fetch_budget_remaining))
        .all()
    )
    touched_application_ids = set()
    fetched = 0
    for row in rows:
        fetched += 1
        try:
            email = get_message_summary(access_token, row.gmail_message_id)
        except requests.RequestException:
            continue
        email_at = email.get("email_at")
        if email_at:
            row.email_at = email_at
            if row.application_id:
                touched_application_ids.add(row.application_id)
    return fetched, touched_application_ids


def _correct_sync_date_applied(user_id, touched_application_ids):
    # Only ever moves a date that looks like the old sync-date bug on a
    # record sync has actually touched - never a manually-entered date, and
    # never a record with no sync fingerprint at all.
    if not touched_application_ids:
        return
    applications = Application.query.filter(
        Application.id.in_(touched_application_ids), Application.user_id == user_id
    ).all()
    for application in applications:
        if application.sync_updated_at is None:
            continue
        fingerprint_dates = {
            d
            for d in (
                application.created_at.date() if application.created_at else None,
                application.sync_updated_at.date() if application.sync_updated_at else None,
            )
            if d
        }
        if application.date_applied is not None and application.date_applied not in fingerprint_dates:
            continue
        earliest = (
            ProcessedEmail.query.filter_by(user_id=user_id, application_id=application.id)
            .filter(ProcessedEmail.email_at.isnot(None))
            .order_by(ProcessedEmail.email_at.asc())
            .first()
        )
        if earliest:
            application.date_applied = earliest.email_at.date()


@gmail_bp.route("/sync", methods=["POST"])
@jwt_required()
@limiter.limit("2 per minute")
def sync():
    user = db.session.get(User, _current_user_id())
    if not user.gmail_connected or not user.gmail_refresh_token_enc:
        return jsonify({"error": "Gmail is not connected"}), 400

    refresh_token = decrypt_token(user.gmail_refresh_token_enc)
    if refresh_token is None:
        return jsonify({"error": "Stored Gmail credentials are invalid, please reconnect"}), 400

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        return jsonify({"error": "Gmail sync is not configured"}), 500

    try:
        access_token = refresh_access_token(refresh_token, client_id, client_secret)
    except GmailReauthRequired:
        user.gmail_connected = False
        user.gmail_refresh_token_enc = None
        db.session.commit()
        return jsonify({"error": "Gmail connection expired, please reconnect"}), 400
    except requests.RequestException:
        return jsonify({"error": "Could not reach Google to refresh the Gmail connection"}), 502

    applications = Application.query.filter_by(user_id=user.id).all()

    scanned = 0  # message fetches attempted, success or failure
    candidates_scanned = 0  # ids seen across list pages, including duplicates
    updated = []
    needs_review = 0
    skipped = 0
    classifier_bound = 0  # emails that reached analyze_email
    seen_ids = set()  # ids already handled earlier in this same sync call
    has_more = False
    page_token = None

    backfilled, touched_application_ids = _backfill_missing_email_dates(user.id, access_token, MESSAGE_FETCH_CAP)
    scanned += backfilled
    _correct_sync_date_applied(user.id, touched_application_ids)

    # Discovery stays newest-first for pagination/caps (unchanged from
    # before), but the classifier-bound emails found along the way are
    # collected here and applied oldest-first below, so a later-dated
    # rejection can never lose to an earlier-dated interview invite just
    # because of which one Gmail happened to list first.
    pending_classification = []

    while scanned < MESSAGE_FETCH_CAP:
        if candidates_scanned >= CANDIDATE_SCAN_CAP:
            has_more = True
            break

        try:
            page_ids, page_token = list_message_ids_page(
                access_token, max_results=LIST_PAGE_SIZE, page_token=page_token
            )
        except requests.RequestException:
            if candidates_scanned == 0 and scanned == 0:
                return jsonify({"error": "Could not reach Gmail"}), 502
            # A later page failed after earlier pages already made real
            # progress - commit what's done and report it as partial rather
            # than discarding processed markers and updates already applied.
            has_more = True
            break

        candidates_scanned += len(page_ids)

        already_processed = {
            pe.gmail_message_id
            for pe in ProcessedEmail.query.filter_by(user_id=user.id)
            .filter(ProcessedEmail.gmail_message_id.in_(page_ids))
            .all()
        }
        new_ids = [m for m in page_ids if m not in already_processed and m not in seen_ids]
        seen_ids.update(new_ids)

        cap_hit = False

        for message_id in new_ids:
            if scanned >= MESSAGE_FETCH_CAP:
                cap_hit = True
                break
            scanned += 1

            try:
                email = get_message_summary(access_token, message_id)
            except requests.RequestException:
                continue  # leave unprocessed, pick it up on the next sync

            if email.get("list_unsubscribe") and not is_ats_sender(email["sender"]):
                db.session.add(
                    ProcessedEmail(
                        user_id=user.id,
                        gmail_message_id=message_id,
                        thread_id=email.get("thread_id"),
                        email_at=email.get("email_at"),
                    )
                )
                skipped += 1
                continue

            if is_platform_sender(email["sender"]):
                db.session.add(
                    ProcessedEmail(
                        user_id=user.id,
                        gmail_message_id=message_id,
                        thread_id=email.get("thread_id"),
                        email_at=email.get("email_at"),
                    )
                )
                skipped += 1
                continue

            if classifier_bound >= CLASSIFIER_BOUND_CAP:
                cap_hit = True
                break
            classifier_bound += 1
            pending_classification.append((message_id, email))

        if cap_hit:
            has_more = True
            break

        if not page_token:
            break

    # Oldest-first by email_at; unknown dates sort last (stable sort keeps
    # their relative discovery order) since we can't prove they're old.
    pending_classification.sort(key=lambda pair: (pair[1].get("email_at") is None, pair[1].get("email_at")))

    for message_id, email in pending_classification:
        email_at = email.get("email_at")
        thread_id = email.get("thread_id")
        candidate_applications = applications
        if thread_id:
            # Thread id first - a rejection or interview invite usually
            # replies in the same thread as the original confirmation, so
            # if this thread already resolved to an application, narrow
            # to just that one instead of leaving company+role to
            # disambiguate. If the thread somehow links to more than one
            # distinct application, don't guess which one with an
            # arbitrary pick - fall back to the full candidate list.
            linked_ids = {
                row.application_id
                for row in ProcessedEmail.query.filter_by(user_id=user.id, thread_id=thread_id)
                .filter(ProcessedEmail.application_id.isnot(None))
                .all()
            }
            if len(linked_ids) == 1:
                matched = next((a for a in applications if a.id in linked_ids), None)
                if matched:
                    candidate_applications = [matched]

        result = analyze_email(email, candidate_applications)

        if result.auto_create:
            # Re-verify against current state instead of blindly trusting
            # the classifier's decision - a retried/duplicate notification
            # for the same company+role must link to what already exists
            # rather than creating a second row.
            auto_create_match_text = f"{email['subject']} {email['snippet']} {email.get('body', '')}"
            date_applied = _derive_date_applied(result.status, email_at)
            new_application, was_created = _find_or_create_application(
                user.id,
                result.suggested_company,
                result.suggested_role,
                auto_create_match_text,
                applications,
                status=result.status,
                date_applied=date_applied,
                status_email_at=email_at,
            )
            if was_created:
                new_application.sync_updated_at = datetime.utcnow()
                applications.append(new_application)  # so later emails in this batch can match it too
            else:
                # Already existed (e.g. a duplicate/retried notification) -
                # the same forward-only, never-reopen-terminal rules as a
                # normal update apply, and a still-missing applied date can
                # still be filled in now that we have real evidence.
                if (
                    result.status
                    and result.status != new_application.status
                    and new_application.status not in ("offer", "rejected")
                    and STATUS_RANK[result.status] >= STATUS_RANK[new_application.status]
                ):
                    new_application.status = result.status
                    new_application.sync_updated_at = datetime.utcnow()
                    if email_at:
                        new_application.status_email_at = email_at
                if result.status == "applied" and email_at and new_application.date_applied is None:
                    new_application.date_applied = email_at.date()
            db.session.add(
                ProcessedEmail(
                    user_id=user.id,
                    gmail_message_id=message_id,
                    thread_id=thread_id,
                    application_id=new_application.id,
                    email_at=email_at,
                )
            )
            updated.append(
                {
                    "application_id": new_application.id,
                    "company": new_application.company,
                    "status": new_application.status,
                }
            )
            continue

        resolved_application_id = result.application_id if (result.confident and result.application_id) else None
        db.session.add(
            ProcessedEmail(
                user_id=user.id,
                gmail_message_id=message_id,
                thread_id=thread_id,
                application_id=resolved_application_id,
                email_at=email_at,
            )
        )

        application = (
            next((a for a in applications if a.id == result.application_id), None)
            if result.confident and result.application_id
            else None
        )

        if application:
            changed = False
            if result.suggested_role and application.role_title == "Unknown":
                application.role_title = result.suggested_role
                changed = True
            if (
                result.status
                and application.status not in ("offer", "rejected")
                and STATUS_RANK[result.status] >= STATUS_RANK[application.status]
            ):
                if result.status != application.status:
                    application.status = result.status
                    application.sync_updated_at = datetime.utcnow()
                    changed = True
                if email_at and (application.status_email_at is None or email_at > application.status_email_at):
                    application.status_email_at = email_at
            if result.status == "applied" and email_at and application.date_applied is None:
                application.date_applied = email_at.date()
                changed = True
            if changed:
                updated.append(
                    {"application_id": application.id, "company": application.company, "status": application.status}
                )
            else:
                skipped += 1
        elif result.confident:
            skipped += 1
        else:
            # Defensive against a race/retry creating the same review
            # item twice - normal single-pass sync never gets here twice
            # for one message (ProcessedEmail dedup already filters new
            # ids above), but a concurrent sync call or partial-batch
            # retry shouldn't be able to violate the (user_id,
            # gmail_message_id) uniqueness.
            existing_item = EmailReviewItem.query.filter_by(
                user_id=user.id, gmail_message_id=message_id
            ).first()
            if existing_item is None:
                db.session.add(
                    EmailReviewItem(
                        user_id=user.id,
                        gmail_message_id=message_id,
                        subject=email["subject"],
                        snippet=email["snippet"],
                        sender=email["sender"],
                        reason=result.reason,
                        kind="new_application" if result.suggested_company else "ambiguous",
                        suggested_company=result.suggested_company,
                        suggested_role=result.suggested_role,
                        candidate_application_ids=result.candidate_application_ids or [],
                        suggested_status=result.suggested_status,
                        reason_code=result.reason_code,
                        thread_id=thread_id,
                        email_at=email_at,
                    )
                )
            needs_review += 1

    db.session.commit()

    needs_review_groups = len(
        _group_review_items(
            EmailReviewItem.query.filter_by(user_id=user.id, resolution=None).all(),
            {},
        )
    )

    return (
        jsonify(
            {
                "scanned": scanned,
                "candidates_scanned": candidates_scanned,
                "updated": updated,
                "needs_review": needs_review,
                "needs_review_groups": needs_review_groups,
                "skipped": skipped,
                "has_more": has_more,
            }
        ),
        200,
    )


def _application_summary(application, match_reason=None):
    summary = {
        "id": application.id,
        "company": application.company,
        "role_title": application.role_title,
        "status": application.status,
        "date_applied": application.date_applied.isoformat() if application.date_applied else None,
    }
    if match_reason:
        summary["match_reason"] = match_reason
    return summary


# Trailing requisition-style code on a role title ("Help Desk Associate
# 9171-321-N", "Universal Banker-26100679") - stripped before normalizing
# so near-duplicate reminders for the same role group together regardless
# of exactly which code variant a given email happened to include. Looser
# on purpose than the classifier's own REQUISITION_RE (which guards against
# false positives in individual-email dedupe) - grouping two DIFFERENT
# requisitions together is a much smaller cost than failing to group at all.
_TRAILING_CODE_RE = re.compile(r"[\s\-]*\d{3,}[\dA-Za-z\-]*\s*$")


def _role_core(role):
    if not role:
        return ""
    stripped = _TRAILING_CODE_RE.sub("", role)
    return _normalize(stripped) or _normalize(role)


def _review_item_group_key(item):
    if item.suggested_company:
        return (
            "company",
            _normalize_company(item.suggested_company),
            _role_core(item.suggested_role),
            item.suggested_status or "",
            item.reason_code or "",
        )
    candidate_ids = tuple(sorted(item.candidate_application_ids or []))
    if candidate_ids:
        return ("candidates", candidate_ids, item.reason_code or "")
    return ("singleton", item.id)


def _group_review_items(items, owned_candidates):
    # Collapses duplicate reminders (same company+role+status/reason, or
    # same existing-application candidates+reason) into one representative
    # item per group - "visible" rows, not raw DB rows, so a flooded inbox
    # of repeat HireVue/assessment nudges shows up once.
    groups = {}
    for item in items:
        groups.setdefault(_review_item_group_key(item), []).append(item)

    grouped = []
    for group_items in groups.values():
        group_items.sort(key=lambda i: (i.email_at or i.created_at or datetime.min), reverse=True)
        representative = group_items[0]
        data = representative.to_dict()
        data["candidates"] = [
            _application_summary(owned_candidates[app_id])
            for app_id in (representative.candidate_application_ids or [])
            if app_id in owned_candidates
        ]
        data["grouped_item_ids"] = sorted(i.id for i in group_items)
        data["grouped_count"] = len(group_items)
        latest_email_at = max((i.email_at for i in group_items if i.email_at), default=None)
        data["latest_email_at"] = (
            latest_email_at.isoformat() if latest_email_at else data["email_at"]
        )
        grouped.append((representative, data))

    grouped.sort(key=lambda pair: pair[0].created_at or datetime.min, reverse=True)
    return [data for _rep, data in grouped]


def _role_tokens(role):
    return set(re.findall(r"[a-z0-9]+", (role or "").lower()))


# Requisition codes vary a lot more across ATS vendors than the classifier's
# own REQUISITION_RE accounts for (that one is deliberately strict, tuned
# against phone-number/date false positives for same-application dedupe).
# Ranking only needs a plausible code to compare two texts with, so this is
# intentionally looser - it catches Dayforce-style "9171-321-N" too.
_FLEXIBLE_REQUISITION_RE = re.compile(r"\b\d{3,}(?:[-\s]\d+)*(?:[-\s][A-Za-z]{1,3})?\b")


def _flexible_requisition(text):
    match = _FLEXIBLE_REQUISITION_RE.search(text or "")
    return _normalize(match.group(0)) if match else None


def _rank_unknown_employer_candidates(item, applications, limit=5):
    # No company/role/requisition match was confident enough to auto-
    # resolve - rather than an empty picker, surface the user's own
    # existing applications ranked by how well they line up, so "assign to
    # existing" is a real option even for an unknown-employer item.
    requisition = _flexible_requisition(f"{item.subject or ''} {item.snippet or ''}")
    suggested_tokens = _role_tokens(item.suggested_role)

    scored = []
    for application in applications:
        score = 0
        reasons = []

        candidate_requisition = _flexible_requisition(application.role_title)
        if requisition and candidate_requisition and requisition == candidate_requisition:
            score += 100
            reasons.append("matches the requisition number")

        if item.suggested_company and _normalize_company(application.company) == _normalize_company(item.suggested_company):
            score += 50
            reasons.append("same employer")

        overlap = suggested_tokens & _role_tokens(application.role_title)
        if overlap:
            score += len(overlap) * 10
            reasons.append("similar role")

        if item.email_at and application.date_applied:
            days_apart = abs((item.email_at.date() - application.date_applied).days)
            proximity = max(0, 10 - days_apart // 7)
            if proximity:
                score += proximity
                reasons.append(f"applied around the same time ({days_apart} days apart)")

        if score > 0:
            scored.append((score, application, "; ".join(reasons)))

    scored.sort(key=lambda t: -t[0])
    return scored[:limit]


@gmail_bp.route("/review-items", methods=["GET"])
@jwt_required()
def list_review_items():
    user_id = _current_user_id()
    items = (
        EmailReviewItem.query.filter_by(user_id=user_id, resolution=None)
        .order_by(EmailReviewItem.created_at.desc())
        .all()
    )

    all_candidate_ids = {
        app_id for item in items for app_id in (item.candidate_application_ids or [])
    }
    # Owned-only and still-existing - a candidate id can outlive its
    # Application if that row was later deleted.
    owned_candidates = {
        a.id: a
        for a in Application.query.filter(
            Application.id.in_(all_candidate_ids), Application.user_id == user_id
        ).all()
    } if all_candidate_ids else {}

    payload = _group_review_items(items, owned_candidates)

    # Unknown-employer/unmatched items (no candidates at all) get ranked
    # suggestions from the user's full application list instead of an
    # empty picker.
    needs_ranking = [data for data in payload if not data["candidates"]]
    if needs_ranking:
        all_applications = Application.query.filter_by(user_id=user_id).all()
        if all_applications:
            items_by_id = {item.id: item for item in items}
            for data in needs_ranking:
                item = items_by_id[data["id"]]
                ranked = _rank_unknown_employer_candidates(item, all_applications)
                data["candidates"] = [
                    _application_summary(application, match_reason=reason)
                    for _score, application, reason in ranked
                ]

    return jsonify(payload), 200


def _get_owned_review_item(item_id):
    return EmailReviewItem.query.filter_by(id=item_id, user_id=_current_user_id()).first()


@gmail_bp.route("/review-items/<int:item_id>/dismiss", methods=["POST"])
@jwt_required()
def dismiss_review_item(item_id):
    item = _get_owned_review_item(item_id)
    if not item:
        return jsonify({"error": "Review item not found"}), 404
    item.resolution = "dismissed"
    item.resolved_at = datetime.utcnow()
    db.session.commit()
    return jsonify(item.to_dict()), 200


@gmail_bp.route("/review-items/<int:item_id>/resolve", methods=["POST"])
@jwt_required()
def resolve_review_item(item_id):
    item = _get_owned_review_item(item_id)
    if not item:
        return jsonify({"error": "Review item not found"}), 404
    item.resolution = "resolved"
    item.resolved_at = datetime.utcnow()
    db.session.commit()
    return jsonify(item.to_dict()), 200


@gmail_bp.route("/review-items/bulk-dismiss", methods=["POST"])
@jwt_required()
def bulk_dismiss_review_items():
    data = request.get_json(silent=True) or {}
    item_ids = data.get("item_ids")
    if not isinstance(item_ids, list) or not item_ids:
        return jsonify({"error": "item_ids must be a non-empty list"}), 400

    user_id = _current_user_id()
    items = EmailReviewItem.query.filter(
        EmailReviewItem.id.in_(item_ids), EmailReviewItem.user_id == user_id
    ).all()

    dismissed = 0
    now = datetime.utcnow()
    for item in items:
        if item.resolution is None:
            item.resolution = "dismissed"
            item.resolved_at = now
            dismissed += 1

    db.session.commit()
    return jsonify({"dismissed": dismissed}), 200


def _find_or_create_application(
    user_id, company, role, match_text, candidate_pool, status="applied", date_applied=None, status_email_at=None
):
    # Idempotent against an existing same-company + same-role/requisition
    # application - resolving a duplicate suggestion links to the existing
    # application instead of creating another row.
    same_company = [a for a in candidate_pool if _normalize_company(a.company) == _normalize_company(company)]
    if same_company:
        matched_app, outcome = _match_role(match_text, same_company)
        if outcome == "matched":
            return matched_app, False

    application = Application(
        user_id=user_id,
        company=company,
        role_title=role or "Unknown",
        status=status,
        date_applied=date_applied,
        status_email_at=status_email_at,
    )
    db.session.add(application)
    db.session.flush()  # populate application.id for the backfill below
    return application, True


def _assign_one(user_id, item, application_id, apply_status):
    """Shared by the single and bulk assign endpoints. Returns (application,
    error_tuple) - error_tuple is (message, status_code) on failure."""
    if item.resolution is not None:
        # Idempotent against a retried/double-clicked request - return the
        # already-resolved state rather than reapplying or erroring.
        application = (
            db.session.get(Application, item.selected_application_id) if item.selected_application_id else None
        )
        return application, None

    application = Application.query.filter_by(id=application_id, user_id=user_id).first()
    if not application:
        return None, ("Application not found", 404)

    candidate_ids = item.candidate_application_ids or []
    if candidate_ids and application_id not in candidate_ids:
        return None, ("Selected application is not one of the candidates for this review item", 400)

    if (
        apply_status
        and item.suggested_status
        and application.status not in ("offer", "rejected")
        and STATUS_RANK[item.suggested_status] >= STATUS_RANK[application.status]
        and item.suggested_status != application.status
    ):
        application.status = item.suggested_status
        application.sync_updated_at = datetime.utcnow()
        if item.email_at:
            application.status_email_at = item.email_at
    if item.suggested_status == "applied" and item.email_at and application.date_applied is None:
        application.date_applied = item.email_at.date()

    # Backfill so thread-id matching can find this application for any later
    # reply in the same thread (rejection, interview invite, etc.) instead
    # of leaving company+role to disambiguate all over again.
    ProcessedEmail.query.filter_by(user_id=user_id, gmail_message_id=item.gmail_message_id).update(
        {"application_id": application.id}
    )

    item.selected_application_id = application.id
    item.resolution = "resolved"
    item.resolved_at = datetime.utcnow()
    return application, None


@gmail_bp.route("/review-items/<int:item_id>/assign", methods=["POST"])
@jwt_required()
def assign_review_item(item_id):
    user_id = _current_user_id()
    item = _get_owned_review_item(item_id)
    if not item:
        return jsonify({"error": "Review item not found"}), 404

    data = request.get_json(silent=True) or {}
    application_id = data.get("application_id")
    apply_status = bool(data.get("apply_status"))

    if item.resolution is None and not isinstance(application_id, int):
        return jsonify({"error": "application_id is required"}), 400

    application, error = _assign_one(user_id, item, application_id, apply_status)
    if error:
        message, code = error
        return jsonify({"error": message}), code

    db.session.commit()
    return jsonify({"review_item": item.to_dict(), "application": application.to_dict() if application else None}), 200


@gmail_bp.route("/review-items/bulk-assign", methods=["POST"])
@jwt_required()
def bulk_assign_review_items():
    data = request.get_json(silent=True) or {}
    item_ids = data.get("item_ids")
    application_id = data.get("application_id")
    apply_status = bool(data.get("apply_status"))

    if not isinstance(item_ids, list) or not item_ids:
        return jsonify({"error": "item_ids must be a non-empty list"}), 400
    if not isinstance(application_id, int):
        return jsonify({"error": "application_id is required"}), 400

    user_id = _current_user_id()
    items = EmailReviewItem.query.filter(
        EmailReviewItem.id.in_(item_ids), EmailReviewItem.user_id == user_id
    ).all()

    assigned = 0
    skipped_ids = []
    for item in items:
        application, error = _assign_one(user_id, item, application_id, apply_status)
        if error:
            skipped_ids.append(item.id)
            continue
        assigned += 1

    found_ids = {item.id for item in items}
    skipped_ids.extend(i for i in item_ids if i not in found_ids)

    db.session.commit()
    return jsonify({"assigned": assigned, "skipped_ids": skipped_ids}), 200


@gmail_bp.route("/review-items/<int:item_id>/create-application", methods=["POST"])
@jwt_required()
def create_application_from_review_item(item_id):
    item = _get_owned_review_item(item_id)
    if not item:
        return jsonify({"error": "Review item not found"}), 404
    if item.kind != "new_application" or not item.suggested_company:
        return jsonify({"error": "This review item has no suggested application to create"}), 400

    user_id = _current_user_id()

    if item.resolution is not None:
        # Idempotent against a retried/double-clicked request - don't
        # re-run dedupe against possibly-different edited values once this
        # item has already been resolved.
        application = (
            db.session.get(Application, item.selected_application_id) if item.selected_application_id else None
        )
        return jsonify(
            {"application": application.to_dict() if application else None, "review_item": item.to_dict()}
        ), 201

    data = request.get_json(silent=True) or {}
    company = (data.get("company") or item.suggested_company or "").strip()
    role = (data.get("role") or item.suggested_role or "").strip() or None
    status = data.get("status") or item.suggested_status or "applied"
    if status not in VALID_STATUSES:
        return jsonify({"error": f"status must be one of {sorted(VALID_STATUSES)}"}), 400

    date_applied = _derive_date_applied(status, item.email_at)
    if data.get("date_applied"):
        try:
            date_applied = _parse_date(data["date_applied"])
        except ValueError:
            return jsonify({"error": "date_applied must be YYYY-MM-DD"}), 400

    existing_apps = Application.query.filter_by(user_id=user_id).all()
    match_text = f"{item.subject or ''} {item.snippet or ''} {role or ''}"
    application, _created = _find_or_create_application(
        user_id, company, role, match_text, existing_apps,
        status=status, date_applied=date_applied, status_email_at=item.email_at,
    )

    # Backfill so thread-id matching can find this application for any later
    # reply in the same thread (rejection, interview invite, etc.) instead
    # of leaving company+role to disambiguate all over again.
    ProcessedEmail.query.filter_by(user_id=user_id, gmail_message_id=item.gmail_message_id).update(
        {"application_id": application.id}
    )

    item.selected_application_id = application.id
    item.resolution = "resolved"
    item.resolved_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"application": application.to_dict(), "review_item": item.to_dict()}), 201


@gmail_bp.route("/review-items/bulk-create-applications", methods=["POST"])
@jwt_required()
def bulk_create_applications_from_review_items():
    data = request.get_json(silent=True) or {}
    item_ids = data.get("item_ids")
    if not isinstance(item_ids, list) or not item_ids:
        return jsonify({"error": "item_ids must be a non-empty list"}), 400

    user_id = _current_user_id()
    items_by_id = {
        item.id: item
        for item in EmailReviewItem.query.filter(
            EmailReviewItem.id.in_(item_ids), EmailReviewItem.user_id == user_id
        ).all()
    }

    existing_apps = Application.query.filter_by(user_id=user_id).all()

    created = 0
    skipped_ids = []

    for item_id in item_ids:
        item = items_by_id.get(item_id)
        if not item or item.kind != "new_application" or not item.suggested_company:
            skipped_ids.append(item_id)
            continue

        if item.resolution is not None:
            # Already resolved (earlier call, or part of a retried batch) -
            # don't recreate or re-dedupe.
            continue

        match_text = f"{item.subject or ''} {item.snippet or ''} {item.suggested_role or ''}"
        status = item.suggested_status or "applied"
        # existing_apps also catches duplicate suggestions created earlier
        # in this same bulk request, since newly-created ones get appended
        # to the same pool below.
        application, was_created = _find_or_create_application(
            user_id,
            item.suggested_company,
            item.suggested_role,
            match_text,
            existing_apps,
            status=status,
            date_applied=_derive_date_applied(status, item.email_at),
            status_email_at=item.email_at,
        )
        if was_created:
            existing_apps.append(application)
            created += 1

        ProcessedEmail.query.filter_by(user_id=user_id, gmail_message_id=item.gmail_message_id).update(
            {"application_id": application.id}
        )

        item.selected_application_id = application.id
        item.resolution = "resolved"
        item.resolved_at = datetime.utcnow()

    db.session.commit()
    return jsonify({"created": created, "skipped_ids": skipped_ids}), 200
