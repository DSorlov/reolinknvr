"""Regression tests for session renewal and snapshot validation."""

import asyncio
import json
from unittest.mock import Mock

import pytest

from custom_components.reolink_nvr import api as api_module
from custom_components.reolink_nvr.api import (
    ChannelInfo,
    ReolinkAuthError,
    ReolinkNvrApi,
    ReolinkNvrApiError,
)

AUTH_ERROR = [
    {
        "cmd": "Snap",
        "code": 1,
        "error": {
            "detail": "please login first",
            "rspCode": -6,
        },
    }
]
JPEG = b"\xff\xd8snapshot\xff\xd9"


class Response:
    """Minimal aiohttp response, yielding so requests can overlap."""

    def __init__(self, value, content_type="application/json", status=200):
        self.body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.headers = {"Content-Type": content_type}
        self.status = status

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self.body.decode()

    async def read(self):
        return self.body

    def raise_for_status(self):
        assert self.status < 400


@pytest.fixture
def client(monkeypatch):
    """Provide a fake clock and session, without network access."""
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(api_module, "monotonic", clock)
    api = ReolinkNvrApi("192.0.2.1", "admin", "test")
    session = Mock(closed=False)
    api._session = session
    session.post.return_value = Response(
        [
            {
                "code": 0,
                "value": {"Token": {"name": "fresh", "leaseTime": 3600}},
            }
        ]
    )
    return api, session, clock


@pytest.mark.asyncio
async def test_proactive_renewal_beyond_two_hours(client):
    """Renew before each lease expires, including after two hours."""
    api, session, clock = client
    session.get.return_value = Response(JPEG, "image/jpeg")
    for now in (100, 3639, 3640, 7180, 10900):
        clock.return_value = now
        assert await api.get_snapshot(0) == JPEG
    assert session.post.call_count == 4
    assert api._token_expires_at == 14440


