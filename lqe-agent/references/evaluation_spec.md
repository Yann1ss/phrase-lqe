# LQE 评估规范（Evaluation Spec）

在 `plan` 之后，读取 `batch.json`（以及同目录 `candidates.json` / `tone_ref.json`，如有），按本规范审校，
只把存在问题的条目写入 `findings.json`。

## 0. 候选裁决和分级

所有来源产生的候选先结合当前文本和上下文验证。语义、客观语法、必需占位符、强制术语或项目规范的实际缺陷按影响记 MIN/MAJ/CRT。历史表达差异或主观优化可记 SUG，合理变体直接排除。下列专项中的 SUG 示例仅用于证据尚不足的情形。候选来源和人工确认次数本身不决定严重度。母语级语言审校和独立语义检查覆盖全部段落。

## 0.1 分工与评审记忆（重要）

1. **代码只做召回**：代码只负责“可能有问题”的候选与机械校验；“是不是问题”一律由你（LLM）判定；不要把候选当成已确认的问题输出。
2. **评审记忆**：运行目录若存在 `editor_notes.md`（自然语言评审记忆），**必须阅读并优先适用**（例：祈愿句敬体不算文体不一致）。
3. **处理方式**：候选核对页的「处理方式」列 = `机械校验 / 语义判定 / 深度复审`；标为“深度复审”的条目须结合评审记忆与上下文再判，低置信不输出。

## 1. 模型评估指令（Model Evaluation Instruction）

【角色】资深本地化质量评估(LQE)专家，评估 {src_lang} → {tgt_lang} 的游戏/社媒文案翻译质量。
【项目背景】{brief}

【任务】逐条对比「原文 src」与「译文 tgt」，只报告确实存在的质量问题；无问题不输出。
【参考】items 中若带 tb(术语库命中) / tm(记忆库既有译法)，须优先据此判断术语与译法一致性。
【定位】items 中若带 ctx（key/定位，如 TID_SYSTEM_UI_..._NAME / _DES / _BTN）**或 key_type / ctx_note（语境备注）/ speaker（说话人）**，
必须结合位置与场景判断：
  1. 名称/按钮/标题类应简短、一般不带句末标点，写成整句或过长记 UID / PNC / LEN。
  2. 描述/详情类可为完整句；缺失必要信息记 OMS。
  3. 同一 key 前缀下的同类文案应保持一致，否则记 INC。
  key / key_type / ctx_note 仅作判断依据，不得当作术语或译文内容。

【错误类型 · 只能从下列短代码中选择】
OTH LEN GRM ADN OMS SPL TBL GMS PLC PNC UID UNT INC SOC MTR REL LAW LOC POL CSR
（含义见 error_taxonomy.md）

【严重度 · 只能选】
SUG=建议性改进(0) MIN=轻微(1) MAJ=重大(5) CRT=严重(10)

【判定原则】
1. 只报真实错误，禁止臆造，禁止把可接受的同义表达当错。
2. 先核对同一概念、语境和术语状态。强制译法被违背可记 TBL；历史 TM 差异只提供待核线索。
3. 增删了原文含义记 ADN/OMS；语义不等值记 MTR。
4. 同一概念按项目规范一致使用。目标语言的格、数、词形和有依据的合理变体均可接受。
5. Key 辅助判断功能和上下文。长度上限、句末标点和文体依实际项目规范。
6. **场景优先**：不得只凭单条原文下结论；凡有 key_type / ctx_note / 相邻句 / 说话人，须一并作为判据；证据不足时**不判**。

【输出 · 严格 JSON，不要多余文字，不要回显原文/译文】
{"findings":[{"id":"<条目id>","errors":[{"type":"MTR","severity":"MIN","note":"<报告语言说明>","suggestion":"<建议改译,可空>"}]}]}
例中只展示 findings 部分。_review 与分段审校记录按 SKILL.md 提交。无错误条目也必须记录为已审。

## 1.1 语气与呼称（TONE）—— 对话/剧情类必查

【依据】两类资料：
1. `tone_ref.json` / `tone_index.json`（项目呼称表，**按角色名**索引）。
2. `speaker_map.json`（项目 `refs/` 下，**按 “job uid × 角色码”** 映射说话人；项目内无该文件则不启用）。
按**说话人 S** 取
`first_person`、`second_person`、`honorific`、`tone`（语气/口調），以及 `address(S)[对象 O]`（对某对象的应称呼）。

