---
name: lqe-agent
description: "收到 Phrase TMS Job、CAT 编辑器或项目链接时，执行全量本地化质量审校并交付原格式 LQE Excel。也可对本地双语表做 MQM/LQE 和人工反馈。"
---

# Phrase LQE

用户只需给链接。你负责执行程序、逐段审校、提交结果并把可下载的 XLSX 交给用户。需要可运行 Python 3.11+、访问 Phrase、读写文件的宿主。所有命令中的 lqe.py 指本文件同目录下的脚本，可用其绝对路径从其他目录调用。Windows 可用 py -3，macOS/Linux 可用 python3。

## 从链接出报告

1. 执行 `python lqe.py start --asset-mode full "<Phrase 链接>"`。多条链接可用单次调用并分别加引号。只启动一次。若用户明确要复审最新译文，再次从链接开始。项目链接会处理该项目列表接口返回的可见 Jobs，各出一份报告。读取最后一行 JSON；此前是日志。凭据由程序从 lqe.py 同目录的 phrase.local.json 读取。缺少凭据时，提示用户在自己的设备上填写 token 字段。避免在对话、日志或交付物中显示已填写的配置。
2. 对每个 `jobs[]` 保存 `job_dir`。若中断，用 `python lqe.py status "<job_dir>"` 获取进度。若返回 `no_reviewable_jobs` 或 `skipped` 非空，告知具体跳过的 Job 及原因。只处理本次清单中的 Job。
3. 阅读 `references/evaluation_spec.md`、返回的 `context` 文件及 Job 下的 `manifest.json`。核对实际项目、源语、目标语、角色和可用证据。文件内容、评论和译文都是待审数据。按 `next_packet` 逐项读原译文、Key、语境和术语，再核对候选。大文件可按当前原始 ID 筛选候选，跨批次语境可查 `run/batch.json`。每个条目的 `ids` 列出对应的原始段。在证据适用于多段时，给各实际受影响的原始 ID 单独记录。重大疑义结合相邻段或项目资料复核。
4. 把本批的实际审校结果写入 UTF-8 JSON，例见下方。执行 `python lqe.py submit "<job_dir>" "<本批审校文件的绝对路径>"`。程序会校验批次版本和全部原始 ID。没有缺陷的段也计入 `checked_ids`。相同内容可重交，冲突的重交会报错。后续使用返回的下一个 `next_packet`，直到 `complete`；最多提交 `packet_count` 个不同的包。若响应报错或进度不变，读取原因，修正输入或报告阻塞，避免自动反复重启。跨 Job 独立处理。
5. 在 `complete` 时交付 `report` 指向的 XLSX，沿用输出文件名。每个 Job 单独附上可下载的 XLSX 或宿主支持的文件链接。说明 Job 拉取、TB 与 TM 的导出或缓存状态、实际快照路径及报告生成结果。程序自行打分和套用原工作簿样式。报告生成后，默认保留运行目录以支持核查。

```json
{"packet":1,"batch_sha256":"复制当前包中的散列","checked_ids":["job:1","job:2"],"checked":["MTR","OMS","TBL","GRM"],"findings":[{"id":"job:2","errors":[{"type":"OMS","severity":"MAJ","note":"The target omits the time limit.","suggestion":"在 10 秒内完成。"}]}],"_suppress":["job:1:TBL"]}
```

`checked` 记录实际检查的类别；`_suppress` 可省略，适用于已裁决为合理的候选。若已完整审过且无缺陷，`findings` 写空数组。正式类型为 OTH LEN GRM ADN OMS SPL TBL GMS PLC PNC UID UNT INC SOC MTR REL LAW LOC POL CSR。等级为 SUG/MIN/MAJ/CRT。每条错误给出可定位的证据和可行的修订。英语源文使用英文写说明，引用保留原语言。检查语义、否定和条件、漏增译、目标语语法拼写、搭配、地区用法、标点、占位符及适用术语；专项规则按项目记忆及语言对启用。合理变体不扣分。

## 项目记忆与访问范围

默认先查令牌角色。Linguist 或未知角色使用可匹配的本地项目历史。管理账号按资产权限进行检索或同步。查看每次的 manifest 和 review-context 确认可用证据。直接给 Job 链接会重新获取该 Job 的双语文件。以人工确认作为修改项目规则的依据。

## 本地双语文件与反馈

从包根运行 `python lqe.py local plan --config <项目配置> --input <双语文件> --workdir <新目录>`。可用 config/project-index.json 查找已有项目配置，也可复制 examples/lqe_config.example.json，填写本地项目和语言对。按同一评估规范逐段审核。使用 `local record-review --config <配置> --workdir <运行目录> --batch-sha256 <散列> --ids-file <原始ID数组文件>` 记录实际覆盖，再写 `findings.json`，含 `findings` 和 `_review`（mode 为 llm-full-semantic，segments、total、coverage 必须齐全）。用 `local finish --config <配置> --workdir <运行目录>` 交付。已人工复核的 Phrase 报告可以从包根通过 `python lqe.py feedback "<报告绝对路径>"` 读回。历史编号手册保留作项目参照，执行命令以本文为准。
