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
