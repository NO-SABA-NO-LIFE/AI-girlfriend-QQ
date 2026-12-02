# HD2 chat glossary pilot coverage

Bundle version `hd2-chat-pilot-1`

- Enabled alias-to-entity candidates with a local display name 28/28
- Enabled entities 10
- Explicit strong aliases 5
- Legacy entities 194
- Original legacy alias values 467
- Legacy entities missing `nameZh` 87
- Deferred legacy entities 185

Run with the project installed and Python 3.11.2 using `python tools/validate_hd2_chat_glossary.py`.
The bundled assets are read from the installation. Use `--assets-dir` to validate an unpublished bundle.
The validator exits nonzero on invalid assets and lists any enabled entities missing local names.

The pilot keeps the reviewed examples and their disambiguation cases in scope first.
If a deferred term is the only game clue, the glossary cannot confirm it or add a hint.
The remaining impact on real pilot turns is unknown until a de-identified corpus is available.
Report uncovered terms separately before scoring or expanding the frozen pilot set.
Deferred entities and aliases are unavailable to the chat glossary. Existing Wiki and equipment lookups keep their full vocabulary.
The coverage denominator includes every enabled alias-to-entity mapping after explicit alias withdrawals.

## Enabled display names

| Entity | Display name | Language | Local source |
| --- | --- | --- | --- |
| `arc-12-blitzer` | ARC-12 Blitzer | `en` | [Source](https://blog.playstation.com/2024/03/07/helldivers-2-new-warbond-launches-march-14-first-look-at-new-weapons-armor-and-more/) |
| `rl-77-airburst-rocket-launcher` | RL-77 空爆火箭弹发射器 | `zh-Hans` | [Source](https://helldivers.wiki.gg/zh/wiki/RL-77_%E7%A9%BA%E7%88%86%E7%81%AB%E7%AE%AD%E5%BC%B9%E5%8F%91%E5%B0%84%E5%99%A8) |
| `sg-225ie-breaker-incendiary` | SG-225IE 高燃“破裂者” | `zh-Hans` | [Source](https://helldivers.wiki.gg/zh/wiki/SG-225IE_Breaker_Incendiary) |
| `sg-225sp-breaker-spray-pray` | SG-225SP 千发百中“破裂者” | `zh-Hans` | [Source](https://helldivers.wiki.gg/zh/wiki/SG-225SP_Breaker_Spray%26Pray?variant=zh-cn) |
| `td-110-maelstrom` | TD-110 风暴漩涡 | `zh-Hans` | `community_aliases_zh.json@2026-11-29.11` |
| `td-220-bastion-mk-xvi` | 堡垒Mk XVI | `zh-Hans` | `community_aliases_zh.json@2026-11-29.11` |
| `enemy:annihilator tank` | 湮灭坦克 | `zh-Hans` | `community_aliases_zh.json@2026-11-29.11` |
| `enemy:barrager tank` | 铁幕坦克 | `zh-Hans` | `community_aliases_zh.json@2026-11-29.11` |
| `enemy:shredder tank` | 碎裂坦克 | `zh-Hans` | `community_aliases_zh.json@2026-11-29.11` |
| `front:terminids` | 终结族战线 | `zh-Hans` | [Source](https://helldivers.wiki.gg/zh/wiki/Terminids) |

The pilot uses the confirmed English name for 电喷 pending verification in the target game's Simplified Chinese armory.
The historical screenshot shows ARC-12雷霆. Its game version has not been independently pinned to the pilot version.
After verification, use ARC-12 雷霆 as the display name and retain ARC-12 Blitzer as an English fallback.
[Historical screenshot](https://i0.hdslb.com/bfs/article/b7c16cb5e77378f4a2f180ba05a70211362621263.png@1192w) · [Chinese equipment Wiki](https://helldivers.wiki.gg/zh/wiki/ARC-12_Blitzer)

## Explicit strong aliases

| Alias | Entity | Mapping source | Positive examples | Negative examples |
| --- | --- | --- | --- | --- |
| 电喷 | `arc-12-blitzer` | [Source](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/86ef990/src/atri_qq_bot/helldivers/assets/community_aliases_zh.json#L1017) | HD2电喷如何打虫子？ | 柴油机电喷故障 |
| RL77 | `rl-77-airburst-rocket-launcher` | [Source](https://helldivers.wiki.gg/zh/wiki/RL-77_%E7%A9%BA%E7%88%86%E7%81%AB%E7%AE%AD%E5%BC%B9%E5%8F%91%E5%B0%84%E5%99%A8) | HD2 RL77 怎么用 | MODRL77-1 更新了 |
| RL-77 | `rl-77-airburst-rocket-launcher` | [Source](https://helldivers.wiki.gg/zh/wiki/RL-77_%E7%A9%BA%E7%88%86%E7%81%AB%E7%AE%AD%E5%BC%B9%E5%8F%91%E5%B0%84%E5%99%A8) | HD2 RL-77 怎么用 | MOD-RL-77 更新了 |
| 鸟喷 | `sg-225sp-breaker-spray-pray` | [Source](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/86ef990/src/atri_qq_bot/helldivers/assets/community_aliases_zh.json#L1053) | 鸟喷走东线 / 鸟喷几级穿甲？ | 鸟喷 / 鸟喷走东线（地铁） |
| SG-225SP | `sg-225sp-breaker-spray-pray` | [Source](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/86ef990/src/atri_qq_bot/helldivers/assets/community_aliases_zh.json#L1053) | HD2 SG-225SP 评价 | 后缀是 SG-225SP-X |

## Deferred legacy entities

- `40-k-meltagun`
- `a-ac-8-autocannon-sentry`
- `a-arc-3-tesla-tower`
- `a-flam-40-flame-sentry`
- `a-g-16-gatling-sentry`
- `a-gm-17-gas-mortar-sentry`
- `a-las-98-laser-sentry`
- `a-m-12-mortar-sentry`
- `a-m-23-ems-mortar-sentry`
- `a-mg-43-machine-gun-sentry`
- `a-mls-4x-rocket-sentry`
- `ac-8-autocannon`
- `amw-20-apex`
- `apw-1-anti-materiel-rifle`
- `ar-11-arbitrator`
- `ar-23l-liberator-legacy`
- `arc-3-arc-thrower`
- `ax-ar-23-guard-dog`
- `ax-arc-3-k-9`
- `ax-flam-75-hot-dog`
- `ax-las-5-rover`
- `ax-tx-13-dog-breath`
- `b-1-supply-pack`
- `b-100-portable-hellbomb`
- `b-flam-80-cremator`
- `b-md-c4-pack`
- `cqc-1-one-true-flag`
- `cqc-19-stun-lance`
- `cqc-20-breaching-hammer`
- `cqc-9-defoliation-tool`
- `e-at-12-anti-tank-emplacement`
- `e-gl-21-grenadier-battlement`
- `e-mg-101-hmg-emplacement`
- `eagle-110mm-rocket-pods`
- `eagle-500kg-bomb`
- `eagle-airstrike`
- `eagle-cluster-bomb`
- `eagle-fly-by`
- `eagle-gas-airstrike`
- `eagle-napalm-airstrike`
- `eagle-smoke-strike`
- `eagle-strafing-run`
- `eat-17-expendable-anti-tank`
- `eat-411-leveller`
- `eat-700-expendable-napalm`
- `enemy:agitator`
- `enemy:alpha commander`
- `enemy:alpha warrior`
- `enemy:assault raider`
- `enemy:berserker`
- `enemy:bile titan`
- `enemy:brawler`
- `enemy:brood commander`
- `enemy:caustic charger`
- `enemy:caustic spewer`
- `enemy:charger`
- `enemy:charger behemoth`
- `enemy:commissar`
- `enemy:conflagration devastator`
- `enemy:crescent overseer`
- `enemy:crusher`
- `enemy:devastator`
- `enemy:dropship`
- `enemy:elevated overseer`
- `enemy:factory strider`
- `enemy:fleshmob`
- `enemy:gatekeeper`
- `enemy:gunship`
- `enemy:harvester`
- `enemy:heavy devastator`
- `enemy:hive guard`
- `enemy:hulk bruiser`
- `enemy:hulk obliterator`
- `enemy:hulk scorcher`
- `enemy:hunter`
- `enemy:impaler`
- `enemy:marauder`
- `enemy:mg raider`
- `enemy:noxious scavenger`
- `enemy:noxious spewer`
- `enemy:nursing spewer`
- `enemy:obtruder`
- `enemy:overseer`
- `enemy:pouncer`
- `enemy:predator hunter`
- `enemy:predator stalker`
- `enemy:radical`
- `enemy:reinforced scout strider`
- `enemy:rocket devastator`
- `enemy:rocket raider`
- `enemy:rupture charger`
- `enemy:rupture spewer`
- `enemy:rupture warrior`
- `enemy:scavenger`
- `enemy:scout strider`
- `enemy:shrieker`
- `enemy:stalker`
- `enemy:stingray`
- `enemy:trooper`
- `enemy:veracitor`
- `enemy:voteless`
- `enemy:vox engine`
- `enemy:war strider`
- `enemy:warp ship`
- `enemy:warrior`
- `enemy:watcher`
- `enemy:wretch`
- `exo-45-patriot-exosuit`
- `exo-49-emancipator-exosuit`
- `exo-51-lumberer-exosuit`
- `exo-55-breakthrough-exosuit`
- `faf-14-spear`
- `flam-40-flamethrower`
- `fx-12-shield-generator-relay`
- `g-109-urchin`
- `g-11-caltrops`
- `g-12-high-explosive`
- `g-123-thermite`
- `g-16-impact`
- `g-3-smoke`
- `g-4-gas`
- `g-6-frag`
- `g-60-anti-tank-seeker`
- `g-8-immolation`
- `g-sh-39-shield`
- `gl-15-evictor`
- `gl-21-grenade-launcher`
- `gl-28-belt-fed-grenade-launcher`
- `gl-52-de-escalator`
- `gp-20-ultimatum`
- `gr-8-recoilless-rifle`
- `las-12-sai`
- `las-44-nova`
- `las-58-talon`
- `las-98-laser-cannon`
- `las-99-quasar-cannon`
- `lift-182-warp-pack`
- `lift-850-jump-pack`
- `lift-860-hover-pack`
- `m-1000-maxigun`
- `m-102-gunner-frv`
- `m-103-supply-frv`
- `m-104-incinerator-frv`
- `m-105-stalwart`
- `md-17-anti-tank-mines`
- `md-6-anti-personnel-minefield`
- `md-8-gas-mines`
- `md-i4-incendiary-mines`
- `mg-206-heavy-machine-gun`
- `mg-43-machine-gun`
- `mgx-42-bullet-storm`
- `mls-4x-commando`
- `ms-11-solo-silo`
- `orbital-120mm-he-barrage`
- `orbital-380mm-he-barrage`
- `orbital-airburst-strike`
- `orbital-confetti`
- `orbital-ems-strike`
- `orbital-gas-strike`
- `orbital-gatling-barrage`
- `orbital-illumination-flare`
- `orbital-laser`
- `orbital-napalm-barrage`
- `orbital-precision-strike`
- `orbital-railcannon-strike`
- `orbital-smoke-strike`
- `orbital-walking-barrage`
- `p-113-verdict`
- `p-34-breacher`
- `p-4-senator`
- `p-44-mist`
- `plas-45-epoch`
- `r-40-sightliner`
- `r-63-diligence`
- `r-63cs-diligence-counter-sniper`
- `rs-422-railgun`
- `s-11-speargun`
- `sg-22-bushwhacker`
- `sg-8p-punisher-plasma`
- `sh-20-ballistic-shield-backpack`
- `sh-32-shield-generator-pack`
- `sh-51-directional-shield`
- `sta-x3-w-a-s-p-launcher`
- `ted-63-dynamite`
- `tx-41-sterilizer`
