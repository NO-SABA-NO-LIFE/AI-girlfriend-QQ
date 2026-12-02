"""Report deterministic shadow outcomes for labelled, de-identified JSONL turns."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from math import sqrt
from pathlib import Path
from statistics import quantiles
from time import perf_counter_ns
from typing import Any

from atri_qq_bot.helldivers.core.chat_glossary import GlossarySnapshot, VerifiedQuote


def wilson_interval(count: int, total: int) -> tuple[float, float] | None:
    if not total:
        return None
    z = 1.959963984540054
    proportion = count / total
    factor = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / factor
    radius = z * sqrt(proportion * (1 - proportion) / total + z * z / (4 * total**2)) / factor
    return max(0.0, center - radius), min(1.0, center + radius)


def rate(count: int, total: int) -> dict[str, Any]:
    return {
        "count": count, "total": total,
        "point_estimate": count / total if total else None,
        "wilson_95": wilson_interval(count, total),
    }


def replay(path: Path) -> dict[str, Any]:
    snapshot = GlossarySnapshot.load()
    positive = negative = linked = false_injection = 0
    outcomes: Counter[str] = Counter()
    timings: list[float] = []
    errors: list[int] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        expected_ids = row["expected_entity_ids"]
        if not isinstance(expected_ids, list) or not all(isinstance(item, str) for item in expected_ids):
            raise ValueError(f"row {number}: expected_entity_ids must be an array of strings")
        expected = set(expected_ids)
        quote_text = row.get("verified_quote")
        begin = perf_counter_ns()
        result = snapshot.resolve(row["text"], quote=VerifiedQuote(quote_text) if quote_text else None)
        timings.append((perf_counter_ns() - begin) / 1_000_000)
        outcomes[result.reason] += 1
        if expected:
            positive += 1
            exact = bool(result.prompt_hint) and expected == {item.entity_id for item in result.confirmed}
            linked += exact
            if not exact:
                errors.append(number)
        else:
            negative += 1
            false_injection += bool(result.prompt_hint)
            if result.prompt_hint:
                errors.append(number)
    return {
        "data_version": snapshot.data_version,
        "positive_entity_recall": rate(linked, positive),
        "negative_false_injection": rate(false_injection, negative),
        "decision_reasons": dict(outcomes),
        "error_fixture_rows": errors,
        "fixture_turns": positive + negative,
        "p95_matching_ms": quantiles(timings, n=100, method="inclusive")[94] if len(timings) > 1 else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.fixtures), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
