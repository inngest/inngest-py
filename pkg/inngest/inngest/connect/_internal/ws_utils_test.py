import unittest.mock

from websockets.exceptions import ConnectionClosedOK

from .models import ConnectionState, State
from .value_watcher import ValueWatcher
from .ws_utils import safe_send


class TestSafeSend(unittest.IsolatedAsyncioTestCase):
    async def test_connection_closed_during_send(self) -> None:
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                original = unittest.mock.AsyncMock()
                replacement = unittest.mock.AsyncMock()
                state = State(
                    conn_id=ValueWatcher(None),
                    conn_init=ValueWatcher(None),
                    conn_state=ValueWatcher(ConnectionState.ACTIVE),
                    exclude_gateways=ValueWatcher([]),
                    extend_lease_interval=ValueWatcher(None),
                    fatal_error=ValueWatcher(None),
                    init_handshake_complete=ValueWatcher(True),
                    pending_request_count=ValueWatcher(0),
                    ws=ValueWatcher(original),
                )
                error = ConnectionClosedOK(None, None)

                def fail_send(message: bytes) -> None:
                    if replaced:
                        state.ws.value = replacement
                    raise error

                original.send.side_effect = fail_send
                result = await safe_send(unittest.mock.Mock(), state, b"ping")

                self.assertIs(result, error)
                if replaced:
                    self.assertIs(state.ws.value, replacement)
                    self.assertIs(
                        state.conn_state.value, ConnectionState.ACTIVE
                    )
                else:
                    self.assertIsNone(state.ws.value)
                    self.assertIs(
                        state.conn_state.value, ConnectionState.RECONNECTING
                    )
