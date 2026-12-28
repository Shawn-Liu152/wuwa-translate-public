# DATA_CONTRACT — 数据职责与来源真相

> 更新：2026-10-05。每个数据文件的职责边界；冲突处理优先级；禁止互相覆盖。下表带日期的数量是历史记录，本轮未读取私有库核验数量。

## 1. 数据职责表

| 数据文件 | 职责 | 写入者 | 数量（2026-08-21） |
|---|---|---|---|
| `data/glossary.db` | 官方/确认术语（三种源语言→中文） | 人工/证据裁决工具 | 698 条（ko 224 / ja 156 / en 318；2026-10-07 官方3.7词条+16） |
| `data/asr_corrections.json` | ja/ko source normalization（ASR 听错纠错） | 人工/审计 | 56 条；本轮未自动新增 |
| `data/asr_corrections_en.json` | en source normalization | 人工/审计 | 26 条；本轮未自动新增 |
| `data/translation_memory.json` | approved few-shot（防污染：人工改译默认只归档） | 人工确认 | 81 条（approved 80：ko 23 + ja 7 + en 50；unapproved en 1） |
| `data/prompts/*.txt` | 行为模板（ko/ja：剧情背景+脏话+重建模板） | 开发者 | 4 个（ko/ja 翻译 + 重建 x2） |
| `data/prompt_template.txt` | 英语行为模板（UTF-8） | 开发者 | 1 个 |
| `data/alias.json` | 别名映射 | 开发者 | — |
| `data/tricky_terms.json` | ASR 易错词提示 | 开发者 | — |
| `data/ja_person_terms.json` / `ja_place_terms.json` / `ko_person_terms.json` | 人物/地名表（仲裁用） | 开发者 | — |
| `data/ww_ko_zh_terms.json` | ko-zh 术语表 | 导入 | — |
| `data/music.txt` | 音乐行识别 | 开发者 | — |
| `docs/WUWA_LORE_GUIDE.md` | lore/参考（剧情时间线 + 53 角色四语对照） | 人工调研 | 1 个 |
| `benchmarks/{en,ja,ko}_reaction_benchmark.json` | 三语回归真相 | 金标构建/真人审核 | en 360 / ja 236 / ko 303；confirmed 各 10 |
| `benchmarks/confirmed_ids_{en,ja,ko}.json` | 固定 A/B/泄漏审计样本 | 工具 | 每语种 10 个 confirmed ID |
| `benchmarks/final9-audit.json` | final9 审计快照 | 工具 | — |
| `download/<job_id>/` | 任务产物（job.json/过程文件/final.srt） | 运行时 | 15 现役 + archive |
| `output/acceptance/` | 历史验收成品（final6~final9） | 运行时 | — |

## 2. 冲突处理优先级（从高到低）

```text
用户确认 / 官方数据
>
项目已确认术语（glossary.db）
>
历史 translation memory（approved）
>
ASR guess（asr_corrections 推断）
>
LLM guess
```

**不允许多个来源互相冲突**。发现同一 source term → 多个中文时：
1. 记录到 `docs/TERM_CONFLICT_AUDIT.md`
2. 不自动覆盖
3. 按上述优先级裁决；无法裁决 → unresolved 人工

## 3. 禁止事项

- 重建 glossary.db（用户数据，丢失不可恢复）
- 覆盖 translation_memory（除非人工明确批准）
- 删除 gold benchmark / 历史验收成品
- 把 asr_corrections 与 glossary 职责混用（ASR 纠错 ≠ 术语翻译）

## 4. English V2 数据规划（本 EPIC）

| 数据 | 计划 |
|---|---|
| `data/asr_corrections_en.json` | 新建（或泛化 schema 为 `{"en":{}, "ja":{}, "ko":{}}`，以兼容性为先，不做无必要 migration） |
| English Entity Normalizer 数据 | 复用 glossary.db（en 302 条）+ lore 角色名 + 本地上下文 |
| `data/translation_memory.json` en 段 | 50 条 approved；新增仍必须来自显式真人确认，不接受 provisional/source-damaged/unresolved 自动写入 |
| `benchmarks/en_reaction_benchmark.json` | 360 条真实样本；10 confirmed、124 provisional、226 无 Gold 状态 |

## 5. 任务内上下文实体

