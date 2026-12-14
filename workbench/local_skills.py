"""A scoped catalog of reference text, not a tool, plugin installer, or execution permission."""
from contextlib import closing
from hashlib import sha256
import json,re,time

from workspace_runtime import ARCHIVE,COPY,TOOLS
from workspace_state import canon,keys,short,version

COPY_SKILL='approved-attachment-copy'
# The colon was never valid for imported names. An old imported document cannot occupy this ID.
TEXT_SKILL='builtin:archive-approved-text'
TOOL_SKILLS={COPY:COPY_SKILL,ARCHIVE:TEXT_SKILL}
BUILTINS=(
    {'name':'acceptance-checklist','version':'1.0','title':'交付验收清单','requires':[],
     'body':'先写可观察的验收标准，再核对输入、证据和剩余问题。区分待审核、通过和未验证；不替操作者确认。'},
    {'name':COPY_SKILL,'version':'1.0','title':'已审附件整理','requires':[{'tool':COPY,'version':1}],
     'body':'核对附件名、批准版本和 SHA-256。只从显式列出的已审核上游选择文件，输出一个文件；仍需要人工选择来源并单次授权。'},
    {'name':TEXT_SKILL,'version':'1.0','title':'已审正文归档','requires':[{'tool':ARCHIVE,'version':1}],
     'body':'只允许按次选择本组明确依赖且已核准的业务正文，原样生成一份 UTF-8 文本供复核；不改稿，不自动批准或发布。'},
)
NAME=re.compile(r'[a-z][a-z0-9-]{1,47}')
VERSION=re.compile(r'[0-9]{1,5}(?:\.[0-9]{1,5}){1,2}')
TOOL=re.compile(r'[a-z][a-z0-9_]{1,47}')
LIMIT=3

def registered(data,source):
    return data|{'source':source,'sha256':sha256(canon(data).encode('utf-8')).hexdigest()}

def needed(skill):
    bad=[]
    for dep in skill['requires']:
        got=TOOLS.get(dep['tool'],{}).get('version')
        if got!=dep['version']:bad.append(dep|{'available_version':got})
    return bad

def identity(payload):
    name,number=payload.get('name'),payload.get('version')
    if not isinstance(name,str) or (name!=TEXT_SKILL and not NAME.fullmatch(name)) or not isinstance(number,str) or not VERSION.fullmatch(number):
        raise ValueError('技能 ID 用小写英文、数字和短横线；版本用 1.0 或 1.0.0 格式')
    return name,number

def import_text(p):
    name,number=identity(p)
    title=short(p.get('title'),80)
    body=p.get('body')
    if not isinstance(body,str) or not body.strip() or len(body)>4000:
        raise ValueError('请提供不超过 4000 字的说明正文')
    body=body.replace('\r\n','\n')
    if any(ord(ch)<32 and ch not in '\n\t' for ch in body) or len(body.encode('utf-8'))>12000:
        raise ValueError('仅支持不超过 12 KiB 的 UTF-8 文本说明')
    deps=p.get('requires',[])
    if not isinstance(deps,list) or len(deps)>3:raise ValueError('最多检查 3 个明确的宿主工具依赖')
    for x in deps:
        keys(x,['tool','version'])
        if not isinstance(x.get('tool'),str) or not TOOL.fullmatch(x['tool']) or type(x.get('version')) is not int or not 1<=x['version']<=999:
            raise ValueError('依赖只能是宿主工具名与版本，不是命令、安装脚本或地址')
    if len({x['tool'] for x in deps})!=len(deps):raise ValueError('依赖工具不应重复')
    return registered({'name':name,'version':number,'title':title,'body':body,'requires':sorted(deps,key=lambda d:d['tool'])},'local_text')

def reference(skill):
    return {k:skill[k] for k in ('name','version','sha256','source')}

