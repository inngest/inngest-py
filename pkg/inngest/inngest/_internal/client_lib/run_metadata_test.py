import asyncio
import json

import httpx
import pytest

import inngest
from inngest._internal import net


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("status", [204, 302, 503])
def test_set_run_metadata(sync: bool, status: int) -> None:
    client = inngest.Inngest(app_id="example", is_production=False)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    transport = httpx.MockTransport(respond)
    client._http_client._http_client_sync = httpx.Client(transport=transport)
    client._http_client._http_client = net.ThreadAwareAsyncHTTPClient(
        transport=transport
    ).initialize()

    def write() -> None:
        values = {"state": "parsed", "rows": 12}
        if sync:
            client.set_run_metadata_sync(run_id="run-1", values=values)
        else:
            asyncio.run(client.set_run_metadata(run_id="run-1", values=values))

    if status == 204:
        write()
    else:
        with pytest.raises(Exception, match=str(status)):
            write()

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/runs/run-1/metadata"
    assert json.loads(request.content) == {
        "target": {"run_id": "run-1"},
        "metadata": [
            {
                "kind": "userland.default",
                "op": "set",
                "values": {"state": "parsed", "rows": 12},
            }
        ],
    }
