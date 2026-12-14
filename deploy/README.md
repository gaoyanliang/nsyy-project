# GYL 部署（在线服务 + 定时任务 · 单目录 · 用户级启动）

在线服务和定时任务统一放在 `deploy/` 目录，脚本、探活、crontab 示例都在这里。当前服务器**没有 sudo 权限**，因此采用**单目录 + 用户级 nohup 启动**（在线服务）与**普通用户自己的 crontab**（定时任务），不用 systemd、不做版本软链发布。

**不包含任何网关 / Nginx 配置**：灰度期 `/gyl/*` 的新旧分流由外部网关或运维负责。

## 路径约定

| 项 | 值 |
| --- | --- |
| 项目根 | `/home/gyl/ns_service` |
| Python | `/home/gyl/.conda/envs/312/bin/python` |
| 配置目录 | `/home/gyl/ns_service/config` |
| 日志目录 | `/home/gyl/ns_service/logs` |
| 指标 mmap 目录 | `/home/gyl/ns_service/logs/prometheus_multiproc` |
| 新服务监听 | `127.0.0.1:6099`（gunicorn，4 worker；由 `start_gylapi.sh` 注入 `GYL_BIND`） |
| 老 Flask | `0.0.0.0:8080` / `6092`（含 gyl_forward），由服务器现有 `reboot_auto_start.sh` 拉起 |
| 门诊系统 | `main_mz.py:6094`（独立进程，**不在本方案内**） |

## 文件清单

| 文件 | 用途 |
| --- | --- |
| `start_gylapi.sh` | 用户级启动 gylapi：nohup + conda python + gunicorn，注入配置/日志/指标目录 |
| `stop_gylapi.sh` | 停止 gylapi：读 PID 文件，TERM 优雅退出，超时才 KILL |
| `healthcheck.sh` | liveness + readiness 双重探活，可用 `GYL_PORT` 覆盖端口 |
| `crontab.example` | 定时任务主方案：可直接复制安装的 crontab 行（含 `@reboot` 自启、每日日志轮转），无需 sudo |
| `logrotate.conf` | 用户级日志轮转规则：轮转 stdout / gunicorn / 定时任务日志（copytruncate，无需重启） |
| `README.md` | 本说明 |
| 看板页面 `GET /dashboard` | gylapi 同源提供的**通用**自包含 HTML 看板（`gylapi/static/dashboard.html`），无需 Prometheus/Grafana；自动发现所有 `gyl_*`/`gylapi_*` 指标、按模块分组，浏览器定时抓 `/metrics` 并存历史，中文含义来自 `/metrics-metadata`。**内网无外网也能用**（零 CDN 依赖）——快速上手用看板；长期留存/告警可另接外部 Grafana（本目录不提供面板 JSON） |

---

# 一、在线服务

## 启停操作

```bash
cd /home/gyl/ns_service

# 首次部署：脚本可能没有执行位（报 Permission denied），先补一次
chmod +x deploy/start_gylapi.sh deploy/stop_gylapi.sh deploy/healthcheck.sh

# 启动（幂等：已在跑则不重复拉起）
./deploy/start_gylapi.sh

# 探活
./deploy/healthcheck.sh

# 停止
./deploy/stop_gylapi.sh
```

> 如果不想改执行位，也可以用 `bash deploy/start_gylapi.sh` 直接跑（cron 里已用这种调用方式，不依赖执行位）。

开机自启：用**当前用户**的 crontab `@reboot` 行（见 `crontab.example` 末尾）。nohup 方案没有 systemd 的 `Restart=always`——进程异常退出后不会自动拉起，需人工执行 `start_gylapi.sh`；如需自动兜底，可另加一个每分钟检查端口并拉起的 cron。

## 发布与回滚（固定单目录）

没有版本软链，发布就是在同一目录更新代码后重启；回滚即切回上一份代码再重启。

```bash
cd /home/gyl/ns_service
# 发布：更新代码（git pull / 拷入新代码）后
./deploy/stop_gylapi.sh
./deploy/start_gylapi.sh
./deploy/healthcheck.sh

# 回滚：把代码切回上一版本后，重复上面 stop/start/healthcheck
```

注意：