- `risk_queue.json` 的可选 `contextual_entities` 只记录当前字幕中由赞助/产品语境支持的完整多词表面形式。
- `contextual_entity_preserved` / `contextual_entity_unverified` 都是人工复核状态，不是官方译名、Gold、approved TM 或人工确认。
- 该字段不得反向写入 `data/glossary.db`、`data/translation_memory.json` 或 benchmark；确认后的长期译名仍须走人工/官方证据裁决。

### 当前 ID 的普通词义与未确认关系

- `term_hints` 可记录规范原文明确支持的当前 ID 普通词义，例如门窗动作中的 `Window → 窗户`。它不更新全局游戏术语；其他 ID 的战斗 `Window` 保留原译名。提示、风险检查和 Round 2 接受门禁必须一致。
- 完整任务词库只为局部普通词义和未登记组合提供上下文，不能因此扩大 Round 2 必须保留的严格术语集合。
- `term_variant_unverified`、`kinship_gender_unverified` 是人工审核原因；分别表示未登记的日/韩近似专名组合、当前句性别依据不足的韩语亲属译法。日语当前规则只覆盖较长片假名近似登记词片段后组合 の門/のゲート；相似度不是已确认别名，模型猜测不是性别证据。
- 自造难句评测产物始终 `synthetic_only=true`、`human_gold=false`；不导入私有 TM、术语、人工结果或 benchmark。重复观察不能当作独立样本计算质量百分比。
- `semantic_evidence` 只记录当前 ID 的 canonical source 精确片段、人工提示原因与解释；抽卡尝试/结果、祈使、关系所有格的窄检测不创建事实标签，不自动改写或进入 TM。人工状态不能因模型 keep 被清除。

### 固定脱敏质量评测

本轮追加 translation_quality_v3：旧32句原样保留，新 en/ja/ko 各20句在教学修改和观察前冻结，另审计15个上下文原文单元。既有 v1/v2 输入和结果不改写；v1 原提示快照保存在其 templates/，v3 teaching_manifest 记录当前提示哈希。新教学只有机器建议标记，不写入 TM、Gold 或 benchmark。

offline human-review packet 的 source/translation 哈希和前8列不可改，判断栏保持空白直到真人提交。未知/重复/缺失标签、改动来源、自动审核者、无时区时间、错误缺少原文依据均拒绝评分。风险检出对照 Round1 真人判断，修对/改坏比较 Round1 与最终译文；相同来源/上下文/译文可复用同一真人标签，重复运行不能增加质量样本数。旧真人 Web 审核路由保持404。

- `tests/fixtures/translation_quality_v1/`：32 条旧开发回归 + 60 条首次留出句；`translation_quality_v2_en/`：重复的 12 条英语开发句 + 20 条新的英语留出句。合计 112 条独立原文，不是 124 条独立原文。
- 每组的 `manifest.json` 冻结 `regression.json`、`holdout.json`、`pack.json` SHA256。`teaching_manifest.json` 记录机器教学来源、最终模板哈希及采用/拒绝版本，不改变冻结原文。
- 新教学最终采用英语 4 条、日语 4 条；韩语候选因否定范围退步而拒绝，保留原模板。旧开发句进入教学后，只是开发回归集，不能声称留出质量。
- `pipeline/translation_quality.py` 和 `tools/compare_translation_quality.py` 只离线比较完整结果；缺失/重复/额外 ID、冻结哈希不符、模型/温度/batch/推理设置不一致必须拒绝。数字和空行检查是有限机器线索，不是语义准确率；真人准确率始终 `null`。
- `docs/TRANSLATION_QUALITY_CASES_20261001.md` 的所有观察都是 Codex/机器审阅，不生成真人标签，不升级原有 Gold，不向私有词库或 TM 写入。

## 6. 真实任务人工审核批次与指标

