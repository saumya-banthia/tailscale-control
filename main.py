import asyncio
import decky_plugin
import os
import re
import logging

os.environ["XDG_RUNTIME_DIR"] = "/run/user/1000"
# Setup environment variables
deckyHomeDir = decky_plugin.DECKY_HOME
settingsDir = decky_plugin.DECKY_PLUGIN_SETTINGS_DIR
loggingDir = decky_plugin.DECKY_PLUGIN_LOG_DIR
logger = decky_plugin.logger

# Add install directories used by https://github.com/tailscale-dev/deck-tailscale
# and Nix (https://github.com/saumya-banthia/tailscale-control/issues/7) to the PATH
user_dirs = ["/opt/tailscale", "/home/deck/.nix-profile/bin"]
current_path = os.environ["PATH"].split(":")
new_path = ":".join(
    current_path + [user_dir for user_dir in user_dirs if user_dir not in current_path]
)
os.environ["PATH"] = new_path
# Setup backend logger
logger.setLevel(logging.DEBUG)  # can be changed to logging.DEBUG for debugging issues
logger.info("[backend] Settings path: {}".format(settingsDir))

TAILSCALE_CMD_TIMEOUT = 10
_PROCESS_STOP_TIMEOUT = 1


async def _terminate_process(proc):
    """Stop a subprocess if it is still running and reap it."""
    if proc is None:
        return
    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=_PROCESS_STOP_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    try:
        await proc.wait()
    except Exception as e:
        logger.error(e, "error")


async def _run_tailscale(*cmd, stdout=None, stderr=None, timeout=None):
    """
    Run a tailscale CLI command without blocking the event loop.

    Returns:
        tuple: (returncode, stdout_bytes). returncode is None on timeout or spawn failure.
    """
    if timeout is None:
        timeout = TAILSCALE_CMD_TIMEOUT
    proc = None
    try:
        kwargs = {}
        if stdout is not None:
            kwargs["stdout"] = stdout
        if stderr is not None:
            kwargs["stderr"] = stderr
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        if stdout == asyncio.subprocess.PIPE:
            stdout_data, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode, stdout_data
        await asyncio.wait_for(proc.wait(), timeout=timeout)
        return proc.returncode, None
    except asyncio.TimeoutError:
        logger.error("Timed out running: %s", " ".join(str(part) for part in cmd))
        await _terminate_process(proc)
        return None, None
    except Exception:
        if proc is not None and proc.returncode is None:
            await _terminate_process(proc)
        raise


class Plugin:
    async def up(
        self,
        node_ip="",
        allow_lan_access=True,
        custom_flags="",
        login_server="",
    ):
        """
        Bring up the Tailscale connection.

        Args:
            node_ip (str): The IP address of the exit node.
            allow_lan_access (bool): Whether to allow LAN access.
            login_server (str): Tailscale login server url
            custom_flags (str): User defined flags
        Returns:
            bool: True if the Tailscale connection is successfully brought up, False otherwise.
        """
        try:
            allow_lan_access = bool(allow_lan_access)
            node_ip = str(node_ip).split()[0] if node_ip else ""
            cmd_list = ["tailscale", "up", f"--exit-node={node_ip}"]
            cmd_list.append("--exit-node-allow-lan-access=true") if node_ip != "" and allow_lan_access else None
            [cmd_list.append(elem) for elem in custom_flags.split()] if custom_flags != "" else None
            cmd_list.append(f"--login-server={login_server}") if login_server else None
            cmd_list.append("--reset")

            logger.debug(f"Tailscale up with command: {' '.join(cmd_list)}")

            returncode, _ = await _run_tailscale(*cmd_list)
            if returncode is None:
                return False
            return returncode == 0
        except Exception as e:
            logger.error(e, "error")

    async def down(self):
        """
        Bring down the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is successfully brought down, False otherwise.
        """
        try:
            returncode, _ = await _run_tailscale("tailscale", "down")
            if returncode is None:
                return False
            return returncode == 0
        except Exception as e:
            logger.error(e, "error")
            return False

    async def get_tailscale_state(self):
        """
        Get the state of the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is active, False otherwise.
        """
        try:
            returncode, _ = await _run_tailscale(
                "tailscale", "status",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if returncode is None:
                return False
            return returncode == 0
        except Exception as e:
            logger.error(e, "error")

    async def get_tailscale_exit_node_ip_list(self):
        """
        Get the exit node of the Tailscale connection.

        Returns:
            str: The IP address of the exit node.
        """
        try:
            returncode, stdout = await _run_tailscale(
                "tailscale", "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if returncode is None:
                return None
            if returncode != 0:
                logger.error("tailscale status failed with return code %s", returncode)
                return None
            output = stdout.decode()
            lines = [elem for elem in output.splitlines() if len(elem) != 0]
            ip_pattern = r"\b(?:\d{1,3}\.){3}\d{1,3}\b"
            # over-engineered regex to avoid matching "exit node" in the middle of a line
            node_pattern = ip_pattern + r".*(-|offline|online|active|idle).*exit node"
            return [
                f"{re.findall(ip_pattern, line)[0]} ({line.split()[1]})"
                for line in lines
                if re.search(node_pattern, line)
            ]
        except Exception as e:
            logger.error(e, "error")

    async def get_tailscale_device_status(self):
        """
        Get the status of Tailscale devices.

        Returns:
            dict: A dictionary containing the name and status of Tailscale devices.
        """
        try:
            returncode, stdout = await _run_tailscale(
                "tailscale", "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if returncode is None:
                return None
            if returncode != 0:
                logger.error("tailscale status failed with return code %s", returncode)
                return None
            output = stdout.decode()
            lines = [elem for elem in output.splitlines() if len(elem) != 0]
            output_dict = {
                # "ip": [],
                "name": [],
                # "type": [],
                "status": [],
            }
            for line in lines:
                parts = line.split()
                # check if first part is an ip address
                if not parts[0].count(".") == 3:
                    continue
                # output_dict["ip"].append(parts[0])
                output_dict["name"].append(parts[1])
                # output_dict["type"].append(parts[3])
                output_dict["status"].append(parts[4].replace(";", ""))
            return output_dict
        except Exception as e:
            logger.error(e, "error")
