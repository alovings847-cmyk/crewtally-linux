"""Opt-in, attributable local feedback review. No prompts or model calls."""
from collections import defaultdict
from contextlib import closing
import json,time,unicodedata
from exact_slots import digest
from project_experience import CROSS,LOCAL,TOPICS
from workspace_state import canon,keys,short,uid

REVIEW='requirement_review'
RULE_ACTIONS={'mark_requirement_source','clear_requirement_source','ignore_requirement_candidate','adopt_requirement_candidate'}
TTL=7*86400

def normalized(value):
    return ''.join(x for x in unicodedata.normalize('NFKC',value).casefold()
                   if not x.isspace() and not unicodedata.category(x).startswith('P'))

def accepted_note(db,pid,nid):
    return db.execute("""SELECT n.id,n.project,n.scope,n.body,n.at,n.purpose,p.name project_name
         FROM talk_notes n JOIN projects p ON p.id=n.project
         JOIN talk_outbox o ON o.note=n.id
         LEFT JOIN talk_changes l ON l.note=n.id LEFT JOIN slot_changes c ON c.id=l.change_id
         WHERE n.id=? AND n.project=? AND o.status='received' AND o.synthetic_requested=0
           AND ((n.scope IS NULL AND n.purpose='note' AND o.call_key='project:'||n.project)
                OR (n.purpose='revision' AND c.project=n.project AND c.confirmed=1))""",(nid,pid)).fetchone()

def source_view(db,mark):
    if mark['excluded']:return None
    note=accepted_note(db,mark['project'],mark['note'])
    if not note:return None
    start,stop=mark['start'],mark['stop']
    snippet=note['body'][start:stop]
    if mark['sha256']!=digest(snippet) or mark['whole']!=digest(note['body']):return None
    if db.execute('SELECT 1 FROM memory_excluded_note_spans WHERE note=? AND start<? AND ?<stop',
                  (mark['note'],stop,start)).fetchone():return None
    return {k:mark[k] for k in ('note','project','start','stop','sha256','whole','direction','transient')} | {
            'excerpt':snippet,'at':note['at'],'scope':note['scope'],'kind':note['purpose'],'project_name':note['project_name']}

def scoped_marks(db,job,now):
    opts=db.execute("""SELECT d.lookback_minutes,r.not_before FROM background_digest_config d
                                  JOIN requirement_review_config r ON r.job=d.job WHERE d.job=?""",(job,)).fetchone()
    if not opts:raise ValueError('需求回顾未明确授权')
    oldest=max(now-opts['lookback_minutes']*60,opts['not_before'])
    scope=[r[0] for r in db.execute('SELECT project FROM background_digest_scope WHERE job=? ORDER BY project',(job,))]
    rows=db.execute("""SELECT f.* FROM requirement_feedback f JOIN background_digest_scope s ON s.project=f.project
                       WHERE s.job=? AND f.note_at>=? AND f.note_at<=? AND NOT f.excluded
                       ORDER BY f.note_at DESC,f.note""",(job,oldest,now))
    groups=defaultdict(list);seen=set();single=0
    for r in rows:
        w=source_view(db,r)
        if not w:continue
        if w['transient']:
            single+=1;continue
        dupe=(r['project'],r['canonical_note'])
        if dupe in seen:continue
        seen.add(dupe)
        groups[r['rule']].append((r['label'],w))
    return oldest,scope,groups,single

def describe(label,witnesses):
    yes=[w for w in witnesses if w['direction']=='require']
    no=[w for w in witnesses if w['direction']=='avoid']
    # Opposite rules always require a human decision; never automatically resolve them.
    if yes and no:return label,'conflict',[yes[0],no[0]]
    if len(witnesses)>=2:return label,witnesses[0]['direction'],witnesses[:2]
    return None

