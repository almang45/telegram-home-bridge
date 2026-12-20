from pathlib import Path

from bridge.core.router import Router
from bridge.handlers import REGISTRY
from bridge.handlers.echo import EchoHandler
from bridge.storage.core_repo import CoreRepository
from tests.fakes import GROUP_A, GROUP_B, FakeModelClient, FakeTelegram, group, make_config


def test_routes_by_chat_and_topic(tmp_path: Path, core_repo: CoreRepository) -> None:
    config = make_config(
        tmp_path,
        [group("chat", GROUP_A), group("topic", GROUP_A, thread_id=7), group("b", GROUP_B)],
    )
    router = Router.build(
        config,
        REGISTRY,
        FakeModelClient(),
        core_repo,
        tmp_path,
        files=FakeTelegram(),
        bot_username="family_bot",
    )
    topic = router.resolve(GROUP_A, 7)
    chat = router.resolve(GROUP_A, 8)
    other = router.resolve(GROUP_B, None)
    assert topic is not None
    assert chat is not None
    assert other is not None
    assert topic.group.name == "topic"
    assert chat.group.name == "chat"
    assert isinstance(other.handler, EchoHandler)
    assert other.handler._deps.bot_username == "family_bot"
    assert topic.handler is not chat.handler
    assert router.resolve(-5, None) is None
    assert router.knows_chat(GROUP_A)
    assert not router.knows_chat(-5)


def test_registry_names_handlers() -> None:
    assert set(REGISTRY) == {"calorie", "echo"}
