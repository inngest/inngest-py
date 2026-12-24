from __future__ import annotations

import asyncio
import collections
import dataclasses
import typing
import unittest.mock

import inngest
from inngest._internal import (
    async_lib,
    comm_lib,
    errors,
    execution_lib,
    middleware_lib,
    net,
    server_lib,
    step_lib,
)

from .client import Inngest
from .consts import Status, Timeout
from .errors import UnstubbedStepError


def trigger(
    fn: inngest.Function[typing.Any],
    event: inngest.Event | list[inngest.Event],
    client: Inngest,
    *,
    step_stubs: dict[str, object] | None = None,
) -> _Result:
    """
    Trigger a function.

    Args:
    ----
        fn: Function to trigger.
        event: Triggering event.
        client: Mock Inngest client.
        step_stubs: Static step stubs. Keys are step IDs and values are stubs.
    """

    if not isinstance(event, list):
        event = [event]
    elif len(event) == 0:
        raise Exception("Must provide at least 1 event")

    if step_stubs is None:
        step_stubs = {}

    timings = net.ServerTimings()
    max_retries = 4
    if fn._opts.retries is not None:
        max_retries = fn._opts.retries

    run = _RunState(max_retries)

    while True:
        step_id = run.next_target()

        logger = unittest.mock.Mock()
        request = server_lib.ServerRequest(
            ctx=server_lib.ServerRequestCtx(
                attempt=run.retries[step_id],
                disable_immediate_execution=True,
                run_id="test",
                stack=server_lib.ServerRequestCtxStack(stack=run.stack),
            ),
            event=event[0],
            events=event,
            steps=run.steps,
            use_api=False,
        )
        middleware = middleware_lib.MiddlewareManager.from_client(
            client,
            {},
            timings,
        )

        memos = step_lib.StepMemos.from_raw(run.steps)

        ctx: execution_lib.Context | execution_lib.ContextSync
        if fn.is_handler_async:
            ctx = execution_lib.Context(
                attempt=request.ctx.attempt,
                event=event[0],
                events=event,
                group=step_lib.Group(),
                job_id=None,
                logger=logger,
                request_id=None,
                run_id=request.ctx.run_id,
                step=step_lib.Step(
                    client,
                    execution_lib.ExecutionV0(
                        memos,
                        middleware,
                        request,
                        step_id,
                        timings,
                    ),
                    middleware,
                    step_lib.StepIDCounter(),
                    step_id,
                ),
            )

            loop = async_lib.get_event_loop()
            if loop is None:
                loop = asyncio.new_event_loop()

            res = loop.run_until_complete(
                fn.call(
                    client,
                    ctx,
                    fn.id,
                    middleware,
                )
            )
        else:
            ctx = execution_lib.ContextSync(
                attempt=request.ctx.attempt,
                event=event[0],
                events=event,
                group=step_lib.GroupSync(),
                job_id=None,
                logger=logger,
                request_id=None,
                run_id=request.ctx.run_id,
                step=step_lib.StepSync(
                    client,
                    execution_lib.ExecutionV0Sync(
                        memos,
                        middleware,
                        request,
                        step_id,
                        timings,
                    ),
                    middleware,
                    step_lib.StepIDCounter(),
                    step_id,
                ),
            )

            res = fn.call_sync(
                client,
                ctx,
                fn.id,
                middleware,
            )

        if res.error:
            if res.final or not run.use_retry(step_id, res.error):
                return _Result(
                    error=res.error,
                    output=None,
                    status=Status.FAILED,
                )

            continue

        if res.multi:
            for step in res.multi:
                if not step.step:
                    # Unreachable
                    continue

                if step.error:
                    if not run.use_retry(step.step.id, step.error):
                        run.fail_step(step.step.id, step.error)
                    continue

                if step.step.display_name in step_stubs:
                    stub = step_stubs[step.step.display_name]
                    if stub is Timeout:
                        stub = None

                    run.complete_step(step.step.id, stub)
                    continue

                if step.step.op is server_lib.Opcode.PLANNED:
                    run.plan_step(step.step.id)
                elif step.step.op is server_lib.Opcode.SLEEP:
                    run.complete_step(step.step.id, None)
                elif step.step.op is server_lib.Opcode.STEP_RUN:
                    run.complete_step(step.step.id, step.output)
                else:
                    raise UnstubbedStepError(step.step.display_name)

            continue

        return _Result(
            error=None,
            output=res.output,
            status=Status.COMPLETED,
        )


class _RunState:
    """
    What a run has done so far, and which steps it still has to run.
    """

    def __init__(self, max_retries: int) -> None:
        # Hashed IDs of completed steps, in order, and their memoized results
        self.stack: list[str] = []
        self.steps: dict[str, object] = {}

        # Retries used, by hashed step ID. Each step has its own, and so does
        # the code outside of steps (its key is None).
        self.retries: collections.Counter[str | None] = collections.Counter()
        self._max_retries = max_retries

        # Hashed IDs of steps to run, in order
        self._planned: list[str] = []

        # Steps that failed for good, and their memoized errors
        self._failed: dict[str, object] = {}

    def plan_step(self, step_id: str) -> None:
        if step_id not in self._planned:
            self._planned.append(step_id)

    def next_target(self) -> str | None:
        """
        Get the step to run next. Returns None when it's the function's turn.
        """

        if self._planned:
            return self._planned.pop(0)

        # Every planned step is done, so the function can now see their errors.
        # Any earlier, one parallel step's error would hide the others.
        for step_id, memo in self._failed.items():
            self.complete_step(step_id, memo)
        self._failed.clear()
        return None

    def use_retry(self, step_id: str | None, err: Exception) -> bool:
        """
        Use up a retry. Returns false if the error is final.
        """

        if not errors.is_retriable(err):
            return False
        if self.retries[step_id] >= self._max_retries:
            return False

        self.retries[step_id] += 1
        if step_id is not None:
            self.plan_step(step_id)
        return True

    def fail_step(self, step_id: str, err: Exception) -> None:
        data = comm_lib.ErrorData.from_error(err)
        self._failed[step_id] = {"error": data.model_dump(mode="json")}

    def complete_step(self, step_id: str, memo: object) -> None:
        self.steps[step_id] = memo
        self.stack.append(step_id)

        # The code after this step gets a fresh set of retries
        self.retries[None] = 0


@dataclasses.dataclass
class _Result:
    error: Exception | None
    output: object
    status: Status
