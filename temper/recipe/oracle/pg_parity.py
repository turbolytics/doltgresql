"""Three single-client checks against PostgreSQL 17's behavior. Each prints
{invariant: violations} and logs what it saw.

  drop_domain   DROP DOMAIN on a domain another domain is built on must be
                refused, and pg_type must stay readable.
  stop          statement_timeout and a cancel request must each end a
                running statement, and a short query must answer.
  numeric       numeric division must return PostgreSQL's digits.

Usage: python pg_parity.py SUBJECT CHECK
"""
import json
import os
import sys
import threading
import time
import uuid

import psycopg

from hermitage import HOSTS, log


def connect(subject, **kw):
    return psycopg.connect(**{**HOSTS[subject], **kw}, autocommit=True)


def drop_domain(subject):
    # The damage is per database and survives a restart, so use a fresh one.
    db = "parity_" + uuid.uuid4().hex[:8]
    with connect(subject) as c:
        c.execute(f"CREATE DATABASE {db}")
    bad = 0
    with connect(subject, dbname=db) as c:
        c.execute("CREATE DOMAIN domaindroptest int4")
        c.execute("CREATE DOMAIN dependenttypetest domaindroptest")
        try:
            c.execute("DROP DOMAIN domaindroptest")
            bad += 1
            log("DROP DOMAIN domaindroptest: accepted (PostgreSQL refuses it, SQLSTATE 2BP01)")
        except psycopg.Error as e:
            log(f"DROP DOMAIN domaindroptest: refused, SQLSTATE {e.sqlstate}")
        for q in ("SELECT count(*) FROM pg_type",
                  "SELECT typname FROM pg_type WHERE typname = 'int4'",
                  "DROP DOMAIN dependenttypetest"):
            try:
                cur = c.execute(q)
                log(f"{q}: {cur.fetchall() if cur.description else 'ok'}")
            except psycopg.Error as e:
                bad += 1
                log(f"{q}: ERROR {str(e).strip()}")
    return {"schema.drop_refuses_dependents": bad}


def timed(subject, sql, cancel_after=None, give_up=20, timeout_ms=None):
    """Run sql on its own connection. Returns (outcome, seconds); outcome is
    'rows', an SQLSTATE, or 'no answer' after give_up seconds."""
    out = {}

    def run():
        try:
            with connect(subject) as c:
                out["conn"] = c
                if timeout_ms:
                    c.execute(f"SET statement_timeout = {timeout_ms}")
                out["start"] = time.monotonic()
                try:
                    c.execute(sql).fetchall()
                    out["outcome"] = "rows"
                except psycopg.Error as e:
                    out["outcome"] = e.sqlstate or str(e).strip()
                out["end"] = time.monotonic()
        except Exception as e:  # the connection itself
            out.setdefault("outcome", f"connection: {e}")
            out.setdefault("end", time.monotonic())

    t = threading.Thread(target=run, daemon=True)
    t.start()
    if cancel_after is not None:
        time.sleep(cancel_after)
        out["conn"].cancel()
    t.join(give_up)
    if t.is_alive():
        return "no answer", give_up
    return out["outcome"], out["end"] - out["start"]


def stop(subject):
    bad = 0
    outcome, secs = timed(subject, "SELECT pg_sleep(3)", timeout_ms=1000)
    ok = outcome == "57014" and secs < 2
    bad += not ok
    log(f"pg_sleep(3) with statement_timeout = 1000: {outcome} after {secs:.1f}s"
        f" ({'ended by the timeout' if ok else 'NOT ended by the timeout'})")

    outcome, secs = timed(subject, "SELECT pg_sleep(10)", cancel_after=2)
    ok = outcome == "57014" and secs < 4
    bad += not ok
    log(f"pg_sleep(10), cancel request after 2s: {outcome} after {secs:.1f}s"
        f" ({'ended by the cancel' if ok else 'NOT ended by the cancel'})")

    q = "SELECT generate_series(1, generate_series(1, 3))"
    outcome, secs = timed(subject, q, timeout_ms=1000, cancel_after=5, give_up=20)
    ok = outcome == "rows"
    bad += not ok
    log(f"{q} with statement_timeout = 1000 and a cancel request after 5s: "
        f"{outcome} after {secs:.1f}s (PostgreSQL returns 6 rows)")
    return {"server.statement_stoppable": bad}


NUMERIC = [  # (setup, query, PostgreSQL 17's answer)
    (None, "SELECT (123456789012345678.91::numeric(20,2) / 4)::text", "30864197253086419.73"),
    (None, "SELECT (12345678901234567890.123::numeric / 10)::text", "1234567890123456789.012"),
    (None, "SELECT (1::numeric / 3)::text", "0.33333333333333333333"),
    ("CREATE TABLE amt (v numeric(30,4)); INSERT INTO amt VALUES (98765432109876543210.1234)",
     "SELECT (v / 100)::text FROM amt", "987654321098765432.1012"),
    (None, "SELECT (v * 0.01)::text FROM amt", "987654321098765432.101234"),
    (None, "SELECT (1234567890123.45::numeric / 7)::text", "176366841446.20714286"),
]


def numeric(subject):
    bad = 0
    with connect(subject) as c:
        c.execute("DROP TABLE IF EXISTS amt")
        for setup, q, want in NUMERIC:
            for st in (setup or "").split(";"):
                if st.strip():
                    c.execute(st)
            got = c.execute(q).fetchone()[0]
            bad += got != want
            log(f"{q}: {got}" + ("" if got == want else f"  WRONG, PostgreSQL returns {want}"))
    return {"query.numeric_division": bad}


if __name__ == "__main__":
    subject, check = sys.argv[1], sys.argv[2]
    verdict = {"drop_domain": drop_domain, "stop": stop, "numeric": numeric}[check](subject)
    log(f"{subject}: {verdict}")
    print(json.dumps(verdict), flush=True)
    os._exit(0)  # a query that never answers still holds its thread
