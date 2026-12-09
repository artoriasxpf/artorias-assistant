"""Client adapter boundary; the application must supply an authenticated transport.

No device filesystem is imported here. Device gateway/RPC implementation is a
separate deployment feature, not simulated by reading the server's disk.
"""


from artorias_shared.workspace import Connector, WorkspaceContext, WorkspaceFilesPort


class RemoteDeviceConnector(Connector):
    def __init__(self, device_id, client):
        self.device_id, self.client = device_id, client

    def open(self, workspace: dict, context: WorkspaceContext) -> WorkspaceFilesPort:
        if workspace['kind'] != 'device_fs' or workspace['location_id'] != self.device_id:
            raise ValueError('Device identity mismatch')
        return self.client.open_workspace(dict(workspace), context.to_wire())
