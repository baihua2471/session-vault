import importlib.util,tempfile,sqlite3,json,argparse,contextlib
import io,zipfile,os
from pathlib import Path
from unittest import mock
from types import SimpleNamespace
spec=importlib.util.spec_from_file_location('sv',str(Path(__file__).with_name('session_vault.py')));sv=importlib.util.module_from_spec(spec);spec.loader.exec_module(sv)

def read_manifest(folder):
 folder=Path(folder)
 if (folder/'manifest.json.zip').is_file():
  with zipfile.ZipFile(folder/'manifest.json.zip') as archive:return json.loads(archive.read('manifest.json'))
 return json.loads((folder/'manifest.json').read_bytes())

def raw_manifest_bytes(folder):
 folder=Path(folder)
 if (folder/'manifest.json.zip').is_file():
  with zipfile.ZipFile(folder/'manifest.json.zip') as archive:return archive.read('manifest.json')
 return (folder/'manifest.json').read_bytes()

def test_manifest_bytes(manifest):
 return json.dumps(manifest,ensure_ascii=False,sort_keys=True,indent=2).encode('utf-8')

def write_test_snapshot(vault,host,snapshot_id,created,manifest,compressed=False):
 folder=Path(vault)/'snapshots'/host/snapshot_id;folder.mkdir(parents=True)
 manifest=dict(manifest);manifest.setdefault('created',created)
 raw=test_manifest_bytes(manifest)
 if compressed:
  with zipfile.ZipFile(folder/'manifest.json.zip','w',compression=zipfile.ZIP_DEFLATED) as archive:archive.writestr('manifest.json',raw)
 else:(folder/'manifest.json').write_bytes(raw)
 return folder,raw

def legacy_put(vault,data):
 digest=sv.sha(data);path=Path(vault)/'objects'/digest[:2]/digest;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data);return digest

# Newly stored content is a single-member DEFLATE ZIP while the digest stays
# the SHA-256 of the original, uncompressed bytes.
with tempfile.TemporaryDirectory() as tmp:
 vault=Path(tmp)/'vault';payload=(b'session-vault repetitive fixture\n'*8192)+bytes(range(256));digest=sv.sha(payload)
 legacy_path=vault/'objects'/digest[:2]/digest;legacy_path.parent.mkdir(parents=True,exist_ok=True);legacy_path.write_bytes(payload)
 with mock.patch.object(sv,'zip_member',return_value=b'broken zip archive'):
  try:sv.put(vault,payload)
  except ValueError:pass
  else:raise AssertionError('put must reject an unverified ZIP before removing the matching legacy object')
 assert legacy_path.is_file() and legacy_path.read_bytes()==payload,'failed ZIP verification must preserve the matching legacy object'
 assert sv.put(vault,payload)==digest,'valid legacy raw data should migrate to the ZIP representation'
 archive_path=vault/'objects'/digest[:2]/(digest+'.zip')
 assert archive_path.is_file(),f'new object was not written as ZIP: {archive_path}'
 assert not legacy_path.exists(),'identical legacy raw data should be removed after ZIP verification'
 with zipfile.ZipFile(archive_path) as archive:
  assert archive.namelist()==[digest],archive.namelist()
  assert archive.getinfo(digest).compress_type==zipfile.ZIP_DEFLATED
  assert archive.read(digest)==payload
 assert sv.get(vault,digest)==payload
 assert sv.put(vault,payload)==digest,'identical content must keep the same content address'
 assert list((vault/'objects'/digest[:2]).iterdir())==[archive_path],'deduplicated writes must not create a second object'

# A legacy raw file whose name claims the requested hash but whose actual
# contents differ is retained for diagnosis while the verified ZIP is written.
with tempfile.TemporaryDirectory() as tmp:
 vault=Path(tmp)/'vault';payload=b'correct content';digest=sv.sha(payload);legacy_path=vault/'objects'/digest[:2]/digest;legacy_path.parent.mkdir(parents=True,exist_ok=True)
 mismatched_legacy=b'legacy bytes do not match their hash';legacy_path.write_bytes(mismatched_legacy)
 assert sv.put(vault,payload)==digest
 assert legacy_path.is_file() and legacy_path.read_bytes()==mismatched_legacy,'mismatched legacy raw data must be kept intact'
 assert sv.get(vault,digest)==payload,'the new verified ZIP must remain readable'

