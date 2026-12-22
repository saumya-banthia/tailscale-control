import asyncio
import logging
import sys
import types
import unittest
from unittest.mock import patch


def _install_decky_plugin_stub():
    if "decky_plugin" in sys.modules:
        return
    stub = types.ModuleType("decky_plugin")
    stub.DECKY_HOME = "/tmp/decky-home"
    stub.DECKY_PLUGIN_SETTINGS_DIR = "/tmp/decky-settings"
    stub.DECKY_PLUGIN_LOG_DIR = "/tmp/decky-logs"
    stub.logger = logging.getLogger("tailscale-control-test")
    sys.modules["decky_plugin"] = stub


_install_decky_plugin_stub()

import main  # noqa: E402


STATUS_OUTPUT = (
    "100.64.0.1   deck-local  user@  linux  -\n"
    "100.64.0.2   exit-nyc    user@  linux  idle; exit node\n"
    "# Health check:\n"
    "100.64.0.3   phone       user@  linux  offline\n"
).encode()


class FakeProcess:
    def __init__(self, returncode=0, stdout=b"", hang=False, ignore_terminate=False):
        self.returncode = None if hang else returncode
        self._exit_code = returncode
        self._stdout = stdout
        self._hang = hang
        self._ignore_terminate = ignore_terminate
        self.terminated = False
        self.killed = False
        self.wait_calls = 0
        self._done = asyncio.Event()
        if not hang:
            self._done.set()

    async def wait(self):
        self.wait_calls += 1
        if self._hang and not self.killed and not (self.terminated and not self._ignore_terminate):
            await self._done.wait()
        if self.returncode is None:
            if self.killed:
                self.returncode = -9
            elif self.terminated:
                self.returncode = -15
            else:
                self.returncode = self._exit_code
        return self.returncode

    async def communicate(self):
        await self.wait()
        return self._stdout, b""

    def terminate(self):
        self.terminated = True
        if not self._ignore_terminate:
            self._hang = False
            self._done.set()

    def kill(self):
        self.killed = True
        self._hang = False
        self._done.set()


class TailscalePluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = main.Plugin()

    def _patch_subprocess(self, process):
        async def _create(*args, **kwargs):
            process.cmd = args
            process.kwargs = kwargs
            return process

        return patch("main.asyncio.create_subprocess_exec", side_effect=_create)

    async def test_up_success(self):
        proc = FakeProcess(returncode=0)
        with self._patch_subprocess(proc):
            result = await self.plugin.up(node_ip="100.64.0.2")
        self.assertTrue(result)
        self.assertEqual(proc.cmd[0:2], ("tailscale", "up"))

    async def test_up_nonzero_returncode(self):
        proc = FakeProcess(returncode=1)
        with self._patch_subprocess(proc):
            result = await self.plugin.up()
        self.assertFalse(result)

    async def test_down_success(self):
        proc = FakeProcess(returncode=0)
        with self._patch_subprocess(proc):
            result = await self.plugin.down()
        self.assertTrue(result)
        self.assertEqual(proc.cmd, ("tailscale", "down"))

    async def test_down_nonzero_returncode(self):
        proc = FakeProcess(returncode=1)
        with self._patch_subprocess(proc):
            result = await self.plugin.down()
        self.assertFalse(result)

    async def test_down_exception_returns_false(self):
        with patch(
            "main.asyncio.create_subprocess_exec",
            side_effect=FileNotFoundError("tailscale"),
        ):
            result = await self.plugin.down()
        self.assertFalse(result)

    async def test_get_tailscale_state_success(self):
        proc = FakeProcess(returncode=0)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_state()
        self.assertTrue(result)

    async def test_get_tailscale_state_nonzero_returncode(self):
        proc = FakeProcess(returncode=1)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_state()
        self.assertFalse(result)

    async def test_exit_node_list_success(self):
        proc = FakeProcess(returncode=0, stdout=STATUS_OUTPUT)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_exit_node_ip_list()
        self.assertEqual(result, ["100.64.0.2 (exit-nyc)"])

    async def test_exit_node_list_nonzero_returncode(self):
        proc = FakeProcess(returncode=1, stdout=STATUS_OUTPUT)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_exit_node_ip_list()
        self.assertIsNone(result)

    async def test_device_status_success(self):
        proc = FakeProcess(returncode=0, stdout=STATUS_OUTPUT)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_device_status()
        self.assertEqual(
            result,
            {
                "name": ["deck-local", "exit-nyc", "phone"],
                "status": ["-", "idle", "offline"],
            },
        )

    async def test_device_status_nonzero_returncode(self):
        proc = FakeProcess(returncode=1, stdout=STATUS_OUTPUT)
        with self._patch_subprocess(proc):
            result = await self.plugin.get_tailscale_device_status()
        self.assertIsNone(result)

    async def _assert_timeout_reaps(self, coro_factory, expected):
        proc = FakeProcess(returncode=0, stdout=STATUS_OUTPUT, hang=True)
        with self._patch_subprocess(proc), patch.object(main, "TAILSCALE_CMD_TIMEOUT", 0.05):
            result = await coro_factory()
        self.assertEqual(result, expected)
        self.assertTrue(proc.terminated or proc.killed)
        self.assertIsNotNone(proc.returncode)
        self.assertGreaterEqual(proc.wait_calls, 1)

    async def test_up_timeout_terminates_process(self):
        await self._assert_timeout_reaps(self.plugin.up, False)

    async def test_down_timeout_terminates_process(self):
        await self._assert_timeout_reaps(self.plugin.down, False)

    async def test_state_timeout_terminates_process(self):
        await self._assert_timeout_reaps(self.plugin.get_tailscale_state, False)

    async def test_exit_node_list_timeout_terminates_process(self):
        await self._assert_timeout_reaps(self.plugin.get_tailscale_exit_node_ip_list, None)

    async def test_device_status_timeout_terminates_process(self):
        await self._assert_timeout_reaps(self.plugin.get_tailscale_device_status, None)

    async def test_timeout_kills_process_that_ignores_terminate(self):
        proc = FakeProcess(
            returncode=0,
            stdout=STATUS_OUTPUT,
            hang=True,
            ignore_terminate=True,
        )
        with self._patch_subprocess(proc), patch.object(
            main, "TAILSCALE_CMD_TIMEOUT", 0.05
        ), patch.object(main, "_PROCESS_STOP_TIMEOUT", 0.05):
            result = await self.plugin.get_tailscale_state()
        self.assertFalse(result)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertEqual(proc.returncode, -9)

    async def test_real_sleep_process_is_reaped_on_timeout(self):
        real_create = asyncio.create_subprocess_exec
        spawned = []

        async def _spawn_sleep(*args, **kwargs):
            proc = await real_create(
                "sleep",
                "30",
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
            )
            spawned.append(proc)
            return proc

        with patch("main.asyncio.create_subprocess_exec", side_effect=_spawn_sleep), patch.object(
            main, "TAILSCALE_CMD_TIMEOUT", 0.1
        ):
            result = await self.plugin.get_tailscale_state()

        self.assertFalse(result)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].returncode)
        self.assertNotEqual(spawned[0].returncode, 0)


if __name__ == "__main__":
    unittest.main()
