from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import text

from app import db as _db
from app.crypto import encrypt_token
from app.email_classifier import EmailResult
from app.gmail_client import GmailReauthRequired
from app.models import Application, EmailReviewItem, ProcessedEmail, User


@pytest.fixture
def gmail_env(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture
def gmail_connected_user(app, user, gmail_env):
    with app.app_context():
        u = _db.session.get(User, user)
        u.gmail_connected = True
        u.gmail_refresh_token_enc = encrypt_token("raw-refresh-token")
        _db.session.commit()
    return user


# ---------- /sync ----------


def test_sync_requires_gmail_connected(client, auth_headers):
    resp = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp.status_code == 400


def test_sync_requires_auth(client):
    resp = client.post("/api/gmail/sync")
    assert resp.status_code == 401


def test_sync_reauth_required_disconnects_user(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", side_effect=GmailReauthRequired()):
        resp = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp.status_code == 400
    with app.app_context():
        u = _db.session.get(User, gmail_connected_user)
        assert u.gmail_connected is False
        assert u.gmail_refresh_token_enc is None


def test_sync_updates_application_on_confident_pattern_match(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Acme Corp interview",
            "sender": "hr@acme.com",
            "snippet": "We'd like to schedule an interview with you for the role.",
        },
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 1
    assert len(data["updated"]) == 1
    assert data["updated"][0]["status"] == "interviewing"

    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "interviewing"
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1


def test_sync_fills_in_unknown_role_when_classifier_provides_one(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Noom", role_title="Unknown", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Your Noom interview",
            "sender": "no-reply@noom.com",
            "snippet": "interview",
            "body": "We'd like to schedule an interview for the Backend Engineer role at Noom.",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=app_id,
            status="interviewing",
            confident=True,
            reason="interview invite naming the role",
            suggested_role="Backend Engineer",
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data["updated"]) == 1

    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.role_title == "Backend Engineer"
        assert appn.status == "interviewing"


def test_sync_blocks_backward_status_even_if_result_suggests_it(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(
            user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="interviewing"
        )
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={"id": "msg1", "subject": "Acme Corp", "sender": "hr@acme.com", "snippet": "thanks for applying"},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app_id, status="applied", confident=True, reason="forced for test"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.get_json()["updated"] == []
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "interviewing"


def test_sync_never_touches_terminal_status(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="rejected")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={"id": "msg1", "subject": "Acme Corp", "sender": "hr@acme.com", "snippet": "whatever"},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app_id, status="offer", confident=True, reason="forced for test"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "rejected"


def test_sync_creates_review_item_when_not_confident(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={"id": "msg1", "subject": "Random", "sender": "x@y.com", "snippet": "ambiguous content"},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=None, status=None, confident=False, reason="genuinely unsure"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.get_json()["needs_review"] == 1
    with app.app_context():
        items = EmailReviewItem.query.filter_by(gmail_message_id="msg1").all()
        assert len(items) == 1
        assert items[0].reason == "genuinely unsure"


def test_sync_skips_silently_when_confidently_unrelated(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={"id": "msg1", "subject": "Your receipt", "sender": "no-reply@store.com", "snippet": "shipped"},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=None, status=None, confident=True, reason="not job related"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["needs_review"] == 0
    assert data["skipped"] == 1
    with app.app_context():
        assert EmailReviewItem.query.count() == 0
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1


def test_sync_skips_marketing_with_list_unsubscribe_from_non_ats_sender(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Find your next opportunity with us",
            "sender": "no.reply@email.roberthalf.com",
            "snippet": "new jobs for you",
            "body": "new jobs for you",
            "list_unsubscribe": "<mailto:unsub@email.roberthalf.com>",
        },
    ), patch("app.gmail.analyze_email") as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["skipped"] == 1
    assert data["needs_review"] == 0
    mock_analyze.assert_not_called()
    with app.app_context():
        assert EmailReviewItem.query.count() == 0
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1


def test_sync_does_not_header_skip_ats_sender_even_with_list_unsubscribe(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Thank you for applying to Acme",
            "sender": "no-reply@us.greenhouse-mail.io",
            "snippet": "received",
            "body": "received",
            "list_unsubscribe": "<mailto:unsub@greenhouse-mail.io>",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status=None,
            confident=False,
            reason="new application to Acme",
            suggested_company="Acme",
            suggested_role="Engineer",
        ),
    ) as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    mock_analyze.assert_called_once()


def test_sync_dedups_already_processed_messages(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        _db.session.add(ProcessedEmail(user_id=gmail_connected_user, gmail_message_id="msg1"))
        _db.session.commit()

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary", return_value={
            "id": "msg1", "subject": "s", "sender": "a@b.com", "snippet": "s", "body": "b", "email_at": None,
        }
    ) as mock_get:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    # msg1 is already processed, so the main discovery loop never touches
    # it again - the single call below is the email_at backfill pass, not
    # a reclassification.
    assert resp.get_json()["scanned"] == 1
    mock_get.assert_called_once_with("fake-access-token", "msg1")


# ---------- /review-items ----------


def test_list_review_items(client, app, user, auth_headers):
    with app.app_context():
        _db.session.add(
            EmailReviewItem(
                user_id=user, gmail_message_id="m1", subject="Subj", snippet="Snip", sender="a@b.com", reason="unsure"
            )
        )
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp.status_code == 200
    items = resp.get_json()
    assert len(items) == 1
    assert items[0]["reason"] == "unsure"


def test_dismiss_review_item(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/dismiss", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.get_json()["resolution"] == "dismissed"

    resp2 = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp2.get_json() == []


def test_resolve_review_item(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/resolve", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.get_json()["resolution"] == "resolved"


def test_cannot_dismiss_other_users_review_item(client, app, user, other_auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/dismiss", headers=other_auth_headers)
    assert resp.status_code == 404


def test_review_items_require_auth(client):
    resp = client.get("/api/gmail/review-items")
    assert resp.status_code == 401


def test_create_application_from_review_item(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Thanks for applying to Stripe!",
            reason="confirms a new application, not on file",
            kind="new_application",
            suggested_company="Stripe",
            suggested_role="Software Engineer, New Grad",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["application"]["company"] == "Stripe"
    assert data["application"]["role_title"] == "Software Engineer, New Grad"
    assert data["application"]["status"] == "applied"
    assert data["review_item"]["resolution"] == "resolved"

    with app.app_context():
        apps = Application.query.filter_by(user_id=user, company="Stripe").all()
        assert len(apps) == 1


def test_create_application_from_review_item_backfills_processed_email(client, app, user, auth_headers):
    with app.app_context():
        _db.session.add(ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="thread-stripe"))
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Thanks for applying to Stripe!",
            reason="confirms a new application, not on file",
            kind="new_application",
            suggested_company="Stripe",
            suggested_role="Software Engineer, New Grad",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201
    app_id = resp.get_json()["application"]["id"]

    with app.app_context():
        pe = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        assert pe.application_id == app_id


def test_create_application_from_review_item_is_idempotent_against_existing(client, app, user, auth_headers):
    # An application for this exact company + role is already on file -
    # resolving the suggestion must link to it, never create a duplicate.
    with app.app_context():
        existing = Application(user_id=user, company="Stripe", role_title="Software Engineer, New Grad", status="applied")
        _db.session.add(existing)
        _db.session.add(ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="thread-stripe"))
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Thanks for applying to Stripe!",
            reason="confirms a new application, not on file",
            kind="new_application",
            suggested_company="Stripe",
            suggested_role="Software Engineer, New Grad",
        )
        _db.session.add(item)
        _db.session.commit()
        existing_id, item_id = existing.id, item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201
    assert resp.get_json()["application"]["id"] == existing_id

    with app.app_context():
        apps = Application.query.filter_by(user_id=user, company="Stripe").all()
        assert len(apps) == 1
        pe = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        assert pe.application_id == existing_id


def test_create_application_falls_back_to_unknown_role(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="confirms a new application, role not stated",
            kind="new_application",
            suggested_company="Noom",
            suggested_role=None,
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201
    assert resp.get_json()["application"]["role_title"] == "Unknown"


def test_create_application_rejects_ambiguous_review_item(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 400


def test_cannot_create_application_from_other_users_review_item(client, app, user, other_auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="confirms a new application",
            kind="new_application",
            suggested_company="Stripe",
            suggested_role="SWE",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=other_auth_headers)
    assert resp.status_code == 404


def test_create_application_requires_auth(client):
    resp = client.post("/api/gmail/review-items/1/create-application")
    assert resp.status_code == 401


def test_sync_creates_review_item_with_new_application_kind(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Thanks for applying to Stripe!",
            "sender": "no-reply@stripe.com",
            "snippet": "received",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status=None,
            confident=False,
            reason="confirms a new application to Stripe, not on file",
            suggested_company="Stripe",
            suggested_role="Software Engineer, New Grad",
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.get_json()["needs_review"] == 1

    with app.app_context():
        item = EmailReviewItem.query.filter_by(gmail_message_id="msg1").first()
        assert item.kind == "new_application"
        assert item.suggested_company == "Stripe"
        assert item.suggested_role == "Software Engineer, New Grad"


def test_sync_persists_thread_id(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-abc",
            "subject": "Random",
            "sender": "x@y.com",
            "snippet": "hmm",
            "body": "hmm",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=None, status=None, confident=True, reason="unrelated"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        pe = ProcessedEmail.query.filter_by(gmail_message_id="msg1").first()
        assert pe.thread_id == "thread-abc"


def test_sync_persists_application_id_on_processed_email_for_confident_match(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-abc",
            "subject": "Acme Corp interview",
            "sender": "hr@acme.com",
            "snippet": "interview",
            "body": "interview",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app_id, status="interviewing", confident=True, reason="clear"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        pe = ProcessedEmail.query.filter_by(gmail_message_id="msg1").first()
        assert pe.application_id == app_id


def test_sync_does_not_persist_application_id_when_not_confident(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-abc",
            "subject": "Random",
            "sender": "x@y.com",
            "snippet": "ambiguous",
            "body": "ambiguous",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=None, status=None, confident=False, reason="unsure"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        pe = ProcessedEmail.query.filter_by(gmail_message_id="msg1").first()
        assert pe.application_id is None


def test_sync_narrows_to_thread_linked_application_on_next_email_same_thread(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        appn1 = Application(user_id=gmail_connected_user, company="Citizens", role_title="Teller-50199", status="applied")
        appn2 = Application(user_id=gmail_connected_user, company="Citizens", role_title="Teller-50038", status="applied")
        _db.session.add_all([appn1, appn2])
        _db.session.commit()
        app1_id = appn1.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-citizens",
            "subject": "Citizens confirmation",
            "sender": "citizens@myworkday.com",
            "snippet": "received",
            "body": "received",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app1_id, status=None, confident=True, reason="matched"),
    ):
        resp1 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp1.status_code == 200

    # Capture ids at call time, while the request's session is still bound -
    # the Application objects passed in are detached once the request ends,
    # so reading .id off them afterward would raise DetachedInstanceError.
    captured_ids = []

    def _fake_analyze(email, apps):
        captured_ids.append([a.id for a in apps])
        return EmailResult(application_id=app1_id, status="interviewing", confident=True, reason="matched")

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg2"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg2",
            "thread_id": "thread-citizens",
            "subject": "Citizens interview",
            "sender": "noreply@mail.modernhire.com",
            "snippet": "interview",
            "body": "interview",
        },
    ), patch("app.gmail.analyze_email", side_effect=_fake_analyze):
        resp2 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp2.status_code == 200

    assert captured_ids == [[app1_id]]


def test_sync_passes_full_applications_when_thread_not_linked(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        appn1 = Application(user_id=gmail_connected_user, company="Acme", role_title="Engineer", status="applied")
        appn2 = Application(user_id=gmail_connected_user, company="Globex", role_title="PM", status="applied")
        _db.session.add_all([appn1, appn2])
        _db.session.commit()

    captured_counts = []

    def _fake_analyze(email, apps):
        captured_counts.append(len(apps))
        return EmailResult(application_id=None, status=None, confident=False, reason="unsure")

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-new",
            "subject": "Update",
            "sender": "hr@acme.com",
            "snippet": "update",
            "body": "update",
        },
    ), patch("app.gmail.analyze_email", side_effect=_fake_analyze):
        resp = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp.status_code == 200

    assert captured_counts == [2]


def test_sync_does_not_narrow_when_thread_linked_to_multiple_applications(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        appn1 = Application(user_id=gmail_connected_user, company="Acme", role_title="Engineer", status="applied")
        appn2 = Application(user_id=gmail_connected_user, company="Globex", role_title="PM", status="applied")
        _db.session.add_all([appn1, appn2])
        _db.session.commit()
        app1_id, app2_id = appn1.id, appn2.id

        # Same thread already linked to two distinct applications (an
        # unusual state, but the code must not guess which one wins).
        _db.session.add_all(
            [
                ProcessedEmail(
                    user_id=gmail_connected_user, gmail_message_id="m0", thread_id="thread-conflict",
                    application_id=app1_id,
                ),
                ProcessedEmail(
                    user_id=gmail_connected_user, gmail_message_id="m1", thread_id="thread-conflict",
                    application_id=app2_id,
                ),
            ]
        )
        _db.session.commit()

    captured_counts = []

    def _fake_analyze(email, apps):
        captured_counts.append(len(apps))
        return EmailResult(application_id=None, status=None, confident=False, reason="unsure")

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg2"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg2",
            "thread_id": "thread-conflict",
            "subject": "Update",
            "sender": "hr@acme.com",
            "snippet": "update",
            "body": "update",
        },
    ), patch("app.gmail.analyze_email", side_effect=_fake_analyze):
        resp = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp.status_code == 200

    assert captured_counts == [2]


def test_sync_auto_creates_application_for_confirmed_new_employer(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-stripe",
            "subject": "Thanks for applying to Stripe!",
            "sender": "no-reply@stripe.com",
            "snippet": "received",
            "body": "received",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status="applied",
            confident=True,
            reason="confirmation",
            suggested_company="Stripe",
            suggested_role="Software Engineer",
            auto_create=True,
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data["updated"]) == 1
    assert data["updated"][0]["company"] == "Stripe"
    assert data["updated"][0]["status"] == "applied"
    app_id = data["updated"][0]["application_id"]

    with app.app_context():
        created = _db.session.get(Application, app_id)
        assert created.company == "Stripe"
        assert created.role_title == "Software Engineer"
        assert created.status == "applied"
        assert created.sync_updated_at is not None

        pe = ProcessedEmail.query.filter_by(gmail_message_id="msg1").first()
        assert pe.application_id == app_id


def test_repeating_sync_does_not_duplicate_auto_created_application(
    client, app, gmail_connected_user, auth_headers
):
    fake_result = EmailResult(
        application_id=None,
        status="applied",
        confident=True,
        reason="confirmation",
        suggested_company="Stripe",
        suggested_role="Software Engineer",
        auto_create=True,
    )

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "thread_id": "thread-stripe",
            "subject": "Thanks for applying to Stripe!",
            "sender": "no-reply@stripe.com",
            "snippet": "received",
            "body": "received",
        },
    ), patch("app.gmail.analyze_email", return_value=fake_result):
        resp1 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp1.status_code == 200

    # A second sync with a DIFFERENT message - simulating a retried or
    # duplicate notification - but the same auto-create decision for the
    # same company. Must link to the application already created, not
    # create a second one.
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg2"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg2",
            "thread_id": "thread-stripe",
            "subject": "Thanks for applying to Stripe!",
            "sender": "no-reply@stripe.com",
            "snippet": "received",
            "body": "received",
        },
    ), patch("app.gmail.analyze_email", return_value=fake_result):
        resp2 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp2.status_code == 200

    with app.app_context():
        apps = Application.query.filter_by(user_id=gmail_connected_user, company="Stripe").all()
        assert len(apps) == 1

        pe1 = ProcessedEmail.query.filter_by(gmail_message_id="msg1").first()
        pe2 = ProcessedEmail.query.filter_by(gmail_message_id="msg2").first()
        assert pe1.application_id == apps[0].id
        assert pe2.application_id == apps[0].id


