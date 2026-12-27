# 发布和恢复

继续使用本项目原来的部署命令及参数。部署入口、ops 目录下的验收与恢复工具需同版更新。以下命令在生产源码根目录执行，前两条用于查询，后两条会改变运行状态，须先取得对应操作授权。

```sh
python3 -IB ops/recovery.py inventory
python3 -IB ops/recovery.py check
python3 -IB ops/recovery.py rollback TRANSACTION_ID
python3 -IB ops/recovery.py recover TRANSACTION_ID
```

- inventory 列出已登记的历史入口及本机恢复批次。check 验证在线服务和已有恢复材料。没有本工具生成的上一版时只核验当前版本，不会把任意历史目录认作可回退版本。
- rollback 用上一成功批次的 ID 恢复该次切换前的应用；recover 用未决批次 ID 处理异常中断。未决批次不得跳过检查或手工冒充成功。先核对当前版本、待恢复内容、依赖链接、可用空间和数据库兼容性。手动回退失败时尝试恢复现场。停电、强制杀进程、外部依赖丢失或服务启动失败可能需要人工处理。
- 运行材料和项目独占状态保存在服务器私有目录 /var/lib/hongrun-recovery-v5/timehacker/，仅管理员可访问。保留当前应用依赖的源目录、模型树、私有配置和数据库备份。快照可能包含项目运行配置，不得上传或公开。外部链接按目标校验，不能只留链接或将私有文件复制到公开目录。
- 公开验收成功才允许清理已登记的历史构建或缓存。版本式发布保护最近三个不同的已登记验收版本、直接前版及已识别的依赖，快照式项目保留最近一次成功发布前的恢复材料。失败、未完成或外部链接不明时先检查，勿自行删除。RELEASE_RETENTION=off 和 dry-run 仍执行应用发布，不能用于只读巡检。
- 回退应用不反向执行数据库迁移或更改签名密钥。已有服务的跨版本数据库兼容性须单独核实。定时任务只恢复本项目管理的区段。不得用整机 crontab 或 PM2 全局快照覆盖其他项目。

TimeHacker 的恢复只允许用受核验的本次备份恢复目录数据。人工操作须确认目录范围并显式追加 --restore-catalog，不能覆盖玩家记录或回退整个数据库。

## 仅发布计时显示构建产物

此入口只接受审核过的界面提交，具体文件见 `ops/build_ui.py` 的 DISPLAY。允许伴随不参与构建的部署工具差异。提交须是已登记线上来源的后代。首次来源由旧构建 ID 和对应的备份记录共同限定，后续使用已验收的回执。先审查差异，确认计时、接口、环境、数据库与依赖契约不变。文件范围检查不能替代代码审查。

必须使用包含本节对应工具的新版 deploy.sh。旧脚本会忽略参数并执行完整部署。先用静态检查确认存在分支，再核对部署包与经审查提交的哈希。服务器源码库需要有目标提交对象，可用 git bundle verify 和 git bundle unbundle 导入，无需切换分支。命令在新版工具根目录执行，使用当前服务 Node 和 pnpm 的 PATH。

```bash
grep -q 'exec python3 -IB "$hr_ops/build_only.py"' deploy.sh || exit 1
# SHA 为实际构建的完整 40 位提交 ID
./deploy.sh --build-only prepare "$SHA"
python3 -IB ops/test_build_only.py --drill "$SHA"
./deploy.sh --build-only preview "$SHA"
./deploy.sh --build-only publish "$SHA"
./deploy.sh --build-only check "$SHA"
```

