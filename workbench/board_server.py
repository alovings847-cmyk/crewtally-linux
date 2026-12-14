"""Optional one-operation board proof; not a full four-layer product or permissions layer."""
import hashlib,json,re,sys
from contextlib import closing
from pathlib import Path
from groups_server import GroupWorkspace
from fixed_board_jobs import verify_group
from workspace_state import canon,keys,short
import exact_slots,server

def digest(v):return hashlib.sha256(canon(v).encode()).hexdigest()

def requirement(pid,slot,change,approval):
    """The original instruction is data, never a command or exported proof."""
    return {'project':pid,'group':slot['node'],'slot':slot['id'],'change':change['id'],
            'revision':change['rework'][slot['id']]['from']+1,'instruction':change['reason'],
            'approval':approval}

def change_status(project,events,paused):
    board=project['board_proof']
    slots={s['id']:s for s in project['slots']}
    delivered={(r['change_id'],r['group_id']) for r in board['inbox']}
    receipts=[]
    for change in board['level3_changes']:
        approval=digest(change)
        for key in change['rework']:
            s=slots.get(key)
            if not s:continue
            req=requirement(s['project'],s,change,approval)
            same=s['version']==req['revision']
            run=(s.get('run') or {}) if same else {}
            seen=events.get(run.get('id'),{})
            read=seen.get('change_read')
            got=seen.get('change_produced')
            read_ok=bool(read and read['note']==digest(req))
            produced=bool(read_ok and got and got['seq']>read['seq'] and run['state']=='completed'
                          and s.get('board_evidence') and got['note']==s['output']['sha256'])
            inbox=(change['id'],s['node']) in delivered
            if not same or run.get('superseded'):state='stale'
            elif produced:state='approved' if s['status']=='approved' else 'produced'
            elif run.get('state') in ('stopping','stopped','diagnosed'):state='interrupted'
            elif paused:state='paused'
            elif run.get('state')=='completed':state='unverified'
            elif read_ok:state='read'
            elif run:state='dispatched'
            else:state='inbox' if inbox else 'pending'
            receipts.append({'change':change['id'],'group':s['node'],'slot':key,'revision':req['revision'],
                             'requirement_sha256':digest(req),'status':state,'inbox':inbox,'run':run.get('id'),
                             'read_seq':read['seq'] if read_ok else None,'produced_seq':got['seq'] if produced else None,
                             'output_sha256':got['note'] if produced else None})
    return receipts

