import base64
from unittest.mock import MagicMock, patch

from datetime import datetime

from app.gmail_client import (
    ATS_SENDER_DOMAINS,
    DEFAULT_SYNC_QUERY,
    extract_body_text,
    get_message_summary,
    is_ats_sender,
    list_message_ids_page,
    list_recent_message_ids,
)


def _b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def test_list_recent_message_ids_uses_job_related_prefilter_by_default():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"messages": []}
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        list_recent_message_ids("fake-token")

    sent_params = mock_get.call_args.kwargs["params"]
    assert sent_params["q"] == DEFAULT_SYNC_QUERY
    for domain in ATS_SENDER_DOMAINS:
        assert domain in sent_params["q"]
    for phrase in ("interview", "assessment", "your application", "thank you for applying"):
        assert phrase in sent_params["q"]


def test_default_sync_query_drops_bare_junk_words():
    for word in ("offer", "position", "candidate", "next steps", "hiring", "recruiting"):
        assert word not in DEFAULT_SYNC_QUERY


def test_default_sync_query_has_no_time_window():
    assert "newer_than" not in DEFAULT_SYNC_QUERY


def test_default_sync_query_covers_archived_mail():
    assert "in:inbox" not in DEFAULT_SYNC_QUERY
    for excluded in ("-in:sent", "-in:drafts", "-in:trash", "-in:spam"):
        assert excluded in DEFAULT_SYNC_QUERY


# ---------- is_ats_sender ----------


def test_is_ats_sender_bare_address():
    assert is_ats_sender("no-reply@us.greenhouse-mail.io") is True


def test_is_ats_sender_name_and_address():
    assert is_ats_sender("Ashby <no-reply@ashbyhq.com>") is True


def test_is_ats_sender_subdomain():
    assert is_ats_sender("notify@mail.modernhire.com") is True


def test_is_ats_sender_direct_employer_is_not_ats():
    assert is_ats_sender("hr@acme.com") is False


def test_is_ats_sender_missing_address():
    assert is_ats_sender("not an email address") is False


def test_list_recent_message_ids_can_override_query():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"messages": [{"id": "m1"}]}
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        ids = list_recent_message_ids("fake-token", query="custom query")

    assert ids == ["m1"]
    assert mock_get.call_args.kwargs["params"]["q"] == "custom query"


# ---------- list_message_ids_page ----------


def test_list_message_ids_page_omits_page_token_when_absent():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"messages": [{"id": "m1"}]}
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        ids, next_token = list_message_ids_page("fake-token")

    assert ids == ["m1"]
    assert next_token is None
    assert "pageToken" not in mock_get.call_args.kwargs["params"]


def test_list_message_ids_page_passes_page_token_when_present():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"messages": [{"id": "m2"}], "nextPageToken": "token-2"}
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        ids, next_token = list_message_ids_page("fake-token", page_token="token-1")

    assert ids == ["m2"]
    assert next_token == "token-2"
    assert mock_get.call_args.kwargs["params"]["pageToken"] == "token-1"


def test_list_message_ids_page_respects_max_results():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"messages": []}
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        list_message_ids_page("fake-token", max_results=50)

    assert mock_get.call_args.kwargs["params"]["maxResults"] == 50


# ---------- extract_body_text ----------


def test_extract_body_text_prefers_plain_part():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": _b64("Hello plain text")}},
            {"mimeType": "text/html", "body": {"data": _b64("<p>Hello <b>html</b></p>")}},
        ],
    }
    assert extract_body_text(payload) == "Hello plain text"


def test_extract_body_text_falls_back_to_html_stripped():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/html", "body": {"data": _b64("<p>Hello <b>html</b> world</p>")}},
        ],
    }
    assert extract_body_text(payload) == "Hello html world"


