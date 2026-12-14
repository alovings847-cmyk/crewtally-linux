"""Registered, deterministic work report. No model, network, shell, or creative output."""
import hashlib,json,sys
from pathlib import Path

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def emit(frame):
    print(json.dumps(frame,ensure_ascii=False),flush=True)

def inspect(job):
    task=json.loads(job['text'])
    if task.get('kind')!='approved-output-inputs':
        raise ValueError('this fixed command only accepts an exact output-slot job')
    refs={}
    for key,entry in task['inputs'].items():
        actual=digest(entry['content'])
        if actual!=entry['sha256']:raise ValueError('locked input changed')
        refs[key]={'version':entry['version'],'sha256':actual}
    return task,refs

def verified_files(manifest,payload):
    if set(payload)!={file['path'] for file in manifest}:raise ValueError('missing pinned files')
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from artifact_store import verify_stream,worker_source
    for f in manifest:
        with worker_source(payload[f['path']],f) as src:verify_stream(src,f)
    return manifest

def produce(job,task,refs):
    result={'executor':'local-structured-verification','title':task['slot'],
            'text':'已核对 '+str(len(refs))+' 项锁定输入及版本。本输出是确定性核验记录，不替代文字、美术或其他创意交付。',
            'inputs':refs,'input_count':len(refs),'revision_note':task['note']}
    payload=job.get('artifact_bytes',{})
    consumed={slot:{'version':entry['version'],'files':verified_files(entry['content']['files'],payload['inputs'][slot])}
              for slot,entry in task['inputs'].items() if entry['content'].get('files')}
    if consumed:result['input_files_read']=consumed
    if task.get('workspace_tool'):
        sys.path.insert(0,str(Path(__file__).resolve().parent))
        from workspace_runtime import ARCHIVE,perform_copy
        auth=task['workspace_tool']
        execution=perform_copy(job['workspace'],job['run_id'],auth)
        files=[auth['output']]
        note='已从已审附件复制并核对指定文件。'
        if auth['name']==ARCHIVE:
            note='已将已审正文原样归档为 UTF-8 文本，按审批指纹核对了文件。'
            result['text_source']={k:auth[k] for k in ('source_slot','source_revision','source_sha256')}
        result.update(executor='local-workspace-tool',text=note,files=files,
            artifact_sha256=digest(files),workspace_execution=execution,provenance='local_workspace_tool',acceptance=task['acceptance'])
    elif task.get('delivery_kind')=='business':
        source=task.get('model_source')
        if task.get('business_files'):
            if source or task.get('business_artifact') is not None:raise ValueError('mixed business sources')
            files=verified_files(task['business_files'],payload['own'])
            result.update(text='已核对所提交成品文件的原始字节。',files=files,artifact_sha256=digest(files))
        else:
            raw=task['business_artifact']
            if not isinstance(raw,str) or not raw.strip():raise ValueError('business artifact bytes absent')
            result.update(text=raw,artifact_sha256=hashlib.sha256(raw.encode()).hexdigest())
        result.update(executor='local-verified-model-draft' if source else 'local-verified-manual-artifact',
                      provenance='model_draft' if source else 'human_submitted',acceptance=task['acceptance'])
        if source:
            if source['artifact_sha256']!=result['artifact_sha256']:
                raise ValueError('model draft differs from the recorded response')
            result['model_source']=source
    else:
        result['provenance']='deterministic_check_only'
    if job['predecessor']:
        bundle=job['handoff_bundle']
        c=bundle['card']
        if digest(c)!=bundle['sha256'] or c['prior_run']!=job['predecessor'] or c['delivery_version']!=task['revision']:
            raise ValueError('handoff ownership or digest mismatch')
        if {k:{f:v[f] for f in ('version','sha256')} for k,v in c['approved_inputs'].items()}!=refs:
            raise ValueError('handoff inputs no longer match')
        if (c['checkpoint'] or 0)!=job['checkpoint'] or not c['exit']['event_seq']:
            raise ValueError('handoff checkpoint or exit proof mismatch')
        old=c.get('saved_approved_work')
        if old and digest(old['content'])!=old['sha256']:
            raise ValueError('saved old artifact no longer matches its approval hash')
        result['handoff_sha256']=bundle['sha256']
        result['checkpoint']=job['checkpoint']
        result['saved_approved_sha256']=old['sha256'] if old else None
        result['operator_next']=c['operator_notes']['next']
    report={'version':task['revision'],'work_done':'核对锁定输入字节与版本，写出这次的可复核读取记录。',
            'content_sha256':digest(result)}
    frame={'result':{**result,'board_report':report}}
    if 'change_requirement' in task:
        frame['change_output']=digest([job['run_id'],digest(task['change_requirement']),digest(frame['result'])])
    emit(frame)

if __name__=='__main__':
    j=json.loads(sys.stdin.readline())
    parsed=json.loads(j['text'])
    if isinstance(parsed,dict) and parsed.get('kind')=='approved-output-inputs':
        task,refs=inspect(j)
        frame={'inputs_read':refs}
        if 'change_requirement' in task:
            req=task['change_requirement']
            if req['revision']!=task['revision'] or not req['instruction'].strip():
                raise ValueError('invalid change version or instruction')
            frame['change_read']=digest(req)
        emit(frame)
        produce(j,task,refs)
    else:
        raw=j['text'].encode();lines=j['text'].splitlines()
        emit({'result':{'executor':'local-text-inspection','bytes':len(raw),'lines':len(lines),
                        'sha256':hashlib.sha256(raw).hexdigest()}})
