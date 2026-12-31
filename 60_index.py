#!/usr/bin/env python


####################################################################
####################################################################


#  yugabyteDB -- Datacenters (unidirectional xCluster asynchronous replication inside one universe)
#
#  Demo application for the custom YugabyteDB build on my-universe-ec
#  (nodes F1-F7).  Guide: https://github.com/farrell0/yugabytedb-ec
#
#  A database has a PRIMARY datacenter (read-write, commits stay in one
#  region) and a SECONDARY datacenter (a read-only copy kept current by
#  xCluster, inside the same universe).  The demo walks through:
#
#     0   reset for the next iteration
#     1   check availability of both tables
#     2   switch to the backup copy (planned switchover)
#     3   write to the new primary, watch it reach the copy
#     4   switch back home
#     5   lose the home datacenter (stop all of its nodes)
#     6   promote the backup copy
#     7   the home datacenter returns: re-protect with a fast clone
#     8   switch back home: everything is where it started
#
#  Every SQL statement (and every shell command) a step runs is shown,
#  with its output.


#  Import libraries that are commonly part of the
#  Python run time.

import json
import os
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
from decimal import Decimal
from glob import glob
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory

#  Our custom libraries
#
import libraries.l_getConfig as l_getConfig

try:
    import psycopg2
except Exception:
    print()
    print("ERROR: Required library (psycopg2) not found.")
    print()
    sys.exit(4)


####################################################################
####################################################################


THIS_PROGRAM = "60_index - yugabyteDB Datacenters"


def f_listSlides(i_slidesDir: str) -> list:
    l_exts = ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif")
    l_files = []

    for l_ext in l_exts:
        l_files.extend(glob(os.path.join(i_slidesDir, l_ext)))
    l_files = sorted(set(l_files))

    return [os.path.basename(l_file) for l_file in l_files]


def f_loadConfig(i_baseDir: str) -> dict:
    l_cfg = l_getConfig.f_configFile(i_baseDir, "properties.ini")

    def l_get(i_section, i_key, i_default):
        return l_cfg.get(i_section, i_key, fallback=i_default).strip()

    def l_hosts(i_key):
        return [h.strip() for h in l_get("demo", i_key, "").split(",") if h.strip()]

    r_cfg = {
        "PORT": l_get("database", "DATABASE_PORT", "5433"),
        "USER": l_get("database", "DATABASE_USER", "yugabyte"),
        "PASSWORD": l_get("database", "DATABASE_PASSWORD", ""),
        "DB": l_get("demo", "DEMO_DATABASE", "ecdemo"),
        "R1": l_get("demo", "REGION_PRIMARY", "east"),
        "R2": l_get("demo", "REGION_SECONDARY", "west"),
        "RF": l_get("demo", "DC_REPLICATION_FACTOR", "3"),
        "SSH_USER": l_get("demo", "SSH_USER", "root"),
        "YB_OS_USER": l_get("demo", "YB_OS_USER", "yugabyte"),
        "YB_HOME": l_get("demo", "YB_HOME", "/opt/yugabyte"),
    }
    r_cfg["HOSTS"] = {
        r_cfg["R1"]: l_hosts("HOSTS_" + r_cfg["R1"].upper()),
        r_cfg["R2"]: l_hosts("HOSTS_" + r_cfg["R2"].upper()),
        "central": l_hosts("HOSTS_CENTRAL"),
    }
    r_cfg["DC1"] = "dc_" + r_cfg["R1"]
    r_cfg["DC2"] = "dc_" + r_cfg["R2"]
    #  The demo database and the two names its copy can have.
    r_cfg["FAMILY"] = [
        r_cfg["DB"],
        r_cfg["DB"] + "_" + r_cfg["DC2"],
        r_cfg["DB"] + "_" + r_cfg["DC1"],
    ]
    return r_cfg


####################################################################
####################################################################


#  Database helpers
#


def f_connect(i_cfg, i_host, i_db, i_timeoutMs=None, i_connectSecs=4):
    l_opts = ""
    if i_timeoutMs:
        l_opts = f"-c statement_timeout={int(i_timeoutMs)}"
    l_conn = psycopg2.connect(
        host=i_host,
        port=int(i_cfg["PORT"]),
        dbname=i_db,
        user=i_cfg["USER"],
        password=i_cfg["PASSWORD"],
        connect_timeout=i_connectSecs,
        application_name=THIS_PROGRAM,
        options=l_opts,
    )
    l_conn.autocommit = True
    return l_conn


def f_close(i_conn):
    if i_conn is None:
        return
    try:
        i_conn.close()
    except Exception:
        pass


def f_fmtTable(i_cols, i_rows) -> str:
    #  psql-style aligned output.
    #
    def l_str(v):
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return "{" + ",".join(l_str(x) for x in v) + "}"
        return str(v)

    l_txt = [[l_str(v) for v in r] for r in i_rows]
    l_num = [
        all(isinstance(r[i], (int, float, Decimal)) for r in i_rows if r[i] is not None)
        and any(r[i] is not None for r in i_rows)
        for i in range(len(i_cols))
    ]
    l_w = [max([len(c)] + [len(r[i]) for r in l_txt]) for i, c in enumerate(i_cols)]

    l_lines = [" " + " | ".join(c.center(l_w[i]) for i, c in enumerate(i_cols))]
    l_lines.append("-" + "-+-".join("-" * w for w in l_w) + "-")
    for r in l_txt:
        l_lines.append(
            " "
            + " | ".join(
                (r[i].rjust(l_w[i]) if l_num[i] else r[i].ljust(l_w[i]))
                for i in range(len(i_cols))
            ).rstrip()
        )
    l_n = len(i_rows)
    l_lines.append(f"({l_n} row{'' if l_n == 1 else 's'})")
    return "\n".join(l_lines)