def scan_requirements(db,job,now):
    oldest,scope,groups,single=scoped_marks(db,job,now)
    results=[]
    for rule,marks in sorted(groups.items()):
        proposed=describe(marks[0][0],[w for _,w in marks])
        if not proposed:continue
        label,kind,proof=proposed
        anchor=proof[0]['project'];identity=digest([scope,rule,kind])
        refs=[{k:w[k] for k in ('note','project','start','stop','sha256','whole','direction','scope')} for w in proof]
        fp=digest([job,scope,rule,kind,refs])
        db.execute("""INSERT INTO requirement_candidates(id,job,anchor,rule,label,kind,refs,fingerprint,expires)
                      VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       job=excluded.job,anchor=excluded.anchor,label=excluded.label,refs=excluded.refs,fingerprint=excluded.fingerprint
                      WHERE requirement_candidates.state='pending' AND requirement_candidates.expires>?
                        AND requirement_candidates.fingerprint!=excluded.fingerprint""",
                   (identity,job,anchor,rule,label,kind,canon(refs),fp,now+TTL,now))
        results.append(identity)
    return {'kind':REVIEW,'captured_at':now,'window_start':oldest,'project_count':len(scope),'matching_rules':len(results),
            'one_off_excluded':single,'model_calls':0}

class RequirementReview:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requirement_review_config(
                    job TEXT PRIMARY KEY REFERENCES background_jobs(id),not_before INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS requirement_feedback(
                    note TEXT PRIMARY KEY REFERENCES talk_notes(id),project TEXT NOT NULL REFERENCES projects(id),
                    note_at REAL NOT NULL, rule TEXT NOT NULL,label TEXT NOT NULL,direction TEXT NOT NULL,
                    transient INTEGER NOT NULL,start INTEGER NOT NULL,stop INTEGER NOT NULL,sha256 TEXT NOT NULL,whole TEXT NOT NULL,
                    canonical_note TEXT NOT NULL,excluded INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS requirement_feedback_scope ON requirement_feedback(project,note_at);
                CREATE TABLE IF NOT EXISTS requirement_candidates(
                    id TEXT PRIMARY KEY,job TEXT NOT NULL REFERENCES background_jobs(id),
                    anchor TEXT NOT NULL REFERENCES projects(id),rule TEXT NOT NULL,label TEXT NOT NULL,
                    kind TEXT NOT NULL,refs TEXT NOT NULL,fingerprint TEXT NOT NULL,expires REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',record TEXT REFERENCES local_project_experience(id));
            """)

    @staticmethod
    def _live_refs(db,refs):
        outputs=[]
        for ref in refs:
            w=db.execute('SELECT * FROM requirement_feedback WHERE note=? AND project=?',(ref['note'],ref['project'])).fetchone()
            result=source_view(db,w) if w and not w['transient'] else None
            if not result or any(result[k]!=v for k,v in ref.items()):return []
            outputs.append(result)
        return outputs

    def _memory_style_current(self,db,row,ev):
        if 'requirement_sources' in ev:return bool(self._live_refs(db,ev['requirement_sources']))
        return super()._memory_style_current(db,row,ev)

    def _retire_source(self,db,pid,note,mask=False,invalidate=True):
        r=db.execute('SELECT * FROM requirement_feedback WHERE project=? AND note=?',(pid,note)).fetchone()
        if not r:raise KeyError('不是这个项目的回顾来源')
        related=db.execute('SELECT note,start,stop,sha256 FROM requirement_feedback WHERE project=? AND canonical_note=?',
                           (pid,r['canonical_note'])).fetchall()
        ids={n['note'] for n in related}
        db.execute('UPDATE requirement_feedback SET excluded=1 WHERE project=? AND canonical_note=?',(pid,r['canonical_note']))
        affected=[m['id'] for m in db.execute("SELECT id,evidence FROM local_project_experience WHERE kind='work_style' AND cleared_at IS NULL")
                  if any(s['note'] in ids for s in json.loads(m['evidence']).get('requirement_sources',[]))]
        if mask:
            db.executemany('INSERT OR IGNORE INTO memory_excluded_note_spans VALUES(?,?,?,?)',[tuple(z) for z in related])
            db.executemany('UPDATE local_project_experience SET body=?,why=NULL,cleared_at=? WHERE id=?',
                           [(canon({'cleared':True}),time.time(),mid) for mid in affected])
        if invalidate:self._invalidate_pending(db,affected)
        return affected

    def _edit_memory(self,db,action,pid,e,p):
        refs=db.execute('SELECT evidence FROM local_project_experience WHERE id=? AND project=?',(e,pid)).fetchone()
        registered=json.loads(refs[0]).get('requirement_sources',[]) if refs else []
        super()._edit_memory(db,action,pid,e,p)
        if action in ('clear_project_memory','revoke_project_experience'):
            related=set()
            for mark in registered:
                related.update(self._retire_source(db,mark['project'],mark['note'],action=='clear_project_memory',invalidate=False))
            self._invalidate_pending(db,sorted(related-{e}))

    def _save_feedback(self,db,pid,note,p):
        keys(p,['label','excerpt','direction','one_off','corrects','confirmed'])
        if p.get('confirmed') is not True or p.get('direction') not in ('require','avoid') or type(p.get('one_off')) is not bool:
            raise ValueError('明确确认方向和是否仅限本次')
        own=accepted_note(db,pid,note)
        if not own:raise KeyError('需引用本项目已收件的主管原话或已批准的正式改令')
        label=short(p.get('label'),80);rule=normalized(label)
        if not rule:raise ValueError('事项标签不能只含空白或标点')
        quote=short(p.get('excerpt'),500);start=own['body'].find(quote);stop=start+len(quote)
        if start<0 or own['body'].find(quote,start+1)>=0:
            raise ValueError('请输入一段只出现一次的准确原话，不从整段聊天推断')
        if db.execute('SELECT 1 FROM memory_excluded_note_spans WHERE note=? AND start<? AND ?<stop',(note,stop,start)).fetchone():
            raise ValueError('已清除的原文不能重新纳入')
        previous=p.get('corrects')
        if previous is not None and (not isinstance(previous,str) or previous==note or p.get('one_off')):
            raise ValueError('更正必须指向本项目另一条已标记的常规来源')
        parms=(note,pid,own['at'],rule,label,p['direction'],int(p['one_off']),start,stop,digest(quote),digest(own['body']),digest(normalized(own['body'])))
        existing=db.execute('SELECT * FROM requirement_feedback WHERE note=?',(note,)).fetchone()
        if existing:
            if tuple(existing)[:-1]==parms and not existing['excluded']:return
            raise ValueError('原话只可确认一次，已清除内容不能复用；用新的明确更正代替')
        if db.execute('SELECT 1 FROM requirement_feedback WHERE project=? AND canonical_note=? AND excluded',(pid,parms[-1])).fetchone():
            raise ValueError('与已撤回或清除的旧原话相同，不得重新纳入')
        if previous:
            changed=db.execute('SELECT * FROM requirement_feedback WHERE note=? AND project=? AND NOT excluded',(previous,pid)).fetchone()
            if not changed or changed['rule']!=rule or changed['transient'] or changed['note_at']>=own['at']:
                raise ValueError('更正来源须是同项目同事项的较早原话')
            self._retire_source(db,pid,previous)
        db.execute('INSERT INTO requirement_feedback VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)',parms)

    def _candidate_view(self,db,r,now):
        status=r['state'];proof=self._live_refs(db,json.loads(r['refs'])) if status=='pending' and now<r['expires'] else []
        if status=='pending' and now>=r['expires']:status='expired'
        elif status=='pending' and not proof:status='stale'
        scope=[dict(z) for z in db.execute('SELECT p.id,p.name FROM background_digest_scope s JOIN projects p ON p.id=s.project '
                                            'WHERE s.job=? ORDER BY p.name,p.id',(r['job'],))]
        if status=='pending' and r['kind']!='conflict':
            conflict=db.execute("SELECT refs FROM requirement_candidates WHERE job=? AND rule=? AND kind='conflict' AND state='pending' AND expires>?",
                                (r['job'],r['rule'],now)).fetchone()
            if conflict and self._live_refs(db,json.loads(conflict[0])):status='conflicted'
        return {'id':r['id'],'anchor':r['anchor'],'scope':scope,'label':r['label'] if status!='stale' else '已失效的来源',
                'kind':r['kind'],'status':status,
                'expires':r['expires'],'fingerprint':r['fingerprint'],'sources':proof,'record':r['record']}

    def _choose_candidate(self,db,r,action,p):
        keys(p,['fingerprint','confirmed','topic','why'] if action=='adopt_requirement_candidate' else ['fingerprint','confirmed'])
        now=time.time();show=self._candidate_view(db,r,now)
        if p.get('confirmed') is not True or show['status']!='pending' or p.get('fingerprint')!=r['fingerprint']:
            raise ValueError('候选需要明确确认，版本或来源已变化请刷新')
        if action=='ignore_requirement_candidate':
            db.execute("UPDATE requirement_candidates SET state='ignored' WHERE id=?",(r['id'],));return
        if r['kind']=='conflict':raise ValueError('存在冲突，不能保存为习惯；先明确更正对应来源')
        _,_,groups,_=scoped_marks(db,r['job'],now)
        marks=groups.get(r['rule'],[])
        latest=describe(r['label'],[w for _,w in marks]) if marks else None
        if (not latest or latest[1]!=r['kind'] or
            [w['note'] for w in latest[2]]!=[w['note'] for w in show['sources']]):
            raise ValueError('已有新的反例、更正或来源离开时间窗；请重新生成再审核')
        topic=p.get('topic');why=None;scope=LOCAL
        if topic is not None:
            if not isinstance(topic,str) or topic not in TOPICS:raise ValueError('请选择已有的工作类型')
            why=short(p.get('why'),800);scope=CROSS
        elif p.get('why') is not None:raise ValueError('只有跨项目适用时需要注明边界')
        evidence={'requirement_sources':json.loads(r['refs']),'requirement_candidate':r['id']}
        direction='倾向要求' if r['kind']=='require' else '倾向避免'
        body={'text':r['label']+'：'+direction+'。已确认原话：'+ '；'.join('「'+w['excerpt']+'」' for w in show['sources'])}
        fp=digest([r['anchor'],scope,topic,why,evidence,body])
        rec=uid()
        db.execute('INSERT INTO local_project_experience(id,project,kind,body,evidence,sha256,recorded_at,scope_tag,topic,why) '
                   "VALUES(?,?,'work_style',?,?,?,?,?,?,?)",(rec,r['anchor'],canon(body),canon(evidence),fp,now,scope,topic,why))
        db.execute("UPDATE requirement_candidates SET state='adopted',record=? WHERE id=?",(rec,r['id']))
        self._event(db,r['anchor'],'project_experience_recorded',{'record':rec,'kind':'work_style','sha256':fp,'scope':scope})

    def state(self,pid=None):
        x=super().state(pid)
        with closing(self.conn()) as db:
            if pid is not None:
                x['project']['requirement_feedback']={r['note']:{k:r[k] for k in ('label','excluded','direction','transient')}
                    for r in db.execute('SELECT * FROM requirement_feedback WHERE project=?',(pid,))}
            else:
                now=time.time()
                x['requirement_candidates']=self._candidates(db,now)
        return x

    def _candidates(self,db,now):
        return [self._candidate_view(db,r,now)
                for r in db.execute('SELECT * FROM requirement_candidates ORDER BY rowid DESC LIMIT 150')]

    def action(self,q):
        a=q.get('action')
        if a not in RULE_ACTIONS:return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid=q.get('project_id');item=q.get('entity_id');p=q.get('payload',{})
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if a=='mark_requirement_source':self._save_feedback(db,pid,item,p)
            elif a=='clear_requirement_source':
                keys(p,['confirmed'])
                if p.get('confirmed') is not True:raise ValueError('须明确确认清除')
                self._retire_source(db,pid,item,True)
            else:
                r=db.execute('SELECT * FROM requirement_candidates WHERE id=? AND anchor=?',(item,pid)).fetchone()
                if not r:raise KeyError('没有该候选')
                self._choose_candidate(db,r,a,p)
        if a in ('mark_requirement_source','clear_requirement_source'):
            x=self.state(pid)
            with closing(self.conn()) as db:
                return x|{'memory_center':self._center(db),'requirement_candidates':self._candidates(db,time.time())}
        return self.state()
