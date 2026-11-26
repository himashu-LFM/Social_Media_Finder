"""
concurrency.py  —  a ThreadPoolExecutor that carries contextvars into workers.

Plain ``ThreadPoolExecutor`` worker threads start with a *fresh* context, so a
``contextvars.ContextVar`` set in the submitting thread is invisible inside the
pool. The cost accumulator (``app.common.cost``) keys every record on an active
run id held in exactly such a ContextVar, and the pipeline does all of its paid
work (Serper / Apify / LLM) inside thread pools — so without propagation every
cost record would be attributed to "no run" and silently dropped.

``CtxThreadPoolExecutor`` fixes that by running each task inside a *copy* of the
submitting thread's context. Overriding ``submit`` is enough: ``map`` is built on
``submit``. Behaviour is otherwise identical to ``ThreadPoolExecutor`` — this is a
drop-in replacement at the pool construction sites.

It is deliberately generic (it knows nothing about cost): any ContextVar set
before a task is submitted is visible inside that task.
"""

from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor


class CtxThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor that propagates the caller's contextvars into tasks."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)
