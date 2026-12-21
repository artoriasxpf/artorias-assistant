"""Local composition adapter: browser policies and workspace capabilities stay enforced."""
import asyncio
import hashlib
import json
import time
from pathlib import PurePosixPath
from langgraph.types import interrupt
from artorias_runtime.workspace.artifacts import publish
from artorias_runtime.permissions import fingerprint
from artorias_shared.browser import origin,BrowserActionStopped,BrowserError
from artorias_shared.ids import uid
from artorias_shared.cur.contracts import BrowserSurface,Capabilities,Observation,Receipt,ElementTarget,PointTarget,LegacyDelegateRequest,VISUAL_INPUTS
from artorias_device.cur.worker import Outcome, CurDriverError, READ_ONLY_ACTIONS

def as_run(job):
    return {'session':job.session_id,'id':job.run_id,'unit_id':job.unit_id,
            'task_id':job.task_id,'task_step_id':job.step_key}

class BrowserCurAuthorization:
    def __init__(self,browser,workspace_factory,model_config,capabilities):
        self.browser,self.workspace_factory,self.config=browser,workspace_factory,model_config
        self.capabilities = capabilities
    def __call__(self,run,ws,request, *, ask=interrupt):
        if not isinstance(request.surface,BrowserSurface):
            raise ValueError('Local CUR supports browser only')
        site=origin(request.surface.url)
        if not run.get('task_id'):
            raise ValueError('Browser delegation requires a business task')
        hashes={}
        for path in request.upload_paths:
            data,_=ws.read_binary_version(path)
            if len(data)>32_000_000:
                raise ValueError('Upload exceeds 32 MB')
            hashes[path]=hashlib.sha256(data).hexdigest()
        for path in request.download_paths+request.capture_paths:
            ws.authorize_execution('write')
            ws.check_access(path,'write')
            if ws.head(path) is not None: raise ValueError('Download destination exists')
        target={'origin':site,'goal':request.goal,'success_criteria':request.success_criteria,'allowed_actions':request.available_actions(self.capabilities.actions),
                'upload_paths':request.upload_paths,'download_paths':request.download_paths,
                'capture_paths':request.capture_paths,'media_enabled':self.config.media_enabled,'provider':self.config.base_url,'model':self.config.model}
        if run.get('cur_inputs'):
            target['dependency_names'] = [item['name'] for item in run['cur_inputs']]
            target['dependency_digest'] = fingerprint(run['cur_inputs'])
        self.browser.pin_approval(run,['cur-v1',request.model_dump(),ws.workspace['id'],hashes,target])
        self.browser.assert_live(run)
        decision=ask({'kind':'browser_action','tool':'computer_use','target':target,
                            'allow_remember':False,'approve_scope':'task',
                            'notice':'允许 CUR 执行此站点目标及所列动作？可见网页文本和直接依赖的结果（每项前 4000 字符）将发送到配置的模型服务；若已启用媒体，遮罩后的截图也将发送，仍可能含私密内容。文件仅限列出的路径；可撤销站点授权。'})
        if decision!='approve':
            return None
        self.browser.assert_live(run)
        with self.browser.store.tx() as db:
            db.execute('INSERT OR IGNORE INTO browser_site_grants(id,session_id,task_id,origin) VALUES(?,?,?,?)',
                       (uid(),run['session'],run['task_id'],site))
            grant=db.execute('SELECT id FROM browser_site_grants WHERE session_id=? AND task_id=? AND origin=?',
                             (run['session'],run['task_id'],site)).fetchone()[0]
        return {'upload_hashes':hashes,'authorization_ref':self._ref(grant, request)}

    def _ref(self, grant, request):
        scope = [grant, self.config.base_url, self.config.model, self.config.media_enabled]
        if not isinstance(request, LegacyDelegateRequest) or self.capabilities.visual_only:
            scope.append(self.capabilities.model_dump())
        return fingerprint(scope)

    def live(self,job):
        rows=self.browser.store.query('SELECT id FROM browser_site_grants WHERE session_id=? AND task_id=? AND origin=?',
                                      (job.session_id,job.task_id,origin(job.request.surface.url)))
        if not rows or self._ref(rows[0]['id'], job.request)!=job.authorization_ref:
            return False
        try:
            ws=self.workspace_factory(as_run(job))
            return (ws.owner or 'local')==job.owner and ws.workspace['id']==job.workspace_id
        except (ValueError,KeyError,PermissionError):
            return False

