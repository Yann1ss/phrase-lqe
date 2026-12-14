#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_scorecard_template.py — 生成空白的「LQE 记分板模板」xlsx（可直接发给人用）。
含 3 张表：结果总览 / 问题明细 / 统计看板（历史汇总，带公式）。
配色与 lqe-agent 报告一致（5 主色以内）。

用法：python make_scorecard_template.py [输出路径，默认 ./scorecard_template.xlsx]
"""
import sys
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.formatting.rule import FormulaRule
from openpyxl.utils import get_column_letter

C_INK, C_ACCENT, C_CREAM, C_WHITE, C_MUTED = "28314E", "AA2B3A", "F1E6D8", "FFFFFF", "8A8F9C"
C_ROW, C_REVIEW, C_REDBG, C_BORDER = "FBF7F0", "FDF7F0", "F6E3E6", "DCD3C4"
thin = Side(style="thin", color=C_BORDER)
BD = Border(left=thin, right=thin, top=thin, bottom=thin)
TYPES = ["其他 Other", "长度 Length", "语法 Grammar", "增译 Addition", "漏译 Omission", "拼写 Spelling",
         "术语库 TermBase", "游戏风格 GameStyle", "占位符 Placeholder", "标点 Punctuation", "不地道 Unidiomatic",
         "未翻译 Untranslated", "不一致 Inconsistency", "社会文化 SocialCulture", "误译 Mistranslation",
         "宗教禁忌 ReligiousTaboo", "法律法规 LawAndRegulation", "地区习惯 LocaleConvention",
         "政治敏感 PoliticalSensitivity", "文化专有项 CultureSpecificReference"]
WEIGHTS = [1.0, 1.0, 1.5, 1.5, 1.5, 1.5, 1.5, 1.5, 1.0, 1.5, 1.5, 1.5, 1.5, 1.5, 1.5, 1.5, 1.5, 1.0, 1.5, 1.0]
OUT = sys.argv[1] if len(sys.argv) > 1 else "scorecard_template.xlsx"


def fill(c):
    return PatternFill("solid", fgColor=c)


def cell(ws, r, c, v="", *, bold=False, size=10, color=C_INK, bg=None, align="left",
         wrap=False, border=True, fmt=None, italic=False):
    x = ws.cell(row=r, column=c)
    try:
        x.value = v
    except AttributeError:
        pass
    x.font = Font(bold=bold, size=size, color=color, italic=italic)
    if bg:
        x.fill = fill(bg)
    x.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
    if border:
        x.border = BD
    if fmt:
        x.number_format = fmt
    return x


wb = Workbook()

# ---------- 结果总览 ----------
ws = wb.active; ws.title = "结果总览"; ws.sheet_view.showGridLines = False
ws.column_dimensions["A"].width = 24
for col, w in zip("BCDEFGH", [8, 11, 8, 8, 8, 11, 11]):
    ws.column_dimensions[col].width = w
ws.column_dimensions["J"].width = 12; ws.column_dimensions["K"].width = 8
ws.merge_cells("A1:H1")
cell(ws, 1, 1, "LQE 记分板 · 译文质量检查报告（模板）", bold=True, size=16, color=C_CREAM, bg=C_INK, align="center")
ws.row_dimensions[1].height = 32
meta = [("项目", ""), ("语言对", ""), ("原文字数", ""), ("译文条数", ""), ("通过阈值", 98), ("问题条数", "")]
r = 3
for i in range(0, len(meta), 2):
    cell(ws, r, 1, meta[i][0], bold=True, bg=C_CREAM, align="center")
    ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4); cell(ws, r, 2, meta[i][1])
    for c in (3, 4):
        cell(ws, r, c, "")
    if i + 1 < len(meta):
        cell(ws, r, 5, meta[i + 1][0], bold=True, bg=C_CREAM, align="center")
        ws.merge_cells(start_row=r, start_column=6, end_row=r, end_column=8); cell(ws, r, 6, meta[i + 1][1])
        for c in (7, 8):
            cell(ws, r, c, "")
    r += 1
r += 1
cell(ws, r, 1, "最终得分", bold=True, bg=C_INK, color=C_CREAM, align="center")
ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
cell(ws, r, 2, "=IF($B$5>0,MAX((1-H17/$B$5)*100,0),100)", bold=True, size=20, bg=C_ACCENT,
     color=C_WHITE, align="center", fmt="0.00")
cell(ws, r, 3, "", bg=C_ACCENT)
cell(ws, r, 4, "状态", bold=True, bg=C_INK, color=C_CREAM, align="center")
ws.merge_cells(start_row=r, start_column=5, end_row=r, end_column=8)
cell(ws, r, 5, '=IF(B7>=B$5,"通过","未通过")', bold=True, size=14, bg=C_ACCENT, color=C_WHITE, align="center")
for c in range(6, 9):
    cell(ws, r, c, "", bg=C_ACCENT)
r += 2
cell(ws, 1, 10, "严重度罚分", bold=True, color=C_CREAM, bg=C_INK, align="center")
cell(ws, 1, 11, "罚分", bold=True, color=C_CREAM, bg=C_INK, align="center")
for i, (n, v) in enumerate([("建议性改进", 0), ("轻微", 1), ("重大", 5), ("严重", 10)], 2):
    cell(ws, i, 10, n, bg=C_CREAM); cell(ws, i, 11, v, bg=C_CREAM, align="center")
cell(ws, r, 1, "错误汇总（计数 × 权重 × 罚分）", bold=True, size=12)
r += 1
for i, h in enumerate(["错误类型", "权重", "建议性改进", "轻微", "重大", "严重", "原始罚分", "权重罚分"], 1):
    cell(ws, r, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center", wrap=True)
ws.row_dimensions[r].height = 28
r += 1
first = r
for t, w in zip(TYPES, WEIGHTS):
    cell(ws, r, 1, t, align="left"); cell(ws, r, 2, w, align="center", fmt="0.0")
    for c in (3, 4, 5, 6):
        cell(ws, r, c, 0, align="center")
    cell(ws, r, 7, "=C{0}*$K$2+D{0}*$K$3+E{0}*$K$4+F{0}*$K$5".format(r), align="center", fmt="0.0")
    cell(ws, r, 8, "=G%d*B%d" % (r, r), align="center", fmt="0.0")
    r += 1
last = r - 1
cell(ws, r, 1, "汇总", bold=True, bg=C_CREAM, align="center"); cell(ws, r, 2, "", bg=C_CREAM)
for col in "CDEF":
    cell(ws, r, ord(col) - 64, "=SUM({0}{1}:{0}{2})".format(col, first, last), bold=True, bg=C_CREAM, align="center", fmt="0")
cell(ws, r, 7, "=SUM(G%d:G%d)" % (first, last), bold=True, bg=C_CREAM, align="center", fmt="0.0")
cell(ws, r, 8, "=SUM(H%d:H%d)" % (first, last), bold=True, bg=C_CREAM, align="center", fmt="0.0")
ws.conditional_formatting.add("A%d:H%d" % (first, last),
    FormulaRule(formula=["$H%d>0" % first], fill=fill(C_CREAM), font=Font(color=C_ACCENT, bold=True)))
r += 2
cell(ws, r, 1, "计分：得分 = MAX((1 - 权重罚分 / 原文字数) × 100, 0)。示例数据可覆盖。", italic=True, size=9, color=C_MUTED, border=False)

# ---------- 问题明细 ----------
w2 = wb.create_sheet("问题明细"); w2.sheet_view.showGridLines = False
heads = ["#", "Workflow ID", "原文", "原始译文", "错误类型", "严重度", "问题说明", "建议改译",
         "TB命中", "TM参考", "人工决策", "修正错误类型", "修正严重度", "复核意见", "复核人", "复核时间"]
widths = [4, 16, 34, 34, 14, 9, 42, 30, 22, 22, 10, 14, 10, 24, 9, 16]
for i, (h, w) in enumerate(zip(heads, widths), 1):
    cell(w2, 1, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center", wrap=True)
    w2.column_dimensions[get_column_letter(i)].width = w
for i in range(11, 17):
    w2.cell(row=1, column=i).fill = fill(C_ACCENT)
w2.row_dimensions[1].height = 28
w2.freeze_panes = "C2"
for row in range(2, 7):
    for col in range(1, 17):
        cell(w2, row, col, "", bg=C_REVIEW if col >= 11 else (C_ROW if row % 2 == 0 else C_WHITE))
dv = DataValidation(type="list", formula1='"待定,接受,拒绝"', allow_blank=True, showDropDown=False)
w2.add_data_validation(dv); dv.add("K2:K200")
dv2 = DataValidation(type="list", formula1='"建议性改进,轻微,重大,严重"', allow_blank=True)
w2.add_data_validation(dv2); dv2.add("M2:M200")

# ---------- 统计看板 ----------
w3 = wb.create_sheet("统计看板"); w3.sheet_view.showGridLines = False
w3.merge_cells("A1:H1")
cell(w3, 1, 1, "LQE 历史统计看板（模板）", bold=True, size=14, color=C_CREAM, bg=C_INK, align="center")
w3.row_dimensions[1].height = 28
cols = ["报告文件", "项目", "语言对", "供应商", "报告期", "原文字数", "问题条数", "加权罚分", "得分", "状态"]
widths = [34, 18, 12, 14, 12, 11, 11, 11, 10, 10]
for i, (h, w) in enumerate(zip(cols, widths), 1):
    cell(w3, 3, i, h, bold=True, color=C_CREAM, bg=C_INK, align="center")
    w3.column_dimensions[get_column_letter(i)].width = w
w3.column_dimensions["J"].width = 20; w3.column_dimensions["K"].width = 20
# 示例汇总公式（覆盖到第 52 行）
summ = [("报告数", '=COUNTA($A$4:$A$53)'), ("通过数", '=COUNTIF($J$4:$J$53,"通过")'),
        ("通过率", '=IF($B$6=0,0,$B$7/$B$6)'), ("平均得分", '=IFERROR(AVERAGE($I$4:$I$53),0)'),
        ("平均得分率", '=IFERROR(AVERAGE($I$4:$I$53),0)/100')]
cell(w3, 5, 10, "历史汇总", bold=True, color=C_CREAM, bg=C_INK, align="center")
for i, (k, f) in enumerate(summ, 6):
    cell(w3, i, 10, k, bg=C_CREAM); cell(w3, i, 11, f, align="center",
         fmt="0.00%" if k in ("通过率", "平均得分率") else "0.00")
cell(w3, 12, 10, "错误类型分布", bold=True, color=C_CREAM, bg=C_INK, align="center")
cell(w3, 12, 11, "计数", bold=True, color=C_CREAM, bg=C_INK, align="center")
for i, t in enumerate(TYPES, 13):
    cell(w3, i, 10, t, bg=C_CREAM)
    cell(w3, i, 11, "=COUNTIF(问题明细!$E$2:$E$200,%s)" % ("$J%d" % i), align="center")
cell(w3, 5, 1, "示例行（请覆盖）：", italic=True, size=9, color=C_MUTED, border=False)
example = [("LQE_demo_zh_cn-th_2601011200.xlsx", "示例项目", "zh_cn-th", "Vendor-A", "2026-01", 1200, 5, 9.0, 99.25, "通过")]
r = 4
for row in example:
    for i, v in enumerate(row, 1):
        cell(w3, r, i, v, align="center" if i > 1 else "left")
    r += 1
wb.save(OUT)
print("template ->", OUT)
