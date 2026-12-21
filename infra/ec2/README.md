# Speech Annotator on EC2

The source repository is [sabarinathg-cloud/Speech-annotator-](https://github.com/sabarinathg-cloud/Speech-annotator-). Pushes to `main` run CI. Production promotion is a separate operation on the Linux host. A Git tag identifies the application source for a release. It does not contain a database, generated build or runtime credentials.

## Database release on 21 December 2026

Alembic revision `20261221_0027` widens `annotation_tasks.external_id` to text and keeps the unique key on upload job and task ID. The application release `706b603` already sends full IDs and can use this schema without a restart. Run `python -m alembic upgrade 20261221_0027` from `apps/backend` with the target environment loaded. Use a short PostgreSQL lock timeout and retry if the table is busy. Leave the wider type in place during application rollback. Downgrade refuses to shorten existing IDs.

## Release inventory verified on 16 December 2026

Both services were running `production/20261216-706b603`. The previous pair was `production/20261206-9bfe6c0`. The hourly report and time tracking changes required no schema change.

Each retained release directory maps to the Git tag `production/<directory-name>`. Both services have a directory for each entry below unless the entry specifies one service.

| Directory | Scope |
| --- | --- |
| `20261216-706b603` | Hourly People Activity and time tracking |
| `20261206-9bfe6c0` | Private in-task progress and submission feedback |
| `20261206-f0487f9` | Annotator progress privacy |
| `20261206-235f32f` | Daily goals |
| `20261205-7921f24` | Manual save during autosave, frontend only |
| `20261205-23c49b2` | On-demand recording review |
| `20261204-5748924` | Batch delivery metrics |
| `20261204-1caf3fc` | Contribution counts and time coverage |
| `20261203-50a8bda` | Metrics performance |
| `20261203-legacy-f1071e6` | Legacy backend only |
| `20261201-recovery-f1071e6` | Recovered frontend only |

Some older directories inherited a stale `REVISION` file. The mapping above was checked by comparing file paths and contents against Git for the backend `app`, frontend `app`, `components`, `lib`, `public` and shared types. The December 16 host lockfile omits npm's platform-specific `libc` fields. All remaining lockfile values matched the repository.

## Host files

- The four systemd unit and timer files here correspond to files in `/etc/systemd/system/`. The timer runs the HTTP check once per minute.
- `/opt/annotation-backend/current` and `/opt/annotation-frontend/current` are symlinks to separate `releases/<directory-name>` directories under each service root.
- The backend release contains [launch.py](launch.py), `apps/backend`, a local `vendor` directory and a private `runtime-env.json` object of environment strings. The launcher uses a virtual environment on the mounted volume. Keep credentials and datasets on the host or in secure storage.
- The frontend runs the standalone Next.js server. [healthcheck.py](healthcheck.py) and [check-frontend.py](check-frontend.py) live in `/opt/annotation-frontend/`, outside the release tree.

## Promotion and rollback

1. Fetch from the cloud repository, check CI and resolve the candidate to a full commit ID. Confirm both running paths and the previous rollback targets. Check dependencies and migration compatibility before staging.
2. Stage a fresh directory per service. Use the selected commit for source, preserve the protected backend configuration and write the full commit ID to both `REVISION` files. Build the frontend with the production API URL, copy static and public assets into the standalone layout and keep prior hashed assets available for existing browser sessions.
3. Start candidates on unused loopback ports. Check health, the updated API routes, page content and assets before changing either symlink.
4. Take the deployment lock, recheck previous targets, then switch each symlink by atomic rename. Restart only the corresponding application service, validating the backend before switching the frontend. On failure, restore the saved symlinks for affected services, restart those services and repeat the checks. Leave the VM and PostgreSQL running.
5. Check the process working directories, HTTP responses and authenticated application behavior. Tag the verified source on the cloud remote.

```sh
for service in annotation-backend annotation-frontend; do
  systemctl is-active "$service"
  readlink -f "/opt/$service/current"
  readlink "/proc/$(systemctl show "$service" --property MainPID --value)/cwd"
done
python3 /opt/annotation-frontend/healthcheck.py
python3 /opt/annotation-frontend/check-frontend.py http://127.0.0.1:3000
```

The [December 16 release commands](historical/20261216-706b603.md) show the specific checks and rollback used for that build. The [December 1 recovery script](historical/prepare-release.sh) has fixed source and destination paths. Both are historical records and need review before reuse.