- 配置和日志都在项目内，发布**只覆盖代码**，不要动 `config/`（尤其 `gyl.env.active`，丢了会静默回退 local）和 `logs/`。
- 新服务整体异常需要流量回滚时，由外部网关把 `/gyl/*` 从内部 6099 切回旧 Flask 的 8080/6092；本目录不操作网关。

## 旧 Flask 与门诊系统边界

- 老 Flask `main.py`（含 `gyl_forward` 灰度转发）的启动仍由服务器现有的 `reboot_auto_start.sh` 负责，**本方案未改动它**。`gyl_forward` 侧的开关和环境切换是每请求热重载，改 `config/gyl.env.active` 后无需重启老进程。
- 门诊系统 `main_mz.py:6094` 完全独立，不在本方案内，任何操作都不要影响它。
- `reboot_auto_start.sh` 里 `PROJECT_DIR` 仍是 `/home/gyl/312`（历史值），如项目实际已迁到 `/home/gyl/ns_service`，需**你确认后**再改这一行——它同时拉起门诊进程，改动前要评估对 `main_mz.py` 的影响。

## 指标与看板

### 新模块如何接入指标（通用基础设施）

所有模块共用 `gylapi/core/metrics.py`，**一行注册，无需改 `/metrics` 或看板**。指标名统一 `gyl_<模块>_<名称>`：

```python
from gylapi.core.metrics import get_counter, get_histogram, get_gauge

# 在模块顶部声明一次（模块级全局），埋点处直接调用
TASKS = get_counter("gyl_demo_tasks_total", "示例模块任务数", ["status"])
DURATION = get_histogram("gyl_demo_duration_seconds", "示例模块耗时")
QUEUE = get_gauge("gyl_demo_queue_size", "示例模块队列长度")

TASKS.labels("success").inc()
DURATION.observe(0.42)
QUEUE.set(3)
```

保证：
- 同名指标重复 `get_*` 返回同一对象，不会触发重复注册异常；
- prometheus_client 缺失时自动降级为 no-op，业务代码无需 `if` 判断；
- **指标是旁路**：埋点异常应像现有 `record_*` 那样 try/except 吞掉，绝不拖垮业务；
- HTTP 层既有指标 `gylapi_http_*` 也走此层，名字保持不变。

看板打开 `http://<gylapi>:6099/dashboard`，顶部「只看模块」下拉会自动列出所有模块（如 `scs`/`http`/`demo`），选择后卡片、图表与原始快照都只显示该模块；指标中文名称、含义和单位通过 `/metrics-metadata` 从注册处读取，无需改页面代码。注册示例：

```python
TASKS = get_counter(
    "gyl_demo_tasks_total", "示例模块任务数", ["status"],
    display_name="示例任务数", description="按状态统计的示例任务次数",
    unit="次", module="demo",
)
```

不传中文参数也能展示：看板会按指标名做兜底翻译，HELP 文本作为含义说明。

### 数据链路

```
业务模块 get_counter/get_histogram/get_gauge 埋点（同时注册中文元数据）
        → prometheus_client 全局 registry
        → gunicorn 多 worker mmap 文件（PROMETHEUS_MULTIPROC_DIR，生产）
        → health.py /metrics（MultiProcessCollector 聚合）
        → health.py /metrics-metadata（中文名称/含义/单位）
        → 看板（浏览器定时抓 /metrics + /metrics-metadata，存 localStorage、算速率/分位数）
        → Grafana（可选，外部 Prometheus 抓取）
```

---

# 二、定时任务

任务从在线服务脚本中独立出来，避免把"请求处理"和"后台调度"混在一起维护；实际入口都在 `gylapi` 包内，由普通用户 crontab 拉起为独立进程。

任务实际入口：

```bash
python -m gylapi.api.shift_change.task          # 交接班调度
python -m gylapi.api.shift_change.doctor_title_task  # 医生职称同步（00:15/12:15/20:15）
python -m gylapi.api.discharge_risk.auto_sync   # DR 自动同步
# 仅当 GYL_SCS_REFRESH_ASYNC=true 时启用：
python -m gylapi.api.shift_change.refresh_queue # 刷新任务 worker（消费 HTTP 投递的队列）
```

## 为什么用 crontab 也能满足"不影响服务"

