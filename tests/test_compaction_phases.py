import json
from langchain_core.messages import convert_to_messages
from artorias_runtime.context import ContextSection, render_message
from artorias_runtime.context.archetypes import head_tail
from artorias_runtime.context.budget import Reduction, ReductionPriority as P, budget_options
from artorias_runtime.context.planning import planning_options
from artorias_runtime.context.projection import fit_messages, snapshot_reductions


def test_phase_order_and_required():
    reductions = [Reduction(str(p), p, lambda data, p=p, phase=phase: [*data, (p, phase)], phase=phase)
                  for phase in (2, 1) for p in P]
    result = list(budget_options([], reductions))[-1][0]
    assert result == [(p, phase) for p in range(5, 0, -1) for phase in (1, 2)]


def test_head_tail_and_shell():
    text = '甲'*500 + '中'*401 + '乙'*300
    row = dict(message_ref='a', content=text)
    assert head_tail(dict(row, content=text[:-1]))['content'] == text[:-1]
    options = list(budget_options({'source_messages': [row]}, snapshot_reductions({'source_messages': [row]})))
    mid, end = [v['source_messages'][0] for v, _ in options[1:]]
    assert mid['content'].startswith(text[:500]) and mid['content'].endswith(text[-300:])
    assert '401 字符' in mid['content'] and 'read_interaction' in mid['content']
    assert mid['next_offset'] == 500 and mid['total_chars'] == 1201
    assert end['content'] == '' and end['next_offset'] == 0 and end['message_ref'] == 'a'
    assert row['content'] == text


def test_summary_is_identical_in_planning_and_chat():
    topics = [dict(topic_id=str(i), updated_ordinal=i, items=[dict(message_ids=['a','b'], text='X'*500)],
                   message_ids=['a']) for i in (2, 1)]
    summary = dict(topics=topics, session_constraints=[])
    plan = dict(input='now', candidates=[], recent=[], session_summary=summary)
    options = list(planning_options(plan, {}))
    skeleton = options[2][0]['session_summary']
    assert options[3][0]['session_summary']['topics'][0]['topic_id'] == '2'
    assert skeleton['topics'][0]['message_ids'] == ['a','b']
    section = ContextSection('session_summary', 'memory', 'History ' + json.dumps(summary),
                             wire_name='artorias_session_summary', priority=P.SUMMARY, group='session_summary')
    messages = convert_to_messages([render_message(section)])
    fitted, _ = fit_messages(messages, [section], lambda rows: rows[0].content.count('items_omitted') == 2)
    assert json.loads(fitted[0].content.split('History ')[1]) == skeleton
    assert len(topics[0]['items']) == 1
