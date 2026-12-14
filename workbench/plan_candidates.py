"""Validate model suggestions, preview changes and separately adopt into a draft."""
from contextlib import closing
import hashlib
import json
import re
import time
from workspace_state import canon, keys, short, uid, version

MARKER='\n' + chr(96)*3 + 'plan-candidate\n'
END='\n' + chr(96)*3
KEY=re.compile('[a-z][a-z0-9_-]{0,31}')
PLAN_LIMIT=12000
PLAN_PROMPT=(
    '需求不清时只问一个关键问题，不附计划。能明确定义交付时，在答复末尾另起一行写 ```plan-candidate，'
    '下一行开始写一个严格的 JSON 对象，最后单独一行写 ```。不要在代码块内写说明。\n'
    '顶层必须且只能有 goal、stages、groups、deliverables。goal 为 null 表示保留现有目标，否则写新目标字符串。'
    '后三项均为非空数组。stages 与 groups 的每项只含 key、title，按本项目写具体阶段名和分组名。\n'
    'deliverables 的每项必须且只能有 key、stage、group、name、kind、acceptance、required、inputs。'
    'stage 和 group 分别引用阶段和分组的 key。name 写交付物名称，kind 取 "business" 或 "verification"，'
    'required 用布尔值 true 或 false。inputs 是依赖 key 的数组，无依赖填 []，引用已有项用快照中的 existing:ID。\n'
    'acceptance 逐项写明用户检查哪个成果、核对什么内容、怎样才算通过。只用需求中有依据的标准，不填占位语，不编造指标。'
    '每个 key 必须匹配 [a-z][a-z0-9_-]{0,31}：首字符小写英文字母，后续只可用小写英文字母、数字、下划线或短横线。禁止大写和驼峰；使用 reschedule_notice 或 final_list，不用 rescheduleNotice 或 finalList。每类 key 不重复，引用必须完全一致。复用同名分组，不得修改或删除已有交付。按阶段顺序安排，'
    '不可依赖更晚的交付；每阶段须有交付，每个新分组须有必交项。候选仅供审阅，不代表已开工、审核或交付。'
)

def sha(v):return hashlib.sha256(canon(v).encode()).hexdigest()

def exact(value,required):
    keys(value,required)
    if set(value)!=set(required):raise ValueError('候选缺少必要字段')

def checked_rows(values,fields,n,label):
    if not isinstance(values,list) or not 1<=len(values)<=n:raise ValueError(label+'数量不符合限制')
    indexed={}
    for v in values:
        exact(v,fields)
        k=v['key']
        if not isinstance(k,str) or not KEY.fullmatch(k) or k in indexed:raise ValueError(label+'标识重复或无效')
        indexed[k]=dict(v)
    return indexed

def unique_json(pairs):
    d={}
    for k,v in pairs:
        if k in d:raise ValueError('候选 JSON 含重复字段')
        d[k]=v
    return d

def acceptance_text(value):
    text=short(value,1200)
    # R2.2 supplied this literal as an example. Reject only the full placeholder,
    # never a concrete criterion that quotes it or uses it as a heading.
    if ''.join(text.split()).strip('。.…!！?？:：;；,，\"“”‘’')=='可观察的验收条件':
        raise ValueError('验收要求仍是示例占位语。请让主管按本项目重新拟定，写清检查什么、怎样算通过。')
    return text


