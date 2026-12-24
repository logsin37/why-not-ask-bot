import asyncio

import support
from bridge import main
from bridge.domain import Account, InboundMessage


def test_discovery_reports_only_id_probe_and_closes_connection(monkeypatch, capsys):
    async def scenario():
        stopping = asyncio.Event()
        closed = asyncio.Event()
        access = {"roles": {"chat": {"resources": []}}, "default_role": "chat"}
        account = Account(id="demo", bot_id="bot", secret_env="BOT_SECRET", enabled=False, access=access)
        original_access = account.access.model_dump()
        monkeypatch.setattr(main, "shutdown_event", lambda: stopping)

        class ProbeChannel:
            def __init__(self, connected_account, secret, receive):
                assert connected_account.enabled
                assert connected_account.id == "demo"
                assert secret == "fake-bot-secret"
                self.receive = receive

            async def run(self):
                try:
                    self.receive(InboundMessage("demo", "ordinary", "single", "private-user", "private-user", "私人正文"))
                    self.receive(InboundMessage("demo", "probe-single", "single", "user-id", "user-id", "识别ID"))
                    self.receive(InboundMessage("demo", "probe-group", "group", "group-id", "member-id", "识别ID"))
                    stopping.set()
                    await asyncio.Future()
                finally:
                    closed.set()

        monkeypatch.setattr(main, "WeCom", ProbeChannel)
        await main.discover(account, "fake-bot-secret")
        assert closed.is_set()
        assert not account.enabled
        assert account.access.model_dump() == original_access

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert '单聊：userid="user-id"' in output
    assert '群聊：userid="member-id"  chatid="group-id"' in output
    assert "private-user" not in output
    assert "私人正文" not in output
    assert "fake-bot-secret" not in output


def test_discovery_cli_needs_only_the_selected_bot_and_starts_no_bridge(tmp_path, monkeypatch):
    home = tmp_path / "app"
    settings = support.settings_for(home)
    repository = main.Repository.open(main.state_directory(settings.home) / "bridge.sqlite",
                                      main.Vault(support.TEST_KEY), root=settings.root, app_home=settings.home)
    try:
        support.seed(repository, code="demo", bot_id="bot", secret="fake-bot-secret", enabled=False)
    finally:
        repository.close()
    calls = []

    async def discover(account, secret):
        calls.append((account.id, secret))

    def unexpected(*args, **kwargs):
        raise AssertionError("识别模式不应启动桥接任务循环、审核器或 OpenCode 客户端")

    monkeypatch.setattr("sys.argv", ["bridge", "--home", str(home), "--discover", "demo"])
    monkeypatch.setattr(main.os, "umask", lambda mask: None)
    monkeypatch.setattr(main, "discover", discover)
    monkeypatch.setattr(main, "Store", unexpected)
    monkeypatch.setattr(main, "Reviewer", unexpected)
    monkeypatch.setattr(main, "OpenCode", unexpected)
    assert main.main() == 0
    assert calls == [("demo", "fake-bot-secret")]
