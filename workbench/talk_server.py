"""Optional local supervisor/team conversation skin. Old Studio entry is unchanged."""
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
import server
from exact_slots import ExactWorkspace
from workspace_state import canon, keys, short, uid
from talk_outbox import TalkOutbox
import hashlib, json, re
import time

# HTTP work is serialized by server.gate; provenance belongs only to the current call.
_provenance = ContextVar('conversation_provenance', default=None)


class TalkWorkspace(ExactWorkspace):
    def __init__(self, path, test_worker=None, *, synthetic=False):
        super().__init__(path, test_worker)
        with closing(self.conn()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS talk_notes(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                    scope TEXT REFERENCES nodes(id), target TEXT REFERENCES output_slots(id),
                    target_revision INTEGER, body TEXT NOT NULL, at REAL NOT NULL,
                    purpose TEXT NOT NULL CHECK(purpose IN ('note','revision'))
                );
                CREATE INDEX IF NOT EXISTS talk_by_project_scope ON talk_notes(project,scope);
                CREATE TABLE IF NOT EXISTS talk_changes(
                    note TEXT PRIMARY KEY REFERENCES talk_notes(id),
                    change_id TEXT NOT NULL UNIQUE REFERENCES slot_changes(id)
                );
            """)

        self.outbox=TalkOutbox(self,synthetic)

    def tick(self):
        super().tick()
        self.outbox.tick()

    def close(self):
        self.outbox.close()
        self.sup.close()

    def _event(self, db, project, kind, payload):
        super()._event(db, project, kind, payload)
        note = _provenance.get()
        if note is not None and kind == 'change_proposed':
            # Preserve provenance in the same database transaction as the existing impact proposal.
            db.execute('INSERT INTO talk_changes VALUES(?,?)', (note, payload['change']))

    def state(self, pid=None):
        value = super().state(pid)
        p = value['project']
        if p:
            with closing(self.conn()) as db:
                p['conversations'] = [dict(row) for row in db.execute(
                    """SELECT n.*, link.change_id, ch.confirmed AS change_confirmed
                           , o.status AS delivery_status, o.run AS delivery_run, o.receipt AS delivery_receipt,
                             o.issue AS delivery_issue, o.completed_at AS delivery_completed_at,
                             o.synthetic_requested, o.synthetic_reply, o.delivery_phase
                       FROM talk_notes n LEFT JOIN talk_changes link ON link.note=n.id
                       LEFT JOIN slot_changes ch ON ch.id=link.change_id
                       LEFT JOIN talk_outbox o ON o.note=n.id
                       WHERE n.project=? ORDER BY n.rowid""", (pid,))]
                for note in p['conversations']:
                    if note['delivery_receipt'] is not None:
                        note['delivery_receipt']=json.loads(note['delivery_receipt'])
                    if note['synthetic_reply'] is not None:
                        note['synthetic_reply']=json.loads(note['synthetic_reply'])
                p['talk_provider']={'enabled':self.outbox.fixture is not None,
                                    'kind':'local_synthetic_responses' if self.outbox.fixture else 'receipt_only',
                                    'external_calls_enabled':False}
        return value

    def enqueue_model_note(self,db,note,pid,entity,client,*,request_plan=False):
        if request_plan:raise ValueError('此入口没有主管候选计划能力')

    def store_talk_note(self,*args,**kwargs):
        return self.talk_receipt(*args,**kwargs)['note_id']

    def talk_receipt(self,db,pid,entity,payload,*,identity=None,before_insert=None,observed_version=None,
                     queue_model=True,lookup=False,check_new=None):
        keys(payload,['body','target','purpose','client_id','request_plan'])
        request_plan=payload.get('request_plan',False)
        if type(request_plan) is not bool:raise ValueError('候选计划选项无效')
        if entity is not None and not db.execute('SELECT 1 FROM nodes WHERE id=? AND pid=?',(entity,pid)).fetchone():
            raise KeyError('小组不属于此项目')
        purpose=payload.get('purpose','note')
        if purpose not in ('note','revision'):
            raise ValueError('未识别的留言用途')
        body=payload.get('body')
        short(body,2000)  # Validate, but store the human's original text.
        target=payload.get('target') or None
        client=payload.get('client_id')
        request_key=[entity,purpose,body,target]
        if request_plan:request_key.append(True)
        if identity is not None:request_key.append(identity)
        fingerprint=hashlib.sha256(canon(request_key).encode()).hexdigest()
        if client is not None:
            if not isinstance(client,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}',client):
                raise ValueError('无效的留言提交编号')
            old=db.execute('SELECT k.fingerprint,k.note,n.target_revision FROM talk_request_keys k '
                           'JOIN talk_notes n ON n.id=k.note AND n.project=k.project '
                           'WHERE k.project=? AND k.request_key=?',(pid,client)).fetchone()
            if old:
                if old['fingerprint']!=fingerprint or (observed_version is not None and old['target_revision']!=observed_version):
                    raise ValueError('同一提交编号只可重发原留言及原引用版本')
                return {'state':'found','note_id':old['note']}
        if lookup:return {'state':'unknown','note_id':None}
        revision=None
        if target is not None:
            if not isinstance(target,str):
                raise ValueError('交付项引用格式错误')
            row=db.execute('SELECT node,revision FROM output_slots WHERE id=? AND project=?',(target,pid)).fetchone()
            if not row or (entity is not None and entity!=row['node']):
                raise KeyError('此对话不能引用这个交付项')
            revision=row['revision']
            if observed_version is not None and revision!=observed_version:
                raise ValueError('当前交付已换版；请重新选取当前版本')
        if purpose=='revision' and not target:
            raise ValueError('改令草稿必须明确引用一个交付项')
        if check_new is not None:
            previous=check_new(fingerprint)
            if previous:return previous
        if before_insert is not None: before_insert()
        note=uid()
        db.execute('INSERT INTO talk_notes VALUES(?,?,?,?,?,?,?,?)',(note,pid,entity,target,revision,body,time.time(),purpose))
        self.outbox.enqueue(db,note,pid,entity)
        if queue_model:self.enqueue_model_note(db,note,pid,entity,client,request_plan=request_plan)
        if client:
            db.execute('INSERT INTO talk_request_keys VALUES(?,?,?,?)',(pid,client,fingerprint,note))
        return {'state':'saved','note_id':note}

    def action(self, request):
        cmd = request.get('action')
        if cmd not in ('send_note','proposal_from_note'):
            return super().action(request)
        keys(request,['action','project_id','entity_id','expected_version','payload'])
        pid, entity = request.get('project_id'), request.get('entity_id')
        payload = request.get('payload',{})
        if not pid:
            raise KeyError('缺少项目')
        with closing(self.conn()) as db, db:
            if not db.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():
                raise KeyError('无此项目')
            if cmd == 'send_note':
                self.store_talk_note(db,pid,entity,payload)
            else:
                keys(payload,[])
                source=db.execute("""SELECT n.*,l.change_id FROM talk_notes n LEFT JOIN talk_changes l ON l.note=n.id
                                    WHERE n.id=? AND n.project=?""",(entity,pid)).fetchone()
                if not source or source['purpose']!='revision' or not source['target']:
                    raise KeyError('无此项目的定向改令草稿')
                if source['change_id']:
                    raise ValueError('此留言已关联一个改令，请查看原预览')
                target=db.execute('SELECT revision FROM output_slots WHERE project=? AND id=?',(pid,source['target'])).fetchone()
                if not target or target[0]!=source['target_revision']:
                    raise ValueError('引用的是旧版成果；请重新选取当前成果，再提交新草稿')
                args={'action':'propose_change','project_id':pid,'entity_id':source['target'],
                    'expected_version':source['target_revision'],'payload':{'reason':source['body']}}
        if cmd=='proposal_from_note':
            token=_provenance.set(entity)
            try:
                return super().action(args)
            finally:
                _provenance.reset(token)
        return self.state(pid)


if __name__=='__main__':
    server.ROOT=Path(__file__).resolve().parent/'talk'
    # Same core listener, validation and mode gate; the class is selected through its module.
    import exact_slots
    import sys
    synthetic='--qa-local-provider' in sys.argv
    if synthetic:sys.argv.remove('--qa-local-provider')
    exact_slots.ExactWorkspace=lambda db,worker:TalkWorkspace(db,worker,synthetic=synthetic)
    if '--exact-slots' not in sys.argv:
        sys.argv.append('--exact-slots')
    server.main()
