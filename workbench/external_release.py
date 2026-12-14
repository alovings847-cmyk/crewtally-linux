"""Quality approval and customer release are independent decisions."""
from contextlib import closing
import hashlib,json,time
from exact_slots import digest
from artifact_store import verify as verify_files
from delivery_export import RestoreReleaseLocked
from workspace_state import canon,keys,uid,version

_RELEASE_ACTIONS={'set_delivery_audience','preview_delivery_export'}
_AUDIENCES={'internal','external'}
_LIMIT=24*1024*1024
_TTL=1800

class ExternalRelease:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS delivery_audience(
                project TEXT NOT NULL REFERENCES projects(id), slot TEXT NOT NULL REFERENCES output_slots(id),
                approval_run TEXT NOT NULL, approval_sha256 TEXT NOT NULL, slot_revision INTEGER NOT NULL,
                audience TEXT NOT NULL CHECK(audience IN ('internal','external')),
                revision INTEGER NOT NULL, changed_at REAL NOT NULL, PRIMARY KEY(slot,approval_run));
              CREATE TABLE IF NOT EXISTS external_delivery_previews(
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), plan TEXT NOT NULL,
                fingerprint TEXT NOT NULL, issued_at REAL NOT NULL, confirmed_at REAL, archive_sha256 TEXT);
              CREATE INDEX IF NOT EXISTS external_preview_projects ON external_delivery_previews(project,issued_at);
            """)

    @staticmethod
    def _can_classify(s):
        return bool(s and s['delivery_kind']=='business' and s['status']=='approved'
                    and s['output'] and s['output']['approved'] and s['board_evidence'] and s['run'])

    def _audience(self,db,pid,s):
        if not self._can_classify(s):return None
        run=s['run']['id'];sha=s['output']['sha256'];v=s['version']
        record=db.execute("SELECT audience,revision FROM delivery_audience WHERE project=? AND slot=? AND approval_run=? "
                          "AND approval_sha256=? AND slot_revision=?",(pid,s['id'],run,sha,v)).fetchone()
        return {'audience':record['audience'] if record else 'internal','revision':record['revision'] if record else 0,
                'explicit':bool(record),'approval_run':run,'approval_sha256':sha,'version':v}

    def _set_audience(self,db,pid,slot_id,slot_version,p,slots):
        keys(p,['audience','audience_revision','approval_run','approval_sha256'])
        s=slots.get(slot_id)
        if not s:raise KeyError('交付不在此项目')
        a=self._audience(db,pid,s)
        if not a or s['version']!=slot_version or type(slot_version) is not int:
            raise ValueError('只有当前已审核的业务版本可设置交付范围；请刷新')
        decision=p.get('audience')
        if not isinstance(decision,str) or decision not in _AUDIENCES:raise ValueError('请选择项目内部或对外交付')
        if p.get('approval_run')!=a['approval_run'] or p.get('approval_sha256')!=a['approval_sha256']:
            raise ValueError('审批版本已变，请按当前成果重新设置')
        version(p.get('audience_revision'),a['revision'])
        if a['explicit'] and decision==a['audience']:return
        rev=a['revision']+1
        db.execute("""INSERT INTO delivery_audience VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(slot,approval_run) DO UPDATE SET audience=excluded.audience,revision=excluded.revision,changed_at=excluded.changed_at""",
          (pid,slot_id,a['approval_run'],a['approval_sha256'],a['version'],decision,rev,time.time()))
        self._event(db,pid,'delivery_audience_changed',{'slot':slot_id,'version':a['version'],'approval_run':a['approval_run'],
            'approval_sha256':a['approval_sha256'],'audience':decision,'audience_revision':rev})

    def _release_plan(self,db,pid,p,slots):
        verified=[{'slot':s['id'],**s['board_evidence']} for s in slots.values()
                  if s['status']=='approved' and s['board_evidence']]
        self._summary_details(db,pid,p['status'],slots,verified,'completed')
        public=[];total=0
        for s in slots.values():
            a=self._audience(db,pid,s)
            if not a or a['audience']!='external' or not a['explicit']:continue
            row=s['output']['content'];base=f'artifact-{len(public)+1:03d}-V{s["version"]}'
            if row.get('files'):
                parts=[{'filename':self._entry_filename(base,i['path']),'bytes':i['size'],'sha256':i['sha256']}
                       for i in row['files']]
            else:
                data=row['text'].encode('utf8')
                parts=[{'filename':self._entry_filename(base,None),'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}]
            total+=sum(i['bytes'] for i in parts)
            public.append({'slot_id':s['id'],'title':s['name'],'version':s['version'],'approval_sha256':a['approval_sha256'],
                           'approval_run':a['approval_run'],'audience_revision':a['revision'],'files':parts})
        if not public:raise ValueError('没有本版已标为对外交付的成品。旧审批默认为项目内部，须逐项明确设置。')
        if total>_LIMIT:raise ValueError('业务成品太大；请拆成交付批次')
        for entry in public:verify_files(db,pid,slots[entry['slot_id']]['output']['content'].get('files',[]))
        return {'project_id':pid,'project':p['name'],'contents':'approved_external_delivery_only',
                'required_deliverables_reviewed':True,'slots':public}

    def _release_preview(self,db,pid,p,slots):
        plan=self._release_plan(db,pid,p,slots)
        rid=uid();fingerprint=digest([rid,plan]);now=time.time()
        db.execute('INSERT INTO external_delivery_previews(id,project,plan,fingerprint,issued_at) VALUES(?,?,?,?,?)',
                   (rid,pid,canon(plan),fingerprint,now))
        return {'id':rid,'fingerprint':fingerprint,'issued_at':now,'plan':plan}

    def _confirmed_release_plan(self,db,pid,p,slots,payload):
        if payload.get('confirmed') is not True or not isinstance(payload.get('preview_id'),str):
            raise ValueError('直接整包导出已关闭；请准备对外清单并明确确认')
        old=db.execute('SELECT * FROM external_delivery_previews WHERE id=? AND project=?',(payload['preview_id'],pid)).fetchone()
        if not old:raise KeyError('没有此项目的对外清单')
        if getattr(self,'restored_inspection_only',False) and not old['confirmed_at']:
            raise RestoreReleaseLocked('恢复副本只能下载以前已确认且仍有效的对外交付')
        if old['fingerprint']!=payload.get('fingerprint') or (not old['confirmed_at'] and old['issued_at']+_TTL<time.time()):
            raise ValueError('对外清单指纹已变或超时，请重新预览')
        try:current=self._release_plan(db,pid,p,slots)
        except ValueError as exc:raise ValueError('旧对外清单已失效；请重新预览：'+str(exc)) from exc
        if canon(current)!=old['plan'] or digest([old['id'],current])!=old['fingerprint']:
            raise ValueError('对外范围、批准版本或文件已变化；请重新预览')
        return current,old

    def _record_external_archive(self,db,pid,release,result):
        old=db.execute('SELECT * FROM external_delivery_previews WHERE id=? AND project=?',(release['id'],pid)).fetchone()
        expected={(d['title'],d['version'],f['filename'],f['bytes'],f['sha256'])
                  for d in release['entries'] for f in d['files']}
        manifest=result['manifest']
        seen={(m['title'],m['version'],m['filename'],m['bytes'],m['sha256']) for m in manifest['artifacts']}
        if seen!=expected or len(manifest['artifacts'])!=len(expected):raise ValueError('实际包与预览清单不一致，未导出')
        h=result['sha256']
        if not old['confirmed_at']:
            if getattr(self,'restored_inspection_only',False):raise RestoreReleaseLocked('恢复副本不能确认新发布')
            db.execute('UPDATE external_delivery_previews SET confirmed_at=?,archive_sha256=? WHERE id=?',
                       (time.time(),h,old['id']))
            self._event(db,pid,'external_delivery_generated',
                        {'preview':old['id'],'fingerprint':old['fingerprint'],'sha256':h,'files':len(seen)})
        elif old['archive_sha256']!=h:raise ValueError('归档字节与既有确认不符，请重新预览')

    def state(self,pid=None):
        st=super().state(pid)
        if pid:
            p=st['project']
            with closing(self.conn()) as db:
                p['release_audience']={s['id']:self._audience(db,pid,s) for s in p['slots'] if self._can_classify(s)}
                p['confirmed_releases']=[dict(r) for r in db.execute('SELECT id,fingerprint,confirmed_at,archive_sha256 '
                    'FROM external_delivery_previews WHERE project=? AND confirmed_at IS NOT NULL ORDER BY confirmed_at DESC LIMIT 10',(pid,))]
        return st

    def action(self,q):
        op=q.get('action')
        if op not in _RELEASE_ACTIONS:return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,entity,v,payload=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        preview=None
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            p=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            if not p:raise KeyError('没有此项目')
            if p['status']!='active':raise ValueError('项目未开工')
            slots=self._slots(db,pid)
            if op=='set_delivery_audience':
                self._set_audience(db,pid,entity,v,payload,slots)
            else:
                keys(payload,[])
                if entity is not None or v is not None:raise ValueError('对外清单对整个项目预览')
                preview=self._release_preview(db,pid,p,slots)
        st=self.state(pid)
        if preview:st['release_preview']=preview
        return st
