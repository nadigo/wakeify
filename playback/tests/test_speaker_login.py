"""Speaker sign-in (Zeroconf addUser) and the scope it depends on."""

import json
from types import SimpleNamespace

import pytest

from alarm_playback import fallback, spotify_api, spotify_oauth, spotify_service, token_storage, zeroconf_client
from alarm_playback.token_storage import SPOTIFY_OAUTH_SCOPE, normalize_scope

CREDS = {"userName": "me", "accessToken": "tok"}


class _Reply:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


@pytest.fixture
def sent(monkeypatch):
    """Record addUser requests; set sent.reply to choose the speaker's answer."""
    state = SimpleNamespace(requests=[], reply=_Reply(body={"status": 101}))

    def _post(url, **kwargs):
        state.requests.append((url, kwargs))
        return state.reply

    monkeypatch.setattr(zeroconf_client.requests, "post", _post)
    return state


def _login():
    return zeroconf_client.add_user("10.0.0.2", 80, "/zc", "access_token", CREDS)


def test_request_format(sent):
    assert _login() is True
    url, kwargs = sent.requests[0]
    assert url == "http://10.0.0.2:80/zc/"
    assert "params" not in kwargs
    data = kwargs["data"]
    assert (data["action"], data["userName"], data["blob"], data["tokenType"]) == (
        "addUser", "me", "tok", "accesstoken",
    )


@pytest.mark.parametrize(
    "reply",
    [
        _Reply(body={"status": 302, "statusString": "ERROR-INVALID-ACTION"}),
        _Reply(body=None),
        _Reply(status_code=502),
    ],
    ids=["rejected", "unreadable", "service_down"],
)
def test_failed_login_is_reported_and_sent_once(sent, reply):
    sent.reply = reply
    assert _login() is False
    assert len(sent.requests) == 1


@pytest.fixture
def token_file(monkeypatch, tmp_path):
    path = tmp_path / "token.json"
    for module in (token_storage, spotify_oauth, spotify_service, spotify_api):
        monkeypatch.setattr(module, "TOKEN_FILE_PATH", str(path))
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    return path


def test_normalize_scope():
    assert normalize_scope(None) == SPOTIFY_OAUTH_SCOPE
    assert normalize_scope(f"streaming {SPOTIFY_OAUTH_SCOPE}") == f"{SPOTIFY_OAUTH_SCOPE} streaming"


@pytest.mark.parametrize("granted", [SPOTIFY_OAUTH_SCOPE, f"{SPOTIFY_OAUTH_SCOPE} streaming"])
@pytest.mark.parametrize("scope_in_response", [True, False])
def test_granted_scope_survives_refresh_and_repair(token_file, granted, scope_in_response):
    token_file.write_text(json.dumps({"access_token": "a", "scope": granted, "expires_at": 9e9}))
    oauth = spotify_oauth.create_spotify_oauth()
    response = {"access_token": "b", "refresh_token": "r", "expires_in": 3600}
    if scope_in_response:
        response["scope"] = granted

    token = oauth._add_custom_values_to_token_info(response)
    spotify_service.save_token(token)
    token_storage.repair_token_scope_if_missing()

    saved = json.loads(token_file.read_text())
    assert token_storage.can_sign_in_speakers() is ("streaming" in granted)
    assert spotify_api._normalize_token_for_save(saved)["scope"] == saved["scope"]
    # Logins from before the streaming scope must stay valid
    assert oauth.validate_token(saved) is not None


def test_login_page_requests_streaming(token_file, monkeypatch, tmp_path):
    monkeypatch.setattr(spotify_oauth, "OAUTH_PENDING_FILE", str(tmp_path / "pending"))
    assert "streaming" in spotify_oauth.create_spotify_oauth().get_authorize_url()


@pytest.mark.parametrize(
    "visible, permitted, expected, attempts",
    [(["Speaker"], True, True, 0), ([], False, False, 0), ([], True, True, 1)],
    ids=["already_visible", "no_permission", "signs_in"],
)
def test_sign_in_speaker(sent, monkeypatch, visible, permitted, expected, attempts):
    api = SimpleNamespace(
        get_devices=lambda force_refresh: [SimpleNamespace(name=n) for n in visible],
        speaker_login_creds=lambda: CREDS,
    )
    monkeypatch.setattr(fallback, "get_api_wrapper", lambda: api)
    monkeypatch.setattr(fallback, "can_sign_in_speakers", lambda: permitted)
    assert fallback.sign_in_speaker("10.0.0.2", 80, "/zc", "speaker", []) is expected
    assert len(sent.requests) == attempts
