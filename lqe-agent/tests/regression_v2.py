"""Offline entry-point and workbook regressions. Run from an extracted or restored project."""
import argparse
from contextlib import redirect_stdout, redirect_stderr
from io import BytesIO, StringIO
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from pathlib import Path
VENDOR = Path(__file__).resolve().parents[1] / "vendor"
sys.path.insert(0, str(VENDOR))
os.environ["PYTHONPATH"] = str(VENDOR) + os.pathsep + os.environ.get("PYTHONPATH", "")
import openpyxl

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import lqe_assets as assets
import lqe_benchmark as bench
import lqe_state as state
import phrase_client as pc


def xml_signature(report):
    # Include every worksheet, XML style component, data validation, formula, pane and relationship.
    parts = {}
    with ZipFile(report) as z:
        for n in sorted(z.namelist()):
            if n.startswith("docProps/"):
                continue
            body = z.read(n)
            if n.startswith("xl/worksheets/"):
                body = re.sub(rb">20\d\d-\d\d-\d\d \d\d:\d\d:\d\d<", b">[generated]<", body)
            parts[n] = hashlib.sha256(body).hexdigest()
    return parts


def cli(source, args, success=True):
    r = subprocess.run([sys.executable, str(source / "lqe_run.py"), *map(str, args)], text=True, capture_output=True)
    if (r.returncode == 0) != success:
        raise AssertionError(r.stdout + r.stderr)
    return r


def fixture(root, scripts, lang, candidates, upgraded=True):
    root.mkdir(parents=True)
    cfg, inp, run = root / "cfg.json", root / "source.json", root / "run"
    state.write(cfg, {"project": "Demo", "src_lang": lang, "tgt_lang": "ru", "threshold": 99})
    state.write(inp, [{"id": "x:1", "source": "Open door", "target": "Дверь"},
                      {"id": "x:2", "source": "Open door", "target": "Дверь"}])
    args = ["--config", cfg, "--workdir", run]
    cli(scripts, ["plan", "--input", inp, *args])
    ids = ["x:1", "x:2"]
    if upgraded:
        state.write(root / "ids.json", ids)
        cli(scripts, ["record-review", "--ids-file", root / "ids.json",
                      "--batch-sha256", state.fingerprint(run / "batch.json"), *args])
    state.write(run / "findings.json", {"_review": {"mode": "llm-full-semantic", "segments": 2,
                "total": 2, "coverage": ids, "checked": ["OMS"], "editor_notes": "n/a", "at": "fixture"},
                "findings": [{"id": ids[0], "errors": [{"type": "OMS", "severity": "MIN",
                             "note": "Action omitted.", "suggestion": "Открыть дверь"}]}]})
    opt = []
    if candidates:
        state.write(root / "cand.json", [{"type": "QA", "id": "x:1", "qa_type": "SpellCheck", "code": "SPL"}])
        opt = ["--candidates", root / "cand.json"]
    cli(scripts, ["finish", *args, *opt])
    return run


def tmx(target="Первый"):
    return ('<tmx version="1.4"><header/><body><tu><tuv xml:lang="en"><seg>Door</seg></tuv>'
            '<tuv xml:lang="ru"><seg>' + target + '</seg></tuv></tu></body></tmx>').encode()


class FakePhrase:
    tms = "https://fixture.invalid/web/api2/v1"
    creds_account = "test"
    def __init__(self, role="LINGUIST"):
        self.role = role
        self.asset_grants = []
        self.calls = []
        self.listing = {"tm": [{"uid": "m", "sourceLang": "en", "targetLangs": ["ru"]}], "tb": []}
        self.data = tmx()
        self.response = {"searchResults": []}
        self.search_failure = None
    def get(self, path):
        self.calls.append(("GET", path))
        if "whoAmI" in path:
            return {"user": {"uid": "u", "role": self.role}, "organization": {"uid": "o"}}
        if path == "/projects/p/transMemories":
            return self.listing["tm"]
        if path == "/projects/p/termBases":
            return self.listing["tb"]
        return {}
    def _req(self, method, path, body=None, **kw):
        self.calls.append((method, path))
        if "export?" in path:
            if isinstance(self.data, BaseException):
                raise self.data
            Path(kw["sink"]).write_bytes(self.data)
            return len(self.data)
        if self.search_failure:
            raise self.search_failure
        return self.response


