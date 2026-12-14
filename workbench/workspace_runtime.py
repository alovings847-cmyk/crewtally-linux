"""Small host workspaces for built-in, schema-limited tools. Not an untrusted-code sandbox."""
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from artifact_store import MAX_BYTES,disk_source,portable_name,verify_stream,worker_source

COPY='copy_approved_file'
ARCHIVE='archive_approved_text'
TOOLS={
    COPY:{'version':1,'read':'selected_approved_attachment','write':'single_file','network':False},
    ARCHIVE:{'version':1,'read':'selected_approved_text','write':'single_utf8_txt','network':False},
}
_RUN=re.compile('[0-9a-f]{32}')

def attest(data,expected):
    if len(data)!=expected['size'] or hashlib.sha256(data).hexdigest()!=expected['sha256']:
        raise ValueError('工作区文件字节与授权不一致')

def single_name(name):
    if not portable_name(name) or '/' in name:raise ValueError('输出只能填一个可携带文件名，不能填主机路径')
    # Linux filename limits are in bytes, not Unicode characters. Reject
    # unrepresentable local outputs before creating an irreversible dispatch intent.
    if len(name.encode('utf-8'))>255:raise ValueError('本机文件名超过 255 字节，请缩短后重新确认')
    return name

def bounded_read(path,limit=MAX_BYTES):
    if path.is_symlink() or not path.is_file():raise ValueError('工作区输入或输出不是普通文件')
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=limit:raise ValueError('工作区文件大小不符合工具上限')
        data=f.read(limit+1)
    if len(data)>limit:raise ValueError('工作区文件超出上限')
    return data

def directories(root):
    inputs,outputs=root/'input',root/'output'
    if root.is_symlink() or inputs.is_symlink() or outputs.is_symlink() or not inputs.is_dir() or not outputs.is_dir():
        raise ValueError('工具工作区目录不可信')
    return inputs,outputs

def approved_text(record):
    # Use the original UTF-8 bytes: no newline, whitespace or character normalization.
    raw=record.get('text')
    if (record.get('provenance') not in ('human_submitted','model_draft') or record.get('files')
            or not isinstance(raw,str) or not raw.strip()):
        raise ValueError('只可归档已审业务正文，不能归档附件说明或核验记录')
    data=raw.encode('utf-8')
    if hashlib.sha256(data).hexdigest()!=record.get('artifact_sha256'):
        raise ValueError('所选正文与审批时的字节指纹不符')
    return data

def text_filename(value):
    name=single_name(value)
    if not name.casefold().endswith('.txt') or not name[:-4].strip(' .'):
        raise ValueError('归档名须以 .txt 结尾，不支持目录、命令或其他格式')
    return name

def tool_source(task,payload,auth):
    sid=auth['source_slot']
    if auth['name']==ARCHIVE:
        source=task['inputs'][sid]
        if (source['version'],source['sha256'])!=(auth['source_revision'],auth['source_sha256']):
            raise ValueError('正文版本或审批指纹已改变')
        return BytesIO(approved_text(source['content']))
    return worker_source(payload['inputs'][sid][auth['source_file']['path']],auth['source_file'])

def perform_copy(work,run,auth):
    if (auth['name'] not in (COPY,ARCHIVE) or work['id']!=run or work['tool']!=auth['name']
            or auth['version']!=TOOLS[auth['name']]['version']):
        raise ValueError('工具授权与工作区不符')
    src,dst=directories(Path(work['root']))
    name=(text_filename if auth['name']==ARCHIVE else single_name)(auth['output']['path'])
    with disk_source(src/'approved.bin',auth['source_file']) as b,(dst/name).open('xb') as f:
        verify_stream(b,auth['source_file'],f)
    return {'id':work['id'],'tool':auth['name'],'version':auth['version'],'output':auth['output']}

class LocalRunWorkspace:
    """Adapter contract: prepare -> scoped worker -> independently collect -> retire."""
    kind='local_per_run'
    def __init__(self,db):
        self.root=Path(str(Path(db).resolve())+'.execution-workspaces')

    def location(self,r):
        if not isinstance(r,str) or not _RUN.fullmatch(r):raise ValueError('非法工作区编号')
        if self.root.is_symlink():raise ValueError('工作区根目录不得是链接')
        return self.root/r

    def prepare(self,r,task,payload):
        auth=task['workspace_tool']
        if auth['name'] not in TOOLS or auth['version']!=TOOLS[auth['name']]['version']:raise ValueError('工具不在白名单')
        where=self.location(r)
        self.root.mkdir(mode=0o700,exist_ok=True)
        where.mkdir(mode=0o700)
        try:
            with (where/'lease.json').open('x',encoding='utf8') as f:json.dump({'run':r,'tool':auth['name']},f)
            src,dst=where/'input',where/'output'
            src.mkdir(mode=0o700);dst.mkdir(mode=0o700)
            with tool_source(task,payload,auth) as b,(src/'approved.bin').open('xb') as f:
                verify_stream(b,auth['source_file'],f)
        except Exception:
            self.retire(r);raise
        return {'root':str(where),'id':r,'tool':auth['name'],'expected':auth['output']}

    @staticmethod
    def process_options(ctx):
        return {'cwd':ctx['root'],'env':{k:os.environ[k] for k in ('SYSTEMROOT','WINDIR') if k in os.environ}}

    def collect(self,ctx,result):
        where=self.location(ctx['id'])
        _,dst=directories(where)
        output=ctx['expected']
        expected={'id':ctx['id'],'tool':ctx['tool'],'version':TOOLS[ctx['tool']]['version'],'output':output}
        if result.get('workspace_execution')!=expected or result.get('files')!=[output]:
            raise ValueError('工具回执未声明授权输出')
        name=single_name(output['path'])
        if sorted(x.name for x in dst.iterdir())!=[name]:raise ValueError('工具工作区有额外输出')
        with disk_source(dst/name,output) as b:verify_stream(b,output)
        return expected

    def retire(self,r):
        where=self.location(r)
        if where.is_symlink():raise ValueError('拒绝清理被改写的工作区链接')
        if not where.is_dir():return False
        marker=where/'lease.json'
        if not marker.exists():return False
        owner=json.loads(bounded_read(marker,512))
        if owner.get('run')!=r or owner.get('tool') not in TOOLS:raise ValueError('工作区所有权标记不匹配')
        shutil.rmtree(where)
        return True
