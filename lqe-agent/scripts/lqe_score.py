#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Score —— 确定性打分器。模型只负责“找错+定级+评论”，分数完全由本脚本计算。
公式：score = max((1 - Σ(权重×罚分)/原文字数)*100, 0)；status = 通过 if score>=threshold（默认 99）

用法: python lqe_score.py --config project.json --batch batch.json --findings findings.json --out scored.json
"""
import argparse, json, os, re, sys

DEFAULT_TAXONOMY = [
    ("OTH", "Other", 1.0, "其他"), ("LEN", "Length", 1.0, "长度"), ("GRM", "Grammar", 1.5, "语法"),
    ("ADN", "Addition", 1.5, "增译"), ("OMS", "Omission", 1.5, "漏译"), ("SPL", "Spelling", 1.5, "拼写"),
    ("TBL", "TermBase", 1.5, "术语库"), ("GMS", "GameStyle", 1.5, "游戏风格"),
    ("PLC", "Placeholder", 1.0, "占位符"), ("PNC", "Punctuation", 1.5, "标点"),
    ("UID", "Unidiomatic", 1.5, "不地道"), ("UNT", "Untranslated", 1.5, "未翻译"),
    ("INC", "Inconsistency", 1.5, "不一致"), ("SOC", "SocialCulture", 1.5, "社会文化"),
    ("MTR", "Mistranslation", 1.5, "误译"), ("REL", "ReligiousTaboo", 1.5, "宗教禁忌"),
    ("LAW", "LawAndRegulation", 1.5, "法律法规"), ("LOC", "LocaleConvention", 1.0, "地区习惯"),
    ("POL", "PoliticalSensitivity", 1.5, "政治敏感"), ("CSR", "CultureSpecificReference", 1.0, "文化专有项"),
    ("TONE", "ToneAddress", 2.0, "语气/呼称"),
]
# Keep the legacy TONE summary row for old workbook coordinates and replay.
ALIASES = {"TONE": "GMS", "TONEADDRESS": "GMS", "语气/呼称": "GMS", "STYLE": "GMS",
           "NUM": "LOC", "TM": "INC", "CONS": "INC", "TB": "TBL"}


def canonical_code(value):
    code = str(value or "").strip().upper()
    return ALIASES.get(code, code)


DEFAULT_PENALTIES = {"SUG": 0, "MIN": 1, "MAJ": 5, "CRT": 10}
DEFAULT_THRESHOLD = 99
SEVERITY_ORDER = ["SUG", "MIN", "MAJ", "CRT"]
SEVERITY_CN = {"SUG": "建议性改进", "MIN": "轻微", "MAJ": "重大", "CRT": "严重"}
SEVERITY_ALIAS = {"suggestive": "SUG", "suggestion": "SUG", "sug": "SUG", "建议性改进": "SUG", "建议": "SUG",
                  "minor": "MIN", "min": "MIN", "轻微": "MIN", "major": "MAJ", "maj": "MAJ", "重大": "MAJ",
                  "critical": "CRT", "severe": "CRT", "crt": "CRT", "严重": "CRT"}
TYPE_ALIAS = {code.lower(): code for code, _, _, _ in DEFAULT_TAXONOMY}
TYPE_ALIAS.update({name.lower(): code for code, name, _, _ in DEFAULT_TAXONOMY})
TYPE_ALIAS.update({cn: code for code, _, _, cn in DEFAULT_TAXONOMY})


def _load_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def norm_sev(x):
    if x is None:
        return "MIN"
    k = str(x).strip().lower()
    return SEVERITY_ALIAS.get(k, str(x).strip().upper() if str(x).strip().upper() in DEFAULT_PENALTIES else "MIN")


def norm_type(x, alias=None):
    if x is None:
        return "OTH"
    k = str(x).strip()
    a = alias or TYPE_ALIAS
    return a.get(k, a.get(k.lower(), "OTH"))


def build_taxonomy(cfg):
    tax = [(c, n, w, cn) for (c, n, w, cn) in DEFAULT_TAXONOMY]
    for code, w in (cfg.get("category_weights") or {}).items():
        for i, (c, n, _, cn) in enumerate(tax):
            if c == code:
                tax[i] = (c, n, float(w), cn)
    for c in (cfg.get("disabled_categories") or []):
        tax = [t for t in tax if t[0] != c]
    for item in (cfg.get("custom_categories") or []):
        tax.append((item["code"], item["name"], float(item.get("weight", 1.0)), item.get("cn", item["name"])))
    return tax


def main():
    ap = argparse.ArgumentParser(description="LQE 智能体 · 确定性打分")
    ap.add_argument("--config", required=True)
    ap.add_argument("--batch", required=True)
    ap.add_argument("--findings", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--canonical-types", action="store_true", help="Use current review taxonomy")
    args = ap.parse_args()

    cfg = _load_json(args.config)
    batch = _load_json(args.batch)
    findings = _load_json(args.findings)

    penalties = dict(DEFAULT_PENALTIES)
    penalties.update({k.upper(): v for k, v in (cfg.get("severity_penalties") or {}).items()})
    tax = build_taxonomy(cfg)
    tax_by_code = {c: (n, w, cn) for (c, n, w, cn) in tax}
    type_alias = dict(TYPE_ALIAS)
    for (c, n, _w, cn) in tax:
        type_alias[c.lower()] = c
        type_alias[n.lower()] = c
        type_alias[cn] = c
    threshold = cfg.get("threshold", batch.get("meta", {}).get("threshold", DEFAULT_THRESHOLD))
    src_len = batch["stats"]["total_src_len"] or 1

    counts = {c: {s: 0 for s in SEVERITY_ORDER} for (c, _, _, _) in tax}
    file_findings = findings if isinstance(findings, list) else findings["findings"]
    review = findings.get("_review") if isinstance(findings, dict) else None
    import lqe_state
    item_meta = lqe_state.batch_index(batch)
    seen_errors = set()
    unknown_ids = []
    flat = []
    for f in file_findings:
        fid = str(f.get("id", ""))
        for e in f.get("errors", []):
            raw_code = e.get("type") or e.get("error_type")
            if args.canonical_types or str(raw_code).upper() in ("STYLE", "NUM", "TM", "CONS", "TB"):
                raw_code = canonical_code(raw_code)
            if args.canonical_types:
                if not isinstance(raw_code, str) or (raw_code.lower() not in type_alias and raw_code not in type_alias):
                    raise ValueError("Unknown finding category at " + fid)
                level = str(e.get("severity") or e.get("level") or "").strip().lower()
                if level not in SEVERITY_ALIAS:
                    raise ValueError("Unknown finding severity at " + fid)
                if not str(e.get("note") or e.get("comment") or "").strip():
                    raise ValueError("Missing finding evidence at " + fid)
            code = norm_type(raw_code, type_alias)
            if fid not in item_meta:
                raise ValueError("Unknown finding ID: " + fid)
            sev = norm_sev(e.get("severity") or e.get("level"))
            if code not in counts:
                code = "OTH"
            key = (fid, code, sev, (e.get("note") or e.get("comment") or "").strip(),
                   (e.get("suggestion") or e.get("fix") or "").strip())
            if args.canonical_types and key in seen_errors:
                continue
            seen_errors.add(key)
            counts[code][sev] += 1
            item = item_meta.get(fid, {})
            if fid and fid not in item_meta:
                unknown_ids.append(fid)
            flat.append({"id": fid, "src": item.get("src", f.get("src", "")),
                         "tgt": item.get("tgt", f.get("tgt", "")),
                         "type": code, "type_name": tax_by_code.get(code, ("Other", 1.0, "其他"))[0],
                         "severity": sev, "severity_cn": SEVERITY_CN[sev],
                         "note": (e.get("note") or e.get("comment") or "").strip(),
                         "suggestion": (e.get("suggestion") or e.get("fix") or "").strip(),
                         "tb": item.get("tb", []), "tm": item.get("tm", ""),
                         "key": item.get("ctx", ""), "key_type": item.get("key_type", ""),
                         "speaker": item.get("speaker", ""), "speaker_group": item.get("speaker_group", ""),
                         "ctx_note": item.get("ctx_note", "")})

    issue_groups = {item_meta[f["id"]]["id"] for f in flat}
    summary_rows = []
    raw_total = weighted_total = 0
    for (c, n, w, cn) in tax:
        raw = sum(penalties[s] * counts[c][s] for s in SEVERITY_ORDER)
        weighted = raw * w
        raw_total += raw
        weighted_total += weighted
        summary_rows.append({"code": c, "name": n, "cn": cn, "weight": w,
                             "counts": dict(counts[c]), "raw": raw, "weighted": round(weighted, 4)})

    score = round(max((1 - weighted_total / src_len) * 100, 0.0), 2)
    status = "通过" if score >= threshold else "未通过"
    out = {"meta": dict(batch.get("meta", {})), "stats": batch.get("stats", {}),
           "review": review,
           "summary": {"src_len": src_len, "threshold": threshold, "score": score, "status": status,
                       "raw_penalty": round(raw_total, 4), "weighted_penalty": round(weighted_total, 4),
                       "unique_items_with_findings": len(issue_groups), "total_findings": len(flat), "severity_cn": SEVERITY_CN, "rows": summary_rows},
           "findings": flat}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    if not review:
        print("warn: findings.json 缺少 _review 声明（LLM 语义审校未注明）；请确认已做全量逐段审校（MTR/OMS/ADN/GRM/SPL/PNC）。", file=sys.stderr)
    _src = str((cfg.get("src_lang") or batch.get("meta", {}).get("src_lang") or "")).lower()
    if _src.startswith("en"):
        _cjk = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
        _bad = [f["id"] for f in flat if _cjk.search(f.get("note") or "")]
        if _bad:
            print("warn: 英文报告的问题说明应全英文，但有 %d 条含中日韩文字（如 %s）" % (len(_bad), _bad[0]), file=sys.stderr)
    if unknown_ids:
        print("warn: %d 条 findings 的 id 未在 batch 中找到（src/tgt 可能为空）: %s"
              % (len(set(unknown_ids)), ", ".join(sorted(set(unknown_ids))[:5])), file=sys.stderr)
    print(json.dumps({"score": score, "status": status, "findings": len(flat),
                      "unknown_ids": len(set(unknown_ids)),
                      "weighted_penalty": round(weighted_total, 4)}, ensure_ascii=False))
    print("scored -> %s" % args.out)


if __name__ == "__main__":
    main()
