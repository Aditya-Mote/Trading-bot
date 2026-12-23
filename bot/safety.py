"""What the portfolio bot remembers between runs, and the guards around it."""

import datetime as dt
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# Limits as a share of the money the bot trades with. In the 2020-26 backtest the
# worst day was -4% and the worst drop -20%, so neither should trip in normal use.
MAX_DAILY_LOSS = 0.08
MAX_DROP = 0.30
# Close a short once its price is 50% above the entry. Tighter stops, and any stop
# on longs, lost money in the backtest (see research/README.md).
SHORT_STOP = 0.5


@dataclass
class State:
    """Saved after every change, so a restart carries on where the bot left off."""
    symbols: list[str] = field(default_factory=list)   # every coin the bot has traded
    shorts: list[str] = field(default_factory=list)    # shorts held at the last look
    blocked: dict[str, str] = field(default_factory=dict)  # stopped coin -> date it may return
    day: str = ""                # UTC day that day_equity belongs to
    day_equity: float = 0.0
    peak_equity: float = 0.0
    paused_day: str = ""         # day on which the daily loss limit was hit

    @classmethod
    def load(cls, path: Path) -> "State":
        if not path.is_file():
            return cls()
        try:
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError) as e:
            raise SystemExit(f"{path.name} can't be read ({e}). Close the bot's positions "
                             "on Binance, delete that file and start again.")

    def save(self, path: Path) -> None:
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(asdict(self), f)
            f.flush()
            os.fsync(f.fileno())    # survives a power cut
        os.replace(temporary, path)


class InstanceLock:
    """Stops two copies trading at once. The system frees it if the bot crashes."""

    def __init__(self, path: Path):
        self.file = path.open("a+")
        try:
            if os.name == "nt":
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise SystemExit("The portfolio bot is already running in another window.")


def next_rebalance(day: dt.date, weekday: int) -> str:
    """The first rebalance day on or after this one."""
    return (day + dt.timedelta(days=(weekday - day.weekday()) % 7)).isoformat()
