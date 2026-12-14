# 启停、工作区与排障

[返回快速开始](../README.md) · [备份与恢复](backup-restore.md) · [升级与回退](upgrade-rollback.md)

在解压后含 `studio` 的目录，以原普通用户运行。程序目录与工作区必须彼此独立。用 `sh studio path` 查看默认路径，通常为 `~/.local/share/AgentStudio-Private-R2.3/workspace`，不会自动使用 R2 旧数据。工作区归当前用户所有，权限为 700。若指定过 `--data-dir`，每次检查、启动、查看状态、读日志和停止都须指定同一路径。

## 日常启停

```sh
sh studio path
sh studio status
sh studio logs --lines 15
```

- 启动离线后台：`sh studio start`。默认自动选空闲端口，也可用 `sh studio start --port 18876`。端口被占用时换一个，不要停止其他应用。
- 停止受管后台：`sh studio stop`，再运行 `sh studio status`，确认 `stopped`。没有开机自启，不注册系统服务；重启后需手动启动。
- 后台不可用时，用 `sh studio serve` 在前台离线运行，回到该终端用 Ctrl+C 停止。**status / stop 只管受管后台**，不能证明独立前台已退出。
- 仅允许本机模型：`sh studio serve --local-models`；同时允许本机和外部模型：`sh studio serve --external-models`。启用前核查队列及角色授权；历史请求可能继续派发，外部模型可能传输数据并收费。默认的 `start` 和不带模型开关的 `serve` 暂停模型派发。

## 通过 SSH 私下访问

限已授权、独立可信的主机。工作台只监听本机、没有独立登录认证。不要开放防火墙端口，不要用反向代理转发。

在远端用普通用户运行 `sh studio start --port 18876`。在自己电脑的另一个终端执行（替换用户名和主机名）：

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18876:127.0.0.1:18876 用户名@测试机
```

保持转发终端打开，在自己电脑访问 `http://127.0.0.1:18876/`。端口必须和启动结果一致；如需更换，同时修改远端启动命令、转发两端与浏览器网址，否则浏览器的 Host 可能不匹配。关闭转发不会停止远端工作台。

## 常见问题

- **校验失败**：`verify` 严格核对目录文件集合，包括隐藏文件。请从可信发布页重新下载，解压到全新空目录，保留包内隐藏文件，不要手改清单、额外存文件或直接在带 `.git` 的目录运行。`.gitignore` 不会让校验器忽略文件。
- **权限错误**：确认工作区属于当前普通用户且仅本人可访问。不要用 sudo、开放权限或将主目录本身指定为工作区。
- **看不到原项目**：检查启动账号和实际的 `--data-dir`。不要覆盖或合并原目录。
- **其他报错**：退出码非 0 时先停下。运行 `sh studio` 看命令清单，或查看 `sh studio backup --help`、`sh studio upgrade --help`、`sh studio job --help`。日志只供本机排障。公开[反馈](../.github/ISSUE_TEMPLATE/feedback.md)只写脱敏摘要。