# Legacy raw objects and compressed objects can be read side by side. The
# uncompressed manifest itself is also still a supported legacy format.
with tempfile.TemporaryDirectory() as tmp:
 vault=Path(tmp)/'vault';vault.mkdir();old_data=b'{"type":"message","content":"legacy"}\n';new_data=b'{"type":"message","content":"compressed"}\n'
 old_hash=legacy_put(vault,old_data);new_hash=sv.put(vault,new_data)
 manifest={'version':1,'host':'mixed','created':1,'sources':[],'sessions':[{'provider':'claude','id':'old','title':'legacy session','files':[{'path':'old.jsonl','hash':old_hash}]},{'provider':'claude','id':'new','title':'compressed session','files':[{'path':'new.jsonl','hash':new_hash}]}],'native_databases':[],'profile_files':[],'extras':[],'warnings':[]}
 snapshot,_=write_test_snapshot(vault,'mixed','mixed-fixture',1,manifest,compressed=False)
 report=sv.verify_snapshot(vault,snapshot)
 assert report['complete'] and report['restorable'] and report['session_count']==2,report
 assert sv.get(vault,old_hash)==old_data and sv.get(vault,new_hash)==new_data
 assert not (snapshot/'manifest.json.zip').exists(),'legacy snapshots retain their original manifest file'

# A broken newest ZIP object must be rejected and latest must fall back to the
# older verified legacy snapshot.
with tempfile.TemporaryDirectory() as tmp:
 vault=Path(tmp)/'vault';vault.mkdir();old_data=b'{"type":"message","content":"good old snapshot"}\n';old_hash=legacy_put(vault,old_data)
 old_manifest={'version':1,'host':'fallback','created':10,'sources':[],'sessions':[{'provider':'claude','id':'old','title':'older verified snapshot','files':[{'path':'old.jsonl','hash':old_hash}]}],'native_databases':[],'profile_files':[],'extras':[],'warnings':[]}
 older,_=write_test_snapshot(vault,'fallback','older',10,old_manifest)
 new_data=b'{"type":"message","content":"newest but corrupt"}\n';new_hash=sv.sha(new_data);new_obj=vault/'objects'/new_hash[:2]/(new_hash+'.zip');new_obj.parent.mkdir(parents=True,exist_ok=True);new_obj.write_bytes(b'broken zip archive')
 newest_manifest={'version':1,'host':'fallback','created':20,'sources':[],'sessions':[{'provider':'claude','id':'new','title':'corrupted newest snapshot','files':[{'path':'new.jsonl','hash':new_hash}]}],'native_databases':[],'profile_files':[],'extras':[],'warnings':[]}
 newest,_=write_test_snapshot(vault,'fallback','newest',20,newest_manifest,compressed=True)
 newest_report=sv.verify_snapshot(vault,newest)
 assert not newest_report['complete'] and any('Corrupt object' in error or 'zip' in error.lower() for error in newest_report['errors']),newest_report
 try:sv.get(vault,new_hash)
 except Exception:pass
 else:raise AssertionError('corrupt ZIP object must be rejected')
 assert sv.resolve_snapshot(vault,'latest','fallback')==older.resolve(),'latest must skip a corrupt newer ZIP and return the older verified snapshot'

