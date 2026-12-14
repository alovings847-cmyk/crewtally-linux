import argparse,errno,json,os,secrets,threading,time,sys,sqlite3
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
from artifact_store import CHUNK,MAX_FILE
from delivery_export import RestoreReleaseLocked
from workspace_state import Workspace,canon
from startup_checks import check_assets,check_runtime,data_path
ROOT=Path(__file__).resolve().parent
class StartupError(Exception):
 def __init__(self,code,hint):self.code=code;super().__init__(hint)

def one_instance(path,create=True):
 try:f=open(str(path)+'.lock','a+b' if create else 'r+b')
 except OSError as exc:raise StartupError('DATA_LOCK_ACCESS','无法创建数据库锁文件；请选择可写的数据目录。') from exc
 try:
  if sys.platform=='win32':
   import msvcrt
   f.seek(0,2)
   if f.tell()==0 and create:f.write(b'0');f.flush()
   f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
  else:
   import fcntl;fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except OSError as exc:
  f.close()
  if exc.errno in (errno.EAGAIN,errno.EACCES,errno.EDEADLK):
   raise StartupError('DATABASE_IN_USE','同一库已在另一实例使用；关闭该实例或使用独立的数据目录。不要删除锁文件。') from exc
  raise StartupError('DATA_LOCK_FAILED','无法锁定数据库；请使用支持文件锁的本机目录。') from exc
 return f

def choose_database(a):return data_path(a)

def make_workspace(args,db):
 with closing(sqlite3.connect(db)) as c,c:
  c.execute('CREATE TABLE IF NOT EXISTS workbench_mode(enabled INTEGER NOT NULL)')
  row=c.execute('SELECT enabled FROM workbench_mode').fetchone()
  if row and bool(row[0])!=args.exact_slots:raise StartupError('DATABASE_MODE','请以创建此数据库时的入口打开，或使用新数据目录。')
  if not row:
   if args.exact_slots and c.execute("SELECT 1 FROM sqlite_master WHERE name='projects'").fetchone():
    raise StartupError('DATABASE_MODE','这个旧数据库不能由统一入口直接接管；保留原库，指定一个独立数据目录。')
   c.execute('INSERT INTO workbench_mode VALUES(?)',(int(args.exact_slots),))
 if args.exact_slots:
  from exact_slots import ExactWorkspace
  return ExactWorkspace(db,args.test_worker)
 return Workspace(db,args.test_worker)

