# pyright: reportPrivateUsage=false

"""
request_timeout must reach every request to the Inngest API. A request gets its
timeout when it's built, so each layer that builds one is covered here.
"""

import asyncio
import datetime
import unittest
from unittest import mock

import httpx

import inngest
from inngest._internal import const, net, server_lib
from inngest._internal.comm_lib.handler import CommHandler, Syncer
from inngest._internal.comm_lib.models import CommRequest

_Timeout = int | datetime.timedelta | None

# (request_timeout, expected seconds)
_CASES: list[tuple[_Timeout, float]] = [
    (None, net.DEFAULT_REQUEST_TIMEOUT_SEC),
    (1500, 1.5),
    (120_000, 120.0),
    (datetime.timedelta(seconds=45), 45.0),
    (0, 0.0),
]


def _expected(seconds: float) -> dict[str, float]:
    return dict.fromkeys(["connect", "read", "write", "pool"], seconds)


def _sent_request(send: mock.MagicMock) -> httpx.Request:
    send.assert_called_once()
    assert send.call_args is not None
    request = send.call_args.args[0]
    assert isinstance(request, httpx.Request)
    return request


def _client(timeout: _Timeout) -> inngest.Inngest:
    return inngest.Inngest(
        app_id="test",
        is_production=False,
        request_timeout=timeout,
    )


class TestAuthenticatedHTTPClient(unittest.TestCase):
    def test_unspecified_timeout_uses_configured_timeout(self) -> None:
        """
        A request built without an explicit timeout gets the configured one,
        not HTTPX's 5 second default.
        """

        for timeout, seconds in _CASES:
            with self.subTest(timeout=timeout):
                client = net.AuthenticatedHTTPClient(
                    env=None,
                    request_timeout=timeout,
                    signing_key="signkey-test-abc123",
                    signing_key_fallback=None,
                )
                request = client.build_httpx_request("GET", "http://x.test")
                assert request.extensions["timeout"] == _expected(seconds)


class TestInngestClient(unittest.TestCase):
    """
    The paths through the Inngest client that talk to the API.
    """

    def test_api_requests(self) -> None:
        calls: list[tuple[str, bool, object, str]] = [
            # (name, is_sync, response body, method)
            ("_get_batch_sync", True, [], "GET"),
            ("_get_steps_sync", True, {}, "GET"),
            ("score_sync", True, {}, "POST"),
            ("_get_batch", False, [], "GET"),
            ("_get_steps", False, {}, "GET"),
            ("score", False, {}, "POST"),
        ]
        for name, is_sync, body, method in calls:
            for timeout, seconds in _CASES:
                with self.subTest(call=name, timeout=timeout):
                    client = _client(timeout)
                    res = httpx.Response(200, json=body)
                    with (
                        mock.patch.object(
                            httpx.Client, "send", return_value=res
                        ) as send_sync,
                        mock.patch.object(
                            httpx.AsyncClient, "send", return_value=res
                        ) as send_async,
                    ):
                        _call(client, name)

                    request = _sent_request(
                        send_sync if is_sync else send_async
                    )
                    assert request.method == method
                    assert request.extensions["timeout"] == _expected(seconds)

    def test_registration_request(self) -> None:
        for timeout, seconds in _CASES:
            with self.subTest(timeout=timeout):
                client = _client(timeout)

                @client.create_function(
                    fn_id="noop",
                    trigger=inngest.TriggerEvent(event="test/noop"),
                )
                def noop(ctx: inngest.ContextSync) -> None:
                    pass

                handler = CommHandler(
                    client=client,
                    enable_unauthed_sync=None,
                    framework=server_lib.Framework.FLASK,
                    functions=[noop],
                    streaming=const.Streaming.DISABLE,
                )
                request = Syncer(client.logger)._create_out_of_band_request(
                    handler,
                    CommRequest(
                        body=b"",
                        headers={},
                        public_path=None,
                        query_params={},
                        raw_request=None,
                        request_url="http://localhost:8000/api/inngest",
                        serve_origin=None,
                        serve_path=None,
                    ),
                )
                assert isinstance(request, httpx.Request)
                assert request.url.path == "/fn/register"
                assert request.extensions["timeout"] == _expected(seconds)


def _call(client: inngest.Inngest, name: str) -> None:
    # score and score_sync raise on failure and return nothing.
    out: object = None
    if name == "_get_batch_sync":
        out = client._get_batch_sync("run")
    elif name == "_get_steps_sync":
        out = client._get_steps_sync("run")
    elif name == "score_sync":
        client.score_sync(run_id="run", name="quality", value=1)
    elif name == "_get_batch":
        out = asyncio.run(client._get_batch("run"))
    elif name == "_get_steps":
        out = asyncio.run(client._get_steps("run"))
    elif name == "score":
        asyncio.run(client.score(run_id="run", name="quality", value=1))
    else:
        raise ValueError(name)
    assert not isinstance(out, Exception)
