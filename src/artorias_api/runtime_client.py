"""Synchronous command transport used from FastAPI's threadpool routes."""
import httpx
from artorias_shared.device_channel import unpack
from artorias_shared.identity import credential

from artorias_shared.workspace import ConnectorUnavailable


class RuntimeCommandClient:
    def __init__(self, client: httpx.Client):
        self.client = client
        self.automations = AutomationClient(self)

    def _request(self, method, path, **kwargs):
        try:
            user_header = credential.get()
            response = self.client.request(method, path, **kwargs, headers=(
                {"X-Artorias-User-Authorization": user_header} if user_header else {}))
        except httpx.RequestError as error:
            raise ConnectorUnavailable('Runtime 请求未收到确认') from error
        if response.is_success:
            return response.json()
        if response.status_code in (403, 404, 409, 422):
            error_type = {403: PermissionError, 404: KeyError}.get(response.status_code, ValueError)
            raise error_type(response.json().get('detail'))
        if response.status_code == 503:
            try:
                detail = response.json().get('detail')
            except (ValueError, AttributeError):
                detail = None
            raise ConnectorUnavailable(detail or 'Runtime 暂不可用')
        raise ConnectorUnavailable(f'Runtime 服务返回 HTTP {response.status_code}')

    def _post(self, path, body=None):
        return self._request('POST', path, json=body)

    def sessions(self):
        return self._request('GET', '/sessions')

    def session_memory(self, sid, *, mid=None, edit=None, rebuild=False, offset=None, limit=20):
        path = f'/sessions/{sid}/memory'
        if edit is not None:
            return self._post(path + '/edit', edit)
        if rebuild:
            return self._post(path + '/rebuild')
        if mid is not None:
            return self._request('GET', f'{path}/messages/{mid}')
        params = {'offset': offset, 'limit': limit} if offset is not None else None
        return self._request('GET', path, params=params)

    def workspaces(self):
        return self._request('GET','/workspaces')

    def select_workspace(self, sid, wid):
        return self._post(f'/sessions/{sid}/workspace',{'workspace_id':wid})

    def workspace(self, sid):
        return self._request('GET', f'/sessions/{sid}/workspace')

    def changes(self, sid):
        return self._request('GET',f'/sessions/{sid}/changes')

    def revert_change(self, sid, cid):
        return self._post(f'/sessions/{sid}/changes/{cid}/revert')

    def change_content(self, sid, cid, version):
        return unpack(self._request('GET',f'/sessions/{sid}/changes/{cid}/content/{version}'))

    def files(self, sid):
        return self._request('GET', f'/sessions/{sid}/files')

    def file(self, sid, path):
        return self._request('GET', f'/sessions/{sid}/file', params={'path': path})

    def permissions(self, sid):
        return self._request('GET', f'/sessions/{sid}/permissions')

    def revoke_permission(self, sid, gid):
        return self._post(f'/sessions/{sid}/permissions/{gid}/revoke')

    def review_evidence(self, sid, rid):
        return unpack(self._request('GET', f'/sessions/{sid}/reviews/{rid}/evidence'))

    def workspace_artifact(self, sid, ref):
        return unpack(self._request('GET', f'/sessions/{sid}/artifacts/{ref}'))

    def artifact(self, sid, eid, aid):
        return unpack(self._request('GET', f'/sessions/{sid}/executions/{eid}/artifacts/{aid}'))

    def timeline(self, sid, before, limit):
        params = {'limit': limit}
        if before is not None:
            params['before'] = before
        return self._request('GET', f'/sessions/{sid}/timeline', params=params)

    def turn_events(self, sid, rid, after, through, limit):
        return self._request('GET', f'/sessions/{sid}/timeline/{rid}/events',
                             params={'after': after, 'through': through, 'limit': limit})

    def events(self, sid, after):
        return self._request('GET', f'/sessions/{sid}/events', params={'after': after})

    def create_session(self):
        return self._post('/sessions')

    def submit_message(self, session, text, request_key):
        return self._post(f'/sessions/{session}/messages', {'text': text, 'request_key': request_key})

    def cancel_run(self, run):
        return self._post(f'/runs/{run}/cancel')

    def decide(self, run, decision, request_seq=None):
        return self._post(f'/runs/{run}/decision', {'decision': decision, 'request_seq': request_seq})

    def review(self, session, review_id, decision):
        return self._post(f'/sessions/{session}/reviews/{review_id}', decision.model_dump())

    def resume_execution(self, sid, step_id, generation, additional_calls, request_key):
        return self._post(f'/sessions/{sid}/steps/{step_id}/resume',
                          {'generation': generation, 'additional_calls': additional_calls, 'request_key': request_key})


class AutomationClient:
    """Proxy the same automation port through the authenticated Runtime transport."""
    def __init__(self, runtime):
        self.runtime=runtime

    def capabilities(self):
        return self.runtime._request('GET','/event-intake/capabilities')

    def accept_event(self,event):
        return self.runtime._post('/event-intake/events',event.model_dump(mode='json'))

    def event_receipt(self,eid):
        return self.runtime._request('GET',f'/event-intake/events/{eid}')

    def list(self):
        return self.runtime._request('GET','/automations')

    def create(self, rule):
        return self.runtime._post('/automations',rule.model_dump(mode='json'))

    def history(self,rid):
        return self.runtime._request('GET',f'/automations/{rid}/events')

    def set_enabled(self,rid,enabled):
        return self.runtime._post(f'/automations/{rid}/enabled',{'enabled':enabled})

    def fire(self,rid,key):
        return self.runtime._post(f'/automations/{rid}/fire',{'request_key':key})
