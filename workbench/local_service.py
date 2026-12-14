"""Explicit single-user Linux process control; no network management port or PID file."""
import argparse
import contextlib
import errno
import json
import os
from pathlib import Path
import select
import signal
import secrets
import stat
import re
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
LOG = ".studio-service.log"
CONTROL = ".studio-background"
EPOCH = re.compile(r"[0-9a-f]{32}")
MAX_LOG = 64 * 1024
WAIT = 16

class ServiceError(Exception):
    pass

class AlreadyRunning(Exception):
    pass

def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ServiceError("数据目录须归当前用户所有，且仅本人可访问（权限 700）。")
    return info.st_dev, info.st_ino

def open_log(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
            info.st_mode & 0o077 or info.st_nlink != 1):
        os.close(fd)
        raise ServiceError("日志路径不安全；请保留该文件检查，不会覆盖它。")
    return fd

class BoundedLog:
    def __init__(self, root):
        self.root = root
        self.pending = b""
        self.lock = threading.RLock()
        self.directory = None

    @property
    def path(self):
        return self.root / LOG

    def attach(self):
        with self.lock:
            self.directory = private_dir(self.root)
            pending, self.pending = self.pending, b""
            self._append(pending)

    def _append(self, raw):
        if private_dir(self.root) != self.directory:
            raise ServiceError("数据目录已更换，保留此前日志。")
        fd = open_log(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND)
        try:
            rotate = os.fstat(fd).st_size + len(raw) > MAX_LOG
            if not rotate:
                os.write(fd, raw)
                return
        finally:
            os.close(fd)
        os.replace(self.path, self.path.with_suffix(".log.1"))
        fd = open_log(self.path, os.O_CREAT | os.O_WRONLY | os.O_EXCL)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)

    def write(self, value):
        raw = value.encode("utf8", errors="backslashreplace")[-MAX_LOG:]
        with self.lock:
            if self.directory is None:
                self.pending = (self.pending + raw)[-MAX_LOG:]
            elif raw:
                # A log write failure must not strand the HTTP service or stop its clean shutdown.
                try:
                    self._append(raw)
                except (OSError, ServiceError):
                    self.pending = (self.pending + raw)[-MAX_LOG:]
        return len(value)

    def flush(self):
        pass

    def initial_output(self):
        # Only static startup diagnostics traverse the anonymous startup pipe.
        return self.pending.decode("utf8", errors="replace").strip()[-3000:]

def read_logs(root, lines):
    if not root.exists():
        return ""
    private_dir(root)
    path = root / LOG
    parts = []
    for file in (path.with_suffix(".log.1"), path):
        try:
            fd = open_log(file, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            size = os.fstat(fd).st_size
            os.lseek(fd, max(0, size-MAX_LOG), os.SEEK_SET)
            parts.append(os.read(fd, MAX_LOG))
        finally:
            os.close(fd)
    return "\n".join(b"".join(parts).decode("utf8", errors="replace").splitlines()[-lines:])

def wire(payload):
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))+"\n").encode("utf8")

def receive(stream, limit):
    data = stream.readline(limit+1)
    if len(data)>limit or not data.endswith(b"\n"):
        raise ServiceError("本机管理响应不完整；请再查 status。")
    return data