def f_regionOfHost(i_cfg, i_host):
    for l_region, l_hosts in i_cfg["HOSTS"].items():
        if i_host in l_hosts:
            return l_region
    return ""


def f_explainError(i_cfg, i_err: str, i_db: str, i_host: str, i_topo=None) -> str:
    #  Turn a server error into a short, plain explanation.
    #
    l_e = i_err or ""
    if "Data modification is forbidden" in l_e or "DDL operations are forbidden" in l_e:
        l_info = (i_topo or {}).get("dbs", {}).get(i_db, {})
        l_dc = l_info.get("datacenter") or ("dc_" + f_regionOfHost(i_cfg, i_host))
        l_partner = l_info.get("partner")
        l_pdc = l_info.get("partner_datacenter")
        l_msg = (
            f'REJECTED: "{i_db}" in {l_dc} is the read-only copy (the secondary). '
            f"xCluster keeps it current; it does not accept writes."
        )
        if l_partner:
            l_msg += f' Send writes to the primary, "{l_partner}" in {l_pdc}.'
        return l_msg
    if (
        "Connection refused" in l_e
        or "timeout expired" in l_e
        or "could not connect" in l_e
        or "server closed the connection" in l_e
        or "No route to host" in l_e
    ):
        return (
            f"UNAVAILABLE: cannot reach the database on {i_host} "
            f"({'dc_' + f_regionOfHost(i_cfg, i_host)}); its nodes are down."
        )
    if "does not exist" in l_e and "database" in l_e:
        return f'NOT FOUND: there is no database "{i_db}" (yet). Run step 0.'
    if "does not exist" in l_e and "relation" in l_e:
        return "NOT FOUND: table t1 does not exist here (yet). Run step 0."
    return ""


class Recorder:
    """Collects everything a step or a pane action runs, for display."""

    def __init__(self, i_cfg, i_topo=None):
        self.cfg = i_cfg
        self.topo = i_topo
        self.items = []

    def note(self, i_text):
        self.items.append({"kind": "note", "text": i_text})

    def ok(self, i_text):
        self.items.append({"kind": "result", "ok": True, "text": i_text})

    def bad(self, i_text):
        self.items.append({"kind": "result", "ok": False, "text": i_text})

    def sql(self, i_host, i_db, i_sql, i_expectError=False, i_timeoutMs=None,
            i_connectSecs=4, i_show=True):
        """Run one statement; record it and its output. Returns a result dict."""
        l_r = {
            "kind": "sql",
            "host": i_host,
            "region": f_regionOfHost(self.cfg, i_host),
            "db": i_db,
            "sql": i_sql,
            "ok": False,
            "cols": None,
            "rows": None,
            "status": "",
            "notices": [],
            "error": None,
            "explain": "",
            "expected": i_expectError,
            "ms": 0,
        }
        l_t0 = time.time()
        l_conn = None
        try:
            l_conn = f_connect(self.cfg, i_host, i_db, i_timeoutMs, i_connectSecs)
            l_cur = l_conn.cursor()
            l_cur.execute(i_sql)
            l_r["status"] = l_cur.statusmessage or ""
            if l_cur.description:
                l_r["cols"] = [d[0] for d in l_cur.description]
                l_r["rows"] = l_cur.fetchall()
            l_cur.close()
            l_r["ok"] = True
        except psycopg2.Error as e:
            l_r["error"] = " ".join(((e.pgerror or str(e)) or "").split()) or str(e)
            if l_r["error"].startswith("ERROR:"):
                l_r["error"] = l_r["error"][6:].strip()
        except Exception as e:
            l_r["error"] = str(e)
        finally:
            if l_conn is not None:
                l_r["notices"] = [" ".join(n.split()) for n in l_conn.notices]
            f_close(l_conn)
        l_r["ms"] = int((time.time() - l_t0) * 1000)

        if l_r["error"]:
            l_r["explain"] = f_explainError(self.cfg, l_r["error"], i_db, i_host, self.topo)

        l_out = []
        l_out.extend(l_r["notices"])
        if l_r["ok"]:
            if l_r["cols"] is not None:
                l_out.append(f_fmtTable(l_r["cols"], l_r["rows"]))
            else:
                l_out.append(l_r["status"])
        else:
            l_out.append("ERROR:  " + l_r["error"])
        l_r["output"] = "\n".join(l_out)

        if i_show:
            l_shown = dict(l_r)
            l_shown["rows"] = None
            self.items.append(l_shown)
        return l_r

    def value(self, i_host, i_db, i_sql, **kw):
        """Run a one-value query; returns the value or None."""
        l_r = self.sql(i_host, i_db, i_sql, **kw)
        if l_r["ok"] and l_r["rows"]:
            return l_r["rows"][0][0]
        return None

    def shell(self, i_host, i_cmd, i_timeout=90):
        l_t0 = time.time()
        l_full = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            f"{self.cfg['SSH_USER']}@{i_host}", i_cmd,
        ]
        try:
            l_p = subprocess.run(l_full, capture_output=True, text=True, timeout=i_timeout)
            l_out = ((l_p.stdout or "") + (l_p.stderr or "")).strip()
            l_ok = l_p.returncode == 0
        except subprocess.TimeoutExpired:
            l_out, l_ok = f"timed out after {i_timeout} s", False
        self.items.append({
            "kind": "shell",
            "host": i_host,
            "region": f_regionOfHost(self.cfg, i_host),
            "cmd": i_cmd,
            "output": l_out or "(no output)",
            "ok": l_ok,
            "ms": int((time.time() - l_t0) * 1000),
        })
        return l_ok, l_out

    def wait(self, i_host, i_db, i_sql, i_want, i_what, i_timeoutSecs=60, i_every=0.5):
        """Poll a one-value query until it returns i_want; record one summary line."""
        l_t0 = time.time()
        l_got = None
        while True:
            l_r = self.sql(i_host, i_db, i_sql, i_show=False, i_timeoutMs=5000, i_connectSecs=3)
            if l_r["ok"] and l_r["rows"]:
                l_got = l_r["rows"][0][0]
                if str(l_got) == str(i_want):
                    break
            if time.time() - l_t0 > i_timeoutSecs:
                break
            time.sleep(i_every)
        l_secs = time.time() - l_t0
        l_ok = str(l_got) == str(i_want)
        self.items.append({
            "kind": "wait",
            "host": i_host,
            "region": f_regionOfHost(self.cfg, i_host),
            "db": i_db,
            "sql": i_sql,
            "ok": l_ok,
            "text": (
                f"{i_what}: after {l_secs:.1f} s (polled every {i_every} s)"
                if l_ok
                else f"{i_what}: NOT reached within {i_timeoutSecs} s (last value: {l_got})"
            ),
        })
        return l_ok, l_secs


