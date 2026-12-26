# gylapi 上线步骤清单

从老 Flask `main.py` 渐进迁移到 FastAPI `gylapi` 的上线操作清单。**按顺序执行，每步打勾再进入下一步。**

详细的方案说明见 [`deploy/README.md`](../deploy/README.md)（在线服务启停、定时任务切换、配置与指标看板统一在此）。

> 边界：`main_mz.py`（门诊，6094）完全独立，**整个上线过程不要碰它**。`questionnaire` / `group` / `file_system` / `eye_util` 尚未迁移，不在本次范围。

## 已迁移域

| 域 | 路由 | 开关 | 备注 |
|---|---|---|---|
| `app_version` | 1 | `GYL_FEATURE_APP_VERSION` / `GYL_FORWARD_APP_VERSION` | |
| `discharge_risk` | 8 | `GYL_FEATURE_DISCHARGE_RISK` / `GYL_FORWARD_DISCHARGE_RISK` | |
| `shift_change` | 17 | `GYL_FEATURE_SHIFT_CHANGE` / `GYL_FORWARD_SHIFT_CHANGE` | |
| `hospital_class`（院内讲座） | 1（type 分发 12 操作） | `GYL_FEATURE_HOSPITAL_CLASS` / `GYL_FORWARD_HOSPITAL_CLASS` | 已开启切流；回滚时双开关同时改 false |
| `pre_hospital_system`（院前急救） | 9 路径 / 15 method 组合 | `GYL_FEATURE_PRE_HOSPITAL_SYSTEM` / `GYL_FORWARD_PRE_HOSPITAL_SYSTEM` | 新增，默认关闭；灰度时双开关同时打开 |

## 新业务域（非迁移）

| 域 | 路由 | 开关 | 备注 |
|---|---|---|---|
| `rehab`（康复排班 + 电子文书） | 27 | `GYL_FEATURE_REHAB` | 新业务，老 Flask 无对应实现，不配 `GYL_FORWARD_*`；默认关闭 |
| `signing`（内联签名服务） | 5 | 无（始终注册） | 替代已下线的 192.168.3.45:8087；交接班走 service 直调，HTTP 路由供其他模块调用 |

`rehab` 电子文书为同源新页面 `/rehab-forms-board`（排班页「电子文书」入口），支持 docx 导入草稿、拖拽编辑模板、发布版本与在线填单；建表脚本 `gylapi/api/rehab/sql/rehab_forms_schema.sql`（已归拢到 rehab/sql），使用说明见 `gylapi/api/rehab/README.md` 第七节。