def test_sync_sets_sync_updated_at_on_status_update(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Acme Corp interview",
            "sender": "hr@acme.com",
            "snippet": "interview",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app_id, status="interviewing", confident=True, reason="clear"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "interviewing"
        assert appn.sync_updated_at is not None


def test_manual_status_edit_clears_sync_updated_at(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(user_id=gmail_connected_user, company="Acme Corp", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={"id": "msg1", "subject": "Acme Corp interview", "sender": "hr@acme.com", "snippet": "interview"},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=app_id, status="interviewing", confident=True, reason="clear"),
    ):
        client.post("/api/gmail/sync", headers=auth_headers)

    with app.app_context():
        assert _db.session.get(Application, app_id).sync_updated_at is not None

    resp = client.put(
        f"/api/applications/{app_id}",
        headers=auth_headers,
        json={"status": "offer"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["sync_updated_at"] is None

    with app.app_context():
        assert _db.session.get(Application, app_id).sync_updated_at is None


# ---------- bulk-create-applications ----------


def test_bulk_create_applications_mixed_valid_and_invalid_ids(client, app, user, auth_headers):
    with app.app_context():
        good1 = EmailReviewItem(
            user_id=user, gmail_message_id="m1", reason="new app", kind="new_application",
            suggested_company="Stripe", suggested_role="SWE",
        )
        good2 = EmailReviewItem(
            user_id=user, gmail_message_id="m2", reason="new app", kind="new_application",
            suggested_company="Noom", suggested_role="Backend Engineer",
        )
        ambiguous = EmailReviewItem(user_id=user, gmail_message_id="m3", reason="unsure")
        other_users_item = EmailReviewItem(
            user_id=user, gmail_message_id="m4", reason="new app", kind="new_application",
            suggested_company="Globex", suggested_role="PM",
        )
        _db.session.add_all([good1, good2, ambiguous, other_users_item])
        _db.session.commit()
        good1_id, good2_id, ambiguous_id, other_item_id = good1.id, good2.id, ambiguous.id, other_users_item.id

    nonexistent_id = other_item_id + 9999

    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications",
        headers=auth_headers,
        json={"item_ids": [good1_id, good2_id, ambiguous_id, nonexistent_id]},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["created"] == 2
    assert sorted(data["skipped_ids"]) == sorted([ambiguous_id, nonexistent_id])

    with app.app_context():
        companies = {a.company for a in Application.query.filter_by(user_id=user).all()}
        assert companies == {"Stripe", "Noom"}
        assert _db.session.get(EmailReviewItem, good1_id).resolution == "resolved"
        assert _db.session.get(EmailReviewItem, good2_id).resolution == "resolved"
        assert _db.session.get(EmailReviewItem, ambiguous_id).resolution is None


def test_bulk_create_applications_backfills_processed_email(client, app, user, auth_headers):
    with app.app_context():
        _db.session.add_all(
            [
                ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="thread-stripe"),
                ProcessedEmail(user_id=user, gmail_message_id="m2", thread_id="thread-noom"),
            ]
        )
        good1 = EmailReviewItem(
            user_id=user, gmail_message_id="m1", reason="new app", kind="new_application",
            suggested_company="Stripe", suggested_role="SWE",
        )
        good2 = EmailReviewItem(
            user_id=user, gmail_message_id="m2", reason="new app", kind="new_application",
            suggested_company="Noom", suggested_role="Backend Engineer",
        )
        _db.session.add_all([good1, good2])
        _db.session.commit()
        good1_id, good2_id = good1.id, good2.id

    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications",
        headers=auth_headers,
        json={"item_ids": [good1_id, good2_id]},
    )
    assert resp.status_code == 200

    with app.app_context():
        apps_by_company = {a.company: a.id for a in Application.query.filter_by(user_id=user).all()}
        pe1 = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        pe2 = ProcessedEmail.query.filter_by(gmail_message_id="m2").first()
        assert pe1.application_id == apps_by_company["Stripe"]
        assert pe2.application_id == apps_by_company["Noom"]


def test_bulk_create_applications_idempotent_against_existing_and_duplicate_suggestions(
    client, app, user, auth_headers
):
    # item1 duplicates an application already on file; item2 and item3
    # both suggest the exact same new company+role within the same
    # request. Neither case should produce a duplicate Application row.
    with app.app_context():
        existing = Application(user_id=user, company="Stripe", role_title="SWE", status="applied")
        _db.session.add(existing)
        _db.session.add_all(
            [
                ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="t1"),
                ProcessedEmail(user_id=user, gmail_message_id="m2", thread_id="t2"),
                ProcessedEmail(user_id=user, gmail_message_id="m3", thread_id="t3"),
            ]
        )
        item1 = EmailReviewItem(
            user_id=user, gmail_message_id="m1", reason="new app", kind="new_application",
            suggested_company="Stripe", suggested_role="SWE",
        )
        item2 = EmailReviewItem(
            user_id=user, gmail_message_id="m2", reason="new app", kind="new_application",
            suggested_company="Noom", suggested_role="Backend Engineer",
        )
        item3 = EmailReviewItem(
            user_id=user, gmail_message_id="m3", reason="new app", kind="new_application",
            suggested_company="Noom", suggested_role="Backend Engineer",
        )
        _db.session.add_all([item1, item2, item3])
        _db.session.commit()
        existing_id = existing.id
        item_ids = [item1.id, item2.id, item3.id]

    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications",
        headers=auth_headers,
        json={"item_ids": item_ids},
    )
    assert resp.status_code == 200
    assert resp.get_json()["created"] == 1  # only Noom is genuinely new

    with app.app_context():
        stripe_apps = Application.query.filter_by(user_id=user, company="Stripe").all()
        noom_apps = Application.query.filter_by(user_id=user, company="Noom").all()
        assert len(stripe_apps) == 1
        assert len(noom_apps) == 1

        pe1 = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        pe2 = ProcessedEmail.query.filter_by(gmail_message_id="m2").first()
        pe3 = ProcessedEmail.query.filter_by(gmail_message_id="m3").first()
        assert pe1.application_id == existing_id
        assert pe2.application_id == noom_apps[0].id
        assert pe3.application_id == noom_apps[0].id


