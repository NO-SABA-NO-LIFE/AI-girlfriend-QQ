"""Validate the offline pilot bundle and print its Markdown coverage report."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from atri_qq_bot.helldivers.core.glossary_assets import (
    GlossaryAssets,
    load_glossary_assets,
)


def coverage_report(bundle: GlossaryAssets) -> str:
    display_by_id = {name.entity_id: name for name in bundle.display_names}
    covered = sum(candidate.entity_id in display_by_id for candidate in bundle.candidates)
    strong = [candidate for candidate in bundle.candidates if candidate.strength == "strong"]
    lines = [
        "# HD2 chat glossary pilot coverage",
        "",
        f"Bundle version `{bundle.data_version}`",
        "",
        f"- Enabled alias-to-entity candidates with a local display name {covered}/{len(bundle.candidates)}",
        f"- Enabled entities {len(display_by_id)}",
        f"- Explicit strong aliases {len(strong)}",
        f"- Legacy entities {bundle.legacy_count}",
        f"- Original legacy alias values {bundle.legacy_alias_count}",
        f"- Legacy entities missing `nameZh` {len(bundle.legacy_missing_names)}",
        f"- Deferred legacy entities {len(bundle.deferred_legacy_ids)}",
        "",
        "Run with the project installed and Python 3.11.2 using `python tools/validate_hd2_chat_glossary.py`.",
        "The bundled assets are read from the installation. Use `--assets-dir` to validate an unpublished bundle.",
        "The validator exits nonzero on invalid assets and lists any enabled entities missing local names.",
        "",
        "The pilot keeps the reviewed examples and their disambiguation cases in scope first.",
        "If a deferred term is the only game clue, the glossary cannot confirm it or add a hint.",
        "The remaining impact on real pilot turns is unknown until a de-identified corpus is available.",
        "Report uncovered terms separately before scoring or expanding the frozen pilot set.",
        "Deferred entities and aliases are unavailable to the chat glossary. Existing Wiki and equipment lookups keep their full vocabulary.",
        "The coverage denominator includes every enabled alias-to-entity mapping after explicit alias withdrawals.",
        "",
        "## Enabled display names",
        "",
        "| Entity | Display name | Language | Local source |",
        "| --- | --- | --- | --- |",
    ]
    for name in bundle.display_names:
        citation = f"[Source]({name.source})" if name.source.startswith("https://") else f"`{name.source}`"
        lines.append(f"| `{name.entity_id}` | {name.display_name} | `{name.language}` | {citation} |")
    lines.extend((
        "",
        "The pilot uses the confirmed English name for 电喷 pending verification in the target game's Simplified Chinese armory.",
        "The historical screenshot shows ARC-12雷霆. Its game version has not been independently pinned to the pilot version.",
        "After verification, use ARC-12 雷霆 as the display name and retain ARC-12 Blitzer as an English fallback.",
        "[Historical screenshot](https://i0.hdslb.com/bfs/article/b7c16cb5e77378f4a2f180ba05a70211362621263.png@1192w) · "
        "[Chinese equipment Wiki](https://helldivers.wiki.gg/zh/wiki/ARC-12_Blitzer)",
        "",
        "## Explicit strong aliases",
        "",
        "| Alias | Entity | Mapping source | Positive examples | Negative examples |",
        "| --- | --- | --- | --- | --- |",
    ))
    for candidate in strong:
        positives = " / ".join(candidate.positive_examples)
        negatives = " / ".join(candidate.negative_examples)
        lines.append(
            f"| {candidate.alias} | `{candidate.entity_id}` | [Source]({candidate.review_source}) "
            f"| {positives} | {negatives} |"
        )
    lines.extend(("", "## Deferred legacy entities", ""))
    lines.extend(f"- `{entity_id}`" for entity_id in bundle.deferred_legacy_ids)
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets-dir", type=Path)
    args = parser.parse_args()
    try:
        bundle = load_glossary_assets(args.assets_dir)
    except (OSError, ValueError) as exc:
        print(f"Glossary validation failed: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(coverage_report(bundle))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
