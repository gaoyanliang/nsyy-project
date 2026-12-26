# 康复系统表结构说明

范围：`gylapi/api/rehab` 域，现行 **23 张表**，均在库 `nsyy_gyl`（沿用 `GYL_DB_*` 配置）。
分块：`rehab_schema.sql`（排班 6 张）、`rehab_clinical_schema.sql`（临床业务 12 张）、
`rehab_forms_schema.sql`（电子文书 5 张）、`rehab_order_void.sql`（医嘱作废 1 张，可并入临床组执行）。
四份建表脚本均为 `CREATE TABLE IF NOT EXISTS`，可重复执行；部分存量升级列通过 `information_schema` 判空后 `ALTER`，同样幂等（2026-12-26 在临时空库连跑两遍验证：仅建出 23 张 rehab 表，无废弃表残留）。

> 2026-12-26 更新：上位清理（`treat_log`/`cycle`/`special_item`/`assess_session`/`batch` 已不在现行表内）→ 现有 **23 张表**。上线 SQL 见 `output/sql/rehab_sync_20261226.sql`（清理线上 + 建最新结构 + 全量同步本地数据，已验证）。

三个标识符务必区分（R17）：
- `patient_id` 住院号 —— 同一患者跨多次入院稳定不变，是"同一个患者"的聚合键；
- `visit_no` 病人住院id —— 一次入院唯一，多次入院不同；
- `visit_seq` 住院次数 —— 第几次入院，用于时序排序与"第N次住院"展示。

---

## 一、排班模块（rehab_schema.sql，6 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_staff` | 人员档案：一部(12496)/二部(12497)治疗师与评估师，含 HIS 账号（文本保留前导 0）、入职/离职日期、年假天数。兼岗按自然人去重取主档案。本地 159 行。 | 名单导入 `importer` + 页面增删改 `router/staff` | `store` 排班生成、`service` |
| `rehab_calendar` | 排班日历例外日，**只存**节假日(holiday)与调休补班(makeup_workday)；普通工作日/周末由 `weekday()` 推导，不逐年配置。本地 73 行。 | 回填 `backfill` 按 `calendar_data` 写入，区间重建 | 前端周视图表头标记、调休额度来源日期命名 |
| `rehab_schedule` | 排班明细，最小粒度=人×半天(AM/PM)。`slot_type` 含 admin/duty/comp_leave/annual_leave；`source`=generated/manual 区分回填与人工；含夏冬时段。本地 124,854 行。 | `backfill` 回填 + 周视图人工编辑 `store.upsert_schedule` | `GET /rehab/schedule/week` 周视图 |
| `rehab_comp_credit` | 调休额度台账：值班半天折算成额度，`valid_from/until` 是消费窗口（次日起 1 自然月、跨年清零）。由 `rehab_schedule.credit_key` 关联，优先消费整天。本地 1,073 行。 | 排班生成/人工编辑联动 `service.credit_window` | 调休消费联动、剩余额度统计 |
| `rehab_change_log` | **全域审计日志**：名单导入/增删改、排班生成/编辑/删除、回填、以及临床/文书写操作，均与业务同事务写入。记录操作人、动作、目标、前后值（编辑文书的字段级 diff 存 `after_value.diff`）。本地 1,035 行。 | 所有写操作统一经 `RehabStore._log_change` | `GET /rehab/change-log`「操作记录」页 |
| `rehab_admin` | 管理员名单：3 位种子超级管理员(is_super=1)，可增删普通管理员；接口 `operator` 姓名 + 可选 `his_account`/`oa_username`/`emp_nub` 任一命中即放行（OA 嵌入后登录人姓名可能不在表内），空值不参与匹配；普通管理员只能改业务数据。本地 3 行。 | 种子 SQL + `router/admin` | `store.is_admin/is_super_admin` 权限校验 |

> 已清理遗留表：`rehab_batch`（批次表与 batch_id 已删，回填改为按日期区间重建）。

