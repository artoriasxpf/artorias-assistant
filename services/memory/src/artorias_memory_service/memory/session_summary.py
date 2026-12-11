"""Merge evidenced topic changes and select stored summaries for a prompt."""
import json
from uuid import uuid4

from ..engine.tokenizer import Tokenizer
from .schemas import SummaryDraft, TopicSummary


def merge(previous, draft, message_ids, ordinal):
    if previous and previous.get('schema_version') != 2:
        raise ValueError('Legacy summary requires a rebuild')
    draft = SummaryDraft.model_validate(draft)
    topics = {topic['topic_id']: topic for topic in previous['topics']} if previous else {}
    constraints = previous['session_constraints'] if previous else []

    def evidence(refs, old_refs):
        if not set(refs).intersection(message_ids) or not set(refs) <= message_ids.union(old_refs):
            raise ValueError('Summary change must cite this batch and only known evidence')

    def update_items(items, updates):
        result = {item['item_id']: item for item in items}
        seen = set()
        for update in updates:
            current = result.get(update.item_id) if update.item_id else None
            if update.item_id and (not current or update.item_id in seen):
                raise ValueError('Unknown or repeated summary item ID')
            if current and update.kind != current['kind']:
                raise ValueError('Preserve the item kind and create a separate item for a new decision')
            evidence(update.message_ids, current['message_ids'] if current else [])
            item_id = update.item_id or uuid4().hex
            seen.add(item_id)
            result[item_id] = dict(update.model_dump(), item_id=item_id, updated_ordinal=ordinal)
        return list(result.values())

    seen = set()
    for change in draft.topics:
        current = topics.get(change.topic_id) if change.topic_id else None
        if change.topic_id and (not current or change.topic_id in seen):
            raise ValueError('Unknown or repeated summary topic ID')
        if not current and (not change.title or not change.overview):
            raise ValueError('A new topic requires a title and overview')
        topic_id = change.topic_id or uuid4().hex
        seen.add(topic_id)
        topic = dict(current) if current else {'topic_id': topic_id, 'items': []}
        if change.title is not None or change.overview is not None:
            evidence(change.message_ids, topic.get('message_ids', []))
            topic.update(title=change.title or topic['title'], overview=change.overview or topic['overview'],
                         message_ids=change.message_ids)
        elif change.message_ids:
            raise ValueError('Unexpected topic evidence without a title or overview change')
        if change.items or change.title is not None or change.overview is not None:
            topic['updated_ordinal'] = ordinal
            topic['items'] = update_items(topic['items'], change.items)
            topics[topic_id] = topic
    return TopicSummary(
        schema_version=2, covered_ordinal=ordinal, version=previous['version'] + 1 if previous else 1,
        topics=list(topics.values()), session_constraints=update_items(constraints, draft.session_constraints),
    ).model_dump()


def project(summary, query, budget, *, for_update=False):
    terms = set(Tokenizer().tokenize(query, for_index=True))

    def relevance(text):
        return len(terms.intersection(Tokenizer().tokenize(text, for_index=True)))

    def item_priority(item):
        return (relevance(item['text']), item['status'] in ('active', 'proposed'), item['updated_ordinal'])

    def topic_priority(topic):
        item_match = max((relevance(item['text']) for item in topic['items']), default=0)
        return relevance(topic['title'] + ' ' + topic['overview']) + item_match, topic['updated_ordinal']

    def available(items):
        return (item for item in items if for_update or item['status'] != 'superseded')

    result = dict(summary, topics=[], session_constraints=[])

    def add(items, value):
        items.append(value)
        if len(json.dumps(result, ensure_ascii=False)) > budget:
            items.pop()
            return False
        return True

    for item in sorted(available(summary['session_constraints']), key=item_priority, reverse=True):
        add(result['session_constraints'], item)
    selected = []
    for topic in sorted(summary['topics'], key=topic_priority, reverse=True):
        projected = dict(topic, items=[])
        if add(result['topics'], projected):
            selected.append((topic, projected))
            items = sorted(available(topic['items']), key=item_priority, reverse=True)
            for item in items[:2]:
                add(projected['items'], item)
    for topic, projected in selected:
        seen = {item['item_id'] for item in projected['items']}
        for item in sorted(available(topic['items']), key=item_priority, reverse=True):
            if item['item_id'] not in seen:
                add(projected['items'], item)
    return result
