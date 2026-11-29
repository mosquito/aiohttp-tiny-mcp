"""Middlewares run around each MCP call that the dispatcher serves.

A middleware receives the exchange and the next handler. It returns the
outcome of the call:

    async def timing(ex: Exchange, handler: Handler) -> Outcome:
        started = time.perf_counter()
        try:
            return await handler(ex)
        finally:
            log.info("%s %.3f s", ex.call.target, time.perf_counter() - started)

    registry = Registry("service", "1.0", middlewares=[timing])

The first middleware of the list is the outermost one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from aiohttp_tiny_mcp.protocol.core import (
    Failure,
    FailureKind,
    Outcome,
    Rejected,
    failure_text,
)

from .exchange import Exchange

#: A function that serves one call and returns its outcome.
Handler = Callable[[Exchange], Awaitable[Outcome]]

#: A function that runs around a `Handler`. It can call the handler, replace
#: the outcome, or return an outcome without a call to the handler.
Middleware = Callable[[Exchange, Handler], Awaitable[Outcome]]


def bind(middleware: Middleware, handler: Handler) -> Handler:
    """Return a handler that runs `middleware` around `handler`."""

    async def call(ex: Exchange) -> Outcome:
        return await middleware(ex, handler)

    return call


def chain(middlewares: Sequence[Middleware], handler: Handler) -> Handler:
    """Wrap `handler` in `middlewares`. The first middleware is the outermost one."""
    if not middlewares:
        return handler
    inner = handler
    for middleware in reversed(middlewares):
        inner = bind(middleware, inner)

    async def guarded(ex: Exchange) -> Outcome:
        # An error in a middleware must fail one call, not the transport.
        try:
            return await inner(ex)
        except Rejected as e:
            return e.failure
        except Exception as e:  # noqa: BLE001 -- last resort, as for a handler
            return Failure(FailureKind.INTERNAL, failure_text(e))

    return guarded


__all__ = ["Handler", "Middleware", "chain"]
