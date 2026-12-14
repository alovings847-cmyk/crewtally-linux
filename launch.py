"""Small Linux launcher for the isolated private candidate. Requires Python 3.12+."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
LABEL = "Agent Studio / Linux · JointR2-R2.3（私有验收版）"


def default_dir():
    root = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not root.is_absolute():
        root = Path.home() / ".local" / "share"
    return root / "AgentStudio-Private-R2.3" / "workspace"


def verify():
    # Checks transfer integrity; a separately trusted ZIP hash is still needed.
    seen = set()
    for line in (HERE / "SHA256SUMS.txt").read_text("utf8").splitlines():
        item = re.fullmatch(r"([a-f0-9]{64})  ([A-Za-z0-9_./-]+)", line)
        if not item:
            raise ValueError("清单格式错误")
        digest, name = item.groups()
        file = HERE / name
        if name in seen or file.resolve() != file or not file.is_relative_to(HERE):
            raise ValueError("清单路径异常：" + name)
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError("文件缺失或内容变化：" + name)
        seen.add(name)
    actual = {f.relative_to(HERE).as_posix() for f in HERE.rglob("*")
              if (f.is_file() or f.is_symlink()) and f != HERE / "SHA256SUMS.txt"
              and not ("__pycache__" in f.parts and f.suffix == ".pyc" and not f.is_symlink())}
    if seen != actual:
        raise ValueError("包内文件与清单不同，请解压到新的空目录")
    return len(seen)


def main(argv):
    if sys.version_info < (3, 12) or sys.platform != "linux":
        raise ValueError("需在 Linux 上使用 Python 3.12 或以上版本")
    if os.geteuid() == 0:
        raise ValueError("请用独立普通用户运行，不要用 sudo 或 root")
    os.umask(0o077)
    os.environ.pop("STUDIO_ENABLE_EXTERNAL_MODELS", None)
    parser = argparse.ArgumentParser(prog="sh studio", description=LABEL,
        epilog="备份、迁移和交付状态可用 sh studio backup|upgrade|job --help 查看子命令。")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("verify", help="校验程序目录完整性")
    sub.add_parser("path", help="显示默认工作区路径，不创建目录")
    for name, desc in (("check", "只读检查端口、程序和工作区"),
                       ("serve", "前台运行，按 Ctrl+C 正常停止"),
                       ("start", "启动离线后台，打印本机端口"),
                       ("status", "查看本工作区的离线后台状态"),
                       ("stop", "停止本工作区的受管后台，不结束其他进程"),
                       ("logs", "查看本工作区的后台日志")):
        cmd = sub.add_parser(name, help=desc, allow_abbrev=False)
        cmd.add_argument("--data-dir", type=Path, default=default_dir(), help="工作区路径，默认用 sh studio path 查看")
        if name in ("check","serve","start"):
            cmd.add_argument("--port", type=int, default=0, help="本机端口，默认 0 自动选空闲端口")
        if name == "logs":
            cmd.add_argument("--lines", type=int, default=30, help="最近 1–100 行")
        if name == "serve":
            group = cmd.add_mutually_exclusive_group()
            group.add_argument("--local-models", action="store_true", help="允许派发至已配置的本机模型，可能产生费用")
            group.add_argument("--external-models", action="store_true", help="同时允许已配置的外部模型，可能传输数据和产生费用")
    for name, desc in (("backup","备份、校验和恢复工作区"),("upgrade","工作区跨版本迁移"),("job","查询或等待交付结果")):
        sub.add_parser(name, help=desc)
    if not argv:
        parser.print_help()
        return 0
    special = argv[0] in ("backup","upgrade","job")
    opts = parser.parse_args(argv[:1] if special else argv)
    if opts.command == "path":
        print(default_dir())
        return 0
    if opts.command == "verify":
        print(f"已核对 {verify()} 个文件：完整。")
        return 0
    # Keep the stop/status path usable even if a static asset is lost.
    if opts.command in ("serve","start","check"):
        verify()
    sys.path.insert(0, str(HERE / "workbench"))
    if opts.command == "job":
        from delivery_status import command
        return command(argv[1:])
    from unified_server import main as execute
    if special:
        exact_flags = {"--confirm-resume","--confirm-cutover","--confirm-finish","--data-dir",
                       "--db","--target","--help","--output"}
        for value in argv[1:]:
            if value.startswith("--") and value.split("=", 1)[0] not in exact_flags:
                raise ValueError("参数需完整拼写，请先查阅对应子命令的 --help")
        return execute(argv)
    root = opts.data_dir.expanduser().resolve()
    if root.is_relative_to(HERE) or HERE.is_relative_to(root):
        raise ValueError("工作区和程序目录必须彼此独立")
    if root.exists() and (root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077):
        raise ValueError("工作区须为当前账号所有且权限为 700；请勿直接指定个人主目录")
    args = ["--data-dir", str(root)]
    if hasattr(opts, "port"):
        if not 0 <= opts.port <= 65535:
            raise ValueError("端口应为 0–65535")
        args += ["--port", str(opts.port)]
    if opts.command in ("start","status","stop","logs"):
        if opts.command == "logs":
            args += ["--lines", str(opts.lines)]
        return execute(["background",opts.command] + args)
    if opts.command == "check":
        return execute(args + ["--check"], offline_models=True)
    if opts.external_models:
        os.environ["STUDIO_ENABLE_EXTERNAL_MODELS"] = "1"
    allowed = opts.local_models or opts.external_models
    mode = "已允许外部及本机模型" if opts.external_models else "已允许本机模型" if allowed else "离线，模型暂停"
    print(f"{LABEL} | {mode}\n数据目录：{root}", file=sys.stderr, flush=True)
    return execute(args, offline_models=not allowed, access_log=False)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError, ImportError, RuntimeError) as error:
        print("启动或管理失败：" + str(error), file=sys.stderr)
        sys.exit(2)
