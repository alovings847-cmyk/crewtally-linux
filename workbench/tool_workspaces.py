"""Admission, materialization and independent proof for the fixed local tools."""
from contextlib import closing
import json,time
from artifact_store import DISK,fingerprint,verify
from workspace_runtime import ARCHIVE,COPY,TOOLS,LocalRunWorkspace,approved_text,single_name,text_filename
from workspace_state import keys,version
from exact_slots import pinned_inputs

def reviewable_text(s):
    if not s or s['delivery_kind']!='business' or s['status']!='approved' or not s['board_evidence']:
        return None
    if not s['board_evidence'].get('human_reviewed') or not s['output']['approved']:return None
    body=s['output']['content']
    if body.get('files') or body.get('provenance') not in ('model_draft','human_submitted'):return None
    return approved_text(body)

class ToolWorkspaces:
    def __init__(self,*args):
        super().__init__(*args)
        self.sup.workspace=LocalRunWorkspace(self.path)

        with closing(self.conn()) as c,c:
            c.execute("""CREATE TABLE IF NOT EXISTS workspace_tool_consent(
                revision INTEGER PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), at REAL NOT NULL)""")

            c.execute("""CREATE TABLE IF NOT EXISTS local_tool_permissions(
                tool TEXT NOT NULL, revision INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                at REAL NOT NULL, PRIMARY KEY(tool,revision))""")

    @staticmethod
    def _tool_consent(c,tool=COPY):
        if tool==COPY:
            row=c.execute("SELECT revision,enabled FROM workspace_tool_consent ORDER BY revision DESC LIMIT 1").fetchone()
        else:
            row=c.execute("SELECT revision,enabled FROM local_tool_permissions WHERE tool=? ORDER BY revision DESC LIMIT 1",(tool,)).fetchone()
        return {'revision':row['revision'],'enabled':bool(row['enabled'])} if row else {'revision':0,'enabled':False}

    def _require_tool_consent(self,c,tool):
        consent=self._tool_consent(c,tool)
        if not consent['enabled']:
            title='本机正文归档' if tool==ARCHIVE else '本机附件工具'
            raise ValueError(title+'未启用；可在「本机设置」启用，或改为人工提交。')
        return consent['revision']

    def action(self,q):
        if q.get('action')!='save_workspace_tool_consent':
            return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        p=q.get('payload',{});keys(p,['enabled','tool'])
        tool=p.get('tool',COPY)
        if tool not in (COPY,ARCHIVE):raise ValueError('未注册的本机工具')
        if q.get('project_id') is not None or q.get('entity_id') is not None or type(p.get('enabled')) is not bool:
            raise ValueError('只能明确开启或关闭本机工具')
        with closing(self.conn()) as c,c:
            c.execute('BEGIN IMMEDIATE')
            current=self._tool_consent(c,tool)
            version(q.get('expected_version'),current['revision'])
            if not current['revision'] or current['enabled']!=p['enabled']:
                args=(current['revision']+1,int(p['enabled']),time.time())
                if tool==COPY:c.execute("INSERT INTO workspace_tool_consent VALUES(?,?,?)",args)
                else:c.execute("INSERT INTO local_tool_permissions VALUES(?,?,?,?)",(tool,*args))
        return self.state()

    @staticmethod
    def _saved_tool_grant(c,s):
        row=c.execute('SELECT job FROM slot_dispatch_intents WHERE slot=? AND revision=?',(s['id'],s['version'])).fetchone()
        return json.loads(row['job']) if row else {}

    def _check_saved_tool_grant(self,c,s,job):
        auth=job['workspace_tool']
        if auth.get('name') not in TOOLS:raise ValueError('没有有效的本机工具记录')
        current=self._require_tool_consent(c,auth['name'])
        version(auth.get('consent_revision'),current)

    def _can_recheck_archive(self,c,s):
        if s['status']!='diagnosed' or s['output'] is not None:return False
        job=self._saved_tool_grant(c,s)
        if not job.get('workspace_tool') or job['workspace_tool'].get('name') not in TOOLS:return False
        # The same gate decides both whether a handoff is lawful and whether
        # the operator must retire it. Never infer missing legacy permissions.
        try:self._check_saved_tool_grant(c,s,job)
        except ValueError:return True
        return False

    def _authorize_slot_handoff(self,c,s):
        job=self._saved_tool_grant(c,s)
        if job.get('workspace_tool'):self._check_saved_tool_grant(c,s,job)
        return super()._authorize_slot_handoff(c,s)

    def _before_slot_dispatch(self,c,pid,s,p):
        chosen=p.get('workspace_tool')
        if chosen is None:return super()._before_slot_dispatch(c,pid,s,p)
        if not isinstance(chosen,dict) or chosen.get('name') not in (COPY,ARCHIVE):
            raise ValueError('只能使用注册的本机工具；不支持命令或脚本')
        tool=chosen['name']
        consent=self._require_tool_consent(c,tool)
        required={'name','source_slot','output_name','consent_revision','inputs_sha256'}
        if tool==COPY:required.add('source_path')
        if set(chosen)!=required:raise ValueError('请关闭此窗口，刷新后重新核对工具与来源')
        if type(chosen['consent_revision']) is not int or chosen['consent_revision']!=consent:
            raise ValueError('本机授权已变，未派发。请关闭此窗口，刷新后重新核对。')
        if s['delivery_kind']!='business' or any(p.get(k) is not None for k in ('artifact_text','artifact_files','artifact_upload')):
            raise ValueError('工具输出和人工原文、附件必须选一种业务交付方式')
        sid=chosen['source_slot']
        if not isinstance(sid,str) or sid not in s['inputs']:raise ValueError('只能读取这个交付显式依赖的上游')
        slots=self._slots(c,pid)
        source=slots.get(sid)
        if (not source or any(slots[k]['status']!='approved' or not slots[k]['board_evidence'] for k in s['inputs'])
                or chosen['inputs_sha256']!=pinned_inputs(s,slots)):
            raise ValueError('批准输入或目标版已变，未派发。请关闭此窗口，刷新后重新核对。')
        auth={'name':tool,'version':TOOLS[tool]['version'],'source_slot':sid,
              'source_revision':source['version'],'source_sha256':source['output']['sha256'],'consent_revision':consent}
        if tool==COPY:
            name=single_name(chosen['output_name'])
            found=next((x for x in source['output']['content'].get('files',[]) if x['path']==chosen['source_path']),None)
            if not found:raise ValueError('授权清单中没有这个文件；不能访问主机目录')
            verify(c,pid,[found],full=False)
            auth.update(source_file=found,output={**found,'path':name})
        else:
            name=text_filename(chosen['output_name'])
            data=reviewable_text(source)
            if not data:raise ValueError('只能归档已通过人工审核的业务正文')
            output=self.attachment_intake.register_text(c,pid,name,data)
            auth.update(source_file=output,output=output)
        return {'delivery_kind':'business','acceptance':s['acceptance'],'workspace_tool':auth}

    def _valid_business_source(self,c,pid,s,job,record):
        auth=job.get('workspace_tool')
        if not auth:return super()._valid_business_source(c,pid,s,job,record)
        output=auth['output']; approved_input=job['inputs'][auth['source_slot']]
        tool=auth['name']
        if tool==COPY:
            if auth['source_file'] not in approved_input['content'].get('files',[]):return False
        elif tool==ARCHIVE:
            try:
                data=approved_text(approved_input['content'])
                name=text_filename(output['path'])
            except ValueError:return False
            if (output!={'path':name,'size':len(data),'sha256':approved_input['content']['artifact_sha256'],'storage':DISK}
                or record.get('text_source')!={k:auth[k] for k in ('source_slot','source_revision','source_sha256')}):
                return False
        else:return False
        proof={'id':s['run']['id'],'tool':tool,'version':auth['version'],'output':output}
        if (record.get('provenance')!='local_workspace_tool' or record.get('files')!=[output]
            or record.get('workspace_execution')!=proof or record.get('acceptance')!=s['acceptance']
            or record.get('artifact_sha256')!=fingerprint([output])
            or (auth['source_revision'],auth['source_sha256'])!=(approved_input['version'],approved_input['sha256'])
            or (output['size'],output['sha256'])!=(auth['source_file']['size'],auth['source_file']['sha256'])):
            return False
        if not any(e['kind']=='workspace_output_attested' and json.loads(e['note'])==proof for e in self.sup.events(s['run']['id'])):
            return False
        try:verify(c,pid,[output],full=False)
        except ValueError:return False
        return True

    def state(self,pid=None):
        value=super().state(pid);p=value['project']
        with closing(self.conn()) as c:
            value['workspace_tool_consent']=self._tool_consent(c)
            value['workspace_text_consent']=self._tool_consent(c,ARCHIVE)
        if not p:return value
        p['workspace_runtime']={'adapter':self.sup.workspace.kind,'registered_tools':list(TOOLS),'network':False,
                                'untrusted_code_sandbox':False}
        slots={s['id']:s for s in p['slots']}
        for s in slots.values():
            if s['delivery_kind']=='business':
                s['tool_inputs']=[{'id':sid,'name':slots[sid]['name'],'version':slots[sid]['version'],'files':slots[sid]['output']['content']['files']}
                    for sid in s['inputs'] if slots[sid]['status']=='approved' and slots[sid]['output']['content'].get('files')]
                if s['status']=='ready' and s['inputs'] and all(slots[k]['board_evidence'] for k in s['inputs']):
                    s['tool_inputs_sha256']=s['approved_inputs_sha256']
                    texts=[{'id':sid,'name':slots[sid]['name'],'version':slots[sid]['version'],
                            'sha256':slots[sid]['output']['content']['artifact_sha256'],'bytes':len(data)}
                           for sid in s['inputs'] if (data:=reviewable_text(slots[sid]))]
                    if texts:s['text_archive']={'inputs':texts,'inputs_sha256':s['tool_inputs_sha256']}
            execution=(s['output'] or {}).get('content',{}).get('workspace_execution')
            if execution:
                s['workspace_lifecycle']=[e['kind'] for e in self.sup.events(s['run']['id']) if e['kind'].startswith('workspace_')]
        return value
