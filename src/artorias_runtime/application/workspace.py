"""Read and operate on the workspace selected by the deployment adapter."""

from .review_evidence import review_delivery
from ..workspace.artifacts import read
from ..workspace.routing import WorkspaceService


class WorkspaceQueries:
    def __init__(self, store, registry):
        self.store = store
        self.registry = registry

    def workspace(self, session):
        self.store.require(session)
        return WorkspaceService(self.store, session, registry=self.registry)

    def files(self, session):
        workspace = self.workspace(session)
        result = []
        for path in workspace.files():
            try:
                version = workspace.head(path)
            except ValueError:
                version = None
            result.append({'path': path, 'version': version})
        return result

    def changes(self, session):
        self.store.require(session)
        return self.registry.list_changes(session)

    def artifact(self, session, ref, **options):
        self.store.require(session)
        return read(self.store, self.registry, session, ref, **options)

    def browser_screenshot(self, session, ref):
        self.store.require(session)
        state = getattr(self.store, 'browser_state', None)
        if not state or not self.store.local_timers:
            raise KeyError(ref)
        if state.capture_exists(session, ref):
            return self.artifact(session, ref)['content']
        item = state.screenshot(session, ref)
        if not item:
            raise KeyError(ref)
        return item['png']

    def review_delivery(self, session, review_id):
        return review_delivery(self.store, session, review_id)

    def legacy_review_change(self, session, ref, version):
        record = self.registry.find_change(ref, session)
        if not record or record.get('after_hash') != version:
            raise KeyError(ref)
        return record
