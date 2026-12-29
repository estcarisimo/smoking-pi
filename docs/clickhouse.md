# ClickHouse backend

ClickHouse is an alternative to InfluxDB for the Pro edition. InfluxDB stays
the default; ClickHouse works but is the less traveled path.

```bash
sudo smoking-pi install --edition pro --database clickhouse
```

The backend is fixed at install (`TSDB_TYPE`). `smoking-pi up` and every
other command then add the ClickHouse overlay and profile by themselves.

## What runs

- The exporter, `rrd2clickhouse.py`, reads the SmokePing RRD files and
  inserts one row per sample into `smokeping.latency`. It creates the
  database and the table itself.
- The table has a one-year TTL: ClickHouse deletes rows older than a year.
- Grafana uses the official `grafana-clickhouse-datasource` plugin, baked
  into the image. It connects as `grafana_reader`, a user that can only read
  the `smokeping` database
  ([What the data sources can do](upgrades.md#what-the-data-sources-can-do)).
- Four dashboards have a ClickHouse version, under
  `provisioning/dashboards-clickhouse/`: Individual Pings, DNS Resolvers,
  HTTP by Version, and Side-by-Side. Every other dashboard reads InfluxDB
  and is not provisioned in ClickHouse mode.

Some data exists only with InfluxDB. ClickHouse mode has no `target_host`
history, which records the host behind each target over time, so only the
current host is known. It has no `target_labels` either: the service labels
of the [service taxonomy](taxonomy.md) are the same in either mode, in the
web admin, `smoking-pi taxonomy` and the assistants, but the ClickHouse
dashboards have no **Service category** variable.

## Values and units

`packet_loss` is a percent, 0–100. The RRD's `loss` is a count of lost
pings, and probes send different numbers of pings (FPing 10, DNS 5), so the
exporter divides by the number of `ping1..pingN` data sources in each RRD.
`rrd2influx.py` stores the same quantity as a 0–1 ratio.

`category` and `measurement_type` use the InfluxDB exporter's vocabulary:
`topsites`, `netflix`, `dns`, `custom`, and `latency`, `dns_latency`. They do
not use the RRD directory names, so a query on
`category = 'DNS_Resolvers'` returns nothing.

## Checking a deployment

```bash
sudo smoking-pi doctor --live
docker exec smokeping-pro-clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --query "SELECT count(), max(timestamp) FROM smokeping.latency"'
```

The doctor runs every ClickHouse dashboard's queries through Grafana and
names any error. The query shows whether rows arrive. Grafana's boot log
should show:

```text
grafana-entrypoint: building ClickHouse provisioning tree in /var/lib/grafana/provisioning-active
grafana-entrypoint: ClickHouse dashboard provider activated
grafana-entrypoint: datasources provisioned from /var/lib/grafana/provisioning-active
grafana-entrypoint: clickhouse: Grafana's read-only credential is in place
```

## Traps

These cost time once; each is handled in the code.

- `shared/modules/clickhouse/init/` is mounted at
  `/docker-entrypoint-initdb.d` and never runs. Docker seeds a new named
  volume from the image, whose `/var/lib/clickhouse` is already populated,
  so the entrypoint skips the init hook. The exporter runs
  `CREATE DATABASE` and `CREATE TABLE IF NOT EXISTS` on connect instead. The
  SQL files document the intended schema.
- The exporter connects without a database, because naming a missing one
  fails the connection, and selects `smokeping` only after creating it.
  Without that step every insert goes to `default.latency` and the log
  fills with `Table default.latency does not exist. Maybe you meant
  smokeping.latency?`.
- ClickHouse rejects a whole batch for one column the table does not
  declare (`Unrecognized column 'rrd_file'`). The exporter lists its columns
  once, in `INSERT_COLUMNS`, and a test checks them against its
  `CREATE TABLE`.
- The datasource plugin reads `host` and `port` from `jsonData` and ignores
  the top-level `url`. With only `url` set, its health check fails with
  `[config] invalid server host. Either empty or not set`, which looks like
  a network problem and is not one.
- Grafana's provisioning directory is a read-only bind mount, so nothing can
  add a provider file to it. In ClickHouse mode the entrypoint builds a
  writable tree at `/var/lib/grafana/provisioning-active` with only the
  ClickHouse datasource and dashboards, and points `GF_PATHS_PROVISIONING` at
  it.

## Switching back to InfluxDB

`smoking-pi config set` refuses to change `TSDB_TYPE`: switching backends is
a reinstall, and no data moves between them.

```bash
sudo smoking-pi backup
sudo smoking-pi purge --config
sudo smoking-pi install --edition pro --database influxdb
```

`purge --config` deletes the active services' volumes and the env file,
PostgreSQL's targets included, so the new install starts from the seed
targets. Keep the backup:
it holds the ClickHouse data and the old configuration.
