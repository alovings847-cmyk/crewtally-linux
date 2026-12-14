"""Fixed local recipient. It acknowledges exact bytes; it cannot change project state."""
import hashlib,json,os,sys
from pathlib import Path
m=json.loads(sys.stdin.readline())
job=json.loads(m['text'])
context=job.pop('provider_context',None)
expected={'note','project','scope','recipient','capability','target','target_revision','body'}
if set(job)!=expected or not isinstance(job['body'],str):
    raise ValueError('fixed message schema')
scope=job['scope']
if job['recipient']!=('group_lead' if scope else 'project_supervisor'):
    raise ValueError('recipient does not match scope')
if job['capability'] not in ('read_note','read_revision_draft') or (job['capability']=='read_revision_draft' and not job['target']):
    raise ValueError('fixed read-only capability')
body=job.pop('body').encode('utf-8')
result={**job,'body_sha256':hashlib.sha256(body).hexdigest(),'body_bytes':len(body),
        'execution':'local_receipt_only','run':m['run_id'],'runner_pid':os.getpid()}
if context is not None: raise ValueError('synthetic replies disabled')
print(json.dumps({'result':result},ensure_ascii=False),flush=True)
