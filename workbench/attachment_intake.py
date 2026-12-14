"""Private raw HTTP intake; only a completed, version-bound batch can become an artifact."""
from contextlib import closing
from hashlib import sha256
import errno
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
import threading
import time

from artifact_store import (CHUNK,DISK,MAX_BATCH,MAX_FILE,MAX_FILES,attachment_root,disk_source,
                            object_path,portable_name,verify_stream)
from workspace_state import version

_TOKEN=re.compile(r'[0-9a-f]{32}')
_TEMP=re.compile(r'part-[a-z0-9_]{8}\.tmp')
LEASE=20*60
MAX_BATCHES=12
MAX_STAGED=48*1024*1024


def publish(staged,dest,f):
    # One app owns the store. Prefer no-replace links; exFAT and some Windows shares lack them.
    try:os.link(staged,dest)
    except FileExistsError:pass
    except OSError as e:
        if e.errno not in (errno.EXDEV,errno.EPERM,errno.ENOTSUP,errno.EACCES):raise
        if not dest.exists():
            tmp=None
            try:
                with NamedTemporaryFile(dir=staged.parent,prefix='part-',suffix='.tmp',delete=False) as b:
                    tmp=Path(b.name)
                    with disk_source(staged,f) as src:verify_stream(src,f,b)
                    b.flush();os.fsync(b.fileno())
                os.replace(tmp,dest)
            finally:
                if tmp is not None:tmp.unlink(missing_ok=True)
    with disk_source(dest,f) as src:verify_stream(src,f)
    if os.name!='nt':
        for parent in (dest.parent,dest.parent.parent,dest.parent.parent.parent,dest.parent.parent.parent.parent):
            fd=os.open(parent,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
            try:os.fsync(fd)
            finally:os.close(fd)

class AttachmentIntake:
    def __init__(self,workspace):
        self.ws=workspace
        self.incoming=attachment_root(workspace.path)/'incoming'
        self.lock=threading.RLock()
        self.uploads=threading.BoundedSemaphore(2)
        self.batches={}
        # Startup owns the database lock. Only remove this service's temporary file names.
        if self.incoming.exists():
            self._check_directory()
            for p in self.incoming.iterdir():
                if _TEMP.fullmatch(p.name) and p.is_file() and not p.is_symlink():p.unlink()

    def _check_directory(self):
        if self.incoming.parent.is_symlink() or self.incoming.is_symlink():
            raise ValueError('附件暂存目录不能是链接')

    def fields(self,project,slot,revision,batch):
        if (any(not isinstance(k,str) or not _TOKEN.fullmatch(k) for k in (project,slot,batch))
                or type(revision) is not int or revision<1):
            raise ValueError('无效的项目、产物版本或上传批次')
        return project,slot,revision,batch

    def _drop(self,key):
        for _,p in self.batches.pop(key,{'files':{}})['files'].values():p.unlink(missing_ok=True)

    def _prune(self):
        now=time.monotonic()
        for key,q in list(self.batches.items()):
            if q['expiry']<now:self._drop(key)

    def check(self,project,slot,revision):
        with closing(self.ws.conn()) as c:
            row=c.execute('SELECT status FROM projects WHERE id=?',(project,)).fetchone()
            if not row:raise KeyError(project)
            item=self.ws._slots(c,project).get(slot)
            if not item:raise KeyError(slot)
            version(revision,item['version'])
            if row[0]!='active' or item['status']!='ready' or item['delivery_kind']!='business':
                raise ValueError('只能为当前可提交的业务交付暂存附件')

    def stage(self,key,name,body,size):
        if not portable_name(name) or '/' in name:
            raise ValueError('文件名必须是可携带的单一名称')
        if not 0<size<=MAX_FILE:raise ValueError('每个文件须在 1 字节至 8 MiB 内')
        if not self.uploads.acquire(blocking=False):raise ValueError('本机上传繁忙，请重试')
        path=None
        try:
            with self.lock:
                self._prune()
                batch=self.batches.get(key)
                if batch is None:
                    if len(self.batches)>=MAX_BATCHES:raise ValueError('未提交批次太多，取消后再试')
                    batch=self.batches[key]={'expiry':time.monotonic()+LEASE,'files':{}}
            self._check_directory()
            self.incoming.mkdir(mode=0o700,parents=True,exist_ok=True)
            sha=sha256()
            limit=time.monotonic()+90
            with NamedTemporaryFile(dir=self.incoming,prefix='part-',suffix='.tmp',delete=False) as f:
                path=Path(f.name)
                remaining=size
                while remaining:
                    if time.monotonic()>limit:raise ValueError('本机上传超时，请重试')
                    part=body.read(min(remaining,CHUNK))
                    if not part:raise ValueError('上传中断，未登记附件')
                    sha.update(part);f.write(part);remaining-=len(part)
                f.flush()
                os.fsync(f.fileno())
            entry={'path':name,'size':size,'sha256':sha.hexdigest(),'storage':DISK}
            with self.lock:
                if self.batches.get(key) is not batch:raise ValueError('上传已取消或过期')
                self.check(*key[:3])
                files=batch['files']
                old=files.get(name.casefold())
                if old:
                    if old[0]!=entry:raise ValueError('这批已有同名文件；取消后重选')
                    return old[0]
                used=sum(f['size'] for b in self.batches.values() for f,_ in b['files'].values())
                if len(files)>=MAX_FILES or sum(f['size'] for f,_ in files.values())+size>MAX_BATCH or used+size>MAX_STAGED:
                    raise ValueError('每批最多 6 件、24 MiB；或其他未提交批次占用已满')
                files[name.casefold()]=entry,path
                path=None
                return entry
        finally:
            if path is not None:path.unlink(missing_ok=True)
            self.uploads.release()

    def cancel(self,key):
        with self.lock:self._drop(key)

    def _register(self,db,project,entry,staged):
        dest=object_path(self.ws.path,project,entry['sha256'])
        dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        publish(staged,dest,entry)
        db.execute('INSERT OR IGNORE INTO project_attachment_objects VALUES(?,?,?)',(project,entry['sha256'],entry['size']))

    def register_text(self,db,project,name,data):
        # Exactly as for uploaded attachments, stage privately and deduplicate by project and hash.
        if not 0<len(data)<=MAX_FILE:raise ValueError('归档正文大小超出上限')
        entry={'path':name,'size':len(data),'sha256':sha256(data).hexdigest(),'storage':DISK}
        self._check_directory()
        self.incoming.mkdir(mode=0o700,parents=True,exist_ok=True)
        with NamedTemporaryFile(dir=self.incoming,prefix='part-',suffix='.tmp') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
            self._register(db,project,entry,Path(f.name))
        return entry

    def commit(self,db,project,slot,revision,submitted):
        if not isinstance(submitted,dict) or set(submitted)!={'batch','files'}:
            raise ValueError('上传批次格式不符')
        chosen=submitted['files']
        if not isinstance(chosen,list) or not 1<=len(chosen)<=MAX_FILES or any(not isinstance(x,str) for x in chosen):
            raise ValueError('上传批次必须列出选择的文件')
        key=self.fields(project,slot,revision,submitted['batch'])
        with self.lock:
            self._prune()
            batch=self.batches.get(key)
            if not batch or not batch['files']:raise ValueError('上传已取消或过期，请重新选文件')
            rows=sorted(batch['files'].values(),key=lambda p:p[0]['path'])
            entries=[entry for entry,_ in rows]
            if sorted(chosen)!=sorted(f['path'] for f in entries):
                raise ValueError('附件未全部上传或批次已改变')
            for f,staged in rows:
                self._register(db,project,f,staged)
            return entries