`signing` 迁移要点：
- 从签名服务器源码（`main_yc.py` + `sign.py`）迁移全部签名能力：时间戳签发/验证/解析、签名/验签、云签推送/二维码/签名图片/用户信息、手写签名 6 操作、签章 PDF 保存、云签回调验签。**不迁** `/updater`（客户端升级包分发）与 `/receive`、`/receiver`（PDF 纯接收）。
- 路径与响应契约对齐老服务：`/signer/opera_sign`、`/yun_signer/opera_sign`、`/hand_signer/opera_sign`、`/signer/store_pdf`、`/receiver/yunsign/verifySignData`；HTTP 恒 200，`code=20000` 成功、失败按老契约 `data`/`res`（仅 20003 用 `res`）。
- 所有地址/凭据/回调外置到 `GYL_SIGNING_*`，源码不含私钥；私钥沿用 `GYL_SIGN_PRIVATE_KEY`。
- 相比老实现修复：外部 HTTP 全部带超时、SSL 校验可配（默认校验，内网自签环境配 `GYL_SIGNING_VERIFY_SSL=false`）、zeep client 按 WSDL 缓存、`flask_cache` 改 Redis（多 worker 共享）、失败抛错不再用返回类型判成败。老实现里的 PDF 服务端签章（`seal_sign`）是空函数、且依赖厂商公网测试地址 `47.100.199.230`，未实际使用，迁移时一并去除。
- 对外调用方需把签名地址从 `192.168.3.45:8087` 改指 gylapi 服务地址；**注意 `code=20002 用户暂未登录` 是云医签后端（192.168.3.181）的登录态问题，内联不会消除它**，需业务侧重登云签 APP。
- **旧服务器已彻底下线**：老 `main_yc.py` 只有 `CONFIG['seal']['return_url']` 一个显式回调地址（`http://192.168.3.45:8087/receive`），其余回调路径由 `sign.py` 硬编码开发地址。新实现收敛为**一个回调配置** `GYL_SIGNING_RECEIVE_URL=__GYL_BASE_URL__/gyl/receive`，云签推送/二维码/手写签章都把 `url` 指向它；`/receive` 按负载自动分流 PDF 落盘或验签。已删除无用的 `GYL_SIGN_SERVE_URL` / `GYL_SIGN_TS_SERVE_URL` / `GYL_SIGNING_RECALL_URL` / `GYL_SIGNING_QRCODE_RECALL_URL`。`gyl_forward` 白名单仍放行 7 条签名路由（含 `/receive`、`/receiver`、`/receiver/yunsign/verifySignData`）并配 `GYL_FORWARD_SIGNING=true`，保留老路径兼容。**上线前必须把两份配置里的 `__GYL_BASE_URL__` 替换为云医签后端可访问的对外入口完整前缀（含 scheme/host/port，末尾不带 `/`）**；替换前调用会因 `require` 校验直接失败，不会误发到无效地址。
- 依赖新增 `zeep`（`requirements_gyl.in/lock` 已含）。
- 医生签名直连自测：改 `gylapi/api/signing/verify_doctor_sign.py` 顶部的 `DOCTOR_*` / `SHIFT_*` 常量，执行 `GYL_CONFIG_FILE=config/gyl.env.local python -m gylapi.api.signing.verify_doctor_sign`（也可直接 `python gylapi/api/signing/verify_doctor_sign.py`）。脚本依次做云签推送、时间戳签发、本地验签（返回证书时），不写业务库；配置仍含 `__GYL_BASE_URL__` 时会直接拒绝运行。

`rehab` 启用前需先执行 `gylapi/api/rehab/sql/rehab_schema.sql` 建表，导入人员名单（含入职日期与年假天数），再运行历史回填。回填默认只演练，CLI 加 `--write` 或 API 传 `confirm=true` 才写库；按日期区间重建幂等，人工维护行保留。调休（次日起一个自然月、跨年清零）与年假（默认 5 天/人/年、可按人配置）的完整规则及验收数据见 [`gylapi/api/rehab/README.md`](api/rehab/README.md)。

`pre_hospital_system` 灰度要点：
- 路由 `/gyl/phs/*`（9 路径，其中 6 条同时支持 GET），响应为 compact 契约（成功 `code/data`，失败 `code/res`）；关闭时流量仍走老 Flask。
- 登记操作人、医护/司机/调度统计名单与车牌白名单已外置到域 `config.py`（不可变常量）；SQL 全参数化，统计基于分页前全量数据。
- 无进程内可变状态（多 worker 安全）；缺参文案保留老 `validate_params` 形态。

`hospital_class` 灰度要点：
- 路由 `POST /gyl/hosp_class/v1`，与老系统同路径；关闭时流量仍走老 Flask。
- 报表 `sign_in` 类型需配置 OA 库凭据（`GYL_DOCTOR_SYNC_DB_HOST/USER/PASSWORD/DATABASE`，与医生同步共用）；未配置时该类型明确失败，其余 11 种操作不受影响。
- 通知为旁路（失败只记日志，不影响主流程）；SQL 已全量参数化，无进程内可变状态（多 worker 安全）。

---

## 步骤 0：确认端口约定（已配置好）

| 项 | 值 | 来源 |
|---|---|---|
| 本地直跑 | `127.0.0.1:8083` | `gunicorn_conf.py` 的 `bind = os.getenv("GYL_BIND", "127.0.0.1:8083")`，本地不设 `GYL_BIND` 时回落默认值 |
| 线上 gunicorn | `127.0.0.1:6099` | `start_gylapi.sh` 里 `export GYL_BIND="127.0.0.1:6099"` |
| 老系统转发目标 | `http://127.0.0.1:6099` | `config/gyl.env.prod` 的 `GYL_FORWARD_TARGET` |
| 健康检查探活 | `6099` | `healthcheck.sh` 默认值 |

