"""External OpenShell compute driver for a trusted Linux control host."""

import base64
import fcntl
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from weakref import WeakValueDictionary

import compute_driver_pb2 as pb
import compute_driver_pb2_grpc as rpc
import grpc

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ["DAYTONA_DRIVER_STATE"]).resolve()
IMAGE = os.environ["DAYTONA_WORKER_IMAGE"]
LAUNCH = os.environ["DAYTONA_LAUNCH"]
WORKER = os.environ.get("DAYTONA_WORKER_HELPER", str(HERE / "daytona_worker.py"))


def publish(path, data):
    temp = path.with_suffix(".new")
    temp.write_bytes(data)
    temp.replace(path)


def worker(op, lease, **payload):
    result = subprocess.run(
        [sys.executable, WORKER, op],
        input=json.dumps(dict(lease=lease, **payload)),
        text=True,
        capture_output=True,
        check=True,
        timeout=150,
    )
    return json.loads(result.stdout)


def task_dir(ident):
    # Gateway-assigned immutable IDs, never display names, select on-disk state.
    return STATE / str(uuid.UUID(ident))


def session_listens(path):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(0.25)
        try:
            connection.connect(str(path))
            return True
        except OSError:
            return False


def observed(path):
    row = pb.DriverSandbox.FromString((path / "sandbox.pb").read_bytes())
    condition = row.status.conditions[0]
    if not (path / "worker.sock").is_socket():
        condition.status, condition.reason = "False", "SessionUnavailable"
    elif not session_listens(path / "health.sock"):
        condition.status, condition.reason = "False", "SupervisorNotConnected"
    return row


BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def manager_needs_shutdown(path):
    manager = path / "manager.sock"
    if not manager.is_socket():
        return False
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(0.25)
        try:
            connection.connect(str(manager))
        except ConnectionRefusedError:
            # A refused connection alone says nothing about surviving children.
            # Only a different kernel boot proves the old process tree is gone.
            session = json.loads((path / "session.json").read_bytes())
            current_boot = BOOT_ID.read_text().strip()
            recorded = session.get("manager_boot_id", current_boot)
            if uuid.UUID(recorded) == uuid.UUID(current_boot):
                raise
            return False
    return True


def stop_task(path):
    (path / "deleting").touch()
    manager = path / "manager.sock"
    if manager_needs_shutdown(path):
        subprocess.run(
            ["supervisorctl", "-s", "unix://" + str(manager), "shutdown"],
            check=True,
            capture_output=True,
            timeout=20,
        )
        for _ in range(100):
            if not manager.exists():
                break
            time.sleep(0.1)
        else:
            raise TimeoutError("control-plane session did not stop")
    record = path / "worker.json"
    lease = (path / "lease").read_text()
    if not record.exists():
        identity = worker("resolve", lease)
        publish(record, json.dumps({"id": identity["id"]}).encode())
    worker("delete", lease, id=json.loads(record.read_bytes())["id"])
    # A reconnecting gateway also needs the terminal watch event when it missed
    # the deletion during a process restart. Keep only the immutable task ID.
    path.with_suffix(".deleted").touch(mode=0o600)
    shutil.rmtree(path)


