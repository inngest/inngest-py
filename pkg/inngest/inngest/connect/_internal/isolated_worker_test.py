from __future__ import annotations

import asyncio
import typing
import unittest
import unittest.mock

from . import connect_pb2
from .isolated_worker import IsolatedWorker
from .models import ConnectionState, State
from .value_watcher import ValueWatcher


def _make_state(
    *,
    conn_init: tuple[connect_pb2.AuthData, str] | None,
    conn_state: ConnectionState = ConnectionState.CONNECTING,
) -> State:
    return State(
        conn_id=ValueWatcher("conn-1"),
        conn_init=ValueWatcher(conn_init),
        conn_state=ValueWatcher(conn_state),
        exclude_gateways=ValueWatcher([]),
        extend_lease_interval=ValueWatcher(None),
        fatal_error=ValueWatcher(None),
        init_handshake_complete=ValueWatcher(False),
        pending_request_count=ValueWatcher(0),
        ws=ValueWatcher(None),
    )


class _FakeWS:
    def __init__(self) -> None:
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.exited = False
        self.sent: list[bytes] = []
        self._closed = asyncio.Event()

    async def send(self, message: bytes) -> None:
        self.sent.append(message)

    def __aiter__(self) -> _FakeWS:
        return self

    async def __anext__(self) -> bytes:
        await self._closed.wait()
        raise StopAsyncIteration

    def finish(self) -> None:
        self.exited = True
        self._closed.set()


async def _await_task_or_fail(
    test_case: unittest.TestCase,
    task: asyncio.Task[None],
    *,
    timeout: float,
    message: str,
) -> None:
    try:
        # Shield the task so wait_for cannot cancel it silently:
        # IsolatedWorker.run() catches CancelledError and returns normally,
        # which would make an unshielded wait_for mask a timeout/deadlock.
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        test_case.fail(message)


