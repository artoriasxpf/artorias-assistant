"""Section selection for a planning request, including legacy fallback windows."""
from . import ContextEnvelope, ContextSection, render
from .agent import data_section
from .budget import ReductionPriority, Reduction, budget_options
from .archetypes import head_tail, skeleton_task, task_shell, summary_steps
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
    refs = tuple(row['id'] for row in payload['candidates'])
    for phase, operation in enumerate((skeleton_task, task_shell), 1):
        reductions.append(Reduction('candidate_previews', ReductionPriority.PREVIEW,
            lambda data, op=operation: dict(data, candidates=[op(row) for row in data['candidates']]), refs, phase))
    reductions.append(Reduction('recent', ReductionPriority.RECENT,
        lambda data: dict(data, recent=[head_tail(row) for row in data['recent']])))
    if preferences:
        reductions.append(Reduction('user_preferences', ReductionPriority.OPTIONAL_GUIDANCE,
                                    lambda data: {k: v for k, v in data.items() if k != 'user_preferences'}, phase=2))
    for run_id in dict.fromkeys(row['run_id'] for row in payload['recent']):
        reductions.append(Reduction('recent', ReductionPriority.RECENT, lambda data, run_id=run_id: {
            **data, 'recent': [row for row in data['recent'] if row['run_id'] != run_id],
        }, phase=2))
    if 'session_summary' in payload:
        for step in summary_steps(payload['session_summary']):
            reductions.append(Reduction(step.section, step.priority,
                lambda data, op=step.apply: dict(data, session_summary=op(data['session_summary'])), phase=step.phase))
        reductions.append(Reduction('session_summary', ReductionPriority.SUMMARY, lambda data: {
            k: v for k, v in data.items() if k not in ('session_summary', 'session_summary_guidance')
        }, phase=2))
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
