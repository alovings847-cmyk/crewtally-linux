"""Local private backup and inspection-only restore for the unified workspace."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime,timezone
from hashlib import sha256
import json,os,re,shutil,sqlite3,stat,sys,tempfile
from pathlib import Path
from zipfile import BadZipFile,ZipFile,ZIP_DEFLATED

from artifact_store import (MAX_FILE,attachment_root,backup_objects,disk_source,fingerprint,object_path,verify as verify_files,verify_stream)
from workspace_state import canon
from project_budget import settle

NAME='workspace.sqlite3'
INCOMPLETE='.studio-restore-incomplete'
PARTS={'':'workspace','.runs':'slot-runtime','.talk-runs':'conversation-runtime','.model-runs':'model-runtime',
       '.project-chat-runs':'supervisor-chat-runtime','.diagnostic-runs':'diagnostic-runtime'}
LEGACY_FORMAT='studio-private-backup/v1'
FORMAT='studio-private-backup/v2'
MANIFEST='manifest.json'
LIMIT=512*1024*1024
MANIFEST_LIMIT=8*1024*1024
MAX_MEMBERS=4096

def connect_ro(p):
    return sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True)

def restored_hold(db):
    if not db.exists():return False
    with closing(connect_ro(db)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_restore_hold'").fetchone():return False
        return c.execute('SELECT 1 FROM local_restore_hold').fetchone() is not None

def digest(blob):return sha256(blob).hexdigest()
def model_settings(c):
    for (value,) in c.execute('SELECT settings FROM role_bindings WHERE settings IS NOT NULL'):
        setting=json.loads(value)
        wanted={'model','max_tokens','request_limit','provider','base_url','credential_env'}
        if not isinstance(setting,dict) or set(setting)-wanted:
            raise ValueError('无法分类的角色配置，先核对是否含密钥后再备份')
        ref=setting.get('credential_env')
        provider=setting.get('provider','loopback')
        if setting.get('base_url'):
            from role_model_worker import endpoint
            endpoint(setting['base_url'])  # Validated without contacting a service.
        if ref is not None:
            from role_models import ENV_KEY
            from role_model_worker import local_credential_ref
            ok=(local_credential_ref(ref,setting.get('base_url')) if provider=='loopback'
                else isinstance(ref,str) and ENV_KEY.fullmatch(ref))
            if not ok:raise ValueError('角色密钥配置不是受支持的引用')

def open_verified(path):
    c=connect_ro(path)
    try:
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA trusted_schema=OFF')
        if [r[0] for r in c.execute('PRAGMA integrity_check(1)')]!=['ok'] or c.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('SQLite 完整性或外键校验失败')
        return c
    except Exception:
        c.close();raise

def has_table(db,name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None

ADDON_TABLES=('background_jobs','background_occurrences','global_dispatch_turns','global_dispatch_proposals',
              'local_skill_docs','local_skill_choices','local_skill_events')
DIGEST_TABLES=('background_digest_config','background_digest_scope','background_manual_runs')
RELEASE_TABLES=('delivery_audience','external_delivery_previews')
REVIEW_TABLES=('requirement_review_config','requirement_feedback','requirement_candidates')
COPY_TABLES=('background_copy_config',)
SCHEDULE_TABLES=(*DIGEST_TABLES,*COPY_TABLES,'background_jobs','background_occurrences')

def object_name(row):
    if (not isinstance(row,dict) or set(row)!={'project','sha256','size'} or
            not isinstance(row['project'],str) or not re.fullmatch('[0-9a-f]{32}',row['project']) or
            not isinstance(row['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',row['sha256']) or
            type(row['size']) is not int or not 0<row['size']<=MAX_FILE):
        raise ValueError('附件对象清单不是登记的项目、长度与 SHA-256')
    return 'attachments/objects/'+row['project']+'/'+row['sha256']

def stored_objects(db_path,rows):
    if len(rows)>MAX_MEMBERS-len(PARTS)-1:raise ValueError('附件太多，无法建立有限大小的快照')
    expected={object_name(r):r for r in rows}
    if len(expected)!=len(rows) or sum(r['size'] for r in rows)>LIMIT:raise ValueError('附件清单重复或总量超出备份上限')
    root=attachment_root(db_path)
    if root.is_symlink():raise ValueError('附件目录不能是链接')
    if root.exists() and (not root.is_dir() or any(x.name not in ('objects','incoming') for x in root.iterdir())):
        raise ValueError('附件目录存在未识别的持久成员，未创建备份')
    physical=root/'objects'
    if physical.is_symlink() or (physical.exists() and not physical.is_dir()):raise ValueError('附件对象根不是普通目录')
    visible=set()
    if physical.exists():
        for folder in physical.iterdir():
            if folder.is_symlink() or not folder.is_dir() or not re.fullmatch('[0-9a-f]{32}',folder.name):
                raise ValueError('存在不是本项目对象目录的成员，未创建备份')
            for file in folder.iterdir():
                name='attachments/objects/'+folder.name+'/'+file.name
                if file.is_symlink() or not file.is_file() or name not in expected:
                    raise ValueError('发现未登记或非普通文件附件，拒绝复制')
                visible.add(name)
    if visible!=set(expected):raise ValueError('附件对象清单中有实际文件缺失')
    return expected

def copy_object(srcdb,dstdb,row):
    src=object_path(srcdb,row['project'],row['sha256'])
    dst=object_path(dstdb,row['project'],row['sha256'])
    dst.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with disk_source(src,row) as original,dst.open('xb') as out:
        verify_stream(original,row,out);out.flush();os.fsync(out.fileno())

def attachments_for(db):
    rows=backup_objects(db)
    names=set()
    for row in rows:
        name=object_name(row)
        if name in names:raise ValueError('附件对象重复')
        names.add(name)
    return rows

def verified_approvals(main,work,*,full_files=True):
    # A structurally valid SQLite shard may belong to a different workspace.
    # Use the same approval identities at startup and in the backup verifier.
    # review_slot writes both facts in one transaction. Match each historical
    # revision by run, not by current slot, event order, or a count alone.
    events={}
    for project,raw in main.execute("SELECT project,payload FROM slot_events WHERE kind='output_approved'"):
        item=json.loads(raw)
        if (not isinstance(item,dict) or not isinstance(item.get('run'),str)
                or type(item.get('revision')) is not int or item['run'] in events):
            raise ValueError('审核事件不完整或同一运行有重复审核')
        events[item['run']]=(project,item['slot'],item['revision'],item['sha256'])
    rows=main.execute('SELECT ap.hash,ap.run,j.revision,s.project,s.id,s.revision,j.refs FROM slot_approvals ap '
                      'LEFT JOIN slot_jobs j ON j.run=ap.run LEFT JOIN output_slots s ON s.id=j.slot ORDER BY j.rowid')
    for expected,run,revision,project,slot,current,refs in rows:
        if (type(revision) is not int or type(current) is not int or not 1<=revision<=current
                or events.pop(run,None)!=(project,slot,revision,expected)):
            raise ValueError('审核记录与项目、交付版本或审核事件不符')
        actual=work.execute('SELECT state,project_id,node_id,result,inputs_read FROM aw_runs WHERE id=?',(run,)).fetchone()
        if not project or not slot or not actual or tuple(actual[:3])!=('completed',project,slot):
            raise ValueError('已审核引用缺少同项目同交付的运行')
        if not actual[4] or json.loads(actual[4])!=json.loads(refs):
            raise ValueError('已审核运行与锁定输入不符')
        outcome=json.loads(actual[3])
        if not isinstance(outcome,dict) or digest(canon(outcome).encode())!=expected:
            raise ValueError('已审核产物指纹不一致')
        items=outcome.get('files',[])
        if items:
            if fingerprint(items)!=outcome.get('artifact_sha256'):raise ValueError('已审核附件清单指纹不一致')
            verify_files(main,project,items,full=full_files)
        yield {'project':project,'slot':slot,'revision':revision,'run':run,
               'approval_sha256':expected,'files':items}
    if events:raise ValueError('审核事件对应的审核记录丢失')


def inventory(root):
    from contextlib import ExitStack
    with ExitStack() as stack:
        pools={tag:stack.enter_context(closing(open_verified(root/(NAME+suffix)))) for suffix,tag in PARTS.items()}
        main=pools['workspace'];work=pools['slot-runtime']
        if [r[0] for r in main.execute('SELECT enabled FROM workbench_mode')]!=[1]:
            raise ValueError('只支持正式统一工作台库')
        model_settings(main)
        attached=attachments_for(main)
        stored_objects(root/NAME,attached)
        for row in attached:
            with disk_source(object_path(root/NAME,row['project'],row['sha256']),row) as f:verify_stream(f,row)
        for table in ('background_occurrences','background_manual_runs'):
            if has_table(main,table) and main.execute("SELECT 1 FROM "+table+" WHERE status='running'").fetchone():
                raise ValueError('还有后台检查正在记账；等它结束并退出服务后再备份')
        if main.execute("""SELECT 1 FROM board_outbox o LEFT JOIN board_inbox i
              ON (i.change_id,i.group_id,i.tier)=(o.change_id,o.group_id,o.tier) WHERE i.change_id IS NULL"""
            ).fetchone() or main.execute("SELECT 1 FROM board_automation WHERE kind='verify_reference' AND result IS NULL").fetchone():
            raise ValueError('还有已审核的板消息或检查未收束；先在原工作台核对执行后再备份')
        covered={table:main.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in ADDON_TABLES if has_table(main,table)}
        if covered and set(covered)!=set(ADDON_TABLES):
            raise ValueError('工作台的定时、全局调度、技能状态表不完整；当前版本拒绝漏备')
        summaries={table:main.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in DIGEST_TABLES if has_table(main,table)}
        if summaries and set(summaries)!=set(DIGEST_TABLES):
            raise ValueError('项目汇总新表不齐，拒绝不完整的备份')
        covered.update(summaries)
        release={table:main.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in RELEASE_TABLES if has_table(main,table)}
        if release and set(release)!=set(RELEASE_TABLES):raise ValueError('对外发布清单表不完整')
        covered.update(release)
        relevant={r[0] for r in main.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if any((t.startswith('background_') and t not in SCHEDULE_TABLES) or
               (t.startswith('requirement_') and t not in REVIEW_TABLES) for t in relevant):
            raise ValueError('发现未登记的后台任务或需求回顾状态表，拒绝不完整的备份')
        review={t:main.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in REVIEW_TABLES if t in relevant}
        if review and (set(review)!=set(REVIEW_TABLES) or set(summaries)!=set(DIGEST_TABLES)):
            raise ValueError('需求回顾状态不齐；不可脱离同一个调度器备份')
        if 'background_jobs' in relevant and main.execute("SELECT 1 FROM background_jobs WHERE action='requirement_review'").fetchone():
            if not review or main.execute("""SELECT 1 FROM background_jobs b LEFT JOIN requirement_review_config r ON r.job=b.id
                                   LEFT JOIN background_digest_config d ON d.job=b.id WHERE b.action='requirement_review'
                                   AND (r.job IS NULL OR d.job IS NULL OR NOT EXISTS (
                                       SELECT 1 FROM background_digest_scope s WHERE s.job=b.id AND s.project=b.project))""").fetchone():
                raise ValueError('缺少需求回顾授权来源范围，未创建完整快照')
        covered.update(review)
        # Older archives predate appointments; their inventory remains byte-compatible.
        if 'background_copy_config' in relevant:
            covered['background_copy_config']=main.execute('SELECT COUNT(*) FROM background_copy_config').fetchone()[0]
        if 'background_jobs' in relevant and main.execute("SELECT 1 FROM background_jobs WHERE action='copy_approved_file'").fetchone():
            if 'background_copy_config' not in relevant or main.execute("""
                SELECT 1 FROM background_jobs b LEFT JOIN background_copy_config c ON b.id=c.job
                LEFT JOIN output_slots s ON s.id=c.slot WHERE b.action='copy_approved_file'
                AND (s.id IS NULL OR s.project!=b.project OR b.interval_s!=0)""").fetchone():
                raise ValueError('一次性附件预约缺少本项目交付项或授权')
        for name,c in pools.items():
            if name!='workspace' and c.execute("SELECT 1 FROM aw_runs WHERE state IN ('starting','running','stopping')").fetchone():
                raise ValueError('有未收束的本机运行；请先用原工作台核对退出，再备份')
        blobs=0
        for r in main.execute('SELECT sha256,value FROM project_artifact_blobs'):
            if digest(r['value'])!=r['sha256']:raise ValueError('项目原始附件缺损')
            blobs+=1
        verified=list(verified_approvals(main,work))
        # Keep bytes referenced by drafts/history as well as the current approved result.
        for row in main.execute('SELECT s.project,i.job FROM slot_dispatch_intents i JOIN output_slots s ON s.id=i.slot'):
            job=json.loads(row['job'])
            verify_files(main,row['project'],job.get('business_files',[]))
            for ref in job.get('inputs',{}).values():
                verify_files(main,row['project'],ref['content'].get('files',[]))
        for row in work.execute("SELECT project_id,result FROM aw_runs WHERE state='completed' AND result IS NOT NULL"):
            outcome=json.loads(row['result'])
            if isinstance(outcome,dict):
                # A draft must remain reviewable after restore, not merely valid JSON.
                report=outcome.get('board_report')
                if report is not None and (not isinstance(report,dict) or
                        report.get('content_sha256')!=fingerprint({k:v for k,v in outcome.items() if k!='board_report'})):
                    raise ValueError('交付正文与工作报告指纹不符')
                verify_files(main,row['project_id'],outcome.get('files',[]))
        refs=[('workspace','slot_jobs','run','slot-runtime'),('workspace','talk_outbox','run','conversation-runtime'),
              ('workspace','workspace_intake','run','conversation-runtime')]
        if main.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_diagnostics'").fetchone():
            refs.append(('workspace','node_diagnostics','source_run','slot-runtime'))
        for base,table,field,target in refs:
            cols={r['name'] for r in pools[base].execute('PRAGMA table_info('+table+')')}
            if field not in cols:
                if table=='node_diagnostics':continue
                raise ValueError('缺少必要的运行引用索引')
            ids={r[0] for r in pools[target].execute('SELECT id FROM aw_runs')}
            if any(r[0] not in ids for r in pools[base].execute('SELECT '+field+' FROM '+table+' WHERE '+field+' IS NOT NULL')):
                raise ValueError('运行分库缺少 '+table+' 引用')
        for run,chat in main.execute('SELECT run,chat_lane FROM role_model_calls WHERE run IS NOT NULL'):
            lane=pools['supervisor-chat-runtime' if chat else 'model-runtime']
            if not lane.execute('SELECT 1 FROM aw_runs WHERE id=?',(run,)).fetchone():
                raise ValueError('角色调用分库缺少回执引用')
        diagnostic_ids={(r['project'],r['id']) for r in main.execute('SELECT project,id FROM node_diagnostics')}
        if any((r['project_id'],r['node_id']) not in diagnostic_ids for r in pools['diagnostic-runtime'].execute('SELECT project_id,node_id FROM aw_runs')):
            raise ValueError('诊断运行未绑定本项目证据')
        pending={
            'awaiting_change_confirmation':main.execute('SELECT COUNT(*) FROM slot_changes WHERE confirmed=0').fetchone()[0],
            'queued_model_calls':main.execute("SELECT COUNT(*) FROM role_model_calls WHERE status IN ('queued','running')").fetchone()[0],
            'queued_or_running_notes':main.execute("SELECT COUNT(*) FROM talk_outbox WHERE status IN ('queued','running')").fetchone()[0]}
        indexes={name:[list(r) for r in c.execute(
            "SELECT tbl_name,name FROM sqlite_master WHERE type='index' ORDER BY tbl_name,name")] for name,c in pools.items()}
        return {'project_count':main.execute('SELECT COUNT(*) FROM projects').fetchone()[0],
                'approved':verified,'verified_blob_rows':blobs,'indexes':indexes,'pending':pending}|(
                    {'covered_main_tables':covered} if covered else {})|({'attachment_objects':attached} if attached else {})

def hash_file(path):
    h=sha256();size=0
    with path.open('rb') as source:
        for chunk in iter(lambda:source.read(1024*1024),b''):
            size+=len(chunk)
            if size>LIMIT:raise ValueError('快照超过本机原型上限')
            h.update(chunk)
    return size,h.hexdigest()

# The archive itself was checked during restore. Its inspection copy may remain
# on disk for days. Inventory totals alone cannot detect a changed project goal
# or a pair of missing approval records. Pin the exact *post-restore* bytes:
# the main DB now includes a unique hold timestamp and differs from the archive.
BASELINE = '.restore-baseline.json'


def restoration_fingerprint(db):
    files = {}
    for suffix in PARTS:
        entry = db.with_name(db.name + suffix)
        if entry.is_symlink() or not entry.is_file():
            raise ValueError('恢复副本分库不完整')
        for tail in ('-wal', '-journal'):
            pending = entry.with_name(entry.name + tail)
            if pending.is_symlink() or (pending.exists() and pending.stat().st_size):
                raise ValueError('只读恢复副本中存在未合并的写入')
        size, checksum = hash_file(entry)
        files[entry.name] = {'bytes': size, 'sha256': checksum}
    return canon({'format': 1, 'files': files}).encode('utf-8')


def record_restore_baseline(db):
    # Called with the target locked and still marked incomplete.
    stamp = db.parent / BASELINE
    with stamp.open('xb') as stream:
        stream.write(restoration_fingerprint(db))
        stream.flush()
        os.fsync(stream.fileno())


def verify_restore_baseline(db):
    """Check stopped inspection copies only. This is drift detection, not a signature."""
    stamp = db.parent / BASELINE
    held = restored_hold(db)
    if not stamp.exists() and not stamp.is_symlink():
        if not held:
            return False
        # A staged version upgrade is not an archive restoration. It carries
        # its own origin lease and is validated by workspace_upgrade.
        from workspace_upgrade import receipt
        if (receipt(db) or {}).get('state') == 'inspection':
            return True
        raise ValueError('缺少只读副本的恢复基准；请从已核验的快照恢复到新目录')
    if not held or stamp.is_symlink() or not stamp.is_file() or stamp.stat().st_size > 4096:
        raise ValueError('恢复基准与只读状态不匹配；保留现状，重新恢复到新目录')
    if stamp.read_bytes() != restoration_fingerprint(db):
        raise ValueError('只读副本与恢复时的六库指纹不符；保留现状，重新恢复到新目录')
    return True


@contextmanager
def lock_workspace(db):
    from server import one_instance
    with one_instance(db):
        yield

def make_backup(source,output):
    from workspace_upgrade import check_schema,guard_incomplete,receipt
    source=source.expanduser().resolve()
    output=output.expanduser().absolute()
    guard_incomplete(source)
    if not source.is_file() or (source.parent/INCOMPLETE).exists():raise ValueError('找不到完整的工作台库')
    if output.exists() or output.is_symlink():raise ValueError('备份目标已存在，拒绝覆盖')
    with tempfile.TemporaryDirectory(prefix='studio-backup-') as tmp:
        stage=Path(tmp)
        with lock_workspace(source):
            guard_incomplete(source)
            check_schema(source)
            verify_restore_baseline(source)
            upgrade=receipt(source)
            if upgrade and upgrade['state']=='inspection':
                raise ValueError('升级候选仍在演练；请在原库备份，不能把候选当作正式状态导出')
            names={source.name+suffix for suffix in PARTS}
            with closing(open_verified(source)) as original:
                objects=attachments_for(original)
            expected=stored_objects(source,objects)
            for file in source.parent.glob(source.name+'.*'):
                if file.is_file() and file.name not in names and not file.name.endswith(('.lock','-wal','-shm','-journal')):
                    with file.open('rb') as reader:
                        if reader.read(16)==b'SQLite format 3\x00':raise ValueError('发现未登记的工作台分库，不能做不完整备份')
            for suffix in PARTS:
                src=source.with_name(source.name+suffix)
                if src.is_symlink() or not src.is_file():raise ValueError('必要工作台分库缺失')
                with closing(connect_ro(src)) as live,closing(sqlite3.connect(stage/(NAME+suffix))) as frozen:
                    live.backup(frozen,pages=128)
                    if not suffix and upgrade:
                        # The portable snapshot never carries a machine-local rollback lease or source path.
                        with frozen:frozen.execute('DROP TABLE studio_upgrade_origin')
            for ref in expected.values():copy_object(source,stage/NAME,ref)
            facts=inventory(stage)
        files=[]
        for suffix,kind in PARTS.items():
            path=stage/(NAME+suffix)
            size,sha=hash_file(path)
            files.append({'name':path.name,'role':kind,'bytes':size,'sha256':sha})
        if sum(row['bytes'] for row in files)+sum(r['size'] for r in objects)>LIMIT:raise ValueError('工作台快照总大小超过 512 MiB')
        manifest={'format':FORMAT,'created_at':datetime.now(timezone.utc).isoformat(),'files':files,'state':facts,
                  'privacy':'private_state_not_shareable_delivery','credentials':'values_not_included',
                  'restore':'inspect_without_dispatch','objects':objects}
        raw=canon(manifest).encode()
        if len(raw)>MANIFEST_LIMIT:raise ValueError('备份清单太大')
        created=False
        try:
            fd=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);created=True
            with os.fdopen(fd,'wb') as stream,ZipFile(stream,'w',ZIP_DEFLATED) as archive:
                archive.writestr(MANIFEST,raw)
                for f in files:archive.write(stage/f['name'],arcname=f['name'])
                for row in objects:
                    archive.write(object_path(stage/NAME,row['project'],row['sha256']),arcname=object_name(row))
        except Exception:
            if created:output.unlink()
            raise
        return {'archive':str(output),'project_count':facts['project_count'],'approved_count':len(facts['approved']),
                'private_backup':True,'restore_default':'inspection_only','snapshot_method':'sqlite_backup_with_workspace_closed'}

def read_archive(archive,stage):
    from workspace_upgrade import SCHEMA,schema_at
    if archive.stat().st_size>LIMIT+MANIFEST_LIMIT+4*1024*1024:
        raise ValueError('备份文件大小超出支持范围')
    with ZipFile(archive) as z:
        entries=z.infolist();names={m.filename for m in entries}
        sql_names={NAME+n for n in PARTS}
        if (len(entries)>MAX_MEMBERS or len(names)!=len(entries) or not {MANIFEST,*sql_names}<=names):
            raise ValueError('备份缺件、存在重复或不是工作台私有快照')
        if any((stat.S_IFMT(e.external_attr>>16) not in (0,stat.S_IFREG)) or e.is_dir() or e.flag_bits&1
               or e.file_size<0 for e in entries):
            raise ValueError('备份成员不是可校验的普通文件')
        meta=z.getinfo(MANIFEST)
        if not 0<meta.file_size<=MANIFEST_LIMIT or sum(e.file_size for e in entries)>LIMIT+MANIFEST_LIMIT:
            raise ValueError('快照大小超出支持范围')
        manifest=json.loads(z.read(meta))
        if (not isinstance(manifest,dict) or manifest.get('format') not in (FORMAT,LEGACY_FORMAT) or
                manifest.get('restore')!='inspect_without_dispatch' or len(manifest.get('files',[]))!=len(PARTS)):
            raise ValueError('未知工作台备份格式')
        objects=manifest.get('objects',[]) if manifest['format']==FORMAT else []
        if not isinstance(objects,list) or len(objects)>MAX_MEMBERS-len(PARTS)-1:
            raise ValueError('附件对象清单无效')
        obj={object_name(r):r for r in objects}
        if len(obj)!=len(objects) or names!={MANIFEST,*sql_names,*obj}:
            raise ValueError('备份缺件、存在未知附件成员或清单重复')
        listed={}
        for item in manifest['files']:
            if not isinstance(item,dict) or set(item)!= {'name','role','bytes','sha256'} or not isinstance(item['name'],str):
                raise ValueError('备份清单结构无效')
            if item['name'] in listed:raise ValueError('备份清单记录重复')
            listed[item['name']]=item
        if set(listed)!=sql_names:raise ValueError('备份清单缺少必要分库')
        for suffix,role in PARTS.items():
            name=NAME+suffix;item=listed[name];actual=z.getinfo(name)
            if item['role']!=role or type(item['bytes']) is not int or item['bytes']!=actual.file_size or not 0<actual.file_size<=LIMIT:
                raise ValueError('备份文件长度或类型与清单不符')
            target=stage/name
            with z.open(actual) as origin,target.open('xb') as dst:shutil.copyfileobj(origin,dst,length=128*1024)
            if hash_file(target)!=(item['bytes'],item['sha256']):raise ValueError('备份文件 SHA-256 与清单不符')
        for name,row in obj.items():
            if z.getinfo(name).file_size!=row['size']:raise ValueError('备份附件长度不符')
            target=object_path(stage/NAME,row['project'],row['sha256'])
            target.parent.mkdir(mode=0o700,exist_ok=True,parents=True)
            with z.open(name) as origin,target.open('xb') as dst:verify_stream(origin,row,dst)
        # Use the extracted database, never a claim in the supplied archive.
        # A real pre-version snapshot may be restored solely as an upgrade source.
        schema=schema_at(stage/NAME)
        if schema not in (0,SCHEMA):raise ValueError('[SCHEMA_UNSUPPORTED] 请用与此备份版本匹配的程序恢复')
        if inventory(stage)!=manifest.get('state'):raise ValueError('备份清单与项目、已审附件或索引不一致')
        return manifest,schema

def verify(archive):
    with tempfile.TemporaryDirectory(prefix='studio-verify-') as d:
        m,schema=read_archive(archive,Path(d))
    return {'verified':True,'schema':schema,'requires_upgrade':schema==0,
            'file_count':len(m['files']),'project_count':m['state']['project_count'],
            'approved_count':len(m['state']['approved']),'verified_blob_rows':m['state']['verified_blob_rows'],
            'covered_main_tables':m['state'].get('covered_main_tables',{}),
            'attachment_objects':len(m['state'].get('attachment_objects',[]))}

def restore(archive,target):
    target=target.expanduser().absolute()
    if target.exists() or target.is_symlink():raise ValueError('恢复只允许新的目录，决不覆盖现有路径')
    with tempfile.TemporaryDirectory(prefix='studio-stage-') as d:
        stage=Path(d);m,schema=read_archive(archive,stage)
        with closing(sqlite3.connect(stage/NAME)) as c,c:
            c.execute('CREATE TABLE IF NOT EXISTS local_restore_hold(verified_at TEXT NOT NULL)')
            c.execute('DELETE FROM local_restore_hold')
            c.execute('INSERT INTO local_restore_hold VALUES(?)',(datetime.now(timezone.utc).isoformat(),))
        target.mkdir(mode=0o700,exist_ok=False)
        guard=target/INCOMPLETE
        with guard.open('x') as f:f.write('尚未完成恢复；不要从这里启动。\n')
        try:
            with lock_workspace(target/NAME):
                # The target is reserved exclusively. Copy checked closed files; main DB goes last.
                for row in m['state'].get('attachment_objects',[]):copy_object(stage/NAME,target/NAME,row)
                for suffix in (*[s for s in PARTS if s],''):
                    name=NAME+suffix
                    with (stage/name).open('rb') as origin,(target/name).open('xb') as dest:
                        shutil.copyfileobj(origin,dest,length=128*1024)
                        dest.flush();os.fsync(dest.fileno())
                if inventory(target)!=m['state']:raise ValueError('写入后复查与清单不一致')
                record_restore_baseline(target/NAME)
                guard.unlink()
        except Exception:
            # Keep the incomplete directory blocked by absence of a ready main file; never remove unrelated data.
            raise ValueError('恢复副本未写完，请换一个新空目录再试') from None
    result={'restored':str(target),'project_count':m['state']['project_count'],'dispatch':'paused',
            'schema':schema,'requires_upgrade':schema==0}
    if schema==0:
        return result|{'next_step':'旧版快照仅作迁移源；使用 sh studio upgrade stage，将恢复目录作为 --data-dir，另选不存在的 --target。'}
    return result|{'start_with':f'sh studio serve --data-dir "{target}"'}

def freeze_old_dispatch(c):
    """Run with the restored copy offline; preserve receipts without dispatching historical drafts."""
    now=datetime.now(timezone.utc).timestamp()
    counts={}
    active=c.execute("SELECT note,project,admitted_at FROM role_model_calls WHERE status IN ('queued','running')").fetchall()
    for row in active:
        admitted=row['admitted_at'] is not None
        outcome={'issue':'restored_requires_fresh_request','provider_stop':'unknown' if admitted else 'not_sent',
                 'usage_status':'unknown' if admitted else 'not_applicable'}
        c.execute("UPDATE role_model_calls SET status='cancelled',result=? WHERE note=?",(canon(outcome),row['note']))
        settle(c,row['project'],row['note'],'cancelled',admitted,outcome)
    counts['old_model_calls_closed']=len(active)
    counts['old_model_drafts_closed']=c.execute("UPDATE slot_model_requests SET disposition='cancelled' WHERE disposition='open'").rowcount
    counts['old_external_bindings_disarmed']=0
    counts['old_authenticated_local_bindings_disarmed']=0
    for r in c.execute('SELECT role,settings FROM role_bindings WHERE settings IS NOT NULL').fetchall():
        settings=json.loads(r['settings'])
        closed=('old_external_bindings_disarmed' if settings.get('provider','loopback')!='loopback'
                else 'old_authenticated_local_bindings_disarmed' if settings.get('credential_env') is not None else None)
        if closed:
            c.execute('UPDATE role_bindings SET settings=NULL,revision=revision+1 WHERE role=?',(r['role'],))
            counts[closed]+=1
    for table in ('workspace_intake','talk_outbox'):
        counts[table]=c.execute("UPDATE "+table+" SET status='interrupted' WHERE status IN ('queued','running')").rowcount
    # A sending command already wrote the version and board. Backup refused if any recorded recipient or fixed proof is missing.
    # Let its original records stand; only unapplied past commands must be explicitly replaced.
    actions=c.execute("SELECT id,version FROM reallocation_commands WHERE state IN ('received','confirmed')").fetchall()
    for row in actions:
        v=row['version']+1
        c.execute("UPDATE reallocation_commands SET state='failed',version=?,updated_at=?,error=? WHERE id=?",
                  (v,now,'恢复未执行这个旧改令；需要的话请按当前版本重新发出。',row['id']))
        c.execute("INSERT INTO reallocation_events VALUES(?,?,'failed',?)",(row['id'],v,now))
    counts['old_unapplied_commands_closed']=len(actions)
    counts['old_schedules_paused']=0
    if has_table(c,'background_jobs'):
        if has_table(c,'background_copy_config'):
            counts['old_copy_reservations_closed']=c.execute(
                "UPDATE background_jobs SET status='cancelled',due=NULL,revision=revision+1 "
                "WHERE action='copy_approved_file' AND status IN ('active','paused')").rowcount
        counts['old_schedules_paused']=c.execute("UPDATE background_jobs SET status='paused',revision=revision+1 WHERE status='active'").rowcount
    counts['old_manual_digests_closed']=0
    if has_table(c,'background_manual_runs'):
        counts['old_manual_digests_closed']=c.execute(
            "UPDATE background_manual_runs SET status='cancelled',finished=? WHERE status='queued'",(now,)).rowcount
    return counts

def activate(target,confirm):
    from workspace_upgrade import check_schema,guard_incomplete,receipt
    target=target.expanduser().resolve();db=target/NAME
    guard_incomplete(db)
    if not confirm:raise ValueError('须加 --confirm-resume；只解锁新的操作，不重发过去的队列')
    if not db.is_file() or (target/INCOMPLETE).exists():raise ValueError('找不到完整的恢复副本')
    with lock_workspace(db):
        guard_incomplete(db)
        check_schema(db)
        if receipt(db):raise ValueError('这是版本升级候选；须走 upgrade activate 单独检查原库，不可以用备份启用绕过')
        if not restored_hold(db):raise ValueError('此目录没有等待启用的恢复副本')
        # The copy can change between restore/inspection and approval. Reuse the
        # offline verifier under the same lock, before closing queues or lifting the hold.
        try:
            inventory(target)
            verify_restore_baseline(db)
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            raise ValueError('[RESTORE_INTEGRITY] 恢复副本复核失败，仍保持只读。请核对备份，重新恢复到另一个新目录。原因：'+str(exc)) from exc
        with closing(sqlite3.connect(db)) as c,c:
            c.row_factory=sqlite3.Row
            c.execute('BEGIN IMMEDIATE')
            fenced=freeze_old_dispatch(c)
            c.execute('CREATE TABLE IF NOT EXISTS local_restore_activation(at TEXT NOT NULL, disposition TEXT NOT NULL)')
            c.execute('INSERT INTO local_restore_activation VALUES(?,?)',(datetime.now(timezone.utc).isoformat(),canon(fenced)))
            c.execute('DELETE FROM local_restore_hold')
        (target/BASELINE).unlink()
    return {'activated':str(target),'pending_dispatch_after_next_launch':False,'fenced':fenced,'launched':False}


def command(args):
    from server import StartupError
    p=argparse.ArgumentParser(prog='unified_server.py backup',description='工作台本机自用恢复，不是可分享交付包')
    sub=p.add_subparsers(dest='command',required=True)
    create=sub.add_parser('create');group=create.add_mutually_exclusive_group(required=True)
    group.add_argument('--db',type=Path);group.add_argument('--data-dir',type=Path);create.add_argument('--output',type=Path,required=True)
    v=sub.add_parser('verify');v.add_argument('archive',type=Path)
    r=sub.add_parser('restore');r.add_argument('archive',type=Path);r.add_argument('--target',type=Path,required=True)
    a=sub.add_parser('activate');a.add_argument('--data-dir',type=Path,required=True);a.add_argument('--confirm-resume',action='store_true')
    opts=p.parse_args(args)
    try:
        if opts.command=='create':res=make_backup(opts.db or opts.data_dir/NAME,opts.output)
        elif opts.command=='verify':res=verify(opts.archive)
        elif opts.command=='restore':res=restore(opts.archive,opts.target)
        else:res=activate(opts.data_dir,opts.confirm_resume)
    except (StartupError,ValueError,TypeError,KeyError,sqlite3.Error,OSError,BadZipFile) as exc:
        print(str(exc),file=sys.stderr);return 2
    print(json.dumps(res,ensure_ascii=False));return 0
