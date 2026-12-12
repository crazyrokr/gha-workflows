"""The add-on container and its fake-Supervisor companion."""

import http.client
import json
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from collections import namedtuple
from pathlib import Path

from ha_addon_e2e.supervisor import FAKE_SUPERVISOR_JS

LAUNCHED = []

Response = namedtuple("Response", ["status", "headers", "body"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    _NoRedirect(), urllib.request.ProxyHandler({})
)


class AddonContainer:
    def __init__(self, image, network, data_dir, volume, options, ports):
        self.ports = tuple(ports)
        if not self.ports:
            raise ValueError("AddonContainer needs at least one port to publish")
        self.name = f"ha-addon-e2e-{uuid.uuid4().hex}"
        self.supervisor_name = f"ha-addon-e2e-sup-{uuid.uuid4().hex}"
        self.image = image
        self.data_dir = Path(data_dir)
        self.volume = Path(volume)
        self.set_options(options)
        # The base image's bashio reads the add-on options from the
        # Supervisor API (GET /addons/self/options/config), not from the
        # file, so every container gets a companion that serves the mounted
        # options.json under the hostname `supervisor`. It is read per
        # request, so set_options + restart picks new options up.
        try:
            subprocess.run(
                ["docker", "run", "-d", "--name", self.supervisor_name,
                 "--network", network, "-v", f"{self.data_dir}:/data",
                 "--entrypoint", "node", image, "-e", FAKE_SUPERVISOR_JS],
                capture_output=True, text=True, timeout=120, check=True,
            )
            supervisor_ip = subprocess.run(
                ["docker", "inspect", "-f",
                 "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                 self.supervisor_name],
                capture_output=True, text=True, timeout=60, check=True,
            ).stdout.strip()
            time.sleep(1)
            # The real add-on runs with tmpfs /tmp (config.yaml); plain docker
            # run would keep bashio's /tmp/.bashio options cache across
            # `docker restart`, so a restart would not pick up new options.
            addon_run = [
                "docker", "run", "-d", "--name", self.name, "--network", network,
                "--tmpfs", "/tmp",
                "--add-host", f"supervisor:{supervisor_ip}",
                "-v", f"{self.data_dir}:/data", "-v", f"{self.volume}:/config",
            ]
            for port in self.ports:
                addon_run += ["-p", f"127.0.0.1::{port}"]
            addon_run.append(image)
            subprocess.run(
                addon_run,
                capture_output=True, text=True, timeout=120, check=True,
            )
        except Exception:
            # launch() has no finalizer for this object yet — never leave the
            # companion running (it would also block the network's teardown).
            subprocess.run(["docker", "rm", "-f", self.supervisor_name],
                           capture_output=True, text=True, timeout=60)
            raise

    def set_options(self, options):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "options.json").write_text(
            json.dumps(options), encoding="utf-8"
        )

    def port(self, inner):
        out = subprocess.run(
            ["docker", "port", self.name, f"{inner}/tcp"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        return int(out.stdout.splitlines()[0].rsplit(":", 1)[1])

    def get(self, inner_port, path, headers=None):
        url = f"http://127.0.0.1:{self.port(inner_port)}{path}"
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with _OPENER.open(request, timeout=10) as response:
                return Response(
                    response.status,
                    {k.lower(): v for k, v in response.headers.items()},
                    response.read(),
                )
        except urllib.error.HTTPError as error:
            return Response(
                error.code,
                {k.lower(): v for k, v in error.headers.items()},
                error.read(),
            )

    def logs(self):
        result = subprocess.run(
            ["docker", "logs", self.name],
            capture_output=True, text=True, timeout=60,
        )
        return result.stdout + result.stderr

    def exec(self, cmd):
        return subprocess.run(
            ["docker", "exec", self.name, *cmd],
            capture_output=True, text=True, timeout=60,
        )

    def read_file(self, container_path):
        result = subprocess.run(
            ["docker", "exec", self.name, "cat", container_path],
            capture_output=True, timeout=60, check=True,
        )
        return result.stdout

    def state_running(self):
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.name],
            capture_output=True, text=True, timeout=60,
        )
        return result.stdout.strip() == "true"

    def exit_code(self):
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.ExitCode}}", self.name],
            capture_output=True, text=True, timeout=60,
        )
        return int(result.stdout.strip())

    def wait_ready(self, deadline_s=120):
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if not self.state_running():
                raise RuntimeError(
                    f"{self.name} exited before becoming ready:\n{self.logs()[-4000:]}"
                )
            try:
                if self.get(self.ports[0], "/").status == 200:
                    return
            except (OSError, http.client.HTTPException, subprocess.CalledProcessError):
                pass
            time.sleep(1)
        raise RuntimeError(
            f"{self.name} not ready within {deadline_s}s:\n{self.logs()[-4000:]}"
        )

    def wait_stopped(self, deadline_s=60):
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if not self.state_running():
                return True
            time.sleep(1)
        return False

    def restart(self, deadline_s=60):
        subprocess.run(
            ["docker", "restart", self.name],
            capture_output=True, text=True, timeout=120, check=True,
        )
        self.wait_ready(deadline_s)

    def stop(self):
        for name in (self.name, self.supervisor_name):
            subprocess.run(
                ["docker", "rm", "-f", name],
                capture_output=True, text=True, timeout=60,
            )

    def graceful_stop(self):
        subprocess.run(
            ["docker", "stop", self.name],
            capture_output=True, text=True, timeout=60, check=True,
        )
