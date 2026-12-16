from fastapi import APIRouter, HTTPException

from .preferences import Conflict as PreferenceConflict, Preferences
from .projects import project_router
from .schemas import Claim, Event, MemorySearch, PreferenceCommand, Settle, SummaryPage, SummaryRead, UserScope, TopicEdit
from .service import Conflict


def router(service):
    api = APIRouter(prefix='/v2/memory')
    api.include_router(project_router(service.database))
    preferences = Preferences(service.database)

    @api.post('/preferences/read')
    def read_preferences(scope: UserScope):
        return {'preferences': preferences.read(scope)}

    @api.post('/commands')
    def preference_command(command: PreferenceCommand):
        try:
            return preferences.command(command)
        except PreferenceConflict as error:
            raise HTTPException(409, str(error)) from error

    @api.post('/events')
    def accept(event: Event):
        try:
            return service.accept(event)
        except Conflict as error:
            raise HTTPException(409, str(error)) from error

    @api.post('/sessions/read')
    def read(scope: SummaryRead):
        return {'summary': service.read(scope)}

    @api.post('/sessions/page')
    def page(scope: SummaryPage):
        return service.page(scope)

    @api.post('/sessions/edit')
    def edit(request: TopicEdit):
        try:
            return {'summary': service.edit(request)}
        except Conflict as error:
            raise HTTPException(409, str(error)) from error

    @api.post('/search')
    def search(request: MemorySearch):
        return {'hits': service.search(request)}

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
