"""Compare an independently annotated segment set with human-aligned run findings."""
import argparse
import json
from collections import Counter
from pathlib import Path


def index(rows, name):
    result = {}
    for row in rows:
        value = row[name]
        if not value or value in result:
            raise ValueError("Duplicate or empty " + name)
        result[value] = row
    return result


def evaluate(gold, run):
    for field in ("project", "src_lang", "tgt_lang", "dataset_revision"):
        if not gold.get(field) or run.get(field) != gold[field]:
            raise ValueError("Benchmark scope differs: " + field)
    if not gold.get("human_adjudicated") or not run.get("human_aligned"):
        raise ValueError("Human gold and independent issue alignment are required")
    reference = index(gold["segments"], "id")
    predicted = index(run["segments"], "id")
    if not reference or reference.keys() != predicted.keys():
        raise ValueError("A prediction including clean segments is required for each gold ID")
    counts = Counter(dict(tp=0, fp=0, fn=0, category_correct=0, severity_correct=0))
    for sid, row in reference.items():
        expected = index(row["errors"], "issue_id")
        matched = set()
        for finding in predicted[sid]["errors"]:
            issue = finding.get("matches_gold")
            if issue is None or issue in matched:
                counts["fp"] += 1
            elif issue not in expected:
                raise ValueError("Invalid alignment for " + sid)
            else:
                matched.add(issue)
                counts["tp"] += 1
                for field in ("category", "severity"):
                    counts[field + "_correct"] += finding[field] == expected[issue][field]
        counts["fn"] += len(expected) - len(matched)
    def ratio(n, d):
        return n / d if d else None
    t, f, missed = (counts[k] for k in ("tp", "fp", "fn"))
    metrics = dict(counts, precision=ratio(t, t + f), recall=ratio(t, t + missed),
                   f1=ratio(2 * t, 2 * t + f + missed),
                   category_accuracy=ratio(counts["category_correct"], t),
                   severity_accuracy=ratio(counts["severity_correct"], t))
    for k in ("tokens", "cost"):
        if k in run:
            metrics[k + "_per_true_error"] = ratio(run[k], t)
    return {**{k: v for k, v in run.items() if k != "segments"}, "segments_evaluated": len(reference), "metrics": metrics}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gold", type=Path, required=True)
    ap.add_argument("--run", type=Path, required=True)
    args = ap.parse_args()
    print(json.dumps(evaluate(json.loads(args.gold.read_text(encoding="utf-8-sig")),
                              json.loads(args.run.read_text(encoding="utf-8-sig"))), ensure_ascii=False, indent=2))
