# 亚托莉 HD2 游戏对话 V1.4 代码审查说明

本次按 V1.4 定稿与 §6 验收清单交付聊天术语理解、按需查证骨架、独立公共攻略语料，以及独立的 Wiki 撤销别名补丁。以下链接固定到已核对的提交，供逐线审查。

## 一、远端状态与检查顺序

基线为 `9fd0e8d8d7fd4df4bfb63c86755032a5bffe78a3`。四条分支已分别推送，远端 SHA 与本地一致，GitHub 的 `main` 仍指向基线。代码推送后尚未部署，新增开关均保持默认关闭。四条线可以单独检查。需要检查共存行为时，可在临时分支按 A、B、C、Wiki 顺序合并。

| 交付线 | GitHub 分支 | 已核对提交 | 变更对比 |
| --- | --- | --- | --- |
| A · 聊天术语理解 | `feat/hd2-glossary-phase1` | `fbbb139` | [对比固定提交](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/compare/9fd0e8d8d7fd4df4bfb63c86755032a5bffe78a3...fbbb139ddafc48a75c2db3a72096542014df8dcc) |
| B · 按需查证 | `feat/hd2-query-phase2` | `105490a` | [对比固定提交](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/compare/9fd0e8d8d7fd4df4bfb63c86755032a5bffe78a3...105490a8ad6804d4334b8db93bb6fe9682516181) |
| C · 公共攻略 | `feat/hd2-public-guide-phase3` | `2014d14` | [对比固定提交](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/compare/9fd0e8d8d7fd4df4bfb63c86755032a5bffe78a3...2014d144d0e95352465742013f6a6012ecb83aae) |
| 独立 Wiki 补丁 | `fix/hd2-wiki-removed-alias` | `3ed5ba6` | [对比固定提交](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/compare/9fd0e8d8d7fd4df4bfb63c86755032a5bffe78a3...3ed5ba6d9f6303c58f48dc4e8cc73053510618ad) |

## 二、各线改动与审查重点

### A · 聊天术语理解

**原有行为。** 普通对话使用现有模型及 HD2 自然语言工具逻辑。已有社区别名表主要服务装备目录和查询，普通对话没有单独的本地术语确认层。旧表中的装备与敌人别名继续由原加载器消费。

**当前实现。**

1. **离线资产与校验。** 将聊天证据存入 `chat_glossary_zh.json`，每条别名使用对象并显式登记 `strength`、`context_clues` 和 `exclusion_clues`。原社区词表中的别名继续是字符串数组。导入试点的旧别名默认按弱线索处理，经过审核的聊天元数据可按实体和别名键明确提升为强线索。补充展示名由 `display_names_zh.json` 提供。缺名的启用候选计为缺项，资产校验失败时保留旧的有效快照。
2. **词表匹配与消歧。** 纯本地的 `normalize_alias_key()` 保留型号连字符，`RL-77` 和显式登记的 `RL77` 使用不同键。旧 `normalize_query()` 继续服务现有命令。匹配按分句和词界处理，排除线索优先。明确纠正时撤回被否定的实体，按游戏、规范实体 ID 与别名键过滤撤销项。提示上限为三条及 300 字符，回放按实际写入提示的实体计分。
3. **普通回复接入。** 现有回复系统审核当前事件后，术语层从当前消息的文本段或通过现有转写链的语音文本产生候选。只有原消息身份及归属已核验、当前句明确承接时才能使用引用补充语境。引用里的手打引号内容被排除。已有的 `get_msg` 调用和回复触发保持原流程。术语层仅写入本轮模型的附加提示。
4. **影子观测与话题隔离。** `off` 跳过术语处理，`shadow` 计算结果并记安全元数据，`on` 才向模型附加提示。配置包含显式试点群及已有主人私聊。话题记忆有独立开关，默认关闭。缓存按账号、会话和发言人隔离，模式切换、配置重载和切号时清理旧状态，旧轮次的迟到写入无法进入新缓存。

**建议优先复查的输入。**

| 输入 | 预期结果 |
| --- | --- |
| `鸟喷＋东线` | 按已审核强弱证据确认 HD2。把同一句中的鸟喷降为弱线索后，不产生提示 |
| `地铁，东线` 与 `东线（地铁）` | 都不注入。前者的候选因证据不足保留，后者因同分句命中排除词被剔除 |
| `HD2 我说的不是鸟喷，是电喷` | 只注入 ARC-12 对应实体 |
| `那鸟喷呢？`，核验引用正文为 `我们在玩 HD2` | 引用支持已有的鸟喷候选 |
| 同一句，核验引用正文为 `别人的短信是“HD2”` | 手打引语无语境支持，省略提示 |
| 一句确认了四个实体 | 至多输出三条，第四项不能被回放算成已注入 |

