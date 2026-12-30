"""Expose workspace executors as DeepAgents tools."""
from typing import Annotated, Literal
from time import monotonic

from langchain_core.tools import tool
from langgraph.types import interrupt
from artorias_runtime.permissions import tool_call
from pydantic import BaseModel, ConfigDict, Field

from .schemas.execution import CommandArguments, RunPythonArguments
from .executor import WorkspaceToolExecutor
from .change_plans import ChangePlans, PlanArguments
from .project_analysis import (
    InventoryArguments, ProjectAnalysis, ReadArguments, SearchArguments, SearchFileArguments, stopped,
)
from .files import json_bytes


READ_PATH = "Required authorized file path: workspace-relative, local absolute, or workspace://ID/path."
WRITE_PATH = "Required file path with write access. Prefer workspace-relative paths."
DIRECTORY_PATH = "Defaults to workspace root. Accepts an authorized relative path, local absolute path, or workspace://ID/path."


class DirectoryArguments(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(default='.', description=DIRECTORY_PATH)


def build_tools(ws, emit, *, execution_service=None):
    executor = WorkspaceToolExecutor(ws)

    def file_operation(path, action, directory, operation):
        call_id = tool_call.get()
        if not call_id:
            return operation()
        return executor.file_operation(call_id, path, action, directory, operation, interrupt)

    analysis = ProjectAnalysis(ws, executor.files)
    changes = ChangePlans(ws)

    def measure(name, operation):
        started = monotonic()
        result = operation()
        if result.get('rejected'):
            result = stopped('permission_denied')
        emit('runtime.tool_metrics', {
            'name': name, 'call_id': tool_call.get(),
            'duration_ms': round((monotonic() - started) * 1000, 2),
            'serialized_bytes': len(json_bytes(result)),
            'hits': len(result.get('hits', [])),
            'coverage': result['coverage'], 'stop_reason': result['stop_reason'],
        })
        return result

    @tool(args_schema=InventoryArguments)
    def project_inventory(**kwargs) -> dict:
        """Summarize authorized directory metadata before planning or reading. Paths are relative to root and counts cover one page. Example: {"root":"docs","max_depth":2}. Do not use inventory_id as cursor."""
        args = InventoryArguments(**kwargs)
        if args.snapshot_page:
            return file_operation(args.root, 'read', True, lambda: analysis.snapshot_page(args))
        return measure('project_inventory', lambda: file_operation(
            args.root, 'read', True, lambda: analysis.inventory(args),
        ))

    @tool(args_schema=SearchArguments)
    def project_search(**kwargs) -> dict:
        """Find candidate files or text lines in an authorized directory scope before reading the source. root must be a directory, never a file path; for one known file use project_search_file. For literal punctuation, use {"query":".md)","mode":"literal"} to avoid regex errors."""
        args = SearchArguments(**kwargs)
        if args.snapshot_page:
            return file_operation(args.root or '.', 'read', True, lambda: analysis.snapshot_page(args))
        inventory = analysis.inventory_options(args.inventory_id) if args.inventory_id else None
        root = args.root or (inventory['root'] if inventory else '.')
        return measure('project_search', lambda: stopped('cursor_expired') if args.inventory_id and not inventory
                       else file_operation(root, 'read', True, lambda: analysis.search(args, inventory)))

    @tool(args_schema=SearchFileArguments)
    def project_search_file(**kwargs) -> dict:
        """Search one known file by literal text or regex, returning matching lines with context and pagination. Use when the file is known but the line is not; for reading a known range use project_read. Example: {"path":"src/index.ts","mode":"regex","query":"^export function","context_lines":0}."""
        args = SearchFileArguments(**kwargs)
        return measure('project_search_file', lambda: file_operation(
            args.path, 'read', False, lambda: analysis.search_file(args),
        ))

    @tool(args_schema=ReadArguments)
    def project_read_many(**kwargs) -> dict:
        """Read known ranges from authorized text files, such as search hits. Example: {"items":[{"path":"orders.csv","line_start":1,"line_count":6}]}. Check each status. Do not send the response field unit. Use project_read for byte paging."""
        args = ReadArguments(**kwargs)
        paths = dict.fromkeys(item.path for item in args.items)
        return measure('project_read_many', lambda: analysis.read_many(
            args, executor.read_permissions(tool_call.get(), paths, interrupt),
        ))

    @tool
    def project_tree(
        path: Annotated[str, Field(description=DIRECTORY_PATH)] = '.',
        max_depth: Annotated[int, Field(ge=0, description='Default 2. Tree depth. Use 0 for no entries or 1 for direct children.')] = 2,
        max_entries: Annotated[int, Field(ge=1, le=1000, description='Default 200. Maximum returned entries. Reduce scope if truncated.')] = 200,
        include_hidden: Annotated[bool, Field(description='Default false. Enable to include dotfiles and dot directories.')] = False,
    ) -> dict:
        """Browse an authorized directory tree to learn its layout before targeted reads."""
        return file_operation(path, 'read', True, lambda: executor.tree(
            path, max_depth=max_depth, max_entries=max_entries, include_hidden=include_hidden,
        ))

    @tool(args_schema=DirectoryArguments)
    def project_list(path: str = '.') -> dict:
        """List all immediate entries in one authorized directory, including hidden entries and file sizes when available. Use project_tree if the directory may be large. Symlinks and special files are omitted."""
        return file_operation(path, 'read', True, lambda: executor.list_directory(path))

    @tool
    def project_read(
        path: Annotated[str, Field(description=READ_PATH)],
        offset: Annotated[int, Field(description='Default 0. Zero-based start in unit. Resume at next_offset for characters or next_start for bytes.')] = 0,
        limit: Annotated[int, Field(description='Default 2000. Max units per page. Character range 1-4000, byte range 4-4096.')] = 2000,
        expected_version: Annotated[str | None, Field(description='Required when offset > 0. Copy version from the previous page of this file and unit.')] = None,
        unit: Annotated[Literal["unicode_character", "byte"], Field(description='Default unicode_character. Use byte for large UTF-8 files. Keep the same unit across pages.')] = "unicode_character",
    ) -> dict:
        """Read one page of authorized UTF-8 text. Use for source checks or sequential reads. Inspect binary files through directory metadata.
        First page: {"path":"guide.md"}. If it returns next_offset=1600 and version="v1", send {"path":"guide.md","offset":1600,"expected_version":"v1"}.
        Common errors: omitting expected_version or computing offset+limit. Stop when the continuation is null. Restart at offset 0 if the version changes.
        """
        return file_operation(path, 'read', False,
                              lambda: analysis.byte_page(path, offset, limit, expected_version) if unit == 'byte'
                              else executor.read(path, offset, limit, expected_version))

    @tool
    def project_write(
        path: Annotated[str, Field(description=WRITE_PATH)],
        content: Annotated[str, Field(description='Required complete replacement text. Empty creates an empty file.')],
    ) -> dict:
        """Create or replace an authorized UTF-8 file with version history. Read existing files before replacing them. Use project_edit for targeted changes."""
        return file_operation(path, 'write', False, lambda: executor.write(path, content))

    @tool
    def project_edit(
        path: Annotated[str, Field(description=WRITE_PATH)],
        old: Annotated[str, Field(description='Required nonempty exact source text. Include enough context to match once.')],
        new: Annotated[str, Field(description='Required replacement text. Empty removes the match.')],
        expected_version: Annotated[str | None, Field(description='Optional version from the read result. A mismatch stops the edit.')] = None,
    ) -> dict:
        """Replace a single exact match in an authorized UTF-8 file. Read first. If there are zero or multiple matches, reread and choose a more specific source span."""
        return file_operation(path, 'write', False, lambda: executor.edit(path, old, new, expected_version))

    @tool
    def project_delete(path: Annotated[str, Field(description=WRITE_PATH)]) -> str | dict:
        """Delete one authorized file and retain its previous version. Use after confirming the exact file to remove."""
        return file_operation(path, 'write', False, lambda: executor.delete(path))

    @tool
    def project_move(
        source: Annotated[str, Field(description='Required existing regular file path with write access.')],
        destination: Annotated[str, Field(description='Required full target file path. The parent must exist and the target must be absent. Requires write access.')],
        expected_source_version: Annotated[str | None, Field(description='Optional source version from the read result. A mismatch stops the move.')] = None,
    ) -> dict:
        """Move or rename a regular file on the same client, including across authorized local workspaces. Use change_id from the result to undo the move."""
        return executor.group_operation(
            tool_call.get(), [source, destination], 'write',
            ['move', source, destination, expected_source_version],
            lambda: executor.move(source, destination, expected_source_version), interrupt,
        )

    @tool
    def project_mkdir(
        path: Annotated[str, Field(description='Required target directory path within the authorized write scope.')],
        parents: Annotated[bool, Field(description='Default false. Enable to create missing ancestors within the authorized scope.')] = False,
    ) -> dict:
        """Create an authorized local directory before writing or moving into it. Safe to retry for an existing directory."""
        return file_operation(path, 'write', True, lambda: ws.mkdir(path, parents=parents))

    @tool(args_schema=PlanArguments)
    def project_change_plan(**kwargs) -> dict:
        """Preview edits to existing authorized UTF-8 files. Use for multi-file or offset-based edits. Returns diffs and plan_id without writing files. Do not use byte or line offsets for patch edits."""
        request = PlanArguments.model_validate(kwargs).request
        return executor.group_operation(
            tool_call.get(), [item.path for item in request.files], 'read',
            'change_preview', lambda: changes.preview(request), interrupt,
        )

    @tool
    def project_change_apply(plan_id: Annotated[str, Field(description='Required plan_id from project_change_plan in this session and workspace.')]) -> dict:
        """Apply a preview after reviewing its diffs and obtaining any required approval. On version conflict, reread and regenerate the plan."""
        items = changes.load(plan_id)
        return executor.group_operation(
            tool_call.get(), [item['path'] for item in items], 'write',
            ['change_apply', plan_id], lambda: changes.apply(plan_id, items), interrupt,
        )

    @tool
    def project_authorize(
        path: Annotated[str, Field(description='Required local absolute directory. Choose the smallest directory covering the needed files.')],
        access: Annotated[Literal['read', 'write'], Field(description='Default write. Pass read for inspection. Request write only for changes.')] = 'write',
    ) -> dict:
        """Request access to a local directory and its descendants when existing grants do not cover it. Retry the file operation after approval. Do not repeat denied requests."""
        return executor.authorize(path, access, interrupt, tool_call.get())

    async def run_bound(arguments, name):
        from .workspace_execution import workspace_execution

        if execution_service is None:
            raise ValueError('未配置 workspace 执行器')
        return await workspace_execution(
            execution_service, ws, arguments.tool_call_id, arguments.to_request(), interrupt, emit, name,
        )

    @tool(args_schema=RunPythonArguments)
    async def run_python(**kwargs) -> dict:
        """Run Python in a workspace sandbox after approval. Call alone in a work unit. Use for data processing or repeated computation. Example: {"code":"print(2+2)"}. Do not pass both path and code. For deliverables use workspace_rw and artifact_paths, e.g. {"path":"report.py","mode":"workspace_rw","artifact_paths":["report.csv"]}. Check published and publication_errors."""
        return await run_bound(RunPythonArguments.model_validate(kwargs), 'run_python')

    @tool(args_schema=CommandArguments)
    async def run_command(**kwargs) -> dict:
        """Run Bash in a supported workspace sandbox after approval. Call alone in a work unit. Use for project commands and pipes. Example: {"command":"pwd"}. For file output use workspace_rw and artifact_paths, e.g. {"command":"pwd > dir.txt","mode":"workspace_rw","artifact_paths":["dir.txt"]}. Check published before delivery."""
        return await run_bound(CommandArguments.model_validate(kwargs), 'run_command')

    tools = [project_inventory, project_search, project_search_file, project_read_many,
             project_tree, project_list, project_read, project_write, project_edit,
             project_delete, project_move, project_mkdir, project_change_plan,
             project_change_apply, project_authorize, run_python]
    from .artifacts import artifact_tool
    tools.append(artifact_tool(ws))
    from .workspace_execution import runner_for
    if execution_service is not None:
        bound = runner_for(execution_service,ws)
        if bound:
            available = bound.capabilities()['commands']
            run_command.description += ' Installed commands: ' + ', '.join(available)
            if available:
                tools.append(run_command)
    return tools