def test_bulk_create_applications_cannot_touch_other_users_items(client, app, user, other_auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user, gmail_message_id="m1", reason="new app", kind="new_application",
            suggested_company="Stripe", suggested_role="SWE",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications",
        headers=other_auth_headers,
        json={"item_ids": [item_id]},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["created"] == 0
    assert data["skipped_ids"] == [item_id]

    with app.app_context():
        assert _db.session.get(EmailReviewItem, item_id).resolution is None


def test_bulk_create_applications_requires_auth(client):
    resp = client.post("/api/gmail/review-items/bulk-create-applications", json={"item_ids": [1]})
    assert resp.status_code == 401


def test_bulk_create_applications_requires_item_ids(client, auth_headers):
    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications", headers=auth_headers, json={}
    )
    assert resp.status_code == 400


# ---------- processed_email.application_id FK behavior ----------


def test_deleting_application_sets_processed_email_application_id_null(app, user):
    with app.app_context():
        _db.session.execute(text("PRAGMA foreign_keys=ON"))

        appn = Application(user_id=user, company="Acme", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

        pe = ProcessedEmail(user_id=user, gmail_message_id="m1", application_id=app_id)
        _db.session.add(pe)
        _db.session.commit()
        pe_id = pe.id

        _db.session.delete(appn)
        _db.session.commit()

        refreshed = _db.session.get(ProcessedEmail, pe_id)
        assert refreshed.application_id is None


# ---------- Phase 4: review-item context plumbing ----------


def test_sync_persists_candidates_status_reason_thread_on_ambiguous_item(
    client, app, gmail_connected_user, auth_headers
):
    with app.app_context():
        app1 = Application(user_id=gmail_connected_user, company="Globex", role_title="Engineer", status="applied")
        app2 = Application(user_id=gmail_connected_user, company="Globex", role_title="Designer", status="applied")
        _db.session.add_all([app1, app2])
        _db.session.commit()
        app1_id, app2_id = app1.id, app2.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Globex update",
            "sender": "hr@globex.com",
            "snippet": "update",
            "body": "update",
            "thread_id": "thread-globex",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status=None,
            confident=False,
            reason="ambiguous which Globex role this is about",
            candidate_application_ids=[app1_id, app2_id],
            suggested_status="applied",
            reason_code="ambiguous_company_match",
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        item = EmailReviewItem.query.filter_by(gmail_message_id="msg1").first()
        assert set(item.candidate_application_ids) == {app1_id, app2_id}
        assert item.suggested_status == "applied"
        assert item.reason_code == "ambiguous_company_match"
        assert item.thread_id == "thread-globex"


def test_sync_review_item_creation_is_idempotent_against_existing(
    client, app, gmail_connected_user, auth_headers
):
    # Simulates a race/retry where a review item already exists for this
    # message - sync must not create a second row or raise, even though
    # ProcessedEmail hasn't been written for it yet either.
    with app.app_context():
        _db.session.add(
            EmailReviewItem(user_id=gmail_connected_user, gmail_message_id="msg1", reason="already queued")
        )
        _db.session.commit()

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg1",
            "subject": "Globex update",
            "sender": "hr@globex.com",
            "snippet": "update",
            "body": "update",
        },
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(application_id=None, status=None, confident=False, reason="still unsure"),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        items = EmailReviewItem.query.filter_by(gmail_message_id="msg1").all()
        assert len(items) == 1
        assert items[0].reason == "already queued"


