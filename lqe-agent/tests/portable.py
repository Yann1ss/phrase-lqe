"""Portable runtime, request isolation, recursion and workbook contract regressions."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from phrase_stub import Handler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vendor"), str(ROOT / "scripts")]
import lqe
import lqe_state as state
import phrase_client as pc
import lqe_assets
from openpyxl import load_workbook


class Portable(unittest.TestCase):
    def test_iterative_xml_and_local_context(self):
        depth = 2500
        xml = ('<xliff><group><context-group><context context-type="x-key">outer</context></context-group>'
               '<trans-unit id="1"><source>x<g a="v">' + '<g>' * depth + 'text' + '</g>' * depth +
               '</g>!</source><target>ok</target><context-group><context context-type="x-key">inner</context>'
               '</context-group></trans-unit><trans-unit id="2"><source>B</source><target>OK</target>'
               '</trans-unit></group></xliff>')
        a, b = pc.parse_mxliff(xml)
        self.assertEqual(a[1], 'x<g a="v">' + '<g>'*depth + 'text' + '</g>'*depth + '</g>!')
        self.assertEqual((a[4], b[4]), ('inner','outer'))
        flat = '<xliff>' + ''.join('<trans-unit id="%d"><source>S</source><target>T</target></trans-unit>' % i for i in range(20000)) + '</xliff>'
        self.assertEqual(len(pc.parse_mxliff(flat)), 20000)

    def test_pagination_auth_and_cooldown_bound(self):
        ph = pc.Phrase(dict(token_type="api-token", token="dummy", base_url=pc.DEFAULT_TMS, platform_base_url=pc.DEFAULT_PLATFORM))
        page = {"content": [{"uid":"one"}], "totalPages": 500}
        with patch.object(ph, "_req", return_value=page) as mock:
            with self.assertRaisesRegex(ValueError, "repeated page"):
                list(ph.pages("/projects"))
            self.assertEqual(mock.call_count,2)
        with patch.object(ph, "_req", side_effect=lqe_assets.PhraseError(429, "/projects")) as mock:
            with self.assertRaises(lqe_assets.PhraseError):
                ph.find_project_of_job("j")
            self.assertEqual(mock.call_count,1)
        import time
        with patch.object(pc, "_next_call", time.monotonic()+100000), patch.object(pc.time,"sleep") as sleep:
            with self.assertRaisesRegex(lqe_assets.PhraseError,"COOLDOWN"):
                with pc._open(pc.urllib.request.Request(pc.DEFAULT_TMS),3):
                    self.fail("Unexpected request")
            sleep.assert_not_called()
        for value in ("inf","NaN","invalid"):
            self.assertEqual(pc.retry_delay(value, 0),1)

    def test_links(self):
        base="https://cloud.memsource.com"
        for suffix, wanted in [("/web/editor/j",("job","j",None)),("/web/job/translate/j?x=1",("job","j",None)),
              ("/web/editor?job=j",("job","j",None)),("/web/editor/job/j",("job","j",None)),
              ("/web/job/one-two-one/translate",("joined",("one","two"),None)),("/web/api2/v1/projects/p/jobs/j",("job","j","p")),
              ("/web/project2/show/p",("project","p","p"))]:
            self.assertEqual(pc.parse_locator(base+suffix),wanted)
        for link in (base+"/login",base+"/web/job/",base+"/web/editor?job=a&job=b","https://example.invalid/web/job/j"):
            with self.assertRaises(ValueError):
                pc.parse_locator(link)

    def test_literal_cells_and_template_formulas(self):
        from openpyxl import Workbook
        import lqe_report
        with tempfile.TemporaryDirectory() as tmp:
            rows=[("i","=1+2","#N/A","","",{},"","")]
            pc.write_outputs(rows,tmp,"Demo","en","ru")
            book=load_workbook(Path(tmp)/"bilingual.xlsx",data_only=False)
            self.assertEqual([(book.active[pos].value, book.active[pos].data_type) for pos in ("C2","D2")],
                            [("=1+2","s"),("#N/A","s")])
            book.close()
            wb=Workbook()
            for i, value in enumerate(("=1+2","#N/A"),1):
                self.assertEqual(lqe_report.cell(wb.active,i,1,value).data_type,"s")
            self.assertEqual(lqe_report.cell(wb.active,3,1,"=SUM(A1:A2)",formula=True).data_type,"f")

    @unittest.skipUnless(shutil.which("soffice"), "LibreOffice unavailable")
    def test_workbook_recalculates_edited_penalty(self):
        from regression_v2 import fixture
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = fixture(root / "fixture", ROOT / "scripts", "en", False)
            source = run / "report.xlsx"
            book = load_workbook(source)
            ws = book["Summary"]
            issue = next(c.row for c in ws["A"] if c.value == "Omission")
            total = next(c.row for c in ws["A"] if c.value == "Total")
            self.assertEqual(ws[f"D{issue}"].value, 1)
            scores = {}
            for penalty in (1, 4):
                ws["K3"] = penalty
                saved = root / ("penalty%d.xlsx" % penalty)
                book.save(saved)
                target = root / "recalculated"
                target.mkdir(exist_ok=True)
                subprocess.run([shutil.which("soffice"), "--headless", "--convert-to", "xlsx",
                    "--outdir", str(target), str(saved)], check=True, capture_output=True, timeout=60)
                recalculated = load_workbook(target / saved.name, data_only=True)
                sheet = recalculated["Summary"]
                scores[penalty] = [sheet[f"G{issue}"].value, sheet[f"H{issue}"].value, sheet[f"H{total}"].value]
                recalculated.close()
            book.close()
            self.assertEqual(scores, {1:[1,1.5,1.5], 4:[4,6,6]})

    def test_portable_job_project_resume_and_delivery(self):
        with tempfile.TemporaryDirectory() as td:
            temp=Path(td)
            root=temp/"含 空格"/"lqe-agent"
            # Keep outputs outside the release tree. Use the same bundled dependencies as a new install.
            shutil.copytree(ROOT,root,ignore=shutil.ignore_patterns("__pycache__","lqe-work","phrase.local.json"))
            server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                url="http://127.0.0.1:%d" % server.server_port
                state.write(root/"phrase.local.json",dict(token="local-fixture",token_type="api-token",
                            base_url=url+"/web/api2/v1",platform_base_url=url))
                env=dict(os.environ,LQE_MIN_INTERVAL="0",PYTHONDONTWRITEBYTECODE="1",PYTHONPATH="")
                for key in list(env):
                    if key.startswith("PHRASE_"):
                        del env[key]
                def run(*args,success=True):
                    p=subprocess.run([sys.executable,str(root/"lqe.py"),*map(str,args)],cwd=temp,env=env,
                                     text=True,encoding="utf-8",capture_output=True,timeout=45)
                    self.assertEqual(p.returncode==0,success,p.stdout+p.stderr)
                    return json.loads(p.stdout.splitlines()[-1]) if success else p.stderr
                jobs=run("https://cloud.memsource.com/web/project2/show/projectExample")["jobs"]
                self.assertEqual(len(jobs),3)
                job=next(j for j in jobs if j["packet_count"]==2)
                jobdir=Path(job["job_dir"])
                def answer(job):
                    packet=state.read(job["next_packet"])
                    return {"packet":packet["packet"],"batch_sha256":packet["batch_sha256"],
                        "checked_ids":[i for item in packet["items"] for i in item["ids"]],
                        "checked":["MTR","OMS"],"findings":[]}
                answer1=answer(job)
                answer1["findings"]=[{"id":"seg-1","errors":[{"type":"MTR","severity":"MAJ",
                    "note":"The target reverses the prohibition.","suggestion":"Не открывайте ворота."}]}]
                file=temp/"review one.json"
                state.write(file,dict(answer1,checked_ids=answer1["checked_ids"][:-1]))
                self.assertIn("Coverage mismatch",run("submit",jobdir,file,success=False))
                state.write(file,dict(answer1,batch_sha256="wrong"))
                self.assertIn("batch_sha256",run("submit",jobdir,file,success=False))
                state.write(file,answer1)
                second=run("submit",jobdir,file)
                self.assertEqual(run("status",jobdir),second)
                self.assertEqual(run("submit",jobdir,file),second)
                state.write(file,dict(answer1,checked=["SPL"]))
                self.assertIn("different accepted review",run("submit",jobdir,file,success=False))
                state.write(file,answer(second))
                with ThreadPoolExecutor(max_workers=2) as pool:
                    receipts=list(pool.map(lambda _:run("submit",jobdir,file),range(2)))
                self.assertEqual(receipts[0],receipts[1])
                result=receipts[0]
                self.assertEqual(result,run("status",jobdir))
                self.assertEqual(result["state"],"complete")
                path=Path(result["report"])
                self.assertRegex(path.name,r"^LQE_Large_en-ru_\d{10}\.xlsx$")
                self.assertEqual(list((root/"phrase-lqe-projects").rglob("LQE_*.xlsx")),[path])
                self.assertFalse((root/"lqe-work/_pending.json").exists())
                for j in jobs:
                    if j["job_dir"]!=job["job_dir"]:
                        self.assertEqual(run("status",j["job_dir"])["state"],"needs_review")
                wb=load_workbook(path,data_only=False)
                self.assertTrue(wb.calculation.fullCalcOnLoad)
                ws=wb["Summary"]
                self.assertGreaterEqual(sum(c.data_type=="f" for row in ws for c in row),48)
                self.assertTrue(wb["Issues"].data_validations.dataValidation)
                wb.close()
                # A new link request fetches fresh input and can create its own review.
                joined=run("https://cloud.memsource.com/web/job/jobLarge-jobOther/translate")["jobs"]
                self.assertEqual(len(joined),2)
                fresh=joined[0]
                self.assertNotEqual(fresh["job_dir"],str(jobdir))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(3)


if __name__=="__main__":
    unittest.main(verbosity=2)