- **独立进程**：cron 拉起的是独立 Python 进程，不进 gunicorn worker，不占 HTTP 请求线程池；API 重启、滚动发布都不影响正在跑的任务。
- **超时控制**：crontab 本身没有超时能力，现在用 `timeout 900` / `timeout 600` 补上，卡死进程会被直接杀掉，不会残留到下一轮。
- **防重叠**：Redis 锁继续保留——交接班用共享 `lock:import`，DR 用带唯一 token 的锁 + Lua 校验释放。即使手动触发和定时触发撞在一起也不会双写。
- **无需 sudo**：`crontab -e` 编辑的是当前用户自己的 crontab；不要加 `-u gyl`，那个参数才需要 root。

## 部署步骤

### 1. 安装自己的 crontab

```bash
# 方式 A：直接把示例装成自己的 crontab（推荐，一次到位）
crontab deploy/crontab.example

# 方式 B：编辑现有 crontab，把示例里两行粘贴进去
crontab -e
```

确认：

```bash
crontab -l
```

### 2. 先注释老 crontab 行（切流铁律）

**必须先注释老行，再启用新行；两边同时跑会双写。**

老行通常长这样，按生产实际内容注释：

```bash
# */30 * * * * cd /home/gyl/312 && python3 gylmodules/discharge_risk/auto_sync.py >> /var/log/gyl/dr_auto_sync.log 2>&1
```

医生职称同步的老实现不是 crontab 行，而是老 Flask 进程内的 APScheduler：

```python
# gylmodules/gylschedule_task.py:321
# gylmodule_scheduler.add_job(fetch_doctor_title, 'cron', hour='0,12,20', minute=15)
```

启用 `doctor_title_task` 新 cron 行之前，必须先把这行注释掉并重启老服务，否则新旧进程会同时查 HIS、写 Redis。

### 3. 验证

```bash
# 手动跑一次，确认退出码为 0
cd /home/gyl/ns_service
GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs /home/gyl/.conda/envs/312/bin/python -m gylapi.api.shift_change.task
GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs /home/gyl/.conda/envs/312/bin/python -m gylapi.api.shift_change.doctor_title_task
GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs /home/gyl/.conda/envs/312/bin/python -m gylapi.api.discharge_risk.auto_sync

# 看定时任务日志
tail -n 100 /home/gyl/ns_service/logs/scheduled_task.log

# 看应用结构化日志（任务内部的日志走这里）
tail -n 100 /home/gyl/ns_service/logs/gylapi.log
```

观察 1-2 个调度周期，确认没有双写、没有超时后再彻底删除老行。

## 日常操作

```bash
# 查看当前 crontab
crontab -l

# 修改定时频率
crontab -e

# 临时停掉：在 crontab -e 里把对应行注释掉（不要只 stop，cron 没有 stop 命令）

# 手动补跑一次
cd /home/gyl/ns_service && GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs /home/gyl/.conda/envs/312/bin/python -m gylapi.api.shift_change.task
```

## 配置与日志

crontab 行里统一写：

```bash
cd /home/gyl/ns_service && GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs timeout ... /home/gyl/.conda/envs/312/bin/python -m ...
```

- `cd` 不能省：`python -m` 需要在项目根才能找到 `gylapi` 包。
- `GYL_CONFIG_DIR` 与在线服务共用同一份配置目录，日常切环境只改 `/home/gyl/ns_service/config/gyl.env.active` 一行 `GYL_ENV=prod|local`。
- 用 conda 环境 Python 的绝对路径，不依赖登录 shell 的 `PATH`（cron 的 `PATH` 很干净）。
- **日志分两路**：
  - `>> /home/gyl/ns_service/logs/scheduled_task.log`：捕获 import 阶段（日志初始化前）的报错和 `timeout` 的杀进程信息。
  - `/home/gyl/ns_service/logs/gylapi.log`：任务内部的业务日志，由各入口 `__main__` 的 `configure_logging()` 写入，带时间、级别和结构化字段。
- 日志都在项目内 `logs/`，无需 `/var/log` 写权限；`GYL_LOG_DIR` 已写进 crontab 行，与在线服务保持一致（环境变量优先级高于配置文件）。

## crontab 的短板与补偿

