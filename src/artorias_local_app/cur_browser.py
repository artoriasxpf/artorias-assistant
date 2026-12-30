"""Authorize the local CUR browser against the current work unit."""
import hashlib

from langgraph.types import interrupt

from artorias_device.cur.browser import as_run
from artorias_runtime.permissions import fingerprint
from artorias_shared.browser import origin
from artorias_shared.cur.contracts import BrowserSurface, LegacyDelegateRequest, available_actions
from artorias_shared.ids import uid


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
        target={'origin':site,'goal':request.goal,'success_criteria':request.success_criteria,'allowed_actions':available_actions(request, self.capabilities.actions, dynamic_files=True),
                'upload_paths':request.upload_paths,'download_paths':request.download_paths,
                'capture_paths':request.capture_paths,'media_enabled':self.config.media_enabled,'provider':self.config.base_url,'model':self.config.model}
        from artorias_device.cur.inference import session_enabled
        if session_enabled(self.config):
            target['provider_session_cache'] = True
        if run.get('cur_inputs'):
            target['dependency_names'] = [item['name'] for item in run['cur_inputs']]
            target['dependency_digest'] = fingerprint(run['cur_inputs'])
        self.browser.pin_approval(run,['cur-v1',request.model_dump(),ws.workspace['id'],hashes,target])
        self.browser.assert_live(run)
        decision=ask({'kind':'browser_action','tool':'computer_use','target':target,
                            'allow_remember':False,'approve_scope':'task',
                            'notice':'允许 CUR 执行此站点目标及所列动作？可见网页文本和直接依赖的结果（每项前 4000 字符）将发送到配置的模型服务；若已启用媒体，遮罩后的截图也将发送，仍可能含私密内容。启用 Session Cache 时，模型服务会保留多轮请求以复用上下文。截图可写入任务产物目录；未事先明确授权的上传、下载或其他截图路径会逐项确认。可撤销站点授权。'})
        if decision!='approve':
            return None
        self.browser.assert_live(run)
        with self.browser.state.transaction() as db:
            db.execute('INSERT OR IGNORE INTO browser_site_grants(id,session_id,task_id,origin) VALUES(?,?,?,?)',
                       (uid(),run['session'],run['task_id'],site))
            grant=db.execute('SELECT id FROM browser_site_grants WHERE session_id=? AND task_id=? AND origin=?',
                             (run['session'],run['task_id'],site)).fetchone()[0]
        return {'upload_hashes':hashes,'authorization_ref':self._ref(grant, request)}

    def _ref(self, grant, request):
        scope = [grant, self.config.base_url, self.config.model, self.config.media_enabled]
        from artorias_device.cur.inference import session_enabled
        if session_enabled(self.config):
            scope.append('provider_session_cache')
        if not isinstance(request, LegacyDelegateRequest) or self.capabilities.visual_only:
            scope.append(self.capabilities.model_dump())
        return fingerprint(scope)

    def live(self,job):
        rows=self.browser.state.query('SELECT id FROM browser_site_grants WHERE session_id=? AND task_id=? AND origin=?',
                                      (job.session_id,job.task_id,origin(job.request.surface.url)))
        if not rows or self._ref(rows[0]['id'], job.request)!=job.authorization_ref:
            return False
        try:
            ws=self.workspace_factory(as_run(job))
            return (ws.owner or 'local')==job.owner and ws.workspace['id']==job.workspace_id
        except (ValueError,KeyError,PermissionError):
            return False
