"""ThreadPoolExecutor that copies the caller's contextvars into worker tasks, so
the active cost-run id (a ContextVar) survives into the pool. Drop-in replacement."""

from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor


class CtxThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor that propagates the caller's contextvars into tasks."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)
