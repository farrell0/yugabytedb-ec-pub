<p align="center">
  <a href="https://youtu.be/fyBSIvGi5Q4"><img src="https://img.youtube.com/vi/fyBSIvGi5Q4/hqdefault.jpg" alt="Demo video: datacenters for YugabyteDB YSQL (click to play on YouTube)" width="640"></a>
  <br><b>▶ Watch the demo video on YouTube</b>
</p>

# Datacenters for YugabyteDB YSQL

**Fast, region-local commits, plus a live, readable copy in another region, all
inside one YugabyteDB universe.**

<p align="center">
  <img src="images/topology.svg" alt="7-node, 3-region test universe: dc_east holds the primary database, dc_west the asynchronous copy, F7 in central is the tie-breaker master" width="100%">
</p>

The picture above is the universe this feature was tested on. It is an
ordinary YugabyteDB Anywhere (YBA) universe with seven nodes in three regions:

| Node(s) | Region | What it does |
|---|---|---|
| F1, F2, F3 | east | datacenter `dc_east` (RF 3). Holds the **primary** database `bank`: every tablet, every leader and its transaction status tablets. F2 is a master. |
| F4, F5, F6 | west | datacenter `dc_west` (RF 3). Holds `bank_dc_west`, the **secondary**: a read-only copy kept current by xCluster. F5 is a master. |
| F7 | central | the **tie-breaker master**. If all of east (or all of west) is lost, 2 of the 3 masters are still up, so the universe keeps running and the copy can be promoted. |

```sql
CREATE DATACENTER dc_east REGIONS ('east') REPLICATION FACTOR 3;
CREATE DATACENTER dc_west REGIONS ('west') REPLICATION FACTOR 3;
CREATE DATABASE bank PRIMARY DATACENTER dc_east SECONDARY DATACENTER dc_west;
```

The three statements above are the whole setup.

---

## Contents

