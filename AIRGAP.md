# Airgapped install

Two supported routes. Pick by how the host runs Vestigo:

- **Containers → the bundle.** One tarball carries every image, the compose file and an
  installer. Nothing is built, pulled or resolved on the isolated host. Take this route
  unless you have a reason not to.
- **Native (`uv run vestigo-web`) → the carried checkout**, below.

## Route A: the deployment bundle (containers)

**Step 1 — build the bundle (connected machine),** from a checkout of the version to ship:

```bash
scripts/airgap-bundle.sh                    # app + all three backing services
scripts/airgap-bundle.sh -o /media/usb      # write straight to the drive
scripts/airgap-bundle.sh --embeddings       # add the ~2 GB local embedding stack
scripts/airgap-bundle.sh --no-embeddings    # the default, stated explicitly
scripts/airgap-bundle.sh --app-only         # app image only — see the upgrade caveat
```

**The local embedding stack is out of the bundle by default.** The image can carry torch and
sentence-transformers; it cannot carry the model weights, and the airgapped host it installs
on is never allowed to fetch them. A bundle that shipped the extra therefore produced an
installation that looked capable of embedding and was not. Pass `--embeddings` only when the
target will also have the weights (a pre-populated Hugging Face cache, or
`VESTIGO_EMBEDDING_MODEL` pointed at a model directory you place there), or when it will use
`VESTIGO_EMBEDDING_API_BASE_URL` against an embedding endpoint inside its own network — that
path needs no extra at all. Either way the subsystem stays off until
`VESTIGO_EMBEDDINGS_ENABLED=true`, and `install.sh` prints which kind of bundle it just
installed.

It builds the frontend, builds the app image from that prebuilt frontend (so the isolated
host never resolves the `node:24-alpine` build image), saves every image the stack runs,
verifies the archive really holds that many, and packs everything with the compose file,
`.env.example`, `nginx-tls.conf` and `install.sh`. The compose file travels as
`compose.airgap.yml` — not a name `docker compose` auto-discovers — and only `install.sh`
renames it in the install directory, so a compose command run from the extracted bundle
cannot reach the live stack from the wrong directory. Output is
`vestigo-airgap-<version>-<commit>.tar.gz` **and** a matching `.sha256`; copy **both** — the
`.sha256` is how the far side distinguishes a bad copy from a bad bundle.

**Step 2 — carry it.** Nothing on the isolated host needs a registry, npm, a build or name
resolution. It must already have a **container engine**: Docker with the compose plugin, or
podman with podman-compose. Bundle size is roughly 1.5–2.5 GB by default; `--embeddings`
roughly doubles it.

**Step 3 — install or upgrade (airgapped host):**

```bash
sha256sum -c vestigo-airgap-<version>-<commit>.tar.gz.sha256
tar xzf vestigo-airgap-<version>-<commit>.tar.gz
cd vestigo-airgap-<version>-<commit>
./install.sh --check      # verify everything, change nothing, touch nothing
./install.sh
```

`install.sh` verifies its own checksums and the image count (a truncated copy fails before
anything is loaded or the running stack disturbed); picks the container engine by probing
`info`, not by finding a binary; copies the payload into the **install directory** and runs
from there; creates `.env` from the example only when there is none, rewriting exactly one
line of an existing one (`VESTIGO_IMAGE_TAG`); loads the images and then checks every image
the compose file references is present — a missing one would send compose to an unreachable
registry whose DNS timeout names nothing useful; then `compose up -d --no-build`, waits for
`/api/health`, and says plainly when the wait times out rather than reporting a success it
did not observe.

**The install directory.** The extracted bundle is throwaway; the stack runs from
`/opt/vestigo` (or `~/vestigo` when `/opt` is not writable; override with `--dir` or
`VESTIGO_INSTALL_DIR`). It holds `.env`, the compose file and the compose project — and
therefore the named volumes with all case data. That is what makes an upgrade an upgrade: a
newer bundle unpacks into a *different* directory but installs into the *same* one. Run all
later `compose` commands from there.

The compose file pins `name: vestigo` for the same reason. If a host ran Vestigo under a
different compose project name, `install.sh` notices the foreign volumes and tells you to set
`COMPOSE_PROJECT_NAME=<that prefix>` before continuing — otherwise the upgraded stack comes
up healthy, empty, and next to your data.

First install prints the two things left to do: set `VESTIGO_ADMIN_PASSWORD` in `.env` (then
`docker compose up -d app`), and put TLS in front of the app before analysts use it.

**Upgrading.** Same command, from a newer bundle. It reports `<old tag>  ->  <new tag>`,
keeps `.env`, reuses the volumes, and the app migrates on startup. `--app-only` bundles are
much smaller and are the normal choice — but only for a host a **full** bundle has already
reached, since they carry no backing-service images; `install.sh` checks and refuses rather
than letting compose try to pull. When you cannot verify the target's state before
travelling, carry the full bundle.

**Back up before an upgrade.** Nothing here deletes data, but a schema migration is not
reversible, so snapshot the volumes while stopped:

