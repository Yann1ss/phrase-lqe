# Phrase LQE v0.4

把 Phrase Job、CAT 编辑器或项目链接交给智能体，逐段审校译文，每个完成的 Job 生成一份 Excel 记分卡。程序负责拉取双语、召回候选和计算分数，智能体结合语境判断问题，人工复核后可回收反馈。

[下载 v0.4 便携包](https://github.com/Yann1ss/phrase-lqe/releases/download/v0.4/Phrase_LQE_v0.4.zip) · [更新日志与迁移对照](CHANGELOG.md) · [初版手册存档](docs/manual-20260918.md)

## 第一次使用

1. 安装 Python 3.11 或更新版本。完整解压便携包，保留整个 `lqe-agent` 目录。Excel 依赖和许可证已附在 `vendor/`。
2. 在终端进入 `lqe-agent`，运行 `python lqe.py configure --region eu`，按提示输入个人 Token。美国区将 `eu` 换成 `us`。也可按 [本地配置说明](lqe-agent/README.md) 手动填写。Windows 可用 `py -3`，macOS 和 Linux 可用 `python3`。
3. 让能运行 Python、读写该目录并访问 Phrase 的智能体加载 [SKILL.md](lqe-agent/SKILL.md)。发送下面的请求，附上实际链接。

> 请按 lqe-agent/SKILL.md 审完以下 Job 的全部批次，逐个交付 Excel，并列出跳过的 Job 及原因。

项目链接会展开为账号可见的多个 Job。只想审一份时请使用 Job 链接。术语库和翻译记忆库的可用范围取决于角色和权限，检查每个 Job 的 `manifest.json` 确认实际使用的资料。

## 跟踪审校进度

以下命令在 `lqe-agent` 目录执行。替换尖括号内的参数。已由智能体启动的任务可直接用第二条命令查询。

```sh
python lqe.py start --asset-mode full "<Phrase Job 链接>"
python lqe.py status "<job_dir>"
python lqe.py submit "<job_dir>" "<本批审校 JSON 绝对路径>"
```

- 从输出最后一行 JSON 保存每个 Job 的 `job_dir`。中断后用 `status` 取得 `next_packet`，需要重拉最新译文时才重新启动。
- 智能体按 [评估规范](lqe-agent/references/evaluation_spec.md) 审核每段。提交时要带本批散列和全部原始 ID，即使没有发现问题也要记录覆盖范围。出现散列或 ID 错误时，用当前批次重新核对。
- 看到 `complete` 后打开 `report` 指向的文件。遇到 `skipped` 或 `no_reviewable_jobs` 时检查返回原因、账号权限和 Job 状态。
- 只有本地双语文件时，按 [本地审校步骤](lqe-agent/SKILL.md#本地双语文件与反馈) 准备项目配置，执行 `local plan`、`local record-review` 和 `local finish`。

## 看报告与复核

先在总览查看分数和是否达标，再到明细核对原译文、问题分类、严重度与修改建议。得分为 `max(0, (1 - 加权罚分合计 / 原文长度) × 100)`。示例配置中 SUG、MIN、MAJ、CRT 的罚分分别为 0、1、5、10，通过阈值为 99。具体权重和阈值以项目配置为准。

报告归档在 `phrase-lqe-projects/<项目>/lqe/<语言对>/`。可运行 `python scripts/report_portal.py` 在本机浏览报告。完成人工复核后运行 `python lqe.py feedback "<报告绝对路径>"`。

保留运行目录可续审和追溯。迁移时使用干净的发布包，在新设备重新配置凭据。请勿分享已填写的配置、项目资料或运行目录。

## 离线验证

在 `lqe-agent` 目录运行以下命令。便携性测试使用本机模拟的 Phrase 服务。安装 LibreOffice 后可同时验证修改罚分后的公式重算。

```sh
python tests/offline_smoke_tests.py
python tests/regression_v2.py
python tests/portable.py
```
