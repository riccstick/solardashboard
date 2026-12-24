"""Stoppable monitor threads owned by one dashboard runtime."""

import asyncio
import threading


class PollingWorker:
    """Run a blocking poll that returns the delay until its next reading."""

    def __init__(self, name, poll):
        self._poll = poll
        self._stopping = threading.Event()
        self.wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self):
        self._thread.start()

    def _run(self):
        while not self._stopping.is_set():
            delay = self._poll()
            self.wake.wait(delay)
            self.wake.clear()

    def close(self):
        self._stopping.set()
        self.wake.set()
        if self._thread.is_alive():
            self._thread.join()


class AsyncWorker:
    """Cancel the monitor's main task on its own event loop, including during startup."""

    def __init__(self, name, run):
        self._run = run
        self._lock = threading.Lock()
        self._stopping = False
        self._task = None
        self._thread = threading.Thread(target=self._main, name=name, daemon=True)

    def start(self):
        self._thread.start()

    def _main(self):
        asyncio.run(self._serve())

    async def _serve(self):
        with self._lock:
            if self._stopping:
                return
            self._task = asyncio.current_task()
        try:
            await self._run()
        except asyncio.CancelledError:
            pass
        finally:
            with self._lock:
                self._task = None

    def close(self):
        with self._lock:
            if not self._stopping and self._task is not None:
                self._task.get_loop().call_soon_threadsafe(self._task.cancel)
            self._stopping = True
        if self._thread.is_alive():
            self._thread.join()