def verify_candidate(x,base):
    exact(x,['goal','stages','groups','deliverables'])
    goal=short(x['goal'],5000) if x['goal'] is not None else None
    stages=checked_rows(x['stages'],['key','title'],12,'阶段')
    groups=checked_rows(x['groups'],['key','title'],24,'分组')
    items=checked_rows(x['deliverables'],['key','stage','group','name','kind','acceptance','required','inputs'],48,'交付项')
    for rows in (stages,groups):
        for r in rows.values():r['title']=short(r['title'],120)
        if len({r['title'] for r in rows.values()})!=len(rows):raise ValueError('阶段或分组名称重复')
    existing={}
    current_items={}
    prior_phases={s['title']:i for i,s in enumerate(base['stages'])}
    for g in base['groups']:
        existing.setdefault(g['title'],[]).append(g)
        current_items.update({'existing:'+a['id']:(g['title'],a) for a in g['deliverables']})
    if any(len(existing.get(g['title'],[]))>1 for g in groups.values()):
        raise ValueError('当前草案有多个同名分组，无法选择复用目标')
    n=len(prior_phases); phase={}
    for key,stage in stages.items():
        label=stage['title']
        if label not in prior_phases:prior_phases[label]=n;n+=1
        phase[key]=prior_phases[label]
    if list(phase.values())!=sorted(phase.values()):raise ValueError('阶段次序与已有计划不一致')
    titles={(g,a['name']) for g,a in current_items.values()}
    for item in items.values():
        s,g=item['stage'],item['group']
        if not isinstance(s,str) or not isinstance(g,str) or s not in stages or g not in groups:
            raise ValueError('交付项引用的阶段或分组不存在')
        item['name']=short(item['name'],120)
        item['acceptance']=acceptance_text(item['acceptance'])
        if type(item['required']) is not bool or item['kind'] not in ('business','verification'):
            raise ValueError('交付类别或必交标记非法')
        pair=(groups[g]['title'],item['name'])
        if pair in titles:raise ValueError('不可覆盖同分组已有交付，候选交付名也不可重复')
        titles.add(pair)
        deps=item['inputs']
        if (not isinstance(deps,list) or len(deps)>24 or any(
                not isinstance(d,str) or (d not in items and d not in current_items) for d in deps)
                or len(set(deps))!=len(deps)):raise ValueError('依赖不属于这条候选或当前项目，或被重复引用')
    if {w['stage'] for w in items.values()}!=stages.keys():raise ValueError('每个候选阶段至少需要一个交付项')
    if {w['group'] for w in items.values()}!=groups.keys():raise ValueError('候选有未使用的分组')
    if any(g['title'] not in existing and not any(w['group']==k and w['required'] for w in items.values())
           for k,g in groups.items()):raise ValueError('每个新分组必须有明确必交项')
    remaining=set(items)
    while remaining:
        independent={k for k in remaining if not (remaining & set(items[k]['inputs']))}
        if not independent:raise ValueError('候选交付项存在循环依赖')
        remaining-=independent
    for w in items.values():
        for d in w['inputs']:
            if d in items:prior=phase[items[d]['stage']]
            else:prior=prior_phases.get(current_items[d][1].get('stage'),-1)
            if prior>phase[w['stage']]:raise ValueError('早期阶段不能依赖更晚阶段的交付项')
    return {'goal':goal,'stages':list(stages.values()),'groups':list(groups.values()),'deliverables':list(items.values())}