class LocalSkills:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_skill_docs(
                    project TEXT NOT NULL REFERENCES projects(id),name TEXT NOT NULL,version TEXT NOT NULL,
                    manifest TEXT NOT NULL,PRIMARY KEY(project,name,version));
                CREATE TABLE IF NOT EXISTS local_skill_choices(
                    project TEXT NOT NULL REFERENCES projects(id),role TEXT NOT NULL,name TEXT NOT NULL,
                    version TEXT NOT NULL,sha256 TEXT NOT NULL,enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                    revision INTEGER NOT NULL,PRIMARY KEY(project,role,name));
                CREATE TABLE IF NOT EXISTS local_skill_events(
                    seq INTEGER PRIMARY KEY,project TEXT NOT NULL REFERENCES projects(id),role TEXT,
                    kind TEXT NOT NULL,detail TEXT NOT NULL,at REAL NOT NULL);
            """)

    @staticmethod
    def _skill_catalog(db,pid):
        catalog={(v['name'],v['version']):registered(v,'builtin') for v in BUILTINS}
        catalog.update({(r['name'],r['version']):json.loads(r['manifest']) for r in db.execute(
            'SELECT name,version,manifest FROM local_skill_docs WHERE project=? ORDER BY rowid',(pid,))})
        return catalog

    @staticmethod
    def _skill_choices(db,pid,role=None):
        return [dict(r) for r in db.execute(
            'SELECT role,name,version,sha256,enabled,revision FROM local_skill_choices WHERE project=? AND (? IS NULL OR role=?) ORDER BY name',
            (pid,role,role))]

    @staticmethod
    def _active_skill(catalog,row):
        skill=catalog.get((row['name'],row['version']))
        if row['enabled'] and skill and row['sha256']==skill['sha256'] and not needed(skill):return skill
        return None

    def state(self,pid=None):
        result=super().state(pid)
        p=result['project']
        if p:
            with closing(self.conn()) as db:
                catalog=self._skill_catalog(db,pid)
                options=self._skill_choices(db,pid)
                for s in p['slots']:
                    if s['status']=='diagnosed' and self._can_recheck_archive(db,s):
                        s['archive_grant_expired']=True
            p['local_skills']={
                'catalog':[{k:v for k,v in s.items() if k!='body'}|{'unmet':needed(s)} for s in catalog.values()],
                'choices':[x|{'ready':bool(self._active_skill(catalog,x))} for x in options],
            }
            ready={(x['role'],x['name']):x['revision'] for x in options
                   if (skill:=self._active_skill(catalog,x)) and skill['source']=='builtin'}
            for s in p['slots']:
                group='group:'+s['node']
                s['workspace_copy_skill_revision']=ready.get((group,COPY_SKILL))
                s['workspace_text_skill_revision']=ready.get((group,TEXT_SKILL))
        return result

    def action(self,q):
        act=q.get('action')
        if act not in ('import_local_skill','set_role_skill','inspect_local_skill'):return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');scope=q.get('entity_id');p=q.get('payload')
        keys(p,{'import_local_skill':['name','version','title','body','requires'],
                'set_role_skill':['name','version','sha256','enabled'],
                'inspect_local_skill':['name','version']}[act])
        name,number=identity(p)
        detail=None
        with closing(self.conn()) as db,db:
            if act!='inspect_local_skill':db.execute('BEGIN IMMEDIATE')
            if not pid:raise KeyError('请选择项目；不提供全局技能授权')
            role=self.role_key(db,pid,scope)
            catalog=self._skill_catalog(db,pid)
            skill=catalog.get((name,number))
            if act=='inspect_local_skill':
                if not skill:raise KeyError('当前项目没有该技能版本')
                detail=skill|{'unmet':needed(skill)}
            elif act=='import_local_skill':
                if scope is not None:raise ValueError('导入说明须在项目主管处操作')
                if any(s['source']=='builtin' and s['name']==name for s in catalog.values()):
                    raise ValueError('本机说明不能覆盖宿主内置技能')
                imported=import_text(p)
                if skill and imported!=skill:raise ValueError('此版本的正文或依赖已固定；请另建版本')
                if not skill:
                    if sum(s['source']=='local_text' for s in catalog.values())>=20:
                        raise ValueError('一个项目最多保留 20 份导入版本')
                    db.execute('INSERT INTO local_skill_docs VALUES(?,?,?,?)',(pid,name,number,canon(imported)))
                    self._skill_event(db,pid,role,'imported',reference(imported))
            else:
                if not skill or p.get('sha256')!=skill['sha256'] or type(p.get('enabled')) is not bool:
                    raise ValueError('此技能版本或指纹不匹配，请刷新')
                rows=self._skill_choices(db,pid,role)
                old=next((x for x in rows if x['name']==name),None)
                revision=old['revision'] if old else 0
                version(q.get('expected_version'),revision)
                enabled=p['enabled']
                if enabled and needed(skill):raise ValueError('缺少所需宿主工具版本；没有自动安装')
                if enabled and sum(bool(x['enabled']) for x in rows if x['name']!=name)>=LIMIT:
                    raise ValueError('每个主管或分组最多同时启用 3 项技能')
                if not enabled and (not old or old['version']!=number):
                    raise ValueError('只能停用当前绑定版本')
                if not old or (number,skill['sha256'],enabled)!=(old['version'],old['sha256'],bool(old['enabled'])):
                    db.execute('INSERT INTO local_skill_choices VALUES(?,?,?,?,?,?,?) ON CONFLICT(project,role,name) DO UPDATE SET '
                               'version=excluded.version,sha256=excluded.sha256,enabled=excluded.enabled,revision=excluded.revision',
                               (pid,role,name,number,skill['sha256'],int(enabled),revision+1))
                    self._skill_event(db,pid,role,'enabled' if enabled else 'disabled',reference(skill)|{'revision':revision+1})
        result=self.state(pid)
        if detail:result['skill_detail']=detail
        return result

    @staticmethod
    def _skill_event(db,pid,role,kind,detail):
        db.execute('INSERT INTO local_skill_events(project,role,kind,detail,at) VALUES(?,?,?,?,?)',
            (pid,role,kind,canon(detail),time.time()))

    def role_job(self,db,row,setting):
        job=super().role_job(db,row,setting)
        # A project reader explicitly opted into guidance only for its local compatible model.
        if row['project'] and setting.get('provider','loopback')=='loopback':
            catalog=self._skill_catalog(db,row['project'])
            selected=[s for x in self._skill_choices(db,row['project'],row['role']) if (s:=self._active_skill(catalog,x))]
            if selected:job['local_skill_context']=[reference(s)|{'body':s['body']} for s in selected]
        return job

    def _check_tool_skill(self,db,pid,node,tool,revision=None,pinned=None):
        catalog=self._skill_catalog(db,pid)
        chosen=next((r for r in self._skill_choices(db,pid,'group:'+node) if r['name']==TOOL_SKILLS[tool]),None)
        skill=self._active_skill(catalog,chosen) if chosen else None
        if not skill or skill['source']!='builtin':
            title=next(s['title'] for s in BUILTINS if s['name']==TOOL_SKILLS[tool])
            raise ValueError('本组未启用「'+title+'」；未派发本机工具')
        state=reference(skill)
        state['binding_revision']=chosen['revision']
        if (revision is not None and revision!=chosen['revision']) or (pinned and state!=pinned):
            raise ValueError('本机技能绑定已变，未派发。请关闭此窗口，刷新后重新核对。')
        return state

    def _check_saved_tool_grant(self,c,s,job):
        super()._check_saved_tool_grant(c,s,job)
        tool=job['workspace_tool']['name']
        if tool not in TOOL_SKILLS or not job.get('workspace_skill'):raise ValueError('没有有效的工具授权记录')
        self._check_tool_skill(c,s['project'],s['node'],tool,pinned=job['workspace_skill'])

    def _before_slot_dispatch(self,c,pid,s,p):
        chosen=p.get('workspace_tool')
        if not isinstance(chosen,dict) or chosen.get('name') not in (COPY,ARCHIVE):
            return super()._before_slot_dispatch(c,pid,s,p)
        revision=chosen.get('skill_revision')
        if type(revision) is not int:raise ValueError('请核对当前分组的技能版本后再授权工具')
        skill=self._check_tool_skill(c,pid,s['node'],chosen['name'],revision=revision)
        options={k:v for k,v in chosen.items() if k!='skill_revision'}
        return super()._before_slot_dispatch(c,pid,s,p|{'workspace_tool':options})|{'workspace_skill':skill}
