#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Run —— 一键编排。
  plan   : 读取双语文件 + TB/TM -> 压缩批次 batch.json
  finish : 合并 AI 助手 findings.json 与候选自动 SUG -> 打分并渲染记分卡 report.xlsx
  feedback: 读回人工复核，出精确率与金标准

用法:
  python lqe_run.py plan   --config project.json --input a.xlsx [b.xlsx] --workdir out/
  python lqe_run.py finish --config project.json --workdir out/ [--candidates cand.json] [--segmeta meta.json]
  python lqe_run.py feedback --config project.json --report out/report.xlsx --workdir out/
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from pathlib import Path
import lqe_state
import lqe_ingest
import lqe_score
import lqe_report
import lqe_feedback
import lqe_suggest


def call(module, argv):
    old = sys.argv
    sys.argv = [module.__name__] + argv
    try:
        module.main()
    finally:
        sys.argv = old


def _merge_findings(agent_path, sug_path, out_path):
    """把 AI 助手 findings.json 与候选自动 SUG 合并：助手条目优先，按 (id, code) 去重。
    findings.json 可用 `_suppress`（列表，元素为 id 或 "id:CODE"）抑制自动 SUG；`_review` 透传。"""
    review = None
    suppress = set()
    have = set()
    merged = []
    if os.path.exists(agent_path):
        a = json.load(open(agent_path, encoding="utf-8-sig"))
        if isinstance(a, dict):
            review = a.get("_review")
            suppress = set(str(x) for x in (a.get("_suppress") or []))
            fl = a.get("findings") or []
        else:
            fl = a if isinstance(a, list) else []
        for f in fl:
            for e in f.get("errors", []):
                have.add((str(f.get("id")), lqe_score.canonical_code(e.get("type"))))
            merged.append(f)
    if os.path.exists(sug_path):
        s = json.load(open(sug_path, encoding="utf-8-sig"))
        suggested = set()
        for f in (s.get("findings") or []):
            fid = f.get("id")
            if fid in suppress:
                continue
            errs = []
            for e in f.get("errors", []):
                code = (e.get("type") or "").upper()
                if (str(fid), lqe_score.canonical_code(code)) in have or ("%s:%s" % (fid, code)) in suppress:
                    continue
                signature = (fid, code, e.get("note", ""), e.get("suggestion", ""))
                if signature not in suggested:
                    errs.append(e)
                    suggested.add(signature)
            if errs:
                merged.append({"id": fid, "errors": errs})
    out = {"findings": merged}
    if review:
        out["_review"] = review
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="LQE 智能体 · 编排")
    ap.add_argument("cmd", choices=["plan", "record-review", "finish", "feedback"])
    ap.add_argument("--config", required=True)
    ap.add_argument("--input", nargs="*", default=[])
    ap.add_argument("--workdir", default="lqe_out")
    ap.add_argument("--report", default=None)
    ap.add_argument("--candidates", default=None)
    ap.add_argument("--segmeta", default=None)
    ap.add_argument("--project-dir", default=None)
    ap.add_argument("--ids-file", help="JSON array of original IDs reviewed in this pass")
    ap.add_argument("--batch-sha256", help="Batch revision used for the review")
    args = ap.parse_args()

    os.makedirs(args.workdir, exist_ok=True)
    batch = os.path.join(args.workdir, "batch.json")
    scored = os.path.join(args.workdir, "scored.json")
    findings = os.path.join(args.workdir, "findings.json")
    report = args.report or os.path.join(args.workdir, "report.xlsx")

    if args.cmd == "plan":
        if not args.input:
            sys.exit("plan 需要 --input 双语文件")
        call(lqe_ingest, ["--config", args.config, "--input"] + args.input + ["--out", batch])
        from lqe_assets import plan_context
        plan_context(lqe_state.read(args.config), lqe_state.read(batch), args.workdir)
        print("batch_sha256:", lqe_state.start_review(args.workdir))
        print("\n" + "=" * 70)
        print("下一步：交给 AI 助手按 references/evaluation_spec.md 全量逐段审校，写: %s" % findings)
        print("=" * 70)
    elif args.cmd == "record-review":
        if not args.ids_file or not args.batch_sha256:
            ap.error("record-review requires --ids-file and --batch-sha256")
        lqe_state.record_review(args.workdir, args.batch_sha256, lqe_state.read(args.ids_file))
    elif args.cmd == "finish":
        agent = lqe_state.read(findings)
        lqe_state.validate_review(args.workdir, agent)
        use = findings
        if args.candidates and os.path.exists(args.candidates):
            sug = os.path.join(args.workdir, "findings_sug.json")
            call(lqe_suggest, ["--config", args.config, "--batch", batch, "--agent-findings", findings,
                               "--candidates", args.candidates, "--out", sug])
            merged = os.path.join(args.workdir, "findings.merged.json")
            use = _merge_findings(findings, sug, merged)
            print("[merge] 助手 findings + 候选自动 SUG -> %s" % use)
        call(lqe_score, ["--canonical-types", "--config", args.config, "--batch", batch, "--findings", use, "--out", scored])
        _rep = ["--config", args.config, "--scored", scored, "--out", report]
        if args.candidates and os.path.exists(args.candidates):
            _rep += ["--candidates", args.candidates]
        if args.segmeta and os.path.exists(args.segmeta):
            _rep += ["--segmeta", args.segmeta]
        call(lqe_report, _rep)
        print("\n记分卡: %s" % report)
    elif args.cmd == "feedback":
        _fb = ["--report", report,
               "--out", os.path.join(args.workdir, "metrics.json"),
               "--golden", os.path.join(args.workdir, "golden.jsonl")]
        if args.project_dir:
            _fb += ["--project-dir", args.project_dir]
        call(lqe_feedback, _fb)


if __name__ == "__main__":
    main()
