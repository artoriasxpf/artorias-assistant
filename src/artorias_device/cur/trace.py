"""Device-only trajectory. Calls and results are joined by job, decision and position."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from artorias_shared.cur.budget import png_size


class TraceStore:
    def initialize_trace(self, db):
        db.executescript("""
        CREATE TABLE IF NOT EXISTS cur_media_expiry(job TEXT PRIMARY KEY, expires_at INTEGER);
        CREATE TABLE IF NOT EXISTS cur_delegations(
            id TEXT PRIMARY KEY, unit_id TEXT NOT NULL, call_id TEXT NOT NULL,
            digest TEXT NOT NULL, payload TEXT NOT NULL, result TEXT, UNIQUE(unit_id,call_id));
        CREATE TABLE IF NOT EXISTS cur_transcript_offsets(delegation_id TEXT PRIMARY KEY,seq INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS cur_decision_steps(
            job TEXT, seq INTEGER, epoch INTEGER, kind TEXT, reason TEXT, calls TEXT,
            input_observation_id TEXT, output_observation_id TEXT, status TEXT,
            created_at INTEGER DEFAULT(unixepoch()), PRIMARY KEY(job,seq));
        CREATE TABLE IF NOT EXISTS cur_observations(
            job TEXT, id TEXT, source_action_seq INTEGER, state TEXT, digest TEXT,
            captured_ms INTEGER, PRIMARY KEY(job,id));
        CREATE TABLE IF NOT EXISTS cur_summaries(
            job TEXT, start_seq INTEGER, end_seq INTEGER, summary TEXT,
            detail_ref TEXT, created_at INTEGER DEFAULT(unixepoch()), PRIMARY KEY(job,end_seq));
        CREATE TABLE IF NOT EXISTS cur_context_calls(
            job TEXT, step_seq INTEGER, call_id TEXT, result TEXT,
            PRIMARY KEY(job,step_seq,call_id));
        """)
        if "detail_ref" not in {r[1] for r in db.execute("PRAGMA table_info(cur_summaries)")}:
            raise RuntimeError("Stop CUR and run scripts/migrate_cur_context.py before startup")
        db.execute("CREATE INDEX IF NOT EXISTS cur_step_actions ON cur_actions(job,step_seq,position)")

    def query(self, sql, args=()):
        with self.tx() as db:
            return [dict(r) for r in db.execute(sql, args)]

    @staticmethod
    def fence(db, job, epoch):
        if not db.execute(
            "SELECT 1 FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",
            (job, epoch),
        ).fetchone():
            raise ValueError("Lost device lease")

    def start_step(self, job, epoch, seq, decision, calls, obs):
        with self.tx() as db:
            self.fence(db, job, epoch)
            db.execute(
                """INSERT INTO cur_decision_steps
                (job,seq,epoch,kind,reason,calls,input_observation_id,status)
                VALUES(?,?,?,?,?,?,?,'running')""",
                (
                    job,
                    seq,
                    epoch,
                    decision.kind,
                    decision.reason,
                    json.dumps(calls),
                    obs.observation_id if obs else None,
                ),
            )

    def end_step(self, job, epoch, seq, status, obs):
        with self.tx() as db:
            self.fence(db, job, epoch)
            db.execute(
                """UPDATE cur_decision_steps SET status=?,output_observation_id=?
                       WHERE job=? AND seq=? AND epoch=?""",
                (status, obs.observation_id if obs else None, job, seq, epoch),
            )

    def media_dir(self, job):
        return Path(self.path).parent / "cur_media" / hashlib.sha256(job.encode()).hexdigest()

    def expire_media(self, now=None):
        cutoff = int(time.time()) if now is None else now
        for row in self.query("SELECT job FROM cur_media_expiry WHERE expires_at<=?", (cutoff,)):
            directory = self.media_dir(row["job"])
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError:
                continue
            with self.tx() as db:
                db.execute("DELETE FROM cur_media_expiry WHERE job=?", (row["job"],))

    def interrupted_sample(self, job):
        rows = self.query(
            """SELECT a.seq,a.step_seq,a.kind,a.params,a.receipt_ms,a.delay_ms FROM cur_actions a
            JOIN cur_decision_steps s ON s.job=a.job AND s.seq=a.step_seq
            WHERE a.job=? AND s.status='interrupted' AND a.status='returned' AND a.observation_id IS NULL
            AND a.seq=(SELECT max(seq) FROM cur_actions WHERE job=?)""",
            (job, job),
        )
        return rows[0] if rows else None

    def put_blob(self, job, data):
        ref = hashlib.sha256(data).hexdigest()
        directory = self.media_dir(job)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (directory / ref).exists():
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
                f.write(data)
            os.replace(f.name, directory / ref)
        return ref

    def read_blob(self, job, ref):
        if not isinstance(ref, str) or len(ref) != 64 or any(c not in "0123456789abcdef" for c in ref):
            return None
        try:
            data = (self.media_dir(job) / ref).read_bytes()
        except FileNotFoundError:
            return None
        return data if hashlib.sha256(data).hexdigest() == ref else None

    def metadata(self, job, state, kind, frames=None):
        dom = {key: state.pop(key) for key in ("text", "elements") if key in state}
        if any(dom.values()):
            state["dom_ref"] = self.put_blob(job, json.dumps(dom, ensure_ascii=False).encode())
        state["surface_kind"] = kind
        state["frames"] = []
        for i, ref in enumerate(state.get("media_refs", [])):
            image = frames[i] if frames is not None else self.read_blob(job, ref)
            w, h = png_size(image or b"")
            state["frames"].append(dict(ref=ref, width=w, height=h))
        return json.dumps(state, ensure_ascii=False, separators=(",", ":"))

    def save_observation(self, job, epoch, obs, images, source=None):
        with self.tx() as db:
            self.fence(db, job, epoch)
            kind = db.execute(
                "SELECT json_extract(payload,'$.request.surface.kind') FROM cur_jobs WHERE id=?",
                (job,),
            ).fetchone()[0]
            refs = [self.put_blob(job, image) for image in images]
            saved = obs.model_copy(update={"media_refs": refs})
            state = self.metadata(job, saved.model_dump(), kind, images)
            digest = hashlib.sha256(state.encode()).hexdigest()
            db.execute(
                """INSERT OR IGNORE INTO cur_observations VALUES(?,?,?,?,?,?)""",
                (
                    job,
                    obs.observation_id,
                    source,
                    state,
                    digest,
                    time.time_ns() // 1_000_000,
                ),
            )
            if (
                db.execute(
                    "SELECT digest FROM cur_observations WHERE job=? AND id=?",
                    (job, obs.observation_id),
                ).fetchone()[0]
                != digest
            ):
                raise ValueError("Observation id reused for changed state")
            if source is not None:
                db.execute(
                    "UPDATE cur_actions SET observation_id=? WHERE job=? AND seq=?",
                    (obs.observation_id, job, source),
                )
        return saved

    def images(self, job, obs):
        for ref in obs.get("media_refs", ()):
            data = self.read_blob(job, ref)
            if data is not None:
                yield data

    def evidence(self, session, run, task, step):
        return self.query(
            """SELECT o.id, json_extract(o.state,'$.url') url,
            json_extract(o.state,'$.title') title,o.digest FROM cur_observations o
            JOIN cur_jobs j ON o.job=j.id WHERE json_extract(j.payload,'$.session_id')=?
            AND json_extract(j.payload,'$.run_id')=? AND json_extract(j.payload,'$.task_id')=?
            AND json_extract(j.payload,'$.step_key')=? AND json_extract(o.state,'$.url') LIKE 'http%'
            ORDER BY o.rowid DESC LIMIT 100""",
            (session, run, task, step),
        )

    def summary(self, job):
        rows = self.query(
            "SELECT * FROM cur_summaries WHERE job=? ORDER BY end_seq DESC LIMIT 1",
            (job,),
        )
        if not rows:
            return dict(summary="", end_seq=0)
        row = rows[0]
        row["detail_ref"] = json.loads(row["detail_ref"])
        return row

    def save_summary(self, job, epoch, start, end, summary):
        with self.tx() as db:
            self.fence(db, job, epoch)
            db.execute(
                "INSERT INTO cur_summaries(job,start_seq,end_seq,summary,detail_ref) VALUES(?,?,?,?,?)",
                (
                    job,
                    start,
                    end,
                    summary,
                    json.dumps(dict(tool="get_step_detail", start_seq=start, end_seq=end)),
                ),
            )

    def steps(self, job, after=0, through=None):
        scope = (job, after, through if through is not None else 2**63 - 1)
        rows = self.query(
            """SELECT * FROM cur_decision_steps WHERE job=? AND seq>? AND seq<=?
                        AND status!='running' ORDER BY seq""",
            scope,
        )
        receipts = {
            (a["step_seq"], a["position"]): a
            for a in self.query(
                """SELECT * FROM cur_actions
            WHERE job=? AND step_seq>? AND step_seq<=?""",
                scope,
            )
        }
        results = {
            (r["step_seq"], r["call_id"]): r["result"]
            for r in self.query(
                """SELECT * FROM
            cur_context_calls WHERE job=? AND step_seq>? AND step_seq<=?""",
                scope,
            )
        }
        for row in rows:
            row["calls"] = json.loads(row["calls"])
            row["results"] = []
            for i, call in enumerate(row["calls"]):
                a = receipts.get((row["seq"], i))
                if a:
                    result = dict(
                        status=a["status"],
                        observation_id=a["observation_id"],
                        input_observation_id=a["input_observation_id"],
                        delay_ms=a["delay_ms"],
                        policy=a["policy"],
                        sample_status=row["status"] if not a["observation_id"] else "captured",
                        receipt=json.loads(a["receipt"] or "{}"),
                        error=a["error"],
                    )
                else:
                    result = json.loads(results.get((row["seq"], call["id"]), '{"status":"not_executed"}'))
                    if "observation_ids" in result:
                        result["observations"] = [
                            obs for ref in result["observation_ids"] if (obs := self.observation(job, ref))
                        ]
                row["results"].append(result)
        return rows

    def observation(self, job, ref):
        rows = self.query("SELECT state FROM cur_observations WHERE job=? AND id=?", (job, ref))
        if not rows:
            return None
        state = json.loads(rows[0]["state"])
        if ref := state.get("dom_ref"):
            data = self.read_blob(job, ref)
            if data is None:
                state["dom_unavailable"] = True
            else:
                state.update(json.loads(data))
        if any(not (self.media_dir(job) / frame["ref"]).is_file() for frame in state.get("frames", [])):
            state["media_unavailable"] = True
        return state

    def recall(self, job, epoch, step, call):
        args = call["args"]
        if call["name"] == "get_observation":
            ids = [args["observation_id"]]
            result = {}
        else:
            n = args["step_seq"]
            rows = self.steps(job, n - 1, n)
            row = rows[0] if rows else {}
            ids = [row.get("input_observation_id"), row.get("output_observation_id")]
            # Never nest previous tool results recursively.
            result = {k: v for k, v in row.items() if k != "results"}
            result["receipts"] = [r for r in row.get("results", []) if "receipt" in r]
        refs = [ref for ref in dict.fromkeys(ids) if ref and self.observation(job, ref)]
        result.update(historical=True, observation_ids=refs, found=bool(refs or result.get("seq")))
        with self.tx() as db:
            self.fence(db, job, epoch)
            db.execute(
                "INSERT INTO cur_context_calls VALUES(?,?,?,?)",
                (job, step, call["id"], json.dumps(result)),
            )
