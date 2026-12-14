"""Read-only local receipt. The existing supervisor and group worker handles other scopes."""
import hashlib,io,json,os,runpy,sys
from pathlib import Path

raw=sys.stdin.readline()
message=json.loads(raw)
job=json.loads(message['text'])
if job.get('recipient')!='workspace_coordinator':
    sys.stdin=io.StringIO(raw)
    runpy.run_path(str(Path(__file__).resolve().with_name('talk_receiver.py')),run_name='__main__')
else:
    required={'note','project','scope','recipient','capability','target','target_revision','body'}
    if set(job)!=required or job['scope'] is not None or job['target'] is not None or job['target_revision'] is not None:
        raise ValueError('coordinator receipt must be a project-linked workspace note')
    if job['capability']!='read_note' or not isinstance(job['body'],str):
        raise ValueError('read-only coordinator capability')
    body=job.pop('body').encode('utf-8')
    receipt={**job,'body_sha256':hashlib.sha256(body).hexdigest(),'body_bytes':len(body),
        'execution':'local_receipt_only','run':message['run_id'],'runner_pid':os.getpid()}
    print(json.dumps({'result':receipt},ensure_ascii=False),flush=True)
