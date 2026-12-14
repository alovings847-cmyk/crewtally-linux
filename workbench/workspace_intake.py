"""Workspace intake before a project exists. No invisible project, draft activation, or model call."""
from contextlib import closing
import hashlib,json,re,time
from workspace_state import canon,keys,short,uid

_SCOPE='workspace-intake'
class Intake:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as c,c:
            c.execute("""CREATE TABLE IF NOT EXISTS workspace_intake(
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, body TEXT NOT NULL, at REAL NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','received','interrupted')),
                run TEXT UNIQUE, receipt TEXT, project TEXT UNIQUE REFERENCES projects(id))""")
    def _intake_rows(self):
        with closing(self.conn()) as c:
            rows=[dict(r) for r in c.execute(
              "SELECT id,body,at,status,run,receipt,project FROM workspace_intake ORDER BY rowid DESC LIMIT 160")]
        for row in rows:
            if row['receipt']:row['receipt']=json.loads(row['receipt'])
        return rows[::-1]
    def state(self,pid=None):
        v=super().state(pid)
        if not pid:v['workspace_intake']=self._intake_rows()
        return v
    def tick(self):
        super().tick()
        sup=self.outbox.supervisor
        with closing(self.conn()) as c:
            rows=c.execute("SELECT * FROM workspace_intake WHERE status IN ('queued','running') ORDER BY rowid LIMIT 3").fetchall()
        for row in rows:
            rid='intake:'+row['id']
            run=sup.get(row['run']) if row['run'] else sup.find_request(_SCOPE,rid,rid)
            task={'note':row['id'],'project':_SCOPE,'scope':None,'recipient':'workspace_coordinator','capability':'read_note',
                  'target':None,'target_revision':None,'body':row['body']}
            if not run:
                run=sup.start(_SCOPE,rid,canon(task),timeout_s=30,request_id=rid)
            status='running';receipt=None
            if run['state']=='completed':
                raw=task.pop('body').encode('utf-8')
                expected={**task,'body_sha256':hashlib.sha256(raw).hexdigest(),'body_bytes':len(raw),
                          'execution':'local_receipt_only','run':run['id'],'runner_pid':run['pid']}
                if run['result']==expected:status='received';receipt=canon(expected)
                else:status='interrupted'
            elif run['state'] in ('stopped','diagnosed'):
                status='interrupted'
            if (status,run['id'])!=(row['status'],row['run']):
                with closing(self.conn()) as c,c:
                    c.execute('UPDATE workspace_intake SET status=?,run=?,receipt=? WHERE id=?',(status,run['id'],receipt,row['id']))
    def _workspace_note_has_own_route(self,c,note):
        return False
    @staticmethod
    def _new_workspace_note(c,client,raw):
        note=uid()
        c.execute("INSERT INTO workspace_intake(id,request_key,body,at,status) VALUES(?,?,?,?,'queued')",
                  (note,client,raw,time.time()))
        return note
    def action(self,q):
        act=q.get('action')
        if act not in ('send_workspace_note','lookup_workspace_note','create_intake_draft'):
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        p=q.get('payload',{});e=q.get('entity_id')
        if q.get('project_id') is not None:raise ValueError('搭档入口不要求已有项目')
        pid=None
        with closing(self.conn()) as c,c:
            if act!='create_intake_draft':
                lookup=act=='lookup_workspace_note'
                keys(p,['body','client_id'] if lookup else ['body','client_id','repeat_of','binding_revision'])
                if e is not None:raise ValueError('这是一条新的工作区留言')
                client=p.get('client_id')
                if not isinstance(client,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}',client):raise ValueError('需要稳定提交编号')
                raw=p.get('body');short(raw,2000)
                # Serialize the identical-message check and reservation, including two stale windows.
                if not lookup:c.execute('BEGIN IMMEDIATE')
                old=c.execute('SELECT id,body FROM workspace_intake WHERE request_key=?',(client,)).fetchone()
                if old and old['body']!=raw:raise ValueError('同一提交编号不可更改原话')
                if old:
                    outcome={'state':'found','note_id':old['id']}
                elif lookup:
                    outcome={'state':'unknown','note_id':None}
                else:
                    self.checked_binding(c,'partner',p)
                    # Browser requests explicitly opt in. Older API clients still use their stable keys.
                    previous=None
                    if 'repeat_of' in p:
                        # A partially consumed cursor can hold a read lock across self.state().
                        sql='SELECT id,at FROM workspace_intake WHERE body=? ORDER BY rowid DESC'
                        with closing(c.execute(sql,(raw,))) as matching:
                            previous=next((r for r in matching if not self._workspace_note_has_own_route(c,r['id'])),None)
                    repeat=p.get('repeat_of')
                    if repeat is not None and (not previous or previous['id']!=repeat):
                        raise ValueError('原留言不匹配或有更新。本次未发送，请关闭后重新核对。')
                    if previous and repeat is None:
                        outcome={'state':'confirm_repeat','note_id':previous['id'],'at':previous['at']}
                    else:
                        n=self._new_workspace_note(c,client,raw)
                        self.queue_role(c,n,None,'workspace','partner')
                        outcome={'state':'saved','note_id':n}
            else:
                keys(p,['name'])
                name=short(p.get('name'),160)
                row=c.execute('SELECT * FROM workspace_intake WHERE id=?',(e,)).fetchone()
                if not row:raise KeyError('没有这条搭档留言')
                if self._workspace_note_has_own_route(c,e):
                    raise ValueError('全局调度留言须从该条预览明确采用')
                if row['status']!='received':
                    raise ValueError('先等搭档本机收件，再由你确认是否建草案')
                if row['project']:pid=row['project']
                else:
                    if not c.execute('SELECT 1 FROM profile WHERE id=1').fetchone():
                        raise ValueError('请先设置本机搭档名称')
                    pid=uid()
                    c.execute('INSERT INTO projects VALUES(?,?,?,?,1)',(pid,name,row['body'],'draft'))
                    c.execute('UPDATE workspace_intake SET project=? WHERE id=?',(pid,e))
                    c.execute('INSERT INTO events(pid,kind,detail,at) VALUES(?,?,?,?)',
                              (pid,'project_draft_from_intake','用户从搭档原话创建草案；没有启动任务',time.time()))
        result=self.state(pid)
        if pid:result['workspace_intake']=self._intake_rows()
        else:result['workspace_submit']=outcome
        return result
