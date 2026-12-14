"""Unified local desktop. Existing BoardWorkspace remains the only work and approval authority."""
from contextlib import closing
from pathlib import Path
import hashlib,re,sys,time
import exact_slots
import server
import talk_server
from ops_server import MonitorWorkspace
from global_dispatch import GlobalDispatch
from delivery_policy import DeliveryPolicy
from draft_plans import DraftPlans
from plan_candidates import DraftPlanCandidates
from project_budget import ProjectBudget
from supervisor_turns import SupervisorTurns
from background_schedules import BackgroundSchedules
from requirement_review import RequirementReview
from reallocation_commands import ReallocationCommands
from project_experience import ProjectExperience
from node_diagnostics import NodeDiagnostics
from tool_workspaces import ToolWorkspaces
from local_skills import LocalSkills
from workspace_intake import Intake
from delivery_export import DeliveryExport
from attachment_intake import AttachmentIntake
from external_release import ExternalRelease
from role_models import RoleModels
from model_deliveries import ModelDeliveries
from talk_outbox import TalkOutbox
from workspace_state import canon,keys,short,uid
ROOT=Path(__file__).resolve().parent

class RoleOutbox(TalkOutbox):
    def __init__(self,workspace,synthetic=False):
        super().__init__(workspace,synthetic)
        self.supervisor.script=str(ROOT/'unified_receiver.py')
    def enqueue(self,db,note,project,scope):
        super().enqueue(db,note,project,scope)
        if scope is None and not self.fixture and db.execute(
            "SELECT 1 FROM projects p JOIN talk_notes n ON n.project=p.id "
            "WHERE p.id=? AND p.status='draft' AND n.id=? AND n.purpose='note'",(project,note)).fetchone():
            db.execute("UPDATE talk_outbox SET delivery_phase='preflight' WHERE note=?",(note,))

    def can_deliver(self,row):
        if row['project_status']=='draft':
            return (row['delivery_phase']=='preflight' and row['scope'] is None and row['purpose']=='note'
                    and row['call_key']=='project:'+row['project'] and not row['synthetic_requested'])
        return super().can_deliver(row)

    @staticmethod
    def envelope(row):
        env=TalkOutbox.envelope(row)
        if row['call_key'].startswith('coordinator:'):
            env['recipient']='workspace_coordinator'
        return env

