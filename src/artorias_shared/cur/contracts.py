"""Versioned CUR wire contracts. The decision model never supplies authority."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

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


class ComputerScope(Strict):
    surface: Surface = Field(description='Required surface and starting resource. Use a browser surface with the current local CUR.')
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


class DelegateRequest(ComputerScope):
    goal: str = Field(min_length=1,max_length=4000,description='Required goal for this surface. State the outcome CUR should achieve and any limits on the task.')
    success_criteria: list[Annotated[str,Field(min_length=1,max_length=1000)]] = Field(min_length=1,max_length=8,description='Required list of observable checks CUR should report before claiming candidate completion.')


class LegacyDelegateRequest(DelegateRequest):
    """Preserve the scope of jobs already approved and stored before this change."""

    allowed_actions: list[ActionType]

    def available_actions(self, driver_actions: list[ActionType]) -> list[ActionType]:
        return [action for action in super().available_actions(driver_actions) if action in self.allowed_actions]


class Limits(Strict):
    decisions: int = Field(default=256,ge=1)
    # Optional caps only for pre-upgrade, already approved jobs.
    actions: int | None = Field(default=None,ge=1)
    media_bytes: int | None = Field(default=None,ge=0)


class Delegation(Strict):
    version: Literal[1] = VERSION
    dispatch: Literal['legacy_tool','execution_unit'] = 'legacy_tool'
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
    expires_at: int | None
    request: DelegateRequest | LegacyDelegateRequest
    limits: Limits = Field(default_factory=Limits)
    upload_hashes: dict[str,str] = Field(default_factory=dict)
    authorization_ref: str = ''
    dependencies: list[dict] = Field(default_factory=list)


class ElementTarget(Strict):
    kind: Literal['element'] = Field(description='Required target discriminator. Set to element when using an observed element reference.')
    element_ref: str = Field(pattern=r'^e[1-9][0-9]*$',description='Required element reference from latest observation.')


class PointTarget(Strict):
    kind: Literal['point'] = Field(description='Required target discriminator for coordinate clicks. Use only for click when capabilities.coordinate_click is true and the latest observation includes a viewport screenshot.')
    x: int = Field(ge=0,le=1000,description='Required horizontal coordinate normalized to 0..1000 in the latest full viewport screenshot.')
    y: int = Field(ge=0,le=1000,description='Required vertical coordinate normalized to 0..1000 in the latest full viewport screenshot.')


Target = Annotated[ElementTarget | PointTarget, Field(discriminator='kind')]


class SurfaceAction(Strict):
    surface_id: str = Field(min_length=1,max_length=80,description='Required current tab or window ID from observation or list_surfaces.')


class ObservedAction(SurfaceAction):
    observation_id: str = Field(min_length=1,max_length=80,description='Required latest observation ID for this surface. Never reuse an older ID.')


class Open(Strict):
    type: Literal['open'] = Field(description='Required. Open a page and observe it.')
    url: str = Field(min_length=1,max_length=2048,description='Required full URL on the approved origin. Start with surface.url.')


class ListSurfaces(Strict):
    type: Literal['list_surfaces'] = Field(description='Required. List available tabs or windows to find their IDs.')


class Observe(SurfaceAction):
    type: Literal['observe'] = Field(description='Required. Get a fresh snapshot before choosing a target.')
    mode: Mode | None = Field(default=None,description='Optional observation mode from capabilities.modes. Omit for the default observation.')


class Close(SurfaceAction):
    type: Literal['close'] = Field(description='Required. Close the chosen surface.')


class Wait(SurfaceAction):
    type: Literal['wait'] = Field(description='Required. Wait and sample again without replacing the pending action.')
    duration_ms: int | None = Field(default=None,strict=True,ge=100,le=10000,description='Optional delay in milliseconds before sampling. Defaults to 250.')
    value: str | None = Field(default=None,max_length=8000,description='Optional visible text to check after the delay.')


class Scroll(ObservedAction):
    type: Literal['scroll'] = Field(description='Required. Scroll the observed surface vertically.')
    amount: int = Field(ge=-1200,le=1200,strict=True,description='Required signed distance in pixels. Positive scrolls down.')


class Click(ObservedAction):
    type: Literal['click'] = Field(description='Required. Click one current target.')
    target: Target = Field(description='Required observed element or a point on the latest screenshot when coordinate clicks are available.')


class ElementAction(ObservedAction):
    target: ElementTarget = Field(description='Required element reference from the latest observation on this surface.')


class InputAction(ElementAction):
    type: Literal['type_text','select'] = Field(description='Required. Fill a text field or choose a native select option.')
    value: str = Field(max_length=8000,description='Required ordinary text for type_text or exact observed option value for select.')


class Transfer(ElementAction):
    type: Literal['upload','download'] = Field(description='Required. Use a file input to upload or a download link to save a file.')
    path: str = Field(min_length=1,max_length=512,description='Required exact path from upload_paths for upload or download_paths for download.')


class Capture(ObservedAction):
    type: Literal['capture'] = Field(description='Required. Publish an explicit screenshot of the observed surface.')
    path: str = Field(min_length=1,max_length=512,description='Required new workspace file from capture_paths.')


ActionSpec = Annotated[Open | ListSurfaces | Observe | Close | Wait | Scroll | Click |
                       InputAction | Transfer | Capture, Field(discriminator='type')]
_action_adapter = TypeAdapter(ActionSpec)


class Action:
    """Compatibility constructor for callers using Action(**fields) or model_validate."""
    def __new__(cls, **fields):
        return _action_adapter.validate_python(fields)

    model_validate = staticmethod(_action_adapter.validate_python)
    model_json_schema = staticmethod(_action_adapter.json_schema)


class Assessment(Strict):
    status: Literal['achieved','partial','failed','unexpected','uncertain'] = Field(description='Required observed outcome relative to the original intent. Use uncertain if evidence is inconclusive.')
    conclusion: str = Field(min_length=1,max_length=500,description='Required brief result based on observation or receipt. Omit secrets, input values and verbatim surface text.')


class BoundAssessment(Assessment):
    action_id: str = Field(description='Action identifier attached by CUR to the evaluation.')


class Decision(Strict):
    assessment: Assessment | None = Field(default=None,description='Required before a non-wait action or final decision when pending_action_id is present. Give status and conclusion. CUR binds the action ID. Omit while waiting for more evidence or when nothing is pending.')
    kind: Literal['act','done','blocked','handoff'] = Field(description='Required decision kind. Act once, report candidate completion, explain a block or request handoff.')
    action: ActionSpec | None = Field(default=None,description='Required for kind=act. Omit for done, blocked or handoff.')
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


def decision_schema(actions, modes, *, points=False):
    """Project the same discriminated validators onto the current driver's capabilities."""
    schema = Decision.model_json_schema()
    defs = schema['$defs']
    union = schema['properties']['action']['anyOf'][0]
    mapping = union['discriminator']['mapping']
    enabled = {key: ref for key, ref in mapping.items() if key in actions}
    union['discriminator']['mapping'] = enabled
    union['oneOf'] = [item for item in union['oneOf'] if item['$ref'] in enabled.values()]
    for ref in set(mapping.values()):
        name = ref.split('/')[-1]
        if ref not in enabled.values():
            del defs[name]
            continue
        props = defs[name]['properties']
        if 'enum' in props['type']:
            props['type']['enum'] = [tag for tag in props['type']['enum'] if tag in enabled]
        if name == 'Observe':
            if modes:
                props['mode']['anyOf'][0]['enum'] = list(modes)
            else:
                del props['mode']
        if name == 'Click' and not points:
            props['target'] = {'$ref':'#/$defs/ElementTarget', 'description':'Required current element.'}
    if not points or 'click' not in enabled:
        defs.pop('PointTarget', None)
    if not enabled:
        schema['properties'].pop('action')
        schema['properties']['kind']['enum'].remove('act')
    return schema
