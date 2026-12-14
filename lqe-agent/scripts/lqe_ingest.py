#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LQE Ingest —— 读取双语文件 + 本地术语表(TB) + 翻译记忆库(TM)，
生成“低 token、只留关键信息”的紧凑批次 JSON，供大模型审校使用。

用法:
  python lqe_ingest.py --config project.json --input bilingual.xlsx --out batch.json
"""
import argparse, csv, json, os, re, sys, unicodedata

WS_RE = re.compile(r"\s+")
# <sex=X@@Y> 性别变体标签：取第一个变体，避免剥离后留下"缺词"假象
SEX_RE = re.compile(r"<sex=([^@>]*)@@([^>]*)>", re.I)
TAG_RE = re.compile(r"<[^>]+>")

SRC_KEYS = ["source", "src", "原文", "源文", "源文本", "src_text", "source_text", "原语", "原文案"]
TGT_KEYS = ["target", "tgt", "dst", "译文", "原始译文", "译入", "target_text", "目标语", "译文案", "翻译"]
ID_KEYS  = ["workflow id", "workflowid", "id", "条目", "编号", "segment_id", "segment", "行号"]
CTX_KEYS = ["key", "键", "键值", "定位", "ctx", "context", "上下文", "备注", "comment", "说明", "正文", "情况"]
SPEAKER_KEYS = ["speaker", "说话人", "说话者", "角色", "人物"]
SPEAKERGROUP_KEYS = ["speakergroup", "speaker group", "角色码", "说话人组"]
CTXNOTE_KEYS = ["context", "context note", "场景", "语境", "上下文说明", "情境"]
SRCFILE_KEYS = ["sourcefile", "source file", "来源文件", "源文件", "来源"]
TAG_KEYS = ["tag", "标签", "标记"]
KEYTYPE_KEYS = ["keytype", "key type", "键类型", "类型"]
MAXLEN_KEYS = ["maxlen", "max len", "x-max-len", "字数上限", "长度上限"]
BY_KEYS = ["translatedby", "translated by", "译者", "翻译者"]
MODBY_KEYS = ["modifiedby", "modified by", "修改者"]
TB_SRC_KEYS = ["source", "src", "原文", "源文", "term", "词条", "source_term", "原词"]
TB_TGT_KEYS = ["target", "tgt", "译文", "译法", "translation", "target_term", "目标"]
TB_NOTE_KEYS = ["note", "备注", "说明", "comment", "注释", "定义", "definition"]


def _load_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def norm(s):
    if s is None:
        return ""
    s = unicodedata.normalize("NFC", str(s))
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    return WS_RE.sub(" ", s).strip()


def strip_rich(s):
    s = SEX_RE.sub(lambda m: m.group(1), s)
    return TAG_RE.sub("", s)


def key_of(s):
    return WS_RE.sub("", norm(s)).lower()


def smart_len(s):
    return len(s)


def _openpyxl():
    import openpyxl
    return openpyxl


def read_table(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xlsx", ".xlsm", ".xltx"):
        wb = _openpyxl().load_workbook(path, data_only=True, read_only=True)
        sheets = wb.sheetnames if hasattr(wb, "sheetnames") else []
        best = None
        for name in sheets:
            ws = wb[name]
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue
            headers = [norm(h) for h in rows[0]]
            body = [r for r in rows[1:] if not all(c is None or str(c).strip() == "" for c in r)]
            score = len(headers) * len(body)
            if best is None or score > best[0]:
                best = (score, headers, body)
        if best is None:
            return [], []
        _, headers, body = best
        out = []
        for r in body:
            row = {}
            for i, v in enumerate(r):
                h = headers[i] if i < len(headers) and headers[i] else "col%d" % i
                row[h] = v
            out.append(row)
        return headers, out
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with open(path, encoding="utf-8-sig", newline="") as f:
            rd = csv.DictReader(f, delimiter=delim)
            headers = [norm(h) for h in (rd.fieldnames or [])]
            rows = [{norm(k): norm(v) for k, v in row.items()} for row in rd]
        return headers, rows
    if ext == ".json":
        data = _load_json(path)
        if isinstance(data, dict):
            data = data.get("rows") or data.get("items") or data.get("data") or []
        if isinstance(data, list) and data and isinstance(data[0], dict):
            headers = list({k for d in data[:200] for k in d.keys()})
            return headers, data
        return [], []
    if ext == ".tmx":
        rows = read_tmx(path, None, None)
        return ["source", "target"], rows
    raise ValueError("不支持的输入格式: %s" % ext)


def read_tmx(path, src_lang, tgt_lang):
    import xml.etree.ElementTree as ET

    def lname(tag):
        return tag.split("}")[-1]

    root = ET.parse(path).getroot()
    out = []
    for tu in root.iter():
        if lname(tu.tag) != "tu":
            continue
        segs = {}
        order = []
        for tuv in tu:
            if lname(tuv.tag) != "tuv":
                continue
            lang = tuv.get("{http://www.w3.org/XML/1998/namespace}lang") or tuv.get("lang") or ""
            lang = lang.lower().replace("-", "_")
            seg = next((n for n in tuv if lname(n.tag) == "seg"), None)
            if seg is None:
                continue
            segs[lang] = norm("".join(seg.itertext()))
            order.append(lang)
        if len(order) >= 2:
            src = segs.get(src_lang.lower().replace("-", "_")) if src_lang else segs[order[0]]
            tgt = segs.get(tgt_lang.lower().replace("-", "_")) if tgt_lang else segs[order[1]]
            if src or tgt:
                out.append({"source": src or "", "target": tgt or ""})
    return out


def pick_col(headers, candidates):
    hl = {norm(h).lower(): h for h in headers}
    for c in candidates:
        if c.lower() in hl:
            return hl[c.lower()]
    for h in headers:
        n = norm(h).lower()
        for c in candidates:
            if c.lower() in n:
                return h
    return None


def load_tb(path, src_lang=None, tgt_lang=None):
    if not path or not os.path.exists(path):
        return []
    headers, rows = read_table(path)
    sc = pick_col(headers, TB_SRC_KEYS)
    tc = pick_col(headers, TB_TGT_KEYS)
    nc = pick_col(headers, TB_NOTE_KEYS)
    tb = []
    for r in rows:
        s = norm(r.get(sc, "")) if sc else ""
        t = norm(r.get(tc, "")) if tc else ""
        if not s and not t:
            continue
        tb.append({"s": s, "t": t, "n": norm(r.get(nc, "")) if nc else ""})
    return tb


def load_tm(path, src_lang=None, tgt_lang=None, fuzzy=0.85):
    if not path or not os.path.exists(path):
        return []
    if os.path.splitext(path)[1].lower() == ".tmx":
        rows = read_tmx(path, src_lang, tgt_lang)
        return [{"s": norm(r.get("source", "")), "t": norm(r.get("target", "")), "score": 1.0} for r in rows]
    headers, rows = read_table(path)
    sc = pick_col(headers, SRC_KEYS)
    tc = pick_col(headers, TGT_KEYS)
    tm = []
    for r in rows:
        s = norm(r.get(sc, "")) if sc else ""
        t = norm(r.get(tc, "")) if tc else ""
        if s:
            tm.append({"s": s, "t": t, "score": 1.0})
    return tm


def best_tm_match(src, tm_index, fuzzy=0.85):
    k = key_of(src)
    if k in tm_index:
        return tm_index[k]
    if fuzzy and fuzzy > 0:
        try:
            from difflib import SequenceMatcher
        except Exception:
            return None
        best, best_r = None, 0.0
        lk = len(k)
        for kk, v in tm_index.items():
            lkk = len(kk)
            if lkk and lk and max(lk, lkk) / max(1, min(lk, lkk)) > 1.35:
                continue
            matcher = SequenceMatcher(None, k, kk)
            if matcher.real_quick_ratio() < fuzzy or matcher.quick_ratio() < max(fuzzy, best_r):
                continue
            r = matcher.ratio()
            if r > best_r:
                best, best_r = v, r
        if best is not None and best_r >= fuzzy:
            return best
    return None


def main():
    ap = argparse.ArgumentParser(description="LQE 智能体 · 输入压缩与批次构建")
    ap.add_argument("--config", required=True)
    ap.add_argument("--input", required=True, nargs="+", help="双语文件（可多个）")
    ap.add_argument("--out", required=True, help="输出的紧凑批次 JSON")
    args = ap.parse_args()

    cfg = _load_json(args.config)
    src_lang = cfg.get("src_lang", "")
    tgt_lang = cfg.get("tgt_lang", "")
    brief = norm(cfg.get("brief", ""))
    fuzzy = float(cfg.get("tm_fuzzy_threshold", 0.85))

    records = []
    sources = []
    for file_no, p in enumerate(args.input, 1):
        headers, rows = read_table(p)
        sc = pick_col(headers, SRC_KEYS)
        tc = pick_col(headers, TGT_KEYS)
        ic = pick_col(headers, ID_KEYS)
        cc = pick_col(headers, CTX_KEYS)
        spk = pick_col(headers, SPEAKER_KEYS)
        sgk = pick_col(headers, SPEAKERGROUP_KEYS)
        cnk = pick_col(headers, CTXNOTE_KEYS)
        sfk = pick_col(headers, SRCFILE_KEYS)
        tgk = pick_col(headers, TAG_KEYS)
        ktk = pick_col(headers, KEYTYPE_KEYS)
        mlk = pick_col(headers, MAXLEN_KEYS)
        byk = pick_col(headers, BY_KEYS)
        mbk = pick_col(headers, MODBY_KEYS)
        explicit = cfg.get("columns", {})
        for role, col in explicit.items():
            if role in ("source", "target", "id", "context") and col not in headers:
                raise ValueError("Configured column %s is absent in %s" % (col, p))
        sc, tc = explicit.get("source", sc), explicit.get("target", tc)
        ic, cc = explicit.get("id", ic), explicit.get("context", cc)
        if sc is None or tc is None:
            print("[warn] 未识别到原文/译文列: %s (headers=%s)" % (p, headers), file=sys.stderr)
            raise ValueError("Missing source/target column in " + p)
        for i, r in enumerate(rows, 1):
            s = str(r[sc]) if r.get(sc) is not None else ""
            t = str(r[tc]) if r.get(tc) is not None else ""
            if not s.strip() and not t.strip():
                continue
            sources.append((file_no, os.path.basename(p), i))
            records.append({"id": norm(r.get(ic, "")) if ic else ("%d:%d" % (file_no, i) if len(args.input) > 1 else str(i)), "src": s, "tgt": t,
                            "ctx": norm(r.get(cc, "")) if cc else "",
                            "speaker": norm(r.get(spk, "")) if spk else "",
                            "speaker_group": norm(r.get(sgk, "")) if sgk else "",
                            "ctx_note": norm(r.get(cnk, "")) if cnk else "",
                            "source_file": norm(r.get(sfk, "")) if sfk else "",
                            "tag": norm(r.get(tgk, "")) if tgk else "",
                            "key_type": norm(r.get(ktk, "")) if ktk else "",
                            "max_len": norm(r.get(mlk, "")) if mlk else "",
                            "by": norm(r.get(byk, "")) if byk else "",
                            "mod_by": norm(r.get(mbk, "")) if mbk else ""})

    from collections import Counter
    from pathlib import Path
    from lqe_state import write
    id_counts = Counter(r["id"] for r in records)
    reserved = set(id_counts)
    mapping = []
    for row, (file_no, filename, row_no) in zip(records, sources):
        original = row["id"]
        if not original or id_counts[original] > 1:
            unique = "input%d:row%d:%s" % (file_no, row_no, original)
            while unique in reserved:
                unique += "#"
            reserved.add(unique)
            row["id"] = unique
            mapping.append({"id": unique, "input": file_no, "filename": filename,
                            "record_number": row_no, "original_id": original})
    write(Path(args.out).parent / "source-id-map.json", mapping)

    tb = load_tb(cfg.get("tb_path"), src_lang, tgt_lang)
    tm = load_tm(cfg.get("tm_path"), src_lang, tgt_lang, fuzzy)
    tm_index = {}
    for m in tm:
        tm_index.setdefault(key_of(m["s"]), m)
    tb_by_key = {}
    for e in tb:
        tb_by_key.setdefault(key_of(e["s"]), e)
    # 窗口索引：按长度分桶，避免每段与全库做子串扫描（大批次会退化为 O(n×m)）
    tb_key_index, tb_tgt_index = {}, {}
    for _i, e in enumerate(tb):
        e["_ord"] = _i
        _k = key_of(e["s"] or "")
        if _k:
            tb_key_index.setdefault(len(_k), {}).setdefault(_k, e)
        _kt = key_of(e["t"] or "")
        if _kt:
            tb_tgt_index.setdefault(len(_kt), {}).setdefault(_kt, e)

    dedup, order = {}, []
    for r in records:
        k = (r["src"], r["tgt"], r["speaker"], r["ctx"], r["ctx_note"], r["max_len"])
        _AGG = ("speaker", "speaker_group", "ctx_note", "source_file", "tag", "key_type", "max_len", "by", "mod_by", "ctx")
        if k in dedup:
            dedup[k]["ids"].append(r["id"])
            for f in _AGG:
                v = r.get(f) or ""
                if v and v not in dedup[k]["agg"][f]:
                    dedup[k]["agg"][f].append(v)
        else:
            dedup[k] = {"id": r["id"], "ids": [r["id"]], "src": r["src"], "tgt": r["tgt"],
                        "agg": {f: ([r[f]] if r.get(f) else []) for f in _AGG}}
            order.append(k)
    total_src_len = sum(smart_len(strip_rich(norm(r["src"]))) for r in records)

    items, tb_hits, tm_hits = [], 0, 0
    matches = {}
    for k in order:
        d = dedup[k]
        item = {"id": d["id"], "ids": d["ids"], "src": d["src"], "tgt": d["tgt"]}
        for f in ("speaker", "speaker_group", "ctx_note", "source_file", "tag", "key_type", "max_len", "by", "mod_by", "ctx"):
            vals = d["agg"][f]
            if vals:
                item[f] = vals[0] if len(vals) == 1 else list(dict.fromkeys(vals))
        hits = []
        _sn, _tn = key_of(strip_rich(d["src"])), key_of(strip_rich(d["tgt"]))
        _found = {}
        for _L, _bucket in tb_key_index.items():
            if _L > len(_sn):
                continue
            for _i in range(len(_sn) - _L + 1):
                _e = _bucket.get(_sn[_i:_i + _L])
                if _e is not None:
                    _found.setdefault(_e["_ord"], (_e, False))
        for _L, _bucket in tb_tgt_index.items():
            if _L > len(_tn):
                continue
            for _i in range(len(_tn) - _L + 1):
                _e = _bucket.get(_tn[_i:_i + _L])
                if _e is not None and _e["_ord"] not in _found:
                    _found[_e["_ord"]] = (_e, True)
        for _ord in sorted(_found)[:8]:
            _e, _rev = _found[_ord]
            h = {"s": _e["s"], "t": _e["t"]}
            if _rev:
                h["rev"] = True
            hits.append(h)
        if hits:
            item["tb"] = hits
            tb_hits += 1
        if d["src"] not in matches:
            matches[d["src"]] = best_tm_match(d["src"], tm_index, fuzzy)
        m = matches[d["src"]]
        if m and m["t"]:
            item["tm"] = m["t"]
            tm_hits += 1
        items.append(item)

    batch = {
        "meta": {"project": cfg.get("project", ""), "domain": cfg.get("domain", ""),
                 "src_lang": src_lang, "tgt_lang": tgt_lang,
                 "threshold": cfg.get("threshold", 99), "brief": brief,
                 "taxonomy_version": cfg.get("taxonomy_version", "v1"),
                 "max_note_chars": cfg.get("max_note_chars", 60)},
        "stats": {"records": len(records), "unique_items": len(items), "total_src_len": total_src_len,
                  "deduped": len(records) - len(items), "tb_hits": tb_hits, "tm_hits": tm_hits,
                  "tb_entries": len(tb), "tm_entries": len(tm),
                  "maxlen_rows": sum(1 for r in records if str(r.get("max_len") or "").strip())},
        "items": items,
    }
    from lqe_state import batch_index, write
    batch_index(batch)
    write(args.out, batch)
    print(json.dumps(batch["stats"], ensure_ascii=False))
    print("batch -> %s (%d items)" % (args.out, len(items)))


if __name__ == "__main__":
    main()
