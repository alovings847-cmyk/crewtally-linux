"""Explicit project/slot contracts and human-only bridges for historical evidence."""
from contextlib import closing
import hashlib,json,time
from artifact_store import DISK, fingerprint, stage, verify
from workspace_state import canon, keys, short, uid, version
from exact_slots import digest, refresh_readiness, pinned_inputs

class DeliveryPolicy:
    explicit_slot_contracts=True
    summary_kinds=('progress','blocked','completed','verification_completed')

    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as c,c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS project_artifact_blobs(
                    project TEXT NOT NULL REFERENCES projects(id), sha256 TEXT NOT NULL, value BLOB NOT NULL,
                    PRIMARY KEY(project,sha256));
                CREATE TABLE IF NOT EXISTS project_attachment_objects(
                    project TEXT NOT NULL REFERENCES projects(id), sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                    PRIMARY KEY(project,sha256));
                CREATE TABLE IF NOT EXISTS legacy_revalidations(
                    run TEXT PRIMARY KEY REFERENCES slot_jobs(run), artifact_sha256 TEXT NOT NULL,
                    rationale TEXT NOT NULL, locked_inputs TEXT NOT NULL, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS local_note_redirects(
                    old_note TEXT PRIMARY KEY REFERENCES talk_notes(id), new_note TEXT NOT NULL UNIQUE REFERENCES talk_notes(id));
                CREATE TABLE IF NOT EXISTS creative_resolutions(
                    change_id TEXT NOT NULL, group_id TEXT NOT NULL, rationale TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY(change_id, group_id));
            """)

    def _can_add_slot(self,c,status,pid,node,p):
        if not p.get('recover_empty'):
            return super()._can_add_slot(c,status,pid,node,p)
        if p['recover_empty'] is not True or status!='active' or p.get('required') is False:
            return False
        # A recovery opens exactly one previously empty group; old runs, nodes and sampled artifacts stay untouched.
        return c.execute('SELECT 1 FROM output_slots WHERE project=? AND node=?',(pid,node)).fetchone() is None

    def _before_slot_dispatch(self,c,pid,s,p):
        raw,files,upload=p.get('artifact_text'),p.get('artifact_files'),p.get('artifact_upload')
        if s['delivery_kind']=='business':
            if upload is not None:
                if files is not None or raw not in (None,'') or not hasattr(self,'attachment_intake'):
                    raise ValueError('原文、旧式文件和本机上传批次请选择一种')
                artifact={'business_files':self.attachment_intake.commit(c,pid,s['id'],s['version'],upload)}
            elif files is not None:
                if raw not in (None,''):raise ValueError('成品文件和成品原文请选择一种')
                artifact={'business_files':stage(c,pid,files)}
            else:
                short(raw,12000)
                artifact={'business_artifact':raw}
            return {'delivery_kind':'business','acceptance':s['acceptance'],**artifact}
        if raw is not None or files is not None or upload is not None:
            raise ValueError('此项不是业务交付，请勿提交业务成品')
        return {'delivery_kind':s['delivery_kind'] or 'legacy'}

    def _valid_model_source(self,c,s,intent,record):
        return False

    def _valid_business_source(self,c,pid,s,job,record):
        if record.get('acceptance')!=s['acceptance']:return False
        files=job.get('business_files')
        raw=job.get('business_artifact')
        if files:
            if ('model_source' in job or raw is not None or record.get('provenance')!='human_submitted'
                or (record.get('files'),record.get('artifact_sha256'))!=(files,fingerprint(files))):
                return False
            try:verify(c,pid,files,full=False)
            except ValueError:return False
            return True
        source_ok=(self._valid_model_source(c,s,job,record) if 'model_source' in job else
                   record.get('provenance')=='human_submitted')
        return (source_ok and isinstance(raw,str) and bool(raw.strip()) and not record.get('files')
                and (record.get('text'),record.get('artifact_sha256'))==(raw,hashlib.sha256(raw.encode()).hexdigest()))

    @staticmethod
    def _bound_file_evidence(job,record):
        locked={sid:{'version':entry['version'],'files':entry['content']['files']}
            for sid,entry in job.get('inputs',{}).items() if entry['content'].get('files')}
        return record.get('input_files_read',{})==locked

    def _slots(self,c,pid):
        slots=super()._slots(c,pid)
        for s in slots.values():
            r=s['run']; out=s['output']
            if s['status']=='evidence_pending' and out and out['approved']:
                row=c.execute('SELECT * FROM legacy_revalidations WHERE run=?',(r['id'],)).fetchone()
                if row and (row['artifact_sha256'],json.loads(row['locked_inputs']))==(out['sha256'],s['bound_inputs']):
                    s['status']='approved'
                    s['board_evidence']={'version':s['version'],'artifact_sha256':out['sha256'],'run_id':r['id'],
                      'locked_inputs':s['bound_inputs'],'validation':'legacy_bytes_explicitly_revalidated',
                      'work_done':row['rationale'],'human_reviewed':True}
                else:s['status']='legacy_review'
            if out and s['board_evidence']:
                intent=c.execute('SELECT job FROM slot_dispatch_intents WHERE slot=? AND revision=?',(s['id'],s['version'])).fetchone()
                job=json.loads(intent[0]) if intent else {}
                record=out['content']
                legacy=s['board_evidence']['validation']=='legacy_bytes_explicitly_revalidated'
                if (not legacy and not self._bound_file_evidence(job,record)) or (
                        s['delivery_kind']=='business' and not self._valid_business_source(c,pid,s,job,record)):
                    s['status']='legacy_review' if out['approved'] else 'evidence_pending'
                    s['board_evidence']=None
        refresh_readiness(slots)
        for s in slots.values():
            if s['status']=='ready' and s['inputs'] and all(slots[d]['board_evidence'] for d in s['inputs']):
                s['approved_inputs_sha256']=pinned_inputs(s,slots)
        return slots

    def _summary_details(self,db,pid,status,slots,verified,kind):
        required=[s for s in slots.values() if s['required']!=0]
        groups={r[0] for r in db.execute('SELECT id FROM nodes WHERE pid=?',(pid,))}
        ambiguous=any(not s['delivery_kind'] for s in required)
        missing=any(s['status']!='approved' or not s['board_evidence'] for s in required)
        open_creative=0
        rows=db.execute("SELECT a.* FROM board_automation a JOIN board_level3 l ON l.change_id=a.change_id WHERE l.project=? AND a.kind='creative_judgment'",(pid,))
        for r in rows:
            resolved=db.execute('SELECT 1 FROM creative_resolutions WHERE change_id=? AND group_id=?',(r['change_id'],r['group_id'])).fetchone()
            if json.loads(r['request']).get('required',True) and not resolved:open_creative+=1
        ready=(status=='active' and bool(required) and groups=={s['node'] for s in required} and not missing and not ambiguous and not open_creative)
        business=any(s['delivery_kind']=='business' for s in required)
        if kind in ('completed','verification_completed'):
            if open_creative:raise ValueError('必需判断尚未处理，不能结项')
            if not ready:raise ValueError('必交类别未确认、交付未审核或未补证，不能结项')
            if kind=='completed' and not business:raise ValueError('只有核验记录，不能发布业务完工')
            if kind=='verification_completed' and business:raise ValueError('业务项目不能以仅核验状态结项')
        return {'verified_count':len(verified),'evidence_snapshot_sha256':digest(verified),'total_slots':len(slots),
                'required_slots':len(required),'required_creative_pending':open_creative,
                'all_delivered':bool(ready and business),'verification_complete':bool(ready and not business)}

    def action(self,q):
        cmd=q.get('action')
        if cmd=='review_slot':
            pid=q.get('project_id')
            with closing(self.conn()) as c:
                chosen=self._slots(c,pid).get(q.get('entity_id'))
                if chosen and chosen['output']:
                    files=chosen['output']['content'].get('files',[])
                    if any(f.get('storage')==DISK for f in files):verify(c,pid,files)
        if cmd=='start_project':
            pid=q.get('project_id')
            with closing(self.conn()) as c:
                group={r[0] for r in c.execute('SELECT id FROM nodes WHERE pid=?',(pid,))}
                configured={r[0] for r in c.execute('SELECT s.node FROM output_slots s JOIN slot_contracts k ON k.slot=s.id '
                          'WHERE s.project=? AND k.required=1',(pid,))}
                if not group or group!=configured:
                    raise ValueError('开工前每个执行分组必须有至少一项明确类别和验收要求的必交项')
            return super().action(q)
        if cmd not in ('revalidate_legacy_slot','redirect_legacy_note','resolve_creative_judgment'):
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        with closing(self.conn()) as c,c:
            if not c.execute('SELECT 1 FROM projects WHERE id=?',(pid,)).fetchone():raise KeyError('没有此项目')
            if cmd=='revalidate_legacy_slot':
                keys(p,['run_id','sha256','rationale'])
                s=self._slots(c,pid).get(e)
                if not s:raise KeyError('交付不属于此项目')
                version(v,s['version']);r=s['run'];a=s['output']
                if s['status']!='legacy_review' or not r or not a or not a['approved'] or (r['id'],a['sha256'])!=(p.get('run_id'),p.get('sha256')):
                    raise ValueError('只能复核仍未桥接的原版审批，版本和指纹须一致')
                why=short(p.get('rationale'),2000)
                if s['delivery_kind']=='business':raise ValueError('新业务交付必须通过原始成品绑定，不适用旧批准桥接')
                if digest(a['content'])!=a['sha256'] or r['inputs_read']!=s['bound_inputs']:
                    raise ValueError('原产物或读取回执与批准记录不一致')
                for dep,ref in s['bound_inputs'].items():
                    source=c.execute('SELECT j.run FROM slot_jobs j JOIN slot_approvals ap ON ap.run=j.run JOIN output_slots os ON os.id=j.slot '
                                     'WHERE os.project=? AND j.slot=? AND j.revision=? AND ap.hash=?',(pid,dep,ref['version'],ref['sha256'])).fetchone()
                    if not source or digest(self.sup.get(source['run'])['result'])!=ref['sha256']:
                        raise ValueError('原历史上游输入不可复核')
                c.execute('INSERT INTO legacy_revalidations VALUES(?,?,?,?,?)',(r['id'],a['sha256'],why,canon(s['bound_inputs']),time.time()))
                self._event(c,pid,'legacy_approval_revalidated',{'slot':e,'run':r['id'],'sha256':a['sha256'],'rationale':why})
            elif cmd=='redirect_legacy_note':
                keys(p,['mode'])
                if p.get('mode')!='local_receipt':raise ValueError('请明确同意改为本机只读收件')
                row=c.execute('SELECT n.*,o.synthetic_requested,o.status,o.run FROM talk_notes n JOIN talk_outbox o ON o.note=n.id WHERE n.id=? AND n.project=?',(e,pid)).fetchone()
                if not row:raise KeyError('无此项目留言')
                if not row['synthetic_requested'] or row['run'] is not None or row['status']!='queued':
                    raise ValueError('仅可重新指定未派发的旧模拟留言')
                if not c.execute('SELECT 1 FROM local_note_redirects WHERE old_note=?',(e,)).fetchone():
                    n=uid()
                    c.execute('INSERT INTO talk_notes VALUES(?,?,?,?,?,?,?,?)',
                              (n,pid,row['scope'],row['target'],row['target_revision'],row['body'],time.time(),row['purpose']))
                    self.outbox.enqueue(c,n,pid,row['scope'])
                    c.execute('INSERT INTO local_note_redirects VALUES(?,?)',(e,n))
            else:
                keys(p,['group_id','rationale'])
                g=p.get('group_id');why=short(p.get('rationale'),2000)
                row=c.execute("SELECT a.* FROM board_automation a JOIN board_level3 b ON b.change_id=a.change_id "
                    "WHERE b.project=? AND a.change_id=? AND a.group_id=? AND a.kind='creative_judgment'",(pid,e,g)).fetchone()
                if not row:raise KeyError('不是本项目的判断待办')
                c.execute('INSERT INTO creative_resolutions VALUES(?,?,?,?)',(e,g,why,time.time()))
                result=json.loads(row['result']);result.update(status='resolved_by_human',rationale=why)
                c.execute("UPDATE board_automation SET result=? WHERE change_id=? AND group_id=? AND kind='creative_judgment'",(canon(result),e,g))
        return self.state(pid)

    def state(self,pid=None):
        s=super().state(pid)
        if pid:
            with closing(self.conn()) as c:
                route=c.execute('SELECT r.* FROM local_note_redirects r JOIN talk_notes n ON n.id=r.old_note WHERE n.project=?',(pid,))
                redirected={r['old_note']:r['new_note'] for r in route}
            for note in s['project']['conversations']:
                if note['id'] in redirected:
                    note['delivery_status']='redirected_locally'
                    note['redirected_note']=redirected[note['id']]
                elif note.get('synthetic_requested') and note['delivery_status']=='queued' and not note.get('delivery_run') and self.outbox.fixture is None:
                    note['delivery_status']='route_unavailable'
        return s
