"""The move to a server: two copies must never be able to trade at once."""

import sys

import pytest

from bot import move_to_server as move, portfolio
from bot.safety import InstanceLock


class FakeServer:
    """Stands in for ssh and scp. `fail` names the step that goes wrong."""

    def __init__(self, folder, fail=None, answers="200 a\n200 b\n"):
        self.folder, self.fail, self.answers = folder, fail, answers
        self.copied, self.started, self.moved_before_start = [], False, None

    def __call__(self, address, user, key):
        self.login = f"{user}@{address}"
        return self

    def read(self, command):
        if "curl" in command:
            return (255, "") if self.fail == "login" else (0, self.answers)
        return 0, "active\n" if self.fail == "running" else "inactive\n"

    def run(self, command):
        if "systemctl enable" in command:
            self.started = True
            self.moved_before_start = move.MOVED_FILE.is_file()
            return int(self.fail == "start")
        step = "check" if "--check" in command else "install"
        return int(self.fail == step)

    def copy(self, files):
        with pytest.raises(SystemExit):     # the bot here can't start while files are copied
            InstanceLock(move.LOCK_FILE)
        self.copied = [f.name for f in files]
        return int(self.fail == "copy")

    def by_hand(self, command):
        return f'ssh {self.login} "{command}"'


@pytest.fixture
def laptop(tmp_path, monkeypatch):
    for name in ("STATE_FILE", "HISTORY_FILE", "HALT_FILE", "LOCK_FILE", "MOVED_FILE"):
        monkeypatch.setattr(move, name, tmp_path / getattr(move, name).name)
    monkeypatch.setattr(portfolio, "MOVED_FILE", move.MOVED_FILE)
    monkeypatch.setattr(move, "REQUIRED", [tmp_path / ".env", move.STATE_FILE])
    monkeypatch.setattr(move, "OPTIONAL", [move.HISTORY_FILE, move.HALT_FILE])
    monkeypatch.setattr(move, "find_key", lambda: None)
    for name in (".env", "portfolio_state.json", "portfolio_history.csv"):
        (tmp_path / name).write_text("{}")
    monkeypatch.setattr(sys, "argv", ["move_to_server", "203.0.113.7"])

    def start(**kwargs):
        server = FakeServer(tmp_path, **kwargs)
        monkeypatch.setattr(move, "Server", server)
        return server
    return start


@pytest.mark.parametrize("args", [[], ["--check"], ["--once"], ["--close"], ["--resume"]])
def test_after_the_move_the_bot_here_refuses_to_run(laptop, monkeypatch, args):
    server = laptop()
    move.main()
    assert server.started and server.moved_before_start
    assert server.copied == [".env", "portfolio_state.json", "portfolio_history.csv"]
    monkeypatch.setattr(sys, "argv", ["portfolio", *args])
    with pytest.raises(SystemExit, match="now runs on the server ubuntu@203.0.113.7"):
        portfolio.main()


@pytest.mark.parametrize("fail", ["login", "running", "install", "copy", "check"])
def test_a_failure_before_the_start_leaves_the_bot_here_usable(laptop, fail):
    server = laptop(fail=fail)
    with pytest.raises(SystemExit):
        move.main()
    assert not server.started and not move.MOVED_FILE.exists()
    InstanceLock(move.LOCK_FILE).file.close()   # free again


@pytest.mark.parametrize("answers", ["451 a\n451 b\n", "200 a\n451 b\n", "200 a\n", ""])
def test_a_country_that_binance_blocks_is_caught_first(laptop, answers):
    server = laptop(answers=answers)
    with pytest.raises(SystemExit, match="another region"):
        move.main()
    assert not server.copied and not server.started


def test_if_the_start_is_not_confirmed_the_bot_here_stays_off(laptop):
    laptop(fail="start")
    with pytest.raises(SystemExit, match="did not confirm"):
        move.main()
    assert move.MOVED_FILE.exists()


def test_waits_until_the_bot_here_is_stopped(laptop, monkeypatch):
    server, running = laptop(), InstanceLock(move.LOCK_FILE)

    def stop_it(prompt):
        assert not server.copied and "Ctrl+C" in prompt
        running.file.close()
    monkeypatch.setattr("builtins.input", stop_it)
    move.main()
    assert server.started
