# shift_change（交接班）模块说明

本文件是 `gylapi/api/shift_change/` 模块的**配置与功能点速查**。迁移背景、逐项整改记录见 `.workbuddy/migration/gyl/SHIFT_CHANGE.md`；本文件只描述当前代码的实际行为。

---

## 一、模块边界与文件清单

| 文件 | 职责 |
|---|---|
| `router.py` | FastAPI 路由层，18 个接口（17 个旧契约 + 1 个新增状态轮询），统一响应包装与错误脱敏 |
| `server.py` | 业务查询/写入层：患者数据、人数、床位、交接班配置、签名、报表、科室列表 |
| `task.py` | 调度任务层：cron 批量刷新 `timed_shift_change()`、单科室刷新 `single_run_shift_change()`、数据合并与三表落库 |
| `doctor_title_task.py` | 独立 cron 入口：每天 00:15/12:15/20:15 调 `server.fetch_doctor_title()` 同步医生职称到 Redis |
| `refresh_queue.py` | 可选的长任务后台队列（默认关闭）：投递、worker 消费、状态查询；指标直接走通用层 |
| `shift_change_config.py` | 纯常量表：患者类别、床位类型、科室映射、缓存 key 与 TTL |

模块**不 import** `main.py` / `main_mz.py` / `gylmodules`，与门诊系统完全隔离。

---

## 二、配置说明

### 2.1 域开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `GYL_FEATURE_SHIFT_CHANGE` | `false` | 只有为 true 时本域 18 条路由才注册到 app；关闭等同于旧服务继续承载 |

开关读取自 `gylapi/api/flags.py`，接受 `1/true/yes/on`（大小写不敏感）。**该开关需重启 gylapi 进程生效**。

### 2.2 必需依赖配置

`GYL_FEATURE_SHIFT_CHANGE=true` 时，启动期门禁 `_gate_domain_dependencies()`（`gylapi/main.py`）检查以下三项，任一缺失会注册失败探针 `shift_change_dependencies`，readiness 返回 `503/not_ready`：

| 变量 | 默认 | 用途 | 缺失后果 |
|---|---|---|---|
| `GYL_DB_ENABLED` + `GYL_DB_USER` | `false` / 空 | 读写 `nsyy_gyl` 库（患者、人数、床位、配置、签名） | readiness 503，接口 `code=50000` |
| `GYL_REDIS_ENABLED` | `false` | 分布式锁、配置/科室缓存、可选刷新队列 | readiness 503，cron 任务抛 `RedisUnavailable` |
| `GYL_HIS_PG_ENABLED` + `GYL_HIS_PG_USER` | `false` / 空 | 外部 HIS 患者/科室/手术查询（只读） | readiness 503，相关接口明确报错（不伪造空数据） |

关键连接参数：`GYL_DB_HOST/PORT/PASSWORD/NAME`、`GYL_REDIS_HOST/PORT/DB/PASSWORD`、`GYL_HIS_PG_HOST/PORT/DBNAME/PASSWORD`。口令类字段无代码默认值，必须由部署侧注入。

按需启用的公共工具（默认全部关闭，凭据外置）：`GYL_ORACLE_ENABLED` + `GYL_ORACLE_SYSTEMS`（JSON）、`GYL_SQLSERVER_ENABLED`、`GYL_SIGN_ENABLED`、`GYL_NOTIFY_ENABLED`、`GYL_DOCTOR_SYNC_ENABLED`。签名接口 `/scs/sign` 依赖 `GYL_SIGN_ENABLED`、`GYL_SIGN_PRIVATE_KEY` 与 `GYL_SIGNING_*` 内联签名配置。

`GYL_ORACLE_CLIENT_LIB_DIR`（默认空）：非空时以 thick 模式初始化 python-oracledb，Oracle 11g（如 `ydhl`）必须如此，否则 thin 模式报 `DPY-3010`。线上已设为 `/usr/lib/oracle/21/client64/lib`（与老实现一致）；本地要跑全量 batch 需先装 Instant Client 并指向其 lib 目录，留空则保持 thin 模式（只能连 12c+ 的 `newzt` 等）。