def test_assign_applies_forward_status_and_backfills_processed_email(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.add(ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="t1"))
        _db.session.commit()
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[appn.id],
            suggested_status="interviewing",
        )
        _db.session.add(item)
        _db.session.commit()
        app_id, item_id = appn.id, item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id, "apply_status": True},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["application"]["status"] == "interviewing"
    assert data["review_item"]["resolution"] == "resolved"
    assert data["review_item"]["selected_application_id"] == app_id

    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "interviewing"
        assert appn.sync_updated_at is not None
        pe = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        assert pe.application_id == app_id


def test_assign_same_status_is_noop(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[appn.id],
            suggested_status="applied",
        )
        _db.session.add(item)
        _db.session.commit()
        app_id, item_id = appn.id, item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id, "apply_status": True},
    )
    assert resp.status_code == 200
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "applied"
        assert appn.sync_updated_at is None


def test_assign_cannot_move_terminal_application_backward(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Globex", role_title="Engineer", status="rejected")
        _db.session.add(appn)
        _db.session.commit()
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[appn.id],
            suggested_status="interviewing",
        )
        _db.session.add(item)
        _db.session.commit()
        app_id, item_id = appn.id, item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id, "apply_status": True},
    )
    assert resp.status_code == 200
    assert resp.get_json()["review_item"]["resolution"] == "resolved"
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "rejected"
        assert appn.sync_updated_at is None


def test_assign_rejects_another_users_review_item(client, app, user, other_user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=other_user, gmail_message_id="m1", reason="ambiguous")
        appn = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        _db.session.add_all([item, appn])
        _db.session.commit()
        item_id, app_id = item.id, appn.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id},
    )
    assert resp.status_code == 404


def test_assign_rejects_another_users_application(client, app, user, other_user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="ambiguous")
        other_app = Application(user_id=other_user, company="Globex", role_title="Engineer", status="applied")
        _db.session.add_all([item, other_app])
        _db.session.commit()
        item_id, other_app_id = item.id, other_app.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": other_app_id},
    )
    assert resp.status_code == 404


def test_assign_rejects_application_outside_candidate_list(client, app, user, auth_headers):
    with app.app_context():
        candidate_app = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        other_app = Application(user_id=user, company="Initrode", role_title="Analyst", status="applied")
        _db.session.add_all([candidate_app, other_app])
        _db.session.commit()
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[candidate_app.id],
        )
        _db.session.add(item)
        _db.session.commit()
        item_id, other_app_id = item.id, other_app.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": other_app_id},
    )
    assert resp.status_code == 400


def test_assign_old_item_with_no_candidates_allows_any_owned_application(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Initrode", role_title="Analyst", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        # Pre-migration-style item: no candidates were ever populated.
        item = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        _db.session.add(item)
        _db.session.commit()
        app_id, item_id = appn.id, item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id},
    )
    assert resp.status_code == 200
    assert resp.get_json()["review_item"]["selected_application_id"] == app_id


