"""Offline upgrade of the two local SQLite databases. Stop workers first."""

import hashlib
import json
import sqlite3
from pathlib import Path

from artorias_device.browser.schema import TABLES as BROWSER_TABLES, initialize_browser_tables

from .trace import TraceStore


def move_browser_tables(db):
    initialize_browser_tables(db)
    for table in BROWSER_TABLES:
        source = [row[1] for row in db.execute(f"PRAGMA agent.table_info({table})")]
        if not source:
            continue
        target = {row[1] for row in db.execute(f"PRAGMA main.table_info({table})")}
        if set(source) - target:
            raise ValueError(f"Unsupported browser schema for {table}. Original data preserved.")
        columns = ",".join(f'"{column}"' for column in source)
        db.execute(f"""INSERT OR IGNORE INTO main.{table} ({columns})
                       SELECT {columns} FROM agent.{table} ORDER BY rowid""")
        if db.execute(f"""SELECT {columns} FROM agent.{table}
                          EXCEPT SELECT {columns} FROM main.{table}""").fetchone():
            raise ValueError(f"Conflicting browser migration for {table}. Original data preserved.")
        db.execute(f"DROP TABLE agent.{table}")


def migrate(device, main=None):
    device = Path(device).resolve(strict=True)
    if main and device.samefile(main):
        raise ValueError("Provide distinct main and device databases")
    trace = TraceStore()
    trace.path = device
    db = sqlite3.connect(device)
    try:
        if main:
            db.execute("ATTACH DATABASE ? AS agent", (str(Path(main).resolve(strict=True)),))
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM main.sqlite_master WHERE type='table'
                                 AND name IN ('cur_jobs','browser_site_grants')""").fetchone():
                raise ValueError("Expected device cur.sqlite")
            if main:
                if db.execute("SELECT 1 FROM agent.sqlite_master WHERE name='action_journal'").fetchone():
                    if db.execute("""SELECT 1 FROM agent.action_journal
                                     WHERE operation='delegate_computer_use'
                                     AND status IN ('waiting','started') LIMIT 1""").fetchone():
                        raise ValueError(
                            "Resolve outstanding legacy delegate_computer_use calls before upgrading"
                        )
                for table, columns in (
                    ("cur_delegations", "id,unit_id,call_id,digest,payload,result"),
                    ("cur_transcript_offsets", "delegation_id,seq"),
                ):
                    if not db.execute(
                        "SELECT 1 FROM agent.sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone():
                        continue
                    for row in db.execute(f"SELECT {columns} FROM agent.{table}"):
                        marks = ",".join("?" for _ in row)
                        db.execute(
                            f"INSERT OR IGNORE INTO main.{table}({columns}) VALUES({marks})",
                            row,
                        )
                        saved = db.execute(
                            f"SELECT {columns} FROM main.{table} WHERE {columns.split(',')[0]}=?",
                            (row[0],),
                        ).fetchone()
                        if saved != row:
                            raise ValueError("Conflicting CUR migration. Original data preserved.")
                    db.execute(f"DROP TABLE agent.{table}")
                move_browser_tables(db)
            for table, fields in (
                ("cur_model_calls", ["metrics TEXT NOT NULL DEFAULT '{}'"]),
                (
                    "cur_actions",
                    [
                        "step_seq INTEGER",
                        "position INTEGER",
                        "call_id TEXT",
                        "params TEXT",
                        "policy TEXT",
                        "observation_id TEXT",
                        "error TEXT",
                        "receipt_ms INTEGER",
                        "input_observation_id TEXT",
                        "delay_ms INTEGER",
                    ],
                ),
                ("cur_summaries", ["detail_ref TEXT"]),
            ):
                existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                if not existing:
                    continue
                for field in fields:
                    if field.split()[0] not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='cur_observations'").fetchone():
                return
            db.execute("""UPDATE cur_summaries SET detail_ref=json_object('tool','get_step_detail',
                        'start_seq',start_seq,'end_seq',end_seq) WHERE detail_ref IS NULL""")
            for job, ref, old, kind in db.execute("""
                SELECT o.job,o.id,o.state,json_extract(j.payload,'$.request.surface.kind')
                FROM cur_observations o LEFT JOIN cur_jobs j ON j.id=o.job
                WHERE json_type(o.state,'$.frames') IS NULL"""):
                state = trace.metadata(job, json.loads(old), kind)
                db.execute(
                    "UPDATE cur_observations SET state=?,digest=? WHERE job=? AND id=?",
                    (state, hashlib.sha256(state.encode()).hexdigest(), job, ref),
                )
                db.execute(
                    """INSERT OR IGNORE INTO cur_media_expiry SELECT id,unixepoch()+86400
                              FROM cur_jobs WHERE id=? AND status='terminal'""",
                    (job,),
                )
            for rowid, raw in db.execute("SELECT rowid,result FROM cur_context_calls"):
                result = json.loads(raw)
                if "observations" in result:
                    result["observation_ids"] = [o["observation_id"] for o in result.pop("observations")]
                    db.execute(
                        "UPDATE cur_context_calls SET result=? WHERE rowid=?",
                        (json.dumps(result), rowid),
                    )
    finally:
        db.close()
