"""Verify that invoking a Function object uses its registered app ID."""

import asyncio
import contextlib
import types
import typing

import pytest

import inngest
from inngest._internal import execution_lib, middleware_lib
from inngest._internal.step_lib import base


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("target_app_id", ["caller-app", "worker-app"])
def test_invoke_function_uses_target_app(
    is_async: bool, target_app_id: str
) -> None:
    caller = inngest.Inngest(app_id="caller-app", is_production=False)
    target_client = inngest.Inngest(app_id=target_app_id, is_production=False)

    @target_client.create_function(
        fn_id="daily-report-task",
        trigger=inngest.TriggerEvent(event="reports/daily"),
    )
    def target(_ctx: inngest.ContextSync) -> str:
        return "report-result"

    report = types.SimpleNamespace(
        skip=False, error=None, output="report-result"
    )
    reported_steps: list[base.StepInfo] = []

    @contextlib.contextmanager
    def report_sync(step_info: base.StepInfo) -> typing.Iterator[object]:
        reported_steps.append(step_info)
        yield report

    @contextlib.asynccontextmanager
    async def report_async(
        step_info: base.StepInfo,
    ) -> typing.AsyncIterator[object]:
        reported_steps.append(step_info)
        yield report

    async def async_report_step(
        step_info: base.StepInfo,
    ) -> contextlib.AbstractAsyncContextManager[object]:
        return report_async(step_info)

    middleware = middleware_lib.MiddlewareManager.from_client(
        caller, raw_request=None, timings=None
    )
    counter = base.StepIDCounter()

    if is_async:
        async_step = inngest.Step(
            caller,
            typing.cast(
                execution_lib.BaseExecution,
                types.SimpleNamespace(report_step=async_report_step),
            ),
            middleware,
            counter,
            None,
        )
        result = asyncio.run(
            async_step.invoke("invoke", function=target, data={"job": "test"})
        )
    else:
        sync_step = inngest.StepSync(
            caller,
            typing.cast(
                execution_lib.BaseExecutionSync,
                types.SimpleNamespace(report_step=report_sync),
            ),
            middleware,
            counter,
            None,
        )
        result = sync_step.invoke(
            "invoke", function=target, data={"job": "test"}
        )

    assert result == "report-result"
    assert len(reported_steps) == 1
    assert reported_steps[0].opts == {
        "function_id": target.id,
        "payload": {"data": {"job": "test"}, "v": None},
        "timeout": None,
    }
