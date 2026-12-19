"""Versioned CUR wire contracts. The decision model never supplies authority."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

VERSION = 1
ActionType = Literal['open','list_surfaces','observe','click','type_text','select','scroll','wait','close','download','upload','capture']
Mode = Literal['dom','hybrid','visual','temporal']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class BrowserSurface(Strict):
    kind: Literal['browser'] = Field(default='browser', description='Required surface discriminator in a delegation request. Set to browser for a web page.')
    url: str = Field(min_length=1,max_length=2048,description='Required starting page URL. Its exact origin also bounds later navigation.')


class DesktopSurface(Strict):
    kind: Literal['desktop'] = Field(description='Required surface discriminator. Set to desktop only with a runtime that supports desktop control.')
    app_id: str = Field(min_length=1,max_length=200,description='Required application identifier for a desktop surface. The current local CUR does not support desktop requests.')


Surface = Annotated[BrowserSurface | DesktopSurface, Field(discriminator='kind')]


class DelegateRequest(Strict):
    surface: Surface = Field(description='Required surface and starting resource. Use a browser surface with the current local CUR.')
    goal: str = Field(min_length=1,max_length=4000,description='Required goal for this surface. State the outcome CUR should achieve and any limits on the task.')
    success_criteria: list[Annotated[str,Field(min_length=1,max_length=500)]] = Field(min_length=1,max_length=8,description='Required list of observable checks CUR should report before claiming candidate completion.')
    upload_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative paths to existing input files. Required to let CUR upload files.')
    download_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative destinations for new files. Required to let CUR download files.')
    capture_paths: list[Annotated[str,Field(min_length=1,max_length=512)]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative destinations for new screenshots. Required to publish screenshots. Visual observation needs no path.')

    def available_actions(self, driver_actions: list[ActionType]) -> list[ActionType]:
        file_paths = {'upload': self.upload_paths, 'download': self.download_paths, 'capture': self.capture_paths}
        return [action for action in driver_actions if action not in file_paths or file_paths[action]]

    @model_validator(mode='after')
    def check(self):
        for paths in (self.upload_paths, self.download_paths, self.capture_paths):
            for path in paths:
                if ':' in path or path.startswith('/') or '\\' in path or '\x00' in path or '..' in path.split('/') or path in ('.',''):
                    raise ValueError('Use workspace-relative file paths')
        return self


class LegacyDelegateRequest(DelegateRequest):
    """Preserve the scope of jobs already approved and stored before this change."""

    allowed_actions: list[ActionType]

    def available_actions(self, driver_actions: list[ActionType]) -> list[ActionType]:
        return [action for action in super().available_actions(driver_actions) if action in self.allowed_actions]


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
    request: DelegateRequest | LegacyDelegateRequest
    limits: Limits = Field(default_factory=Limits)
    upload_hashes: dict[str,str] = Field(default_factory=dict)
    authorization_ref: str = ''


class ElementTarget(Strict):
    kind: Literal['element'] = Field(description='Required target discriminator. Set to element when using an observed element reference.')
    element_ref: str = Field(pattern=r'^e[1-9][0-9]*$',description='Required element reference from latest observation.')


class PointTarget(Strict):
    kind: Literal['point'] = Field(description='Required target discriminator for coordinate clicks. Use only for click when capabilities.coordinate_click is true and the latest observation includes a viewport screenshot.')
    x: int = Field(ge=0,le=1000,description='Required horizontal coordinate normalized to 0..1000 in the latest full viewport screenshot.')
    y: int = Field(ge=0,le=1000,description='Required vertical coordinate normalized to 0..1000 in the latest full viewport screenshot.')


Target = Annotated[ElementTarget | PointTarget, Field(discriminator='kind')]


class Action(Strict):
    type: ActionType = Field(description='Required action name. Choose one action listed in the available_actions provided by CUR.')
    surface_id: str | None = Field(default=None,max_length=80,description='Current tab/window ID; required except open and list_surfaces.')
    observation_id: str | None = Field(default=None,max_length=80,description='Required for click, type_text, select, scroll, capture, upload and download. Copy the latest observation_id from this surface.')
    target: Target | None = Field(default=None,description='Required for click, type_text, select, download or upload. Use an element from the latest observation. Point targets are supported only for click when the driver advertises coordinate_click.')
    url: str | None = Field(default=None,max_length=2048,description='Required only for open, same approved origin.')
    value: str | None = Field(default=None,max_length=8000,description='Required input for type_text or exact option for select. Optional visible text to check once after wait.')
    duration_ms: int | None = Field(default=None,strict=True,ge=100,le=10000,description='Optional for wait only. Delay in milliseconds before observing again. Defaults to 250.')
    amount: int | None = Field(default=None,ge=-1200,le=1200,description='Required only for scroll. Signed vertical pixels, positive down and negative up.')
    path: str | None = Field(default=None,max_length=512,description='Required for upload, download or capture. Copy one exact path from the matching delegation path list.')
    mode: Mode | None = Field(default=None,description='Optional for observe only. Omit for DOM observation. Choose a visual mode only when advertised by the driver.')
    @model_validator(mode='after')
    def shape(self):
        allowed = {'open':{'url'},'list_surfaces':set(),'observe':{'surface_id','mode'},
                   'click':{'surface_id','observation_id','target'},'type_text':{'surface_id','observation_id','target','value'},
                   'select':{'surface_id','observation_id','target','value'},'scroll':{'surface_id','observation_id','amount'},
                   'wait':{'surface_id','value','duration_ms'},'close':{'surface_id'},
                   'capture':{'surface_id','observation_id','path'},'upload':{'surface_id','observation_id','target','path'},'download':{'surface_id','observation_id','target','path'}}[self.type]
        supplied = {k for k,v in self.model_dump().items() if k!='type' and v is not None}
        optional = {'value','duration_ms'} if self.type=='wait' else {'mode'}
        issues = [
            {'type': 'missing', 'loc': (field,), 'input': None}
            for field in sorted(allowed - optional - supplied)
        ]
        issues.extend(
            {'type': 'extra_forbidden', 'loc': (field,), 'input': None}
            for field in sorted(supplied - allowed)
        )
        if isinstance(self.target, PointTarget) and self.type != 'click' and 'target' in allowed:
            issues.append({'type': 'value_error', 'loc': ('target',), 'input': None,
                           'ctx': {'error': ValueError('Only click supports visual coordinates')}})
        if issues:
            raise ValidationError.from_exception_data('Action', issues)
        return self


class Assessment(Strict):
    status: Literal['achieved','partial','failed','unexpected','uncertain'] = Field(description='Required observed outcome relative to the original intent. Use uncertain if evidence is inconclusive.')
    conclusion: str = Field(min_length=1,max_length=500,description='Required brief result based on observation or receipt. Omit secrets, input values and verbatim surface text.')


class BoundAssessment(Assessment):
    action_id: str = Field(description='Action identifier attached by CUR to the evaluation.')


class Decision(Strict):
    assessment: Assessment | None = Field(default=None,description='Required before a non-wait action or final decision when pending_action_id is present. Give status and conclusion. CUR binds the action ID. Omit while waiting for more evidence or when nothing is pending.')
    kind: Literal['act','done','blocked','handoff'] = Field(description='Required decision kind. Act once, report candidate completion, explain a block or request handoff.')
    action: Action | None = Field(default=None,description='Required for kind=act. Omit for done, blocked or handoff.')
    reason: str = Field(min_length=1,max_length=1000,description='Required short user-facing summary of the intended action and target, e.g. Click the search box. For control decisions, summarize the outcome or blocker. Omit entered values, secrets and verbatim page text.')
    facts: list[Annotated[str,Field(max_length=500)]] = Field(default_factory=list,max_length=12,description='Optional observed facts supporting kind=done. Omit when there are no facts to report.')
    @model_validator(mode='after')
    def shape(self):
        if self.kind == 'act' and self.action is None:
            raise ValidationError.from_exception_data('Decision', [
                {'type': 'missing', 'loc': ('action',), 'input': None},
            ])
        if self.kind != 'act' and self.action is not None:
            raise ValidationError.from_exception_data('Decision', [
                {'type': 'extra_forbidden', 'loc': ('action',), 'input': None},
            ])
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
    coordinate_click: bool = Field(default=False, description='Optional driver capability. True enables point clicks on the latest visual observation.')
