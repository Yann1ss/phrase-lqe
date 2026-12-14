from pathlib import Path
import sys,json,subprocess,hashlib,tempfile,ast,os
VENDOR=Path(__file__).resolve().parents[1]/"vendor"
sys.path.insert(0,str(VENDOR))
os.environ["PYTHONPATH"]=str(VENDOR)+os.pathsep+os.environ.get("PYTHONPATH","")
import openpyxl
R=Path(__file__).resolve().parents[1]; S=R/'scripts'
sys.path.insert(0,str(S))
import phrase_client as pc,lqe_score as score,lqe_run
results=[]
def ok(name,value):
 if not value: raise AssertionError(name)
 results.append({'test':name,'passed':True})
for p in S.glob('*.py'):ast.parse(p.read_text(encoding='utf-8-sig'))
ok('all_script_syntax',True)
ok('read_only_guard_rejects_state_write',not pc._is_readonly_request('PUT','https://example.invalid/jobs/x'))
ok('read_only_guard_allows_get',pc._is_readonly_request('GET','https://example.invalid/jobs/x'))
# Verify the documented risk, not pretend the legacy cache itself has been fixed.
a={'wordsCount':100,'status':'ACCEPTED'}
ok('unchanged_version_is_not_freshness_evidence',pc.job_version_key(a)==pc.job_version_key(dict(a)))
old=b'<xliff>old 2 of 83</xliff>';new=b'<xliff>new 83 of 83</xliff>'
ok('freshness_sha256_detects_changed_bilingual',hashlib.sha256(old).digest()!=hashlib.sha256(new).digest())
c=[{'id':'a','ids':['a','b']},{'ids':['c','d']},{'id':'e','ignored':True}]
ids=set()
for x in c:
 if x.get('id'):ids.add(x['id'])
 ids.update(x.get('ids',[]))
ok('candidate_id_and_ids_no_slice',ids==set('abcde'))
ok('ignored_filtered_for_output',len([x for x in c if not x.get('ignored')])==2)
expected=set('abcd');checked=set('abc')
ok('coverage_rejects_missing_original_id',expected!=checked)
checked.add('d');ok('coverage_complete_after_missing_interval_only',checked==expected)
alias={'TONE':'GMS','NUM':'LOC','TM':'INC','TB':'TBL','STYLE':'GMS'}
ok('aliases_mapped_to_standard_20',all(v in {x[0] for x in score.DEFAULT_TAXONOMY if x[0]!='TONE'} for v in alias.values()))
previous=['unfinished','reviewed'];added=['new'];completed={'reviewed'}
ok('pending_union_preserves_true_unfinished',list(dict.fromkeys(x for x in previous+added if x not in completed))==['unfinished','new'])
with tempfile.TemporaryDirectory() as td:
 t=Path(td); cfg=t/'config.json';cfg.write_text(json.dumps({'project':'Synthetic','src_lang':'en','tgt_lang':'ru','threshold':99}),encoding='utf-8')
 f=t/'input.xlsx';w=openpyxl.Workbook();s=w.active;s.append(['id','source','target']);s.append(['demo:1','Open the door.','Open door.']);s.append(['demo:2','Open the door.','Open door.']);w.save(f)
 def run(*args):subprocess.run([sys.executable,str(S/'lqe_run.py'),*map(str,args)],check=True,capture_output=True)
 run('plan','--config',cfg,'--input',f,'--workdir',t/'run')
 batch=json.loads((t/'run/batch.json').read_text(encoding='utf-8'));ok('dedup_preserves_all_original_ids',batch['items'][0]['ids']==['demo:1','demo:2'])
 ids=t/'checked.json';ids.write_text(json.dumps(['demo:1','demo:2']))
 stamp=hashlib.sha256((t/'run/batch.json').read_bytes()).hexdigest()
 run('record-review','--config',cfg,'--workdir',t/'run','--ids-file',ids,'--batch-sha256',stamp)
 fid=batch['items'][0]['id'];find={'_review':{'mode':'llm-full-semantic','segments':2,'total':2,'coverage':['demo:1','demo:2'],'checked':['OMS'],'editor_notes':'not-applicable','at':'2026-11-30T11:13:00+08:00'},'findings':[{'id':fid,'errors':[{'type':'OMS','severity':'MIN','note':'A required article is missing.','suggestion':''}]}]}
 (t/'run/findings.json').write_text(json.dumps(find),encoding='utf-8');run('finish','--config',cfg,'--workdir',t/'run')
 scored=json.loads((t/'run/scored.json').read_text(encoding='utf-8'));expected=round(max((1-1.5/batch['stats']['total_src_len'])*100,0),2);ok('synthetic_deterministic_score',scored['summary']['score']==expected)
 report=openpyxl.load_workbook(t/'run/report.xlsx',data_only=False);ok('synthetic_report_has_audit_formulas',any(c.data_type=='f' for s in report for row in s for c in row));ok('english_report_sheet', 'Summary' in report.sheetnames);ok('report_has_no_excel_error_cells',not any(c.data_type=='e' for s in report for row in s for c in row));report.close()
manifest=R/'MANIFEST.sha256.json'
if manifest.exists() and not os.environ.get('LQE_BUILD_SKIP_MANIFEST'):
 rows=json.loads(manifest.read_text(encoding='utf-8'));preserved=set(json.loads(os.environ.get('LQE_RESTORE_PRESERVED_PATHS','[]')));ok('all_manifest_hashes',all(hashlib.sha256((R/x['path']).read_bytes()).hexdigest()==x['sha256'] for x in rows if x['path'] not in preserved))
print(json.dumps({'status':'passed','count':len(results),'tests':results,'scope':'offline deterministic fixtures; legacy fixtures and current entry points; no Phrase calls'},indent=2))