### 2.3 本模块专属配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `GYL_SCS_REFRESH_ASYNC` | `false` | 开启后 `/refresh_shift_data` 只投递队列并立即返回 `task_id`；默认 false 走旧同步语义，契约不变 |
| `GYL_SCS_REFRESH_QUEUE` | `scs:refresh:queue` | Redis 队列名（list） |
| `GYL_SCS_REFRESH_TASK_TTL` | `86400` | 任务状态键保留秒数（24h），防止僵尸记录 |
| `GYL_SCS_REFRESH_WORKER_LOCK` | `scs:refresh:worker:lock` | worker 抢锁 key，避免多实例并发消费 |
| `GYL_SCS_REFRESH_COOLDOWN_SECONDS` | `300` | 同科室同班次刷新冷却秒数，成功后锁保留到 TTL 过期，期间重复刷新被拒 |
| `GYL_SCS_UNSAFE_LOCAL_BYPASS` | `false` | 显式安全旁路：允许刷新未结束班次、跳过科室锁。**仅本地联调可开，生产必须 false** |

> 旧实现用 `env==local` 隐式旁路，已改为显式开关；不要把生产配置成 true。

### 2.4 配置来源与生效方式

- 环境由 `config/gyl.env.active` 中的 `GYL_ENV=local|prod` 选中；两份完整独立配置 `config/gyl.env.local` / `config/gyl.env.prod`（真实文件已 gitignore），`config/gyl.env.example` 入库。
- 优先级：**环境变量 > 配置文件 > 代码默认**。`GYL_CONFIG_DIR` 可覆盖配置目录；线上统一 `/home/gyl/ns_service/config`。
- 本域的开关、DB/Redis/HIS 凭据、环境切换**需重启 gylapi 进程生效**；`gyl_forward` 侧的转发开关和 active 环境切换是每请求热重载。
- 日志相关：`GYL_LOG_LEVEL`（默认 INFO）、`GYL_LOG_CONSOLE_FORMAT=text`、`GYL_LOG_FILE_FORMAT=json`、`GYL_LOG_DIR`。
- 访问日志：`GYL_LOG_ACCESS_UA=short|full|off`（默认 short，UA 压成短标识）；`GYL_LOG_ACCESS_BODY=on|off`（默认 on，将 query + JSON body **原样**打到 `params` 字段，body 最多缓存 8KB、文本截断 800 字符）。**业务入参数据不脱敏**（用户明确要求）；仅 formatter 层对 `password`/`token`/`secret`/`id_card`/`phone` 等口令证件键置 `***`。`path` 与 `route` 重复，访问日志只保留 `path`，`route` 仍用于 Prometheus 标签。生产若不想落入参可设 `GYL_LOG_ACCESS_BODY=off`。

---

## 三、功能点说明

### 3.1 HTTP 接口（18 个）

响应契约：成功 `{"code":20000,"data":...}`（无 `res`），失败 `{"code":50000,"res":"..."}`（无 `data`，HTTP 200）。参数同时接受 query string 与 JSON body（公共 `legacy.payload()` 合并，本域以 `_payload` 别名调用）。

