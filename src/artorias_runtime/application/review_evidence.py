"""Read the delivery bound to a review within its session."""
import json

from artorias_runtime.tasks.access import require_execution_task


def review_delivery(store, session, review_id):
    with store.snapshot() as db:
        row = db.execute("""SELECT a.evidence_ref,a.evidence_version,s.result,s.result_json,r.run,r.task_id
            FROM task_review_requests r JOIN task_criterion_assessments a ON a.id=r.assessment_id
            JOIN task_steps s ON s.run=r.run AND s.key=r.step_key WHERE r.session=? AND r.id=?""",
                         (session, review_id)).fetchone()
        if row is None:
            raise KeyError(review_id)
        require_execution_task(db, session, row['run'], row['task_id'])
        row = dict(row)
    evidence = row['evidence_ref']
    if evidence == 'response':
        return row, None
    return row, json.loads(row['result_json'])['verified_deliveries'][evidence]
