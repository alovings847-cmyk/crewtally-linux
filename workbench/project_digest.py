"""An explicitly scoped, read-only digest of project records, not a memory extractor."""
from contextlib import closing
import json,time
from exact_slots import digest,delivery_task_id

PROJECT_EVENTS={'project_created':'建立项目','project_started':'确认开工','node_added':'新增分组'}
SLOT_EVENTS={
    'archive_grant_retired':'归档授权失效，转回核对',
    'slot_started':'启动交付','output_approved':'通过验收','draft_returned':'退回改修',
    'change_proposed':'生成改令预览','change_approved':'确认返工','slot_diagnosed':'定位中断原因',
    'slot_handoff':'安排接手','slot_handoff_started':'启动接手','slot_handoff_recovered':'恢复接手记录',
    'slot_dispatch_recovered':'恢复派发记录','draft_model_budget_blocked':'模型额度阻断',
    'draft_plan_edited':'修改开工计划','draft_plan_candidate_adopted':'采纳计划候选',
}
REVIEW={'review','legacy_review','evidence_pending'}
BLOCKED={'waiting','stopped','timed_out','diagnosed','invalid_receipt','failed','draft_returned'}

def event_slice(db,project,source,labels,oldest,now,after):
    table,pid,stamp={'project':('events','pid','at'),'delivery':('slot_events','project','recorded_at')}[source]
    qualified=f" FROM {table} WHERE {pid}=? AND kind IN ({','.join('?' for _ in labels)}) AND {stamp}<=?"
    parms=(project,*labels,now)
    head=db.execute(f'SELECT coalesce(max(seq),0)'+qualified,parms).fetchone()[0]
    window=qualified+f' AND {stamp}>=? AND seq>?'
    count=db.execute('SELECT count(*)'+window,(*parms,oldest,after)).fetchone()[0]
    events=[
        {'source':source,'seq':r['seq'],'at':r['stamp'],'label':labels[r['kind']]}
        for r in db.execute(f'SELECT seq,kind,{stamp} stamp'+window+f' ORDER BY {stamp} DESC,seq DESC LIMIT 8',(*parms,oldest,after))
    ]
    omitted=head>after and bool(db.execute('SELECT 1'+qualified+f' AND {stamp}<? AND seq>? LIMIT 1',
                                        (*parms,oldest,after)).fetchone())
    return head,count,events,omitted

def run_digest(workspace,job):
    with closing(workspace.conn()) as db:
        db.execute('BEGIN')
        # First read establishes the SQLite scope snapshot before the time window is captured.
        options=db.execute('SELECT * FROM background_digest_config WHERE job=?',(job,)).fetchone()
        if not options:raise ValueError('没有汇总配置')
        projects=db.execute('SELECT p.id,p.name,p.status,p.version FROM background_digest_scope s '
                            'JOIN projects p ON p.id=s.project WHERE s.job=? ORDER BY p.name,p.id',(job,)).fetchall()
        if not projects:raise ValueError('汇总没有已选项目')
        prior=db.execute("SELECT report FROM (SELECT report,finished FROM background_occurrences WHERE job=? AND status='completed' "
                         "UNION ALL SELECT report,finished FROM background_manual_runs WHERE job=? AND status='completed') "
                         "ORDER BY finished DESC LIMIT 1",(job,job)).fetchone()
        previous={r['id']:r for r in json.loads(prior[0])['projects']} if prior else {}
        now=time.time();oldest=now-options['lookback_minutes']*60
        result=[]
        for p in projects:
            pid=p['id'];prev=previous.get(pid)
            slots=workspace._slots(db,pid)
            brief=[{'id':s['id'],'title':s['name'],'status':s['status'],'version':s['version'],
                    'dependencies':[slots[d]['name'] for d in s['inputs'] if slots[d]['status']!='approved']}
                   for s in slots.values()]
            review=[v for v in brief if v['status'] in REVIEW] if p['status']!='draft' else []
            blocked=[v for v in brief if v['status'] in BLOCKED] if p['status']!='draft' else []
            # A later attempt can be blocked again at the same revision.
            # Report the run the digest actually saw, not the live one at viewing time.
            for item in blocked+review:
                s=slots[item['id']]
                if s['run'] and (s['attempt']>1 or s['run']['stop_reason']=='dispatch_interrupted'):
                    item.update(task_id=delivery_task_id(s['id'],s['version']),
                                attempt=s['attempt'],run_id=s['run']['id'])
            decisions=([{'source':'project','id':pid,'kind':'确认开工'}] if p['status']=='draft' else [])
            decisions.extend({'source':'reallocation_commands','id':r[0],'kind':'确认返工范围 · '+slots[r[1]]['name']}
                for r in db.execute("SELECT id,slot FROM reallocation_commands WHERE project=? AND state='awaiting_confirmation' ORDER BY id",(pid,)))
            summary=db.execute('SELECT request_id,kind,body FROM board_level4 WHERE project=? ORDER BY rowid DESC LIMIT 1',(pid,)).fetchone()
            published=({'request_id':summary['request_id'],'kind':summary['kind'],
                        'message':json.loads(summary['body']).get('message','')} if summary else None)
            snapshot=digest([p['name'],p['status'],p['version'],brief,decisions,published])
            heads={};events=[];count=0;outside=False
            for source,labels in (('project',PROJECT_EVENTS),('delivery',SLOT_EVENTS)):
                head,n,rows,omitted=event_slice(db,pid,source,labels,oldest,now,(prev or {}).get('heads',{}).get(source,0))
                heads[source]=head;count+=n;events.extend(rows);outside|=bool(prev and omitted)
            result.append(dict(p)|{
                'approved':sum(s['status']=='approved' for s in brief),'total':len(brief),
                'published':published,'blocked':blocked,'review':review,'decisions':decisions,'snapshot_sha256':snapshot,
                'change_state':'first' if not prev else 'changed' if snapshot!=prev['snapshot_sha256'] or heads!=prev['heads'] else 'unchanged',
                'heads':heads,'event_count':count,'events':sorted(events,key=lambda r:(-r['at'],r['source'],-r['seq']))[:8],
                'changes_outside_window':outside,
            })
    return {'kind':'project_digest','captured_at':now,'window_start':oldest,'projects':result,'model_calls':0}
