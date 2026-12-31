
--  SQL used in this demonstration
--  ================================================================
--
--  Datacenters for YugabyteDB YSQL (custom build, universe my-universe-ec, F1-F7).
--  These are the statements 60_index.py runs, step by step, with the names
--  from properties.ini filled in:
--
--     database      ecdemo         (DEMO_DATABASE)
--     its copies    ecdemo_dc_west / ecdemo_dc_east   (<database>_<datacenter>)
--     datacenters   dc_east (home, F1-F3)  and  dc_west (backup, F4-F6);  F7 = central
--
--  Runnable by hand in psql.  The \c lines show which node and database each
--  statement is sent from, e.g.  \c ecdemo yugabyte F1-Yuga-C3N1 5433
--  (Admin statements run from database yugabyte on a west node, F4.)
--
--  Steps 5 and 7 also stop/start YugabyteDB services over ssh; those shell
--  commands are shown as comments.  They are not SQL.


--  Used by most steps: where is each database, and what is its role ?
--
--     SELECT database, datacenter, role, partner, partner_datacenter, lag_ms, state
--       FROM yb_datacenter_status
--      WHERE database IN ('ecdemo', 'ecdemo_dc_west', 'ecdemo_dc_east')
--      ORDER BY role, database;




--  Step 0, Reset for the next iteration
--  ================================================================

--  (If an earlier run left dc_east down, the app first starts F1-F3; see step 7.)

\c yugabyte yugabyte F4-Yuga-C7N4 5433

--  Remove the demo database's replication groups, if any.  The app runs the
--  DROP SECONDARY for each primary this query returns.
SELECT database, partner_datacenter FROM yb_datacenter_status
 WHERE database IN ('ecdemo', 'ecdemo_dc_west', 'ecdemo_dc_east')
   AND role = 'primary'
   AND (partner IS NOT NULL OR state LIKE '%DROP SECONDARY%');

ALTER DATABASE "ecdemo" DROP SECONDARY DATACENTER dc_west;
--  (or, with no partner datacenter known:  ALTER DATABASE "ecdemo" DROP SECONDARY DATACENTER;)

--  Drop the demo databases.
DROP DATABASE IF EXISTS "ecdemo"         WITH (FORCE);
DROP DATABASE IF EXISTS "ecdemo_dc_west" WITH (FORCE);
DROP DATABASE IF EXISTS "ecdemo_dc_east" WITH (FORCE);

--  The two datacenters (shared with other databases; created only if missing).
SELECT name, regions, replication_factor, databases FROM yb_datacenters ORDER BY name;

CREATE DATACENTER dc_east REGIONS ('east') REPLICATION FACTOR 3;
CREATE DATACENTER dc_west REGIONS ('west') REPLICATION FACTOR 3;

--  Create the database: primary in dc_east, read-only copy in dc_west.
\c yugabyte yugabyte F1-Yuga-C3N1 5433

CREATE DATABASE ecdemo PRIMARY DATACENTER dc_east SECONDARY DATACENTER dc_west;

--  Create t1 and add rows, connected to ecdemo on a node in east.
\c ecdemo yugabyte F1-Yuga-C3N1 5433

CREATE TABLE t1 (col1 text PRIMARY KEY, col2 text, col3 text, col4 text);

INSERT INTO t1 (col1, col2, col3, col4) VALUES
  ('row-01', 'alpha',   'written in dc_east', 'step 0'),
  ('row-02', 'bravo',   'written in dc_east', 'step 0'),
  ('row-03', 'charlie', 'written in dc_east', 'step 0');

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  xCluster creates t1 in the copy ecdemo_dc_west and sends the rows;
--  wait until the count is 3.
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT count(*) FROM t1;
SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;




--  Step 1, Check availability of both tables
--  ================================================================

--  Read the primary ecdemo, from a node in east.
\c ecdemo yugabyte F1-Yuga-C3N1 5433

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  Read the copy ecdemo_dc_west, from a node in west (a local read).
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  Write to the primary: commits inside one region.
\c ecdemo yugabyte F1-Yuga-C3N1 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-04', 'delta', 'written in dc_east', 'step 1');

--  Write to the copy: refused, it is read-only  (EXPECTED TO FAIL).
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-99', 'should fail', 'written in dc_west', 'step 1');

--  row-04 reaches the copy; wait until this returns 1.
SELECT count(*) FROM t1 WHERE col1 = 'row-04';




--  Step 2, Switch to the backup copy (planned switchover)
--  ================================================================

--  Run from database yugabyte (AND RENAME renames ecdemo, so we are not connected to it).
--  Afterwards ecdemo is read-write in dc_west, and ecdemo_dc_east is the copy.
\c yugabyte yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo SWITCHOVER AND RENAME;

SELECT datacenter FROM yb_datacenter_status WHERE database = 'ecdemo';     --  expect dc_west




--  Step 3, Write to the new primary in dc_west; watch it reach dc_east
--  ================================================================

\c ecdemo yugabyte F4-Yuga-C7N4 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-05', 'echo', 'written in dc_west', 'step 3');

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  The row reaches the copy ecdemo_dc_east shortly after; wait until this returns 1.
\c ecdemo_dc_east yugabyte F1-Yuga-C3N1 5433