1. [The problem](#1-the-problem)
2. [The solution](#2-the-solution)
3. [Walk-through: see it work](#3-walk-through-see-it-work)
4. [Why it is safe](#4-why-it-is-safe)
5. [Testing](#5-testing)
6. [What changed in the code](#6-what-changed-in-the-code)
7. [Limits and next steps](#7-limits-and-next-steps)
8. [Building and running it yourself](#8-building-and-running-it-yourself)

---

## 1. The problem

### Multi-region commits are slow

A YugabyteDB universe that spans regions keeps a Raft quorum for every
tablet. When the replicas of a tablet sit in different regions, every write
must be acknowledged by a replica in **another region** before it commits. A
transaction may need this more than once: the data tablets and the
transaction status tablet each need a quorum.

Between distant regions that is typically **40 ms or more per round trip**, on
every commit. It is the price of zero data loss (RPO = 0) when a region fails.

<p align="center"><img src="images/commit-path.svg" alt="Left: a commit waits on another region. Right: with datacenters the commit stays in one region and the copy is asynchronous" width="100%"></p>

Many applications would rather pay that price differently. Regions rarely
fail. When one does, losing the last second or two of writes is acceptable if,
in exchange:

- every normal commit runs at **in-region latency**;
- a **readable, nearly current copy** exists in another region;
- that copy can be made the live database **quickly, with one statement**;
- the rest of the system **keeps running** while the failed region is down.

### xCluster solves it, at a cost

YugabyteDB already has the right engine for this: **xCluster**, asynchronous
replication between two universes. But it means:

- **two universes** to provision, size, upgrade, monitor, back up and pay for;
- replication set up per database, with the second universe's addresses,
  certificates and DDL handling to manage;
- failover and failback driven by an outside runbook (yb-admin or YBA
  workflows), not by the database itself;
- capacity in the second universe that sits mostly idle.

### Every major database offers this model

Asynchronous copies in another region, readable and promotable, are a
standard feature elsewhere. Customers expect it:

| Database | Feature | What it gives |
|---|---|---|
| Oracle Database | Data Guard in Maximum Performance mode; Active Data Guard | Redo shipped asynchronously to a standby; standby open read-only; `SWITCHOVER` and `FAILOVER` commands |
| Microsoft SQL Server | Always On availability groups, asynchronous-commit replicas | Readable secondary replicas; planned and forced failover |
| Amazon Aurora | Aurora Global Database | Storage-level async replication to other regions, usually under a second; read-only secondary regions; switchover and failover |
| Azure SQL Database | Active geo-replication and failover groups | Readable async geo-secondaries; planned and forced failover |
| IBM Db2 | HADR in ASYNC / SUPERASYNC mode | Readable standby; `TAKEOVER HADR` |
| PostgreSQL | Asynchronous streaming replication, hot standby | Read-only standby; `pg_promote()` |
| MySQL | InnoDB ClusterSet | Primary cluster plus async replica clusters in other datacenters; switchover and emergency failover |
| CockroachDB | Physical cluster replication | Async standby cluster in another region; failover to it |
| Apache Cassandra | `NetworkTopologyStrategy` with `LOCAL_QUORUM` | **Datacenters inside one cluster**: writes acknowledged in the local datacenter, other datacenters replicated asynchronously |

Most of these need a second cluster or instance. Cassandra's *datacenters*
do it inside **one** cluster, and that is the model this project brings to
YugabyteDB YSQL.

---

## 2. The solution

### Datacenters: a named subset of the universe

A **datacenter** is a named set of one or more regions, with a replication
factor:

```sql
CREATE DATACENTER dc_east REGIONS ('east') REPLICATION FACTOR 3;
```

Under the covers, a datacenter is an ordinary **YSQL tablespace**. Its
`replica_placement` names those regions, and a marker option labels it as a
datacenter. The regions come from the placement YugabyteDB already tracks for
every node: `cloud.region.zone`, which YBA sets from the provider's regions
and zones. Nothing new is stored on the nodes, and no node is
"assigned" anywhere by hand. A node belongs to a datacenter because of the
region it already runs in.

```
yugabyte=# SELECT * FROM yb_datacenters;
  name   |    regions    | rf |   databases
---------+---------------+----+----------------
 dc_east | {onprem.east} |  3 | {bank}
 dc_west | {onprem.west} |  3 | {bank_dc_west}
```

### Primary datacenter: commits stay in one region

`CREATE DATABASE bank PRIMARY DATACENTER dc_east` places **everything** of the
database in that datacenter: tables, indexes, sequences and leaders. It also
turns on YugabyteDB's existing **tablespace-local transaction status
tables**, so even the commit record stays in the region. A commit now needs 2
of the 3 east replicas, and nothing outside east.

Databases that are not placed in a datacenter behave exactly as they do today.

### Secondary datacenter: xCluster, now inside one universe

`... SECONDARY DATACENTER dc_west` creates a second database, `bank_dc_west`,
in the other datacenter. It keeps that database current with **xCluster in
automatic mode**, the same replication YugabyteDB uses between universes, with
the source and target both in **this** universe:

- data **and DDL** replicate automatically (`CREATE TABLE`, `CREATE INDEX`, …);
- the copy is **readable** at a consistent point in time (the xCluster safe
  time), typically a second or two behind;
- the copy is **read-only**, enforced by xCluster itself;
- sequences continue correctly after a promotion.

### Recovery and failback: one statement each, using database cloning

| Situation | Statement | Uses existing YugabyteDB machinery |
|---|---|---|
| Region lost: make the copy live | `ALTER DATABASE bank_dc_west PROMOTE AND RENAME` | xCluster failover task (restore to safe time) |
| Region back: clean up | `ALTER DATABASE bank_dc_east DROP SECONDARY DATACENTER` | xCluster group deletion |
| Re-protect a database **that has data** | `ALTER DATABASE bank ADD SECONDARY DATACENTER dc_east` | xCluster checkpoint + **database clone** (`CloneNamespace`) + snapshot schedules |
| Planned move, no data loss | `ALTER DATABASE bank SWITCHOVER AND RENAME` | xCluster switchover sequence |

Re-protecting a database that already holds data normally means a backup to
external storage, a restore, and then replication setup. Here it uses
YugabyteDB's **instant database clone** inside the universe: checkpoint, clone,
move the clone's tablets into the target datacenter, then replicate from the
checkpoint. No backup storage, no second cluster, and no copy over a client
connection.

`AND RENAME` swaps the names, so applications keep connecting to `bank`.

<p align="center"><img src="images/lifecycle.svg" alt="Normal, promote, re-protect with clone, switchover back" width="100%"></p>

### Also included

- **Status views**: `yb_datacenters` and `yb_datacenter_status` (role,
  partner, safe time, lag), plus Datacenter and role columns in `\l+`.
- **Bounded data loss**: `yb_datacenter_max_lag` makes writes wait, then fail,
  if the copy falls further behind than you allow.
- **Bounded staleness**: `yb_datacenter_max_staleness` refuses reads on a copy
  older than you allow.
- **Fan-out**: several secondaries per database.
- **Placement tools**: `ALTER DATACENTER` (change regions or RF),
  `SET PRIMARY DATACENTER` (move an existing database in), and global
  reference tables.
- **Dump support**: `ysql_dump` and `ysql_dumpall` round-trip datacenters and
  placements.
- **Feature flag** `--ysql_yb_enable_datacenters`, **off by default**.

---

## 3. Walk-through: see it work

> **YSQL only.** Datacenters are a YSQL (PostgreSQL-compatible API) feature.
> YCQL keyspaces and tables are not affected and keep their current placement.

Every screen below is real output from the 7-node test universe. Only the
order of the stdout and stderr lines was interleaved, the way ysqlsh shows them
on screen.

### Step 1: create two datacenters and a replicated database

Connected to F1 in east:

<img src="images/term-1-create.png" alt="CREATE DATACENTER, CREATE DATABASE ... PRIMARY ... SECONDARY, yb_datacenters, create a table, insert 1000 rows" width="100%">

### Step 2: read the copy in west, and see it refuse writes

<img src="images/term-2-secondary.png" alt="Secondary has all 1000 rows; insert refused; status view shows primary/secondary and lag" width="100%">

The table, its index and its rows reached west without anyone running DDL
there. The copy was about 2 seconds behind.

### Step 3: lose a whole region, then promote the copy

All three east nodes, including east's master, were stopped. From F4 in west:

<img src="images/term-3-failover.png" alt="PROMOTE AND RENAME in 37 seconds; writes succeed in west" width="100%">

The universe kept running on 2 of 3 masters. In **37 seconds**, the copy in
west was promoted and took over the name `bank`, and it accepted writes.

### Step 4: east returns; clean up and re-protect (with data)

<img src="images/term-4-failback.png" alt="DROP SECONDARY, DROP DATABASE, ADD SECONDARY clones 1001 rows into east in 52 s" width="100%">

`ADD SECONDARY` cloned the existing database into east and started
replication in **52 seconds**.

### Step 5: planned switchover home, with no data loss

<img src="images/term-5-switchover.png" alt="SWITCHOVER AND RENAME in 9 seconds; bank is primary in east again with 1001 rows" width="100%">

`bank` is back in east, protected by `bank_dc_west`, with all 1,001 rows,
including the one written in west during the outage.

### What YBA shows

The universe is a normal YBA universe. Here are its seven nodes, the masters
one per region, and the region of each node:

<img src="images/yba-nodes.png" alt="YBA Nodes tab: 7 live nodes, masters F2/F5/F7, regions east/west/central" width="100%">

Each database and its copy appear as separate keyspaces (`bank` and
`bank_dc_west`). The `yb_xcluster_ddl_replication` tables are xCluster's own
automatic-DDL tracking:

<img src="images/yba-tables.png" alt="YBA Tables tab: accounts in bank and bank_dc_west" width="100%">

<img src="images/yba-overview.png" alt="YBA overview: 7 nodes, RF 3, healthy" width="100%">

---

## 4. Why it is safe

**It is built from parts YugabyteDB already has and supports.**

| Need | Existing feature used |
|---|---|
| Keep a database in one region | YSQL tablespaces with `replica_placement` |
| Keep the commit record in that region | tablespace-local transaction status tables (`yb_force_tablespace_locality`) |
| Copy data and DDL to another region | xCluster, automatic mode |
| Promote the copy | the xCluster failover task (restore to safe time) |
| Re-protect a database that has data | xCluster checkpoint, snapshot schedules, database clone |
| Planned switchover | xCluster's own switchover ordering |

The changes to xCluster itself are small: **82 lines in the master**. They
allow a source and target in the same universe only for DB-scoped groups where
no target database is also a source, and they add a source-to-target database
name map.

**Off by default, and opt-in per database.**
- `--ysql_yb_enable_datacenters` defaults to `false`. With it off, every
  datacenter statement is refused, and databases already placed keep
  working. The test suite turns the flag off and on again at runtime.
- Databases without a datacenter are untouched; their placement and behavior
  are the same as today.

**No new storage format.** A datacenter is a tablespace, its settings are
per-database settings (`pg_db_role_setting`), and the new catalog functions
arrive through YugabyteDB's standard YSQL migration mechanism. The protobuf
changes only add fields.

**Guardrails.** The feature refuses operations that would break a pair. Each
of these is tested:
- a primary and secondary sharing a region, or a duplicate datacenter name;
- placing a table outside its database's datacenter (`TABLESPACE` clause);
- dropping a datacenter in use, or a database that is part of a pair;
- changing the managed settings by hand, or the tablespace's placement with
  `ALTER TABLESPACE`;
- datacenter statements inside a transaction block;
- promoting a primary, switching over from a secondary, and other
  wrong-direction operations.

**Topology rules are documented and checked.** Masters must span at least three
regions, so that no datacenter holds a master majority. The test harness
refuses to run unless there is exactly one master per region.

**The trade-off is explicit.** The copy is asynchronous: if a region is lost,
writes from the last moment (the reported `lag_ms`, typically 1–2 s) may not
have reached the copy. Applications that need zero loss can keep today's
synchronous multi-region placement, database by database, in the same
universe. Those that want a hard bound can set `yb_datacenter_max_lag`.

---

## 5. Testing

### Environments

| Run | Topology | Result |
|---|---|---|
| 1 | 3 nodes, one per region, RF-1 datacenters, hand-installed | regression test + 31 checks, **0 failures** |
| 2 | **7 nodes, 3 regions, YBA-managed, universe RF 3, RF-3 datacenters** (the picture at the top) | regression test + **40 checks, 0 failures, two consecutive runs**, about 10 minutes each |

All nodes are arm64 (aarch64) Linux. The build is YugabyteDB 2026.1.4.0
(commit `6ef8acbb`) with this change. It was loaded into YBA as a custom
release.

### What is tested

The end-to-end test (`scripts/41-test-e2e.sh`) first checks the topology
(one master per region, every tserver alive) and resets the databases. It
then runs the following against the live universe. Any failed check fails the
run.

| Step | What it proves | Checks |
|---|---|---|
| `40` SQL regression test | 96 statements: grammar, every error message (40 expected errors), placement of tables/indexes, transactions across local + global tables, sequence cache, managed settings, `ALTER DATACENTER`, `SET PRIMARY DATACENTER`, status views. Output must match the expected file exactly. | exact diff |
| `30` create | two datacenters; replicated database; 1,000 rows read back from the copy; the copy's tables placed in its own datacenter; copy is read-only | output |
| `37` placement | `SET PRIMARY DATACENTER` moves a database and keeps its rows; global table; `ALTER DATACENTER` to two regions and back; sequence cache floor; `ysql_dump` / `ysql_dumpall` round trip restores a placed database | 10 |
| `35` switchover | **a writer inserts every 0.2 s throughout**; `SWITCHOVER AND RENAME` east→west and back; every row the writer was told was committed is in the new primary and the new secondary | 6 |
| `36` monitoring | status views and `\l+`; with west's whole region down, a write waits and is refused under `yb_datacenter_max_lag`; with east down, a read on the copy is refused under `yb_datacenter_max_staleness`; both recover | 4 |
| `38` fan-out | a second secondary in central; both copies receive new rows; switchover refused with two secondaries; named `DROP SECONDARY` | 5 |
| `39` node loss (RF 3) | **writer running**; one east node down: writes continue and the copy keeps up; two of three east nodes down: writes stop (no quorum) while the rest of the universe answers; both back: writes resume; every committed row is on both sides, and primary and copy hold identical rows | 9 |
| `34` guardrails | 14 statements that must be refused; any that succeeds fails the run; planned detach of a secondary | 14 refusals |
| `32` failover | all of east stopped; `PROMOTE AND RENAME`; promoted database is named `bank` and accepts writes | 2 |
| `33` recover | east returns; old primary cleaned up; `ADD SECONDARY` back into east on a database with data (clone); the new copy matches | 1 |
| feature flag | flag turned off at runtime on all 7 nodes: `CREATE DATACENTER` refused, existing databases still readable; flag on again: works | 3 |

### Measured on the 7-node universe

| Operation | Time |
|---|---|
| `CREATE DATABASE ... SECONDARY` (replication running when the statement returns) | about 6 s (measured in run 1) |
| Copy lag in steady state | 1–2 s |
| `PROMOTE AND RENAME` with a whole region down | 35–37 s |
| `ADD SECONDARY` on a database with data (clone + move + replicate) | 51–53 s |
| `SWITCHOVER AND RENAME` with a writer running, no committed row lost | 9–11 s |
| One node of three lost in the primary datacenter | writes continue after leader election |

---

## 6. What changed in the code

The change is **one patch against YugabyteDB 2026.1.4.0 (commit `6ef8acbb`)**:
`patches/ysql-datacenters.patch`, **47 files, +3,835 / −49 lines**.

- **70% of it is new code in three new files** (2,673 lines). Most of that is
  one PostgreSQL command file.
- **44 existing files gain 1,162 lines in total**, about 26 lines per file on
  average. These are hooks, grammar, flags and RPC plumbing.

### By area

| Area | Files | Lines added / removed |
|---|---:|---:|
| New files (`yb_datacenter.c`, `yb_datacenter.h`, migration) | 3 | +2,673 / −0 |
| tserver (new `DatacenterReplication` RPC, DDL-queue rename handling) | 5 | +316 / −3 |
| PostgreSQL commands, executor, GUCs | 11 | +188 / −11 |
| PostgreSQL grammar | 2 | +185 / −6 |
| xCluster client | 3 | +142 / −0 |
| pggate (PG ⇄ tserver bridge) | 7 | +104 / −0 |
| PostgreSQL tools (`ysql_dump`, `ysql_dumpall`, `ysqlsh`) | 3 | +92 / −13 |
| master (xCluster same-universe support) | 7 | +82 / −11 |
| PostgreSQL catalog | 3 | +27 / −2 |
| common, yb-admin, wait-state | 3 | +26 / −3 |
| **Total** | **47** | **+3,835 / −49** |

### File by file

**New files**

| File | + / − | What it is |
|---|---:|---|
| `src/postgres/src/backend/commands/yb_datacenter.c` | +2570 / −0 | The feature: `CREATE/ALTER/DROP DATACENTER`; placing databases; secondary setup, `PROMOTE`, `SWITCHOVER`, `ADD/DROP SECONDARY` (including the clone bootstrap); `AND RENAME`; status functions; lag and staleness checks; guardrails |
| `src/postgres/src/include/commands/yb_datacenter.h` | +63 / −0 | Its declarations |
| `src/yb/yql/pgwrapper/ysql_migrations/V101.9__0__yb_datacenters.sql` | +40 / −0 | YSQL upgrade migration: `yb_datacenters()` / `yb_datacenter_status()` functions and views |

**PostgreSQL layer**

| File | + / − | Change |
|---|---:|---|
| `backend/parser/gram.y` | +179 / −6 | Grammar for `CREATE/ALTER/DROP DATACENTER`, `CREATE DATABASE ... PRIMARY/SECONDARY DATACENTER`, `ALTER DATABASE ... SET PRIMARY / ADD / DROP SECONDARY / PROMOTE / SWITCHOVER [AND RENAME]` |
| `include/parser/kwlist.h` | +6 / −0 | Unreserved keywords DATACENTER, FACTOR, PROMOTE, REGIONS, SECONDARY, SWITCHOVER |
| `backend/utils/misc/guc.c` | +88 / −0 | Settings: database datacenter, replication group, max lag (+ wait), max staleness, sequence cache floor |
| `backend/tcop/utility.c` | +36 / −5 | Dispatches the new statements; blocks them inside transaction blocks |
| `backend/access/common/reloptions.c` | +16 / −1 | The `yb_datacenter` tablespace option (the datacenter label) |
| `backend/commands/tablecmds.c` | +14 / −3 | Refuse `TABLESPACE` outside the database's datacenter; user-relations-only move for `SET PRIMARY DATACENTER` |
| `backend/commands/tablespace.c` | +13 / −0 | A placed database's default tablespace is its datacenter; the datacenter label option is accepted; renaming a datacenter's tablespace is refused |
| `backend/commands/indexcmds.c` | +3 / −1 | Same `TABLESPACE` rule for indexes |
| `backend/commands/sequence.c` | +3 / −1 | Sequence cache floor in placed databases |
| `backend/commands/Makefile` | +1 / −0 | Builds `yb_datacenter.o` |
| `backend/executor/execMain.c` | +5 / −0 | Hook for bounded lag (writes) and bounded staleness (reads) |
| `backend/utils/misc/pg_yb_utils.c` | +8 / −0 | Treats the datacenter `ALTER DATABASE` forms as global catalog changes, so other nodes see renames at once |
| `include/commands/tablespace.h` | +1 / −0 | Declaration |
| `include/catalog/pg_proc.dat` | +16 / −0 | Two catalog functions (OIDs 9355, 9356) |
| `backend/catalog/yb_system_views.sql` | +9 / −0 | `yb_datacenters` and `yb_datacenter_status` views |
| `include/catalog/pg_yb_migration.dat` | +2 / −2 | Migration version bump |
| `bin/pg_dump/pg_dump.c` | +30 / −2 | Dumps `PRIMARY DATACENTER`; leaves managed settings out |
| `bin/pg_dump/pg_dumpall.c` | +49 / −11 | Dumps `CREATE DATACENTER` instead of the raw tablespace |
| `bin/psql/describe.c` | +13 / −0 | Datacenter and role columns in `\l+` |

(Paths in this table are under `src/postgres/src/`.)

**pggate, the PostgreSQL ⇄ tserver bridge**

| File | + / − | Change |
|---|---:|---|
| `yql/pggate/pg_client.cc`, `.h` | +44, +7 | Client call for the new RPC |
| `yql/pggate/pggate.cc`, `.h` | +12, +5 | Pass-through |
| `yql/pggate/ybc_pggate.cc`, `.h` | +19, +10 | C API `YBCDatacenterReplication(...)` |
| `yql/pggate/ybc_gflags.cc` | +7 | The `--ysql_yb_enable_datacenters` flag |

**tserver**

| File | + / − | Change |
|---|---:|---|
| `tserver/pg_client.proto` | +41 / −0 | `DatacenterReplication` RPC: checkpoint, clone, move, setup, failover, drop, safe time, switchover |
| `tserver/pg_client_service.cc`, `.h` | +230, +1 | Implements it on top of the existing `XClusterClient` and clone APIs |
| `tserver/xcluster_ddl_queue_handler.cc`, `.h` | +39 / −2, +5 / −1 | Follows a target database across a rename (looks it up by id) |

**xCluster client and master**

| File | + / − | Change |
|---|---:|---|
| `client/xcluster_client.cc`, `.h` | +116, +21 | Calls with a source-to-target database name map |
| `client/client-internal.cc` | +5 | Registers existing master calls (snapshot schedules, xCluster failover) with the client |
| `master/master_replication.proto` | +5 | New optional field `target_namespace_names` |
| `master/xcluster/xcluster_inbound_replication_group_setup_task.cc` | +45 / −4 | Allows same-universe DB-scoped setup (target ≠ source); uses the mapped target name |
| `master/xcluster/xcluster_outbound_replication_group.cc`, `.h` | +17 / −2, +3 / −1 | Sends the mapped target name |
| `master/xcluster/xcluster_source_manager.cc`, `.h` | +3 / −2, +2 / −1 | Passes the map |
| `master/xcluster/xcluster_manager.cc` | +7 / −1 | Passes the map; also reports automatic-DDL mode (yb-admin used to always show semi-automatic) |

**Other**

| File | + / − | Change |
|---|---:|---|
| `common/tablespace_parser.cc` | +3 | Ignores the datacenter label when parsing placement |
| `tools/yb-admin_cli.cc` | +22 / −3 | Optional `src_db:tgt_db` name map for `setup_xcluster_replication` |
| `ash/wait_state.h` | +1 | Wait-state entry for the new RPC |

(Paths in these tables are under `src/yb/` unless shown otherwise.)

---

## 7. Limits and next steps

This is a working prototype, not a product release. Known limits:

- **Asynchronous by design.** Writes from the last moment before a region
  loss can be lost (bounded by `lag_ms`, or by `yb_datacenter_max_lag` if set).
  In one test, rows written to a **brand-new** table within its first few
  seconds had not yet reached the copy at failover.
- **Sequences** use a large cache in placed databases, so refills cross
  regions rarely, but not never. A per-datacenter sequences table is the
  complete fix.
- **Switchover with several secondaries** is refused. After a promote, the
  other secondaries are re-added by hand.
- **Test coverage** is a SQL regression file plus a shell end-to-end suite on a
  real universe. C++ unit tests and wiring into YugabyteDB's `yb_pg_regress`
  schedules are next.
- **YBA** manages the universe, but it has no datacenter screens yet. Datacenters
  are managed with SQL.

---

## 8. Building and running it yourself

**Build** (Linux host with Docker; the build script uses YugabyteDB's aarch64 build container):

```bash
git clone https://github.com/yugabyte/yugabyte-db.git
cd yugabyte-db && git checkout 6ef8acbb
git apply ../patches/ysql-datacenters.patch
git add -N src/postgres/src/backend/commands/yb_datacenter.c \
           src/postgres/src/include/commands/yb_datacenter.h \
           src/yb/yql/pgwrapper/ysql_migrations/V101.9__0__yb_datacenters.sql
cd .. && scripts/10-build-tarball.sh       # YugabyteDB's own yb_release, in its build container
```

**Load it into YBA as a custom release.** YBA accepts a database release only
if it is not newer than YBA itself. To keep YBA's checks in place, give the
tarball a version label YBA accepts:

1. Unpack it. In `version_metadata.json`, set `version_number` to a version
   at or below YBA's (for example `2026.1.3.2`), `build_number` to an
   unmistakable custom number (for example `9001`), and `minimum_yba_version`
   to YBA's release series.
2. Rename the top directory to match, then re-tar it.
3. Upload it as a new release in YBA, then create a universe with it.

**Universe settings:**
- at least three regions, with one master in each;
- tserver flag `ysql_yb_enable_datacenters=true`;
- master flag `enable_db_clone=true`, needed for `ADD SECONDARY` on databases
  that have data.

**Demo and tests:** set the nodes and regions in `scripts/cluster.conf`, then:

```bash
scripts/26-check-topology.sh   # one master per region, all tservers alive
scripts/30-demo-create.sh      # ... and the other numbered demos, or all of them:
scripts/41-test-e2e.sh         # full end-to-end suite; exit status = number of failures
```

---

*YugabyteDB is licensed under Apache 2.0. This project is an independent
prototype built on it.*
