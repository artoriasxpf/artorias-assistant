"""Browser failure contract shared by the device and runtime."""


class BrowserError(ValueError):
    pass


class BrowserActionStopped(BrowserError):
    """An action that needs a fresh observation or reconciliation."""

    def __init__(self, reason, notice, *, execution_status='not_executed'):
        super().__init__(f'{reason}; {notice}')
        self.reason = reason
        self.notice = notice
        self.execution_status = execution_status