# Acknowledging and pruning one host's history must keep an object still
# referenced by another host's snapshot after new compressed writes.
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);vault=root/'vault';homes={host:root/('claude-'+host) for host in ('origin','receiver')}
 for home in homes.values():(home/'projects/project').mkdir(parents=True)
 def backup_claude(host,body):
  home=homes[host];(home/'projects/project/session.jsonl').write_text(body,encoding='utf-8')
  args=argparse.Namespace(vault=str(vault),host=host,provider=['claude'],include=[],codebuddy_cn_exports=None,codex_home=str(root/'missing-codex'),claude_home=str(home),hermes_home=str(root/'missing-hermes'),pi_home=str(root/'missing-pi'),codebuddy_home=str(root/'missing-codebuddy'),zcode_home=str(root/'missing-zcode'),agents_home=None)
  with contextlib.redirect_stdout(io.StringIO()):sv.backup(args)
 shared_body=(json.dumps({'sessionId':'shared-session','cwd':'/fixture','customTitle':'ZIP GC fixture','content':'shared across hosts'},separators=(',',':'))+'\n').encode()
 current_body=(json.dumps({'sessionId':'shared-session','cwd':'/fixture','customTitle':'ZIP GC fixture','content':'new origin payload'},separators=(',',':'))+'\n').encode()
 backup_claude('origin',shared_body.decode());old_origin=sv.resolve_snapshot(vault,'latest','origin')
 backup_claude('receiver',shared_body.decode());receiver_snapshot=sv.resolve_snapshot(vault,'latest','receiver')
 backup_claude('origin',current_body.decode());current_origin=sv.resolve_snapshot(vault,'latest','origin')
 shared_hash=sv.sha(shared_body);current_hash=sv.sha(current_body)
 assert current_origin!=old_origin and shared_hash!=current_hash
 with contextlib.redirect_stdout(io.StringIO()):sv.verify_command(argparse.Namespace(vault=str(vault),snapshot='latest',host='origin',ack=True,receiver='receiver'))
 result=sv.prune_acknowledged(vault,'origin')
 assert result['acknowledged'] and result['removed_snapshots']==1,result
 assert not old_origin.exists() and current_origin.exists() and receiver_snapshot.exists()
 assert sv.verify_snapshot(vault,receiver_snapshot)['complete'] and sv.get(vault,shared_hash)==shared_body,'garbage collection removed an object referenced by the receiver snapshot'
 assert sv.get(vault,current_hash)==current_body

def codebuddy_cn_archive(sid,name,cwd=''):
 conv={'id':sid,'type':'chat','name':name,'createdAt':'2026-11-01T00:00:00Z','lastMessageAt':'2026-11-01T00:01:00Z','requests':[{'id':'req-'+sid,'type':'chat','state':'complete','messages':[{'id':'user-'+sid,'role':'user','message':'Synthetic first prompt'},{'id':'assistant-'+sid,'role':'assistant','message':'Synthetic response'}]}]}
 if cwd:conv['cwd']=cwd
 return json.dumps({'schema':'codebuddy.conversation','schemaVersion':1,'exportedAt':'2026-11-01T00:02:00Z','data':{'lastMessageAt':conv['lastMessageAt'],'conversations':[conv]}},ensure_ascii=False).encode()

