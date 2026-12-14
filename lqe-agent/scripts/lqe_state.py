"""Local audit records shared by planning, review, scoring and Phrase jobs."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import errno


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def write(path, value):
    atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


@contextlib.contextmanager
def locked(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        deadline = time.monotonic() + 90
        if os.name == "nt":
            import msvcrt
            if path.stat().st_size == 0:
                f.write(b"0")
                f.flush()
        else:
            import fcntl
        while True:
            try:
                if os.name == "nt":
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for " + path.name) from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def pending(path, add=(), remove=()):
    with locked(str(path) + ".lock"):
        queue = read(path) if Path(path).exists() else []
        if not isinstance(queue, list) or not all(isinstance(v, str) for v in queue):
            raise ValueError("Invalid pending queue")
        write(path, list(dict.fromkeys(v for v in [*queue, *add] if v not in remove)))


def batch_index(batch):
    index = {}
    for item in batch["items"]:
        ids = item.get("ids", [item["id"]])
        if not isinstance(ids, list) or item["id"] not in ids:
            raise ValueError("Invalid batch ID group")
        for value in ids:
            key = str(value)
            if not key.strip() or key in index:
                raise ValueError("Blank or ambiguous original segment ID: " + repr(key))
            index[key] = item
    if len(index) != batch["stats"]["records"]:
        raise ValueError("Original row count differs from batch ID count")
    return index


def check_ids(ids, expected, *, complete):
    if not isinstance(ids, list) or not all(isinstance(i, (str, int)) and not isinstance(i, bool) for i in ids):
        raise ValueError("Review coverage must list original IDs")
    actual = set(map(str, ids))
    if len(actual) != len(ids):
        raise ValueError("Duplicate review ID")
    foreign = actual - expected
    missing = expected - actual if complete else set()
    if foreign or missing:
        raise ValueError("Coverage mismatch. Missing=%s unknown=%s" % (sorted(missing)[:8], sorted(foreign)[:8]))
    return actual


def fingerprint(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def start_review(root):
    root = Path(root)
    batch = root / "batch.json"
    batch_index(read(batch))
    stamp = fingerprint(batch)
    with locked(root / "review.lock"):
        write(root / "review-required.json", {"batch_sha256": stamp})
        write(root / "review-progress.json", {"batch_sha256": stamp, "checked_ids": []})
    return stamp


def record_review(root, stamp, ids):
    root = Path(root)
    with locked(root / "review.lock"):
        path = root / "batch.json"
        state = read(root / "review-progress.json")
        if stamp != state["batch_sha256"] or stamp != fingerprint(path):
            raise ValueError("Review refers to a different batch revision")
        done = check_ids(ids, set(batch_index(read(path))), complete=False)
        state["checked_ids"] = sorted(set(state["checked_ids"]) | done)
        write(root / "review-progress.json", state)


def validate_review(root, findings):
    root = Path(root)
    path = root / "batch.json"
    batch = read(path)
    expected = set(batch_index(batch))
    meta = findings.get("_review") if isinstance(findings, dict) else None
    if not expected or not batch["stats"]["total_src_len"]:
        raise ValueError("No assessable source text")
    if not isinstance(meta, dict) or meta.get("mode") != "llm-full-semantic":
        raise ValueError("Missing full semantic review declaration")
    if meta.get("segments") != len(expected) or meta.get("total") != len(expected):
        raise ValueError("Review segment counts differ from original batch")
    check_ids(meta.get("coverage"), expected, complete=True)
    progress = root / "review-progress.json"
    if progress.exists() or (root / "review-required.json").exists():
        record = read(progress)
        if record["batch_sha256"] != fingerprint(path):
            raise ValueError("Batch changed after planning")
        check_ids(record["checked_ids"], expected, complete=True)
    rows = findings.get("findings")
    if not isinstance(rows, list):
        raise ValueError("Expected a findings array")
    for row in rows:
        if str(row.get("id")) not in expected or not isinstance(row.get("errors"), list):
            raise ValueError("Invalid finding ID or errors list: " + str(row.get("id")))
