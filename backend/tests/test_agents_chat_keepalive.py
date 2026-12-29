"""A quiet follower stays connected, including when resuming at an event id."""
import asyncio

import pytest

from app.agents.runtime import runs


@pytest.mark.parametrize("after", [None, "1-0"])
async def test_quiet_chat_sends_heartbeats_without_cancelling_agent(monkeypatch, after):
    release = asyncio.Event()

    async def follow(run_id, cursor):
        assert cursor == after
        await release.wait()
        yield "2-0", {"type": "done"}

    monkeypatch.setattr(runs, "follow", follow)
    monkeypatch.setattr(runs, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    stream = runs.event_stream("run", after)
    for _ in range(3):
        assert await asyncio.wait_for(anext(stream), 1) == b": keep-alive\n\n"
    release.set()
    assert b"id: 2-0\nevent: done" in await anext(stream)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_disconnect_cancels_pending_follower(monkeypatch):
    finalized = asyncio.Event()

    async def follow(run_id, after):
        try:
            await asyncio.Event().wait()
            yield "1-0", {"type": "done"}
        finally:
            finalized.set()

    monkeypatch.setattr(runs, "follow", follow)
    monkeypatch.setattr(runs, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    stream = runs.event_stream("run")
    assert await anext(stream) == b": keep-alive\n\n"
    await stream.aclose()
    assert finalized.is_set()
