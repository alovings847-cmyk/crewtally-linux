"""Local reference: approved output slots, not groups, are dependency edges.
Actor strings are supplied by an authenticated caller in a future product.
Only one project per database; graph edits and executor recovery are out of scope here.
"""
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager

OWNER="owner"
PLANNER="planner"
SLOT=re.compile(r"[a-z][a-z0-9_-]{0,31}/[a-z][a-z0-9_-]{0,31}")

class Rejected(ValueError): pass

def must(ok, code):
    if not ok:
        raise Rejected(code)

def encode(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=False)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def validate(graph):
    must(isinstance(graph,dict) and 0<len(graph)<=500,"invalid_manifest")
    graph={k:tuple(v) for k,v in graph.items() if isinstance(k,str) and SLOT.fullmatch(k)
           and isinstance(v,(list,tuple)) and all(isinstance(s,str) for s in v)}
    must(0<len(graph)<=500,"invalid_manifest")
    must(all(len(set(v))==len(v) and set(v)<=graph.keys() for v in graph.values()),"unknown_or_duplicate_dependency")
    remaining=set(graph)
    while remaining:
        ready={k for k in remaining if not (set(graph[k]) & remaining)}
        must(ready,"dependency_cycle")
        remaining-=ready
    return graph

def impact_paths(graph,targets):
    reverse={key:[] for key in graph}
    for slot,deps in graph.items():
        for dep in deps:
            reverse[dep].append(slot)
    reasons={slot:[slot] for slot in sorted(set(targets))}
    pending=list(reasons)
    for slot in pending:
        for consumer in sorted(reverse[slot]):
            if consumer not in reasons:
                reasons[consumer]=reasons[slot]+[consumer]
                pending.append(consumer)
    return reasons

