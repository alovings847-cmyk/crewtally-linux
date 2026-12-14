"""Small local file artifacts. Only selected bytes cross the execution boundary."""
import base64, binascii, hashlib, json, re
from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import stat

MAX_FILES=6
MAX_BYTES=40*1024
_RESERVED=re.compile(r'(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\.|$)',re.I)
_ILLEGAL=re.compile(r'[<>:"\\|?*\x00-\x1f\x7f]')

def fingerprint(manifest):
    return hashlib.sha256(json.dumps(manifest,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def portable_name(path):
    return (isinstance(path,str) and 1<=len(path)<=180 and not _ILLEGAL.search(path)
            and not any(not p or p.strip(' .')!=p or _RESERVED.match(p) for p in path.split('/')))

def parse(files):
    if not isinstance(files,list) or not 1<=len(files)<=MAX_FILES:
        raise ValueError('每次请选择 1–6 个成品文件')
    picked={}
    total=0
    for file in files:
        if not isinstance(file,dict) or set(file)!={'path','base64'}:
            raise ValueError('成品文件结构无效')
        path,encoded=file['path'],file['base64']
        if not portable_name(path):
            raise ValueError('成品文件名必须是可携带的相对路径')
        key=path.casefold()
        if any(key==other or key.startswith(other+'/') or other.startswith(key+'/') for other in picked):
            raise ValueError('成品有重名或文件与目录冲突')
        try:
            data=base64.b64decode(encoded,validate=True)
        except (ValueError,TypeError,binascii.Error) as exc:
            raise ValueError('成品文件编码无效') from exc
        total+=len(data)
        if not data or total>MAX_BYTES:raise ValueError('文件不能为空，合计最多 40 KiB')
        picked[key]=(path,data)
    return sorted(picked.values())

def stage(db,project,files):
    manifest=[]
    for path,data in parse(files):
        sha=hashlib.sha256(data).hexdigest()
        db.execute('INSERT OR IGNORE INTO project_artifact_blobs VALUES(?,?,?)',(project,sha,data))
        manifest.append({'path':path,'size':len(data),'sha256':sha})
    load(db,project,manifest)
    return manifest

def load(db,project,manifest):
    # The original small-file route and fixtures deliberately remain small.
    if any(f.get('storage')==DISK for f in manifest):raise ValueError('大附件必须通过流式入口')
    rows=[]
    for f in manifest:
        with source(db,project,f) as b:
            verify_stream(b,f);b.seek(0)
            rows.append((f['path'],b.read(MAX_BYTES+1)))
    return rows

def encode_for_worker(db,project,job,allow_disk):
    total=0
    def encoded(files):
        nonlocal total
        payload={}
        for f in files:
            if f.get('storage')==DISK:
                if not allow_disk:raise ValueError('此执行器没有本地附件权限')
                verify(db,project,[f],full=False)
                payload[f['path']]={'local_file':str(stored_path(db,project,f))}
            else:
                total+=f['size']
                if total>1024*1024:raise ValueError('一次执行的旧版附件超过 1 MiB，请拆分上游交接')
                _,data=load(db,project,[f])[0]
                payload[f['path']]=base64.b64encode(data).decode('ascii')
        return payload
    own=job.get('business_files')
    return {'own':encoded(own) if own else {},
            'inputs':{slot:encoded(entry['content']['files']) for slot,entry in job.get('inputs',{}).items()
                      if entry['content'].get('files')}}

@contextmanager
def worker_source(payload,f):
    if f.get('storage')==DISK:
        if not isinstance(payload,dict) or set(payload)!={'local_file'}:raise ValueError('缺少锁定的本地附件')
        with disk_source(Path(payload['local_file']),f) as b:yield b
    elif isinstance(payload,str) and 'storage' not in f:
        with BytesIO(base64.b64decode(payload,validate=True)) as b:yield b
    else:raise ValueError('未知执行器附件')

# Legacy JSON remains readable; new file bytes never travel with a JSON job or enter SQLite.

CHUNK=64*1024
MAX_FILE=8*1024*1024
MAX_BATCH=24*1024*1024
DISK='local_file'

def attachment_root(db_path):
    return Path(str(Path(db_path).resolve())+'.attachments')

def object_path(db_path,project,sha):
    if not re.fullmatch('[0-9a-f]{32}',project) or not re.fullmatch('[0-9a-f]{64}',sha):
        raise ValueError('附件指纹或项目编号无效')
    root=attachment_root(db_path)
    path=root/'objects'/project/sha
    if any(p.is_symlink() for p in (root,path.parent.parent,path.parent)):
        raise ValueError('附件目录不能是链接')
    return path

def verify_stream(src,expected,out=None):
    h=hashlib.sha256()
    count=0
    while part:=src.read(CHUNK):
        count+=len(part)
        if count>expected['size']:raise ValueError('附件大小不符')
        h.update(part)
        if out is not None:out.write(part)
    if count!=expected['size'] or h.hexdigest()!=expected['sha256']:
        raise ValueError('附件字节不存在或指纹不一致')
    return count

@contextmanager
def disk_source(path,expected):
    try:
        if path.is_symlink() or not path.is_file():raise OSError('not a regular file')
        fd=os.open(path,os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as f:
            st=os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size!=expected['size']:
                raise ValueError('附件大小不符')
            yield f
    except OSError as exc:
        raise ValueError('本机附件缺失或不可读取') from exc

def db_file(db):
    return db.execute('PRAGMA database_list').fetchone()[2]

def backup_objects(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_attachment_objects'").fetchone():
        return []
    return [dict(project=p,sha256=sha,size=size) for p,sha,size in db.execute(
        'SELECT project,sha256,size FROM project_attachment_objects ORDER BY project,sha256')]

def stored_path(db,project,f):
    row=db.execute('SELECT size FROM project_attachment_objects WHERE project=? AND sha256=?',(project,f['sha256'])).fetchone()
    if not row or row[0]!=f['size']:raise ValueError('附件不属于此项目或未登记')
    return object_path(db_file(db),project,f['sha256'])

@contextmanager
def source(db,project,f):
    if f.get('storage')==DISK:
        with disk_source(stored_path(db,project,f),f) as b:yield b
    elif 'storage' not in f:
        row=db.execute('SELECT value FROM project_artifact_blobs WHERE project=? AND sha256=?',(project,f['sha256'])).fetchone()
        if not row:raise ValueError('旧版项目成品字节不存在')
        with BytesIO(row[0]) as b:yield b
    else:raise ValueError('未知附件存储方式')

def verify(db,project,manifest,*,full=True):
    for f in manifest:
        with source(db,project,f) as b:
            if full or f.get('storage')!=DISK:verify_stream(b,f)