def test_assign_retry_is_idempotent(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        other_app = Application(user_id=user, company="Initrode", role_title="Analyst", status="applied")
        _db.session.add_all([appn, other_app])
        _db.session.add(ProcessedEmail(user_id=user, gmail_message_id="m1", thread_id="t1"))
        _db.session.commit()
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[],
            suggested_status="interviewing",
        )
        _db.session.add(item)
        _db.session.commit()
        app_id, other_app_id, item_id = appn.id, other_app.id, item.id

    resp1 = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": app_id, "apply_status": True},
    )
    assert resp1.status_code == 200
    assert resp1.get_json()["application"]["status"] == "interviewing"

    # Retry/double-click with a DIFFERENT application_id - must not reapply,
    # move the assignment, change status, or re-link the processed-email
    # thread, since the item is already resolved. It must keep the FIRST
    # resolution across every one of those dimensions.
    resp2 = client.post(
        f"/api/gmail/review-items/{item_id}/assign",
        headers=auth_headers,
        json={"application_id": other_app_id, "apply_status": True},
    )
    assert resp2.status_code == 200
    assert resp2.get_json()["application"]["id"] == app_id
    assert resp2.get_json()["review_item"]["selected_application_id"] == app_id

    with app.app_context():
        other = _db.session.get(Application, other_app_id)
        assert other.status == "applied"  # untouched by the retried request
        item = _db.session.get(EmailReviewItem, item_id)
        assert item.selected_application_id == app_id
        pe = ProcessedEmail.query.filter_by(gmail_message_id="m1").first()
        assert pe.application_id == app_id  # thread link still points at the first resolution, not the retry


def test_assign_requires_auth(client):
    resp = client.post("/api/gmail/review-items/1/assign", json={"application_id": 1})
    assert resp.status_code == 401


def test_create_application_uses_suggested_status_instead_of_always_applied(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="interview invite, employer not on file",
            kind="new_application",
            suggested_company="Initrode",
            suggested_role="Analyst",
            suggested_status="interviewing",
            reason_code="unknown_application",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201
    assert resp.get_json()["application"]["status"] == "interviewing"


def test_create_application_accepts_edited_company_role_status(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="new app",
            kind="new_application",
            suggested_company="Initrode",
            suggested_role="Analyst",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/create-application",
        headers=auth_headers,
        json={"company": "Initrode Inc", "role": "Senior Analyst", "status": "offer"},
    )
    assert resp.status_code == 201
    data = resp.get_json()["application"]
    assert data["company"] == "Initrode Inc"
    assert data["role_title"] == "Senior Analyst"
    assert data["status"] == "offer"


def test_create_application_rejects_invalid_status(client, app, user, auth_headers):
    with app.app_context():
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="new app",
            kind="new_application",
            suggested_company="Initrode",
            suggested_role="Analyst",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(
        f"/api/gmail/review-items/{item_id}/create-application",
        headers=auth_headers,
        json={"status": "ghosted"},
    )
    assert resp.status_code == 400


def test_create_application_terminal_reapplication_does_not_reopen_or_move_backward(
    client, app, user, auth_headers
):
    # _find_or_create_application's dedupe can still resolve to the existing
    # terminal record (the role is explicitly named in the match text) -
    # when it does, the endpoint must never write the suggested/edited
    # status onto that terminal application, regardless of what status was
    # requested.
    with app.app_context():
        terminal_app = Application(
            user_id=user, company="Quantum Robotics", role_title="Mechanical Engineer", status="rejected"
        )
        _db.session.add(terminal_app)
        _db.session.commit()
        terminal_id = terminal_app.id

        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Quantum Robotics application",
            snippet="thanks for applying again",
            reason="possible reapplication after terminal",
            kind="new_application",
            suggested_company="Quantum Robotics",
            suggested_role="Mechanical Engineer",
            candidate_application_ids=[terminal_id],
            suggested_status="applied",
            reason_code="terminal_reapplication",
        )
        _db.session.add(item)
        _db.session.commit()
        item_id = item.id

    resp = client.post(f"/api/gmail/review-items/{item_id}/create-application", headers=auth_headers)
    assert resp.status_code == 201

    with app.app_context():
        terminal_app = _db.session.get(Application, terminal_id)
        assert terminal_app.status == "rejected"  # never moved backward/reopened
        all_apps = Application.query.filter_by(user_id=user, company="Quantum Robotics").all()
        assert len(all_apps) == 1  # no duplicate created either


def test_bulk_dismiss_only_affects_owned_unresolved_items(client, app, user, other_user, auth_headers):
    with app.app_context():
        item1 = EmailReviewItem(user_id=user, gmail_message_id="m1", reason="unsure")
        item2 = EmailReviewItem(
            user_id=user,
            gmail_message_id="m2",
            reason="unsure",
            resolution="dismissed",
            resolved_at=datetime.utcnow(),
        )
        item3 = EmailReviewItem(user_id=other_user, gmail_message_id="m3", reason="unsure")
        _db.session.add_all([item1, item2, item3])
        _db.session.commit()
        id1, id2, id3 = item1.id, item2.id, item3.id

    resp = client.post(
        "/api/gmail/review-items/bulk-dismiss",
        headers=auth_headers,
        json={"item_ids": [id1, id2, id3]},
    )
    assert resp.status_code == 200
    assert resp.get_json()["dismissed"] == 1  # only item1 was owned and unresolved

    with app.app_context():
        assert _db.session.get(EmailReviewItem, id1).resolution == "dismissed"
        assert _db.session.get(EmailReviewItem, id3).resolution is None  # other user's item untouched


def test_bulk_dismiss_requires_auth(client):
    resp = client.post("/api/gmail/review-items/bulk-dismiss", json={"item_ids": [1]})
    assert resp.status_code == 401


def test_bulk_dismiss_requires_item_ids(client, auth_headers):
    resp = client.post("/api/gmail/review-items/bulk-dismiss", headers=auth_headers, json={})
    assert resp.status_code == 400


def test_list_review_items_expands_only_owned_candidates_and_filters_deleted(
    client, app, user, other_user, auth_headers
):
    with app.app_context():
        owned_app = Application(user_id=user, company="Globex", role_title="Engineer", status="applied")
        other_users_app = Application(user_id=other_user, company="Umbrella", role_title="Analyst", status="applied")
        deleted_app = Application(user_id=user, company="Initrode", role_title="Clerk", status="applied")
        _db.session.add_all([owned_app, other_users_app, deleted_app])
        _db.session.commit()
        owned_id, other_id, deleted_id = owned_app.id, other_users_app.id, deleted_app.id

        _db.session.delete(deleted_app)
        _db.session.commit()

        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            reason="ambiguous",
            candidate_application_ids=[owned_id, other_id, deleted_id],
        )
        _db.session.add(item)
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp.status_code == 200
    items = resp.get_json()
    assert len(items) == 1
    candidate_ids = {c["id"] for c in items[0]["candidates"]}
    assert candidate_ids == {owned_id}


# ---------- Phase 5: pagination and safety caps ----------


def _plain_email(message_id, sender="hr@acme.com"):
    return {
        "id": message_id,
        "subject": f"Subject {message_id}",
        "sender": sender,
        "snippet": "snippet",
        "body": "body",
    }


def _junk_email(message_id):
    return {
        "id": message_id,
        "subject": "Newsletter",
        "sender": "newsletter@marketing.example.com",
        "snippet": "junk",
        "body": "junk",
        "list_unsubscribe": "<mailto:unsub@marketing.example.com>",
    }