class BoardWorkspace(GroupWorkspace):
    def __init__(self,path,worker=None):
        super().__init__(path,worker)
        with closing(self.conn()) as d,d:
            d.executescript("""
              CREATE TABLE IF NOT EXISTS board_level3(change_id TEXT PRIMARY KEY REFERENCES slot_changes(id),
                project TEXT NOT NULL REFERENCES projects(id), body TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS board_outbox(change_id TEXT REFERENCES board_level3(change_id),
                group_id TEXT REFERENCES nodes(id), tier INTEGER NOT NULL CHECK(tier IN (1,2)), body TEXT NOT NULL,
                PRIMARY KEY(change_id,group_id,tier));
              CREATE TABLE IF NOT EXISTS board_inbox(change_id TEXT, group_id TEXT, tier INTEGER, body TEXT NOT NULL,
                PRIMARY KEY(change_id,group_id,tier),
                FOREIGN KEY(change_id,group_id,tier) REFERENCES board_outbox(change_id,group_id,tier));
              CREATE TABLE IF NOT EXISTS board_level4(project TEXT REFERENCES projects(id), request_id TEXT,
                kind TEXT NOT NULL, body TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                PRIMARY KEY(project,request_id));
              CREATE TABLE IF NOT EXISTS board_automation(change_id TEXT, group_id TEXT,
                tier INTEGER NOT NULL DEFAULT 2 CHECK(tier=2),
                kind TEXT NOT NULL CHECK(kind IN ('verify_reference','creative_judgment')),
                request TEXT NOT NULL, result TEXT,
                PRIMARY KEY(change_id,group_id,kind),
                FOREIGN KEY(change_id,group_id,tier) REFERENCES board_outbox(change_id,group_id,tier));
            """)

    def _dispatch_slot(self,c,pid,s,slots,sec,submission):
        # Bind only the registered local verifier. No extra model input, permissions,
        # tool or process. An old immutable dispatch intent must not be rewritten.
        if (s['version']>1 and self.sup.executor_kind=='fixed_local'
                and Path(self.sup.script)==Path(__file__).resolve().with_name('verified_local_worker.py')):
            prior=c.execute('SELECT job FROM slot_dispatch_intents WHERE slot=? AND revision=?',
                            (s['id'],s['version'])).fetchone()
            if prior and 'change_requirement' not in json.loads(prior[0]):
                return super()._dispatch_slot(c,pid,s,slots,sec,submission)
            rows=c.execute('SELECT l.body,c.fingerprint FROM board_level3 l JOIN slot_changes c '
                           'ON c.id=l.change_id AND c.project=l.project JOIN board_outbox o ON o.change_id=c.id '
                           'WHERE l.project=? AND o.group_id=? AND c.confirmed=1 ORDER BY l.rowid DESC',(pid,s['node']))
            for body,fp in rows:
                change=json.loads(body)
                if change['rework'].get(s['id'],{}).get('from')!=s['version']-1:continue
                if digest(change)!=fp:raise ValueError('原改令指纹不一致，未派发')
                submission=dict(submission,change_requirement=requirement(pid,s,change,fp))
                break
        return super()._dispatch_slot(c,pid,s,slots,sec,submission)

    def _slots(self,db,pid):
        rows=super()._slots(db,pid)
        for s in rows.values():
            proof=None
            if s['status'] in ('review','approved'):
                product=s['output']['content']
                info=product.get('board_report') if isinstance(product,dict) else None
                if isinstance(info,dict) and set(info)=={'version','work_done','content_sha256'}:
                    plain={k:v for k,v in product.items() if k!='board_report'}
                    if (type(info['version']) is int and info['version']==s['version']
                            and isinstance(info['work_done'],str) and 0<len(info['work_done'].strip())<=1200
                            and bool(plain) and info['content_sha256']==digest(plain)):
                        proof={'version':s['version'],'artifact_sha256':s['output']['sha256'],'work_done':info['work_done'],
                               'run_id':s['run']['id'],'locked_inputs':s['run']['inputs_read'],
                               'validation':'matched_bytes_and_locked_inputs','human_reviewed':s['output']['approved']}
                if not proof:
                    s['status']='evidence_pending'
            s['board_evidence']=proof
        return exact_slots.refresh_readiness(rows)

    def _event(self,db,project,kind,payload):
        super()._event(db,project,kind,payload)
        if kind!='change_approved':return
        # This executes in the same Workspace.action transaction as the version fence.
        change=payload['id']; target=payload['target']; affected=payload['rework']
        db.execute('INSERT INTO board_level3 VALUES(?,?,?)',(change,project,canon(payload)))
        owners=dict(db.execute('SELECT id,node FROM output_slots WHERE project=?',(project,)))
        source=owners[target]
        messages={(source,1):[{'edited_slot':target,'from':affected[target]['from']}]}
        for slot,impact in affected.items():
            if slot==target:continue
            path=impact['because']
            refs=[]
            for before,after in zip(path,path[1:]):
                row=db.execute('SELECT run,refs FROM slot_jobs WHERE slot=? AND revision=? ORDER BY attempt DESC LIMIT 1',
                               (after,affected[after]['from'])).fetchone()
                bound=json.loads(row['refs']).get(before) if row else None
                if not bound or bound['version']!=affected[before]['from']:
                    raise ValueError('板上影响没有原产物版本的绑定证据')
                read=self.sup.get(row['run'])['inputs_read'] or {}
                refs.append({'producer_slot':before,'consumer_slot':after,'run':row['run'],'binding':bound,
                             'input_consumption':'verified_read' if read.get(before)==bound else 'pinned_read_not_verified'})
            messages.setdefault((owners[slot],1 if owners[slot]==source else 2),[]).append({'affected_slot':slot,'path':refs})
        db.executemany('INSERT INTO board_outbox VALUES(?,?,?,?)',
                       [(change,node,tier,canon({'source_level':3,'reason':payload['reason'],'impact':body}))
                        for (node,tier),body in messages.items()])
        # Exactly one registered, read-only check per affected cross-group delivery.
        db.executemany("INSERT INTO board_automation(change_id,group_id,kind,request) VALUES(?,?,'verify_reference','{}')",
                       [(change,node) for node,tier in messages if tier==2])
        # No level-4 side effect here, regardless of how many delivery groups changed.

    def tick(self):
        super().tick()
        # Local delivery worker: scope-and-event key makes processing repeatable across normal restarts.
        with closing(self.conn()) as db,db:
            db.execute('INSERT OR IGNORE INTO board_inbox SELECT change_id,group_id,tier,body FROM board_outbox '
                       'WHERE NOT EXISTS (SELECT 1 FROM board_inbox i WHERE i.change_id=board_outbox.change_id '
                       'AND i.group_id=board_outbox.group_id AND i.tier=board_outbox.tier)')
            ready=db.execute("SELECT a.change_id,a.group_id,b.project,i.body FROM board_automation a "
                             "JOIN board_inbox i ON (i.change_id,i.group_id,i.tier)=(a.change_id,a.group_id,a.tier) "
                             "JOIN board_level3 b ON b.change_id=a.change_id "
                             "WHERE a.kind='verify_reference' AND a.result IS NULL ORDER BY a.rowid LIMIT 6").fetchall()
            for row in ready:
                result=verify_group(db,self.sup,row['project'],json.loads(row['body']))
                db.execute("UPDATE board_automation SET result=? WHERE change_id=? AND group_id=? "
                           "AND kind='verify_reference' AND result IS NULL",(canon(result),row['change_id'],row['group_id']))

    def state(self,pid=None):
        value=super().state(pid)
        if pid:
            with closing(self.conn()) as db:
                p=value['project']
                p['board_proof']={'level3_changes':[json.loads(r[0]) for r in db.execute(
                    'SELECT body FROM board_level3 WHERE project=? ORDER BY rowid',(pid,))]}
                for name,table in [('outbox','board_outbox'),('inbox','board_inbox')]:
                    p['board_proof'][name]=[dict(r)|{'body':json.loads(r['body'])} for r in db.execute(
                       'SELECT o.* FROM '+table+' o JOIN board_level3 b ON b.change_id=o.change_id WHERE b.project=? ORDER BY o.rowid',(pid,))]
                p['board_proof']['automation_jobs']=[
                    dict(r)|{'request':json.loads(r['request']),'result':json.loads(r['result']) if r['result'] else None}
                    for r in db.execute('SELECT a.* FROM board_automation a JOIN board_level3 b ON b.change_id=a.change_id '
                                        'WHERE b.project=? ORDER BY a.rowid',(pid,))]
                p['board_proof']['level4_summaries']=[dict(r)|{'body':json.loads(r['body'])} for r in db.execute(
                  'SELECT request_id,kind,body FROM board_level4 WHERE project=? ORDER BY rowid',(pid,))]
                if p['board_proof']['level3_changes']:
                    p['change_receipts']=change_status(p,self.sup.change_events(pid),
                        getattr(self,'restored_inspection_only',False))
        return value

    def request_creative_judgment(self,q):
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        p=q.get('payload',{});keys(p,['group_id','decision','required'])
        pid=q.get('project_id');change=q.get('entity_id');group=p.get('group_id')
        if not pid or not change or not isinstance(group,str):raise ValueError('需要现有批准变更和对应接收组')
        decision=short(p.get('decision'),1200)
        required=p.get('required',True)
        if type(required) is not bool:raise ValueError('创意待办需要明确是否必需')
        request=canon({'decision':decision,'required':required})
        with closing(self.conn()) as db,db:
            exists=db.execute('SELECT 1 FROM board_outbox o JOIN board_level3 b ON b.change_id=o.change_id '
                              'WHERE b.project=? AND o.change_id=? AND o.group_id=? AND o.tier=2',(pid,change,group)).fetchone()
            if not exists:raise KeyError('只能登记到此批准变更实际通知的接收组')
            old=db.execute("SELECT request FROM board_automation WHERE change_id=? AND group_id=? AND kind='creative_judgment'",
                           (change,group)).fetchone()
            if old:
                historic=json.loads(old[0])
                if historic.get('decision')!=decision or historic.get('required',True)!=required:
                    raise ValueError('已有这个裁决待办，不能悄悄更改')
            if not old:
                result={'category':'manual_or_model_needed','status':'awaiting_manual_judgment',
                        'external_model_successful_calls':0,'token_usage':None,'token_usage_status':'not_applicable'}
                db.execute("INSERT INTO board_automation(change_id,group_id,kind,request,result) VALUES(?,?,'creative_judgment',?,?)",
                           (change,group,request,canon(result)))
        return self.state(pid)

    summary_kinds=('progress','blocked','completed')
    def _summary_details(self,db,pid,status,slots,verified,kind):
        groups={r[0] for r in db.execute('SELECT id FROM nodes WHERE pid=?',(pid,))}
        all_delivered=(status=='active' and bool(slots) and len(verified)==len(slots)
                       and groups=={s['node'] for s in slots.values()})
        if kind=='completed' and not all_delivered:
            raise ValueError('有交付未完成、未审核或缺少验证依据，不能发布已完成')
        return {'verified_count':len(verified),'evidence_snapshot_sha256':digest(verified),
                'total_slots':len(slots),'all_delivered':all_delivered}

    def action(self,q):
        if q.get('action')=='request_creative_judgment':return self.request_creative_judgment(q)
        if q.get('action')!='publish_supervisor_summary':return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id')
        if not pid or q.get('entity_id') is not None:raise ValueError('概要必须针对整个项目')
        x=q.get('payload',{});keys(x,['request_id','kind','message'])
        rid=x.get('request_id');kind=x.get('kind')
        if not isinstance(rid,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,96}',rid) or kind not in self.summary_kinds:
            raise ValueError('概要编号或状态无效')
        message=short(x.get('message'),2000)
        fingerprint=digest([kind,message])
        with closing(self.conn()) as d,d:
            p=d.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
            if not p:raise KeyError('没有此项目')
            existing=d.execute('SELECT request_sha256 FROM board_level4 WHERE project=? AND request_id=?',(pid,rid)).fetchone()
            if existing:
                if existing[0]!=fingerprint:raise ValueError('概要编号已用于其他内容')
            else:
                slots=self._slots(d,pid)
                verified=[{'slot':s['id'],**s['board_evidence']} for s in slots.values()
                          if s['status']=='approved' and s['board_evidence']]
                data=self._summary_details(d,pid,p['status'],slots,verified,kind)
                d.execute('INSERT INTO board_level4 VALUES(?,?,?,?,?)',(pid,rid,kind,canon({'message':message,**data}),fingerprint))

        return self.state(pid)

if __name__=='__main__':
    server.ROOT=Path(__file__).resolve().parent/'groups'
    exact_slots.ExactWorkspace=BoardWorkspace
    if '--exact-slots' not in sys.argv:sys.argv.append('--exact-slots')
    server.main()