```bash
cd /opt/vestigo && docker compose down
for v in vestigo_postgres_data vestigo_clickhouse_data vestigo_qdrant_data vestigo_app_data; do
  docker run --rm -v "$v":/from -v "$PWD/backup":/to alpine \
    tar czf "/to/$v.tar.gz" -C /from .
done
```

(Restore by reversing the mounts into a freshly created volume of the same name. The `alpine`
image must already be on the host — add it to the bundle yourself, or use `docker compose cp`
from a running service.)

**Rollback.** The previous image stays loaded, so reverting the *code* is one line —
`install.sh` prints it after an upgrade:

```bash
cd /opt/vestigo
sed -i 's|^VESTIGO_IMAGE_TAG=.*|VESTIGO_IMAGE_TAG=<previous tag>|' .env
docker compose up -d app
```

If the upgrade migrated the schema, restore the backup instead.

**When something is wrong:**

- *The bundle is reported damaged* → the copy did not survive the drive. Re-copy; the
  `.sha256` tells you whether the tarball itself arrived intact.
- *The health wait times out* → probably still migrating. Raise it with
  `VESTIGO_HEALTH_TIMEOUT_SECONDS=600 ./install.sh`, or follow `docker compose logs -f app`.
- *Anything tries to reach a registry* → a bug in this path, not an operator error. Nothing
  in the bundle should resolve a name; report it.

## Route B: native install from a carried checkout

Use this when the host runs the app directly rather than in a container. **The three backing
services are out of scope for this procedure** — provision them on the airgapped network
however you normally handle offline service deployment.

On a machine **with internet access**: clone the repository, then resolve and build
everything so it is all cached locally.

```bash
uv sync --extra embeddings      # drop the extra if the deployment won't embed locally
cd frontend && npm install && npm run build && cd ..
```

Copy the whole repository — including `.venv/`, `uv.lock` and `frontend/dist/` — to a
portable drive.

On the **airgapped machine**: copy the repository over, point `VESTIGO_POSTGRES_URL`,
`VESTIGO_CLICKHOUSE_URL` and `VESTIGO_QDRANT_URL` at the running backing services, and start
the app from the carried virtualenv directly:

```bash
.venv/bin/vestigo-web
```

Not `uv run`, which would try to re-resolve the environment. Because `frontend/dist/` came
along, no network access is required at any point; `VESTIGO_ALLOW_ONLINE=false` (the default)
additionally keeps the embedding pipeline from reaching any remote endpoint. Normal offline
binary-compatibility rules apply: build and run on matching OS/architecture and glibc, since
`.venv/` carries compiled wheels.

## Patching an airgapped host in place

Carry the `git format-patch` output plus a prebuilt `frontend/dist`, `git am` the patches,
replace `frontend/dist`, restart.

For a **container** deployment this is only a stopgap — `docker cp` into a running container
survives `restart` but not `up --force-recreate` or a rebuild, so the image still holds the
old code. Follow it with a proper bundle at the next opportunity, or the fix silently
disappears the next time the stack is recreated. A rebuilt frontend is not optional for any
change under `frontend/`: the app serves `frontend/dist`, and `docker compose up -d` after a
**failed** build happily keeps serving the previous image.

## Troubleshooting a container install

Both of these were hit installing into a fresh, unprivileged **LXC** guest, and neither is a
bundle problem — the host cannot run containers yet. Fix the host and re-run the installer,
which is idempotent.

**`Error unpacking image … err: permission denied`, on every image.** The
`/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/` path in the error is the tell:
this is Docker's **containerd image store**, the default since Docker 28 and therefore what
any fresh install gets. It mounts overlay with `userxattr`, which an unprivileged LXC guest
refuses — which is why an older Docker on the same host works, having used the classic
`overlay2` graphdriver. Confirm with `docker info | grep 'Storage Driver'` (`overlayfs` is
the snapshotter, `overlay2` the graphdriver), then go back to the graphdriver:

```json
/* /etc/docker/daemon.json */
{ "features": { "containerd-snapshotter": false } }
```

```bash
sudo systemctl restart docker
docker info | grep 'Storage Driver'   # want: overlay2
```

Images already registered live in the containerd store and do not carry over; re-run
`install.sh` and it reloads them.

**`error mounting "proc" to rootfs at "/proc": … permission denied`.** Images unpack,
containers are created, every one fails to start. runc mounts a fresh procfs, which an
unprivileged LXC guest blocks unless allowed to nest. `sudo` inside the guest changes nothing
— root there is not root on the LXC host — so fix it **on the host**, then restart the guest:

```bash
pct set <vmid> --features nesting=1 && pct reboot <vmid>   # Proxmox
lxc config set <name> security.nesting true                # LXD/Incus
```

Plain LXC: `lxc.apparmor.profile = generated` plus `lxc.apparmor.allow_nesting = 1`.
`systemd-detect-virt` confirms you are in an LXC guest; `cat /proc/self/attr/current` shows
the AppArmor profile in force.


## TLS

See [TLS reverse proxy](docs/DEPLOYMENT.md#tls-reverse-proxy-nginx): a local CA or a self-signed certificate on the proxy.
