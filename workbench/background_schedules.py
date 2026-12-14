
"""Durable, no-model local background checks; independent of desktop tabs and project work."""
from collections import Counter
from contextlib import closing
import hashlib,json,re,sqlite3,time
import scheduled_copy as copies
from threading import Event,Thread
from project_digest import run_digest
from requirement_review import REVIEW,scan_requirements
from workspace_state import canon,keys,short,uid,version

ACTIONS={
    'project_progress':'检查项目交付进度',
    'approval_backlog':'检查待审与阻断',
    'project_digest':'项目汇总',
    REVIEW:'需求回顾',
    copies.COPY:'一次处理已审附件',
}
SCHEDULE_ACTIONS={'create_background_job','pause_background_job','resume_background_job','cancel_background_job','run_background_job_now'}
UTC_BOUND=4102444800  # 2100-01-01, keeps durations and browser presentation bounded.

class BackgroundSchedules:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS background_jobs(
                  id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                  client TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL, title TEXT NOT NULL,
                  action TEXT NOT NULL, interval_s INTEGER NOT NULL, anchor INTEGER NOT NULL,
                  due INTEGER, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                  created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS background_jobs_due ON background_jobs(status,due);
                CREATE TABLE IF NOT EXISTS background_occurrences(
                  job TEXT NOT NULL REFERENCES background_jobs(id), planned INTEGER NOT NULL,
                  occurrence TEXT NOT NULL UNIQUE, skipped INTEGER NOT NULL, status TEXT NOT NULL,
                  started REAL NOT NULL, finished REAL, report TEXT,
                  PRIMARY KEY(job,planned));
                CREATE TABLE IF NOT EXISTS background_copy_config(
                  job TEXT PRIMARY KEY REFERENCES background_jobs(id), slot TEXT NOT NULL REFERENCES output_slots(id),
                  revision INTEGER NOT NULL, request TEXT NOT NULL, pin TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS background_copy_slot ON background_copy_config(slot,revision);
                CREATE TABLE IF NOT EXISTS background_digest_config(
                  job TEXT PRIMARY KEY REFERENCES background_jobs(id), offset_minutes INTEGER NOT NULL,
                  lookback_minutes INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS background_digest_scope(
                  job TEXT NOT NULL REFERENCES background_digest_config(job), project TEXT NOT NULL REFERENCES projects(id),
                  PRIMARY KEY(job,project));
                CREATE TABLE IF NOT EXISTS background_manual_runs(
                  job TEXT NOT NULL REFERENCES background_jobs(id), client TEXT NOT NULL,
                  occurrence TEXT NOT NULL UNIQUE, planned REAL NOT NULL, status TEXT NOT NULL,
                  started REAL, finished REAL, report TEXT, PRIMARY KEY(job,client));
                CREATE INDEX IF NOT EXISTS background_manual_pending ON background_manual_runs(status,planned);
            """)
        self.schedules_closed=Event()
        self.schedules_wake=Event()
        self.schedules_runner=None

    def start_background_schedules(self,gate):
        if self.schedules_runner is not None or getattr(self,'restored_inspection_only',False):return
        self.schedule_gate=gate
        with closing(self.conn()) as db,db:
            copies.recover(self,db)
            db.execute("UPDATE background_occurrences SET status='interrupted',finished=? WHERE status='running'",(time.time(),))
            db.execute("UPDATE background_manual_runs SET status='interrupted',finished=? WHERE status='running'",(time.time(),))
            db.execute("UPDATE background_jobs SET status='finished' WHERE status='active' AND interval_s=0 AND due IS NULL")
        self.schedules_runner=Thread(target=self._schedule_main,daemon=True)
        self.schedules_runner.start()

    def state(self,pid=None):
        state=super().state(pid)
        if pid is None:
            with closing(self.conn()) as db:
                jobs=[dict(r) for r in db.execute("SELECT b.id,b.project,p.name project_name,b.title,b.action,b.interval_s,b.anchor,"
                      "b.due,b.status,b.revision FROM background_jobs b JOIN projects p ON b.project=p.id ORDER BY b.rowid DESC")]
                for job in jobs:
                    if job['status']!='active':job['due']=None
                    job['history']=[dict(r)|{'report':json.loads(r['report']) if r['report'] else None}
                          for r in db.execute("SELECT * FROM (SELECT occurrence,planned,skipped,status,started,finished,report,'scheduled' trigger_kind FROM "
                                "background_occurrences WHERE job=? UNION ALL SELECT occurrence,planned,0,status,started,finished,report,'manual' "
                                "FROM background_manual_runs WHERE job=?) ORDER BY planned DESC LIMIT 20",(job['id'],job['id']))]
                    if job['action']==copies.COPY:
                        row=db.execute("SELECT c.*,s.name FROM background_copy_config c JOIN output_slots s ON c.slot=s.id "
                                       "WHERE c.job=? AND s.project=?",(job['id'],job['project'])).fetchone()
                        if row:
                            req=json.loads(row['request'])
                            job['copy']={'slot':row['slot'],'revision':row['revision'],'name':row['name'],
                                         'source_path':req['tool']['source_path'],'output_name':req['tool']['output_name'],
                                         'source_version':req['refs'][req['tool']['source_slot']]['version']}
                    if job['action'] in ('project_digest',REVIEW):
                        opts=db.execute("SELECT offset_minutes,lookback_minutes FROM background_digest_config WHERE job=?",(job['id'],)).fetchone()
                        scope=[dict(r) for r in db.execute("SELECT p.id,p.name FROM background_digest_scope s JOIN projects p ON p.id=s.project "
                                                        "WHERE s.job=? ORDER BY p.name,p.id",(job['id'],))]
                        job['digest']=dict(opts)|{'scope':scope}
                        if job['action']==REVIEW:
                            job['digest']['not_before']=db.execute('SELECT not_before FROM requirement_review_config WHERE job=?',
                                                                  (job['id'],)).fetchone()[0]
            state['background_jobs']=jobs
        return state

    def action(self,q):
        act=q.get('action')
        if act in ('start_slot','request_model_draft') and type(q.get('expected_version')) is int:
            with closing(self.conn()) as db:
                if copies.pending(db,q.get('project_id'),q.get('entity_id'),q['expected_version']):
                    raise ValueError('此版已预约处理；要改为立即提交，请先到「后台任务」取消预约')
        if act not in SCHEDULE_ACTIONS:return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');target=q.get('entity_id');p=q.get('payload',{})
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():raise KeyError('项目不存在')
            if act=='create_background_job':
                keys(p,['client_id','title','action','first_at','repeat_minutes','digest','copy'])
                if target is not None or not isinstance(p.get('client_id'),str) or not re.fullmatch('[A-Za-z0-9_-]{1,96}',p['client_id']):
                    raise ValueError('缺少稳定提交编号')
                action=p.get('action')
                if not isinstance(action,str) or action not in ACTIONS:raise ValueError('只允许已登记的本机任务')
                title=short(p.get('title'),100);anchor=p.get('first_at');minutes=p.get('repeat_minutes')
                if type(anchor) is not int or not 1<=anchor<UTC_BOUND or type(minutes) is not int or not 0<=minutes<=43200:
                    raise ValueError('请选择有效的日期和分钟间隔（循环 1–43200 分钟）')
                config=p.get('digest')
                fingerprint_body=[pid,title,action,anchor,minutes]
                if action==copies.COPY:
                    if minutes or 'digest' in p or not isinstance(p.get('copy'),dict):
                        raise ValueError('附件处理须逐项明确授权，只能预约一次')
                    fingerprint_body.append(p['copy'])
                elif 'copy' in p:raise ValueError('只读检查不接受工具授权')
                if action in ('project_digest',REVIEW):
                    options=['project_ids','offset_minutes','lookback_minutes']
                    keys(config,options+(['approved_sources_only','not_before'] if action==REVIEW else []))
                    selected=config.get('project_ids');offset=config.get('offset_minutes');lookback=config.get('lookback_minutes')
                    if (not isinstance(selected,list) or not 1<=len(selected)<=10 or
                        not all(isinstance(i,str) and 1<=len(i)<=96 for i in selected) or
                        len(set(selected))!=len(selected) or pid not in selected):
                        raise ValueError('请明确选择 1–10 个项目且包含此任务的关联项目')
                    if type(offset) is not int or not -720<=offset<=840 or type(lookback) is not int or not 1<=lookback<=43200:
                        raise ValueError('请输入有效的 UTC 偏移和汇总时间窗')
                    selected=sorted(selected)
                    if not all(db.execute('SELECT 1 FROM projects WHERE id=?',(i,)).fetchone() for i in selected):
                        raise KeyError('选择的项目不存在')
                    fingerprint_body += [selected,offset,lookback]
                    if action==REVIEW:
                        not_before=config.get('not_before',0)
                        if config.get('approved_sources_only') is not True or type(not_before) is not int or not 0<=not_before<anchor:
                            raise ValueError('先明确同意仅扫描所选项目的已标记来源；时段起点应早于首次运行')
                        fingerprint_body += [not_before]
                elif 'digest' in p:
                    raise ValueError('仅项目汇总接受此配置')
                fingerprint=hashlib.sha256(canon(fingerprint_body).encode()).hexdigest()
                old=db.execute('SELECT fingerprint FROM background_jobs WHERE client=?',(p['client_id'],)).fetchone()
                if old and old[0]!=fingerprint:raise ValueError('同一提交编号不可用于不同任务')
                if not old:
                    if anchor<=time.time():raise ValueError('首次执行时间必须在将来')
                    new_id=uid()
                    db.execute("INSERT INTO background_jobs(id,project,client,fingerprint,title,action,interval_s,anchor,due,status,created) "
                               "VALUES(?,?,?,?,?,?,?,?,?,'active',?)",(new_id,pid,p['client_id'],fingerprint,title,action,minutes*60,anchor,anchor,time.time()))
                    if action==copies.COPY:copies.reserve(self,db,pid,new_id,p['copy'])
                    if action in ('project_digest',REVIEW):
                        db.execute('INSERT INTO background_digest_config VALUES(?,?,?)',(new_id,offset,lookback))
                        db.executemany('INSERT INTO background_digest_scope VALUES(?,?)',[(new_id,i) for i in selected])
                        if action==REVIEW:db.execute('INSERT INTO requirement_review_config VALUES(?,?)',(new_id,not_before))
            elif act=='run_background_job_now':
                keys(p,['client_id'])
                request=p.get('client_id')
                if not isinstance(request,str) or not re.fullmatch('[A-Za-z0-9_-]{1,96}',request):
                    raise ValueError('缺少稳定提交编号')
                item=db.execute("SELECT status FROM background_jobs WHERE project=? AND id=? AND action IN ('project_digest','requirement_review')",(pid,target)).fetchone()
                if not item:raise KeyError('没有此项目的汇总任务')
                old=db.execute('SELECT 1 FROM background_manual_runs WHERE job=? AND client=?',(target,request)).fetchone()
                if not old:
                    if item['status']=='cancelled':raise ValueError('已取消，不能再运行')
                    if db.execute("SELECT 1 FROM background_manual_runs WHERE job=? AND status IN ('queued','running')",(target,)).fetchone():
                        raise ValueError('已有立即运行在排队或处理中')
                    db.execute("INSERT INTO background_manual_runs(job,client,occurrence,planned,status) VALUES(?,?,?,?,'queued')",
                               (target,request,uid(),time.time()))
            else:
                keys(p,[])
                item=db.execute('SELECT * FROM background_jobs WHERE project=? AND id=?',(pid,target)).fetchone()
                if not item:raise KeyError('任务不属于此项目')
                requested={'pause_background_job':'paused','resume_background_job':'active','cancel_background_job':'cancelled'}[act]
                if requested!=item['status']:
                    version(q.get('expected_version'),item['revision'])
                    if item['action']==copies.COPY and item['due'] is None:
                        raise ValueError('预约已认领或结束，请查看对应交付项')
                    allowed={'active':('paused','cancelled'),'paused':('active','cancelled'),'cancelled':(), 'finished':()}
                    if requested not in allowed[item['status']]:raise ValueError('此任务已结束，不能再修改')
                    due=item['due']
                    if requested=='active':
                        if due is None:requested='finished'
                        elif item['interval_s'] and due<=time.time():
                            due=due+(int((time.time()-due)//item['interval_s'])+1)*item['interval_s']
                    elif requested=='cancelled':
                        due=None
                        db.execute("UPDATE background_manual_runs SET status='cancelled',finished=? WHERE job=? AND status='queued'",
                                   (time.time(),target))
                    db.execute('UPDATE background_jobs SET status=?,due=?,revision=revision+1 WHERE id=?',(requested,due,target))
        self.schedules_wake.set()
        return self.state()

    def _claim_background(self,now):
        with closing(self.conn()) as db,db:
            if (not db.execute("SELECT 1 FROM background_jobs WHERE status='active' AND due<=? LIMIT 1",(now,)).fetchone() and
                not db.execute("SELECT 1 FROM background_manual_runs WHERE status='queued' LIMIT 1").fetchone()):
                return None
            db.execute('BEGIN IMMEDIATE')
            j=db.execute("SELECT * FROM background_jobs WHERE status='active' AND due<=? ORDER BY due,id LIMIT 1",(now,)).fetchone()
            if not j:
                m=db.execute("SELECT m.job,m.occurrence,j.project,j.action FROM background_manual_runs m JOIN background_jobs j ON j.id=m.job "
                             "WHERE m.status='queued' AND j.status!='cancelled' ORDER BY m.planned LIMIT 1").fetchone()
                if not m:return None
                db.execute("UPDATE background_manual_runs SET status='running',started=? WHERE occurrence=?",(now,m['occurrence']))
                return m['job'],m['project'],m['action'],m['occurrence'],True
            step=j['interval_s'];skipped=int((now-j['due'])//step) if step else 0
            planned=j['due']+step*skipped
            occurrence=uid()
            db.execute('UPDATE background_jobs SET due=? WHERE id=?',(planned+step if step else None,j['id']))
            db.execute("INSERT INTO background_occurrences(job,planned,occurrence,skipped,status,started) VALUES(?,?,?,?,'running',?)",
                       (j['id'],planned,occurrence,skipped,now))
            return j['id'],j['project'],j['action'],occurrence,False

    def _run_background(self,project,action):
        # The only two entry points are read-only projections of the same authoritative slots.
        with closing(self.conn()) as db:
            db.execute('BEGIN')
            row=db.execute('SELECT status,version FROM projects WHERE id=?',(project,)).fetchone()
            if not row or action not in ('project_progress','approval_backlog'):raise ValueError('unknown registered check')
            slots=self._slots(db,project)
            counts=Counter(s['status'] for s in slots.values())
            if action=='approval_backlog':
                rows={k:n for k,n in sorted(counts.items()) if k in ('review','legacy_review','waiting','evidence_pending','stopping','stopped','diagnosed','invalid_receipt')}
            else:rows=dict(sorted(counts.items()))
            return {'project_version':row['version'],'project_status':row['status'],'total':len(slots),
                    'approved':counts['approved'],'states':rows,'model_calls':0}

    def _schedule_main(self):
        while not self.schedules_closed.is_set():
            try:
                claimed=self._claim_background(time.time())
                if claimed:
                    job,pid,action,occ,manual=claimed
                    try:
                        if action==copies.COPY:
                            status,report=copies.dispatch(self,pid,job,occ)
                        else:
                            report=(None if action==REVIEW else
                                    run_digest(self,job) if action=='project_digest' else self._run_background(pid,action))
                            status='completed'
                    except (sqlite3.Error,ValueError,RuntimeError,KeyError,OSError,TypeError):
                        report=None;status='interrupted' if action==copies.COPY else 'failed'
                    with closing(self.conn()) as db,db:
                        table='background_manual_runs' if manual else 'background_occurrences'
                        if action==REVIEW:
                            db.execute('BEGIN IMMEDIATE')
                            db.execute('SAVEPOINT collect_requirements')
                            try:report=scan_requirements(db,job,time.time())
                            except (sqlite3.Error,ValueError,RuntimeError,KeyError):
                                db.execute('ROLLBACK TO collect_requirements')
                                report=None;status='failed'
                            db.execute('RELEASE collect_requirements')
                        db.execute(f"UPDATE {table} SET status=?,finished=?,report=? WHERE occurrence=? AND status='running'",
                                   (status,time.time(),canon(report) if report is not None else None,occ))
                        if not manual:
                            db.execute("UPDATE background_jobs SET status='finished' WHERE id=? AND status='active' AND interval_s=0 AND due IS NULL",(job,))
                    continue
            except (sqlite3.OperationalError,sqlite3.IntegrityError):
                # A persisted claim stays fenced on restart, including interrupted local dispatch.
                pass
            self.schedules_wake.wait(.20)
            self.schedules_wake.clear()

    def close(self):
        self.schedules_closed.set();self.schedules_wake.set()
        if self.schedules_runner is not None:self.schedules_runner.join(6)
        super().close()