def main(argv=None, *, ready=None, offline_models=False, access_log=True, managed_schema=False):
 p=argparse.ArgumentParser()
 storage=p.add_mutually_exclusive_group();storage.add_argument('--db');storage.add_argument('--data-dir',type=Path)
 p.add_argument('--port',default=8765,type=int);p.add_argument('--check',action='store_true',help='只检查启动条件，不创建数据库、不接任务');p.set_defaults(test_worker=None);p.add_argument('--exact-slots',action='store_true')
 a=p.parse_args(argv)
 if not 0<=a.port<=65535:p.error('--port 需在 0–65535 内；0 表示自动分配')
 token=secrets.token_urlsafe(32);gate=threading.RLock();done=threading.Event()
 class Handler(BaseHTTPRequestHandler):
  def log_message(self,pattern,*params):
   if access_log:super().log_message(pattern,*params)
  def reply(self,code,body,mime='application/json; charset=utf-8'):
   if not isinstance(body,bytes):body=canon(body).encode()
   self.send_response(code);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Security-Policy',"default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'");self.end_headers();self.wfile.write(body)
  def log_request(self,code='-',size='-'):
   # Paths contain one-time local tickets and user filenames; do not write these to logs.
   self.log_message('"%s %s %s" %s %s',self.command,urlsplit(self.path).path,self.request_version,str(code),str(size))
  def host_ok(self):return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}')
  def do_GET(self):
   if not self.host_ok():return self.reply(403,{'error':'主机不匹配'})
   u=urlsplit(self.path);stat={'/':('ui.html','text/html; charset=utf-8'),'/ui.js':('ui.js','text/javascript; charset=utf-8'),'/ui.css':('ui.css','text/css; charset=utf-8')}
   try:
    if u.path in stat:
     name,mime=stat[u.path];return self.reply(200,(ROOT/name).read_bytes(),mime)
    if u.path=='/api/delivery/download':
     return self.delivery_download(parse_qs(u.query).get('ticket',[''])[0])
    if managed_schema and u.path=='/api/job':
     from delivery_status import snapshot,ID
     import re
     match=re.fullmatch('project_id=('+ID+')',u.query)
     if not match:return self.reply(400,{'error':'只接受单个完整项目编号'})
     with gate:result=snapshot(ws,match[1])
     return self.reply(200,result)
    if u.path!='/api/state':return self.reply(404,{'error':'没有此入口'})
    with gate:s=ws.state(parse_qs(u.query).get('project_id',[None])[0]);s['csrf']=token
    return self.reply(200,s)
   except KeyError:return self.reply(404,{'error':'项目不存在'})
  def do_POST(self):
   u=urlsplit(self.path)
   if u.path not in ('/api/action','/api/attachment/upload','/api/attachment/cancel'):return self.reply(404,{'error':'没有此入口'})
   origin=self.headers.get('Origin');host=self.headers.get('Host');csrf=self.headers.get('X-CSRF-Token','');
   if not self.host_ok() or (origin and origin!='http://'+host) or not secrets.compare_digest(csrf.encode(),token.encode()):return self.reply(403,{'error':'同源校验失败，请刷新'})
   if u.path.startswith('/api/attachment/'):
    if restored:
     self.close_connection=True
     return self.reply(423,{'error':'恢复副本处于安全只读状态；不能上传或改动暂存附件。'})
    return self.attachment(u)
   if self.headers.get_content_type()!='application/json':return self.reply(415,{'error':'需要 JSON'})
   try:
    length=int(self.headers.get('Content-Length','-1'))
    if not 0<length<=65536:return self.reply(413,{'error':'请求过大或长度无效'})
    q=json.loads(self.rfile.read(length));
    if not isinstance(q,dict) or any(k in q and q[k] is not None and not isinstance(q[k],str) for k in ('project_id','entity_id')):raise TypeError()
    if restored and q.get('action') not in ('prepare_delivery_export','preview_project_experience','inspect_local_skill'):
     return self.reply(423,{'error':'恢复副本处于安全只读状态；未启动旧任务或模型。'})
    for receiver in ('receive_supervisor_turn','receive_reallocation','receive_global_dispatch','receive_local_model_probe'):
     receive=getattr(ws,receiver,None)
     s=receive(q) if receive else None
     if s is not None:return self.reply(200,s)
    with gate:s=ws.action(q);s['csrf']=token
    return self.reply(200,s)
   except (json.JSONDecodeError,UnicodeError,TypeError):return self.reply(400,{'error':'请求格式不符'})
   except RestoreReleaseLocked as e:return self.reply(423,{'error':str(e)})
   except KeyError:return self.reply(404,{'error':'无此项目、节点或运行'})
   except (ValueError,sqlite3.IntegrityError) as e:return self.reply(409,{'error':str(e)})
  def attachment(self,u):
   intake=getattr(ws,'attachment_intake',None)
   if intake is None:return self.reply(404,{'error':'未启用本机附件'})
   try:
    args=parse_qs(u.query,keep_blank_values=True,strict_parsing=True,max_num_fields=5)
    if any(len(v)!=1 for v in args.values()):raise ValueError('上传参数重复')
    fields={k:v[0] for k,v in args.items()}
    upload=u.path=='/api/attachment/upload'
    if set(fields)!=({'project','slot','version','batch','name'} if upload else {'project','slot','version','batch'}):
     raise ValueError('上传参数无效')
    key=intake.fields(fields['project'],fields['slot'],int(fields['version']),fields['batch'])
    if not upload:
     intake.cancel(key)
     return self.reply(200,{'cancelled':True})
    if self.headers.get_content_type()!='application/octet-stream':return self.reply(415,{'error':'附件必须为二进制'})
    size=int(self.headers.get('Content-Length','-1'))
    if (self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))!=1
         or not 0<size<=MAX_FILE):return self.reply(413,{'error':'附件大小无效，单件最多 8 MiB'})
    with gate:intake.check(*key[:3])
    self.connection.settimeout(12)
    return self.reply(200,{'file':intake.stage(key,fields['name'],self.rfile,size)})
   except KeyError:return self.reply(404,{'error':'上传不属于这个项目/交付'})
   except (ValueError,TimeoutError) as e:return self.reply(409,{'error':str(e)})
   except (BrokenPipeError,ConnectionResetError):return
   except OSError:return self.reply(507,{'error':'不能写入本机附件，请检查可用空间及目录权限'})
  def delivery_download(self,ticket):
   download=getattr(ws,'take_delivery_download',None)
   if download is None:return self.reply(404,{'error':'没有此入口'})
   try:
    with download(ticket) as (summary,body):
     self.send_response(200);self.send_header('Content-Type','application/octet-stream')
     self.send_header('Content-Disposition','attachment; filename="'+summary['filename']+'"')
     self.send_header('Content-Length',str(summary['bytes']))
     self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer')
     self.send_header('X-Content-Type-Options','nosniff');self.end_headers()
     self.connection.settimeout(12)
     while chunk:=body.read(CHUNK):self.wfile.write(chunk)
   except RestoreReleaseLocked as e:return self.reply(423,{'error':str(e)})
   except (ValueError,KeyError):return self.reply(409,{'error':'下载已过期、状态已变或本机文件缺失；请刷新后重新选择'})
   except (TimeoutError,BrokenPipeError,ConnectionResetError):return
 # Bind before touching disk. A port conflict must not create or migrate a database.
 try:http=ThreadingHTTPServer(('127.0.0.1',a.port),Handler)
 except OSError as exc:
  code='PORT_IN_USE' if exc.errno==errno.EADDRINUSE or getattr(exc,'winerror',None)==10048 else 'PORT_BIND'
  print(f'[{code}] 无法绑定 127.0.0.1:{a.port}；停止占用程序或用 --port 更换端口。',file=sys.stderr)
  return 2
 lock=None;origin_lock=None;ws=None;threads=[];restored=False
 try:
  check_assets(ROOT)
  db=data_path(a,create=False)
  if managed_schema:
   from workspace_upgrade import check_schema,guard_incomplete,initialization_marker,source_guard,stamp
   guard_incomplete(db)
  if a.check:
   if db.with_name(db.name+'.lock').is_file():lock=one_instance(db,create=False)
   status=check_runtime(db,a.exact_slots)
   schema=check_schema(db) if managed_schema else None
   if managed_schema and status=='existing':origin_lock=source_guard(db,create=False)
   print(canon({'status':'ok','workspace':status,'data_directory':str(db.parent),'listener':'127.0.0.1',
       'tested_port':http.server_port,'os':sys.platform,'python':sys.version.split()[0],
       'privileged':os.geteuid()==0 if hasattr(os,'geteuid') else None,
       'database_created':False,'model_contacted':False,'schema_version':schema}),flush=True)
   return 0
  if os.name=='posix':os.umask(0o077)
  db=choose_database(a);lock=one_instance(db)
  restored=check_runtime(db,a.exact_slots)=='restored_inspection'
  schema=check_schema(db) if managed_schema else None
  if managed_schema and not restored:origin_lock=source_guard(db)
  marker=None
  if managed_schema and schema is None:
   marker=initialization_marker(db)
   with marker.open('x',encoding='utf8') as f:
    f.write('工作台的初次数据库初始化未完成。\n');f.flush();os.fsync(f.fileno())
  try:
   ws=make_workspace(a,db)
   ws.restored_inspection_only=restored
   if offline_models:ws.model_dispatch_paused=True
   if marker:
    ws.state()
    stamp(db)
    marker.unlink()
  except (sqlite3.Error,OSError) as exc:
   raise StartupError('DATABASE_OPEN','数据库无法初始化；核对权限和数据库是否完整。已有库先备份，不要覆盖。') from exc
  def tick():
   with gate:(getattr(ws,'tick',None) or ws.sup.tick)()
  def start(fn):
   def loop():
    while not done.wait(.10):fn()
   t=threading.Thread(target=loop,daemon=True);threads.append(t);t.start()
  if ready:ready(http.server_port,restored)
  if not restored:
   scheduled=getattr(ws,'start_background_schedules',None)
   if scheduled:scheduled(gate)
   chat=getattr(ws,'tick_supervisor_chat',None)
   if chat:ws.chat_driven_separately=True;start(chat)
   start(tick)
  print(f'http://127.0.0.1:{http.server_port}/',flush=True)
  http.serve_forever()
 except StartupError as exc:
  print(f'[{exc.code}] {exc}',file=sys.stderr);return 2
 except KeyboardInterrupt:pass
 finally:
  done.set()
  for t in threads:t.join(3)
  http.server_close()
  try:
   if ws:(getattr(ws,'close',None) or ws.sup.close)()
  finally:
   if origin_lock:origin_lock.close()
   if lock:lock.close()
 return 0
if __name__=='__main__':sys.exit(main())
