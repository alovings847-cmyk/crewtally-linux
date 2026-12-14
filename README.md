# CrewTally · Linux 工作台 R2.3 RC1

**让 AI 分组干活，让你随时改主意。**

用聊天工具做项目，聊完需求、派完活，进度和成品却散在各个对话里。改一句需求，还得翻记录确认哪组要返工、哪份才是最新版。CrewTally 把这件事分成三级：**秘书**统一接需求、看项目总览，**项目主管**把需求拆成任务、定验收标准，**执行小组**各自做事和交稿。再用一块**任务看板**把负责人、进度、跨组卡点和交付版本放在一起。从总览点进去就能追到具体任务，下面在跑，你也能随时跟主管聊。

- **边做边聊。** 分组在后台跑，你可以继续跟主管沟通，不用等所有任务结束才说下一句。
- **交付能追到具体版本。** 分组交稿、人工审核和下载分开。你能看清哪版已经交了、哪版是你验收通过的；跑完任务不等于成品过关。
- **中断后接得上。** 重开工作台还能看到项目、交稿和审核记录；已经发出的模型请求不会因为应用重启就再发一遍。

当前是 Linux 单人自部署预发布版。已用真实模型走通「主管规划 → 分组出稿 → 审核 → 下载」，并验证应用重启后没有重复发起模型请求。源码可查看，仅授权个人非商业使用。使用条款见 [LICENSE](LICENSE)，实际验收范围见 [RELEASE-STATUS.md](RELEASE-STATUS.md)。

## 主管计划候选

请求计划时，主管应逐项给出可核对标准。已知旧版纯示例验收语无法提交采用；若从旧数据恢复，未采用的占位候选保留历史、关闭采用入口，可重新发消息请求候选。已采用的历史草案不自动改动。结构检查不替代人工检查事实、范围及可执行性；没有自动开工。

## 第一次用（约 2 分钟）

需要 Linux、完整 Python 3.12 或 3.13（含 sqlite3、ssl 和 zlib）。无需联网安装 Python 包，不需 root。后台模式还需要 Linux pidfd、/proc 和本机文件锁。不要在共享盘、同步盘或不可信的多用户主机上运行。没有独立登录认证，**同机能访问端口的程序就能访问工作区**。

从 GitHub 下载本分支源码并解压，进入包含 `studio` 的目录，以普通用户运行。若系统的默认 `python3` 低于 3.12，先在本次 shell 的 PATH 中明确指定 Python 3.12 或 3.13，不用修改系统默认版本。

```sh
umask 077
python3 -I -c 'import sys,sqlite3,ssl,zlib;print(sys.version.split()[0])'
sh studio verify &&
sh studio check &&
sh studio start
```

只从新建空目录解包。任何一步报错都先停下，勿覆盖旧安装。最后一条返回 JSON，复制 `url` 到同机浏览器。启动时显示 `starting` 可再查 `sh studio status`。端口默认用空闲端口；`check` 只是试占并立即释放，实际端口看 `start`。也可 `sh studio start --port 18876` 指定空闲端口。只监听 127.0.0.1，不要对公网开放或用反向代理转发。

**远程私有测试**：在服务器用普通用户启动。在自己电脑另开终端输入 `ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18876:127.0.0.1:18876 用户名@测试机`，再用自己电脑打开 `http://127.0.0.1:18876/`。两侧端口都改成实际相同端口；浏览器的 Host 需要匹配。保持转发终端打开。只在已授权的独立测试机上操作，不需要也不应该对外放行工作台端口。示例不是已连接你的服务器的说明。

## 试用第一项工作

在欢迎页设置搭档名称 → 给搭档留言，写下目标 → 从留言建草案 → 添加分组、交付项与验收条件 → 确认并开工 → 提交业务成品原文 → 查看并审核 → 下载核对副本。建议先用无敏感内容的测试项目。离线时能收件、编辑、执行本地检查和归档，不会自动得出模型回复。本机收件不代表对方已回复，执行完也不代表用户已验收。

## 启停与数据

以下命令均在解压后的 Agent-Studio-R2.3 目录执行。程序目录与数据目录分离。`sh studio path` 输出本账号的默认路径，通常在 `~/.local/share/AgentStudio-Private-R2.3/workspace`，不会自动使用 R2 旧数据。如指定 `--data-dir`，同一套起停、检查都要使用同一路径。工作区归普通用户所有、权限 700。

```sh
sh studio path
sh studio status
sh studio logs --lines 15
sh studio stop
sh studio status
```

看到 stopped 才表示受管后台已停止。没有开机自启，不注册系统服务。系统重启后回到程序目录重新执行 `sh studio start`。若后台不可用，在前台执行 `sh studio serve`，在该终端用 Ctrl+C 正常停止。**status / stop 只针对受管后台**；独立前台请回到启动它的终端处理。端口被占用时换端口，不要停止占用端口的其他应用。

默认前台和后台均暂停模型派发。只有准备好单独的模拟或授权模型环境才在前台使用 `sh studio serve --local-models`（本机兼容接口）或 `sh studio serve --external-models`（本机 + 外部 OpenAI / DeepSeek）。后者可能传输数据并产生费用；不是订阅额度承诺。使用前核对历史队列，开启后排队请求可能继续运行。密钥只放受控环境，页面填写变量名而不是密钥值。不要把密钥写进安装目录或备份。遇到结果或费用未知，先核对原始回执，不要直接重投。真实推理、扣费和远端撤销不在本包验收范围。

