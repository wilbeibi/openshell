"""Live acceptance test. Needs an idle test gateway configured for DAYTONA_DRIVER_STATE/driver.sock."""

import argparse
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import compute_driver_pb2 as pb
import compute_driver_pb2_grpc as rpc
import grpc

ROOT = Path(__file__).resolve().parents[1]
POLICY = """
network_policies:
  github:
    name: github-readonly
    endpoints:
      - host: api.github.com
        port: 443
        protocol: rest
        enforcement: enforce
        access: read-only
    binaries:
      - path: /usr/bin/curl
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument(
        "--restart-gateway",
        metavar="SCRIPT",
        help="restart the dedicated test gateway and return when its API is available",
    )
    args = parser.parse_args()
    name = "dt-" + uuid.uuid4().hex[:12]
    state = Path(os.environ["DAYTONA_DRIVER_STATE"]).resolve()
    with grpc.insecure_channel("unix:" + str(state / "driver.sock")) as channel:
        try:
            grpc.channel_ready_future(channel).result(timeout=1)
        except grpc.FutureTimeoutError:
            pass
        else:
            raise RuntimeError(
                "stop the test driver's service before running this test"
            )
    if list(state.glob("*/lease")):
        raise RuntimeError("expected a test state directory without active tasks")

    def cli(*cmd):
        return subprocess.check_output(
            ["openshell", "--gateway", args.gateway, *cmd], text=True, timeout=45
        )

    def inside(*cmd):
        return cli("sandbox", "exec", "-n", name, "--no-tty", "--", *cmd).strip()

    def policy_probe():
        for method, expected in [("GET", "200"), ("POST", "403")]:
            actual = inside(
                "curl",
                "-sS",
                "-m",
                "10",
                "-X",
                method,
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "https://api.github.com/zen",
            )
            if actual != expected:
                raise AssertionError(f"{method} returned {actual}")

    def start():
        child = subprocess.Popen([sys.executable, str(ROOT / "driver.py")])
        try:
            with grpc.insecure_channel("unix:" + str(state / "driver.sock")) as channel:
                grpc.channel_ready_future(channel).result(timeout=12)
            if child.poll() is not None:
                raise RuntimeError("test driver exited")
            return child
        except BaseException:
            child.terminate()
            child.wait()
            raise

    def placement(task_id):
        with grpc.insecure_channel("unix:" + str(state / "driver.sock")) as channel:
            row = (
                rpc.ComputeDriverStub(channel)
                .GetSandbox(pb.GetSandboxRequest(sandbox_id=task_id), timeout=10)
                .sandbox
            )
        if not row.status.instance_id:
            raise RuntimeError("driver did not identify the worker")
        manager = "unix://" + str(state / task_id / "manager.sock")
        pid = int(
            subprocess.check_output(
                ["supervisorctl", "-s", manager, "pid", "supervisor"]
            )
        )
        if pid <= 0:
            raise RuntimeError("supervisor is down")
        return row.status.instance_id, pid

    driver = start()
    creator = None
    try:
        creator = subprocess.Popen(
            [
                "openshell",
                "--gateway",
                args.gateway,
                "sandbox",
                "create",
                "--name",
                name,
                "--no-tty",
                "--",
                "/bin/sh",
                "-c",
                'i=0; while true; do i=$((i+1)); echo "$i" > /sandbox/.next && mv /sandbox/.next /sandbox/counter; sleep 1; done',
            ]
        )
        for _ in range(90):
            if any(
                line.split()[:1] == [name] and line.split()[-1] == "Ready"
                for line in cli("sandbox", "list").splitlines()
            ):
                break
            if creator.poll() is not None:
                raise RuntimeError("sandbox create exited before Ready")
            time.sleep(1)
        else:
            raise TimeoutError("worker did not become Ready")
        task_id = next(
            line.split()[-1]
            for line in cli("sandbox", "get", name).splitlines()
            if line.strip().startswith("Id:")
        )
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "policy.yaml"
            policy.write_text(
                cli("policy", "get", name, "--base").split("\n---\n", 1)[1].rstrip()
                + "\n"
                + POLICY
            )
            cli("policy", "set", name, "--policy", str(policy), "--wait")
        policy_probe()
        before = placement(task_id)
        count = int(inside("cat", "/sandbox/counter"))
        driver.kill()
        driver.wait(timeout=10)
        time.sleep(3)
        driver = start()
        after = placement(task_id)
        progress = int(inside("cat", "/sandbox/counter"))
        if before != after or progress <= count:
            raise AssertionError(
                f"placement {before} -> {after}, counter {count} -> {progress}"
            )
        policy_probe()
        for _ in range(12):
            if cli("logs", name).count("HTTP:POST [MED] DENIED") >= 2:
                break
            time.sleep(0.5)
        else:
            raise AssertionError("expected a policy denial before and after restart")
        print(
            f"same worker {after[0]}, supervisor PID {after[1]}, counter {count} -> {progress}; GET 200 and POST 403 before and after"
        )
        if args.restart_gateway:
            subprocess.run([args.restart_gateway], check=True, timeout=60)
            # Ready may still be stored while the previous gateway replica's
            # lease expires. Wait for a fresh command over the replacement.
            deadline = time.monotonic() + 90
            while True:
                try:
                    resumed = int(inside("cat", "/sandbox/counter"))
                    break
                except subprocess.CalledProcessError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
            assert any(
                line.split()[:1] == [name] and line.split()[-1] == "Ready"
                for line in cli("sandbox", "list").splitlines()
            )
            assert placement(task_id) == before
            assert resumed > progress, (progress, resumed)
            print(
                f"gateway restarted: same worker and supervisor, counter {progress} -> {resumed}"
            )
    finally:
        if driver.poll() is not None:
            driver = start()
        try:
            cli("sandbox", "delete", name)
            for _ in range(30):
                if not any(
                    line.split()[:1] == [name]
                    for line in cli("sandbox", "list").splitlines()
                ):
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError("gateway did not finish deletion")
        finally:
            driver.terminate()
            driver.wait(timeout=10)
            if creator is not None:
                creator.terminate()
                creator.wait(timeout=10)


if __name__ == "__main__":
    main()