SELECT count(*) FROM t1 WHERE col1 = 'row-05';
SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  ecdemo_dc_east is the copy now, so it refuses writes  (EXPECTED TO FAIL).
INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-98', 'should fail', 'written in dc_east', 'step 3');




--  Step 4, Switch back home to dc_east
--  ================================================================

\c yugabyte yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo SWITCHOVER AND RENAME;

SELECT datacenter FROM yb_datacenter_status WHERE database = 'ecdemo';     --  expect dc_east

\c ecdemo yugabyte F1-Yuga-C3N1 5433

SELECT count(*) AS rows_in_primary FROM t1;

--  The copy has the same row count (wait until it matches).
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT count(*) FROM t1;




--  Step 5, Lose datacenter dc_east (stop all of its nodes)
--  ================================================================

--  One last write to the primary before the outage.
\c ecdemo yugabyte F1-Yuga-C3N1 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-06', 'foxtrot', 'written in dc_east', 'step 5');

--  Wait until row-06 is in the copy (returns 1).
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT count(*) FROM t1 WHERE col1 = 'row-06';

--  Region east goes down (shell, not SQL), on each of F1-F3 as root:
--
--     sudo -u yugabyte XDG_RUNTIME_DIR=/run/user/$(id -u yugabyte) systemctl --user stop yb-tserver
--     sudo -u yugabyte XDG_RUNTIME_DIR=/run/user/$(id -u yugabyte) systemctl --user stop yb-master     (on the east master node only)
--
--  The universe continues with the masters in west and central (2 of 3).

--  The primary ecdemo cannot be reached  (EXPECTED TO FAIL: no connection).
\c ecdemo yugabyte F1-Yuga-C3N1 5433

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  The rest of the universe still works (F7, central).
\c yugabyte yugabyte F7-Yuga-C7N7 5433

SELECT datname FROM pg_database WHERE datname NOT LIKE 'template%' ORDER BY 1;

--  The copy ecdemo_dc_west still serves reads in west.
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  The copy's lag now grows: nothing new arrives from dc_east (status query at the top).




--  Step 6, Promote the backup copy in dc_west
--  ================================================================

--  The copy is restored to its last consistent xCluster point, becomes writable,
--  and takes over the name ecdemo.  The lost primary is renamed ecdemo_dc_east.
\c yugabyte yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo_dc_west PROMOTE AND RENAME;

--  Write to ecdemo, now in dc_west (the app retries for up to 20 s while the
--  promotion finishes and the write is still "forbidden").
\c ecdemo yugabyte F4-Yuga-C7N4 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-07', 'golf', 'written in dc_west', 'step 6');

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;




--  Step 7, dc_east returns: re-protect with a fast clone
--  ================================================================

--  Region east is back (shell, not SQL), on each of F1-F3 as root:
--
--     sudo -u yugabyte XDG_RUNTIME_DIR=/run/user/$(id -u yugabyte) systemctl --user start yb-master      (on the east master node only)
--     sudo -u yugabyte XDG_RUNTIME_DIR=/run/user/$(id -u yugabyte) systemctl --user start yb-tserver
--
--  The app then waits for YSQL on F1-F3 and for all tablet servers to be alive.

--  The old primary ecdemo_dc_east still holds its half of the replication
--  group: remove it, then drop the old primary.
\c yugabyte yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo_dc_east DROP SECONDARY DATACENTER;
DROP DATABASE ecdemo_dc_east;

--  Re-protect ecdemo (which has data): clone it into dc_east and start
--  replication.  Run connected to ecdemo.
\c ecdemo yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo ADD SECONDARY DATACENTER dc_east;

SELECT count(*) AS rows_in_primary FROM t1;

--  The new copy in dc_east has all the rows (wait until the count matches).
\c ecdemo_dc_east yugabyte F1-Yuga-C3N1 5433

SELECT count(*) FROM t1;
SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;




--  Step 8, Switch back home: everything is where it started
--  ================================================================

\c yugabyte yugabyte F4-Yuga-C7N4 5433

ALTER DATABASE ecdemo SWITCHOVER AND RENAME;

SELECT datacenter FROM yb_datacenter_status WHERE database = 'ecdemo';     --  expect dc_east

\c ecdemo yugabyte F1-Yuga-C3N1 5433

SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;
SELECT count(*) FROM t1;

--  The copy ecdemo_dc_west has every row (wait until the count matches).
\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

SELECT count(*) FROM t1;
SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;

--  Writes go to the primary again; the copy refuses them.
\c ecdemo yugabyte F1-Yuga-C3N1 5433

INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-08', 'hotel', 'written in dc_east', 'step 8');

\c ecdemo_dc_west yugabyte F4-Yuga-C7N4 5433

--  (EXPECTED TO FAIL)
INSERT INTO t1 (col1, col2, col3, col4) VALUES ('row-97', 'should fail', 'written in dc_west', 'step 8');

--  Back where we started: ecdemo read-write in dc_east, ecdemo_dc_west read-only
--  in dc_west, no rows lost.  Run step 0 to start the next iteration.


