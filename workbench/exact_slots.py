import sqlite3,json,hashlib,time
from contextlib import closing
from workspace_state import Workspace,canon,uid,short,version,keys
from workflow import impact_paths
from handoff_card import create as build_handoff_card

ACTIVE={'starting','running','stopping'}
FENCE='output slot revision superseded'
ACTIONS={'add_slot','start_slot','review_slot','return_slot','propose_change','approve_change','diagnose_slot','handoff_slot','recheck_archive_slot'}

def refresh_readiness(slots):
    for slot in slots.values():
        if not slot['run']:
            slot['status']='ready' if all(slots[d]['status']=='approved' for d in slot['inputs']) else 'waiting'
    return slots


def delivery_task_id(slot,revision):
    # The slot id is a workspace-wide key. Handoffs do not change its revision.
    return f'{slot}:v{revision}'


def digest(value):
    return hashlib.sha256(canon(value).encode()).hexdigest()


def input_refs(s,slots):
    return {sid:{'version':slots[sid]['version'],'sha256':slots[sid]['output']['sha256']}
            for sid in s['inputs']}

def pinned_inputs(s,slots):
    # A confirmation is scoped to this project, exact target edition, and the
    # version and approval digest of every source (even for identical bytes).
    return digest({'project':s['project'],'target':s['id'],'revision':s['version'],'inputs':input_refs(s,slots)})

