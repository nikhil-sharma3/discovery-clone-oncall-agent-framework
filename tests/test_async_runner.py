import asyncio
import unittest
from unittest.mock import patch

from src.llm.async_runner import _AsyncRunner


class AsyncRunnerTests(unittest.TestCase):
    def test_rejects_synchronous_wait_on_its_own_loop(self):
        runner = _AsyncRunner()

        async def invoke_from_runner_loop():
            with self.assertRaisesRegex(RuntimeError, "await the coroutine directly"):
                runner.run(asyncio.sleep(0))

        runner.submit(invoke_from_runner_loop()).result(timeout=2)

    def test_allows_wait_from_another_thread_even_if_loop_is_reported(self):
        runner = _AsyncRunner()
        runner.submit(asyncio.sleep(0)).result(timeout=2)

        # A caller on another thread can safely submit work to the running
        # loop. This simulates libraries that expose the loop to worker code.
        with patch(
            "src.llm.async_runner.asyncio.get_running_loop", return_value=runner._loop
        ):
            runner.run(asyncio.sleep(0))


if __name__ == "__main__":
    unittest.main()
