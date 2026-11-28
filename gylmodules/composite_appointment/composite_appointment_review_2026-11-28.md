# 综合预约模块 Review 与问题诊断报告

- 模块：`gylmodules/composite_appointment`
- 日期：2026-11-28
- 说明：本报告仅做静态代码审查与诊断，**未改动任何代码**

---

## 一、模块总评

| 文件 | 职责 |
|---|---|
| `appt_config.py` | 常量、Redis key、预约状态字典 |
| `ca_server.py` (~98KB) | 核心服务：缓存、可预约数量、报表、**定时任务与自动复制** |
| `composite_appointment_router.py` | Flask 路由层 |
| `sched_manage.py` | 排班 CRUD、复制、缓存刷新 |
| `update_doc_scheduling.py` | 从 HIS 同步当日坐诊医生、按登录 IP 修正排班医生 |
| `guahao_report.py` | 挂号报表 |
| `sql/*.sql` | 6 张表 DDL |

整体评价：功能覆盖完整，缓存分层思路（近 7 天预计算 + Redis）是对的，DbUtil 也已有重试/超时改造。但存在三类结构性问题：

1. **两套 DbUtil 并存**：`ca_server.py` 用旧版 `db_utils.DbUtil`（失败返回 `-1/None/()`，静默吞错），`sched_manage.py` 用新版 `db_utils_new.DbUtil`（有超时、重试、慢查询日志）。行为不一致。
2. **SQL 全部 f-string 拼接**，无参数化；库名 `nsyy_gyl`、大量魔法数字硬编码。
3. **写操作返回码普遍不校验**，失败被当成成功，问题难以定位。

---

## 二、问题 1：自动复制下周排班偶发失效

### 调用链

```
gylschedule_task.schedule_task()  (每天 04:50 cron)
  └─ ca_server.run_everyday()
       └─ ca_server.auto_copy_schedule()          ca_server.py:2117
            ├─ count(*) >= 下周一的排班             ca_server.py:2130
            ├─ copy_schedule(..., 'doctor')        ca_server.py:2134
            └─ copy_schedule(..., 'room')          ca_server.py:2142
```

### 根因（按确定性排序）

**① 预检条件无上界 —— 解释"偶发 + 越用越频繁"（主因）**

```python
# ca_server.py:2130-2132
query_sql = f"select count(*) from nsyy_gyl.appt_schedules_doctor " \
            f"where shift_date >= '{next_week_start.strftime('%Y-%m-%d')}'"
if db.query_one(query_sql).get('count(*)') == 0:
    copy_schedule(...)
```

`>= 下周一` 没有上界。只要未来**任意一天**（不限下周）存在排班记录，count 就不为 0，自动复制被整体跳过。现实中只要有人手动排了下下周、或某次复制产生了更远期的记录，此后自动复制**永久停摆**。使用时间越长，未来有数据的概率越高 —— 与"有时候失效且越来越频繁"完全吻合。

对比：`copy_schedule` 内部的目标检查（sched_manage.py:149）是 `target ~ target+7`，有上界、本身正确。**两层判断口径不一致，外层把内层挡死了。**

**② 按医生复制的 JOIN 放大（sched_manage.py:157-159）**

```sql
select ds.did, ds.shift_date, ds.shift_type, ds.status
FROM appt_schedules_doctor ds
LEFT JOIN appt_schedules s ON ds.did = s.did      -- 只按 did，缺日期/班次
WHERE ds.shift_date BETWEEN ...
```

一个医生在 `appt_schedules` 中有 N 条历史排班，源数据就被放大 N 倍。随时间推移 N 单调增长，结果集爆炸，最终触发 `executemany` 超时 / 内存压力。

另：`condition_sql` 用别名 `s.did / s.rid / s.pid`；在按医生复制时 `s` 指向 `appt_schedules`，而预检语句中 `s` 指向 `appt_schedules_doctor`（该表无 `rid/pid` 列），手动按项目复制时会直接 SQL 报错。

**③ 失败被静默吞掉**

- `execute_many()` 失败返回 `-1`，`copy_schedule` 不看返回值（sched_manage.py:179）。
- `query_all()` 失败返回 `()`，被当成"源排班为空"，插入空列表后正常返回。
- 旧版 `query_one()` 失败返回 `None`，`None.get('count(*)')` 抛 `AttributeError`，被 `run_everyday` 的大 try 捕获后**连带跳过所有缓存更新**。

失效发生时日志里往往只有一行 `定时任务执行失败`，无堆栈、无上下文。

**④ 无幂等标记 / 无重试 / 无补偿**

cron 单次执行、无 `coalesce/misfire_grace_time` 配置；失败只能等次日，而次日预检条件可能仍不满足。`run_everyday` 用一个大 try 包住全部逻辑，复制失败会拖垮整个每日缓存刷新。

---

## 三、问题 2：两张排班表持续膨胀、影响性能

### 数据证据（来自 DDL，2026-11-28 导出）

| 表 | AUTO_INCREMENT | 唯一键 |
|---|---|---|
| `appt_schedules` | 151,385 | `(rid, shift_date, shift_type)` |
| `appt_schedules_doctor` | **44,300,796** | `(did, shift_date, shift_type)` |

