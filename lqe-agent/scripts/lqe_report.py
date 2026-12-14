#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Report —— 生成“极简干净 + 易读”的记分卡 xlsx（2~3 张表）。
  1. Summary/结果总览：状态/得分/阈值 + 错误汇总（可审计公式、条件格式）
  2. Issues/问题明细：逐条问题 + 建议改译 + TB/TM 命中 + 人工复核列（下拉）
  3. Candidates/候选核对：候选清单（供人工判准；有候选时生成）
报告语言：config.report_lang（"en"/"zh"）；未指定时按源语言自动（英语源 → en；其余 → zh）。
用法: python lqe_report.py --scored scored.json --config project.json --out report.xlsx [--candidates candidates.json]
"""
import argparse, json, os, datetime

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.formatting.rule import FormulaRule
from openpyxl.utils import get_column_letter

C_INK, C_ACCENT, C_CREAM, C_WHITE, C_MUTED = "28314E", "AA2B3A", "F1E6D8", "FFFFFF", "8A8F9C"
C_ROW, C_REVIEW, C_REDBG, C_BORDER = "FBF7F0", "FDF7F0", "F6E3E6", "DCD3C4"
thin = Side(style="thin", color=C_BORDER)
BORDER = Border(left=thin, right=thin, top=thin, bottom=thin)

SEV_ORDER = ["SUG", "MIN", "MAJ", "CRT"]
SEV_WEIGHT = {"SUG": 0, "MIN": 1, "MAJ": 5, "CRT": 10}
SEV_ZH = {"SUG": "建议性改进", "MIN": "轻微", "MAJ": "重大", "CRT": "严重"}
SEV_EN = {"SUG": "Suggestion", "MIN": "Minor", "MAJ": "Major", "CRT": "Critical"}

TYPE_CN = {"OTH": "其他", "LEN": "长度", "GRM": "语法", "ADN": "增译", "OMS": "漏译", "SPL": "拼写",
           "TBL": "术语库", "GMS": "游戏风格", "PLC": "占位符", "PNC": "标点", "UID": "不地道",
           "UNT": "未翻译", "INC": "不一致", "SOC": "社会文化", "MTR": "误译", "REL": "宗教禁忌",
           "LAW": "法律法规", "LOC": "地区习惯", "POL": "政治敏感", "CSR": "文化专有项",
           "TONE": "语气/呼称"}
TYPE_EN = {"OTH": "Other", "LEN": "Length", "GRM": "Grammar", "ADN": "Addition", "OMS": "Omission",
           "SPL": "Spelling", "TBL": "TermBase", "GMS": "GameStyle", "PLC": "Placeholder",
           "PNC": "Punctuation", "UID": "Unidiomatic", "UNT": "Untranslated",
           "INC": "Inconsistency", "SOC": "SocialCulture", "MTR": "Mistranslation",
           "REL": "ReligiousTaboo", "LAW": "LawAndRegulation", "LOC": "LocaleConvention",
           "POL": "PoliticalSensitivity", "CSR": "CultureSpecificReference", "TONE": "Tone/Address"}

QA_ZH = {
    "SpellCheck": "拼写检查（外来词/专名常见误报）",
    "UnmodifiedFuzzyTranslationTM": "模糊记忆匹配未改动",
    "UnmodifiedFuzzyTranslationMTNT": "机器/非译匹配未改动",
    "UnmodifiedFuzzyTranslation": "模糊匹配未改动",
    "NonConformingTerm": "术语偏离",
    "ForbiddenTerm": "禁用词",
    "Terminology": "术语检查",
    "SourceOrTargetRegexp": "正则规则命中（请核对格式约定）",
    "NotConfirmed": "译文尚未确认（供参考）",
    "UnresolvedConversation": "存在未解决的评论对话（供参考）",
    "ExtraNumbersV3": "多余数字",
    "MissingNumbersV3": "数字缺失",
    "MultipleSpacesV3": "连续空格",
    "LeadingAndTrailingSpaces": "首尾空格",
    "TrailingPunctuation": "句末标点检查",
    "RepeatedWord": "重复词",
    "RepeatedWords": "重复词",
    "EmptyTranslation": "空译文",
    "TargetSourceIdentical": "译文与原文相同",
    "InconsistentTranslationTargetSource": "同一译文对应不同原文",
    "InconsistentTranslationSourceTarget": "同一原文对应不同译文",
    "FuzzyInconsistency": "模糊匹配不一致",
    "TranslationLength": "译文长度检查",
    "RelativeTranslationLength": "相对长度检查",
    "AbsoluteTranslationLength": "长度检查",
    "CustomQA": "自定义 QA",
}


def _lang_of(cfg, meta):
    rl = (cfg.get("report_lang") or "").strip().lower()
    if rl in ("en", "zh"):
        return rl
    src = (meta.get("src_lang") or cfg.get("src_lang") or "").strip().lower()
    return "en" if src.startswith("en") else "zh"


def fill(c):
    return PatternFill("solid", fgColor=c)


def cell(ws, r, c, v="", *, bold=False, size=10, color=C_INK, bg=None, align="left",
         wrap=False, border=True, fmt=None, italic=False, formula=False):
    x = ws.cell(row=r, column=c)
    if isinstance(v, (list, tuple, set)):
        v = " / ".join("" if it is None else str(it) for it in v)
    elif isinstance(v, dict):
        v = (json.dumps(v, ensure_ascii=False) if v else "")
    try:
        x.value = v
        if isinstance(v, str) and not formula and x.data_type in ("f", "e"):
            x.data_type = "s"
    except AttributeError:
        pass
    x.font = Font(bold=bold, size=size, color=color, italic=italic)
    if bg:
        x.fill = fill(bg)
    x.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
    if border:
        x.border = BORDER
    if fmt:
        x.number_format = fmt
    return x


def _fmt_tm_date(s):
    s = (s or "").strip()
    if len(s) == 14 and s.isdigit():
        return "%s-%s-%s %s:%s" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12])
    return s


def _fmt_dt(s):
    if s is None or s == "":
        return ""
    try:
        if isinstance(s, (int, float)) or (isinstance(s, str) and s.strip().isdigit()):
            v = float(s)
            if v > 1e11:
                v = v / 1000.0
            d = datetime.datetime.fromtimestamp(v, tz=datetime.timezone.utc)
            return d.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""
    s = str(s).strip()
    try:
        d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is not None:
            d = d.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
        return d.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return s[:16].replace("T", " ")


def _merge_qa(cands):
    """同类型 QA（按 qa_type）合并为一行 + 计数（同类型常成百命中，避免刷屏）。"""
    out = []
    groups = {}
    order = []
    for c in cands:
        if (c.get("type") or "").upper() == "QA":
            k = c.get("qa_type") or ""
            if k not in groups:
                groups[k] = {"row": dict(c), "ids": []}
                order.append(k)
            groups[k]["ids"].append(c.get("id") or "")
        else:
            out.append(c)
    for k in order:
        g = groups[k]
        r = g["row"]
        if len(g["ids"]) > 1:
            r["_merged_n"] = len(g["ids"])
            r["_merged_ids"] = [x for x in g["ids"] if x][:5]
        out.append(r)
    return out


def _ev(c, lang):
    t_ = c.get("type", "")
    if t_ == "TB":
        src = c.get("tb_src_display") or c.get("tb_src", "")
        if lang == "en":
            return "Term “%s” → “%s” (not used in target)" % (src, c.get("tb_tgt", ""))
        return "术语「%s → %s」（译文未使用）" % (src, c.get("tb_tgt", ""))
    if t_ == "TM":
        d = _fmt_tm_date(c.get("tm_date", ""))
        if lang == "en":
            return "TM suggestion: “%s” (%s)" % (c.get("tm_target", ""), d)
        return "记忆库建议：「%s」（%s）" % (c.get("tm_target", ""), d)
    if t_ == "CONS_SRC":
        vs = " / ".join(c.get("variants", [])[:4])
        if lang == "en":
            return "Multiple translations for the same source: %s" % vs
        return "同一原文存在多种译法：%s" % vs
    if t_ == "CONS_TGT":
        ss = " / ".join(c.get("sources", [])[:4])
        if lang == "en":
            return "Same translation used for different sources: %s" % ss
        return "同一译文对应多个不同原文：%s" % ss
    if t_ == "QA":
        qa = c.get("qa_type", "")
        bits = []
        if c.get("term"):
            bits.append(("term “%s”" % c["term"]) if lang == "en" else ("术语「%s」" % c["term"]))
        if c.get("suggested"):
            bits.append(("suggested “%s”" % "、".join(c["suggested"][:2])) if lang == "en"
                        else ("建议「%s」" % "、".join(c["suggested"][:2])))
        if c.get("number"):
            bits.append(("number “%s”" % c["number"]) if lang == "en" else ("数字「%s」" % c["number"]))
        if c.get("repeated"):
            bits.append(("repeated “%s”" % c["repeated"]) if lang == "en" else ("重复「%s」" % c["repeated"]))
        if lang == "en":
            s2 = "QA · %s" % qa
            if bits:
                s2 += ": " + ", ".join(bits)
        else:
            s2 = "QA・%s" % QA_ZH.get(qa, qa)
            if bits:
                s2 += "：" + "，".join(bits)
        if c.get("ignored"):
            s2 += (" (ignored by translator)" if lang == "en" else "（译员已忽略）")
        return s2
    if t_ == "STYLE":
        k = c.get("kind", "")
        if k == "register_consistency":
            if lang == "en":
                return "Register inconsistency within same key type (please confirm uniformity)"
            return c.get("note", "") or "文体不统一"
        if k == "register":
            if lang == "en":
                return "Register mismatch (expected plain style) — key type %s" % c.get("key_type", "")
            return "文体错位：应为「%s」（key_type：%s）" % (c.get("expect") or "?", c.get("key_type", ""))
        if lang == "en":
            return "Style guide: use “%s”, avoid “%s”" % (c.get("use", ""), c.get("avoid", ""))
        return "应「%s」，避免「%s」" % (c.get("use", ""), c.get("avoid", ""))
    if t_ == "TONE":
        e = c.get("expected", {})
        n = c.get("n") or len(c.get("ids", []))
        if c.get("note"):
            return c["note"]
        if lang == "en":
            if e:
                return "Tone: %s ｜ first/second person: %s/%s" % ((e.get("tone", "") or "")[:40],
                                                                   e.get("first_person", ""), e.get("second_person", ""))
            return "Same-speaker consistency check (%d segments)" % n
        if e:
            return "语气: %s ｜ 一/二人称: %s/%s" % ((e.get("tone", "") or "")[:40],
                                                    e.get("first_person", ""), e.get("second_person", ""))
        return "组内一致性核查（%d 段）" % n
    if t_ == "COMMENT":
        cm = (c.get("comment") or "").strip()
        au = (c.get("author") or "").strip()
        dt = (c.get("date") or "").strip()
        head = "Comment" if lang == "en" else "评论"
        if au or dt:
            head += " (%s%s)" % (au, (", " + dt) if (dt and lang == "en") else (("，" + dt) if dt else ""))
        return (head + ": " + cm)[:240] if cm else head
    if t_ == "PLC":
        ev = c.get("evidence") or {}
        sp = ev.get("src_ph") or []; tp = ev.get("tgt_ph") or []
        if lang == "en":
            return "Placeholder/tag mismatch (source: %s / target: %s)" % (",".join(sp) or "none", ",".join(tp) or "none")
        return "占位符/标签不一致（原文：%s / 译文：%s）" % (",".join(sp) or "无", ",".join(tp) or "无")
    if t_ == "NUM":
        ev = c.get("evidence") or {}
        miss = ev.get("missing") or []
        return ("Number missing in target: %s" % ",".join(miss) if lang == "en"
                else "数字未在译文中出现：%s" % ",".join(miss))
    if t_ == "UNT":
        return "Empty translation" if lang == "en" else "译文为空（未翻译）"
    if t_ == "LEN":
        ev = c.get("evidence") or {}
        return ("Target too long (limit %s, actual %s)" % (ev.get("max_len", "?"), ev.get("len", "?")) if lang == "en"
                else "译文超长（上限 %s，当前 %s）" % (ev.get("max_len", "?"), ev.get("len", "?")))
    if t_ == "QA_STATUS":
        return (("Phrase QA not executed: %s" % c.get("error", "")) if lang == "en"
                else "Phrase QA 未执行：%s" % c.get("error", ""))
    ev = c.get("evidence", {})
    if isinstance(ev, dict):
        return json.dumps(ev, ensure_ascii=False)[:120] if ev else ""
    return str(ev)[:120]


def _method(c, lang):
    en = (lang == "en")
    if c.get("escalated"):
        return "Deep review" if en else "深度复审"
    if c.get("type") in ("PLC", "NUM", "UNT", "LEN"):
        return "Mechanical check" if en else "机械校验"
    return "Semantic review" if en else "语义判定"


def main():
    ap = argparse.ArgumentParser(description="LQE 智能体 · 记分卡渲染")
    ap.add_argument("--scored", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--candidates", default=None, help="可选的 candidates.json（生成候选核对页）")
    ap.add_argument("--segmeta", default=None, help="可选的 segment_meta.json（每段翻译/审校时间）")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8-sig") as f:
        cfg = json.load(f)
    with open(args.scored, encoding="utf-8-sig") as f:
        data = json.load(f)
    meta = data.get("meta", {}); st = data.get("stats", {}); sm = data["summary"]
    rows = sm["rows"]; findings = data.get("findings", [])
    segmeta = {}
    _sp = getattr(args, "segmeta", None)
    if _sp and os.path.exists(_sp):
        try:
            segmeta = json.load(open(_sp, encoding="utf-8-sig"))
        except Exception:
            segmeta = {}
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    lang = _lang_of(cfg, meta)
    zh = (lang == "zh")

    def T(a, b):
        return a if zh else b

    wb = Workbook()
    wb.calculation.fullCalcOnLoad = True

    ws = wb.active
    ws.title = T("结果总览", "Summary")
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 24
    for col, w in zip("BCDEFGHI", [8, 11, 8, 8, 8, 11, 11, 3]):
        ws.column_dimensions[col].width = w
    ws.column_dimensions["J"].width = 14; ws.column_dimensions["K"].width = 10

    ws.merge_cells("A1:I1")
    cell(ws, 1, 1, T("AI LQE 记分卡 · 译文质量检查报告", "AI LQE Scorecard · Translation Quality Report"),
         bold=True, size=16, color=C_CREAM, bg=C_INK, align="center")
    ws.row_dimensions[1].height = 34

    proj = meta.get("project", "") or T("未命名项目", "Untitled")
    langs = "%s → %s" % (meta.get("src_lang", ""), meta.get("tgt_lang", ""))
    _rev = data.get("review")
    if isinstance(_rev, dict):
        _seg = _rev.get("segments") or st.get("unique_items", st.get("records", ""))
        _tot = _rev.get("total") or st.get("unique_items", st.get("records", ""))
        _chk = "、".join(_rev.get("checked") or [])
        review_txt = T("LLM 全量语义审校（%s/%s 段；检查项 %s）" % (_seg, _tot, _chk),
                       "LLM full semantic review (%s/%s segs; %s)" % (_seg, _tot, _chk))
    else:
        review_txt = T("未声明（仅机械候选）——请确认已做 LLM 逐段审校",
                       "Not declared (mechanical only) — confirm LLM review")
    pairs = [(T("项目", "Project"), proj), (T("语言对", "Language pair"), langs),
             (T("原文字数", "Source length"), st.get("total_src_len", sm["src_len"])),
             (T("译文条数", "Segments"), st.get("records", "")),
             (T("通过阈值", "Pass threshold"), sm["threshold"]),
             (T("问题条数", "Issues"), sm["total_findings"]),
             (T("审校层", "Review layer"), review_txt),
             (T("生成时间", "Generated"), now)]
    r = 3
    for i in range(0, len(pairs), 2):
        cell(ws, r, 1, pairs[i][0], bold=True, bg=C_CREAM, align="center")
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
        cell(ws, r, 2, pairs[i][1])
        for c in (3, 4):
            cell(ws, r, c, "")
        if i + 1 < len(pairs):
            cell(ws, r, 5, pairs[i + 1][0], bold=True, bg=C_CREAM, align="center")
            ws.merge_cells(start_row=r, start_column=6, end_row=r, end_column=9)
            cell(ws, r, 6, pairs[i + 1][1])
            for c in range(7, 10):
                cell(ws, r, c, "")
        r += 1

    r += 1
    status_raw = sm["status"]
    status_disp = status_raw if zh else {"通过": "Passed", "未通过": "Failed"}.get(status_raw, status_raw)
    pass_ = status_raw == "通过"
    status_bg = C_INK if pass_ else C_ACCENT
    cell(ws, r, 1, T("最终得分", "Final score"), bold=True, size=12, bg=C_INK, color=C_CREAM, align="center")
    ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
    cell(ws, r, 2, sm["score"], bold=True, size=22, color=C_WHITE, bg=status_bg, align="center", fmt="0.00")
    cell(ws, r, 3, "", bg=status_bg)
    cell(ws, r, 4, T("状态", "Status"), bold=True, size=12, bg=C_INK, color=C_CREAM, align="center")
    ws.merge_cells(start_row=r, start_column=5, end_row=r, end_column=9)
    cell(ws, r, 5, status_disp, bold=True, size=16, color=C_WHITE, bg=status_bg, align="center")
    for c in range(6, 10):
        cell(ws, r, c, "", bg=status_bg)
    ws.row_dimensions[r].height = 36
    r += 2

    cell(ws, 1, 10, T("严重度罚分", "Severity penalty"), bold=True, color=C_CREAM, bg=C_INK, align="center")
    cell(ws, 1, 11, T("罚分", "Penalty"), bold=True, color=C_CREAM, bg=C_INK, align="center")
    for i, code in enumerate(SEV_ORDER, 2):
        cell(ws, i, 10, SEV_ZH[code] if zh else SEV_EN[code], bg=C_CREAM)
        cell(ws, i, 11, cfg.get("severity_penalties", {}).get(code, SEV_WEIGHT[code]), bg=C_CREAM, align="center")

    cell(ws, r, 1, T("错误汇总", "Error summary"), bold=True, size=12, color=C_INK)
    r += 1
    heads = ([T("错误类型", "Error type"), T("权重", "Weight"), "SUG", "MIN", "MAJ", "CRT",
              T("原始罚分", "Raw penalty"), T("权重罚分", "Weighted penalty")]
             if not zh else
             ["错误类型", "权重", "建议性改进", "轻微", "重大", "严重", "原始罚分", "权重罚分"])
    for i, h in enumerate(heads, 1):
        cell(ws, r, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center", wrap=True)
    ws.row_dimensions[r].height = 30
    r += 1
    first = r
    for row in rows:
        c = row["counts"]
        nm = ("%s %s" % (row["cn"], row["name"])) if zh else row["name"]
        cell(ws, r, 1, nm, align="left")
        cell(ws, r, 2, row["weight"], align="center", fmt="0.0")
        for j, s in enumerate(("SUG", "MIN", "MAJ", "CRT")):
            cell(ws, r, 3 + j, c[s], align="center")
        cell(ws, r, 7, "=C{0}*$K$2+D{0}*$K$3+E{0}*$K$4+F{0}*$K$5".format(r), align="center", formula=True, fmt="0.0")
        cell(ws, r, 8, "=G%d*B%d" % (r, r), align="center", formula=True, fmt="0.0")
        r += 1
    last = r - 1
    cell(ws, r, 1, T("汇总", "Total"), bold=True, bg=C_CREAM, align="center"); cell(ws, r, 2, "", bg=C_CREAM)
    for col in "CDEF":
        cell(ws, r, ord(col) - 64, "=SUM({0}{1}:{0}{2})".format(col, first, last), bold=True, bg=C_CREAM, align="center", formula=True, fmt="0")
    cell(ws, r, 7, "=SUM(G%d:G%d)" % (first, last), bold=True, bg=C_CREAM, align="center", formula=True, fmt="0.0")
    cell(ws, r, 8, "=SUM(H%d:H%d)" % (first, last), bold=True, bg=C_CREAM, align="center", formula=True, fmt="0.0")
    ws.conditional_formatting.add("A%d:H%d" % (first, last),
        FormulaRule(formula=["$H%d>0" % first], fill=fill(C_CREAM), font=Font(color=C_ACCENT, bold=True)))
    r += 2
    cell(ws, r, 1, T("计分：得分 = MAX((1 - 权重罚分 / 原文字数) × 100, 0)；阈值 %s。" % sm["threshold"],
                     "Scoring: score = MAX((1 - weighted penalty / source length) × 100, 0); threshold %s." % sm["threshold"]),
         italic=True, size=9, color=C_MUTED, border=False)
    r += 1
    n_noissue = st.get("unique_items", 0) - sm.get("unique_items_with_findings", len({f["id"] for f in findings}))
    cell(ws, r, 1, T("未发现问题条数：%d / %d（明细仅列存在问题的条目）；人工复核请填【问题明细】右侧列。" % (n_noissue, st.get("unique_items", 0)),
                     "Segments without issues: %d / %d (the Issues sheet lists only items with findings); reviewers use the right-hand columns of the Issues sheet." % (n_noissue, st.get("unique_items", 0))),
         italic=True, size=9, color=C_MUTED, border=False)
    r += 1
    cell(ws, r, 1, T("计分说明：新增检查（术语/记忆库/一致性/语气呼称/机械项）默认「建议性改进（0 罚分）」，不计入得分，仅列示供人工判准。",
                     "Scoring note: new checks (terminology / TM consistency / consistency / tone / mechanical) default to “Suggestion” (0 penalty) and are listed for human confirmation only."),
         italic=True, size=9, color=C_MUTED, border=False)
    if "maxlen_rows" in st and not st.get("maxlen_rows"):
        r += 1
        cell(ws, r, 1, T("长度检查（LEN）：未启用——源文件无「MaxLen」列或全为空。",
                         "Length check (LEN): disabled — no non-empty “MaxLen” column in the source file."),
             italic=True, size=9, color=C_MUTED, border=False)

    ws2 = wb.create_sheet(T("问题明细", "Issues"))
    ws2.sheet_view.showGridLines = False
    headers = ([ "#", "Workflow ID", "Source", "Target", "Error Type", "Severity", "Description",
                 "Suggestion", "TB Hits", "TM Reference", "Key", "Key Type", "Speaker", "Context Note",
                 "Decision", "Corrected Type", "Corrected Severity", "Review Note", "Reviewer", "Review Time"]
               if not zh else
               ["#", "Workflow ID", "原文", "原始译文", "错误类型", "严重度", "问题说明", "建议改译",
                "术语库(TB)命中", "记忆库(TM)参考", "Key", "键类型", "说话人", "语境备注",
                "人工决策", "修正错误类型", "修正严重度", "复核意见", "复核人", "复核时间"])
    widths = [4, 16, 34, 34, 14, 9, 42, 30, 22, 22, 20, 18, 10, 30, 10, 14, 10, 24, 9, 16]
    if segmeta:
        headers = headers + [T("翻译时间", "Translated"), T("审校时间", "Reviewed")]
        widths = widths + [16, 16]
    for i, (h, w) in enumerate(zip(headers, widths), 1):
        cell(ws2, 1, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center", wrap=True)
        ws2.column_dimensions[get_column_letter(i)].width = w
    for i in range(15, 21):
        ws2.cell(row=1, column=i).fill = fill(C_ACCENT)
    ws2.row_dimensions[1].height = 30
    ws2.freeze_panes = "C2"
    if segmeta:
        ws2.column_dimensions[get_column_letter(21)].width = 16
        ws2.column_dimensions[get_column_letter(22)].width = 16

    rr = 2
    for idx, f in enumerate(findings, 1):
        svc = (f.get("severity") or "").strip().upper()
        if svc not in SEV_ZH:
            rev = {v: k for k, v in SEV_ZH.items()}
            svc = rev.get(f.get("severity_cn", ""), "SUG")
        sv_disp = SEV_ZH[svc] if zh else SEV_EN[svc]
        bg = C_ROW if idx % 2 == 0 else C_WHITE
        if svc == "CRT":
            bg = C_REDBG
        code = (f.get("type") or "").strip().upper()
        tn = (TYPE_CN.get(code) if zh else None) or (f.get("type_name") or TYPE_EN.get(code, code))
        cell(ws2, rr, 1, idx, align="center", bg=bg)
        cell(ws2, rr, 2, f.get("id", ""), align="center", bg=bg)
        cell(ws2, rr, 3, f.get("src", ""), wrap=True, bg=bg)
        cell(ws2, rr, 4, f.get("tgt", ""), wrap=True, bg=bg)
        cell(ws2, rr, 5, tn, align="center", bg=bg)
        cell(ws2, rr, 6, sv_disp, align="center", bold=(svc in ("MAJ", "CRT")),
             color=(C_MUTED if svc == "SUG" else (C_INK if svc == "MIN" else C_ACCENT)), bg=bg)
        cell(ws2, rr, 7, f.get("note", ""), wrap=True, bg=bg)
        cell(ws2, rr, 8, f.get("suggestion", ""), wrap=True, bg=bg)
        _sep = "；" if zh else "; "
        cell(ws2, rr, 9, _sep.join("%s → %s" % (x.get("s", ""), x.get("t", "")) for x in (f.get("tb") or [])), wrap=True, bg=bg)
        cell(ws2, rr, 10, f.get("tm", ""), wrap=True, bg=bg)
        cell(ws2, rr, 11, f.get("key", ""), wrap=True, bg=bg)
        cell(ws2, rr, 12, f.get("key_type", ""), wrap=True, bg=bg)
        cell(ws2, rr, 13, f.get("speaker") or f.get("speaker_group", ""), wrap=True, bg=bg)
        cell(ws2, rr, 14, f.get("ctx_note", ""), wrap=True, bg=bg)
        for i in range(15, 21):
            cell(ws2, rr, i, "", bg=C_REVIEW)
        if segmeta:
            _sm = segmeta.get(f.get("id")) or {}
            cell(ws2, rr, 21, _fmt_dt(_sm.get("at")), align="center", bg=bg)
            cell(ws2, rr, 22, _fmt_dt(_sm.get("mod_at")), align="center", bg=bg)
        rr += 1
    last2 = rr - 1
    if last2 >= 2:
        ws2.conditional_formatting.add("A2:V%d" % last2,
            FormulaRule(formula=['$F2="%s"' % (SEV_ZH["CRT"] if zh else SEV_EN["CRT"])], fill=fill(C_REDBG)))
        dv = DataValidation(type="list",
                            formula1=('"待定,接受,拒绝"' if zh else '"Pending,Accept,Reject"'),
                            allow_blank=True, showDropDown=False,
                            promptTitle=T("人工决策", "Decision"),
                            prompt=T("接受=判定正确；拒绝=误报", "Accept = confirmed; Reject = false positive"))
        ws2.add_data_validation(dv); dv.add("O2:O%d" % last2)
        dv2 = DataValidation(type="list", formula1="=%s!$A$%d:$A$%d" % (ws.title, first, last), allow_blank=True)
        ws2.add_data_validation(dv2); dv2.add("P2:P%d" % last2)
        dv3 = DataValidation(type="list",
                             formula1=('"建议性改进,轻微,重大,严重"' if zh else '"Suggestion,Minor,Major,Critical"'),
                             allow_blank=True)
        ws2.add_data_validation(dv3); dv3.add("Q2:Q%d" % last2)
        ws2.auto_filter.ref = "A1:V%d" % last2
        cell(ws2, last2 + 2, 1, T("提示：右侧列为人工复核填写区（「人工决策」支持下拉选择）。",
                                  "Note: the right-hand columns are for human review (Decision is a drop-down)."),
             italic=True, size=9, color=C_MUTED, border=False)

    if getattr(args, "candidates", None) and os.path.exists(args.candidates):
        with open(args.candidates, encoding="utf-8-sig") as f:
            cands = json.load(f)
        if isinstance(cands, dict):
            cands = cands["candidates"]
        cands = _merge_qa([c for c in cands if not c.get("ignored")])
        ws3 = wb.create_sheet(T("候选核对", "Candidates"))
        ws3.sheet_view.showGridLines = False
        h3 = (["Type", "ID", "Source", "Target", "Evidence / Reference", "Key Type", "Speaker",
               "Context Note", "Prev", "Next", "Handling"] if not zh else
              ["类型", "ID", "原文", "译文", "证据/参考", "Key类型", "说话人", "语境备注", "前句", "后句", "处理方式"])
        w3 = [10, 16, 34, 34, 40, 18, 12, 30, 30, 30, 12]
        for i, (h, w) in enumerate(zip(h3, w3), 1):
            cell(ws3, 1, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center", wrap=True)
            ws3.column_dimensions[get_column_letter(i)].width = w
        ws3.freeze_panes = "C2"

        rr3 = 2
        for c in cands:
            bg = C_ROW if rr3 % 2 == 0 else C_WHITE
            cell(ws3, rr3, 1, c.get("type", ""), align="center", bold=bool(c.get("_merged_n")), bg=bg)
            _cid = c.get("id") or (", ".join(c.get("ids", [])[:1]))
            _src = c.get("src", c.get("source", "")) or " ↵ ".join((c.get("samples") or [])[:2])
            cell(ws3, rr3, 2, _cid, align="center", bg=bg)
            cell(ws3, rr3, 3, _src, wrap=True, bg=bg)
            cell(ws3, rr3, 4, c.get("tgt", c.get("target", "")), wrap=True, bg=bg)
            _evtxt = _ev(c, lang)
            if c.get("_merged_n"):
                _evtxt += T("（同类共 %d 条，示例：%s）" % (c["_merged_n"], "、".join(c.get("_merged_ids") or [])),
                            " (%d items of this type; e.g. %s)" % (c["_merged_n"], ", ".join(c.get("_merged_ids") or [])))
            cell(ws3, rr3, 5, _evtxt, wrap=True, bg=bg)
            cell(ws3, rr3, 6, c.get("key_type", ""), wrap=True, bg=bg)
            cell(ws3, rr3, 7, c.get("speaker", ""), wrap=True, bg=bg)
            cell(ws3, rr3, 8, c.get("ctx_note", ""), wrap=True, bg=bg)
            cell(ws3, rr3, 9, " ↵ ".join(c.get("window_before", []) or []), wrap=True, bg=bg)
            cell(ws3, rr3, 10, " ↵ ".join(c.get("window_after", []) or []), wrap=True, bg=bg)
            cell(ws3, rr3, 11, _method(c, lang), align="center", bg=bg)
            rr3 += 1
        if rr3 > 2:
            ws3.auto_filter.ref = "A1:K%d" % (rr3 - 1)
        lr = rr3 + 1
        legend = T(
            "说明：本页为机器召回候选（供人工核对）。TB=术语库未使用；TM=记忆库译法差异；CONS_SRC=同一原文多种译法；"
            "CONS_TGT=同一译文对应不同原文；QA=Phrase 自带检查（常为误报）。「处理方式」为建议核对方式；已裁定的条目见「问题明细」。",
            "Notes: machine-recall candidates for human review. TB=term base miss; TM=translation-memory difference; "
            "CONS_SRC=multiple translations for the same source; CONS_TGT=same translation for different sources; "
            "QA=Phrase built-in checks (frequent false positives). “Handling” = suggested review method; "
            "adjudicated items are listed in the Issues sheet.")
        ws3.merge_cells(start_row=lr, start_column=1, end_row=lr, end_column=11)
        cell(ws3, lr, 1, legend, italic=True, size=9, color=C_MUTED, border=False, wrap=True)
        ws3.row_dimensions[lr].height = 42

    wb.save(args.out)
    print("report -> %s (lang=%s, score=%.2f, status=%s, findings=%d, sheets=%s)"
          % (args.out, lang, sm["score"], sm["status"], len(findings), wb.sheetnames))


if __name__ == "__main__":
    main()
