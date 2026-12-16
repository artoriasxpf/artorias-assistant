CREATE TABLE IF NOT EXISTS execution_steps (
 id TEXT PRIMARY KEY, origin_run TEXT NOT NULL, step_key TEXT NOT NULL,
 UNIQUE(origin_run,step_key)
);
CREATE TABLE IF NOT EXISTS execution_units (
 id TEXT PRIMARY KEY, step_id TEXT NOT NULL REFERENCES execution_steps(id),
 name TEXT NOT NULL, goal TEXT NOT NULL, dependencies TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'ready', result TEXT NOT NULL DEFAULT '',
 resume_graph INTEGER NOT NULL DEFAULT 0, UNIQUE(step_id,name)
);
CREATE TABLE IF NOT EXISTS execution_runs (
 id TEXT PRIMARY KEY, unit_id TEXT NOT NULL REFERENCES execution_units(id),
 status TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS execution_runs_unit ON execution_runs(unit_id);

CREATE TABLE IF NOT EXISTS execution_plans(step_id TEXT PRIMARY KEY REFERENCES execution_steps(id), proposal TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS execution_limits (
 step_id TEXT PRIMARY KEY, call_limit INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
 generation INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS unit_dependencies (
 unit_id TEXT NOT NULL REFERENCES execution_units(id),
 prerequisite_id TEXT NOT NULL REFERENCES execution_units(id),
 PRIMARY KEY(unit_id, prerequisite_id)
);
CREATE TABLE IF NOT EXISTS unit_jobs (
 unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 attempt_id TEXT REFERENCES execution_runs(id),
 decision TEXT,
 approval_seq INTEGER UNIQUE,
 submission TEXT,
 tool_groups TEXT,
 exclusive INTEGER NOT NULL DEFAULT 0,
 side_effect_started INTEGER NOT NULL DEFAULT 0,
 repair_pending INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS unit_plan_review_state (
 unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 last_round_id TEXT NOT NULL,
 facts TEXT NOT NULL,
 hint_reserved_at TEXT,
 trigger_reason TEXT,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS unit_result_details (
 unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 details TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS unit_submission_repair (
 unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 state TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_resume_requests (
 session_id TEXT NOT NULL, step_id TEXT NOT NULL REFERENCES execution_steps(id),
 request_key TEXT NOT NULL, run_id TEXT NOT NULL, generation INTEGER NOT NULL,
 additional_calls INTEGER NOT NULL, PRIMARY KEY(session_id,step_id,request_key)
);

CREATE TABLE IF NOT EXISTS runtime_leases (
 resource TEXT PRIMARY KEY, run_id TEXT NOT NULL, owner TEXT NOT NULL,
 token TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS runtime_leases_token ON runtime_leases(token);
CREATE INDEX IF NOT EXISTS runtime_leases_run ON runtime_leases(run_id);
CREATE INDEX IF NOT EXISTS runtime_leases_expiry ON runtime_leases(expires);
CREATE TABLE IF NOT EXISTS session_owners (
 session TEXT PRIMARY KEY REFERENCES sessions(id), principal TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS session_owner_lookup ON session_owners(principal,session);

CREATE TABLE IF NOT EXISTS deployment_identity_mode (
 id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_waits (
    resource TEXT PRIMARY KEY, run_id TEXT NOT NULL, unit_id TEXT, location TEXT NOT NULL, request_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_dispatches (
    location TEXT NOT NULL, request_id TEXT NOT NULL, run_id TEXT NOT NULL, PRIMARY KEY(location,request_id)
);
CREATE INDEX IF NOT EXISTS device_dispatches_run ON device_dispatches(run_id);

CREATE TABLE IF NOT EXISTS unit_timers (
    unit_id TEXT NOT NULL, run_id TEXT NOT NULL, call_id TEXT NOT NULL,
    seconds INTEGER NOT NULL, due_ms INTEGER NOT NULL, resumed_ms INTEGER,
    PRIMARY KEY(unit_id,call_id)
);
CREATE INDEX IF NOT EXISTS unit_timer_due ON unit_timers(due_ms) WHERE resumed_ms IS NULL;
CREATE INDEX IF NOT EXISTS unit_timer_run ON unit_timers(run_id);

CREATE TABLE IF NOT EXISTS wait_conditions (
 unit_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL,
 correlation_id TEXT NOT NULL, due_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS wait_conditions_due ON wait_conditions(due_ms);
CREATE INDEX IF NOT EXISTS wait_conditions_run ON wait_conditions(run_id);

CREATE TABLE IF NOT EXISTS action_journal (
 unit_id TEXT NOT NULL, call_id TEXT NOT NULL, run_id TEXT NOT NULL,
 attempt_id TEXT NOT NULL, operation TEXT NOT NULL, intent_hash TEXT NOT NULL,
 status TEXT NOT NULL, receipt_hash TEXT, effect_status TEXT NOT NULL DEFAULT 'unknown',
 started_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
 PRIMARY KEY(unit_id,call_id)
);
CREATE INDEX IF NOT EXISTS action_journal_run ON action_journal(run_id);
CREATE TABLE IF NOT EXISTS unit_execution_budget (
 unit_id TEXT NOT NULL, generation INTEGER NOT NULL, started_ms INTEGER NOT NULL,
 active_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(unit_id,generation)
);
CREATE TABLE IF NOT EXISTS unit_tool_usage (
 unit_id TEXT NOT NULL, generation INTEGER NOT NULL, call_id TEXT NOT NULL,
 PRIMARY KEY(unit_id,generation,call_id)
);
CREATE TABLE IF NOT EXISTS unit_progress (
 unit_id TEXT PRIMARY KEY, signature TEXT NOT NULL, repetitions INTEGER NOT NULL,
 call_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_leases (
 resource TEXT PRIMARY KEY, holder TEXT, generation INTEGER NOT NULL DEFAULT 0,
 expires_ms INTEGER NOT NULL DEFAULT 0
);