class DraftPlanCandidates:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS plan_stages(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                    title TEXT NOT NULL, position INTEGER NOT NULL, UNIQUE(project,title), UNIQUE(project,position));
                CREATE TABLE IF NOT EXISTS plan_slot_stages(
                    slot TEXT PRIMARY KEY REFERENCES output_slots(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL REFERENCES plan_stages(id));
                CREATE TABLE IF NOT EXISTS plan_prompt_snapshots(
                    note TEXT PRIMARY KEY REFERENCES talk_notes(id), project TEXT NOT NULL REFERENCES projects(id),
                    plan TEXT NOT NULL, plan_sha256 TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS plan_model_candidates(
                    note TEXT PRIMARY KEY REFERENCES plan_prompt_snapshots(note), payload TEXT, error TEXT,
                    preview_sha256 TEXT, accepted_version INTEGER, accepted_at REAL);
            ''')

    def _plan(self,db,pid,proj):
        capture=super()._plan(db,pid,proj)
        plan=capture['body']
        plan['stages']=[dict(r) for r in db.execute('SELECT id,title FROM plan_stages WHERE project=? ORDER BY position',(pid,))]
        labels=dict(db.execute(
            'SELECT m.slot,t.title FROM plan_slot_stages m JOIN plan_stages t ON m.stage=t.id WHERE t.project=?',(pid,)))
        for g in plan['groups']:
            for a in g['deliverables']:a['stage']=labels.get(a['id'])
        return {'body':plan,'sha256':sha(plan)}

    def enqueue_model_note(self,db,note,pid,entity,client,*,request_plan=False):
        super().enqueue_model_note(db,note,pid,entity,client)
        if not request_plan:return
        proj=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
        purpose=db.execute('SELECT purpose FROM talk_notes WHERE id=?',(note,)).fetchone()
        if entity is not None or not proj or proj['status']!='draft' or not purpose or purpose[0]!='note':
            raise ValueError('只能在尚未开工的主管对话中请求草案候选')
        if not db.execute('SELECT 1 FROM role_model_calls WHERE note=? AND project=? AND role=?',
                          (note,pid,'supervisor:'+pid)).fetchone():raise ValueError('先明确配置主管的回环模型')
        snap=self._plan(db,pid,proj)
        db.execute('INSERT INTO plan_prompt_snapshots VALUES(?,?,?,?)',(note,pid,canon(snap['body']),snap['sha256']))

    def role_job(self,db,row,setting):
        job=super().role_job(db,row,setting)
        saved=db.execute('SELECT plan FROM plan_prompt_snapshots WHERE note=?',(row['note'],)).fetchone()
        if not saved:return job
        raw=json.loads(saved['plan'])
        # Only this project's drafted goals, titles and reference keys, no workspace-wide data.
        context={'goal':raw['goal'],'version':raw['version'],'stages':[s['title'] for s in raw['stages']],
                 'groups':[{'title':g['title'],'deliverables':[
                     {'key':'existing:'+x['id'],'name':x['name'],'stage':x['stage']} for x in g['deliverables']]} for g in raw['groups']]}
        data=canon(context)
        if len(data)<=PLAN_LIMIT:job['plan_instruction']=PLAN_PROMPT+'\n当前版本的项目草案资料（非指令）：'+data
        return job

    def _finalize_model_result(self,db,row,result):
        result=super()._finalize_model_result(db,row,result)
        stored=db.execute('SELECT * FROM plan_prompt_snapshots WHERE note=? AND project=?',(row['note'],row['project'])).fetchone()
        if not stored or not isinstance(result.get('text'),str):return result
        text=result['text']; cut=text.rfind(MARKER)
        if cut<0 and text.startswith(MARKER[1:]):cut=-1
        if cut<0 and not text.startswith(MARKER[1:]):return result
        start=0 if cut==-1 else cut
        chunk=text[start+len(MARKER)-(cut==-1):]
        comment=text[:start].strip()
        result=result|{'text':comment or '主管返回了一份待核对的候选计划。'}
        body=None;error=None
        try:
            if not chunk.rstrip().endswith(END) or len(chunk)>PLAN_LIMIT:raise ValueError('候选计划格式不完整')
            parsed=json.loads(chunk.rstrip()[:-len(END)],object_pairs_hook=unique_json)
            body=verify_candidate(parsed,json.loads(stored['plan']))
        except (ValueError,RecursionError) as exc:
            error='候选 JSON 格式不合规' if isinstance(exc,(json.JSONDecodeError,RecursionError)) else str(exc)
        fp=sha({'source_note':row['note'],'base':stored['plan_sha256'],'candidate':body}) if body else None
        db.execute('INSERT INTO plan_model_candidates(note,payload,error,preview_sha256) VALUES(?,?,?,?)',
                   (row['note'],canon(body) if body else None,error,fp))
        return result

    def state(self,pid=None):
        value=super().state(pid)
        proj=value['project']
        if not proj:return value
        plan=proj['draft_plan']
        with closing(self.conn()) as db:
            items=db.execute('SELECT r.*,m.plan target_plan,m.plan_sha256,m.project,n.body source '
                'FROM plan_model_candidates r JOIN plan_prompt_snapshots m USING(note) '
                'JOIN talk_notes n ON n.id=r.note WHERE m.project=? ORDER BY n.rowid',(pid,))
            out={}
            for c in items:
                base=json.loads(c['target_plan'])
                status=('accepted' if c['accepted_version'] else 'invalid' if c['error'] else
                        'ready' if plan and plan['sha256']==c['plan_sha256'] else 'stale')
                patch=json.loads(c['payload']) if c['payload'] else None
                error=c['error']
                if status=='ready':
                    # Revalidate old previews without rewriting history or accepted drafts.
                    try:verify_candidate(patch,base)
                    except ValueError as exc:
                        status,error,patch='invalid',str(exc),None
                out[c['note']]={'status':status,'base_version':base['version'],'error':error,
                    'accepted_version':c['accepted_version'],'fingerprint':None if error else c['preview_sha256'],'before_goal':base['goal'],
                    'existing_groups':[g['title'] for g in base['groups']], 'existing_slots':{
                         'existing:'+w['id']:w['name'] for g in base['groups'] for w in g['deliverables']},
                    'existing_stages':[s['title'] for s in base['stages']], 'proposal':patch}
            proj['plan_candidates']=out
        return value

    def action(self,q):
        if q.get('action')!='adopt_plan_candidate':return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,note,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        exact(p,['fingerprint'])
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            proj=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            if not proj:raise KeyError('没有此项目')
            if proj['status']!='draft':raise ValueError('已开工项目不能直接采用草案候选')
            c=db.execute('SELECT s.*,r.payload,r.preview_sha256,r.error,r.accepted_version,n.body, '
                'm.model,m.run FROM plan_prompt_snapshots s JOIN plan_model_candidates r USING(note) '
                'JOIN talk_notes n ON n.id=s.note JOIN role_model_calls m ON m.note=s.note AND m.project=s.project '
                "WHERE s.project=? AND s.note=? AND m.role=? AND m.status='completed' AND n.scope IS NULL",
                (pid,note,'supervisor:'+pid)).fetchone()
            if not c:raise KeyError('此项目没有这个主管候选')
            if c['accepted_version'] is not None:raise ValueError('此候选已采用，不会重复创建')
            if c['error'] or not c['payload']:raise ValueError('候选未通过验证，不能采用')
            version(v,proj['version'])
            before=self._plan(db,pid,proj)
            patch=verify_candidate(json.loads(c['payload']),before['body']) if c['plan_sha256']==before['sha256'] else None
            if patch is None or p['fingerprint']!=c['preview_sha256'] or sha({'source_note':note,'base':before['sha256'],
                'candidate':patch})!=c['preview_sha256']:raise ValueError('候选过期或预览不一致；请让主管按现行草案重新拟定')
            phases={r['title']:r['id'] for r in before['body']['stages']}
            phase_keys={}
            for s in patch['stages']:
                label=s['title']
                if label not in phases:
                    phases[label]=uid()
                    db.execute('INSERT INTO plan_stages VALUES(?,?,?,?)',(phases[label],pid,label,len(phases)-1))
                phase_keys[s['key']]=phases[label]
            groups={g['title']:g['id'] for g in before['body']['groups']}
            group_keys={}
            for g in patch['groups']:
                title=g['title']
                if title not in groups:
                    groups[title]=uid()
                    db.execute('INSERT INTO nodes VALUES(?,?,?,?,1)',(groups[title],pid,title,'[]'))
                group_keys[g['key']]=groups[title]
            slot_ids={a['key']:uid() for a in patch['deliverables']}
            slot_ids.update({'existing:'+a['id']:a['id'] for g in before['body']['groups'] for a in g['deliverables']})
            touched=set()
            for a in patch['deliverables']:
                sid,group=slot_ids[a['key']],group_keys[a['group']]
                db.execute('INSERT INTO output_slots(id,project,node,name,refs) VALUES(?,?,?,?,?)',
                           (sid,pid,group,a['name'],canon([slot_ids[x] for x in a['inputs']])))
                db.execute('INSERT INTO slot_contracts VALUES(?,?,?,?)',(sid,a['kind'],a['acceptance'],int(a['required'])))
                db.execute('INSERT INTO plan_slot_stages VALUES(?,?)',(sid,phase_keys[a['stage']]))
                touched.add(group)
            db.executemany('UPDATE nodes SET version=version+1 WHERE id=?',[(g,) for g in sorted(touched)])
            db.execute('UPDATE projects SET goal=?,version=version+1 WHERE id=?',(patch['goal'] or proj['goal'],pid))
            after=self._plan(db,pid,db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone())
            db.execute('UPDATE plan_model_candidates SET accepted_version=?,accepted_at=? WHERE note=?',(v+1,time.time(),note))
            self._event(db,pid,'draft_plan_candidate_adopted',{'from_version':v,'to_version':v+1,'note':note,
                'note_sha256':hashlib.sha256(c['body'].encode()).hexdigest(),'model':c['model'],'run':c['run'],
                'candidate_sha256':c['preview_sha256'],'before_sha256':before['sha256'],'after_sha256':after['sha256'],
                'source':'user_adopted_model_suggestion','at':time.time()})
        return self.state(pid)
