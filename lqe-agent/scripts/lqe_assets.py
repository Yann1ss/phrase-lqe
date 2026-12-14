"""Permission-scoped Phrase assets and batch-local evidence. No Phrase calls on import."""
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from urllib.parse import quote
import xml.etree.ElementTree as ET

from lqe_state import atomic_bytes, locked, read, write


class PhraseError(SystemExit):
    """SystemExit compatibility with the original command-line client."""
    def __init__(self, http_code, path, status=None):
        self.http_code = http_code
        self.status = status or {401: "AUTH_INVALID", 403: "DENIED", 404: "NOT_FOUND",
                                 429: "RATE_LIMITED"}.get(http_code, "FAILED")
        super().__init__("HTTP %s %s for %s" % (http_code, self.status, path.split("?")[0]))


@dataclass
class Assets:
    terms: list = field(default_factory=list)
    hits: dict = field(default_factory=lambda: defaultdict(list))
    evidence: list = field(default_factory=list)
    manifest: dict = field(default_factory=dict)


    @property
    def term_bases(self):
        return [dict(uid=e["uid"], name=e.get("name"), mode=e["mode"]) for e in self.evidence
                if e.get("kind") == "tb" and "uid" in e]


def key(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def locale(value):
    return str(value or "").lower().replace("-", "_")


def relevant_terms(terms, texts):
    lookup = defaultdict(dict)
    for term in terms:
        s = term["source"].strip().casefold()
        if s:
            lookup[len(s)].setdefault(s, []).append(term)
    found = {}
    for text in texts:
        text = text.casefold()
        for length, bucket in lookup.items():
            for i in range(len(text) - length + 1):
                for term in bucket.get(text[i:i + length], ()):
                    found[(term["source"], term["target"], term.get("note", ""))] = term
    return list(found.values())


def project_profile(project, name, src, tgt):
    index = Path("config/project-index.json")
    if index.exists():
        for row in read(index):
            if row["project"] == name and locale(row["pair"]) == locale(src + "__" + tgt):
                cfg = read(row["config"])
                if project in cfg.get("_migration", {}).get("project_uids", []):
                    return cfg
    return {}


def local_history(cfg, texts, out, *, tb=True, tm=True):
    from lqe_ingest import load_tb, load_tm
    sources = []
    if tb and cfg.get("tb_path") and Path(cfg["tb_path"]).is_file():
        terms = ({"source": x["s"], "target": x["t"], "note": x["n"]} for x in load_tb(cfg["tb_path"]))
        out.terms.extend(relevant_terms(terms, texts))
        sources.append(Path(cfg["tb_path"]).name)
    if tm and cfg.get("tm_path") and Path(cfg["tm_path"]).is_file():
        for row in load_tm(cfg["tm_path"], cfg["src_lang"], cfg["tgt_lang"]):
            if row["s"] in texts and row["t"]:
                out.hits[row["s"]].append((row["t"], 0, "local-history"))
        sources.append(Path(cfg["tm_path"]).name)
    lookup = cfg.get("_migration", {}).get("tm_lookup")
    if tm and lookup and Path(lookup).is_file():
        # Build once on disk; subsequent jobs read only rows matching this batch.
        path = Path(lookup)
        dbdir = Path("lqe-work/.asset-state/local")
        dbdir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(dbdir / (key([str(path.resolve())]) + ".sqlite"), timeout=60)) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS entries (s TEXT PRIMARY KEY, hits TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS revision (stamp TEXT)")
                info = path.stat()
                stamp = str((info.st_size, info.st_mtime_ns))
                if db.execute("SELECT stamp FROM revision").fetchone() != (stamp,):
                    db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT stamp FROM revision").fetchone() != (stamp,):
                    data = read(path)
                    entries = data.get("keys")
                    items = ((s, v["hits"]) for s, v in entries.items()) if entries is not None else data.get("hits", {}).items()
                    db.execute("DELETE FROM entries")
                    db.executemany("INSERT INTO entries VALUES (?, ?)", ((s, json.dumps(v)) for s, v in items))
                    db.execute("DELETE FROM revision")
                    db.execute("INSERT INTO revision VALUES (?)", (stamp,))
                keys = list(texts)
                for offset in range(0, len(keys), 400):
                    group = keys[offset:offset+400]
                    marks = ",".join("?" for _ in group)
                    for source, hits in db.execute("SELECT s,hits FROM entries WHERE s IN (" + marks + ")", group):
                        out.hits[source].extend(tuple(x) for x in json.loads(hits))
        sources.append(path.name)
    return sources


def language(node):
    return locale(node.get("{http://www.w3.org/XML/1998/namespace}lang") or node.get("lang"))


def tag(node):
    return node.tag.rsplit("}", 1)[-1]


def rows_from_export(path, kind, src, tgt):
    """Yield complete bilingual records; require a recognized document and body."""
    root = None
    parents = []
    has_body = False
    for event, node in ET.iterparse(path, events=("start", "end")):
        name = tag(node)
        if event == "start":
            if root is None:
                root = name
                if root not in (("tmx",) if kind == "tm" else ("martif", "tbx")):
                    raise ValueError("Unexpected asset document")
            parents.append(node)
            has_body |= name == "body"
            continue
        parents.pop()
        if name != "tu" and not (kind == "tb" and name in ("termEntry", "conceptEntry")):
            continue
        values = defaultdict(list)
        for group in node:
            if tag(group) not in ("tuv", "langSet", "langSec"):
                continue
            for term in group.iter():
                if tag(term) in ("term", "seg"):
                    value = "".join(term.itertext()).strip()
                    if value:
                        stamp = group.get("changedate") or group.get("creationdate") or node.get("changedate") or node.get("creationdate") or ""
                        values[language(group)].append((value, stamp))
        for source, _ in values[locale(src)]:
            for target, stamp in values[locale(tgt)]:
                yield source, target, stamp
        node.clear()
        if parents:
            parents[-1].remove(node)
    if not has_body:
        raise ValueError("Missing asset body")


def digest_file(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_delta(route, previous, current, checked, old_rows, new_rows):
    """Diff distinct row hashes on disk, emitting the legacy sorted JSON arrays incrementally."""
    history = route / "history"
    history.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=route) as folder:
        dbpath = Path(folder) / "delta.sqlite"
        output = Path(folder) / "delta.json"
        with closing(sqlite3.connect(dbpath)) as db:
            for table, records in (("prior", old_rows), ("next", new_rows)):
                db.execute("CREATE TABLE %s (hash TEXT PRIMARY KEY) WITHOUT ROWID" % table)
                db.executemany("INSERT OR IGNORE INTO %s VALUES (?)" % table, ((key(row),) for row in records))
            with output.open("w", encoding="utf-8") as f:
                meta = {"previous": previous, "current": current, "checked_at": checked}
                f.write(json.dumps(meta)[:-1])
                for label, a, b in (("added", "next", "prior"), ("removed", "prior", "next")):
                    f.write(', "' + label + '": [')
                    sep = ""
                    query = "SELECT hash FROM %s EXCEPT SELECT hash FROM %s ORDER BY hash" % (a, b)
                    for (digest,) in db.execute(query):
                        f.write(sep + json.dumps(digest))
                        sep = ","
                    f.write("]")
                f.write("}\n")
        os.replace(output, history / ("%d-%s.json" % (time.time_ns(), current[:12])))


def mirror(ph, route, url, kind, src, tgt, refresh):
    """Serialize downloads per asset. Commit an immutable raw blob before the pointer."""
    route.mkdir(parents=True, exist_ok=True)
    with locked(route / "mirror.lock"):
        state = route / "mirror.json"
        old = read(state) if state.exists() else {}
        ttl = max(0, float(os.getenv("LQE_MIRROR_HOURS", "24"))) * 3600
        hit = route / old.get("blob", "missing")
        if not refresh and time.time() - old.get("validated_epoch", 0) < ttl and hit.is_file() and digest_file(hit) == old.get("sha256"):
            return hit, dict(old, source="CACHED_MIRROR")
        with tempfile.NamedTemporaryFile(dir=route, delete=False) as f:
            temp = Path(f.name)
        try:
            ph._req("GET", url, raw=True, accept="application/octet-stream", sink=temp)
            count = sum(1 for _ in rows_from_export(temp, kind, src, tgt))
            if not count:
                raise ValueError("Requested language pair absent or empty; mirror retained")
            digest = digest_file(temp)
            dest = route / (digest + (".tmx" if kind == "tm" else ".tbx"))
            previous = old.get("sha256")
            if not dest.exists() or digest_file(dest) != digest:
                os.replace(temp, dest)
            version = {"baseline": old.get("baseline", digest), "sha256": digest, "blob": dest.name,
                       "bytes": dest.stat().st_size, "pairs": count, "validated_epoch": time.time(),
                       "checked_at": now(), "source": "LIVE_EXPORT", "scope": "requested_language_pair"}
            if digest != previous:
                before = rows_from_export(hit, kind, src, tgt) if previous and hit.is_file() else ()
                write_delta(route, previous, digest, version["checked_at"], before, rows_from_export(dest, kind, src, tgt))
            write(state, version)
            return dest, version
        finally:
            temp.unlink(missing_ok=True)


def query_rows(kind, results, text, src, tgt):
    if not isinstance(results, dict) or not isinstance(results.get("searchResults"), list):
        raise ValueError("Invalid search response")
    rows = []
    for hit in results["searchResults"]:
        source = (hit.get("source" if kind == "tm" else "sourceTerm") or {})
        s = source.get("text", "")
        if not s or (source.get("lang") and language(source) != locale(src)):
            continue
        if (kind == "tm" and s != text) or (kind == "tb" and s.casefold() not in text.casefold()):
            continue
        for tr in hit.get("translations" if kind == "tm" else "translationTerms", []):
            if locale(tr.get("lang")) != locale(tgt) or not tr.get("text"):
                continue
            if kind == "tb" and tr.get("forbidden"):
                continue
            rows.append((s, tr["text"], tr.get("modifiedAt") or tr.get("createdAt") or 0))
    return rows


def search(ph, route, endpoint, kind, texts, src, tgt, days, refresh, evidence):
    route.mkdir(parents=True, exist_ok=True)
    queries = Counter()
    rows = []
    with closing(sqlite3.connect(route / "search.sqlite", timeout=60)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS hits (query TEXT PRIMARY KEY, at REAL, result TEXT)")
        budget = max(0, int(os.getenv("LQE_SEARCH_MAX_QUERIES", "200")))
        ordered = sorted(texts, key=lambda t: (len(t), t))[:budget]
        if len(ordered) < len(texts):
            queries["SKIPPED_BUDGET"] = len(texts) - len(ordered)
        for text in ordered:
            existing = db.execute("SELECT at, result FROM hits WHERE query=?", (text,)).fetchone()
            if existing and not refresh and time.time() - existing[0] < days * 86400:
                batch = json.loads(existing[1])
                queries["CACHED_HIT" if batch else "CACHED_EMPTY"] += 1
                evidence["oldest_cache_epoch"] = min(evidence.get("oldest_cache_epoch", existing[0]), existing[0])
            else:
                try:
                    raw = ph._req("POST", endpoint, {"query": text, "sourceLang": src, "targetLangs": [tgt]})
                    batch = query_rows(kind, raw, text, src, tgt)
                except (PhraseError, ValueError) as exc:
                    status = getattr(exc, "status", "INVALID_RESPONSE")
                    if status in ("DENIED", "AUTH_INVALID"):
                        with db:
                            db.execute("DELETE FROM hits")
                    queries[status] += 1
                    evidence["search_status"] = status
                    break
                with db:
                    db.execute("INSERT OR REPLACE INTO hits VALUES (?,?,?)", (text, time.time(), json.dumps(batch)))
                queries["LIVE_HIT" if batch else "LIVE_EMPTY"] += 1
            rows.extend(batch)
        evidence["queries"] = dict(queries)
        evidence["requested_queries"] = len(texts)
        if not ordered:
            evidence.setdefault("search_status", "NOT_APPLICABLE")
        else:
            evidence.setdefault("search_status", "ALLOWED" if any(k.startswith("LIVE") for k in queries) else "CACHED")
    return rows


def identity(ph):
    if getattr(ph, "identity", None) is None:
        try:
            profile = ph.get("/auth/whoAmI")
            user, org = profile["user"], profile["organization"]
            ph.identity = ({"user": {"uid": user["uid"], "role": user["role"]},
                            "organization": {"uid": org["uid"]}}, "ALLOWED")
        except (PhraseError, KeyError, TypeError) as exc:
            ph.identity = ({}, getattr(exc, "status", "INVALID_RESPONSE"))
    return ph.identity


def retrieve(ph, project, name, src, tgt, texts, args):
    out = Assets()
    texts = {t.strip() for t in texts if t and t.strip()}
    cfg = project_profile(project, name, src, tgt)
    mode = args.asset_mode
    role = "UNKNOWN"
    profile = {}
    identity_status = "NOT_APPLICABLE"
    if mode != "local":
        profile, identity_status = identity(ph)
        role = profile.get("user", {}).get("role", "UNKNOWN")
    user_uid = (profile.get("user") or {}).get("uid")
    org_uid = (profile.get("organization") or {}).get("uid")
    online = bool(user_uid and org_uid and (mode == "search" or (mode in ("auto", "full") and role in ("ADMIN", "SYS_ADMIN", "PROJECT_MANAGER"))))
    local_files = []
    for kind, collection in (("tb", "termBases"), ("tm", "transMemories")):
        seen = set()
        use_local = not online or (kind == "tm" and args.tm_local)
        if not use_local:
            try:
                listing = ph.get("/projects/%s/%s" % (project, collection))
                if isinstance(listing, dict):
                    listing = listing.get(collection, listing.get("content"))
                if not isinstance(listing, list):
                    raise ValueError("Invalid project asset list")
                out.evidence.append({"kind": kind, "list_status": "ALLOWED" if listing else "EMPTY"})
            except (PhraseError, ValueError) as exc:
                out.evidence.append({"kind": kind, "list_status": getattr(exc, "status", "INVALID_RESPONSE")})
                listing = []
            usable = False
            partial = False
            for entry in listing:
                asset = entry.get("termBase" if kind == "tb" else "transMemory") or entry
                uid = asset.get("uid")
                langs = asset.get("langs" if kind == "tb" else "targetLangs") or []
                if not uid or uid in seen or (langs and locale(tgt) not in {locale(x) for x in langs}):
                    continue
                if kind == "tm" and asset.get("sourceLang") and locale(asset["sourceLang"]) != locale(src):
                    continue
                if kind == "tb" and langs and locale(src) not in {locale(x) for x in langs}:
                    continue
                seen.add(uid)
                endpoint = "/%s/%s" % (collection, quote(uid, safe=""))
                scope = [ph.tms, org_uid, user_uid, ph.creds_account, project, src, tgt, kind, uid]
                route = Path("lqe-work/.asset-state") / key(scope)
                evidence = {"kind": kind, "uid": uid, "name": asset.get("name"), "scope_key": key(scope), "checked_at": now(),
                            "export_status": "UNKNOWN", "mode": "SEARCH"}
                out.evidence.append(evidence)
                operations_field = "userAllowedOperations"
                operations = asset.get(operations_field, [])
                grant = {"organization": org_uid, "user": user_uid, "project": project, "kind": kind, "uid": uid}
                refresh = args.refresh_tb if kind == "tb" else args.tm_refresh
                existing = (route / "mirror.json").is_file()
                # First use of a large asset is never required for a small automatic batch.
                wants_mirror = mode == "full" or (mode == "auto" and
                    (existing or refresh or len(texts) >= int(os.getenv("LQE_FULL_MIN_TEXTS", "50"))))
                verify_export = False
                if wants_mirror and operations == [] and grant not in ph.asset_grants:
                    try:
                        detail = ph.get(endpoint)
                        if isinstance(detail, dict):
                            operations = detail.get(operations_field, [])
                            # Phrase TM responses can omit permissions even when export is allowed.
                            verify_export = (kind == "tm" and mode == "full" and operations_field not in asset
                                             and operations_field not in entry and operations_field not in detail)
                    except PhraseError as exc:
                        evidence["metadata_status"] = exc.status
                exportable = wants_mirror and ("EXPORT" in (operations or []) or grant in ph.asset_grants or verify_export)
                deny_file = route / "denials.json"
                rows = []
                with locked(route / "access.lock"):
                    denied = read(deny_file) if deny_file.exists() else {}
                    if exportable and time.time() - denied.get("export", 0) < 1800:
                        evidence["export_status"] = "DENIED_CACHED"
                    elif exportable:
                        try:
                            url = endpoint + ("/export?format=Tbx" if kind == "tb" else "/export?format=TMX&targetLang=" + quote(tgt))
                            path, version = mirror(ph, route, url, kind, src, tgt, refresh or verify_export or "export" in denied)
                            if denied.pop("export", None) is not None:
                                write(deny_file, denied)
                            evidence.update(mode="FULL", export_status="ALLOWED" if version["source"] == "LIVE_EXPORT" else "CACHED", version=version)
                            rows = rows_from_export(path, kind, src, tgt)
                        except (PhraseError, ValueError, ET.ParseError) as exc:
                            evidence["export_status"] = getattr(exc, "status", "INVALID_RESPONSE")
                            if evidence["export_status"] in ("DENIED", "AUTH_INVALID"):
                                denied["export"] = time.time()
                                write(deny_file, denied)
                    if evidence["mode"] != "FULL":
                        if time.time() - denied.get("search", 0) < 1800:
                            evidence["search_status"] = "DENIED_CACHED"
                        else:
                            days = args.tm_stale_days if args.tm_stale_days is not None else float(os.getenv("LQE_TM_STALE_DAYS", "3"))
                            rows = search(ph, route, endpoint + "/search", kind, texts, src, tgt, days, refresh, evidence)
                            if evidence["search_status"] == "DENIED":
                                denied["search"] = time.time()
                                write(deny_file, denied)
                        if evidence.get("search_status") not in ("ALLOWED", "CACHED"):
                            partial = True
                            if not rows:
                                evidence["mode"] = "LOCAL"
                    if evidence["mode"] != "LOCAL":
                        usable = True
                    if kind == "tb":
                        terms = ({"source": s, "target": t, "note": ""} for s, t, _ in rows)
                        out.terms.extend(relevant_terms(terms, texts))
                    else:
                        for s, t, stamp in rows:
                            if s in texts:
                                out.hits[s].append((t, stamp, uid))
            use_local = not usable or partial
        if use_local:
            files = local_history(cfg, texts, out, tb=kind == "tb", tm=kind == "tm")
            local_files.extend(files)
            out.evidence.append({"kind": kind, "mode": "LOCAL", "files": files, "freshness": "historical"})
    out.terms = relevant_terms(out.terms, texts)
    for s, values in out.hits.items():
        out.hits[s] = list(dict.fromkeys(tuple(x) for x in values))
    out.manifest = {"requested_mode": mode, "role": role, "identity_status": identity_status,
                    "local_files": local_files, "assets": out.evidence, "as_of": now()}
    return out


def plan_context(config, batch, root):
    """Keep project history out of the prompt unless its scope and text match the batch."""
    meta = config.get("_migration", {})
    result = {"project": config.get("project"), "source_locale": config.get("src_lang"),
              "target_locale": config.get("tgt_lang"), "evidence_source": "local_configuration",
              "files": {}, "project_notes": [], "warnings": meta.get("warnings", [])}
    for kind in ("tb_path", "tm_path"):
        value = config.get(kind)
        if value and Path(value).is_file():
            result["files"][kind] = {"name": Path(value).name, "sha256": digest_file(value)}
    reference = meta.get("project_memory")
    registry = Path(meta.get("root") or ".") / "config/project-index.json"
    if reference and Path(reference).is_file() and registry.is_file():
        pairs = {locale(r["pair"]) for r in read(registry) if r["project"] == config["project"]}
        pair = locale(config["src_lang"] + "__" + config["tgt_lang"])
        result["project_memory"] = Path(reference).name
        if pairs == {pair}:
            import re
            tokens = set()
            for item in batch["items"]:
                tokens.update(re.findall(r"[^\W\d_]{3,}", (item["src"] + " " + item["tgt"]).casefold()))
            notes = []
            for line in Path(reference).read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("- "):
                    words = set(re.findall(r"[^\W\d_]{3,}", line.casefold()))
                    relevance = len(words & tokens)
                    if relevance:
                        notes.append((relevance, line[2:]))
            result["project_notes"] = [line for _, line in sorted(notes, key=lambda x: -x[0])[:5]]
        else:
            result["memory_scope"] = "shared across pairs; select explicitly scoped notes manually"
    write(Path(root) / "review-context.json", result)
