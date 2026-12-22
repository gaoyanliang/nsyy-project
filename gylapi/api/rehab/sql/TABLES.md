# 康复系统表结构说明

范围：`gylapi/api/rehab` 域，现行 **24 张表**（`rehab_special_item` 已废弃改常量、`rehab_assess_session` 已废弃，见下表），均在库 `nsyy_gyl`（沿用 `GYL_DB_*` 配置）。
分三个模块：`rehab_schema.sql`（排班 6 张）、`rehab_clinical_schema.sql`（临床业务 13 张 + 2 张废弃）、
`rehab_forms_schema.sql`（电子文书 5 张）。三份建表脚本均为 `CREATE TABLE IF NOT EXISTS`，可重复执行；
部分存量升级列通过 `information_schema` 判空后 `ALTER`，同样幂等。

三个标识符务必区分（R17）：
- `patient_id` 住院号 —— 同一患者跨多次入院稳定不变，是"同一个患者"的聚合键；
- `visit_no` 病人住院id —— 一次入院唯一，多次入院不同；
- `visit_seq` 住院次数 —— 第几次入院，用于时序排序与"第N次住院"展示。

---

## 一、排班模块（rehab_schema.sql，6 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_staff` | 人员档案：一部(12496)/二部(12497)治疗师与评估师，含 HIS 账号（文本保留前导 0）、入职/离职日期、年假天数。兼岗按自然人去重取主档案。 | 名单导入 `importer` + 页面增删改 `router/staff` | `store` 排班生成、`service` |
| `rehab_calendar` | 排班日历例外日，**只存**节假日(holiday)与调休补班(makeup_workday)；普通工作日/周末由 `weekday()` 推导，不逐年配置。 | 回填 `backfill` 按 `calendar_data` 写入，区间重建 | 前端周视图表头标记、调休额度来源日期命名 |
| `rehab_schedule` | 排班明细，最小粒度=人×半天(AM/PM)。`slot_type` 含 admin/duty/comp_leave/annual_leave；`source`=generated/manual 区分回填与人工；含夏冬时段。 | `backfill` 回填 + 周视图人工编辑 `store.upsert_schedule` | `GET /rehab/schedule/week` 周视图 |
| `rehab_comp_credit` | 调休额度台账：值班半天折算成额度，`valid_from/until` 是消费窗口（次日起 1 自然月、跨年清零）。由 `rehab_schedule.credit_key` 关联，优先消费整天。 | 排班生成/人工编辑联动 `service.credit_window` | 调休消费联动、剩余额度统计 |
| `rehab_change_log` | **全域审计日志**：名单导入/增删改、排班生成/编辑/删除、回填、以及临床/文书写操作，均与业务同事务写入。记录操作人、动作、目标、前后值（编辑文书的字段级 diff 存 `after_value.diff`）。 | 所有写操作统一经 `RehabStore._log_change` | `GET /rehab/change-log`「操作记录」页 |
| `rehab_admin` | 管理员名单：3 位种子超级管理员(is_super=1)，可增删普通管理员；接口 `operator` 姓名 + 可选 `his_account`/`oa_username`/`emp_nub` 任一命中即放行（OA 嵌入后登录人姓名可能不在表内），空值不参与匹配；普通管理员只能改业务数据。 | 种子 SQL + `router/admin` | `store.is_admin/is_super_admin` 权限校验 |

> 已废弃：`rehab_batch`（批次表与 batch_id 已删，回填改为按日期区间重建）。

---

