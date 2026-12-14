"""Durable local outbox for scoped message delivery, not LLM chat."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import time
from workspace_state import canon
from run_supervisor import Supervisor

MAX_ACTIVE=3
DEADLINE=30
class TalkOutbox:
    def __init__(self,workspace,synthetic=False):
        self.ws=workspace
        with closing(workspace.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS talk_outbox(
                    note TEXT PRIMARY KEY REFERENCES talk_notes(id),
                    call_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','running','received','interrupted')),
                    run TEXT UNIQUE,
                    receipt TEXT,
                    issue TEXT,
                    completed_at REAL
                );
                CREATE INDEX IF NOT EXISTS talk_outbox_by_status ON talk_outbox(status);
                CREATE TABLE IF NOT EXISTS talk_request_keys(
                    project TEXT NOT NULL REFERENCES projects(id),
                    request_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    note TEXT NOT NULL UNIQUE REFERENCES talk_notes(id),
                    PRIMARY KEY(project,request_key)
                );
            """)
            columns={r['name'] for r in db.execute('PRAGMA table_info(talk_outbox)')}
            if 'synthetic_requested' not in columns:
                db.execute('ALTER TABLE talk_outbox ADD COLUMN synthetic_requested INTEGER NOT NULL DEFAULT 0')
            if 'delivery_phase' not in columns:
                db.execute("ALTER TABLE talk_outbox ADD COLUMN delivery_phase TEXT NOT NULL DEFAULT 'execution'")
            if 'synthetic_reply' not in columns:
                db.execute('ALTER TABLE talk_outbox ADD COLUMN synthetic_reply TEXT')
        if synthetic: raise ValueError('私有运行包不提供模拟回复')
        self.fixture=None
        # Separate process journal: a conversation receipt is not a workflow artifact or model charge.
        self.supervisor=Supervisor(workspace.path+'.talk-runs',Path(__file__).with_name('talk_receiver.py'))

    def enqueue(self,db,note,project,scope):
        key='group:'+scope if scope else 'project:'+project
        db.execute("INSERT INTO talk_outbox(note,call_key,status,synthetic_requested) VALUES(?,?,'queued',?)",
                   (note,key,int(self.fixture is not None)))

    @staticmethod
    def envelope(row):
        return {'note':row['id'],'project':row['project'],'scope':row['scope'],
                'recipient':'group_lead' if row['scope'] else 'project_supervisor',
                'capability':'read_revision_draft' if row['purpose']=='revision' else 'read_note',
                'target':row['target'],'target_revision':row['target_revision'],'body':row['body']}

    def _done(self,row,run):
        item=self.envelope(row)
        body=item.pop('body').encode('utf-8')
        actual=dict(run['result'])
        proposed=actual.pop('synthetic_reply',None)
        expected={**item,'body_sha256':hashlib.sha256(body).hexdigest(),'body_bytes':len(body),
                  'execution':'local_receipt_only','run':run['id'],'runner_pid':run['pid']}
        if actual!=expected:
            self._interrupt(row,run,'worker receipt did not match the original message and scope')
            return
        if row['synthetic_requested'] or proposed is not None:
            self._interrupt(row,run,'synthetic response disabled')
            return
        with closing(self.ws.conn()) as db,db:
            db.execute("UPDATE talk_outbox SET status='received',run=?,receipt=?,completed_at=?,synthetic_reply=? "
                       "WHERE note=? AND status IN ('queued','running')",
                       (run['id'],canon(actual),time.time(),None,row['id']))

    def _interrupt(self,row,run,error):
        with closing(self.ws.conn()) as db,db:
            db.execute("UPDATE talk_outbox SET status='interrupted',run=?,issue=?,completed_at=? "
                       "WHERE note=? AND status IN ('queued','running')",
                       (run['id'] if run else None,error,time.time(),row['id']))

    def _job(self,row):
        job=self.envelope(row)
        if row['synthetic_requested']: raise ValueError('不接续测试数据')
        return job

    def can_deliver(self,row):
        return row['project_status']=='active' and (not row['synthetic_requested'] or self.fixture)

    def tick(self):
        self.supervisor.tick()
        with closing(self.ws.conn()) as db:
            pending=db.execute("SELECT n.*,o.call_key,o.run,o.synthetic_requested,o.delivery_phase,p.status AS project_status "
                               "FROM talk_outbox o JOIN talk_notes n ON n.id=o.note JOIN projects p ON p.id=n.project "
                               "WHERE o.status IN ('queued','running') ORDER BY n.rowid").fetchall()
        active=set()
        ready=[]
        for row in pending:
            rid='talk:'+row['id']
            run=self.supervisor.get(row['run']) if row['run'] else self.supervisor.find_request(row['project'],row['call_key']+':'+row['id'],rid)
            if not run:
                if self.can_deliver(row):ready.append(row)
                continue
            if run['state']=='completed':
                self._done(row,run)
            elif run['state'] in ('stopped','diagnosed'):
                self._interrupt(row,run,'本机接收中断，未确认送达；没有自动重投')
            else:
                active.add(row['call_key'])
                if not row['run']:self._link(row,run)
        for row in ready:
            if len(active)>=MAX_ACTIVE:break
            key=row['call_key']
            if key in active:continue
            try:
                run=self.supervisor.start(row['project'],key+':'+row['id'],canon(self._job(row)),timeout_s=DEADLINE,request_id='talk:'+row['id'])
            except (ValueError,OSError):
                run=self.supervisor.find_request(row['project'],key+':'+row['id'],'talk:'+row['id'])
                self._interrupt(row,run,'无法确认本机接收，未自动重投')
                continue
            self._link(row,run)
            active.add(key)

    def _link(self,row,run):
        with closing(self.ws.conn()) as db,db:
            db.execute("UPDATE talk_outbox SET status='running',run=? WHERE note=? AND status='queued'",
                       (run['id'],row['id']))

    def close(self):
        self.supervisor.close()
        if self.fixture:self.fixture.close()