| crontab 原生短板 | 当前补偿方式 |
| --- | --- |
| 没有超时控制 | `timeout 900` / `timeout 600` 直接杀掉卡死任务 |
| 没有任务状态可查 | 看 `scheduled_task.log` 退出信息和业务日志 |
| 配置不在项目里 | `crontab.example` 入库，可评审、可 diff |
| 停机后不补跑 | 未补；如需补跑，手动执行上面的命令 |
| 多实例重复触发 | Redis 锁兜底，禁止双写 |

---

# 三、日志与轮转

三个日志文件职责分离、互不重复：

| 文件 | 写入方 | 内容 | 轮转 |
| --- | --- | --- | --- |
| `gylapi.log` | gylapi `configure_logging()` | **全量业务日志**（访问失败、业务异常、任务内部日志） | 应用内 `ConcurrentRotatingFileHandler`，`GYL_LOG_MAX_BYTES=52428800`（50MB），保留 10 份 |
| `gylapi-stdout.log` | `start_gylapi.sh` 的 shell 重定向 | **仅进程级输出**：gunicorn/uvicorn 自身日志（`errorlog="-"` 走 stderr，含启动时一条 `env=... bind=... workers=...`）、未捕获 traceback、启动前的第三方输出；业务日志默认不写这里（`GYL_LOG_STDOUT=off`） | logrotate（copytruncate，日切 / 超 50MB 提前切，保留 14 份） |
| `scheduled_task.log` | cron 重定向 | 定时任务 import 期报错、`timeout` 杀进程信息 | logrotate（同上） |

- **gunicorn 自身日志已并入 stdout**：`gunicorn_conf.py` 的 `errorlog="-"`，gunicorn/uvicorn 启动与 worker 生命周期日志写 stderr，`start_gylapi.sh` 的 `2>&1` 将其收进 `gylapi-stdout.log`；不再单独产生 `gunicorn.log`，logrotate 中对应条目已移除。
- **业务日志不再双写**：`GYL_LOG_STDOUT=off`（默认）时业务日志只进 `gylapi.log`，`gylapi-stdout.log` 不再有重复内容。容器/本地调试需要 stdout 时改 `on`（会与 `gylapi.log` 重复）。
- **stdout 类日志的轮转必须用 `copytruncate`**：gunicorn 和 shell 持有文件 fd，按 rename 切分会导致继续写旧 inode；copytruncate 原地截断、不重启服务。
- **`gylapi.log` 不能交给 logrotate**：它自带按大小轮转，两边同时切会冲突。
- **启用轮转**：把 `crontab.example` 末尾的每日行装进当前用户 crontab（不加 `-u`，无需 sudo）。手动执行一次验证：
  ```bash
  cd /home/gyl/ns_service
  /usr/sbin/logrotate -s logs/logrotate.state deploy/logrotate.conf
  ```
  state 文件放项目内 `logs/`，不碰 `/var/lib/logrotate`；若系统中 logrotate 不在 `/usr/sbin`，用 `command -v logrotate` 确认路径。

---

# 四、环境配置文件（按环境拆两份 + 一个可见的环境开关）

配置按环境拆成两份**完整独立**的文件，由固定的环境标记文件 `config/gyl.env.active` 选中（默认 `local`）：

| 文件 | 作用 | 位置 | 入库 |
| --- | --- | --- | --- |
| `config/gyl.env.active` | **环境开关**：只写一行 `GYL_ENV=prod` | 项目根 `config/`，线上 `/home/gyl/ns_service/config/` | 是（每台机器各自维护内容） |
| `config/gyl.env.local` | 本地开发完整配置 | 项目根 `config/` | 是 |
| `config/gyl.env.prod` | 线上生产完整配置 | 项目根 `config/` | 是 |
| 线上由运维**直接上传**三份配置文件到 `/home/gyl/ns_service/config/` | 不含脱敏模板 | 线上服务器 | — |

### 怎么切换环境（日常唯一动作）

改一个可见文件即可，不用在命令行 export：

```bash
# 本地：config/gyl.env.active
GYL_ENV=local

# 线上：/home/gyl/ns_service/config/gyl.env.active
GYL_ENV=prod
```

改完后：gyl_forward 侧**热重载即时生效**；gylapi 侧需重启（停/启脚本）后生效——路由/连接池在启动时装配。

