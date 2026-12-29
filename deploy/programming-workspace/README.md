# Eva programming workspace

The existing delegated worker supplies the session, workspace and request keys.
A separate trusted Linux service on `127.0.0.1:8796` accepts only authenticated
`POST /programming` calls. Use the existing owner and task policy. No other Eva
services need Docker access. The service itself holds Docker authority, so install
reviewed code and images only. Keep its credentials off the model and out of logs.

## First installation

Use a systemd Linux host with Python 3.12, Docker Engine, a standalone
Node binary compatible with Debian 13 (`/usr/bin/node` by default, override with `EVA_NODE_BINARY`), and an `eva-runtime` group for the core
and worker. Building needs package registry access. Run in the repository root,
using Eva's development environment for the tests.

```sh
set -e
# Set EVA_NODE_BINARY to a compatible standalone Node executable if needed.
image=$(bash deploy/programming-workspace/build.sh)
EVA_TEST_PROGRAMMING_IMAGE="$image" PYTHONPATH=src:development:. python -m pytest -q \
  development/tests/operations/test_programming_{workspace,service}.py
sudo bash deploy/programming-workspace/install.sh "$image"
```

The installer refuses to overwrite an existing deployment. It installs the
stdlib-only service under `/opt/eva-programming` and creates a random token and
client file under `/etc/eva2/programming`. Check the service and a fresh isolated
task before enabling both clients. Set the same environment variable for the
core and worker and restart them only when their existing work has drained.

```sh
EVA_PROGRAMMING_WORKSPACE_CLIENT_FILE=/etc/eva2/programming/client.json
```

In each configured runtime environment run `python -m tools.check_programming_workspace`.
It lists the model descriptors and the tools offered by a fresh empty sandbox,
then closes it. It reports configuration, reachability and closure separately.
A successful probe does not authorize a task, test an installation or grant
access to projects.

Removing that setting from both clients disables the programming tools at next
start. After sessions finish, `systemctl disable --now eva-programming` stops the
service and leaves task state intact. During upgrades keep the same image until
existing work finishes. Receipts bind to the image and do not replay under a
different image.

## Updating an existing image

Use a maintenance window. Pause new task admission, wait for **all** ongoing
tasks to finish and resolve any abandoned programming containers. Keep the
old image locally for rollback. Build and test the new image as above, then
run the following command with its immutable local image ID.

```sh
sudo bash deploy/programming-workspace/update-image.sh "$image"
```

The updater saves the previous ID and workspace launcher beside the configuration.
It switches both and restores them if startup fails. It leaves the token,
workspaces and receipts untouched. Probe a fresh workspace before resuming
admission. For a later rollback, use the matching source revision and saved image ID.

## Rust

The image includes Debian rustc, Cargo and a C linker. Use `cargo test --offline`
for projects using the standard library or vendored dependencies. Registry
downloads are unavailable. Cargo places build artifacts in `/build`
so the task stores source and lockfiles without checkpointing compiler caches.
Copy any required deliverable to `/workspace` before closing the session.

## Isolation and persistence

- Each attempt runs the exact configured image as uid 10001, with no external
  network, host bind, package credentials, Docker socket or installation rights.
  The root filesystem is read-only. CPU, memory, processes and file descriptors
  are limited. The service admits four concurrent isolated attempts.
- The task has 64 MiB each for temporary files and `/workspace`, plus a private
  128 MiB executable build directory in memory for compiled programs. Only regular
  files and directories in `/workspace` persist. Use ordinary source files,
  avoiding symlinks, hardlinks, sockets and device files there. If saving fails,
  the current session can correct the problem. Keep virtual environments and
  scratch output under `/tmp`.
- After changing calls the service saves an opaque task archive of at most
  80 MiB only when both the registry and Docker confirm no pending processes.
  While busy, all edits remain temporary. Only an isolated container extracts
  the archive. Snapshots and private receipts live in `/var/lib/eva-programming`
  and consume disk over time. A started request without a completed receipt
  never runs again automatically. If a command was interrupted before saving,
  check the restored files and start a fresh test. A replayed receipt or empty
  process list cannot clear a previous interruption.
- The pinned MCP server offers text file operations, a directory listing, shell
  execution and process results. Collect pending output before finishing. Status
  checks both the server registry and actual Docker process count. Exit status
  and test evidence must be inspected separately from task completion.
- Sessions close on explicit stop, cancellation, service shutdown or ten minutes
  idle. A single foreground call has a 60-second ceiling. Commands may run across
  calls. The client timeout is 120 seconds.
