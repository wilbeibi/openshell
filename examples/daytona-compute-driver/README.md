# OpenShell on Daytona

An external compute driver for OpenShell v0.1.10. Each task gets one Daytona v2 worker VM and one dedicated OpenShell supervisor process on a trusted Linux control host. The gateway and a restarted driver can keep using the original session. The live prototype ran in `us-east-ash-1` with Daytona SDK 2.4.0.

## What ran

- A shell inside the worker incremented a counter once a second. It read 43 before a driver SIGKILL, 47 through the Daytona SDK while the driver was down, and 49 through OpenShell after restart. The worker ID, main-process instance, runtime generation and supervisor PID stayed the same.
- With a read-only curl policy, GET returned 200 and POST returned 403 for the same GitHub URL before and after restart. OpenShell recorded both POST denials.
- Two workers shared a control host with separate supervisors. Stopping one supervisor left the sibling usable. Sending SIGKILL to the sibling supervisor froze its worker's sleep process. Direct HTTPS from that worker as root still timed out.
- When the allocation reply was dropped, retrying the task did not allocate again. With its recovery lookup held open after driver restart, a second task returned `sibling-ok` through `openshell sandbox exec`. Both workers were deleted.
- After task deletion the Daytona workers reached `destroyed`. A newly subscribed gateway watch replayed deletion events after driver restart. The prototype retains a small file per completed task to support this replay.

## Control-host failure on v0.1.10

Restarting the persistent Daytona control VM changed its Linux boot ID. The worker VM kept its ID and boot ID. In one run the worker counter advanced from 14 to 26 before the worker detected the broken channel and froze the shell. After clearing the stale test transport socket, a fresh supervisor reached the worker about 14 seconds into its 30-second recovery window. The worker rejected the attach because the generation was bound to the original supervisor process. The workload terminated when the deadline expired. Existing credentials and a fast reboot were insufficient.