- [ ] 确认线上三处端口一致（gunicorn 监听、转发目标、探活）。`main.py:183` 直跑分支的 `port=8083` 是本地默认值，线上走 gunicorn 不受它影响。
- [ ] 若临时用其他端口探活，用 `GYL_PORT=<端口> ./deploy/healthcheck.sh` 覆盖。

---

## 步骤 1：代码与依赖

- [ ] 代码已更新到目标版本（固定单目录 `/home/gyl/ns_service`，发布只覆盖代码，**不要动 `config/` 和 `logs/`**）
- [ ] 在真实 Python 3.12 环境复核 `requirements_gyl.lock` 无变化
- [ ] conda 312 环境依赖齐全（**曾因缺包导致 worker 全部启动失败**）：
  ```bash
  /home/gyl/.conda/envs/312/bin/python -m pip install \
    "gunicorn>=22,<24" "uvicorn[standard]>=0.34,<1" \
    "pydantic-settings>=2.5,<3" "prometheus-client>=0.20,<1"
  ```
  不带 `--upgrade`，避免升级现有 FastAPI / Flask 依赖。完整依赖清单见 `requirements_gyl.in`。
- [ ] 验证依赖可导入：
  ```bash
  /home/gyl/.conda/envs/312/bin/python -c "import gunicorn, pydantic_settings, prometheus_client; print('OK')"
  ```
- [ ] 脚本有执行位（拷贝后常丢失，报 `Permission denied` 就补一次）：
  ```bash
  chmod +x /home/gyl/ns_service/deploy/*.sh
  ```

## 步骤 2：配置

- [ ] `config/gyl.env.active` 内容为 `GYL_ENV=prod`（当前本地文件是 `local`，线上务必确认）
  - 项目里**没有** `example` 模板，也**不需要**生成；上线时由运维把填好的 `gyl.env.active` / `gyl.env.local` / `gyl.env.prod` 三份文件直接上传到 `/home/gyl/ns_service/config/` 即可
- [ ] `config/gyl.env.prod` 已按线上真实值填好：DB / Redis / 三大 HIS / 签名凭据 / `GYL_LOG_DIR=/home/gyl/ns_service/logs`
- [ ] 确认域开关与灰度计划一致（prod 当前值）：
  | 开关 | 当前值 | 含义 |
  |---|---|---|
  | `GYL_FEATURE_APP_VERSION` | `true` | 新版接管 |
  | `GYL_FEATURE_DISCHARGE_RISK` | `false` | **DR 仍走老实现** |
  | `GYL_FEATURE_SHIFT_CHANGE` | `true` | 新版接管 |
  | `GYL_FEATURE_HOSPITAL_CLASS` | `true` | 院内讲座由新版接管；回滚改 false |
  | `GYL_FEATURE_PRE_HOSPITAL_SYSTEM` | `false` | **院前急救仍走老实现**，灰度时改 true |
  | `GYL_FORWARD_ENABLED` | `true` | 老 Flask 转发总开关 |
  | `GYL_FORWARD_DISCHARGE_RISK` | `false` | DR 不转发 |
  | `GYL_FORWARD_HOSPITAL_CLASS` | `true` | 院内讲座转发已开启，回滚时与 feature 开关成对关闭 |
  | `GYL_FORWARD_PRE_HOSPITAL_SYSTEM` | `false` | 院前急救不转发，与 feature 开关成对开启 |
  - 逐域灰度：一次只把一个域从 `false` 切到 `true`，观察无异常再切下一个
- [ ] `GYL_SCS_REFRESH_ASYNC=true`（prod 当前值）→ 异步刷新已启用，**必须启用 `refresh_queue` worker 的 cron 行**，否则 HTTP 投递的任务没人消费
- [ ] `logs/` 目录存在且可写；`logs/prometheus_multiproc/` 由启动脚本自动创建

## 步骤 3：启动在线服务

```bash
cd /home/gyl/ns_service
./deploy/stop_gylapi.sh
./deploy/start_gylapi.sh
./deploy/healthcheck.sh
```