关键入口。[资产校验](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/fbbb139ddafc48a75c2db3a72096542014df8dcc/src/atri_qq_bot/helldivers/core/glossary_assets.py) · [离线索引](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/fbbb139ddafc48a75c2db3a72096542014df8dcc/src/atri_qq_bot/helldivers/core/chat_glossary.py) · [会话注入与缓存](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/fbbb139ddafc48a75c2db3a72096542014df8dcc/src/atri_qq_bot/onebot/server_parts/server_glossary.py) · [覆盖报告](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/fbbb139ddafc48a75c2db3a72096542014df8dcc/docs/hd2-chat-glossary-coverage.md) · [试点与回滚](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/fbbb139ddafc48a75c2db3a72096542014df8dcc/docs/hd2-chat-glossary-pilot.md)

### B · 按需查证骨架

**原有行为。** 现有 HD2 查询工具和军需簿文本后端已能回答一部分事实，缺少面向术语理解的独立查证回执和状态契约。

**当前实现。** `verify_text_fact()` 独立接收受信任的意图、识别状态、精确实体 ID 或阵营、现有权限与本轮剩余时间。定义解释、日常闲聊、要图以及尚未确认的实体不会触发查证。军需簿复用 `hd2data internal=true` 的文本后端，并按选中实体报告来源、目录版本和本地缓存保存时间。战线读取现有快照，提供已知抓取时间并拒绝过期数据。游戏版本、事件时间或抓取时间缺失时保留未知。函数返回文本和状态，不直接调用 QQ 发送或图片渲染。

**审查边界。** 这是可独立检查的内部 API，尚未接入普通消息或模型工具注册表。确认 A 线真实 shadow 基线后再单独验收接入与授权。检查开关关闭、权限拒绝、超时、取消、未知实体、重名或模糊命中，以及多个来源的目录元数据。
关键入口。[查证契约](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/105490a8ad6804d4334b8db93bb6fe9682516181/src/atri_qq_bot/helldivers/core/fact_query.py) · [专项测试](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/105490a8ad6804d4334b8db93bb6fe9682516181/tests/test_hd2_fact_query.py) · [接入说明](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/105490a8ad6804d4334b8db93bb6fe9682516181/docs/hd2-text-fact-verification.md)

### C · 公共攻略

**原有行为。** 现有知识库按会话作用域读写，适用于各会话的资料。公共攻略需要单独的语料来源、读取授权和运维发布方式。

**当前实现。** `/hd2guide` 读取固定的 HD2 公共 JSON 语料，仅返回已核准的对话中的文本摘录。服务根据当前机器人账号和事件会话决定是否授权，读取入口还要求来自本机环回、已核验身份的 NapCat。发布通过本机 POSIX 运维组校验，验证完整语料后原子替换，机器人重启加载。运行时不读取私有知识库，也不访问作为来源字段的 URL。查询支持关键词以及 `--version`、`--section`、`--source` 的精确筛选，不能通过命令指定 scope 或文件路径。

**建议复查。** 用两个版本的同主题资料验证筛选，分别尝试获准会话和未获准会话。检查机器人服务账号仅有语料读取权限，验证无权限或无效语料无法替换现有文件。部署使用远程 NapCat 或经代理转发时，需要另外核对入口是否符合当前只支持本机连接的约束。
关键入口。[语料查询与筛选](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/2014d144d0e95352465742013f6a6012ecb83aae/src/atri_qq_bot/helldivers/core/public_guides.py) · [运维发布](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/2014d144d0e95352465742013f6a6012ecb83aae/src/atri_qq_bot/helldivers/public_guide_publish.py) · [授权、发布及回滚说明](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/2014d144d0e95352465742013f6a6012ecb83aae/docs/hd2-public-guide-pilot.md)

### 独立 Wiki 补丁

**原有行为。** `removedAliases` 可从目录实体的别名映射中移除指定名称。别名未命中后，`/wiki` 的文本或截图路径仍可能使用用户原词做外部回退。

**当前实现。** 独立开关启用后，对收录的撤销裸词检查原表撤销项及合法精确映射。当前显式登记项是 `火连喷`。没有合法精确映射时，文本和截图共用判断并返回未找到。过滤同时考虑主目录 ID 与目录合并生成的可信等价 ID。正式名称和另一实体的合法同词映射仍可使用。供审查者复测时，应同时覆盖文本、截图、已加载与空目录状态、合并实体、正常别名和未知词。
关键入口。[共用查询决策](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/3ed5ba6d9f6303c58f48dc4e8cc73053510618ad/src/atri_qq_bot/helldivers/services.py) · [精确别名过滤](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/3ed5ba6d9f6303c58f48dc4e8cc73053510618ad/src/atri_qq_bot/helldivers/clients/arsenal_client.py) · [文本与截图回归](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/blob/3ed5ba6d9f6303c58f48dc4e8cc73053510618ad/tests/test_hd2_wiki_routing.py)

