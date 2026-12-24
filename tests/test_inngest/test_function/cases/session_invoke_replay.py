"""Completed invokes replay their saved results even if sessions change."""

import json

import inngest
import pytest
import test_core.helper
from inngest._internal import server_lib

from . import base


def create(
    client: inngest.Inngest,
    framework: server_lib.Framework,
    is_sync: bool,
) -> base.Case:
    test_name = base.create_test_name(__file__)
    event_name = base.create_event_name(framework, test_name)
    child_id = f"{test_name}/child"
    state = base.BaseState()
    child_calls: list[bool] = []

    @client.create_function(
        fn_id=child_id,
        retries=0,
        trigger=inngest.TriggerEvent(event="never"),
    )
    def child(ctx: inngest.ContextSync) -> str:
        fail = ctx.event.data.get("fail") is True
        child_calls.append(fail)
        assert ctx.sessions == {
            "conversation": "override" if fail else "chat-1"
        }
        if fail:
            raise RuntimeError("expected child failure")
        return "child output"

    def fail_once(attempt: int) -> int:
        if attempt == 0:
            raise inngest.RetryAfterError("Retry the later step", 1000)
        return attempt

    def parent_sync(ctx: inngest.ContextSync) -> dict[str, object]:
        state.run_id = ctx.run_id
        ctx.sessions["conversation"] = "chat-1" if ctx.attempt == 0 else ""
        override = "override" if ctx.attempt == 0 else ""

        def invoke_failing_child() -> str:
            try:
                ctx.step.invoke_by_id(
                    "fail",
                    function_id=child_id,
                    data={"fail": True},
                    meta={"sessions": {"conversation": override}},
                )
            except inngest.StepError as err:
                assert err.name == "RuntimeError"
                return err.message
            raise AssertionError("Expected a child error")

        results = ctx.group.parallel(
            (
                lambda: ctx.step.invoke("succeed", function=child),
                invoke_failing_child,
            )
        )
        attempt = ctx.step.run("later", lambda: fail_once(ctx.attempt))
        ctx.sessions["conversation"] = ""
        with pytest.raises(ValueError, match="session IDs cannot be empty"):
            ctx.step.invoke("new-invoke", function=child)
        return {"results": results, "attempt": attempt}

    async def parent_async(ctx: inngest.Context) -> dict[str, object]:
        state.run_id = ctx.run_id
        ctx.sessions["conversation"] = "chat-1" if ctx.attempt == 0 else ""
        override = "override" if ctx.attempt == 0 else ""

        async def invoke_failing_child() -> str:
            try:
                await ctx.step.invoke_by_id(
                    "fail",
                    function_id=child_id,
                    data={"fail": True},
                    meta={"sessions": {"conversation": override}},
                )
            except inngest.StepError as err:
                assert err.name == "RuntimeError"
                return err.message
            raise AssertionError("Expected a child error")

        async def later() -> int:
            return fail_once(ctx.attempt)

        results = await ctx.group.parallel(
            (
                lambda: ctx.step.invoke("succeed", function=child),
                invoke_failing_child,
            )
        )
        attempt = await ctx.step.run("later", later)
        ctx.sessions["conversation"] = ""
        with pytest.raises(ValueError, match="session IDs cannot be empty"):
            await ctx.step.invoke("new-invoke", function=child)
        return {"results": results, "attempt": attempt}

    parent = client.create_function(
        fn_id=test_name,
        retries=1,
        trigger=inngest.TriggerEvent(event=event_name),
    )(parent_sync if is_sync else parent_async)

    async def run_test(self: base.TestClass) -> None:
        self.client.send_sync(inngest.Event(name=event_name))
        run_id = await state.wait_for_run_id()
        run = await test_core.helper.client.wait_for_run_status(
            run_id,
            test_core.helper.RunStatus.COMPLETED,
        )
        assert run.output is not None
        assert json.loads(run.output) == {
            "results": ["child output", "expected child failure"],
            "attempt": 1,
        }
        assert sorted(child_calls) == [False, True]

    return base.Case(fn=[parent, child], name=test_name, run_test=run_test)
