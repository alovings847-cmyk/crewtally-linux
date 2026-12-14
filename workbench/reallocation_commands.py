"""Durable shell over the only exact-output change engine and its board delivery."""
from contextlib import closing
import json,re,time
from sqlite3 import IntegrityError
from talk_server import _provenance
from workspace_state import canon,keys,uid
from exact_slots import digest

_TRANSITIONS={
    'received':{'awaiting_confirmation','failed'},'awaiting_confirmation':{'confirmed'},
    'confirmed':{'sending_to_groups','failed'},'sending_to_groups':{'succeeded'},
}

class ReallocationCommands:
    def __init__(self,*a):
        super().__init__(*a)
        with closing(self.conn()) as c,c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS reallocation_commands(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                    note TEXT NOT NULL UNIQUE REFERENCES talk_notes(id),
                    client_id TEXT NOT NULL, request_sha TEXT NOT NULL,
                    slot TEXT NOT NULL REFERENCES output_slots(id), target_version INTEGER NOT NULL,
                    state TEXT NOT NULL, version INTEGER NOT NULL, fingerprint TEXT,
                    group_ids TEXT NOT NULL DEFAULT '[]', error TEXT,
                    received_at REAL NOT NULL, updated_at REAL NOT NULL,
                    confirmed_version INTEGER, UNIQUE(project,client_id));
                CREATE INDEX IF NOT EXISTS realloc_work ON reallocation_commands(state,received_at);
                CREATE TABLE IF NOT EXISTS reallocation_events(
                    command_id TEXT NOT NULL REFERENCES reallocation_commands(id),
                    version INTEGER NOT NULL, state TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY(command_id,version));
            """)

    @staticmethod
    def _command_view(c,r):
        p=dict(r)
        for k in ('request_sha','client_id','confirmed_version'):p.pop(k)
        p['group_ids']=json.loads(p['group_ids'])
        p['history']=[dict(e) for e in c.execute('SELECT version,state,at FROM reallocation_events WHERE command_id=? ORDER BY version',(p['id'],))]
        return p

    def state(self,pid=None):
        v=super().state(pid)
        if pid:
            with closing(self.conn()) as c:
                c.execute('BEGIN')
                rows=c.execute('SELECT * FROM reallocation_commands WHERE project=? ORDER BY rowid',(pid,)).fetchall()
                p=v['project']
                p['reallocation_commands']=[self._command_view(c,r) for r in rows]
                status={r['id']:r['state'] for r in rows}
                p['pending_changes']=[r for r in p.get('pending_changes',[]) if status.get(r['id'],'awaiting_confirmation')=='awaiting_confirmation']
        return v

    def _record_reallocation(self,c,pid,e,v,rid,command_id=None):
        fingerprint=digest([e,v])
        cmd=c.execute('SELECT * FROM reallocation_commands WHERE project=? AND client_id=?',(pid,rid)).fetchone()
        if cmd:
            if cmd['request_sha']!=fingerprint:raise ValueError('该命令编号已经绑定其他原话或版本')
            return cmd
        note=c.execute("SELECT * FROM talk_notes WHERE id=? AND project=? AND purpose='revision' AND scope IS NULL",(e,pid)).fetchone()
        if not note or not note['target']:raise KeyError('没有此项目的主管改令草稿')
        if note['target_revision']!=v:raise ValueError('命令版本与留存的原话引用版本不一致')
        if c.execute('SELECT 1 FROM talk_changes WHERE note=?',(e,)).fetchone() or c.execute(
                'SELECT 1 FROM reallocation_commands WHERE note=?',(e,)).fetchone():
            raise ValueError('原话已有这个改令，请重查原命令而不是另建')
        now=time.time();command=command_id or uid()
        c.execute("""INSERT INTO reallocation_commands(id,project,note,client_id,request_sha,slot,target_version,
                  state,version,received_at,updated_at) VALUES(?,?,?,?,?,?,?,'received',1,?,?)""",
                  (command,pid,e,rid,fingerprint,note['target'],v,now,now))
        c.execute("INSERT INTO reallocation_events VALUES(?,1,'received',?)",(command,now))
        return c.execute('SELECT * FROM reallocation_commands WHERE id=?',(command,)).fetchone()

    def receive_reallocation(self,q):
        action=q.get('action')
        if action not in ('submit_reallocation','confirm_reallocation'):return None
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        if not pid or not e:raise KeyError('缺少项目或命令目标')
        if type(v) is not int or v<1:raise ValueError('需提交明确版本')
        with closing(self.conn()) as c,c:
            c.execute('BEGIN IMMEDIATE')
            if not c.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():raise KeyError('无此项目')
            if action=='submit_reallocation':
                keys(p,['client_id'])
                rid=p.get('client_id')
                if not isinstance(rid,str) or not re.fullmatch('[A-Za-z0-9_-]{1,96}',rid):raise ValueError('需提交稳定命令编号')
                cmd=self._record_reallocation(c,pid,e,v,rid)
                return {'accepted':True,'command':self._command_view(c,cmd)}
            else:
                keys(p,['fingerprint'])
                cmd=c.execute('SELECT * FROM reallocation_commands WHERE project=? AND id=?',(pid,e)).fetchone()
                if not cmd:raise KeyError('无此项目的正式改令')
                if not cmd['fingerprint'] or p.get('fingerprint')!=cmd['fingerprint']:
                    raise ValueError('改令确认指纹不匹配')
                if cmd['confirmed_version']==v:return {'accepted':True,'command':self._command_view(c,cmd)}
                if cmd['state']!='awaiting_confirmation' or cmd['version']!=v:
                    raise ValueError('改令版本或状态已变；请刷新后核对最新记录')
                command=cmd['id']
                c.execute('UPDATE reallocation_commands SET confirmed_version=? WHERE id=?',(v,command))
                self._command_step(c,cmd,'confirmed')
            saved=c.execute('SELECT * FROM reallocation_commands WHERE id=?',(command,)).fetchone()
            return {'accepted':True,'command':self._command_view(c,saved)}

    def action(self,q):
        # Managed commands cannot also be approved through the older generic proposal button.
        a=q.get('action');pid=q.get('project_id');e=q.get('entity_id')
        if a in ('proposal_from_note','approve_change'):
            where='note' if a=='proposal_from_note' else 'id'
            with closing(self.conn()) as c:
                if c.execute(f'SELECT 1 FROM reallocation_commands WHERE project=? AND {where}=?',(pid,e)).fetchone():
                    raise ValueError('这是正式改令；请从该命令记录检查版本和范围并确认')
        return super().action(q)

    def _event(self,c,pid,k,p):
        if k=='change_proposed' and _provenance.get():
            record=c.execute('SELECT id FROM reallocation_commands WHERE note=? AND project=?',(_provenance.get(),pid)).fetchone()
            if record and record['id']!=p['change']:
                raise ValueError('该主管原话已提交正式改令，不能另起预览')
        super()._event(c,pid,k,p)

    @staticmethod
    def _command_step(c,r,state,*,fingerprint=None,groups=None,error=None):
        if state not in _TRANSITIONS[r['state']]:raise ValueError('不支持这一命令状态转换')
        now=time.time();v=r['version']+1
        if c.execute("""UPDATE reallocation_commands SET state=?,version=?,updated_at=?,error=?,
                     fingerprint=COALESCE(?,fingerprint),group_ids=COALESCE(?,group_ids)
                     WHERE id=? AND state=? AND version=?""",
                     (state,v,now,error,fingerprint,canon(groups) if groups is not None else None,r['id'],r['state'],r['version'])).rowcount!=1:
            raise ValueError('改令已被其他步骤处理')
        c.execute('INSERT INTO reallocation_events VALUES(?,?,?,?)',(r['id'],v,state,now))

    def _advance_reallocation(self,c,cmd):
        state=cmd['state'];pid=cmd['project'];cid=cmd['id']
        if state=='sending_to_groups':
            sent={r[0] for r in c.execute('SELECT group_id FROM board_inbox WHERE change_id=?',(cid,))}
            if sent==set(json.loads(cmd['group_ids'])):
                self._command_step(c,cmd,'succeeded')
            return
        c.execute('SAVEPOINT command_work')
        try:
            slots=self._slots(c,pid)
            if state=='received':
                status=c.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
                target=slots.get(cmd['slot'])
                if not status or status[0]!='active' or not target or target['version']!=cmd['target_version']:
                    raise ValueError('目标交付版已变化，请用最新版本写一条新改令')
                if target['status']!='approved':
                    raise ValueError('当前产物尚未审核；不能建立正式返工')
                text=c.execute('SELECT body FROM talk_notes WHERE id=?',(cmd['note'],)).fetchone()[0]
                token=_provenance.set(cmd['note'])
                try:preview,finger=self._store_change_preview(c,pid,slots,cid,cmd['slot'],text)
                finally:_provenance.reset(token)
                groups=sorted({slots[s]['node'] for s in preview['rework']})
                self._command_step(c,cmd,'awaiting_confirmation',fingerprint=finger,groups=groups)
            elif state=='confirmed':
                self._apply_confirmed_change(c,pid,slots,cid,cmd['fingerprint'])
                self._command_step(c,cmd,'sending_to_groups')
        except (KeyError,ValueError,IntegrityError) as e:
            c.execute('ROLLBACK TO command_work')
            error=str(e) if isinstance(e,ValueError) else '无法核对现有版本或办理证据；没有执行旧改令'
            self._command_step(c,cmd,'failed',error=error)
        c.execute('RELEASE command_work')

    def tick(self):
        super().tick()
        with closing(self.conn()) as c:
            ids=[r[0] for r in c.execute("""SELECT id FROM reallocation_commands WHERE state IN
                ('received','confirmed','sending_to_groups') ORDER BY received_at LIMIT 8""")]
        for i in ids:
            with closing(self.conn()) as c,c:
                c.execute('BEGIN IMMEDIATE')
                row=c.execute('SELECT * FROM reallocation_commands WHERE id=?',(i,)).fetchone()
                if row['state'] in ('received','confirmed','sending_to_groups'):
                    self._advance_reallocation(c,row)
