import asyncio
import json

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from artorias_local_app.bootstrap import create_engine
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tasks.models import Plan
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from task_fixtures import finish_message, plan_item


def test_file_reads_finish_through_general_work_unit(tmp_path):
    (tmp_path/'data').mkdir()
    store = Store(tmp_path/'data'/'app.sqlite')
    session = store.session()
    root = tmp_path/'workspace'
    root.mkdir()
    (root/'a.txt').write_text('source A')
    (root/'b.txt').write_text('source B')
    catalog = WorkspaceCatalog(store)
    catalog.select(session, catalog.register('fixture', str(root))['id'])
    run_id = store.submit(session, '核对文件', 'request')['id']

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            names = {tool.name for tool in tools}
            assert 'project_read' in names
            assert names.isdisjoint({'analysis_next_batch', 'record_analysis_note', 'read_analysis_notes'})
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raw = {item.tool_call_id: item for item in messages if item.type == 'tool'}

            def call(name, args, identifier):
                return AIMessage(content='', tool_calls=[dict(name=name, args=args, id=identifier)])

            if 'read-a' not in raw:
                reply = call('project_read', {'path': 'a.txt'}, 'read-a')
            elif 'read-b' not in raw:
                reply = call('project_read', {'path': 'b.txt'}, 'read-b')
            else:
                a = json.loads(raw['read-a'].content)
                b = json.loads(raw['read-b'].content)
                assert a['content'] == 'source A' and b['content'] == 'source B'
                assert 'receipt_id' not in a and 'receipt_id' not in b
                reply = finish_message('已核对')
            return ChatResult(generations=[ChatGeneration(message=reply)])

    async def plan(_):
        return Plan(kind='tasks', items=[plan_item('check', '核对文件')])

    engine = create_engine(tmp_path, store, model_factory=lambda: Model(messages=iter([]), disable_streaming=True))
    scheduler = Scheduler(store, TaskRuntime(tmp_path, store, engine, plan))

    async def drive():
        while run := store.claim():
            await scheduler.execute(run)

    asyncio.run(drive())
    assert store.query('SELECT status FROM runs WHERE id=?', (run_id,))[0]['status'] == 'completed', store.query(
        "SELECT kind,payload FROM events WHERE kind LIKE '%.failed'")
    assert 'analysis' not in Plan.model_json_schema()['$defs']['Item']['properties']
