#!/usr/bin/env python3
"""Portable entry point for a host agent and the Phrase LQE workbook pipeline."""
import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "scripts"
VENDOR = ROOT / "vendor"
sys.path[:0] = [str(SCRIPTS), str(VENDOR)]
os.environ["PYTHONPATH"] = os.pathsep.join([str(VENDOR), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)
os.environ["PYTHONUTF8"] = "1"
LOCAL = ROOT / "phrase.local.json"
WORK = ROOT / "lqe-work"

import lqe_state as state
import phrase_client as phrase

REGIONS = {"eu": (phrase.DEFAULT_TMS, phrase.DEFAULT_PLATFORM),
           "us": ("https://us.cloud.memsource.com/web/api2/v1", "https://us.phrase.com")}
PACKET_SIZE = 80


def configure(args):
    token = getpass.getpass("Phrase token: ").strip()
    if not token:
        raise ValueError("Token is empty")
    tms, platform = REGIONS[args.region]
    state.write(LOCAL, {"token": token, "token_type": args.token_type,
                        "base_url": tms, "platform_base_url": platform})
    return {"state": "configured", "region": args.region}


def job_path(value):
    path = Path(value).resolve()
    if not path.is_relative_to(WORK) or not (path / "manifest.json").is_file():
        raise ValueError("Unknown run directory: " + str(path))
    return path


def setup_review(job):
    review = job / "run"
    batch = state.read(review / "batch.json")
    if not batch["stats"]["total_src_len"]:
        raise ValueError("No assessable source text: " + job.name)
    stamp = state.read(review / "review-required.json")["batch_sha256"]
    packets = review / "packets"
    packets.mkdir(exist_ok=True)
    names = []
    for n, offset in enumerate(range(0, len(batch["items"]), PACKET_SIZE), 1):
        name = "%04d.json" % n
        state.write(packets / name, {"packet": n, "batch_sha256": stamp,
                                    "items": batch["items"][offset:offset + PACKET_SIZE]})
        names.append(name)
    context = [str(p.resolve()) for p in (review / "review-context.json", job / "project.json",
               job / "candidates.json", job / "editor_notes.md", job / "style_ref.json",
               job / "tone_ref.json", job / "conversations.json") if p.is_file()]
    state.write(review / "packets.json", {"batch_sha256": stamp, "packets": names, "context": context})
    return status(job)


def status(job, meta=None):
    review = job / "run"
    meta = meta or state.read(review / "packets.json")
    base = {"job_dir": str(job), "batch_sha256": meta["batch_sha256"], "packet_count": len(meta["packets"])}
    receipt = review / "delivery.json"
    if receipt.exists():
        data = state.read(receipt)
        path = ROOT / data["report"]
        if not path.is_file() or state.fingerprint(path) != data["sha256"]:
            raise ValueError("Delivered report was moved or edited. Original receipt: " + str(receipt))
        return dict(base, state="complete", report=str(path))
    for name in meta["packets"]:
        if not (review / "accepted" / name).exists():
            return dict(base, state="needs_review", next_packet=str(review / "packets" / name),
                        context=meta["context"])
    return dict(base, state="ready_to_finish")


def validate_part(data, packet, config):
    if not isinstance(data, dict) or data.get("batch_sha256") != packet["batch_sha256"]:
        raise ValueError("Review batch_sha256 differs from the requested packet")
    expected = {str(i) for item in packet["items"] for i in item["ids"]}
    state.check_ids(data.get("checked_ids"), expected, complete=True)
    checks = data.get("checked", [])
    if not isinstance(checks, list) or not all(isinstance(x, str) for x in checks):
        raise ValueError("checked must list review categories")
    findings = data.get("findings")
    if not isinstance(findings, list):
        raise ValueError("Expected a findings array")
    import lqe_score
    allowed = {r[0] for r in lqe_score.build_taxonomy(config)}
    for finding in findings:
        if not isinstance(finding, dict) or str(finding.get("id")) not in expected or not isinstance(finding.get("errors"), list):
            raise ValueError("Finding must reference an ID in this packet")
        for error in finding["errors"]:
            if (not isinstance(error, dict) or lqe_score.canonical_code(error.get("type")) not in allowed
                    or error.get("severity") not in lqe_score.SEVERITY_ORDER
                    or not isinstance(error.get("note"), str) or not error["note"].strip()
                    or not isinstance(error.get("suggestion", ""), str)):
                raise ValueError("Invalid finding type, severity, note or suggestion")
    suppress = data.get("_suppress", [])
    if not isinstance(suppress, list) or not all(isinstance(v, str) and
            (v in expected or v.rpartition(":")[0] in expected) for v in suppress):
        raise ValueError("Invalid suppression for this packet")


def archive(job, local_report):
    review = job / "run"
    man = state.read(job / "manifest.json")
    jb = man["job"]
    name = phrase.safe_name(os.path.splitext(jb.get("filename") or jb["uid"])[0], 80)
    dirname = phrase.proj_dir(man["project"]["name"])
    directory = ROOT / dirname / "lqe" if dirname else ROOT / "LQE报告"
    directory /= phrase.safe_name(f"{jb['source_lang']}-{jb['target_lang']}")
    directory.mkdir(parents=True, exist_ok=True)
    marker = review / "archive-target.json"
    digest = state.fingerprint(local_report)
    with state.locked(directory / ".archive.lock"):
        if marker.exists():
            target = ROOT / state.read(marker)["report"]
        else:
            stamp = datetime.now(phrase.CN_TZ).strftime("%y%m%d%H%M")
            target = directory / ("LQE_%s_%s-%s_%s.xlsx" % (name, jb["source_lang"], jb["target_lang"], stamp))
            if target.exists():
                target = Path(tempfile.mkdtemp(prefix="round-", dir=directory)) / target.name
        if target.exists() and state.fingerprint(target) != digest:
            target = Path(tempfile.mkdtemp(prefix="round-", dir=directory)) / target.name
        relative = str(target.relative_to(ROOT))
        state.write(marker, {"report": relative})
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
                tmp = Path(f.name)
                try:
                    with local_report.open("rb") as src:
                        shutil.copyfileobj(src, f)
                    f.flush()
                    os.fsync(f.fileno())
                except BaseException:
                    f.close()
                    tmp.unlink(missing_ok=True)
                    raise
            try:
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        state.write(review / "delivery.json", {"report": relative, "sha256": digest})


def finish(job, meta):
    review = job / "run"
    if state.fingerprint(review / "batch.json") != meta["batch_sha256"]:
        raise ValueError("Batch changed after planning")
    ids, findings, suppress, checks = [], [], [], []
    for name in meta["packets"]:
        part = state.read(review / "accepted" / name)
        ids.extend(part["checked_ids"])
        findings.extend(part["findings"])
        suppress.extend(part.get("_suppress", []))
        checks.extend(part.get("checked", []))
    state.record_review(review, meta["batch_sha256"], ids)
    state.write(review / "findings.json", {"findings": findings, "_suppress": suppress,
                "_review": {"coverage": ids, "segments": len(ids), "total": len(ids),
                "mode": "llm-full-semantic", "checked": list(dict.fromkeys(checks)), "at": datetime.now(timezone.utc).isoformat()}})
    if not (review / "archive-target.json").exists() or not (review / "report.xlsx").exists():
        cmd = [sys.executable, str(SCRIPTS / "lqe_run.py"), "finish", "--workdir", str(review),
               "--config", str(job / "project.json")]
        for flag, name in (("--candidates", "candidates.json"), ("--segmeta", "segment_meta.json")):
            if (job / name).is_file():
                cmd += [flag, str(job / name)]
        subprocess.run(cmd, check=True)
    archive(job, review / "report.xlsx")
    return status(job, meta)


def act(job, data=None):
    review = job / "run"
    with state.locked(review / "submission.lock"):
        meta = state.read(review / "packets.json")
        if data is not None:
            index = data.get("packet") if isinstance(data, dict) else None
            if type(index) is not int or not 1 <= index <= len(meta["packets"]):
                raise ValueError("Invalid packet number")
            name = meta["packets"][index-1]
            packet = state.read(review / "packets" / name)
            validate_part(data, packet, state.read(job / "project.json"))
            saved = review / "accepted" / name
            if saved.exists():
                if state.read(saved) != data:
                    raise ValueError("This packet already has a different accepted review")
            else:
                state.write(saved, data)
        result = status(job, meta)
        return finish(job, meta) if result["state"] == "ready_to_finish" else result


def main(argv):
    called_from = Path.cwd()
    os.chdir(ROOT)
    if argv and argv[0] == "local":
        subprocess.run([sys.executable, str(SCRIPTS / "lqe_run.py"), *argv[1:]], check=True)
        return {"state": "local_complete"}
    ap = argparse.ArgumentParser(description="Portable Phrase LQE")
    sub = ap.add_subparsers(dest="command", required=True)
    cfg = sub.add_parser("configure")
    cfg.add_argument("--region", choices=REGIONS, default="eu")
    cfg.add_argument("--token-type", choices=("auto", "api-token", "platform", "bearer"), default="auto")
    start = sub.add_parser("start")
    start.add_argument("links", nargs="+")
    start.add_argument("--asset-mode", choices=("auto", "local", "search", "full"), default="auto")
    sub.add_parser("feedback").add_argument("report")
    sub.add_parser("status").add_argument("job")
    submit = sub.add_parser("submit")
    submit.add_argument("job")
    submit.add_argument("review_file")
    if argv and not argv[0].startswith("-") and argv[0] not in sub.choices:
        argv = ["start", *argv]
    args = ap.parse_args(argv)
    if args.command == "configure":
        return configure(args)
    if args.command == "feedback":
        phrase.main(["feedback", "--report", str(called_from / args.report), "--skill-dir", str(ROOT)])
        return {"state": "feedback_complete"}
    if args.command == "start":
        if not LOCAL.is_file():
            raise ValueError("请在 lqe.py 同目录创建 phrase.local.json 并填写 token。")
        creds = phrase._load_json(LOCAL)
        if not (creds.get("accounts") or str(creds.get("token") or "").strip()):
            raise ValueError("请在本地 phrase.local.json 的 token 字段填写 Phrase Token。")
        skipped = []
        jobs = phrase.main(["report", "--isolated", "--secrets", str(LOCAL), "--skill-dir", str(ROOT),
                            "--asset-mode", args.asset_mode, "--job", *args.links], skipped=skipped)
        return {"state": "needs_review" if jobs else "no_reviewable_jobs",
                "jobs": [setup_review(job_path(j)) for j in jobs], "skipped": skipped}
    job = job_path(args.job)
    if args.command == "submit":
        return act(job, state.read(called_from / args.review_file))
    return act(job)


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=True), flush=True)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        print("LQE: " + str(exc), file=sys.stderr)
        sys.exit(2)
