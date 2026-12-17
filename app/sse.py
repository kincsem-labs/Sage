from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator, Any

from fastapi.responses import StreamingResponse

HEARTBEAT_SECONDS = 15.0

logger = logging.getLogger("app")


def sse_event(kind: str, data: dict[str, Any]) -> str:
    payload = {"type": kind}
    payload.update(data)
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def heartbeat(
    gen: AsyncIterator[dict[str, Any]],
) -> AsyncIterator[str]:
    iterator = gen.__aiter__()
    next_task = asyncio.ensure_future(anext(iterator))
    try:
        while True:
            try:
                done, _ = await asyncio.wait({next_task}, timeout=HEARTBEAT_SECONDS)
                if done:
                    item = next_task.result()
                    yield sse_event(item.get("type", "event"), item)
                    next_task = asyncio.ensure_future(anext(iterator))
                else:
                    yield ": ping\n\n"
            except StopAsyncIteration:
                break
    except Exception:
        logger.exception("SSE stream failed")
        raise
    finally:
        next_task.cancel()
        try:
            await next_task
        except BaseException:
            pass
        # QA-L2: close the INNER turn generator eagerly. Without this, a
        # mid-stream client disconnect abandons us parked at a yield while
        # holding the last item; the inner generator's finally (persist +
        # ghost-row discard + end_inflight) then waited for async-gen GC
        # finalization -- the window in which empty partial rows stayed
        # queryable and rendered as blank bubbles on reload. aclose() drives
        # GeneratorExit through those cleanup handlers right now; it is a
        # no-op on an exhausted or already-closed generator.
        close = getattr(iterator, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception:
                logger.debug(
                    "turn generator close raced the disconnect", exc_info=True
                )


def sse_response(gen: AsyncIterator[dict[str, Any]]) -> StreamingResponse:
    return StreamingResponse(
        heartbeat(gen),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
