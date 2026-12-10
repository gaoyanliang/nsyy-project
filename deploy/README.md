# GYL 在线服务部署（单目录 · 用户级启动）

当前服务器**没有 sudo 权限**，因此采用**单目录 + 用户级 nohup 启动**，不用 systemd、不做版本软链发布。定时任务单独放在 [`deploy/scheduled_task/`](../scheduled_task/README.md)。

**不包含任何网关 / Nginx 配置**：灰度期 `/gyl/*` 的新旧分流由外部网关或运维负责。

## 路径约定

| 项 | 值 |
| --- | --- |
| 项目根 | `/home/gyl/ns_service` |
| Python | `/home/gyl/.conda/envs/312/bin/python` |
| 配置目录 | `/home/gyl/ns_service/config` |
| 日志目录 | `/home/gyl/ns_service/logs` |
| 指标 mmap 目录 | `/home/gyl/ns_service/logs/prometheus_multiproc` |
| 新服务监听 | `127.0.0.1:8083`（gunicorn，4 worker） |
| 老 Flask | `0.0.0.0:8080` / `6092`（含 gyl_forward） |
| 门诊系统 | `main_mz.py:6094`（独立进程，**不在本方案内**） |

## 文件

| 文件 | 用途 |
| --- | --- |
| `start_gylapi.sh` | 用户级启动 gylapi：nohup + conda python + gunicorn，注入配置/日志/指标目录 |
| `stop_gylapi.sh` | 停止 gylapi：读 PID 文件，TERM 优雅退出，超时才 KILL |
| `healthcheck.sh` | liveness + readiness 双重探活，可用 `GYL_PORT` 覆盖端口 |
| 看板页面 `GET /dashboard` | gylapi 同源提供的**通用**自包含 HTML 看板（`gylapi/static/dashboard.html`），无需 Prometheus/Grafana；自动发现所有 `gyl_*`/`gylapi_*` 指标、按模块分组，浏览器定时抓 `/metrics` 并存历史，中文含义来自 `/metrics-metadata`。**内网无外网也能用**（零 CDN 依赖）——快速上手用看板；长期留存/告警可另接外部 Grafana（本目录不提供面板 JSON） |

## 启停操作

```bash
cd /home/gyl/ns_service

# 首次部署：脚本可能没有执行位（报 Permission denied），先补一次
chmod +x deploy/gyl/start_gylapi.sh deploy/gyl/stop_gylapi.sh deploy/gyl/healthcheck.sh

# 启动（幂等：已在跑则不重复拉起）
./deploy/gyl/start_gylapi.sh

# 探活
./deploy/gyl/healthcheck.sh

# 停止
./deploy/gyl/stop_gylapi.sh
```

> 如果不想改执行位，也可以用 `bash deploy/gyl/start_gylapi.sh` 直接跑（cron 里已用这种调用方式，不依赖执行位）。

开机自启：用**当前用户**的 crontab `@reboot` 行（见 `deploy/scheduled_task/crontab.example` 末尾）。nohup 方案没有 systemd 的 `Restart=always`——进程异常退出后不会自动拉起，需人工执行 `start_gylapi.sh`；如需自动兜底，可另加一个每分钟检查端口并拉起的 cron。

## 发布与回滚（固定单目录）

没有版本软链，发布就是在同一目录更新代码后重启；回滚即切回上一份代码再重启。

```bash
cd /home/gyl/ns_service
# 发布：更新代码（git pull / 拷入新代码）后
./deploy/gyl/stop_gylapi.sh
./deploy/gyl/start_gylapi.sh
./deploy/gyl/healthcheck.sh

# 回滚：把代码切回上一版本后，重复上面 stop/start/healthcheck
```

注意：

- 配置和日志都在项目内，发布**只覆盖代码**，不要动 `config/`（尤其 `gyl.env.active`，丢了会静默回退 local）和 `logs/`。
- 新服务整体异常需要流量回滚时，由外部网关把 `/gyl/*` 从内部 8083 切回旧 Flask 的 8080/6092；本目录不操作网关。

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

看板打开 `http://<gylapi>:8083/dashboard`，顶部「只看模块」下拉会自动列出所有模块（如 `scs`/`http`/`demo`），选择后卡片、图表与原始快照都只显示该模块；指标中文名称、含义和单位通过 `/metrics-metadata` 从注册处读取，无需改页面代码。注册示例：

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

## 环境配置文件（按环境拆两份 + 一个可见的环境开关）

配置按环境拆成两份**完整独立**的文件，由固定的环境标记文件 `config/gyl.env.active` 选中（默认 `local`）：

| 文件 | 作用 | 位置 | 入库 |
| --- | --- | --- | --- |
| `config/gyl.env.active` | **环境开关**：只写一行 `GYL_ENV=prod` | 项目根 `config/`，线上 `/home/gyl/ns_service/config/` | 否（每台机器各自维护） |
| `config/gyl.env.local` | 本地开发完整配置 | 项目根 `config/` | 否 |
| `config/gyl.env.prod` | 线上生产完整配置 | 项目根 `config/` | 否 |
| 线上由运维**直接上传**三份配置文件到 `/home/gyl/ns_service/config/` | 不入库，不含脱敏模板 | 线上服务器 | 否 |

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
3. 重启新服务：`./deploy/gyl/stop_gylapi.sh && ./deploy/gyl/start_gylapi.sh`。
4. `healthcheck.sh` + 抽查 `/health/ready` 的 `env` 字段为 `prod`、转发决策日志走新开关。

## 前置条件（未满足不得发布）

- [ ] 在真实 Python 3.12 环境复核 `requirements_gyl.lock` 无变化；`gunicorn` 已装进 `/home/gyl/.conda/envs/312`
- [ ] `/home/gyl/ns_service/config/` 下三份 env（active / local / prod）就绪，active 为 `GYL_ENV=prod`
- [ ] `/home/gyl/ns_service/logs/` 可写；`prometheus_multiproc/` 由启动脚本自动创建（多 worker 指标聚合）
- [ ] `start_gylapi.sh` 用 `python -m gunicorn` + `gylapi/gunicorn_conf.py`，后者已关闭默认 logging 配置以保留 JSON 日志
- [ ] 外部网关已有分流方案；本目录不提供该配置

## 演练清单（必须通过）

- [ ] `stop_gylapi.sh` + `start_gylapi.sh` 后 `healthcheck.sh` 通过（liveness 与 readiness 都 200）
- [ ] 重复执行 `start_gylapi.sh` 不会重复拉起（PID 幂等）
- [ ] 手动 kill gunicorn 主进程后 PID 文件残留能被 `stop_gylapi.sh` 安全清理
- [ ] 切环境只改 `gyl.env.active`，`gyl_forward` 侧决策日志即时生效
- [ ] 确认启停 gylapi 不影响 `main_mz.py:6094` 与老 Flask 8080/6092
- [ ] 确认外部网关切回旧服务的操作路径已被运维验证

## 已知限制

- 用户级 nohup 没有 systemd 的自动拉起与日志轮转；进程崩溃需人工重启，日志需按需清理或由系统 logrotate 接管。
- 单机部署仍是宿主单点；后续需双机 + Keepalived 或容器编排升级。
- 安全中间件只保护新 gylapi；旧 Flask 上的高风险接口要等阶段 4 迁入后才受控。
- 灰度期 `client_ip` 很可能是外部网关地址；来源白名单应配网关 IP，或由网关负责来源过滤。
