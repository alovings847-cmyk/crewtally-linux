"""Workstation preflight used by the actual startup and by its non-mutating --check mode."""
from contextlib import closing
from pathlib import Path
import os,sqlite3,stat

def _restore_guard(root):
    from server import StartupError
    from workspace_backup import INCOMPLETE
    if (root/INCOMPLETE).exists():
        raise StartupError('RESTORE_INCOMPLETE','此目录的恢复未完成；请保留它用于诊断，再恢复到另一个新目录。')

def data_path(a,create=True):
    from server import StartupError
    try:
        if a.data_dir is not None:
            root=a.data_dir.expanduser().resolve()
            _restore_guard(root)
            parent=root
            while not parent.exists():parent=parent.parent
            if not parent.is_dir():raise NotADirectoryError(parent)
            if os.name=='posix' and root.exists():
                mode=stat.S_IMODE(root.stat().st_mode)
                if mode&0o077:
                    raise StartupError('DATA_PERMISSIONS','数据目录会被其他本机账号访问；请选择新的私有目录，或确认它只供你使用后手工改为权限 700。')
            if not os.access(parent,os.W_OK|os.X_OK):
                raise StartupError('DATA_LOCK_ACCESS','数据目录或其现有上级不可写；请选择当前账号的私有可写目录。')
            if create:root.mkdir(mode=0o700,parents=True,exist_ok=True)
            return root/'workspace.sqlite3'
        db=Path(a.db or 'workspace.sqlite3').expanduser().resolve()
        _restore_guard(db.parent)
        if not db.parent.is_dir() or db.is_dir():raise NotADirectoryError(db.parent)
        if not os.access(db.parent,os.W_OK|os.X_OK):
            raise StartupError('DATA_LOCK_ACCESS','数据库所在目录不可写；请用 --data-dir 选择当前账号自己的目录。')
        return db
    except (OSError,RuntimeError) as exc:
        raise StartupError('DATA_DIRECTORY','数据路径不成立；--data-dir 指向私有目录，--db 指向现有目录中的数据库文件。') from exc

def check_assets(root):
    from server import StartupError
    for name in ('ui.html','ui.css','ui.js'):
        try:
            with (root/name).open(encoding='utf8') as asset:
                if not asset.read(1):raise ValueError('empty asset')
        except (OSError,UnicodeError,ValueError) as exc:
            raise StartupError('APP_FILES_MISSING','工作台的 '+name+' 缺失、为空或不可读；请重新解开完整源码，不要删除原数据目录。') from exc

def check_runtime(db,exact_slots):
    """Read-only. Refuse to recreate a current workspace's lost companion database."""
    from server import StartupError
    from workspace_backup import BASELINE,PARTS,connect_ro,verified_approvals,verify_restore_baseline
    _restore_guard(db.parent)
    def require_empty_workspace():
        # SQLite also accepts a zero-byte file or a newly created file with no tables.
        # Neither is a new workspace if a previous installation left runtime data.
        if (db.parent/BASELINE).exists() or any(db.with_name(db.name+n).exists() for n in PARTS if n):
            raise StartupError('DATABASE_PARTS_MISSING','主库缺失或为空，但仍有工作台运行分库；从已核验的私有备份恢复到新目录，勿用新空库覆盖。')
        return 'fresh'
    if not db.exists():return require_empty_workspace()
    def quick(c):
        if c.execute('PRAGMA quick_check(1)').fetchone()!=('ok',):raise sqlite3.DatabaseError('quick_check')
    try:
        with closing(connect_ro(db)) as c:
            quick(c)
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if not tables:return require_empty_workspace()
            if 'workbench_mode' in tables:
                flag=c.execute('SELECT enabled FROM workbench_mode').fetchone()
                if flag and bool(flag[0])!=exact_slots:
                    raise StartupError('DATABASE_MODE','该库属于另一启动入口；保留它，使用原入口或另一个数据目录。')
            elif tables and 'projects' not in tables:
                raise StartupError('DATABASE_MODE','该文件不是空库或工作台库；原文件未修改。')
            if not exact_slots:return 'existing'
            current={'global_dispatch_turns','background_occurrences','local_skill_events'}<=tables
            alive_queries={'.runs':"SELECT 1 FROM slot_jobs LIMIT 1",
                '.talk-runs':"SELECT 1 FROM talk_outbox WHERE run IS NOT NULL UNION ALL SELECT 1 FROM workspace_intake WHERE run IS NOT NULL LIMIT 1",
                '.model-runs':"SELECT 1 FROM role_model_calls WHERE run IS NOT NULL AND chat_lane=0 LIMIT 1",
                '.project-chat-runs':"SELECT 1 FROM role_model_calls WHERE run IS NOT NULL AND chat_lane=1 LIMIT 1",
                '.diagnostic-runs':"SELECT 1 FROM node_diagnostics WHERE run IS NOT NULL LIMIT 1"}
            for suffix in PARTS:
                if not suffix:continue
                entry=db.with_name(db.name+suffix)
                try:referenced=c.execute(alive_queries[suffix]).fetchone()
                except sqlite3.OperationalError:referenced=None  # An older table may precede this lane.
                if entry.is_file():
                    with closing(connect_ro(entry)) as side:
                        quick(side)
                        if (current or referenced) and not side.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='aw_runs' AND type='table'").fetchone():
                            raise StartupError('DATABASE_PARTS_MISSING','运行分库 '+suffix+' 没有运行记录表；保留现状并从已核验备份恢复到新目录。')
                        if current and suffix=='.runs':
                            # Validate result hashes but don't reread every large file on every restart.
                            try:
                                for _ in verified_approvals(c,side,full_files=False):pass
                            except (ValueError,TypeError,KeyError) as exc:
                                raise StartupError('DATABASE_APPROVAL_MISMATCH','已审核成果与本机记录不符。保留原目录，先核验私有备份，再恢复到新目录。') from exc
                    continue
                if current or referenced or entry.exists():
                    raise StartupError('DATABASE_PARTS_MISSING','运行分库 '+suffix+' 缺失或不是文件；不要重建空分库。请先备份现状，再恢复到另一个目录。')
        try:
            held=verify_restore_baseline(db)
        except ValueError as exc:
            raise StartupError('RESTORE_BASELINE',str(exc)) from exc
        return 'restored_inspection' if held else 'existing'
    except (sqlite3.Error,OSError) as exc:
        raise StartupError('DATABASE_OPEN','数据库无法只读校验；检查文件权限或用 backup verify 检查私有备份。不要覆盖现有库。') from exc
