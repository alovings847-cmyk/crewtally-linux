"""Local single-owner process supervisor. Call after project/node authorization, not as a public RPC."""
import contextlib, ctypes, hashlib, io, json, os, runpy, sqlite3, subprocess, sys, threading, time, uuid
from pathlib import Path

class Supervisor:
    def __init__(self, db_path, worker_script=None):
        self.db = str(Path(db_path).resolve())
        self.script = str(Path(worker_script or __file__).resolve())
        self.executor_kind='local_test_worker' if worker_script else 'fixed_local'
        self.artifact_db=None
        self.workspace=None
        self.workspace_scan_at=0
        self.owner = uuid.uuid4().hex
        self.lock = threading.RLock()
        self.live = {}
        self.threads=set()
        self.closed = False
        with self.tx() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS aw_runs(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,node_id TEXT NOT NULL,request_id TEXT NOT NULL,text TEXT NOT NULL,owner TEXT NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,pid INTEGER,predecessor TEXT,checkpoint INTEGER NOT NULL DEFAULT 0,result TEXT,cause TEXT,deadline REAL NOT NULL,timeout REAL NOT NULL,exit_code INTEGER,stop_reason TEXT,UNIQUE(project_id,node_id,request_id),UNIQUE(predecessor))''')
            c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS aw_live_node ON aw_runs(project_id,node_id) WHERE state IN ('starting','running','stopping')''')
            c.execute('CREATE TABLE IF NOT EXISTS aw_run_events(seq INTEGER PRIMARY KEY,run_id TEXT,ts REAL,kind TEXT,note TEXT)')
            columns={r['name'] for r in c.execute("PRAGMA table_info(aw_runs)")}
            if 'inputs_read' not in columns:
                c.execute("ALTER TABLE aw_runs ADD COLUMN inputs_read TEXT")
            if 'superseded' not in columns:
                c.execute("ALTER TABLE aw_runs ADD COLUMN superseded INTEGER NOT NULL DEFAULT 0")
            if 'handoff_bundle' not in columns:
                c.execute("ALTER TABLE aw_runs ADD COLUMN handoff_bundle TEXT")
            if 'executor_kind' not in columns:
                c.execute("ALTER TABLE aw_runs ADD COLUMN executor_kind TEXT NOT NULL DEFAULT 'legacy_not_recorded'")
            old_usage={r['name'] for r in c.execute("PRAGMA table_info(aw_qa_usage)")}
            if old_usage and 'scope' not in old_usage:
                c.execute('ALTER TABLE aw_qa_usage RENAME TO aw_qa_usage_v1')
            c.execute('''CREATE TABLE IF NOT EXISTS aw_qa_usage(
                scope TEXT NOT NULL, receipt_id TEXT NOT NULL, run TEXT NOT NULL REFERENCES aw_runs(id),
                receipt TEXT, observed_at REAL, admitted_at REAL, late INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(scope,receipt_id))''')
            if old_usage and 'scope' not in old_usage:
                from usage_ledger import QA_SCOPE
                c.execute('INSERT INTO aw_qa_usage(scope,receipt_id,run,receipt,observed_at) '
                          'SELECT ?,receipt_id,run,receipt,observed_at FROM aw_qa_usage_v1',(QA_SCOPE,))
                c.execute('DROP TABLE aw_qa_usage_v1')
            c.execute('CREATE INDEX IF NOT EXISTS aw_usage_by_run ON aw_qa_usage(run)')
    @contextlib.contextmanager
    def tx(self):
        c=sqlite3.connect(self.db,timeout=10,isolation_level=None); c.row_factory=sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE'); yield c; c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()
    @staticmethod
    def _ev(c,r,k,n=''):
        c.execute('INSERT INTO aw_run_events(run_id,ts,kind,note) VALUES(?,?,?,?)',(r,time.time(),k,n))
    @staticmethod
    def _view(row):
        if row is None: raise KeyError('unknown run')
        d=dict(row)
        for k in ('owner','text','request_id','timeout','handoff_bundle'): d.pop(k)
        if d['result'] is not None: d['result']=json.loads(d['result'])
        if d['inputs_read'] is not None: d['inputs_read']=json.loads(d['inputs_read'])
        return d
    def get(self,run_id):
        with self.tx() as c: return self._view(c.execute('SELECT * FROM aw_runs WHERE id=?',(run_id,)).fetchone())
    def list_runs(self,project_id):
        with self.tx() as c: return [self._view(r) for r in c.execute('SELECT * FROM aw_runs WHERE project_id=? ORDER BY rowid',(project_id,))]
    def find_request(self,project,slot,request_id):
        with self.tx() as c:
            row=c.execute('SELECT * FROM aw_runs WHERE project_id=? AND node_id=? AND request_id=?',
                          (project,slot,request_id)).fetchone()
            return self._view(row) if row else None
    def events(self,run_id):
        with self.tx() as c: return [dict(r) for r in c.execute('SELECT seq,ts,kind,note FROM aw_run_events WHERE run_id=? ORDER BY seq',(run_id,))]
    def start(self,project_id,node_id,text,timeout_s=1800,*,request_id,model_secret=None):
        return self._start(project_id,node_id,text,timeout_s,request_id,None,model_secret=model_secret)
    def _start(self,p,n,t,s,q,prior,handoff_bundle=None,*,model_secret=None):
        if not all(isinstance(x,str) and x and len(x)<=256 for x in (p,n,q)) or not isinstance(t,str) or len(t.encode())>1000000 or not isinstance(s,(int,float)) or not 0.05<=s<=86400: raise ValueError('invalid local task')
        pinned=canonical_handoff(handoff_bundle) if handoff_bundle is not None else None
        with self.lock:
            if self.closed: raise ValueError('closed')
            r=uuid.uuid4().hex; cp=0; artifact_bytes=None;task=None
            with self.tx() as c:
                old=c.execute('SELECT * FROM aw_runs WHERE project_id=? AND node_id=? AND request_id=?',(p,n,q)).fetchone()
                if old:
                    if (old['text'],old['timeout'],old['predecessor'],old['handoff_bundle'])!=(t,s,prior,pinned): raise ValueError('conflicting request_id')
                    return self._view(old)
                last=c.execute('SELECT id,state,checkpoint,superseded FROM aw_runs WHERE project_id=? AND node_id=? ORDER BY rowid DESC LIMIT 1',(p,n)).fetchone()
                if prior is not None:
                    if not last or last['superseded'] or (last['id'],last['state'])!=(prior,'diagnosed'): raise ValueError('must diagnose latest stopped run before handoff')
                    cp=last['checkpoint']
                elif last and not (last['state']=='completed' or (last['state'] in ('stopped','diagnosed') and last['superseded'])): raise ValueError('active or unfinished node; use handoff')
                if self.artifact_db:
                    from artifact_store import encode_for_worker
                    task=json.loads(t)
                    if isinstance(task,dict) and task.get('kind')=='approved-output-inputs':
                        with contextlib.closing(sqlite3.connect(Path(self.artifact_db).as_uri()+'?mode=ro',uri=True)) as source:
                            artifact_bytes=encode_for_worker(source,p,task,self.executor_kind in ('fixed_local','local_test_worker'))
                c.execute("INSERT INTO aw_runs(id,project_id,node_id,request_id,text,owner,state,predecessor,checkpoint,deadline,timeout,executor_kind,handoff_bundle) VALUES(?,?,?,?,?,?,'starting',?,?,?,?,?,?)",(r,p,n,q,t,self.owner,prior,cp,time.time()+s,s,self.executor_kind,pinned))
                self._ev(c,r,'reserved',prior or '')
            proc=None;work=None
            try:
                options={}
                if self.workspace and isinstance(task,dict) and task.get('workspace_tool'):
                    work=self.workspace.prepare(r,task,artifact_bytes)
                    with self.tx() as c:self._ev(c,r,'workspace_prepared',json.dumps({'id':r,'tool':work['tool']}))
                    options=self.workspace.process_options(work)
                if self.executor_kind=='loopback_text_model':
                    # Never inherit other roles' credentials or user proxy settings.
                    options['env']={k:os.environ[k] for k in ('SYSTEMROOT','WINDIR') if k in os.environ}
                    if model_secret is not None:options['env']['STUDIO_BOUND_MODEL_SECRET']=model_secret
                proc=subprocess.Popen([sys.executable,'-I','-u','-X','utf8',str(Path(__file__).resolve()),'--managed-worker',self.script],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,close_fds=True,**options)
                self.live[r]=proc
                with self.tx() as c:
                    if not c.execute("UPDATE aw_runs SET state='running',pid=?,version=version+1 WHERE id=? AND state='starting' AND owner=?",(proc.pid,r,self.owner)).rowcount: raise ValueError('reservation lost')
                    self._ev(c,r,'started',str(proc.pid))
                job=dict(run_id=r,text=t,checkpoint=cp,predecessor=prior)
                if artifact_bytes and (artifact_bytes['own'] or artifact_bytes['inputs']):
                    job['artifact_bytes']=artifact_bytes
                if work:job['workspace']={k:work[k] for k in ('root','id','tool')}
                if pinned is not None:job['handoff_bundle']=json.loads(pinned)
                job=json.dumps(job,ensure_ascii=False).encode()+b'\n'
                expected=None
                if (self.executor_kind=='fixed_local' and isinstance(task,dict)
                        and task.get('kind')=='approved-output-inputs' and 'change_requirement' in task):
                    expected=receipt_digest(task['change_requirement'])
                th=threading.Thread(target=self._communicate,args=(r,proc,job,work,expected),daemon=True)
                self.threads.add(th);th.start()
            except Exception as e:
                self._stop(r,'launch:'+type(e).__name__)
                if work and (proc is None or proc.poll() is not None):self._retire_workspace(r)
                raise
        return self.get(r)
    def project_usage(self,project_id):
        with self.tx() as c:
            rows={}
            for r in c.execute('SELECT id,node_id,predecessor,state,executor_kind FROM aw_runs '
                               'WHERE project_id=? ORDER BY rowid',(project_id,)):
                rows[r['id']]=dict(r)|{'calls':[],'actual_billed_amount':None,
                    'external_requests':0 if r['executor_kind']=='fixed_local' else None}
            for r in c.execute('SELECT u.* FROM aw_qa_usage u JOIN aw_runs a ON a.id=u.run '
                               'WHERE a.project_id=? ORDER BY u.rowid',(project_id,)):
                call=dict(r)
                del call['run']
                call['receipt']=json.loads(call['receipt']) if call['receipt'] else None
                call['usage_status']=call['receipt']['usage_status'] if call['receipt'] else 'unobserved'
                call['recorded_after_stop']=bool(call.pop('late'))
                rows[r['run']]['calls'].append(call)
            observed=0
            for d in rows.values():
                calls=d['calls'];one=calls[0] if len(calls)==1 else None
                states={call['usage_status'] for call in calls}
                # The legacy single receipt is never replaced by a fabricated aggregate receipt.
                d['receipt']=one['receipt'] if one else None
                d['observed_at']=one['observed_at'] if one else None
                n=sum(call['receipt'] is not None for call in calls);observed+=n
                if n:d['observed_call_scope']='loopback_fixture'
                if states=={'reported'}:d['usage_status']='reported'
                elif states & {'reported','partial'}:d['usage_status']='partial'
                elif 'unobserved' in states:d['usage_status']='unobserved'
                elif states:d['usage_status']='not_returned'
                else:d['usage_status']='not_applicable' if d['executor_kind']=='fixed_local' else 'unobserved'
            return {'rows':list(rows.values()),'configured_external_billing':False,
                    'local_fixture_receipts':observed,'local_fixture_calls':sum(len(d['calls']) for d in rows.values())}
    def _test_usage_frame(self,r,frame,*,admitting=False):
        from usage_ledger import canonical,qa_call_id,qa_receipt,QA_SCOPE
        if self.executor_kind!='local_test_worker':
            raise ValueError('固定执行器不接受外部计量回执')
        try:
            rec=None if admitting else qa_receipt(frame)
            rid=qa_call_id(frame if admitting else rec['receipt_id'])
        except ValueError:
            with self.tx() as c:self._ev(c,r,'usage_fixture_refused','invalid test call or receipt')
            return
        with self.tx() as c:
            a=c.execute("SELECT state,owner,superseded,deadline FROM aw_runs WHERE id=?",(r,)).fetchone()
            if not a or a['owner']!=self.owner:return
            now=time.time()
            open_lease=a['state']=='running' and not a['superseded'] and a['deadline']>=now
            prior=c.execute('SELECT run,receipt FROM aw_qa_usage WHERE scope=? AND receipt_id=?',(QA_SCOPE,rid)).fetchone()
            if prior and prior['run']!=r:
                self._ev(c,r,'usage_fixture_conflict','call identifier already has an owner')
                return
            if admitting:
                if not open_lease:
                    self._ev(c,r,'usage_fixture_admission_refused',rid)
                elif not prior:
                    c.execute('INSERT INTO aw_qa_usage(scope,receipt_id,run,admitted_at) VALUES(?,?,?,?)',(QA_SCOPE,rid,r,now))
                    self._ev(c,r,'usage_fixture_call_registered',rid)
                return
            text=canonical(rec)
            if prior and prior['receipt'] is not None:
                if prior['receipt']!=text:self._ev(c,r,'usage_fixture_conflict',rid)
                return
            # A stopped execution cannot establish a new call, but an already owned call can return accounting.
            if not open_lease and not prior:
                self._ev(c,r,'usage_fixture_refused','unregistered call after local stop')
                return
            if prior:
                c.execute('UPDATE aw_qa_usage SET receipt=?,observed_at=?,late=? WHERE scope=? AND receipt_id=?',
                          (text,now,int(not open_lease),QA_SCOPE,rid))
            else:
                c.execute('INSERT INTO aw_qa_usage(scope,receipt_id,run,receipt,observed_at) VALUES(?,?,?,?,?)',
                          (QA_SCOPE,rid,r,text,now))
            self._ev(c,r,'usage_fixture_recorded',rec['receipt_sha256'])
    def change_events(self,project):
        records={}
        with self.tx() as c:
            rows=c.execute("SELECT e.* FROM aw_run_events e JOIN aw_runs r ON r.id=e.run_id "
                           "WHERE r.project_id=? AND r.executor_kind='fixed_local' "
                           "AND e.kind IN ('change_read','change_produced')",(project,))
            for row in rows:records.setdefault(row['run_id'],{})[row['kind']]=dict(row)
        return records

    def _communicate(self,r,proc,job,work=None,expected=None):
        result=None; reason='worker exited without valid result'
        required=None;produced=None
        try:
            proc.stdin.write(job);proc.stdin.flush()
            while True:
                raw=proc.stdout.readline(65537)
                if not raw: break
                if len(raw)>65536: raise ValueError('oversized worker message')
                m=json.loads(raw)
                if not isinstance(m,dict): raise ValueError('invalid worker protocol')
                if set(m)=={'usage_receipt'}:
                    self._test_usage_frame(r,m['usage_receipt']);continue
                if set(m)=={'usage_call_started'}:
                    self._test_usage_frame(r,m['usage_call_started'],admitting=True);continue
                if result is not None: raise ValueError('invalid worker protocol')
                if set(m)=={'progress'} and type(m['progress']) is int:
                    with self.tx() as c:
                        cp=m['progress']; now=time.time()
                        if c.execute("UPDATE aw_runs SET checkpoint=?,deadline=?+timeout,version=version+1 WHERE id=? AND state='running' AND owner=? AND superseded=0 AND checkpoint<? AND deadline>=?",(cp,now,r,self.owner,cp,now)).rowcount:self._ev(c,r,'progress',str(cp))
                elif set(m) in ({'inputs_read'},{'inputs_read','change_read'}) and isinstance(m['inputs_read'],dict):
                    evidence=json.dumps(m['inputs_read'],ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
                    with self.tx() as c:
                        old=c.execute("SELECT text FROM aw_runs WHERE id=?",(r,)).fetchone()
                        task=json.loads(old['text'])
                        want=read_pinned_inputs(task)
                        if m.get('change_read')!=expected:raise ValueError('wrong change receipt')
                        required=expected
                        if want is None or m['inputs_read']!=want: raise ValueError('worker input receipt does not match input bytes')
                        if not c.execute("UPDATE aw_runs SET inputs_read=? WHERE id=? AND owner=? AND state='running' AND superseded=0 AND inputs_read IS NULL",(evidence,r,self.owner)).rowcount:raise ValueError('receipt belongs to revoked or completed run')
                        self._ev(c,r,'inputs_read',evidence)
                        if required:self._ev(c,r,'change_read',required)
                elif set(m) in ({'result'},{'result','change_output'}) and isinstance(m['result'],dict):
                    if required:
                        produced=receipt_digest(m['result'])
                        if m.get('change_output')!=receipt_digest([r,required,produced]):
                            raise ValueError('wrong change result receipt')
                    elif 'change_output' in m:raise ValueError('missing change read')
                    result=json.dumps(m['result'],ensure_ascii=False,allow_nan=False)
                else: raise ValueError('invalid worker protocol')
            code=proc.wait(timeout=2)
            if code==0 and result is not None:
                workspace_proof=self.workspace.collect(work,json.loads(result)) if work else None
                with self.tx() as c:
                    card_json=c.execute('SELECT handoff_bundle FROM aw_runs WHERE id=?',(r,)).fetchone()[0]
                    if expected and not produced:raise ValueError('missing change receipt')
                    if card_json and json.loads(result).get('handoff_sha256')!=json.loads(card_json)['sha256']:
                        reason='handoff receipt does not match the pinned card'
                        self._ev(c,r,'handoff_receipt_refused',reason)
                    elif c.execute("UPDATE aw_runs SET state='completed',result=?,exit_code=0,version=version+1 WHERE id=? AND owner=? AND state='running' AND superseded=0 AND deadline>=?",(result,r,self.owner,time.time())).rowcount:
                        if produced:self._ev(c,r,'change_produced',produced)
                        if workspace_proof:self._ev(c,r,'workspace_output_attested',json.dumps(workspace_proof,ensure_ascii=False))
                        self._ev(c,r,'completed'); return
                    else:
                        self._ev(c,r,'result_refused','revoked or deadline passed')
                        reason='late or revoked result'
            elif code!=0: reason='worker exit '+str(code)
        except Exception as e: reason='worker protocol: '+type(e).__name__
        finally:
            if self.get(r)['state']!='completed': self._stop(r,reason)
            for stream in (proc.stdin,proc.stdout):
                try: stream.close()
                except OSError: pass
            if proc.poll() is not None:
                if work:self._retire_workspace(r)
                with self.lock:self.live.pop(r,None)
            with self.lock:self.threads.discard(threading.current_thread())
    def _retire_workspace(self,run):
        try:
            if self.workspace.retire(run):
                with self.tx() as c:self._ev(c,run,'workspace_removed',run)
        except (ValueError,OSError):
            with self.tx() as c:self._ev(c,run,'workspace_cleanup_unconfirmed',run)

    def _recover_workspaces(self):
        now=time.monotonic()
        if not self.workspace or now-self.workspace_scan_at<2:return
        self.workspace_scan_at=now
        root=self.workspace.root
        if not root.is_dir() or root.is_symlink():return
        try:entries=tuple(root.iterdir())
        except OSError:return  # A scratch cleanup failure cannot disable the shared project scheduler.
        for d in entries:
            if not d.is_dir() or d.is_symlink():continue
            with self.tx() as c:row=c.execute("SELECT state,pid,owner FROM aw_runs WHERE id=?",(d.name,)).fetchone()
            if row and row['owner']!=self.owner and self._gone(row['pid']):self._retire_workspace(d.name)

    @staticmethod
    def _gone(pid):
        if pid is None:return True
        if os.name=='nt':
            from ctypes import wintypes as w
            k=ctypes.WinDLL('kernel32',use_last_error=True)
            k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]; k.OpenProcess.restype=w.HANDLE
            k.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD]; k.WaitForSingleObject.restype=w.DWORD
            k.CloseHandle.argtypes=[w.HANDLE]
            h=k.OpenProcess(0x100000,False,pid)
            if not h:return ctypes.get_last_error()==87
            try:return k.WaitForSingleObject(h,0)==0
            finally:k.CloseHandle(h)
        try:os.kill(pid,0)
        except ProcessLookupError:return True
        except (PermissionError,OSError):return False
        try:return Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].lstrip().split()[0]=='Z'
        except (OSError,IndexError):return False
    def _stop(self,r,reason):
        with self.lock:
            with self.tx() as c:
                row=c.execute('SELECT state,pid FROM aw_runs WHERE id=?',(r,)).fetchone()
                if not row or row['state'] not in ('starting','running','stopping'):return
                if reason=='progress deadline exceeded' and row['state']!='stopping':
                    due=c.execute('SELECT deadline FROM aw_runs WHERE id=?',(r,)).fetchone()[0]
                    if due>=time.time():return
                if row['state']!='stopping':
                    c.execute("UPDATE aw_runs SET state='stopping',stop_reason=?,version=version+1 WHERE id=?",(reason,r)); self._ev(c,r,'lease_revoked',reason)
            proc=self.live.get(r);code=None
            if proc is not None:
                if proc.poll() is None:
                    try:proc.terminate();proc.wait(timeout=0.4)
                    except (ProcessLookupError,subprocess.TimeoutExpired):
                        if proc.poll() is None:
                            try:proc.kill();proc.wait(timeout=1.5)
                            except (ProcessLookupError,subprocess.TimeoutExpired,OSError):pass
                    except OSError:pass
                code=proc.poll();gone=code is not None
            else:gone=self._gone(row['pid'])
            if gone:
                with self.tx() as c:
                    if c.execute("UPDATE aw_runs SET state='stopped',exit_code=?,version=version+1 WHERE id=? AND state='stopping'",(code,r)).rowcount:self._ev(c,r,'exit_confirmed',str(code) if code is not None else 'not live')
    def revoke(self,run_id,reason):
        with self.tx() as c:
            if c.execute("UPDATE aw_runs SET superseded=1,version=version+1 WHERE id=? AND superseded=0",(run_id,)).rowcount:
                self._ev(c,run_id,'superseded',reason)
        self._stop(run_id,reason)
        return self.get(run_id)
    def recover_unfed_models(self):
        # Called once, while holding the workspace lock. This executor registers
        # its PID and "started" together before handing a job to the worker.
        # A launched child may exist; a reservation alone cannot attest its exit.
        if self.executor_kind != 'loopback_text_model':return
        with self.tx() as c:
            rows=c.execute("""SELECT id FROM aw_runs r WHERE state='starting' AND owner<>?
                AND executor_kind='loopback_text_model' AND superseded=0 AND pid IS NULL
                AND request_id='role:'||node_id AND inputs_read IS NULL AND result IS NULL
                AND exit_code IS NULL AND stop_reason IS NULL AND predecessor IS NULL
                AND (SELECT COUNT(*) FROM aw_run_events e WHERE e.run_id=r.id)=1
                AND EXISTS (SELECT 1 FROM aw_run_events e WHERE e.run_id=r.id AND kind='reserved')""",
                (self.owner,)).fetchall()
            for row in rows:
                c.execute("""UPDATE aw_runs SET state='stopped',stop_reason='model_dispatch_interrupted',
                    version=version+1 WHERE id=?""",(row['id'],))
                self._ev(c,row['id'],'model_dispatch_interrupted')

    def recover_unfed_slots(self):
        # The instance lock is held at startup. _start commits 'started' and PID
        # before sending stdin. A child may exist, but it cannot consume a job
        # in this window. This is NOT proof of process exit or model cancellation.
        with self.tx() as c:
            rows=c.execute("""SELECT id FROM aw_runs WHERE state='starting' AND owner<>?
                AND executor_kind='fixed_local' AND superseded=0 AND pid IS NULL
                AND inputs_read IS NULL AND result IS NULL AND exit_code IS NULL
                AND (request_id GLOB 'slot:*' OR request_id GLOB 'slot-handoff:*')""",(self.owner,)).fetchall()
            for row in rows:
                run=row['id']
                events={e[0] for e in c.execute('SELECT kind FROM aw_run_events WHERE run_id=?',(run,))}
                if 'reserved' not in events or events-{'reserved','workspace_prepared','workspace_removed','workspace_cleanup_unconfirmed'}:
                    continue
                c.execute("""UPDATE aw_runs SET state='stopped',stop_reason='dispatch_interrupted',
                             version=version+1 WHERE id=?""",(run,))
                self._ev(c,run,'dispatch_interrupted','local task not sent before owner changed')

    def tick(self):
        self._recover_workspaces()
        with self.tx() as c:rows=c.execute("SELECT id,state,deadline,owner,pid FROM aw_runs WHERE state IN('running','starting','stopping')").fetchall()
        for x in rows:
            if x['state']=='stopping':self._stop(x['id'],'requested')
            elif x['deadline']<time.time():self._stop(x['id'],'progress deadline exceeded')
            elif x['owner']!=self.owner and x['pid'] is not None and self._gone(x['pid']):self._stop(x['id'],'previous owner; original process is no longer live')
    def diagnose(self,run_id,cause):
        if not isinstance(cause,str) or not cause.strip() or len(cause)>4000:raise ValueError('write verified cause before handoff')
        with self.tx() as c:
            if not c.execute("UPDATE aw_runs SET state='diagnosed',cause=?,version=version+1 WHERE id=? AND state='stopped'",(cause.strip(),run_id)).rowcount:raise ValueError('exit must be confirmed before diagnosis')
            self._ev(c,run_id,'diagnosed',cause.strip())
        return self.get(run_id)
    def handoff(self,run_id,*,request_id,handoff_bundle=None):
        with self.tx() as c:old=c.execute('SELECT * FROM aw_runs WHERE id=?',(run_id,)).fetchone()
        if old is None:raise KeyError('unknown run')
        return self._start(old['project_id'],old['node_id'],old['text'],old['timeout'],request_id,run_id,handoff_bundle)
    def close(self):
        with self.lock:self.closed=True;ids=list(self.live)
        for r in ids:self._stop(r,'supervisor shutdown')
        with self.lock:threads=tuple(self.threads)
        for th in threads:th.join(timeout=3)

