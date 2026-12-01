class CriterionReferenceError(ValueError):
    def __init__(self, step_key, effective_ids, issues):
        fields = ', '.join(f"{issue['field']} ({issue['reason']}): {', '.join(issue['ids'])}"
                           for issue in issues)
        super().__init__(f'Unknown or ambiguous criterion reference in step {step_key}: {fields}')
        self.details = {
            'stage': 'plan_install',
            'code': 'invalid_criterion_reference',
            'step_key': step_key,
            'effective_criterion_ids': sorted(effective_ids),
            'issues': issues,
        }