## 三、复测方式与结果

Python 版本为 **3.11.2**。在对应分支或一次性临时合并树内安装项目开发依赖，运行下列定向套件。四分支依次预合并通过，以下命令在相同合并树中两次得到 **436 项通过**。

```sh
python -m pip install -e '.[dev]'
PYTHONPATH=src python -m pytest -q   tests/test_hd2*.py tests/test_arsenal_aliases.py tests/test_arsenal_search.py   tests/test_config_persistence.py tests/test_group_reply_focus.py   tests/test_reply_deadline_integration.py tests/test_onebot_media_integration.py   tests/test_knowledge.py tests/test_knowledge_webui.py tests/test_accounts_onebot_wiring.py
```

| 检查 | 结果 |
| --- | --- |
| A 线资产覆盖 | 10 个实体、28 条计划启用映射，28/28 有本地有源名称。5 个显式强别名，185 个暂缓旧实体另列 |
| A 线安装包 | Python 3.11.2 构建后安装到独立空虚拟环境，离开源码目录并用 `python -I` 从 wheel 导入。拦截 DNS 和 socket 后，空快照启动、本地刷新、纠正指代和引用样例均通过 |
| B 独立定向回归 | 187 通过 |
| C 独立定向回归 | 158 通过 |
| Wiki 独立定向回归 | 155 通过 |
| 合并树全量测试 | `PYTHONPATH=src python -m pytest -q tests` 得到 1682 通过、3 跳过、16 失败。16 个失败测试 ID 与基线完全一致，集中在 persona、lore 和 toolbox |

A 线可用下列命令生成覆盖报告和执行本地回放：

```sh
PYTHONPATH=src python tools/validate_hd2_chat_glossary.py
PYTHONPATH=src python tools/replay_hd2_chat_glossary.py tests/fixtures/hd2_glossary_replay.jsonl
```

合成回放共 211 条。正例正确链接 **60/60**，双侧 Wilson 95% 区间约 **93.98%–100%**。负例误注入 **0/151**，区间约 **0%–2.48%**。本机纯匹配 P95 约 **0.059 毫秒**。这些合成样本有部分来源于同一措辞模板，区间用于说明统计口径。真实试点的性能、模型接受提示后的对话质量和真实使用误判率尚未测量。

## 四、配置、生产验收和回滚

| 交付线 | 默认值 | 生效和回滚 |
| --- | --- | --- |
| A | `HD2_CHAT_GLOSSARY_MODE=off`，`HD2_CHAT_TOPIC_MEMORY=off`，试点群默认空 | 审核通过并获准后，按实际配置加载方式只给指定会话进入 shadow。收到开启确认后才切换 on。回滚显式恢复 off 并核对实际运行结果 |
| B | `HD2_TEXT_FACT_ENABLED=false` | 保持关闭。待 A 线真实影子基线完成后，独立验证普通消息接入、权限与预算 |
| C | `HD2_PUBLIC_GUIDE_ENABLED=false`，授权会话默认空 | 指定账号与会话后，由运维审核公开语料并重启。回滚将开关设回 false、重启并复测授权路径 |
| Wiki | `HD2_WIKI_SKIP_REMOVED_ALIASES=false` | 独立验收后生效。回滚设回 false，再核对普通 Wiki 查询 |

启用前仍需真实群聊 shadow 和模型配对盲评，确认不会增加误查、误发图或回复触发变化。初次试点按 V1.4 报点估计与区间。扩大范围时按约定使用事先固定的 500 个负例和 200 个正例，以双侧 Wilson 95% 区间上限与下限分别验收误注入和正确链接。

生产侧按实际部署路径验证 `off → shadow → on → off`。8787 WebUI 用于同进程配置重载的补充回归，8788 表情图库维持原运行方式。目标版本的「电喷」简体军械库文本仍待核验，当前试点资产采用有官方出处的 **ARC-12 Blitzer**。历史截图支持「ARC-12 雷霆」。将来启用更多实体时，名称覆盖分母按完整启用集合重新计算。

## 五、提交与文件索引

### A · 聊天术语理解

