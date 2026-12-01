"""Worker-side operations. Only this program needs the operator's Daytona credential."""

import base64
import json
import os
import secrets
import shlex
import sys
import tempfile
import time
from urllib.parse import urlsplit

from daytona import Daytona
from daytona.v2 import Resources
from daytona.v2.errors import DaytonaError, NotFoundError

ROOT = "/.openshell/channel/sandbox"


def execute(vm, *args):
    result = vm.exec(argv=list(args), user="root", timeout=20)
    if result.exit_code:
        raise RuntimeError(f"{args[0]} exited {result.exit_code}")
    return result.stdout.strip()


def operate(op, request):
    client = Daytona().v2
    region = os.environ["DAYTONA_REGION"]
    image = os.environ["DAYTONA_WORKER_IMAGE"]
    lease = request["lease"]
    name = f"os-{lease}"
    labels = {"openshell-lease": lease, "openshell-owner": os.environ["DAYTONA_OWNER"]}
    if op == "allocate":
        try:
            vm = client.create(
                image,
                name=name,
                region=region,
                labels=labels,
                user="root",
                resources=Resources(cpu=1, memory=2, disk=8),
                network_policy={"block_all": True},
                lifecycle_policy={"timeout_seconds": 1800, "on_timeout": "delete"},
                wait_seconds=0,
            )
        except DaytonaError as exc:
            if exc.source == "DAYTONA_API" and exc.code:
                return {"api_error": exc.code}
            raise
        return {"id": vm.id}
    if op == "resolve":
        candidates = client.find_by_name(name, region=region)
        matches = [
            vm.id
            for vm in candidates
            if all((vm.labels or {}).get(k) == v for k, v in labels.items())
        ]
        if len(matches) != 1:
            raise RuntimeError("worker identity unresolved")
        return {"id": matches[0]}
    try:
        vm = client.get(request["id"])
    except NotFoundError:
        if op == "delete":
            return {}
        raise
    if any((vm.labels or {}).get(k) != v for k, v in labels.items()):
        raise ValueError("worker ownership mismatch")
    if op == "delete":
        if vm.state != "destroyed":
            vm.delete()
        return {}
    if op == "prepare":
        vm.wait(until="started")
        for _ in range(48):
            p = vm.get_network_policy()
            if (
                p.status == "applied"
                and p.applied_revision == p.desired_revision
                and p.applied_start_id
                and p.applied
                and p.applied.block_all
                and not p.applied.allow_domains
                and not p.applied.allow_cidrs
            ):
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("Daytona did not confirm deny-all for this worker boot")
        interfaces = execute(vm, "/opt/daytona/launch", "prepare").splitlines()
        if interfaces != ["lo"]:
            raise RuntimeError("unexpected worker interfaces")
        if vm.ports.expose(9000, public=False).public:
            raise RuntimeError("expected private worker port")
        link = vm.ports.preview_link(9000)
        return {
            "id": vm.id,
            "image": image,
            "deny_all": True,
            "applied_start_id": p.applied_start_id,
            "interfaces": interfaces,
            "host": urlsplit(link.url).netloc,
            "token": link.token,
            "path": secrets.token_hex(16),
        }
    if op != "boot":
        raise ValueError("unknown operation")
    for filename in ("bootstrap.json", "server.key", "server.crt"):
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(base64.b64decode(request[filename], validate=True))
            tmp.flush()
            vm.fs.upload_file(tmp.name, f"{ROOT}/{filename}", atomic=True)
    vm.process.start(
        "exec /opt/daytona/launch runtime >/tmp/worker.log 2>&1", user="root"
    )
    vm.process.start(
        argv=[
            "socat",
            "TCP4-LISTEN:7000,bind=127.0.0.1,reuseaddr,fork",
            f"UNIX-CONNECT:{ROOT}/control.sock",
        ],
        user="root",
    )
    vm.process.start(
        argv=[
            "/opt/daytona/wstunnel",
            "server",
            "ws://0.0.0.0:9000",
            "--restrict-to",
            "127.0.0.1:7000",
            "--restrict-http-upgrade-path-prefix",
            request["path"],
        ],
        user="root",
    )
    execute(
        vm,
        "sh",
        "-c",
        f"for i in $(seq 60); do test -S {shlex.quote(ROOT)}/control.sock && exit 0; sleep .2; done; exit 1",
    )
    return {}


if __name__ == "__main__":
    try:
        print(json.dumps(operate(sys.argv[1], json.load(sys.stdin))))
    except Exception as exc:
        print(f"{sys.argv[1]} failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
