"""Current approved deliveries and separately labelled draft inspection."""
from contextlib import closing,contextmanager
import hashlib,json,re,threading,time,uuid
from io import BytesIO
from tempfile import TemporaryFile
from zipfile import ZipFile,ZipInfo,ZIP_DEFLATED
import base64
from artifact_store import CHUNK,DISK,fingerprint,source,verify_stream
from workspace_state import keys,version

MAX_EXPORT=96*1024*1024
_LEASE=120

class RestoreReleaseLocked(Exception):
    pass

def member(name):
    entry=ZipInfo(name,date_time=(1980,1,1,0,0,0))
    entry.create_system=3
    entry.compress_type=ZIP_DEFLATED
    entry.external_attr=0o100600<<16
    return entry

class DeliveryExport:
    def __init__(self,*args):
        super().__init__(*args)
        self.downloads={}
        self.download_lock=threading.Lock()
        self.download_slots=threading.BoundedSemaphore(2)

    @staticmethod
    def _entry_filename(prefix,name):
        return prefix+('/files/'+name if name is not None else '.txt')

    def _deliverable(self,s,draft=False):
        out=s.get('output'); approved=not draft
        if (s['delivery_kind']!='business' or s['status']!=('review' if draft else 'approved')
            or not out or out['approved'] is not approved or not s['board_evidence']
            or s['board_evidence'].get('human_reviewed') is not out['approved']):
            raise ValueError('只能取当前待审稿或当前已审核的业务成品，两种入口不可互换')
        record=out['content'];raw=record.get('text')
        if record.get('provenance') not in ('human_submitted','model_draft','local_workspace_tool') or not isinstance(raw,str):
            raise ValueError('实际成品没有可核对的原始内容')
        if record.get('files'):
            files=record['files']
            sha=fingerprint(files)
            rows=[(f['path'],f,f['sha256']) for f in files]
        else:
            data=raw.encode('utf-8')
            sha=hashlib.sha256(data).hexdigest()
            rows=[(None,data,sha)]
        if sha!=record.get('artifact_sha256'):
            raise ValueError('成品字节指纹不匹配')
        return rows,sha

    @staticmethod
    def _archive(c,pid,body,slots,manifest):
        items=[]
        for prefix,s,rows in slots:
            for name,entry,sha in rows:
                filename=DeliveryExport._entry_filename(prefix,name)
                row={'title':s['name'],'filename':filename,'version':s['version'],
                     'bytes':entry['size'] if name is not None else len(entry),'sha256':sha}
                origin=s['output']['content']['provenance']
                if origin in ('model_draft','local_workspace_tool'):
                    row['source']=('human_approved_'+origin if s['output']['approved'] else origin+'_for_review')
                elif name is not None:row['source']='human_submitted_files'
                items.append((row,entry))
        if sum(row['bytes'] for row,_ in items)>MAX_EXPORT:raise ValueError('组合包最多 96 MiB；请按件导出')
        manifest['artifacts']=[row for row,_ in items]
        with ZipFile(body,'w',ZIP_DEFLATED) as z:
            for row,entry in items:
                if isinstance(entry,bytes):z.writestr(member(row['filename']),entry)
                else:
                    with source(c,pid,entry) as b,z.open(member(row['filename']),'w') as f:
                        verify_stream(b,entry,f)
            z.writestr(member('manifest.json'),json.dumps(manifest,ensure_ascii=False,indent=2).encode())

    def _selection(self,c,pid,e,v,p):
        item=c.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
        if not item:raise KeyError('没有此项目')
        if item['status']!='active':raise ValueError('项目尚未开工，不可取交付')
        slots=self._slots(c,pid)
        mode=p.get('mode')
        release=None
        if mode in ('artifact','draft'):
            s=slots.get(e)
            if not s:raise KeyError('交付不在此项目')
            version(v,s['version'])
            draft=mode=='draft'
            if not draft and p.get('scope')!='local_review':raise ValueError('单件只供本机核对；对外交付请预览选择清单')
            rows,sha=self._deliverable(s,draft)
            if p.get('sha256')!=sha:raise ValueError('页面所见不是当前成品，请刷新后再下载')
            base=(f'artifact-V{s["version"]}' if draft else f'local-review-artifact-V{s["version"]}')
            common={'title':s['name'],'version':s['version'],'artifact_sha256':sha}
            if not draft and rows[0][0] is None:
                return {'format':'text/utf-8','filename':base+'.txt',**common},rows[0][1],release
            manifest={'contents':'unapproved_draft_for_review_only' if draft else 'local_review_approved_artifact_not_for_customer',
                      'artifact_sha256':sha}
            return {'format':'application/zip','filename':('unapproved-draft-' if draft else '')+base+'.zip',
                    'manifest':manifest,**common},[(base,s,rows)],release
        if mode=='project' and e is None and v is None:
            if not hasattr(self,'_confirmed_release_plan'):raise ValueError('没有启用对外清单；整包导出不可用')
            plan,old=self._confirmed_release_plan(c,pid,item,slots,p)
            release={'id':old['id'],'fingerprint':old['fingerprint'],'entries':plan['slots']}
            manifest={k:plan[k] for k in ('project','contents','required_deliverables_reviewed')}
            return {'format':'application/zip','filename':'approved-project-delivery.zip','manifest':manifest},[
                (f'artifact-{i:03d}-V{entry["version"]}',slots[entry['slot_id']],self._deliverable(slots[entry['slot_id']])[0])
                for i,entry in enumerate(plan['slots'],1)],release
        if mode=='local_project_review' and e is None and v is None and p.get('scope')=='local_review':
            verified=[{'slot':s['id'],**s['board_evidence']} for s in slots.values() if s['status']=='approved' and s['board_evidence']]
            self._summary_details(c,pid,item['status'],slots,verified,'completed')
            approved=[s for s in slots.values() if s['delivery_kind']=='business' and s['status']=='approved']
            if not approved:raise ValueError('没有可以打包的当前业务成品')
            manifest={'project':item['name'],'contents':'local_review_approved_project_not_for_customer',
                      'required_deliverables_reviewed':True}
            return {'format':'application/zip','filename':'internal-project-review.zip','manifest':manifest},[
                (f'artifact-{i:03d}-V{s["version"]}',s,self._deliverable(s)[0]) for i,s in enumerate(approved,1)],release
        raise ValueError('不支持的导出方式')

    @staticmethod
    def _selection_fingerprint(result,selected,release):
        refs=[(prefix,s['output']['sha256']) for prefix,s,_ in selected] if isinstance(selected,list) else hashlib.sha256(selected).hexdigest()
        return fingerprint([result,refs,release])

    def _build(self,c,pid,result,selected,body):
        if isinstance(selected,bytes):body.write(selected)
        else:self._archive(c,pid,body,selected,result['manifest'])
        h=hashlib.sha256();result['bytes']=body.tell();body.seek(0)
        while chunk:=body.read(CHUNK):h.update(chunk)
        result['sha256']=h.hexdigest();body.seek(0)

    def _check_and_record_download(self,pid,e,v,p,planned,result,release):
        if not release:return
        # Compression does not hold the write lock. Recheck in a short transaction before authorizing bytes.
        with closing(self.conn()) as writes,writes:
            writes.execute('BEGIN IMMEDIATE' if not getattr(self,'restored_inspection_only',False) else 'BEGIN')
            current,selected,receipt=self._selection(writes,pid,e,v,p)
            if self._selection_fingerprint(current,selected,receipt)!=planned:
                raise ValueError('对外范围或版本变化，未发出文件')
            self._record_external_archive(writes,pid,receipt,result)

    @contextmanager
    def take_delivery_download(self,ticket):
        if not re.fullmatch('[a-f0-9]{32}',ticket):raise ValueError('无效下载编号')
        if not self.download_slots.acquire(blocking=False):raise ValueError('下载繁忙')
        try:
            with self.download_lock: entry=self.downloads.pop(ticket,None)
            if entry is None or entry[0]<time.monotonic():raise ValueError('下载已失效')
            _,pid,e,v,p,expected=entry
            with TemporaryFile() as body:
                with closing(self.conn()) as c:
                    c.execute('BEGIN')
                    result,selected,release=self._selection(c,pid,e,v,p)
                    if self._selection_fingerprint(result,selected,release)!=expected:raise ValueError('交付版本或范围已经变更')
                    self._build(c,pid,result,selected,body)
                self._check_and_record_download(pid,e,v,p,expected,result,release)
                yield result,body
        finally:self.download_slots.release()

    def action(self,q):
        if q.get('action')!='prepare_delivery_export':return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        if not isinstance(p,dict):raise ValueError('无效的导出参数')
        keys(p,['mode','preview_id','fingerprint','confirmed','stream'] if p.get('mode')=='project' else ['mode','sha256','scope','stream'])
        if 'stream' in p and type(p['stream']) is not bool:raise ValueError('无效的下载方式')
        with closing(self.conn()) as c:
            c.execute('BEGIN')
            result,selected,release=self._selection(c,pid,e,v,p)
            expected=self._selection_fingerprint(result,selected,release)
            if p.get('stream'):
                ticket=uuid.uuid4().hex
                with self.download_lock:
                    now=time.monotonic()
                    self.downloads={k:a for k,a in self.downloads.items() if a[0]>now}
                    if len(self.downloads)>=24:raise ValueError('未领取的下载过多，两分钟后重试')
                    self.downloads[ticket]=(now+_LEASE,pid,e,v,p.copy(),expected)
                result['download_path']='/api/delivery/download?ticket='+ticket
            else:
                if isinstance(selected,list) and any(isinstance(f,dict) and f.get('storage')==DISK for _,_,rows in selected for _,f,_ in rows):
                    raise ValueError('此附件请走本机文件下载，不能以 JSON 导出')
                if isinstance(selected,list) and sum(entry['size'] if isinstance(entry,dict) else len(entry)
                         for _,_,rows in selected for _,entry,_ in rows)>24*1024*1024:
                    raise ValueError('兼容 JSON 只支持 24 MiB 以内；请改用本机文件下载')
                with BytesIO() as body:
                    self._build(c,pid,result,selected,body)
                    result.update(base64=base64.b64encode(body.getbuffer()).decode('ascii'))
        if not p.get('stream'):self._check_and_record_download(pid,e,v,p,expected,result,release)
        response=self.state(pid);response['export']=result;return response
