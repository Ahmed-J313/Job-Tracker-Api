import base64
import re
from datetime import datetime
from html.parser import HTMLParser

import requests

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
BODY_TRUNCATE_LENGTH = 6000

# ATS vendors send confirmation/interview/rejection mail from these domains
# on behalf of whatever employer is using them - mail from here is almost
# never junk, so it's both a query prefilter and a signal we trust when
# deciding whether a marketing-looking email is actually from a real ATS.
ATS_SENDER_DOMAINS = (
    "greenhouse-mail.io",
    "ashbyhq.com",
    "lever.co",
    "smartrecruiters.com",
    "myworkday.com",
    "icims.com",
    "taleo.net",
    "applytojob.com",
    "modernhire.com",
)

# Phrases instead of bare words like "offer" or "candidate" - those match too
# much newsletter/marketing noise. Patterns and Haiku still do the real
# filtering on whatever matches here.
JOB_RELATED_PHRASES = (
    '"your application"',
    '"application received"',
    '"thank you for applying"',
    '"thanks for applying"',
    "interview",
    "assessment",
    '"thank you for your interest"',
    '"application update"',
    '"application status"',
)

DEFAULT_SYNC_QUERY = (
    "-in:sent -in:drafts -in:trash -in:spam (from:("
    + " OR ".join(ATS_SENDER_DOMAINS)
    + ") OR "
    + " OR ".join(JOB_RELATED_PHRASES)
    + ")"
)


def _sender_domain(sender):
    # Handles both "Name <addr@domain.com>" and a bare "addr@domain.com".
    match = re.search(r"@([\w.-]+)", sender or "")
    return match.group(1).lower() if match else None


def is_ats_sender(sender):
    domain = _sender_domain(sender)
    if not domain:
        return False
    domain_parts = domain.split(".")
    for ats_domain in ATS_SENDER_DOMAINS:
        ats_parts = ats_domain.split(".")
        if domain_parts[-len(ats_parts):] == ats_parts:
            return True
    return False


class GmailReauthRequired(Exception):
    """Raised when Google rejects the refresh token itself (invalid_grant)."""


class _HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._chunks = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self):
        return "".join(self._chunks)


def _html_to_text(html):
    parser = _HTMLTextExtractor()
    parser.feed(html)
    return parser.get_text()


def _decode_part_data(data):
    # Gmail returns base64url (RFC 4648 sec 5) and sometimes omits padding.
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")


def extract_body_text(payload):
    plain = None
    html = None

    def walk(part):
        nonlocal plain, html
        if part.get("filename"):
            return  # attachment, not body content

        mime_type = part.get("mimeType", "")
        data = part.get("body", {}).get("data")

        if data and mime_type == "text/plain" and plain is None:
            plain = _decode_part_data(data)
        elif data and mime_type == "text/html" and html is None:
            html = _decode_part_data(data)

        for sub_part in part.get("parts") or []:
            walk(sub_part)

    walk(payload)

    text = plain if plain is not None else _html_to_text(html) if html is not None else ""
    return text.strip()[:BODY_TRUNCATE_LENGTH]


def refresh_access_token(refresh_token, client_id, client_secret):
    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
        },
        timeout=10,
    )
    if resp.status_code == 400:
        try:
            error = resp.json().get("error")
        except ValueError:
            error = None
        if error == "invalid_grant":
            raise GmailReauthRequired("Refresh token is no longer valid")
    resp.raise_for_status()
    return resp.json()["access_token"]


def list_message_ids_page(access_token, query=DEFAULT_SYNC_QUERY, max_results=50, page_token=None):
    params = {"q": query, "maxResults": max_results}
    if page_token:
        params["pageToken"] = page_token
    resp = requests.get(
        f"{GMAIL_API_BASE}/messages",
        headers={"Authorization": f"Bearer {access_token}"},
        params=params,
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return [m["id"] for m in data.get("messages", [])], data.get("nextPageToken")


def list_recent_message_ids(access_token, query=DEFAULT_SYNC_QUERY, max_results=50):
    message_ids, _next_page_token = list_message_ids_page(access_token, query=query, max_results=max_results)
    return message_ids


def _parse_internal_date(internal_date):
    # Gmail's internalDate is epoch milliseconds as a string - missing or
    # malformed is treated as unknown rather than raising, since a sync
    # shouldn't fail over a date field it can live without.
    if not internal_date:
        return None
    try:
        return datetime.utcfromtimestamp(int(internal_date) / 1000)
    except (TypeError, ValueError):
        return None


def get_message_summary(access_token, message_id):
    resp = requests.get(
        f"{GMAIL_API_BASE}/messages/{message_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"format": "full"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    payload = data.get("payload", {})
    # Header field names are case-insensitive per RFC 2822 - Gmail passes
    # through whatever casing the sender used, so List-Unsubscribe can show
    # up as list-unsubscribe, LIST-UNSUBSCRIBE, etc.
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    return {
        "id": message_id,
        "thread_id": data.get("threadId"),
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "snippet": data.get("snippet", ""),
        "body": extract_body_text(payload),
        "list_unsubscribe": headers.get("list-unsubscribe"),
        "email_at": _parse_internal_date(data.get("internalDate")),
    }