def birth(pid):
    """An observation only, used to avoid waiting on a recycled process ID."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]) if fields[0] != "Z" else None
    except (FileNotFoundError, ProcessLookupError):
        return None

def fifo_open(path, mode):
    fd = os.open(path, mode | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ServiceError("停止入口不匹配；没有发送指令。")
    return fd, (info.st_dev, info.st_ino)

class Control:
    def __init__(self, root):
        import fcntl
        self.root = root
        self.directory = private_dir(root)
        self.work = root / CONTROL
        self.control_directory = private_dir(self.work)
        self.fd = open_log(self.work/"owner.lock", os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            if exc.errno in (errno.EACCES,errno.EAGAIN):raise AlreadyRunning from exc
            raise
        self.epoch = secrets.token_hex(16)
        self.pipe = self.work / ("stop-"+self.epoch)
        self.closed = threading.Event()
        self.reader = None
        try:
            for child in self.work.iterdir():
                prefix,_,epoch=child.name.partition("-")
                if prefix not in ("stop","state") or not EPOCH.fullmatch(epoch):continue
                info = child.lstat()
                owned = info.st_uid==os.getuid() and not info.st_mode&0o077
                if owned and ((prefix=="stop" and stat.S_ISFIFO(info.st_mode)) or
                              (prefix=="state" and stat.S_ISREG(info.st_mode))):
                    child.unlink()  # Superseded instance is gone; this process holds the exclusive lock.
            os.mkfifo(self.pipe, 0o600)
            self.reader, inode = fifo_open(self.pipe, os.O_RDWR)
            self.info = {"status":"starting","pid":os.getpid(),"birth":birth(os.getpid()),
                "epoch":self.epoch,"fifo":list(inode),"directory":list(self.directory),
                "data_directory":str(root)}
            self.save()
            self.thread = threading.Thread(target=self.serve, daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def save(self):
        if private_dir(self.root) != self.directory or private_dir(self.work) != self.control_directory:
            raise ServiceError("原数据目录已移动，停止操作未执行。")
        # Never truncate through an existing pathname: publish one fresh atomically replaced record.
        scratch = self.work/("state-"+self.epoch)
        fd = open_log(scratch, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, wire(self.info))
        finally:
            os.close(fd)
        os.replace(scratch,self.work/"state.json")

    def serve(self):
        while not self.closed.is_set():
            if not select.select([self.reader], [], [], .15)[0]:
                continue
            packet = os.read(self.reader, 4096)
            if self.info["status"] != "running" or self.epoch.encode()+b"\n" not in packet.splitlines(keepends=True):
                continue
            self.info["status"] = "stopping"
            try:
                self.save()
            except (OSError, ServiceError):
                self.info["status"] = "running"
                return
            # Only after checking its original private data directory does the program signal itself.
            os.kill(os.getpid(), signal.SIGINT)
            return

    def ready(self, port, readonly):
        self.info.update(status="running",url=f"http://127.0.0.1:{port}/",
                         restored_inspection_only=readonly,models="paused")
        self.save()

    def close(self):
        self.closed.set()
        if hasattr(self,"thread"):self.thread.join(timeout=.4)
        if self.reader is not None:os.close(self.reader)
        try:
            if private_dir(self.root)==self.directory and private_dir(self.work)==self.control_directory:
                for child in (self.pipe,self.work/"state.json", self.work/("state-"+self.epoch)):
                    with contextlib.suppress(FileNotFoundError):
                        child.unlink()
        except (OSError,ServiceError):
            pass
        finally:os.close(self.fd)

def public_view(info):
    return {k:v for k,v in info.items() if k not in ("fifo","directory","birth","epoch")}

def instance(root):
    absent = {"status":"stopped","data_directory":str(root)}
    work = root / CONTROL
    if not work.exists():
        return absent
    directory = private_dir(root)
    private_dir(work)
    try:
        fd = open_log(work/"state.json",os.O_RDONLY)
    except FileNotFoundError:
        return absent
    with os.fdopen(fd,"rb") as rec:
        info = json.loads(receive(rec,4096))
    if (info["data_directory"]!=str(root) or info["directory"]!=list(directory) or
            not isinstance(info["epoch"],str) or not EPOCH.fullmatch(info["epoch"]) or
            type(info["pid"]) is not int or info["pid"]<=1):
        raise ServiceError("后台状态不属于同一数据目录；没有发送指令。")
    # The FIFO's reader anchors this record to a running instance, not just a stale PID or file.
    try:
        pipe, inode = fifo_open(work/("stop-"+info["epoch"]),os.O_WRONLY)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENXIO):
            return absent
        raise
    os.close(pipe)
    if (list(inode)!=info["fifo"] or info["birth"] is None or birth(info["pid"])!=info["birth"]):
        return absent
    return info

def contact(root, verb="status"):
    info = instance(root)
    if verb != "stop" or info["status"] not in ("running","stopping"):
        return public_view(info)
    try:
        fd = os.pidfd_open(info["pid"])
    except ProcessLookupError:
        return {"status":"stopped","data_directory":str(root)}
    try:
        if birth(info["pid"]) != info["birth"]:
            raise ServiceError("原后台进程已变更，没有向新进程发停止指令。请重新查 status。")
        if info["status"] == "running":
            try:
                pipe, inode = fifo_open(root/CONTROL/("stop-"+info["epoch"]),os.O_WRONLY)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT,errno.ENXIO):raise
            else:
                try:
                    if list(inode)!=info["fifo"]:raise ServiceError("停止入口已更新，请重新查 status。")
                    os.write(pipe,info["epoch"].encode()+b"\n")
                finally:
                    os.close(pipe)
        info["status"] = "stopped" if select.select([fd],[],[],WAIT)[0] else "stopping"
        return public_view(info)
    finally:
        os.close(fd)

def daemon(root, port, notice):
    signal.signal(signal.SIGINT, signal.default_int_handler)
    os.umask(0o077)
    os.environ.pop("STUDIO_ENABLE_EXTERNAL_MODELS", None)
    log = BoundedLog(root)
    with os.fdopen(notice, "wb", buffering=0) as announce:
        def report(payload):
            if not announce.closed:
                with contextlib.suppress(BrokenPipeError):
                    announce.write(wire(payload))
                announce.close()
        try:
            control = Control(root)
        except AlreadyRunning:
            report({"status":"already_starting"})
            return 0
        except OSError as exc:
            report({"status":"error","detail":"无法建立本机管理通道："+str(exc)})
            return 2
        except ServiceError as exc:
            report({"status":"error","detail":str(exc)})
            return 2
        try:
            with contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
                try:
                    # When run by the isolated interpreter, only this application directory is added.
                    sys.path.insert(0,str(ROOT))
                    from unified_server import main
                    def on_ready(tcp_port, inspection):
                        log.attach()
                        log.write(f"后台就绪 pid={os.getpid()} port={tcp_port} models=paused inspection={inspection}\n")
                        control.ready(tcp_port, inspection)
                        report(public_view(control.info))
                    result = main(["--data-dir",str(root),"--port",str(port)],
                                  ready=on_ready,offline_models=True,access_log=False)
                    if not announce.closed:
                        report({"status":"error","detail":log.initial_output() or "服务未完成启动；请用 --check 检查。"})
                    if result==0:
                        log.write("服务已正常退出。\n")
                    return result
                except (OSError, ServiceError) as exc:
                    report({"status":"error","detail":str(exc)})
                    return 2
                except Exception as exc:
                    report({"status":"error","detail":"服务未完成启动："+type(exc).__name__+"。可用前台 --check 排查。"})
                    log.write("后台异常退出："+type(exc).__name__+"\n")
                    return 2
        finally:
            control.close()

def launch(root, port):
    if root.exists():
        private_dir(root)
    else:
        old=os.umask(0o077)
        try:root.mkdir(mode=0o700,parents=True,exist_ok=True)
        finally:os.umask(old)
        private_dir(root)
    work=root / CONTROL
    work.mkdir(mode=0o700,exist_ok=True)
    private_dir(work)
    existing = contact(root)
    if existing["status"] not in ("stopped", "starting"):
        return existing | {"already_running":existing["status"]=="running"}
    if existing["status"] == "starting":
        return await_running(root)
    rd, wr = os.pipe()
    try:
        try:
            clean = {name:os.environ[name] for name in ("HOME","LANG","LC_ALL","TZ") if name in os.environ}
            worker = subprocess.Popen([sys.executable,"-I","-B","-X","utf8",str(ROOT/"local_service.py"),
                        str(root),str(port),str(wr)],cwd=ROOT, env=clean,pass_fds=(wr,),start_new_session=True,
                        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        finally:
            os.close(wr)
        if not select.select([rd], [], [], WAIT)[0]:
            return {"status":"starting","detail":"启动仍在进行，请查 status，不要另外启动相同数据目录。"}
        with os.fdopen(rd, "rb", closefd=False) as reader:
            info = json.loads(receive(reader, 16384))
        if info["status"] == "already_starting":
            worker.wait(timeout=3)
            return await_running(root)
        if info["status"] == "error":
            worker.wait(timeout=5)
        return info
    finally:
        os.close(rd)

def await_running(root):
    until = time.monotonic()+WAIT
    first = time.monotonic()
    while time.monotonic()<until:
        current = contact(root)
        if current["status"] == "stopped" and time.monotonic()-first>2:
            return {"status":"error","detail":"另一启动没有成功；请重新运行 start 获得具体原因。"}
        if current["status"] not in ("starting","stopped"):
            return current | {"already_running":current["status"]=="running"}
        time.sleep(.06)
    return current | {"detail":"启动仍在进行，请稍后查 status。"}

def command(argv):
    p = argparse.ArgumentParser(prog="unified_server.py background",
        description="Linux 单用户离线后台。不是开机自启，模型不派发，只监听本机。")
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("start","status","stop","logs"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--data-dir",required=True,type=Path)
        if name == "start":
            cmd.add_argument("--port",default=8765,type=int,choices=range(65536),metavar="0–65535")
        if name == "logs":
            cmd.add_argument("--lines",default=30,type=int,choices=range(1,101),metavar="1–100")
    args = p.parse_args(argv)
    if sys.platform != "linux" or not hasattr(os,"pidfd_open"):
        print("[BACKGROUND_UNSUPPORTED] 当前仅支持具有 pidfd 的 Linux；其他系统使用前台入口。",file=sys.stderr)
        return 2
    if os.geteuid() == 0:
        print("[BACKGROUND_USER_REQUIRED] 后台只能以普通用户启动或管控。",file=sys.stderr)
        return 2
    try:
        if args.action not in ("logs","status"):
            try:os.close(os.pidfd_open(os.getpid()))
            except OSError as exc:
                raise ServiceError("当前 Linux 无可用 pidfd，无法确认安全退出。请改用前台。") from exc
        root = args.data_dir.expanduser().resolve()
        if args.action == "logs":
            print(read_logs(root,args.lines) or "没有此数据目录的后台日志。")
            return 0
        info = launch(root,args.port) if args.action=="start" else contact(root,args.action)
        if args.action=="stop" and info["status"] in ("starting","stopping"):
            info["detail"]="未确认后台已退出。请稍后查看 status；未强杀进程。"
        if args.action=="status" and info["status"]=="stopped":
            info["detail"]="无此目录的受管后台工作台（不代表没有独立前台实例）。"
        print(wire(info).decode("utf8"),end="")
        return 0 if info["status"] in ("running","stopped") and not (args.action=="stop" and info["status"]=="running") else 2
    except (OSError, RuntimeError, ValueError, ServiceError, subprocess.SubprocessError) as exc:
        print(f"[BACKGROUND_CONTROL] {exc}",file=sys.stderr)
        return 2

if __name__ == "__main__":
    sys.exit(daemon(Path(sys.argv[1]),int(sys.argv[2]),int(sys.argv[3])))
