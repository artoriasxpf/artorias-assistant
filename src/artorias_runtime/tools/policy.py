"""Select registered workspace tools for a planned step. Authorization stays at execution."""
READ_TOOLS = frozenset({'project_tree', 'project_list', 'project_read', 'project_inventory',
                        'project_search', 'project_search_file', 'project_read_many', 'project_glob',
                        'project_outline', 'project_navigate'})
WRITE_TOOLS = frozenset({'project_write', 'project_edit', 'project_delete', 'project_move',
                         'project_mkdir', 'project_change_apply'})
EXECUTION_TOOLS = frozenset({'run_python', 'run_command'})
CUR_TOOLS = frozenset({"delegate_computer_use"})


def step_tools(tools, groups):
    if groups is None:
        return tools
    groups = set(groups or ())
    allowed = set()
    if 'project_read' in groups:
        allowed.update(READ_TOOLS | {'project_change_plan'})
    if 'project_write' in groups:
        allowed.update(WRITE_TOOLS)
    if 'execution' in groups:
        allowed.update(EXECUTION_TOOLS)
    if 'computer_use' in groups:
        allowed.update(CUR_TOOLS)
    if groups & {'computer_use','browser','execution','project_write','project_read'}:
        allowed.add('artifact_read')
    return [item for item in tools if item.name in allowed]
