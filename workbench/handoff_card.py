"""Exact-slot handoff evidence. Operator notes are distinct from verified artifacts."""
from workspace_state import canon, keys, short
import hashlib

FIELDS=('done','blocked','tried','next','acceptance')
def digest(v):return hashlib.sha256(canon(v).encode()).hexdigest()

def create(c,supervisor,slot,all_slots,run,cause,fields):
    if not isinstance(fields,dict):raise ValueError('请填写交接单')
    keys(fields,FIELDS)
    notes={}
    for k in FIELDS:
        v=fields.get(k)
        notes[k]=None if v is None or isinstance(v,str) and not v.strip() else short(v,1200)
    interrupted=run['stop_reason']=='dispatch_interrupted' and run['pid'] is None
    kind='dispatch_interrupted' if interrupted else 'exit_confirmed'
    evidence=[e for e in supervisor.events(run['id']) if e['kind']==kind]
    if run['state'] not in ('stopped','diagnosed') or not evidence:raise ValueError('缺少中断或退出证据，不能确认交接单')
    latest=evidence[-1]
    approved={}
    for id,bound in slot['bound_inputs'].items():
        s=all_slots[id]
        approved[id]={**bound,'name':s['name'],'run':s['run']['id']}
    saved=None
    prior=c.execute('SELECT j.run,j.revision,a.hash FROM slot_jobs j JOIN slot_approvals a ON a.run=j.run '
                    'WHERE j.slot=? AND j.revision<? ORDER BY j.revision DESC,j.attempt DESC LIMIT 1',
                    (slot['id'],slot['version'])).fetchone()
    if prior:
        value=supervisor.get(prior['run'])['result']
        if value is not None and digest(value)==prior['hash']:
            saved={'version':prior['revision'],'run':prior['run'],'sha256':prior['hash'],'content':value}
    checkpoint=run['checkpoint'] if run['checkpoint'] else None
    body={'version':1,'project':slot['project'],'slot':slot['id'],'delivery_version':slot['version'],
          'prior_run':run['id'],'exit':{'event_seq':latest['seq'],'at':latest['ts'],'pid':run['pid'],
                                      'exit_code':run['exit_code'],'stop_reason':run['stop_reason']},
          'diagnosed_cause':cause,'operator_notes':notes,'approved_inputs':approved,
          'checkpoint':checkpoint,'saved_approved_work':saved}
    if interrupted:body['exit']['event_kind']=kind
    return {'sha256':digest(body),'card':body}
