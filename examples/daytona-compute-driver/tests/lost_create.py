"""Live regression for a committed allocation whose reply never reaches the driver."""

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import compute_driver_pb2 as pb
import compute_driver_pb2_grpc as rpc
import grpc

ROOT = Path(__file__).resolve().parents[1]


def forward(op):
    fault = Path(os.environ["FAULT_DIRECTORY"])
    data = sys.stdin.buffer.read()
    lease = json.loads(data)["lease"]
    if op == "resolve" and (fault / "lease").read_text() == lease:
        if not (fault / "retry_lookup").exists():
            sys.exit(1)
        (fault / "resolving").touch()
        for _ in range(240):
            if (fault / "release").exists():
                break
            time.sleep(0.5)
        else:
            raise TimeoutError("test did not release lookup")
    if (
        op == "allocate"
        and not (fault / "drop").exists()
        and not (fault / "resolving").exists()
    ):
        (fault / "duplicate").touch()
        sys.exit(1)
    result = subprocess.check_output(
        [sys.executable, os.environ["REAL_WORKER"], op], input=data
    )
    if op == "allocate" and (fault / "drop").exists():
        allocation = json.loads(result)
        (fault / "allocated").write_text(allocation["id"])
        (fault / "lease").write_text(lease)
        (fault / "drop").unlink()
        sys.exit(1)
    sys.stdout.buffer.write(result)


def expect(code, call, request):
    try:
        call(request, timeout=30)
    except grpc.RpcError as exc:
        if exc.code() != code:
            raise
    else:
        raise AssertionError(f"expected {code}")


def exercise(gateway, fault):
    state = Path(os.environ["DAYTONA_DRIVER_STATE"])
    if list(state.glob("*/lease")):
        raise RuntimeError("test needs a dedicated deployment with no active tasks")
    endpoint = "unix:" + str(state / "driver.sock")
    env = dict(
        os.environ,
        FAULT_DIRECTORY=str(fault),
        REAL_WORKER=os.environ.get(
            "DAYTONA_WORKER_HELPER", str(ROOT / "daytona_worker.py")
        ),
        DAYTONA_WORKER_HELPER=__file__,
    )
    with grpc.insecure_channel(endpoint) as channel:
        try:
            grpc.channel_ready_future(channel).result(timeout=1)
        except grpc.FutureTimeoutError:
            pass
        else:
            raise RuntimeError("stop the deployment's driver before starting the test")

    @contextmanager
    def driver():
        proc = subprocess.Popen([sys.executable, ROOT / "driver.py"], env=env)
        try:
            with grpc.insecure_channel(endpoint) as channel:
                grpc.channel_ready_future(channel).result(timeout=10)
                assert proc.poll() is None
                yield rpc.ComputeDriverStub(channel)
        finally:
            proc.kill()
            proc.wait()

    a = str(uuid.uuid4())
    name = "sibling-" + uuid.uuid4().hex[:10]
    create = pb.CreateSandboxRequest(sandbox=pb.DriverSandbox(id=a))
    (fault / "drop").touch()
    with driver() as stub:
        unknown = str(uuid.uuid4())
        assert not stub.DeleteSandbox(
            pb.DeleteSandboxRequest(sandbox_id=unknown), timeout=10
        ).deleted
        assert not (state / (unknown + ".deleted")).exists()
        expect(grpc.StatusCode.UNAVAILABLE, stub.CreateSandbox, create)
        assert (fault / "allocated").read_text()
        expect(grpc.StatusCode.UNAVAILABLE, stub.CreateSandbox, create)
        expect(
            grpc.StatusCode.UNAVAILABLE,
            stub.GetSandbox,
            pb.GetSandboxRequest(sandbox_id=a),
        )
        expect(
            grpc.StatusCode.UNAVAILABLE,
            stub.DeleteSandbox,
            pb.DeleteSandboxRequest(sandbox_id=a),
        )
        assert not (fault / "duplicate").exists(), "retry called allocate again"
        assert not (state / (a + ".deleted")).exists()

    (fault / "retry_lookup").touch()

    def cli(*args):
        return subprocess.check_output(
            ["openshell", "--gateway", gateway, "sandbox", *args],
            text=True,
            timeout=100,
        )

    with driver() as stub:
        try:
            for _ in range(100):
                if (fault / "resolving").exists():
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError("driver did not enter recovery")
            cli("create", "--detach", "--name", name, "--", "sleep", "infinity")
            output = cli("exec", "-n", name, "--no-tty", "--", "printf", "sibling-ok")
            assert output.strip() == "sibling-ok", output
            assert not (state / (a + ".deleted")).exists()
        finally:
            (fault / "release").touch()
            try:
                stub.DeleteSandbox(pb.DeleteSandboxRequest(sandbox_id=a), timeout=100)
            finally:
                cli("delete", name)
        expect(
            grpc.StatusCode.NOT_FOUND,
            stub.GetSandbox,
            pb.GetSandboxRequest(sandbox_id=a),
        )
        assert (state / (a + ".deleted")).exists()
        assert not (state / a).exists()
        print(
            f"A {(fault / 'allocated').read_text()} released; B executed {output.strip()}"
        )


if __name__ == "__main__":
    if "FAULT_DIRECTORY" in os.environ:
        forward(sys.argv[1])
    else:
        with tempfile.TemporaryDirectory() as tmp:
            exercise(sys.argv[1], Path(tmp))