| 接口 | 方法 | 功能 | 读/写 |
|---|---|---|---|
| `/scs/delete_shift_data` | POST/GET | 按 `record_id` 删除交接班数据 | 写 |
| `/scs/shift_data` | POST/GET | 按日期查询交接班数据 | 读 |
| `/scs/shift_data_by_key` | POST/GET | 按条件检索交接班数据 | 读 |
| `/scs/new_shift_data` | POST/GET | 新增/更新患者交接数据 | 写 |
| `/scs/update_patient_count` | POST/GET | 更新人数统计 | 写 |
| `/scs/new_shift_bed_data` | POST/GET | 新增/更新床位信息 | 写 |
| `/scs/query_shift_config` | POST/GET | 按 `dept_id` 查询班次配置（5 分钟缓存） | 读 |
| `/scs/shift_config` | POST/GET | 新增/更新班次配置 | 写 |
| `/scs/shift_info` | POST/GET | 查询班次信息 | 读 |
| `/scs/fourth_surgery` | POST/GET | 四级手术查询（日期跨度 ≤366 天） | 读 |
| `/scs/shift_change_report` | POST/GET | 交接班报表聚合（日期跨度 ≤366 天） | 读 |
| `/scs/query_patient_info` | POST | 按住院号查患者信息（HIS PG） | 读 |
| `/scs/fetch_doctor_title` | POST/GET | 拉取医生职称（无返回数据；定时由 `doctor_title_task` 触发） | 读 |
| `/scs/dept_list` | POST/GET | 科室列表（1 小时缓存 + 10s 锁） | 读 |
| `/scs/vip_list` | POST | VIP 科室/人员固定列表 | 读 |
| `/scs/sign` | POST | 医生签名/云签写入 | 写 |
| `/scs/refresh_shift_data` | POST | 触发单科室刷新（同步或异步，取决于 `GYL_SCS_REFRESH_ASYNC`） | 写 |
| `/scs/refresh_shift_data_status` | GET | 异步任务状态轮询，参数 `task_id` | 读 |

> 写接口同时接受 GET 是老系统转发白名单的历史契约，暂未移除；如需收敛为纯 POST，须先与前端确认。

### 3.2 业务分层

- **`server.py`**：响应组装与单条 CRUD；另含 `fetch_doctor_title()`（HIS PG 拉职称写 Redis），HTTP 手动触发与 cron 共用同一实现。包含归档拦截（已归档班次拒绝写入）、患者信息参数化查询、床位类别数值化 `safe_bed_no()`、签名前校验 `doctor_sign()`。所有 SQL 均 `%s` 参数化，字段名走白名单。
- **`task.py`**：批量刷新主逻辑。入口两个：
  - `timed_shift_change()` — cron 每 30 分钟调用，按班次类型/科室分组并发查询 HIS，最后 `save_data()` 三表落库；单科室失败不阻断其他科室，但聚合为任务级失败并 `sys.exit(1)`。
  - `single_run_shift_change(payload)` — 手动刷新单科室，校验日期窗口/班次/归档状态，异常上抛由 `router._respond` 转为 `code=50000`。
- **`save_data()`**：通过 `Database.execute_many_transactional()` 把患者、人数、床位三批写入放进**同一事务**，任一批失败整体回滚。写入前按表 DDL 裁剪 `varchar` 字段（如 `zhenduan` 255），避免 MySQL 严格模式 `DataError` 导致整批回滚；裁剪只记字段名和长度，不记患者数据。

### 3.3 定时任务

见 `deploy/crontab.example`，普通用户 crontab（无需 sudo），独立进程不进 gunicorn：

- 交接班批量：`*/30 * * * * ... python -m gylapi.api.shift_change.task`，`timeout 900`。本地 PyCharm 若用 "Script path" 直接跑 `task.py` 也可以：文件顶部会自动补包上下文，导入行为与 `-m` 一致（其余 cron 入口仍须用 `-m`）。
- 医生职称同步：`15 0,12,20 * * * ... python -m gylapi.api.shift_change.doctor_title_task`，`timeout 300`；只读 HIS PG + 写 Redis，不依赖业务 MySQL。
- 异步刷新 worker（仅在 `GYL_SCS_REFRESH_ASYNC=true` 时启用）：每分钟 `python -m gylapi.api.shift_change.refresh_queue`，`timeout 120`。
- 三者都 `cd /home/gyl/ns_service` 并显式 `GYL_CONFIG_DIR=/home/gyl/ns_service/config`，与在线服务共用配置。
- 切流铁律：**先注释老 crontab 行，再启用新行**，两边同时跑会双写。医生职称同步老实现是老 Flask 进程内的 APScheduler（`gylmodules/gylschedule_task.py:321`），启用新 cron 前必须注释该 `add_job` 并重启老服务；它不是 crontab 行，容易漏掉。

