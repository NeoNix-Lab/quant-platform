# Observational tier runbook (ADR-0076)

The observational tier collects public venue data (liquidations, perpetual OI, option chains, depth samples, 1-minute
candles) on the server, so it keeps collecting while the desktop is off. It is **not canonical** (ADR-0076 section 1):
it writes no catalog row, opens no canonical dataset and is read only through `obs-read-v1` (scope
`j02.observations.read`) on the existing API listener.

| Unit | Host | User | Writes | Listens |
| --- | --- | --- | --- | --- |
| `quant-platform-obs@<family>.service` | `tools/observation_collector.py --family <family>` | `qp-obs` | `/srv/marketdata/observational` only | nothing |

`<family>` is one of `liquidation`, `perp-oi`, `option-chain`, `depth-sample`, `kline-1m`; the unit refuses any other
instance name before the collector starts. The unit carries the hardening of `quant-platform-live-ingest.service`,
`Restart=always` (a restart is a new session; the store's recovery seals what an unclean stop left and the interval
is a gap, ADR-0076 section 2) and reads `/etc/quant-platform/observation-collector.env`
([example](../../infra/systemd/quant-platform-obs.env.example)), which holds no secret.

Every operation below is a manual operator step. Nothing here starts, stops, promotes or deletes on its own.

## Storage (ADR-0076 Amendments 1 and 2)

The owner keeps everything; the root shares the volume of `/srv` with canonical data, because no dedicated disk is
available (Amendment 2). Estimated from short runs: option chains about 65 GB/year, depth samples about 47 GB/year, the
other families under a few GB/year. The collectors stop before the canonical ingest is affected:

| Available on the volume | Effect |
| --- | --- |
| 40 GiB (`critical`) | `option-chain` and `depth-sample` stop acquiring |
| 30 GiB (`exhausted`) | every observational collector stops acquiring |
| 20 GiB | `critical` of the live-ingest unit |

Nothing is ever deleted to make room. The stops do not limit other writers of the volume, so check the free space
(`df -h /srv`) before a large import or rebuild.

## Install (once per host)

Run on the server as the operator account, after the commit that holds these files has been promoted to `main`
(see Promotion: every unit of the server runs the same commit). The virtual environment of
[DECK_HANDOFF_RUNBOOK.md](DECK_HANDOFF_RUNBOOK.md) already holds what the collectors need.

```bash
cd /opt/market-platform
test "$(git symbolic-ref --short -q HEAD)" = main
DEPLOYED_SHA="$(git rev-parse HEAD)"
test -f infra/systemd/quant-platform-obs@.service

# The service user: no login, no home, its own group. The API reads the tier through that group and writes nothing.
sudo useradd --system --no-create-home --shell /usr/sbin/nologin qp-obs
sudo usermod -aG qp-obs qp-api

# The root, on the volume of /srv (Amendment 2). setgid: every directory the collectors create keeps the group qp-obs;
# UMask=0027 gives it read, others nothing.
sudo install -d -m 2750 -o qp-obs -g qp-obs /srv/marketdata/observational
sudo -u qp-obs test -w /srv/marketdata/observational
sudo -u qp-api test -r /srv/marketdata/observational -a -x /srv/marketdata/observational

# The environment file (the shared /etc/quant-platform exists from the API or live-ingest install).
sudo install -m 0640 -o root -g qp-obs infra/systemd/quant-platform-obs.env.example \
  /etc/quant-platform/observation-collector.env
sudo sed -i "s/^QP_OBS_CODE_REF=.*/QP_OBS_CODE_REF=${DEPLOYED_SHA}/" /etc/quant-platform/observation-collector.env
sudo -u qp-obs test -r /etc/quant-platform/observation-collector.env
# Both observational stops must be above the live-ingest critical threshold that this host really uses.
sudo grep -h 'PRESSURE_.*AVAILABLE_BYTES=' /etc/quant-platform/observation-collector.env \
  /etc/quant-platform/live-ingest-server.env

sudo install -m 0644 -o root -g root infra/systemd/quant-platform-obs@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

## Start, stop and status

```bash
for f in liquidation perp-oi kline-1m depth-sample option-chain; do
  sudo systemctl enable --now "quant-platform-obs@${f}.service"
done
systemctl status 'quant-platform-obs@*' --no-pager
sudo journalctl -u 'quant-platform-obs@*' -n 80 --no-pager
```

Stop one family with `sudo systemctl stop quant-platform-obs@<family>.service`: the collector ends every session
`clean_stop`, seals the open hour and normalizes before it exits (`TimeoutStopSec=90s`). Stopping is never needed to
read: the API reads sealed hours, and the open hour on the `received` path.

**Backfill** (once, polling families with venue history only: `perp-oi`, `kline-1m`). Run it as the service user, with
the unit stopped (one writer per source; the store refuses a second one):

```bash
sudo systemctl stop quant-platform-obs@perp-oi.service
sudo -u qp-obs /opt/market-platform/.venv/bin/python tools/observation_collector.py --family perp-oi \
  --root /srv/marketdata/observational --collector-commit "${DEPLOYED_SHA}" --backfill-from 2026-11-15