- **优先级**：外部 `GYL_ENV` 环境变量 > `gyl.env.active` > 默认 local；再往下是 `GYL_CONFIG_FILE` / `GYL_FORWARD_CONFIG_FILE` 显式路径（最高，用于测试/紧急回滚）。
- 外部 `GYL_ENV` 只作**紧急覆盖**，日常不要依赖它——命令行 export 看不到、容易忘。
- 两份配置完全独立：改本地不影响线上；公共项需在两份里各写一份。
- 选中的 env 文件里的 `GYL_ENV` 行仍会注入 `os.environ`，供 `/health/ready` 的 `env` 字段与日志使用。
- 日志目录由 `GYL_LOG_DIR` 指定，`start_gylapi.sh` 与 crontab 行都已注入 `/home/gyl/ns_service/logs`，无需 `/var/log` 写权限。

### 首次启用 prod 配置

1. 由运维把填好的 `gyl.env.prod`、`gyl.env.local`、`gyl.env.active` 三份文件**直接上传**到 `/home/gyl/ns_service/config/`（项目里没有 `example` 模板，也不需要生成）。
2. 确认 `gyl.env.active` 内容是 `GYL_ENV=prod`，`gyl.env.prod` 里转发目标为 `http://127.0.0.1:6099`、日志目录为 `/home/gyl/ns_service/logs`。
3. 重启新服务：`./deploy/stop_gylapi.sh && ./deploy/start_gylapi.sh`。
4. `healthcheck.sh` + 抽查 `/health/ready` 的 `env` 字段为 `prod`、转发决策日志走新开关。

---

# 五、前置条件（未满足不得发布）

- [ ] 在真实 Python 3.12 环境复核 `requirements_gyl.lock` 无变化；`gunicorn` 已装进 `/home/gyl/.conda/envs/312`
- [ ] `/home/gyl/ns_service/config/` 下三份 env（active / local / prod）就绪，active 为 `GYL_ENV=prod`
- [ ] `/home/gyl/ns_service/logs/` 可写；`prometheus_multiproc/` 由启动脚本自动创建（多 worker 指标聚合）
- [ ] `start_gylapi.sh` 用 `python -m gunicorn` + `gylapi/gunicorn_conf.py`，后者已关闭默认 logging 配置以保留 JSON 日志
- [ ] 外部网关已有分流方案；本目录不提供该配置

# 六、演练清单（必须通过）

- [ ] `stop_gylapi.sh` + `start_gylapi.sh` 后 `healthcheck.sh` 通过（liveness 与 readiness 都 200）
- [ ] 重复执行 `start_gylapi.sh` 不会重复拉起（PID 幂等）
- [ ] 手动 kill gunicorn 主进程后 PID 文件残留能被 `stop_gylapi.sh` 安全清理
- [ ] 切环境只改 `gyl.env.active`，`gyl_forward` 侧决策日志即时生效
- [ ] 确认启停 gylapi 不影响 `main_mz.py:6094` 与老 Flask 8080/6092
- [ ] 确认外部网关切回旧服务的操作路径已被运维验证

# 七、已知限制

- 用户级 nohup 没有 systemd 的自动拉起；进程崩溃需人工重启。
- 单机部署仍是宿主单点；后续需双机 + Keepalived 或容器编排升级。
- 安全中间件只保护新 gylapi；旧 Flask 上的高风险接口要等阶段 4 迁入后才受控。
- 灰度期 `client_ip` 很可能是外部网关地址；来源白名单应配网关 IP，或由网关负责来源过滤。
- 交接班已切到全局 `Database`，`GYL_DB_ENABLED=false` 时 cron 顶层会失败并以非零码退出（便于监控发现）；配置关闭 DB 后不要启用对应 cron 行。
- `refresh_shift_data` 默认仍是同步长任务（受 gunicorn 60 秒超时影响）。如需后台化，把 `GYL_SCS_REFRESH_ASYNC=true` 并启用 `crontab.example` 里的 `refresh_queue` worker 行，前端改用 `/scs/refresh_shift_data_status?task_id=` 轮询。
- 分科室失败会被聚合为任务级失败并以非零码退出；单个科室失败不影响其他科室继续跑的老语义保留。
- 本目录不提供网关/负载配置；灰度分流由外部运维负责。
- 日志轮转需先把 `crontab.example` 末尾的每日 logrotate 行装进当前用户 crontab（无需 sudo）；未安装时 stdout 类日志会持续增长，需手动清理。