## 二、临床业务模块（rehab_clinical_schema.sql，15 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_visit` | 住院就诊主数据（HIS 同步）：住院号、病人住院id、住院次数、科室/病区/床号、性别/年龄、入出院诊断、入院/出院日期。 | HIS 同步 `sync_job` / 导入脚本 | 患者列表、工单/分配补患者信息、历史记录 |
| `rehab_order` | 康复项目医嘱（幂等键=his_order_id+his_version）：长嘱/临嘱、项目编码名称、起止时间、频次、状态、历史异常标记、原始 JSON。 | HIS 同步 `sync_job` | 医嘱→治疗计划、历史患者树 |
| `rehab_sync_state` | 医嘱抓取增量游标：记录上次成功抓取的最大值（如 `rehab_order_update_time`）。当前 0 行属正常（尚未跑增量同步）。 | `sync_job` 增量抓取 | `sync_job` 下次抓取起点 |
| `rehab_care_plan` | 治疗计划，**一条医嘱一个**：项目、类型、起止、计划/已完成次数与天数、状态。 | 医嘱同步时派生 / 历史导入 | 康复记录"医嘱→计划→明细"树、结束治疗 |
| `rehab_assess_mapping` | 通用评定单映射：科室 + 诊断(ICD 前缀/关键词) → 候选文书模板（13 份），含优先级与启用位。 | 康复主数据页「评定单映射」增删改/启停（`POST /rehab/clinical/assessment/mapping/save|toggle`）+ 重建种子 `config/seed` | `rules.match_general_template` 选模板 |
| ~~`rehab_special_item`~~ **已废弃（2026-12-19）** | 原三类特殊项目配置表。**不再建表/写表/读表**：判定改用 `clinical_config.SPECIAL_KEYWORDS/PRIORITY/CANDIDATES` 不可变常量，`rules.detect_special()` 纯常量匹配。存量库若有该表（3 行），确认无引用后可手动 DROP。 | 无（新库不再建） | 无（常量直读） |
| `rehab_assessment` | 评定单实例：普通一份 + 特殊命中各一份，记录 kind、special_type、模板候选、分期数、pick_mode、guardrail、原因。 | 计划派生 / 人工 | 工单待办、评定列表 |
| ~~`rehab_assess_session`~~ | **已废弃**：原设计按 phase_count 建初/中/末期会话，但生产从不读取，`due_date`/`form_session_id` 从未填充；期别实际存 `rehab_form_record.period`，进度走 `rehab_task`，阶段数存 `rehab_assessment.phase_count`。存量表未删，确认无引用后可 DROP。 | 无（仅历史导入脚本曾写，已清理） | 无 |
| `rehab_treatment_cycle` | 长嘱治疗记录单周期（临嘱无）：plan_id、序号、起止、关联的记录单会话、状态。 | 计划派生 / 历史导入 | 治疗记录滚动追加 |
| `rehab_treatment_log` | 滚动治疗记录：每次执行的日期、staff、内容 JSON、关联 `form_record_id`、来源、收费项目、执行科室。历史导入用 `created_by=history_import`。 | 历史导入脚本 / 手动新增 | 康复记录治疗明细、工单是否治疗判断 |
| `rehab_assignment` | 每日治疗分配：日期、时段、患者、就诊、计划、员工、岗位、来源、分数、开始状态（是否已执行）。 | 排班分配算法 / 演示脚本 | 康复工单治疗待办、主数据"分配与调换" |
| `rehab_swap_request` | 未开始任务调换申请：日期、发起/接收员工、分配ID串、状态、发起/决定时间与操作人。 | 工单"调换"操作 | 主数据待确认调换列表 |
| `rehab_task` | 待办中心：系统派生任务统一队列（首次/中期/末期评定、待签名、待选模板、待复核、调班申请），含指派人、到期、状态、备注。 | 各业务派生 | 康复工单统一待办列表 |
| `rehab_sign_log` | 医生/患者签名留痕：业务类型/ID、签名人类型/账号/姓名/职称、签名图片与数据、签名时间。当前 0 行属正常（内联签名启用后按业务写入）。 | 签名服务内联调用 `gylapi/api/signing` | 签名审计追溯 |
| `rehab_treatment_item` | 治疗项目主数据：项目编码/名称、治疗方案、启用位、单次时长(分钟)，含维护人与时间。 | Excel 217 项导入 / 页面维护 | 项目下拉、时长计算 |

---

## 三、电子文书模块（rehab_forms_schema.sql，5 张）

| 表 | 作用 | 数据来源 / 写模块 | 主要读模块 |
|---|---|---|---|
| `rehab_form_group` | 文书分组：目前只有 `rehab_forms` 一组，模板按 `group_code` 归类。 | 配置种子 | 模板列表分组 |
| `rehab_form_template` | **模板版本**：`sheet_code + version` 唯一，`schema_json` 存整张单的块/单元格/字段定义；不可原地改，每次保存生成新版本，发布只影响新填单。`template_type`=his(导入)/custom(自建)；含软删除(deleted)。当前 57 行，其中 36 行为软删除老版本（5 个仍被历史单据引用，不能物理删）。 | 设计器保存/发布/删除 `forms` | 填单渲染、模板列表 |
| `rehab_form_session` | 填单会话：按患者/就诊/阶段(stage)建立一次会话，下挂多张单据记录；status 随提交/签名同步。 | 在线填单 / 历史导入 | 患者文书聚合 |
| `rehab_form_record` | **填写记录**：字段 key → `values_json`（动态行 key 带行序号）+ 渲染所用 `form_version`（历史单不随模板改版变化）。`revision` 递增；`status`=draft/submitted/signed；签名留痕；`period` 区分普通单('')与评定初/中/末期(initial/mid/final)；唯一键 `(session_id,template_id,period,revision)`。编辑原地升 revision，字段级 diff 写审计。 | 填单保存/提交/编辑 `forms/store` | 康复记录单据预览与编辑、历史对比 |
| `rehab_form_preset_pref` | 评分预设/收藏偏好：**全科共享**（不按操作人隔离），`pref_key`=score_override/favorite/common_rows，替代浏览器 localStorage，换电脑仍一致。 | 设计器/填单页保存 | 表单评分预设与收藏 |

---

## 四、说明

- 所有写操作统一写 `rehab_change_log` 审计，与业务数据同事务，业务提交才留痕。
- 空表说明：`rehab_sync_state`、`rehab_sign_log` 当前 0 行是正常状态（见上表），代码在用，不能删。
- 软删除模板 `rehab_form_template.deleted=1` 的 36 行：5 个仍被历史单据引用，其余物理清理前需确认不再回溯老版本。
- 表与字段的权威定义以三份 `.sql` 脚本为准；本文仅作快速查阅索引。
