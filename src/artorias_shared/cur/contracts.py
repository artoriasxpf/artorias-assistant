"""Versioned CUR wire contracts. The decision model never supplies authority."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

VERSION = 1
VISUAL_INPUTS = ('move','drag','mouse_down','mouse_up','keypress','key_down','key_up','type')
ActionType = Literal['move','drag','mouse_down','mouse_up','keypress','key_down','key_up','type','zoom','screenshot','open','list_surfaces','observe','click','type_text','select','scroll','wait','close','download','upload','capture']
Mode = Literal['dom','hybrid','visual','temporal']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class BrowserSurface(Strict):
    kind: Literal['browser'] = Field(default='browser', description='Required surface discriminator in a delegation request. Set to browser for a web page.')
    url: str = Field(min_length=1,max_length=2048,description='Required URL defining the authorized origin. CUR starts on a blank page and chooses a URL within this origin.')


class DesktopSurface(Strict):
    kind: Literal['desktop'] = Field(description='Required surface discriminator. Set to desktop only with a runtime that supports desktop control.')
    app_id: str = Field(min_length=1,max_length=200,description='Required application identifier for a desktop surface. Use only if desktop_cur_available is true.')


Surface = Annotated[BrowserSurface | DesktopSurface, Field(discriminator='kind')]


class ComputerScope(Strict):
    surface: Surface = Field(description='Required surface and starting resource. Use browser unless a desktop driver is available.')
    upload_paths: SkipJsonSchema[list[Annotated[str,Field(min_length=1,max_length=512)]]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative paths to existing input files. Required to let CUR upload files.')
    download_paths: SkipJsonSchema[list[Annotated[str,Field(min_length=1,max_length=512)]]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative destinations for new files. Required to let CUR download files.')
    capture_paths: SkipJsonSchema[list[Annotated[str,Field(min_length=1,max_length=512)]]] = Field(default_factory=list,max_length=4,description='Optional exact workspace-relative destinations for new screenshots. Required to publish screenshots. Visual observation needs no path.')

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
    dynamic_files: bool = False

    def available_actions(self, driver_actions):
        return available_actions(self.request, driver_actions, dynamic_files=self.dynamic_files)

    def permits_file_action(self, action):
        if action.type not in ('capture', 'download', 'upload'):
            return True
        if self.dynamic_files and not isinstance(self.request, LegacyDelegateRequest):
            return True
        return action.path in getattr(self.request, action.type + '_paths')


def available_actions(request, driver_actions, *, dynamic_files=False):
    if dynamic_files and request.surface.kind == 'browser' and not isinstance(request, LegacyDelegateRequest):
        return list(driver_actions)
    return request.available_actions(driver_actions)


class ElementTarget(Strict):
    kind: Literal['element'] = Field(description='Required target discriminator. Set to element when using an observed element reference.')
    element_ref: str = Field(pattern=r'^e[1-9][0-9]*$',description='Required element reference from latest observation.')


class PointTarget(Strict):
    kind: Literal['point'] = Field(description='Required point discriminator. Use the latest full viewport screenshot, never a crop.')
    x: int = Field(strict=True,ge=0,le=1000,description='Required horizontal coordinate normalized to 0..1000 in the latest full viewport screenshot.')
    y: int = Field(strict=True,ge=0,le=1000,description='Required vertical coordinate normalized to 0..1000 in the latest full viewport screenshot.')


Target = Annotated[ElementTarget | PointTarget, Field(discriminator='kind')]


class SurfaceAction(Strict):
    surface_id: str = Field(min_length=1,max_length=80,description='Required current tab or window ID from observation or list_surfaces.')


class ObservedAction(SurfaceAction):
    observation_id: str = Field(min_length=1,max_length=80,description='Required latest observation ID for this surface. Never reuse an older ID.')


class Open(Strict):
    type: Literal['open'] = Field(description='Required. Open a page and observe it.')
    url: str = Field(min_length=1,max_length=2048,description='Required full URL on the approved origin. Choose the page using the goal.')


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


Button = Literal['left', 'middle', 'right']
Key = Annotated[str, Field(pattern=r'^(?:[a-zA-Z0-9]|Control|Meta|Alt|Shift|Enter|Escape|Backspace|Tab|Space|Delete|ArrowLeft|ArrowRight|ArrowUp|ArrowDown|Home|End|PageUp|PageDown)$')]


class Scroll(ObservedAction):
    type: Literal['scroll'] = Field(description='Required. Scroll the viewport or a pointed region.')
    amount: int | None = Field(default=None,ge=-1200,le=1200,strict=True,description='Legacy vertical pixels. Required if delta_x and delta_y are omitted.')
    delta_x: int = Field(default=0,ge=-1200,le=1200,strict=True,description='Optional horizontal CSS pixels, positive right.')
    delta_y: int = Field(default=0,ge=-1200,le=1200,strict=True,description='Optional vertical CSS pixels, positive down. Use deltas or amount exclusively.')
    target: PointTarget | None = Field(default=None,description='Optional wheel location on the latest screenshot. Omit to use the cursor.')

    @model_validator(mode='after')
    def distance(self):
        if self.amount is not None and (self.delta_x or self.delta_y):
            raise ValueError('Use amount or deltas, never both')
        if not (self.amount or self.delta_x or self.delta_y):
            raise ValueError('Supply a nonzero scroll distance')
        return self


class Click(ObservedAction):
    type: Literal['click'] = Field(description='Required. Click one current target.')
    target: Target = Field(description='Required observed element or a point on the latest screenshot when coordinate clicks are available.')
    button: Button = Field(default='left',description='Optional mouse button, defaults to left.')
    count: int = Field(default=1,strict=True,ge=1,le=3,description='Optional click count. Use 2 for double click.')


class Motion(ObservedAction):
    type: Literal['move','drag'] = Field(description='Required. Move from the current cursor or drag from start with the left button.')
    start: PointTarget | None = Field(default=None,description='Required only for drag. Omit for move.')
    via: list[PointTarget] = Field(default_factory=list,max_length=32,description='Optional ordered intermediate points within this single gesture.')
    target: PointTarget = Field(description='Required end point of the motion.')

    @model_validator(mode='after')
    def endpoints(self):
        if (self.type=='drag') != (self.start is not None):
            raise ValueError('Supply start only and always for drag')
        return self


class MouseButton(ObservedAction):
    type: Literal['mouse_down','mouse_up'] = Field(description='Required. Press or release at the current cursor across decisions.')
    button: Button = Field(default='left',description='Optional button, defaults to left. Release the same button.')


class KeyTransition(ObservedAction):
    type: Literal['key_down','key_up'] = Field(description='Required. Hold or release a modifier across decisions.')
    key: Literal['Shift','Alt','Control','Meta'] = Field(description='Required modifier. Release it before switching surfaces.')


class KeyPress(ObservedAction):
    type: Literal['keypress'] = Field(description='Required. Press one key or chord and release it.')
    keys: list[Key] = Field(min_length=1,max_length=5,description='Required ordered keys. Put modifiers first, e.g. ["Control","a"].')

    @model_validator(mode='after')
    def chord(self):
        if len(set(self.keys)) != len(self.keys) or set(self.keys[:-1]) - {'Control','Meta','Alt','Shift'}:
            raise ValueError('Use distinct modifiers followed by one key')
        return self


class TypeText(ObservedAction):
    type: Literal['type'] = Field(description='Required. Insert literal text at current editable focus.')
    text: str = Field(min_length=1,max_length=8000,description='Required text to insert. Send Enter separately with keypress.')


class Screenshot(SurfaceAction):
    type: Literal['screenshot'] = Field(description='Required. Refresh the masked viewport without publishing a file.')


class Zoom(ObservedAction):
    type: Literal['zoom'] = Field(description='Required. Inspect a region alongside a fresh full viewport.')
    top_left: PointTarget = Field(description='Required upper left of region.')
    bottom_right: PointTarget = Field(description='Required lower right of region.')

    @model_validator(mode='after')
    def region(self):
        if self.top_left.x >= self.bottom_right.x or self.top_left.y >= self.bottom_right.y:
            raise ValueError('Choose a positive width and height')
        return self


class ElementAction(ObservedAction):
    target: ElementTarget = Field(description='Required element reference from the latest observation on this surface.')


class InputAction(ElementAction):
    type: Literal['type_text','select'] = Field(description='Required. Fill a text field or choose a native select option.')
    value: str = Field(max_length=8000,description='Required ordinary text for type_text or exact observed option value for select.')


class Transfer(ElementAction):
    type: Literal['upload','download'] = Field(description='Required. Use a file input to upload or a download link to save a file.')
    path: str = Field(min_length=1,max_length=512,description='Required workspace-relative input file for upload or new destination for download. Runtime may ask the user to approve this specific transfer.')


class Capture(ObservedAction):
    type: Literal['capture'] = Field(description='Required. Publish an explicit screenshot of the observed surface.')
    filename: str | None = Field(default=None,min_length=1,max_length=100,description='Optional PNG basename inside the task artifact directory. If omitted, the device generates one.')
    path: str | None = Field(default=None,min_length=1,max_length=512,description='Optional exact output path relative to the bound workspace root. For the root, pass a basename such as result.png. Use this field instead of filename for an exact location. This may require approval.')

    @model_validator(mode='after')
    def destination(self):
        if self.filename is not None and self.path is not None:
            raise ValueError('Use filename or path')
        return self


ActionSpec = Annotated[Open | ListSurfaces | Observe | Close | Wait | Scroll | Click |
                       InputAction | Transfer | Capture | Motion | MouseButton | KeyTransition | KeyPress | TypeText | Screenshot | Zoom, Field(discriminator='type')]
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
    assessment: Assessment | None = Field(default=None,description='Optional legacy assessment for scripted replay. Give status and conclusion. CUR binds the action ID. Omit during wait, screenshot or zoom for more evidence or when nothing is pending.')
    kind: Literal['act','done','blocked','handoff','query'] = Field(description='Required decision kind. Act once, report candidate completion, explain a block or request handoff.')
    action: ActionSpec | None = Field(default=None,description='Required for kind=act. Omit for done, blocked or handoff.')
    reason: str = Field(min_length=1,max_length=1000,description='Required short user-facing summary of the intended action and target, e.g. Click the search box. For control decisions, summarize the outcome or blocker. Omit entered values, secrets and verbatim page text.')
    facts: list[Annotated[str,Field(max_length=500)]] = Field(default_factory=list,max_length=12,description='Optional observed facts supporting kind=done. Omit when there are no facts to report.')
    artifact_ids: list[str] = Field(default_factory=list,max_length=16,description='Optional IDs from actual publication receipts when reporting a delivered file.')
    missing_outputs: list[str] = Field(default_factory=list,max_length=8,description='Optional required outputs that could not be produced.')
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
    cursor: tuple[int,int] | None = None
    pressed_buttons: list[Button] = Field(default_factory=list)
    pressed_keys: list[str] = Field(default_factory=list)
    media_refs: list[str] = Field(default_factory=list)
    media_timestamps_ms: list[int] = Field(default_factory=list)


class Receipt(Strict):
    action_id: str
    execution: Literal['not_executed','returned','unknown']
    effect: Literal['pending','verified','unknown'] = 'pending'
    observation: Observation | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    artifact_path: str | None = None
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
    missing_outputs: list[str] = Field(default_factory=list)

    def handoff(self):
        result = self.model_dump(include={'status', 'reason', 'artifact_ids', 'missing_outputs'})
        if not result['missing_outputs']:
            result.pop('missing_outputs')
        return result


class Capabilities(Strict):
    version: Literal[1] = VERSION
    surfaces: list[Literal['browser','desktop']]
    actions: list[ActionType]
    modes: list[Mode]
    coordinate_click: bool = Field(default=False, description='Optional driver capability. True enables point clicks on the latest visual observation.')


    @property
    def visual_only(self):
        return self.modes == ['visual'] and self.coordinate_click


def decision_schema(actions, modes, *, points=False):
    """Project the same discriminated validators onto the current driver's capabilities."""
    schema = Decision.model_json_schema()
    defs = schema['$defs']
    union = schema['properties']['action']['anyOf'][0]
    mapping = union['discriminator']['mapping']
    if modes == ['visual'] and not points:
        actions = [a for a in actions if a in ('open','list_surfaces','observe','screenshot','wait','close')]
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
        if name == 'Click' and points and modes == ['visual']:
            props['target'] = {'$ref':'#/$defs/PointTarget'}
        if name == 'Scroll':
            if not points or modes != ['visual']:
                del props['target']
            if modes != ['visual']:
                del props['delta_x'], props['delta_y']
                props['amount'] = dict(props['amount']['anyOf'][0], description='Required vertical pixels, positive down.')
                defs[name]['required'].append('amount')
            else:
                del props['amount']
        if name == 'Click' and modes != ['visual']:
            del props['button'], props['count']
        if name == 'Wait' and modes == ['visual']:
            del props['value']
    if not set(enabled).intersection({'move','drag','zoom'}) and not (points and set(enabled).intersection({'click','scroll'})):
        defs.pop('PointTarget', None)
    if modes == ['visual'] and not set(enabled).intersection({'type_text','select','upload','download'}):
        if not ('click' in enabled and not points):
            defs.pop('ElementTarget', None)
    if not enabled:
        schema['properties'].pop('action')
        schema['properties']['kind']['enum'].remove('act')
    return schema
