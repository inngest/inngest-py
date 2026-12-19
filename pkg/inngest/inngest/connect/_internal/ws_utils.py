import websockets
import websockets.exceptions

from inngest._internal import types

from . import models


async def safe_send(
    logger: types.Logger,
    state: models.State,
    message: bytes,
) -> types.MaybeError[None]:
    """
    Send a message to the WebSocket connection. If any error occurs, log and
    return the error. If the connection is closed, clear the WebSocket
    connection to trigger a reconnect.
    """

    ws = state.ws.value
    if ws is None:
        return Exception("No WebSocket connection")

    try:
        await ws.send(message)
    except websockets.exceptions.ConnectionClosed as e:
        logger.error(f"Error sending message: {e!s}", extra={"error": str(e)})
        # Connect may have replaced this socket while send was pending.
        if state.ws.value is ws:
            state.close_ws()
        return e
    except Exception as e:
        logger.error(f"Error sending message: {e!s}", extra={"error": str(e)})
        return e

    return None
