"""Deployment-specific admission registry; external producers cannot impersonate internal sources."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Capability:
    event_type: str
    source: str
    ingress: str = 'internal'


class EventProfile:
    def __init__(self, deployment, capabilities):
        self.deployment = deployment
        self.capabilities = {entry.event_type: entry for entry in capabilities}

    def require(self, event_type, ingress):
        entry = self.capabilities.get(event_type)
        if entry is None or entry.ingress != ingress:
            raise PermissionError(f'事件类型不允许通过此入口：{event_type}')
        return entry

    def describe(self):
        return {'deployment': self.deployment,
                'events': [vars(entry) for entry in self.capabilities.values()]}


TRIGGER_TYPES = {
    'manual': 'automation.manual', 'once': 'timer.fired',
    'daily': 'timer.fired', 'weekly': 'timer.fired',
    'file': 'workspace.file.stable', 'process_exit': 'execution.exited',
    'run_finished': 'run.finished',
}


def deployment_profile(deployment, *, files=True):
    common = [
        Capability('message.received', 'conversation'),
        Capability('approval.decided', 'approval_command'),
        Capability('execution.resume_requested', 'resume_command'),
        Capability('automation.manual', 'automation'),
        Capability('timer.fired', 'timer'),
        Capability('execution.exited', 'execution'),
        Capability('run.finished', 'runtime'),
    ]
    if deployment == 'local':
        external = Capability('local.signal', 'local_integration', 'authenticated')
        file_source = 'local_workspace'
    elif deployment == 'cloud':
        external = Capability('webhook.received', 'webhook_adapter', 'authenticated')
        file_source = 'workspace_connector'
    else:
        raise ValueError('Unknown event deployment')
    if files:
        common.append(Capability('workspace.file.stable', file_source))
    return EventProfile(deployment, [*common, external])