def _platform_email(message_id):
    return {
        "id": message_id,
        "subject": "New jobs for you",
        "sender": "alerts@linkedin.com",
        "snippet": "job alert",
        "body": "job alert",
    }


REVIEW_RESULT = EmailResult(application_id=None, status=None, confident=False, reason="needs a human look")


def test_sync_pages_past_first_50_to_find_older_unprocessed_mail(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", side_effect=[(["msg1"], "token2"), (["msg2"], None)]
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 2
    assert data["candidates_scanned"] == 2
    assert data["needs_review"] == 2
    assert data["has_more"] is False

    with app.app_context():
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg2").count() == 1


def test_sync_list_unsubscribe_junk_does_not_consume_classifier_cap(client, app, gmail_connected_user, auth_headers):
    junk_ids = [f"junk{i}" for i in range(30)]
    all_ids = junk_ids + ["real1"]

    def fake_summary(token, message_id):
        return _junk_email(message_id) if message_id.startswith("junk") else _plain_email(message_id)

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(all_ids, None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=fake_summary
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ) as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 31
    assert data["skipped"] == 30
    assert data["needs_review"] == 1
    assert data["has_more"] is False
    assert mock_analyze.call_count == 1


def test_sync_platform_sender_skips_do_not_consume_classifier_cap(client, app, gmail_connected_user, auth_headers):
    platform_ids = [f"platform{i}" for i in range(25)]
    all_ids = platform_ids + ["real1"]

    def fake_summary(token, message_id):
        return _platform_email(message_id) if message_id.startswith("platform") else _plain_email(message_id)

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(all_ids, None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=fake_summary
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ) as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 26
    assert data["skipped"] == 25
    assert data["needs_review"] == 1
    assert data["has_more"] is False
    assert mock_analyze.call_count == 1


def test_sync_classifier_bound_cap_stops_at_exactly_hundred_and_reports_totals(
    client, app, gmail_connected_user, auth_headers
):
    # Phase 5B: one /sync call is one user click, and the per-click
    # classifier-bound budget is 100 (up from 20) so a real backlog makes
    # meaningful progress without needing a manual re-click every time.
    ids = [f"msg{i}" for i in range(110)]

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(ids, None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ) as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert mock_analyze.call_count == 100
    assert data["scanned"] == 100
    assert data["needs_review"] == 100
    # No suggested_company/candidates on any of these - nothing to group by,
    # so each stays its own singleton group.
    assert data["needs_review_groups"] == 100
    assert data["has_more"] is True


def test_sync_message_fetch_cap_stops_cleanly(client, app, gmail_connected_user, auth_headers):
    ids = [f"msg{i}" for i in range(10)]

    with patch("app.gmail.MESSAGE_FETCH_CAP", 5), patch(
        "app.gmail.refresh_access_token", return_value="fake-access-token"
    ), patch(
        "app.gmail.list_message_ids_page", return_value=(ids, None)
    ) as mock_list, patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ) as mock_get, patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 5
    assert data["has_more"] is True
    assert mock_get.call_count == 5
    assert mock_list.call_count == 1  # fetch cap stopped before another list page was even needed


def test_sync_candidate_scan_cap_stops_cleanly(client, app, gmail_connected_user, auth_headers):
    page1_ids = [f"msg{i}" for i in range(10)]
    page2_ids = [f"msg{i}" for i in range(10, 20)]

    with patch("app.gmail.CANDIDATE_SCAN_CAP", 10), patch(
        "app.gmail.refresh_access_token", return_value="fake-access-token"
    ), patch(
        "app.gmail.list_message_ids_page", side_effect=[(page1_ids, "token2"), (page2_ids, None)]
    ) as mock_list, patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["candidates_scanned"] == 10
    assert data["scanned"] == 10
    assert data["has_more"] is True
    assert mock_list.call_count == 1  # cap hit before page 2 was ever requested


def test_sync_no_next_page_token_ends_normally(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1", "msg2"], None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["has_more"] is False
    assert data["scanned"] == 2


def test_sync_duplicate_ids_across_pages_fetched_and_classified_once(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page",
        side_effect=[(["msg1", "msg2"], "token2"), (["msg2", "msg3"], None)],
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ) as mock_get, patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ) as mock_analyze:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 3  # msg1, msg2, msg3 - msg2 only once despite appearing on both pages
    assert mock_analyze.call_count == 3
    fetched_ids = [call.args[1] for call in mock_get.call_args_list]
    assert sorted(fetched_ids) == ["msg1", "msg2", "msg3"]


def test_sync_never_refetches_already_processed_ids(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        _db.session.add(ProcessedEmail(user_id=gmail_connected_user, gmail_message_id="msg1"))
        _db.session.commit()

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1", "msg2"], None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ) as mock_get, patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    # msg1 is re-fetched once, but only to backfill its missing email_at -
    # it's not reclassified or reprocessed as new mail.
    assert resp.get_json()["scanned"] == 2
    assert mock_get.call_count == 2
    assert mock_get.call_args.args[1] == "msg2"


def test_sync_failed_fetch_remains_unprocessed_and_retryable(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=requests.RequestException("boom")
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scanned"] == 1  # attempt counted
    with app.app_context():
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 0

    # Retry: this time the fetch succeeds, and msg1 is picked up since it
    # was never marked processed.
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp2 = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp2.status_code == 200
    assert resp2.get_json()["needs_review"] == 1
    with app.app_context():
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1


def test_sync_later_page_failure_preserves_earlier_progress_without_duplicates(
    client, app, gmail_connected_user, auth_headers
):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page",
        side_effect=[(["msg1"], "token2"), requests.RequestException("boom")],
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["needs_review"] == 1
    assert data["has_more"] is True
    with app.app_context():
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1

    # Retry: page 1 now returns the same msg1 (already processed, filtered
    # out) followed by a new msg2 on a successful page 2 - no duplicate for
    # msg1, and msg2 gets processed cleanly.
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page",
        side_effect=[(["msg1"], "token2"), (["msg2"], None)],
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", return_value=REVIEW_RESULT
    ):
        resp2 = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp2.status_code == 200
    data2 = resp2.get_json()
    assert data2["needs_review"] == 1  # only msg2 this time
    assert data2["has_more"] is False
    with app.app_context():
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg1").count() == 1  # still just one row
        assert ProcessedEmail.query.filter_by(gmail_message_id="msg2").count() == 1


def test_sync_first_page_failure_with_no_progress_returns_error(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", side_effect=requests.RequestException("boom")
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 502


def test_sync_auto_create_in_earlier_page_matches_later_email_same_sync(
    client, app, gmail_connected_user, auth_headers
):
    def fake_analyze(email, applications):
        if email["id"] == "msg1":
            return EmailResult(
                application_id=None,
                status="applied",
                confident=True,
                reason="new application confirmation",
                suggested_company="NovaCloud",
                suggested_role="Data Analyst",
                auto_create=True,
            )
        # msg2, on page 2: the application auto-created from msg1 (on page
        # 1) must already be in this candidate list for a real classifier
        # to have matched it - this stands in for that match.
        novacloud = next(a for a in applications if a.company == "NovaCloud")
        return EmailResult(
            application_id=novacloud.id,
            status="interviewing",
            confident=True,
            reason="interview invite for the same company/role",
        )

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", side_effect=[(["msg1"], "token2"), (["msg2"], None)]
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid, sender="hr@novacloud.com")
    ), patch(
        "app.gmail.analyze_email", side_effect=fake_analyze
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data["updated"]) == 2

    with app.app_context():
        apps = Application.query.filter_by(user_id=gmail_connected_user, company="NovaCloud").all()
        assert len(apps) == 1  # the second email updated the one auto-created in the first page
        assert apps[0].status == "interviewing"


