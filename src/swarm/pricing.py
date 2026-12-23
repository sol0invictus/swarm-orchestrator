"""What a turn cost when the harness does not say: tokens times the price set in `[prices]`.

There are no built-in prices. A model with no entry is never priced, and a dollar limit that needs a
price for a model in use is a config error that names the model (`check`).
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config, Price


def estimate(price: "Price", tokens_in: int, cached_in: int, tokens_out: int) -> float:
    """Dollars for one turn. `cached_in` is the part of `tokens_in` that was read from a cache."""
    fresh = max(0, tokens_in - cached_in)
    cached = price.input if price.cached_input is None else price.cached_input
    return (fresh * price.input + cached_in * cached + tokens_out * price.output) / 1e6


def check(cfg: "Config", reports_cost) -> str:
    """What is wrong with the dollar limits and the prices, or "". `reports_cost(harness)` says whether
    a harness reports its own cost; the others need a price for each model that will run."""
    lim = cfg.limits
    if not (lim.max_usd or lim.max_usd_per_turn or lim.max_run_usd):
        return ""
    for spec in cfg.templates.values():
        if not reports_cost(spec.harness) and spec.model not in cfg.prices:
            return (
                f"agent {spec.name}: a dollar limit is set and {spec.harness} does not report cost, "
                f'so model {spec.model!r} needs a price: add [prices."{spec.model}"] with input, cached_input, output'
            )
    return ""
