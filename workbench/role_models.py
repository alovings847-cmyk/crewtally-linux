
from contextlib import closing
import hashlib,json,os,re,time
from pathlib import Path
from threading import Lock
from run_supervisor import Supervisor
from workspace_state import canon,keys,version
from role_model_worker import (EXTERNAL_PRESETS,endpoint,inspect_local_model,local_credential_ref,valid_model_secret)

_ACTIVE=('queued','running')
ENV_KEY=re.compile(r"STUDIO_PROVIDER_[A-Z0-9_]{1,64}_KEY")
def group_thread(project,group,target,revision):
    return 'group-talk:'+canon([project,group,target,revision])

def group_conversation(row):
    return row['role'].startswith('group:') and not row['thread'].startswith('delivery:')

class RoleModels:
    def __init__(self,*args):
        super().__init__(*args)
        self.local_probe_lock=Lock()
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS role_bindings(
                    role TEXT PRIMARY KEY, revision INTEGER NOT NULL, settings TEXT);
                CREATE TABLE IF NOT EXISTS role_model_calls(
                    note TEXT PRIMARY KEY, project TEXT REFERENCES projects(id),
                    role TEXT NOT NULL REFERENCES role_bindings(role) ON DELETE RESTRICT,
                    thread TEXT NOT NULL, revision INTEGER NOT NULL, model TEXT NOT NULL,
                    status TEXT NOT NULL, admitted_at REAL, run TEXT UNIQUE, result TEXT);
                CREATE INDEX IF NOT EXISTS role_calls_dispatch ON role_model_calls(status);
                CREATE INDEX IF NOT EXISTS role_calls_budget ON role_model_calls(role,admitted_at);
                CREATE INDEX IF NOT EXISTS role_calls_thread ON role_model_calls(thread);
            """)
            columns={r['name'] for r in db.execute('PRAGMA table_info(role_model_calls)')}
            if 'cancel_requested_at' not in columns:
                db.execute('ALTER TABLE role_model_calls ADD COLUMN cancel_requested_at REAL')
            if 'chat_lane' not in columns:
                db.execute("ALTER TABLE role_model_calls ADD COLUMN chat_lane INTEGER NOT NULL DEFAULT 0")
            if 'provider' not in columns:
                db.execute("ALTER TABLE role_model_calls ADD COLUMN provider TEXT NOT NULL DEFAULT 'loopback'")
        self.external_models_enabled=os.environ.get('STUDIO_ENABLE_EXTERNAL_MODELS')=='1'
        self.role_runner=Supervisor(self.path+'.model-runs',Path(__file__).with_name('role_model_worker.py'))
        self.role_runner.executor_kind='loopback_text_model'
        # Upper-level conversations share a separate three-role lane, not the group workers.
        self.project_chat_runner=Supervisor(self.path+'.project-chat-runs',Path(__file__).with_name('role_model_worker.py'))
        self.project_chat_runner.executor_kind='loopback_text_model'
        if not getattr(self,'restored_inspection_only',False):
            self.role_runner.recover_unfed_models()
            self.project_chat_runner.recover_unfed_models()
        self.chat_driven_separately=False

    def runner_for(self,row):
        return self.project_chat_runner if row['chat_lane'] else self.role_runner

    @staticmethod
    def role_key(db,pid,group):
        if not pid:
            if group is not None:raise KeyError('搭档没有分组')
            return 'partner'
        if group is None:
            if not db.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():raise KeyError('没有此项目')
            return 'supervisor:'+pid
        if not db.execute('SELECT 1 FROM nodes WHERE pid=? AND id=?',(pid,group)).fetchone():raise KeyError('分组不属于此项目')
        return 'group:'+group

    @staticmethod
    def role_binding(db,role):
        row=db.execute("SELECT revision,settings, (SELECT COUNT(admitted_at) FROM role_model_calls m WHERE m.role=b.role) AS used "
                       "FROM role_bindings b WHERE role=?",(role,)).fetchone()
        if not row:return {'revision':0,'used':0}
        return {'revision':row['revision'],'used':row['used'],**(json.loads(row['settings']) if row['settings'] else {})}

    def checked_binding(self,db,role,payload):
        # Check inside the same write transaction as queue_role, after receipt lookup.
        # Old clients without a revision are safe only for a local, unbound inbox.
        binding=self.role_binding(db,role)
        if binding.get('model') or 'binding_revision' in payload:
            observed=payload.get('binding_revision')
            if type(observed) is not int or observed!=binding['revision']:
                raise ValueError('模型接收设置已变更或未核对，尚未发送。请核对当前设置后再提交。')
        return binding

    def reserve_project_call(self,db,pid,call):
        return True

    def admit_project_call(self,db,pid,call):
        pass

    def settle_project_call(self,db,pid,call,status,admitted,result):
        pass

    def queue_role(self,db,note,pid,thread,role):
        # Queue in the same transaction as its originating, user-addressed message.
        row=db.execute('SELECT revision,settings FROM role_bindings WHERE role=?',(role,)).fetchone()
        if row and row['settings']:
            chat=int(role=='partner' or (role.startswith('supervisor:') and thread==role))
            settings=json.loads(row['settings'])
            db.execute("INSERT INTO role_model_calls(note,project,role,thread,revision,model,provider,status,chat_lane) "
                       "VALUES(?,?,?,?,?,?,?,'queued',?)",
                       (note,pid,role,thread,row['revision'],settings['model'],settings.get('provider','loopback'),chat))
            if not self.reserve_project_call(db,pid,note):
                db.execute("UPDATE role_model_calls SET status='project_budget_blocked',result=? WHERE note=?",
                    (canon({'issue':'project_call_budget','provider_stop':'not_sent','usage_status':'not_applicable'}),note))

    def enqueue_model_note(self,db,note,pid,entity,client,*,request_plan=False):
        role=self.role_key(db,pid,entity)
        if not client and self.role_binding(db,role).get('model'):
            raise ValueError('模型调用需要稳定提交编号')
        # Keep role identity (binding, budget, lane) separate from conversation
        # identity. Legacy group-wide replies may already include other items.
        thread=role
        if entity is not None:
            target,revision=db.execute('SELECT target,target_revision FROM talk_notes WHERE id=? AND project=? AND scope=?',
                                       (note,pid,entity)).fetchone()
            thread=group_thread(pid,entity,target,revision)
        self.queue_role(db,note,pid,thread,role)

    def state(self,pid=None):
        value=super().state(pid)
        value['model_routes']={'external_enabled':self.external_models_enabled,'external_presets':list(EXTERNAL_PRESETS)}
        with closing(self.conn()) as db:
            value.get('monitor_runtime',{})['external_model_configured']=any(
                json.loads(x[0]).get('provider') in EXTERNAL_PRESETS for x in db.execute('SELECT settings FROM role_bindings WHERE settings IS NOT NULL'))
            value['partner_model']=self.role_binding(db,'partner')
            if not pid:
                calls={r['note']:self.call_view(r) for r in db.execute('SELECT * FROM role_model_calls WHERE project IS NULL')}
                for n in value['workspace_intake']:n['model_call']=calls.get(n['id'])
            else:
                p=value['project']
                p['supervisor_model']=self.role_binding(db,'supervisor:'+pid)
                p['group_models']={n['id']:self.role_binding(db,'group:'+n['id']) for n in p['nodes']}
                calls={r['note']:self.call_view(r) for r in db.execute('SELECT * FROM role_model_calls WHERE project=?',(pid,))}
                plan_requests={r[0] for r in db.execute('SELECT note FROM plan_prompt_snapshots WHERE project=?',(pid,))} if 'draft_plan' in p else set()
                for n in p['conversations']+p.get('coordinator_conversations',[]):
                    n['model_call']=calls.get(n['id'])
                    if n['model_call'] is not None and n['id'] in plan_requests:n['model_call']['planning']=True
        return value

    @staticmethod
    def call_view(row):
        return {k:row[k] for k in ('role','model','run','status','provider')} | {
            'status':'cancelling' if row['cancel_requested_at'] is not None and row['status'] in _ACTIVE else row['status'],
            'admitted':row['admitted_at'] is not None,'chat_lane':bool(row['chat_lane']),'result':json.loads(row['result']) if row['result'] else None,
            'actual_billed_amount':None} | (
                {'group_context':'legacy' if row['thread']==row['role'] else 'isolated'}
                if group_conversation(row) else {})

    def action(self,q):
        act=q.get('action')
        if act not in ('save_role_model','cancel_role_call'):return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        p=q.get('payload',{});pid=q.get('project_id');entity=q.get('entity_id')
        if act=='save_role_model':
            keys(p,['base_url','model','max_tokens','request_limit','provider','credential_env','allow_external'])
            model=p.get('model')
            settings=None
            if model is not None:
                if not isinstance(model,str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,150}',model):
                    raise ValueError('模型名称只能使用字母、数字、点、下划线、斜杠、冒号及短横线')
                output=p.get('max_tokens');limit=p.get('request_limit')
                if type(output) is not int or not 1<=output<=4096 or type(limit) is not int or not 1<=limit<=10000:
                    raise ValueError('输出上限为 1–4096 token；角色累计调用额度为 1–10000 次')
                provider=p.get('provider','loopback')
                setting={'provider':provider,'model':model,'max_tokens':output,'request_limit':limit}
                if provider=='loopback':
                    if p.get('allow_external'):raise ValueError('本机路线不接受外部供应商授权')
                    setting['base_url']=endpoint(p.get('base_url'))
                    ref=p.get('credential_env')
                    if ref is not None:
                        if not local_credential_ref(ref,setting['base_url']):
                            raise ValueError('填写 STUDIO_LOCAL_MODEL_端口_用途_KEY 形式的环境变量名，端口须一致；不要填密钥')
                        setting['credential_env']=ref
                elif provider in EXTERNAL_PRESETS:
                    if not self.external_models_enabled or p.get('allow_external') is not True:
                        raise ValueError('未启用或未同意使用该外部模型')
                    if p.get('base_url') is not None or '/' in model or (provider=='openai' and output<16):
                        raise ValueError('外部固定地址不可覆盖；检查模型名称与输出上限')
                    ref=p.get('credential_env')
                    if not isinstance(ref,str) or not ENV_KEY.fullmatch(ref):
                        raise ValueError('只填 STUDIO_PROVIDER_…_KEY 形式的环境变量名，不要填密钥值')
                    setting['credential_env']=ref
                else:raise ValueError('此供应商尚未接入正式工作台')
                settings=canon(setting)
            with closing(self.conn()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                role=self.role_key(db,pid,entity)
                current=self.role_binding(db,role)
                version(q.get('expected_version'),current['revision'])
                db.execute("INSERT INTO role_bindings VALUES(?,?,?) ON CONFLICT(role) DO UPDATE SET revision=excluded.revision,settings=excluded.settings",
                           (role,current['revision']+1,settings))
        else:
            keys(p,[])
            with closing(self.conn()) as db,db:
                row=db.execute('SELECT * FROM role_model_calls WHERE note=? AND project IS ?',(entity,pid)).fetchone()
                if not row:raise KeyError('没有此对话的模型调用')
                self.record_role_cancel(db,entity)

            if row['status'] in _ACTIVE and not row['chat_lane'] and row['role']!='partner':
                self._reconcile_role_cancel(row)
            with closing(self.conn()) as db:
                status=db.execute('SELECT status FROM role_model_calls WHERE note=?',(entity,)).fetchone()[0]
            return self.state(pid)|{'cancel_role_result':('stopping' if status in _ACTIVE else 'cancelled' if status=='cancelled' else 'already_finished')}
        return self.state(pid)

    def receive_local_model_probe(self,q):
        if q.get('action')!='probe_local_role_model':return None
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        keys(q.get('payload',{}),[])
        pid=q.get('project_id');group=q.get('entity_id')
        with closing(self.conn()) as db:
            role=self.role_key(db,pid,group)
            settings=self.role_binding(db,role)
            version(q.get('expected_version'),settings['revision'])
        if settings.get('provider','loopback')!='loopback' or not settings.get('model'):
            raise ValueError('仅可检查实际保存的本机兼容模型，不能借此请求其他地址')
        if getattr(self,'model_dispatch_paused',False):
            return {'local_model_probe':{'status':'models_paused','revision':settings['revision']}}
        secret,issue=self._bound_role_secret(settings)
        if issue:return {'local_model_probe':{'status':issue,'revision':settings['revision']}}
        if not self.local_probe_lock.acquire(blocking=False):
            return {'local_model_probe':{'status':'probe_busy','revision':settings['revision']}}
        try:result=inspect_local_model(settings['base_url'],settings['model'],secret)
        finally:self.local_probe_lock.release()
        with closing(self.conn()) as db:
            if self.role_binding(db,role)['revision']!=settings['revision']:
                result={'status':'binding_changed'}
        return {'local_model_probe':result|{'revision':settings['revision']}}

    def _bound_role_secret(self,settings):
        provider=settings.get('provider','loopback');ref=settings.get('credential_env')
        if provider=='loopback':
            if ref is None:return None,None
            valid=local_credential_ref(ref,settings['base_url'])
        else:
            if not self.external_models_enabled:return None,'external_disabled'
            valid=isinstance(ref,str) and ENV_KEY.fullmatch(ref)
        secret=os.environ.get(ref) if valid else None
        return (secret,None) if valid_model_secret(secret) else (None,'missing_or_invalid_credential')

    @staticmethod
    def record_role_cancel(db,call):
        # A caller may write its own disposition in this same SQLite transaction.
        db.execute("UPDATE role_model_calls SET cancel_requested_at=COALESCE(cancel_requested_at,?) "
                   "WHERE note=? AND status IN ('queued','running')",(time.time(),call))

    def _reconcile_role_cancel(self,row):
        run=self.find_role_run(row)
        if run and run['state']!='completed':
            if run['state'] in ('starting','running') or not run['superseded']:
                run=self.runner_for(row).revoke(run['id'],'user cancelled scoped model request')
            # Journal tick will confirm a stopping process; no terminal UI claim before that.
            if run['state'] in ('starting','running','stopping'):return run
        if run and run['state']=='completed':
            return self.finish_role(row,run)
        admitted=row['admitted_at'] is not None
        self.update_call(row,'cancelled',run,{'issue':'local_cancelled',
            'local_stop':'confirmed' if run and run['pid'] is not None else 'unconfirmed' if admitted else 'not_started',
            'provider_stop':'unknown' if admitted else 'not_sent',
            'usage_status':'unknown' if admitted else 'not_applicable'})

    def find_role_run(self,row):
        runner=self.runner_for(row)
        if row['run']:return runner.get(row['run'])
        return runner.find_request(row['project'] or 'workspace-model',row['note'],'role:'+row['note'])

    def _finalize_model_result(self,db,row,result):
        return result

    def update_call(self,row,status,run=None,result=None):
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute("SELECT project,admitted_at,status,cancel_requested_at FROM role_model_calls WHERE note=?",(row['note'],)).fetchone()
            if not current or current['status'] not in _ACTIVE:return
            if current['cancel_requested_at'] is not None and status not in (*_ACTIVE,'cancelled'):
                # The local stop was already accepted. Evidence of an observed response can still settle the attempt.
                r=result or {}
                result={k:r[k] for k in ('usage','usage_status','provider_stop','reference') if k in r}
                result.setdefault('usage_status','unknown' if current['admitted_at'] else 'not_applicable')
                result.setdefault('provider_stop','unknown' if current['admitted_at'] else 'not_sent')
                result.update(issue='superseded_turn',local_stop='confirmed' if run and run['pid'] is not None else 'unconfirmed')
                status='cancelled'
            if status=='unknown':
                # The admission is already durable. Never infer refunds, resend
                # or confirm cancellation at a remote service from a local exit.
                result=dict(result or {})
                result.setdefault('provider_stop','unknown' if current['admitted_at'] is not None else 'not_sent')
                exited=run and run['state'] in ('completed','stopped','diagnosed') and run['pid'] is not None
                result['local_stop']='confirmed' if exited else 'unconfirmed'
                reason=run.get('stop_reason') if run else None
                if reason=='model_dispatch_interrupted':
                    result['issue']='model_dispatch_interrupted'
                elif reason=='progress deadline exceeded' and exited:
                    result['local_deadline_exceeded']=True
            if status=='completed' and result:
                result=self._finalize_model_result(db,row,result)
            changed=db.execute("UPDATE role_model_calls SET status=?,run=COALESCE(?,run),result=? "
                       "WHERE note=? AND status IN ('queued','running')",
                       (status,run['id'] if run else None,canon(result) if result else None,row['note'])).rowcount
            if changed:self.settle_project_call(db,current['project'],row['note'],status,current['admitted_at'] is not None,result)

    def finish_role(self,row,run):
        r=run.get('result')
        if not isinstance(r,dict) or (r.get('call'),r.get('model'),r.get('provider','loopback'))!=(row['note'],row['model'],row['provider']):
            self.update_call(row,'unknown',run,{'issue':'response_mismatch','usage_status':'unknown'})
        else:self.update_call(row,r['outcome'],run,r)

    def tick(self):
        super().tick()
        self._tick_role_lane(False)
        if not self.chat_driven_separately:self.tick_supervisor_chat()

    def tick_supervisor_chat(self):
        self._tick_role_lane(True)

    def _tick_role_lane(self,chat):
        runner=self.project_chat_runner if chat else self.role_runner
        runner.tick()
        with closing(self.conn()) as db:
            # Legacy partner rows have chat_lane=0. Schedule them together with
            # new ones to keep one in-flight turn per role, but never move their
            # process journals: restart, cancellation and backup use runner_for.
            pending=db.execute("SELECT * FROM role_model_calls WHERE (chat_lane=1 OR role='partner')=? "
                               "AND status IN ('queued','running') ORDER BY rowid",(int(chat),)).fetchall()
        active=set()
        ready=[]
        for row in pending:
            if row['cancel_requested_at'] is not None:
                pending_cancel=self._reconcile_role_cancel(row)
                if pending_cancel:active.add(row['role'])
                continue
            run=self.find_role_run(row)
            if run and run['state']=='completed':self.finish_role(row,run)
            elif run and run['state'] in ('stopped','diagnosed'):
                self.update_call(row,'unknown',run,{'issue':'worker_stopped_no_automatic_retry','usage_status':'unknown','provider_stop':'unknown'})
            elif run:
                active.add(row['role'])
                if not row['run']:self.update_call(row,'running',run)
            elif row['admitted_at'] is not None:
                # Process could have gone before linking the call. Never assume it wasn't sent.
                self.update_call(row,'unknown',result={'issue':'admission_unreconciled','usage_status':'unknown'})
            else:ready.append(row)
        # Read already observed receipts and cancellations, but never admit a new
        # request for the opt-in local background process. Leave queued work intact.
        if getattr(self,'model_dispatch_paused',False):return
        for row in ready:
            if len(active)>=3:break
            if row['role'] in active:continue
            with closing(self.conn()) as db,db:
                b=self.role_binding(db,row['role'])
                if b['revision']!=row['revision'] or 'model' not in b:
                    self.update_call(row,'cancelled',result={'issue':'binding_changed','provider_stop':'not_sent','usage_status':'not_applicable'})
                    continue
                if b['used']>=b['request_limit']:
                    self.update_call(row,'budget_blocked',result={'issue':'request_budget','usage_status':'not_applicable'})
                    continue
                denied=self.before_role_dispatch(db,row)
                if denied:
                    self.update_call(row,'cancelled',result={'issue':denied,'provider_stop':'not_sent','usage_status':'not_applicable'})
                    continue
                provider=b.get('provider','loopback')
                secret,issue=self._bound_role_secret(b)
                if issue:
                    self.update_call(row,'failed',result={'provider':provider,'issue':issue,
                        'provider_stop':'not_sent','usage_status':'not_applicable'})
                    continue
                job=self.role_job(db,row,b)|{'provider':provider,
                    'local_auth_required':provider=='loopback' and b.get('credential_env') is not None}
                if group_conversation(row):
                    # Check after preparing history, in the same write transaction as
                    # admission. A new artifact version must not receive a stale draft.
                    db.execute('BEGIN IMMEDIATE')
                    issue=self.group_turn_issue(db,row)
                    if issue:
                        db.rollback()
                        self.update_call(row,'cancelled',result={'issue':issue,'provider_stop':'not_sent','usage_status':'not_applicable'})
                        continue
                # An independent settings change can commit during job preparation. Recheck
                # the exact binding at admission; a stale queue row is settled on the next tick.
                if db.execute("UPDATE role_model_calls SET admitted_at=? WHERE note=? AND admitted_at IS NULL "
                              "AND status='queued' AND cancel_requested_at IS NULL AND EXISTS (SELECT 1 FROM role_bindings b "
                              "WHERE b.role=role_model_calls.role AND b.revision=role_model_calls.revision AND b.settings IS NOT NULL)",
                              (time.time(),row['note'])).rowcount!=1:continue
                self.admit_project_call(db,row['project'],row['note'])
            try:
                run=self.runner_for(row).start(row['project'] or 'workspace-model',row['note'],canon(job),
                                              timeout_s=35,request_id='role:'+row['note'],model_secret=secret)
            except (ValueError,OSError):
                self.update_call(row,'unknown',self.find_role_run(row),{'issue':'dispatch_uncertain','usage_status':'unknown'})
                continue
            self.update_call(row,'running',run)
            active.add(row['role'])

    @staticmethod
    def group_turn_issue(db,row):
        if row['thread']==row['role']:return 'legacy_group_context'
        item=db.execute('SELECT n.scope,n.target,n.target_revision,s.revision FROM talk_notes n '
                        'LEFT JOIN output_slots s ON s.id=n.target AND s.project=n.project AND s.node=n.scope '
                        'WHERE n.id=? AND n.project=?',(row['note'],row['project'])).fetchone()
        if not item:return 'group_target_changed'
        group,target,revision,current=item
        if ('group:'+str(group)!=row['role'] or row['thread']!=group_thread(row['project'],group,target,revision)
                or (target is not None and (revision is None or revision!=current))):
            return 'group_target_changed'
        return None

    def before_role_dispatch(self,db,row):
        return None

    @staticmethod
    def role_job(db,row,b):
        table='talk_notes' if row['project'] else 'workspace_intake'
        memory_barrier=bool(row['project'] and db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_excluded_note_spans' AND type='table'").fetchone())
        history=db.execute("SELECT n.id,n.body,c.result FROM role_model_calls c "
          f"JOIN {table} n ON n.id=c.note "
          "WHERE c.thread=? AND c.rowid<(SELECT rowid FROM role_model_calls WHERE note=?) "
          "AND c.status='completed' AND c.provider=? AND c.revision=? "
          "ORDER BY c.rowid DESC LIMIT 8",(row['thread'],row['note'],row['provider'],row['revision'])).fetchall()
        body=db.execute(f'SELECT body FROM {table} WHERE id=?',(row['note'],)).fetchone()[0]
        turns=[{'role':'user','content':body}]
        count=len(body)
        for h in history:
            text=h['body'];reply=json.loads(h['result'])['text']
            if memory_barrier:
                spans=db.execute('SELECT start,stop,sha256 FROM memory_excluded_note_spans WHERE note=?',(h['id'],))
                mask=set()
                for i,j,fp in spans:
                    piece=text[i:j]
                    if hashlib.sha256(canon(piece).encode()).hexdigest()!=fp:continue
                    mask.update(range(i,j))
                    if piece:reply=reply.replace(piece,'')
                if mask:text=''.join(c for i,c in enumerate(text) if i not in mask).strip()
            count+=len(text)+len(reply)
            if count>16000:break
            turns[:0]=[{'role':'user','content':text},{'role':'assistant','content':reply}]
        mode='group' if row['role'].startswith('group:') else 'supervisor' if row['role'].startswith('supervisor:') else 'partner'
        return {'call':row['note'],'role':mode,'turns':turns,**{k:b[k] for k in ('base_url','model','max_tokens') if k in b}}

    def close(self):
        try:self.project_chat_runner.close()
        finally:
            try:self.role_runner.close()
            finally:super().close()

