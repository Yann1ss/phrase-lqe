#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Feedback —— 读取人工复核后的记分卡，统计 AI 精确率，沉淀金标准样本。
为下一轮权重/规范优化提供依据，形成闭环。

用法:
  python lqe_feedback.py --report report.xlsx --out feedback/metrics.json --golden feedback/golden.jsonl
"""
import argparse, json, os, datetime

import hashlib
from pathlib import Path
import re
import lqe_state
import lqe_score
import openpyxl

DECISION_COL = "人工决策"
METRIC_ORDER = ["接受", "拒绝", "待定", ""]
# 中英文记分卡列名别名（en→ru 等英文报告用 Summary/Issues 与英文列名）
COL_ALIASES = {
    "原文": ["原文", "Source", "源文"],
    "原始译文": ["原始译文", "Target", "译文"],
    "错误类型": ["错误类型", "Error Type"],
    "严重度": ["严重度", "Severity"],
    "问题说明": ["问题说明", "Description"],
    "建议": ["建议", "建议改译", "Suggestion"],
    "修正错误类型": ["修正错误类型", "Corrected Type"],
    "修正严重度": ["修正严重度", "Corrected Severity"],
    "复核意见": ["复核意见", "Review Note", "Comment"],
    "复核人": ["复核人", "Reviewer"],
    "术语库(TB)命中": ["术语库(TB)命中", "TB Hits", "TB Hit"],
}
DECISION_ALIASES = ["人工决策", "Decision", "决策"]
SHEET_ALIASES = ["问题明细", "Issues"]
DECISION_MAP = {"accept": "接受", "accepted": "接受", "接受": "接受",
                "reject": "拒绝", "rejected": "拒绝", "拒绝": "拒绝",
                "pending": "待定", "待定": "待定"}


def main():
    ap = argparse.ArgumentParser(description="LQE 智能体 · 反馈闭环")
    ap.add_argument("--report", required=True)
    ap.add_argument("--out", required=True, help="指标 JSON 输出")
    ap.add_argument("--golden", required=True, help="金标准样本 jsonl（追加）")
    ap.add_argument("--sheet", default="问题明细")
    ap.add_argument("--project-dir", default=None,
                    help="可选：把人工‘拒绝’的条目回流为项目排除表/正当差异库")
    args = ap.parse_args()

    wb = openpyxl.load_workbook(args.report, data_only=True)
    ws = None
    if args.sheet in wb.sheetnames:
        ws = wb[args.sheet]
    else:
        for _n in SHEET_ALIASES:
            if _n in wb.sheetnames:
                ws = wb[_n]
                break
    if ws is None:
        raise ValueError("Missing Issues / 问题明细 sheet")
    headers = [c.value for c in ws[1]]
    idx = {}
    for i, h in enumerate(headers):
        if h:
            idx.setdefault(str(h).strip(), i)

    summary = next((wb[n] for n in ("Summary", "结果总览") if n in wb.sheetnames), None)
    fields = {}
    if summary:
        for vals in summary.iter_rows(min_row=3, max_row=6, values_only=True):
            for i, val in enumerate(vals[:-1]):
                if val in ("Project", "项目", "Language pair", "语言对", "Generated", "生成时间"):
                    fields[val] = vals[i + 1]
    project = fields.get("Project") or fields.get("项目") or ""
    pair = str(fields.get("Language pair") or fields.get("语言对") or "").split(" → ")
    if args.project_dir and (len(pair) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_-]+", x) for x in pair)):
        raise ValueError("A valid language pair is required to update project memory")

    def _col(name):
        for _a in COL_ALIASES.get(name, [name]):
            if _a in idx:
                return idx[_a]
        return None

    def g(row, name):
        if name == DECISION_COL:
            i = None
            for _a in DECISION_ALIASES:
                if _a in idx:
                    i = idx[_a]
                    break
        else:
            i = _col(name)
        if i is None:
            return ""
        v = row[i].value
        return "" if v is None else str(v).strip()

    total = accepted = rejected = pending = 0
    by_type = {}
    golden = []
    for row in ws.iter_rows(min_row=2):
        if not row or row[0].value in (None, ""):
            continue
        if not g(row, "原文") and not g(row, "问题说明"):
            continue
        total += 1
        _dec = g(row, DECISION_COL)
        dec = DECISION_MAP.get(_dec.lower(), _dec)
        rec = {
            "id": g(row, "Workflow ID"), "key": g(row, "Key"), "suggestion": g(row, "建议"),
            "project": project, "language_pair": pair, "src": g(row, "原文"), "tgt": g(row, "原始译文"),
            "ai_type": g(row, "错误类型"), "ai_severity": g(row, "严重度"),
            "note": g(row, "问题说明"),
            "decision": dec,
            "human_type": g(row, "修正错误类型"), "human_severity": g(row, "修正严重度"),
            "reason": g(row, "复核意见"), "reviewer": g(row, "复核人"),
            "tb_text": g(row, "术语库(TB)命中"),
        }
        if dec == "接受":
            accepted += 1; rec["label"] = "positive"
        elif dec == "拒绝":
            rejected += 1; rec["label"] = "negative"
        else:
            pending += 1; rec["label"] = "pending"
        golden.append(rec)
        t = rec["ai_type"] or "Unknown"
        d = by_type.setdefault(t, {"接受": 0, "拒绝": 0, "待定": 0})
        d[dec if dec in ("接受", "拒绝", "待定") else "待定"] += 1

    decided = accepted + rejected
    precision = round(accepted / decided * 100, 2) if decided else None
    metrics = {
        "generated_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "report": os.path.basename(args.report),
        "total_findings": total,
        "accepted": accepted, "rejected": rejected, "pending": pending,
        "precision_%": precision,
        "by_type": by_type,
    }
    wb.close()
    # Stable across renamed copies and edits to reviewer columns.
    context = [project, pair, fields.get("Generated") or fields.get("生成时间"),
               [[r[k] for k in ("id", "src", "tgt", "ai_type", "ai_severity", "note")] for r in golden]]
    report_key = hashlib.sha256(json.dumps(context, ensure_ascii=False).encode()).hexdigest()
    golden_path = Path(args.golden)
    appended = 0
    with lqe_state.locked(str(golden_path) + ".lock"):
        previous = golden_path.read_text(encoding="utf-8") if golden_path.exists() else ""
        rows = [json.loads(line) for line in previous.splitlines() if line.strip()]
        previous_round = [r for r in rows if r.get("_report_key") == report_key]
        if [{k: v for k, v in r.items() if not k.startswith("_")} for r in previous_round[-len(golden):]] != golden:
            records = [dict(r, _report_key=report_key, _ts=metrics["generated_at"]) for r in golden]
            appended = len(records)
            addition = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
            lqe_state.atomic_bytes(golden_path, (previous.rstrip("\n") + ("\n" if previous else "") + addition).encode())
        elif not golden_path.exists():
            lqe_state.atomic_bytes(golden_path, b"")
        if args.project_dir:
            folder = Path(args.project_dir) / "feedback/by-pair" / "__".join(pair)
            with lqe_state.locked(folder / "feedback.lock"):
                lqe_state.write(folder / "reports" / (report_key + ".json"), golden)
                variants = set()
                stats = {"codes": {}, "terms": {}}
                for stored in (folder / "reports").glob("*.json"):
                    for r in lqe_state.read(stored):
                        if r["decision"] not in ("接受", "拒绝"):
                            continue
                        code = lqe_score.canonical_code(lqe_score.norm_type(r["ai_type"]))
                        counts = stats["codes"].setdefault(code, {"accepted": 0, "rejected": 0})
                        counts["accepted" if r["decision"] == "接受" else "rejected"] += 1
                        # A rejected term finding may have unrelated TB hits on the same row.
                        # Only a specifically identified rejected term/variant may suppress future candidates.
                        if r["decision"] == "拒绝" and code == "INC":
                            variants.add((code, r["src"], r["tgt"], "", ""))
                lqe_state.write(folder / "rejected.json", sorted(variants))
                lqe_state.write(folder / "lqe_stats.json", stats)
                metrics["stats_updated"] = True
                metrics["scoped_rejected_variants"] = len(variants)
    lqe_state.write(args.out, metrics)
    print(json.dumps(metrics, ensure_ascii=False))
    print("metrics -> %s ; golden += %d" % (args.out, appended))


if __name__ == "__main__":
    main()
