# 版本升级、迁移与回退

[返回使用说明](../README.md) · [备份与恢复](backup-restore.md) · [启停与路径](operations.md)

**先核对，再切换。** 不提供跨目录互斥。先在旧界面核对并暂停活跃计划、清点排队和在途请求、确认原有本机模型接口及凭据引用。正常停止旧后台和独立前台，保留原程序与原数据，在新目录解包 R2.3。不要直接用新版打开原库。回退时也要先核对，旧库启动后可能立即执行未暂停的旧计划。没有核清的历史请求不要重复提交。

## R2、R2.1、R2.2 → R2.3（均为结构 1）

在新程序目录，按[备份与恢复](backup-restore.md)操作，将 `OLD` 指向旧库绝对路径，完成备份、异目录只读核对和明确启用。不要用 `upgrade stage`。只有确认旧实例已退出才启动新副本。

**回退：** 先停新实例并确认完全退出，把新进度备份到另一份新快照并校验。用旧程序的原启动命令指向旧目录。例如，在原 R2 目录运行 `sh 启动工作台.sh --no-browser --port 0 --data-dir "$OLD"`；R2.1 可用 `sh studio start --data-dir "$OLD"`。**副本新增工作不会自动合并回原库。**

## 未标版本的上一代统一版（结构 0 → 1）

只支持完整的对应旧版工作区。先停原程序并独立离线备份。在同一终端设 `OLD` 为旧目录绝对路径，`NEW` 为不存在的新目标。以下命令在 R2.3 程序目录运行，任一步出错就停下。

若只有旧快照：将 `SNAP` 设为快照路径，先运行 `sh studio backup verify "$SNAP"`，确认 `requires_upgrade: true`。选择一个**不存在**的 `OLD` 路径，运行 `sh studio backup restore "$SNAP" --target "$OLD"`。这个恢复目录只作迁移源，不直接启动或启用。已有完整迁移源则跳过此步。

### 1. 生成并只读检查候选

```sh
sh studio upgrade stage --data-dir "$OLD" --target "$NEW" &&
sh studio upgrade status --data-dir "$NEW" &&
sh studio start --data-dir "$NEW"
```

核对项目、交付和审批，确认原库没有再写入。不要移动、删除或修改原库。

### 2. 确定切换后再启用

```sh
sh studio stop --data-dir "$NEW" &&
sh studio upgrade activate --data-dir "$NEW" --confirm-cutover &&
sh studio start --data-dir "$NEW"
```

### 3. 回退或结束回退窗口

- 如需回退，先停止新库并独立保存新进度，再用原版本和原目录启动。原目录保留原位，不要同时运行两个实例。源库变更会让候选失效；回退窗口内旧库一旦改写，已切换的候选将拒绝预检和再次启动。保留两个目录，从当前源库重新演练。
- 只有决定结束回退窗口时，才停止新库并运行 `sh studio upgrade finish --data-dir "$NEW" --confirm-finish`。此命令不删除原库，也不合并数据。
