"""Memory transport. Existing Task Search retains its HTTP contract."""

import os

from artorias_runtime.integrations.search.client import SearchClient, SearchProtocolError
from artorias_runtime.integrations.search.models import IndexUnavailable


Unavailable = (SearchProtocolError, IndexUnavailable)


class MemoryClient(SearchClient):
    def __init__(self, url=None, token=None, **kwargs):
        super().__init__(url or os.getenv('ARTORIAS_MEMORY_URL'),
                         token or os.getenv('ARTORIAS_MEMORY_TOKEN'), **kwargs)

    def publish(self, event):
        if self.request('/v2/memory/events', event).get('ack') != event['event_id']:
            raise SearchProtocolError('Invalid memory acknowledgement')

    def read_summary(self, scope):
        return self.request('/v2/memory/sessions/read', scope)['summary']

    def claim_summary(self, source):
        return self.request('/v2/memory/jobs/claim', {'source': source})['job']

    def settle_summary(self, job, *, action='done', summary=None, more=False):
        request = {key: job[key] for key in ('source', 'owner', 'session', 'lease', 'target')}
        self.request('/v2/memory/jobs/settle', dict(request, action=action, summary=summary, more=more))

    def read_preferences(self, scope):
        return self.request('/v2/memory/preferences/read', scope)['preferences']

    def command_preference(self, command):
        return self.request('/v2/memory/commands', command)

    def project_request(self, operation, scope, **fields):
        return self.request(f'/v2/memory/projects/{operation}', dict(scope, **fields))