OpenShell v0.1.10 implements gateway-signed takeover for a replacement in the shared Kubernetes supervisor pool. Its dedicated supervisor starts without a takeover grant. A driver restart keeps the dedicated supervisor running. [OpenShell recovery contract](https://github.com/ai-openshell/openshell/blob/v0.1.10/docs/about/architecture.mdx) · [Dedicated supervisor launch](https://github.com/ai-openshell/openshell/blob/v0.1.10/crates/openshell-supervisor/src/main.rs#L746)

After a gateway-only SIGKILL, the supervisor temporarily loses its session. The driver reports `SupervisorNotConnected` while its health socket is unavailable. In the live test, the replacement gateway returned to Ready and executed a command on the original worker with the same supervisor PID. A stored Ready status can appear before the new replica can relay commands.

Deleting a task still needs to release its worker. On a persistent control disk, the dead manager can leave a Unix socket pathname behind. For newly created tasks the driver records the kernel boot ID before launching the manager. On delete it contacts a reachable manager. A refused connection and a different recorded boot ID allow remote worker deletion to proceed. A delete against the original driver left the VM started. With boot evidence recorded at launch, the same CLI deletion after a real reboot removed the gateway entry and the VM reached `destroyed`. If boot evidence is missing or still matches and the socket refuses the connection, the driver preserves the task record for investigation or retry.

## Build on the control host

Use Linux amd64, Python 3.12, Rust, OpenSSH client, Supervisor (`supervisord` and `supervisorctl` on PATH), the OpenShell v0.1.10 gateway, CLI and supervisor, and wstunnel 11.0.0. Use one restricted Linux account for the control processes. Match the gateway version when generating its protobuf bindings.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
git clone --depth 1 --branch v0.1.10 https://github.com/ai-openshell/openshell "$TMPDIR/openshell-v010"
mkdir -p api
python -m grpc_tools.protoc -I"$TMPDIR/openshell-v010/proto" --python_out=api --grpc_python_out=api "$TMPDIR"/openshell-v010/proto/*.proto
cargo build --locked --release
export PYTHONPATH="$PWD/api"
export DAYTONA_LAUNCH="$PWD/target/release/daytona-launch"
export DAYTONA_REGION=us-east-ash-1
export DAYTONA_WORKER_IMAGE="$(python build_worker.py "$DAYTONA_REGION")"
```

Set `TMPDIR` to an existing temporary directory and supply `DAYTONA_API_KEY` through your secret manager before building the worker image. The driver normally invokes `daytona_worker.py` using its Python interpreter. For the live trial a test helper forwarded worker operations to the operator's SDK, keeping the project key off the temporary cloud control host.

## Start

Set `DAYTONA_OWNER` to a stable identifier for this driver deployment. Set `DAYTONA_DRIVER_STATE` to a short absolute path on persistent local storage (for example `/var/lib/daytona-os`) owned by the control account with mode 0700. Use the same owner, state path and region after a restart. Linux Unix sockets also need the entire path, including the task UUID and socket filename, to fit the platform limit.

Set `OPENSHELL_SUPERVISOR_BIN` and `WSTUNNEL_BIN` to absolute paths. Set `OPENSHELL_ENDPOINT` to the gateway's HTTPS endpoint. Provide a gateway-trusted client certificate and its private key to the task supervisors via `OPENSHELL_TLS_CERT` and `OPENSHELL_TLS_KEY`, and the CA via `OPENSHELL_TLS_CA`. Keep the gateway CA signing key outside the task directories.

Run `python driver.py`. Start an mTLS gateway with launch JWTs enabled and add these arguments to its normal invocation:

```sh
--compute-driver daytona --compute-driver-socket "$DAYTONA_DRIVER_STATE/driver.sock"
```

Register that gateway with the matching OpenShell CLI. Start a task with `openshell sandbox create --name demo -- sleep infinity`. The supervisor uses the gateway endpoint directly. Its private Unix socket connects to the worker through a token-authenticated Daytona preview port. The worker starts its workload only after Daytona reports the deny-all policy applied and the driver sees just loopback in the workload network namespace.

## Run the driver restart test

Use a dedicated empty test deployment. Keep the gateway running, stop its driver, and run the command below from the control host with the same driver settings and active virtualenv. The test takes ownership of the driver process, provisions a worker, kills and restarts that driver, checks the replacement driver's GetSandbox response, verifies the counter and network policy, then deletes the task and stops the test driver. Restart the normal driver afterwards if retaining the test gateway.

```sh
python tests/restart.py YOUR_TEST_GATEWAY
```

To exercise gateway recovery too, append `--restart-gateway /absolute/path/to/script`. The script restarts the test gateway against the same database and credentials and returns when its API is available. The test waits for a fresh CLI command to succeed on the original worker.

Use the same test deployment for the lost-create regression. It drops the worker helper's reply after Daytona allocates a VM, retries the same task ID, kills the driver and holds the recovery lookup open. During that lookup it creates a second task through the gateway and runs a command inside it. Finally it releases the lookup and checks deletion.

```sh
python tests/lost_create.py YOUR_TEST_GATEWAY
```

## Scope

Each task's supervisor and transport run under a per-task supervisord. A service manager that kills the driver's entire cgroup can take them down together. Shared Unix-account isolation across mutually untrusted tenants and preview credential renewal remain open. An uncertain create keeps its lease. The driver never submits another allocation for that task ID. A delete or startup cleanup can recover the VM ID from its name, region and ownership labels. An empty search leaves deletion pending. The gateway on this branch finishes checking other missing sandboxes before returning that lookup error. This sweep change requires building the gateway from this branch. If the create never reached Daytona, or the VM timed out before discovery, the operator must reconcile the retained record. Workers have a 30-minute delete timeout. State includes live session credentials and must stay private.

The image fixes the workload identity at UID/GID 1500. The driver supports create, inspect, watch and delete. Suspend, resume, custom sizing and deployments with mixed OpenShell versions are outside this trial. The worker runtime also reported that a cgroup PID limit was unavailable.

OpenShell owns the authenticated launch and policy protocol. The Rust utility uses its pinned release libraries to generate the TLS material, generation-bound evidence and runtime descriptors. [Upstream runtime protocol](https://github.com/ai-openshell/openshell/blob/v0.1.10/crates/openshell-sandbox-backend/src/boundary_protocol.rs) · [Compute driver API](https://github.com/ai-openshell/openshell/blob/v0.1.10/proto/compute_driver.proto)
