import pytest


@pytest.fixture(autouse=True)
def embedded_search_for_unit_tests(monkeypatch):
    """Existing unit tests exercise transactional indexing without external services.

    Remote integration tests explicitly inject OutboxTextIndex or opt into remote mode.
    """
    monkeypatch.setenv('ARTORIAS_MEMORY_MODE', 'embedded')


@pytest.fixture(autouse=True)
def known_context_for_fake_chat_model(monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    from task_fixtures import FIXTURE_MODEL_METADATA

    monkeypatch.setattr(GenericFakeChatModel, '_artorias_model_metadata',
                        FIXTURE_MODEL_METADATA, raising=False)