class TestIsolatedWorkerShutdown(unittest.IsolatedAsyncioTestCase):
    async def test_close_during_websocket_connect_does_not_deadlock(
        self,
    ) -> None:
        auth = connect_pb2.AuthData(session_token="tok", sync_token="sync")
        state = _make_state(conn_init=(auth, "ws://gateway-1"))
        worker = IsolatedWorker(
            handlers=[],
            state=state,
            logger=unittest.mock.Mock(),
        )

        connect_started = asyncio.Event()
        allow_connect = asyncio.Event()
        fake_ws = _FakeWS()
        observed_ws: list[object] = []
        state.ws.on_change(lambda _old, new: observed_ws.append(new))

        class _PendingConnect:
            async def __aenter__(self) -> _FakeWS:
                connect_started.set()
                await allow_connect.wait()
                return fake_ws

            async def __aexit__(self, *args: object) -> None:
                fake_ws.finish()

        with unittest.mock.patch(
            "inngest.connect._internal.isolated_worker.websockets.connect",
            return_value=_PendingConnect(),
        ):
            run_task = asyncio.create_task(worker.run())
            await asyncio.wait_for(connect_started.wait(), timeout=1.0)

            worker.schedule_close()
            await asyncio.wait_for(
                state.conn_state.wait_for(ConnectionState.CLOSED),
                timeout=1.0,
            )
            await asyncio.wait_for(
                state.conn_init.wait_for(None),
                timeout=1.0,
            )

            allow_connect.set()
            await _await_task_or_fail(
                self,
                run_task,
                timeout=1.0,
                message="IsolatedWorker.run() deadlocked when closed during websockets.connect()",
            )

        assert fake_ws.exited is True
        assert observed_ws == []
        assert state.ws.value is None
        assert state.conn_state.value == ConnectionState.CLOSED

    async def test_conn_init_replaced_during_websocket_connect_reconnects_to_latest(
        self,
    ) -> None:
        auth1 = connect_pb2.AuthData(session_token="tok1", sync_token="sync1")
        auth2 = connect_pb2.AuthData(session_token="tok2", sync_token="sync2")
        state = _make_state(conn_init=(auth1, "ws://gateway-1"))
        worker = IsolatedWorker(
            handlers=[],
            state=state,
            logger=unittest.mock.Mock(),
        )

        first_started = asyncio.Event()
        allow_first = asyncio.Event()
        second_connected = asyncio.Event()
        connected_endpoints: list[str] = []
        sockets: list[_FakeWS] = []

        def fake_connect(endpoint: str, **_kwargs: typing.Any) -> object:
            connected_endpoints.append(endpoint)
            ws = _FakeWS()
            sockets.append(ws)
            is_first = len(connected_endpoints) == 1

            class _CM:
                async def __aenter__(self) -> _FakeWS:
                    if is_first:
                        first_started.set()
                        await allow_first.wait()
                    else:
                        second_connected.set()
                    return ws

                async def __aexit__(self, *args: object) -> None:
                    ws.finish()

            return _CM()

        with unittest.mock.patch(
            "inngest.connect._internal.isolated_worker.websockets.connect",
            side_effect=fake_connect,
        ):
            run_task = asyncio.create_task(worker.run())
            await asyncio.wait_for(first_started.wait(), timeout=1.0)

            # Simulate conn_init changing to a new gateway before the first
            # handshake completes.
            state.close_ws()
            state.conn_init.value = (auth2, "ws://gateway-2")
            allow_first.set()

            try:
                await asyncio.wait_for(second_connected.wait(), timeout=1.0)
                active_ws: object = await asyncio.wait_for(
                    state.ws.wait_for_not_none(),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
                self.fail(
                    "IsolatedWorker.run() stalled on stale conn_init instead of reconnecting"
                )

            assert active_ws is sockets[1]
            worker.schedule_close()
            await _await_task_or_fail(
                self,
                run_task,
                timeout=1.0,
                message="IsolatedWorker.run() deadlocked on shutdown after reconnect",
            )

        assert connected_endpoints == ["ws://gateway-1", "ws://gateway-2"]
        assert sockets[0].exited is True
        assert sockets[1].exited is True
        assert state.ws.value is None

    async def test_conn_init_cleared_before_wait_does_not_deadlock(
        self,
    ) -> None:
        auth = connect_pb2.AuthData(session_token="tok", sync_token="sync")
        state = _make_state(conn_init=(auth, "ws://gateway-1"))
        worker = IsolatedWorker(
            handlers=[],
            state=state,
            logger=unittest.mock.Mock(),
        )
        fake_ws = _FakeWS()

        def clear_on_ws_set(_old: object, new: object) -> None:
            if new is fake_ws:
                state.conn_state.value = ConnectionState.CLOSED
                state.conn_init.value = None

        state.ws.on_change(clear_on_ws_set)

        class _ImmediateConnect:
            async def __aenter__(self) -> _FakeWS:
                return fake_ws

            async def __aexit__(self, *args: object) -> None:
                fake_ws.finish()

        with unittest.mock.patch(
            "inngest.connect._internal.isolated_worker.websockets.connect",
            return_value=_ImmediateConnect(),
        ):
            run_task = asyncio.create_task(worker.run())
            await _await_task_or_fail(
                self,
                run_task,
                timeout=1.0,
                message="IsolatedWorker.run() deadlocked when conn_init cleared before wait",
            )

        assert fake_ws.exited is True
        assert state.ws.value is None

    async def test_close_during_failed_websocket_connect_exits_without_reconnect_delay(
        self,
    ) -> None:
        auth = connect_pb2.AuthData(session_token="tok", sync_token="sync")
        state = _make_state(conn_init=(auth, "ws://gateway-1"))
        worker = IsolatedWorker(
            handlers=[],
            state=state,
            logger=unittest.mock.Mock(),
        )

        connect_started = asyncio.Event()
        allow_fail = asyncio.Event()

        class _FailingConnect:
            async def __aenter__(self) -> _FakeWS:
                connect_started.set()
                await allow_fail.wait()
                raise OSError("connection refused")

            async def __aexit__(self, *args: object) -> None:
                pass

        with unittest.mock.patch(
            "inngest.connect._internal.isolated_worker.websockets.connect",
            return_value=_FailingConnect(),
        ):
            run_task = asyncio.create_task(worker.run())
            await asyncio.wait_for(connect_started.wait(), timeout=1.0)

            worker.schedule_close()
            await asyncio.wait_for(
                state.conn_state.wait_for(ConnectionState.CLOSED),
                timeout=1.0,
            )
            allow_fail.set()

            # RECONNECTION_DELAY_SEC is 5s; shutdown should finish immediately.
            await _await_task_or_fail(
                self,
                run_task,
                timeout=1.0,
                message="IsolatedWorker.run() slept RECONNECTION_DELAY_SEC after shutdown",
            )

        assert state.conn_state.value == ConnectionState.CLOSED
