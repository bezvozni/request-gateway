"""Shared helpers for Hub tests."""
import asyncio


async def settle_check_save(hub):
    """Finish the Hub's file writes before the test's temp directory is removed.

    The check save writes checks.tmp in a worker thread; Windows refuses to delete a
    file a thread still holds, which failed tests at random.
    """
    task = hub._check_save_task
    if task is not None and not task.done():
        hub.stop_event.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