---

## 二、临床业务模块（rehab_clinical_schema.sql 12 张 + rehab_order_void.sql 1 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_visit` | 住院就诊主数据（HIS 同步）：住院号、病人住院id、住院次数、科室/病区/床号、性别/年龄、入出院诊断、入院/出院日期。本地 1,449 行。 | HIS 同步 `sync_job` / 导入脚本 | 患者列表、工单/分配补患者信息、历史记录 |
| `rehab_order` | 康复项目医嘱（幂等键=his_order_id+his_version）：长嘱/临嘱、项目编码名称、起止时间、频次、状态、历史异常标记、原始 JSON。本地 3,934 行。 | HIS 同步 `sync_job` | 医嘱→治疗计划、历史患者树 |
| `rehab_sync_state` | 医嘱抓取增量游标：记录上次成功抓取的最大值（如 `rehab_order_update_time`）。当前 1 行。 | `sync_job` 增量抓取 | `sync_job` 下次抓取起点 |
| `rehab_care_plan` | 治疗计划，**一条医嘱一个**：项目、类型、起止、计划/已完成次数与天数、状态、下次治疗时间 `next_treat_at`。本地 3,934 行。 | 医嘱同步时派生 / 历史导入 | 康复记录"医嘱→计划→记录单"树、结束治疗 |
| `rehab_assess_mapping` | 通用评定单映射：科室 + 诊断(ICD 前缀/关键词) → 候选文书模板，含优先级与启用位。本地 13 行。 | 康复主数据页「评定单映射」增删改/启停（`POST /rehab/clinical/assessment/mapping/save|toggle`）+ 重建种子 `config/seed` | `rules.match_general_template` 选模板 |
| `rehab_assessment` | 评定单实例：普通一份 + 特殊命中各一份，记录 kind、special_type、模板候选、分期数、pick_mode、guardrail、原因。本地 1,613 行。 | 计划派生 / 人工 | 工单待办、评定列表 |
| `rehab_assignment` | 每日治疗分配：日期、时段、患者、就诊、计划、员工、岗位、来源、分数、开始状态（是否已执行）。本地 2 行。 | 排班分配算法 / 演示脚本 | 康复工单治疗待办、主数据"分配与调换" |
| `rehab_swap_request` | 未开始任务调换申请：日期、发起/接收员工、分配ID串、状态、发起/决定时间与操作人。本地 0 行。 | 工单"调换"操作 | 主数据待确认调换列表 |
| `rehab_task` | 待办中心：系统派生任务统一队列（首次/中期/末期评定、待签名、待选模板、待复核、调班申请），含指派人、到期、状态、备注；`active_key` 为 STORED 生成列（唯一键）。本地 2 行。 | 各业务派生 | 康复工单统一待办列表 |
| `rehab_sign_log` | 医生/患者签名留痕：业务类型/ID、签名人类型/账号/姓名/职称、签名图片与数据、签名时间；`revoked_at/revoked_by` 为撤销标记（NULL=有效），撤销只打标不删行，CA 原文与时间戳保留。本地 0 行（内联签名启用后按业务写入）。 | 签名服务内联调用 `gylapi/api/signing` | 签名审计追溯 |
| `rehab_treatment_item` | 治疗项目主数据：项目编码/名称、治疗方案、启用位、单次时长(分钟)，含维护人与时间。本地 217 行。 | Excel 导入 / 页面维护 | 项目下拉、时长计算 |
| `rehab_order_void` | 医嘱作废记录：`his_order_id`、患者/就诊/项目、作废原因、操作人、作废时间；有效医嘱判定时作废医嘱不计。本地 0 行。 | 医嘱作废管理页 / 同步跳过逻辑 | 医嘱有效性过滤 `void_filter_sql` |

