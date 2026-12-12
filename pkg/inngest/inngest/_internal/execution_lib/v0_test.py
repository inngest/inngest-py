from __future__ import annotations

import fastapi
import fastapi.testclient
import httpx
import pytest

import inngest
import inngest.fast_api


class _Workflow:
    def __init__(self, is_sync: bool) -> None:
        self.error: Exception | None = None
        self.calls: list[str] = []
        workflow = self

        class AsyncMiddleware(inngest.Middleware):
            async def before_execution(self) -> None:
                workflow.calls.append("before_execution")
                if workflow.error is not None:
                    raise workflow.error

        class SyncMiddleware(inngest.MiddlewareSync):
            def before_execution(self) -> None:
                workflow.calls.append("before_execution")
                if workflow.error is not None:
                    raise workflow.error

        client = inngest.Inngest(
            app_id="middleware-replay",
            is_production=False,
        )

        def first_sync() -> str:
            self.calls.append("first")
            return "first result"

        def second_sync() -> str:
            self.calls.append("second")
            return "second result"

        async def first_async() -> str:
            return first_sync()

        async def second_async() -> str:
            return second_sync()

        def sync_fn(ctx: inngest.ContextSync) -> str:
            first = ctx.step.run("first", first_sync)
            self.calls.append("continued")
            second = ctx.step.run("second", second_sync)
            return first + second

        async def async_fn(ctx: inngest.Context) -> str:
            first = await ctx.step.run("first", first_async)
            self.calls.append("continued")
            second = await ctx.step.run("second", second_async)
            return first + second

        middleware: type[inngest.MiddlewareSync] | type[inngest.Middleware] = (
            SyncMiddleware if is_sync else AsyncMiddleware
        )
        self.fn = client.create_function(
            fn_id="workflow",
            trigger=inngest.TriggerEvent(event="start"),
            middleware=[middleware],
        )(sync_fn if is_sync else async_fn)
        self.app = fastapi.FastAPI()
        inngest.fast_api.serve(self.app, client, [self.fn])

    def request(
        self,
        http: fastapi.testclient.TestClient,
        memos: dict[str, object],
    ) -> httpx.Response:
        event = {"name": "start", "data": {}}
        return http.post(
            "/api/inngest",
            params={"fnId": self.fn.id},
            json={
                "ctx": {
                    "run_id": "middleware-run",
                    "attempt": 0,
                    "disable_immediate_execution": False,
                    "stack": {"stack": []},
                },
                "event": event,
                "events": [event],
                "steps": memos,
                "use_api": False,
            },
        )


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize(
    "error_class", [RuntimeError, inngest.NonRetriableError]
)
def test_before_execution_error_stops_replayed_function(
    is_sync: bool, error_class: type[Exception]
) -> None:
    workflow = _Workflow(is_sync)
    with fastapi.testclient.TestClient(workflow.app) as http:
        workflow.error = error_class("middleware setup failed")
        initial_failure = workflow.request(http, {})
        assert initial_failure.status_code == 500
        assert workflow.calls == ["before_execution"]

        workflow.error = None
        workflow.calls.clear()
        first = workflow.request(http, {})
        assert first.status_code == 206
        assert workflow.calls == ["before_execution", "first"]
        step = first.json()[0]
        assert step["op"] == "StepRun"

        workflow.error = error_class("middleware setup failed")
        workflow.calls.clear()
        replay = workflow.request(http, {step["id"]: {"data": step["data"]}})
        assert replay.status_code == 500
        assert workflow.calls == ["before_execution"]
        assert replay.json()["name"] == error_class.__name__
        assert replay.json()["message"] == "middleware setup failed"
        assert replay.headers.get("x-inngest-no-retry") == (
            initial_failure.headers.get("x-inngest-no-retry")
        )


@pytest.mark.parametrize("is_sync", [False, True])
def test_successful_before_execution_preserves_step_replay(
    is_sync: bool,
) -> None:
    workflow = _Workflow(is_sync)
    with fastapi.testclient.TestClient(workflow.app) as http:
        first = workflow.request(http, {})
        assert first.status_code == 206
        step = first.json()[0]
        memos: dict[str, object] = {step["id"]: {"data": step["data"]}}

        workflow.calls.clear()
        second = workflow.request(http, memos)
        assert second.status_code == 206
        assert workflow.calls == ["before_execution", "continued", "second"]
        step = second.json()[0]
        memos[step["id"]] = {"data": step["data"]}

        workflow.calls.clear()
        completed = workflow.request(http, memos)
        assert completed.status_code == 200
        assert completed.json() == "first resultsecond result"
        assert workflow.calls == ["continued", "before_execution"]
