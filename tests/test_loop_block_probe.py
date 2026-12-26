"""Loop stalls must be charged to the call site that blocked, and only to it."""
import asyncio
import pathlib
import selectors
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from utils.loop_block_probe import LoopBlockProbe, SAMPLE

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _blocking_helper(wakes=None):
    if wakes is None:
        time.sleep(0.6)
    elif not wakes.wait(timeout=5):
        raise AssertionError("watcher did not complete the sample window")


def _library_blocking_helper():
    subprocess.run(["sleep", "0.6"], check=True)


class LoopBlockProbeTests(unittest.IsolatedAsyncioTestCase):
    async def _probe(self):
        probe = LoopBlockProbe(threshold=0.1, report_seconds=3600)
        probe.start()
        self.addAsyncCleanup(probe.stop)
        await asyncio.sleep(0.15)
        return probe

    async def test_blocking_call_is_charged_to_its_site(self):
        probe = await self._probe()
        # launchd can coalesce timer wakeups. Keep the loop blocked for
        # 0.6s worth of actual watcher ticks, independent of the result
        # being asserted. Leave the real clock, stack and accounting intact.
        wakes = threading.Event()
        wait = probe._stop.wait
        remaining = round(0.6 / SAMPLE)

        def count_wait(interval):
            nonlocal remaining
            stopped = wait(interval)
            remaining -= 1
            if remaining == 0:
                wakes.set()
            return stopped

        with patch.object(probe._stop, "wait", count_wait):
            _blocking_helper(wakes)
        await asyncio.sleep(0.1)
        stalled, stalls, top = probe.snapshot()
        self.assertEqual(stalls, 1)
        self.assertGreater(stalled, 0.3)
        self.assertIn("_blocking_helper", top[0][0])

    async def test_idle_loop_is_never_charged(self):
        probe = await self._probe()
        await asyncio.sleep(0.6)
        self.assertEqual(probe.snapshot(), (0.0, 0, []))

    def test_overdue_selector_wait_depends_on_who_called_it(self):
        # Model the same late heartbeat in the loop's normal poll and a
        # synchronous selector wait inside application code.
        def frame(fn, caller=None):
            return SimpleNamespace(f_code=fn.__code__, f_lineno=fn.__code__.co_firstlineno,
                                   f_globals=fn.__globals__, f_back=caller)

        idle = frame(selectors.DefaultSelector.select, frame(asyncio.BaseEventLoop._run_once))
        busy = frame(selectors.DefaultSelector.select, frame(_blocking_helper, idle.f_back))
        probe = LoopBlockProbe(threshold=0.1, report_seconds=3600)
        probe._loop_thread = threading.get_ident()
        probe._last_tick = 0
        with patch.object(probe._stop, "wait", side_effect=[False, False, True]), \
                patch("utils.loop_block_probe.time.monotonic", return_value=1), \
                patch("utils.loop_block_probe.sys._current_frames", side_effect=[
                    {probe._loop_thread: idle}, {probe._loop_thread: busy}]):
            probe._watch()
        stalled, stalls, top = probe.snapshot()
        self.assertEqual((stalled, stalls, len(top)), (SAMPLE, 1, 1))
        self.assertIn("_blocking_helper", top[0][0])

    async def test_library_leaf_keeps_our_caller(self):
        probe = await self._probe()
        _library_blocking_helper()
        await asyncio.sleep(0.1)
        site = probe.snapshot()[2][0][0]
        self.assertTrue(site.startswith("test_loop_block_probe.py:"), site)
        self.assertIn("_library_blocking_helper <- ", site)
        self.assertIn(" -> ", site)

    async def test_shared_helper_is_charged_with_its_callers(self):
        probe = await self._probe()
        _blocking_helper()
        await asyncio.sleep(0.1)
        site = probe.snapshot()[2][0][0]
        self.assertIn("_blocking_helper <- ", site)
        self.assertIn("test_shared_helper_is_charged_with_its_callers", site)

    async def test_report_logs_and_resets_the_window(self):
        probe = await self._probe()
        _blocking_helper()
        await asyncio.sleep(0.1)
        with self.assertLogs("kg_hub.loop_block", "INFO") as logs:
            probe.report(60)
        self.assertIn("[loop:block] window=60s", logs.output[0])
        self.assertIn("_blocking_helper", logs.output[0])
        self.assertEqual(probe.snapshot(), (0.0, 0, []))

    def test_server_lifespan_starts_and_stops_the_probe(self):
        src = (ROOT / "kg_hub_server.py").read_text(encoding="utf-8")
        body = src.split("async def _application_lifespan(app):", 1)[1].split("\napp = ", 1)[0]
        self.assertIn("start_probe()", body)
        self.assertIn("await stop_probe()", body)


if __name__ == "__main__":
    unittest.main()