# Codex rollouts can be compressed by Codex and scheduled LaunchAgents do not
# inherit Homebrew's PATH. Keep the executable lookup and error classification
# covered without requiring a real zstd binary in the test environment.
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);rollout=root/'rollout.jsonl';compressed=Path(str(rollout)+'.zst');compressed.write_bytes(b'compressed fixture')
 fake_zstd=root/'zstd';fake_zstd.write_text('#!/bin/sh\nexit 0\n');fake_zstd.chmod(0o755)
 with mock.patch.dict(os.environ,{'SESSION_VAULT_ZSTD':''}),mock.patch.object(sv.shutil,'which',return_value=None),mock.patch.object(sv,'ZSTD_CANDIDATES',(str(fake_zstd),)),mock.patch.object(sv.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=b'{"fixture":true}\n',stderr=b'')) as run:
  source,data=sv.codex_rollout_bytes(rollout)
  assert source==compressed and data==b'{"fixture":true}\n'
  assert Path(run.call_args.args[0][0]).resolve()==fake_zstd.resolve()
 with mock.patch.dict(os.environ,{'SESSION_VAULT_ZSTD':''}),mock.patch.object(sv.shutil,'which',return_value=None),mock.patch.object(sv,'ZSTD_CANDIDATES',()):
  try:sv.codex_rollout_bytes(rollout)
  except sv.ZstdUnavailableError as e:assert 'zstd executable is unavailable' in str(e)
  else:raise AssertionError('missing zstd must be reported with a dedicated error')
 with mock.patch.dict(os.environ,{'SESSION_VAULT_ZSTD':str(fake_zstd)}),mock.patch.object(sv.shutil,'which',return_value=None),mock.patch.object(sv.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout=b'',stderr=b'bad frame')):
  try:sv.codex_rollout_bytes(rollout)
  except sv.RolloutDecompressionError as e:assert 'bad frame' in str(e)
  else:raise AssertionError('invalid compressed rollout must be reported as decompression failure')
 with mock.patch.object(sv,'zstd_executable',return_value=str(fake_zstd)),mock.patch.object(sv,'stable',side_effect=sv.SessionChangedError('changed while reading')):
  try:sv.codex_rollout_bytes(rollout)
  except sv.SessionChangedError as e:assert 'changed while reading' in str(e)
  else:raise AssertionError('changing source must remain distinguishable')

# An unavailable zstd binary must make the candidate snapshot incomplete, with
# an accurate warning. A rollout outside the source root has its own warning.
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);home=root/'codex';home.mkdir();outside=root/'outside.jsonl';outside.write_text('{}\n')
 compressed_rollout=home/'sessions/compressed.jsonl';compressed_rollout.parent.mkdir(parents=True);Path(str(compressed_rollout)+'.zst').write_bytes(b'compressed fixture')
 db=sqlite3.connect(home/'state_5.sqlite');db.execute('create table threads(id text primary key,rollout_path text,cwd text,title text,thread_section_id text)')
 db.executemany('insert into threads values(?,?,?,?,?)',[('compressed',str(compressed_rollout),'','Compressed title',''),('outside',str(outside),'','Outside title','')]);db.commit();db.close()
 args=argparse.Namespace(vault=str(root/'vault'),host='fixture',provider=['codex'],include=[],codex_home=str(home),claude_home=str(root/'none-claude'),hermes_home=str(root/'none-hermes'),pi_home=str(root/'none-pi'),codebuddy_home=str(root/'none-codebuddy'),zcode_home=str(root/'none-zcode'),agents_home=None,codebuddy_cn_exports=None)
 with mock.patch.dict(os.environ,{'SESSION_VAULT_ZSTD':''}),mock.patch.object(sv.shutil,'which',return_value=None),mock.patch.object(sv,'ZSTD_CANDIDATES',()):
  try:sv.backup(args)
  except ValueError as e:assert 'previous verified snapshot is unchanged' in str(e)
  else:raise AssertionError('backup with an unavailable zstd binary must not promote a partial snapshot')
 snapshot=next((root/'vault/snapshots/fixture').iterdir());manifest=read_manifest(snapshot);warnings=manifest['warnings']
 assert any('codex rollout zstd unavailable: compressed:' in warning for warning in warnings),warnings
 assert any('codex rollout outside home: outside' in warning for warning in warnings),warnings
 assert not any('codex rollout outside home: compressed' in warning for warning in warnings),warnings
 assert not sv.head_path(root/'vault','fixture').exists()