####################################################################
####################################################################


#  Topology: which database lives in which datacenter right now
#


def f_firstLiveHost(i_cfg, i_regions):
    for l_region in i_regions:
        for l_host in i_cfg["HOSTS"].get(l_region, []):
            try:
                f_close(f_connect(i_cfg, l_host, "yugabyte", i_connectSecs=3))
                return l_host
            except Exception:
                continue
    return None


def f_adminHost(i_cfg):
    #  Statements that are not tied to one database run from here.
    return f_firstLiveHost(i_cfg, [i_cfg["R2"], "central", i_cfg["R1"]])


def f_familyList(i_cfg) -> str:
    return ", ".join(f"'{d}'" for d in i_cfg["FAMILY"])


def f_statusSQL(i_cfg) -> str:
    return (
        "SELECT database, datacenter, role, partner, partner_datacenter, lag_ms, state\n"
        "  FROM yb_datacenter_status\n"
        f" WHERE database IN ({f_familyList(i_cfg)})\n"
        " ORDER BY role, database;"
    )


def f_topology(i_cfg) -> dict:
    r_topo = {"dbs": {}, "existing": [], "admin": None, "error": None}
    l_host = f_adminHost(i_cfg)
    r_topo["admin"] = l_host
    if l_host is None:
        r_topo["error"] = "No node answers."
        return r_topo
    l_conn = None
    try:
        l_conn = f_connect(i_cfg, l_host, "yugabyte", 8000)
        l_cur = l_conn.cursor()
        l_cur.execute(
            "SELECT datname FROM pg_database WHERE datname = ANY(%s)", (i_cfg["FAMILY"],)
        )
        r_topo["existing"] = [r[0] for r in l_cur.fetchall()]
        l_cur.execute(
            "SELECT database, datacenter, role, partner, partner_datacenter, lag_ms, state "
            "FROM yb_datacenter_status WHERE database = ANY(%s)",
            (i_cfg["FAMILY"],),
        )
        for r in l_cur.fetchall():
            r_topo["dbs"][r[0]] = {
                "datacenter": r[1], "role": r[2], "partner": r[3],
                "partner_datacenter": r[4], "lag_ms": r[5], "state": r[6],
            }
        l_cur.close()
    except Exception as e:
        r_topo["error"] = " ".join(str(e).split())
    finally:
        f_close(l_conn)
    return r_topo


def f_paneTarget(i_cfg, i_dc, i_topo=None) -> dict:
    """Which database is in datacenter i_dc, and which node of that region answers."""
    l_topo = i_topo or f_topology(i_cfg)
    l_region = i_dc[3:]
    r_t = {"dc": i_dc, "region": l_region, "hosts": i_cfg["HOSTS"].get(l_region, []),
           "db": None, "role": None, "partner": None, "lag_ms": None, "state": None,
           "host": None, "reachable": False}

    for l_db, l_info in l_topo["dbs"].items():
        if l_info["datacenter"] == i_dc and l_db in l_topo["existing"]:
            #  After a promotion the lost primary can briefly still claim the
            #  primary role; the database named DEMO_DATABASE wins.
            if r_t["db"] is None or l_db == i_cfg["DB"]:
                r_t["db"] = l_db
                r_t["role"] = l_info["role"]
                r_t["partner"] = l_info["partner"]
                r_t["lag_ms"] = l_info["lag_ms"]
                r_t["state"] = l_info["state"]

    r_t["host"] = f_firstLiveHost(i_cfg, [l_region])
    r_t["reachable"] = r_t["host"] is not None
    if r_t["host"] is None and r_t["hosts"]:
        r_t["host"] = r_t["hosts"][0]
    return r_t


####################################################################
####################################################################


#  Region (datacenter) stop / start -- YBA's systemd --user units
#


def f_svcCmd(i_cfg, i_action, i_svc):
    l_u = i_cfg["YB_OS_USER"]
    return (
        f"sudo -u {l_u} XDG_RUNTIME_DIR=/run/user/$(id -u {l_u}) "
        f"systemctl --user {i_action} yb-{i_svc}"
    )


def f_masterIPs(i_cfg) -> list:
    #  The masters are whatever YBA chose; read them from a tserver's flag file.
    for l_host in i_cfg["HOSTS"]["central"] + i_cfg["HOSTS"][i_cfg["R2"]]:
        try:
            l_p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                 f"{i_cfg['SSH_USER']}@{l_host}",
                 f"grep -h -- '--tserver_master_addrs' {i_cfg['YB_HOME']}/tserver/conf/server.conf"],
                capture_output=True, text=True, timeout=30,
            )
            l_line = (l_p.stdout or "").strip()
            if l_line:
                return [a.split(":")[0] for a in l_line.split("=", 1)[1].split(",")]
        except Exception:
            continue
    return []


