"""把 HD2 俗称表压成一份聊天用术语小抄。

输入是仓库里的俗称资产（``community_aliases_zh.json``）、官方中文名
（``catalog.json``、战备/敌人词典），输出 ``docs/prompts/hd2_terms.md``。
这份文档不参与匹配，只在消息里出现 HD2 语境时整篇注入提示词，让模型
靠语义认词，而不是靠正则命中。

用法::

    python tools/build_hd2_terms_prompt.py --catalog ../hd2_catalog/catalog.json

``--catalog`` 缺省时会退回到仓库内的官方名词典；缺条目用最长俗称兜底。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "atri_qq_bot" / "helldivers" / "assets"
ALIASES_PATH = ASSETS / "community_aliases_zh.json"
NAMES_PATH = ASSETS / "display_names_zh.json"
ENEMIES_PATH = ASSETS / "glossary" / "enemies.json"
STRATAGEMS_PATH = ASSETS / "glossary" / "stratagems.json"
EXTRAS_PATH = ASSETS / "chat_terms_extras.json"
OUTPUT_PATH = ROOT / "docs" / "prompts" / "hd2_terms.md"

# 分组顺序按玩家讨论频率排，支援武器和战备放最前面。
KIND_ORDER = (
    "support-weapon",
    "other-stratagem",
    "primary-weapon",
    "secondary-weapon",
    "grenade",
    "body-armor",
    "enemy",
)

KIND_TITLES = {
    "support-weapon": "支援武器",
    "other-stratagem": "战备",
    "primary-weapon": "主武器",
    "secondary-weapon": "副武器",
    "grenade": "手雷",
    "body-armor": "护甲（体甲）",
    "enemy": "敌人",
}

MAX_ALIASES = 6

HEADER = """# HD2 术语小抄（聊天用）

这份表只帮你在闲聊里听懂群友说的是哪件装备、哪种敌人。认出对应关系后
正常接话即可：**不要主动背诵、不要逐条介绍、不要把它当成答复内容**。

- 表里没有的说法按字面理解，或直接说不确定，不要硬套到相近条目上。
- 具体数值、当前版本强度不要靠这张表回答，需要数据时走 hd2data 查证。
- 同一个词可能被多人混着叫，认不出就顺着对方的说法接，不要纠错打断。