- prepare 在 Linux 独立目录中按锁文件安装，禁用安装脚本。测试和构建在无外网的网络命名空间内低优先级运行，使用合成数据库地址和线上两个公开开关。构建前要求至少 5500 MiB 空闲，切换前要求 3200 MiB。比较运行入口、Next 配置、依赖文件及链接，保留旧静态文件。任何冲突均停止。
- drill 使用两个隔离副本和本机 31979 端口实际启动新旧版本。模拟的是进程管理器，目录交换、HTTP 读取、失败恢复和手动回退均实际执行。
- preview 仅监听 127.0.0.1:31978，可用 SSH 本地端口转发。在工作站分别用 `python -IB ops/verify_build.py preview BUILD_ID` 和 `python -IB ops/verify_build.py public BUILD_ID` 验收预览和发布。需安装 Python Playwright 和 Chrome。只加载页面和静态资源，玩家、成绩、埋点全部使用内存响应。
- 收到 PREVIEW 或 VERIFY 后，仅在相应验收通过时于 240 秒内回传一行 `ACCEPT BUILD_ID`。未确认的预览不能发布。发布失败或确认超时会尝试自动换回。生产只用 renameat2 交换同盘 .next 并按原 PM2 环境重启 timehacker，单进程重启可能短暂中断。
- 主动回退用 `./deploy.sh --build-only rollback "$SHA"`。异常中断存在 pending 时先核对回执，再用 `./deploy.sh --build-only recover "$SHA"` 回到操作前状态。重新执行 check 并复核公网旧版本。若配置或产物校验失败，保留现场调查，禁止执行全量发布、迁移或目录恢复来解锁。
- 回执与可换回的目录保存在生产备份目录的 build-only-v1/提交ID 下，和完整发布共用排他锁。保留原 .standalone-previous，不自动清理。完整发布工具同步时须包含同版 ops/recovery.py。

### 离线依赖缓存

服务器已压缩的缓存须使用新版工具目录 `backups/ui-tools-ac0ed29/current` 执行上述命令，先核验其实际版本。旧目录仍可检查和回退既有产物，不可直接用来重新 prepare 压缩缓存。

根据 pnpm-lock.yaml 的 SHA-256 选择 `backups/build-only-v1/store-<摘要>`。支持原有 nobody 所有的 files、index 目录和 root 私有目录中的 offline.tar.zst、sha256 两种形式。新建缓存沿用原流程，未配置缓存的其他锁文件仍按原策略安装。打包限已验证的本机缓存，不接收外部压缩包。prepare 会先校验压缩包，在隔离临时目录中以普通用户断网展开并离线安装，用完清理。损坏、链接或结构异常会中止。保留原有 5500 MiB 门槛。

还原原格式时，确认发布锁空闲、无 pending、可用容量足够后，在 build_only.locked() 内用 build_ui.copy_store 将缓存展开到同盘私有目录中的新路径。逐个核对内容、权限、属主和时间戳，验证断网安装。用 build_only.exchange 交换两目录，再做 check。失败交换回来。核对通过前保留压缩包。此操作与切换应用版本互相独立。

离线安装结束后，先核对临时安装目录和依赖链接，确认项目不引用安装器目录后，仅清理本次临时工作区中的 pnpm 副本及已展开的 v10。保留 node_modules 硬链接对应的文件，原密封缓存不变。首次展开和安装仍需要完整空间。

连续发布时，Next 的 appDir 可为原源码目录或工具生成的 /data/timehacker-八位随机标识/project。实际核验要求两项根路径 outputFileTracingRoot 和 turbopack.root 都等于各自 appDir，候选 appDir 还必须与本次构建目录完全相符。只在内存中比较这两项的相对含义，其余配置仍须一致。线上文件不会被重写。

### 构建临时空间与工具回退

使用 `/data/prod/timehacker/backups/ui-tools-ac0ed29/current` 下已核对版本的整套工具及原有 `./deploy.sh --build-only` 参数。此目录仅用于产物流程。使用与进程一致的 Node 版本，构建前仍需 5500 MiB、180000 个空闲 inode 和 1500 MiB 可用内存。

每个步骤在独立私有挂载命名空间内只读映射该版本的 Node 文件，校验来源、同一文件和挂载选项后执行原有降权命令。要求 Linux、root 私有目录下的 NVM、unshare、mount、findmnt。当前锁定 Node 22.22.1 的路径与 SHA-256。升级时复核在用二进制、权限和摘要并重跑隔离构建与回退演练，未复核时停止构建。失败即停，不修改宿主挂载。使用 `python3 -IB ops/test_private_node.py` 测试。密封缓存校验、离线展开及安装后的清理策略不变。

回退工具前先确认没有构建或未决交易，核对当前目录、旧目录、审批版本和工具摘要。持项目发布锁和工具父目录锁，原子切回 `release-abf7620`，释放锁后按原业务提交运行 `./deploy.sh --build-only check "$SHA"`，核对在用及备用产物。该操作不切换业务版本。
