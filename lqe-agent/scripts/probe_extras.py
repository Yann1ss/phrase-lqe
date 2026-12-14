#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
probe_extras.py — 探测 Phrase TMS 尚未使用的【只读】接口，评估能否作为 LQE 参考。
只读（含 QA run：按其定义仅计算并返回 warnings，不写数据）。经只读护栏校验。

用法: python probe_extras.py --job <jobUid|jobUrl> [--tb <termBaseUid> ...] [--secrets path]
"""
import argparse, json, os, re, sys, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phrase_client as pc


def base(ph, ver):
    return re.sub(r"/api2/v\d+$", "/api2/" + ver, ph.tms)


def req(ph, method, url, body=None):
    version, path = url.split("/api2/v", 1)[1].split("/", 1)
    return ph._req(method, "/" + path, body=body, version=int(version))


def show(label, v, n=400):
    print("  [%s] %s" % (label, json.dumps(v, ensure_ascii=False)[:n] if not isinstance(v, str) else v[:n]))


def main():
    ap = argparse.ArgumentParser(description="Phrase TMS 额外只读接口探测")
    ap.add_argument("--job", required=True)
    ap.add_argument("--tb", nargs="*", default=[])
    ap.add_argument("--secrets", default=None)
    ap.add_argument("--account", default=None)
    ap.add_argument("--qa-max", type=int, default=50)
    args = ap.parse_args()

    juid = pc.job_uid_from(args.job)
    ph, puid = pc.pick_account_for(args.secrets, args.account, pc.load_jobmap().get(juid), juid)
    if ph is None:
        sys.exit("没有可用账号访问该 job")
    ph.ensure_auth()
    print("job=%s project=%s" % (juid, puid))

    print("\n== QA ==")
    try:
        st = req(ph, "GET", base(ph, "v4") + "/projects/%s/jobs/%s/qualityAssurances/settings" % (puid, juid))
        show("qa-settings", st)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  [qa-settings] ERR", type(e).__name__, str(e)[:120])
    try:
        qa = req(ph, "POST", base(ph, "v4") + "/projects/%s/jobs/%s/qualityAssurances/run" % (puid, juid),
                 {"maxQaWarningsCount": args.qa_max})
        warns = (qa or {}).get("warnings") or (qa or {}).get("qaWarnings") or []
        import collections
        print("  [qa-run] warnings=%d  by type=%s" % (len(warns), dict(collections.Counter(
            (w.get("type") or w.get("warningType") or "?") for w in warns))))
        for w in warns[:4]:
            show("sample", w, 260)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  [qa-run] ERR", type(e).__name__, str(e)[:160])

    print("\n== segments ==")
    try:
        show("segments", req(ph, "GET", base(ph, "v1") + "/projects/%s/jobs/%s/segments?beginIndex=0&endIndex=3" % (puid, juid)), 600)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  ERR", type(e).__name__, str(e)[:160])

    print("\n== conversations ==")
    try:
        show("conversations", req(ph, "GET", base(ph, "v1") + "/jobs/%s/conversations" % juid), 500)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  ERR", type(e).__name__, str(e)[:160])

    print("\n== analyses ==")
    try:
        show("analyses", req(ph, "GET", base(ph, "v3") + "/projects/%s/jobs/%s/analyses" % (puid, juid)), 500)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  ERR", type(e).__name__, str(e)[:160])

    print("\n== lqa ==")
    try:
        show("lqa", req(ph, "GET", base(ph, "v1") + "/lqa/assessments/%s" % juid), 300)
    except (Exception, pc.lqe_assets.PhraseError) as e:
        print("  ERR", type(e).__name__, str(e)[:160])

    for tb in args.tb:
        print("\n== termBase %s ==" % tb)
        for lbl, path in (("metadata", "/termBases/%s/metadata" % tb),
                          ("concepts", "/termBases/%s/concepts?pageSize=3" % tb)):
            try:
                show(lbl, req(ph, "GET", base(ph, "v1") + path), 400)
            except (Exception, pc.lqe_assets.PhraseError) as e:
                print("  [%s] ERR %s %s" % (lbl, type(e).__name__, str(e)[:120]))


if __name__ == "__main__":
    main()
