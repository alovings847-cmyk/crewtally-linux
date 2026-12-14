"""Memory center: explicit owner scope, provenance and live eligibility gates."""
from contextlib import closing
from datetime import date
import json
import time
from exact_slots import ACTIVE,digest
from workspace_state import canon, keys, short, uid, version

ACTIONS={'record_project_experience','preview_project_experience','adopt_project_experience','revoke_project_experience',
         'revise_project_memory','clear_project_memory','set_project_memory_topic'}
LOCAL='source_project_only'
CROSS='confirmed_cross_project_habit'
RETRO='selected_project_retrospective'
TOPICS={'documents':'文档与资料','media':'影像与设计','software':'软件与自动化','general':'其他通用工作'}

class ProjectExperience:
    def __init__(self,*args):
        super().__init__(*args)
        with closing(self.conn()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_project_experience(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                    kind TEXT NOT NULL CHECK(kind IN ('retrospective','work_style')),
                    body TEXT NOT NULL, evidence TEXT NOT NULL, expires_on TEXT, sha256 TEXT NOT NULL,
                    recorded_at REAL NOT NULL, revoked_at REAL);
                CREATE INDEX IF NOT EXISTS local_experience_project ON local_project_experience(project);
                CREATE TABLE IF NOT EXISTS local_experience_adoptions(
                    project TEXT NOT NULL REFERENCES projects(id), record TEXT NOT NULL REFERENCES local_project_experience(id),
                    next_version INTEGER NOT NULL, snapshot TEXT NOT NULL, adopted_at REAL NOT NULL,
                    PRIMARY KEY(project,record));
                CREATE TABLE IF NOT EXISTS memory_project_topic(
                    project TEXT PRIMARY KEY REFERENCES projects(id), topic TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS memory_excluded_note_spans(
                    note TEXT REFERENCES talk_notes(id), start INTEGER NOT NULL, stop INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    PRIMARY KEY(note,start,stop));
            """)
            columns={r['name'] for r in db.execute('PRAGMA table_info(local_project_experience)')}
            for name,decl in [('scope_tag','TEXT'),('topic','TEXT'),('why','TEXT'),('previous','TEXT'),
                              ('revision','INTEGER NOT NULL DEFAULT 1'),('cleared_at','REAL')]:
                if name not in columns:db.execute('ALTER TABLE local_project_experience ADD COLUMN '+name+' '+decl)
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS local_memory_successor ON local_project_experience(previous)')

    @staticmethod
    def _latest_summary(db,pid):
        return db.execute('SELECT * FROM board_level4 WHERE project=? ORDER BY rowid DESC LIMIT 1',(pid,)).fetchone()

    @staticmethod
    def _source_note(db,pid,note):
        return db.execute('SELECT n.id,n.body,n.at FROM talk_notes n JOIN talk_outbox o ON o.note=n.id '
                          "WHERE n.id=? AND n.project=? AND n.scope IS NULL AND n.purpose='note' "
                          "AND o.call_key=? AND o.status='received' AND o.synthetic_requested=0",
                          (note,pid,'project:'+pid)).fetchone()

    def _closure_evidence(self,db,pid,proj,summary,slot,outcome):
        recent=self._latest_summary(db,pid)
        if proj['status']!='active' or not recent or recent['request_id']!=summary:
            raise ValueError('请先发布并选择本项目当前的结案摘要')
        slots=self._slots(db,pid); selected=slots.get(slot)
        if not selected:
            raise ValueError('须选择本项目实际交付或已结束的异常运行')
        run=selected.get('run')
        evidence={'summary_id':summary,'summary_kind':recent['kind'],'summary_sha256':digest(json.loads(recent['body'])),
                  'slot_id':slot,'slot_title':selected['name'],'version':selected['version'],'run_id':run['id'] if run else None,
                  'outcome':outcome}
        if outcome=='completed' and recent['kind'] in ('completed','verification_completed'):
            verified=[{'slot':s['id'],**s['board_evidence']} for s in slots.values() if s['status']=='approved' and s['board_evidence']]
            live=self._summary_details(db,pid,proj['status'],slots,verified,recent['kind'])
            if (selected['status']!='approved' or not selected['board_evidence'] or
                live['evidence_snapshot_sha256']!=json.loads(recent['body'])['evidence_snapshot_sha256']):
                raise ValueError('结案审批已变更，请重新发布完成摘要')
            evidence['artifact_sha256']=selected['output']['sha256']
        elif outcome=='failed' and recent['kind']=='blocked':
            if (not run or run['state']!='diagnosed' or not run['cause'] or any(
                    s.get('run') and s['run']['state'] in ACTIVE for s in slots.values())):
                raise ValueError('失败复盘须有已退出并完成诊断的运行，且没有任务仍在运行')
            exit_event=next((e for e in reversed(self.sup.events(run['id'])) if e['kind']=='exit_confirmed'),None)
            if not exit_event:raise ValueError('缺少已退出的运行证据')
            evidence.update(exit_event=exit_event['seq'],diagnosis_sha256=digest(run['cause']))
        else:raise ValueError('摘要不是所选结案类型')
        return evidence

    @staticmethod
    def _topic(db,pid):
        row=db.execute('SELECT topic FROM memory_project_topic WHERE project=?',(pid,)).fetchone()
        return row[0] if row else None

    def _memory_style_current(self,db,row,evidence):
        note=self._source_note(db,row['project'],evidence['note_id'])
        if not note or evidence['note_sha256']!=digest(note['body']):return False
        span=evidence.get('note_span',{})
        return not db.execute('SELECT 1 FROM memory_excluded_note_spans WHERE note=? AND (? IS NULL OR (start<? AND ?<stop))',
                       (evidence['note_id'],span.get('start'),span.get('stop'),span.get('start'))).fetchone()

    def _memory_view(self,db,row,source=None):
        evidence=json.loads(row['evidence'])
        scope=row['scope_tag'] or (RETRO if row['kind']=='retrospective' else LOCAL)
        status='available'
        if row['cleared_at'] is not None:status='cleared'
        elif db.execute('SELECT 1 FROM local_project_experience WHERE previous=?',(row['id'],)).fetchone():status='superseded'
        elif row['revoked_at'] is not None:status='revoked'
        elif row['expires_on'] and row['expires_on']<=date.today().isoformat():status='expired'
        elif row['kind']=='work_style':
            if not self._memory_style_current(db,row,evidence):status='stale'
        else:
            proj=source or db.execute('SELECT * FROM projects WHERE id=?',(row['project'],)).fetchone()
            try:current=self._closure_evidence(db,row['project'],proj,evidence['summary_id'],evidence['slot_id'],evidence['outcome'])
            except (ValueError,KeyError):status='stale'
            else:
                if current!=evidence:status='stale'
        return {'id':row['id'],'source_project':row['project'],'kind':'cross_project_habit' if scope==CROSS else row['kind'],
                'scope':scope,'body':json.loads(row['body']),'evidence':evidence,'expires_on':row['expires_on'],
                'sha256':row['sha256'],'recorded_at':row['recorded_at'],'status':status,
                'revision':row['revision'],'previous':row['previous'],'topic':row['topic'],'why':row['why']}

    @staticmethod
    def _eligible(view,topic):
        return view['status']=='available' and (view['scope']==RETRO or (
            view['scope']==CROSS and topic is not None and view['topic']==topic))

    @staticmethod
    def _invalidate_pending(db,ids):
        if ids:
            q=','.join('?' for _ in ids)
            db.execute("UPDATE projects SET version=version+1 WHERE status='draft' AND id IN "
                       '(SELECT project FROM local_experience_adoptions WHERE record IN ('+q+'))',tuple(ids))

    @staticmethod
    def _adoptions(db,pid):
        return [json.loads(r['snapshot']) for r in db.execute(
            'SELECT snapshot FROM local_experience_adoptions WHERE project=? ORDER BY next_version',(pid,))]

    def _view_for_snapshot(self,db,w):
        r=db.execute('SELECT * FROM local_project_experience WHERE id=?',(w['id'],)).fetchone()
        return self._memory_view(db,r) if r else None

    def _plan(self,db,pid,proj):
        plan=super()._plan(db,pid,proj);topic=self._topic(db,pid);extra={}
        context=[]
        for w in self._adoptions(db,pid):
            source=self._view_for_snapshot(db,w)
            if source and self._eligible(source,topic):context.append(w)
        if context:extra['working_context']=context
        if topic:extra['memory_review_topic']=topic
        if extra:
            body=plan['body']|extra
            return {'body':body,'sha256':digest(body)}
        return plan

    def _approve_start_plan(self,db,proj,payload):
        if (self._topic(db,proj['id']) or self._adoptions(db,proj['id'])) and 'plan_sha256' not in payload:
            raise ValueError('先确认包含记忆范围的当前简报指纹')
        return super()._approve_start_plan(db,proj,payload)

    def _center(self,db):
        return [self._memory_view(db,r)|{'source_name':r['source_name']} for r in db.execute(
            'SELECT m.*,p.name AS source_name FROM local_project_experience m JOIN projects p ON p.id=m.project ORDER BY m.rowid DESC')]

    def _recommend(self,db,pid,v,topic):
        if not topic:return []
        prior={r[0] for r in db.execute('SELECT record FROM local_experience_adoptions WHERE project=?',(pid,))}
        out=[]
        for r in db.execute('SELECT m.*,p.name AS source_name FROM local_project_experience m JOIN projects p ON p.id=m.project '
                            'WHERE m.scope_tag=? AND m.topic=? AND m.project!=? AND m.cleared_at IS NULL ORDER BY m.rowid DESC',
                            (CROSS,topic,pid)):
            if r['id'] in prior:continue
            view=self._memory_view(db,r)
            if self._eligible(view,topic):
                out.append(view|{'source_name':r['source_name'],'fingerprint':digest([pid,v,r['project'],r['sha256']]),
                                'match_reason':'此简报选择了「'+TOPICS[topic]+'」，你曾明确确认它适用于同类项目。'})
        return out

    def state(self,pid=None):
        result=super().state(pid);proj=result['project']
        with closing(self.conn()) as db:
            if not proj:
                result['memory_center']=self._center(db)
                return result
            recent=self._latest_summary(db,pid)
            proj['experience_closure']={'id':recent['request_id'],'kind':recent['kind']} if recent else None
            proj['project_experience']=[self._memory_view(db,r) for r in db.execute(
                'SELECT * FROM local_project_experience WHERE project=? ORDER BY rowid',(pid,))]
            topic=self._topic(db,pid)
            proj['memory_topic']=topic
            proj['memory_recommendations']=self._recommend(db,pid,proj['version'],topic) if proj['status']=='draft' else []
            proj['experience_adoptions']=[]
            for w in self._adoptions(db,pid):
                original=self._view_for_snapshot(db,w)
                status=original['status'] if original else 'stale'
                visible=w|{'body':{'cleared':True},'why':None} if status=='cleared' else w
                proj['experience_adoptions'].append(visible|{'current_source_status':status})
        return result

    @staticmethod
    def _expiry(value):
        if value is not None and (not isinstance(value,str) or date.fromisoformat(value).isoformat()!=value):
            raise ValueError('停止推荐日期须选日历日期')
        return value

    def _record(self,db,proj,p,e):
        keys(p,['kind','text','improvement','note','summary','slot','outcome','expires_on','topic','why','confirmed','note_excerpt'])
        kind=p.get('kind')
        if e is not None or kind not in ('retrospective','work_style','cross_project_habit'):raise ValueError('记忆类别无效')
        pid=proj['id'];scope=RETRO if kind=='retrospective' else CROSS if kind=='cross_project_habit' else LOCAL
        topic=p.get('topic');why=None
        if scope==CROSS:
            if not isinstance(topic,str) or topic not in TOPICS or p.get('confirmed') is not True:
                raise ValueError('跨项目习惯需要你确认，并明确同类项目范围')
            why=short(p.get('why'),800)
        elif any(k in p for k in ('topic','why','confirmed')):raise ValueError('项目记录不可悄悄升级成跨项目习惯')
        expires=self._expiry(p.get('expires_on'))
        body={'text':short(p.get('text'),1600)}
        if scope==RETRO:
            if p.get('note') is not None or p.get('note_excerpt') is not None:raise ValueError('项目复盘需要结案证据而非习惯留言')
            evidence=self._closure_evidence(db,pid,proj,p.get('summary'),p.get('slot'),p.get('outcome'))
            body['improvement']=short(p.get('improvement'),1600)
        else:
            if any(k in p for k in ('improvement','summary','slot','outcome')):
                raise ValueError('工作方式只能绑定本项目用户留言')
            note=self._source_note(db,pid,p.get('note'))
            if not note:raise ValueError('必须引用本项目已收件的用户原话')
            evidence={'note_id':note['id'],'note_sha256':digest(note['body']),'note_created':note['at']}
            if p.get('note_excerpt') is not None:
                quoted=short(p.get('note_excerpt'),1000)
                start=note['body'].find(quoted)
                if start<0 or note['body'].find(quoted,start+1)>=0:
                    raise ValueError('引用片段必须在这条原话中完整且只出现一次')
                evidence['note_span']={'start':start,'stop':start+len(quoted),'sha256':digest(quoted)}
            spans=list(db.execute('SELECT start,stop FROM memory_excluded_note_spans WHERE note=?',(note['id'],)))
            span=evidence.get('note_span')
            if spans and (not span or any(r['start']<span['stop'] and span['start']<r['stop'] for r in spans)):
                raise ValueError('这段来源已清除；不能重新从旧片段保存')
        stored='work_style' if scope==CROSS else kind
        packed=canon(evidence)
        if db.execute('SELECT 1 FROM local_project_experience WHERE project=? AND kind=? AND evidence=? AND cleared_at IS NOT NULL',
                      (pid,stored,packed)).fetchone():
            raise ValueError('这条来源的记忆已清除；不能重新从旧来源保存')
        fp=digest({'project':pid,'kind':kind,'scope':scope,'body':body,'evidence':evidence,'expires_on':expires,'topic':topic,'why':why})
        if not db.execute('SELECT 1 FROM local_project_experience WHERE project=? AND sha256=?',(pid,fp)).fetchone():
            rec=uid()
            db.execute('INSERT INTO local_project_experience(id,project,kind,body,evidence,expires_on,sha256,recorded_at,scope_tag,topic,why) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?)',(rec,pid,stored,canon(body),packed,expires,fp,time.time(),scope,topic,why))
            self._event(db,pid,'project_experience_recorded',{'record':rec,'kind':kind,'sha256':fp,'scope':scope})

    def _edit_memory(self,db,action,pid,e,p):
        keys(p,{'clear_project_memory':['sha256','confirmed'],'revoke_project_experience':['sha256'],
                'revise_project_memory':['sha256','text','improvement','why','expires_on']}[action])
        rec=db.execute('SELECT * FROM local_project_experience WHERE id=? AND project=?',(e,pid)).fetchone()
        if not rec:raise KeyError('不是本项目记忆')
        if p.get('sha256')!=rec['sha256']:raise ValueError('记忆指纹已经变化；请刷新')
        if action=='clear_project_memory':
            if p.get('confirmed') is not True:raise ValueError('请明确确认清除这条来源的记忆')
            ids=[r[0] for r in db.execute('SELECT id FROM local_project_experience WHERE project=? AND kind=? '
                'AND evidence=? AND cleared_at IS NULL',(pid,rec['kind'],rec['evidence']))]
            for record in ids:
                db.execute('UPDATE local_project_experience SET body=?,why=NULL,cleared_at=? WHERE id=?',
                           (canon({'cleared':True}),time.time(),record))
            evidence=json.loads(rec['evidence'])
            span=evidence.get('note_span')
            if span:db.execute('INSERT OR IGNORE INTO memory_excluded_note_spans VALUES(?,?,?,?)',
                               (evidence['note_id'],span['start'],span['stop'],span['sha256']))
            self._invalidate_pending(db,ids)
            if ids:self._event(db,pid,'project_memory_cleared',{'records':ids,'old_sha256':rec['sha256']})
        else:
            # action() holds the SQLite write lock: validating only the requested historical
            # row's hash is not enough when another window has created its successor.
            old=self._memory_view(db,rec)
            if old['status']=='superseded':
                raise ValueError('记忆已修订为新版本；请刷新后重新确认')
            if action=='revoke_project_experience':
                if old['status']!='available':
                    raise ValueError('这条记忆已不在推荐中；请刷新后核对状态')
                db.execute('UPDATE local_project_experience SET revoked_at=? WHERE id=?',(time.time(),e))
                self._event(db,pid,'project_experience_revoked',{'record':e,'sha256':rec['sha256']})
                self._invalidate_pending(db,[e])
                return
            if old['status'] not in ('available','expired'):
                raise ValueError('只修订当前未撤回的版本；请刷新后核对状态')
            body={'text':short(p.get('text'),1600)}
            if old['kind']=='retrospective':body['improvement']=short(p.get('improvement'),1600)
            why=short(p.get('why'),800) if old['scope']==CROSS else None
            expires=self._expiry(p.get('expires_on'))
            if (canon(body),expires,why)==(rec['body'],rec['expires_on'],rec['why']):raise ValueError('没有改变记忆内容')
            nxt=uid()
            fp=digest({'previous':e,'previous_sha256':rec['sha256'],'version':rec['revision']+1,'body':body,'why':why,'expires_on':expires})
            db.execute('INSERT INTO local_project_experience(id,project,kind,body,evidence,expires_on,sha256,recorded_at,scope_tag,topic,why,previous,revision) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(nxt,pid,rec['kind'],canon(body),rec['evidence'],expires,fp,time.time(),
                        old['scope'],rec['topic'],why,e,rec['revision']+1))
            self._invalidate_pending(db,[e])
            self._event(db,pid,'project_memory_revised',{'record':nxt,'previous':e,'sha256':fp,'revision':rec['revision']+1})

    def _review_memory(self,db,action,proj,e,v,p):
        pid=proj['id']
        keys(p,['source_project'] if action=='preview_project_experience' else ['source_project','fingerprint'])
        src=p.get('source_project')
        version(v,proj['version'])
        if proj['status']!='draft' or not isinstance(src,str) or not src or src==pid:
            raise ValueError('只能给另一尚未开工的项目查阅明确选择的历史来源')
        source=db.execute('SELECT * FROM projects WHERE id=?',(src,)).fetchone()
        if not source:raise KeyError('不存在该来源项目')
        topic=self._topic(db,pid)
        prior={r[0] for r in db.execute('SELECT record FROM local_experience_adoptions WHERE project=?',(pid,))}
        if action=='preview_project_experience':
            if e is not None:raise ValueError('预览按指定项目取候选')
            preview={'source':src,'name':source['name'],'target':pid,'version':v,'records':[]}
            rows=db.execute("SELECT * FROM local_project_experience WHERE project=? AND kind='retrospective' ORDER BY rowid DESC",(src,))
            for r in rows:
                if r['id'] in prior:continue
                view=self._memory_view(db,r,source)
                if self._eligible(view,topic):
                    preview['records'].append(view|{'fingerprint':digest([pid,v,src,r['sha256']]),
                                                   'match_reason':'你主动选择了这个结案项目作为参考。'})
            return preview
        row=db.execute('SELECT * FROM local_project_experience WHERE project=? AND id=?',(src,e)).fetchone()
        if not row:raise KeyError('不属于选中的来源项目')
        current=self._memory_view(db,row,source)
        if not self._eligible(current,topic) or e in prior or p.get('fingerprint')!=digest([pid,v,src,row['sha256']]):
            raise ValueError('候选已撤回、过期、失效或不属于本简报范围')
        snapshot={k:value for k,value in current.items() if k!='status'}|{'source_name':source['name'],'adopted_in_version':v+1}
        db.execute('INSERT INTO local_experience_adoptions VALUES(?,?,?,?,?)',(pid,e,v+1,canon(snapshot),time.time()))
        db.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,))
        self._event(db,pid,'project_experience_adopted',{'source_project':src,'record':e,'sha256':row['sha256'],'from_version':v,'to_version':v+1})

    def action(self,q):
        action=q.get('action')
        if action not in ACTIONS:return super().action(q)
        keys(q,['action','project_id','entity_id','expected_version','payload'])
        pid,e,v,p=q.get('project_id'),q.get('entity_id'),q.get('expected_version'),q.get('payload',{})
        preview=None
        edits=('revise_project_memory','clear_project_memory','revoke_project_experience')
        with closing(self.conn()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            proj=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            if not proj:raise KeyError('无此项目')
            if action=='record_project_experience':self._record(db,proj,p,e)
            elif action in edits:self._edit_memory(db,action,pid,e,p)
            elif action=='set_project_memory_topic':
                keys(p,['topic'])
                version(v,proj['version']);topic=p.get('topic')
                if proj['status']!='draft' or e is not None or (topic is not None and (not isinstance(topic,str) or topic not in TOPICS)):
                    raise ValueError('只能给尚未开工的简报选择适用类型')
                if topic!=self._topic(db,pid):
                    if topic is None:db.execute('DELETE FROM memory_project_topic WHERE project=?',(pid,))
                    else:db.execute('INSERT INTO memory_project_topic VALUES(?,?) ON CONFLICT(project) DO UPDATE SET topic=excluded.topic',(pid,topic))
                    db.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,))
                    self._event(db,pid,'project_memory_topic_set',{'topic':topic,'from_version':v,'to_version':v+1})
            else:preview=self._review_memory(db,action,proj,e,v,p)
        result=self.state(pid)
        if preview is not None:result['experience_preview']=preview
        if action in (*edits,'record_project_experience'):
            with closing(self.conn()) as db:result['memory_center']=self._center(db)
        return result
