#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
phrase_client.py — 从 Phrase TMS 拉取「项目术语 + 已有译文」，
产出 lqe-agent 需要的输入（bilingual.xlsx / tb.xlsx / tm.tmx / project.json）。
只读（硬规则）：仅使用读取类接口 —— GET 全部，另加两处「只读语义的 POST」
（双语文件下载 /projects/{project}/jobs/bilingualFile、TM 检索 /transMemories/{uid}/search）
与鉴权 POST（/idm/oauth/token）；绝不写入 / 修改 / 删除 Phrase 任何内容。
新功能一律本地处理，不新增任何写请求；接口须先纳入白名单方可实现。

用法：
  python phrase_client.py probe
  python phrase_client.py projects [--name 关键词]
  python phrase_client.py pull   --job <jobUid|jobUrl>
  python phrase_client.py report --job <链接...>
  python phrase_client.py finish-all
"""
import argparse, datetime, gzip, json, os, random, re, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request, urllib.error, zlib
import xml.etree.ElementTree as ET
import hashlib
import http.client
import math
import threading
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
import lqe_state
import lqe_assets

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TMS = "https://cloud.memsource.com/web/api2/v1"
DEFAULT_PLATFORM = "https://eu.phrase.com"
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
_PENDING = os.path.join("lqe-work", "_pending.json")
TB_CACHE_DIR = "tb-cache"
PROJ_ROOT = "phrase-lqe-projects"
DEFAULT_THRESHOLD = 99

_MIN_INTERVAL = max(0.0, float(os.environ.get("LQE_MIN_INTERVAL", "1.2")))
_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("LQE_HTTP_WORKERS", "3"))))
_GATE = threading.Lock()
_next_call = 0.0


def _is_readonly_request(method, url):
    if method.upper() == "GET":
        return True
    if method.upper() != "POST":
        return False
    path = urllib.parse.urlsplit(url).path
    return bool(re.fullmatch(r"(?:.*/api2/v[0-9]+/(?:auth/login|projects/[^/]+/jobs/bilingualFile|"
                             r"(?:transMemories|termBases)/[^/]+/search|projects/[^/]+/jobs/[^/]+/qualityAssurances/run)"
                             r"|/idm/oauth/token)", path))


def _assert_readonly(method, url):
    if not _is_readonly_request(method, url):
        raise SystemExit("[readonly-guard] Blocked operation: " + method)


def _delay(seconds):
    global _next_call
    with _GATE:
        _next_call = max(_next_call, time.monotonic() + seconds)


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, url):
        redirect = super().redirect_request(req, fp, code, msg, headers, url)
        if redirect is None:
            return None
        before, after = map(urllib.parse.urlsplit, (req.full_url, url))
        if before.netloc != after.netloc or before.scheme != after.scheme:
            if after.scheme != "https" or redirect.data is not None or before.path.endswith(("/token", "/login")):
                raise urllib.error.HTTPError(req.full_url, code, "Unsafe redirect", headers, fp)
            redirect.remove_header("Authorization")
            redirect.remove_header("Cookie")
        return redirect


_transport = urllib.request.build_opener(SafeRedirect())


@contextmanager
def _open(request, timeout):
    global _next_call
    deadline = time.monotonic() + 60
    if not _SLOTS.acquire(timeout=60):
        raise lqe_assets.PhraseError(429, request.full_url, "LOCAL_QUEUE_TIMEOUT")
    try:
        while True:
            with _GATE:
                now = time.monotonic()
                wait = _next_call - now
                if now >= deadline or wait > deadline - now:
                    raise lqe_assets.PhraseError(429, request.full_url, "COOLDOWN")
                if wait <= 0:
                    _next_call = now + _MIN_INTERVAL
                    break
            time.sleep(wait)
        with _transport.open(request, timeout=timeout) as response:
            yield response
    finally:
        _SLOTS.release()


def retry_delay(value, attempt):
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError, AttributeError):
                delay = None
        if delay is not None and math.isfinite(delay):
            return max(0.0, delay)
    return 2 ** min(5, max(0, attempt))


def _load_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def load_creds(path=None, account=None):
    local_file = Path(HERE).parent / "phrase.local.json"
    if path is None and local_file.is_file():
        path = str(local_file)
    local = path is not None and Path(path).resolve() == local_file
    if not local:
        account = account or os.environ.get("PHRASE_ACCOUNT")
    requested = account
    matched = False
    if account and not local:
        alt = os.path.join(HERE, "secrets.%s.json" % account)
        if os.path.exists(alt):
            path, account, matched = alt, None, True
    path = path or os.path.join(HERE, "secrets.json")
    raw = _load_json(path) if os.path.exists(path) else {}
    accounts = raw.get("accounts")
    if isinstance(accounts, list) and accounts:
        want = account or raw.get("default")
        pick = next((a for a in accounts if want and a.get("name") == want), None)
        if pick is None and not want:
            pick = accounts[0]
        if pick is None:
            raise SystemExit("secrets.json 里没有名为 %r 的账号；可选: %s"
                             % (want, ", ".join(a.get("name", "?") for a in accounts)))
        c = dict(raw); c.pop("accounts", None); c.pop("default", None); c.update(pick)
    else:
        if requested and not matched:
            raise SystemExit("单账号模式：不存在账号 %r（当前可用: default）。" % requested)
        c = dict(raw)
    c.setdefault("base_url", os.environ.get("PHRASE_BASE_URL", DEFAULT_TMS))
    c.setdefault("platform_base_url", os.environ.get("PHRASE_PLATFORM_URL", DEFAULT_PLATFORM))
    acct = account or c.get("name") or "default"
    envk = "PHRASE_TOKEN_" + re.sub(r"\W", "_", acct).upper()
    if not local and os.environ.get(envk):
        c["token"] = os.environ[envk]
    elif not local and os.environ.get("PHRASE_TOKEN"):
        c["token"] = os.environ["PHRASE_TOKEN"]
    c["_account"] = acct
    return c


class Phrase:
    def __init__(self, creds):
        self.tms = creds["base_url"].rstrip("/")
        self.platform = creds["platform_base_url"].rstrip("/")
        self.creds_account = creds.get("_account", "default")
        self.token_mode = creds.get("token_type", "auto")
        self.job_cache = {}
        self.project_cache = {}
        self.token = creds.get("token")
        self.user = creds.get("userName")
        self.pwd = creds.get("password")
        self.jwt = None
        self.mode = None
        self.auth_lock = threading.RLock()
        self.asset_grants = creds.get("asset_export_grants", [])
        self.identity = None

    def _exchange_jwt(self, platform):
        data = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": self.token,
        }).encode()
        _assert_readonly("POST", platform + "/idm/oauth/token")
        req = urllib.request.Request(platform + "/idm/oauth/token", data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with _open(req, 20) as response:
            return json.loads(response.read())["access_token"]

    def ensure_auth(self):
        with self.auth_lock:
            if not self.mode:
                self._authenticate()

    def _authenticate(self):
        if self.token:
            if self.token_mode == "bearer":
                self.jwt, self.mode = self.token, "bearer"
                return
            if self.token_mode not in ("auto", "platform", "api-token"):
                raise ValueError("Unknown token_type")
            if self.token_mode != "api-token":
                try:
                    self.jwt = self._exchange_jwt(self.platform)
                    self.mode = "jwt"
                    return
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    exc.close()
                    if self.token_mode != "auto" or code not in (400, 401):
                        raise lqe_assets.PhraseError(code, "/idm/oauth/token") from None
                except (OSError, KeyError, ValueError):
                    if self.token_mode == "platform":
                        raise lqe_assets.PhraseError(0, "/idm/oauth/token") from None
            self.mode = "api-token"
            return
        if self.user:
            j = self._req("POST", "/auth/login", {"userName": self.user, "password": self.pwd}, auth=False)
            self.token = j.get("token")
            self.mode = "api-token"
            return
        raise SystemExit("secrets 里既没有 token 也没有账号密码")

    def _req(self, method, path, body=None, raw=False, auth=True, accept="application/json",
             version=None, sink=None, attempts=3):
        base = self.tms if version is None else re.sub(r"/v[0-9]+$", "/v%d" % version, self.tms)
        url = base + path
        _assert_readonly(method, url)
        headers = {"Accept": accept, "User-Agent": "lqe-agent", "Accept-Encoding": "identity" if sink else "gzip, deflate"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        attempts = max(1, min(3, int(attempts)))
        renewed = False
        for attempt in range(attempts):
            if auth:
                headers["Authorization"] = "Bearer " + self.jwt if self.jwt else "ApiToken " + (self.token or "")
            previous_jwt = self.jwt
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with _open(req, 300) as resp:
                    if sink:
                        with open(sink, "wb") as f:
                            shutil.copyfileobj(resp, f, length=1 << 20)
                            size = f.tell()
                        length = resp.headers.get("Content-Length")
                        if length is not None and int(length) != size:
                            raise OSError("Incomplete asset")
                        return size
                    b = resp.read()
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
                    if enc == "gzip":
                        b = gzip.decompress(b)
                    elif enc == "deflate":
                        b = zlib.decompress(b)
                    if raw:
                        return b, resp.headers.get("Content-Type", "")
                    return json.loads(b)
            except urllib.error.HTTPError as e:
                code = e.code
                delay = retry_delay(e.headers.get("Retry-After") if e.headers else None, attempt)
                e.close()
                if code == 401 and auth and self.mode == "jwt" and not renewed and attempt + 1 < attempts:
                    renewed = True
                    with self.auth_lock:
                        if previous_jwt == self.jwt:
                            try:
                                self.jwt = self._exchange_jwt(self.platform)
                            except Exception:
                                raise lqe_assets.PhraseError(401, path) from None
                    continue
                if code == 429:
                    _delay(min(delay, 86400))
                if code in (429, 500, 502, 503, 504) and attempt + 1 < attempts and delay <= 60:
                    if code != 429:
                        time.sleep(delay)
                    continue
                raise lqe_assets.PhraseError(code, path) from None
            except (OSError, http.client.HTTPException, zlib.error):
                if attempt + 1 < attempts:
                    time.sleep(2 ** attempt)
                    continue
                raise lqe_assets.PhraseError(0, path) from None
            except (ValueError, UnicodeError):
                raise lqe_assets.PhraseError(0, path, "INVALID_RESPONSE") from None


    def get(self, path, raw=False, accept="application/json"):
        self.ensure_auth()
        return self._req("GET", path, raw=raw, accept=accept)

    def projects(self, name=None, page_size=20):
        q = "?pageSize=%d" % page_size + ("&name=" + urllib.parse.quote(name) if name else "")
        return self.get("/projects" + q)

    def project(self, uid):
        if uid not in self.project_cache:
            self.project_cache[uid] = self.get("/projects/" + uid)
        return self.project_cache[uid]

    def project_job(self, project_uid, job_uid):
        cache_key = (project_uid, job_uid)
        if cache_key not in self.job_cache:
            result = self.get("/projects/%s/jobs/%s" % cache_key)
            if not isinstance(result, dict) or (result.get("uid") and result["uid"] != job_uid):
                raise ValueError("Phrase returned a different job")
            owner = (result.get("project") or {}).get("uid")
            if owner:
                self.job_cache[(owner, job_uid)] = result
            self.job_cache[cache_key] = result
        return self.job_cache[cache_key]

    def pages(self, path, limit=100, page_size=50, version=1):
        seen = set()
        fingerprints = set()
        for page in range(limit):
            self.ensure_auth()
            response = self._req("GET", "%s?pageNumber=%d&pageSize=%d" % (path, page, page_size), version=version)
            entries = _as_list(response, "content", "jobs")
            fingerprint = tuple(entry.get("uid") for entry in entries)
            if fingerprint in fingerprints:
                raise ValueError("Phrase returned a repeated page")
            fingerprints.add(fingerprint)
            for entry in entries:
                uid = entry.get("uid")
                if uid and uid not in seen:
                    seen.add(uid)
                    yield entry
            if not isinstance(response, dict) or not entries:
                return
            total = response.get("totalPages")
            last_page = page + 1 >= total if isinstance(total, int) else len(entries) < page_size
            if last_page:
                return
        raise ValueError("Phrase pagination limit reached; use a more specific job link")

    def find_project_of_job(self, job_uid, max_projects=150):
        import itertools
        user = (self.identity[0].get("user") or {}) if self.identity else {}
        if user.get("role") in ("LINGUIST", "GUEST") and user.get("uid"):
            try:
                for entry in self.pages("/users/%s/jobs" % user["uid"]):
                    owner = entry.get("project") or {}
                    if entry["uid"] == job_uid and owner.get("uid"):
                        return owner["uid"], owner.get("name") or ""
            except lqe_assets.PhraseError as exc:
                if exc.http_code not in (403, 404):
                    raise
        for project in itertools.islice(self.pages("/projects"), max_projects):
            uid = project["uid"]
            try:
                job = self.project_job(uid, job_uid)
            except lqe_assets.PhraseError as exc:
                if exc.http_code in (403, 404):
                    continue
                raise
            owner = job.get("project") or {}
            if owner.get("uid"):
                return owner["uid"], owner.get("name") or ""
            # Some scoped responses omit the owner. Verify membership before using the route.
            if any(item["uid"] == job_uid for item in self.pages("/projects/%s/jobs" % uid, version=2)):
                return uid, project.get("name") or ""
        raise lqe_assets.PhraseError(404, "/jobs/" + job_uid, "PROJECT_NOT_RESOLVED")

    def read_bilingual(self, job_uid, fmt="MXLIFF", project_uid=None):
        self.ensure_auth()
        paths = [("GET", "/jobs/%s/bilingualFile?format=%s" % (job_uid, fmt))]
        if project_uid:
            base = "/projects/%s/jobs" % project_uid
            paths = [("POST", base + "/bilingualFile?format=%s&preview=false" % ("MXLF" if fmt == "MXLIFF" else fmt)),
                     ("GET", base + "/%s/bilingualFile?format=%s" % (job_uid, fmt)),
                     ("GET", base + "/%s/targetFile?format=%s" % (job_uid, fmt))]
        for method, path in paths:
            try:
                body = {"jobs": [{"uid": job_uid}]} if method == "POST" else None
                data, content_type = self._req(method, path, body, raw=True, accept="application/octet-stream")
                rows = parse_mxliff(data)
                if rows:
                    return data, content_type, rows
            except ET.ParseError:
                continue
            except lqe_assets.PhraseError as exc:
                if exc.http_code not in (400, 403, 404, 405, 415):
                    raise
        raise ValueError("No accessible bilingual MXLIFF for " + job_uid)

    def download_bilingual(self, job_uid, fmt="MXLIFF", project_uid=None):
        data, content_type, _ = self.read_bilingual(job_uid, fmt, project_uid)
        return data, content_type

    def project_term_bases(self, project_uid):
        return self.get("/projects/%s/termBases" % project_uid)

    def project_tms(self, project_uid):
        return self.get("/projects/%s/transMemories" % project_uid)

    def tm_search(self, tm_uid, src_lang, tgt_lang, text, attempts=3):
        self.ensure_auth()
        return self._req("POST", "/transMemories/%s/search" % tm_uid,
                         {"sourceLang": src_lang, "targetLangs": [tgt_lang], "query": text}, attempts=attempts)


def _content(x):
    return x.get("content", x) if isinstance(x, dict) else (x or [])


def _as_list(x, *keys):
    if isinstance(x, dict):
        for k in keys:
            if isinstance(x.get(k), list):
                return x[k]
        return x.get("content") or []
    return x or []


def parse_tbx(data, src_lang, tgt_lang):
    def ln(t):
        return t.split("}")[-1]

    def nl(x):
        return (x or "").lower().replace("-", "_")

    def ok(tb, want):
        tb, want = nl(tb), nl(want)
        return bool(want) and (tb == want or tb[:2] == want[:2])

    root = ET.fromstring(data)
    out = []
    for te in root.iter():
        if ln(te.tag) != "termEntry":
            continue
        terms = {}
        for ls in te.iter():
            if ln(ls.tag) != "langSet":
                continue
            lang = ls.get("{http://www.w3.org/XML/1998/namespace}lang") or ls.get("lang") or ""
            for t in ls.iter():
                if ln(t.tag) == "term":
                    txt = "".join(t.itertext()).strip()
                    if txt and lang not in terms:
                        terms[lang] = txt
        s = next((v for k, v in terms.items() if ok(k, src_lang)), "")
        g = next((v for k, v in terms.items() if ok(k, tgt_lang)), "")
        if s and g:
            out.append({"source": s, "target": g, "note": ""})
    return out


def job_uid_from(link_or_uid):
    kind, uid, _ = parse_locator(link_or_uid)
    if kind != "job":
        raise ValueError("Expected a Phrase job link")
    return uid


def parse_locator(value):
    """Return kind, UID and optional project hint. Never request the input URL."""
    value = value.strip()
    uid = r"[A-Za-z0-9_-]{1,128}"
    if re.fullmatch(uid, value):
        return "job", value, None
    u = urllib.parse.urlsplit(value)
    if u.scheme != "https" or u.username or not re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:memsource|phrase)\.com", u.hostname or ""):
        raise ValueError("Expected a Phrase TMS job or project link")
    parts = [x for x in u.path.split("/") if x]
    query = urllib.parse.parse_qs(u.query)
    hint = None
    for i, part in enumerate(parts[:-1]):
        if part in ("projects", "project", "project2"):
            j = i+2 if parts[i+1] == "show" else i+1
            if j < len(parts) and re.fullmatch(uid, parts[j]):
                hint = parts[j]
    for key in ("job", "jobUid", "jobPartUid"):
        if key in query:
            if len(query[key]) == 1 and re.fullmatch(uid, query[key][0]):
                return "job", query[key][0], hint
            raise ValueError("Ambiguous job link")
    for i, part in enumerate(parts[:-1]):
        if part in ("job", "jobs", "editor"):
            if part == "editor" and parts[i+1] in ("job", "jobs"):
                continue
            j = i+1
            if parts[j] in ("show", "translate", "open"):
                j += 1
            if j < len(parts) and part == "job" and "-" in parts[j]:
                members = parts[j].split("-")
                if all(re.fullmatch(r"[A-Za-z0-9]{1,128}", v) for v in members):
                    return "joined", tuple(dict.fromkeys(members)), hint
            if j < len(parts) and re.fullmatch(uid, parts[j]):
                return "job", parts[j], hint
    if hint and parts[-1] in (hint, "jobs"):
        return "project", hint, hint
    raise ValueError("Unrecognized Phrase link. Copy the job link from the project jobs table.")


def _parse_note_fields(note):
    """把 MXLIFF 的 x-key-note 解析成字段 dict（形如【字段】值）。"""
    if not note:
        return {}
    LB, RB = "\u3010", "\u3011"
    parts = re.split(LB + r"([^" + RB + r"]+)" + RB, note)
    d = {}
    for i in range(1, len(parts) - 1, 2):
        name = parts[i].strip().lower()
        val = parts[i + 1].strip()
        if val and val.lower() != "none":
            d[name] = val
    return d


def _key_type_of(key):
    """由 x-key 前缀推断文本类型：TID_TERM_TERM_CHARACTER_32 -> TID_TERM_TERM_CHARACTER"""
    if not key:
        return ""
    toks = []
    for t in key.split("_"):
        if t and t.isalpha() and t.upper() == t:
            toks.append(t)
        else:
            break
    return "_".join(toks)


def row_key(r):
    return r[4] if len(r) > 4 else ""


def row_note(r):
    return r[5] if len(r) > 5 and isinstance(r[5], dict) else {}


def row_maxlen(r):
    return r[6] if len(r) > 6 else ""


def row_keytype(r):
    return r[7] if len(r) > 7 else ""


def speaker_group(key):
    """从 key 抽出“角色码”作为说话人分组（如 TIDE_NPC_CONTENT_FFA869_... -> FFA869）。
    仅对话/剧情类 key（TIDE_NPC_/TIDE_GAMEPLAY_/含 DIALOG）才返回；系统/道具/UI/图鉴的编号不算。
    取第一个「≥4 位、全为大写十六进制且含字母」的 token（纯数字 id 段不算）。"""
    k = key or ""
    if not (k.startswith("TIDE_NPC") or k.startswith("TIDE_GAMEPLAY") or "DIALOG" in k.upper()):
        return ""
    for t in k.split("_"):
        if len(t) >= 4 and re.fullmatch(r"[0-9A-F]+", t) and any(c.isalpha() for c in t):
            return t
    return ""


def parse_mxliff(xml_bytes):
    root = ET.fromstring(xml_bytes)

    def ln(t):
        return t.split("}")[-1]

    from xml.sax.saxutils import escape, quoteattr

    def segment_text(element):
        chunks = [element.text or ""]
        stack = [(child, False, True) for child in reversed(element)]
        while stack:
            node, closing, top = stack.pop()
            name = ln(node.tag)
            tail = node.tail or ""
            if closing:
                chunks.append("</%s>" % name)
            else:
                attrs = "".join(" %s=%s" % (ln(k), quoteattr(v)) for k, v in node.attrib.items())
                if len(node) or node.text:
                    chunks.extend(("<%s%s>" % (name, attrs), escape(node.text or "")))
                    stack.append((node, True, top))
                    stack.extend((child, False, False) for child in reversed(node))
                    continue
                chunks.append("<%s%s/>" % (name, attrs))
            chunks.append(tail if top else escape(tail))
        return "".join(chunks)

    out = []
    stack = [(root, {})]
    while stack:
        tu, inherited = stack.pop()
        own = {}
        for group in tu:
            if ln(group.tag) == "context-group":
                for child in group:
                    key = child.get("context-type")
                    if ln(child.tag) == "context" and key in ("x-key", "x-key-note", "x-max-len"):
                        own.setdefault(key, "".join(child.itertext()).strip())
        ctx = inherited | own if own else inherited
        if ln(tu.tag) != "trans-unit":
            stack.extend((child, ctx) for child in reversed(tu) if ln(child.tag) != "context-group")
            continue
        uid = tu.get("id") or ""
        src = tgt = tm = ""
        for ch in tu:
            n = ln(ch.tag)
            if n == "source" and not src:
                src = segment_text(ch)
            elif n == "target" and not tgt:
                tgt = segment_text(ch)
            elif n in ("alt-trans", "trans-prop") and not tm:
                tm = "".join(ch.itertext()).strip()[:500]
        out.append((uid, src, tgt, tm, ctx.get("x-key", ""),
                    _parse_note_fields(ctx.get("x-key-note", "")),
                    ctx.get("x-max-len", ""), _key_type_of(ctx.get("x-key", ""))))
    return out


def append_text(ws, values):
    from openpyxl.cell.cell import Cell
    cells = []
    for value in values:
        if isinstance(value, str):
            c = Cell(ws, value=value)
            c.data_type = "s"
            cells.append(c)
        else:
            cells.append(value)
    ws.append(cells)


def write_outputs(rows, out_dir, project_name, src_lang, tgt_lang, tb_terms=None, tb_path=None, tmx_text=None,
                   tone_table_path=None, style_table_path=None, seg_meta=None, editor_notes_path=None):
    from openpyxl import Workbook
    os.makedirs(out_dir, exist_ok=True)
    wb = Workbook(); ws = wb.active; ws.title = "Sheet1"
    ws.append(["ID", "Key", "源文", "译文", "Speaker", "SpeakerGroup", "Context", "SourceFile", "Tag", "KeyType", "MaxLen",
               "TranslatedBy", "ModifiedBy"])
    for r in rows:
        nf = row_note(r)
        sm = (seg_meta or {}).get(r[0]) or {}
        append_text(ws, [r[0], row_key(r), r[1], r[2],
                   nf.get("speaker", ""), speaker_group(row_key(r)), nf.get("context", ""),
                   nf.get("source file", ""), nf.get("tag", ""), row_keytype(r), row_maxlen(r),
                   sm.get("by", ""), sm.get("mod", "")])
    wb.save(os.path.join(out_dir, "bilingual.xlsx"))

    if tmx_text is not None:
        # --tm-local 路径 tmx_text 可能直接是 (src,tgt) 对组成的 list；统一转成 TMX 字符串再写
        if not isinstance(tmx_text, str):
            if tmx_text and isinstance(tmx_text[0], (tuple, list)):
                tmx_text = _tmx_text(src_lang, tgt_lang, tmx_text)
            else:
                tmx_text = "\n".join(tmx_text)
        with open(os.path.join(out_dir, "tm.tmx"), "w", encoding="utf-8") as f:
            f.write(tmx_text)
    else:
        tmx = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<tmx version="1.4"><header srclang="%s" adminlang="en" datatype="PlainText" segtype="sentence"/><body>' % src_lang]
        tmx.append("</body></tmx>")
        with open(os.path.join(out_dir, "tm.tmx"), "w", encoding="utf-8") as f:
            f.write("\n".join(tmx))

    if tb_terms and not tb_path:
        write_tb_xlsx(os.path.join(out_dir, "tb.xlsx"), tb_terms)
    cfg = {
        "project": project_name or "Phrase 项目", "domain": "Phrase TMS 拉取",
        "src_lang": src_lang, "tgt_lang": tgt_lang, "threshold": DEFAULT_THRESHOLD,
        "brief": "来源：Phrase TMS 项目；术语以项目术语库为准，译文需与已有记忆一致。",
        "severity_penalties": {"SUG": 0, "MIN": 1, "MAJ": 5, "CRT": 10},
        "category_weights": {"INC": 2.5, "TONE": 3.0, "TBL": 2.0},
        "disabled_categories": [], "custom_categories": [], "tone_table": tone_table_path or None,
          "style_table": style_table_path or None,
          "editor_notes": editor_notes_path or None,
        "tb_path": tb_path or (os.path.join(out_dir, "tb.xlsx") if tb_terms else None),
        "tm_path": os.path.join(out_dir, "tm.tmx"),
        "tm_fuzzy_threshold": 0.85, "max_note_chars": 60, "taxonomy_version": "v1",
    }
    with open(os.path.join(out_dir, "project.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print("outputs -> %s" % out_dir)


def _xml(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def write_tb_xlsx(path, pairs):
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append(["source", "target", "note"])
    for x in pairs or []:
        append_text(ws, [x.get("source", ""), x.get("target", ""), x.get("note", "")])
    wb.save(path)


def _norm_ts(x):
    """把 2026-09-16T06:41:41+0000 / 20251028T031620Z 归一成可比较的 14 位数字串。"""
    d = "".join(ch for ch in (x or "") if ch.isdigit())
    return d[:14]


def iter_tmx_pairs(path, src, tgt, limit=200000, not_newer_than=None):
    """流式解析 TMX，按语言对取 (src,tgt) 句对；not_newer_than 给定时，
    跳过“目标语言句段的 changedate/creationdate >= 该时间”的记忆（避免用本轮新译文当依据）。
    返回 (pairs, too_new_count)。"""
    def ln(t):
        return t.split("}")[-1]

    def norm(x):
        return (x or "").lower().replace("-", "_")

    def ok(a, b):
        a, b = norm(a), norm(b)
        return bool(b) and (a == b or a[:2] == b[:2])

    cut = _norm_ts(not_newer_than) if not_newer_than else ""
    out = []
    too_new = 0
    for _ev, el in ET.iterparse(path, events=("end",)):
        if ln(el.tag) != "tu":
            continue
        sv = tv = ts = ""
        for tuv in list(el):
            if ln(tuv.tag) != "tuv":
                continue
            lang = tuv.get("{http://www.w3.org/XML/1998/namespace}lang") or tuv.get("lang") or ""
            seg = ""
            for c in tuv.iter():
                if ln(c.tag) == "seg":
                    seg = "".join(c.itertext())
                    break
            if ok(lang, src) and not sv:
                sv = seg
            elif ok(lang, tgt) and not tv:
                tv = seg
                ts = tuv.get("changedate") or tuv.get("creationdate") or ""
        if sv and tv:
            if cut and _norm_ts(ts) and _norm_ts(ts) >= cut:
                too_new += 1
            else:
                out.append((sv, tv))
                if len(out) >= limit:
                    el.clear()
                    break
        el.clear()
    return out, too_new




def _ms_to_ts(value):
    if not value:
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).isdigit() and len(str(value)) == 13:
            return datetime.datetime.fromtimestamp(int(value) / 1000, datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
        if "T" in str(value) and "-" in str(value):
            stamp = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo:
                return stamp.astimezone(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
        return _norm_ts(str(value))
    except (ValueError, TypeError, OverflowError):
        return ""


def job_version_key(j):
    """双语下载缓存版本键：源/目标更新日期、字数、状态、工作流步骤。"""
    ws = (j or {}).get("workflowStep") or {}
    parts = [str((j or {}).get("updateSourceDate") or ""), str((j or {}).get("updateTargetDate") or ""),
             str((j or {}).get("wordsCount") or ""), str((j or {}).get("status") or ""),
             "%s/%s" % (ws.get("id") or "", ws.get("order") or "")]
    return "|".join(parts)


def dl_cache_dir(proj_name, src, tgt):
    return os.path.join(proj_dir(proj_name or "Phrase 项目"), "dl", "%s__%s" % (src or "src", tgt or "tgt"))


def cached_bilingual(proj_name, src, tgt, juid, ver):
    """命中原样双语文件缓存则返回 bytes，否则 None。ver 为空视为不可用（避免误用旧文件）。"""
    if not ver or not ver.strip("|-/"):
        return None
    try:
        d = dl_cache_dir(proj_name, src, tgt)
        fp = os.path.join(d, "%s.mxliff" % juid)
        mp = os.path.join(d, "%s.meta.json" % juid)
        if os.path.exists(fp) and os.path.exists(mp):
            m = _load_json(mp)
            if (m or {}).get("ver") == ver and os.path.getsize(fp) > 0:
                with open(fp, "rb") as fh:
                    return fh.read()
    except Exception:
        return None
    return None


def save_bilingual_cache(proj_name, src, tgt, juid, ver, data):
    if not data:
        return
    try:
        d = dl_cache_dir(proj_name, src, tgt)
        os.makedirs(d, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        with lqe_state.locked(Path(d) / (juid + ".lock")):
            dest = Path(d) / (juid + ".mxliff")
            if dest.is_file():
                old_digest = lqe_state.fingerprint(dest)
                old = Path(d) / "versions" / juid / (old_digest + ".mxliff")
                if not old.exists():
                    lqe_state.atomic_bytes(old, dest.read_bytes())
            lqe_state.atomic_bytes(dest, data)
            lqe_state.write(Path(d) / (juid + ".meta.json"),
                            {"ver": ver, "sha256": digest, "bytes": len(data),
                             "fetched_at": datetime.datetime.now(CN_TZ).isoformat()})
    except Exception as e:
        print("warn: 双语缓存写入失败 %s" % e, file=sys.stderr)




def split_for_job(idx, created):
    """按某个 job 的创建时间把 TM 记忆切成 (历史基准, 较新记忆)。
    兼容两种入参：{source: [(target, ts_ms, name)]} 或 [(src, tgt, iso_ts)]。"""
    cut = _norm_ts(created) if created else ""
    hist, recent = [], []
    if isinstance(idx, dict):
        for s_txt, hits in idx.items():
            for t_txt, ms, _n in hits:
                if not t_txt:
                    continue
                ts = _ms_to_ts(ms)
                if cut and ts and ts >= cut:
                    recent.append((s_txt, t_txt, ts))
                else:
                    hist.append((s_txt, t_txt))
        return hist, recent
    for a, b, t in idx:
        tt = _norm_ts(t)
        if cut and tt and tt >= cut:
            recent.append((a, b, t))
        else:
            hist.append((a, b))
    return hist, recent


def split_tmx_pairs(path, src, tgt, cutoff=None, limit=400000):
    """流式解析 TMX，按语言对取句对并按时间切分：返回 (historical, recent)。
    historical = 目标语言句段日期 < cutoff（作为本地基准）；recent = >= cutoff（供在线一致性比对）。"""
    def ln(t):
        return t.split("}")[-1]

    def norm(x):
        return (x or "").lower().replace("-", "_")

    def ok(a, b):
        a, b = norm(a), norm(b)
        return bool(b) and (a == b or a[:2] == b[:2])

    cut = _norm_ts(cutoff) if cutoff else ""
    hist, recent = [], []
    for _ev, el in ET.iterparse(path, events=("end",)):
        if ln(el.tag) != "tu":
            continue
        sv = tv = ts = ""
        for tuv in list(el):
            if ln(tuv.tag) != "tuv":
                continue
            lang = tuv.get("{http://www.w3.org/XML/1998/namespace}lang") or tuv.get("lang") or ""
            seg = ""
            for c in tuv.iter():
                if ln(c.tag) == "seg":
                    seg = "".join(c.itertext())
                    break
            if ok(lang, src) and not sv:
                sv = seg
            elif ok(lang, tgt) and not tv:
                tv = seg
                ts = tuv.get("changedate") or tuv.get("creationdate") or ""
        if sv and tv:
            if cut and _norm_ts(ts) and _norm_ts(ts) >= cut:
                recent.append((sv, tv, ts))
            else:
                hist.append((sv, tv))
                if len(hist) >= limit:
                    el.clear()
                    break
        el.clear()
    return hist, recent


def _read_local_tm(path, src, tgt):
    """读本地 TM（历史基准）为 [(src,tgt)]；不存在返回 None。"""
    if not os.path.exists(path):
        print("warn: 本地 TM 不存在: %s" % path, file=sys.stderr)
        return None
    try:
        hist, _recent = split_tmx_pairs(path, src, tgt)
        return hist
    except Exception as e:
        print("warn: 本地 TM 读取失败 %s: %s" % (path, e), file=sys.stderr)
        return None


def _tmx_text(src, tgt, pairs):
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tmx version="1.4"><header srclang="%s" adminlang="en" datatype="PlainText" segtype="sentence"/><body>' % src]
    for pr in pairs:
        a, b = pr[0], pr[1]
        out.append('<tu><tuv xml:lang="%s"><seg>%s</seg></tuv><tuv xml:lang="%s"><seg>%s</seg></tuv></tu>'
                   % (src, _xml(a), tgt, _xml(b)))
    out.append("</body></tmx>")
    return "\n".join(out)


_ALPHA_CHK = re.compile(r"[A-Za-z]")


def tb_compliance(rows, tb_terms, src, tgt, min_len=3):
    """术语使用检查：源文命中 TB 词条、但译文未使用该词条的目标术语 → 疑似未使用术语。
    英文/字母词条按词边界匹配；正则预算编译 + 首字符预筛，避免大批量性能退化。"""
    if not tb_terms:
        return []

    def norm(x):
        return (x or "").strip().lower().replace(" ", "")

    terms = []
    seen = set()
    for e in tb_terms:
        a = (e.get("s") or e.get("source") or "").strip()
        b = (e.get("t") or e.get("target") or "").strip()
        if not a or not b or len(norm(a)) < min_len:
            continue
        if _ALPHA_CHK.search(a):
            al = a.lower()
            key = ("w", al)
            if key in seen:
                continue
            seen.add(key)
            pat = re.compile(r"(?<![a-z0-9])" + re.escape(al) + r"(?![a-z0-9])")
            terms.append(("w", al, b, norm(b), pat, al[0], a))
        else:
            na = norm(a)
            key = ("c", na)
            if key in seen:
                continue
            seen.add(key)
            terms.append(("c", na, b, norm(b), None, "", a))
    terms.sort(key=lambda x: -len(x[1]))
    out = []
    for r in rows:
        s_txt = (r[1] or "").strip()
        t_txt = (r[2] or "").strip()
        if not s_txt or not t_txt:
            continue
        s_low = s_txt.lower()
        s_norm = s_low.replace(" ", "")
        t_norm = norm(t_txt)
        matched = []
        hits = []
        for kind, a, b, bn, pat, fc, ad in terms:
            if bn in t_norm:
                continue
            if kind == "w":
                if fc not in s_low or not pat.search(s_low):
                    continue
            else:
                if a not in s_norm:
                    continue
                if any(a != a2 and a in a2 for a2, _b in matched):
                    continue
            matched.append((a, b))
            hits.append((a, b, ad))
            if len(hits) >= 8:
                break
        for a, b, ad in hits:
            out.append({"id": r[0], "key": (r[4] if len(r) > 4 else ""), "source": s_txt,
                        "target": t_txt, "tb_src": a, "tb_tgt": b, "tb_src_display": ad})
    return out


def tm_conflicts(rows, recent_pairs, src, tgt, max_show=20):
    """在线一致性比对：当前 job 的译文 vs 较新 TM 记忆（同源文不同译法）。"""
    if not recent_pairs:
        return []
    by_src = {}
    for a, b, ts in recent_pairs:
        by_src.setdefault(a.strip(), []).append((b.strip(), ts))
    out = []
    for r in rows:
        s_txt = (r[1] or "").strip()
        t_txt = (r[2] or "").strip()
        if not s_txt or not t_txt:
            continue
        for tm_tgt, ts in by_src.get(s_txt, []):
            if tm_tgt and tm_tgt != t_txt:
                out.append({"id": r[0], "key": (r[4] if len(r) > 4 else ""), "source": s_txt,
                            "job_target": t_txt, "tm_target": tm_tgt, "tm_date": ts})
                break
    return out




def reference_scope(uid, name, src, tgt):
    # Legacy references have project-wide filenames. Read them only for an unambiguous pair.
    index = Path("config/project-index.json")
    if not name:
        return None
    if not index.exists():
        return name
    pairs = {lqe_assets.locale(r["pair"]) for r in _load_json(index) if r["project"] == name}
    return name if pairs == {lqe_assets.locale(src + "__" + tgt)} and lqe_assets.project_profile(uid, name, src, tgt) else None


def proj_refs_dir(proj_name):
    return os.path.join(proj_dir(proj_name), "refs")


def find_tone_refs(proj_name):
    """<项目>/refs/ 下的呼称/语气表 JSON（排除 template）。"""
    d = proj_refs_dir(proj_name)
    if not proj_name or not os.path.isdir(d):
        return None
    cands = [f for f in os.listdir(d) if f.lower().endswith(".json") and "template" not in f.lower()]
    if not cands:
        return None
    pref = [f for f in cands if ("呼称" in f) or ("tone" in f.lower()) or ("address" in f.lower())]
    return os.path.join(d, sorted(pref)[0]) if pref else None


def find_style_refs(proj_name):
    """<项目>/refs/ 下的风格指南 JSON（排除 template）。"""
    if not proj_name:
        return None
    d = proj_refs_dir(proj_name)
    if not os.path.isdir(d):
        return None
    cands = [f for f in os.listdir(d)
             if f.lower().endswith(".json") and ("style" in f.lower() or "风格" in f)
             and "template" not in f.lower()]
    if not cands:
        return None
    cands.sort()
    return os.path.join(d, cands[0])


def load_style_json(proj_name):
    pth = find_style_refs(proj_name)
    if not pth:
        return None
    try:
        return _load_json(pth)
    except Exception:
        return None


def find_editor_notes(proj_name):
    """<项目>/refs/editor_notes.md —— 自然语言评审记忆（可选）。"""
    if not proj_name:
        return None
    pth = os.path.join(proj_refs_dir(proj_name), "editor_notes.md")
    return pth if os.path.exists(pth) else None


def load_lqe_stats(proj_name, src=None, tgt=None):
    """Read statistics for this project and exact language pair."""
    if not proj_name:
        return {}
    try:
        pair = Path(proj_dir(proj_name)) / "feedback/by-pair" / (str(src) + "__" + str(tgt)) / "lqe_stats.json"
        return _load_json(pair) if pair.exists() else {}
    except Exception:
        return {}


def mark_escalations(cands, stats, threshold=3):
    """把“历史被拒次数 ≥ 阈值”的类型/词条标为深度复审。"""
    if not cands or not stats:
        return cands
    codes = (stats or {}).get("codes") or {}
    terms = (stats or {}).get("terms") or {}
    for c in cands:
        code = c.get("code") or ""
        if not code:
            if c.get("type") == "TB":
                code = "TBL"
            elif c.get("type") in ("TM", "CONS_SRC", "CONS_TGT"):
                code = "INC"
            elif c.get("type") == "TONE":
                code = "TONE"
        n1 = ((codes.get(code) or {}).get("rejected", 0)) if code else 0
        n2 = ((terms.get(c.get("tb_src") or "") or {}).get("rejected", 0))
        if n1 >= threshold or n2 >= threshold:
            c["escalated"] = True
    return cands


def proj_dir(proj_name):
    """项目工作目录：phrase-lqe-projects/<项目名>/（无项目名时返回空串，调用方自行回退）。"""
    return os.path.join(PROJ_ROOT, safe_name(proj_name, 80)) if proj_name else ""


def tb_cache_dir(puid, src, tgt, proj_name=None):
    """TB 缓存：<项目名>/tb/<src>__<tgt>/；无项目名时退回 tb-cache/<uid>_<src>__<tgt>/。"""
    if proj_name:
        return os.path.join(proj_dir(proj_name), "tb", "%s__%s" % (src or "src", tgt or "tgt"))
    return os.path.join(TB_CACHE_DIR, "%s_%s__%s" % (puid, src or "src", tgt or "tgt"))


def read_tb_cache(puid, src, tgt, proj_name=None):
    """读取本地术语库缓存；返回 (pairs, meta)，无缓存或读取失败返回 (None, None)。"""
    d = tb_cache_dir(puid, src, tgt, proj_name)
    x = os.path.join(d, "tb.xlsx")
    m = os.path.join(d, "_meta.json")
    if not (os.path.exists(x) and os.path.exists(m)):
        return None, None
    try:
        from openpyxl import load_workbook
        meta = _load_json(m)
        ws = load_workbook(x, read_only=True).active
        pairs = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                continue
            sv = (row[0] if len(row) > 0 else "") or ""
            tv = (row[1] if len(row) > 1 else "") or ""
            nv = (row[2] if len(row) > 2 else "") or ""
            if sv or tv:
                pairs.append({"source": sv, "target": tv, "note": nv})
        return pairs, meta
    except Exception as e:
        print("warn: 读取 TB 缓存失败(%s)，改为重新拉取" % e, file=sys.stderr)
        return None, None


def write_tb_cache(puid, src, tgt, pairs, tb_meta, account, proj_name=None):
    d = tb_cache_dir(puid, src, tgt, proj_name)
    os.makedirs(d, exist_ok=True)
    write_tb_xlsx(os.path.join(d, "tb.xlsx"), pairs)
    meta = {"fetched_at": datetime.datetime.now(CN_TZ).isoformat(), "account": account,
            "project": puid, "src_lang": src, "tgt_lang": tgt, "pairs": len(pairs),
            "term_bases": tb_meta}
    with open(os.path.join(d, "_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    return d




_PH_RE = re.compile(r"\{[^}]*\}|%[sd]|\$\{[^}]*\}")
_TAG_RE = re.compile(r"<(/?)([A-Za-z][\w.-]*)(/?)>")


def _tag_problems(src, tgt):
    """类 XML 简单标签检查：源标签须存于目标；目标配对须平衡。
    <name=...> 之类的自定义标记（如性别形态）不在此列。"""
    probs = []
    src_names = set()
    for m in _TAG_RE.finditer(src):
        if not m.group(1) and not m.group(3):
            src_names.add(m.group(2))
    tgt_names = set()
    tgt_open = {}
    tgt_close = {}
    for m in _TAG_RE.finditer(tgt):
        slash, name, sc = m.group(1), m.group(2), m.group(3)
        tgt_names.add(name)
        if sc:
            continue
        if slash:
            tgt_close[name] = tgt_close.get(name, 0) + 1
        else:
            tgt_open[name] = tgt_open.get(name, 0) + 1
    for n in sorted(src_names - tgt_names):
        probs.append("missing:" + n)
    for n, v in sorted(tgt_open.items()):
        if n in tgt_close:
            if tgt_close[n] != v:
                probs.append("unbalanced:%s(%d)" % (n, v - tgt_close[n]))
        # 无闭合形式的标签（如 <player>）视为自包含，不报
    return probs


def _norm_text(s):
    s = (s or "").strip().lower()
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\{[^}]*\}", "", s)
    s = re.sub(r"\s+", "", s)
    return s


def _window(rows, i, n=2):
    b = [x[1] for x in rows[max(0, i - n):i]]
    a = [x[1] for x in rows[i + 1:i + 1 + n]]
    return b, a


def consistency_same_src(rows, min_len=4):
    """同一原文不同译文。"""
    from collections import defaultdict
    g = defaultdict(list)
    for i, r in enumerate(rows):
        k = _norm_text(r[1])
        if len(k) >= min_len:
            g[k].append((i, r))
    out = []
    for k, lst in g.items():
        tgts = []
        for _i, r in lst:
            t = (r[2] or "").strip()
            if t and t not in tgts:
                tgts.append(t)
        if len(tgts) >= 2:
            out.append({"type": "CONS_SRC", "id": lst[0][1][0], "src": lst[0][1][1],
                        "ids": [r[0] for _i, r in lst], "variants": tgts})
    return out


def consistency_same_tgt(rows, min_len=4):
    """同一译文不同原文。"""
    from collections import defaultdict
    g = defaultdict(list)
    for i, r in enumerate(rows):
        k = _norm_text(r[2])
        if len(k) >= min_len:
            g[k].append((i, r))
    out = []
    for k, lst in g.items():
        srcs = []
        for _i, r in lst:
            v = (r[1] or "").strip()
            if v and v not in srcs:
                srcs.append(v)
        if len(srcs) >= 2:
            out.append({"type": "CONS_TGT", "id": lst[0][1][0], "tgt": lst[0][1][2],
                        "ids": [r[0] for _i, r in lst], "sources": srcs})
    return out


def mech_checks(rows, num_check=True):
    """机械检查（低误报）：占位符 / 数字 / 未译 / 超长。
    num_check=False 时跳过数字漏译检查（如俄语等习惯把数字写成单词的语言）。"""
    out = []
    for r in rows:
        src = r[1] or ""
        tgt = r[2] or ""
        ps, pt = _PH_RE.findall(src), _PH_RE.findall(tgt)
        tag_probs = _tag_problems(src, tgt)
        if sorted(ps) != sorted(pt) or tag_probs:
            out.append({"type": "PLC", "id": r[0], "src": src, "tgt": tgt,
                        "evidence": {"src_ph": ps, "tgt_ph": pt, "tags": tag_probs}})
        if num_check and tgt.strip() and not re.search(r"[\u3040-\u30ff]", tgt):  # 仅对非日文/未译目标做数字漏译
            miss = [n for n in re.findall(r"\d+(?:\.\d+)?", src) if n not in tgt]
            if miss:
                out.append({"type": "NUM", "id": r[0], "src": src, "tgt": tgt,
                            "evidence": {"missing": miss}})
        if src.strip() and not tgt.strip():
            out.append({"type": "UNT", "id": r[0], "src": src, "tgt": tgt})
        ml = row_maxlen(r)
        if ml and str(ml).isdigit():
            vis = re.sub(r"\{[^}]*\}", "", tgt)
            vis = re.sub(r"<[^>]+>", "", vis)
            if len(vis) > int(ml):
                out.append({"type": "LEN", "id": r[0], "src": src, "tgt": tgt,
                            "evidence": {"max_len": int(ml), "len": len(vis), "raw_len": len(tgt)}})
    return out


def load_tone_json(proj_name):
    pth = find_tone_refs(proj_name)
    if not pth:
        return None
    try:
        return _load_json(pth)
    except Exception:
        return None


def _name_variants(s):
    """把说话人字段/呼称表名归一为可匹配的候选名集合。"""
    out = []
    s = str(s or "").strip()
    if not s:
        return out
    for part in re.split(r"[|｜/、,]", s):
        part = re.sub(r"^\s*(中文|英文|日文|英文名|中文名|名称)\s*[:：]", "", part).strip()
        if not part or part.startswith("$") or re.fullmatch(r"TID_[A-Z0-9_]+", part):
            continue
        out.append(part)
        b = re.sub(r"[（(].*?[)）]", "", part).strip()
        if b and b != part:
            out.append(b)
    return out


def build_tone_index(tone):
    """呼称表索引：角色名/别名 -> 条目（含去括号归一键）。"""
    idx = {}
    if not tone:
        return idx
    for sp in (tone.get("speakers") or []):
        for k in (sp.get("cn"), sp.get("variant"), sp.get("ja")):
            if k and str(k).strip():
                idx.setdefault(str(k).strip(), sp)
                b = re.sub(r"[（(].*?[)）]", "", str(k)).strip()
                if b:
                    idx.setdefault(b, sp)
        for ex in (sp.get("extra") or []):
            k = re.sub(r"[（(].*?[)）]", "", str(ex)).strip()
            if k:
                idx.setdefault(k, sp)
    return idx


def write_tone_index(out_dir, tone, names=None):
    """输出精简呼称索引（供智能体快速查）；names 非空时只写这些说话人。"""
    idx = build_tone_index(tone)
    if names is not None:
        keep = set(names)
        idx = {k: v for k, v in idx.items() if k in keep}
    if not idx:
        return None
    slim = {}
    for name, sp in idx.items():
        slim[name] = {"cn": sp.get("cn", ""), "first_person": sp.get("first_person", ""),
                      "second_person": sp.get("second_person", ""), "honorific": sp.get("honorific", ""),
                      "tone": (sp.get("tone") or "")[:400], "address": sp.get("address") or {}}
    pth = os.path.join(out_dir, "tone_index.json")
    with open(pth, "w", encoding="utf-8") as f:
        json.dump(slim, f, ensure_ascii=False, indent=1)
    return pth


def resolve_speaker(speaker_field, tone_index):
    """据说话人字段在呼称表中找条目；返回 (name, entry) 或 ('', None)。"""
    for nm in _name_variants(speaker_field):
        if nm in (tone_index or {}):
            return nm, tone_index[nm]
    return "", None


def load_speaker_map(proj_name):
    """读取 <项目>/refs/speaker_map.json（按“文件(juduid)×角色码”映射说话人）。"""
    if not proj_name:
        return {}
    for pth in (os.path.join(proj_refs_dir(proj_name), "speaker_map.json"),
                os.path.join(proj_dir(proj_name), "refs", "speaker_map.json")):
        if os.path.exists(pth):
            try:
                d = _load_json(pth)
                return d if isinstance(d, dict) else {}
            except Exception:
                return {}
    return {}


def tone_candidates(rows, tone_index=None, juid=""):
    """语气候选：
    - 能从段落说话人字段匹配到呼称表 -> 绝对语气/称呼判定（附 expected 供人工判准）；
    - 匹配不上 / 无有效说话人 -> 只做【组内一致性】核查。
    分组键 = (文件id, 角色码)，保证跨 job 唯一；两种情况都附带组内敬体/常体统计。"""
    tone_index = tone_index or {}
    groups = {}
    for i, r in enumerate(rows):
        g = speaker_group(row_key(r))
        if g:
            groups.setdefault((juid or "", g), []).append(i)
    out = []
    for (fid, g), idxs in sorted(groups.items()):
        if len(idxs) < 2:
            continue
        spk_raw = ""
        for i in idxs:
            v = (row_note(rows[i]) or {}).get("speaker") or ""
            if v and str(v).strip().lower() not in ("", "none"):
                spk_raw = str(v).strip()
                break
        name, ent = resolve_speaker(spk_raw, tone_index)
        pol = [i for i in idxs if _polite_tail(rows[i][2])]
        n_pol = len(pol)
        rec = {"type": "TONE", "group": g, "file": fid, "speaker": name or spk_raw or g, "n": len(idxs),
               "ids": [rows[i][0] for i in idxs],
               "samples": [rows[i][1] for i in idxs[:4]],
               "register": {"polite": n_pol, "plain": len(idxs) - n_pol}}
        if ent:
            rec["expected"] = {"first_person": ent.get("first_person", ""),
                               "second_person": ent.get("second_person", ""),
                               "honorific": ent.get("honorific", ""),
                               "tone": (ent.get("tone") or "")[:200]}
            rec["consistency_only"] = False
        else:
            rec["consistency_only"] = True
            if spk_raw:
                rec["speaker_unmatched"] = spk_raw
        if 0 < n_pol < len(idxs):
            minority = "敬体" if n_pol < len(idxs) - n_pol else "常体"
            rec["mixed"] = True
            rec["minority"] = minority
            rec["min_ids"] = [rows[i][0] for i in idxs
                              if _polite_tail(rows[i][2]) == (minority == "敬体")]
            rec["note"] = ("同一说话人（组 %s，共 %d 段）内敬体 %d 段 / 常体 %d 段，文体不完全一致；"
                           "请确认是否刻意切换（如对不同对象或称「%s」的少数派）。"
                           % (g, len(idxs), n_pol, len(idxs) - n_pol, minority))
        out.append(rec)
    return out


def load_exclusions(proj_name, src=None, tgt=None):
    """读取项目排除表/正当差异库；返回 (tb_excl, key_excl)。"""
    tb_excl, key_excl = set(), set()
    if not proj_name:
        return tb_excl, key_excl
    base = proj_dir(proj_name)
    index = Path("config/project-index.json")
    if index.is_file() and src and tgt:
        pairs = {lqe_assets.locale(r["pair"]) for r in _load_json(index) if r["project"] == proj_name}
        if pairs != {lqe_assets.locale(src + "__" + tgt)}:
            return tb_excl, key_excl

    def _read(rel):
        try:
            return _load_json(os.path.join(base, rel))
        except Exception:
            return None

    d = _read(os.path.join("tb", "term_exclude.json"))
    if d:
        for e in ((d.get("entries") if isinstance(d, dict) else d) or []):
            tb_excl.add((_norm_text(e.get("tb_src", "")), _norm_text(e.get("tb_tgt", ""))))
    for rel in ("cons/tm_exclude.json", "cons/justified_variants.json"):
        d = _read(rel)
        if not d:
            continue
        for e in ((d.get("entries") if isinstance(d, dict) else d) or []):
            for k in ("src", "tgt", "key"):
                if isinstance(e, dict) and e.get(k):
                    key_excl.add(_norm_text(e[k]))
    return tb_excl, key_excl


_POLITE_RE = re.compile(r"(です(?!って)(?=[。．、，！？…\s]|$|ね|よ|か|し|け|の|わ|な|が|ぞ|ぜ)|でした|(?<![覚済澄冷増ます])ました|(?<![覚済澄冷ます])ます(?!ます)|(?<![覚済澄冷ます])ません|ましょう|ください|でしょうか|ですね|ますね|ますか)")
_PLAIN_END_RE = re.compile(r"(だ|だろ|だろう|する|した|しない|ない|る|た|い)[。！？!?\u3002\uff01\uff1f]?[」』]?$")


def _polite_tail(t):
    """句末（末 12 字符）是否为敬体。仅用于组内一致性比较。"""
    return bool(_POLITE_RE.search((t or "").strip()))


def _write_segmeta(path, seg):
    """每段的翻译/审校时间（只留时间，不留姓名）。"""
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({k: {"at": v.get("at"), "mod_at": v.get("mod_at")}
                       for k, v in (seg or {}).items()}, fh, ensure_ascii=False)
    except Exception as e:
        print("warn: segment_meta 写入失败: %s" % e, file=sys.stderr)


def _read_report_project(report_path):
    """从 LQE 报告「结果总览」读项目名（用于 feedback 归档）。"""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(report_path, data_only=True, read_only=True)
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for i, v in enumerate(row):
                    if v in ("项目", "Project"):
                        for j in range(i + 1, len(row)):
                            if row[j] not in (None, ""):
                                return str(row[j]).strip()
    except Exception as e:
        print("warn: 读取报告项目名失败: %s" % e, file=sys.stderr)
    return ""


def optional_context(fn, empty, *args):
    try:
        return fn(*args)
    except lqe_assets.PhraseError as exc:
        print("warn: optional context %s: %s" % (fn.__name__, exc.status), file=sys.stderr)
        return empty


def segments_meta(ph, puid, juid, chunk=500, cap=20000):
    """每段翻译/修改者与时间（只读）。"""
    out = {}
    i = 0
    prev_first = None
    while i < cap:
        d = ph.get("/projects/%s/jobs/%s/segments?beginIndex=%d&endIndex=%d" % (puid, juid, i, i + chunk))
        segs = (d or {}).get("segments") or []
        n = len(segs)
        # 分页护栏：接口若无视 beginIndex 恒返回全量（首段 id 不变），立即终止，避免空转
        if segs:
            first = segs[0].get("id")
            if prev_first is not None and first == prev_first:
                break
            prev_first = first
        for x in segs:
            cb = x.get("createdBy") or {}
            mb = x.get("modifiedBy") or {}
            out[x.get("id")] = {"by": cb.get("userName") or cb.get("firstName") or "",
                                "mod": mb.get("userName") or mb.get("firstName") or "",
                                "at": x.get("createdAt"), "mod_at": x.get("modifiedAt")}
        if n < chunk:
            break
        i += chunk
    return out


def conversations(ph, juid):
    return ((ph.get("/jobs/%s/conversations" % juid) or {}).get("conversations")) or []


def conversation_candidates(convs, rows):
    """评论 -> 候选（advisory）。"""
    by_id = {x[0]: x for x in rows}
    out = []
    for cv in convs or []:
        sid = ""
        refs = cv.get("references")
        if isinstance(refs, dict):
            sid = refs.get("segmentId") or ""
        elif isinstance(refs, list) and refs:
            r0 = refs[0]
            sid = (r0.get("segmentId") if isinstance(r0, dict) else "") or ""
        texts = [c.get("text") for c in (cv.get("comments") or []) if c.get("text")]
        rec = by_id.get(sid)
        out.append({"type": "COMMENT", "id": sid or (rows[0][0] if rows else ""),
                    "src": rec[1] if rec else "", "tgt": rec[2] if rec else "",
                    "comment": " / ".join(texts)[:300],
                    "author": (cv.get("createdBy") or {}).get("userName", ""),
                    "date": (cv.get("dateCreated") or "")[:10], "advisory": True, "code": "OTH"})
    return out


def tb_term_meta(ph, tb_uids, query, src, tgt):
    """在项目术语库中检索某源词，取术语元数据（createdAt/createdBy/preferred/forbidden…）。"""
    for uid in (tb_uids or []):
        try:
            r = ph._req("POST", "/termBases/%s/search" % uid,
                        {"query": query, "sourceLang": src, "targetLangs": [tgt]})
        except Exception:
            continue
        for res in ((r or {}).get("searchResults") or []):
            terms = (res.get("translationTerms") or []) + ([res.get("sourceTerm")] if res.get("sourceTerm") else [])
            for term in terms:
                if (term.get("text") or "").strip() and (term.get("lang") or "") == tgt:
                    cb = term.get("createdBy") or {}
                    src_t = res.get("sourceTerm") or {}
                    return {"tb": (res.get("termBase") or {}).get("name"),
                            "status": term.get("status"), "preferred": term.get("preferred"),
                            "forbidden": term.get("forbidden"), "note": term.get("note"),
                            "domain": term.get("domain"),
                            "src_createdAt": (src_t.get("createdAt") or "")[:10],
                            "src_createdBy": ((src_t.get("createdBy") or {}).get("userName")
                                              or (src_t.get("createdBy") or {}).get("firstName") or ""),
                            "createdAt": (term.get("createdAt") or "")[:10],
                            "createdBy": cb.get("userName") or cb.get("firstName") or ""}
    return None


QA_CODE_MAP = {
    "NonConformingTerm": "TBL", "Terminology": "TBL", "ForbiddenTerm": "TBL",
    "ExtraNumbersV3": "LOC", "MissingNumbersV3": "LOC", "ExtraNumbers": "LOC", "MissingNumbers": "LOC",
    "LeadingAndTrailingSpaces": "PNC", "TrailingSpace": "PNC", "MultipleSpaces": "PNC",
    "TrailingPunctuation": "PNC", "SpellCheck": "SPL",
    "TranslationLength": "LEN", "AbsoluteTranslationLength": "LEN", "RelativeTranslationLength": "LEN",
    "RepeatedWord": "UID", "RepeatedWords": "UID",
    "Formatting": "PLC", "JoinTags": "PLC", "NestedTags": "PLC", "EmptyPairTags": "PLC",
    "EmptyTagContent": "PLC", "InconsistentTagContent": "PLC", "Malformed": "PLC",
    "EmptyTranslation": "UNT", "TargetSourceIdentical": "UNT",
    "InconsistentTranslation": "INC", "FuzzyInconsistency": "INC",
    "UnresolvedComment": "OTH", "UnresolvedConversation": "OTH",
    "SourceTargetRegexp": "OTH", "CustomQA": "OTH",
}


def fetch_qa_candidates(ph, puid, juid, rows, max_warn=300):
    """Phrase 自带 QA：POST .../qualityAssurances/run -> 候选（仅计算、返回 warnings）。"""
    path = "/projects/%s/jobs/%s/qualityAssurances/run" % (puid, juid)
    try:
        resp = ph._req("POST", path, {"maxQaWarningsCount": int(max_warn)}, version=4)
        if not isinstance(resp, dict):
            raise ValueError("Invalid QA response")
    except (lqe_assets.PhraseError, ValueError) as e:
        return [{"type": "QA_STATUS", "status": "failed", "error": str(e)}]

    by_id = {x[0]: x for x in rows}
    out = []
    skipped = 0
    for sw in (resp.get("segmentWarnings") or []):
        sid = sw.get("segmentId")
        rec = by_id.get(sid)
        for w in (sw.get("warnings") or []):
            if w.get("ignored"):
                skipped += 1
                continue
            t = w.get("type") or "?"
            out.append({"type": "QA", "qa_type": t, "id": sid,
                        "src": rec[1] if rec else "", "tgt": rec[2] if rec else "",
                        "code": QA_CODE_MAP.get(t, ""), "ignored": False,
                        "term": w.get("term") or "",
                        "suggested": [y.get("text") for y in (w.get("suggestedTargetTerms") or [])],
                        "number": w.get("number") or "",
                        "repeated": w.get("repeatedWords") or w.get("word") or ""})
    if skipped:
        print("[qa] 译员已忽略 %d 条（按约定不生成候选）" % skipped)
    return out


def key_kind_register(ktype, kr):
    """按 key 前缀（最长优先）取 {kind, register}；含 _NAME/TITLE 一律视为名称。"""
    u = (ktype or "").upper()
    if not u:
        return ("说明", "常体")
    if "_NAME" in u or "TITLE" in u:
        return ("名称", "\u2014")
    for pfx in sorted([k for k in kr if k != "_default"], key=len, reverse=True):
        if u.startswith(pfx.upper()):
            v = kr[pfx] or {}
            return (v.get("kind", "说明"), v.get("register", "常体"))
    d = kr.get("_default") or {}
    return (d.get("kind", "说明"), d.get("register", "常体"))


def register_candidates(rows, style):
    """文体候选：按 key_type -> 应有文体，检测明显敬体/常体错位（仅句末，且只对“说明”类）。"""
    kr = (style or {}).get("key_register") or {}
    if not kr:
        return []
    out = []
    for r in rows:
        kt = row_keytype(r)
        t = (r[2] or "").strip()
        if not kt or len(t) < 6 or "\n" in t:
            continue
        kind, exp = key_kind_register(kt, kr)
        if kind != "说明" or exp not in ("常体", "敬体"):
            continue
        tail = t[-12:]
        pol = bool(_POLITE_RE.search(t))
        if exp == "常体" and pol:
            out.append({"type": "STYLE", "kind": "register", "id": r[0], "src": r[1], "tgt": r[2],
                        "key_type": kt, "expect": "常体", "code": "GMS"})
        elif exp == "敬体" and (not pol) and _PLAIN_END_RE.search(t):
            out.append({"type": "STYLE", "kind": "register", "id": r[0], "src": r[1], "tgt": r[2],
                        "key_type": kt, "expect": "敬体", "code": "GMS"})
    return out


def register_consistency_candidates(rows, style):
    """同一 key_type 内文体不统一 -> 一条“疑似问题”（advisory）。"""
    kr = (style or {}).get("key_register") or {}
    if not kr:
        return []
    from collections import defaultdict
    g = defaultdict(list)
    for r in rows:
        kt = row_keytype(r)
        t = (r[2] or "").strip()
        if not kt or len(t) < 6 or "\n" in t:
            continue
        kind, exp = key_kind_register(kt, kr)
        if kind != "说明":
            continue
        g[kt].append((r[0], r[1], r[2], bool(_POLITE_RE.search(t))))
    out = []
    for kt, items in g.items():
        if len(items) < 3:
            continue
        n_pol = sum(1 for *_x, p in items if p)
        if n_pol == 0 or n_pol == len(items):
            continue
        minority = "敬体" if n_pol < len(items) - n_pol else "常体"
        ids = [i for i, _s, _t, p in items if (p and minority == "敬体") or ((not p) and minority == "常体")]
        if not ids:
            continue
        maj = "常体" if minority == "敬体" else "敬体"
        if len(ids) == 1:
            _note = "本条为%s，与同 key_type（%s）其余 %d 条（%s）不一致，请确认统一" % (minority, kt, len(items) - 1, maj)
        else:
            _note = "同 key_type（%s）内 %d 条为%s（其余 %d 条为%s），请确认统一" % (kt, len(ids), minority, len(items) - len(ids), maj)
        first = next((it for it in items if it[0] == ids[0]), None)
        rec = {"type": "STYLE", "kind": "register_consistency", "id": ids[0], "ids": ids,
               "key_type": kt, "n": len(items), "minority": minority, "advisory": True, "code": "GMS",
               "note": _note}
        if first:
            rec["src"] = first[1]
            rec["tgt"] = first[2]
        out.append(rec)
    return out


_HIRA_RE = re.compile(r"^[\u3040-\u309f\u30fc\uff70]+$")


def _notation_boundary_ok(a, t):
    """纯平假名词条：要求匹配处前后不是平假名，避免“いま”命中“います”类子串误报。"""
    if not _HIRA_RE.match(a):
        return True
    for m in re.finditer(re.escape(a), t):
        b = t[m.start() - 1] if m.start() > 0 else ""
        e2 = t[m.end()] if m.end() < len(t) else ""
        def _h(x):
            return bool(x) and ("\u3040" <= x <= "\u309f")
        if not _h(b) and not _h(e2):
            return True
    return False


def style_candidates(rows, style):
    """风格指南机械候选：統一表記/統一用語 的“不该用”写法出现在译文中。"""
    if not style:
        return []
    out = []
    for e in (style.get("notation") or []):
        use = (e.get("use") or "").strip()
        for a in (e.get("avoid") or []):
            a = (a or "").strip()
            if len(a) < 2:
                continue
            for r in rows:
                t = r[2] or ""
                if a in t and (not use or use not in t) and _notation_boundary_ok(a, t):
                    out.append({"type": "STYLE", "kind": "notation", "id": r[0], "src": r[1], "tgt": r[2],
                                "use": use, "avoid": a, "code": "GMS"})
    for e in (style.get("terms") or []):
        use = (e.get("use") or "").strip()
        for a in (e.get("avoid") or []):
            a = (a or "").strip()
            if len(a) < 2:
                continue
            for r in rows:
                t = r[2] or ""
                if a in t and (not use or use not in t):
                    out.append({"type": "STYLE", "kind": "term", "id": r[0], "src": r[1], "tgt": r[2],
                                "use": use, "avoid": a, "code": "TBL"})
    return out


def build_candidates(rows, tb_terms=None, recent_pairs=None, src="", tgt="", tone_index=None,
                     proj_name=None, include_all=False, juid="", style=None, tb_misses=None, conflicts=None):
    """汇总各类候选；对每条附带‘仅候选条目’的相邻句窗口；按项目排除表过滤。"""
    idx = {r[0]: i for i, r in enumerate(rows)}
    tb_excl, key_excl = (set(), set()) if include_all else load_exclusions(proj_name, src, tgt)
    cands = []
    if tb_terms:
        for c in (tb_misses if tb_misses is not None else tb_compliance(rows, tb_terms, src, tgt)):
            if (_norm_text(c.get("tb_src", "")), _norm_text(c.get("tb_tgt", ""))) in tb_excl:
                continue
            cands.append(dict(c, type="TB"))
    if recent_pairs:
        for c in (conflicts if conflicts is not None else tm_conflicts(rows, recent_pairs, src, tgt)):
            if _norm_text(c.get("source", "")) in key_excl:
                continue
            cands.append(dict(c, type="TM"))
    for c in consistency_same_src(rows):
        if _norm_text(c.get("src", "")) in key_excl:
            continue
        cands.append(c)
    for c in consistency_same_tgt(rows):
        if _norm_text(c.get("tgt", "")) in key_excl:
            continue
        cands.append(c)
    approved_path = Path(proj_dir(proj_name)) / "feedback/by-pair" / (src + "__" + tgt) / "rejected.json"
    if not include_all and proj_name and approved_path.is_file():
        rejected = {tuple(x) for x in lqe_state.read(approved_path)}
        cands = [c for c in cands if (c.get("code") or {"TM": "INC", "TB": "TBL"}.get(c["type"], ""),
                                      c.get("source", ""), c.get("job_target", c.get("target", "")),
                                      c.get("tb_src", ""), c.get("tb_tgt", "")) not in rejected]
    cands += mech_checks(rows, num_check=True)
    if style:
        cands += style_candidates(rows, style)
        cands += register_candidates(rows, style)
        cands += register_consistency_candidates(rows, style)
    if (tgt or "").lower().startswith("ja"):
        cands += tone_candidates(rows, tone_index=tone_index or {}, juid=juid)
    for c in cands:
        i = idx.get(c.get("id"))
        if i is None and c.get("ids"):
            i = idx.get(c["ids"][0])
        if i is not None:
            b, a = _window(rows, i)
            kt = row_keytype(rows[i])
            nf = row_note(rows[i])
            if kt:
                c.setdefault("key_type", kt)
            if nf.get("speaker"):
                c.setdefault("speaker", nf["speaker"])
            if nf.get("context"):
                c.setdefault("ctx_note", nf["context"])
            if nf.get("tag"):
                c["tag"] = nf["tag"]
            sg = speaker_group(row_key(rows[i]))
            if sg:
                c.setdefault("speaker_group", sg)
            if b:
                c["window_before"] = b
            if a:
                c["window_after"] = a
    return cands


def load_jobmap():
    seed = Path(HERE) / "jobmap.json"
    managed = Path("lqe-work/jobmap.json")
    result = _load_json(seed) if seed.exists() else {}
    if managed.exists():
        result.update(_load_json(managed))
    return result


def write_manifest(out_dir, data):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def safe_name(s, n=60):
    value = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", (s or "").strip())[:n].rstrip(" .")
    if re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", value, re.I):
        value = "_" + value
    return value or "job"


def account_names(path=None):
    raw = _load_json(path) if path and os.path.exists(path) else (_load_json(os.path.join(HERE, "secrets.json")) if os.path.exists(os.path.join(HERE, "secrets.json")) else {})
    accts = raw.get("accounts")
    return [a.get("name") for a in accts if a.get("name")] if isinstance(accts, list) and accts else [None]


def pick_working_account(path=None):
    p = path or os.path.join(HERE, "secrets.json")
    raw = _load_json(p) if os.path.exists(p) else {}
    accts = raw.get("accounts")
    if not (isinstance(accts, list) and accts):
        return None
    for a in accts:
        name = a.get("name")
        if not name:
            continue
        try:
            ph = Phrase(load_creds(path, name)); ph.ensure_auth()
            if ph.mode == "jwt" and ph.jwt:
                print("[account] auto-selected: %s" % name)
                return name
        except Exception as e:
            print("[account] %s 不可用: %s" % (name, str(e)[:80]), file=sys.stderr)
    return None


def pick_account_for(path, explicit, puid, juid, probe_identity=True, clients=None):
    names = [explicit] if explicit else account_names(path)
    for name in names:
        try:
            clients = clients if clients is not None else {}
            if name not in clients:
                clients[name] = Phrase(load_creds(path, name))
            ph = clients[name]
            ph.ensure_auth()
        except lqe_assets.PhraseError as e:
            if e.http_code not in (400, 401, 403):
                raise
            continue
        except SystemExit as e:
            print("[account] %s load ERR: %s" % (name or "default", str(e)[:80]), file=sys.stderr)
            continue
        if probe_identity:
            _, identity_state = lqe_assets.identity(ph)
            if identity_state == "AUTH_INVALID":
                continue
        p = puid
        try:
            if p and juid:
                try:
                    job = ph.project_job(p, juid)
                    p = (job.get("project") or {}).get("uid") or p
                except lqe_assets.PhraseError as exc:
                    if exc.http_code not in (403, 404):
                        raise
                    p = None
            if not p and juid:
                p, _ = ph.find_project_of_job(juid)
            if p and not juid:
                ph.project(p)
            if juid and p and p != puid:
                pathmap = Path("lqe-work/jobmap.json")
                with lqe_state.locked(str(pathmap) + ".lock"):
                    jm = load_jobmap()
                    jm[juid] = p
                    lqe_state.write(pathmap, jm)
        except lqe_assets.PhraseError as exc:
            if exc.http_code not in (401, 403, 404):
                raise
            continue
        print("[account] 选用: %s" % (name or "default"))
        return ph, p
    return None, None


def main(argv=None, skipped=None):
    ap = argparse.ArgumentParser(description="Phrase TMS → LQE 输入（只读）")
    ap.add_argument("cmd", choices=["probe", "projects", "pull", "inspect", "accounts", "report", "finish-all", "feedback"])
    ap.add_argument("--isolated", action="store_true", help="Use a per-run review handle")
    ap.add_argument("--secrets", default=None)
    ap.add_argument("--skill-dir", default=os.environ.get("LQE_SKILL_DIR", ""),
                    help="技能根目录（默认=本技能目录）；可用 LQE_SKILL_DIR 覆盖")
    ap.add_argument("--account", default=None, help="多账号时选哪个（可省略，自动选可访问的账号）")
    ap.add_argument("--name", default=None)
    ap.add_argument("--project", default=None, help="projectUid（inspect/pull 用；不填则自动定位）")
    ap.add_argument("--job", default=None, nargs="+", help="jobUid 或 Phrase job 链接（可多个）")
    ap.add_argument("--out", default=None, help="输出目录；不填则自动为 lqe-work/<projectUid>_<src>__<tgt>")
    ap.add_argument("--report-dir", default=None,
                    help="finish-all 输出报告目录；默认按项目名写入 <项目名>/lqe/")
    ap.add_argument("--asset-mode", choices=["auto", "local", "search", "full"], default="auto",
                    help="auto: small batches use partial search, limited roles use local memory; full: sync permitted assets")
    ap.add_argument("--tm-refresh", action="store_true",
                    help="忽略在线查询缓存，强制重新按句查询 TM")
    ap.add_argument("--tm-local", action="store_true",
                    help="复用本地 <项目>/tm/<src>__<tgt>.tmx 作为基准（默认在线导出 TM 并做时间戳切分）")
    ap.add_argument("--refresh-tb", action="store_true",
                    help="强制重新拉取术语库；默认复用 <项目名>/tb/ 缓存（需要更新时再用）")
    ap.add_argument("--include-all", action="store_true",
                    help="忽略项目排除表/正当差异库，输出全部候选")
    ap.add_argument("--tm-stale-days", type=float, default=None,
                    help="TM 缓存条目过期天数（默认 3，可用 LQE_TM_STALE_DAYS 覆盖）；到期才重查")
    ap.add_argument("--keep-work", action="store_true",
                    help="finish-all 后保留 lqe-work 中转目录（便于快速重出报告）")
    ap.add_argument("--report", default=None, help="feedback 用：人工复核后的 LQE 报告 xlsx（路径或文件名）")
    ap.add_argument("--project-name", default=None, help="feedback 用：归档到的项目名（不填则从报告「结果总览」读取）")
    args = ap.parse_args(argv)
    if not args.skill_dir:
        args.skill_dir = os.path.dirname(HERE)

    if args.cmd == "accounts":
        path = args.secrets or os.path.join(HERE, "secrets.json")
        raw = _load_json(path) if os.path.exists(path) else {}
        accs = raw.get("accounts")
        if isinstance(accs, list) and accs:
            print("default:", raw.get("default") or accs[0].get("name"))
            for a in accs:
                print("  ", a.get("name"), "| token", "已设置" if a.get("token") else "未设置",
                      "|", a.get("platform_base_url", DEFAULT_PLATFORM))
        else:
            print("单账号模式（token %s）" % ("已设置" if raw.get("token") else "未设置"))
        return

    explicit = args.account or os.environ.get("PHRASE_ACCOUNT")
    if args.cmd == "pull":
        if not args.job:
            sys.exit("pull 需要 --job jobUid|jobUrl")
        juid = job_uid_from(args.job[0])
        p0 = args.project or load_jobmap().get(juid)
        ph, puid = pick_account_for(args.secrets, explicit, p0, juid, args.asset_mode != "local")
        if ph is None:
            sys.exit("没有可用账号能访问该项目（检查 token/权限）")
    elif args.cmd in ("report", "finish-all", "feedback"):
        ph = None
    else:
        ph = Phrase(load_creds(args.secrets, explicit or pick_working_account(args.secrets)))

    if args.cmd == "probe":
        ph.ensure_auth()
        profile, state = lqe_assets.identity(ph)
        print("account=%s profile=%s role=%s" % (ph.creds_account, state, (profile.get("user") or {}).get("role", "UNKNOWN")))
    elif args.cmd == "projects":
        for x in _content(ph.projects(args.name, 50)):
            print(x.get("uid"), "|", x.get("name"))
    elif args.cmd == "inspect":
        if not args.project:
            sys.exit("inspect 需要 --project <projectUid>")
        print("project:", json.dumps(ph.project(args.project), ensure_ascii=False)[:400])
        for label, fn in [("termBases", ph.project_term_bases), ("transMemories", ph.project_tms)]:
            try:
                print(label, "->", json.dumps(fn(args.project), ensure_ascii=False)[:400])
            except SystemExit as e:
                print(label, "-> ERR", e)
    elif args.cmd == "pull":
        j = ph.project_job(puid, juid)
        proj = j.get("project") or {}
        src, tgt = j.get("sourceLang") or "", j.get("targetLang") or ""
        pname = proj.get("name") or j.get("projectName") or ""
        xml_bytes, _ct, rows = ph.read_bilingual(juid, project_uid=puid)
        save_bilingual_cache(pname, src, tgt, juid, job_version_key(j), xml_bytes)
        if not any((r[2] or "").strip() for r in rows):
            sys.exit("该 job 没有译文（target 全空），LQE 无意义，已跳过。")
        out_dir = args.out or os.path.join("lqe-work", "%s_%s__%s" % (puid, src or "src", tgt or "tgt"))
        os.makedirs(out_dir, exist_ok=True)
        assets = lqe_assets.retrieve(ph, puid, pname, src, tgt, [r[1] for r in rows], args)
        tb_terms, tb_meta = assets.terms, assets.term_bases
        hist, recent = split_for_job(assets.hits, j.get("dateCreated"))
        tmx_text = _tmx_text(src, tgt, hist)
        tbmiss = tb_compliance(rows, tb_terms, src, tgt)
        if tbmiss:
            with open(os.path.join(out_dir, "tb_misses.json"), "w", encoding="utf-8") as fh:
                json.dump(tbmiss, fh, ensure_ascii=False, indent=2)
            print("[tb] 术语使用检查：%d 条疑似未使用术语 -> tb_misses.json" % len(tbmiss))
        refname = reference_scope(puid, pname, src, tgt)
        _tone = load_tone_json(refname)
        _tidx = build_tone_index(_tone)
        _style = load_style_json(refname)
        _c = build_candidates(rows, tb_terms, recent, src, tgt, tone_index=_tidx, proj_name=refname,
                              include_all=bool(getattr(args, "include_all", False)), juid=juid, style=_style, tb_misses=tbmiss)
        if _c:
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, "candidates.json"), "w", encoding="utf-8") as fh:
                json.dump(_c, fh, ensure_ascii=False, indent=2)
            _by = {}
            for _x in _c:
                _by[_x["type"]] = _by.get(_x["type"], 0) + 1
            print("[cand] 候选 %d 条 %s -> candidates.json" % (len(_c), _by))
        tone_src = find_tone_refs(refname)
        tone_dst = None
        if tone_src:
            os.makedirs(out_dir, exist_ok=True)
            shutil.copy2(tone_src, os.path.join(out_dir, "tone_ref.json"))
            tone_dst = "tone_ref.json"
        if _tone:
            os.makedirs(out_dir, exist_ok=True)
            _names = {x.get("speaker") for x in (_c or []) if x.get("speaker")}
            _n = write_tone_index(out_dir, _tone, _names or None)
            if _n:
                print("[tone] 呼称索引 %d 人 -> tone_index.json" % len(_names))
        _style = load_style_json(refname)
        _style_dst = None
        if _style:
            os.makedirs(out_dir, exist_ok=True)
            shutil.copy2(find_style_refs(refname), os.path.join(out_dir, "style_ref.json"))
            _style_dst = "style_ref.json"
        _notes_src = find_editor_notes(refname)
        _notes_dst = None
        if _notes_src:
            os.makedirs(out_dir, exist_ok=True)
            shutil.copy2(_notes_src, os.path.join(out_dir, "editor_notes.md"))
            _notes_dst = "editor_notes.md"
            print("[notes] 评审记忆（自然语言）已注入 editor_notes.md")
        _seg = optional_context(segments_meta, {}, ph, puid, juid)
        if _seg:
            _write_segmeta(os.path.join(out_dir, "segment_meta.json"), _seg)
        _conv = optional_context(conversations, [], ph, juid)
        _qa = fetch_qa_candidates(ph, puid, juid, rows)
        if _conv:
            with open(os.path.join(out_dir, "conversations.json"), "w", encoding="utf-8") as fh:
                json.dump(_conv, fh, ensure_ascii=False, indent=2)
        if _qa or _conv:
            _c = (_c or []) + _qa + conversation_candidates(_conv, rows)
            with open(os.path.join(out_dir, "candidates.json"), "w", encoding="utf-8") as fh:
                json.dump(_c, fh, ensure_ascii=False, indent=2)
        mark_escalations(_c, load_lqe_stats(refname, src, tgt))
        lqe_state.write(Path(out_dir) / "candidates.json", _c or [])
        write_outputs(rows, out_dir, pname, src, tgt, tb_terms, tmx_text=tmx_text, tone_table_path=tone_dst,
                      style_table_path=_style_dst, seg_meta=_seg, editor_notes_path=_notes_dst)
        write_manifest(out_dir, {"fetched_at": datetime.datetime.now(CN_TZ).isoformat(),
                                 "account": ph.creds_account, "project": {"uid": puid, "name": pname},
                                 "job": {"uid": juid, "source_lang": src, "target_lang": tgt},
                                 "term_bases": tb_meta, "tb_pairs": len(tb_terms), "segments": len(rows),
                                 "asset_use": assets.manifest, "bilingual_sha256": hashlib.sha256(xml_bytes).hexdigest()})
        print("segments:", len(rows), "| out:", out_dir)
    elif args.cmd == "report":
        plan = os.path.join(args.skill_dir, "scripts", "lqe_run.py")
        if not os.path.exists(plan):
            sys.exit("找不到技能脚本: %s（用 --skill-dir 或环境变量 LQE_SKILL_DIR 指定 lqe-agent 目录）" % plan)
        if not args.job:
            sys.exit("report 需要 --job（可多个链接）")
        resolved = []
        clients = {}
        locators = {}
        for link in args.job:
            kind, uid, hint = parse_locator(link)
            if kind == "project":
                ph0, _ = pick_account_for(args.secrets, explicit, uid, None, clients=clients)
                if not ph0:
                    raise ValueError("Project inaccessible: " + uid)
                for job in ph0.pages("/projects/%s/jobs" % uid, version=2):
                    locators[job["uid"]] = uid
            else:
                for job_uid in (uid if kind == "joined" else (uid,)):
                    locators[job_uid] = hint or args.project or locators.get(job_uid)
        mapping = load_jobmap()
        for juid, hint in locators.items():
            link = juid
            ph2, puid2 = pick_account_for(args.secrets, explicit, hint or mapping.get(juid), juid, args.asset_mode != "local", clients)
            if ph2 is None:
                if skipped is not None:
                    skipped.append({"job": juid, "reason": "inaccessible"})
                print("跳过（无可用账号/无权访问）: %s" % link, file=sys.stderr)
                continue
            j = ph2.project_job(puid2, juid)
            proj = j.get("project") or {}
            if not (proj.get("name") and j.get("sourceLang")):
                proj = {**ph2.project(puid2), **{k: v for k, v in proj.items() if v}}
            if not (j.get("sourceLang") or proj.get("sourceLang")) or not j.get("targetLang"):
                raise ValueError("Job has no source or target locale: " + juid)
            resolved.append(dict(ph=ph2, puid=puid2, juid=juid, src=j.get("sourceLang") or proj["sourceLang"],
                                 tgt=j.get("targetLang") or "", fname=j.get("filename") or juid,
                                 pname=proj.get("name") or j.get("projectName") or "",
                                 created=j.get("dateCreated"), ver=job_version_key(j)))
        groups = {}
        for it in resolved:
            groups.setdefault((it["puid"], it["src"], it["tgt"], it["ph"].creds_account), []).append(it)
        done = []
        for (gpuid, gsrc, gtgt, account), items in groups.items():
            gdir = os.path.join("lqe-work", "%s_%s__%s" % (gpuid, gsrc or "src", gtgt or "tgt"))
            os.makedirs(gdir, exist_ok=True)
            pre = []
            want = set()
            from concurrent.futures import ThreadPoolExecutor

            def _fetch_job(it2):
                xml_bytes, _, rows = it2["ph"].read_bilingual(it2["juid"], project_uid=gpuid)
                it2["bilingual_sha256"] = hashlib.sha256(xml_bytes).hexdigest()
                save_bilingual_cache(it2.get("pname"), it2.get("src"), it2.get("tgt"), it2["juid"],
                                     it2.get("ver") or "", xml_bytes)
                return rows

            workers = min(8, len(items), max(1, int(os.getenv("LQE_DL_WORKERS", "4"))))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                parsed = list(pool.map(_fetch_job, items))
            for it, rows in zip(items, parsed):
                jdir = os.path.join(gdir, "%s_%s" % (safe_name(it["fname"]), it["juid"]))
                try:
                    os.mkdir(jdir)
                except FileExistsError:
                    jdir = tempfile.mkdtemp(prefix=Path(jdir).name + "_", dir=gdir)
                pre.append((it, jdir, rows))
                for r in rows:
                    if r[1] and r[1].strip():
                        want.add(r[1].strip())
            assets = lqe_assets.retrieve(items[0]["ph"], gpuid, items[0]["pname"], gsrc, gtgt, sorted(want), args)
            tb_terms, tb_meta = assets.terms, assets.term_bases
            refname = reference_scope(gpuid, items[0]["pname"], gsrc, gtgt)
            style_json = load_style_json(refname)
            tone_src = find_tone_refs(refname)
            tone_json = load_tone_json(refname)
            _pref = {}
            try:
                _pre_rows = {it["juid"]: rows for it, _d, rows in pre}
                _pfw = int(os.environ.get("LQE_PREFETCH_WORKERS", "4"))

                def _prefetch(it2):
                    _r = _pre_rows.get(it2["juid"]) or []
                    return (it2["juid"], optional_context(segments_meta, {}, it2["ph"], gpuid, it2["juid"]),
                            optional_context(conversations, [], it2["ph"], it2["juid"]),
                            fetch_qa_candidates(it2["ph"], gpuid, it2["juid"], _r))

                _tp = time.time()
                with ThreadPoolExecutor(max_workers=max(1, _pfw)) as _pex:
                    for _j, _s, _cv, _qa0 in _pex.map(_prefetch, items):
                        _pref[_j] = {"seg": _s, "conv": _cv, "qa": _qa0}
                print("  [pre] 段元数据/评论/QA 预取完成：%d 个 job（%.0fs，并发 %d）"
                      % (len(_pref), time.time() - _tp, _pfw))
            except Exception as _e:
                print("warn: 预取失败，回退为逐个拉取: %s" % _e, file=sys.stderr)
                _pref = {}
            tone_index = build_tone_index(tone_json)
            if tone_src:
                print("  [tone] 呼称表: %s（说话人索引 %d）" % (tone_src, len(tone_index)))
            for it, jdir, rows in pre:
                if not any((r[2] or "").strip() for r in rows):
                    if skipped is not None:
                        skipped.append({"job": it["juid"], "reason": "no_translation"})
                    print("  [skip] %s 无译文，不生成 LQE" % it["fname"], file=sys.stderr)
                    continue
                hist, recent = split_for_job(assets.hits, it.get("created"))
                tmx_text = _tmx_text(gsrc, gtgt, hist)
                os.makedirs(jdir, exist_ok=True)
                tbmiss = tb_compliance(rows, tb_terms, gsrc, gtgt)
                if tbmiss:
                    os.makedirs(jdir, exist_ok=True)
                    tbp = os.path.join(jdir, "tb_misses.json")
                    with open(tbp, "w", encoding="utf-8") as fh:
                        json.dump(tbmiss, fh, ensure_ascii=False, indent=2)
                    print("  [tb] 术语使用检查：源文命中术语但译文未使用的有 %d 条 -> %s" % (len(tbmiss), tbp))
                    for c in tbmiss[:5]:
                        print("        %s | %s | 源术语=%s → 应作 %s" % (c["id"][-10:], c["source"][:22], c["tb_src"][:18], c["tb_tgt"][:22]))
                cf = tm_conflicts(rows, recent, gsrc, gtgt)
                if cf:
                    os.makedirs(jdir, exist_ok=True)
                    cp = os.path.join(jdir, "tm_conflicts.json")
                    with open(cp, "w", encoding="utf-8") as fh:
                        json.dump(cf, fh, ensure_ascii=False, indent=2)
                    print("  [tm] 在线一致性比对：与较新 TM 记忆译法不同的有 %d 条 -> %s" % (len(cf), cp))
                    for c in cf[:5]:
                        print("        %s | %s | job=%s | TM=%s (%s)"
                              % (c["id"], c["source"][:24], c["job_target"][:24], c["tm_target"][:24], c["tm_date"]))
                cand = build_candidates(rows, tb_terms, recent, gsrc, gtgt,
                                        tone_index=tone_index, proj_name=refname,
                                        include_all=bool(getattr(args, "include_all", False)), juid=it["juid"],
                                        style=style_json, tb_misses=tbmiss, conflicts=cf)
                if cand:
                    os.makedirs(jdir, exist_ok=True)
                    by = {}
                    for c in cand:
                        by[c["type"]] = by.get(c["type"], 0) + 1
                    print("  [cand] 候选 %d 条 %s -> candidates.json" % (len(cand), by))
                tone_dst = None
                if tone_src:
                    os.makedirs(jdir, exist_ok=True)
                    try:
                        shutil.copy2(tone_src, os.path.join(jdir, "tone_ref.json"))
                        tone_dst = "tone_ref.json"
                    except Exception as e:
                        print("warn: 呼称表复制失败: %s" % e, file=sys.stderr)
                _p = _pref.get(it["juid"]) or {}
                _seg = _p.get("seg")
                if _seg is None:
                    _seg = optional_context(segments_meta, {}, it["ph"], gpuid, it["juid"])
                if _seg:
                    _write_segmeta(os.path.join(jdir, "segment_meta.json"), _seg)
                _conv = _p.get("conv")
                if _conv is None:
                    _conv = optional_context(conversations, [], it["ph"], it["juid"])
                _qa = _p.get("qa")
                if _qa is None:
                    _qa = fetch_qa_candidates(it["ph"], gpuid, it["juid"], rows)
                if _conv:
                    with open(os.path.join(jdir, "conversations.json"), "w", encoding="utf-8") as fh:
                        json.dump(_conv, fh, ensure_ascii=False, indent=2)
                    print("  [comment] 评论 %d 条" % len(_conv))
                if _qa or _conv:
                    cand = (cand or []) + _qa + conversation_candidates(_conv, rows)
                mark_escalations(cand, load_lqe_stats(refname, gsrc, gtgt))
                if cand:
                    with open(os.path.join(jdir, "candidates.json"), "w", encoding="utf-8") as fh:
                        json.dump(cand, fh, ensure_ascii=False, indent=2)
                if _qa or _conv:
                    print("  [qa] QA 候选 %d 条" % len(_qa))
                if tone_json:
                    try:
                        _names = {x.get("speaker") for x in (cand or []) if x.get("speaker")}
                        write_tone_index(jdir, tone_json, _names or None)
                    except Exception as _e:
                        print("warn: 呼称索引写出失败: %s" % _e, file=sys.stderr)
                _style_dst = None
                if style_json:
                    try:
                        shutil.copy2(find_style_refs(refname), os.path.join(jdir, "style_ref.json"))
                        _style_dst = "style_ref.json"
                    except Exception as _e:
                        print("warn: 风格指南写出失败: %s" % _e, file=sys.stderr)
                _notes_dst = None
                try:
                    _notes_src = find_editor_notes(refname)
                    if _notes_src:
                        shutil.copy2(_notes_src, os.path.join(jdir, "editor_notes.md"))
                        _notes_dst = "editor_notes.md"
                except Exception as _e:
                    print("warn: 评审记忆写出失败: %s" % _e, file=sys.stderr)
                write_outputs(rows, jdir, it["pname"], gsrc, gtgt, tb_terms, tmx_text=tmx_text,
                              tone_table_path=tone_dst, style_table_path=_style_dst, seg_meta=_seg, editor_notes_path=_notes_dst)
                write_manifest(jdir, {"fetched_at": datetime.datetime.now(CN_TZ).isoformat(),
                                      "account": it["ph"].creds_account,
                                      "project": {"uid": gpuid, "name": it["pname"]},
                                      "job": {"uid": it["juid"], "filename": it["fname"],
                                              "source_lang": gsrc, "target_lang": gtgt},
                                      "term_bases": tb_meta, "tb_pairs": len(tb_terms), "segments": len(rows),
                                      "asset_use": assets.manifest, "bilingual_sha256": it["bilingual_sha256"]})
                cfgpath = Path(jdir) / "project.json"
                profile = lqe_assets.project_profile(gpuid, it["pname"], gsrc, gtgt)
                if profile:
                    cfg = lqe_state.read(cfgpath)
                    cfg["_migration"] = profile.get("_migration", {})
                    lqe_state.write(cfgpath, cfg)
                subprocess.check_call([sys.executable, plan, "plan", "--config", os.path.join(jdir, "project.json"),
                                       "--input", os.path.join(jdir, "bilingual.xlsx"), "--workdir", os.path.join(jdir, "run")])
                if not args.isolated:
                    lqe_state.pending(_PENDING, add=[jdir])
                done.append(jdir)
                print("  [job] %s | %s→%s | %d 段 -> %s" % (it["fname"], gsrc, gtgt, len(rows), jdir))
        os.makedirs("lqe-work", exist_ok=True)
        print("已拉取 %d 个 job，待审校。" % len(done))
        return done
    elif args.cmd == "feedback":
        rp = args.report
        if not rp:
            sys.exit("feedback 需要 --report <人工复核后的报告.xlsx>")
        if not os.path.exists(rp):
            rr = os.path.basename(rp)
            found = [os.path.join(r, rr) for r, _, files in os.walk(PROJ_ROOT) if rr in files]
            if len(found) != 1:
                sys.exit("报告文件名没有唯一匹配，请指定完整路径: %s" % rr)
            rp = found[0]
        pname = args.project_name or _read_report_project(rp)
        if not pname:
            sys.exit("无法从报告确定项目名，请用 --project-name 指定")
        ts2 = datetime.datetime.now(CN_TZ).strftime("%Y%m%d%H%M%S%f")
        fbdir = os.path.join(proj_dir(pname), "feedback")
        os.makedirs(fbdir, exist_ok=True)
        arch = os.path.join(fbdir, "%s__%s" % (ts2, os.path.basename(rp)))
        shutil.copyfile(rp, arch)
        fb = os.path.join(args.skill_dir, "scripts", "lqe_feedback.py")
        subprocess.check_call([sys.executable, fb, "--report", arch,
                               "--out", os.path.join(fbdir, "metrics_%s.json" % ts2),
                               "--golden", os.path.join(fbdir, "golden.jsonl"),
                               "--project-dir", proj_dir(pname)])
        print("[feedback] 归档 -> %s" % arch)
        print("[feedback] 指标/金标准/排除表 -> %s" % fbdir)
    elif args.cmd == "finish-all":
        plan = os.path.join(args.skill_dir, "scripts", "lqe_run.py")
        if not os.path.exists(plan):
            sys.exit("找不到技能脚本: %s" % plan)
        ts = datetime.datetime.now(CN_TZ).strftime("%y%m%d%H%M")
        jobs = []
        if os.path.exists(_PENDING):
            try:
                jobs = [d for d in _load_json(_PENDING) if os.path.exists(os.path.join(d, "manifest.json"))]
            except Exception:
                jobs = []
        n = 0
        failed = []
        for root in jobs:
            if not os.path.exists(os.path.join(root, "run", "findings.json")):
                print("skip(无 findings): %s" % root, file=sys.stderr)
                continue
            try:
                _fj = _load_json(os.path.join(root, "run", "findings.json"))
            except Exception:
                _fj = {}
            if not (isinstance(_fj, dict) and _fj.get("_review")):
                print("warn: findings.json 缺少 _review 声明（LLM 语义审校未注明）: %s" % root, file=sys.stderr)
            man = _load_json(os.path.join(root, "manifest.json"))
            _fin = [sys.executable, plan, "finish", "--config", os.path.join(root, "project.json"),
                    "--workdir", os.path.join(root, "run")]
            _candp = os.path.join(root, "candidates.json")
            if os.path.exists(_candp):
                _fin += ["--candidates", _candp]
            _segm = os.path.join(root, "segment_meta.json")
            if os.path.exists(_segm):
                _fin += ["--segmeta", _segm]
            result = subprocess.run(_fin)
            if result.returncode:
                failed.append(root)
                continue
            jb = man.get("job", {})
            jobname = safe_name(os.path.splitext(jb.get("filename") or jb.get("uid") or "job")[0], 80)
            pname = (man.get("project") or {}).get("name")
            outdir = args.report_dir or (os.path.join(proj_dir(pname), "lqe") if pname else "LQE报告")
            os.makedirs(outdir, exist_ok=True)
            out = os.path.join(outdir, "LQE_%s_%s-%s_%s.xlsx" % (jobname, jb.get("source_lang") or "src",
                                                                 jb.get("target_lang") or "tgt", ts))
            with lqe_state.locked(Path(outdir) / ".archive.lock"):
                if os.path.exists(out):
                    sub = tempfile.mkdtemp(prefix="round-", dir=outdir)
                    out = os.path.join(sub, os.path.basename(out))
                lqe_state.atomic_bytes(out, (Path(root) / "run/report.xlsx").read_bytes())
            lqe_state.pending(_PENDING, remove=[root])
            print("report -> %s" % out)
            n += 1
            if not getattr(args, "keep_work", False):
                gdir = os.path.dirname(root)
                shutil.rmtree(root, ignore_errors=True)
                try:
                    os.rmdir(gdir)
                except OSError:
                    pass
        if failed:
            raise SystemExit("Generated %d reports; retained failed jobs: %s" % (n, ", ".join(failed)))
        print("生成 %d 份报告 -> %s%s"
              % (n, args.report_dir if args.report_dir else "各项目 lqe/ 目录",
                 "（中转保留）" if getattr(args, "keep_work", False) else "（中转文件已清理）"))


if __name__ == "__main__":
    main()