| 数据 | 职责 | 状态与边界 |
|---|---|---|
| `reports/realflow_*/benchmark_candidates_*_v2.json` | 从真实任务保存 Round 1、Round 2、是否改写及 Round 2 决策证据 | 本机完整字幕；Git 忽略；始终 provisional/unreviewed |
| `reports/realflow_*/human_review_batch_*.{json,csv}` | 已退役的离线审核工具兼容格式 | 禁止由 Web/API 读取或写入；仍保持 Git 忽略，防止旧文件误提交 |
| `reports/HUMAN_REVIEW_BATCH_READINESS_*.md` | 不含全文的抽样数量、分层和泄漏检查摘要 | 可提交；不代表质量结论 |
| `reports/HUMAN_REVIEW_METRICS_*.{json,md}` | 只汇总通过真人身份、证据和时间门禁的标签 | 无真实标签时准确率与有效修复率必须为 `null/not_observable` |

- `tools/prepare_review_batch.py` 会再次排除现有 benchmark、approved language-specific TM 和批内规范化重复；输出仍明确标为 machine-generated/unreviewed。
- `tools/summarize_review_batch.py` 不推断空白判断，不接受 AI/Codex/模型/占位 reviewer，不接受与两版译文不一致的 `machine_changed`；`both_wrong` 和 `source_error` 还必须补齐各自证据字段。
- 浏览器真人审核面已于 2026-08-25 因隐私风险退役：`/review/english` 与 `/api/review-batch/english*` 必须保持 404，应用不得收集 reviewer 姓名、证据声明或逐条判断。离线兼容工具不得被接回 Web。
- 上述身份、证据声明与逐条判断规则只属于已退役工具的历史格式；当前 Web 不收集或保存这些字段，不生成该工具的 live metrics。普通任务风险审校与此退役功能分离。
- 审核完成和指标生成都不会自动升级 Gold，也不会写入 `data/glossary.db` 或 `data/translation_memory.json`。任何后续晋升仍须使用既有人工导入门禁并由用户明确执行。


## 2026-10-02 用户委托的AI审校

用户本轮明确委托Codex确认，允许独立记录AI逐条源文审校指标；它不覆盖真人门禁，human_reviewed=false、human_gold=false，真人准确率继续null。AI分数不得写入HUMAN_REVIEW_METRICS、Gold或TM。证据和参数决定见TRANSLATION_FIVE_ITEMS_20261001.md。
局部词义定义不依赖游戏词库中存在该普通词；规范化大小写不改变原文精确证据。复核不得新添重复长片段，普通词补丁本身必须符合定义，不能靠句中另一处正确词通过检查；亲属漏译、无依据性别/长幼或单人复数必须保留核对。

## 2026-10-05 任务内证据与复核权限

- task-evidence 包只写当前任务，不写入 glossary.db、TM 或 benchmark。确认表示当前任务的出处已核对，仍为 human_gold=false；格式/绑定检查不等于外部来源已独立证明。
- 任务证据需同时匹配 ID、时间、原文 SHA256 和逐字引用；同词在不同 ID 的不同目标不冲突，同 ID 冲突拒绝。首轮生成与局部补译只使用当前 ID 的依据。
- round2.results 保存 application_policy、review_route、patch_proofs、decision_origin 和未采用的 suggestion_text；旧付费结果与人工审校文件保留。未确认源文先补依据，模型 keep 不清除人工疑点。
- 单个明确数字和有任务依据的原词逐字替换在本地执行；普通语义改写保留为诊断。不因 errors 合法或模型高置信自动采用。
- 当前开发回放是已观察的 82 条样本，不是新的独立质量集。19 改善、38 变差、25 中性为 Codex 判断，human_reviewed=false、human_gold=false；真人准确率和新首轮改善率仍为 null。

## 2026-10-09 AI任务内译文覆盖

final.zh.subtitle-edits.json为本任务授权AI修正的权威覆盖及实际变化历史，绑定规范原文SHA、自动语义译文SHA、generation、逐源SHA和edit_version。actor固定Codex AI/origin AI/human_gold=false，不收集姓名，不写TM/Gold/共享词库。final.reviewed.zh.srt及clip为可重建派生文件，其物化SHA和range参与交付门禁。原自动译文与生成风险保留，批量修正不授予必审风险确认。


## 2026-10-12 辅助GPU听写与派生末端

q11/audio中的短窗独立ASR是机器证据，不作为canonical、人工确认、官方新名字或全局别名。媒体末端约束仅用于派生final/reviewed/片段字幕，保留原自动语义输出和规范源。q11/new-eval新24句/48输出及AI判分不升级Gold/TM；原60句评价、失败收据不覆盖。