# ---------- Phase 5B: dates, staleness, grouping, ranking ----------


def test_sync_confirmation_auto_create_uses_email_date_not_sync_date(client, app, gmail_connected_user, auth_headers):
    email_at = datetime(2026, 1, 5, 12, 0, 0)
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={**_plain_email("msg1"), "email_at": email_at},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status="applied",
            confident=True,
            reason="confirmation",
            suggested_company="Initrode",
            suggested_role="Analyst",
            auto_create=True,
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        appn = Application.query.filter_by(user_id=gmail_connected_user, company="Initrode").first()
        assert appn.date_applied == email_at.date()
        assert appn.status_email_at == email_at


def test_sync_unknown_rejection_auto_create_does_not_fake_date_applied(client, app, gmail_connected_user, auth_headers):
    email_at = datetime(2026, 1, 5, 12, 0, 0)
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={**_plain_email("msg1"), "email_at": email_at},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status="rejected",
            confident=True,
            reason="rejection for a role never confirmed as applied",
            suggested_company="Initrode",
            suggested_role="Analyst",
            auto_create=True,
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        appn = Application.query.filter_by(user_id=gmail_connected_user, company="Initrode").first()
        assert appn.status == "rejected"
        assert appn.date_applied is None  # no confirmation was ever seen - null, not the sync date


def test_sync_older_confirmation_later_fills_date_applied(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(
            user_id=gmail_connected_user,
            company="Initrode",
            role_title="Analyst",
            status="interviewing",
            date_applied=None,
            sync_updated_at=datetime(2026, 1, 10),
        )
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    confirmation_email_at = datetime(2025, 12, 1)  # applied well before the interview was even discovered
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={**_plain_email("msg1"), "email_at": confirmation_email_at},
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=app_id,
            status="applied",
            confident=True,
            reason="application-received confirmation",
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.date_applied == confirmation_email_at.date()
        assert appn.status == "interviewing"  # not moved backward by the older "applied" signal


def test_sync_oldest_first_batch_processing_fills_date_from_older_confirmation_before_rejection(
    client, app, gmail_connected_user, auth_headers
):
    # Gmail discovery is newest-first: the rejection (newer, unknown
    # employer) is listed before the applied confirmation (older), both
    # brand new to this sync, for the very same employer+role. Oldest-first
    # processing means the confirmation is applied first - creating the
    # application with its real applied date - and the rejection then
    # correctly updates that same application forward, rather than the
    # rejection creating it first and the older confirmation's applied
    # date being lost once it's (correctly) recognized as stale.
    def fake_analyze(email, applications):
        if email["id"] == "msg_rejection":
            same = [a for a in applications if a.company == "Globex"]
            if same:
                return EmailResult(application_id=same[0].id, status="rejected", confident=True, reason="rejected")
            return EmailResult(
                application_id=None,
                status="rejected",
                confident=True,
                reason="rejected, unknown employer",
                suggested_company="Globex",
                suggested_role="Analyst",
                auto_create=True,
            )
        return EmailResult(
            application_id=None,
            status="applied",
            confident=True,
            reason="confirmation",
            suggested_company="Globex",
            suggested_role="Analyst",
            auto_create=True,
        )

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg_rejection", "msg_confirmation"], None)
    ), patch(
        "app.gmail.get_message_summary",
        side_effect=lambda token, mid: {
            **_plain_email(mid),
            "email_at": datetime(2026, 1, 20) if mid == "msg_rejection" else datetime(2026, 1, 5),
        },
    ), patch(
        "app.gmail.analyze_email", side_effect=fake_analyze
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    with app.app_context():
        apps = Application.query.filter_by(user_id=gmail_connected_user, company="Globex").all()
        assert len(apps) == 1  # not a duplicate/reapplication row
        assert apps[0].status == "rejected"
        assert apps[0].date_applied == date(2026, 1, 5)  # preserved from the older confirmation


def test_sync_stale_status_update_ignored_across_separate_sync_calls(client, app, gmail_connected_user, auth_headers):
    # The staleness guard must hold across two separate /sync calls too,
    # using the REAL classifier (not mocked) so this actually round-trips
    # application.status_email_at through the database between calls - a
    # rejection recorded in an earlier call must not be undone by an older,
    # later-discovered status-bearing email for the same role.
    with app.app_context():
        appn = Application(
            user_id=gmail_connected_user, company="Citizens", role_title="Universal Banker", status="applied",
        )
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg_rejection"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg_rejection",
            "subject": "Citizens application update",
            "sender": "careers@icims.com",
            "snippet": "unfortunately, we will not be moving forward with your application",
            "body": "This is regarding your application for the Universal Banker role at Citizens.",
            "email_at": datetime(2026, 1, 20),
        },
    ):
        resp1 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp1.status_code == 200

    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "rejected"
        assert appn.status_email_at == datetime(2026, 1, 20)

    # A later sync discovers an older interview-type signal for the same
    # role - must not reopen the rejection or suggest a reapplication.
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg_old_interview"], None)
    ), patch(
        "app.gmail.get_message_summary",
        return_value={
            "id": "msg_old_interview",
            "subject": "Citizens interview",
            "sender": "careers@icims.com",
            "snippet": "schedule an interview",
            "body": "We would like to schedule an interview for the Universal Banker role at Citizens.",
            "email_at": datetime(2026, 1, 5),
        },
    ):
        resp2 = client.post("/api/gmail/sync", headers=auth_headers)
    assert resp2.status_code == 200
    data2 = resp2.get_json()
    assert data2["needs_review"] == 0  # no reapplication suggestion
    with app.app_context():
        appn = _db.session.get(Application, app_id)
        assert appn.status == "rejected"  # never reopened


def test_sync_unknown_confident_interview_auto_creates(client, app, gmail_connected_user, auth_headers):
    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1"], None)
    ), patch(
        "app.gmail.get_message_summary", return_value=_plain_email("msg1", sender="hr@novacloud.com")
    ), patch(
        "app.gmail.analyze_email",
        return_value=EmailResult(
            application_id=None,
            status="interviewing",
            confident=True,
            reason="interview invite",
            suggested_company="NovaCloud",
            suggested_role="Data Analyst",
            auto_create=True,
        ),
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data["updated"]) == 1
    assert data["needs_review"] == 0
    with app.app_context():
        appn = Application.query.filter_by(user_id=gmail_connected_user, company="NovaCloud").first()
        assert appn.status == "interviewing"