相差约 293 倍。注意：自增值 ≠ 实际行数，需 `SHOW TABLE STATUS` + `COUNT(*)` 确认真实规模；但异常量级本身已说明存在大量无效写入。

### 根因

**① 全库无任何排班清理逻辑**

grep 确认：整个 `gylmodules` 下无 `DELETE/TRUNCATE appt_schedules*`。排班按日期无限累积，而在线业务只关心当天与近 7 天，历史数据只增不减。

**② `INSERT IGNORE` / `ON DUPLICATE KEY UPDATE` 持续消耗自增值**

InnoDB 中，唯一键冲突的 `INSERT IGNORE` 仍会推进自增计数器。结合问题 1 的 JOIN 放大 + 每周自动复制 + 人工复制，大量"冲突-忽略"操作把 `dsid` 推到 4430 万，同时让唯一键 B+ 树不断分裂、碎片化。

**③ 索引覆盖不足 + 高频全表扫描**

- 两表都只有 `idx_shift_date` 和各自唯一键，**没有 `pid` 索引**。
- `ca_server.py:1524` `query_docs_in_the_same_project`：`select did from appt_schedules where pid = X group by did` —— **无日期过滤**，全表扫描；且该函数被项目列表循环调用（ca_server.py:1513）。
- `ca_server.py:1903`、`sched_manage.py:75` 等多处按 `pid` 过滤，均无法命中索引。

**④ 备份放大**：`table_auto_backup.py:34` 把 `appt_schedules_doctor` 写了两次，每天 2/13 点各备份一遍并保留 7 天，表越大 I/O 翻倍；DB 密码明文硬编码。

**⑤ 缓存重建成本**：每次排班变更都会 `update_cache_schedule` → 重建近 7 天缓存（sched_manage.py:415），JOIN 查询若优化器选错驱动表会扫大表。

---

## 四、方案建议（按优先级，均需评审后再动手）

### P0 — 修复复制失效（低风险）

1. **修正预检**：`auto_copy_schedule` 的 `>= next_week_start` 改为 `BETWEEN next_week_start AND next_week_start + 6`，与 `copy_schedule` 内部口径对齐。
2. **改幂等语义**：从"目标周有记录就整体跳过"改为"按天做差集补缺"，避免任何未来日期干扰。
3. **删掉按医生复制的多余 JOIN**：直接查 `appt_schedules_doctor`，不要 left join `appt_schedules`。
4. **校验返回码**：`execute_many` 返回 `-1`、`query_all` 返回 `()`、`query_one` 返回 `None` 时统一抛异常。
5. **拆分 try 块**：`auto_copy_schedule` 独立捕获，失败不影响后续缓存刷新。
6. **加幂等标记**：Redis 记录 `appt:auto_copy:YYYY-Www` 状态，支持追溯与手动补偿。

### P1 — 表膨胀治理（需备份 + 停机窗口评估）

7. **先测量**：`SHOW TABLE STATUS LIKE 'appt_schedules%'` 看真实行数与数据长度；`EXPLAIN` 抓 Top 慢查询。
8. **加索引**：`appt_schedules(pid, shift_date)`、`appt_schedules(did, shift_date)`；覆盖 `query_docs_in_the_same_project` 等查询。
9. **归档历史数据**（三选一）：
   - A. 按 `shift_date` 做 RANGE 月分区，DROP 旧分区（最快、对应用透明，主键需含 `shift_date`）；
   - B. 归档表 + 分批 DELETE（每批 ≤1000 行，避免长事务与主从延迟）；
   - C. 确认无价值后直接清理，保留策略建议"过去 30 天 + 未来 90 天"。
10. **复制改为纯 SQL**：用 `INSERT INTO ... SELECT ... DATE_ADD(shift_date, INTERVAL 7 DAY) ... ON DUPLICATE KEY UPDATE`，消除 Python 端放大与内存问题。
11. **重置自增值**：归档/清理后执行 `ALTER TABLE ... AUTO_INCREMENT=1`（**前提**：确认 `sid/dsid` 未被 `appt_record` 或其他系统引用 —— 当前 DDL 中未见引用，需业务确认）。
12. **修备份脚本**：去掉重复表名，密码移入环境变量。

### P2 — 长期工程质量

13. 统一到 `db_utils_new.DbUtil`，移除静默失败；所有 SQL 参数化。
14. 增加表行数、慢查询、复制任务结果的监控告警。
15. 合并 `appt_schedules` 与 `appt_schedules_doctor` 的职责边界评估（当前 `appt_schedules.status` 已被注释标记"无用"，存在数据双写一致性风险）。

---

## 五、待确认事项

1. `sid / dsid` 是否被 HIS、报表或其他系统作为外键引用？（决定能否重置自增 ID、能否分区）
2. 历史排班（>30 天）是否仍有查询需求？（决定归档保留策略）
3. 线上 `appt_schedules_doctor` 的真实行数与磁盘占用是多少？
4. 是否允许在线 DDL / 是否需要停机窗口？
