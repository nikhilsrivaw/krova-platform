"""The /voice/stream upgrade accepts Plivo's signature with or without the outbound ?recipient_id= query."""

import pytest

from shared.channels.voice import plivo_signature, relay
from shared.config.settings import settings

TOKEN = "test-auth-token"
NONCE = "12345678901234567890"


class _Url:
    def __init__(self, query: str):
        self.query = query


class _Socket:
    def __init__(self, query: str, signed_uri: str | None):
        self.url = _Url(query)
        sig = (
            plivo_signature._expected(uri=signed_uri, nonce=NONCE, auth_token=TOKEN, method="GET", params={})
            if signed_uri else None
        )
        self.headers = {"x-plivo-signature-ma-v3": sig, "x-plivo-signature-v3-nonce": NONCE}


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "plivo_auth_token", TOKEN)
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.com")


QUERY = "recipient_id=3a31644f-07a7-40ae-ac4b-cf653a991596"


@pytest.mark.parametrize("signed", [
    "http://api.example.com/voice/stream",
    f"http://api.example.com/voice/stream?{QUERY}",
    f"wss://api.example.com/voice/stream?{QUERY}",
    "wss://api.example.com/voice/stream",
])
def test_outbound_stream_signed_forms_accepted(signed):
    relay._verify_stream_upgrade(_Socket(QUERY, signed))


def test_inbound_stream_without_query_still_accepted():
    relay._verify_stream_upgrade(_Socket("", "http://api.example.com/voice/stream"))


def test_wrong_query_rejected():
    socket = _Socket(QUERY, "http://api.example.com/voice/stream?recipient_id=someone-else")
    with pytest.raises(plivo_signature.InvalidSignature):
        relay._verify_stream_upgrade(socket)


def test_missing_signature_rejected():
    with pytest.raises(plivo_signature.InvalidSignature):
        relay._verify_stream_upgrade(_Socket(QUERY, None))


def test_other_host_rejected():
    with pytest.raises(plivo_signature.InvalidSignature):
        relay._verify_stream_upgrade(_Socket(QUERY, f"http://evil.example.com/voice/stream?{QUERY}"))


@pytest.mark.parametrize("signed", [
    "https://api.example.com/voice/stream",
    "wss://api.example.com:443/voice/stream",
    "http://api.example.com/voice/stream/",
])
def test_inbound_other_spellings_of_our_own_url_accepted(signed):
    relay._verify_stream_upgrade(_Socket("", signed))


def test_copilot_stream_path_is_its_own():
    socket = _Socket("", "http://api.example.com/voice/stream")
    with pytest.raises(plivo_signature.InvalidSignature):
        plivo_signature.verify_upgrade(path="/voice/copilot-stream", query="", headers=socket.headers)


def test_wrong_token_rejected(monkeypatch):
    socket = _Socket("", "http://api.example.com/voice/stream")
    monkeypatch.setattr(settings, "plivo_auth_token", "another-token")
    with pytest.raises(plivo_signature.InvalidSignature):
        relay._verify_stream_upgrade(socket)
