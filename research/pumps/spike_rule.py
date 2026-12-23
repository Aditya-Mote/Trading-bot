"""The spike-fade rule. Fixed before the 2026 data was opened; do not tune it on 2026."""

from dataclasses import dataclass

BARS_PER_DAY = 288    # five-minute candles


@dataclass(frozen=True)
class SpikeRule:
    # (candles, rise): a spike is +10% in 15 minutes, +20% in 1 hour or +30% in 4 hours
    jumps: tuple = ((3, 0.10), (12, 0.20), (48, 0.30))
    quiet_range: float = 0.40    # the week before stayed within a 40% range
    min_age_days: int = 180
    cooldown_days: int = 3
    hold_bars: int = BARS_PER_DAY
    stop: float = 0.50           # buy back if the price rises this far above entry
    share: float = 0.05          # of capital per trade
    max_open: int = 10


RULE = SpikeRule()
