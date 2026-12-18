"""Versioned CUR wire contracts. The decision model never supplies authority."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

VERSION = 1
ActionType = Literal['open','list_surfaces','observe','click','type_text','select','scroll','wait','close','download','upload','capture']
Mode = Literal['dom','hybrid','visual','temporal']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class BrowserSurface(Strict):
    kind: Literal['browser'] = 'browser'
    url: str = Field(min_length=1,max_length=2048,description='Required starting URL, limited to its exact approved origin.')


class DesktopSurface(Strict):
    kind: Literal['desktop']
    app_id: str = Field(min_length=1,max_length=200,description='Required application identity; desktop support is future capability.')


Surface = Annotated[BrowserSurface | DesktopSurface, Field(discriminator='kind')]


class DelegateRequest(Strict):
    surface: Surface = Field(description='Required target environment and initial resource.')
    goal: str = Field(min_length=1,max_length=4000,description='Required bounded business goal for this single surface. No arbitrary scripts.')
    success_criteria: list[Annotated[str,Field(min_length=1,max_length=500)]] = Field(min_length=1,max_length=8,description='Required observable success conditions.')
    allowed_actions: list[ActionType] = Field(default_factory=lambda:['open','list_surfaces','observe','scroll','wait'],
        min_length=1,max_length=11,description='Allowed actions for this delegation; default read-only navigation and observation. Select only necessary actions.')
    upload_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Exact authorized workspace-relative existing upload files; empty disallows upload.')
    download_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Exact authorized workspace-relative new download paths; empty disallows download.')
    capture_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Exact approved output paths for explicit screenshot publication.')
    @model_validator(mode='after')
    def check(self):
        if len(set(self.allowed_actions)) != len(self.allowed_actions):
            raise ValueError('Duplicate action')
        for paths,action in ((self.upload_paths,'upload'),(self.download_paths,'download'),(self.capture_paths,'capture')):
            if bool(paths) != (action in self.allowed_actions):
                raise ValueError(f'{action} requires exact file paths and action permission')
            for path in paths:
                if ':' in path or path.startswith('/') or '\\' in path or '\x00' in path or '..' in path.split('/') or path in ('.',''):
                    raise ValueError('Use workspace-relative file paths')
        return self


class Limits(Strict):
    decisions: int = Field(default=16,ge=1,le=40)
    actions: int = Field(default=12,ge=1,le=30)
    media_bytes: int = Field(default=8_000_000,ge=0,le=32_000_000)


class Delegation(Strict):
    version: Literal[1] = VERSION
    delegation_id: str
    owner: str
    session_id: str
    run_id: str
    task_id: str
    unit_id: str
    step_key: str
    call_id: str
    device_id: str
    workspace_id: str
    expires_at: int
    request: DelegateRequest
    limits: Limits = Field(default_factory=Limits)
    upload_hashes: dict[str,str] = Field(default_factory=dict)
    authorization_ref: str = ''


class ElementTarget(Strict):
    kind: Literal['element']
    element_ref: str = Field(pattern=r'^e[1-9][0-9]*$',description='Required element reference from latest observation.')


class PointTarget(Strict):
    kind: Literal['point']
    x: int = Field(ge=0,le=1000,description='Horizontal coordinate normalized to 0..1000 in the latest full viewport screenshot.')
    y: int = Field(ge=0,le=1000,description='Vertical coordinate normalized to 0..1000 in the latest full viewport screenshot.')


Target = Annotated[ElementTarget | PointTarget, Field(discriminator='kind')]


class Action(Strict):
    type: ActionType = Field(description='Exactly one permitted action.')
    surface_id: str | None = Field(default=None,max_length=80,description='Current tab/window ID; required except open and list_surfaces.')
    observation_id: str | None = Field(default=None,max_length=80,description='Latest observation ID required for inputs.')
    target: Target | None = Field(default=None,description='Required for click, type_text, select, download or upload. Coordinates supported only for click.')
    url: str | None = Field(default=None,max_length=2048,description='Required only for open, same approved origin.')
    value: str | None = Field(default=None,max_length=8000,description='Required for type_text/select; contains text for wait.')
    amount: int | None = Field(default=None,ge=-1200,le=1200,description='Required signed scroll pixels for scroll.')
    path: str | None = Field(default=None,max_length=512,description='Required exact approved file path for upload/download.')
    mode: Mode | None = Field(default=None,description='Optional observation mode, for observe only.')
    @model_validator(mode='after')
    def shape(self):
        allowed = {'open':{'url'},'list_surfaces':set(),'observe':{'surface_id','mode'},
                   'click':{'surface_id','observation_id','target'},'type_text':{'surface_id','observation_id','target','value'},
                   'select':{'surface_id','observation_id','target','value'},'scroll':{'surface_id','observation_id','amount'},
                   'wait':{'surface_id','value'},'close':{'surface_id'},
                   'capture':{'surface_id','observation_id','path'},'upload':{'surface_id','observation_id','target','path'},'download':{'surface_id','observation_id','target','path'}}[self.type]
        supplied = {k for k,v in self.model_dump().items() if k!='type' and v is not None}
        if not (allowed-{'mode'} <= supplied <= allowed):
            raise ValueError('Unexpected or missing action fields')
        if isinstance(self.target,PointTarget) and self.type!='click':
            raise ValueError('Only click supports visual coordinates')
        return self


class Decision(Strict):
    kind: Literal['act','done','blocked','handoff'] = Field(description='Act once, report candidate completion, block, or hand control to user.')
    action: Action | None = Field(default=None,description='Exactly one action for act; absent otherwise.')
    reason: str = Field(min_length=1,max_length=1000,description='Brief reason or expected effect. Not a grant.')
    facts: list[Annotated[str,Field(max_length=500)]] = Field(default_factory=list,max_length=12,description='Candidate facts for completion; not verified facts.')
    @model_validator(mode='after')
    def shape(self):
        if (self.kind=='act') != (self.action is not None):
            raise ValueError('Act requires exactly one action; control decisions forbid action')
        return self


class Observation(Strict):
    observation_id: str
    surface_id: str
    epoch: int
    url: str
    title: str = ''
    text: str = ''
    elements: list[dict] = Field(default_factory=list,max_length=100)
    media_refs: list[str] = Field(default_factory=list,max_length=4)
    media_timestamps_ms: list[int] = Field(default_factory=list,max_length=4)


class Receipt(Strict):
    action_id: str
    execution: Literal['not_executed','returned','unknown']
    effect: Literal['pending','verified','unknown'] = 'pending'
    observation: Observation | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    detail: str = ''


class CurResult(Strict):
    status: Literal['candidate_done','blocked','failed','cancelled','needs_reconciliation']
    reason: str
    facts: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    artifact_ids: list[str] = Field(default_factory=list)
    decisions: int = 0
    actions: int = 0
    media_bytes: int = 0


class Capabilities(Strict):
    version: Literal[1] = VERSION
    surfaces: list[Literal['browser','desktop']]
    actions: list[ActionType]
    modes: list[Mode]
