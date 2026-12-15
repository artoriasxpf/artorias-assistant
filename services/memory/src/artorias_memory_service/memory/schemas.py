from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Text = Annotated[str, Field(min_length=1, max_length=1500)]


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Scope(Contract):
    source: Identifier
    owner: Identifier
    session: Identifier

    def key(self):
        return self.source, self.owner, self.session


class SummaryRead(Scope):
    query: str | None = Field(default=None, max_length=4000)


class SummaryPage(Scope):
    offset: int = Field(default=0, ge=0, le=2**31-1)
    limit: int = Field(default=20, ge=1, le=50)


class SourceRef(Contract):
    run: Identifier
    step: Identifier | None = None
    version: Identifier | None = None


class Event(Scope):
    event_id: Identifier
    kind: Literal['interaction.completed', 'summary.rebuild', 'step.delivered', 'review.resolved']
    ref: SourceRef
    ordinal: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def check_ref(self):
        if self.kind in ('interaction.completed', 'summary.rebuild'):
            if self.ordinal is None or self.ref.step is not None:
                raise ValueError('Summary scheduling requires an ordinal and a Run reference')
        elif self.ref.step is None or self.ref.version is None or self.ordinal is not None:
            raise ValueError('Step events require a step and immutable version')
        return self


class Claim(Contract):
    source: Identifier


class SummaryEntry(Contract):
    kind: Literal['topic', 'decision', 'constraint', 'open_question']
    text: Text
    message_ids: list[Identifier] = Field(min_length=1, max_length=8)


ItemKind = Literal['proposal', 'decision', 'constraint', 'open_question']
ItemStatus = Literal['proposed', 'active', 'resolved', 'superseded']
Evidence = Annotated[list[Identifier], Field(min_length=1, max_length=8)]


class ItemChange(Contract):
    item_id: Identifier | None = Field(description='Existing item ID in this scope, or null to create an item.')
    text: Text = Field(description='State the content and its scope, including exceptions or the resolution when relevant.')
    message_ids: Evidence = Field(description='Cite supporting messages. At least one citation must come from this batch.')


class ProposalChange(ItemChange):
    kind: Literal['proposal']
    status: Literal['proposed', 'resolved', 'superseded']


class DecisionChange(ItemChange):
    kind: Literal['decision']
    status: Literal['active', 'superseded']


class ConstraintChange(ItemChange):
    kind: Literal['constraint']
    status: Literal['active', 'superseded']


class QuestionChange(ItemChange):
    kind: Literal['open_question']
    status: Literal['active', 'resolved', 'superseded']


ItemUpdate = ProposalChange | DecisionChange | ConstraintChange | QuestionChange


class TopicUpdate(Contract):
    merge_topic_ids: list[Identifier] = Field(default_factory=list, max_length=16,
        description='Optional other visible topic IDs absorbed into an existing target. Empty unless merging.')
    topic_id: Identifier | None = Field(description='Existing topic ID, or null for a distinct new topic.')
    title: Annotated[str, Field(min_length=1, max_length=180)] | None = Field(
        description='Required for a new topic. For an existing topic, null keeps its title.')
    overview: Text | None = Field(description='Required for a new topic. For an existing topic, null keeps its overview.')
    message_ids: Annotated[list[Identifier], Field(max_length=8)] = Field(
        description='Citations for a new or revised title or overview. Supply an empty list when neither changes.')
    items: list[ItemUpdate] = Field(max_length=24, description='Only new or changed items. Unlisted items are kept.')


class SummaryItem(Contract):
    item_id: Identifier
    kind: ItemKind
    status: ItemStatus
    text: Text
    message_ids: Evidence
    updated_ordinal: int = Field(ge=1)


class SummaryTopic(Contract):
    topic_id: Identifier
    title: Annotated[str, Field(min_length=1, max_length=180)]
    overview: Text
    message_ids: list[Identifier] = Field(min_length=1)
    started_at: str | None = None
    updated_at: str | None = None
    created_ordinal: int | None = Field(default=None, ge=1)
    updated_ordinal: int = Field(ge=1)
    items: list[SummaryItem]


class TopicSummary(Contract):
    schema_version: Literal[2]
    covered_ordinal: int = Field(ge=1)
    version: int = Field(ge=1)
    topics: list[SummaryTopic]
    session_constraints: list[SummaryItem]


class LegacySummary(Contract):
    covered_ordinal: int = Field(ge=1)
    version: int = Field(ge=1)
    entries: list[SummaryEntry] = Field(max_length=20)


class Settle(Scope):
    lease: Identifier
    target: int = Field(ge=1)
    action: Literal['done', 'retry']
    summary: TopicSummary | LegacySummary | None = None
    more: bool = False

    @model_validator(mode='after')
    def check_summary(self):
        if self.action == 'retry' and (self.summary or self.more):
            raise ValueError('Retry cannot publish summary or continuation')
        if self.more and not self.summary:
            raise ValueError('Continuation requires cursor progress')
        if self.summary and self.summary.covered_ordinal > self.target:
            raise ValueError('Summary cannot advance beyond the leased target')
        return self


class UserScope(Contract):
    source: Identifier
    owner: Identifier

    def key(self):
        return self.source, self.owner


class PreferenceCommand(UserScope):
    request_id: Identifier
    source_order: int = Field(ge=1)
    expected_version: int = Field(ge=0)
    action: Literal['remember', 'correct', 'forget', 'set_language']
    name: Literal['language', 'tone', 'verbosity', 'format']
    value: str | None = Field(default=None, min_length=1, max_length=300)

    @model_validator(mode='after')
    def check_value(self):
        if self.action == 'set_language' and self.name != 'language':
            raise ValueError('Set language requires the language preference')
        if self.action == 'forget':
            if self.value is not None:
                raise ValueError('Forget requires no value')
        elif not self.value or not self.value.strip():
            raise ValueError('Remember and correct require a preference value')
        return self


class SummaryDraft(Contract):
    topics: list[TopicUpdate] = Field(max_length=16, description='Only affected conversation topics.')
    session_constraints: list[ConstraintChange] = Field(
        max_length=16, description='Only changed constraints explicitly applicable to the entire session.')


class MemorySearch(Scope):
    query: str = Field(min_length=1, max_length=256)
    limit: int = Field(default=10, ge=1, le=24)
    kinds: list[Literal['summary', 'preference']] = Field(
        default_factory=lambda: ['summary', 'preference'], min_length=1, max_length=2,
    )

    @model_validator(mode='after')
    def check_search(self):
        if not self.query.strip() or not self.kinds:
            raise ValueError('Search needs a non-blank query and at least one kind')
        return self


class TopicEdit(Scope):
    ack_only: bool = False
    version: int = Field(ge=1)
    action: Literal['edit_topic', 'merge_topic', 'delete_topic', 'edit_item', 'delete_item']
    topic_id: Identifier
    source_id: Identifier | None = None
    item_id: Identifier | None = None
    title: str | None = Field(default=None, min_length=1, max_length=180)
    overview: Text | None = None
    text: Text | None = None