def test_extract_body_text_skips_attachments():
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "text/plain",
                "filename": "resume.txt",
                "body": {"data": _b64("this is an attachment, not the body")},
            },
            {"mimeType": "text/plain", "body": {"data": _b64("the real body text")}},
        ],
    }
    assert extract_body_text(payload) == "the real body text"


def test_extract_body_text_handles_non_multipart():
    payload = {"mimeType": "text/plain", "body": {"data": _b64("just a simple body")}}
    assert extract_body_text(payload) == "just a simple body"


def test_extract_body_text_handles_nested_multipart():
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "multipart/alternative",
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": _b64("nested plain text")}},
                ],
            },
        ],
    }
    assert extract_body_text(payload) == "nested plain text"


def test_extract_body_text_truncates_long_body():
    long_text = "x" * 7000
    payload = {"mimeType": "text/plain", "body": {"data": _b64(long_text)}}
    result = extract_body_text(payload)
    assert len(result) == 6000


def test_extract_body_text_no_content_returns_empty_string():
    payload = {"mimeType": "multipart/mixed", "parts": []}
    assert extract_body_text(payload) == ""


# ---------- get_message_summary ----------


def test_get_message_summary_uses_full_format():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Hello"},
                {"name": "From", "value": "a@b.com"},
            ],
            "mimeType": "text/plain",
            "body": {"data": _b64("the body content")},
        },
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp) as mock_get:
        result = get_message_summary("fake-token", "msg1")

    assert mock_get.call_args.kwargs["params"] == {"format": "full"}
    assert result["id"] == "msg1"
    assert result["thread_id"] == "thread-123"
    assert result["subject"] == "Hello"
    assert result["sender"] == "a@b.com"
    assert result["snippet"] == "hi there"
    assert result["body"] == "the body content"
    assert result["list_unsubscribe"] is None
    assert result["email_at"] is None  # no internalDate in this fixture


def test_get_message_summary_parses_internal_date():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "internalDate": "1764288000000",  # 2025-11-28T00:00:00Z
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Hello"},
                {"name": "From", "value": "a@b.com"},
            ],
            "mimeType": "text/plain",
            "body": {"data": _b64("the body content")},
        },
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp):
        result = get_message_summary("fake-token", "msg1")

    assert result["email_at"] == datetime(2025, 11, 28, 0, 0, 0)


def test_get_message_summary_missing_internal_date_is_none():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": _b64("body")}},
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp):
        result = get_message_summary("fake-token", "msg1")

    assert result["email_at"] is None


def test_get_message_summary_malformed_internal_date_is_none():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "internalDate": "not-a-number",
        "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": _b64("body")}},
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp):
        result = get_message_summary("fake-token", "msg1")

    assert result["email_at"] is None


def test_get_message_summary_picks_up_list_unsubscribe_header():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Hello"},
                {"name": "From", "value": "a@b.com"},
                {"name": "List-Unsubscribe", "value": "<mailto:unsub@b.com>"},
            ],
            "mimeType": "text/plain",
            "body": {"data": _b64("the body content")},
        },
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp):
        result = get_message_summary("fake-token", "msg1")

    assert result["list_unsubscribe"] == "<mailto:unsub@b.com>"


def test_get_message_summary_header_lookup_is_case_insensitive():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "threadId": "thread-123",
        "snippet": "hi there",
        "payload": {
            "headers": [
                {"name": "subject", "value": "Hello"},
                {"name": "FROM", "value": "a@b.com"},
                {"name": "list-unsubscribe", "value": "<mailto:unsub@b.com>"},
            ],
            "mimeType": "text/plain",
            "body": {"data": _b64("the body content")},
        },
    }
    mock_resp.raise_for_status.return_value = None
    with patch("app.gmail_client.requests.get", return_value=mock_resp):
        result = get_message_summary("fake-token", "msg1")

    assert result["subject"] == "Hello"
    assert result["sender"] == "a@b.com"
    assert result["list_unsubscribe"] == "<mailto:unsub@b.com>"
