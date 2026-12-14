# Phrase LQE v0.4 本地便携包

迁移版，项目索引为空。首次运行从你提供的 Phrase 链接识别项目和语言对，按账号权限获取资料。

## 首次使用

1. 完整解压 ZIP。将 lqe-agent 放到智能体可读写的工作目录，或安装到该智能体的技能目录。宿主需要 Python 3.11+ 和访问 Phrase 的网络权限。包内已附 Excel 依赖与许可证。
2. 运行 `python lqe.py configure --region eu` 按提示配置（美国区用 `us`）。如需手动配置，先将 phrase.example.json 复制为 phrase.local.json，再用文本编辑器打开与 lqe.py 同目录的 **phrase.local.json**。把自己的 Token 粘贴到 `"token": ""` 的双引号之间，保存为 UTF-8。每个解压副本单独配置。默认是 EU 区。美国区将 base_url 设为 https://us.cloud.memsource.com/web/api2/v1，platform_base_url 设为 https://us.phrase.com。
3. 给智能体发送“请读取 lqe-agent/SKILL.md，对以下 Phrase Job 完成所有审校批次并交付 Excel”，然后附上链接。如果宿主支持自动加载技能，直接发送 Job 链接即可。

## 命令与交付

在 lqe-agent 目录中运行。Windows 可将 python 换为 py -3，macOS 或 Linux 可换为 python3。

```sh
python lqe.py start --asset-mode full "<Phrase Job 链接>"
python lqe.py status "<job_dir>"
python lqe.py submit "<job_dir>" "<本批审校 JSON 的路径>"
```

start 拉取双语和允许访问的参考资料。智能体逐批读原文、译文与候选，按 SKILL.md 提交结果。最后一批完成后，程序返回 report 路径。按项目、语言对和北京时间归档到 phrase-lqe-projects/<项目>/lqe/<语言对>/。

如需在本机浏览全部报告，在包目录运行 `python scripts/report_portal.py`，然后在同一台电脑打开 http://127.0.0.1:3001/ 。每份报告都有独立下载按钮。

跨设备分发时使用本次下载的原始 ZIP。已填写的 phrase.local.json 保存在自己的设备。完整的术语、评分与审校规范见 references/evaluation_spec.md。
