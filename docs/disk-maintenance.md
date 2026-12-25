# 磁盘配额和清理分析

两项功能都按需执行。安装或升级不会启用文件系统配额、设置用户上限、启动扫描或发送通知。
下列示例中的账号和目录需按机器实际情况替换。源码目录下使用 `./pto-system-doctor`。

## 查看单块盘的配额

```bash
pto-system-doctor disk quota status --mount /data --mount /data/disk2
pto-system-doctor disk quota list --mount /data
pto-system-doctor disk quota list --mount /data --user alice --json
```

- 目前支持 Linux 上独立挂载的 ext4 文件系统。传入准确的挂载点，子目录不可用。
  两块盘的用量和限额独立计算，按文件属主 UID 记账。共享账号或容器代写的文件可能归到其他 UID。
- `status` 读取内核的用户配额状态。显示“未启用”时需要管理员单独规划启用和维护窗口。
  此时 `list`、`set`、`clear` 会报错退出。不会遍历目录补算或将实际用量显示为零。
- 文件系统可以只统计用量。JSON 的 `enabled` 表示用户配额记账已开启，`enforced` 表示是否执行限额。
  如果仅记账或内核无法确认执行状态（`enforced` 为 `false` 或 `null`），仍可读取记录和预览，工具会拒绝写入。
- `list` 读取已有配额记录，默认最多 100 条，可用 `--limit` 调到 4096 条。
  已启用时，用户没有设置上限会显示“不限”。查看其他用户可能需要管理员权限。
- `--json` 输出按挂载点排列的数组，数值用字节表示，零限额代表不限。检查失败返回 1，
  参数错误返回 2。

### 预览单个账号的修改

```bash
pto-system-doctor disk quota set --mount /data --user alice --soft 300GiB --hard 350GiB
pto-system-doctor disk quota clear --mount /data --user alice
```

以上命令只预览。将来确认需要修改时，由管理员以 root 身份在对应命令末尾加 `--apply`。
每次只处理一个挂载点和一个账号，写入后回读验证。回读异常时先用 `list --user` 核实结果。
`clear` 仅解除这个用户的磁盘空间限额，保留 inode 限额和文件系统配额功能。

软限额允许短暂超出，宽限时间由文件系统决定。达到硬限额可能导致作业写入失败。
设置时两个值都必须为正、精确到整 KiB，软限额不得大于硬限额。工具拒绝给 UID 小于 1000
或等于 65534 的账号设置或清除限额，也拒绝把硬限额设到当前用量以下。

## 快速找出清理候选

先选一个有空间压力的目录，默认按占用从大到小列出前 30 组，包括属主、最近活动时间和路径。
用 `--files` 展开具体文件。虚拟环境始终按目录列出。

```bash
pto-system-doctor disk cleanup --preview --root /data/pyptouser --require-mount /data
pto-system-doctor disk cleanup --preview --root /data/disk2/users --require-mount /data/disk2 \
  --exclude-user reserved-user --exclude-path /data/disk2/users/public --files --limit 20
```

不指定 `--root` 时读可选配置里的 `ROOTS`，两者都没有就退出。可以重复传入多个互不包含的
目录，不能指定根目录。扫描不会跨进子挂载点。用 `--require-mount` 指定依赖的挂载点，
缺失时跳过其下的扫描范围并报告未完成，避免把未挂载的空目录当成数据盘。

| 分类 | 识别条件 | 优先级 |
| --- | --- | --- |
| `ascend-log` | Ascend 的 log/run 或 log/debug 中超过 3 天的日志 | 低风险候选 |
| `cmake` | CMakeFiles 下超过 5 天的 .o、.pch、.gch | 低风险候选 |
| `pip`、`npm` | 超过 7 天的 pip HTTP 缓存、npm _cacache | 低风险候选 |
| `cann` | 符合已知命名格式的 CANN 原始 .run 安装包，无时间门槛 | 核对已安装版本和重装来源 |
| `build-output` | build_output 下超过 14 天的特定测试数据和构建文件 | 确认复现需求 |
| `venv` | 含 pyvenv.cfg，整个环境超过 30 天没有观察到新活动 | 确认已停用且可以重建 |
| `duplicate` | 可选校验 frozen/data/in 下超过 14 天的测试输入 | 保留参考副本，确认调用路径 |

以访问、修改、属性变更时间中最晚的为准。文件系统可能不记录每次读取，工具不检查进程打开
的文件，也不验证 CANN 是否安装成功。分组路径只用于定位，统计仅含匹配文件。占用按实际
分配块估算，共享块、仍被打开的文件等会影响实际释放量。处理前请确认用途、运行任务和备份。
工具没有删除命令。

### 控制开销与排除范围

- 默认只读元数据。每次最多检查 50,000 个条目或 30 秒，先到即停。预算由全部目录共享，
  建议将大的目录拆开分别运行。`--max-entries` 最大 500,000，`--timeout` 最大 120 秒。
  最多累计 5,000 组，`--limit` 只控制展示条数。扫描使用互斥锁、nice 19 和空闲 I/O 优先级，
  每 128 个条目检查节流，目标平均每秒最多 2,000 个条目，CPU 使用目标约为单核的 10%。
  这些是主动休眠的节流目标，实际负载会有波动。
- 需要检查重复输入时显式指定 `--hash-mib 64` 等读取预算，最高 1024 MiB。
  只对同设备、同属主、大小相同的候选做 SHA-256 校验，按整个扫描过程平均约 8 MiB/s 节流。
  同一内容保留一个参考路径，仅将其余副本计入待确认容量。
- 默认跳过符号链接、多硬链接文件、TorchAir、Docker、常见模型目录和版本库元数据等。
  `--exclude-user` 排除用户名对应的 UID 及同名目录，也可直接填 UID。
  若机器上无法解析用户名，仅按目录名排除，建议同时提供已核实的 UID。
  `--exclude-path` 排除指定路径，`--exclude-type` 排除表中的分类。
- `--json` 返回 `low_risk_bytes`、`review_bytes`、`category_bytes` 和 `rows` 等。
  返回 0 表示本次范围内扫描完成，1 表示运行或配置错误，2 表示参数错误，3 表示结果不完整。
  达到扫描或校验上限、权限不足等情况会标记 `complete=false`，只统计已检查的候选。
  外层超时保护在 130 秒终止进程，可能返回 124 或 137，无法保证有输出。

### 可选的本机配置

安装后可在工具根目录的 `config/disk-cleanup.conf` 保存范围。源码运行时默认使用
`runtime/config/disk-cleanup.conf`。列表用空格分隔。命令行 `--root` 替换默认范围，
挂载检查和排除项取命令行与配置的并集。安装不会生成此文件。

```ini
ROOTS="/data/pyptouser /data/disk2/users"
REQUIRE_MOUNTS="/data /data/disk2"
EXCLUDE_USERS="reserved-user"
EXCLUDE_PATHS="/data/disk2/docker /data/disk2/shared"
EXCLUDE_TYPES="venv"
```
