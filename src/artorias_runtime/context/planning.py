"""Section selection for a planning request, including legacy fallback windows."""
from . import ContextEnvelope, ContextSection, render
from .agent import data_section
from .budget import ReductionPriority, Reduction, budget_options
from artorias_runtime.tasks.attempts import attempt_overview
from artorias_runtime.integrations.memory.history import history_message
from artorias_runtime.integrations.memory.summary import session_history


async def planning_context(store, memory, run, candidates):
    context = await session_history(store, memory, run, fallback_turns=3)
    payload = {'input': context.current_request, 'recent': [history_message(row) for row in context.recent],
               'candidates': candidates}
    if run.get('conversation_handoff'):
        handoff = run['conversation_handoff']
        payload['confirmed_handoff'] = {key: handoff[key] for key in ('request', 'sources')}
        if 'workspace_environment' in handoff:
            payload['workspace_environment'] = handoff['workspace_environment']
    if context.summary:
        payload['session_summary'] = context.summary
        payload['session_summary_guidance'] = 'Historical context only. Follow the latest user request.'
    return payload


def planning_options(payload, preferences):
    if preferences:
        payload = dict(payload, user_preferences=preferences)

    reductions = []
    preview_fields = {'previous_attempt', 'summary', 'progress', 'recent_steps'}
    def candidate_refs(data):
        reduced = []
        for row in data['candidates']:
            item = {key: value for key, value in row.items() if key not in preview_fields}
            attempt = row.get('previous_attempt') or {}
            if 'steps' in attempt:
                item['previous_attempt'] = attempt_overview(attempt)
            elif attempt:
                item['previous_attempt'] = attempt
            reduced.append(item)
        return {**data, 'candidates': reduced}

    if any(preview_fields.intersection(candidate) for candidate in payload['candidates']):
        reductions.append(Reduction('candidate_previews', ReductionPriority.PREVIEW, candidate_refs,
                                    tuple(row['id'] for row in payload['candidates'])))
    if preferences:
        reductions.append(Reduction('user_preferences', ReductionPriority.OPTIONAL_GUIDANCE,
                                    lambda data: {k: v for k, v in data.items() if k != 'user_preferences'}))
    for run_id in dict.fromkeys(row['run_id'] for row in payload['recent']):
        reductions.append(Reduction('recent', ReductionPriority.RECENT, lambda data, run_id=run_id: {
            **data, 'recent': [row for row in data['recent'] if row['run_id'] != run_id],
        }))
    if 'session_summary' in payload:
        reductions.append(Reduction('session_summary', ReductionPriority.SUMMARY, lambda data: {
            k: v for k, v in data.items() if k not in ('session_summary', 'session_summary_guidance')
        }))
    yield from budget_options(payload, reductions)


def planner_messages(instructions, data, feedback=None):
    payload = dict(data)
    sections = [ContextSection('planner_rules', 'instructions', instructions)]
    if 'workspace_environment' in payload:
        sections.append(data_section('workspace', payload.pop('workspace_environment')))
    if feedback is not None:
        sections.append(ContextSection(
            'planner_validation', 'state', feedback,
            wire_name='artorias_planner_validation',
        ))
    sections.append(ContextSection('planner_request', 'request', payload, role='user', json_content=True))
    return render(ContextEnvelope('planner', sections))