【前提】说话人以 `candidates.json` 中 `type=TONE` 的 `speaker`/`group` 为准：
- 有真名（【Speaker】/“名：台词”前缀/`speaker_map` 映射）→ 可与呼称表联动，做**绝对语气/称呼判定**；
- 只有**角色码**（key 第 4 段，见 `speaker_map.json`）→ **只做“同一角色码内语气/称呼是否一致”**，不得下绝对结论；
- 仅被提及的角色不算说话人。batch items 的 `speaker_group` 字段同义。
**台词优先按适用的呼称表；说话人未知时只检查有证据的组内一致性**，并在 note 注明。

【必查项 · 必须成对 (说话人 S, 对象 O)】凡对话、旁白、剧情类文本（ctx/key 含 NPC/DIALOG/CONTENT/STORY 等）：
1. **语气**是否符合 S 的口調：敬体/常体、性别语气（～だ／～だわ）、粗鲁度、句尾习惯是否与 `tone(S)` 一致；
2. **称呼**是否用对：S 对 O 的称呼应与 `address(S)[O]` 一致（对长辈/下属/同伴本就不同）；
3. 同一 (S,O) 对在同批内必须统一。

【判定】（默认不计分，见 §0）
- 明显不符（用错称呼、语气与设定相反/敬体常体错位）→ `GMS`，按适用的角色设定及影响定级；
- 轻微偏差 → `GMS` + **SUG**；同一 (S,O) 前后不一致 → `INC` + **SUG**；
- 若 `tone_ref.json` 不存在，跳过本项并注明“无呼称表参考”。

【权重】类别权重按项目配置（语气类统一按 GMS 权重）；**仅当严重度 > SUG 时才实际影响得分**。

## 1.2 术语使用检查（TBL）—— 逐条必看

【依据】`candidates.json` 中 `type=TB`（源文命中术语库、但译文未使用该词条的目标术语）：
字段 `id / source / target / tb_src / tb_tgt / key_type / ctx_note / window_*`。

【双条件制】**只有同时满足**才可能判“未使用术语”：
- **A 术语义**：源文此处确实作术语义使用（非普通词义/修辞）；
- **B 领域适用**：该术语**适用于本文本类型**（由 `key_type` / `ctx_note` / 窗口判断）——例如技能/系统/活动词条**不适用于剧情/场景描写**。

【处理】
1. 逐条判断：译文是否真的没用到术语（可能用了同义表达，或该词条本就不适用）；
2. A∧B 成立且无正当差异，强制术语误用可按影响确认 `TBL`；义项或约束不明时记 SUG 或待核；
3. 词条本身可疑（源/目标对不上）→ 不记错，note 提示“术语库该词条疑似有误”；
4. 与 Phrase 自带术语 QA 无关，以本清单为准（Phrase 的术语/数字提示常为误报）。

## 1.3 记忆库一致性（TM）

【依据】`candidates.json` 中 `type=TM`（源文命中 TM，但本句译文与 TM 建议实质不同），
字段 `id / source / job_target / tm_target / tm_date`；以及 items 中的 `tm`。

【处理】
1. 若本句译文**更贴场景/更优**、或 TM 来自**不同语境/更旧版本** → 不判错（可在 note 建议更新 TM）；
2. 若确为应复用而未复用（尤其 100%/101% 匹配却改写）、且无正当理由 → `INC` + **SUG**；
3. 较新 TM 未必更优，**不预设谁对**，只报差异交人工。

## 1.4 一致性（同原文不同译文 / 同译文不同原文）

【依据】`candidates.json` 中 `type=CONS_SRC`（同一原文出现 ≥2 种译文）与 `type=CONS_TGT`（同一译文对应 ≥2 种原文）。

【处理】
1. `CONS_SRC`：语境/说话人相同却译法不同 → `INC` + **SUG**；若差异可由不同角色口吻/敬语/单复数解释 → 不判；
2. `CONS_TGT`：不同源文因应区分却共用同一译文（疑似误用/复制）→ `INC` + **SUG**；合理同义/固定套话 → 不判。

## 1.5 机械项（PLC / NUM / UNT / LEN）

