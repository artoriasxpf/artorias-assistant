import json

from langchain_core.messages import AIMessage
from artorias_runtime.model_provider.metadata import ModelMetadata
from artorias_runtime.tasks.models import Claim, Criterion, FinishStep, Item, RequirementPatch
from artorias_runtime.tasks.verification import assess


def user_rule(text):
    return Criterion(text=text, verification={"method": "user", "question": text})


def plan_item(key, goal, constraints=(), criteria=(), relation="new", **fields):
    spec = dict(goal=goal, constraints=list(constraints))
    initial = None
    if relation in ("new", "followup"):
        initial = dict(
            goal=goal,
            constraints=list(constraints),
            criteria=[user_rule(t) for t in criteria],
        )
    else:
        fields.setdefault("task_patch", RequirementPatch(expected_revision=0))
    return Item(
        key=key,
        step_spec=spec,
        initial_requirements=initial,
        relation=relation,
        **fields,
    )


def submission(text):
    return FinishStep(
        step_outcome="completed",
        final_text=text,
        delivery_summary=text[:100],
        milestones=[dict(key="delivery", text=text[:100], evidence_refs=["response"])],
    )


def deliver(repo, run, step, text):
    result = submission(text)
    criteria = json.loads(step["effective_requirements"])["criteria"]
    result.criterion_claims = [
        Claim(id=key, claim="partial", reason="Fixture delivery")
        for key, criterion in criteria.items() if criterion["required"]
    ]
    evidence, assessments = assess(repo.store, run, step, result)
    return repo.deliver(run, step, result, evidence, assessments)


def finish_message(text):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "finish-" + text[:8],
                "name": "finish_step",
                "args": submission(text).model_dump(),
            }
        ],
    )


def structured_reply(args):
    import json
    return AIMessage(content=json.dumps(args, ensure_ascii=False))


async def drive_scheduler(scheduler, first):
    run = first
    for _ in range(100):
        if run is None:
            return
        await scheduler.execute(run)
        run = scheduler.store.claim()
    raise AssertionError('Scheduler did not quiesce')


FIXTURE_MODEL_METADATA = ModelMetadata('test', 'fixture', 65536, 32768)


class PlannerModelStub:
    _artorias_model_metadata = FIXTURE_MODEL_METADATA


class InPlaceRunner:
    """Test double for the workspace owner's prepare/start protocol."""

    def __init__(self, root):
        self.root = root
        self.invocations = []
        self.jobs = {}

    def capabilities(self):
        return {'commands': [], 'live_modes': ['workspace_ro', 'workspace_rw']}

    async def status(self, execution_id):
        return {'execution_status': 'unknown'}

    async def prepare(self, job):
        self.jobs[job.execution_id] = job
        directory = str(self.root)
        return {
            'directory': directory, 'plan_hash': 'test-plan', 'mode': job.request.mode,
            'read_roots': [directory],
            'write_roots': [directory] if job.request.mode == 'workspace_rw' else [],
            'sandbox': {'backend': 'test'}, 'script_sha256': 'test-script-hash',
        }

    async def start(self, execution_id, plan_hash):
        assert plan_hash == 'test-plan'
        request = self.jobs[execution_id].request
        self.invocations.append(request)
        return {'execution_status': 'succeeded', 'stdout_tail': '42'}

    async def cancel(self, execution_id):
        return {'execution_status': 'rejected'}
