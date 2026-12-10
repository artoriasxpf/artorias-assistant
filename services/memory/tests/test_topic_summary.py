import pytest

from artorias_memory_service.memory.session_summary import merge, project


def test_topic_changes_keep_unrelated_topics_and_require_new_evidence():
    prior = merge(None, {'topics': [
        {'topic_id': None, 'title': 'Database deployment', 'overview': 'The rollout is blocked',
         'message_ids': ['old'], 'items': [
             {'item_id': None, 'kind': 'open_question', 'status': 'active',
              'text': 'Which database should we use?', 'message_ids': ['old']},
         ]},
        {'topic_id': None, 'title': 'Workspace', 'overview': 'The folder is shared',
         'message_ids': ['old'], 'items': []},
    ], 'session_constraints': []}, {'old'}, 1)
    database, workspace = prior['topics']
    question, = database['items']
    draft = {'topics': [{
        'topic_id': database['topic_id'], 'title': None, 'overview': None, 'message_ids': [],
        'items': [
            {'item_id': question['item_id'], 'kind': 'open_question', 'status': 'resolved',
             'text': 'Use PostgreSQL', 'message_ids': ['old', 'new']},
            {'item_id': None, 'kind': 'decision', 'status': 'active',
             'text': 'Cloud uses PostgreSQL', 'message_ids': ['new']},
        ],
    }], 'session_constraints': []}
    with pytest.raises(ValueError, match='cite this batch'):
        merge(prior, draft, {'unrelated'}, 2)
    result = merge(prior, draft, {'new'}, 2)
    assert result['topics'][1] == workspace
    assert result['topics'][0]['topic_id'] == database['topic_id']
    assert result['topics'][0]['items'][0]['item_id'] == question['item_id']
    assert result['topics'][0]['items'][0]['status'] == 'resolved'
    assert result['version'] == 2 and result['covered_ordinal'] == 2
    assert project(result, 'PostgreSQL', 1000)['topics'][0]['topic_id'] == database['topic_id']
