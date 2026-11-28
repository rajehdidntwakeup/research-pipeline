"""Poll and cancel background Responses jobs with one bounded resubmission."""

import time
from collections.abc import Callable


class JobError(RuntimeError):
    pass


def wait_for_batch(job, retrieve: Callable, cancel: Callable, *, timeout: float,
                   clock=time.monotonic, sleep=time.sleep, poll_seconds=5):
    deadline = clock() + timeout
    while job.status in {"validating", "in_progress", "finalizing", "cancelling"}:
        remaining = deadline - clock()
        if remaining <= 0:
            job = cancel(job.id)
            if job.status == "completed":
                return job
            raise JobError(f"Batch {job.id} exceeded its deadline; cancellation status: {job.status}")
        sleep(min(remaining, poll_seconds))
        remaining = deadline - clock()
        if remaining > 0:
            job = retrieve(job.id, timeout=min(120, remaining))
    return job


def wait_for_response(submit: Callable, retrieve: Callable, cancel: Callable, *,
                      window: str, observe: Callable, clock=time.monotonic, sleep=time.sleep,
                      poll_seconds: float = 5):
    """Every submission uses the caller's own reservation and accounting."""
    timeout = {"2h": 2, "8h": 8}[window] * 3600 * 1.5
    for attempt in range(2):
        response = submit()
        deadline = clock() + timeout
        while response.status in ("queued", "in_progress"):
            remaining = deadline - clock()
            if remaining <= 0:
                cancelled = cancel(response.id)
                if cancelled.status == "completed":
                    return cancelled
                observe(cancelled, f"Background job {response.id} timed out and cancellation returned {cancelled.status}")
                if cancelled.status not in {"cancelled", "canceled", "failed", "incomplete"}:
                    raise JobError("Cancellation unconfirmed; resubmission would duplicate active work")
                break
            sleep(min(poll_seconds, remaining))
            remaining = deadline - clock()
            if remaining > 0:
                response = retrieve(response.id, timeout=min(remaining, 120))
        else:
            return response
        if attempt == 1:
            raise JobError("Background job exceeded the deadline on both submissions")
    raise AssertionError("unreachable")
