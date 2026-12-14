"""Desktop candidate with project-defined conversation scopes. Earlier entries unchanged."""
from contextlib import closing
from pathlib import Path
import json
import sys
import time
import exact_slots
import server
from talk_server import TalkWorkspace
from workspace_state import keys, short, version


class GroupWorkspace(TalkWorkspace):
    required_handoff_card=True
    def action(self, request):
        cmd=request.get('action')
        if cmd not in ('add_node','send_note','rename_draft_group','remove_draft_group'):
            return super().action(request)
        pid,e=request.get('project_id'),request.get('entity_id')
        if cmd=='send_note' and e is None:
            return super().action(request)  # Supervisors are available before the plan is confirmed.
        if not pid:
            raise KeyError('缺少项目')
        with closing(self.conn()) as db, db:
            project=db.execute('SELECT status,version FROM projects WHERE id=?',(pid,)).fetchone()
            if project is None:
                raise KeyError('没有此项目')
            if cmd=='add_node' and project['status']!='draft':
                raise ValueError('计划已确认；此入口不会悄悄添加分组')
            if cmd=='send_note':
                if not db.execute('SELECT 1 FROM nodes WHERE id=? AND pid=?',(e,pid)).fetchone():
                    raise KeyError('分组不属于此项目')
                if project['status']!='active':
                    raise ValueError('先确认项目分组与开工；计划分组尚未开放对话')
            if cmd in ('rename_draft_group','remove_draft_group'):
                keys(request,['action','project_id','entity_id','expected_version','payload'])
                payload=request.get('payload',{})
                keys(payload,['title'] if cmd=='rename_draft_group' else [])
                node=db.execute('SELECT id,title FROM nodes WHERE id=? AND pid=?',(e,pid)).fetchone()
                if node is None:
                    raise KeyError('分组不属于此项目')
                if project['status']!='draft':
                    raise ValueError('已确认分组不可在此修改')
                version(request.get('expected_version'),project['version'])
                if cmd=='rename_draft_group':
                    title=short(payload.get('title'),240)
                    db.execute('UPDATE nodes SET title=?,version=version+1 WHERE id=?',(title,e))
                    kind,detail='draft_group_renamed',f'{node["title"]} → {title}'
                else:
                    owned={r['id'] for r in db.execute('SELECT id FROM output_slots WHERE project=? AND node=?',(pid,e))}
                    external=db.execute('SELECT refs FROM output_slots WHERE project=? AND node!=?',(pid,e))
                    node_deps=db.execute('SELECT deps FROM nodes WHERE pid=? AND id!=?',(pid,e))
                    if any(owned.intersection(json.loads(row['refs'])) for row in external) or any(
                        e in json.loads(row['deps']) for row in node_deps):
                        raise ValueError('其它分组仍依赖这里的交付项；请先解除依赖')
                    notes=db.execute('SELECT scope,target FROM talk_notes WHERE project=?',(pid,))
                    if any(r['scope']==e or r['target'] in owned for r in notes):
                        raise ValueError('这个分组已有留言或引用，不能删除；可以更名且保留记录')
                    # Draft slots have no runs or accepted artifacts. Database constraints also fence deletion.
                    db.execute('DELETE FROM output_slots WHERE project=? AND node=?',(pid,e))
                    db.execute('DELETE FROM nodes WHERE id=? AND pid=?',(e,pid))
                    kind,detail='draft_group_removed',node['title']
                db.execute('UPDATE projects SET version=version+1 WHERE id=?',(pid,))
                db.execute('INSERT INTO events(pid,kind,detail,at) VALUES(?,?,?,?)',(pid,kind,detail,time.time()))
        if cmd in ('rename_draft_group','remove_draft_group'):
            return self.state(pid)
        return super().action(request)


if __name__=='__main__':
    server.ROOT=Path(__file__).resolve().parent/'groups'
    # Keep the same authentication, CSRF and opt-in synthetic-provider switch as the prior entry.
    synthetic='--qa-local-provider' in sys.argv
    if synthetic:sys.argv.remove('--qa-local-provider')
    exact_slots.ExactWorkspace=lambda path,worker:GroupWorkspace(path,worker,synthetic=synthetic)
    if '--exact-slots' not in sys.argv:sys.argv.append('--exact-slots')
    server.main()
