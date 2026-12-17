"""Single-worker off-thread task runner.

One worker serializes side-effecting tasks (e.g., concurrent calibrations
writing the same snapshot file); it does NOT serialize against the tracking
loop, which runs on the main thread. Callers submit blocking work here so it
never runs on the MQTT callback thread. Exceptions from a task never reach
the caller: they go to the submitter's ``on_error`` hook, or are reported
loudly on stderr.
"""

import sys
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor


class TaskRunner:
    """Submit tasks to one worker thread so side-effecting tasks serialize."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="resilience-worker"
        )

    def submit(
        self,
        fn: Callable[[], None],
        on_error: Callable[[Exception], object] | None = None,
    ) -> Future:
        """Run ``fn()`` on the worker thread; return the executor's Future.

        On Exception, invoke ``on_error(e)`` if given, else print a loud
        stderr report. The failure is contained on the worker: it does not
        propagate to the caller that submitted the task.
        """

        def guarded() -> None:
            try:
                fn()
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                else:
                    print(f"[offthread] task failed: {e}", file=sys.stderr)

        return self._executor.submit(guarded)

    def shutdown(self, wait: bool = True) -> None:
        """Delegate to the underlying executor."""
        self._executor.shutdown(wait=wait)
