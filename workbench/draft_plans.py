"""Human-written preflight plan; approvals and plan progress are separate from execution."""
from contextlib import closing
import hashlib
import json
import time
from workflow import impact_paths
from workspace_state import canon, keys, short, version


class DraftPlans:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.execute('''CREATE TABLE IF NOT EXISTS draft_plan_approvals(
                project TEXT PRIMARY KEY REFERENCES projects(id),
                version INTEGER NOT NULL, body TEXT NOT NULL, sha256 TEXT NOT NULL, at REAL NOT NULL)''')

    def _plan(self,db,pid,p):
        groups=[dict(n)|{'inputs':json.loads(n['deps'])} for n in db.execute(
            'SELECT id,title,deps FROM nodes WHERE pid=? ORDER BY rowid',(pid,))]
        for g in groups:
            del g['deps']
            g['deliverables']=[{'id':s['id'],'name':s['name'],'inputs':json.loads(s['refs']),
                'kind':s['kind'],'acceptance':s['acceptance'],'required':s['required']}
                for s in db.execute('SELECT s.id,s.name,s.refs,k.kind,k.acceptance,k.required FROM output_slots s '
                'LEFT JOIN slot_contracts k ON k.slot=s.id WHERE s.project=? AND s.node=? ORDER BY s.rowid',(pid,g['id']))]
        body={'project':pid,'name':p['name'],'version':p['version'],'goal':p['goal'],'groups':groups}
        return {'body':body,'sha256':hashlib.sha256(canon(body).encode()).hexdigest()}

    def state(self,pid=None):
        value=super().state(pid)
        p=value['project']
        if not p:return value
        with closing(self.conn()) as db:
            row=db.execute('SELECT * FROM draft_plan_approvals WHERE project=?',(pid,)).fetchone()
            p['plan_approval']=(dict(row)|{'body':json.loads(row['body'])}) if row else None
            p['draft_plan']=self._plan(db,pid,p) if p['status']=='draft' else None
            p['draft_plan_history']=[e['payload'] for e in p['slot_events'] if e['kind']=='draft_plan_edited']
        return value

    def _approve_start_plan(self,db,proj,payload):
        super()._approve_start_plan(db,proj,payload)
        now=db.execute('SELECT * FROM projects WHERE id=?',(proj['id'],)).fetchone()
        version(proj['version'],now['version'])
        if now['status']!='draft':raise ValueError('计划已确认，不能重复开工')
        plan=self._plan(db,proj['id'],now)
        if 'plan_sha256' in payload and payload['plan_sha256']!=plan['sha256']:
            raise ValueError('你审阅的是旧草案。请刷新并复核范围，尚未开工。')
        db.execute('INSERT INTO draft_plan_approvals VALUES(?,?,?,?,?)',
                   (proj['id'],now['version'],canon(plan['body']),plan['sha256'],time.time()))

    def action(self,q):
        act=q.get('action')
        if act not in ('edit_draft_goal','edit_draft_slot'):
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        opts=['goal'] if act=='edit_draft_goal' else ['name','inputs','delivery_kind','required','acceptance']
        keys(p,opts+['reason','note'])
        reason=short(p.get('reason'),2000); note=p.get('note')
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            proj=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            if not proj:raise KeyError('没有此项目')
            if proj['status']!='draft':raise ValueError('计划已经开工；此入口不能直接改计划或已审核的东西')
            version(v,proj['version'])
            if note is not None and not db.execute('SELECT 1 FROM talk_notes n JOIN talk_outbox o ON o.note=n.id '
                "WHERE n.id=? AND n.project=? AND n.scope IS NULL AND o.call_key=? AND o.status='received'",
                (note,pid,'project:'+pid)).fetchone():raise ValueError('只能引用本项目已收件的主管原话')
            if act=='edit_draft_goal':
                if e is not None:raise ValueError('目标属于项目草案，不属于交付项')
                before={'goal':proj['goal']}
                after={'goal':short(p.get('goal'),5000)}
                db.execute('UPDATE projects SET goal=? WHERE id=?',(after['goal'],pid))
            else:
                rows={s['id']:s for s in db.execute('SELECT * FROM output_slots WHERE project=?',(pid,))}
                old=rows.get(e)
                if not old:raise KeyError('交付项不属于此项目')
                contract=db.execute('SELECT kind,acceptance,required FROM slot_contracts WHERE slot=?',(e,)).fetchone()
                before={'name':old['name'],'inputs':json.loads(old['refs']),**(dict(contract) if contract else {})}
                ins=p.get('inputs',[]); kind=p.get('delivery_kind'); required=p.get('required')
                if (not isinstance(ins,list) or any(not isinstance(d,str) or d not in rows or d==e for d in ins)
                        or len(set(ins))!=len(ins) or kind not in ('business','verification') or type(required) is not bool):
                    raise ValueError('请选择本项目不同的上游交付项，并确认交付类别和必交要求')
                graph={k:json.loads(s['refs']) for k,s in rows.items()}
                if set(ins)&impact_paths(graph,[e]).keys():raise ValueError('这个输入会让交付项相互等待（循环依赖）')
                after={'name':short(p.get('name'),120),'inputs':ins,'kind':kind,
                       'acceptance':short(p.get('acceptance'),1200),'required':int(required)}
                db.execute('UPDATE output_slots SET name=?,refs=? WHERE id=?',(after['name'],canon(ins),e))
                db.execute('INSERT INTO slot_contracts VALUES(?,?,?,?) ON CONFLICT(slot) DO UPDATE '
                    'SET kind=excluded.kind,acceptance=excluded.acceptance,required=excluded.required',
                    (e,kind,after['acceptance'],after['required']))
                db.execute('UPDATE nodes SET version=version+1 WHERE id=?',(old['node'],))
            if before==after:raise ValueError('没有修改草案内容')
            db.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,))
            self._event(db,pid,'draft_plan_edited',{'entity':e,'from_version':v,'to_version':v+1,
                        'before':before,'after':after,'reason':reason,'note':note,'source':'human_editor','at':time.time()})
        return self.state(pid)
