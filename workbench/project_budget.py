"""Project-lifetime call quota. Counters are admission attempts, not dollars or tokens."""
from contextlib import closing
import json
import time
from workspace_state import canon, keys, version

OCCUPANCY=('reserved','in_flight','observed','unobserved')
PHASES=(*OCCUPANCY,'released','blocked')
SETTLED={'completed','incomplete','failed','unknown','cancelled','budget_blocked','project_budget_blocked'}
DDL='''
CREATE TABLE IF NOT EXISTS project_call_budget(
 project TEXT PRIMARY KEY REFERENCES projects(id), call_limit INTEGER, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS project_call_grants(
 call_id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
 phase TEXT NOT NULL CHECK(phase IN ('reserved','in_flight','observed','unobserved','released','blocked')),
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS project_grants_counts ON project_call_grants(project,phase);
'''

def summary(db,pid):
    config=db.execute('SELECT call_limit,revision FROM project_call_budget WHERE project=?',(pid,)).fetchone()
    phases={k:0 for k in PHASES}
    phases.update(dict(db.execute('SELECT phase,COUNT(*) FROM project_call_grants WHERE project=? GROUP BY phase',(pid,))))
    occupied=sum(phases[k] for k in OCCUPANCY)
    limit=config['call_limit'] if config else None
    return {**phases,'revision':config['revision'] if config else 0,'limit':limit,'occupied':occupied,
            'remaining':None if limit is None else max(0,limit-occupied),
            'unit':'model_call_attempt','actual_billed_amount':None}

def reserve(db,project,call):
    """One stable call identity. Must run on the same write transaction as the caller's queued record."""
    if project is None:return True
    now=time.time()
    # Single SQLite write determines and records the grant; independent connections cannot oversell.
    db.execute('''
      INSERT OR IGNORE INTO project_call_grants(call_id,project,phase,created_at,updated_at)
      VALUES(?,?,CASE WHEN COALESCE((SELECT call_limit FROM project_call_budget WHERE project=?),-1)>=0
       AND (SELECT COUNT(*) FROM project_call_grants WHERE project=? AND phase IN ('reserved','in_flight','observed','unobserved'))
       >= (SELECT call_limit FROM project_call_budget WHERE project=?) THEN 'blocked' ELSE 'reserved' END,?,?)
    ''',(call,project,project,project,project,now,now))
    row=db.execute('SELECT project,phase FROM project_call_grants WHERE call_id=?',(call,)).fetchone()
    if not row or row['project']!=project:raise ValueError('预算调用标识与项目不一致')
    return row['phase']=='reserved'

def mark_admitted(db,project,call):
    """Mark before any provider request. A crash after this write never refunds the attempt."""
    if project is None:return
    if db.execute("UPDATE project_call_grants SET phase='in_flight',updated_at=? "
       "WHERE project=? AND call_id=? AND phase='reserved'",(time.time(),project,call)).rowcount!=1:
        raise ValueError('没有可派发的项目额度预留')

def phase_for(status,admitted,result):
    if status=='project_budget_blocked':return 'blocked'
    if status in SETTLED:
        if not admitted:return 'released'
        return 'observed' if isinstance(result,dict) and result.get('provider_stop')=='response_returned' else 'unobserved'
    if admitted:return 'in_flight'
    return 'reserved'

def settle(db,project,call,status,admitted,result):
    """Release only a definitely unadmitted call; never turn known/unknown sends into a refund."""
    if project is None or status not in SETTLED:return
    phase=phase_for(status,admitted,result)
    prior={'released':'reserved','observed':'in_flight','unobserved':'in_flight'}.get(phase)
    if prior:
        db.execute('UPDATE project_call_grants SET phase=?,updated_at=? WHERE call_id=? AND project=? AND phase=?',
                   (phase,time.time(),call,project,prior))

class ProjectBudget:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript(DDL)
            # Previous developer checkpoints had call-level accounting but no project budget.
            rows=db.execute('SELECT c.* FROM role_model_calls c LEFT JOIN project_call_grants g ON g.call_id=c.note '
                            'WHERE c.project IS NOT NULL AND g.call_id IS NULL').fetchall()
            now=time.time()
            for r in rows:
                result=json.loads(r['result']) if r['result'] else None
                p=phase_for(r['status'],r['admitted_at'] is not None,result)
                db.execute('INSERT INTO project_call_grants VALUES(?,?,?,?,?)',(r['note'],r['project'],p,now,now))

    def reserve_project_call(self,db,pid,call):
        return reserve(db,pid,call)

    def admit_project_call(self,db,pid,call):
        mark_admitted(db,pid,call)

    def settle_project_call(self,db,pid,call,status,admitted,result):
        settle(db,pid,call,status,admitted,result)

    def state(self,pid=None):
        value=super().state(pid)
        p=value['project']
        if not p:return value
        with closing(self.conn()) as db:
            p['project_call_budget']=summary(db,pid)
            phases=dict(db.execute('SELECT call_id,phase FROM project_call_grants WHERE project=?',(pid,)))
            for n in p['conversations']+p.get('coordinator_conversations',[]):
                if n.get('model_call'):n['model_call']['project_budget_phase']=phases.get(n['id'])
            draft_calls=[s['model_request'] for s in p.get('slots',[]) if s.get('model_request')]
            draft_calls.extend(c for rows in p.get('model_delivery_calls',{}).values() for c in rows)
            for c in draft_calls:c['project_budget_phase']=phases.get(c['call_id'])
        return value

    def action(self,q):
        if q.get('action')!='save_project_call_budget':return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id'); data=q.get('payload',{})
        keys(data,['call_limit'])
        if 'call_limit' not in data or q.get('entity_id') is not None:raise ValueError('请填写项目累计调用额度')
        limit=data['call_limit']
        if limit is not None and (type(limit) is not int or not 0<=limit<=10000):
            raise ValueError('项目累计次数须是 0–10000；空白表示未设项目上限')
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():raise KeyError('没有此项目')
            counts=summary(db,pid)
            version(q.get('expected_version'),counts['revision'])
            if limit is not None and limit<counts['occupied']:
                raise ValueError('新额度不能低于已占用次数；如有明确未发的队列可先取消')
            db.execute('INSERT INTO project_call_budget VALUES(?,?,?) ON CONFLICT(project) DO UPDATE SET '
                       'call_limit=excluded.call_limit,revision=excluded.revision',(pid,limit,counts['revision']+1))
        return self.state(pid)
