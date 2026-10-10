"""Which project is the current code working for?

Proxy identity is project-scoped, but the project id is not (and should not be)
threaded through ~30 function signatures between a job's entry point and the
HTTP call that finally reaches the target site. Instead the job entry point
(``main.process_claimed_job``) opens a ``project_scope(project_id)``, and the
single choke points that talk to target sites resolve the project from it.

Properties that make this safe in Odito's threading model:

* ``ContextVar`` - isolated per thread AND per asyncio task, so concurrent jobs
  for different projects never see each other's value (unlike a global or a
  thread-local, which a long-lived pool thread would carry into the next job).
* The scope is always reset on exit (token reset), so a job that runs inline on
  the poller's event loop cannot leak its project into the next job.
* ``ThreadPoolExecutor`` threads do NOT inherit the context, so every
  ``executor.submit`` inside a job must go through ``submit_in_scope`` (it hands
  the submitting context to the worker for the duration of that one call).
  A pool call that forgets this simply has no project: it connects directly
  and is counted in the ``unscoped_requests`` stat, so omissions are visible,
  never silently attributed to the wrong project.
"""

from __future__ import annotations

import contextlib
import contextvars
from concurrent.futures import Executor, Future
from typing import Callable, Optional

_current_project: contextvars.ContextVar = contextvars.ContextVar("odito_proxy_project", default=None)


def current_project_id() -> Optional[str]:
    return _current_project.get()


@contextlib.contextmanager
def project_scope(project_id: Optional[str]):
    """Run the enclosed code on behalf of ``project_id`` (None/'' = no project)."""
    token = _current_project.set(str(project_id) if project_id else None)
    try:
        yield
    finally:
        _current_project.reset(token)


def submit_in_scope(executor: Executor, fn: Callable, *args, **kwargs) -> Future:
    """``executor.submit`` that carries the caller's project scope into the worker thread."""
    ctx = contextvars.copy_context()
    return executor.submit(ctx.run, fn, *args, **kwargs)


def map_in_scope(executor: Executor, fn: Callable, *iterables):
    """``executor.map`` that carries the caller's project scope into every worker call."""
    ctx = contextvars.copy_context()
    return executor.map(lambda *a: ctx.copy().run(fn, *a), *iterables)  # copy(): one Context cannot be entered by 2 threads
