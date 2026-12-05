# GYL 定时任务（无管理员权限版）

本目录是 GYL 定时任务的**唯一入口**。当前生产环境**没有 sudo 权限**，因此主方案是**普通用户自己的 crontab**，不是 systemd timer。

在线服务（启停脚本、探活）在 `deploy/gyl/`；定时任务从那里独立出来，避免把"请求处理"和"后台调度"混在同一处维护。

路径约定（单目录部署，无 sudo）：项目根 `/home/gyl/ns_service`，Python `/home/gyl/.conda/envs/312/bin/python`，配置 `/home/gyl/ns_service/config/`，日志 `/home/gyl/ns_service/logs/`。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `crontab.example` | **主方案**：可直接复制安装的 crontab 行（无需 sudo） |
| `README.md` | 本说明 |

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
crontab deploy/scheduled_task/crontab.example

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

## 已知限制

- 交接班已切到全局 `Database`，`GYL_DB_ENABLED=false` 时 cron 顶层会失败并以非零码退出（便于监控发现）；配置关闭 DB 后不要启用对应 cron 行。
- `refresh_shift_data` 默认仍是同步长任务（受 gunicorn 60 秒超时影响）。如需后台化，把 `GYL_SCS_REFRESH_ASYNC=true` 并启用 `crontab.example` 里的 `refresh_queue` worker 行，前端改用 `/scs/refresh_shift_data_status?task_id=` 轮询。
- 分科室失败会被聚合为任务级失败并以非零码退出；单个科室失败不影响其他科室继续跑的老语义保留。
- 本目录不提供网关/负载配置；灰度分流由外部运维负责。
- 未附带 `logrotate` 配置：`scheduled_task.log` 需按需手动清理，或由系统已有 logrotate 规则接管。
