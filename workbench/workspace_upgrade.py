"""Explicit side-by-side schema upgrade. A rehearsal does not start listeners or old work."""
import argparse
from contextlib import closing
from datetime import datetime,timezone
import hashlib,json,os,sqlite3,sys
from pathlib import Path

from startup_checks import check_runtime
from workspace_backup import (NAME,PARTS,LIMIT,attachments_for,connect_ro,copy_object,freeze_old_dispatch,
                              hash_file,has_table,inventory,lock_workspace,open_verified,restored_hold,stored_objects)
from workspace_state import canon

SCHEMA=1
INCOMPLETE='.studio-upgrade-incomplete'
PRESERVE=('projects','nodes','output_slots','slot_jobs','slot_approvals','slot_dispatch_intents','slot_events',
          'local_project_experience','project_attachment_objects','slot_changes')

def schema_at(path):
    with closing(connect_ro(path)) as c:
        value=c.execute('PRAGMA user_version').fetchone()[0]
        if value==0 and not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone():
            return None
        return value

def initialization_marker(path):
    return path.with_name(path.name+'.initialize-incomplete')

def guard_incomplete(path):
    from server import StartupError
    if (path.parent/INCOMPLETE).exists():
        raise StartupError('UPGRADE_INCOMPLETE','升级候选未完成，不能启动。原库完好时用旧版本启动；请另选空目标重新演练。')
    if initialization_marker(path).exists():
        raise StartupError('INITIALIZATION_INCOMPLETE','此路径的初始化未完成；请另选新目录，不要删除任何已有项目文件。')

def check_schema(path):
    from server import StartupError
    if not path.exists():return None
    try:code=schema_at(path)
    except (sqlite3.Error,OSError) as exc:raise StartupError('DATABASE_OPEN','不能读取工作台数据版本') from exc
    if code is None or code==SCHEMA:return code
    if code==0:
        raise StartupError('UPGRADE_REQUIRED','发现旧工作台。先关旧服务，再用 upgrade stage --db "原库" --target "新目录" 演练；不要在原库上覆盖升级。')
    raise StartupError('SCHEMA_UNSUPPORTED','这个数据版本不是当前程序能读的；请使用与它匹配的发行版，不要用旧程序直接开新库。')

def stamp(path,facts=None):
    with closing(sqlite3.connect(path)) as c,c:
        if facts is not None:record(c,'staged',facts)
        c.execute(f'PRAGMA user_version={SCHEMA}')

def record(c,step,detail):
    c.execute('''CREATE TABLE IF NOT EXISTS studio_upgrade_events(
        schema INTEGER NOT NULL, step TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL,
        PRIMARY KEY(schema,step))''')
    c.execute('INSERT INTO studio_upgrade_events VALUES(?,?,?,?)',(SCHEMA,step,now(),canon(detail)))

def status(target):
    db=target.expanduser().resolve()/NAME
    if (db.parent/INCOMPLETE).exists():
        return {'phase':'not_ready','reason':'升级候选没有就绪，不能启动；失败后可以用原程序打开原库。'}
    if not db.is_file():return {'phase':'no_workspace','schema':None,'events':[]}
    version=schema_at(db)
    origin=receipt(db) if version==SCHEMA else None
    with closing(connect_ro(db)) as c:
        history=[{'schema':n,'step':step,'at':at,'detail':json.loads(facts)} for n,step,at,facts in
                 c.execute('SELECT schema,step,at,detail FROM studio_upgrade_events ORDER BY rowid')
                 ] if has_table(c,'studio_upgrade_events') else []
    phase=origin['state'] if origin else 'requires_rehearsal' if version==0 else 'ready' if version==SCHEMA else 'unsupported'
    return {'phase':phase,'schema':version,'events':history}

def protected_rows(path,shape=None):
    with closing(open_verified(path)) as c:
        if shape is None:
            shape={name:[r['name'] for r in c.execute('PRAGMA table_info('+name+')')] for name in PRESERVE if has_table(c,name)}
        receipts={}
        for name,cols in shape.items():
            quote=lambda k:'"'+k.replace('"','""')+'"'
            h=hashlib.sha256()
            for r in c.execute('SELECT '+','.join(map(quote,cols))+' FROM '+name+' ORDER BY rowid'):
                h.update(canon(list(r)).encode());h.update(b'\n')
            receipts[name]=h.hexdigest()
    return shape,receipts

def normal_parts(source):
    names={source.name+n for n in PARTS}
    for f in source.parent.glob(source.name+'.*'):
        if f.name in names or f.name.endswith(('.lock','-wal','-shm','-journal')):continue
        if f.is_file():
            with f.open('rb') as reader:
                if reader.read(16)==b'SQLite format 3\x00':
                    raise ValueError('发现未登记的 SQLite 分库，迁移拒绝漏写')
    if any(not source.with_name(name).is_file() or source.with_name(name).is_symlink() for name in names):
        raise ValueError('缺少正式统一版的六个运行分库，不能补空库后迁移')
    return names

