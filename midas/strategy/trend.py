"""The one trend decision the live core book and its backtest share.

A slice that is not held is entered only above average x (1 + b); a held
slice is left only below average x (1 - b); in between it keeps its state
(b = band / 100). With no band this is the bare `close > average` rule.
Evidence for 1%: over 2005-2026 it cut slice switches by about 30% (185 to
130) with no detectable change in return or drawdown; it is a
whipsaw filter, not a return claim.

Kept free of settings, models and pandas so midas.strategy.core (live) and
midas.research.strategies (backtest) can both import it.
"""

from __future__ import annotations


def trend_state(last: float, sma: float, held: bool, band_pct: float) -> bool:
    """Whether the slice should be held after reading `last` against `sma`,
    given whether it is held now. Band 0 ignores `held`: `last > sma`."""
    if band_pct < 0:
        raise ValueError(f"trend band must not be negative, got {band_pct}")
    b = band_pct / 100.0
    if b == 0:
        return last > sma
    if held:
        return not last < sma * (1.0 - b)
    return last > sma * (1.0 + b)