class UnifiedWorkspace(ExternalRelease,BackgroundSchedules,RequirementReview,GlobalDispatch,SupervisorTurns,ReallocationCommands,ProjectExperience,LocalSkills,ToolWorkspaces,NodeDiagnostics,ProjectBudget,ModelDeliveries,
                       DraftPlanCandidates,RoleModels,DeliveryExport,Intake,DraftPlans,DeliveryPolicy,MonitorWorkspace):
    def __init__(self,path,worker=None):
        # Dedicated registered local tool rather than the old unstructured statistics task.
        from workspace_backup import restored_hold
        from workspace_upgrade import receipt
        self.restored_inspection_only=restored_hold(Path(path))
        origin=receipt(Path(path))
        self.upgrade_state=origin['state'] if origin else None
        super().__init__(path,worker or ROOT/'verified_local_worker.py')
        if worker is None:
            self.test=False
            self.sup.executor_kind='fixed_local'
        self.sup.artifact_db=self.path
        self.attachment_intake=AttachmentIntake(self)
    def state(self,pid=None):
        s=super().state(pid)
        s['monitor_runtime']['registered_tool']='proof_of_locked_inputs'
        if not pid:
            s['startup_health']={
                'storage':'ready',  # super().state() already read SQLite and role state successfully.
                'restored_inspection_only':getattr(self,'restored_inspection_only',False),
                'upgrade_state':self.upgrade_state,
                'listener':'local_only',
                'executor':'test_worker' if self.test else 'fixed_local',
                'external_enabled':self.external_models_enabled,
                'role_available':bool(s.get('partner_model',{}).get('model')),
            }
            if getattr(self,'model_dispatch_paused',False):s['startup_health']['model_dispatch_paused']=True
        p=s['project']
        if p:
            with closing(self.conn()) as db:
                ids={r[0] for r in db.execute('select n.id from talk_notes n join talk_outbox o on o.note=n.id '
                    'where n.project=? and o.call_key=?',(pid,'coordinator:'+pid))}
            from delivery_status import evaluate
            p['delivery_status'],p['completion_kind']=evaluate(self,pid,p)
            p['coordinator_conversations']=[n for n in p['conversations'] if n['id'] in ids]
            p['conversations']=[n for n in p['conversations'] if n['id'] not in ids]
        return s
    def action(self,q):
        if (q.get('action')=='send_note' and q.get('project_id') and q.get('entity_id') is None
                and isinstance(q.get('payload'),dict) and q['payload'].get('purpose')=='revision'):
            with closing(self.conn()) as db:
                row=db.execute('SELECT status FROM projects WHERE id=?',(q['project_id'],)).fetchone()
                if row and row['status']=='draft':raise ValueError('尚未开工；请留言或修改草案，不可发已审返工改令')
        return super().action(q)

    def receive_supervisor_turn(self,q):
        if q.get('action') not in ('send_coordinator_note','lookup_coordinator_note'):
            return super().receive_supervisor_turn(q)
        lookup=q['action']=='lookup_coordinator_note'
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');p=q.get('payload',{})
        keys(p,['body','client_id','binding_revision','project_status','repeat_of'])
        if not pid or q.get('entity_id') is not None:
            raise ValueError('此入口只接收与当前项目关联的总协调留言')
        client=p.get('client_id')
        if not isinstance(client,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,96}',client):
            raise ValueError('缺少稳定提交编号')
        body=p.get('body');short(body,2000)
        # Keep the existing fingerprint so a previous client's lost receipt is recoverable.
        fingerprint=hashlib.sha256(canon(['workspace_coordinator',pid,body]).encode()).hexdigest()
        with closing(self.conn()) as db,db:
            if not lookup:db.execute('BEGIN IMMEDIATE')
            project=db.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
            if not project:raise KeyError('没有此项目')
            old=db.execute('SELECT fingerprint,note FROM talk_request_keys WHERE project=? AND request_key=?',(pid,client)).fetchone()
            if old:
                if old['fingerprint']!=fingerprint:raise ValueError('提交编号已用于不同消息')
                n=old['note']
            else:
                if lookup:return {'accepted':False,'state':'unknown'}
                # A fresh send must be tied to the exact route shown while composing.
                repeat=self._check_turn(db,pid,None,p,project['status'],fingerprint,role='partner')
                if repeat:return dict(repeat,accepted=False)
                n=uid()
                db.execute('INSERT INTO talk_notes VALUES(?,?,?,?,?,?,?,?)',(n,pid,None,None,None,body,time.time(),'note'))
                db.execute("INSERT INTO talk_outbox(note,call_key,status,synthetic_requested) VALUES(?,?,'queued',0)",
                           (n,'coordinator:'+pid))
                db.execute('INSERT INTO talk_request_keys VALUES(?,?,?,?)',(pid,client,fingerprint,n))
                self.queue_role(db,n,pid,'coordinator:'+pid,'partner')
            status=db.execute('SELECT status FROM role_model_calls WHERE note=?',(n,)).fetchone()
            return {'accepted':True,'state':'found' if old else 'saved','note_id':n,
                    'model_state':status[0] if status else 'not_configured'}

def configure_entry():
    server.ROOT=ROOT/'unified'
    talk_server.TalkOutbox=RoleOutbox
    exact_slots.ExactWorkspace=UnifiedWorkspace
    return server

def main(argv=None, **hosting):
    argv=list(sys.argv[1:] if argv is None else argv)
    if argv[:1]==['background']:
        from local_service import command
        return command(argv[1:])
    if argv[:1]==['backup']:
        from workspace_backup import command
        return command(argv[1:])
    if argv[:1]==['upgrade']:
        from workspace_upgrade import command
        return command(argv[1:])
    configure_entry()
    if '--exact-slots' not in argv:argv.append('--exact-slots')
    return server.main(argv, managed_schema=True, **hosting)

if __name__=='__main__':
    sys.exit(main())
