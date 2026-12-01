"""Entry points for the two children of a task's control-plane process manager."""

import json
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    task = Path.cwd()
    settings = json.loads(Path("session.json").read_text())
    program = sys.argv[1]
    if program == "transport":
        route = json.loads(Path("route.json").read_text())
        token = route["token"]
        if not token or any(ch in token for ch in "\r\n"):
            raise ValueError("invalid preview token")
        headers = task / "preview.headers"
        with os.fdopen(
            os.open(headers, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w"
        ) as file:
            file.write(f"X-Daytona-Preview-Token: {token}\n")
        args = [
            settings["transport"],
            "client",
            "-L",
            f"unix://{task}/worker.sock:127.0.0.1:7000",
            "--http-upgrade-path-prefix",
            route["path"],
            "--http-headers-file",
            str(headers),
            "--websocket-ping-frequency",
            "10s",
            "--tls-verify-certificate",
            "wss://" + route["host"],
        ]
        os.execve(args[0], args, {"PATH": "/usr/bin:/bin"})
    if program != "supervisor":
        raise ValueError(program)
    args = [
        settings["supervisor"],
        "--backend-descriptor-file",
        str(task / "descriptor.json"),
        "--auth-bundle-file",
        str(task / "auth.json"),
        "--workdir",
        "/sandbox",
    ]
    os.execve(args[0], args, settings["environment"])
