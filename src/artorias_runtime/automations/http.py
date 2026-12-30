"""Shared automation endpoints, mounted with the deployment's authentication."""
from fastapi import APIRouter
from pydantic import BaseModel, Field
from .service import Rule
from artorias_runtime.event_intake.models import EventInput


class Toggle(BaseModel):
    enabled: bool


class Fire(BaseModel):
    request_key: str = Field(min_length=1,max_length=100)


def router(service, *, prefix='', local_dispatch=False):
    api = APIRouter(prefix=prefix)
    @api.get('/event-intake/capabilities')
    def capabilities(): return service.capabilities()
    @api.post('/event-intake/events', status_code=202)
    def accept(event: EventInput): return service.accept_event(event)
    @api.get('/event-intake/events/{eid}')
    def receipt(eid: str): return service.event_receipt(eid)
    @api.get('/automations')
    def rules(): return service.list()
    @api.post('/automations')
    def create(rule: Rule): return service.create(rule)
    @api.get('/automations/{rid}/events')
    def history(rid: str): return service.history(rid)
    @api.post('/automations/{rid}/enabled')
    def enable(rid: str, body: Toggle):
        service.set_enabled(rid,body.enabled)
        return {'enabled':body.enabled}
    @api.post('/automations/{rid}/fire')
    def fire(rid: str, body: Fire): return service.fire(rid,body.request_key)
    if local_dispatch:
        @api.get('/runtime')
        def status(): return service.status()
        @api.post('/runtime/dispatch')
        def dispatch(body: Toggle): return service.pause(not body.enabled)
    return api


def local_router(service):
    return router(service,prefix='/api/local',local_dispatch=True)