class ExactWorkspace(Workspace):
    required_handoff_card=False
    def __init__(self,path,test_worker=None):
        super().__init__(path,test_worker)
        with closing(self.conn()) as c,c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS output_slots(
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), node TEXT NOT NULL REFERENCES nodes(id),
                name TEXT NOT NULL, refs TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                reason TEXT NOT NULL DEFAULT '', UNIQUE(node,name)
            );
            CREATE TABLE IF NOT EXISTS slot_jobs(
                slot TEXT NOT NULL REFERENCES output_slots(id), revision INTEGER NOT NULL,
                run TEXT NOT NULL UNIQUE, refs TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(slot,revision,attempt)
            );
            CREATE TABLE IF NOT EXISTS slot_dispatch_intents(
                slot TEXT NOT NULL REFERENCES output_slots(id), revision INTEGER NOT NULL,
                job TEXT NOT NULL, refs TEXT NOT NULL, timeout REAL NOT NULL,
                PRIMARY KEY(slot,revision)
            );
            CREATE TABLE IF NOT EXISTS slot_approvals(
                run TEXT PRIMARY KEY REFERENCES slot_jobs(run), hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS slot_contracts(
                slot TEXT PRIMARY KEY REFERENCES output_slots(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('business','verification')),
                acceptance TEXT NOT NULL, required INTEGER NOT NULL CHECK(required IN (0,1)));
            CREATE TABLE IF NOT EXISTS slot_draft_returns(
                run TEXT PRIMARY KEY REFERENCES slot_jobs(run), old_sha256 TEXT NOT NULL,
                reason TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS slot_changes(
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), preview TEXT NOT NULL,
                fingerprint TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS slot_events(
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), kind TEXT NOT NULL,
                payload TEXT NOT NULL, recorded_at REAL
            );
            """)
            if 'recorded_at' not in {r['name'] for r in c.execute('PRAGMA table_info(slot_events)')}:
                c.execute('ALTER TABLE slot_events ADD COLUMN recorded_at REAL')
            c.execute('CREATE INDEX IF NOT EXISTS slot_events_digest ON slot_events(project,recorded_at)')
            # Preserve v0.4 attempts and their approvals under one new run-history schema.
            if 'attempt' not in {r['name'] for r in c.execute('PRAGMA table_info(slot_jobs)')}:
                c.execute('BEGIN IMMEDIATE')
                c.execute('CREATE TABLE slot_jobs_next(slot TEXT NOT NULL REFERENCES output_slots(id), revision INTEGER NOT NULL, '
                          'run TEXT NOT NULL UNIQUE, refs TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(slot,revision,attempt))')
                c.execute('INSERT INTO slot_jobs_next SELECT *,1 FROM slot_jobs')
                c.execute('CREATE TABLE slot_approvals_next(run TEXT PRIMARY KEY REFERENCES slot_jobs_next(run), hash TEXT NOT NULL)')
                c.execute('INSERT INTO slot_approvals_next SELECT * FROM slot_approvals')
                c.execute('DROP TABLE slot_approvals')
                c.execute('DROP TABLE slot_jobs')
                c.execute('ALTER TABLE slot_jobs_next RENAME TO slot_jobs')
                c.execute('ALTER TABLE slot_approvals_next RENAME TO slot_approvals')
            c.execute('CREATE TABLE IF NOT EXISTS slot_handoff_intents(prior TEXT PRIMARY KEY REFERENCES slot_jobs(run))')
            c.execute('CREATE TABLE IF NOT EXISTS slot_handoff_cards(prior TEXT PRIMARY KEY REFERENCES slot_jobs(run), '
                      'card TEXT NOT NULL, sha256 TEXT NOT NULL)')
        if not getattr(self,'restored_inspection_only',False):
            self.reconcile()
            if self.required_handoff_card:self.sup.recover_unfed_slots()
            self.sup.tick()

    def reconcile(self):
        # A durable version fence is written first. Stopping OS processes is safely repeatable.
        with closing(self.conn()) as c,c:
            pending=c.execute('SELECT i.*,s.project FROM slot_dispatch_intents i JOIN output_slots s ON s.id=i.slot '
                              'LEFT JOIN slot_jobs j ON j.slot=i.slot AND j.revision=i.revision WHERE j.run IS NULL').fetchall()
            for intent in pending:
                run=self.sup.find_request(intent['project'],intent['slot'],'slot:'+str(intent['revision']))
                if run:
                    self._link(c,intent['project'],intent['slot'],intent['revision'],run['id'],intent['refs'],'slot_dispatch_recovered')
            handoffs=c.execute('SELECT j.*,s.project FROM slot_handoff_intents i JOIN slot_jobs j ON j.run=i.prior '
                               'JOIN output_slots s ON s.id=j.slot '
                               'LEFT JOIN slot_jobs successor ON successor.slot=j.slot AND successor.revision=j.revision '
                               'AND successor.attempt=j.attempt+1 WHERE successor.run IS NULL').fetchall()
            for prior in handoffs:
                run=self.sup.find_request(prior['project'],prior['slot'],'slot-handoff:'+prior['run'])
                if run:
                    if run['predecessor']!=prior['run']:raise RuntimeError('继任运行父级不匹配')
                    self._link(c,prior['project'],prior['slot'],prior['revision'],run['id'],prior['refs'],
                               'slot_handoff_recovered',prior['attempt']+1,prior['run'])
        with closing(self.conn()) as c:
            jobs=[x[0] for x in c.execute(
                "SELECT j.run FROM slot_jobs j JOIN output_slots s ON s.id=j.slot WHERE j.revision<s.revision"
            )]
        for run in jobs:
            r=self.sup.get(run)
            if not r['superseded'] or r['state'] in ACTIVE:
                self.sup.revoke(run,FENCE)

    explicit_slot_contracts=False

    def _can_add_slot(self,c,project,pid,node,p):
        return project=='draft' and not p.get('recover_empty')

    def _before_slot_dispatch(self,c,pid,s,p):
        if any(p.get(k) is not None for k in ('artifact_text','artifact_files','artifact_upload','workspace_tool')):
            raise ValueError('此入口不接收业务产物')
        return {}

    def _authorize_slot_handoff(self,c,s):
        """Policy may reject a new handoff before its durable intent is written."""

    def _can_recheck_archive(self,c,s):
        return False  # Requires the registered local tool and its explicit policy.

    @staticmethod
    def _approved_slot_inputs(s,slots):
        return {d:{'version':slots[d]['version'],'sha256':slots[d]['output']['sha256'],
                   'content':slots[d]['output']['content']} for d in s['inputs']}

    def _dispatch_slot(self,c,pid,s,slots,sec,submission):
        e,v=s['id'],s['version']
        inputs=self._approved_slot_inputs(s,slots)
        refs={i:{k:a[k] for k in ('version','sha256')} for i,a in inputs.items()}
        job=canon({'kind':'approved-output-inputs','slot':s['name'],'revision':v,'note':s['reason'],'inputs':inputs,
                   **submission})
        refs=canon(refs)
        c.execute('INSERT OR IGNORE INTO slot_dispatch_intents VALUES(?,?,?,?,?)',(e,v,job,refs,sec))
        intent=c.execute('SELECT job,refs,timeout FROM slot_dispatch_intents WHERE slot=? AND revision=?',(e,v)).fetchone()
        if tuple(intent)!=(job,refs,sec):
            raise ValueError('此版本已有派发意图，请保持原时限并刷新')
        c.commit()  # Record the authorization and exact inputs before any process can start.
        run=self.sup.start(pid,e,job,timeout_s=sec,request_id='slot:'+str(v))
        self._link(c,pid,e,v,run['id'],refs,'slot_started')

    def _slots(self,c,pid):
        slots={}
        runs={r['id']:r for r in self.sup.list_runs(pid)}
        rows=list(c.execute("SELECT s.*,k.kind delivery_kind,k.acceptance,k.required FROM output_slots s "
                            "LEFT JOIN slot_contracts k ON k.slot=s.id WHERE s.project=? ORDER BY s.rowid",(pid,)))
        for s in rows:
            job=c.execute('SELECT * FROM slot_jobs WHERE slot=? AND revision=? ORDER BY attempt DESC LIMIT 1',(s['id'],s['revision'])).fetchone()
            run=runs.get(job['run']) if job else None
            deps=json.loads(s['refs'])
            refs=json.loads(job['refs']) if job else {}
            reads=run['inputs_read'] if run else None
            out=None
            status=run['state'] if run else 'waiting'
            if run and status=='completed':
                if reads is not None and refs==reads:
                    h=digest(run['result'])
                    ap=c.execute('SELECT hash FROM slot_approvals WHERE run=?',(run['id'],)).fetchone()
                    out={'content':run['result'],'sha256':h,'version':s['revision'],'approved':bool(ap and ap[0]==h)}
                    status='approved' if out['approved'] else 'review'
                    if not out['approved'] and c.execute('SELECT 1 FROM slot_draft_returns WHERE run=?',(run['id'],)).fetchone():
                        status='draft_returned'
                else: status='invalid_receipt'
            slots[s['id']]={**dict(s),'inputs':deps,'version':s['revision'],'status':status,'run':run,'output':out,'bound_inputs':refs,'attempt':job['attempt'] if job else None}
            slots[s['id']].pop('refs')
            returned=c.execute('SELECT r.run,r.old_sha256,r.reason,r.at,j.revision,j.attempt FROM slot_draft_returns r '
                               'JOIN slot_jobs j ON j.run=r.run WHERE j.slot=? ORDER BY j.revision DESC,j.attempt DESC LIMIT 1',(s['id'],)).fetchone()
            if returned:slots[s['id']]['last_return']=dict(returned)
        return refresh_readiness(slots)

    def state(self,pid=None):
        state=super().state(pid)
        if pid:
            with closing(self.conn()) as c:
                p=state['project']
                p['slots']=list(self._slots(c,pid).values())
                p['usage_ledger']=self.sup.project_usage(pid)
                p['slot_events']=[dict(r)|{'payload':json.loads(r['payload'])} for r in c.execute(
                    'SELECT seq,kind,payload,recorded_at FROM slot_events WHERE project=? ORDER BY seq',(pid,))]
                audits={r['id']:r for r in self.sup.list_runs(pid)}
                p['slot_history']=[
                    {'slot':j['slot'],'version':j['revision'],'state':audits[j['run']]['state'],'run':j['run'],
                     'attempt':j['attempt'],'inputs_read':audits[j['run']]['inputs_read'],'approved_sha256':j['hash'],
                     'cause':audits[j['run']]['cause'],'checkpoint':audits[j['run']]['checkpoint'],
                     'stop_reason':audits[j['run']]['stop_reason'],'predecessor':audits[j['run']]['predecessor']}
                    for j in c.execute('SELECT j.*,a.hash FROM slot_jobs j JOIN output_slots s ON s.id=j.slot '
                                       'LEFT JOIN slot_approvals a ON a.run=j.run WHERE s.project=? AND (j.revision<s.revision OR EXISTS '
                                       '(SELECT 1 FROM slot_jobs k WHERE k.slot=j.slot AND k.revision=j.revision AND k.attempt>j.attempt)) '
                                       'ORDER BY j.rowid',(pid,))
                ]
                if self.required_handoff_card:
                    for s in p['slots']:s['task_id']=delivery_task_id(s['id'],s['version'])
                    for h in p['slot_history']:h['task_id']=delivery_task_id(h['slot'],h['version'])
                    p['handoff_cards']={}
                    for r in c.execute('SELECT h.*,j.slot FROM slot_handoff_cards h JOIN slot_jobs j ON j.run=h.prior '
                                       'JOIN output_slots s ON s.id=j.slot WHERE s.project=? ORDER BY h.rowid',(pid,)):
                        card=json.loads(r['card'])
                        saved=card['saved_approved_work']
                        if saved:saved.pop('content',None)
                        p['handoff_cards'][r['prior']]={'sha256':r['sha256'],'card':card}
                p['pending_changes']=[json.loads(r['preview'])|{'fingerprint':r['fingerprint']} for r in c.execute(
                    'SELECT preview,fingerprint FROM slot_changes WHERE project=? AND confirmed=0 ORDER BY rowid',(pid,))]
        return state

    def _link(self,c,pid,slot,rev,run,refs,kind,attempt=1,prior=None):
        c.execute('INSERT INTO slot_jobs(slot,revision,run,refs,attempt) VALUES(?,?,?,?,?)',(slot,rev,run,refs,attempt))
        self._event(c,pid,kind,{'slot':slot,'revision':rev,'run':run,'refs':json.loads(refs),
                               'attempt':attempt,'predecessor':prior})

    def _event(self,c,pid,k,p):
        c.execute('INSERT INTO slot_events(project,kind,payload,recorded_at) VALUES(?,?,?,?)',(pid,k,canon(p),time.time()))

    def _preview(self,slots,change_id,target,reason):
        # Follow current bindings, not just declared dependencies: unopened descendants
        # cannot contain stale work. The path algorithm is shared with the original kernel.
        graph={i:[d for d in s['bound_inputs'] if s['bound_inputs'][d]['version']==slots[d]['version']]
               for i,s in slots.items()}
        paths=impact_paths(graph,[target])
        future=impact_paths({i:s['inputs'] for i,s in slots.items()},[target])
        waiting=set(future)-set(paths)
        return {'id':change_id,'target':target,'reason':reason,
                'rework':{i:{'from':slots[i]['version'],'because':path,
                             'run':(slots[i]['run'] or {}).get('id'),
                             'approved_sha256':(slots[i]['output'] or {}).get('sha256') if slots[i]['status']=='approved' else None}
                          for i,path in sorted(paths.items())},
                'waiting':sorted(waiting),
                'keep':sorted(set(slots)-set(paths)-waiting)}

    def _store_change_preview(self,c,pid,slots,cid,target,reason):
        preview=self._preview(slots,cid,target,reason)
        fingerprint=digest(preview)
        c.execute('INSERT INTO slot_changes VALUES(?,?,?,?,0)',(cid,pid,canon(preview),fingerprint))
        self._event(c,pid,'change_proposed',{'change':cid,'fingerprint':fingerprint})
        return preview,fingerprint

    def _apply_confirmed_change(self,c,pid,slots,cid,fingerprint):
        req=c.execute('SELECT * FROM slot_changes WHERE id=? AND project=?',(cid,pid)).fetchone()
        if not req:raise KeyError('不是本项目改令')
        if fingerprint!=req['fingerprint']:raise ValueError('审核指纹不匹配')
        preview=json.loads(req['preview'])
        if req['confirmed']:return preview
        if self._preview(slots,cid,preview['target'],preview['reason'])!=preview:
            raise ValueError('预览过期，请重新生成')
        c.executemany('UPDATE output_slots SET revision=revision+1,reason=? WHERE id=?',
                      [(preview['reason'] if i==preview['target'] else '',i) for i in preview['rework']])
        c.execute('UPDATE slot_changes SET confirmed=1 WHERE id=?',(cid,))
        self._event(c,pid,'change_approved',preview)
        return preview

    def tick(self):
        self.reconcile()
        self.sup.tick()

    def action(self,q):
        act=q.get('action')
        if not isinstance(act,str) or act not in ACTIONS:
            # Exact-mode nodes cannot bypass proper input pinning through the legacy runner.
            if act in ('start_run','review') and q.get('project_id'):
                with closing(self.conn()) as c:
                    if c.execute('SELECT 1 FROM output_slots WHERE project=? AND node=?',
                                 (q['project_id'],q.get('entity_id'))).fetchone():
                        raise ValueError('此节点已启用产物槽，请从产物槽执行审核')
            if act=='add_node' and q.get('project_id') and isinstance(q.get('payload'),dict):
                deps=q['payload'].get('dependencies',[])
                if isinstance(deps,list):
                    with closing(self.conn()) as c:
                        slot_nodes={r[0] for r in c.execute('SELECT node FROM output_slots WHERE project=?',(q['project_id'],))}
                        if any(isinstance(d,str) and d in slot_nodes for d in deps):
                            raise ValueError('产物槽依赖须由具体输出槽配置')
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        if not pid or not e:raise KeyError('缺少项目或目标')
        keys(p,{'add_slot':['name','inputs','delivery_kind','acceptance','required','recover_empty'],'start_slot':['timeout_s','artifact_text','artifact_files','artifact_upload','workspace_tool'],
               'review_slot':['sha256','run_id'],'return_slot':['sha256','run_id','attempt','reason'],
               'diagnose_slot':['run_id','run_version','reason','card'],'handoff_slot':['run_id','run_version','card_sha256'],
               'recheck_archive_slot':['run_id','run_version','card_sha256'],
               'propose_change':['reason'],'approve_change':['fingerprint']}[act])
        with closing(self.conn()) as c,c:
            project=c.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
            if not project:raise KeyError('无此项目')
            slots=self._slots(c,pid)
            if act=='add_slot':
                n=next((n for n in super().state(pid)['project']['nodes'] if n['id']==e),None)
                if not n: raise KeyError('节点不属于本项目')
                version(v,n['version'])
                other_deps=c.execute('SELECT deps FROM nodes WHERE pid=? AND id!=?',(pid,e))
                if n['run'] or n['dependencies'] or any(e in json.loads(x[0]) for x in other_deps):
                    raise ValueError('产物槽与旧节点派发模式不能混用')
                if not self._can_add_slot(c,project[0],pid,e,p):raise ValueError('只在开工前配置，或显式补齐旧版空分组')
                ins=p.get('inputs',[])
                if not isinstance(ins,list) or any(not isinstance(i,str) or i not in slots for i in ins) or len(set(ins))!=len(ins):
                    raise ValueError('输入必须是本项目不同的已有输出槽')
                sid=uid()
                c.execute('INSERT INTO output_slots(id,project,node,name,refs) VALUES(?,?,?,?,?)',
                          (sid,pid,e,short(p.get('name'),120),canon(ins)))
                if self.explicit_slot_contracts or 'delivery_kind' in p:
                    kind=p.get('delivery_kind','business')
                    if kind not in ('business','verification') or type(p.get('required',True)) is not bool:
                        raise ValueError('交付类别或必交确认无效')
                    criteria=short(p.get('acceptance'),1200)
                    c.execute('INSERT INTO slot_contracts VALUES(?,?,?,?)',(sid,kind,criteria,int(p.get('required',True))))
                c.execute('UPDATE nodes SET version=version+1 WHERE id=?',(e,))
                c.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,))
            elif act=='approve_change':
                self._apply_confirmed_change(c,pid,slots,e,p.get('fingerprint'))
            else:
                s=slots.get(e)
                if not s:raise KeyError('不是本项目产物槽')
                version(v,s['version'])
                if project[0]!='active': raise ValueError('开工前禁止执行产物槽')
                if act=='start_slot':
                    if s['status']!='ready':raise ValueError('仍有任务或上游未获审核')
                    sec=p.get('timeout_s',1800)
                    if type(sec) not in (int,float) or not (1 if self.test else 1800)<=sec<=3600:
                        raise ValueError('超时时长不符')
                    self._dispatch_slot(c,pid,s,slots,sec,self._before_slot_dispatch(c,pid,s,p))
                elif act=='return_slot':
                    out=s['output'];run=s['run']
                    if (s['status']!='review' or not out or out['approved'] or p.get('sha256')!=out['sha256']
                        or not run or p.get('run_id')!=run['id'] or type(p.get('attempt')) is not int or p['attempt']!=s['attempt']):
                        raise ValueError('只能退回当前待审初稿，需匹配版本、尝试、运行和产物指纹')
                    reason=short(p.get('reason'),2000)
                    c.execute('INSERT INTO slot_draft_returns VALUES(?,?,?,?)',(run['id'],out['sha256'],reason,time.time()))
                    # This edition has never unlocked a consumer. Keep the old run and its exact rejected hash
                    # on history, give corrected draft a fresh version under the regular durable dispatch path.
                    c.execute('UPDATE output_slots SET revision=revision+1,reason=? WHERE id=?',(reason,e))
                    self._event(c,pid,'draft_returned',{'slot':e,'revision':v,'attempt':s['attempt'],
                                'run':run['id'],'sha256':out['sha256'],'reason':reason})
                elif act=='review_slot':
                    if s['status']!='review' or p.get('sha256')!=s['output']['sha256']:
                        raise ValueError('只能审核当前版与匹配指纹的产物')
                    run=s['run']['id']
                    if (s['attempt']>1 or 'run_id' in p) and p.get('run_id')!=run:
                        raise ValueError('审核必须绑定当前接手的运行')
                    c.execute('INSERT INTO slot_approvals VALUES(?,?)',(run,p['sha256']))
                    self._event(c,pid,'output_approved',{'slot':e,'revision':v,'run':run,'sha256':p['sha256']})
                elif act in ('diagnose_slot','handoff_slot','recheck_archive_slot'):
                    run=s['run']
                    if not run or run['id']!=p.get('run_id') or run['superseded']:
                        raise ValueError('须选择此版本的当前运行')
                    version(p.get('run_version'),run['version'])
                    # A handoff is a new attempt at exactly the same revisions and hashes.
                    for dep,ref in s['bound_inputs'].items():
                        src=slots[dep]
                        if src['status']!='approved' or (src['version'],src['output']['sha256'])!=(ref['version'],ref['sha256']):
                            raise ValueError('上游已变，旧运行不可接手')
                    if act=='diagnose_slot':
                        cause=short(p.get('reason'),2000)
                        stored_card=None
                        supplement=run['state']=='diagnosed' and self.required_handoff_card
                        if supplement and (run['cause']!=cause or c.execute('SELECT 1 FROM slot_handoff_cards WHERE prior=?',(run['id'],)).fetchone()):
                            raise ValueError('只能为旧诊断补一张交接单，不能修改已登记的原因')
                        if self.required_handoff_card or 'card' in p:
                            stored_card=build_handoff_card(c,self.sup,s,slots,run,cause,p.get('card',{}))
                            c.execute('INSERT INTO slot_handoff_cards VALUES(?,?,?) ON CONFLICT(prior) DO UPDATE '
                                      'SET card=excluded.card,sha256=excluded.sha256',
                                      (run['id'],canon(stored_card['card']),stored_card['sha256']))
                            c.commit()
                        if not supplement:self.sup.diagnose(run['id'],cause)
                        self._event(c,pid,'slot_diagnosed',{'slot':e,'revision':v,'attempt':s['attempt'],'run':run['id'],'cause':cause,
                                    'card_sha256':stored_card['sha256'] if stored_card else None})
                    else:
                        if run['state']!='diagnosed' or not run['cause']:
                            raise ValueError('确认原进程退出并写明原因后才能接手')
                        rec=c.execute('SELECT card,sha256 FROM slot_handoff_cards WHERE prior=?',(run['id'],)).fetchone()
                        bundle={'card':json.loads(rec['card']),'sha256':rec['sha256']} if rec else None
                        if self.required_handoff_card and not bundle:
                            raise ValueError('没有交接单，不能接手')
                        if bundle and p.get('card_sha256')!=bundle['sha256']:
                            raise ValueError('请核对当前交接单指纹后再确认')
                        if act=='recheck_archive_slot':
                            # The unsuccessful edition never released a consumer. Fence it, preserve
                            # its evidence, and return to an empty slot. Never dispatch from here.
                            if not bundle or not self._can_recheck_archive(c,s):
                                raise ValueError('只可为授权已失效且完成诊断的本机归档重新核对')
                            c.execute('UPDATE output_slots SET revision=revision+1 WHERE id=?',(e,))
                            self._event(c,pid,'archive_grant_retired',{'slot':e,'revision':v,'run':run['id'],
                                        'card_sha256':bundle['sha256'],'new_revision':v+1})
                        else:
                            self._authorize_slot_handoff(c,s)
                            c.execute('INSERT OR IGNORE INTO slot_handoff_intents VALUES(?)',(run['id'],))
                            c.commit()
                            successor=self.sup.handoff(run['id'],request_id='slot-handoff:'+run['id'],handoff_bundle=bundle)
                            self._link(c,pid,e,v,successor['id'],canon(s['bound_inputs']),
                                       'slot_handoff_started',s['attempt']+1,run['id'])
                elif act=='propose_change':
                    if s['status']!='approved':raise ValueError('仅已审核的当前输出可提改令')
                    preview,finger=self._store_change_preview(c,pid,slots,uid(),e,short(p.get('reason'),2000))
        if act in ('approve_change','return_slot','recheck_archive_slot'):
            self.reconcile()
        result=self.state(pid)
        if act=='propose_change':
            result['pending_change']=preview|{'fingerprint':finger}
        return result