### 3.4 异步刷新队列（`refresh_queue.py`）

默认关闭。开启后：HTTP 投递任务到 Redis → 立即返回 `task_id` → cron worker `drain_once()` 用 BLPOP + worker 锁取任务 → 调 `single_run_shift_change()` → 回写 `success/failed` 状态 → 前端轮询 `/scs/refresh_shift_data_status`。

设计约束：队列项与状态键都带 TTL；状态**不返回患者明文**（结果只写 `ok`，错误只写异常类名）；Redis 未启用时投递直接抛错。投递与消费需同时开启，只开前者会导致任务无人消费。

### 3.5 指标（通用层声明）

本域**不再保留 `metrics.py`**：三个指标直接在 `task.py` / `refresh_queue.py` 中用 `gylapi.core.metrics` 声明，中文名称、含义、单位也一并注册，看板通过 `/metrics-metadata` 自动读取。

| 指标 | 类型 | 中文含义 |
|---|---|---|
| `gyl_scs_refresh_total{status}` | Counter | 交接班刷新次数（queued/success/failed） |
| `gyl_scs_refresh_duration_seconds` | Histogram | 交接班刷新耗时（秒） |
| `gyl_scs_dept_failures_total{label}` | Counter | 交接班分科室失败次数 |

指标名保持不变（兼容既有 Grafana 面板）。`dept_failures` 埋在 `task.log_dept_exception()`，**同步/异步模式都会记录**；`refresh_total`/`duration` 只在异步链路产生。埋点通过 `safe_inc()` / `safe_observe()` 旁路调用，任何异常都不会影响业务。新模块接入方式见 `deploy/README.md`「指标与看板」小节。

**多 worker 聚合**：gunicorn 4 worker + `preload_app=False` 时，prometheus_client 默认 registry 是进程内内存，`/metrics` 只看到命中 worker 约 1/4 的计数。已启用官方 mmap 多进程模式：`gunicorn_conf.py` 在 master 启动期设 `PROMETHEUS_MULTIPROC_DIR` 并清空残留，`worker_exit` 调 `mark_process_dead()`；`health.py` 的 `/metrics` 用 `MultiProcessCollector` 聚合所有 worker 的 mmap 文件。生产在 `deploy/start_gylapi.sh` 里 export 该目录（写进统一配置不生效）；本地单进程直跑不设该变量，自动回退默认 registry。

### 3.6 常量与业务映射（`shift_change_config.py`）

- **患者类别**：`patient_type_list`（15 类）、`PATIENT_TYPE_ORDER`（优先级排序）、`dept_people_count`（医生 10 类）、`ward_people_count`（护理 12 类）。
- **床位类别**：`bed_info_list`（26 类，带 1–26 前缀）、`bed_info_convert`、`default_bed_info_dict`。
- **科室映射**：`doc_teshu_dept_*`（医生特殊科室合并规则）、`his_dept_dict` / `ydhl_dept_dict` / `his_dept_id_dict` / `his_dept_name_dict`（HIS 与本地科室 ID 互转）。
- **缓存/锁常量**：`CACHE_KEY_DEPT_LIST`（TTL 3600s）、`LOCK_KEY_DEPT_LIST`（TTL 10s）、`CACHE_KEY_ALL_CONFIG` / `CACHE_KEY_SINGLE_CONFIG`（TTL 300s）。

---

## 四、关键机制速查

