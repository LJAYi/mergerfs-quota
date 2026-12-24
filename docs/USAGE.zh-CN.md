# 使用指南

[首页](../README.zh-CN.md) · [English](USAGE.md)

本指南面向 1.0 Beta 的项目目录池（`layout: "project"`）。软件管理已正确配置的项目配额，不自动准备磁盘、迁移文件或发布共享。

## 1. 环境与计费范围

实机操作支持 64 位 Linux x86_64 / aarch64、Python 3.9+，以及具备项目配额功能的 ext4。需要 `findmnt`、`lsattr`、`quotaon`、支持数字项目编号和 CSV 输出的 `repquota` 等工具。动态 `events` 还需要 Linux fanotify 的文件系统标记与 FID 支持。

每个分支必须是独立、可写 ext4 文件系统上同一相对路径的项目目录，例如：

```text
/srv/disk-a/data/ ─┐
/srv/disk-b/data/ ─┼─ mergerfs → /srv/mergerfs/data-pool/
/srv/disk-c/data/ ─┘
```

启用项目配额和 `nodelalloc`，使用项目块硬限，不设置项目块软限或 inode 配额。目录的项目 ID、继承标志及已有文件归属都必须正确。项目子树不能包含嵌套挂载。

`project_id` 与 UID/GID 不同：同一底盘上，所有相同项目 ID 的文件都会计入额度，包括目录之外的文件。程序不会逐个扫描已有文件来证明归属正确。

