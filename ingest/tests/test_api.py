"""End-to-end tests against a real PostgreSQL.

    cd ingest && DB_HOST=127.0.0.1 DB_PORT=5432 DB_NAME=sensors_test DB_USER=... DB_PASSWORD=... \
        pytest tests/

WARNING: drops and recreates all tables in the target database.
"""
import contextlib
import gzip
import io
import json
import os
import sys

import psycopg
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import db, manage, reimport  # noqa: E402
from app.main import app  # noqa: E402

URL = "/api/v1/readings"
PARTNER = "/api/v1/partner/history"


def record(seq, boot=1, **overrides):
    rec = {
        "node_id": "node-01", "boot_count": boot, "sample_seq": seq,
        "timestamp_utc": f"2026-10-27T15:{seq % 60:02d}:00Z", "rtc_ok": 1, "uptime_s": 60 * seq,
        "ph": 7.1, "temp_c": 11.4, "ec_us_cm": 412, "do_mg_l": 9.8,
        "nh4_reported_mg_l": 0.12, "no3_reported_mg_l": 2.4, "flow_l_min": None,
        "depth_m": 0.35, "voltage_v": 3.92, "do_ok": 1, "ph_ok": 1, "ec_ok": 1,
        "nh4_ok": 1, "no3_ok": 1, "temp_ok": 1, "temp_source": "ec_probe",
        "flow_placeholder": 1, "test_mode": 0,
    }
    rec.update(overrides)
    return rec


def query(sql, params=()):
    with psycopg.connect(db.conninfo()) as conn:
        return conn.execute(sql, params).fetchall()


def new_device(node_id):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert manage.main(["add-device", node_id, "--name", "test"]) == 0
    return [ln.strip() for ln in out.getvalue().splitlines() if ln.strip().startswith("sk_")][0]


def new_reader(reader_id, node_id):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert manage.main(["add-reader", reader_id, node_id]) == 0
    key, = [word for word in out.getvalue().split() if word.startswith("ro_")]
    return key


@pytest.fixture(scope="module")
def client():
    with psycopg.connect(db.conninfo(), autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS read_keys, rejected_records, readings, raw_batches, devices CASCADE")
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def key(client):
    return new_device("node-01")


def post(client, key, body, **headers):
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return client.post(URL, content=data, headers={"X-API-Key": key, "Content-Type": "application/json", **headers})


def test_auth_required(client, key):
    assert client.post(URL, json={"records": []}).status_code == 401
    r = post(client, "sk_wrong", {"records": []})
    assert r.status_code == 401 and r.json()["error"] == "invalid_api_key"


def test_good_batch_then_resend_is_duplicate(client, key):
    batch = {"node_id": "node-01", "fw_version": "1.0.3", "records": [record(i) for i in range(1, 4)]}
    r = post(client, key, batch)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["received"], body["inserted"], body["duplicates"], body["rejected"]) == (3, 3, 0, 0)
    assert body["server_time_utc"].endswith("Z")

    r = post(client, key, batch)  # device never got the first response and retries
    body = r.json()
    assert r.status_code == 200
    assert (body["inserted"], body["duplicates"]) == (0, 3)

    rows = query("SELECT rtc_ok, do_ok, test_mode, fw_version, ec_us_cm FROM readings WHERE boot_count = 1 AND sample_seq = 1")
    assert rows == [(True, True, False, "1.0.3", 412.0)]


def test_same_seq_after_reboot_is_new_record(client, key):
    r = post(client, key, {"records": [record(1, boot=2)]})
    assert r.json()["inserted"] == 1


def test_bad_record_does_not_block_batch(client, key):
    bad = record(10)
    del bad["sample_seq"]
    bad["ph"] = "abc"
    r = post(client, key, {"records": [bad, record(11)]})
    body = r.json()
    assert r.status_code == 200
    assert (body["inserted"], body["rejected"]) == (1, 1)
    errors = query("SELECT error FROM rejected_records")
    assert any("sample_seq" in e[0] and "ph" in e[0] for e in errors)


def test_nan_and_infinity_become_null(client, key):
    raw = json.dumps({"records": [record(20)]}).replace('"ph": 7.1', '"ph": NaN').replace('"temp_c": 11.4', '"temp_c": 1e999')
    r = post(client, key, raw)
    assert r.json()["inserted"] == 1
    assert query("SELECT ph, temp_c FROM readings WHERE sample_seq = 20") == [(None, None)]


