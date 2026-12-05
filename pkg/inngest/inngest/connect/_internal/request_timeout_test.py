# pyright: reportPrivateUsage=false

import asyncio
import datetime
import unittest
import unittest.mock

import httpx

import inngest

from .conn_init_starter import ConnInitHandler
from .connection import WorkerConnectionImpl
from .consts import DEFAULT_CONNECT_REQUEST_TIMEOUT_SEC
from .execution_handler import ExecutionHandler
from .models import ConnectionState, State
from .value_watcher import ValueWatcher


def _state() -> State:
    return State(
        conn_id=ValueWatcher(None),
        conn_init=ValueWatcher(None),
        conn_state=ValueWatcher(ConnectionState.ACTIVE),
        exclude_gateways=ValueWatcher([]),
        extend_lease_interval=ValueWatcher(None),
        fatal_error=ValueWatcher(None),
        init_handshake_complete=ValueWatcher(True),
        pending_request_count=ValueWatcher(0),
        ws=ValueWatcher(None),
    )


def _expected(seconds: float) -> dict[str, float]:
    return dict.fromkeys(["connect", "read", "write", "pool"], seconds)


class TestStartTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_start_uses_request_timeout(self) -> None:
        for configured, seconds in [
            (None, DEFAULT_CONNECT_REQUEST_TIMEOUT_SEC),
            (120.0, 120.0),
        ]:
            with self.subTest(configured=configured):
                extra = {}
                if configured is not None:
                    extra["request_timeout_sec"] = configured
                state = _state()
                handler = ConnInitHandler(
                    api_origin="http://127.0.0.1",
                    env=None,
                    http_client=unittest.mock.Mock(),
                    http_client_sync=unittest.mock.Mock(),
                    logger=unittest.mock.Mock(),
                    rewrite_gateway_endpoint=None,
                    signing_key=None,
                    signing_key_fallback=None,
                    state=state,
                    **extra,
                )

                # A 401 is non-retryable, so the start request is sent once
                # and the loop ends with a fatal error.
                with unittest.mock.patch(
                    "inngest._internal.net.fetch_with_auth_fallback",
                    new_callable=unittest.mock.AsyncMock,
                    return_value=httpx.Response(401),
                ) as fetch:
                    await asyncio.wait_for(
                        handler._send_start_request(), timeout=5
                    )

                assert state.fatal_error.value is not None
                fetch.assert_awaited_once()
                request = fetch.call_args.args[2]
                assert request.url.path == "/v0/connect/start"
                assert request.extensions["timeout"] == _expected(seconds)


class TestFlushTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_flush_uses_request_timeout(self) -> None:
        for configured, seconds in [
            (None, DEFAULT_CONNECT_REQUEST_TIMEOUT_SEC),
            (120.0, 120.0),
        ]:
            with self.subTest(configured=configured):
                extra = {}
                if configured is not None:
                    extra["request_timeout_sec"] = configured
                handler = ExecutionHandler(
                    api_origin="http://127.0.0.1",
                    comm_handlers={},
                    http_client=unittest.mock.Mock(),
                    http_client_sync=unittest.mock.Mock(),
                    logger=unittest.mock.Mock(),
                    signing_key=None,
                    signing_key_fallback=None,
                    state=_state(),
                    **extra,
                )
                with unittest.mock.patch(
                    "inngest._internal.net.fetch_with_auth_fallback",
                    new_callable=unittest.mock.AsyncMock,
                    return_value=httpx.Response(200),
                ) as fetch:
                    err = await handler._flush_message(b"reply")

                assert err is None
                fetch.assert_awaited_once()
                request = fetch.call_args.args[2]
                assert request.url.path == "/v0/connect/flush"
                assert request.extensions["timeout"] == _expected(seconds)


class TestConnectionRequestTimeout(unittest.TestCase):
    def test_client_request_timeout_reaches_connect_requests(self) -> None:
        for configured, seconds in [
            # Unset keeps Connect's shorter default rather than the client's
            # 30 second default.
            (None, DEFAULT_CONNECT_REQUEST_TIMEOUT_SEC),
            (120_000, 120.0),
            (datetime.timedelta(seconds=45), 45.0),
        ]:
            with self.subTest(configured=configured):
                client = inngest.Inngest(
                    app_id="test",
                    is_production=False,
                    request_timeout=configured,
                )

                @client.create_function(
                    fn_id="noop",
                    trigger=inngest.TriggerEvent(event="test/noop"),
                )
                def noop(ctx: inngest.ContextSync) -> None:
                    pass

                conn = WorkerConnectionImpl(
                    apps=[(client, [noop])],
                    shutdown_signals=[],
                )
                try:
                    conn_init = [
                        h
                        for h in conn._handlers
                        if isinstance(h, ConnInitHandler)
                    ]
                    assert len(conn_init) == 1
                    assert conn_init[0]._request_timeout_sec == seconds
                    assert (
                        conn._execution_handler._request_timeout_sec == seconds
                    )
                finally:
                    conn._http_client_sync.close()