| 机制 | 实现 |
|---|---|
| 响应契约 | `api/legacy.py` 公共 `respond()` / `ok()` / `fail()` 统一承载（本域传 `schema=compact`）；`router._respond()` 仅注入本域脱敏与日志上下文；`_public_error()` 定向脱敏患者姓名/云签 id，长数字打码走公共 `redact_long_digits()`；业务可预期错误（`BusinessError`：校验失败/归档状态/限流冷却/云签业务码）前端已有反馈，不打 ERROR 且响应带内部标记跳过访问日志，真系统异常完整进服务端日志（带 `path=` 标注接口，来自 middleware 的 contextvar）；`LegacyJSONResponse` 对齐老 Flask `jsonify` 序列化（datetime→RFC 822、Decimal/UUID→str），避免 DB 日期列触发 500；返回方法 `ok/fail/respond/_respond` 均有 `format_datetime` 开关（默认 True=RFC 822，False=`str()` 如 `2026-12-03 00:00:00`），当前所有路由均用默认 |
| 日期校验 | `_validate_date_span()` 限制 ≤366 天；`single_run_shift_change()` 限制晚班仅前一天、早/中班仅当天；`is_in_transition_period()` 拒绝 23:40–00:19 窗口 |
| 分布式锁 | 四类：批量锁 `shift_change:timed:lock`（600s）、刷新冷却锁 `shift_change:refresh:{dept}:{date}:{type}-{classes}`（`GYL_SCS_REFRESH_COOLDOWN_SECONDS`，默认 300s）、worker 锁（120s）、科室列表缓存锁 `scs_lock:dept_list:{dept_type}`（10s）；随机 token + Lua 原子释放，杜绝误删他人锁 |
| 刷新冷却 | `/scs/refresh_shift_data` 同科室同班次（日期+`类型-班次类别`，`time_slot` 不进 key）成功后锁保留到 TTL 过期，期间重复刷新返回 `code=50000`「请先歇一歇…」；失败立即释放允许重试。**同步路径**：`single_run_shift_change()` 内抢锁；**异步路径**：`refresh_queue.enqueue_refresh()` 在 HTTP 入队时就抢锁（连点第二次直接被拒，不会再堆积队列），token 随任务记录透传，worker 复用不二次抢锁，成功保留/失败由 worker 释放。两条路径共用 `refresh_cooldown_key()` / `refresh_cooldown_bypassed()`，key 与旁路规则一致；`patient_id` 单患者刷新与 `GYL_SCS_UNSAFE_LOCAL_BYPASS=true` 跳过冷却 |
| 归档拦截 | 已归档班次拒绝写入/刷新，涉及患者、人数、床位、签名链路 |
| 降级策略 | DB/HIS/Redis 失败一律抛错返回 `code=50000`，不伪造空数据、不静默降级 |

---

## 五、切流前须知

1. **配置就绪**：`GYL_FEATURE_SHIFT_CHANGE=true` 时，生产必须同时打开 `GYL_DB_ENABLED`、`GYL_REDIS_ENABLED`、`GYL_HIS_PG_ENABLED` 并填好凭据，否则 readiness 503、cron 抛 `RedisUnavailable`。
2. **影子读对比**：17 个旧接口需与旧系统逐字段比对，重点 `shift_data` 合并顺序/人数累计、`shift_change_report` 聚合、`refresh_shift_data` 结果。
3. **`patient_id` 校验**：`single_run_shift_change()` 中 `patient_id` 经 `.replace()` 拼入配置化 HIS SQL，入口目前无格式校验，切流前建议加白名单（只允许数字/住院号格式）。
4. **锁 TTL 与任务时长**：批量锁 600s < crontab `timeout 900`，刷新冷却锁（默认 300s）、worker 锁 120s 均无续期，长任务存在锁过期后的双写窗口，建议 TTL ≥ timeout 或加心跳续期。刷新冷却锁一旦任务跑超 TTL，冷却会在任务结束前过期，属已知取舍。
5. **异步链路需成对启用**：`GYL_SCS_REFRESH_ASYNC=true` 与 crontab worker 行必须同时打开；默认关闭时不影响旧契约。
6. **写接口幂等**：`sign` 沿用老语义（`biz_sn` 每次新生成，重复 POST 追加签名），需前端防重复提交；切写前备份并验证幂等。