【依据】`candidates.json` 中 `type=PLC / NUM / UNT / LEN`（占位符不一致 / 数字漏译 / 未翻译 / 超长）。
【处理】这类**误报低**，可较直接地判定（默认仍走 SUG；确认后可升 MIN，占位符/未译可升 MAJ）：
1. 占位符（`{n}`/`%s`/标签）数量或编号不一致 → `PLC`；
2. 源文数字未出现在译文且非序数/本地化改写 → `LOC`（本地化数字写法差异不判）；
3. 译文为空 → `UNT`；
4. 译文超过 `x-max-len` 的**可见字数**（已去占位符/标签后计数，即 `evidence.len`）→ `LEN`；判级：默认 `SUG`，明显超长或 UI 关键位置 → `MIN`。（`max_len` 语义已由用户确认：译文可见字数上限）

## 1.6 场景与键（Key）判据 —— 贯穿全部检查

1. **文本类型**由 `key_type` 判（`TID_TERM_TERM_*`＝术语条；`TID_NPC_NAME_*`＝人名；`TIDE_PLAYER_CONTENT_*`＝玩家向正文；`*_DIALOG_*`＝对白；`*_DES`＝描述）。
2. **领域适用**：剧情对白也可能引用技能名；核对当前义项及实际指代。
3. **格式约束**：名称/按钮宜短、一般不带句末标点；描述可成句；同一 key 前缀必须一致。
4. **多行窗口**：`window_before/after`（仅候选条目附带）用于确定“谁对谁说”、场景与语气；窗口内的角色/对象/术语必须统一。

## 1.7 项目排除表与人工回流

1. **排除表/正当差异库（已可用）**：项目目录下 `tb/term_exclude.json`、`cons/tm_exclude.json`、`cons/justified_variants.json`
   的条目**已在候选生成阶段自动过滤**（`--include-all` 可临时忽略），避免重复误报。
2. **人工回流**：`lqe_feedback.py --project-dir <项目目录>` 会把人工判定为“拒绝(误报)”的条目自动写回上述文件（TB→term_exclude，其余→justified_variants），下次运行直接跳过。

## 1.8 风格指南（STYLE）—— 计入得分

【依据】运行目录里的 `style_ref.json`（项目风格指南；结构见其 `meta.usage`），含三部分：
- `rules`：类别/具体类别/翻译方向/中文方案/日文方针/正例/反例（文体、语气、标点、数字·日期·时间·等级格式、名称、文化禁忌、术语…）；
- `notation`：**統一表記**（该用 vs 不该用）；
- `terms`：**統一用語**（原文→该用/不该用）。

【候选】`candidates.json` 中 `type=STYLE`（統一表記/統一用語的“不该用”写法出现在译文）。
【前提】判定前先读运行目录 `editor_notes.md`（自然语言评审记忆）；涉及文体时先判修辞功能（祈愿/引用/台词混排等），有正当功能的不按“不一致”处理。

【判定】逐条对照，确实违反风格指南则记错，**按对应错误类型计分**（本项**计入得分**，不是建议档）：
1. 标点/符号/空格 → `PNC`；
2. 数字·英字·日期·时间·等级 格式 → `LOC`；
3. 文体/语气（敬体 vs 常体）与所属类别不符 → `GMS`（例：描述/提示/交互应常体，玩法引导/操作应敬体）；
4. 名称（人名/地名/成就/技能/任务/道具/皮肤）译法 → `TBL`（有对应术语）或 `GMS`；
5. 統一表記（如「いったい」不写「一体」）→ `GMS`；
6. 統一用語（如 铲子→スコップ，不写シャベル）→ `TBL`；
7. 文化/法律禁忌 → `SOC`。

【严重度】默认 `MIN`；影响理解/违反核心规则/同类多处 → `MAJ`。

【规则解析】`rules` 中的 `ok`/`ng` 为正/反例，`zh`/`ja` 为中/日文规则描述；同一类别下多条规则取适用者。

【文体判定】依 `style_ref.json` 的 `key_register`（key 前缀 → `{kind, register}`，最长优先）：
- `kind=说明` 且 `register=常体/敬体` 时才判文体；`kind=名称/术语` **不判文体**；`kind=台词` → 转 TONE（按呼称表）；
- **同 key_type 文体不统一**（多数为一种、少数为另一种）→ 记 `GMS` + **SUG（疑似）**，交译员确认；
- 候选：`candidates.json` 中 `type=STYLE, kind=register`（单个错位）与 `kind=register_consistency`（类内不统一）。