class Workflow:
    def __init__(self,path,manifest):
        self.path=path
        self.graph=validate(manifest)
        must(len(self.graph)==len(manifest),"invalid_manifest")
        self.reverse={k:[] for k in self.graph}
        for k,deps in self.graph.items():
            for d in deps:
                self.reverse[d].append(k)
        with self.tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS project (id INTEGER PRIMARY KEY CHECK(id=1), manifest TEXT NOT NULL, started INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS slot (id TEXT PRIMARY KEY, ver INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS run (id TEXT PRIMARY KEY, slot TEXT NOT NULL, ver INTEGER NOT NULL, actor TEXT NOT NULL, refs TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(slot,ver))")
            db.execute("CREATE TABLE IF NOT EXISTS artifact (slot TEXT NOT NULL, ver INTEGER NOT NULL, hash TEXT NOT NULL, content BLOB NOT NULL, approved INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(slot,ver))")
            db.execute("CREATE TABLE IF NOT EXISTS change_request (id TEXT PRIMARY KEY, request TEXT NOT NULL, preview TEXT NOT NULL, fingerprint TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS event (seq INTEGER PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL)")
            graph_json=encode(self.graph)
            if db.execute("INSERT OR IGNORE INTO project(id,manifest) VALUES(1,?)",(graph_json,)).rowcount:
                db.executemany("INSERT INTO slot VALUES(?,1)",[(s,) for s in sorted(self.graph)])
            must(db.execute("SELECT manifest FROM project").fetchone()[0]==graph_json,"manifest_mismatch")

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.path,timeout=5,isolation_level=None)) as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def event(db, action, **details):
        db.execute("INSERT INTO event(action,payload) VALUES(?,?)",(action,encode(details)))

    @staticmethod
    def ver(db, slot):
        return db.execute("SELECT ver FROM slot WHERE id=?",(slot,)).fetchone()[0]

    @staticmethod
    def who(slot):
        return "agent:"+slot.split("/")[0]

    def start(self,actor):
        must(actor==OWNER,"owner_required")
        with self.tx() as db:
            if db.execute("UPDATE project SET started=1 WHERE id=1 AND started=0").rowcount:
                self.event(db,"started",actor=actor)

    def refs(self,db,slot):
        refs={}
        for dep in self.graph[slot]:
            v=self.ver(db,dep)
            a=db.execute("SELECT hash FROM artifact WHERE slot=? AND ver=? AND approved=1",(dep,v)).fetchone()
            must(a,f"awaiting_approved_input:{dep}@{v}")
            refs[dep]={"version":v,"sha256":a[0]}
        return refs

    def claim(self,slot,actor):
        must(slot in self.graph and self.who(slot)==actor,"actor_outside_slot")
        with self.tx() as db:
            must(db.execute("SELECT started FROM project").fetchone()[0],"not_started")
            version=self.ver(db,slot)
            refs=self.refs(db,slot)
            must(not db.execute("SELECT 1 FROM run WHERE slot=? AND ver=?",(slot,version)).fetchone(),"already_claimed")
            run=uuid.uuid4().hex
            db.execute("INSERT INTO run VALUES(?,?,?,?,?,'active')",(run,slot,version,actor,encode(refs)))
            self.event(db,"claimed",slot=slot,version=version,run=run,refs=refs)
            return run

    def submit(self,run,actor,content):
        must(isinstance(content,bytes) and 0<len(content)<=250_000,"invalid_artifact")
        with self.tx() as db:
            row=db.execute("SELECT * FROM run WHERE id=?",(run,)).fetchone()
            must(row and row["actor"]==actor,"actor_outside_slot")
            slot,ver=row["slot"],row["ver"]
            must(ver==self.ver(db,slot) and row["state"]=="active","stale_run")
            must(encode(self.refs(db,slot))==row["refs"],"stale_input")
            h=digest(content)
            db.execute("INSERT INTO artifact(slot,ver,hash,content) VALUES(?,?,?,?)",(slot,ver,h,content))
            db.execute("UPDATE run SET state='submitted' WHERE id=?",(run,))
            self.event(db,"submitted",slot=slot,version=ver,run=run,sha256=h)
            return h

    def approve_output(self,slot,sha256,actor):
        must(actor==OWNER,"owner_required")
        must(slot in self.graph,"unknown_slot")
        with self.tx() as db:
            v=self.ver(db,slot)
            item=db.execute("SELECT hash,approved FROM artifact WHERE slot=? AND ver=?",(slot,v)).fetchone()
            must(item and item["hash"]==sha256,"approval_does_not_match_current_output")
            if not item["approved"]:
                db.execute("UPDATE artifact SET approved=1 WHERE slot=? AND ver=?",(slot,v))
                self.event(db,"output_approved",slot=slot,version=v,sha256=sha256)

    def impact(self,targets):
        must(isinstance(targets,(list,tuple)) and targets and all(isinstance(x,str) and x in self.graph for x in targets),"unknown_change_target")
        return impact_paths(self.graph,targets)

    def propose(self,request_id,targets,note,actor):
        must(actor in (OWNER,PLANNER),"cannot_propose")
        must(isinstance(request_id,str) and 1<=len(request_id)<=128 and isinstance(note,str) and 0<len(note)<=2000,"invalid_change_request")
        reasons=self.impact(targets)
        request=encode({"targets":sorted(set(targets)),"note":note})
        with self.tx() as db:
            old=db.execute("SELECT * FROM change_request WHERE id=?",(request_id,)).fetchone()
            if old:
                must(old["request"]==request,"request_id_conflict")
                return json.loads(old["preview"]) | {"fingerprint":old["fingerprint"]}
            preview={"request_id":request_id,"request":json.loads(request),
                     "rework":{s:{"from":self.ver(db,s),"because":r} for s,r in sorted(reasons.items())},
                     "keep":sorted(self.graph.keys()-reasons.keys())}
            serialized=encode(preview)
            finger=digest(serialized.encode())
            db.execute("INSERT INTO change_request(id,request,preview,fingerprint) VALUES(?,?,?,?)",(request_id,request,serialized,finger))
            self.event(db,"change_proposed",request_id=request_id,fingerprint=finger)
            return preview|{"fingerprint":finger}

    def approve_change(self,request_id,fingerprint,actor):
        must(actor==OWNER,"owner_required")
        with self.tx() as db:
            row=db.execute("SELECT * FROM change_request WHERE id=?",(request_id,)).fetchone()
            must(row and row["fingerprint"]==fingerprint,"wrong_reviewed_preview")
            plan=json.loads(row["preview"])["rework"]
            result={s:p["from"]+1 for s,p in plan.items()}
            if row["applied"]:
                return result
            for s,p in plan.items():
                must(self.ver(db,s)==p["from"],f"preview_is_stale:{s}")
            for s,v in result.items():
                db.execute("UPDATE slot SET ver=? WHERE id=?",(v,s))
                db.execute("UPDATE run SET state='superseded' WHERE slot=? AND ver<? AND state='active'",(s,v))
            db.execute("UPDATE change_request SET applied=1 WHERE id=?",(request_id,))
            self.event(db,"change_approved",request_id=request_id,fingerprint=fingerprint,versions=result)
            return result

    def snapshot(self):
        with self.tx() as db:
            return {"slots":dict(db.execute("SELECT id,ver FROM slot ORDER BY id").fetchall()),
                    "runs":[dict(r)|{"refs":json.loads(r["refs"])} for r in db.execute("SELECT * FROM run ORDER BY rowid")],
                    "outputs":[dict(r) for r in db.execute("SELECT slot,ver,hash,approved FROM artifact ORDER BY rowid")],
                    "events":[dict(r)|{"payload":json.loads(r["payload"])} for r in db.execute("SELECT * FROM event ORDER BY seq")]}