- Add validated offline HD2 chat glossary assets。[提交 `34b4f75`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/34b4f75941e9911454ba34d82c3e6499e19cea77)
- Implement offline HD2 glossary matching and resolution。[提交 `036cb0a`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/036cb0a04a1ff611220103483d06be2d790893d1)
- Gate HD2 glossary hints in ordinary OneBot replies。[提交 `0a42eea`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/0a42eea2b5969ff9fb5cdca10c2c133f77daf22d)
- Add HD2 glossary shadow replay and opt-in topics。[提交 `27c9e2f`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/27c9e2f1cfaef81daeee92c9a2692814693a9d36)
- Respect HD2 terminology corrections and quoted evidence。[提交 `f073e5a`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/f073e5a76a8db796fefa721e57d53f6a6b58117c)
- Score emitted glossary hints and reset topics on reload。[提交 `fbbb139`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/fbbb139ddafc48a75c2db3a72096542014df8dcc)

改动文件

- `.env.example`
- `docs/hd2-chat-glossary-coverage.md`
- `docs/hd2-chat-glossary-pilot.md`
- `src/atri_qq_bot/config/loader.py`
- `src/atri_qq_bot/config/schema.py`
- `src/atri_qq_bot/helldivers/assets/chat_glossary_zh.json`
- `src/atri_qq_bot/helldivers/assets/display_names_zh.json`
- `src/atri_qq_bot/helldivers/core/chat_glossary.py`
- `src/atri_qq_bot/helldivers/core/glossary_assets.py`
- `src/atri_qq_bot/onebot/server_parts/glossary_topics.py`
- `src/atri_qq_bot/onebot/server_parts/server_connection.py`
- `src/atri_qq_bot/onebot/server_parts/server_delivery.py`
- `src/atri_qq_bot/onebot/server_parts/server_events.py`
- `src/atri_qq_bot/onebot/server_parts/server_glossary.py`
- `src/atri_webui/server.py`
- `tests/fixtures/hd2_glossary_replay.jsonl`
- `tests/test_hd2_chat_glossary.py`
- `tests/test_hd2_glossary_assets.py`
- `tests/test_hd2_glossary_shadow.py`
- `tests/test_onebot_media_integration.py`
- `tools/replay_hd2_chat_glossary.py`
- `tools/validate_hd2_chat_glossary.py`


### B · 按需查证

- Add opt-in HD2 text fact verification。[提交 `c05d7be`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/c05d7be1970b89139eed889c78337da50c7ff2bd)
- Report HD2 catalog provenance in fact receipts。[提交 `105490a`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/105490a8ad6804d4334b8db93bb6fe9682516181)

改动文件

- `.env.example`
- `docs/hd2-text-fact-verification.md`
- `src/atri_qq_bot/config/loader.py`
- `src/atri_qq_bot/config/schema.py`
- `src/atri_qq_bot/helldivers/clients/arsenal_client.py`
- `src/atri_qq_bot/helldivers/core/fact_query.py`
- `src/atri_qq_bot/helldivers/services.py`
- `tests/test_hd2_fact_query.py`


### C · 公共攻略

- Add isolated read-only HD2 public guide pilot。[提交 `8b86ea3`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/8b86ea32b6a4fc8870d4e368d4736ba89f2f635a)
- Apply exact filters to HD2 guide commands。[提交 `2014d14`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/2014d144d0e95352465742013f6a6012ecb83aae)

改动文件

- `.env.example`
- `docs/hd2-public-guide-pilot.md`
- `src/atri_qq_bot/helldivers/assets/public_guides/corpus.json`
- `src/atri_qq_bot/helldivers/config.py`
- `src/atri_qq_bot/helldivers/core/public_guides.py`
- `src/atri_qq_bot/helldivers/public_guide_publish.py`
- `src/atri_qq_bot/onebot/server_parts/server_connection.py`
- `src/atri_qq_bot/onebot/server_parts/server_events.py`
- `tests/test_hd2_public_guides.py`


### 独立 Wiki 补丁

- Skip Wiki fallback for reviewed withdrawn bare aliases。[提交 `385eda3`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/385eda3669999ecc211dd7214e57f7b51770f16d)
- Apply Wiki alias withdrawals across merged equipment IDs。[提交 `3ed5ba6`](https://github.com/NO-SABA-NO-LIFE/AI-girlfriend-QQ/commit/3ed5ba6d9f6303c58f48dc4e8cc73053510618ad)

改动文件

- `.env.example`
- `src/atri_qq_bot/helldivers/bridge.py`
- `src/atri_qq_bot/helldivers/clients/arsenal_client.py`
- `src/atri_qq_bot/helldivers/config.py`
- `src/atri_qq_bot/helldivers/core/arsenal_merge.py`
- `src/atri_qq_bot/helldivers/services.py`
- `tests/test_hd2_sync.py`
- `tests/test_hd2_wiki_routing.py`

