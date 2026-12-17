# Sensor ingestion API

Receives batches of readings from the cellular field nodes and stores them in
PostgreSQL. Runs as three extra services in this repository's `docker-compose.yml`,
behind the existing nginx proxy:

| Public URL | Service | Database |
|---|---|---|
| `https://rivermonitor.aber.ac.uk/cam/api/v1/readings` | `ingest-api` (production) | `sensors` |
| `https://rivermonitor.aber.ac.uk/cam/dev/api/v1/readings` | `ingest-api-dev` (testing, `/cam/dev/docs` enabled) | `sensors_dev` |
| `.../cam/api/v1/history` and `.../cam/dev/api/v1/history` (read-only, public, used by `/cam/history.html`; `format=csv` for a download) | `ingest-api`, `ingest-api-dev` | |
| `.../cam/api/v1/partner/history` and `.../cam/dev/api/v1/partner/history` (requires a reader key) | `ingest-api`, `ingest-api-dev` | |
| – (internal only) | `ingest-db` (Postgres 16, volume `ingest-pgdata`) | |

`API.md` is the interface spec for the firmware.

The proxy resolves the API containers at request time, so if they are stopped or
fail, `/cam/` and the EMWAC site keep working; only `/cam/api/` and `/cam/dev/`
return 502.

## Deploy (Portainer)

1. Push these changes to the repository.
2. Portainer → `local` → **Stacks** → the stack that runs this repository.
3. Under **Environment variables**, add `INGEST_DB_PASSWORD` with a long random
   value (letters and digits only is simplest). Without it the deploy stops with a
   clear error and nothing is changed.
4. **Pull and redeploy** (tick "re-pull image" / rebuild if offered). The proxy
   and dashboard containers are rebuilt too, so the site may blink for a few
   seconds; pick a quiet moment.
5. Check `https://rivermonitor.aber.ac.uk/cam/dev/healthz` returns `{"status":"ok", ...}`
   and `https://rivermonitor.aber.ac.uk/cam/dev/docs` shows the API page.

If you deploy from a shell instead: `INGEST_DB_PASSWORD=... docker compose up -d --build`.

## Issue API keys

Portainer → **Containers** → the `ingest-api-dev` container → **Console** →
Connect (`/bin/sh`):

```sh
python -m app.manage add-device node-01 --name "River site A"
```

The key is printed once; only its hash is stored. Use the `ingest-api` container
for production keys. Dev and production keys are separate.

Other commands: `list`, `rotate-key node-01`, `disable node-01`, `enable node-01`.

## Give a partner read-only access

The partner route requires its own key. Existing dashboard and history URLs
remain public. Revocation stops access through the partner route only.

After redeploying, open the **Console** of `ingest-api` for production or
`ingest-api-dev` for testing. Check the active node ID with the first command.
Use a unique reader name for each key.

```sh
python -m app.manage list
python -m app.manage add-reader ccc node-01
python -m app.manage list-readers
```

Save the `ro_` key when it appears. Only its SHA-256 hash is stored. Share it
through a secure channel. Keep it out of URLs, logs, commits and browser code.
The device upload key stays on the buoy. Neither key grants the other's privileges.

Send one `X-API-Key` header with the reader key over HTTPS. For example, use
`GET https://rivermonitor.aber.ac.uk/cam/api/v1/partner/history?hours=48`.
Append `&format=csv` for CSV. The key selects the node automatically.

* JSON includes `nodeId`, `readings` and `truncated`. Each reading uses the public
  history field names and flags. The node directory and upload log are omitted.
* Both formats return at most 5,000 non-test records, newest first.
  Optional `hours` (1–8784) uses observation time. When polling, overlap time
  windows and deduplicate by node and `record_uuid` where available. Late uploads
  older than the window require a wider fetch.
* Missing, invalid or revoked keys and disabled nodes return HTTP 401.
  Requesting a different `node_id` or `include_test=true` returns HTTP 403.

To check the running API from inside the container, use the following command.
Paste the reader key at the hidden prompt. A successful response prints the
status, node ID and reading count.

```sh
python -c 'import getpass, json, urllib.request as u
q = u.Request("http://127.0.0.1:8000/api/v1/partner/history?hours=48",
              headers={"X-API-Key": getpass.getpass("Reader key: ").strip()})
with u.urlopen(q, timeout=10) as r:
    data = json.load(r)
    print(r.status, data["nodeId"], len(data["readings"]))'
```

To rotate, first issue a second key with a fresh name such as `ccc-v2`. Once
the partner switches, run `python -m app.manage revoke-reader ccc` to retire
the original key permanently. Reader names cannot be reused.

## Data

| Table | Contents |
|---|---|
| `devices` | registered nodes, key hash, last seen |
| `read_keys` | reader ID, assigned node, key hash, issue and revocation times |
| `readings` | one row per record; de-duplicated on `node_id + record_uuid`, else `node_id + boot_count + sample_seq`, else `node_id + timestamp_utc` |
| `raw_batches` | every request body exactly as received |
| `rejected_records` | records that failed validation, with the reason |

The data lives in the `ingest-pgdata` Docker volume on this server. Redeploying
keeps it. **Never tick "remove volumes" when deleting or recreating the stack.**

Backup (from the `ingest-db` container console):

```sh
pg_dump -U sensors sensors > /var/lib/postgresql/data/backup-$(date +%F).sql
```

## Re-importing readings dropped as duplicates

If a node's boot counter reset before it sent `record_uuid` (for example after an
SD card swap), new readings may have been dropped as duplicates of old ones. Every
upload is archived in `raw_batches`, so they can be recovered. In the `ingest-api`
(or `ingest-api-dev`) container console:

```sh
python -m app.reimport                  # dry run: lists what would be imported
python -m app.reimport --apply          # import them
```

Options: `--node node-01`, `--since 2026-11-15`. Only readings whose time or values
differ from the stored one are imported; genuine retries are skipped, and running
it again imports nothing new.

## Configuration

| Variable | Default | |
|---|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | `db`, `5432`, `sensors`, `sensors`, – | database is created if missing |
| `ROOT_PATH` | empty | public path prefix the proxy strips (`/cam`, `/cam/dev`) |
| `MAX_BATCH_RECORDS` | `200` | larger batches get `413` |
| `MAX_BODY_BYTES` | `1000000` | nginx already limits bodies to 900 KB |
| `DOCS_ENABLED` | `true` | `false` on production |
| `LOG_LEVEL` | `INFO` | |

## Tests

Needs a throw-away Postgres database (the tests drop all tables):

```sh
cd ingest
pip install -r requirements.txt pytest httpx
DB_HOST=127.0.0.1 DB_NAME=sensors_test DB_USER=... DB_PASSWORD=... pytest tests/
```