def test_fallback_dedupe_without_boot_count(client, key):
    rec = record(30)
    del rec["boot_count"]
    assert post(client, key, {"records": [rec]}).json()["inserted"] == 1
    assert post(client, key, {"records": [rec]}).json()["duplicates"] == 1


def test_duplicate_inside_one_batch(client, key):
    body = post(client, key, {"records": [record(40), record(40)]}).json()
    assert (body["inserted"], body["duplicates"]) == (1, 1)


def test_node_mismatch(client, key):
    r = post(client, key, {"node_id": "node-99", "records": [record(50)]})
    assert r.status_code == 403
    body = post(client, key, {"records": [record(51, node_id="node-99")]}).json()
    assert body["rejected"] == 1


def test_limits_and_malformed_bodies(client, key):
    r = post(client, key, {"records": [record(i, boot=9) for i in range(201)]})
    assert r.status_code == 413 and r.json()["error"] == "too_many_records"
    assert post(client, key, "{not json").status_code == 400
    assert post(client, key, {"rows": []}).status_code == 400
    assert post(client, key, b"x" * 1_000_001).status_code == 413


def test_empty_batch_is_heartbeat(client, key):
    r = post(client, key, {"records": []})
    assert r.status_code == 200 and r.json()["batch_id"] is None
    assert query("SELECT last_seen_at IS NOT NULL FROM devices WHERE node_id = 'node-01'") == [(True,)]


def test_gzip_body(client, key):
    raw = gzip.compress(json.dumps({"records": [record(60)]}).encode())
    r = post(client, key, raw, **{"Content-Encoding": "gzip"})
    assert r.status_code == 200 and r.json()["inserted"] == 1


def test_extra_fields_and_odd_values(client, key):
    recs = [
        record(70, new_sensor_x=1.5, temp_source="ec\u0000probe"),
        record(71, timestamp_utc="2026-10-27T15:00:00"),   # no timezone -> UTC
        record(72, timestamp_utc=1793113200),               # Unix seconds
        record(73, sample_seq=2**70),                       # out of range
        "not an object",
    ]
    body = post(client, key, {"records": recs}).json()
    assert (body["inserted"], body["rejected"]) == (3, 2)
    assert query("SELECT extra->>'new_sensor_x', temp_source FROM readings WHERE sample_seq = 70") == [("1.5", "ecprobe")]
    ts = query("SELECT to_char(timestamp_utc AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') FROM readings WHERE sample_seq IN (71, 72) ORDER BY sample_seq")
    assert ts == [("2026-10-27 15:00",), ("2026-10-27 15:00",)]


def test_blank_csv_fields_are_null(client, key):
    body = post(client, key, {"records": [record(80, ph="", do_ok="  ", temp_source="")]}).json()
    assert body["inserted"] == 1, body
    assert query("SELECT ph, do_ok, temp_source FROM readings WHERE sample_seq = 80") == [(None, None, None)]


def test_missing_timestamp_ok_with_boot_count(client, key):
    body = post(client, key, {"records": [record(81, boot=5, timestamp_utc="", rtc_ok=0),
                                          record(82, boot=5, timestamp_utc=None, rtc_ok=0)]}).json()
    assert (body["inserted"], body["rejected"]) == (2, 0), body
    assert post(client, key, {"records": [record(81, boot=5, timestamp_utc="", rtc_ok=0)]}).json()["duplicates"] == 1
    no_identity = record(83, timestamp_utc=None)
    del no_identity["boot_count"]
    assert post(client, key, {"records": [no_identity]}).json()["rejected"] == 1


def test_read_back_and_disable(client, key):
    r = client.get(URL + "?limit=5", headers={"X-API-Key": key})
    assert r.status_code == 200 and len(r.json()["readings"]) == 5
    assert manage.main(["disable", "node-01"]) == 0
    assert post(client, key, {"records": []}).status_code == 401
    assert manage.main(["enable", "node-01"]) == 0
    assert post(client, key, {"records": []}).status_code == 200