def run_session(path, sandbox, allocation):
    publish(
        path / "worker.json",
        json.dumps(
            {k: v for k, v in allocation.items() if k not in {"host", "token", "path"}}
        ).encode(),
    )
    publish(
        path / "route.json",
        json.dumps({k: allocation[k] for k in ("host", "token", "path")}).encode(),
    )
    subprocess.run(
        [LAUNCH, "launch"],
        cwd=path,
        input=sandbox.SerializeToString(),
        check=True,
        timeout=10,
    )
    guest_files = {
        key: base64.b64encode((path / key).read_bytes()).decode()
        for key in ["server.key", "server.crt", "bootstrap.json"]
    }
    worker(
        "boot",
        (path / "lease").read_text(),
        id=allocation["id"],
        path=allocation["path"],
        **guest_files,
    )
    for key in guest_files:
        (path / key).unlink()
    env = {
        "PATH": "/usr/bin:/bin",
        "OPENSHELL_ADMITTED_ISOLATION_BACKEND": "openshell-sandbox",
        "OPENSHELL_MAIN_PROCESS_SPEC": (path / "main.json").read_text(),
        "OPENSHELL_ENDPOINT": os.environ["OPENSHELL_ENDPOINT"],
        "OPENSHELL_SANDBOX_ID": sandbox.id,
        "OPENSHELL_SANDBOX": sandbox.name,
        "OPENSHELL_SSH_SOCKET_PATH": str(path / "ssh.sock"),
        "OPENSHELL_PROXY_TLS_DIR": str(path / "proxy-tls"),
        "OPENSHELL_HEALTH_SOCKET_PATH": str(path / "health.sock"),
        "OPENSHELL_NETWORK_RUNTIME_CAPABILITIES": "policy-dns-transparent-tcp",
        "OPENSHELL_TELEMETRY_ENABLED": "false",
        **{
            key: os.environ[key]
            for key in ("OPENSHELL_TLS_CA", "OPENSHELL_TLS_CERT", "OPENSHELL_TLS_KEY")
        },
    }
    (path / "proxy-tls").mkdir()
    settings = {
        "manager_boot_id": BOOT_ID.read_text().strip(),
        "environment": env,
        "supervisor": os.environ["OPENSHELL_SUPERVISOR_BIN"],
        "transport": os.environ["WSTUNNEL_BIN"],
    }
    publish(path / "session.json", json.dumps(settings).encode())
    config = f"""[unix_http_server]
file={path}/manager.sock
chmod=0600
[supervisord]
logfile={path}/manager.log
pidfile={path}/manager.pid
childlogdir={path}
directory={path}
umask=077
[rpcinterface:supervisor]
supervisor.rpcinterface_factory=supervisor.rpcinterface:make_main_rpcinterface
"""
    for i, program in enumerate(("transport", "supervisor")):
        config += f"""[program:{program}]
command={sys.executable} {HERE}/session.py {program}
directory={path}
priority={10 + i}
autorestart=false
startretries=0
redirect_stderr=true
stdout_logfile={path}/{program}.log
"""
    (path / "manager.ini").write_text(config)
    subprocess.run(
        ["supervisord", "-c", str(path / "manager.ini")],
        env={"PATH": os.defpath},
        check=True,
        timeout=10,
    )
    for _ in range(100):
        if (path / "worker.sock").is_socket() and (path / "health.sock").is_socket():
            break
        time.sleep(0.1)
    else:
        raise TimeoutError("task session startup timed out")
    sandbox.ClearField("spec")
    sandbox.ClearField("status")
    sandbox.status.name = sandbox.status.instance_id = allocation["id"]
    sandbox.status.conditions.add(type="Ready", status="True", reason="WorkerStarted")
    publish(path / "sandbox.pb", sandbox.SerializeToString())


def validate(sandbox, ctx):
    try:
        task_dir(sandbox.id)
    except ValueError:
        ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, "expected immutable sandbox UUID")
    spec = sandbox.spec
    ident = spec.workload_identity
    if spec.template.image not in ("", IMAGE) or any(
        x not in ("", "sandbox", "1500") for x in (ident.user, ident.group)
    ):
        ctx.abort(
            grpc.StatusCode.INVALID_ARGUMENT, "unsupported image or workload identity"
        )
    if (
        spec.template.HasField("user_namespaces")
        or spec.HasField("isolation_backend")
        or spec.template.driver_config.ListFields()
        or spec.template.platform_config.ListFields()
        or spec.resource_requirements.ListFields()
        or spec.template.resources.ListFields()
    ):
        ctx.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            "custom compute configuration is unsupported",
        )


