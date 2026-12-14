"""One explicit appointment, one registered tool, one version of a delivery."""
from contextlib import closing
import json,sqlite3,time
from exact_slots import digest,pinned_inputs
from workspace_runtime import COPY
from workspace_state import canon,keys,version

def pending(db,pid,slot,revision):
    return db.execute("""SELECT 1 FROM background_copy_config c JOIN background_jobs b ON b.id=c.job
        WHERE b.project=? AND c.slot=? AND c.revision=? AND b.status IN ('paused','active')""",
        (pid,slot,revision)).fetchone()

def phases(db,pid):
    rows=db.execute("""SELECT c.slot,c.revision,b.status,o.status FROM background_jobs b
        JOIN background_copy_config c ON b.id=c.job LEFT JOIN background_occurrences o ON o.job=b.id
        WHERE b.project=? ORDER BY b.rowid""",(pid,))
    return {(s,v):('copy_paused' if state=='paused' else 'copy_scheduled' if state=='active' else
                   'copy_blocked' if result in ('failed','blocked','interrupted') else None)
            for s,v,state,result in rows}

def checked(ws,db,pid,request):
    keys(request,{'slot','revision','refs','consent_revision','tool'})
    slot=request.get('slot');tool=request.get('tool')
    if not isinstance(slot,str) or not isinstance(tool,dict) or tool.get('name')!=COPY:
        raise ValueError('预约只允许使用已登记的附件复制工具')
    if not db.execute("SELECT 1 FROM projects WHERE id=? AND status='active'",(pid,)).fetchone():
        raise ValueError('只能预约已开工项目')
    slots=ws._slots(db,pid)
    s=slots.get(slot)
    if not s:raise ValueError('只能预约本项目的交付项')
    version(request.get('revision'),s['version'])
    if s['status']!='ready' or s['delivery_kind']!='business':
        raise ValueError('交付已提交或上游尚未审核，请重新核对')
    if db.execute("SELECT 1 FROM slot_model_requests WHERE slot=? AND disposition='open'",(slot,)).fetchone():
        raise ValueError('此项有未结束的模型初稿请求')
    if db.execute('SELECT 1 FROM slot_dispatch_intents WHERE slot=? AND revision=?',(slot,s['version'])).fetchone():
        raise ValueError('此版已有派发记录，不能预约')
    consent=ws._tool_consent(db)
    if type(request.get('consent_revision')) is not int or request['consent_revision']!=consent['revision']:
        raise ValueError('本机工具权限已变，请重新授权')
    refs=ws._slot_refs(s,slots)
    if not refs or canon(request.get('refs'))!=canon(refs):
        raise ValueError('已审上游的版本或指纹已变，请重新核对')
    # The same group binding, file, path, evidence and host checks as an immediate copy.
    keys(tool,{'name','source_slot','source_path','output_name','skill_revision'})
    chosen=dict(tool,consent_revision=request['consent_revision'],inputs_sha256=pinned_inputs(s,slots))
    submission=ws._before_slot_dispatch(db,pid,s,{'workspace_tool':chosen})
    return s,slots,submission

def appointment_pin(s,request,submission):
    # The immutable appointment already includes these two counters in
    # request; avoid signing either twice. The dispatched job itself must
    # carry both to make handoff independent of the schedule or UI.
    tool=dict(submission['workspace_tool']);skill=dict(submission['workspace_skill'])
    if (tool.pop('consent_revision')!=request['consent_revision'] or
            skill.pop('binding_revision')!=request['tool']['skill_revision']):
        raise ValueError('预约开关或分组版本不匹配')
    return digest([s['node'],request,dict(submission,workspace_tool=tool,workspace_skill=skill)])

def reserve(ws,db,pid,job,request):
    s,_,submission=checked(ws,db,pid,request)
    if pending(db,pid,s['id'],s['version']):
        raise ValueError('这版已有预约，请到「后台任务」查看或取消')
    db.execute('INSERT INTO background_copy_config VALUES(?,?,?,?,?)',
               (job,s['id'],s['version'],canon(request),appointment_pin(s,request,submission)))

def receipt(db,job,occurrence):
    # An appointment is not proof of dispatch. Only link the original attempt with
    # its exact intent, never an immediate run or a later, manually approved handoff.
    row=db.execute("""SELECT j.run,i.job FROM background_copy_config c JOIN slot_dispatch_intents i
        ON i.slot=c.slot AND i.revision=c.revision JOIN slot_jobs j ON j.slot=i.slot
        AND j.revision=i.revision AND j.attempt=1 WHERE c.job=?""",(job,)).fetchone()
    if row and json.loads(row['job']).get('appointment')==[job,occurrence]:
        return {'run':row['run'],'model_calls':0}

def reconcile(ws,db,job,occ):
    # Crash between the slot intent's commit and the second DB's process reservation:
    # release only this exact, unsent intent. Keep the occurrence and audit event.
    info=db.execute("""SELECT c.slot,c.revision,b.project,i.job,i.refs FROM background_copy_config c
        JOIN background_jobs b ON b.id=c.job JOIN slot_dispatch_intents i ON i.slot=c.slot
        AND i.revision=c.revision WHERE c.job=?""",(job,)).fetchone()
    if not info or json.loads(info['job']).get('appointment')!=[job,occ]:return None
    result=receipt(db,job,occ)
    if result:return result
    pid,slot,rev=info['project'],info['slot'],info['revision']
    run=ws.sup.find_request(pid,slot,'slot:'+str(rev))
    if run:
        ws._link(db,pid,slot,rev,run['id'],info['refs'],'slot_dispatch_recovered')
        return receipt(db,job,occ)
    db.execute("DELETE FROM slot_dispatch_intents WHERE slot=? AND revision=? AND job=?",
               (slot,rev,info['job']))
    ws._event(db,pid,'scheduled_copy_not_sent',{'slot':slot,'revision':rev,'appointment':job,'occurrence':occ})

def recover(ws,db):
    rows=db.execute("""SELECT o.job,o.occurrence FROM background_occurrences o JOIN background_copy_config c
        ON c.job=o.job WHERE o.status='running'""").fetchall()
    for job,occ in rows:
        result=reconcile(ws,db,job,occ)
        if result:
            db.execute("UPDATE background_occurrences SET status='dispatched',report=?,finished=? WHERE occurrence=?",
                       (canon(result),time.time(),occ))

def dispatch(ws,pid,job,occ):
    # Serialized with interactive changes, reviews, model admission and the supervisor's tick.
    # Claim is already durable; recovery can link an existing attempt but never create one.
    with ws.schedule_gate,closing(ws.conn()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        try:
            row=db.execute("""SELECT c.* FROM background_copy_config c JOIN background_jobs b ON b.id=c.job
                WHERE c.job=? AND b.project=? AND b.status='active' AND b.due IS NULL AND b.interval_s=0""",(job,pid)).fetchone()
            if not row:raise ValueError('未找到可执行的一次性授权')
            request=json.loads(row['request'])
            s,slots,submission=checked(ws,db,pid,request)
            if (row['slot']!=s['id'] or row['revision']!=s['version'] or
                    appointment_pin(s,request,submission)!=row['pin']):
                raise ValueError('分组、技能或附件授权已变，请重新核对')
        except ValueError as exc:
            return 'blocked',{'reason':str(exc),'model_calls':0}
        try:
            ws._dispatch_slot(db,pid,s,slots,1800,submission|{'appointment':[job,occ]})
            result=receipt(db,job,occ)
        except (OSError,ValueError,RuntimeError,sqlite3.Error):
            result=reconcile(ws,db,job,occ)
        return ('dispatched',result) if result else ('interrupted',None)