# JSONL record boundaries are LF only; Unicode separators may appear in JSON
# strings and must not be treated as physical record breaks.
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);rollout=root/'unicode.jsonl'
 records=[json.dumps({'type':'session_meta','payload':{'id':'unicode-session','note':'before\u2028middle\u2029after'}},ensure_ascii=False)]
 records.extend(json.dumps({'type':'message','index':i,'text':'fixture'},ensure_ascii=False) for i in range(1827))
 raw=('\n'.join(records)+'\n').encode('utf-8');rollout.write_bytes(raw)
 parsed_raw,parsed=sv.parse_jsonl(rollout)
 assert parsed_raw==raw and len(parsed)==1828 and parsed[0]['payload']['note']=='before\u2028middle\u2029after'
 rollout.write_bytes(raw.replace(b'\n',b'\r\n'))
 _,crlf_records=sv.parse_jsonl(rollout)
 assert len(crlf_records)==1828 and crlf_records[0]['payload']['note']=='before\u2028middle\u2029after'
 vault=root/'vault';vault.mkdir();digest=sv.put(vault,raw);snapshot=vault/'snapshots/fixture/unicode';snapshot.mkdir(parents=True)
 manifest={'version':1,'sources':[],'sessions':[{'provider':'codex','id':'unicode-session','title':'Unicode separator fixture','files':[{'path':'sessions/unicode.jsonl','hash':digest}]}],'native_databases':[],'profile_files':[],'extras':[],'warnings':[]}
 (snapshot/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
 report=sv.verify_snapshot(vault,snapshot)
 assert report['complete'] and report['restorable'] and report['session_count']==1 and report['errors']==[],report

# A truly truncated JSON record must still fail verification and preserve the
# previous verified head instead of promoting the incomplete candidate.
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);home=root/'codex';home.mkdir();rollout=home/'sessions/rollout.jsonl';rollout.parent.mkdir()
 rollout.write_text(json.dumps({'type':'session_meta','payload':{'id':'bad-json'}})+'\n',encoding='utf-8')
 db=sqlite3.connect(home/'state_5.sqlite');db.execute('create table threads(id text primary key,rollout_path text,cwd text,title text,thread_section_id text)')
 db.execute('insert into threads values(?,?,?,?,?)',('bad-json',str(rollout),'','Truncated JSON fixture',''));db.commit();db.close()
 args=argparse.Namespace(vault=str(root/'vault'),host='fixture',provider=['codex'],include=[],codex_home=str(home),claude_home=str(root/'none-claude'),hermes_home=str(root/'none-hermes'),pi_home=str(root/'none-pi'),codebuddy_home=str(root/'none-codebuddy'),zcode_home=str(root/'none-zcode'),agents_home=None,codebuddy_cn_exports=None)
 sv.backup(args);head=sv.head_path(root/'vault','fixture');verified_head=head.read_bytes()
 rollout.write_text('{"type":"message","content":"truncated string\n',encoding='utf-8')
 try:sv.backup(args)
 except ValueError as e:assert 'previous verified snapshot is unchanged' in str(e)
 else:raise AssertionError('truncated JSONL must not promote an incomplete snapshot')
 assert head.read_bytes()==verified_head
 failed_reports=[sv.verify_snapshot(root/'vault',p) for p in (root/'vault/snapshots/fixture').iterdir()]
 invalid_report=next((report for report in failed_reports if not report['complete']),None)
 assert invalid_report and any('invalid JSONL' in e and 'Unterminated string' in e for e in invalid_report['errors']),failed_reports