def read_stamp(source):
    names=normal_parts(source)
    # Pure rehearsal expects a cleanly closed source. Do not run crash recovery against the original.
    journal=[source.with_name(n+suffix) for n in names for suffix in ('-wal','-shm','-journal')]
    if any(x.exists() for x in journal):
        raise ValueError('旧库存在事务辅助文件。请由匹配的旧版本自行核对、正常退出，再演练。')
    hashes={name:hash_file(source.with_name(source.name+name)) for name in PARTS}
    with closing(open_verified(source)) as c:objects=attachments_for(c)
    paths=stored_objects(source,objects)
    if sum(x[0] for x in hashes.values())+sum(ref['size'] for ref in objects)>LIMIT:
        raise ValueError('当前迁移总容量上限 512 MiB')
    for ref in paths.values():
        from artifact_store import object_path
        if hash_file(object_path(source,ref['project'],ref['sha256']))!=(ref['size'],ref['sha256']):
            raise ValueError('源附件与登记的指纹不一致')
    return {'databases':{name:list(row) for name,row in hashes.items()},'objects':objects}

def now():return datetime.now(timezone.utc).isoformat()

def receipt(db):
    if not db.is_file():return None
    with closing(connect_ro(db)) as c:
        if not has_table(c,'studio_upgrade_origin'):return None
        result=c.execute('SELECT source,facts,state FROM studio_upgrade_origin WHERE id=1').fetchone()
        if not result:return None
    return {'source':Path(result[0]),'facts':json.loads(result[1]),'state':result[2]}

def source_guard(db, *, create=True):
    """Retain the old-format app's own lock for the lifetime of an activated candidate."""
    from server import one_instance,StartupError
    info=receipt(db)
    if not info or info['state']!='activated':return None
    path=info['source']
    if not path.is_absolute() or path.resolve()==db.resolve() or not path.is_file():
        raise StartupError('UPGRADE_SOURCE_CHANGED','原库路径已变化，未打开生产候选。保留两个目录，先核对工作数据。')
    lk=one_instance(path,create=create)
    try:
        if read_stamp(path)==info['facts']:return lk
    except (sqlite3.Error,OSError,ValueError):
        pass
    lk.close()
    raise StartupError('UPGRADE_SOURCE_CHANGED','原库在演练后已改变；原样保留当前候选，同时重新以原库建立升级候选。')

def stage(source,target):
    from server import one_instance,check_assets
    from unified_server import ROOT,configure_entry
    from types import SimpleNamespace
    source=source.expanduser().resolve();target=target.expanduser().absolute()
    # A distinct directory is a rollback boundary, not a filename substitution.
    if target.exists() or target.is_symlink() or not target.parent.is_dir() or target.name.startswith(source.name+'.'):
        raise ValueError('候选须是另一个尚不存在的目录；未改动任何现有文件')
    check_assets(ROOT/'unified')
    guard_incomplete(source)
    if not source.is_file():raise ValueError('原工作台数据库不存在')
    with lock_workspace(source):
        status=check_runtime(source,True)
        if status not in ('existing','restored_inspection') or schema_at(source)!=0:
            raise ValueError('当前只支持已存在的上一个统一版（未标版本号）到版本 1')
        manifest=read_stamp(source)
        target.mkdir(mode=0o700)
        incomplete=target/INCOMPLETE
        with incomplete.open('x',encoding='utf-8') as marker:
            marker.write('这是未验完的迁移候选；旧目录未授权改动。\n')
            marker.flush();os.fsync(marker.fileno())
        work=target/NAME
        with one_instance(work):
            for suffix in PARTS:
                old=source.with_name(source.name+suffix);new=target/(NAME+suffix)
                with closing(connect_ro(old)) as live,closing(sqlite3.connect(new)) as dst:
                    live.backup(dst,pages=128)
            for ref in manifest['objects']:copy_object(source,work,ref)
            before=inventory(target)
            shape,expected=protected_rows(work)
            with closing(sqlite3.connect(work)) as c,c:
                c.execute('CREATE TABLE IF NOT EXISTS local_restore_hold(verified_at TEXT NOT NULL)')
                c.execute('DELETE FROM local_restore_hold')
                c.execute('INSERT INTO local_restore_hold VALUES(?)',(now(),))
                c.execute("""CREATE TABLE studio_upgrade_origin(
                    id INTEGER PRIMARY KEY CHECK(id=1),source TEXT NOT NULL,facts TEXT NOT NULL,
                    at TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('inspection','activated')))""")
                c.execute("INSERT INTO studio_upgrade_origin VALUES(1,?,?,?,'inspection')",(str(source),canon(manifest),now()))
            server=configure_entry()
            ws=server.make_workspace(SimpleNamespace(exact_slots=True,test_worker=None),work)
            try:
                all_projects=ws.state().get('projects',[])
                for p in all_projects:ws.state(p['id'])
            finally:ws.close()
            after=inventory(target)
            if (before['approved'],before['attachment_objects'] if 'attachment_objects' in before else [])!=(
                    after['approved'],after['attachment_objects'] if 'attachment_objects' in after else []):
                raise ValueError('迁移前后已审决定或附件清单不一致')
            if protected_rows(work,shape)[1]!=expected or read_stamp(source)!=manifest:
                raise ValueError('迁移改动了受保护历史行，或原库在演练间发生了变化')
            facts={'status':'inspection','schema_from':0,'schema_to':SCHEMA,'projects':len(all_projects),
                   'approvals_preserved':len(after['approved']),'attachment_objects':len(manifest['objects']),
                   'protected_tables':len(expected),'source_unchanged':True,'workers_started':False}
            stamp(work,facts);incomplete.unlink()
    return {**facts,'candidate':str(target)}