@pytest.mark.asyncio
async def test_concurrent_expired_snapshots_share_login(client, caplog):
    """A 15-camera grid recovers with one login and bounded requests."""
    api, session, _ = client
    await api.login()
    session.post.reset_mock()
    active = 0
    peak = 0
    stale_started = 0
    all_stale_started = asyncio.Event()

    class SnapshotResponse(Response):
        async def __aenter__(self):
            nonlocal active, peak, stale_started
            active += 1
            peak = max(peak, active)
            if self.body != JPEG:
                stale_started += 1
                if stale_started == 4:
                    all_stale_started.set()
                await all_stale_started.wait()
            return await super().__aenter__()

        async def __aexit__(self, *args):
            nonlocal active
            active -= 1
            return False

    generation = api._token_generation
    login_response = session.post.return_value

    def post_response(*args, **kwargs):
        if kwargs["params"]["cmd"] == "Login":
            return login_response
        return Response(
            AUTH_ERROR if api._token_generation == generation else [{"code": 0}]
        )

    session.post.side_effect = post_response
    session.get.side_effect = lambda *args, **kwargs: SnapshotResponse(
        AUTH_ERROR if api._token_generation == generation else JPEG
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        images = await asyncio.wait_for(
            asyncio.gather(
                *(api.get_snapshot(channel) for channel in range(15)),
                api._api_call("GetMdState"),
            ),
            5,
        )
    assert images == [JPEG] * 15 + [[{"code": 0}]]
    assert (
        sum(
            call.kwargs["params"]["cmd"] == "Login"
            for call in session.post.call_args_list
        )
        == 1
    )
    assert peak == 4
    assert (
        sum(
            "Authenticated with Reolink NVR" in record.message
            for record in caplog.records
        )
        == 1
    )


@pytest.mark.asyncio
async def test_polling_recovers_from_revoked_token(client):
    """Channel, motion and AI state polling use the renewed session."""
    api, session, clock = client
    await api.login()
    clock.return_value += 7201
    info = ChannelInfo(0, "Camera", True)
    info.ai_people = True
    api.channels = {0: info, 1: ChannelInfo(1, "Offline", True)}
    login_response = session.post.return_value
    session.post.reset_mock()
    replies = iter(
        [
            login_response,
            Response(AUTH_ERROR),
            login_response,
            Response(
                [
                    {
                        "code": 0,
                        "value": {
                            "status": [
                                {"channel": 0, "online": 1},
                                {"channel": 1, "online": 0},
                            ]
                        },
                    }
                ]
            ),
            Response([{"code": 0, "value": {"state": 1}}]),
            Response([{"code": 0, "value": {"people": {"alarm_state": 1}}}]),
        ]
    )
    session.post.side_effect = lambda *args, **kwargs: next(replies)
    states = await api.get_states()
    assert states[0]["motion"] is True
    assert states[0]["person"] is True
    assert not api.channels[1].online
    assert session.post.call_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("login_fails", [False, True])
async def test_auth_failure_is_bounded_and_propagates(client, login_fails):
    """Neither a rejected login nor a rejected retry can loop indefinitely."""
    api, session, _ = client
    await api.login()
    login_response = session.post.return_value
    session.post.reset_mock()
    session.post.side_effect = [
        Response(AUTH_ERROR),
        Response(AUTH_ERROR) if login_fails else login_response,
        Response(AUTH_ERROR),
    ]
    with pytest.raises(ReolinkAuthError):
        await api.get_states()
    assert session.post.call_count == (2 if login_fails else 3)


@pytest.mark.asyncio
async def test_api_checks_every_response_element(client):
    """Command failures must not be returned as successful data."""
    api, session, _ = client
    await api.login()
    session.post.return_value = Response(
        [
            {"code": 0},
            {"code": 1, "error": {"rspCode": -9, "detail": "unsupported"}},
        ]
    )
    with pytest.raises(ReolinkNvrApiError, match="unsupported"):
        await api._api_call("GetMdState")


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize(
    "error_response",
    [
        Response([{"code": 1, "error": {"rspCode": -6}}]),
        Response([{"code": 1, "error": {"detail": "please login first"}}]),
        Response([{"code": 1, "error": {"detail": "invalid token"}}]),
        Response(b"Unauthorized", "text/plain", 401),
        Response(b"Forbidden", "text/html", 403),
    ],
)
async def test_auth_error_variants(client, snapshot, error_response):
    """JSON and HTTP authentication failures recover for both request paths."""
    api, session, _ = client
    await api.login()
    login_response = session.post.return_value
    session.post.reset_mock()
    if snapshot:
        session.get.side_effect = [error_response, Response(JPEG, "image/jpeg")]
        assert await api.get_snapshot(0) == JPEG
        assert session.get.call_count == 2
        assert session.post.call_count == 1
    else:
        session.post.side_effect = [
            error_response,
            login_response,
            Response([{"code": 0}]),
        ]
        assert await api._api_call("GetMdState") == [{"code": 0}]
        assert session.post.call_count == 3


@pytest.mark.asyncio
async def test_concurrent_proactive_login(client):
    """Many requests arriving at renewal time also share one login."""
    api, session, clock = client
    await api.login()
    session.post.reset_mock()
    clock.return_value = api._token_expires_at
    session.get.return_value = Response(JPEG, "image/jpeg")
    assert (
        await asyncio.gather(*(api.get_snapshot(channel) for channel in range(15)))
        == [JPEG] * 15
    )
    assert session.post.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,content_type,expected",
    [
        (JPEG, "application/octet-stream", JPEG),
        (b"png image", "image/png", b"png image"),
        (b"<html>Error</html>", "text/html", None),
        (b"{}", "application/json", None),
        (b"", "image/jpeg", None),
        (AUTH_ERROR, "application/json", None),
    ],
)
async def test_snapshot_validation_and_warning_limit(
    client, caplog, body, content_type, expected
):
    """Non-images never reach HA, and failures warn at most once per minute."""
    api, session, clock = client
    session.get.return_value = Response(body, content_type)
    for channel in range(15):
        assert await api.get_snapshot(channel) == expected
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == (1 if expected is None else 0)
    if expected is None:
        clock.return_value += 60
        assert await api.get_snapshot(0) is None
        assert (
            len([record for record in caplog.records if record.levelname == "WARNING"])
            == 2
        )
