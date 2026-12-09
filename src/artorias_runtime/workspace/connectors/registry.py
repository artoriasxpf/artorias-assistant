"""Explicit registration only; importing the server never registers a device."""
from artorias_shared.workspace import ChangeLookup, Connector, ConnectorUnavailable


class ConnectorRegistry:
    def __init__(self, *, changes: ChangeLookup | None = None, resolve=None):
        self.adapters: dict[tuple[str, str], Connector] = {}
        self.changes = changes
        self.resolve = resolve

    def register(self, kind, location_id, connector: Connector):
        self.adapters[kind, location_id] = connector

    def get(self, kind, location_id) -> Connector:
        try:
            return self.adapters[kind, location_id]
        except KeyError:
            connector = self.resolve(kind, location_id) if self.resolve else None
            if connector is None:
                raise ConnectorUnavailable('目标设备或存储连接器不可用；不会改存其他空间') from None
            return connector

    def find_change(self, change_id, session_id):
        if self.changes is None:
            raise ConnectorUnavailable('未配置变更记录查询适配器')
        return self.changes.find_change(change_id, session_id)

    def list_changes(self, session_id):
        if self.changes is None:
            raise ConnectorUnavailable('未配置变更记录查询适配器')
        return self.changes.list_changes(session_id)