def activate(target,confirm):
    from server import one_instance
    target=target.expanduser().resolve()
    db=target/NAME
    if not confirm:raise ValueError('切换前先检查候选，确认后加 --confirm-cutover；候选关闭时才切换')
    if not db.is_file() or (target/INCOMPLETE).exists() or schema_at(db)!=SCHEMA:
        raise ValueError('候选不存在或尚未通过演练')
    with lock_workspace(db):
        saved=receipt(db)
        if not saved or saved['state']!='inspection' or not restored_hold(db):
            raise ValueError('不是待切换的升级候选')
        if not saved['source'].is_file():raise ValueError('原库已不在原位置，不能切换')
        with one_instance(saved['source']):
            if read_stamp(saved['source'])!=saved['facts']:
                raise ValueError('原库已发生变动；候选不能取代新进度，请重新演练到新目录')
            inventory(target)
            # This is the same explicit no-replay fence as recovery; it is never called during rehearsal.
            with closing(sqlite3.connect(db)) as c,c:
                c.row_factory=sqlite3.Row
                c.execute('BEGIN IMMEDIATE')
                fenced=freeze_old_dispatch(c)
                c.execute("UPDATE studio_upgrade_origin SET state='activated' WHERE id=1")
                c.execute('DELETE FROM local_restore_hold')
                record(c,'activated',{'requires_service_start':True,'old_dispatch_replayed':False,'fenced':fenced})
    return {'status':'activated','candidate':str(target),'schema':SCHEMA,'old_dispatch_replayed':False,
            'fenced':fenced,'started':False,'rollback':'先关闭候选，再用原版本打开原目录；候选的新操作不会合并回原库。'}

def finish(target,confirm):
    """An explicit end to the rollback window; not deletion of the original."""
    if not confirm:raise ValueError('核对醒目的回退提示；接受新库为主后加 --confirm-finish')
    db=target.expanduser().resolve()/NAME
    if not db.is_file() or (db.parent/INCOMPLETE).exists() or schema_at(db)!=SCHEMA:
        raise ValueError('不是已通过演练的候选')
    with lock_workspace(db):
        saved=receipt(db)
        if not saved or saved['state']!='activated' or restored_hold(db):raise ValueError('须先正式切换')
        with source_guard(db):
            inventory(db.parent)
            with closing(sqlite3.connect(db)) as c,c:
                c.execute('DROP TABLE studio_upgrade_origin')
                record(c,'finished',{'original_removed':False,'forward_changes_merged':False})
    return {'status':'finished','schema':SCHEMA,'candidate':str(db.parent),'original_removed':False,
            'rollback_automatically_merges_new_work':False}

def command(argv):
    from server import StartupError
    p=argparse.ArgumentParser(prog='unified_server.py upgrade',description='异目录演练、显式切换与保留原库回退')
    sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('stage')
    old=s.add_mutually_exclusive_group(required=True)
    old.add_argument('--db',type=Path);old.add_argument('--data-dir',type=Path)
    s.add_argument('--target',type=Path,required=True)
    sub.add_parser('status').add_argument('--data-dir',type=Path,required=True)
    for step,flag in (('activate','confirm-cutover'),('finish','confirm-finish')):
        q=sub.add_parser(step)
        q.add_argument('--data-dir',type=Path,required=True);q.add_argument('--'+flag,action='store_true')
    a=p.parse_args(argv)
    if os.name=='posix':os.umask(0o077)
    try:
        if a.command=='stage':result=stage(a.db or a.data_dir/NAME,a.target)
        elif a.command=='activate':result=activate(a.data_dir,a.confirm_cutover)
        elif a.command=='status':result=status(a.data_dir)
        else:result=finish(a.data_dir,a.confirm_finish)
    except StartupError as e:print(f'[{e.code}] {e}',file=sys.stderr);return 2
    except (OSError,sqlite3.Error,RuntimeError,ValueError) as e:
        print(f'[UPGRADE_BLOCKED] {e}。未改动原业务库。若产生不完整候选，请保留它并另建目标。',file=sys.stderr)
        return 2
    print(canon(result),flush=True);return 0
