from __future__ import annotations

import datetime
import typing

import fastapi
import fastapi.testclient
import httpx
import pytest

import inngest
import inngest.fast_api


class _Workflow:
    def __init__(
        self,
        is_sync: bool,
        recovery: typing.Literal["raise", "continue", "return"] = "raise",
        catch_error: type[Exception] = Exception,
    ) -> None:
        self.error: Exception | None = None
        self.callback_error: Exception | None = None
        self.output_errors: list[Exception | None] = []
        self.calls: list[str] = []
        workflow = self

        class AsyncMiddleware(inngest.Middleware):
            async def before_execution(self) -> None:
                workflow.calls.append("before_execution")
                if workflow.error is not None:
                    raise workflow.error

            async def transform_output(
                self, result: inngest.TransformOutputResult
            ) -> None:
                workflow.output_errors.append(result.error)

        class SyncMiddleware(inngest.MiddlewareSync):
            def before_execution(self) -> None:
                workflow.calls.append("before_execution")
                if workflow.error is not None:
                    raise workflow.error

            def transform_output(
                self, result: inngest.TransformOutputResult
            ) -> None:
                workflow.output_errors.append(result.error)

        client = inngest.Inngest(
            app_id="middleware-replay",
            is_production=False,
        )

        def first_sync() -> str:
            self.calls.append("first")
            if self.callback_error is not None:
                raise self.callback_error
            return "first result"

        def second_sync() -> str:
            self.calls.append("second")
            return "second result"

        async def first_async() -> str:
            return first_sync()

        async def second_async() -> str:
            return second_sync()

        def sync_fn(ctx: inngest.ContextSync) -> str:
            try:
                first = ctx.step.run("first", first_sync)
            except catch_error:
                if recovery == "raise":
                    raise
                self.calls.append("caught")
                if recovery == "return":
                    return "recovered"
                first = "recovered"
            self.calls.append("continued")
            second = ctx.step.run("second", second_sync)
            return first + second

        async def async_fn(ctx: inngest.Context) -> str:
            try:
                first = await ctx.step.run("first", first_async)
            except catch_error:
                if recovery == "raise":
                    raise
                self.calls.append("caught")
                if recovery == "return":
                    return "recovered"
                first = "recovered"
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
        attempt: int = 0,
    ) -> httpx.Response:
        event = {"name": "start", "data": {}}
        return http.post(
            "/api/inngest",
            params={"fnId": self.fn.id},
            json={
                "ctx": {
                    "run_id": "middleware-run",
                    "attempt": attempt,
                    "max_attempts": 3,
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


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize("recovery", ["continue", "return"])
@pytest.mark.parametrize(
    "error_kind", ["runtime", "non_retriable", "retry_after"]
)
def test_middleware_error_bypasses_step_recovery(
    is_sync: bool,
    recovery: typing.Literal["continue", "return"],
    error_kind: str,
) -> None:
    workflow = _Workflow(is_sync, recovery)
    error: Exception
    if error_kind == "non_retriable":
        error = inngest.NonRetriableError("middleware setup failed")
    elif error_kind == "retry_after":
        error = inngest.RetryAfterError(
            "middleware setup failed", datetime.datetime(2030, 1, 1)
        )
    else:
        error = RuntimeError("middleware setup failed")

    with fastapi.testclient.TestClient(workflow.app) as http:
        workflow.error = error
        initial_failure = workflow.request(http, {})
        assert initial_failure.status_code == 500
        assert workflow.calls == ["before_execution"]

        workflow.error = None
        first = workflow.request(http, {})
        assert first.status_code == 206
        step = first.json()[0]

        workflow.error = error
        workflow.calls.clear()
        workflow.output_errors.clear()
        replay = workflow.request(http, {step["id"]: {"data": step["data"]}})

        assert replay.status_code == 500
        assert workflow.calls == ["before_execution"]
        assert replay.json()["name"] == type(error).__name__
        assert replay.json()["message"] == "middleware setup failed"
        assert workflow.output_errors == [error]
        assert workflow.output_errors[0] is error
        assert replay.headers.get("x-inngest-no-retry") == (
            initial_failure.headers.get("x-inngest-no-retry")
        )
        assert replay.headers.get("retry-after") == initial_failure.headers.get(
            "retry-after"
        )


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize("catch_error", [Exception, inngest.StepError])
def test_memoized_step_error_remains_recoverable(
    is_sync: bool, catch_error: type[Exception]
) -> None:
    workflow = _Workflow(is_sync, "continue", catch_error)
    workflow.callback_error = RuntimeError("tool failed")
    with fastapi.testclient.TestClient(workflow.app) as http:
        first = workflow.request(http, {}, attempt=2)
        assert first.status_code == 206
        step = first.json()[0]
        assert step["op"] == "StepFailed"

        workflow.calls.clear()
        replay = workflow.request(http, {step["id"]: {"error": step["error"]}})
        assert replay.status_code == 206
        assert replay.json()[0]["data"] == "second result"
        assert workflow.calls == [
            "before_execution",
            "caught",
            "continued",
            "second",
        ]


@pytest.mark.parametrize("is_sync", [False, True])
def test_callback_error_remains_recoverable(is_sync: bool) -> None:
    workflow = _Workflow(is_sync, "continue")
    workflow.callback_error = inngest.NonRetriableError("tool failed")
    with fastapi.testclient.TestClient(workflow.app) as http:
        response = workflow.request(http, {})
        assert response.status_code == 206
        assert response.json()[0]["data"] == "second result"
        assert workflow.calls == [
            "before_execution",
            "first",
            "caught",
            "continued",
            "second",
        ]