sudo systemctl start quant-platform-obs@perp-oi.service
```

The backfill fetches what the venue still serves and marks the rows `acquisition=backfill`; it then keeps polling
like the unit, so stop it (Ctrl-C ends the sessions cleanly) once the journal shows the backfill finished.

## Serving it (the observations family)

Edit `/etc/quant-platform/api-server.env`: add `observations` to `QP_API_FAMILIES` and set
`QP_API_OBSERVATION_ROOT=/srv/marketdata/observational`. Issue the client of the Quantower host with
[DECK_PKI_OPERATIONS.md](DECK_PKI_OPERATIONS.md) and give it **`j02.observations.read` and nothing else**:

```bash
infra/pki/issue-client.sh /srv/quant-platform-pki quantower        # prints fingerprint=sha256:...
# principals.json gains: {"principal_id": "quantower", "fingerprint": "sha256:<hex>", "scopes": ["j02.observations.read"]}
sudo systemctl restart quant-platform-api.service quant-platform-worker.service
```

The API restart ends every client session (the API and the worker restart together, as in the handoff runbook). The
reference client is `clients/observations/obs_read_client.py`; it opens no server file.

## Moving to a dedicated disk later

Mounting a disk on the root hides what is already there, so copy first. Nothing is removed by these steps.

1. Stop the collectors: `sudo systemctl stop 'quant-platform-obs@*.service'` (the interval is a gap).
2. Mount the new disk on a temporary directory, copy with `sudo cp -a /srv/marketdata/observational/. <temporary>/`,
   and compare with `sudo diff -r /srv/marketdata/observational <temporary>` (no output means equal).
3. Add the disk to `/etc/fstab` by UUID, with `nofail` so a missing disk does not block the boot:
   `UUID=<uuid>  /srv/marketdata/observational  ext4  defaults,noatime,nofail  0  2`. Then `sudo systemctl daemon-reload`,
   unmount the temporary directory, `sudo mount /srv/marketdata/observational` and check it with `findmnt`.
4. Repeat the ownership and access checks of the install on the mounted root, then start the collectors.

The old copy stays hidden under the mount and still uses space on `/srv`; what to do with it is the owner's decision.

## Promotion

The observational collectors are server units like the others: **every unit of the server runs the same commit**
(ADR-0068 section 8). The promotion of [DECK_HANDOFF_RUNBOOK.md](DECK_HANDOFF_RUNBOOK.md) declares the new commit in
`/etc/quant-platform/observation-collector.env` and restarts every installed instance:

```bash
sudo sed -i "s/^QP_OBS_CODE_REF=.*/QP_OBS_CODE_REF=${DEPLOYED_SHA}/" /etc/quant-platform/observation-collector.env
sudo systemctl restart 'quant-platform-obs@*.service'
```

Never restart them without updating `QP_OBS_CODE_REF` first: the commit is recorded in every session and sealed
manifest, and it must be the code that runs.

## Importing a desktop cache (ADR-0076 section 7, `Q09`)

The desktop cache is market data, not code: it travels as data, never through Git. The diary is never copied.

1. On the desktop, make a **frozen copy** of `liquidations`, `options` and `oi` only (not the live cache a recorder
   writes; a file that changes later is refused by the next import). Liquidation sessions still open on the desktop
   are imported as `desktop-unrecorded` (rows without coverage): import after their connection has closed when you
   can.
2. Transfer the copy to an operator directory on the server outside the observational root, e.g.
   `/srv/marketdata/incoming/desktop-cache-<date>/`.
3. Import, as the service user:

```bash
sudo -u qp-obs /opt/market-platform/.venv/bin/python tools/observation_import.py \
  --cache /srv/marketdata/incoming/desktop-cache-<date> --root /srv/marketdata/observational \
  --tool-commit "${DEPLOYED_SHA}" --host <desktop-host-name>
```

The import is idempotent; it prints what it imported and refused. An import that did not finish leaves
`_imports/<id>.partial` and blocks the next one until the operator has inspected it.

## Soak (ADR-0076 section 10, at least 24 hours)

With every family running, sample for at least 25 hours, then report a full 24-hour window:

```bash
sudo -u qp-obs /opt/market-platform/.venv/bin/python tools/observation_soak.py sample \
  --root /srv/marketdata/observational --out /var/tmp/obs-soak.jsonl --interval 60 --duration 90000
sudo -u qp-obs /opt/market-platform/.venv/bin/python tools/observation_soak.py report \
  --root /srv/marketdata/observational --samples /var/tmp/obs-soak.jsonl \
  --from <YYYY-MM-DDTHH:MM> --to <24 hours later>
```

The report states, for the window: free bytes and growth per family per day (and the days until the free space is
used), CPU and resident memory per collector and its restarts, and per source the sessions, end reasons, gaps, sealed
hours, lines and failed samples. Record it as the soak evidence; it claims nothing it did not measure. Run the sampler
in a `tmux` session or as a transient unit (`systemd-run`), and keep the samples file outside the observational
root, where `qp-obs` can write (`/srv/marketdata` itself is not assumed writable). `/var/tmp` is not permanent: copy
the samples and the report away when the soak ends.

## Failures

- **The host went down** (ADR-0076 F2: four of five boots ended uncleanly): on restart each collector recovers its
  unsealed hour (`sealed_by: recovery`) and ends the previous session `unclean_stop` at its last receive time; the
  interval until the new session is a gap in every read. Nothing is reconstructed.
- **Pressure**: `critical` stops `option-chain` and `depth-sample` with a `pressure` gap; `exhausted` stops all. The
  processes stay up, check again every 60 seconds and resume by themselves in a new session once space is available.
- **A venue refuses or changes its format**: the source records the failed sample with its status and keeps the
  others running (`sources` shows the last session and its state).
- **A dedicated disk is missing at boot** (only with its `fstab` entry, `nofail`): the unit has
  `RequiresMountsFor=/srv/marketdata/observational`, so no instance starts without the mount and nothing is written to the directory underneath on `/srv`. Fix the mount
  (`findmnt`), then start the instances; the interval is a gap.

## What this does not do

It does not admit any observation to the canonical data, does not run the deck or any feature on it, does not delete
or rotate anything (retention is the owner's: keep everything), and does not change the live-ingest units, their
checkpoints or environment.
