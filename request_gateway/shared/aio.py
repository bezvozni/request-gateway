"""asyncio helpers: an await that cancellation cannot abandon, and SIGTERM.

``complete`` keeps a paid solve or an in-flight browser call running when its caller is
cancelled (the human emulator's session, the session manager's resource sessions): the
caller is cancelled once the work has ended. ``on_sigterm`` lets a service stop
cleanly when Docker stops its container; Windows has no such signal on the loop.
"""
import asyncio
import os


async def complete(awaitable):
    """Cancellation must not abandon a paid worker or an in-flight browser RPC."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if not task.cancelled():
            task.exception()
        raise


def on_sigterm(callback):
    """Call ``callback`` on SIGTERM, where the running loop can (not on Windows)."""
    if os.name != 'nt':
        import signal
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, callback)
