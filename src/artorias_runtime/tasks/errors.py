class PlanInstallError(ValueError):
    def __init__(self, message, details):
        super().__init__(message)
        self.details = {'stage': 'plan_install', **details}


class TaskRevisionConflict(PlanInstallError):
    def __init__(self, task_id):
        super().__init__('Task revision conflict; replan required', {
            'code': 'task_revision_conflict', 'task_id': task_id,
        })


class CriterionReferenceError(PlanInstallError):
    def __init__(self, step_key, effective_ids, issues):
        fields = ', '.join(f"{issue['field']} ({issue['reason']}): {', '.join(issue['ids'])}"
                           for issue in issues)
        super().__init__(f'步骤 {step_key} 的验收标准引用无效：{fields}', {
            'code': 'invalid_criterion_reference',
            'step_key': step_key,
            'effective_criterion_ids': sorted(effective_ids),
            'issues': issues,
        })