def test_dashboard_endpoint(client, key):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def at(minutes_ago):
        return (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    dash_key = new_device("node-dash")
    def rec(seq, **kw):
        return record(seq, node_id="node-dash", **kw)
    post(client, dash_key, {"records": [
        rec(900, boot=50, timestamp_utc=at(150), ph=7.0, flow_l_min=120, flow_placeholder=0),
        rec(901, boot=50, timestamp_utc=at(90), ph=7.2, flow_l_min=120, flow_placeholder=0),
        rec(902, boot=50, timestamp_utc=at(30), ph=7.4, ph_ok=1, do_mg_l=9.0, do_ok=0,
               flow_l_min=60, flow_placeholder=1),
        rec(903, boot=50, timestamp_utc=at(5), ph=9.9, test_mode=1),
    ]})
    body = client.get("/api/v1/dashboard").json()
    node = next(n for n in body["nodes"] if n["deviceId"] == "node-dash")
    assert node["name"] == "test"
    assert node["samples"]["ph"] == 7.4                 # test_mode record (9.9) excluded
    assert node["samples"]["dissolvedOxygen"] is None   # do_ok = 0
    assert node["samples"]["flow"] is None              # placeholder flow
    assert node["observedAt"] == at(30)
    assert node["tideState"] == "unknown" and node["testMode"] is False
    hours = [h["hour"] for h in node["history"]]
    assert hours == sorted(hours) and len(hours) >= 2
    assert any(h["flow"] is not None and abs(h["flow"] - 0.002) < 1e-9 for h in node["history"])  # 120 L/min
    assert "api_key" not in json.dumps(body) and "boot_count" not in json.dumps(body)

    with_test = client.get("/api/v1/dashboard?include_test=true").json()
    assert next(n for n in with_test["nodes"] if n["deviceId"] == "node-dash")["samples"]["ph"] == 9.9
    assert manage.main(["disable", "node-dash"]) == 0
    assert all(n["deviceId"] != "node-dash" for n in client.get("/api/v1/dashboard").json()["nodes"])
    assert client.get("/api/v1/dashboard?hours=0").status_code == 422


def test_history_endpoint(client, key):
    import csv as csvmod
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def at(minutes_ago):
        return (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    hist_key = new_device("node-hist")
    def rec(seq, **kw):
        return record(seq, boot=7, node_id="node-hist", **kw)
    post(client, hist_key, {"records": [rec(1, timestamp_utc=at(60 * 30)), rec(2, timestamp_utc=at(120))]})
    post(client, hist_key, {"records": [
        rec(3, timestamp_utc=at(90), do_ok=0, temp_source="=cmd()"),
        rec(4, timestamp_utc=at(30), test_mode=1),
        rec(5, timestamp_utc=None, rtc_ok=0),
    ]})

    body = client.get("/api/v1/history?node_id=node-hist").json()
    assert body["nodeId"] == "node-hist" and body["name"] == "test"
    assert [r["sample_seq"] for r in body["readings"]] == [5, 3, 2, 1]   # newest first, test record hidden
    assert body["readings"][0]["timestampUtc"] is None and body["readings"][0]["observedAt"]
    flagged = next(r for r in body["readings"] if r["sample_seq"] == 3)
    assert flagged["do_ok"] is False and flagged["do_mg_l"] == 9.8       # raw value kept, flag shown
    assert len(body["uploads"]) == 2 and body["uploads"][0]["records"] == 3
    assert {"deviceId": "node-hist", "name": "test"} in body["nodes"]
    assert body["truncated"] is False

    last_day = client.get("/api/v1/history?node_id=node-hist&hours=24").json()
    assert [r["sample_seq"] for r in last_day["readings"]] == [5, 3, 2]
    with_test = client.get("/api/v1/history?node_id=node-hist&include_test=true").json()
    assert [r["sample_seq"] for r in with_test["readings"]][:2] == [5, 4]

    resp = client.get("/api/v1/history?node_id=node-hist&format=csv")
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    rows = list(csvmod.reader(resp.text.splitlines()))
    assert rows[0][:4] == ["observed_at_utc", "timestamp_utc", "received_at_utc", "boot_count"]
    assert len(rows) == 5
    assert "'=cmd()" in resp.text and ",=cmd()" not in resp.text      # no spreadsheet formulas

    assert client.get("/api/v1/history?node_id=nope").status_code == 404
    assert client.get("/api/v1/history?hours=0").status_code == 422
    assert client.get("/api/v1/history?format=xml").status_code == 422
    assert client.get("/api/v1/history").json()["nodeId"]                 # defaults to a node with data


def test_partner_history_scope_and_formats(client):
    import csv
    from datetime import datetime, timedelta, timezone

    node = "node-partner"
    device = new_device(node)
    reader = new_reader("partner", node)
    headers = {"X-API-Key": reader}
    for denied in ({}, {"X-API-Key": "ro_wrong"}, {"X-API-Key": device}):
        assert client.get(PARTNER, headers=denied).status_code == 401
    repeated = [("X-API-Key", reader), ("X-API-Key", reader)]
    assert client.get(PARTNER, headers=repeated).status_code == 401
    assert client.get(PARTNER, headers=headers).json()["readings"] == []
    assert client.get(URL, headers=headers).status_code == 401
    assert client.post(PARTNER, headers=headers).status_code == 405

    now = datetime.now(timezone.utc)
    batch = {"records": [
        record(801, node_id=node, timestamp_utc=(now - timedelta(days=3)).isoformat()),
        record(802, node_id=node, timestamp_utc=now.isoformat()),
        record(803, node_id=node, timestamp_utc=now.isoformat(), test_mode=1),
    ]}
    assert post(client, reader, batch).status_code == 401
    assert post(client, device, batch).json()["inserted"] == 3
    other = new_device("node-other")
    other_batch = {"records": [record(804, node_id="node-other", timestamp_utc=now.isoformat())]}
    assert post(client, other, other_batch).json()["inserted"] == 1
    for params in ({"node_id": "node-other"}, {"include_test": "true"}):
        assert client.get(PARTNER, params=params, headers=headers).status_code == 403

    response = client.get(PARTNER, headers=headers)
    assert "no-store" in response.headers["cache-control"]
    body = response.json()
    assert body["nodeId"] == node and "uploads" not in body and "nodes" not in body
    assert [r["sample_seq"] for r in body["readings"]] == [802, 801]
    csv_resp = client.get(PARTNER, params={"format": "csv", "node_id": node, "hours": 48}, headers=headers)
    assert "no-store" in csv_resp.headers["cache-control"]
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert [r["sample_seq"] for r in csv.DictReader(io.StringIO(csv_resp.text))] == ["802"]


def test_reader_lifecycle(client, capsys):
    node = "node-rotate"
    device = new_device(node)
    reader = new_reader("original", node)
    headers = {"X-API-Key": reader}
    digest = db.hash_key(reader)
    assert query("SELECT api_key_hash FROM read_keys WHERE reader_id = 'original'") == [(digest,)]
    assert manage.main(["add-reader", "original", node]) == 1
    assert manage.main(["add-reader", "missing", "not-a-node"]) == 1
    assert manage.main(["disable", node]) == 0
    assert manage.main(["add-reader", "inactive", node]) == 1
    assert client.get(PARTNER, headers=headers).status_code == 401
    assert manage.main(["enable", node]) == 0
    assert manage.main(["list-readers"]) == 0
    output = capsys.readouterr()
    assert "original" in output.out and node in output.out
    assert "ro_" not in output.out + output.err and digest not in output.out + output.err

    replacement = new_reader("replacement", node)
    assert client.get(PARTNER, headers=headers).status_code == 200
    assert manage.main(["revoke-reader", "original"]) == 0
    assert client.get(PARTNER, headers=headers).status_code == 401
    assert manage.main(["add-reader", "original", node]) == 1
    assert manage.main(["revoke-reader", "original"]) == 1
    assert client.get(PARTNER, headers={"X-API-Key": replacement}).status_code == 200
    assert post(client, device, {"records": []}).status_code == 200


def test_record_uuid_dedupe(client, key):
    uuid_key = new_device("node-uuid")
    def rec(seq, uid, boot=1, **kw):
        r = record(seq, boot=boot, node_id="node-uuid", **kw)
        if uid is not None:
            r["record_uuid"] = uid
        return r
    a = "6f1c2b8e-4d2a-4c7e-9b1a-0a1b2c3d4e5f"
    b = "0d9b1f3c-8e7a-4f60-a2c1-5e6f7a8b9c0d"

    first = post(client, uuid_key, {"records": [rec(1, a)]}).json()
    assert first["inserted"] == 1
    # same UUID again (a retry): duplicate, even with a different boot counter
    assert post(client, uuid_key, {"records": [rec(1, a.upper(), boot=9)]}).json()["duplicates"] == 1
    # boot counter reset (SD swap): same boot/seq, new UUID -> stored
    assert post(client, uuid_key, {"records": [rec(1, b, timestamp_utc="2026-11-22T10:00:00Z")]}).json()["inserted"] == 1
    # records without a UUID still de-duplicate on boot_count/sample_seq
    body = post(client, uuid_key, {"records": [rec(2, None), rec(2, None)]}).json()
    assert (body["inserted"], body["duplicates"]) == (1, 1)
    assert query("SELECT count(*) FROM readings WHERE node_id = 'node-uuid' AND sample_seq = 2") == [(1,)]
    # a UUID alone is enough identity, even without a clock or boot counter
    no_clock = rec(3, "a3b4c5d6-e7f8-4a9b-8c7d-6e5f4a3b2c1d", timestamp_utc=None, rtc_ok=0)
    del no_clock["boot_count"]
    assert post(client, uuid_key, {"records": [no_clock]}).json()["inserted"] == 1
    # malformed UUIDs are rejected with a reason, the rest of the batch is kept
    body = post(client, uuid_key, {"records": [rec(4, "not-a-uuid"), rec(5, "")]}).json()
    assert (body["inserted"], body["rejected"]) == (1, 1)   # "" is treated as no UUID
    assert query("SELECT count(*) FROM readings WHERE node_id = 'node-uuid' AND record_uuid = %s", (a,)) == [(1,)]

    hist = client.get("/api/v1/history?node_id=node-uuid").json()
    assert a in [r["record_uuid"] for r in hist["readings"]]
    assert "record_uuid" in client.get("/api/v1/history?node_id=node-uuid&format=csv").text.splitlines()[0]


def test_schema_migrates_old_indexes(client, key):
    # an existing database still has the old unique indexes: re-running the
    # schema swaps them for the UUID-aware ones and keeps the data
    with psycopg.connect(db.conninfo(), autocommit=True) as conn:
        conn.execute("DROP INDEX IF EXISTS readings_uniq_boot_seq_v2")
        # (old name; excludes the UUID test node, whose rows only the new rules allow)
        conn.execute("CREATE UNIQUE INDEX readings_uniq_boot_seq ON readings (node_id, boot_count, sample_seq) "
                     "WHERE boot_count IS NOT NULL AND node_id <> 'node-uuid'")
    before = query("SELECT count(*) FROM readings")[0][0]
    db.init_schema()
    db.init_schema()
    names = {r[0] for r in query("SELECT indexname FROM pg_indexes WHERE tablename = 'readings'")}
    assert {"readings_uniq_uuid", "readings_uniq_boot_seq_v2", "readings_uniq_timestamp_v2"} <= names
    assert "readings_uniq_boot_seq" not in names
    assert query("SELECT count(*) FROM readings")[0][0] == before


def test_reimport_after_boot_counter_reset(client, key):
    sd_key = new_device("node-sd")
    def rec(seq, ts, ph):
        return record(seq, boot=1, node_id="node-sd", timestamp_utc=ts, ph=ph)
    old_a = rec(1, "2026-11-10T10:00:00Z", 7.0)
    old_b = rec(2, "2026-11-10T10:30:00Z", 7.1)
    new_a = rec(1, "2026-11-20T09:00:00Z", 7.6)     # after the SD swap: same boot/seq, new reading
    new_b = rec(2, "2026-11-20T09:30:00Z", 7.7)
    post(client, sd_key, {"records": [old_a, old_b]})
    assert post(client, sd_key, {"records": [new_a, new_b]}).json()["duplicates"] == 2   # wrongly dropped
    post(client, sd_key, {"records": [old_a]})                                            # a genuine retry
    post(client, sd_key, {"records": [new_a]})                                            # the node retries a dropped one

    lines = []
    dry = reimport.run("node-sd", None, apply=False, out=lines.append)
    assert dry["to_import"] == 2 and dry["identical"] == 2
    assert query("SELECT count(*) FROM readings WHERE node_id = 'node-sd'") == [(2,)]   # dry run wrote nothing
    assert any("would import" in line and "ph=7.6" in line for line in lines)

    done = reimport.run("node-sd", None, apply=True, out=lambda *_: None)
    assert done["imported"] == 2
    rows = query("SELECT ph, record_uuid IS NOT NULL, extra->>'reimported_from_batch' IS NOT NULL "
                 "FROM readings WHERE node_id = 'node-sd' ORDER BY timestamp_utc")
    assert rows == [(7.0, False, False), (7.1, False, False), (7.6, True, True), (7.7, True, True)]

    again = reimport.run("node-sd", None, apply=True, out=lambda *_: None)
    assert again["imported"] == 0                                                        # idempotent
    assert query("SELECT count(*) FROM readings WHERE node_id = 'node-sd'") == [(4,)]


def test_raw_batches_kept(client, key):
    n_batches, n_records = query("SELECT count(*), sum(record_count) FROM raw_batches")[0]
    assert n_batches > 5 and n_records > 10


def test_health_and_docs(client):
    assert client.get("/healthz").json()["status"] == "ok"
    spec = client.get("/openapi.json").json()
    assert "X-API-Key" in json.dumps(spec)
    assert client.get("/docs").status_code == 200
