"""Read the delivery bound to a review within its session."""
import json


def review_delivery(store, session, review_id):
    rows = store.query("""SELECT a.evidence_ref,a.evidence_version,s.result,s.result_json
        FROM task_review_requests r JOIN task_criterion_assessments a ON a.id=r.assessment_id
        JOIN task_steps s ON s.run=r.run AND s.key=r.step_key WHERE r.session=? AND r.id=?""",
                       (session, review_id))
    if not rows:
        raise KeyError(review_id)
    row = rows[0]
    evidence = row['evidence_ref']
    if evidence == 'response':
        return row, None
    return row, json.loads(row['result_json'])['verified_deliveries'][evidence]
