"""Durable writes of the Hub's own state (check results) off its network loop."""
import asyncio


class StorageIO:
    """Serialize owned durable calls without blocking the Hub's network loop."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.pending = 0

    async def call(self, function, *args, **kwargs):
        self.pending += 1
        try:
            async with self.lock:
                task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
                cancelled = False
                while True:
                    try:
                        result = await asyncio.shield(task)
                        break
                    except asyncio.CancelledError:
                        if task.cancelled():
                            raise
                        cancelled = True
                    except Exception:
                        if cancelled:
                            raise asyncio.CancelledError from None
                        raise
                if cancelled:
                    raise asyncio.CancelledError
                return result
        finally:
            self.pending -= 1
