from unittest.mock import patch

import pytest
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
    ), patch("app.gmail.get_message_summary") as mock_get:
        resp = client.post("/api/gmail/sync", headers=auth_headers)

    assert resp.status_code == 200
    assert resp.get_json()["scanned"] == 0
    mock_get.assert_not_called()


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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg2"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg2"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg2"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
        "app.gmail.list_recent_message_ids", return_value=["msg1"]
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
