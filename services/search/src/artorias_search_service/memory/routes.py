from fastapi import APIRouter, HTTPException

from .schemas import Claim, Event, Scope, Settle
from .service import Conflict


def router(service):
    api = APIRouter(prefix='/v2/memory')

    @api.post('/events')
    def accept(event: Event):
        try:
            return service.accept(event)
        except Conflict as error:
            raise HTTPException(409, str(error)) from error

    @api.post('/sessions/read')
    def read(scope: Scope):
        return {'summary': service.read(scope)}

    @api.post('/jobs/claim')
    def claim(request: Claim):
        return {'job': service.claim(request.source)}

    @api.post('/jobs/settle')
    def settle(request: Settle):
        try:
            service.settle(request)
        except Conflict as error:
            raise HTTPException(409, str(error)) from error
        return {'settled': True}

    return api
