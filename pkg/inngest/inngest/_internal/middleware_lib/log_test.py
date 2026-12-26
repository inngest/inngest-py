import logging
import typing

import fastapi
import fastapi.testclient
import httpx
import pytest

import inngest
import inngest.fast_api


def _request(
    client: inngest.Inngest,
    fn: inngest.Function[typing.Any],
) -> httpx.Response:
    app = fastapi.FastAPI()
    inngest.fast_api.serve(app, client, [fn])
    event = {"name": "start", "data": {}}
    with fastapi.testclient.TestClient(app) as http:
        return http.post(
            "/api/inngest",
            params={"fnId": fn.id, "stepId": "step"},
            json={
                "ctx": {
                    "run_id": "run",
                    "attempt": 0,
                    "disable_immediate_execution": False,
                    "stack": {"stack": []},
                },
                "event": event,
                "events": [event],
                "steps": {},
                "use_api": False,
            },
        )


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize("in_step", [False, True])
def test_uncaught_errors_log_tracebacks(
    caplog: pytest.LogCaptureFixture, is_sync: bool, in_step: bool
) -> None:
    logger = logging.getLogger("inngest-test-errors")
    client = inngest.Inngest(app_id="test", is_production=False, logger=logger)
    error = ValueError("failed user operation")

    def fail() -> None:
        raise error

    async def fail_async() -> None:
        fail()

    def sync(ctx: inngest.ContextSync) -> None:
        if in_step:
            ctx.step.run("failing-step", fail)
        else:
            fail()

    async def async_fn(ctx: inngest.Context) -> None:
        if in_step:
            await ctx.step.run("failing-step", fail_async)
        else:
            fail()

    fn = client.create_function(
        fn_id="fn", trigger=inngest.TriggerEvent(event="start")
    )(sync if is_sync else async_fn)

    with caplog.at_level(logging.ERROR, logger=logger.name):
        response = _request(client, fn)

    assert response.status_code == (206 if in_step else 500)
    assert "failed user operation" in response.text
    records = [r for r in caplog.records if r.name == logger.name]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is error
    assert "Traceback (most recent call last)" in caplog.text
    assert "raise error" in caplog.text


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("retry_after", [False, True])
def test_error_logging_respects_quiet(
    caplog: pytest.LogCaptureFixture,
    is_sync: bool,
    quiet: bool,
    retry_after: bool,
) -> None:
    logger = logging.getLogger("inngest-test-quiet")
    client = inngest.Inngest(app_id="test", is_production=False, logger=logger)
    error = (
        inngest.RetryAfterError("retry later", 1000, quiet=quiet)
        if retry_after
        else inngest.NonRetriableError("stop retrying", quiet=quiet)
    )

    def sync(ctx: inngest.ContextSync) -> None:
        raise error

    async def async_fn(ctx: inngest.Context) -> None:
        raise error

    fn = client.create_function(
        fn_id="fn", trigger=inngest.TriggerEvent(event="start")
    )(sync if is_sync else async_fn)

    with caplog.at_level(logging.ERROR, logger=logger.name):
        response = _request(client, fn)

    assert response.status_code == 500
    assert str(error) in response.text
    if retry_after:
        assert "retry-after" in response.headers
    else:
        assert response.headers["x-inngest-no-retry"] == "true"
    records = [r for r in caplog.records if r.name == logger.name]
    assert len(records) == (0 if quiet else 1)


@pytest.mark.parametrize("is_sync", [False, True])
@pytest.mark.parametrize("caught_error", [False, True])
@pytest.mark.parametrize("in_step", [False, True])
def test_successful_functions_do_not_log_errors(
    caplog: pytest.LogCaptureFixture,
    is_sync: bool,
    caught_error: bool,
    in_step: bool,
) -> None:
    logger = logging.getLogger("inngest-test-success")
    client = inngest.Inngest(app_id="test", is_production=False, logger=logger)

    def work() -> str:
        if caught_error:
            try:
                raise ValueError("handled by user")
            except ValueError:
                pass
        return "ok"

    def sync(ctx: inngest.ContextSync) -> str:
        if in_step:
            return ctx.step.run("successful-step", work)
        return work()

    async def async_fn(ctx: inngest.Context) -> str:
        if in_step:
            return await ctx.step.run("successful-step", work_async)
        return work()

    async def work_async() -> str:
        return work()

    fn = client.create_function(
        fn_id="fn", trigger=inngest.TriggerEvent(event="start")
    )(sync if is_sync else async_fn)

    with caplog.at_level(logging.ERROR, logger=logger.name):
        response = _request(client, fn)

    assert response.status_code == (206 if in_step else 200)
    if in_step:
        assert response.json()[0]["data"] == "ok"
    else:
        assert response.json() == "ok"
    assert not [r for r in caplog.records if r.name == logger.name]
