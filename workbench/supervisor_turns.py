"""Project and group conversation receipts do not wait for work, models or full snapshots."""
from contextlib import closing
from workspace_state import canon,keys

class SupervisorTurns:
    def stop_chat_turn(self,db,pid,note):
        model=db.execute("SELECT c.* FROM role_model_calls c JOIN talk_notes n ON n.id=c.note "
            "WHERE c.project=? AND c.note=? AND c.role=? AND c.thread=c.role AND n.scope IS NULL",
            (pid,note,'supervisor:'+pid)).fetchone()
        if not model:raise KeyError('没有此项目的主管回合')
        if model['status'] not in ('queued','running'):return
        self.record_role_cancel(db,note)
        if model['admitted_at'] is None:
            result={'issue':'superseded_turn','local_stop':'not_started','provider_stop':'not_sent','usage_status':'not_applicable'}
            if db.execute("UPDATE role_model_calls SET status='cancelled',result=? WHERE note=? AND admitted_at IS NULL "
                          "AND status IN ('queued','running')",(canon(result),note)).rowcount:
                self.settle_project_call(db,pid,note,'cancelled',False,result)

    def _check_turn(self,db,pid,group,p,status,fingerprint,*,role=None):
        # A replay by stable key has already returned. Only a NEW dispatch needs this check.
        binding=self.role_binding(db,role or self.role_key(db,pid,group))
        revision=p.get('binding_revision')
        if type(revision) is not int or revision!=binding['revision'] or p.get('project_status')!=status:
            raise ValueError('接收设置或项目状态变了，未发送。请核对当前设置。')
        if group and status!='active':raise ValueError('请先确认项目开工')
        # The existing fingerprint includes scope, purpose, text, reference and turn semantics.
        # Matching content is a prompt for consent, never an automatic acknowledgement.
        old=db.execute('SELECT n.id,n.at FROM talk_request_keys k JOIN talk_notes n ON n.id=k.note '
            'WHERE k.project=? AND n.project=k.project AND n.scope IS ? AND k.fingerprint=? '
            'AND n.target_revision IS ? ORDER BY n.rowid DESC LIMIT 1',
            (pid,group,fingerprint,p.get('observed_target_version'))).fetchone()
        repeat=p.get('repeat_of')
        if repeat is not None and (not old or old['id']!=repeat):
            raise ValueError('原留言不匹配或有更新，未发送。请重新核对。')
        if old and repeat is None:
            return {'state':'confirm_repeat','note_id':old['id'],'at':old['at']}

    def receive_supervisor_turn(self,q):
        action=q.get('action')
        if action not in ('submit_supervisor_turn','submit_group_turn','lookup_talk_turn','interrupt_supervisor_turn'):return None
        lookup=action=='lookup_talk_turn'
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');p=q.get('payload',{})
        if not pid:raise KeyError('缺少项目')
        with closing(self.conn()) as db,db:
            if not lookup:db.execute('BEGIN IMMEDIATE')
            project=db.execute('SELECT status FROM projects WHERE id=?',(pid,)).fetchone()
            if not project:raise KeyError('无此项目')
            if action=='interrupt_supervisor_turn':
                keys(p,[])
                self.stop_chat_turn(db,pid,q.get('entity_id'))
                return {'accepted':True,'interruption_requested':True,'note_id':q['entity_id']}
            keys(p,['body','target','purpose','client_id','request_plan','interrupt_of','observed_target_version',
                    'binding_revision','project_status','repeat_of'])
            group=q.get('entity_id')
            if group is not None and not group:raise ValueError('缺少分组编号')
            if not lookup and (action=='submit_group_turn')!=(group is not None):
                raise ValueError('会话对象不匹配')
            stopping=p.get('interrupt_of');seen=p.get('observed_target_version')
            if not p.get('client_id') or (stopping is not None and (not isinstance(stopping,str) or not stopping)):
                raise ValueError('缺少稳定提交编号或主管回合标识')
            if group and (stopping or p.get('request_plan')):raise ValueError('分组不能代主管打断或拟计划')
            guarded=group is not None or any(k in p for k in ('binding_revision','project_status','repeat_of'))
            if p.get('purpose')=='revision' and project['status']=='draft':
                raise ValueError('尚未开工；请留言或修改草案')
            if (p.get('purpose')=='revision' or (guarded and p.get('target'))) and type(seen) is not int:
                raise ValueError('请先选取当前交付版本')
            if seen is not None and (type(seen) is not int or not p.get('target')):
                raise ValueError('无效交付版本')
            clean={k:p[k] for k in ('body','target','purpose','client_id','request_plan') if k in p}
            identity=['supervisor-quick-turn',stopping,seen] if group is None else None
            def guard(fingerprint):
                return self._check_turn(db,pid,group,p,project['status'],fingerprint)
            receipt=self.talk_receipt(db,pid,group,clean,identity=identity,lookup=lookup,
                check_new=guard if guarded else None,observed_version=seen,
                before_insert=(lambda:self.stop_chat_turn(db,pid,stopping)) if stopping else None)
            if receipt['state'] not in ('saved','found'):return dict(receipt,accepted=False)
            status=db.execute('SELECT status FROM role_model_calls WHERE note=?',(receipt['note_id'],)).fetchone()
            return dict(receipt,accepted=True,model_state=status[0] if status else 'not_configured',
                        interruption_requested=bool(stopping))
