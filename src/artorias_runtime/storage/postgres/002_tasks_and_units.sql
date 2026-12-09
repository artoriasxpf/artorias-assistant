CREATE TABLE tasks (
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    id TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES sessions(id),
    source_task TEXT,
    goal TEXT NOT NULL,
    constraints TEXT NOT NULL,
    criteria TEXT NOT NULL,
    memory_version INTEGER NOT NULL DEFAULT 2 CHECK(memory_version=2),
    revision INTEGER NOT NULL DEFAULT 0,
    execution_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    progress TEXT NOT NULL DEFAULT '{"milestones":[],"deliverables":[],"blockers":[],"assessment_heads":{}}',
    summary TEXT NOT NULL DEFAULT '',
    summary_input_hash TEXT,
    search_input_hash TEXT,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE INDEX task_session ON tasks(session);
CREATE TABLE task_plans (
    run TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE TABLE task_steps (
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    run TEXT NOT NULL,
    key TEXT NOT NULL,
    task TEXT NOT NULL REFERENCES tasks(id),
    source_message_id TEXT,
    base_revision INTEGER NOT NULL,
    applied_revision INTEGER NOT NULL,
    baseline_requirements TEXT NOT NULL,
    task_patch TEXT NOT NULL,
    effective_requirements TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY(run,key)
);
CREATE INDEX task_steps_task ON task_steps(task);
CREATE TABLE context_snapshots (
    run TEXT,
    key TEXT,
    body TEXT NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY(run,key)
);
CREATE TABLE task_criterion_assessments (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    run TEXT NOT NULL,
    step_key TEXT NOT NULL,
    criterion_id TEXT NOT NULL,
    criterion_version INTEGER NOT NULL,
    local INTEGER NOT NULL,
    method TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE(run,step_key,criterion_id,criterion_version,evidence_ref,evidence_version,verdict)
);
CREATE TABLE task_review_requests (
    id TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES sessions(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    run TEXT NOT NULL,
    step_key TEXT NOT NULL,
    assessment_id TEXT UNIQUE NOT NULL REFERENCES task_criterion_assessments(id),
    question TEXT NOT NULL,
    state TEXT NOT NULL,
    decision_key TEXT,
    feedback TEXT,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE TABLE task_step_waits (
    run TEXT NOT NULL,
    consumer TEXT NOT NULL,
    producer TEXT NOT NULL,
    criterion_id TEXT NOT NULL,
    criterion_version INTEGER NOT NULL,
    artifact_role TEXT NOT NULL,
    evidence_version TEXT,
    assessment_id TEXT,
    state TEXT NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY(run,consumer,producer,criterion_id,artifact_role)
);
CREATE INDEX task_assessment_versions ON task_criterion_assessments(task_id,criterion_id,criterion_version);
CREATE INDEX review_inbox ON task_review_requests(session,state);
CREATE INDEX wait_assessment ON task_step_waits(assessment_id,state);

CREATE TABLE execution_steps (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    id TEXT PRIMARY KEY, origin_run TEXT NOT NULL REFERENCES runs(id), step_key TEXT NOT NULL,
 UNIQUE(origin_run,step_key)
);
CREATE TABLE execution_units (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
 id TEXT PRIMARY KEY, step_id TEXT NOT NULL REFERENCES execution_steps(id),
 name TEXT NOT NULL, goal TEXT NOT NULL, dependencies TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'ready', result TEXT NOT NULL DEFAULT '',
 resume_graph INTEGER NOT NULL DEFAULT 0, UNIQUE(step_id,name)
);
CREATE TABLE execution_runs (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    id TEXT PRIMARY KEY, unit_id TEXT NOT NULL REFERENCES execution_units(id),
 status TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX execution_runs_unit ON execution_runs(unit_id);

CREATE TABLE execution_plans(
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    step_id TEXT PRIMARY KEY REFERENCES execution_steps(id), proposal TEXT NOT NULL);

CREATE TABLE execution_limits (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    step_id TEXT PRIMARY KEY, call_limit INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
 generation INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE unit_dependencies (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    unit_id TEXT NOT NULL REFERENCES execution_units(id),
 prerequisite_id TEXT NOT NULL REFERENCES execution_units(id),
 PRIMARY KEY(unit_id, prerequisite_id)
);
CREATE TABLE unit_jobs (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 attempt_id TEXT REFERENCES execution_runs(id),
 decision TEXT,
 approval_seq bigint UNIQUE REFERENCES events(seq),
 submission TEXT,
 tool_groups TEXT,
 exclusive INTEGER NOT NULL DEFAULT 0,
 side_effect_started INTEGER NOT NULL DEFAULT 0,
 repair_pending INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE unit_plan_review_state (
 unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 last_round_id TEXT NOT NULL,
 facts TEXT NOT NULL,
 hint_reserved_at timestamptz,
 trigger_reason TEXT,
 created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
 updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE TABLE unit_result_details (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 details TEXT NOT NULL
);

CREATE TABLE unit_submission_repair (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    unit_id TEXT PRIMARY KEY REFERENCES execution_units(id),
 state TEXT NOT NULL
);

CREATE TABLE execution_resume_requests (
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    session_id TEXT NOT NULL, step_id TEXT NOT NULL REFERENCES execution_steps(id),
 request_key TEXT NOT NULL, run_id TEXT NOT NULL, generation INTEGER NOT NULL,
 additional_calls INTEGER NOT NULL, PRIMARY KEY(session_id,step_id,request_key)
);


CREATE INDEX ready_units ON execution_units(step_id,position) WHERE status='ready';
CREATE INDEX dependent_units ON unit_dependencies(prerequisite_id,unit_id);
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON tasks
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON task_plans
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON task_steps
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON context_snapshots
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON task_criterion_assessments
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON task_review_requests
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON task_step_waits
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_steps
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_units
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_runs
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_plans
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_limits
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON unit_dependencies
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON unit_jobs
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON unit_plan_review_state
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON unit_result_details
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON unit_submission_repair
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON execution_resume_requests
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
