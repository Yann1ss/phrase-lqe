#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Suggest —— 候选(candidates.json) → findings（保守 SUG 建议档）转化器。

只把“仍值得人工确认”的候选写成 SUG（罚分 0、不计分，出现在【问题明细】供人工判准）；
QA / 文体(register) / 评论 / TONE 保留在【候选核对】页，不重复列示。
notes 语言随报告语言：英语源 → 英文；其余 → 中文。

用法: python lqe_suggest.py --config project.json --batch run/batch.json --candidates candidates.json --out run/findings.json
"""
import argparse, json, re, sys

def _norm(s):
    if not s:
        return ""
    s = s.lower().replace("ё", "е")
    s = re.sub(r"[^0-9a-zа-я\u3040-\u30ff\u4e00-\u9fff]+", " ", s)
    return " ".join(s.split())


def _used_in_target(term, tgt):
    """目标文本是否已（近似）包含该术语的写法：容忍大小写/词形变化（粗判）。"""
    t = _norm(term); g = _norm(tgt)
    if not t or not g:
        return False
    if t in g:
        return True
    for w in t.split():
        if len(w) >= 4 and w[:-1] in g:
            return True
        if len(w) >= 3 and w in g:
            return True
    return False


def _near_dup(a, b):
    return _norm(a) == _norm(b)


def _fmt_tm_date(s):
    s = (s or "").strip()
    if len(s) == 14 and s.isdigit():
        return "%s-%s-%s %s:%s" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12])
    return s


def _clip(s, n=150):
    """折叠空白并按词边界截断（避免截在词中间）。"""
    s = re.sub(r"\s+", " ", (s or "").strip())
    if len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0] + "\u2026"


def _lang_of(cfg):
    rl = (cfg.get("report_lang") or "").strip().lower()
    if rl in ("en", "zh"):
        return rl
    src = (cfg.get("src_lang") or "").strip().lower()
    return "en" if src.startswith("en") else "zh"


def main():
    ap = argparse.ArgumentParser(description="LQE 候选→SUG findings")
    ap.add_argument("--config", required=True)
    ap.add_argument("--batch", required=True)
    ap.add_argument("--candidates", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--agent-findings")
    args = ap.parse_args()

    cfg = json.load(open(args.config, encoding="utf-8-sig"))
    batch = json.load(open(args.batch, encoding="utf-8-sig"))
    cands = json.load(open(args.candidates, encoding="utf-8-sig"))
    if isinstance(cands, dict):
        cands = cands.get("candidates", [])
    from lqe_state import batch_index
    ids = batch_index(batch)
    lang = _lang_of(cfg)
    zh = (lang == "zh")

    by_id = {}
    order = []
    stats = {"keep": 0, "skip": 0}
    per_type = {}

    def add(i, code, note, extra=None):
        if i not in ids or not i:
            return
        if i not in by_id:
            by_id[i] = []
            order.append(i)
        e = {"type": code, "severity": "SUG", "note": _clip(note), "suggestion": ""}
        if extra:
            e.update(extra)
        by_id[i].append(e)
        per_type[code] = per_type.get(code, 0) + 1

    suppressed = set()
    if args.agent_findings:
        with open(args.agent_findings, encoding="utf-8-sig") as f:
            adjudicated = json.load(f)
        suppressed = set(map(str, adjudicated.get("_suppress", [])))
    code_for = {"TB": "TBL", "TM": "INC", "CONS_SRC": "INC", "CONS_TGT": "INC", "NUM": "LOC"}
    for c in cands:
        affected = [str(i) for i in [c.get("id"), *(c.get("ids") or [])] if i is not None]
        code = c.get("code") or code_for.get(c.get("type"), c.get("type"))
        if c.get("ignored") or any(i in suppressed or i + ":" + str(code) in suppressed for i in affected):
            continue
        if not c.get("id") and c.get("ids"):
            c = dict(c, id=next((v for v in c["ids"] if v in ids), None))
        t = c.get("type")
        if t == "TB":
            tar = c.get("target") or ""
            disp = c.get("tb_src_display") or c.get("tb_src") or ""
            if _used_in_target(c.get("tb_tgt") or "", tar):
                stats["skip"] += 1
                continue
            note = ("TB “%s → %s” not used in target; please confirm." % (disp, c.get("tb_tgt") or "")
                    if not zh else ("术语库「%s→%s」未使用，请确认统一。" % (disp, c.get("tb_tgt") or "")))
            add(c.get("id"), "TBL", note, {"tb": [{"s": disp, "t": c.get("tb_tgt") or ""}]})
        elif t == "TM":
            d = _fmt_tm_date(c.get("tm_date") or "")
            note = ("TM suggests “%s” (%s); current translation differs — please confirm."
                    % (c.get("tm_target") or "", d) if not zh else
                    "记忆库建议「%s」（%s），与当前译文不同，请确认。"
                    % (c.get("tm_target") or "", d))
            add(c.get("id"), "INC", note, {"tm": "%s (%s)" % (c.get("tm_target") or "", d)})
        elif t == "CONS_SRC":
            vs = [v for v in (c.get("variants") or []) if v]
            if len(vs) >= 2 and all(_near_dup(vs[0], v) for v in vs[1:]):
                stats["skip"] += 1
                continue
            note = ("Same source has multiple translations (%s); please confirm consistency."
                    % " / ".join(v[:20] for v in vs[:2]) if not zh else
                    "同一原文存在多种译法（%s），请确认统一。" % " / ".join(v[:20] for v in vs[:2]))
            add(c.get("id"), "INC", note)
        elif t == "CONS_TGT":
            ss = [s for s in (c.get("sources") or []) if s]
            if len(ss) >= 2 and all(_near_dup(ss[0], s) for s in ss[1:]):
                stats["skip"] += 1
                continue
            note = ("Same translation used for different sources (%s); please confirm."
                    % " / ".join(s[:20] for s in ss[:2]) if not zh else
                    "同一译文对应多个不同原文（%s），请确认。" % " / ".join(s[:20] for s in ss[:2]))
            add(c.get("id"), "INC", note)
        elif t == "PLC":
            ev = c.get("evidence") or {}
            sp = ev.get("src_ph") or []; tp = ev.get("tgt_ph") or []
            if zh:
                msg = "占位符不一致（原文：%s / 译文：%s），请确认。" % (", ".join(sp) or "无", ", ".join(tp) or "无")
            else:
                msg = "Placeholder mismatch (source: %s / target: %s); please check." % (", ".join(sp) or "none", ", ".join(tp) or "none")
            add(c.get("id"), "PLC", msg)
        elif t == "NUM":
            add(c.get("id"), "LOC", "数字漏译：请核对。" if zh else "A source number is missing in the target; please check.")
        elif t == "UNT":
            add(c.get("id"), "UNT", "译文为空，请补齐。" if zh else "Empty translation; please fill in.")
        elif t == "LEN":
            add(c.get("id"), "LEN", "译文超长：请核对长度限制。" if zh else "Target exceeds the length limit; please check.")
        elif t == "STYLE":
            if c.get("kind") == "notation":
                note = ("风格指南・統一表記：建议统一用「%s」，避免「%s」。" % (c.get("use"), c.get("avoid"))
                        if zh else ("Style guide: use “%s”, avoid “%s”." % (c.get("use"), c.get("avoid"))))
                add(c.get("id"), "GMS", note)
            else:
                stats["skip"] += 1
        else:
            stats["skip"] += 1

    out = {"findings": [{"id": i, "errors": by_id[i]} for i in order]}
    json.dump(out, open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(json.dumps({"lang": lang, "findings_items": len(out["findings"]),
                      "errors": sum(len(v) for v in by_id.values()),
                      "by_type": per_type, "skipped": stats["skip"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
