from collections import defaultdict
from contextlib import closing
import sqlite3,uuid,json,time,hashlib
from run_supervisor import Supervisor

def uid(): return uuid.uuid4().hex
def canon(x): return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'))
def short(x,n):
 if not isinstance(x,str) or not x.strip() or len(x)>n: raise ValueError('文本必填或超过长度')
 return x.strip()
def version(x,y):
 if type(x) is not int or x!=y: raise ValueError('版本已变，请刷新重试')
def keys(x,allowed):
 if not isinstance(x,dict) or set(x)-set(allowed):raise ValueError('不支持的参数')
class Workspace:
 def __init__(self,path,test_worker=None):
  self.path=str(path);self.test=test_worker is not None
  self.sup=Supervisor(self.path+'.runs',worker_script=test_worker)
  with closing(self.conn()) as c,c:
   c.executescript('''CREATE TABLE IF NOT EXISTS profile(id INTEGER PRIMARY KEY CHECK(id=1),name TEXT,provider TEXT,model TEXT);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT,goal TEXT,status TEXT,version INTEGER);
CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY,pid TEXT REFERENCES projects(id),title TEXT,deps TEXT,version INTEGER);
CREATE TABLE IF NOT EXISTS reviews(run TEXT PRIMARY KEY,node TEXT,decision TEXT,reason TEXT,sha256 TEXT);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,pid TEXT,kind TEXT,detail TEXT,at REAL);''')
   if 'owner_name' not in {r['name'] for r in c.execute('PRAGMA table_info(profile)')}:
    c.execute('ALTER TABLE profile ADD COLUMN owner_name TEXT')
 def conn(self):
  c=sqlite3.connect(self.path,timeout=5);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');return c
 def state(self,pid=None):
  with closing(self.conn()) as c:
   profile=c.execute('SELECT name display_name,provider,model,owner_name FROM profile').fetchone()
   projects=[dict(r) for r in c.execute('SELECT * FROM projects ORDER BY rowid')];s=dict(profile=dict(profile) if profile else None,projects=projects,project=None)
   if not pid:return s
   p=next((dict(x) for x in projects if x['id']==pid),None)
   if not p:raise KeyError('无此项目')
   runs=defaultdict(list)
   for r in self.sup.list_runs(pid):runs[r['node_id']].append(dict(r))
   nodes=[];phase={}
   for row in c.execute('SELECT * FROM nodes WHERE pid=? ORDER BY rowid',(pid,)):
    n=dict(row);deps=json.loads(n.pop('deps'));rs=runs[n['id']];r=rs[-1] if rs else None
    st='draft' if p['status']=='draft' else ('ready' if all(phase[d]=='approved' for d in deps) else 'waiting');art=None
    if r:
     r['status']=r['state'];st={'starting':'running'}.get(r['state'],r['state'])
     if r['state']=='completed':
      result=r['result'];assert isinstance(result,dict)
      sha=hashlib.sha256(canon(result).encode()).hexdigest();art=dict(sha256=sha,run_id=r['id'],value=result)
      rev=c.execute('SELECT decision,reason,sha256 FROM reviews WHERE run=?',(r['id'],)).fetchone();st='review'
      if rev:
       if rev['sha256']!=sha:raise RuntimeError('审核指纹不匹配')
       art['review']=dict(rev);st={'approve':'approved','return':'returned'}[rev['decision']]
    a=n['version']+len(rs);b=int(r['version']) if r else 0
    attempts=[{k:q.get(k) for k in ('id','state','checkpoint','predecessor','stop_reason','cause','exit_code')} for q in rs[-16:]]
    n.update(version=(a+b)*(a+b+1)//2+b,dependencies=deps,status=st,run=r,attempts=attempts,latest_artifact=art);phase[n['id']]=st;nodes.append(n)
   p.update(nodes=nodes,events=[dict(x) for x in c.execute('SELECT kind,detail,at FROM events WHERE pid=? ORDER BY seq',(pid,))]);s['project']=p;return s
 def _approve_start_plan(self,db,project,payload):
  pass
 def action(self,q):
  keys(q,['action','project_id','entity_id','expected_version','payload']);act=q.get('action');p=q.get('payload',{});pid=q.get('project_id');e=q.get('entity_id');v=q.get('expected_version')
  allowed={'save_profile':['display_name','provider','model','owner_name'],'create_project':['name','goal'],'add_node':['title','dependencies'],'start_project':['plan_sha256'],'start_run':['timeout_s'],'review':['decision','reason'],'diagnose':['reason'],'handoff':[]}
  if not isinstance(act,str) or act not in allowed:raise ValueError('未知动作')
  keys(p,allowed[act]);s=self.state(pid);proj=s['project']
  with closing(self.conn()) as c,c:
   def event(k,d):c.execute('INSERT INTO events(pid,kind,detail,at) VALUES(?,?,?,?)',(pid,k,d,time.time()))
   if act=='save_profile':
    name=short(p.get('display_name'),80);provider=short(p.get('provider'),100);model=short(p.get('model'),100)
    if provider!='local' or model not in ('builtin','fixture'):raise ValueError('此版本只支持本地统计执行器')
    if 'owner_name' in p:
     owner=short(p['owner_name'],80) if p['owner_name'] is not None else None
    else:owner=s['profile']['owner_name'] if s['profile'] else None
    c.execute('INSERT OR REPLACE INTO profile(id,name,provider,model,owner_name) VALUES(1,?,?,?,?)',(name,provider,model,owner))
   elif act=='create_project':
    if not s['profile']:raise ValueError('请先配置搭档')
    pid=uid();c.execute('INSERT INTO projects VALUES(?,?,?,?,1)',(pid,short(p.get('name'),160),short(p.get('goal'),5000),'draft'));event('project_created','已建项目，尚未授权执行')
   else:
    if not proj:raise KeyError('请选择项目')
    nodes={n['id']:n for n in proj['nodes']}
    if act in ('start_run','review') and e not in nodes:raise KeyError('节点不属于本项目')
    if act in ('diagnose','handoff') and not any(n['run'] and n['run']['id']==e for n in nodes.values()):raise KeyError('运行不属于本项目')
    if act in ('add_node','start_project'):version(v,proj['version'])
    if act=='add_node':
     title=short(p.get('title'),240);deps=p.get('dependencies',[])
     if not isinstance(deps,list) or any(not isinstance(d,str) or d not in nodes for d in deps) or len(set(deps))!=len(deps):raise ValueError('依赖须为本项目已有节点且不可重复')
     c.execute('INSERT INTO nodes VALUES(?,?,?,?,1)',(uid(),pid,title,canon(deps)));c.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,));event('node_added',title)
    elif act=='start_project':
     if proj['status']!='draft' or not nodes:raise ValueError('须有节点且只可确认一次')
     c.execute('BEGIN IMMEDIATE')
     self._approve_start_plan(c,proj,p)
     c.execute("UPDATE projects SET status='active',version=version+1 WHERE id=?",(pid,));event('project_started','用户已确认开工')
    else:
     if proj['status']!='active':raise ValueError('未确认开工')
     if act in ('start_run','review'):
      n=nodes.get(e)
      if not n:raise KeyError('节点不属于本项目')
      version(v,n['version']);r=n['run']
      if act=='start_run':
       if n['status'] not in ('ready','returned') or any(nodes[d]['status']!='approved' for d in n['dependencies']):raise ValueError('检查当前节点及上游审核状态')
       sec=p.get('timeout_s',1800)
       if type(sec) not in (int,float) or not (1 if self.test else 1800)<=sec<=3600:raise ValueError('超时时长不符')
       inputs=[{'node':d,'artifact':nodes[d]['latest_artifact']} for d in n['dependencies']];note=(n.get('latest_artifact') or {}).get('review',{}).get('reason','');job=canon({'goal':proj['goal'],'task':n['title'],'approved_inputs':inputs,'revision_note':note})
       r=self.sup.start(pid,n['id'],job,timeout_s=sec,request_id='start:'+n['id']+':'+str(v));event('run_started',canon({'run':r['id'],'node':n['id'],'input_sha256':hashlib.sha256(job.encode()).hexdigest()}))
      else:
       d=p.get('decision')
       if n['status']!='review' or r['state']!='completed' or d not in ('approve','return'):raise ValueError('状态或审核决定无效')
       reason=short(p.get('reason'),2000) if d=='return' else '';sha=n['latest_artifact']['sha256'];c.execute('INSERT INTO reviews VALUES(?,?,?,?,?)',(r['id'],n['id'],d,reason,sha));c.execute('UPDATE nodes SET version=version+1 WHERE id=?',(n['id'],));event('review_'+d,canon({'node':n['id'],'run':r['id'],'reason':reason,'sha256':sha}))
     else:
      n=next((n for n in nodes.values() if n['run'] and n['run']['id']==e),None)
      if not n:raise KeyError('运行不属于本项目或并非当前运行')
      version(v,n['run']['version'])
      if act=='diagnose':
       cause=short(p.get('reason'),2000);self.sup.diagnose(e,cause);event('run_diagnosed',canon({'run':e,'cause':cause}))
      elif act=='handoff':
       rr=self.sup.handoff(e,request_id='handoff:'+e+':'+str(v));event('run_handoff',canon({'old':e,'new':rr['id']}))
  return self.state(pid)