class Driver(rpc.ComputeDriverServicer):
    def __init__(self):
        self.locks = WeakValueDictionary()
        self.lock_guard = threading.Lock()

    def lock_for(self, path):
        with self.lock_guard:
            lock = self.locks.get(path)
            if lock is None:
                lock = threading.Lock()
                self.locks[path] = lock
            return lock

    def recover(self, paths):
        for path in paths:
            with self.lock_for(path):
                try:
                    if not path.exists():
                        continue
                    if (
                        path.with_suffix(".deleted").exists()
                        or not (path / "lease").exists()
                    ):
                        shutil.rmtree(path)
                    else:
                        stop_task(path)
                except (
                    OSError,
                    subprocess.SubprocessError,
                    ValueError,
                    KeyError,
                ) as exc:
                    print(
                        f"cleanup pending for {path.name}: {type(exc).__name__}",
                        file=sys.stderr,
                        flush=True,
                    )

    def GetCapabilities(self, req, ctx):
        result = subprocess.run(
            [LAUNCH, "capabilities"],
            input=req.SerializeToString(),
            capture_output=True,
            check=False,
        )
        if result.returncode:
            ctx.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "incompatible gateway metadata"
            )
        return pb.GetCapabilitiesResponse.FromString(result.stdout)

    def ValidateSandboxCreate(self, req, ctx):
        validate(req.sandbox, ctx)
        return pb.ValidateSandboxCreateResponse()

    def CreateSandbox(self, req, ctx):
        task = req.sandbox
        validate(task, ctx)
        path = task_dir(task.id)
        with self.lock_for(path):
            if path.with_suffix(".deleted").exists() or (path / "sandbox.pb").exists():
                ctx.abort(grpc.StatusCode.ALREADY_EXISTS, "sandbox ID already used")
            if path.exists():
                ctx.abort(grpc.StatusCode.UNAVAILABLE, "previous allocation unresolved")
            lease = secrets.token_hex(12)
            path.mkdir(mode=0o700)
            publish(path / "lease", lease.encode())
            try:
                allocation = worker("allocate", lease)
            except (subprocess.SubprocessError, ValueError, OSError):
                ctx.abort(
                    grpc.StatusCode.UNAVAILABLE, "Daytona allocation outcome unknown"
                )
            if "api_error" in allocation:
                code = allocation["api_error"]
                status = {
                    "BAD_REQUEST": grpc.StatusCode.INVALID_ARGUMENT,
                    "IMAGE_NOT_FOUND": grpc.StatusCode.NOT_FOUND,
                    "PROJECT_BUDGET_EXCEEDED": grpc.StatusCode.RESOURCE_EXHAUSTED,
                    "REGION_LIMIT_REACHED": grpc.StatusCode.RESOURCE_EXHAUSTED,
                    "LIMIT_EXCEEDED": grpc.StatusCode.RESOURCE_EXHAUSTED,
                    "UNAUTHORIZED": grpc.StatusCode.UNAUTHENTICATED,
                    "FORBIDDEN": grpc.StatusCode.PERMISSION_DENIED,
                }.get(code)
                # Only admission rejections prove no worker was allocated.
                if status is None:
                    ctx.abort(grpc.StatusCode.UNAVAILABLE, code)
                shutil.rmtree(path)
                ctx.abort(status, code)
            publish(path / "worker.json", json.dumps({"id": allocation["id"]}).encode())
            prepared = worker("prepare", lease, id=allocation["id"])
            run_session(path, task, prepared)
            return pb.CreateSandboxResponse(runtime_identity=allocation["id"])

    def DeleteSandbox(self, req, ctx):
        path = task_dir(req.sandbox_id)
        with self.lock_for(path):
            if not path.exists():
                return pb.DeleteSandboxResponse(deleted=False)
            try:
                stop_task(path)
            except (subprocess.SubprocessError, OSError, ValueError):
                ctx.abort(grpc.StatusCode.UNAVAILABLE, "worker release unconfirmed")
        return pb.DeleteSandboxResponse(deleted=True)

    def GetSandbox(self, req, ctx):
        try:
            return pb.GetSandboxResponse(sandbox=observed(task_dir(req.sandbox_id)))
        except FileNotFoundError:
            if task_dir(req.sandbox_id).exists():
                ctx.abort(grpc.StatusCode.UNAVAILABLE, "sandbox transition in progress")
            ctx.abort(grpc.StatusCode.NOT_FOUND, "unknown sandbox")

    def ListSandboxes(self, _req, _ctx):
        rows = []
        for file in STATE.glob("*/sandbox.pb"):
            try:
                rows.append(observed(file.parent))
            except FileNotFoundError:
                continue
        return pb.ListSandboxesResponse(sandboxes=rows)

    def WatchSandboxes(self, req, ctx):
        last = {}
        reported_deletions = set()
        while ctx.is_active():
            current = {}
            for row in self.ListSandboxes(req, ctx).sandboxes:
                current[row.id] = row.SerializeToString(deterministic=True)
                if last.get(row.id) != current[row.id]:
                    yield pb.WatchSandboxesEvent(
                        sandbox=pb.WatchSandboxesSandboxEvent(sandbox=row)
                    )
            deletions = {p.stem for p in STATE.glob("*.deleted")}
            for ident in deletions - reported_deletions:
                yield pb.WatchSandboxesEvent(
                    deleted=pb.WatchSandboxesDeletedEvent(sandbox_id=ident)
                )
            reported_deletions = deletions
            last = current
            time.sleep(0.5)

    def EnsureWorkspace(self, _req, _ctx):
        return pb.EnsureWorkspaceResponse()

    def DeleteWorkspace(self, _req, _ctx):
        return pb.DeleteWorkspaceResponse()


if __name__ == "__main__":
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.stat().st_uid != os.getuid() or STATE.stat().st_mode & 0o077:
        raise RuntimeError("driver state directory must be private")
    lock = (STATE / "driver.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    pending = []
    for path in STATE.iterdir():
        if not path.is_dir():
            continue
        if path.is_symlink() or task_dir(path.name) != path:
            raise RuntimeError("unexpected directory in driver state")
        if (
            path.with_suffix(".deleted").exists()
            or (path / "deleting").exists()
            or not (path / "sandbox.pb").exists()
        ):
            pending.append(path)
    server = grpc.server(ThreadPoolExecutor(max_workers=12))
    driver = Driver()
    rpc.add_ComputeDriverServicer_to_server(driver, server)
    socket_path = STATE / "driver.sock"
    socket_path.unlink(missing_ok=True)
    server.add_insecure_port("unix:" + str(socket_path))
    server.start()
    threading.Thread(target=driver.recover, args=(pending,), daemon=True).start()
    server.wait_for_termination()
