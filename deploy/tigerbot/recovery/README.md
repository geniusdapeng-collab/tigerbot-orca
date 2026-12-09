# TigerBot 香港研究机恢复

这份发行件用于在一台 Ubuntu 24.04、x86_64 的替代 ECS 上恢复研究机。官网继续接收发布到既有研究账簿的已验真结果。恢复程序使用发行包内的 Git 提交、Node 可执行文件和 Linux Python wheels。系统基础包缺失时，安装程序会使用 Ubuntu 软件源。

## 从空机恢复

1. 在可信本机从 TigerBot 的 GitHub Release 获取恢复包和摘要，或使用本机归档。在上传到新机前后分别校验摘要。把同一份发行件的压缩包和摘要放进一个空目录。保留官网主机原有研究账簿。
2. 在新机以 root 执行以下命令。完成后可以离线读取 Git 提交，运行私有工作台及研究程序所需的 Python 包均已安装。定时器在接管时启用。

```sh
sha256sum -c tigerbot-worker-*.tar.gz.sha256
tar -xzf tigerbot-worker-*.tar.gz
sudo bash tigerbot-recovery/restore.sh prepare
```

3. 通过管理员现有的受保护通道提供下表输入。研究机使用独立的官网研究写入凭据，收款、券商和真实账户权限均与纸面研究分开。恢复包内的默认模型、工作台用户和回环地址来自该提交的生产配置模板。可在启动前恢复经核对的部署专用设置。

| 目标 | 交接内容 |
| --- | --- |
| `/etc/tigerbot/deepseek-key` | 服务所有者提供的可用模型凭据，root 所有、0600 |
| `/etc/tigerbot/tiger-pnl-research-key` | 与现有官网匹配的研究写入凭据，root 所有、0600 |
| `/etc/tigerbot/model-budget.json` | 所有者当前批准的人民币日上限 `daily_cny` 和截止日 `valid_through`，root 所有，允许 tigerbot 读取 |
| `/etc/tigerbot/web-password` | 首次准备会生成专用工作台口令；管理员可通过私密渠道另行设置 |
| `/var/lib/tigerbot` | 有私有状态备份时，在启动前恢复到此处，由 tigerbot 持有。包含纸面账本、运行与发布回执及已发生的费用记录 |

4. 原机已停用或已释放后再接管定时器。同一自然日切换时接续最新的费用、研究及发布记录。如果丢失旧盘和当日状态，从下一个尚未运行的北京时间自然日接单，避免重复计费和重复生成。业务历史的完整恢复取决于私有状态备份的新鲜度。

```sh
sudo bash tigerbot-recovery/restore.sh activate
sudo bash tigerbot-recovery/restore.sh status
```

5. 读回研究和发布定时器的下一次时间。首个窗口后，用工作台核对同一运行的验真结果，用官网回执核对运行编号、研究日和报告摘要。已有结果沿用原幂等键。检查公开看板后确认第一份替代机晨报的实际接管时间。[Tiger 官网](https://tigerpnl.com/) · [公开看板](https://tigerpnl.com/api/public/dashboard)

## 为新版本留档

仓库的 “TigerBot recovery kit” 工作流程提供手动构建入口。在目标主干提交运行它，取得经过安装演练的恢复包及 SHA-256，归档到该版本的 Release 和管理员本机。工作流程没有周期触发器。也可在 Ubuntu 24.04 x86_64 且装有 Python 3.12、pip、Git、curl、xz 的干净构建机运行下列命令。

```sh
bash deploy/tigerbot/recovery/build.sh /tmp/tigerbot-release
```

源码按 Git 对象和精确版本打包。Node 发行件校验官方摘要。构建时解析该提交的 Python 依赖，并将选定的 wheels 和逐文件摘要写进包中；恢复时直接使用这些固定文件。公网发行件只含可发布的软件及说明。主机凭据、预算授权与运行状态由所有者私下保管。[Node 官方摘要](https://nodejs.org/dist/v24.22.3/SHASUMS256.txt)
