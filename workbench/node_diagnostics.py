"""One read-only deterministic replay per human-approved official source run."""
from contextlib import closing
import json
import time
from pathlib import Path
from artifact_store import verify
from exact_slots import digest
from run_supervisor import Supervisor
from workspace_state import canon,keys,uid,version

NAME='隔离诊断 · 非正式交付'

class NodeDiagnostics:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.execute('''CREATE TABLE IF NOT EXISTS node_diagnostics(
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                slot TEXT NOT NULL REFERENCES output_slots(id), source_run TEXT NOT NULL UNIQUE REFERENCES slot_jobs(run),
                snapshot TEXT NOT NULL, fingerprint TEXT NOT NULL, worker_job TEXT NOT NULL,
                at REAL NOT NULL)''')
        self.diag_runner=Supervisor(self.path+'.diagnostic-runs',Path(__file__).with_name('verified_local_worker.py'))
        self.diag_runner.executor_kind='fixed_local'
        self.diag_runner.artifact_db=self.path

    def tick(self):
        super().tick()
        self.diag_runner.tick()

    def close(self):
        try:self.diag_runner.close()
        finally:super().close()

    def _source(self,db,pid,sid,run_id):
        # Both the selected run and every frozen input must have been explicitly approved.
        row=db.execute('''SELECT j.*,s.name,a.hash, i.job FROM slot_jobs j
           JOIN output_slots s ON s.id=j.slot JOIN slot_approvals a ON a.run=j.run
           JOIN slot_dispatch_intents i ON i.slot=j.slot AND i.revision=j.revision
           WHERE s.project=? AND j.slot=? AND j.run=?''',(pid,sid,run_id)).fetchone()
        if not row:raise ValueError('这轮正式输出未通过人工审核，不能作为诊断依据')
        proof=self.sup.get(row['run'])
        content=proof['result']
        if proof['state']!='completed' or not isinstance(content,dict) or digest(content)!=row['hash']:
            raise ValueError('原批准产物指纹不吻合')
        recorded=json.loads(row['job']); inputs=recorded['inputs']; bindings=json.loads(row['refs'])
        actual={key:{k:v[k] for k in ('version','sha256')} for key,v in inputs.items()}
        if actual!=bindings or proof['inputs_read']!=bindings:
            raise ValueError('原正式运行没有同版批准输入的读取回执')
        titles={}
        for source,entry in inputs.items():
            saved=db.execute('''SELECT s.name,j.run FROM slot_jobs j
             JOIN output_slots s ON s.id=j.slot JOIN slot_approvals a ON a.run=j.run
             WHERE s.project=? AND j.slot=? AND j.revision=? AND a.hash=?''',
             (pid,source,entry['version'],entry['sha256'])).fetchone()
            if not saved or digest(entry['content'])!=entry['sha256']:
                raise ValueError('不能使用未经批准、跨项目或不一致的上游')
            approved=self.sup.get(saved['run'])
            if approved['state']!='completed' or approved['result']!=entry['content']:
                raise ValueError('上游已审原始字节不匹配')
            files=entry['content'].get('files',[])
            if files:verify(db,pid,files)
            titles[source]={'id':source,'title':saved['name'],'version':entry['version'],
                            'sha256':entry['sha256'],'approved_run':saved['run'],'files':files}
        summary={'project':pid,'slot':sid,'title':row['name'],'revision':row['revision'],'run':row['run'],
                 'source_sha256':row['hash'],'inputs':list(titles.values()),'lane':'diagnostic_only',
                 'model_calls':0}
        # Never replay the source's model instruction or its own output. Only the locked approved inputs.
        job={'kind':'approved-output-inputs','slot':NAME+' · '+row['name'],'revision':row['revision'],'inputs':inputs,
             'note':'仅复核历史批准输入，不提交、不触发下游','delivery_kind':'verification'}
        return summary,job

    def state(self,pid=None):
        value=super().state(pid); p=value['project']
        if not p:return value
        sources={}; replays={}
        with closing(self.conn()) as db:
            for s in db.execute('''SELECT j.slot,j.run,j.revision,a.hash FROM slot_jobs j JOIN slot_approvals a ON a.run=j.run
               JOIN output_slots w ON w.id=j.slot WHERE w.project=? ORDER BY j.revision DESC,j.attempt DESC''',(pid,)):
                bucket=sources.setdefault(s['slot'],[])
                if len(bucket)<12:bucket.append(dict(s))
            for row in db.execute('SELECT * FROM node_diagnostics WHERE project=? ORDER BY rowid DESC LIMIT 36',(pid,)):
                live=self.diag_runner.find_request(pid,row['id'],'preview:'+row['id'])
                replays.setdefault(row['slot'],[]).append({
                    'id':row['id'],'source':json.loads(row['snapshot']),'at':row['at'],
                    'status':live['state'] if live else 'not_confirmed',
                    'run':live['id'] if live else None,'proof':live['result'] if live and live['state']=='completed' else None})
        p['diagnostic_sources']=sources;p['node_diagnostics']=replays
        return value

    def action(self,q):
        act=q.get('action')
        if act not in ('preview_node_diagnostic','start_node_diagnostic'):return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,sid,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        keys(p,['source_run','fingerprint'])
        run=p.get('source_run')
        if not pid or not sid or not isinstance(run,str):raise ValueError('请明确选一个批准版本和运行')
        with closing(self.conn()) as db,db:
            if act=='start_node_diagnostic':db.execute('BEGIN IMMEDIATE')
            snap,job=self._source(db,pid,sid,run)
            version(v,snap['revision'])
            sha=digest({'snapshot':snap,'job':job})
            if act=='preview_node_diagnostic':
                new=False
            else:
                if p.get('fingerprint')!=sha:raise ValueError('诊断预览已变；请重新核对版本和指纹')
                old=db.execute('SELECT id FROM node_diagnostics WHERE project=? AND slot=? AND source_run=?',(pid,sid,run)).fetchone()
                new=old is None
                replay=uid() if new else old['id']
                if new: db.execute('INSERT INTO node_diagnostics VALUES(?,?,?,?,?,?,?,?)',
                    (replay,pid,sid,run,canon(snap),sha,canon(job),time.time()))
        if new:
            # No automatic redispatch if side effects cannot be confirmed after a crash.
            try:self.diag_runner.start(pid,replay,canon(job),timeout_s=90,request_id='preview:'+replay)
            except (ValueError,OSError):pass
        state=self.state(pid)
        if act=='preview_node_diagnostic':state['diagnostic_preview']={'snapshot':snap,'fingerprint':sha}
        return state