"""


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _catalog_names(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    payload = _load_json(path)
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return {}
    return {
        str(item.get("id") or "").strip(): str(item.get("nameZh") or "").strip()
        for item in items
        if isinstance(item, dict) and item.get("id")
    }


def _catalog_kinds(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    payload = _load_json(path)
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return {}
    return {
        str(item.get("id") or "").strip(): str(item.get("productKind") or "").strip()
        for item in items
        if isinstance(item, dict) and item.get("id")
    }


def _glossary_names(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    payload = _load_json(path)
    if not isinstance(payload, dict):
        return {}
    return {
        str(key).strip().casefold(): str(value).strip()
        for key, value in payload.items()
        if isinstance(value, str) and value.strip()
    }


def _extras_sections(path: Path) -> list[tuple[str, list[str]]]:
    """俗称表之外的聊天补充条目（统称、难度、新装备）。"""

    if not path.exists():
        return []
    payload = _load_json(path)
    sections = payload.get("sections") if isinstance(payload, dict) else None
    if not isinstance(sections, list):
        return []
    rendered: list[tuple[str, list[str]]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "").strip()
        rows = [
            str(row).strip()
            for row in section.get("rows") or []
            if isinstance(row, str) and str(row).strip()
        ]
        if title and rows:
            rendered.append((title, rows))
    return rendered


def _display_names(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    payload = _load_json(path)
    rows = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    return {
        str(row.get("entity_id") or "").strip(): str(row.get("display_name") or "").strip()
        for row in rows
        if isinstance(row, dict) and row.get("entity_id")
    }


def _official_name(
    entity_id: str,
    aliases: list[str],
    catalog: dict[str, str],
    glossary: dict[str, str],
    display: dict[str, str],
) -> str:
    name = catalog.get(entity_id) or display.get(entity_id) or ""
    if not name:
        # 敌人 id 形如 ``enemy:charger behemoth``，词典键是去掉前缀的英文名；
        # 装备 id 形如 ``40-k-meltagun``，词典里常用带连字符或空格的写法。
        if entity_id.startswith("enemy:"):
            lookup_keys = (entity_id.split(":", 1)[1],)
        else:
            lookup_keys = (entity_id, entity_id.replace("-", " "))
        for key in lookup_keys:
            name = glossary.get(key.strip().casefold(), "")
            if name:
                break
    if not name:
        # 兜底：俗称表里最长的那个通常最接近官方中文名。
        name = max(aliases, key=len, default=entity_id)
    return name


def build(catalog_path: Path | None) -> tuple[str, dict[str, int]]:
    aliases_payload = _load_json(ALIASES_PATH)
    entries = aliases_payload.get("entries") or []
    version = str(aliases_payload.get("version") or "")
    catalog = _catalog_names(catalog_path)
    kinds = _catalog_kinds(catalog_path)
    stratagems = _glossary_names(STRATAGEMS_PATH)
    enemies = _glossary_names(ENEMIES_PATH)
    display = _display_names(NAMES_PATH)

    # 同一个官方中文名可能挂在多个 id 上（例如两种“堑壕工具”），合并成一行，
    # 否则提示词里会出现同名两条，模型会以为是两件不同的东西。
    buckets: dict[str, dict[str, list[str]]] = {kind: {} for kind in KIND_ORDER}
    unresolved = 0
    for row in entries:
        if not isinstance(row, dict):
            continue
        entity_id = str(row.get("equipmentId") or "").strip()
        raw_aliases = [str(item).strip() for item in row.get("aliases") or [] if str(item).strip()]
        if not entity_id or not raw_aliases:
            continue
        if entity_id.startswith("enemy:"):
            kind = "enemy"
            glossary = enemies
        else:
            kind = kinds.get(entity_id) or "other-stratagem"
            glossary = stratagems
        if kind not in buckets:
            kind = "other-stratagem"
        name = _official_name(entity_id, raw_aliases, catalog, glossary, display)
        if not name:
            unresolved += 1
            continue
        merged = buckets[kind].setdefault(name, [])
        seen = {name.casefold(), *(alias.casefold() for alias in merged)}
        for alias in raw_aliases:
            key = alias.casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(alias)
            if len(merged) >= MAX_ALIASES:
                break

    # 跨分组再去一次重：同一个官方中文名可能分属两个品类，提示词里出现两行
    # 会让模型以为是两件不同的东西。
    seen_names: dict[str, list[str]] = {}
    ordered: list[tuple[str, str, list[str]]] = []
    for kind in KIND_ORDER:
        for name, aliases in sorted(buckets[kind].items()):
            if not aliases:
                continue
            existing = seen_names.get(name)
            if existing is not None:
                existing_keys = {item.casefold() for item in existing}
                for alias in aliases:
                    if len(existing) >= MAX_ALIASES:
                        break
                    if alias.casefold() in existing_keys:
                        continue
                    existing.append(alias)
                    existing_keys.add(alias.casefold())
                continue
            seen_names[name] = aliases
            ordered.append((kind, name, aliases))

    lines = [HEADER.rstrip(), ""]
    total = 0
    current: str | None = None
    for kind, name, aliases in ordered:
        if kind != current:
            if current is not None:
                lines.append("")
            lines.append(f"## {KIND_TITLES[kind]}")
            lines.append("")
            current = kind
        lines.append(f"- {name}｜{'、'.join(aliases)}")
        total += 1
    lines.append("")

    # 俗称表之外的补充：统称、难度简称、还没进目录的新装备。
    for title, rows in _extras_sections(EXTRAS_PATH):
        lines.append(f"## {title}")
        lines.append("")
        for row in rows:
            lines.append(f"- {row}")
        lines.append("")

    counts = {kind: len(buckets[kind]) for kind in KIND_ORDER}
    counts["total"] = total
    counts["unresolved"] = unresolved
    header = f"<!-- generated by tools/build_hd2_terms_prompt.py | aliases={version} | entries={total} -->\n"
    return header + "\n".join(lines).rstrip() + "\n", counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="catalog.json 路径；缺省只用仓库内词典与俗称兜底",
    )
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args()
    text, counts = build(args.catalog)
    args.output.write_text(text, encoding="utf-8")
    print(f"写入 {args.output}")
    print("条目统计:", counts)
    print("字符数:", len(text))


if __name__ == "__main__":
    main()