class Regression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cwd = Path.cwd()
        os.chdir(self.root)
        self.args = argparse.Namespace(asset_mode="auto", tm_local=False, tm_refresh=False, refresh_tb=False, tm_stale_days=3)
    def tearDown(self):
        os.chdir(self.cwd)
        self.temp.cleanup()
    def get_assets(self, ph, texts=("Door",)):
        return assets.retrieve(ph, "p", "Demo", "en", "ru", texts, self.args)
    def test_template_and_generated_legacy_reports(self):
        variant = "v1-workbook-baseline.json" if openpyxl.LXML else "v1-workbook-stdlib.json"
        baseline = state.read(ROOT / "tests" / variant)
        self.assertEqual(state.fingerprint(ROOT / "templates/scorecard_template.xlsx"), baseline["template"])
        for lang in ("en", "zh_cn"):
            for c in (False, True):
                k = f"{lang}-{int(c)}"
                run = fixture(self.root / k, SCRIPTS, lang, c)
                self.assertEqual(xml_signature(run / "report.xlsx"), baseline[k], k)
    def test_local_mode_no_asset_requests(self):
        self.args.asset_mode = "local"
        ph = FakePhrase()
        self.assertFalse(self.get_assets(ph).terms)
        self.assertEqual(ph.calls, [])
    def test_linguist_default_only_identity(self):
        ph = FakePhrase()
        self.get_assets(ph)
        self.assertEqual(ph.calls, [("GET", "/auth/whoAmI")])
    def test_search_empty_cache_and_user_scope(self):
        self.args.asset_mode = "search"
        ph = FakePhrase()
        self.get_assets(ph)
        r = self.get_assets(ph)
        self.assertEqual(next(e["queries"] for e in r.evidence if "queries" in e), {"CACHED_EMPTY": 1})
        ph.identity = ({"user": {"uid":"new","role":"LINGUIST"},"organization":{"uid":"o"}}, "ALLOWED")
        self.get_assets(ph)
        self.assertEqual(sum(m=="POST" for m,p in ph.calls), 2)
        self.assertFalse(any("/export?" in p for _,p in ph.calls))
    def test_denial_short_circuits_each_asset(self):
        self.args.asset_mode = "search"
        ph = FakePhrase()
        ph.search_failure = assets.PhraseError(403, "/search")
        self.get_assets(ph, ("Door", "Gate"))
        result = self.get_assets(ph)
        self.assertEqual(sum(m == "POST" for m, _ in ph.calls), 1)
        self.assertIn("DENIED_CACHED", str(result.evidence))
    def test_server_failure_is_not_empty_or_persisted(self):
        self.args.asset_mode = "search"
        ph = FakePhrase()
        for code, status in [(500,"FAILED"), (404,"NOT_FOUND"), (429,"RATE_LIMITED")]:
            ph.search_failure = assets.PhraseError(code, "/search")
            self.assertIn(status, str(self.get_assets(ph).evidence))
        ph.search_failure = None
        ph.response = {"wrong": []}
        self.assertIn("INVALID_RESPONSE", str(self.get_assets(ph).evidence))
        ph.response = {"searchResults": []}
        self.assertIn("LIVE_EMPTY", str(self.get_assets(ph).evidence))
    def test_small_auto_does_not_start_initial_export(self):
        ph = FakePhrase("PROJECT_MANAGER")
        ph.listing["tm"][0]["userAllowedOperations"] = ["EXPORT"]
        self.get_assets(ph)
        self.assertFalse(any("export?" in p for _,p in ph.calls))
        self.assertTrue(any(p.endswith("/search") for _,p in ph.calls))

    def test_full_tm_without_permissions_field_verifies_export(self):
        self.args.asset_mode = "full"
        ph = FakePhrase("PROJECT_MANAGER")
        first = self.get_assets(ph)
        self.assertEqual(first.hits["Door"][0][0], "Первый")
        self.assertEqual(next(e for e in first.evidence if e.get("uid") == "m")["export_status"], "ALLOWED")
        mirror = next(self.root.rglob("mirror.json"))
        original = state.read(mirror)

        ph.data = assets.PhraseError(403, "/export")
        denied = next(e for e in self.get_assets(ph).evidence if e.get("uid") == "m")
        self.assertEqual((denied["mode"], denied["export_status"], denied["search_status"]), ("SEARCH", "DENIED", "ALLOWED"))
        self.assertEqual(state.read(mirror), original)
        cached = next(e for e in self.get_assets(ph).evidence if e.get("uid") == "m")
        self.assertEqual(cached["export_status"], "DENIED_CACHED")
        self.assertEqual(sum("/export?" in path for _, path in ph.calls), 2)

    def test_tm_export_probe_requires_full_mode_and_omitted_permissions(self):
        for mode, role, operations in (("auto", "PROJECT_MANAGER", None), ("full", "LINGUIST", None),
                                       ("full", "PROJECT_MANAGER", []), ("full", "PROJECT_MANAGER", ["EDIT"])):
            with self.subTest(mode=mode, role=role, operations=operations):
                self.args.asset_mode = mode
                ph = FakePhrase(role)
                if operations is not None:
                    ph.listing["tm"][0]["userAllowedOperations"] = operations
                self.get_assets(ph, tuple(f"Text {i}" for i in range(50)))
                self.assertFalse(any("/export?" in path for _, path in ph.calls))

    def test_snapshot_reuse_change_and_failed_refresh(self):
        self.args.asset_mode = "full"
        ph = FakePhrase("PROJECT_MANAGER")
        ph.listing["tm"][0]["userAllowedOperations"] = ["EXPORT"]
        first = self.get_assets(ph)
        self.assertEqual(first.hits["Door"][0][0], "Первый")
        self.assertIn("CACHED_MIRROR", str(self.get_assets(ph).evidence))
        mirror = next(self.root.rglob("mirror.json"))
        initial = state.read(mirror)
        self.args.tm_refresh = True
        ph.data = tmx("Второй")
        self.get_assets(ph)
        changed = state.read(mirror)
        self.assertEqual(initial["sha256"], changed["baseline"])
        self.assertNotEqual(initial["sha256"], changed["sha256"])
        ph.data = b"<html>login</html>"
        self.assertIn("INVALID_RESPONSE", str(self.get_assets(ph).evidence))
        self.assertEqual(state.read(mirror), changed)
        self.assertEqual(len(list(mirror.parent.glob("*.tmx"))), 2)
    def test_mixed_asset_permissions_and_exact_locale(self):
        self.args.asset_mode = "full"
        ph = FakePhrase("PROJECT_MANAGER")
        ph.listing["tb"] = [{"uid":"t", "langs":["en","ru"]}]
        ph.listing["tm"][0]["userAllowedOperations"] = ["EXPORT"]
        ph.response = {"searchResults":[{"sourceTerm":{"text":"Door","lang":"en"},
                     "translationTerms":[{"text":"Дверь","lang":"ru"},{"text":"Bad","lang":"ru_BY"}]}]}
        out = self.get_assets(ph)
        self.assertEqual([x["target"] for x in out.terms], ["Дверь"])
        self.assertTrue({"FULL", "SEARCH"} <= {e.get("mode") for e in out.evidence})
    def test_tbx_same_base_languages(self):
        p = self.root / "pair.tbx"
        p.write_text('<martif><text><body><termEntry><langSet xml:lang="zh-CN"><tig><term>门</term></tig></langSet>'
                     '<langSet xml:lang="zh-TW"><tig><term>門</term></tig></langSet></termEntry></body></text></martif>')
        self.assertEqual(list(assets.rows_from_export(p, "tb", "zh_cn", "zh_tw")), [("门", "門", "")])
    def test_review_rejects_missing_foreign_and_changed_batch(self):
        run = fixture(self.root / "r", SCRIPTS, "en", False)
        f = state.read(run / "findings.json")
        f["findings"][0]["id"] = "foreign:1"
        with self.assertRaises(ValueError):
            state.validate_review(run, f)
        f["findings"] = []
        f["_review"]["coverage"] = ["x:1","x:1"]
        with self.assertRaises(ValueError):
            state.validate_review(run, f)
        f["_review"]["coverage"] = ["x:1","x:2"]
        state.start_review(run)
        with self.assertRaises(ValueError):
            state.validate_review(run, f)
        with self.assertRaises(ValueError):
            state.record_review(run, "old-hash", ["x:1"])
        stamp = state.fingerprint(run / "batch.json")
        for i in ["x:2", "x:1", "x:1"]:
            state.record_review(run, stamp, [i])
        state.validate_review(run, f)
        with (run / "batch.json").open("a") as fh:
            fh.write(" ")
        with self.assertRaises(ValueError):
            state.validate_review(run, f)
    def test_alias_ids_ignored_feedback_replay(self):
        d = self.root / "r"
        run = fixture(d, SCRIPTS, "en", False)
        f = state.read(run / "findings.json")
        f["findings"][0]["id"] = "x:2"
        f["findings"][0]["errors"][0]["type"] = "TONE"
        state.write(run / "findings.json", f)
        cand = d / "cand.json"
        state.write(cand,[{"type":"TB","id":"x:1","tb_src":"Door","tb_tgt":"Дверь","ignored":True}])
        args = ["--config",d / "cfg.json","--workdir",run]
        cli(SCRIPTS, ["finish",*args,"--candidates",cand])
        scored = state.read(run / "scored.json")
        self.assertEqual([(x["id"],x["type"],x["src"]) for x in scored["findings"]], [("x:2","GMS","Open door")])
        report = run / "report.xlsx"
        wb = openpyxl.load_workbook(report)
        self.assertNotIn("TB", [x[0].value for x in wb["Candidates"]])
        wb["Issues"]["O2"] = "Accept"
        wb.save(report)
        wb.close()
        for _ in range(2):
            cli(SCRIPTS, ["feedback",*args,"--project-dir",d/"project"])
        records = (run/"golden.jsonl").read_text().splitlines()
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0])["id"], "x:2")
        stats = state.read(d/"project/feedback/by-pair/en__ru/lqe_stats.json")
        self.assertEqual(stats["codes"]["GMS"]["accepted"], 1)
    def test_markup_denominator_and_alt_trans(self):
        xml = b'<xliff><file><body><trans-unit id="1"><source>Select <ph id="3"/>!</source><target/><alt-trans><target>Other</target></alt-trans></trans-unit></body></file></xliff>'
        row = pc.parse_mxliff(xml)[0]
        self.assertIn('id="3"', row[1])
        self.assertEqual(row[2], "")
        cfg, inp = self.root/"cfg", self.root/"source.json"
        state.write(cfg, {"src_lang":"en","tgt_lang":"ru"})
        state.write(inp,[{"id":"a","source":"Select <b>OK</b>.","target":"Хорошо."}])
        cli(SCRIPTS,["plan","--config",cfg,"--input",inp,"--workdir","run"])
        batch = state.read("run/batch.json")
        self.assertEqual(batch["stats"]["total_src_len"],len("Select OK."))
        self.assertEqual(batch["items"][0]["src"],"Select <b>OK</b>.")
    def test_queue_preserves_unrelated_and_no_self_generated_tm(self):
        state.pending("queue", add=["old","new","old"])
        state.pending("queue", remove=["new"])
        self.assertEqual(state.read("queue"), ["old"])
        pc.write_outputs([("a","Source","Target","","",{},"","")],"job","Demo","en","ru")
        self.assertNotIn("<tu>", Path("job/tm.tmx").read_text())
    def test_legacy_findings_replay(self):
        d = self.root / "r"
        run = fixture(d, SCRIPTS, "en", False)
        raw = state.read(run/"findings.json")["findings"]
        raw[0]["errors"][0]["type"] = "TONE"
        state.write(d/"old.json",raw)
        subprocess.run([sys.executable,str(SCRIPTS/"lqe_score.py"),"--config",str(d/"cfg.json"),
                        "--batch",str(run/"batch.json"),"--findings",str(d/"old.json"),"--out",str(d/"scored")],capture_output=True,check=True)
        self.assertEqual(state.read(d/"scored")["summary"]["weighted_penalty"],2.0)
    def test_http_refresh_rebuilds_header_403_once(self):
        ph = pc.Phrase({"base_url":pc.DEFAULT_TMS,"platform_base_url":pc.DEFAULT_PLATFORM})
        ph.mode, ph.jwt, ph.token = "jwt", "old", "test"
        requests = []
        class Response(BytesIO):
            headers = {}
        def send(req, timeout):
            requests.append(req.get_header("Authorization"))
            if len(requests) == 1:
                raise HTTPError(req.full_url,401,"denied",{},None)
            return Response(b'{"ok": true}')
        with patch.object(pc,"_MIN_INTERVAL",0), patch.object(pc._transport,"open",side_effect=send), patch.object(ph,"_exchange_jwt",return_value="new"):
            self.assertTrue(ph.get("/projects")["ok"])
        self.assertEqual(requests, ["Bearer old","Bearer new"])
        with patch.object(pc._transport,"open",side_effect=HTTPError(ph.tms,403,"denied",{},None)) as mock:
            with self.assertRaises(assets.PhraseError):
                ph.tm_search("m","en","ru","Door")
            self.assertEqual(mock.call_count,1)
        self.assertFalse(pc._is_readonly_request("POST",ph.tms + "/projects/p/jobs/j/qualityAssurances/run/ignore"))
    def test_phrase_report_roundtrip_and_revised_input(self):
        class Job(FakePhrase):
            def project_job(self, project, uid):
                return {"project":{"uid":"p","name":"Demo"}, "sourceLang":"en","targetLang":"ru","filename":"UI.xlsx"}
            def read_bilingual(self, uid, project_uid):
                data = ('<xliff><file><body><trans-unit id="demo:1"><source>Door</source><target>'
                        + self.translation + '</target></trans-unit></body></file></xliff>').encode()
                return data, "text/xml", pc.parse_mxliff(data)
            def _req(self, method, path, body=None, **kw):
                if path.endswith("qualityAssurances/run"):
                    return {"segmentWarnings":[]}
                return super()._req(method,path,body,**kw)
        ph = Job()
        def command(args):
            with patch.object(sys,"argv",["lqe-phrase",*args]), patch.object(pc,"pick_account_for",return_value=(ph,"p")), redirect_stdout(StringIO()):
                pc.main()
        ph.translation = "Дверь"
        args = ["report","--job","samplejob","--asset-mode","local","--skill-dir",str(SCRIPTS.parent)]
        command(args)
        first = Path(state.read(pc._PENDING)[0])
        old_hash = state.read(first/"manifest.json")["bilingual_sha256"]
        ph.translation = "Ворота"
        command(args)
        pending = state.read(pc._PENDING)
        self.assertEqual(len(pending),2)
        second = Path(pending[1])
        self.assertNotEqual(old_hash, state.read(second/"manifest.json")["bilingual_sha256"])
        run = first/"run"
        stamp = state.fingerprint(run/"batch.json")
        state.record_review(run,stamp,["demo:1"])
        state.write(run/"findings.json", {"findings":[],"_review":{"coverage":["demo:1"],"segments":1,"total":1,
                    "mode":"llm-full-semantic","checked":["MTR"],"at":"fixture","editor_notes":"n/a"}})
        command(["finish-all","--keep-work","--skill-dir",str(SCRIPTS.parent)])
        self.assertEqual(state.read(pc._PENDING), [str(second)])
        self.assertEqual(len(list(Path("phrase-lqe-projects").rglob("LQE_*.xlsx"))),1)
        self.assertTrue(first.is_dir())

    def test_authorized_local_lookup_index_and_project_isolation(self):
        folder = self.root/"profile"
        folder.mkdir()
        lookup = folder/"en__ru.lookup.json"
        state.write(lookup,{"keys":{"Door":{"hits":[["Дверь",0,"historical"]]}, "Unrelated":{"hits":[["Нет",0,"historical"]]}}})
        cfg = folder/"config.json"
        state.write(cfg,{"src_lang":"en","tgt_lang":"ru","_migration":{"project_uids":["p"],"tm_lookup":str(lookup)}})
        state.write("config/project-index.json",[{"project":"Demo","pair":"en__ru","config":str(cfg)}])
        self.args.asset_mode = "local"
        ph = FakePhrase()
        out = self.get_assets(ph)
        self.assertEqual(set(out.hits),{"Door"})
        self.assertEqual(out.hits["Door"][0][0],"Дверь")
        self.assertFalse(assets.retrieve(ph,"other","Demo","en","ru",["Door"],self.args).hits)
        self.assertFalse(assets.retrieve(ph,"p","Demo","en","de",["Door"],self.args).hits)
        self.assertFalse(ph.calls)

    def test_multifile_repeated_ids_keep_both_contexts(self):
        state.write("cfg",{"src_lang":"en","tgt_lang":"ru","columns":{"source":"English","target":"Russian","id":"UKEY"}})
        for f in ("a.json","b.json"):
            state.write(f,[{"UKEY":"1","English":"Play","Russian":"Играть","Key":f}])
        cli(SCRIPTS,["plan","--config","cfg","--input","a.json","b.json","--workdir","run"])
        batch = state.read("run/batch.json")
        self.assertEqual(batch["stats"]["records"], 2)
        self.assertEqual(len(state.batch_index(batch)), 2)
        self.assertEqual([r["original_id"] for r in state.read("run/source-id-map.json")],["1","1"])

    def test_benchmark_duplicate_fp_missed_and_clean_controls(self):
        scope = dict(project="demo",src_lang="en",tgt_lang="ru",dataset_revision="1")
        err = dict(category="OMS",severity="MIN")
        gold = dict(scope,human_adjudicated=True,segments=[{"id":"a","errors":[dict(err,issue_id=x) for x in ("I","II")]},{"id":"b","errors":[]}])
        run = dict(scope,human_aligned=True,segments=[{"id":"a","errors":[dict(err,matches_gold="II")]*2},{"id":"b","errors":[]}])
        result = bench.evaluate(gold,run)["metrics"]
        self.assertEqual([result[x] for x in ("tp","fp","fn","f1")], [1,1,1,.5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