容量显示依赖分支目录自身的 `statfs` 正确反映项目额度，不能只把整盘根目录加入池后假定它会显示子目录额度。ext4 的相关实现见 [project statfs](https://github.com/torvalds/linux/blob/master/fs/ext4/super.c)。

### 项目边界与权限

启用项目继承后，ext4 可能拒绝把其他项目的文件直接硬链接或重命名到该目录。接入旧数据时应明确采用复制、项目归属调整或经验证的迁移流程；不要假定同一文件系统内 `mv` 一定保持原来的行为。参见 [ext4 link/rename 实现](https://github.com/torvalds/linux/blob/master/fs/ext4/namei.c)。

mergerfs 进程必须从 bounding、effective、permitted 能力集中去掉 `CAP_SYS_RESOURCE`。直接写底盘的管理工具同样应遵守配额，不能通过其他特权入口绕开约束。当前使用全局锁及状态目录，一次只运行一个配额管理器；其他程序不得并行修改该项目硬限。

## 2. mergerfs 配置

当前接入检查要求：

| 设置 | 要求 |
| --- | --- |
| 分支 | 普通 RW 分支，无独立分支参数；通过 UUID 匹配独立 ext4 文件系统 |
| create / mkdir | 二者一致，使用 `mspmfs` 或 `mfs` |
| 容量 | `statfs=full`、`statfs-ignore=none`、`cache.statfs=0` |
| 文件缓存 | `cache.files=off` |
| 导出相关 | `inodecalc=path-hash`、`export-support=true` |
| 空间不足搬移 | `moveonenospc=mfs` 或 `false` |

软件不会替你修改这些选项。`minfreespace` 从实际挂载读取，不是另建一份不可使用的应急储备。选择策略必须经过无合格分支时的边界验证；上游曾修复相关循环问题，见 [#1687](https://github.com/trapexit/mergerfs/pull/1687)。

涉及写入 passthrough 时，请遵循[上游兼容性说明](https://trapexit.github.io/mergerfs/latest/config/passthrough/)；这不是配额管理器新增的冲突，也不要把当前校验视为对所有新选项的兼容认证。

## 3. 配置与只读检查

从[固定示例](../examples/fixed.json)或[动态示例](../examples/project.json)开始，替换项目 ID、UUID、路径和容量。示例不是实盘分配建议。

- `limit`：整个项目池的目标硬限总和。
- `allocation`：`fixed` 或 `dynamic`；省略时为动态。
- 固定模式的分支 `limit`：必须逐盘指定，合计等于总额，满足分配单位对齐及物理空间要求。
- `reserve`：规划和检查时保留的物理余量，不替其他共享实施独占容量保证。
- `directory`：所有底盘上相同的相对目录；`pool` 是合并这些目录的挂载点。

容量采用整数 `KiB`、`MiB`、`GiB`、`TiB`。准备好配置后，以适当权限运行：

```sh
mergerfs-quota status /etc/mergerfs-quota/config.json --json
mergerfs-quota plan /etc/mergerfs-quota/config.json --json
mergerfs-quota check /etc/mergerfs-quota/config.json
```

`check` 正常退出为 0，告警为 3，读取或配置错误为 2。`--client /mnt/data` 可检查本机已挂载的对应 NFS 视图，不会自动创建挂载或连接远程客户端。可选 `check --interval 60` 只读监控，不修复额度。

## 4. 初始化、运行与恢复

`init` 用于各盘尚未设置硬限的新项目，已有池使用 `resize`。两者默认预览，执行必须停写并显式提供 `--execute --offline`。`--offline` 是操作者对独占维护的确认，不会自动停止应用。

固定模式初始化后不需要调额服务；`events`、`sync`、`predict`、`broker` 都拒绝该配置。动态模式使用 `events`：事件到来时合并检查，空闲时默认约 60 秒复核；接近额度时更积极响应。它不定期遍历业务文件，但同底盘其他目录的活动也可能唤醒服务。

部署参考 [events 服务](../deploy/mergerfs-quota-events.service)、[动态导出检查](../deploy/export-dynamic.conf.example)和[固定导出检查](../deploy/export-fixed.conf.example)。这些是需按实际路径调整的模板，不会自动安装：

- 动态导出等待挂载和 events 恢复完成；固定导出不依赖 events，但仍须完成离线恢复及导出前检查。
- 导出 drop-in 用于专用导出单元，不是全局 NFS 服务。切换模式时替换旧模板，保留其他依赖，不能叠加相互矛盾的模板。
- `export-check` 要求管理员提供实际 mergerfs 二进制的认可摘要；摘要匹配不是自动验证上游修复。

先缩额并刷盘，再扩额并刷盘，最后核对状态。调额需要时间，也可能等待同一文件系统上其他业务的脏数据；固定额度保持不变期间没有自动调额成本，人工改额仍有事务与刷盘。

未完成事务保存在 `/var/lib/mergerfs-quota/pending.json`。失败时保留日志，使用原版本、原配置和相应恢复入口；固定模式须继续原来的 `init` 或 `resize`。不要删除日志或手动改额来跳过核验。停止调额服务或卸载软件不会解除 ext4 配额。

切换动态／固定模式前，停止写入和旧调额服务，处理完旧事务，再预览、执行离线改额并检查。配置文件变更不会自动停止已经运行的服务。

## 5. 离线维护

以下均为预览；实际执行须独占目录，停止相关写入、持有文件的业务及调额服务，并提供 `--execute --offline`：

```sh
mergerfs-quota balance /etc/mergerfs-quota/config.json --scope batch --max-moves 10
mergerfs-quota dedup /etc/mergerfs-quota/config.json --scope batch --max-bytes 1GiB
mergerfs-quota remove-path /etc/mergerfs-quota/config.json --branch disk1 --max-scan 5000
```

执行维护工具时也要移除 `CAP_SYS_RESOURCE`，例如通过 `setpriv --bounding-set=-sys_resource` 启动，并保持目录不被其他用户同时修改。

| 命令 | 行为与本工具的限制 |
| --- | --- |
| `balance` | 按项目已用量／硬额度比例均衡，不按整盘占用率；空间不足或路径冲突时跳过 |
| `dedup` | 只处理不同分支同一相对路径的重复普通文件，核对内容与元数据；人为冗余副本也可能被移除 |
| `remove-path` | 迁出项目文件，不保证一次迁空；`--detach-empty` 只摘除核验为空的运行时分支，不自动更新持久化配置或剩余额度 |

默认每轮最多 100 个文件、1 GiB 逻辑数据；可用 `--max-scan`、`--rate` 和 `--scope` 限制操作范围。硬链接、特殊文件、元数据冲突等可能被拒绝；稀疏文件可能展开。已经完成的文件操作不会整批回滚。

## 6. 写入错误与反馈

配额用尽可能在写调用或后续 `fsync` 才报告错误。应用需核对已确认的长度和内容，不能盲目重试追加。反馈时请区分“达到设定总额”“某盘提前满额”和“物理空间不足”。

报告建议附版本、模式、配置、逐盘状态、挂载参数、发生阶段及最小复现，并移除私有信息。通用 mergerfs 文件布局和 NFS 维护行为以[上游文档](https://trapexit.github.io/mergerfs/latest/)为准。
