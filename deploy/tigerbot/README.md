# TigerBot 单机部署

单实例运行原生 Python 投研、定时 Worker 和私有工作台。关闭网页后，服务端继续调度并写入任务与结果。部署沿用 Tiger 的 `us-public-intelligence-paper-v2`，将独立美元纸面账户、报告和原生回执保存在私有数据卷。

## 机器与路径

示例使用阿里云 Ubuntu 24.04 LTS x86_64 公共镜像、Python 3.11+ 和 24 系列的 Node.js LTS。unit 要求 systemd 250 或更新版本。将数据目录放在持久盘。确认目标地域能访问授权行情、情报及 DeepSeek，并实测完整业务与独立验真耗时。 [阿里云 Ubuntu 镜像](https://www.alibabacloud.com/help/en/ecs/ubuntu-image) [Node.js 官方发行](https://nodejs.org/en/download) [systemd service](https://www.freedesktop.org/software/systemd/man/255/systemd.service.html)

| 路径 | 内容 |
| --- | --- |
| `/opt/tigerbot` | 已验明提交的 TigerBot Git 检出和独立 `.venv` |
| `/var/lib/tigerbot` | 工作台任务、回执和独立纸面账户。由 systemd 创建，权限为 `0700` |
| `/etc/tigerbot` | 启动配置和两个分别注入的本机凭据 |
| `/etc/systemd/system` | 定时器、Worker 与工作台服务 |

先通过已授权的 GitHub 路径将指定提交检出到 `/opt/tigerbot`，保留 `.git` 以便原生回执记录真实提交。将 Node 安装到服务 PATH，也可在 `worker.env` 指定绝对路径。然后创建专用系统用户和虚拟环境。已有 `tigerbot` 系统用户时复用。 [阿里云软件包管理](https://www.alibabacloud.com/help/en/ecs/user-guide/manage-and-use-linux-software-repositories) [Python venv](https://docs.python.org/3/library/venv.html)

```sh
sudo apt-get update
sudo apt-get install -y ca-certificates git python3 python3-venv tzdata
sudo useradd --system --user-group --home-dir /var/lib/tigerbot --shell /usr/sbin/nologin tigerbot
sudo chown -R tigerbot:tigerbot /opt/tigerbot
sudo -u tigerbot python3 -m venv /opt/tigerbot/.venv
sudo -u tigerbot /opt/tigerbot/.venv/bin/python -m pip install -r /opt/tigerbot/requirements.txt
sudo -u tigerbot /opt/tigerbot/.venv/bin/python -m pip check
```

运行时由 systemd 将代码目录设为只读。专用用户持有 Git 检出，使原生代码可读取提交身份。两个服务均可写入私有数据目录，并有各自的临时空间。 [systemd 运行环境](https://www.freedesktop.org/software/systemd/man/255/systemd.exec.html)

## 首次配置与启动

以下 `install` 步骤用于首次配置。升级时保留既有凭据文件和已定制的启动配置。

```sh
cd /opt/tigerbot
sudo install -d -m 0755 /etc/tigerbot
sudo install -m 0600 deploy/tigerbot/worker.env.example /etc/tigerbot/worker.env
sudo install -m 0600 deploy/tigerbot/web.env.example /etc/tigerbot/web.env
sudo install -m 0600 /dev/null /etc/tigerbot/deepseek-key
sudo install -m 0600 /dev/null /etc/tigerbot/web-password
sudoedit /etc/tigerbot/deepseek-key /etc/tigerbot/web-password
sudo install -m 0644 deploy/tigerbot/tigerbot-*.service deploy/tigerbot/tigerbot-tick.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/tigerbot-web.service /etc/systemd/system/tigerbot-tick.service /etc/systemd/system/tigerbot-tick.timer
sudo systemctl daemon-reload
sudo systemctl enable --now tigerbot-web.service tigerbot-tick.timer
sudo systemctl list-timers --all tigerbot-tick.timer
```

两个凭据文件各写一行。Worker 使用获准用于本实例的 DeepSeek 密钥，网页使用独立长口令。需要的操作员身份或来源配置按根目录 `.env.example` 放入 `worker.env`。正式服务分别通过 systemd 受限凭据目录向原生程序传递模型密钥和网页口令。 [systemd 凭据与环境](https://www.freedesktop.org/software/systemd/man/255/systemd.exec.html)

工作台默认监听 TCP `127.0.0.1:8765`。云安全组保持该端口私有。通过现有 SSH 入口在本机建立隧道，再用 `web.env` 的用户和所设口令登录。

```sh
ssh -N -L 8765:127.0.0.1:8765 operator@YOUR_ECS_HOST
```

[打开本机工作台](http://127.0.0.1:8765/)

## 每天什么时候运行

- systemd 在北京时间 07:00 至 09:55 每五分钟检查一次。TigerBot 每个北京时间自然日创建独立计划，按纽约交易日历取得最近已完成的收盘，并用稳定身份回读既有任务。美东周五的收盘结果对应北京时间周六早晨。09:00 后的检查用于回读迟到状态。当前原生日历覆盖 2024–2028 年，长期运行需随原生日历维护更新。
- 开机和错过周期时，定时器会补一次检查。是否允许新任务取决于当前截止窗口。定时器触发后，工作台按原生查询和验证结果更新状态。
- 原生工作流使用仓库的 90 分钟受信运行策略，并在完成后独立验真。如果数据源、模型或验真超期，以工作台的实际状态和截止事件为准。
- 只要原生子进程仍在，systemd 就将 Worker 所在 cgroup 视为活动实例，计划触发沿用这个实例。主动停止 Worker 会向整个 cgroup 发终止信号。重启后按持久记录核对任务。 [systemd timer](https://www.freedesktop.org/software/systemd/man/255/systemd.timer.html) [systemd calendar](https://www.freedesktop.org/software/systemd/man/255/systemd.time.html) [systemd kill](https://www.freedesktop.org/software/systemd/man/255/systemd.kill.html)

## 每日研究的费用授权

在既有服务的 `/etc/tigerbot/model-budget.json` 配置所有者批准的整数人民币日上限
`daily_cny` 和含当天的截止日期 `valid_through`（YYYY-MM-DD），文件应由管理员持有且允许研究服务读取。
研究工人按北京时间计算每日费用，首次付费请求先核对 DeepSeek 官方中文价目表。
聊天按模型输入上界和请求允许的最大输出预占，收到完整用量后按高峰未命中价保守结算。
独立搜索及抓取逐笔计入。结果未知保留预占，重试需要新预占。服务重启复用
`/var/lib/tigerbot/deepseek-spend.sqlite`。额外收费的第三方发现凭据不进入定时研究进程。
可用金额不足、授权过期或价目表无法核验时停止新的付费调用。
[DeepSeek 官方价目表](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

## 每个北京时间自然日发布到 Tiger 官网

先在 [Tiger PnL](https://tigerpnl.com/) 的现有主机更新本站的 `pnl/` 发行件，按 [PnL 部署与回滚](../../pnl/deploy/README.md) 保留既有真实账户与研究链。确认新版研究入口、原有公开看板和历史回执均可用。在官网主机的私有运行环境设置独立 `TIGER_PNL_RESEARCH_WRITE_TOKEN`。通过受限加密通道把同值交给新 Bot 主机的 `/etc/tigerbot/tiger-pnl-research-key`，由 root 管理，权限为 `0600`。Bot 只需要这枚研究凭据。

安装单机运行时使用的 `tigerbot-publish.service` 已包括在 `tigerbot-*.service`。另行安装并启用 `tigerbot-publish.timer`。可以先仅启用现有工作台和研究定时器，等官网上线和专用凭据注入后再启用公开发布。

```sh
sudo install -m 0644 deploy/tigerbot/tigerbot-publish.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/tigerbot-publish.service /etc/systemd/system/tigerbot-publish.timer
sudo systemctl daemon-reload
sudo systemctl enable --now tigerbot-publish.timer
sudo systemctl list-timers --all tigerbot-tick.timer tigerbot-publish.timer
```

发布器在北京时间 07:00 至 10:58 每两分钟尝试发送一份已验真的待发晨报，并在开机后复查。它先将原生回执中的 HTML 文件摘要和结构化结论登记到公开研究账簿，按原幂等键核对私有回执和匿名看板。然后用同一研究凭据上传原件字节，核对专用回执中的运行编号、市场日和原件 SHA-256，再检查官网当前晨报的公开元信息。浏览器在「决策日报」中阅读完整的决策正文。历史摘要回执继续可回读，已有摘要的幂等记录按原有内容保留。

HTML 上传上限为 4 MiB。发布器仅提交被原生回执封存且通过独立验真的 `report.html`，原始输入、完整原生回执及模型供应商响应编号留在原生状态目录。发布与研究分别留存状态，发布回执在 `/var/lib/tigerbot/website/<接单时的纽约日期>.json`。

停止外发时先禁用 `tigerbot-publish.timer`，再查看 `tigerbot-publish.service` 是否仍在执行。若请求结果未知，按原发布键回读后处理。保留两边原有数据和已接受的网站记录。

## 回读与维护

```sh
sudo systemctl status tigerbot-web.service tigerbot-tick.timer
sudo journalctl -u tigerbot-tick.service -n 100 --no-pager
sudo systemd-analyze calendar --iterations=4 '*-*-* 07..09:00/5:00 Asia/Shanghai'
```

首次定时运行当日在工作台回读交易日、Tiger `run_id`、行情时点、原生报告及回执 SHA，核对原生 `receipt` 与 `verify` 的运行身份和哈希。结果保存在工作台私有收件箱，可记录入队、完成和入箱时间。

升级前停止定时器，让正在执行的 Worker 自行结案。核对未结任务并备份持久数据目录后再切换版本。回退时保留原数据、运行编号和回执，按兼容性核对后恢复定时器。按需停机计费可交由阿里云调度开启实例并保留磁盘，关机期间机内定时器无法启动实例。

```sh
sudo systemctl disable --now tigerbot-tick.timer
sudo systemctl status tigerbot-tick.service
```