def f_isMaster(i_host, i_masterIPs) -> bool:
    try:
        return socket.gethostbyname(i_host) in i_masterIPs
    except Exception:
        return False


def f_aliveTservers(i_masterIPs):
    """(alive, total) as reported by a master, or (None, None)."""
    for l_ip in i_masterIPs:
        try:
            with urllib.request.urlopen(
                f"http://{l_ip}:7000/api/v1/tablet-servers", timeout=5
            ) as l_resp:
                l_data = json.loads(l_resp.read().decode())
            l_all = [v for c in l_data.values() for v in c.values()]
            if l_all:
                return sum(1 for v in l_all if v.get("status") == "ALIVE"), len(l_all)
        except Exception:
            continue
    return None, None


def f_waitAlive(i_rec, i_masterIPs, i_want, i_timeoutSecs=180):
    l_t0 = time.time()
    l_alive = None
    while time.time() - l_t0 < i_timeoutSecs:
        l_alive, l_total = f_aliveTservers(i_masterIPs)
        if l_alive is not None and l_alive >= i_want:
            break
        time.sleep(2)
    l_ok = l_alive is not None and l_alive >= i_want
    i_rec.items.append({
        "kind": "wait", "ok": l_ok, "host": "", "region": "", "db": "",
        "sql": "GET http://<master>:7000/api/v1/tablet-servers   (count ALIVE)",
        "text": (f"{l_alive} tablet servers ALIVE after {time.time() - l_t0:.1f} s"
                 if l_ok else f"only {l_alive} of {i_want} tablet servers ALIVE after "
                              f"{i_timeoutSecs} s"),
    })
    return l_ok


def f_waitYsql(i_rec, i_region, i_timeoutSecs=180):
    """Wait until every node of the region accepts YSQL connections."""
    l_hosts = i_rec.cfg["HOSTS"][i_region]
    l_t0 = time.time()
    l_left = list(l_hosts)
    while l_left and time.time() - l_t0 < i_timeoutSecs:
        for l_host in list(l_left):
            try:
                f_close(f_connect(i_rec.cfg, l_host, "yugabyte", i_connectSecs=3))
                l_left.remove(l_host)
            except Exception:
                pass
        if l_left:
            time.sleep(2)
    l_ok = not l_left
    i_rec.items.append({
        "kind": "wait", "ok": l_ok, "host": "", "region": i_region, "db": "yugabyte",
        "sql": f"connect to yugabyte on {', '.join(l_hosts)}   (retry every 2 s)",
        "text": (f"all {len(l_hosts)} {i_region} nodes accept connections after "
                 f"{time.time() - l_t0:.1f} s" if l_ok
                 else f"still not answering after {i_timeoutSecs} s: {', '.join(l_left)}"),
    })
    return l_ok


def f_regionDown(i_rec, i_region, i_masterIPs):
    for l_host in i_rec.cfg["HOSTS"][i_region]:
        i_rec.shell(l_host, f_svcCmd(i_rec.cfg, "stop", "tserver"))
        if f_isMaster(l_host, i_masterIPs):
            i_rec.shell(l_host, f_svcCmd(i_rec.cfg, "stop", "master"))


def f_regionUp(i_rec, i_region, i_masterIPs, i_onlyIfDown=False):
    """Starts the region's master (if it has one) and tservers. Returns True if anything started."""
    l_started = False
    for l_host in i_rec.cfg["HOSTS"][i_region]:
        l_svcs = (["master"] if f_isMaster(l_host, i_masterIPs) else []) + ["tserver"]
        for l_svc in l_svcs:
            if i_onlyIfDown:
                l_p = subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                     f"{i_rec.cfg['SSH_USER']}@{l_host}",
                     f_svcCmd(i_rec.cfg, "is-active", l_svc)],
                    capture_output=True, text=True, timeout=30,
                )
                if (l_p.stdout or "").strip() == "active":
                    continue
            i_rec.shell(l_host, f_svcCmd(i_rec.cfg, "start", l_svc))
            l_started = True
    return l_started


####################################################################
####################################################################


#  The demo steps
#

