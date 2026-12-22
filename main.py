import asyncio
import json
import subprocess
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

            return not subprocess.run(cmd_list, timeout=10, check=False)
        except Exception as e:
            logger.error(e, "error")

    async def down(self):
        """
        Bring down the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is successfully brought down, False otherwise.
        """
        try:
            subprocess.run(["tailscale", "down"], timeout=10, check=False)
            return True
        except Exception as e:
            logger.error(e, "error")

    async def get_tailscale_state(self):
        """
        Get the state of the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is active, False otherwise.
        """
        try:
            result = not subprocess.call(
                ["tailscale", "status"], timeout=10, stdout=subprocess.DEVNULL
            )
            return result
        except Exception as e:
            logger.error(e, "error")

    async def get_tailscale_exit_node_ip_list(self):
        """
        Get the exit node of the Tailscale connection.

        Returns:
            str: The IP address of the exit node.
        """
        try:
            output = subprocess.check_output(
                ["tailscale", "status"], timeout=10, text=True
            )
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
            list: One dict per device with name, ip, status (self/active/idle/offline)
            and, for active peers, connection ("direct", "DERP(<region>)", "peer-relay").
        """
        try:
            return await _get_devices()
        except Exception as e:
            logger.error(e, "error")

    async def ping_active_peers(self):
        """
        Ping each active peer once.
        Idle peers are skipped, since pinging them would wake the connection up.

        Returns:
            dict: ip -> latency in ms, or None if there was no reply.
        """
        try:
            ips = [d["ip"] for d in await _get_devices() if d["status"] == "active"]
            return dict(zip(ips, await asyncio.gather(*map(_ping, ips))))
        except Exception as e:
            logger.error(e, "error")


async def _get_devices():
    proc = await asyncio.create_subprocess_exec(
        "tailscale", "status", "--json", stdout=asyncio.subprocess.PIPE
    )
    output, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
    status = json.loads(output)
    peers = (status.get("Peer") or {}).values()
    nodes = [status["Self"]] + sorted(peers, key=lambda p: p.get("DNSName", ""))
    devices = []
    for node in nodes:
        if node is status["Self"]:
            state = "self"
        elif not node.get("Online"):
            state = "offline"
        else:
            state = "active" if node.get("Active") else "idle"
        connection = ""
        if state == "active":
            if node.get("CurAddr"):
                connection = "direct"
            elif node.get("PeerRelay"):
                connection = "peer-relay"
            else:
                connection = f"DERP({node.get('Relay')})"
        devices.append({
            "name": (node.get("DNSName") or node.get("HostName")).split(".")[0],
            "ip": (node.get("TailscaleIPs") or [""])[0],
            "status": state,
            "connection": connection,
        })
    return devices


async def _ping(ip):
    proc = await asyncio.create_subprocess_exec(
        "tailscale", "ping", "--c=1", "--timeout=2s", "--until-direct=false", ip,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    # Go duration format: "850µs", "12.3ms", "1.2s"
    match = re.search(r" in ([\d.]+)(µs|ms|s)$", out.decode().strip())
    if not match:
        return None
    return float(match.group(1)) * {"µs": 0.001, "ms": 1, "s": 1000}[match.group(2)]
