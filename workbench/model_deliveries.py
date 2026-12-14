
"""Route one explicitly authorized text draft into the existing proof-and-review workflow."""
from contextlib import closing
import hashlib,json,re,time
from exact_slots import digest,input_refs
from workspace_state import canon,keys,short,uid,version

class ModelDeliveries:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS slot_model_requests(
                    call TEXT PRIMARY KEY REFERENCES role_model_calls(note), project TEXT NOT NULL REFERENCES projects(id),
                    slot TEXT NOT NULL REFERENCES output_slots(id), revision INTEGER NOT NULL, client_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, prompt TEXT NOT NULL, refs TEXT NOT NULL, disposition TEXT NOT NULL,
                    UNIQUE(project,client_id));
                CREATE UNIQUE INDEX IF NOT EXISTS slot_one_open_model_request ON slot_model_requests(slot)
                    WHERE disposition='open';
            """)

    @staticmethod
    def _slot_refs(s,slots):
        for d in s['inputs']:
            source=slots[d]
            if source['status']!='approved' or not source['board_evidence']:return None
        return input_refs(s,slots)

    def action(self,q):
        act=q.get('action')
        if act not in ('request_model_draft','cancel_model_draft'):
            if act=='start_slot' and q.get('entity_id'):
                with closing(self.conn()) as c:
                    if c.execute("SELECT 1 FROM slot_model_requests WHERE project=? AND slot=? AND disposition='open'",
                                 (q.get('project_id'),q['entity_id'])).fetchone():
                        raise ValueError('先停止本轮模型初稿请求，再手工提交成品')
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');slot=q.get('entity_id');rev=q.get('expected_version');p=q.get('payload',{})
        with closing(self.conn()) as db,db:
            if act=='request_model_draft':db.execute('BEGIN IMMEDIATE')
            status=db.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
            slots=self._slots(db,pid) if status else {}
            s=slots.get(slot)
            if not s:raise KeyError('没有这个交付项')
            version(rev,s['version'])
            if act=='cancel_model_draft':
                keys(p,['call_id'])
                call=p.get('call_id')
                asked=db.execute('SELECT disposition FROM slot_model_requests WHERE project=? AND slot=? AND revision=? AND call=?',
                                 (pid,slot,rev,call)).fetchone() if isinstance(call,str) else None
                if not asked:raise ValueError('只可停止本项目当前版本的初稿请求')
                will_cancel=asked['disposition'] in ('open','cancelled')
                if asked['disposition']=='open':
                    db.execute("UPDATE slot_model_requests SET disposition='cancelled' WHERE call=?",(call,))
                    self.record_role_cancel(db,call)
                    self._event(db,pid,'draft_model_cancelled',{'slot':slot,'revision':rev,'call':call})
            else:
                keys(p,['instruction','client_id','binding_revision','inputs_sha256'])
                request=p.get('client_id')
                if not isinstance(request,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}',request):
                    raise ValueError('模型初稿需要稳定提交编号')
                instruction=short(p.get('instruction'),2000)
                identity=digest([slot,rev,instruction])
                old=db.execute('SELECT fingerprint FROM slot_model_requests WHERE project=? AND client_id=?',(pid,request)).fetchone()
                if old:
                    if old[0]!=identity:raise ValueError('重复提交编号不属于同一请求')
                    return self.state(pid)
                if status[0]!='active' or s['delivery_kind']!='business' or s['status']!='ready' or s['run']:
                    raise ValueError('只可为已开工、上游通过、尚未提交的本版业务交付申请初稿')
                if db.execute('SELECT 1 FROM slot_dispatch_intents WHERE slot=? AND revision=?',(slot,rev)).fetchone():
                    raise ValueError('此版交付已有派发授权')
                group='group:'+s['node'];binding=self.checked_binding(db,group,p)
                if not binding.get('model'):raise ValueError('请先为该命名组配置本机模型')
                if binding['used']>=binding['request_limit']:raise ValueError('该分组累计模型额度已用完')
                refs=self._slot_refs(s,slots)
                if refs is None:raise ValueError('还有上游未审核或缺少读取证据')
                if refs and (not s.get('approved_inputs_sha256') or p.get('inputs_sha256')!=s['approved_inputs_sha256']):
                    raise ValueError('上游批准版已变更或未经核对，未发送。请关闭后重新核对本轮输入。')
                data=[]
                for d,ref in refs.items():
                    source=slots[d]
                    content=source['output']['content']
                    attrs={'名称':source['name'],'版本':ref['version'],'批准交付指纹':ref['sha256']}
                    if content.get('files'):
                        # A file is not text consent. Never forward internal storage
                        # attributes, future extra metadata, or a file's contents.
                        attrs['仅附件清单，不含文件内容']=[{k:f[k] for k in ('path','size','sha256')} for f in content['files']]
                    else:attrs['已批准正文']=content.get('text','')
                    data.append(attrs)
                prompt=canon({'交付名称':s['name'],'交付版本':rev,'验收要求':s['acceptance'],
                             '当前用户要求':instruction,'退回或返工要求':s['reason'],'本轮已批准输入':data})
                if len(prompt)>16000:raise ValueError('本项目批准输入过长，不能安全地整段进入本机模型；请手工提交或重新限定交付范围')
                call=uid()
                self.queue_role(db,call,pid,'delivery:'+slot,group)
                booked=db.execute('SELECT status FROM role_model_calls WHERE note=?',(call,)).fetchone()
                if not booked:raise ValueError('本组模型未配置')
                blocked=booked['status']=='project_budget_blocked'
                db.execute("INSERT INTO slot_model_requests VALUES(?,?,?,?,?,?,?,?,?)",
                           (call,pid,slot,rev,request,identity,prompt,canon(refs),'project_budget_blocked' if blocked else 'open'))
                self._event(db,pid,'draft_model_budget_blocked' if blocked else 'draft_model_authorized',
                    {'slot':slot,'revision':rev,'call':call,'refs':refs,'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest()})
        if act=='cancel_model_draft' and will_cancel:self.cancel_pending_draft_call(pid,call)
        return self.state(pid)

    def cancel_pending_draft_call(self,pid,call):
        with closing(self.conn()) as db:
            existing=db.execute('SELECT status FROM role_model_calls WHERE project=? AND note=?',(pid,call)).fetchone()
        if existing and existing[0] in ('queued','running'):
            super().action({'action':'cancel_role_call','project_id':pid,'entity_id':call,'payload':{}})

    def before_role_dispatch(self,db,row):
        if not row['thread'].startswith('delivery:'):return super().before_role_dispatch(db,row)
        req=db.execute('SELECT * FROM slot_model_requests WHERE call=?',(row['note'],)).fetchone()
        if not req or req['disposition']!='open':return 'delivery_revoked'
        slots=self._slots(db,req['project'])
        s=slots[req['slot']]
        if (s['version']!=req['revision'] or s['status']!='ready' or s['run'] or
                canon(self._slot_refs(s,slots))!=req['refs']):
            return 'delivery_inputs_changed'

    def role_job(self,db,row,b):
        if not row['thread'].startswith('delivery:'):return super().role_job(db,row,b)
        prompt=db.execute('SELECT prompt FROM slot_model_requests WHERE call=?',(row['note'],)).fetchone()[0]
        return {'call':row['note'],'role':'delivery','turns':[{'role':'user','content':prompt}],
                **{k:b[k] for k in ('base_url','model','max_tokens') if k in b}}

    @staticmethod
    def _model_source(row,result):
        text=result['text']
        return {'call':row['call'],'run':row['run'],'role':row['role'],'model':row['model'],'provider_ref':result.get('reference'),
                'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),
                'prompt_sha256':hashlib.sha256(row['prompt'].encode()).hexdigest()} | (
                    {'provider':result['provider']} if result.get('provider') not in (None,'loopback') else {})

    def _valid_model_source(self,c,s,intent,record):
        source=intent['model_source']
        row=c.execute("""SELECT q.*,m.run,m.role,m.model,m.status,m.result FROM slot_model_requests q
            JOIN role_model_calls m ON m.note=q.call WHERE q.call=? AND q.slot=? AND q.project=? AND q.revision=?""",
            (source.get('call'),s['id'],s['project'],s['version'])).fetchone()
        if not row or row['status']!='completed' or row['disposition'] not in ('open','submitted'):
            return False
        result=json.loads(row['result'])
        return (result['text']==intent.get('business_artifact') and source==self._model_source(row,result)
                and record.get('provenance')=='model_draft' and record.get('model_source')==source
                and row['role']=='group:'+s['node'] and json.loads(row['refs'])==s['bound_inputs'])

    def tick(self):
        super().tick()
        with closing(self.conn()) as db,db:
            done=db.execute("""SELECT q.*,m.run,m.role,m.model,m.status,m.result FROM slot_model_requests q
                JOIN role_model_calls m ON m.note=q.call
                WHERE q.disposition='open' AND m.status NOT IN ('queued','running') ORDER BY q.rowid""").fetchall()
            for row in done:
                slots=self._slots(db,row['project'])
                s=slots[row['slot']]
                result=json.loads(row['result']) if row['result'] else {}
                actual=row['status'];disposition='failed'
                if actual=='completed' and result.get('text','').strip():
                    if s['version']==row['revision'] and s['run']:
                        # A restart after the idempotent deterministic dispatch and before disposition.
                        i=db.execute("SELECT job FROM slot_dispatch_intents WHERE slot=? AND revision=?",(s['id'],s['version'])).fetchone()
                        disposition=('submitted' if i and json.loads(i[0]).get('model_source',{}).get('call')==row['call'] else 'stale')
                    elif (s['version']==row['revision'] and not s['run'] and s['status']=='ready'
                          and canon(self._slot_refs(s,slots))==row['refs']):
                        src=self._model_source(row,result)
                        try:
                            self._dispatch_slot(db,row['project'],s,slots,1800,{'delivery_kind':'business',
                                'business_artifact':result['text'],'acceptance':s['acceptance'],'model_source':src})
                        except (ValueError,OSError):
                            # The recorded role call is never repeated. Only deterministic start may be recovered by reconcile.
                            disposition='verify_unconfirmed'
                        else:disposition='submitted'
                    else:disposition='stale'
                elif result.get('issue')=='delivery_inputs_changed':disposition='stale'
                db.execute("UPDATE slot_model_requests SET disposition=? WHERE call=? AND disposition='open'",(disposition,row['call']))
                self._event(db,row['project'],'draft_model_'+disposition,
                            {'slot':row['slot'],'revision':row['revision'],'call':row['call'],'model_outcome':actual})

    def state(self,pid=None):
        v=super().state(pid)
        if not pid:return v
        p=v['project'];p['model_delivery_calls']={}
        latest={}
        with closing(self.conn()) as db:
            rows=db.execute("""SELECT q.slot,q.revision,q.disposition,m.* FROM slot_model_requests q
                JOIN role_model_calls m ON m.note=q.call WHERE q.project=? ORDER BY q.rowid""",(pid,))
            for row in rows:
                call=self.call_view(row)
                if call['result']:call['result'].pop('text',None)
                latest[row['slot'],row['revision']]=call|{'call_id':row['note'],'disposition':row['disposition']}
                p['model_delivery_calls'].setdefault(row['role'].removeprefix('group:'),[]).append(call|{'call_id':row['note']})
        for s in p['slots']:s['model_request']=latest.get((s['id'],s['version']))
        return v

