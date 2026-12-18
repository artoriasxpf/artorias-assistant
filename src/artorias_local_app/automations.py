"""Local composition adapter; the rule engine is shared by all deployments."""
from artorias_runtime.automations.service import Automations as RuntimeAutomations, Rule, next_weekly
from artorias_runtime.automations.http import local_router as router
from artorias_device.workspace.file_events import snapshot
from artorias_runtime.event_intake.capabilities import deployment_profile
from artorias_runtime.event_intake.service import EventIntake


class LocalAutomationService(RuntimeAutomations):
    def __init__(self, store, clock=None):
        import time
        clock = clock or time.time
        intake = EventIntake(store,deployment_profile("local"),clock=clock)
        super().__init__(store, clock, file_source=self.scan, local_dispatch=True,intake=intake)

    def scan(self, workspace, rule):
        if workspace['kind'] != 'device_fs' or workspace['location_id'] != self.catalog.device_id:
            raise ValueError('文件监听仅支持本机工作空间')
        return snapshot(workspace['root'], rule.directory, rule.suffix)

# Compatibility with the preceding local release.
Automations = LocalAutomationService