def test_duplicate_review_items_collapse_into_one_group(client, app, gmail_connected_user, auth_headers):
    with app.app_context():
        appn = Application(
            user_id=gmail_connected_user, company="Citizens", role_title="Universal Banker", status="applied",
        )
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id

    def fake_analyze(email, applications):
        return EmailResult(
            application_id=None,
            status=None,
            confident=False,
            reason=f"HireVue reminder {email['id']}",
            candidate_application_ids=[app_id],
            suggested_status=None,
            reason_code="unmappable_update",
        )

    with patch("app.gmail.refresh_access_token", return_value="fake-access-token"), patch(
        "app.gmail.list_message_ids_page", return_value=(["msg1", "msg2", "msg3"], None)
    ), patch(
        "app.gmail.get_message_summary", side_effect=lambda token, mid: _plain_email(mid)
    ), patch(
        "app.gmail.analyze_email", side_effect=fake_analyze
    ):
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.get_json()["needs_review"] == 3
    assert resp.get_json()["needs_review_groups"] == 1

    resp2 = client.get("/api/gmail/review-items", headers=auth_headers)
    items = resp2.get_json()
    assert len(items) == 1
    assert items[0]["grouped_count"] == 3
    assert len(items[0]["grouped_item_ids"]) == 3


def test_existing_duplicate_review_rows_collapse_in_get_without_cleanup(client, app, user, auth_headers):
    # Rows created before grouping existed (e.g. by an earlier version of
    # sync) must still collapse in GET - this is read-time grouping, no
    # migration/backfill of the rows themselves required.
    with app.app_context():
        appn = Application(user_id=user, company="JPMorganChase", role_title="Analyst", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id
        items = [
            EmailReviewItem(
                user_id=user,
                gmail_message_id=f"m{i}",
                reason="Virtual Job Tryout reminder",
                candidate_application_ids=[app_id],
                reason_code="unmappable_update",
            )
            for i in range(4)
        ]
        _db.session.add_all(items)
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data) == 1
    assert data[0]["grouped_count"] == 4


def test_grouped_dismiss_resolves_all_linked_items(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Citizens", role_title="Universal Banker", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id
        items = [
            EmailReviewItem(
                user_id=user,
                gmail_message_id=f"m{i}",
                reason="reminder",
                candidate_application_ids=[app_id],
                reason_code="unmappable_update",
            )
            for i in range(3)
        ]
        _db.session.add_all(items)
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    group = resp.get_json()[0]
    assert group["grouped_count"] == 3

    resp2 = client.post(
        "/api/gmail/review-items/bulk-dismiss", headers=auth_headers, json={"item_ids": group["grouped_item_ids"]}
    )
    assert resp2.get_json()["dismissed"] == 3

    resp3 = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp3.get_json() == []


def test_grouped_assign_resolves_all_linked_items_and_backfills_processed_emails(client, app, user, auth_headers):
    with app.app_context():
        appn = Application(user_id=user, company="Citizens", role_title="Universal Banker", status="applied")
        _db.session.add(appn)
        _db.session.commit()
        app_id = appn.id
        for i in range(3):
            _db.session.add(ProcessedEmail(user_id=user, gmail_message_id=f"m{i}"))
        items = [
            EmailReviewItem(
                user_id=user,
                gmail_message_id=f"m{i}",
                reason="reminder",
                candidate_application_ids=[app_id],
                reason_code="unmappable_update",
            )
            for i in range(3)
        ]
        _db.session.add_all(items)
        _db.session.commit()
        item_ids = [item.id for item in items]

    resp = client.post(
        "/api/gmail/review-items/bulk-assign",
        headers=auth_headers,
        json={"item_ids": item_ids, "application_id": app_id, "apply_status": True},
    )
    assert resp.status_code == 200
    assert resp.get_json()["assigned"] == 3

    with app.app_context():
        for i in range(3):
            pe = ProcessedEmail.query.filter_by(gmail_message_id=f"m{i}").first()
            assert pe.application_id == app_id
        for item_id in item_ids:
            item = _db.session.get(EmailReviewItem, item_id)
            assert item.resolution == "resolved"
            assert item.selected_application_id == app_id


def test_grouped_create_application_resolves_all_linked_items(client, app, user, auth_headers):
    with app.app_context():
        items = [
            EmailReviewItem(
                user_id=user,
                gmail_message_id=f"m{i}",
                reason="new app",
                kind="new_application",
                suggested_company="Initrode",
                suggested_role="Analyst",
            )
            for i in range(3)
        ]
        for i in range(3):
            _db.session.add(ProcessedEmail(user_id=user, gmail_message_id=f"m{i}"))
        _db.session.add_all(items)
        _db.session.commit()
        item_ids = [item.id for item in items]

    resp = client.post(
        "/api/gmail/review-items/bulk-create-applications",
        headers=auth_headers,
        json={"item_ids": item_ids},
    )
    assert resp.status_code == 200
    assert resp.get_json()["created"] == 1  # all 3 dedupe to the same new application

    with app.app_context():
        apps = Application.query.filter_by(user_id=user, company="Initrode").all()
        assert len(apps) == 1
        for i in range(3):
            pe = ProcessedEmail.query.filter_by(gmail_message_id=f"m{i}").first()
            assert pe.application_id == apps[0].id
        for item_id in item_ids:
            item = _db.session.get(EmailReviewItem, item_id)
            assert item.resolution == "resolved"


def test_ambiguous_unknown_employer_review_item_gets_ranked_candidates(client, app, user, auth_headers):
    with app.app_context():
        close_match = Application(
            user_id=user,
            company="Catholic Charities",
            role_title="Help Desk Associate",
            status="applied",
            date_applied=date(2026, 11, 25),
        )
        unrelated = Application(user_id=user, company="Acme", role_title="Sales Rep", status="applied")
        _db.session.add_all([close_match, unrelated])
        _db.session.commit()
        close_match_id = close_match.id
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Dayforce status update",
            snippet="Your status has changed.",
            reason="unknown employer, no confident match",
            kind="ambiguous",
            suggested_role="Help Desk Associate",
            reason_code="unknown_employer",
            email_at=datetime(2026, 11, 28),
        )
        _db.session.add(item)
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data) == 1
    candidates = data[0]["candidates"]
    assert len(candidates) >= 1
    assert candidates[0]["id"] == close_match_id
    assert "match_reason" in candidates[0]


def test_dayforce_style_unknown_employer_ranks_requisition_match_first(client, app, user, auth_headers):
    with app.app_context():
        wrong_req = Application(
            user_id=user,
            company="Some Co",
            role_title="Help Desk Associate-1111-111-X",
            status="applied",
            date_applied=date(2026, 11, 20),
        )
        right_req = Application(
            user_id=user,
            company="Catholic Charities",
            role_title="Help Desk Associate-9171-321-N",
            status="applied",
            date_applied=date(2026, 10, 1),
        )
        _db.session.add_all([wrong_req, right_req])
        _db.session.commit()
        right_req_id = right_req.id
        item = EmailReviewItem(
            user_id=user,
            gmail_message_id="m1",
            subject="Dayforce status update",
            snippet="Your application status has changed for requisition 9171-321-N.",
            reason="unknown employer",
            kind="ambiguous",
            suggested_role="Help Desk Associate",
            reason_code="unknown_employer",
            email_at=datetime(2026, 11, 28),
        )
        _db.session.add(item)
        _db.session.commit()

    resp = client.get("/api/gmail/review-items", headers=auth_headers)
    assert resp.status_code == 200
    candidates = resp.get_json()[0]["candidates"]
    assert candidates[0]["id"] == right_req_id