## 备份与恢复

**先停止写入、停服务。** 备份含完整工作区的私有内容，不是可公开交付物，也不替代独立项目源文件的备份。请用独立私有目录保管快照。下面使用同一终端，且假定原工作区用默认路径；若不是，请把 OLD 改成数据目录。备份名和恢复目录均须是新的。此示例针对数据结构 1；若校验或恢复已有老快照时提示 `requires_upgrade: true`，请直接按下节从恢复位置演练迁移，不能原地启用。

```sh
umask 077
OLD=$(sh studio path)
SAFE=$(mktemp -d "$HOME/studio-backup.XXXXXXXX")
SNAP="$SAFE/workspace.zip"
NEW="$SAFE/review-copy"
sh studio stop --data-dir "$OLD" &&
sh studio backup create --data-dir "$OLD" --output "$SNAP" &&
sh studio backup verify "$SNAP" &&
sh studio backup restore "$SNAP" --target "$NEW" &&
sh studio check --data-dir "$NEW" &&
sh studio start --data-dir "$NEW"
```

记录 SAFE 的绝对路径（`printf '%s\n' "$SAFE"`）。先按返回的 url **只读**查看项目、交付物与审核决定。不要手动删除锁、未完成标记或 `.restore-baseline.json`。副本的六个数据库在恢复完成时会留下指纹。如果核对期间文件、审批或结构发生偏移，检查、启动、重新备份、启用将被拦下。旧版还原但尚未启用的副本没有这份基准时，请用原快照重新恢复到新路径。它用于发现意外修改，不防能够同时改写基准文件和数据库的本机人员。确认无误才在同一终端执行：

```sh
sh studio stop --data-dir "$NEW" &&
sh studio backup activate --data-dir "$NEW" --confirm-resume &&
sh studio start --data-dir "$NEW"
```

启用后，**副本**不会重发待处理的旧请求；其中的旧计划暂停，外部和需认证的本机模型绑定会解除。原库没有这些保护性改动。核对后再按需重新开启。**之后每次启动、停止都带 `--data-dir "$NEW"`**，否则会打开默认工作区。不要让原库和新库同时工作。校验失败就保留失败目录，换一个全新路径，从已验证的快照重新恢复。

## 版本升级与回退

**先核对再切换。** 同结构升级是人工“停旧 → 启新”，不提供跨目录互斥。先在旧界面核对并暂停活跃计划、清点排队和在途请求、确认原来的本机模型接口及凭据引用。切回时也要先核对，旧库可能在启动后立即执行未暂停的旧计划。没有核清的历史请求不得重复提交。

- **R2 / R2.1 / R2.2 → R2.3（同为结构 1）**：先用旧版正常停机。保留旧程序和旧数据，在新目录解包 R2.3。把上方 OLD 改为旧工作区的绝对路径，用新程序完成备份、异目录只读核对、明确启用的步骤。不要直接用新版打开原库。若要回退：先停新实例并将新进度备份到另一快照，确认新服务完全退出，再用旧版原启动命令指向旧目录。原 R2 示例：在旧程序目录运行 `sh 启动工作台.sh --no-browser --port 0 --data-dir "$OLD"`；R2.1 用其 `sh studio start --data-dir "$OLD"`。**副本新增工作不会自动合并回原库**。
- **未标版本的上一代统一版（结构 0 → 1）**：仅支持完整的对应旧版工作区。如手中只有旧快照：运行 `sh studio backup verify "$SNAP"` 核对，再用 `sh studio backup restore "$SNAP" --target "$OLD"` 解包到一个不存在的路径，作为迁移源；不要直接启动或启用此源目录。先离线独立备份。停止原程序，设置 OLD、NEW 为旧目录和新的空闲路径（目标不得存在），执行下列命令。结构已是 1 时不要使用 stage。

```sh
sh studio upgrade stage --data-dir "$OLD" --target "$NEW" &&
sh studio upgrade status --data-dir "$NEW" &&
sh studio start --data-dir "$NEW"
```

核对只读候选，确认旧库没有再写入。确认切换后才执行：

```sh
sh studio stop --data-dir "$NEW" &&
sh studio upgrade activate --data-dir "$NEW" --confirm-cutover &&
sh studio start --data-dir "$NEW"
```

回退方式仍为先停新库，再用原版本和原目录启动。保留原目录原位；源库变更会让候选失去有效性。在回退窗口内，旧库一旦改写，已切换的候选会拒绝预检和再次启动，请保留两个目录，重新从现有源库演练。只有决定结束回退窗口时才停新库并执行 `sh studio upgrade finish --data-dir "$NEW" --confirm-finish`。不会删除原库，也不会帮你合并数据。

## 排障

`sh studio` 可看命令清单；`sh studio backup --help`、`sh studio upgrade --help`、`sh studio job --help` 查看子命令。退出码非 0 代表需要检查。若程序文件校验失败，重新解包，勿修改清单；若数据权限错误，核对目录所有者，不要给其他用户开放。不要把原始日志、数据库或含个人信息的备份发给他人。