- [ ] 启动后 `healthcheck.sh` 返回 `gylapi healthy`（liveness + readiness 都 200）
- [ ] 重复执行 `start_gylapi.sh` 不会重复拉起（PID 幂等）
- [ ] 查看启动日志无异常：`tail -n 100 logs/gylapi-stdout.log`（gunicorn/uvicorn 自身日志，启动时一条 `env=... bind=... workers=...`）
- [ ] 查看业务日志：`tail -n 100 logs/gylapi.log`（JSON，已精简冗余字段）
- [ ] 确认未影响 `main_mz.py:6094` 和老 Flask `8080/6092`

日志说明（2026-12-09 优化）：
- stdout 与文件统一 JSON（`GYL_LOG_CONSOLE_FORMAT=json` / `GYL_LOG_FILE_FORMAT=json`）；本地 `local` 保持 `text` 便于人眼排查。
- gunicorn/uvicorn 自身日志（`errorlog="-"` 走 stderr）由 `start_gylapi.sh` 的 `2>&1` 收进 `logs/gylapi-stdout.log`，与业务日志 `gylapi.log` 分离；uvicorn.access 已关闭。**启动时会打一条 `gylapi startup env=... bind=... workers=...`，env 只在这里看，业务日志不再逐行带 env。**
- **成功请求完全不打访问日志**（gylapi 与 gyl_forward 两侧都不打）；只在 HTTP >=400、业务 `code=50000`、未捕获异常时打一条 WARNING 级 `http_access_failed`，附 `method`/`path`/`status`/`duration_ms`/`params`/`business_code`。流量量、耗时仍由 `gylapi_http_requests_total` / `gylapi_http_request_duration_seconds` 全量统计，不受影响。需要核对成功请求的转发走向时开 `GYL_FORWARD_TRACE=true` 看 `route_decision`。
- **业务可预期错误不打 ERROR / WARNING**（2026-12-22）：校验失败、归档状态、限流冷却、云签业务码（如 20002 未登录）等前端已有明确反馈的错误，统一抛 `api.legacy.BusinessError`，`respond` 给响应加内部标记头 `x-gyl-expected-failure`（middleware 移除后不暴露给客户端），业务层不打 ERROR、middleware 跳过 `http_access_failed`。真系统异常（DB/网络/配置/未知错误）仍完整记录原因 + 类型 + `location`。缺参（`Missing parameter`）降级为 DEBUG。
- JSON 固定字段为 `ts`/`level`/`message`（`message` 是错误原因载体，永远输出），`WARNING+` 额外带 `location`（相对路径:行号 函数，一个字段定位源码）。`ts` 为本地时间 `YYYY-MM-DD HH:MM:SS`；`request_id`/`env`/`pid`/`client_ip`/`user_agent`/`event` 不再逐行打印（request_id 仍在响应头 `X-Request-Id`）。
- `GYL_LOG_COMPACT=on`（默认）：省去 `logger`/`service`/`host` 等固定字段；设 `off` 可恢复全字段。
- 业务失败指标 `gylapi_business_failure_total{method,route}` 专门统计 HTTP 200 但 `code=50000` 的旧契约失败，用于告警（仅看 HTTP status 无法发现）。

## 步骤 4：验证

- [ ] `/health/ready` 返回的 `env` 为 `prod`，各探针状态正常（DB / Redis / SCS 依赖）
  ```bash
  curl -s http://127.0.0.1:6099/health/readiness   # 端口按步骤 0 的结论调整
  ```
- [ ] 指标可访问：`curl -s http://127.0.0.1:6099/metrics | head`，确认 4 个 worker 的 `gylapi_http_*` 计数都在（多进程聚合生效）
- [ ] 指标中文元数据：`curl -s http://127.0.0.1:6099/metrics-metadata`
- [ ] 看板可打开：`http://<host>:6099/dashboard`，「只看模块」下拉能列出 `scs` / `http` 等
- [ ] 各迁移域抽查 1-2 个真实接口，对比新旧响应契约（`code` / `data` / `res` 结构）一致
- [ ] 确认路由快照无意外变化（新增路由需 `GYL_UPDATE_SNAPSHOTS=1` 显式更新，不要自动吞掉）

## 步骤 5：定时任务切换（切流铁律）

