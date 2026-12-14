# 停机备份与异目录恢复

[返回使用说明](../README.md) · [启停与路径](operations.md) · [升级与回退](upgrade-rollback.md)

**先停写、停服务，再备份。** 快照含完整工作区的私有内容，不可公开或作为成品发送，也不替代独立项目源文件的备份。用独立私有目录妥善保管。整个过程使用同一终端，以普通用户在含 `studio` 的目录执行。任一步失败立刻停下。

## 1. 确认源工作区并停机

先核对并暂停活跃计划，清点排队及在途请求。若有独立前台，在其终端按 Ctrl+C 等待退出。以下示例假定源工作区为当前版本默认路径；如用其他目录，请将 `OLD` 设为实际绝对路径。若从旧版升级，先用旧版正常停机。

```sh
umask 077
OLD=$(sh studio path) && printf '源工作区：%s\n' "$OLD"
```

确认路径正确，再停受管后台，确认状态为 `stopped`。该状态不包含独立前台。

```sh
sh studio stop --data-dir "$OLD" &&
sh studio status --data-dir "$OLD"
```

## 2. 创建并校验快照

备份文件和恢复目录都必须是新路径，不能覆盖旧数据。记下 `SAFE` 输出的绝对路径。

```sh
SAFE=$(mktemp -d "$HOME/studio-backup.XXXXXXXX") &&
printf '备份目录：%s\n' "$SAFE" &&
SNAP="$SAFE/workspace.zip" &&
NEW="$SAFE/review-copy" &&
sh studio backup create --data-dir "$OLD" --output "$SNAP" &&
sh studio backup verify "$SNAP"
```

如果校验旧快照时看到 `requires_upgrade: true`，不要走下面的启用流程；改按[旧版结构迁移](upgrade-rollback.md)恢复为迁移源。

## 3. 恢复到新目录，先只读核对

仅用于数据结构 1。若恢复结果显示 `requires_upgrade: true`，停止操作，把恢复目录当作迁移源，另选全新目标，不能原地启动或启用。

```sh
sh studio backup restore "$SNAP" --target "$NEW"
```

确认无需升级后：

```sh
sh studio check --data-dir "$NEW" &&
sh studio start --data-dir "$NEW"
```

用返回的 `url` **只读**核对项目、交付物和审核决定。不要手删锁、未完成标记或 `.restore-baseline.json`。恢复时会记录六个数据库的指纹。核对期间如文件、审批或结构发生偏移，检查、启动、重新备份和启用会被拦下。此机制用于发现意外改动，不能防范同时能改写基准和数据库的本机人员。

旧版恢复但未启用的副本若缺少基准，或校验失败，保留原目录，换一个全新路径，从已验证的快照重新恢复。

## 4. 核对无误后，显式启用副本

```sh
sh studio stop --data-dir "$NEW" &&
sh studio backup activate --data-dir "$NEW" --confirm-resume &&
sh studio start --data-dir "$NEW"
```

启用只影响**副本**：不重发旧队列，旧计划暂停，外部及需认证的本机模型绑定解除。原库没有这些保护性改动。远端请求是否完成仍须查回执；核对后再按需重新配置和启用。

此后每次启停和检查都带 `--data-dir "$NEW"`，换终端时重新设置 `NEW` 为已记录的副本绝对路径。否则会打开默认工作区。不要同时运行原库和副本；新进度不会自动合并回原库。