def canonical_handoff(bundle):
    body=json.dumps(bundle['card'],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    if hashlib.sha256(body).hexdigest()!=bundle['sha256']:
        raise ValueError('pinned handoff digest mismatch')
    return json.dumps(bundle,ensure_ascii=False,sort_keys=True,separators=(',',':'))

def receipt_digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def read_pinned_inputs(job):
    if not isinstance(job,dict) or job.get('kind')!='approved-output-inputs':return None
    out={}
    for slot,entry in job['inputs'].items():
        b=json.dumps(entry['content'],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        actual=hashlib.sha256(b).hexdigest()
        if actual!=entry['sha256']:raise ValueError('input bytes do not match pinned hash')
        out[slot]={'version':entry['version'],'sha256':actual}
    return out

def managed_worker(script):
    # This inherited pipe is tied to the original supervisor, not a reusable PID.
    pipe=sys.stdin.buffer
    data=pipe.readline(8000001)
    if not data or not data.endswith(b'\n'):
        os._exit(72)
    parent_fd=pipe.fileno()
    def watch_supervisor():
        try:os.read(parent_fd,1)
        finally:os._exit(72)
    threading.Thread(target=watch_supervisor,daemon=True).start()
    sys.stdin=io.TextIOWrapper(io.BytesIO(data),encoding='utf-8')
    sys.argv=[script,'--supervised-worker']
    runpy.run_path(script,run_name='__main__')

def local_worker():
    data=sys.stdin.buffer.readline(8000001)
    job=json.loads(data)
    try: parsed=json.loads(job['text'])
    except ValueError: parsed=None
    refs=read_pinned_inputs(parsed)
    if refs is not None:print(json.dumps({'inputs_read':refs}),flush=True)
    content=job['text'].encode();lines=job['text'].splitlines()
    result={'executor':'local-text-inspection','bytes':len(content),'lines':len(lines),'nonempty_lines':sum(bool(l.strip()) for l in lines),'sha256':hashlib.sha256(content).hexdigest()}
    if 'handoff_bundle' in job:
        canonical_handoff(job['handoff_bundle'])
        result['handoff_sha256']=job['handoff_bundle']['sha256']
    print(json.dumps({'result':result}),flush=True)
    os._exit(0)

if __name__=='__main__':
    if sys.argv[1:]==['--supervised-worker']:local_worker()
    elif len(sys.argv)==3 and sys.argv[1]=='--managed-worker':managed_worker(sys.argv[2])

