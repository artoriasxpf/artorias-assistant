"""Device-side execution of approved CUR browser actions."""
import asyncio
import hashlib
import json
import time
from pathlib import Path, PurePosixPath

from artorias_shared.browser import BrowserActionStopped, BrowserError, origin
from artorias_shared.cur.contracts import Capabilities, ElementTarget, Observation, PointTarget, Receipt, VISUAL_INPUTS
from artorias_shared.workspace_artifacts import publish
from .worker import CurDriverError, Outcome, READ_ONLY_ACTIONS
from .file_delivery import screenshot_path, workspace_path


def as_run(job):
    return {'session':job.session_id,'id':job.run_id,'unit_id':job.unit_id,
            'task_id':job.task_id,'task_step_id':job.step_key}

class BrowserCurDriver:
    def __init__(self,browser,workspace_factory,media_enabled=False, *, visual_only=False, file_approval=None):
        self.browser,self.driver,self.workspace_factory=browser,browser.driver,workspace_factory
        self.media_enabled=media_enabled
        self.file_approval = file_approval
        self.capabilities=Capabilities(surfaces=['browser'],actions=['open','list_surfaces','observe','click','type_text','select','scroll','wait','close','download','upload','capture'],
                                       modes=['dom','hybrid','temporal'] if media_enabled else ['dom'],
                                       coordinate_click=media_enabled)
        self.visual_only = visual_only
        if visual_only:
            if not media_enabled:
                raise ValueError('ARTORIAS_CUR_VISUAL_ONLY requires ARTORIAS_CUR_MEDIA_ENABLED=1')
            self.capabilities = Capabilities(
                surfaces=['browser'], modes=['visual'], coordinate_click=True,
                actions=['open','list_surfaces','observe','screenshot','zoom','wait','close',
                         'click','scroll',*VISUAL_INPUTS,'capture'])
        self.live=lambda _:False

    async def release_inputs(self, job):
        if self.visual_only:
            try:
                await self.driver.release_inputs(self.scope(job))
            except Exception:
                await self.close(job)
                raise CurDriverError('Could not release held inputs; closed browser scope.') from None

    def frame(self, scope, obs, epoch, images, timestamps):
        state = self.driver.sessions[scope].tabs[obs['tab_id']].inputs.snapshot()
        public = dict(obs, title='', text='', elements=[])
        return self.observed(public, epoch, images, timestamps).model_copy(update=state)
    def scope(self,job):
        return (job.session_id,job.run_id,job.unit_id)

    def workspace_for_job(self, job):
        ws = self.workspace_factory(as_run(job))
        if (ws.owner or 'local') != job.owner or ws.workspace['id'] != job.workspace_id:
            raise PermissionError('Workspace binding changed')
        ws.unit = job.unit_id
        return ws

    def workspace_root(self, job):
        # Used only to normalize capture destinations and receipt comparisons.
        if self.workspace_factory is None:
            return None
        root = getattr(self.workspace_for_job(job), 'root', None)
        return str(root) if isinstance(root, (str, Path)) and Path(root).is_absolute() else None
    def ok(self,job):
        return self.live(job) and (job.expires_at is None or int(time.time()*1000)<job.expires_at)
    async def handoff(self,job):
        if not self.ok(job) or getattr(self.driver,'headless',True):
            return False
        await self.release_inputs(job)
        await self.driver.handoff(self.scope(job),True)
        return True

    async def resume(self, job, epoch):
        session = getattr(self.driver,'sessions',{}).get(self.scope(job))
        if session and session.handoff and self.ok(job):
            await self.driver.handoff(self.scope(job),False)
        site = origin(job.request.surface.url)
        try:
            output = await self.driver.resume_cur(
                self.scope(job), site, lambda value: value == site and self.ok(job),
                observe='observe' in job.request.available_actions(self.capabilities.actions),
            )
        except BrowserError as exc:
            raise CurDriverError(str(exc)) from exc
        if output and self.ok(job):
            if self.visual_only:
                return self.frame(self.scope(job), output, epoch, (), ())
            return self.observed(output, epoch)

    async def release(self, job, *, retain):
        await self.release_inputs(job)
        if retain and self.ok(job):
            session=getattr(self.driver,'sessions',{}).get(self.scope(job))
            if not session or not session.handoff:
                await self.driver.park_cur(self.scope(job))
        else:
            await self.close(job)

    @staticmethod
    def observed(obs, epoch, images=(), timestamps=()):
        return Observation(observation_id=obs['observation_id'],surface_id=obs['tab_id'],epoch=epoch,
                           url=obs['url'],title=obs['title'],text=obs['text'],elements=obs['elements'],
                           media_refs=[hashlib.sha256(img).hexdigest() for img in images],
                           media_timestamps_ms=list(timestamps))

    async def close(self,job):
        try:
            await self.driver.close_scope(self.scope(job))
        except BrowserError as exc:
            raise CurDriverError(str(exc)) from exc
    async def initial(self,job,epoch):
        try:
            restored = await self.resume(job,epoch)
        except CurDriverError as exc:
            if str(exc).split(';')[0] not in ('tab_unavailable','browser_observation_failed','browser_disconnected'):
                raise
            restored = None
        if restored:
            images=()
            if self.visual_only:
                images=(await self.driver.screenshot(self.scope(job),restored.surface_id,restored.observation_id),)
                restored=restored.model_copy(update={'media_timestamps_ms':[int(time.time()*1000)]})
            return restored,images
        site=origin(job.request.surface.url)
        obs,images=await self.driver.initial_cur(self.scope(job),site,
            lambda value:value==site and self.ok(job),self.media_enabled)
        return self.observed(obs,epoch,images,[int(time.time()*1000)]*len(images)),images

    async def can_continue(self,job,action,latest):
        if not self.visual_only or action.type not in ('type','keypress') or not self.ok(job):
            return False
        from artorias_device.browser.visual import guard
        try:
            tab=self.driver.sessions[self.scope(job)].tabs[latest.surface_id]
            if not tab.observation or tab.observation['dialog_open'] or tab.observation['id']!=latest.observation_id:
                return False
            await guard(tab.page,editable=True)
            return True
        except Exception:
            return False

    async def dispatch(self,job,epoch,seq,action):
        return await self.execute(job,epoch,seq,action,defer=True)

    async def sample(self,job,epoch,action,outcome):
        if not self.ok(job):
            raise CurDriverError('Authorization revoked before sampling')
        if not outcome.surface_id:
            return await self.initial(job,epoch)
        scope=self.scope(job)
        surface=outcome.surface_id
        if action.type=='wait' and action.value:
            output=await self.driver.wait(scope,surface,action.value)
        else:
            output=await self.driver.observe(scope,surface)
        return await self.capture_sample(job,epoch,action,output)

    async def capture_sample(self,job,epoch,action,output):
        scope=self.scope(job)
        obs=output.get('observation',output)
        mode=getattr(action,'mode',None)
        images=[]
        timestamps=[]
        if self.visual_only or mode in ('hybrid','temporal'):
            if not self.media_enabled:
                raise CurDriverError('Media disabled')
            for i in range(2 if mode=='temporal' or action.type=='zoom' else 1):
                if i and mode=='temporal':
                    await asyncio.sleep(.3)
                    obs=await self.driver.observe(scope,obs['tab_id'])
                if not self.ok(job):
                    raise CurDriverError('Authorization revoked before capture')
                region={'region':action} if i and action.type=='zoom' else {}
                images.append(await self.driver.screenshot(scope,obs['tab_id'],obs['observation_id'],**region))
                timestamps.append(int(time.time()*1000))
        if not self.ok(job):
            raise CurDriverError('Authorization revoked during capture')
        state=self.frame(scope,obs,epoch,images,timestamps) if self.visual_only else self.observed(obs,epoch,images,timestamps)
        return state,tuple(images)

    async def execute(self,job,epoch,seq,action,*,defer=False):
        id=f'{job.delegation_id}-{seq}'
        def rejected(reason):
            return Outcome(Receipt(action_id=id,execution='not_executed',detail=reason))
        if not self.ok(job): return rejected('Authorization expired or revoked')
        scope=self.scope(job)
        site=origin(job.request.surface.url)
        def allowed(value):
            return value==site and self.ok(job)
        if action.type=='open':
            try:
                requested_origin = origin(action.url)
            except ValueError:
                return rejected('invalid_browser_url; use a full URL on the approved origin.')
            if requested_origin != site:
                return rejected('Cross-origin navigation is outside delegated scope')
        point = None
        target = getattr(action, 'target', None)
        if isinstance(target, PointTarget):
            if not self.capabilities.coordinate_click:
                return rejected('Coordinate clicks require visual observations to be enabled.')
            point = (target.x, target.y)
        if action.type not in job.available_actions(self.capabilities.actions) or not job.permits_file_action(action):
            return rejected('Action outside authorized scope')
        if self.visual_only:
            if action.type == 'click' and not point:
                return rejected('visual_observation_required; use a point')
            if action.type == 'wait' and action.value is not None:
                return rejected('incompatible_control; use duration_ms only')
            if action.type == 'observe' and action.mode not in (None, 'visual'):
                return rejected('visual_observation_required; use visual mode')
            if action.type == 'scroll' and action.amount is not None:
                return rejected('incompatible_control; use delta_x or delta_y')
            session = self.driver.sessions.get(scope)
            if session and any(t.inputs.held and (action.type in ('open','close','list_surfaces') or
                    t.ref != getattr(action,'surface_id',None)) for t in session.tabs.values()):
                return rejected('incompatible_control; release held inputs before switching tabs')
        elif (action.type == 'scroll' and (point or action.amount is None) or
              action.type == 'click' and (action.button != 'left' or action.count != 1)):
            return rejected('incompatible_control; enable visual-only mode for extended gestures')
        ref = target.element_ref if isinstance(target, ElementTarget) else None
        artifacts=[]
        artifact_path = None
        options={'defer_observation':True} if defer else {}
        try:
            if action.type=='open':
                pending=await self.driver.navigation_approval(scope,action.url)
                if not self.ok(job): return rejected('Revoked before navigation')
                output=await self.driver.open(scope,action.url,approved_origin=pending,site_allowed=allowed,cur_site=site,**options)
            elif self.visual_only and action.type in (*VISUAL_INPUTS, 'click', 'scroll'):
                output = await self.driver.visual_action(scope, action,**options)
            elif action.type in ('observe','screenshot','zoom','wait'):
                if action.type=='zoom':
                    await self.driver.describe_target(scope,action.surface_id,action.observation_id)
                if defer:
                    return Outcome(Receipt(action_id=id,execution='returned'),surface_id=action.surface_id)
                if action.type=='wait' and action.value:
                    output=await self.driver.wait(scope,action.surface_id,action.value)
                else:
                    output=await self.driver.observe(scope,action.surface_id)
            elif action.type=='list_surfaces':
                return Outcome(Receipt(action_id=id,execution='returned',detail=json.dumps(await self.driver.tabs(scope))))
            elif action.type=='close':
                await self.driver.close_tab(scope,action.surface_id)
                return Outcome(Receipt(action_id=id,execution='returned',detail='Tab closed'))
            elif action.type in ('download','upload','capture'):
                operation = action.type
                try:
                    ws = self.workspace_for_job(job)
                    root = getattr(ws, 'root', None)
                    root = str(root) if isinstance(root, (str, Path)) and Path(root).is_absolute() else None
                    path = (screenshot_path(job, action, seq, workspace_root=root)
                            if operation == 'capture' else workspace_path(action.path))
                    ws.check_access(path, 'read' if operation == 'upload' else 'write')
                    if operation != 'upload':
                        ws.authorize_execution('write')
                        if ws.head(path) is not None:
                            return rejected('File destination already exists')
                except (ValueError, PermissionError, FileNotFoundError) as exc:
                    return rejected(f'file_access_denied; {exc}')

                approved_paths = getattr(job.request, operation + '_paths')
                managed_capture = operation == 'capture' and action.path is None
                data = None
                digest = None
                if operation == 'upload':
                    try:
                        data, _ = ws.read_binary_version(path)
                    except (ValueError, PermissionError, FileNotFoundError) as exc:
                        return rejected(f'file_access_denied; {exc}')
                    if len(data) > 32_000_000:
                        return rejected('Upload exceeds 32 MB')
                    digest = hashlib.sha256(data).hexdigest()
                    if path in approved_paths and digest != job.upload_hashes.get(path):
                        return rejected('Upload file changed after approval')

                if not managed_capture and path not in approved_paths:
                    target = dict(operation=operation, workspace_id=job.workspace_id, path=path, origin=site)
                    if operation in ('upload', 'download'):
                        destination = await self.driver.describe_target(
                            scope, action.surface_id, action.observation_id, ref,
                        )
                        endpoint = (destination.get('target') or {}).get('destination')
                        if destination['origin'] != site or (endpoint and origin(endpoint) != site):
                            return rejected('File transfer is outside the approved origin')
                        target.update(page=destination['url'], browser_target=destination.get('target'))
                    if digest:
                        target['sha256'] = digest
                    if not self.ok(job):
                        return rejected('Authorization revoked before file transfer')
                    approved = self.file_approval(job, target) if self.file_approval else None
                    if approved is False:
                        return rejected('file_approval_denied; The user declined this file operation')
                    if approved is not True:
                        receipt = Receipt(action_id=id, execution='not_executed', detail='File approval required')
                        return Outcome(receipt, approval=target)

                if not self.ok(job):
                    return rejected('Authorization revoked before file transfer')
                if operation == 'upload':
                    output=await self.driver.act(scope,'upload',action.surface_id,action.observation_id,ref,
                                **options,file={'name':PurePosixPath(path).name,'mimeType':'application/octet-stream','buffer':data})
                elif operation == 'capture':
                    image=await self.driver.screenshot(scope,action.surface_id,action.observation_id)
                    if len(image)>4*1024*1024 or not self.ok(job):
                        return rejected('Capture exceeds limit or authorization revoked')
                    result=publish(ws,id,path,image,'cur_screenshot',action.observation_id)
                    artifacts.append(result['artifact_id'])
                    artifact_path = result['path']
                    output={'tab_id':action.surface_id} if defer else await self.driver.observe(scope,action.surface_id)
                else:
                    await self.driver.start_download(scope,id,action.surface_id,action.observation_id,ref)
                    for _ in range(100):
                        state,payload=self.driver.download_status(scope,id)
                        if state!='running': break
                        if not self.ok(job): break
                        await asyncio.sleep(.2)
                    if state!='succeeded' or not self.ok(job):
                        return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',
                                               detail='Browser did not confirm download completion.'))
                    data,_=payload
                    ws.authorize_execution('write')
                    ws.check_access(path,'write')
                    result=publish(ws,id,path,data,'cur_download',id)
                    artifacts.append(result['artifact_id'])
                    artifact_path = result['path']
                    self.driver.forget_download(scope,id)
                    output={'tab_id':action.surface_id} if defer else await self.driver.observe(scope,action.surface_id)
            else:
                if not self.ok(job): return rejected('Revoked before input')
                output=await self.driver.act(scope,'fill' if action.type=='type_text' else action.type,
                    action.surface_id,action.observation_id,ref,value=getattr(action,'value',None),amount=getattr(action,'amount',None),
                    **options,**({'point': point} if point is not None else {}))
        except BrowserActionStopped as exc:
            return Outcome(Receipt(action_id=id,execution='unknown' if exc.execution_status=='unknown' else 'not_executed',
                                   effect='unknown' if exc.execution_status=='unknown' else 'pending',detail=str(exc)))
        except BrowserError as exc:
            # Only these driver checks precede dispatch. Post-dispatch timeouts stay unknown.
            code = str(exc).split(';')[0]
            if code in {'not a text input','unsupported input type','not a native select','not a file input'}:
                return rejected('incompatible_control; '+code)
            if code in {'sensitive_element','browser_capacity','browser_session_not_created','tab_unavailable'} and not artifacts:
                return rejected(str(exc))
            raise CurDriverError(str(exc), outcome_unknown=action.type not in READ_ONLY_ACTIONS) from exc
        if output.get('execution_status')=='unknown' or output.get('navigation_issue'):
            return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',artifact_ids=artifacts,artifact_path=artifact_path,
                                   detail=output.get('navigation_issue') or 'Browser could not verify the action outcome.'))
        if not self.ok(job):
            return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',artifact_ids=artifacts,artifact_path=artifact_path))
        obs=output.get('observation',output)
        receipt=Receipt(action_id=id,execution='returned',effect='verified' if artifacts else 'pending',
                        artifact_ids=artifacts,artifact_path=artifact_path,detail='condition_met='+str(output['condition_met']) if 'condition_met' in output else '')
        if defer:
            return Outcome(receipt,surface_id=obs['tab_id'])
        observed,images=await self.capture_sample(job,epoch,action,output)
        return Outcome(receipt.model_copy(update={'observation':observed}),images)