with tempfile.TemporaryDirectory() as tmp:
 r=Path(tmp); homes={p:r/p for p in ['codex','claude','hermes','pi','codebuddy','zcode']}
 for h in homes.values():h.mkdir()
 c=sqlite3.connect(homes['codex']/'state_5.sqlite');c.execute('create table threads(id text primary key,rollout_path text,cwd text,title text,thread_section_id text)');c.execute('create table thread_sections(id text primary key,name text)');c.execute("insert into thread_sections values('group','Original folder')")
 f=homes['codex']/'sessions/2026/10/29/rollout-one.jsonl';f.parent.mkdir(parents=True);f.write_text(json.dumps({'type':'session_meta','payload':{'id':'one','cwd':'/old/project'}})+'\n'+json.dumps({'type':'message','content':'Do not rewrite /old/project in message text'})+'\n');c.execute('insert into threads values(?,?,?,?,?)',('one',str(f),'/old/project','Test title','group'));c.commit();c.close()
 f=homes['claude']/'projects/-old-project/two.jsonl';f.parent.mkdir(parents=True);f.write_text(json.dumps({'sessionId':'two','cwd':'/old/project','customTitle':'Claude title'})+'\n');sub=f.parent/'two/subagents/a.jsonl';sub.parent.mkdir(parents=True);sub.write_text('{"cwd":"/old/project"}\n')
 c=sqlite3.connect(homes['hermes']/'state.db');c.executescript('create table sessions(id text primary key,title text,cwd text,parent_session_id text);create table messages(id integer primary key,session_id text,role text,content text);');c.execute("insert into sessions values('three','Hermes title','/old/project',NULL)");c.execute("insert into messages values(1,'three','user','remember sentinel')");c.commit();c.close()
 f=homes['pi']/'sessions/--old-project--/pi-four.jsonl';f.parent.mkdir(parents=True);f.write_text('\n'.join([json.dumps({'type':'session','version':3,'id':'four','timestamp':'2026-11-06T00:00:00Z','cwd':'/old/project'}),json.dumps({'type':'session_info','name':'Pi named session'}),json.dumps({'type':'message','id':'m1','parentId':None,'timestamp':'2026-11-06T00:01:00Z','message':{'role':'user','content':[{'type':'text','text':'Pi first prompt'}]}})])+'\n')
 (homes['pi']/'skills/demo').mkdir(parents=True);(homes['pi']/'skills/demo/SKILL.md').write_text('Pi skill')
 (homes['pi']/'settings.json').write_text('{"apiKey":"secret-pi-key"}')
 f=homes['codebuddy']/'projects/opaque-project/cb-five.jsonl';f.parent.mkdir(parents=True);f.write_text('\n'.join([json.dumps({'type':'session','sessionId':'five','cwd':'/old/project'}),json.dumps({'type':'user','content':'CodeBuddy first prompt'})])+'\n')
 (homes['codebuddy']/'skills/demo').mkdir(parents=True);(homes['codebuddy']/'skills/demo/SKILL.md').write_text('CodeBuddy skill')
 (homes['codebuddy']/'CODEBUDDY.md').write_text('Remember my preferences')
 (homes['codebuddy']/'settings.local.json').write_text('{"apiKey":"secret-codebuddy-key"}')
 (homes['codebuddy']/'mcp.json').write_text('{"token":"must not copy"}')
 (homes['zcode']/'AGENTS.md').write_text('ZCode global rules')
 (homes['zcode']/'cli/config.json').parent.mkdir(parents=True);(homes['zcode']/'cli/config.json').write_text('{"hooks":[]}')
 (homes['zcode']/'v2').mkdir();(homes['zcode']/'v2/config.json').write_text('{"api_key":"sk-test-placeholder-not-a-real-key-0000000000000000"}')
 (homes['zcode']/'v2/credentials.json').write_text('{"credential":"device secret"}')
 (homes['zcode']/'v2/telemetry-state.json').write_text('{"deviceId":"do not migrate"}')
 (homes['zcode']/'agents/reviewer').mkdir(parents=True);(homes['zcode']/'agents/reviewer/AGENT.md').write_text('ZCode custom agent')
 (homes['zcode']/'skills/demo').mkdir(parents=True);(homes['zcode']/'skills/demo/SKILL.md').write_text('ZCode skill')
 (homes['zcode']/'commands').mkdir();(homes['zcode']/'commands/review.md').write_text('ZCode command')
 cb_exports=r/'codebuddy-cn-exports';cb_exports.mkdir()
 (cb_exports/'named-session.json').write_bytes(codebuddy_cn_archive('cn-one','CodeBuddy CN named session'))
 zbuffer=io.BytesIO()
 with zipfile.ZipFile(zbuffer,'w',compression=zipfile.ZIP_DEFLATED) as zf:zf.writestr('second-session.json',codebuddy_cn_archive('cn-two','', '/old/project'))
 (cb_exports/'batch-export.zip').write_bytes(zbuffer.getvalue())
 for h in homes.values():(h/'auth.json').write_text('NEVER BACK UP')
 extra=r/'artifact.txt';extra.write_text('explicit artifact')
 a=argparse.Namespace(vault=str(r/'vault'),host='fixture',include=[str(extra)],provider=None,codebuddy_cn_exports=str(cb_exports),**{p+'_home':str(h) for p,h in homes.items()});sv.backup(a)
 snap=next((r/'vault/snapshots/fixture').iterdir());m=read_manifest(snap);assert len(m['sessions'])==7
 manifest_archive=snap/'manifest.json.zip'
 assert manifest_archive.is_file() and not (snap/'manifest.json').exists(),'new backups must store only manifest.json.zip'
 with zipfile.ZipFile(manifest_archive) as archive:
  assert archive.namelist()==['manifest.json'] and archive.getinfo('manifest.json').compress_type==zipfile.ZIP_DEFLATED
  assert json.loads(archive.read('manifest.json'))==m
 report=sv.verify_snapshot(r/'vault',snap);assert report['complete'] and report['session_count']==7
 head_path=sv.head_path(r/'vault','fixture');verified_head=head_path.read_bytes();(cb_exports/'corrupt.json').write_text('{"schema":"wrong"}',encoding='utf-8')
 try:sv.backup(a)
 except ValueError as e:assert 'unsupported archive schema' in str(e)
 else:raise AssertionError('invalid CodeBuddy CN export should fail backup')
 assert head_path.read_bytes()==verified_head;(cb_exports/'corrupt.json').unlink()
 labels={(s['provider'],s['id']):s['title'] for s in m['sessions']};assert labels[('pi','four')]=='Pi named session';assert labels[('codebuddy','five')]=='CodeBuddy first prompt'
 assert labels[('codebuddy-cn','cn-one')]=='CodeBuddy CN named session';assert labels[('codebuddy-cn','cn-two')]=='Synthetic first prompt'
 planner=r/'restore.html';sv.restore_ui(argparse.Namespace(vault=str(r/'vault'),snapshot=str(snap),host=None,map=[],name_prefix='',output=str(planner),no_web=True));page=planner.read_text();assert 'Pi%20named%20session' in page and 'CodeBuddy%20first%20prompt' in page
 assert 'Original folder' in (snap/'TREE.md').read_text()
 assert all('auth.json' not in f['path'] for s in m['sessions'] for f in s['files'])
 assert not any(f['provider']=='codebuddy' and f['path']=='mcp.json' for f in m['profile_files'])
 assert not any(f['provider']=='pi' and f['path']=='settings.json' for f in m['profile_files'])
 assert not any(f['provider']=='codebuddy' and f['path']=='settings.local.json' for f in m['profile_files'])
 assert {f['path'] for f in m['profile_files'] if f['provider']=='zcode'}=={'AGENTS.md','cli/config.json','agents/reviewer/AGENT.md','skills/demo/SKILL.md','commands/review.md'}
 zcode_exclusions={f['path']:f['reason'] for f in m['profile_exclusions'] if f['root_key']=='zcode'}
 assert zcode_exclusions['v2/config.json']=='credential-like value' and zcode_exclusions['v2/credentials.json']=='credential filename' and zcode_exclusions['v2/telemetry-state.json'].startswith('device identity')
 targets={p:r/('target-'+p) for p in homes};cb_target=r/'codebuddy-cn-import-target'
 for p,h in targets.items():
  h.mkdir()
  if p in ('codex','hermes'):
   source=sqlite3.connect(homes[p]/('state_5.sqlite' if p=='codex' else 'state.db')); dest=sqlite3.connect(h/('state_5.sqlite' if p=='codex' else 'state.db'))
   for (sql,) in source.execute("select sql from sqlite_master where type='table'"):dest.execute(sql)
   dest.commit();dest.close();source.close()
 b=argparse.Namespace(vault=a.vault,snapshot=str(snap),map=['/old=/new'],session=[],project='/old/project',provider=None,apply=False,agents_stopped=True,restore_extras=False,restore_profile=False,codebuddy_cn_home=str(cb_target),**{p+'_home':str(h) for p,h in targets.items()})
 sv.restore(b);assert not (targets['codex']/'sessions').exists()
 b.apply=True;sv.restore(b)
 c=sqlite3.connect(targets['codex']/'state_5.sqlite');row=c.execute('select cwd,rollout_path from threads').fetchone();assert row[0]=='/new/project';assert Path(row[1]).exists();assert '/old/project in message text' in Path(row[1]).read_text();c.close()
 assert (targets['claude']/'projects/-new-project/two.jsonl').exists()
 pi_file=targets['pi']/'sessions/--new-project--/pi-four.jsonl';assert pi_file.exists();pi_rows=[json.loads(x) for x in pi_file.read_text().split('\n') if x.strip()];assert pi_rows[0]['cwd']=='/new/project';assert pi_rows[1]['name']=='Pi named session'
 cb_file=targets['codebuddy']/'projects/opaque-project/cb-five.jsonl';assert cb_file.exists();cb_rows=[json.loads(x) for x in cb_file.read_text().split('\n') if x.strip()];assert cb_rows[0]['cwd']=='/new/project';assert cb_rows[1]['content']=='CodeBuddy first prompt'
 cb_bundles=list(cb_target.glob('CodeBuddy-CN-Import-*.zip'));assert len(cb_bundles)==1
 with zipfile.ZipFile(cb_bundles[0]) as zf:
  cb_entries={Path(n).stem:sv.validate_codebuddy_cn_archive(zf.read(n))[1] for n in zf.namelist()}
 assert set(cb_entries)=={'cn-two'} and cb_entries['cn-two']['cwd']=='/new/project'
 plan_target=r/'selected-CodeBuddy-CN-imports';plan_path=r/'restore-plan.json'
 plan={'version':1,'vault':str(r/'vault'),'snapshot':str(snap),'snapshot_rel':snap.relative_to(r/'vault').as_posix(),'manifest_sha256':sv.sha(raw_manifest_bytes(snap)),'sessions':[{'id':'cn-one','provider':'codebuddy-cn','title':'CodeBuddy CN named session','source_cwd':'','target_cwd':str(plan_target)}]}
 plan_path.write_text(json.dumps(plan),encoding='utf-8');b.plan=str(plan_path);b.map=[];b.project=None;b.apply=True;sv.restore(b)
 assert len(list(plan_target.glob('CodeBuddy-CN-Import-*.zip')))==1 and (plan_target/'exports/cn-one.json').is_file();b.plan=None
 b.restore_profile=True;b.project='/no-session';sv.restore(b);assert (targets['pi']/'skills/demo/SKILL.md').read_text()=='Pi skill';assert (targets['codebuddy']/'CODEBUDDY.md').read_text()=='Remember my preferences';assert not (targets['codebuddy']/'mcp.json').exists();assert (targets['zcode']/'AGENTS.md').read_text()=='ZCode global rules';assert (targets['zcode']/'skills/demo/SKILL.md').read_text()=='ZCode skill';assert not (targets['zcode']/'v2/credentials.json').exists() and not (targets['zcode']/'v2/telemetry-state.json').exists();b.restore_profile=False;b.project='/old/project';b.map=['/old=/new']
 c=sqlite3.connect(targets['hermes']/'state.db');assert c.execute('select content from messages').fetchone()[0]=='remember sentinel';c.close()
 try:sv.restore(b)
 except ValueError as e:assert 'already exists' in str(e)
 else:raise AssertionError('duplicate not refused')
 print('PASS: six session providers, ZCode profile-only backup, CodeBuddy CN JSON/ZIP validation and import bundle, Pi and CodeBuddy JSONL, path remap, credential/device/MCP exclusions, directory mapping, subagents, dry-run, conflict refusal, DB merge, literal transcript preservation')
