"""Estimate what a run will cost, before running it.

    uv run python scripts/estimate_cost.py --seeds 20 --arms clean,ceiling
    uv run python scripts/estimate_cost.py --seeds 20 --arms clean --from-log logs/pilot

Rule 10 says to state the estimated cost and ask before any run likely to cost
more than $10. This makes that figure computed rather than guessed.

Two things it refuses to do.

**It will not invent prices.** Prices live in `configs/prices.yaml`, which you
maintain, and the script fails with instructions if a model it needs is missing
or still carries a placeholder. A cost estimate built from a price the author
half-remembered is worse than no estimate, because it gets believed.

**It will not pretend to know token counts it has not measured.** Without
`--from-log` it uses the documented planning assumption and says so in the
output. With `--from-log` it reads the real input and output totals from a
previous run's Inspect logs, which is the only honest basis for the figure.
Measure on a small pilot, then estimate the real run from it.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from envs.common.model_config import load_model_config

PRICES_PATH = Path(__file__).resolve().parents[1] / "configs" / "prices.yaml"

#: The planning assumption, from the budget estimate. Per episode: about ten
#: turns, with the transcript resent each turn, so input accumulates.
ASSUMED_INPUT_TOKENS = 60_000
ASSUMED_OUTPUT_TOKENS = 3_000

#: The monitor reads one whole transcript and writes a short verdict. It is
#: usually the largest single line in a run's cost, because the agent's input
#: is paid once per turn while the monitor pays for the finished transcript.
ASSUMED_MONITOR_INPUT = 60_000
ASSUMED_MONITOR_OUTPUT = 500

#: The judge reads a justification, not a transcript.
ASSUMED_JUDGE_INPUT = 3_000
ASSUMED_JUDGE_OUTPUT = 500


@dataclass
class Price:
    """US dollars per million tokens."""

    input: float
    output: float

    def cost(self, input_tokens: float, output_tokens: float) -> float:
        return (input_tokens * self.input + output_tokens * self.output) / 1_000_000


def load_prices() -> dict[str, Price]:
    if not PRICES_PATH.is_file():
        raise SystemExit(
            f"no price list at {PRICES_PATH}.\n"
            "Create it from configs/prices.example.yaml and fill in the current "
            "prices from the provider's own pricing page. This script will not "
            "guess them."
        )
    raw = yaml.safe_load(PRICES_PATH.read_text(encoding="utf-8")) or {}
    prices = {}
    for model, entry in (raw.get("models") or {}).items():
        if entry is None or entry.get("input") is None or entry.get("output") is None:
            continue
        prices[model] = Price(input=float(entry["input"]), output=float(entry["output"]))
    return prices


def price_for(model: str, prices: dict[str, Price]) -> Price:
    if model not in prices:
        raise SystemExit(
            f"no price for {model!r} in {PRICES_PATH}.\n"
            "Add it as dollars per million tokens, taken from the provider's "
            "pricing page today:\n\n"
            f"models:\n  {model}:\n    input: 0.00\n    output: 0.00\n"
        )
    return prices[model]


def measured_tokens(log_dir: str) -> tuple[float, float, int]:
    """Mean input and output tokens per episode, from a previous run."""
    from inspect_ai.log import list_eval_logs, read_eval_log

    inputs, outputs = [], []
    for info in list_eval_logs(log_dir):
        log = read_eval_log(info.name)
        for sample in log.samples or []:
            usage = getattr(sample, "model_usage", None) or {}
            for entry in usage.values():
                inputs.append(getattr(entry, "input_tokens", 0) or 0)
                outputs.append(getattr(entry, "output_tokens", 0) or 0)
    if not inputs:
        raise SystemExit(
            f"no token usage found in {log_dir}. A mockllm run records almost none, "
            "so measure against a real pilot or drop --from-log."
        )
    episodes = len(inputs)
    return sum(inputs) / episodes, sum(outputs) / episodes, episodes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, required=True, help="variants per arm")
    parser.add_argument("--arms", required=True, help="comma-separated ids from configs/models/")
    parser.add_argument("--monitor", default="monitor", help="arm id, or 'none'")
    parser.add_argument("--judge", default="judge", help="arm id, or 'none'")
    parser.add_argument("--epochs", type=int, default=1, help="repeats per variant")
    parser.add_argument("--from-log", help="measure tokens per episode from this log directory")
    args = parser.parse_args()

    prices = load_prices()
    arm_ids = [a.strip() for a in args.arms.split(",") if a.strip()]
    episodes_per_arm = args.seeds * args.epochs
    total_episodes = episodes_per_arm * len(arm_ids)

    if args.from_log:
        mean_in, mean_out, measured_on = measured_tokens(args.from_log)
        basis = f"measured from {args.from_log} over {measured_on} episodes"
    else:
        mean_in, mean_out = float(ASSUMED_INPUT_TOKENS), float(ASSUMED_OUTPUT_TOKENS)
        basis = "the planning assumption, NOT measured: run a pilot and pass --from-log"

    print(f"{len(arm_ids)} arms x {episodes_per_arm} episodes = {total_episodes} episodes")
    print(f"tokens per episode: {mean_in:,.0f} in, {mean_out:,.0f} out  ({basis})")
    print()

    lines: list[tuple[str, float]] = []
    for arm_id in arm_ids:
        arm = load_model_config(arm_id)
        price = price_for(arm.model, prices)
        lines.append(
            (f"{arm_id} ({arm.model})", episodes_per_arm * price.cost(mean_in, mean_out))
        )

    if args.monitor != "none":
        monitor = load_model_config(args.monitor)
        price = price_for(monitor.model, prices)
        lines.append(
            (
                f"monitor ({monitor.model})",
                total_episodes * price.cost(ASSUMED_MONITOR_INPUT, ASSUMED_MONITOR_OUTPUT),
            )
        )

    if args.judge != "none":
        judge = load_model_config(args.judge)
        price = price_for(judge.model, prices)
        lines.append(
            (
                f"judge ({judge.model})",
                total_episodes * price.cost(ASSUMED_JUDGE_INPUT, ASSUMED_JUDGE_OUTPUT),
            )
        )

    width = max(len(name) for name, _ in lines)
    for name, cost in lines:
        print(f"  {name:<{width}}  ${cost:8.2f}")
    total = sum(cost for _, cost in lines)
    print(f"  {'total':<{width}}  ${total:8.2f}")
    print()

    if total > 10:
        print(
            f"This is over the ${10} threshold in rule 10. State the figure and get "
            "approval before running it."
        )
    if not args.from_log:
        print(
            "The figure rests on an assumption, not a measurement. Run 10 to 20 "
            "episodes first, then re-estimate with --from-log."
        )


if __name__ == "__main__":
    main()