class BrowserCurDriver:
    def __init__(self,browser,workspace_factory,media_enabled=False, *, visual_only=False):
        self.browser,self.driver,self.workspace_factory=browser,browser.driver,workspace_factory
        self.media_enabled=media_enabled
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
            self.browser.observation(as_run(job), output)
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
    async def execute(self,job,epoch,seq,action):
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
        if action.type not in job.request.available_actions(self.capabilities.actions):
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
        images=[]
        timestamps=[]
        artifacts=[]
        try:
            if action.type=='open':
                pending=await self.driver.navigation_approval(scope,action.url)
                if not self.ok(job): return rejected('Revoked before navigation')
                output=await self.driver.open(scope,action.url,approved_origin=pending,site_allowed=allowed,cur_site=site)
            elif self.visual_only and action.type in (*VISUAL_INPUTS, 'click', 'scroll'):
                output = await self.driver.visual_action(scope, action)
            elif action.type == 'zoom':
                await self.driver.describe_target(scope, action.surface_id, action.observation_id)
                output = await self.driver.observe(scope, action.surface_id)
            elif action.type in ('observe','screenshot'):
                output=await self.driver.observe(scope,action.surface_id)
                if not self.visual_only and action.mode in ('hybrid','temporal'):
                    if not self.media_enabled: return rejected('Media disabled')
                    if not self.ok(job): return rejected('Revoked before capture')
                    images.append(await self.driver.screenshot(scope,action.surface_id,output['observation_id']))
                    timestamps.append(int(time.time()*1000))
                    if action.mode=='temporal':
                        await asyncio.sleep(.3)
                        if not self.ok(job): return rejected('Revoked before capture')
                        output=await self.driver.observe(scope,action.surface_id)
                        images.append(await self.driver.screenshot(scope,action.surface_id,output['observation_id']))
                        timestamps.append(int(time.time()*1000))
            elif action.type=='list_surfaces':
                return Outcome(Receipt(action_id=id,execution='returned',detail=json.dumps(await self.driver.tabs(scope))))
            elif action.type=='close':
                await self.driver.close_tab(scope,action.surface_id)
                return Outcome(Receipt(action_id=id,execution='returned',detail='Tab closed'))
            elif action.type=='wait':
                if action.value is None:
                    output=await self.driver.observe(scope,action.surface_id)
                else:
                    output=await self.driver.wait(scope,action.surface_id,action.value)
            elif action.type in ('download','upload','capture'):
                ws=self.workspace_factory(as_run(job))
                ws.unit=job.unit_id
                if (ws.owner or 'local')!=job.owner or ws.workspace['id']!=job.workspace_id:
                    return rejected('Workspace binding changed')
                if action.type=='upload':
                    data,_=ws.read_binary_version(action.path)
                    if len(data)>32_000_000 or hashlib.sha256(data).hexdigest()!=job.upload_hashes.get(action.path):
                        return rejected('Upload file changed after approval')
                    if not self.ok(job): return rejected('Revoked before upload')
                    output=await self.driver.act(scope,'upload',action.surface_id,action.observation_id,ref,
                                file={'name':PurePosixPath(action.path).name,'mimeType':'application/octet-stream','buffer':data})
                elif action.type=='capture':
                    ws.authorize_execution('write')
                    ws.check_access(action.path,'write')
                    if ws.head(action.path) is not None: return rejected('Capture destination exists')
                    image=await self.driver.screenshot(scope,action.surface_id,action.observation_id)
                    if len(image)>4*1024*1024 or not self.ok(job): return rejected('Capture exceeds limit or authorization revoked')
                    result=publish(ws,id,action.path,image,'cur_screenshot',action.observation_id)
                    artifacts.append(result['artifact_id'])
                    output=await self.driver.observe(scope,action.surface_id)
                else:
                    ws.authorize_execution('write')
                    ws.check_access(action.path,'write')
                    if ws.head(action.path) is not None: return rejected('Download destination exists')
                    if not self.ok(job): return rejected('Revoked before download')
                    await self.driver.start_download(scope,id,action.surface_id,action.observation_id,ref)
                    for _ in range(100):
                        state,payload=self.driver.download_status(scope,id)
                        if state!='running': break
                        if not self.ok(job): break
                        await asyncio.sleep(.2)
                    if state!='succeeded' or not self.ok(job):
                        return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',
                                               detail='Browser did not confirm download completion.'))
                    data,name=payload
                    ws.authorize_execution('write')
                    ws.check_access(action.path,'write')
                    result=publish(ws,id,action.path,data,'cur_download',id)
                    artifacts.append(result['artifact_id'])
                    self.driver.forget_download(scope,id)
                    output=await self.driver.observe(scope,action.surface_id)
            else:
                if not self.ok(job): return rejected('Revoked before input')
                output=await self.driver.act(scope,'fill' if action.type=='type_text' else action.type,
                    action.surface_id,action.observation_id,ref,value=getattr(action,'value',None),amount=getattr(action,'amount',None),
                    **({'point': point} if point is not None else {}))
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
            return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',artifact_ids=artifacts,
                                   detail=output.get('navigation_issue') or 'Browser could not verify the action outcome.'))
        if not self.ok(job):
            return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',artifact_ids=artifacts))
        self.browser.observation(as_run(job),output)
        obs=output.get('observation',output)
        if self.visual_only:
            try:
                for region in ([None, action] if action.type == 'zoom' else [None]):
                    if not self.ok(job):
                        raise BrowserError('Authorization revoked before frame capture')
                    image = await self.driver.screenshot(scope, obs['tab_id'], obs['observation_id'], region=region)
                    images.append(image)
                    timestamps.append(int(time.time()*1000))
            except BrowserError:
                if action.type in READ_ONLY_ACTIONS:
                    return rejected('browser_screenshot_failed; refresh the frame')
                images.clear()
                timestamps.clear()
            if not self.ok(job):
                return Outcome(Receipt(action_id=id,execution='unknown',effect='unknown',artifact_ids=artifacts))
            observed = self.frame(scope, obs, epoch, images, timestamps)
        else:
            observed=self.observed(obs,epoch,images,timestamps)
        return Outcome(Receipt(action_id=id,execution='returned',observation=observed,
                       effect='verified' if artifacts else 'pending',artifact_ids=artifacts,
                       detail='condition_met='+str(output['condition_met']) if 'condition_met' in output else ''),tuple(images))