STEPS = [
    {
        "title": "Reset for the next iteration",
        "desc": "Brings the home datacenter back up if an earlier run left it down, removes "
                "the demo database and its copy, then creates them again: database {DB} with "
                "PRIMARY DATACENTER {DC1} and SECONDARY DATACENTER {DC2}. Table t1 is created "
                "on the primary only; xCluster creates it in the copy, with its rows.",
    },
    {
        "title": "Check availability of both tables",
        "desc": "Reads t1 in the primary ({DB} in {DC1}) and in the copy ({DB}_{DC2} in {DC2}), "
                "each from a node in its own region. A write to the primary commits inside "
                "{R1}; a write to the copy is refused because the copy is read-only.",
    },
    {
        "title": "Switch to the backup copy (planned switchover)",
        "desc": "ALTER DATABASE ... SWITCHOVER AND RENAME: the primary becomes read-only, the copy "
                "applies the last writes, then the roles flip and the name {DB} moves with the "
                "writable side. No data is lost. The old primary is now the copy {DB}_{DC1}.",
    },
    {
        "title": "Write to the new primary in {DC2}; watch it reach {DC1}",
        "desc": "{DB} is now writable in {DC2}. A new row commits in {R2} and appears in the "
                "copy in {DC1} a moment later (asynchronous replication). The copy in {DC1} now "
                "refuses writes.",
    },
    {
        "title": "Switch back home to {DC1}",
        "desc": "The same statement again: {DB} returns to {DC1}, and {DB}_{DC2} is the copy again.",
    },
    {
        "title": "Lose datacenter {DC1} (stop all of its nodes)",
        "desc": "Simulates losing the whole {R1} region: every tablet server in it, and its "
                "master, is stopped. The universe keeps running on the other two masters. The "
                "primary is unavailable; the copy in {DC2} still serves reads.",
    },
    {
        "title": "Promote the backup copy in {DC2}",
        "desc": "ALTER DATABASE {DB}_{DC2} PROMOTE AND RENAME: the copy is restored to its last "
                "consistent xCluster point, becomes writable, and takes over the name {DB}. "
                "The lost primary is renamed {DB}_{DC1}. Applications reconnect to {DB}.",
    },
    {
        "title": "{DC1} returns: re-protect with a fast clone",
        "desc": "The {R1} nodes are started again. The old primary is cleaned up and dropped, "
                "then ADD SECONDARY DATACENTER {DC1} clones the live database (with all its "
                "rows) into {DC1} and starts replication.",
    },
    {
        "title": "Switch back home: everything is where it started",
        "desc": "A planned switchover moves {DB} back to {DC1}, with {DB}_{DC2} as its copy, "
                "and every row written during the demo in both.",
    },
]


def f_stepText(i_cfg, i_text):
    return i_text.format(DB=i_cfg["DB"], DC1=i_cfg["DC1"], DC2=i_cfg["DC2"],
                         R1=i_cfg["R1"], R2=i_cfg["R2"])


def f_rowSQL(i_vals) -> str:
    l_q = ["'" + str(v).replace("'", "''") + "'" for v in i_vals]
    return f"INSERT INTO t1 (col1, col2, col3, col4) VALUES ({', '.join(l_q)});"


Q_T1 = "SELECT col1, col2, col3, col4 FROM t1 ORDER BY col1;"


class StepError(Exception):
    pass


def f_need(i_res, i_what):
    if not i_res["ok"]:
        raise StepError(i_what)
    return i_res


def f_hosts(i_cfg):
    l_e = f_firstLiveHost(i_cfg, [i_cfg["R1"]])
    l_w = f_firstLiveHost(i_cfg, [i_cfg["R2"]])
    return l_e, l_w