**必须先注释老任务，再启用新任务；两边同时跑会双写。**

- [ ] 注释老 crontab 行（按生产实际内容）：
  ```bash
  # */30 * * * * cd /home/gyl/312 && python3 ... auto_sync.py ...
  ```
- [ ] **医生职称同步**：老实现是老 Flask 进程内的 APScheduler（`gylmodules/gylschedule_task.py:321` 的 `add_job(fetch_doctor_title, ...)`），不是 crontab。启用新 cron 前必须注释该行**并重启老 Flask 服务**
- [ ] 安装新 crontab（普通用户，不加 `-u`）：`crontab deploy/crontab.example` 或 `crontab -e`，用 `crontab -l` 确认
- [ ] 手动跑一次三个入口，退出码均为 0：
  ```bash
  cd /home/gyl/ns_service
  export GYL_CONFIG_DIR=/home/gyl/ns_service/config GYL_LOG_DIR=/home/gyl/ns_service/logs
  /home/gyl/.conda/envs/312/bin/python -m gylapi.api.shift_change.task
  /home/gyl/.conda/envs/312/bin/python -m gylapi.api.shift_change.doctor_title_task
  /home/gyl/.conda/envs/312/bin/python -m gylapi.api.discharge_risk.auto_sync
  ```
- [ ] 异步刷新启用时，确认 `refresh_queue` worker 的 cron 行已开（每分钟驱动）
- [ ] 观察 1-2 个调度周期，确认无双写、无超时，再彻底删除老行
  - `tail -n 100 logs/scheduled_task.log`（import 期报错 / timeout 杀进程）
  - `tail -n 100 logs/gylapi.log`（业务结构化日志）

## 步骤 6：灰度切流（外部运维）

- [ ] 外部网关已配置 `/gyl/*` 按域分流到内部服务；**本项目不产出网关配置**
- [ ] 按域逐个放流量，每个域观察一段时间再放下一个
- [ ] 确认运维已验证网关回切路径（见下方回滚）

## 步骤 7：观察与回滚

上线后重点观察：错误率、接口耗时分位数、分科室失败数、队列积压、定时任务退出码。

**回滚路径：**

| 场景 | 操作 |
|---|---|
| 单个域异常 | 把该域的 `GYL_FEATURE_*` 和 `GYL_FORWARD_*` 改回 `false`，**老 Flask 侧热重载即时生效**；gylapi 侧需重启 |
| 新服务整体异常 | 外部网关把 `/gyl/*` 切回老 Flask `8080/6092`（本目录不操作网关） |
| 定时任务双写 / 异常 | 注释新 cron 行、恢复老行；医生职称同步还要恢复老 APScheduler 并重启老服务 |
| 应用版本回退 | 覆盖回上一版代码后 `stop_gylapi.sh` → `start_gylapi.sh` → `healthcheck.sh`；**不要覆盖 `config/` 和 `logs/`** |

---

## 已踩过的坑（重点复查）

1. **缺依赖**：conda 312 没装 `pydantic-settings` / `prometheus-client`，worker 启动即失败（退出码 3），且 `worker_exit` 钩子会再抛一个异常掩盖主因。
2. **执行位丢失**：脚本拷到服务器后没有 `x` 位，需 `chmod +x` 或用 `bash xxx.sh` 调用。
3. **端口不一致**：曾因 gunicorn 写死 8083、转发/探活用 6099 导致上线失败；现已通过 `GYL_BIND` 区分本地 8083 / 线上 6099，上线前仍按步骤 0 核对三处一致。
4. **配置模板不存在**：`config/` 下没有 `*.example`，别照着过时文档 `cp`。
5. **异步刷新没人消费**：`GYL_SCS_REFRESH_ASYNC=true` 时必须同时启用 `refresh_queue` worker。
6. **医生职称双写**：老实现是 APScheduler 不是 crontab，必须注释+重启老服务。
7. **配置漂移**：4 个 worker 各自在读配置时取快照；改配置必须重启全部 worker 才一致（`gyl_forward` 侧则每请求热重载）。

## 本地验证（上线前先在本地过一遍）

```bash
python -m pytest gylapi/tests -q
python -m compileall -q gylapi
```