> 已停用并删除（2026-12-25 起不再建表/写表/读表，上线 SQL 内含 `DROP TABLE IF EXISTS` 兜底）：
> - `rehab_treatment_log` —— 执行明细不再落表，治疗事实只来自治疗记录单 `rehab_form_record`（`schema.sheet.kind=log`）；
> - `rehab_treatment_cycle` —— 长嘱记录单周期表，与执行明细表配套，明细表删除后无业务意义；
> - `rehab_special_item` —— 特殊项目判定改用 `clinical_config` 不可变常量；
> - `rehab_assess_session` —— 年份/阶段会话设计作废，期别存 `rehab_form_record.period`，进度走 `rehab_task`，阶段数存 `rehab_assessment.phase_count`。

---

## 三、电子文书模块（rehab_forms_schema.sql，5 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_form_group` | 文书分组：目前只有 `rehab_forms` 一组，模板按 `group_code` 归类。本地 1 行。 | 配置种子 | 模板列表分组 |
| `rehab_form_template` | **模板版本**：`sheet_code + version` 唯一，`schema_json` 存整张单的块/单元格/字段定义；不可原地改，每次保存生成新版本，发布只影响新填单。`template_type`=his(导入)/custom(自建)；含软删除(deleted)。本地 20 行（sheet_code 已按新规则 `copy_<8位hex>` 重置，版本均为 1）。 | 设计器保存/发布/删除 `forms` | 填单渲染、模板列表 |
| `rehab_form_session` | 填单会话：按患者/就诊/阶段(stage)建立一次会话，下挂多张单据记录；status 随签名同步。本地 5,974 行。 | 在线填单 / 历史导入 | 患者文书聚合 |
| `rehab_form_record` | **填写记录**：字段 key → `values_json`（动态行 key 带行序号）+ 渲染所用 `form_version`（历史单不随模板改版变化）。`revision` 递增；`status`=submitted（保存即可签名）/signed（CA 签名生效），draft 仅存量兼容；签名留痕 `signed_at/signed_by`；`period` 区分普通单('')与评定初/中/末期(initial/mid/final)；唯一键 `(session_id,template_id,period,revision)`。`period` 存 `his_order_id`（运行期按 visit_no+period 关联医嘱）。本地 5,973 行。 | 填单保存/编辑/签名 `forms/store` | 康复记录单据预览与编辑、历次评估对比 |
| `rehab_form_preset_pref` | 评分预设/收藏偏好：**全科共享**（不按操作人隔离），`pref_key`=common_rows/favorite/score_override，替代浏览器 localStorage，换电脑仍一致。本地 2 行。 | 设计器/填单页保存 | 表单评分预设与收藏 |

---

## 四、上线同步与说明

- **上线同步**：`output/sql/rehab_sync_20261226.sql` 单份可执行 SQL —— `DROP TABLE IF EXISTS`（5 张历史废弃表 + 23 张现行表）→ 逐表 `SHOW CREATE TABLE` 最新结构 → `LOCK TABLES ... WRITE` 显式写入全部列（含 `created_at/updated_at/op_time`，保留历史时间戳；跳过 VIRTUAL/STORED 生成列）导本地全量数据（23 表、150,332 行，脚本约 35.7MB）。
  - 执行：先停写入口并备份线上库，然后 `mysql -h <host> -P 3306 -u gyl -p nsyy_gyl < rehab_sync_20261226.sql`；执行后可重复执行（幂等）。
  - 校验：本机 MySQL 验证库实测导入成功，表数 23、行数与 DDL 与本地逐表一致；在含废弃表 + 脏数据的库上重跑可正确清理。
- 所有写操作统一写 `rehab_change_log` 审计，与业务数据同事务，业务提交才留痕。
- 空表说明：`rehab_sign_log`、`rehab_order_void`、`rehab_swap_request` 当前 0 行属正常状态（代码在用，不能删）。
- 表与字段的权威定义以四份 `.sql` 脚本（+ `rehab_order_void.sql`）为准；本文仅作快速查阅索引。
