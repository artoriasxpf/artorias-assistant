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


class SourceRef(Contract):
    run: Identifier
    step: Identifier | None = None
    version: Identifier | None = None


class Event(Scope):
    event_id: Identifier
    kind: Literal['interaction.completed', 'step.delivered', 'review.resolved']
    ref: SourceRef
    ordinal: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def check_ref(self):
        if self.kind == 'interaction.completed':
            if self.ordinal is None or self.ref.step is not None:
                raise ValueError('interaction.completed requires ordinal and a Run reference')
        elif self.ref.step is None or self.ref.version is None or self.ordinal is not None:
            raise ValueError('Step events require a step and immutable version')
        return self


class Claim(Contract):
    source: Identifier


class SummaryEntry(Contract):
    kind: Literal['topic', 'decision', 'constraint', 'open_question']
    text: Text
    message_ids: list[Identifier] = Field(min_length=1, max_length=8)


class Summary(Contract):
    covered_ordinal: int = Field(ge=1)
    version: int = Field(ge=1)
    entries: list[SummaryEntry] = Field(max_length=20)


class Settle(Scope):
    lease: Identifier
    target: int = Field(ge=1)
    action: Literal['done', 'retry']
    summary: Summary | None = None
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
    entries: list[SummaryEntry] = Field(max_length=20)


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