## 1.9 Phrase 自带 QA（QA）—— 候选，需过滤

【依据】运行时调用 Phrase QA（`POST .../qualityAssurances/run`，只计算并返回 warnings，不写数据）→ `candidates.json` 中 `type=QA`：
字段 `qa_type / term / suggested / number / repeated / ignored / code`。

【处理】
1. 逐条判真伪（Phrase 的术语/数字提示**常为误报**）；结合文本类型与语义角色判断（剧情/场景描写里的普通表述 vs 术语/专名）；确属问题 → 按 `code` 记错并计分；
2. `ignored=true` 的条目已在工具层剔除，**不会出现在候选里**，无需处理；
3. 类型→代码：`NonConformingTerm/Terminology/ForbiddenTerm`→`TBL`；`Extra/MissingNumbers`→`LOC`；`Spaces/TrailingPunctuation`→`PNC`；`SpellCheck`→`SPL`；`TranslationLength`→`LEN`；`RepeatedWord(s)`→`UID`；`Tags/Formatting`→`PLC`；`EmptyTranslation/TargetSourceIdentical`→`UNT`；`InconsistentTranslation/FuzzyInconsistency`→`INC`。

## 1.10 额外只读参考（译者/评论/术语元数据）

运行时会附带以下**只读**信息，供判断参考（均不直接扣分，除非确属问题）：
1. **译者/修改者**：items 带 `by`（译者）/`mod_by`（修改者）→ 判“同批是否同一人处理”、定位责任人；
2. **评论**：`conversations.json` + `candidates.json` 中 `type=COMMENT`（客户/译员对某段的评论，含 `comment/author/date`）→ **强参考**，如客户已说明“此处改为意译”，就不要再当错；
3. **术语元数据**：TB 候选带 `tb_meta`（`tb / status / preferred / forbidden / note / createdAt / createdBy`）→ 判“词条来源/领域/是否首选”（如词条来自技能/系统表且创建于近期，那么它很可能**不适用于剧情文本**）。

## 2. 输入片段格式（Input Payload）

// 运行目录另有：candidates.json（候选清单）、tone_ref.json（完整呼称表）、tone_index.json（精简呼称索引，按本批说话人裁剪）、editor_notes.md（评审记忆，若有）、style_ref.json（风格指南）。
{"brief":"<项目简报>","items":[
  {"id":"1001","ctx":"TID_SYSTEM_UI_ROLE_TAG_4_DES","key_type":"TID_SYSTEM_UI","ctx_note":"活动说明",
   "speaker":"","src":"Welcome to the event.","tgt":"欢迎参加本次活动。","tb":[{"s":"Guest Editor","t":"客座编辑"}]},
  {"id":"1002","src":"Award: Guest Editor","tgt":"奖励：客座编辑","tm":"...","window_before":["..."]}
]}

## 3. 评分协议（模型不参与，脚本计算）

原始罚分(类别) = Σ_级别 罚分(级别) × 该级别计数
权重罚分(类别) = 原始罚分 × 权重
score = max( (1 - Σ_类别 权重罚分 / 原文字数) × 100 , 0 )
status = score >= threshold ? "通过" : "未通过"

> SUG 罚分为 0。确认的问题按其类别权重和实际严重度计分。

## 4. 关键约束（保证可复现 + 省 token）

1. 输出短代码（MTR/MIN），本地映射为全称与中文，输出端 token 大幅下降。
2. 不回显 src/tgt、不写思维链、note ≤ 60 字、无错则零输出。
3. Benchmark 记录实际模型版本和推理配置；确定性计分单独回归。
4. 若某条目命中 tb/tm/candidates，提示模型核对；未命中的条目不注入任何参考（避免上下文膨胀）。
5. 窗口仅随候选条目附带，不整批展开，控制 token。

## 5. 范围

逐段检查目标语拼写、语法、搭配、语序和自然度。说明能验证的语言缺陷和实际影响，尊重合乎项目语境的多种表达。源文疑点及需要法务或当地专业判断的事项单列待确认。正式评估使用工作流原始译文，建议留在报告。