def f_step0(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_masters = f_masterIPs(c)

    rec.note(f"Make sure every node in {c['DC1']} is running (an earlier run may have stopped it).")
    if f_regionUp(rec, c["R1"], l_masters, i_onlyIfDown=True):
        f_waitYsql(rec, c["R1"])
        l_total = sum(len(v) for v in c["HOSTS"].values())
        f_waitAlive(rec, l_masters, l_total)
        time.sleep(10)
    else:
        rec.ok(f"All {c['R1']} services were already running.")

    l_admin = f_adminHost(c)
    rec.note("Remove the demo database's replication groups, if any.")
    for _ in range(3):
        l_r = rec.sql(l_admin, "yugabyte",
                      "SELECT database, partner_datacenter FROM yb_datacenter_status\n"
                      f" WHERE database IN ({f_familyList(c)})\n"
                      "   AND role = 'primary'\n"
                      "   AND (partner IS NOT NULL OR state LIKE '%DROP SECONDARY%');")
        if not l_r["ok"] or not l_r["rows"]:
            break
        for l_db, l_pdc in l_r["rows"]:
            l_d = {"ok": False}
            if l_pdc:
                l_d = rec.sql(l_admin, "yugabyte",
                              f'ALTER DATABASE "{l_db}" DROP SECONDARY DATACENTER {l_pdc};')
            if not l_d["ok"]:
                rec.sql(l_admin, "yugabyte", f'ALTER DATABASE "{l_db}" DROP SECONDARY DATACENTER;')

    rec.note("Drop the demo databases.")
    for l_db in c["FAMILY"]:
        rec.sql(l_admin, "yugabyte", f'DROP DATABASE IF EXISTS "{l_db}" WITH (FORCE);')

    rec.note("The two datacenters (shared with other databases; created only if missing).")
    l_have = rec.sql(l_admin, "yugabyte", "SELECT name, regions, replication_factor, databases FROM yb_datacenters ORDER BY name;")
    l_names = [r[0] for r in (l_have["rows"] or [])]
    for l_dc, l_region in ((c["DC1"], c["R1"]), (c["DC2"], c["R2"])):
        if l_dc not in l_names:
            f_need(rec.sql(l_admin, "yugabyte",
                           f"CREATE DATACENTER {l_dc} REGIONS ('{l_region}') "
                           f"REPLICATION FACTOR {c['RF']};"), f"create {l_dc}")

    l_east, l_west = f_hosts(c)
    rec.note(f"Create the database: primary in {c['DC1']}, read-only copy in {c['DC2']}.")
    f_need(rec.sql(l_east, "yugabyte",
                   f"CREATE DATABASE {DB} PRIMARY DATACENTER {c['DC1']} "
                   f"SECONDARY DATACENTER {c['DC2']};"), "create database")

    rec.note(f"Create t1 and add rows, connected to {DB} on a node in {c['R1']}.")
    f_need(rec.sql(l_east, DB,
                   "CREATE TABLE t1 (col1 text PRIMARY KEY, col2 text, col3 text, col4 text);"),
           "create table")
    f_need(rec.sql(l_east, DB,
                   "INSERT INTO t1 (col1, col2, col3, col4) VALUES\n"
                   f"  ('row-01', 'alpha', 'written in {c['DC1']}', 'step 0'),\n"
                   f"  ('row-02', 'bravo', 'written in {c['DC1']}', 'step 0'),\n"
                   f"  ('row-03', 'charlie', 'written in {c['DC1']}', 'step 0');"),
           "insert rows")
    rec.sql(l_east, DB, Q_T1)

    rec.note(f"xCluster creates t1 in the copy {DB2} and sends the rows; wait for them.")
    l_ok, _ = rec.wait(l_west, DB2, "SELECT count(*) FROM t1;", 3,
                       f"3 rows visible in {DB2}", i_timeoutSecs=90)
    if not l_ok:
        raise StepError("copy did not catch up")
    rec.sql(l_west, DB2, Q_T1)
    rec.sql(l_admin, "yugabyte", f_statusSQL(c))
    rec.ok(f"Ready: {DB} (read-write) in {c['DC1']}, {DB2} (read-only copy) in {c['DC2']}.")


def f_step1(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_east, l_west = f_hosts(c)
    l_admin = f_adminHost(c)

    rec.note(f"Read the primary {DB}, from a node in {c['R1']}.")
    f_need(rec.sql(l_east, DB, Q_T1), "read primary")
    rec.note(f"Read the copy {DB2}, from a node in {c['R2']} (a local read).")
    f_need(rec.sql(l_west, DB2, Q_T1), "read copy")
    rec.sql(l_admin, "yugabyte", f_statusSQL(c))

    rec.note("Write to the primary: commits inside one region.")
    f_need(rec.sql(l_east, DB, f_rowSQL(["row-04", "delta", f"written in {c['DC1']}", "step 1"])),
           "write primary")
    rec.note("Write to the copy: refused, it is read-only.")
    l_r = rec.sql(l_west, DB2, f_rowSQL(["row-99", "should fail", f"written in {c['DC2']}", "step 1"]),
                  i_expectError=True)
    if l_r["ok"]:
        raise StepError("the copy accepted a write")
    l_ok, _ = rec.wait(l_west, DB2, "SELECT count(*) FROM t1 WHERE col1 = 'row-04';", 1,
                       f"row-04 visible in the copy {DB2}")
    rec.ok("Both tables are available: the primary for reads and writes, the copy for reads.")


def f_switchover(rec, i_from_dc, i_to_dc):
    c = rec.cfg
    DB = c["DB"]
    l_admin = f_adminHost(c)
    rec.note(f"Run from database yugabyte (AND RENAME renames {DB}, so we are not connected to it).")
    l_r = f_need(rec.sql(l_admin, "yugabyte", f"ALTER DATABASE {DB} SWITCHOVER AND RENAME;"),
                 "switchover")
    time.sleep(3)
    rec.topo = f_topology(c)
    rec.sql(l_admin, "yugabyte", f_statusSQL(c))
    l_place = rec.value(l_admin, "yugabyte",
                        f"SELECT datacenter FROM yb_datacenter_status WHERE database = '{DB}';")
    if l_place != i_to_dc:
        raise StepError(f"{DB} is in {l_place}, expected {i_to_dc}")
    rec.ok(f"Switchover took {l_r['ms'] / 1000:.1f} s. {DB} is now read-write in {i_to_dc}; "
           f"{DB}_{i_from_dc} is the read-only copy in {i_from_dc}.")


def f_step2(rec):
    c = rec.cfg
    f_switchover(rec, c["DC1"], c["DC2"])


def f_step3(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_east, l_west = f_hosts(c)
    rec.note(f"Write to {DB}, now in {c['DC2']}, from a node in {c['R2']}.")
    f_need(rec.sql(l_west, DB, f_rowSQL(["row-05", "echo", f"written in {c['DC2']}", "step 3"])),
           "write new primary")
    rec.sql(l_west, DB, Q_T1)
    rec.note(f"The row reaches the copy {DB1} in {c['DC1']} shortly after.")
    rec.wait(l_east, DB1, "SELECT count(*) FROM t1 WHERE col1 = 'row-05';", 1,
             f"row-05 visible in {DB1}")
    rec.sql(l_east, DB1, Q_T1)
    rec.note(f"{DB1} is the copy now, so it refuses writes.")
    l_r = rec.sql(l_east, DB1, f_rowSQL(["row-98", "should fail", f"written in {c['DC1']}", "step 3"]),
                  i_expectError=True)
    if l_r["ok"]:
        raise StepError("the copy accepted a write")
    rec.ok(f"{DB} takes writes in {c['DC2']}; {c['DC1']} holds the read-only copy.")


def f_step4(rec):
    c = rec.cfg
    f_switchover(rec, c["DC2"], c["DC1"])
    DB, DB2, DB1 = c["FAMILY"]
    l_east, l_west = f_hosts(c)
    rec.sql(l_east, DB, "SELECT count(*) AS rows_in_primary FROM t1;")
    rec.wait(l_west, DB2, "SELECT count(*) FROM t1;",
             rec.value(l_east, DB, "SELECT count(*) FROM t1;", i_show=False),
             f"{DB2} has the same row count")


def f_step5(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_east, l_west = f_hosts(c)
    l_central = c["HOSTS"]["central"][0] if c["HOSTS"]["central"] else l_west

    rec.note("One last write to the primary before the outage.")
    f_need(rec.sql(l_east, DB, f_rowSQL(["row-06", "foxtrot", f"written in {c['DC1']}", "step 5"])),
           "last write")
    rec.wait(l_west, DB2, "SELECT count(*) FROM t1 WHERE col1 = 'row-06';", 1,
             f"row-06 visible in the copy {DB2}")

    rec.note(f"Region {c['R1']} goes down: every tablet server in it, and its master.")
    l_masters = f_masterIPs(c)
    f_regionDown(rec, c["R1"], l_masters)
    l_n = len(c["HOSTS"][c["R1"]])
    rec.ok(f"Stopped {l_n} tablet servers and the master in {c['R1']}. "
           f"The universe continues with the masters in {c['R2']} and central (2 of 3).")
    time.sleep(5)

    rec.note(f"The primary {DB} cannot be reached.")
    rec.sql(c["HOSTS"][c["R1"]][0], DB, Q_T1, i_expectError=True, i_connectSecs=3)
    rec.note(f"The rest of the universe still works ({l_central} in central).")
    rec.sql(l_central, "yugabyte",
            "SELECT datname FROM pg_database WHERE datname NOT LIKE 'template%' ORDER BY 1;")
    rec.note(f"The copy {DB2} still serves reads in {c['R2']}.")
    f_need(rec.sql(l_west, DB2, Q_T1), "read copy")
    rec.note(f"The copy's lag now grows: nothing new arrives from {c['DC1']}.")
    rec.sql(l_west, "yugabyte", f_statusSQL(c))


def f_step6(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_west = f_firstLiveHost(c, [c["R2"]])
    rec.note(f"Promote the copy; it takes over the name {DB}.")
    l_r = f_need(rec.sql(l_west, "yugabyte", f"ALTER DATABASE {DB2} PROMOTE AND RENAME;"),
                 "promote")
    rec.ok(f"Promotion took {l_r['ms'] / 1000:.1f} s.")
    rec.topo = f_topology(c)
    rec.note(f"Write to {DB}, now in {c['DC2']}.")
    l_t0 = time.time()
    while True:
        l_w = rec.sql(l_west, DB, f_rowSQL(["row-07", "golf", f"written in {c['DC2']}", "step 6"]),
                      i_show=False)
        if l_w["ok"] or time.time() - l_t0 > 20 or "forbidden" not in (l_w["error"] or ""):
            break
        time.sleep(1)
    l_w["kind"] = "sql"
    l_w["rows"] = None
    rec.items.append(l_w)
    f_need(l_w, "write after promote")
    rec.sql(l_west, DB, Q_T1)
    rec.sql(l_west, "yugabyte", f_statusSQL(c))
    rec.ok(f"{DB} is read-write in {c['DC2']}, with every row the copy had received.")


def f_step7(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    l_masters = f_masterIPs(c)
    l_total = sum(len(v) for v in c["HOSTS"].values())

    rec.note(f"Region {c['R1']} is back: start its master and tablet servers.")
    f_regionUp(rec, c["R1"], l_masters)
    if not f_waitYsql(rec, c["R1"]):
        raise StepError(f"the {c['R1']} nodes did not come back")
    if not f_waitAlive(rec, l_masters, l_total):
        raise StepError("not all tablet servers came back")
    time.sleep(10)

    l_east, l_west = f_hosts(c)
    rec.note(f"The old primary {DB1} still holds its half of the replication group: "
             "remove it, then drop the old primary.")
    rec.sql(l_west, "yugabyte", f_statusSQL(c))
    rec.sql(l_west, "yugabyte", f"ALTER DATABASE {DB1} DROP SECONDARY DATACENTER;")
    f_need(rec.sql(l_west, "yugabyte", f"DROP DATABASE {DB1};"), "drop old primary")

    rec.note(f"Re-protect {DB} (which has data): clone it into {c['DC1']} and start "
             f"replication. Run connected to {DB}.")
    l_r = f_need(rec.sql(l_west, DB, f"ALTER DATABASE {DB} ADD SECONDARY DATACENTER {c['DC1']};"),
                 "add secondary")
    rec.ok(f"ADD SECONDARY (clone + replication) took {l_r['ms'] / 1000:.1f} s.")
    rec.topo = f_topology(c)

    l_n = rec.value(l_west, DB, "SELECT count(*) AS rows_in_primary FROM t1;")
    rec.wait(l_east, DB1, "SELECT count(*) FROM t1;", l_n, f"{DB1} has all {l_n} rows",
             i_timeoutSecs=90)
    rec.sql(l_east, DB1, Q_T1)
    rec.sql(l_west, "yugabyte", f_statusSQL(c))


def f_step8(rec):
    c = rec.cfg
    DB, DB2, DB1 = c["FAMILY"]
    f_switchover(rec, c["DC2"], c["DC1"])
    l_east, l_west = f_hosts(c)
    rec.sql(l_east, DB, Q_T1)
    l_n = rec.value(l_east, DB, "SELECT count(*) FROM t1;", i_show=False)
    l_ok, _ = rec.wait(l_west, DB2, "SELECT count(*) FROM t1;", l_n,
                       f"{DB2} has all {l_n} rows")
    rec.sql(l_west, DB2, Q_T1)
    rec.note("Writes go to the primary again; the copy refuses them.")
    f_need(rec.sql(l_east, DB, f_rowSQL(["row-08", "hotel", f"written in {c['DC1']}", "step 8"])),
           "write home")
    rec.sql(l_west, DB2, f_rowSQL(["row-97", "should fail", f"written in {c['DC2']}", "step 8"]),
            i_expectError=True)
    l_topo = f_topology(c)
    l_p = l_topo["dbs"].get(DB, {})
    l_s = l_topo["dbs"].get(DB2, {})
    if (l_p.get("datacenter") == c["DC1"] and l_p.get("role") == "primary"
            and l_s.get("datacenter") == c["DC2"] and l_s.get("role") == "secondary" and l_ok):
        rec.ok(f"Back where we started: {DB} read-write in {c['DC1']}, {DB2} read-only in "
               f"{c['DC2']}, no rows lost. Run step 0 to start the next iteration.")
    else:
        rec.bad("Final state differs from the starting state; see the status above.")


STEP_FUNCS = [f_step0, f_step1, f_step2, f_step3, f_step4, f_step5, f_step6, f_step7, f_step8]


####################################################################
####################################################################


def f_appCreate(i_baseDir: str) -> Flask:
    l_app = Flask(__name__)
    l_app.static_folder = os.path.join(i_baseDir, "44_static")
    l_app.template_folder = os.path.join(i_baseDir, "45_views")

    l_cfg = f_loadConfig(i_baseDir)
    l_app.config["CFG"] = l_cfg
    l_app.config["SLIDES_DIR"] = os.path.join(i_baseDir, "48_slides")

    ##############################

    @l_app.get("/")
    def home():
        return render_template("60_index.html")

    @l_app.get("/slides/<path:filename>")
    def slides_file(filename):
        return send_from_directory(l_app.config["SLIDES_DIR"], filename)

    @l_app.get("/api/slides")
    def api_slides():
        l_files = f_listSlides(l_app.config["SLIDES_DIR"])
        return jsonify({"files": l_files, "count": len(l_files)})

    ##############################

    @l_app.get("/api/steps")
    def api_steps():
        return jsonify({
            "steps": [{"title": f_stepText(l_cfg, s["title"]),
                       "desc": f_stepText(l_cfg, s["desc"])} for s in STEPS],
            "db": l_cfg["DB"], "dc1": l_cfg["DC1"], "dc2": l_cfg["DC2"],
            "hosts": l_cfg["HOSTS"],
        })

    @l_app.post("/api/step/run")
    def api_step_run():
        l_req = request.get_json(silent=True) or {}
        l_step = int(l_req.get("step", 0))
        l_rec = Recorder(l_cfg)
        print(f"\n--- Step {l_step} ---", flush=True)
        l_t0 = time.time()
        l_ok = True
        try:
            if not 0 <= l_step < len(STEP_FUNCS):
                raise StepError("unknown step")
            l_rec.topo = f_topology(l_cfg)
            STEP_FUNCS[l_step](l_rec)
        except StepError as e:
            l_ok = False
            l_rec.bad(f"Step stopped: {e}. Fix the cause and run the step again "
                      f"(or run step 0 to start over).")
        except Exception as e:
            traceback.print_exc()
            l_ok = False
            l_rec.bad(f"Step failed: {e}")
        for l_item in l_rec.items:
            if l_item.get("kind") in ("sql", "shell"):
                print(f"  [{l_item.get('host')}] {' '.join((l_item.get('sql') or l_item.get('cmd') or '').split())}",
                      flush=True)
        return jsonify({
            "ok": l_ok,
            "step": l_step,
            "title": f_stepText(l_cfg, STEPS[l_step]["title"]) if 0 <= l_step < len(STEPS) else "",
            "desc": f_stepText(l_cfg, STEPS[l_step]["desc"]) if 0 <= l_step < len(STEPS) else "",
            "secs": round(time.time() - l_t0, 1),
            "items": l_rec.items,
        })

    ##############################

    #  Panes: query / write t1 in whichever database lives in a datacenter
    #

    @l_app.get("/api/topology")
    def api_topology():
        l_topo = f_topology(l_cfg)
        return jsonify({
            "panes": {dc: f_paneTarget(l_cfg, dc, l_topo) for dc in (l_cfg["DC1"], l_cfg["DC2"])},
            "error": l_topo["error"],
        })

    @l_app.post("/api/pane")
    def api_pane():
        l_req = request.get_json(silent=True) or {}
        l_dc = l_req.get("dc", l_cfg["DC1"])
        l_action = l_req.get("action", "query")
        l_topo = f_topology(l_cfg)
        l_t = f_paneTarget(l_cfg, l_dc, l_topo)
        l_rec = Recorder(l_cfg, l_topo)

        if l_t["db"] is None:
            l_rec.bad(f"No demo database is placed in {l_dc}. Run step 0 first.")
        else:
            if l_action == "insert":
                l_vals = [str(v) for v in (l_req.get("values") or [])][:4]
                l_vals += [""] * (4 - len(l_vals))
                l_sql = f_rowSQL(l_vals)
            elif l_action == "sql":
                l_sql = (l_req.get("sql") or "").strip() or Q_T1
            else:
                l_sql = Q_T1
            l_rec.sql(l_t["host"], l_t["db"], l_sql, i_timeoutMs=20000, i_connectSecs=3)

        return jsonify({"pane": l_t, "items": l_rec.items})

    ##############################

    #  Tab 3: status
    #

    @l_app.post("/api/status")
    def api_status():
        l_rec = Recorder(l_cfg)
        l_admin = f_adminHost(l_cfg)
        if l_admin is None:
            l_rec.bad("No node answers.")
        else:
            l_rec.sql(l_admin, "yugabyte",
                      "SELECT database, datacenter, role, partner, partner_datacenter,\n"
                      "       safe_time, lag_ms, state\n"
                      "  FROM yb_datacenter_status ORDER BY database;")
            l_rec.sql(l_admin, "yugabyte",
                      "SELECT name, regions, replication_factor, databases\n"
                      "  FROM yb_datacenters ORDER BY name;")
            l_rec.sql(l_admin, "yugabyte",
                      "SELECT host, cloud, region, zone, node_type\n"
                      "  FROM yb_servers() ORDER BY region, host;")
        return jsonify({"items": l_rec.items})

    return l_app


####################################################################
####################################################################


#  Our program main
#
if __name__ == "__main__":
    BASE_DIR = str(Path(__file__).resolve().parent)

    l_app = f_appCreate(BASE_DIR)
    l_app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5055")),
        debug=True,
        use_reloader=False,
        threaded=True,
    )
