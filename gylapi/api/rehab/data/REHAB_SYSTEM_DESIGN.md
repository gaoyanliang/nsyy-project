# 康复系统完整设计稿

> 文档性质：系统设计方案（**不含代码实现**），供评审与需求确认。
> 版本：v2.1 ｜ 日期：2026-12-17 ｜ 基线：当前工作区 `gylapi` 康复模块（排班 + 电子文书）+ `data/HIS康复评定单/`（19 份）与 `data/康复文书2026年12月/`（16 份，暂不纳入）。
> v2.0 由 v1.2 与 2026-12-17 业务确认的 14 条更正、以及真实医嘱导出数据（`data/康复类医嘱.xlsx`，1515 行）融合而成，是一份完整自包含文档；原增量稿已合并删除，以本稿为唯一设计基线。
> **v2.1 变更（2026-12-17）**：① 明确患者标识三层映射——`patient_id`=住院号（同一患者跨多次入院稳定）、`visit_no`=病人住院id（一次入院唯一）、`visit_seq`=住院次数；② 新增 R17「历次评估对比」及 §6.11 设计、§8 接口、§9 页面、§12 Phase 4——同一患者跨多次住院的同类量表分数趋势对比。其余规则与 v2.0 一致，本版作为开发基线。
> **实现偏离（2026-12-19，以代码为准）**：① `rehab_special_item` 配置表已废弃——R6/R11 的三类特殊项目关键词/优先级/候选模板改为 `clinical_config.SPECIAL_KEYWORDS / SPECIAL_PRIORITY / SPECIAL_CANDIDATES` 不可变常量，`detect_special()` 纯常量判定；本文 §3.3/§5/§6.3/§12 中"配置表 rehab_special_item"均指历史设计，实际不建表、不写表。② `rehab_assess_session` 阶段会话表已废弃——本文 §5/§6.8/§6.10/§7 中"阶段会话/N 个 rehab_assess_session"均为历史设计；实际期别存 `rehab_form_record.period`（initial/mid/final），阶段数存 `rehab_assessment.phase_count`，进度与待办走 `rehab_task`，不再建表、不再插行。其余设计不变。
> 范围：康复治疗业务全流程——医嘱抓取 → 治疗计划 → 康复评定 → 治疗执行与记录 → 排程分配 → 待办中心 → 签名留痕。
> v1.2 变更（已并入）：① A1 改为「每一个治疗项目是一个单独的治疗计划」，每次治疗在同一张记录单上**滚动追加**；② 三类特殊康复修订为**吞咽 / 言语 / 认知**，对应 6 份专属评定单；③ 特殊项目**纯按医嘱项目名称模糊匹配**识别（含「吞咽 / 言语 / 认知」即命中），**不用医嘱编码白名单**；④ 通用评定仍按「一次住院一份」；⑤ 文书系统评定单若印有「评定时间 □初期评定 □中期评定 □末期评定」，同一模板在患者会话下存**三份独立记录**，按 `period` 区分（存量模板不动）。
> v1.1 变更（已并入）：术语「评估单」统一为「评定单」；新增 R10 当日任务调换 / 管理员强制调整。
> 关联文档：`HANDOVER.md`（交接与边界）、`gylapi/api/rehab/README.md`（排班规则与文书现状）。

---

## 〇、v2.0 变更总览：14 条业务更正逐条落地

| # | 业务更正 | 设计影响 | 落到本文 |
|---|---|---|---|
| 1 | 医嘱分长嘱 / 临嘱；长嘱长期、有开始时间无结束时间、执行次数不定；临嘱均为一次，**不需要记录单、仅需评定单** | 新增医嘱类型维度；计划是否建记录单按类型分；长嘱次数方案重做 | §3.2、R2/R4/R12/R16、§6.2、§6.5、§6.8 |
| 2 | `病人住院id` = 一次入院唯一标识，多次入院不同 | 确认 `patient_id+visit_no` 中 visit_no 语义，直接取 `病人住院id` | §3.2、§5.2、§6.1 |
| 3 | 医嘱带患者科室和诊断信息 | `rehab_visit` 科室/诊断直接随医嘱入库，无需另查 | §5.2、§6.1 |
| 4 | 一次治疗：历史以执行记录为准（一条执行记录=一条收费记录），新数据由用户手动新增执行记录 | 治疗记录新增「来源」维度；历史导入执行记录、新数据手工录入 | R12/R15、§5.2、§6.5、§6.9 |
| 5 | 特殊项目：医嘱名称含「吞咽/言语/认知」，康复医嘱 `医嘱名称=执行项目名称` | 确认纯名称模糊匹配；`item_name` 直接取医嘱名称列 | R6/R11、§6.1、§6.3 |
| 6 | D=7 归三期；历史次数由执行记录确定；新数据需给方案 | 确认 A2；新增长嘱「按执行记录累计次数」分期方案 | R4、A2、§6.8 |
| 7 | 频率存在一天多次；中期「一半」**先按天数**（非次数） | 中期触发由「次数50%」改「执行天数达阈值」，A6 作废 | R7、§3.4、§6.8 |
| 8 | 康复治疗师/评估师均可看作医生 | 分配/签名角色统一按「医生」处理，弱化 therapist/assessor 二分 | A8、R9、§6.4、§6.10 |
| 9 | 调换只能调换**未开始**的 | R10 增加「未开始」硬约束 | R10、§6.4 |
| 10 | HIS 有评定类医嘱但医生很少下；暂仅按科室+诊断映射；新数据映射不到提示医生选；老数据强制映射但不得离谱（神经≠骨病） | 确认 A5；重写 R5 映射算法 + 新老数据分流 + 大类护栏 | R5、A5、§6.3、§6.7 |
| 11 | 治疗师和评估师理解为一类，都是医生 | 同 #8，术语层统一 | §3.2、§6.4 |
| 12 | 权限并入 OA，由当前登录人 `user_id`/`user_name` 确定，与入参一起传后端 | 操作人来源统一，所有写接口带登录人上下文 | §2.4、§8、§6.10 |
| 13 | 特殊评定单多选一：历史随机选、新数据医生选 | R11 分流；历史随机需可复现（避免每次回填结果不同） | R11、§6.3、§6.7 |
| 14 | 医生签名走交接班签名流程；患者签名暂用 `gylmodules/temp/signature.py` 生成图片 | 新增签名方案章节，医生/患者签名双轨 | §6.10、§5.2、§10 |

> 另据真实数据核对，发现 v1.2 未覆盖/需修正的工程事实，见 §2.5。

---

## 一、这份文档回答什么，不回答什么

**回答**：系统由哪些模块组成、领域对象如何建模、核心业务规则（评定单判定 / 分配 / 待办 / 签名）如何精确定义、数据怎么存、接口怎么开、分几期落地、哪些地方需要业务拍板。

**不回答**：具体代码、前端像素级布局、HIS 侧表结构与字段的实际取值（需现场联调确认）、统计报表的字段口径（沿用 `HANDOVER.md` 5.3 的双轨方案，尚未定字段）。

**一个核心原则**：所有新能力都作为 `gylapi` 进程内的 `rehab` 域扩展，复用现有 DB / Redis / 日志 / 鉴权 / compact 响应契约，**不新建独立服务、不引入新数据库**。

---

## 二、现状盘点：已建成的两块前置能力

设计必须建立在实际能力上，而不是空中楼阁。现有系统已经具备：

### 2.1 排班系统（`rehab` 域，页面 `/rehab-board`）

| 能力 | 现状 |
|---|---|
| 人员档案 | `rehab_staff`：治疗师 `therapist` / 评估师 `assessor`，含科室 `12496/12497`、HIS 账号、入离职日期、年假天数 |
| 排班 | `rehab_schedule`：最小单位半天 `AM/PM`，类型 `admin/duty/comp_leave/annual_leave` |
| 调休 / 年假 | `rehab_comp_credit` 台账，值班 1 半天 = 1 半天额度，有效期次日起 1 自然月、跨年清零 |
| 日历 | `rehab_calendar` 只存节假日 / 补班例外，普通工作日与周末由 `weekday()` 推导 |
| 算法 | `service.py` 纯函数 + `config.py` 不可变常量，多 worker 安全 |
| 权限 / 审计 | `rehab_admin` 管理员表 + `rehab_change_log` 审计，写接口 `confirm=true` |

### 2.2 电子文书系统（`rehab/forms` 域，页面 `/rehab-forms-board`）

| 能力 | 现状 |
|---|---|
| 模板 | `rehab_form_template`：`sheet_code + version` 不可变存储，`schema_json` 描述页 / 块 / 单元格 / 字段 |
| 评定单分期（新） | 模板含「评定时间 □初期评定 □中期评定 □末期评定」三个勾选项时，转换器写 `sheet.period_mode='assess_time'` + `period_fields`，不按 `stages` 拆块；同一患者会话下按 `period=initial/mid/final` 存三份独立 `rehab_form_record`（唯一键含 `period`），各自提交、签名、留历史 |
| 多阶段评定单（存量） | 旧模板 `sheet.stages = initial/mid/final`，块带 `stage`，填单按阶段分别编辑、同一条记录合并保存；新导入不再产生此类模板，存量原样保留 |
| 记录单（log） | `sheet.kind='log'`，「基本信息 + repeat 动态行」，首列日期，支持「新增今日记录」、行可删到 0 |
| 会话 / 修订 | `rehab_form_session`（`patient_id/visit_no/stage`）+ `rehab_form_record`（`revision` 递增、提交只读、签名留痕） |
| 字段 | text/textarea/number/date/radio/checkbox/select/score/computed/image 等；Berg 等预设总分 |
| 已有 docx | **`data/HIS康复评定单/` 19 份真实原单**（通用 13：神经 / 骨病 / 心脏 / 疼痛 / 妇产 / 肿瘤 / 脊髓损伤 / 烧伤 / 帕金森病 / 膝关节置换 / 髋关节置换 / 肺功能 / 盆底；特殊候选 6：吞咽障碍 / 构音障碍 / 失语症(WAB) / MMSE / MOCA认知 / Loewenstein认知功能，均印有初期/中期/末期三期）；另有 `data/康复文书2026年12月/` 16 份带「治疗师」的评定记录表（本次暂不纳入） |

分期单填单交互：模板带三个评定时间勾选项时，填单页显示「初期 / 中期 / 末期」期别 Tab，切 Tab 即加载该期独立记录（记录信息、历史列表均带期别）；保存时自动勾上当前期别、取消另两项，提交/签名只作用于当前期。普通模板不显示期别 Tab，行为完全不变。转换范围仅「带这行的」模板，存量模板不改。

### 2.3 可复用资产清单

| 已有资产 | 在本设计中的用途 |
|---|---|
| `rehab_staff` / `rehab_schedule` | 分配算法的「当日值班人员」输入，**直接读，不复制人员表** |
| `rehab_form_template` 的各评定单模板 | 评定单实例的版式来源，按 `sheet_code` 引用 |
| `rehab_form_session` + `record` | 评定单 / 治疗记录的填写与留痕载体 |
| `log` 模式记录单 | **治疗记录单**的天然形态：一个治疗计划一张单、每次治疗滚动新增一条动态行（R12） |
| `sheet.period_mode='assess_time'` | 新评定单一份模板、三份独立记录的承载（按 `period` 区分） |
| `sheet.stages` 三期机制 | 仅存量评定单继续沿用，不再用于新导入 |
| `rehab_change_log` | 所有新业务写操作的统一审计出口 |
| `call_new_his_pg` + `discharge_risk/auto_sync.py` | HIS 定时抓取的现成范式（增量游标 + cron 入口 + 独立 Session） |
| `global_tools.call_yangcheng_sign_serve` | 交接班签名服务，医生签名直接复用（§6.10） |
| compact 契约 / `confirm=true` / RBAC | 新接口全部沿用，零学习成本 |

### 2.4 必须遵守的硬约束（含 #12 更新）

- FastAPI 同步路由用普通 `def`（DB 同步调用放线程池），不在 `async def` 里做同步 DB。
- gunicorn 4 worker：规则常量用 `tuple/frozenset/MappingProxyType`；禁止模块级可变状态与进程内标志位；互斥靠 Redis / DB。
- 所有写操作与审计同事务；跨模块一致性靠最终一致 + 幂等，不做分布式事务。
- 响应 `{"code":20000,"data":...}` / `{"code":50000,"res":...}`，HTTP 恒 200；日期 `YYYY-MM-DD`。
- 页面改动 Ctrl+F5 生效；后端改动需重启。
- **操作人统一来自当前登录上下文**（#12）：OA 嵌入后由 `user_id`/`user_name` 随入参传入，所有写接口在 compact 契约基础上带 `operator_user_id`/`operator_user_name`，后端写入 `rehab_change_log` 与签名留痕。鉴权主体将来并入 OA，本期应用层仍按现有中间件 + 操作人入参过渡。

### 2.5 真实医嘱数据核对结论（`康复类医嘱.xlsx`，1515 行）

| 列 | 真实字段 | 取值/分布 | 对设计的意义 |
|---|---|---|---|
| A | 病人住院id | 如 7200687；635 个唯一值 | 一次住院唯一键 → `visit_no`（#2） |
| B | 病人姓名 | — | 弱标识，随住院走 |
| C | 医嘱项目id | 如 4679849 | 项目编码（**不参与特殊判定**） |
| D | 医嘱名称 | 42 种，如「吞咽功能训练（康复）」 | `item_name`，康复医嘱 = 执行项目名称（#5） |
| E | 频次 | 每日一次 1201 / 每日二次 208 / 每日四次 27 / 一次 79 | 一天多次真实存在（#7）；临嘱均「一次」 |
| F | 医嘱标志 | **长嘱 1436 / 临嘱 79** | 新增医嘱类型维度（#1） |
| G | 医嘱开始执行时间 | `d/m/yyyy hh:mm:ss` | 开始时间 |
| H | 医嘱结束时间 | 长嘱「已执行」244 条无值、「已停止」回填 | **长嘱无结束时间 ↔ 状态=仍执行/已执行**（修正 #1 表述，见下） |
| I | 医嘱状态 | 已停止 1271 / 已执行 244 | 停止医嘱回填结束时间 → 计划终止触发 |
| J/K | 病人科室id/科室 | 50 种，如神经内科三病区、疼痛科 | #3/#10 科室维度 |
| L/M | 执行科室id/科室 | 仅 2 种：康复治疗一部/二部 | 对应 `12496/12497` |
| N | 入院诊断 | 单诊断 + ICD，如 `脑血管病(I67.900)` | #3/#10 诊断映射主来源 |
| O | 出院诊断 | 多诊断串、`、` 分隔 | 映射补充来源 |

**核对发现（已写入设计）**：
1. **#1 的精确口径**：长嘱并非「永远没有结束时间」——在院执行中（状态=已执行）无结束时间，医生停止/出院时（状态=已停止）会回填。因此长嘱的结束时间应视为「可能为空、后续回填」，计划要支持「进行中 → 收到停止医嘱 → 终止」的状态迁移，而非一次性判定。
2. **#10 的现实**：本批 1515 行中**没有任何评定类医嘱**（名称含评定/评估/评价 = 0），印证「医生很少下评定医嘱」，暂按科室+诊断映射的方案成立。
3. **#5 的真实命中量**：吞咽 55、言语 7、认知 2 条，均含关键词；特殊项目真实存在但占比小。
4. **执行记录来源**：同目录 `康复医嘱执行记录.csv`（198 行）为收费流水：病人住院id / 医嘱项目id / 医嘱名称 / 收费项目 / 发生日期 / 计费人 / 计费日期。**一条=一次收费=一次治疗**，可作为历史执行次数与治疗记录的来源（#4/#6）。它字段里也有「医嘱开始执行时间」但无独立「执行次数」列，次数需按行聚合。

---

## 三、需求形式化：从描述到可执行规则

### 3.1 端到端主流程（更新）

1. 医生在 HIS 下达康复医嘱（长嘱/临嘱，含开始时间、可能为空的结束时间、频次、名称、科室、诊断）。
2. 康复系统**定时**从 HIS 抓取新医嘱，增量入库；**每一个治疗项目（一条有效医嘱）单独创建一个治疗计划**（A1）；临嘱不建记录单，长嘱建 log 记录单。
3. 治疗开始前，评估师完成**一次**康复治疗评定，产生评定单（首次评定）。
4. 一次住院可能有多个治疗计划，但**通用评定只做一份**（覆盖全部普通项目）；另有**三个特殊项目（吞咽 / 言语 / 认知）**，命中时各自追加一份专属评定单，通用与特殊互不替代。
5. 评定单印有「初期 / 中期 / 末期」三期：首次（开始前）、中期（做到一半）、末期（结束前）；**是否做满三期按实际执行天数 D 决定**（D=7 归三期，#6）；通用评定按最早开始的计划项算 D，特殊评定按该特殊项目自身的 D 单独判定；中期按执行天数达阈值触发（#7）。
6. 通用评定单按**科室 + 诊断**映射表匹配（13 份通用模板）；特殊评定单按**医嘱项目名称模糊匹配**命中，再从候选集里定模板（吞咽固定 1 份；言语 2 选 1；认知 3 选 1）。
7. 治疗师每次治疗结束在所属治疗计划的记录单上**滚动新增一条治疗记录**；历史治疗记录从执行/收费记录导入，新数据由用户手动新增（#4）。
8. 每日治疗按排班分配给当日值班「医生」；待办区分待治疗 / 待补文书 / 待选模板 / 待签名。

### 3.2 术语定义（消除歧义）

| 术语 | 本文定义 |
|---|---|
| 住院号（patient_id） | 同一患者跨多次入院**稳定不变**的标识，是「同一个患者」的聚合键，也是历次评估对比（R17）的主键。来自 HIS 患者主索引/患者信息中的「住院号」。文书会话 `rehab_form_session.patient_id` 直接用它。 |
| 病人住院id（visit_no） | **一次入院**的唯一标识（#2），同一患者多次入院不同；是评定「只做一次」的边界。直接取 HIS「病人住院id」。 |
| 住院次数（visit_seq） | 患者第几次入院（正整数），配合住院号展示「第 N 次住院」，用于历次对比的时序排序与展示。来自 HIS 患者信息中的「住院次数」。 |
| 就诊（visit） | 一次住院，以 `patient_id`（住院号）+ `visit_no`（病人住院id）唯一标识；`visit_seq` 为其顺序号。 |
| 长嘱 | 长期医嘱：有开始时间、结束时间可为空（院内执行中）或后续回填（停止/出院时）；执行次数不预知，按执行记录累计。**建记录单**。 |
| 临嘱 | 临时医嘱：一次性（频次「一次」，开始=结束）；**不建记录单、仅评定单**。 |
| 康复医嘱（rehab_order） | HIS 中一条康复治疗项目医嘱；`item_name` 取「医嘱名称」（康复医嘱 = 执行项目名称，#5），带频次、科室、诊断。 |
| 执行记录（treatment_log） | 一次收费 = 一次治疗；历史来自收费流水，新数据用户手动新增（#4）。 |
| 医生（#8/#11） | 康复治疗师与评估师统一视为「医生」角色，用于分配与签名；人员档案仍保留岗位字段供排班规则使用。 |
| 治疗计划（care_plan） | **每一个治疗项目（一条有效医嘱）= 一个独立治疗计划**（A1）；一次住院可有多个计划，长嘱各自一张记录单、临嘱无。 |
| 计划项（plan_item） | 兼容字段，与 care_plan 一一对应；「第一个项目」判定取最早开始的 care_plan。 |
| 评定单（assessment） | 一个可填写的康复评定文书实例，含 1 或 3 个阶段；「评定单」与「评估单」同义。 |
| 通用 / 特殊评定单 | 通用一次住院一份；特殊为吞咽/言语/认知命中时各一份，互不替代。 |
| 治疗周期（cycle） | 一个长嘱治疗计划从开始到结束的完整过程，对应一张记录单；周期内记录滚动累加。 |
| 待办（task） | 系统派发给医生的可完成事项，有来源、状态、截止时间。 |

### 3.3 核心规则形式化（R1–R16，★为 v2.0 修订/新增）

| 编号 | 规则 | 形式化定义 |
|---|---|---|
| R1 | 医嘱抓取 | 增量游标 `last_sync_at` + HIS 更新时间；幂等键 `(his_order_id, his_version)`；重复抓取只更新不重复建计划；**项目名称 `item_name`、频次、长临标志、科室、诊断必抓**（#1/#3/#5）。 |
| R2★ | 计划生成（A1） | **一条有效医嘱 = 一个独立 `care_plan`**；**临嘱不建 treatment_cycle/记录单，长嘱建**（#1）；医嘱停止/出院（结束时间回填）→ 计划标记终止，不物理删除（R16）。 |
| R3 | 首个项目 | 「第一个康复治疗项目」= 该住院下 **开始时间最早** 的有效 `care_plan`；并列取医嘱下达时间更早者。仅用于决定**通用评定单**的阶段数（D）。 |
| R4★ | 治疗天数 D | 历史：D = 该计划执行记录中不同「发生日期」的天数（或首末执行日期跨度，见 §6.8）；新数据：以手动执行记录累计天数为准；`D>=7` 三期（A2 确认，`D<7` 只首次）。通用按 R3 首个计划，特殊按自身。 |
| R5★ | 通用选单 | **不再以「评定单医嘱」为准**（A5），仅按科室+诊断映射：ICD 前缀 > 诊断关键词 > 科室关键词 > 同大类默认 > 强制兜底；**大类护栏**禁止跨类（神经≠骨病，#10）。新数据映射不到→提示医生选；老数据强制映射一个但受护栏约束并打 `need_review`。候选模板 = 13 份通用 HIS 评定单。 |
| R6 | 特殊项目命中（A3/A11） | 三个特殊项目 = 吞咽 / 言语 / 认知（配置表 `rehab_special_item`）。**纯按 `item_name` 模糊匹配**：`contains('吞咽') / contains('言语') / contains('认知')` 即命中，不做编码白名单；多词命中按 `swallow → speech → cognitive` 固定优先级取首个并写 `reason`。命中后为该计划建一份独立特殊评定单，适用 R4 三期判定，不占通用名额。 |
| R7★ | 中期触发 | 由「次数50%」改为**执行天数阈值**：`D_exec >= MID_ASSESS_DAYS`（默认 4 = ceil(7/2)）且计划进行中 → 生成中期待办（#7）。 |
| R8 | 末期触发 | 医生/用户执行「结束治疗」（停止医嘱或手动标记结束）→ 生成末期待办；或连续 `FINAL_IDLE_DAYS`（默认 3）天无新执行记录视为结束。 |
| R9★ | 分配原则 | 硬约束：仅当日值班 / 行政班在岗、角色匹配（按「医生」口径）、同一半天一人一患；软目标：负载均衡 + 同一患者优先同一治疗师（权重 A7 待确认）。 |
| R10★ | 调换 | **仅「未开始」任务可调换**（#9）；已开始/已执行任务不可发起；同日、同角色、双方当班且空闲；双方同意制、管理员强制无需同意但留审计；生效写审计并撤销重派相关待办。 |
| R11★ | 特殊选单（A12） | 吞咽 → 固定「吞咽障碍」；言语 → 「构音障碍」「失语症(WAB)」二选一；认知 → 「MMSE」「MOCA」「Loewenstein」三选一。名称细分关键词预选；**历史随机选（可复现）、新数据医生选**（#13）；仍不唯一时生成 `template_pick` 待办，选定写回 `template_code` 与 `reason`。 |
| R12★ | 记录滚动（A1） | **长嘱**一计划 = 一张 `log` 模式记录单（临嘱无记录单，#1）；每次治疗在末尾**动态新增一行**（日期 + 内容），不按次拆单；记录行带来源 `history_import`/`manual`（#4）；幂等键 `(cycle_id, treat_date, staff_id)`；周期结束关闭会话并签名。 |
| R13★ | 操作人 | 所有写操作带当前登录人 `user_id`/`user_name`（#12），写入审计与签名。 |
| R14★ | 签名 | 医生签名复用交接班签名服务（`sign_push`+`ts_gene`，3 次重试，业务原因透出）；患者签名暂用手写体图片生成（#14）。 |
| R15★ | 执行记录来源 | 历史从收费流水导入（一条=一次治疗）；新数据用户手动新增（#4）。 |
| R16★ | 结束判定 | 长嘱结束时间可空、后续回填；收到停止医嘱 / 手动结束 / 连续无执行记录 → 计划终止、关闭未到期阶段待办（`closed_early`）。 |
| R17§ | 历次评估对比 | 按 `patient_id`（住院号）聚合同一患者跨多次住院的评定记录；仅取 `status IN (submitted, signed)` 的有效记录；按 `sheet_code` 对齐同类量表，提取可对比字段（number/score/computed），以 `visit_seq`（住院次数）+ `period`（期别）+ 提交时间为轴，输出跨就诊分数趋势与变化量；不同 template 版本用同一 `sheet_code` 归一。只读，不改业务数据（详见 §6.11）。 |

### 3.4 待业务拍板的假设（A1–A14）

| 编号 | 假设 | 默认值 / 建议 | 状态 |
|---|---|---|---|
| A1 | 治疗计划粒度 | 一项目一计划 + 长嘱滚动记录、临嘱无记录单；通用评定仍按住院一份 | 已确认 |
| A2 | D = 7 的归属 | 归入「需三期」（`>= 7`） | 已确认 |
| A3 | 特殊项目清单 | 3 项：吞咽 / 言语 / 认知，配置表存关键词与候选模板，无编码白名单 | 已确认 |
| A4 | 计划总次数估算 | 原「频率×D」作废，改按执行记录累计 `done_sessions` / `done_days` | 已替换（R15） |
| A5 | 评定单来源 | 不依赖评定单医嘱，通用按科室+诊断映射、特殊按名称匹配；HIS 确有此字段可作补充优先级 | 已确认 |
| A6 | 中期「一半」 | 原「次数50%」作废，改**执行天数阈值**（默认 4） | 已替换（R7） |
| A7 | 分配权重 | 负载均衡 : 连续性 = 6 : 4 | 待确认 |
| A8 | 排班源 | 治疗师/评估师统一按「医生」口径，分配读康复人员排班 | 已确认（#8/#11） |
| A9 | 记录单复用 | 复用现有 `log` 模式；长嘱一计划一张、临嘱无；`康复文书2026年12月/` 16 份暂不纳入 | 已确认 |
| A10 | 调换范围 | 仅同日同角色、双方当班且**未开始**；超时点 18:00；管理员强制留审计 | 待确认细分 |
| A11 | 特殊命中方式 | 纯按 `item_name` 模糊匹配，不做精确匹配、不用编码白名单 | 已确认 |
| A12 | 特殊多选一 | 名称细分词预选；不唯一时历史随机、新数据医生选 | 已确认（#13） |
| A13 | 中期天数阈值 | `MID_ASSESS_DAYS=4`、`FINAL_IDLE_DAYS=3` | 待确认 |
| A14 | 兜底默认大类 | 完全无线索时老数据默认大类（建议神经）+ `need_review` | 待确认 |

---

## 四、总体架构

### 4.1 分层

```
接入与触发层   HIS 医嘱系统 / 医生站 / 治疗师端 / 评估师端
      ↓
康复业务域     医嘱同步 · 治疗计划 · 评定单规则 · 治疗记录 · 患者分配 · 待办中心 · 签名留痕   ← 本次新增
      ↓
复用能力底座   排班引擎 · 电子文书 · 审计日志 · 权限与响应契约 · 交接班签名服务            ← 已建成
      ↓
数据层         MySQL nsyy_gyl（业务主库） / HIS PG（只读抓取源）
```

### 4.2 模块清单与职责

| 模块 | 目录建议 | 职责 | 依赖 |
|---|---|---|---|
| 医嘱同步 | `rehab/orders/` | 定时抓取、增量游标、幂等入库、长临分流、医嘱变更处理 | `call_new_his_pg`、`rehab_change_log` |
| 治疗计划 | `rehab/plans/` | 计划 CRUD、长临状态流转、执行次数累计 | 医嘱同步 |
| 评估规则 | `rehab/assessment/` | 阶段/选单/到期计算、映射算法、护栏、评定单实例生成 | 计划、`rehab_form_template` |
| 治疗记录 | `rehab/treatment/` | 周期与记录、历史导入 / 手动新增执行记录、记录单会话对接 | 计划、`rehab_form_session` |
| 患者分配 | `rehab/assignment/` | 每日分配算法、人工调整、再平衡、未开始调换 | `rehab_schedule`、`rehab_staff` |
| 待办中心 | `rehab/tasks/` | 待办生成、派发、完成、逾期扫描 | 以上全部 |
| 签名 | 复用 `global_tools.call_yangcheng_sign_serve` + 移植 `signature.py` | 医生 / 患者签名留痕 | 文书 record、`rehab_sign_log` |
| 配置 | `rehab/config.py` 扩展 | 特殊项目表、映射表、常量（不可变） | — |

### 4.3 为什么不做微服务

同类高星项目普遍采用微服务 + 事件总线（见第十一章），但本项目体量是一个科室、单库、单进程，拆服务会引入分布式事务与运维成本，收益为负。借鉴其**分层与限界上下文思想**（业务域之间只通过明确接口通信），不借鉴其部署形态。

---

## 五、领域模型

### 5.1 实体关系总览

```mermaid
erDiagram
    VISIT ||--o{ REHAB_ORDER : "包含"
    REHAB_ORDER ||--|| CARE_PLAN : "一条医嘱生成一个计划(A1)"
    VISIT ||--o{ CARE_PLAN : "归属多个"
    CARE_PLAN ||--o{ ASSESSMENT : "触发(通用一份/特殊命中各一份)"
    ASSESSMENT ||--o{ ASSESS_SESSION : "含1或3期"
    ASSESSMENT ||--|| FORM_TEMPLATE : "引用模板"
    ASSESSMENT }o--|| ASSESS_MAPPING : "通用选单(科室+诊断)"
    ASSESSMENT }o--|| SPECIAL_ITEM : "特殊命中(名称关键词)"
    CARE_PLAN ||--o| TREATMENT_CYCLE : "长嘱一张记录单(临嘱无)"
    TREATMENT_CYCLE ||--|{ TREATMENT_LOG : "每次治疗滚动加一行"
    TREATMENT_CYCLE ||--|| FORM_SESSION : "记录单会话"
    CARE_PLAN ||--o{ ASSIGNMENT : "分配"
    ASSIGNMENT }o--|| STAFF : "分配给(医生)"
    VISIT ||--o{ TASK : "产生待办"
    STAFF ||--o{ TASK : "被派发"
    ASSESSMENT ||--o| ASSESS_ORDER : "选单来源(预留,本期不用)"
    ASSESSMENT ||--o| SIGN_LOG : "签名留痕"
    TREATMENT_LOG ||--o| SIGN_LOG : "签名留痕"
```

### 5.2 核心实体关键字段

| 实体 | 关键字段 | 说明 |
|---|---|---|
| `rehab_visit` | `patient_id, visit_no, visit_seq, patient_name, dept_code, dept_name, diagnosis_admit, diagnosis_discharge, admit_date, discharge_date` | `patient_id`=住院号（跨院稳定，R17 聚合键）、`visit_no`=病人住院id（一次入院，#2）、`visit_seq`=住院次数（第几次，R17 排序）；科室/诊断随医嘱同步（#3）；诊断用于 R5 映射 |
| `rehab_order` | `his_order_id, his_version, order_type(long/temp), item_code, item_name, start_at, end_at(可空), frequency_text, frequency_per_day, status, dept_code, diagnosis` | 幂等键 `(his_order_id, his_version)`；长临标志、可空结束时间（#1） |
| `rehab_sync_state` | `sync_key, last_value` | 抓取游标 |
| `rehab_care_plan` | `plan_id, patient_id, visit_no, his_order_id, order_type, item_code, item_name, start_at, end_at, planned_sessions, done_sessions, done_days, is_first, status, owner_staff_id, need_review, created_at` | 一条医嘱一个（A1）；长嘱建记录单、临嘱不建；`done_days/done_sessions` 按执行记录累计 |
| `rehab_plan_item` | 兼容字段，`plan_id` 与 care_plan 一一对应 | 保留仅为存量兼容 |
| `rehab_assessment` | `assessment_id, visit_no, plan_id, kind(general/special), special_type, template_code, template_candidates, phase_count, pick_mode(history_random/manual/auto), guardrail_group, reason, status` | `reason` 记选单依据；`pick_mode` 记历史随机/人工选；`guardrail_group` 记大类护栏判定 |
| `rehab_assess_session` | `session_id, assessment_id, phase, form_session_id, due_date, status` | 对接 `rehab_form_session` |
| `rehab_treatment_cycle` | `cycle_id, plan_id, seq, start_date, end_date, record_session_id, status` | 仅长嘱；对接 log 记录单 |
| `rehab_treatment_log` | `log_id, cycle_id, treat_date, staff_id, content_json, form_record_id, source(history_import/manual), charge_item, biller, charge_date, status` | 一条 = 一次治疗；历史导入 or 手动新增（#4/#15） |
| `rehab_assignment` | `assign_id, assign_date, slot, patient_id, item_id, staff_id, role, source(auto/manual/swap/admin), score, start_status(未开始/已开始)` | `start_status` 用于 R10「仅未开始可调换」 |
| `rehab_swap_request` | `swap_id, assign_date, from_staff, to_staff, assign_ids, status(pending/accepted/rejected/cancelled/expired), created_at, decided_at` | 当日未开始任务协商调换（R10） |
| `rehab_task` | `task_id, type, source_id, assignee, due_at, status, created_at, finished_at` | type 见 6.6 |
| `rehab_assess_mapping` | `sheet_code, clinical_group, icd_prefixes, diag_keywords, dept_keywords, priority, enabled` | 13 份通用单映射（§6.7，#10） |
| `rehab_special_item` | `special_type, name_keyword, candidate_templates, priority, enabled` | 三类特殊项目关键词 + 候选模板 + 优先级，**不含编码** |
| `rehab_sign_log` | `sign_id, biz_type(assessment/treatment/patient), biz_id, signer_type(doctor/patient), user_id, user_name, sign_img, sign_data, sign_time` | 医生/患者签名留痕（#14） |

### 5.2.1 评定单目录与配置种子（以 `data/HIS康复评定单/` 为准）

**19 份 HIS 康复评定单**（全部印有「初期 / 中期 / 末期」三期字段，实际生成几期由 R4 决定）：

| 分类 | 评定单文件 | 数量 |
|---|---|---|
| 特殊·吞咽 | 吞咽障碍康复评定单.docx | 1（固定） |
| 特殊·言语（二选一） | 构音障碍康复评定单.docx / 失语症康复评定单（WAB）.docx | 2 |
| 特殊·认知（三选一） | MMSE康复评定单.docx / MOCA认知康复评定单.docx / Loewenstein认知功能康复评定单.docx | 3 |
| 通用（一次住院一份，按科室 + 诊断选） | 神经 / 骨病 / 心脏 / 疼痛 / 妇产 / 肿瘤 / 脊髓损伤 / 烧伤 / 帕金森病 / 膝关节置换 / 髋关节置换 / 肺功能 / 盆底 | 13 |

**三类特殊项目的名称命中规则（业务已确认）**

> **不用医嘱编码白名单**：医嘱项目经常变化，编码不参与任何判定；只看 `item_name` 是否含关键词。下表「示例名称」仅供理解与测试取样，**不是**匹配清单——任何含关键词的新名称都会自动命中。真实数据核对命中量：吞咽 55 / 言语 7 / 认知 2。

| 特殊项目 | 命中关键词（`item_name` 模糊包含即命中） | 示例名称（非白名单，仅举例） | 对应评定单 |
|---|---|---|---|
| 吞咽 `swallow` | **吞咽** | 吞咽功能训练（康复）/ 吞咽功能障碍训练 | 吞咽障碍康复评定单（固定） |
| 言语 `speech` | **言语** | 言语功能训练（康复）/ 言语训练 | 构音障碍 / 失语症(WAB) **二选一** |
| 认知 `cognitive` | **认知** | 认知功能训练（康复）/ 认知知觉功能障碍训练 | MMSE / MOCA / Loewenstein **三选一** |

> 命中后：含关键词即建特殊评定单（R6）；多选一时，名称含细分词（「构音」「WAB」「MMSE」「MOCA」「Loewenstein」）可预选，仍不唯一的（如单纯「言语功能训练」）按 #13 分流：历史确定性随机选一份、新数据由医生人工挑一份。多个关键词同时命中按固定优先级 `swallow → speech → cognitive` 取首个并记 `reason`，不建多份。

**配置种子（Phase 0 落库）**
- `rehab_special_item`（3 行）：每行记 `special_type / name_keyword / candidate_templates / priority / enabled`；关键词分别 `吞咽 / 言语 / 认知`；候选模板吞咽 1 个、言语 2 个、认知 3 个；`priority` 定多词命中优先级（swallow=1 < speech=2 < cognitive=3）；`enabled=1`。**不存任何医嘱编码**。
- `rehab_assess_mapping`：按科室 + 诊断把 **13 份通用**模板登记为候选（初稿见 §6.7），`priority` 决定同级匹配顺序；未命中走 `template_pick`（新）/ 强制兜底（老）。认知三份**不再**登记为通用候选。
- 模板导入：19 份 docx 经现有 docx→schema 转换器生成 `rehab_form_template`（`sheet_code` 稳定），导入后进设计页人工核对，不直接发布。
- 特殊项目命中与选单为纯函数 + 不可变配置（`tuple/frozenset`），与文书模板 `sheet_code` 解耦。

> 说明：评定单里印的三期是**填写版式**；系统是否生成 3 个独立 `rehab_assess_session` 严格按 R4（治疗天数）判定，避免「印了三期就必须填三次」的误解。

### 5.3 状态机

```
医嘱 rehab_order:   synced → active → stopped | completed | cancelled
计划 care_plan:     draft → active → paused → completed | cancelled | stopped（医嘱作废/结束时间回填）
评定 assessment:    pending → in_progress → submitted → signed
                    （kind=general 一份 / special 命中时每项目一份，各自独立流转）
                    （每个 phase 独立流转；全部 phase signed → assessment signed）
治疗周期 cycle:     open → in_progress → closed        （仅长嘱）
治疗记录 log:       draft → submitted → signed         （行带 source）
待办 task:          todo → doing → done | overdue | cancelled
调换申请 swap:      pending → accepted | rejected | cancelled | expired（仅未开始任务）
签名 sign_log:      doctor / patient 两类，签名后 biz 记录 status=signed
```

**关键点**：评定单的「已提交」不自动等于「已完成」——需评估师签署（`signed`）才算闭环，纳入待办完成判定。这与文书系统 `record.status=signed` 一致。

---

## 六、核心业务规则详解

### 6.1 HIS 医嘱抓取（R1，字段映射确认）

借鉴 `discharge_risk/auto_sync.py` 的成熟范式：

- **入口**：cron 每 N 分钟执行 `python -m gylapi.api.rehab.orders.sync_job`，独立于 Web 请求。
- **增量**：用 `rehab_sync_state(sync_key, last_value)` + HIS 侧更新时间；带重叠窗口（如回看 5 分钟）防时钟漂移；游标只在整批成功后推进。
- **幂等**：`INSERT ... ON DUPLICATE KEY UPDATE`，唯一键 `(his_order_id, his_version)`；重复抓取不重复建计划。
- **字段映射配置层**：从医嘱主表（对应导出 `康复类医嘱.xlsx` 的 15 列）读取；`visit_no` 直接取「病人住院id」（#2），科室/诊断随行入库（#3），长临取「医嘱标志」，频次取「频次」，`item_name` 取「医嘱名称」（#5/#7）。联调时只改配置不改逻辑（应对「HIS 字段不确定」风险）。
- **结束时间可空**：`医嘱状态=已执行/在院中` → `end_at=NULL`；`已停止` → 回填 `end_at`（#1 精确口径）。
- **失败**：重试 2 次 + 告警日志；**只读**：HIS PG 全程只读，凭据走 `GYL_HIS_PG_*`，不硬编码。

### 6.2 计划生成（R2，长临分流）

- 一医嘱一计划（A1）；**临嘱**频次「一次」→ 建计划 + 评定单，**不建 treatment_cycle/记录单**；**长嘱**建记录单。
- 收到停止医嘱/结束时间回填 → 计划转 `stopped`，按 R16 关闭未到期阶段待办；已产生的待办不删除，标记「来源医嘱已停止」由人工决定是否完成。
- 该住院内按 R3 取最早开始的计划标 `is_first=1`，仅用于**通用评定单**的阶段数判定。

### 6.3 评定单判定（R5/R6/R11）

分两条线：

**通用评定（一次住院一份）**
1. 取 `is_first` 计划算 D；`D < 7` → `phase_count=1`，`D >= 7` → `phase_count=3`。
2. 按 R5 科室+诊断映射选模板（算法与护栏详见 §6.7），记录 `reason`：
   - 新数据映射不到 → 生成 `template_pick` 待办提示医生选（#10）；
   - 老数据强制映射一个（受大类护栏约束），打 `need_review=1` 供复核。
3. 生成 `rehab_assessment(kind=general)` + N 个 `rehab_assess_session`（`phase=initial/mid/final`），每个 session 建一个 `rehab_form_session(patient_id, visit_no, stage)`。

**特殊评定（命中一项就加一份）**
4. 对每个 `care_plan` 用 R6 按 `item_name` **模糊匹配**「吞咽 / 言语 / 认知」（纯名称判定，不用编码白名单）：命中则取该计划自身的 D 走阶段判定，生成一份 `rehab_assessment(kind=special)`。
5. 按 R11 定模板：吞咽固定；言语 / 认知先用名称细分关键词（构音/WAB/MMSE/MOCA/Loewenstein）预选；仍不唯一 → 按 #13 分流：历史**确定性随机**选一份（`hash(visit_no|his_order_id) % N`，保证多次回填一致），新数据生成 `template_pick` 待办由医生选，候选写入 `template_candidates`，选定后写回 `template_code / reason=manual_pick`。
6. 首次评定 session 立即生成待办；中期 / 末期 session 先建后待触发（R7/R8）。通用与特殊评定单并存，互不替代。

### 6.4 治疗排程与分配（R9/R10，#8/#9/#11）

借鉴 CliniJoy AI（OR-Tools CP-SAT）两阶段思想，一期用**确定性评分算法**落地，不引入新依赖：

**硬约束（不满足则候选淘汰）**
- 人员在当日该半天在岗（`rehab_schedule.slot_type IN ('admin','duty')`）。
- 角色匹配：按「医生」口径；人员档案仍保留 therapist/assessor 岗位供排班规则用，分配时按岗位大类放行。
- 同一半天一人最多一个患者；人员在入离职有效期内。

**软目标评分（高者胜）**
```
score = W_load × (1 - 当日已分配数 / 当日上限)
      + W_continue × (上次治疗师 == 候选 ? 1 : 0)
      + W_fair × (1 - 本周累计分配数 / 周上限)
      + W_skill × (项目资质匹配 ? 1 : 0)
```
默认权重 `W_load=0.4, W_continue=0.4, W_fair=0.1, W_skill=0.1`（对应 A7 的 6:4 再细分，待确认）。

**流程**：每日 07:00 cron 生成候选分配（`source=auto`）→ 页面人工调整（`source=manual`，不被自动重算覆盖）→ 患者停诊释放分配进「待重分配」队列 → 二期可插拔 CP-SAT。

**当日任务调换（R10，双方同意制，仅未开始）**
- **协商调换**：医生可对**当日分配给自己且 `start_status=未开始`** 的任务发起调换——选定目标任务与接收人，生成 `rehab_swap_request(status=pending)`，给接收人推 `swap_request` 待办；**接收人同意后**原子生效（`staff_id` 互换、`source=swap`、请求 `accepted`）；拒绝/撤回/超时 → `rejected/cancelled/expired`，分配不变。**已开始/已执行任务一律不可发起**（#9）。
- **有效性校验**：仅同日、同角色、接收人在对应半天在岗且该时段无其它任务冲突、双方在入离职有效期内。
- **管理员强制调整**：任意改派（含跨人跨时段），无需同意，`source=admin`，写审计。
- **一致性 / 并发**：生效同事务写 `rehab_change_log`，待办按新分配撤销重派；状态变更用 `WHERE status='pending'` 条件更新 + 事务，不用进程内锁。
- **页面**：今日任务每条加「调换」入口；顶部「待我确认的调换」卡；管理端任意拖拽。

**公平性度量**：输出每人周负载离散度供管理员查看，不作硬约束。

### 6.5 治疗记录与记录单（R12，#1/#4/#15）

- **长嘱**：一计划一 log 记录单会话（复用 `rehab_form_session` + log 模板）；**临嘱：无记录单、不写 `treatment_log`**。
- 每次治疗结束 → 在这张单末尾**滚动新增一条动态行**（`rehab_treatment_log`），写入 `values_json`（key 带行序号），对应 `form_record`；已写行只读不覆盖；幂等键 `(cycle_id, treat_date, staff_id)`。
- 行的来源：历史从收费流水导入（`source=history_import`，一条收费=一行，带计费人/计费日期/收费项目），新数据用户手动新增（`source=manual`）；同步累计 `done_days/done_sessions` 驱动 R7/R8。
- 计划结束 → 关闭记录单会话，提交 + 签名；字段 key 稳定，改模板名不丢历史值。

### 6.6 待办中心

按角色区分，是医生端首页：

| 类型 `type` | 面向 | 触发 | 内容 |
|---|---|---|---|
| `assessment_initial` | 评估师 | 计划创建 | 首次评定待做，含患者/项目/截止日 |
| `assessment_mid` | 评估师 | R7 达成（执行天数阈值） | 中期评定待做 |
| `assessment_final` | 评估师 | R8（结束事件/连续无执行） | 末期评定待做 |
| `assessment_unsigned` | 评估师 | 评定单已提交未签名 | 待签署 |
| `treat_today` | 治疗师 | 分配生成 | 今日待治疗患者列表 |
| `swap_request` | 医生 | 他人发起调换（仅未开始） | 待我确认的调换（同意/拒绝） |
| `treat_log_missing` | 治疗师 | 长嘱治疗结束未写记录 | 未补记录（临嘱不检查） |
| `treat_log_unsigned` | 治疗师 | 记录单已提交未签名 | 待签署 |
| `template_pick` | 医生 | R5 映射不到 / R11 多选一（新数据） | 从候选里人工选一份 |
| `need_review` | 管理员 | 老数据强制映射兜底 | 复核强制落库的评定单 |
| `order_stopped` | 管理员 | 医嘱停止 | 关联待办/计划需复核 |

**生成与关闭**：各业务模块写操作时显式创建/关闭（事件驱动）；逾期由 cron 每日扫描更新 `status=overdue`；不依赖进程内定时器。

### 6.7 科室+诊断映射方法（#10，新增）

**配置种子 `rehab_assess_mapping`（13 份通用单初稿，联调校准）**：

| 临床大类 | 模板 | ICD 前缀（示例） | 诊断关键词 | 科室关键词 |
|---|---|---|---|---|
| 神经 | 神经康复评定单 | I60-I69,I63,G81 | 脑梗/脑血管/偏瘫 | 神内/神经内科 |
| 神经 | 帕金森病康复评定单 | G20 | 帕金森 | — |
| 神经 | 脊髓损伤康复评定单 | G82,S14 | 脊髓损伤/截瘫 | — |
| 骨关节 | 骨病康复评定单 | M00-M99 | 骨折/骨关节/骨质 | 骨科/骨病 |
| 骨关节 | 膝关节置换康复评定单 | Z47.8* | 膝关节置换 | 骨科(膝) |
| 骨关节 | 髋关节置换康复评定单 | Z47.8* | 髋关节置换 | 骨科(髋) |
| 心肺 | 心脏康复评定单 | I20-I25,I50 | 冠心病/心衰 | 心内/心血管 |
| 心肺 | 肺功能康复评定单 | J44,J43 | 慢阻肺/肺功能 | 呼吸科 |
| 疼痛 | 疼痛康复评定单 | — | 疼痛 | 疼痛科 |
| 妇产 | 妇产康复评定单 | — | — | 妇产/妇科/产科 |
| 妇产 | 盆底康复评定单 | N39.3 | 盆底/尿失禁 | 妇产(盆底) |
| 肿瘤 | 肿瘤康复评定单 | C00-C97 | 肿瘤/癌 | 肿瘤科 |
| 烧伤 | 烧伤康复评定单 | T20-T32 | 烧伤/烫伤 | 烧伤科 |

> ICD 前缀/关键词需与院方病案口径联调确认（当前为基于真实诊断样例的合理初稿）。

**匹配算法（纯函数，无模块级可变状态）**：
1. 解析入院/出院诊断中的 ICD 码与中文名。
2. 逐条计算得分：ICD 最长前缀命中 +100，诊断关键词命中 +40，科室关键词命中 +20。
3. 按 `clinical_group` 汇总取组最高分；组内取模板最高分，同分按 `priority`（专科优先：帕金森/脊髓/置换/盆底 > 通用神经/骨病/妇产）。
4. 输出 `(template_code, clinical_group, reason)`；reason ∈ `icd_match/diag_kw/dept_kw/group_default/forced/manual_pick`。

**大类护栏（#10「不能离谱」）**：
- 若命中某大类（得分>0），强制兜底模板**必须来自同一大类**；神经类诊断绝不落到骨病评定单。
- 若无命中但 ICD 首字母可归类（C→肿瘤、I→心脏/神经、J→肺、M→骨、T→烧伤），按该大类默认模板强制落库并打 `need_review=1`。
- 完全无线索（诊断/科室均缺失）：老数据用全院最常见大类默认（建议神经）+ `need_review=1`；新数据不猜，直接生成 `template_pick` 让医生选。
- 所有强制映射写 `reason` 与审计；复核后可改正并留痕。

### 6.8 长嘱执行次数与分期方案（#6/#7，新数据方案）

**统一原则**：不预知总次数，以「实际执行记录」为进度源，`done_days`（有执行记录的不同日期数）与 `done_sessions`（执行记录条数）实时累计。

- **历史数据**：按 `(visit_no, his_order_id)` 聚合收费流水 → `done_sessions`=记录条数，`done_days`=不同「发生日期」数，`D = done_days`（或首末执行日期跨度，二选一，联调定）；据此锁定三/一期并回填评定单。
- **新数据**（用户手动新增执行记录）：
  - 初期：计划创建即生成。
  - **中期（R7，按天数）**：`done_days >= MID_ASSESS_DAYS`（默认 4 = ceil(7/2)）且计划进行中 → 生成中期待办。这是「治疗做了一半」的近似触发；若该计划最终 `D<7`，中期已生成但未做则按 R16 关闭（`closed_early`），符合「D<7 只做初期」口径。
  - **末期（R8）**：医生/用户点「结束治疗」或收到停止医嘱 → 生成末期待办；或连续 `FINAL_IDLE_DAYS`（默认 3）天无新执行记录视为结束。
  - 最终 `D` 以结束时 `done_days` 定稿：≥7 三期待办有效，<7 关闭中期/末期。
- **待确认（A13）**：`MID_ASSESS_DAYS=4`、`FINAL_IDLE_DAYS=3` 为建议值，需按实际疗程长度校准。
- **备选方案**：若业务要求中期落在「真实中点」，允许医生结束治疗时补录 `expected_D`，中期阈值改 `ceil(expected_D/2)`；代价是引入医生输入。当前推荐免输入的固定里程碑方案。

### 6.9 执行记录与治疗记录（#4/#15）

- **历史导入**：读收费流水（`康复医嘱执行记录.csv`），按 `(visit_no, his_order_id, 发生日期, 计费人)` 幂等建 `treatment_log`，`source=history_import`。
- **新数据**：页面/接口手动新增执行记录，`source=manual`，同步累计 `done_days/done_sessions` 并驱动 R7/R8。
- 临嘱无记录单，不写 `treatment_log`。

### 6.10 签名方案（#14，新增）

- **医生签名**：复用交接班流程——取 `get_doctor_sign_img(user_id)` 签名图、Redis 职称（`doctor_title:{user_id}`），`call_yangcheng_sign_serve(sign_param)` 做 `sign_push` + `ts_gene`（3 次重试、1s/2s 退避、业务原因如 20002 透出前端，不伪装成功），产出 `{user_id, user_name, user_title, sign_img, sign_time, sign_data:{sign_ret, ts_sign_ret}}`，写入 `rehab_sign_log`。签名摘要 msg 用评定/记录单业务标识。
- **患者签名**：暂用 `gylmodules/temp/signature.py` 的 `generate_signature1(name, font_path, output)` 生成手写体 PNG（Pillow，字体外置配置，随机倾斜/轻微晕染），图片存签名记录；**仅作占位留痕，非 CA 法律效力签名**，后续替换。患者姓名来自业务入参（#12）。
- 提交→签名闭环：评定单/记录单 `status=signed` 才算待办完成（沿用 §5.3）。

### 6.11 历次评估对比（R17，v2.1 新增）

**目标**：同一患者跨多次住院，把「同一种量表」的历次评定分数放在一起看趋势，辅助判断康复进展。只读能力，不新建业务表、不改任何业务数据。

**患者标识（关键，务必区分）**：

| 概念 | 字段 | 语义 | 在对比中的作用 |
|---|---|---|---|
| 住院号 | `patient_id` | 同一患者跨多次入院**稳定不变** | **聚合主键**：据此找出同一患者的所有就诊 |
| 病人住院id | `visit_no` | 一次入院唯一，多次入院不同 | 区分「哪一次住院」 |
| 住院次数 | `visit_seq` | 第几次入院 | 时间轴排序、展示「第 N 次住院」 |

> HIS 抓取（R1）时三者一并入库 `rehab_visit`；文书会话 `rehab_form_session` 用 `patient_id`+`visit_no` 关联。历史文书若只有 `visit_no` 无住院号，可用 `rehab_visit.visit_no → patient_id` 反查补齐（联调时确认）。

**数据源**：复用 `rehab_form_record`（填写记录）+ `rehab_form_template`（取 `sheet_code`/字段名）+ `rehab_form_session`（取 `visit_no`）+ `rehab_visit`（取 `visit_seq`/入出院日期），底层已有 `FormStore.list_history(patient_id)` 可按患者跨会话聚合，无需新表。

**有效性过滤**（避免把草稿/进行中的单子算进趋势）：
- 仅取 `rehab_form_record.status IN ('submitted','signed')`；同 `(session,template,period)` 只取**最新 revision**；
- 同一就诊内若初期/中期/末期多份都存在，各自作为独立数据点（带 `period` 标签），不做合并；
- 已软删除模板的历史记录仍按原 `sheet_code` 参与（改版不丢趋势）。

**量表对齐（同类判定）**：
- 以 `sheet_code` 为主键对齐（同一量表改版生成新 `template_id`，但 `sheet_code` 稳定）；
- 特殊多选一量表（构音/WAB、MMSE/MOCA/Loewenstein）是不同 `sheet_code`，**不强行归一**，由用户在页面上分别选看；
- 一次住院做了多份不同量表的，按量表分组分别出趋势。

**可对比字段提取（纯函数，无模块级状态）**：
- 遍历模板 schema 的 blocks/parts，取 `type ∈ {number, score, computed}` 的字段作为「数值型指标」；
- `computed` 字段（如 Berg 总分）直接取记录 `values[key]` 已算好的值，不在对比层重算；
- 每个数据点输出 `{field_key, label, value, unit, score_min, score_max}`，label 取字段名、缺失时回退 key；
- 非数值字段（文本/勾选）不进趋势，但在详情接口原样返回供并列查看。
- 字段口径随 template `form_version` 变化：以记录自身的 `form_version` 对应 schema 解析，保证旧记录字段名不串位。

**输出结构**：
- `overview`：患者住院列表（住院号、姓名、各次住院的 visit_no/visit_seq/入出院日期 + 该次有无有效评定记录）；
- `timeline`：给定 `sheet_code` 的历次数据点，按 `visit_seq → period 顺序(initial<mid<final) → submitted_at` 排序，逐点带数值与「较上次变化量 Δ」（首个点为 null）；
- `detail`：单个 record 的全字段取值（数值+文本），供并列原文对照。

**权限与审计**：只读接口，沿用 compact 契约与 `GYL_FEATURE_REHAB` 开关；不写 `rehab_change_log`（纯查询）。患者姓名按现有页面口径展示，不做额外脱敏（业务入参不脱敏铁律）。

---

## 七、数据模型（新增表）

沿用 MySQL 8 / InnoDB / utf8mb4，建表脚本放 `rehab/sql/rehab_clinical_schema.sql`，`CREATE TABLE IF NOT EXISTS` + 幂等 ALTER，可重复执行。核心表（字段详见 §5.2）：

| 表名 | 用途 |
|---|---|
| `rehab_visit` | 住院就诊主数据（HIS 同步，含科室/诊断） |
| `rehab_order` | 康复项目医嘱（幂等，长临/可空结束时间） |
| `rehab_sync_state` | 抓取游标 |
| `rehab_care_plan` | 治疗计划（一医嘱一个；含执行次数累计） |
| `rehab_assessment` / `rehab_assess_session` | 评定单（通用一份 + 特殊命中各一份）与阶段会话 |
| `rehab_assess_mapping` / `rehab_special_item` | 通用映射（13 份）与三类特殊项目配置（3 行关键词，无编码） |
| `rehab_treatment_cycle` / `rehab_treatment_log` | 长嘱记录单与滚动治疗记录（含 source） |
| `rehab_assignment` / `rehab_swap_request` | 每日分配（含 start_status）与未开始任务调换申请 |
| `rehab_task` | 待办中心 |
| `rehab_sign_log` | 医生/患者签名留痕 |

> **历次评估对比（R17）不新增业务表**：复用 `rehab_form_record` / `rehab_form_template` / `rehab_form_session` / `rehab_visit`（文书系统已建表仅需补 `rehab_visit` 的 `patient_id`/`visit_seq`，见脚本）。

**索引要点**：`rehab_order(his_order_id, his_version)` 唯一；`rehab_assess_session(assessment_id, phase)` 唯一；`rehab_treatment_log(visit_no, his_order_id, 发生日期, 计费人)` 唯一（历史导入幂等）；`rehab_assignment(assign_date, staff_id)` 普通；`rehab_swap_request(assign_date, status, to_staff)` 普通；`rehab_task(assignee, status, due_at)` 普通。所有写操作同事务写 `rehab_change_log`，`action` 扩展 `order_sync/plan_create/execution_import/execution_add/assessment_create/assignment_upsert/swap_request/swap_decide/template_pick/sign_doctor/sign_patient/task_close`，并带操作人 `user_id/user_name`。

---

## 八、接口设计

前缀 `/rehab/clinical/*`，全部沿用 compact 契约与 `confirm=true`，**写接口带 `operator_user_id`/`operator_user_name`**（#12）。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/visits` | 住院列表 / 详情 |
| GET | `/orders` | 医嘱列表（按住院 / 长临 / 状态） |
| POST | `/orders/sync` | 手动触发抓取（管理员，演练默认） |
| GET | `/plans` / POST `/plan/create` | 计划查询 / 生成（长临分流） |
| POST | `/plan/finish` | 结束治疗（触发末期，R16） |
| GET | `/assessments` / POST `/assessment/create` | 评定单查询 / 生成（通用 + 特殊命中） |
| GET | `/assessment/mapping` / POST `/assessment/mapping` | 通用映射表维护（13 份候选） |
| GET | `/assessment/special-items` / POST `/assessment/special-items` | 特殊项目配置（关键词 / 候选模板 / 优先级）维护 |
| POST | `/assessment/pick-template` | 医生为映射不到 / 特殊多选一人工选定一份模板（#10/#13） |
| GET | `/treatment/cycles` / POST `/treatment/log` | 长嘱记录单查询 / 滚动新增一条治疗记录 |
| POST | `/execution/import` | 历史执行/收费记录导入（#4/#15） |
| POST | `/execution/add` | 新数据手动新增执行记录（#4/#15） |
| GET | `/assignment/day` / POST `/assignment/upsert` | 当日分配查询 / 管理员任意调整（无需双方同意） |
| POST | `/assignment/generate` | 触发当日自动分配（演练 / 写入） |
| POST | `/assignment/swap/request` | 发起调换（仅未开始任务，选接收人 + 任务） |
| POST | `/assignment/swap/decide` | 接收人同意 / 拒绝（`agree=true/false`）；同意后原子换派 |
| GET | `/assignment/swaps` / POST `/assignment/swap/cancel` | 调换申请列表 / 发起人撤回 |
| GET | `/tasks/mine` / POST `/task/close` | 我的待办 / 完成待办 |
| POST | `/sign/doctor` / POST `/sign/patient` | 医生 / 患者签名留痕（#14） |
| GET | `/comparison/overview` | 历次评估对比：按住院号取患者住院列表与各次评定概况（R17） |
| GET | `/comparison/timeline` | 历次评估对比：指定 `sheet_code` 的跨就诊分数趋势（含期别、Δ） |
| GET | `/comparison/detail` | 历次评估对比：单个 record 全字段取值，供并列查看 |

跨模块调用（评定单生成要读模板、要建会话、要签名）走模块内 service 函数，不走 HTTP 自调用。

---

## 九、页面与端

| 端 | 入口建议 | 首屏 | 关键操作 |
|---|---|---|---|
| 治疗师端 | `/rehab-therapist` | 今日待治疗患者（按分配） | 打开记录单、写治疗记录、**手动新增执行记录**、补签名、发起任务调换（未开始）、看待办 |
| 评估师端 | `/rehab-assessor` | 待评定患者（首次 / 中期 / 末期分栏） | 言语 / 认知特殊评定单**先人工选一份模板**、打开评定单填写、签名、发起任务调换（未开始）、看待办 |
| 管理端 | `/rehab-clinical-admin` | 计划总览 + 异常告警 | 通用映射表维护、特殊项目配置、**任意调整当日分配**、need_review 强制映射复核、模板兜底 |

| 历次对比页 | `/rehab-comparison` | 按住院号搜患者，列出历次住院 | 选量表看跨就诊分数趋势、期别标注、并列原文查看（R17，只读） |

三个端 + 对比页均为自包含 HTML（沿用 `rehab-schedule.html` / `rehab-forms.html` 风格），不引入前端框架。文书填写复用 `/rehab-forms-board` 的在线填单页，通过 `form_session_id` 跳转。三端入口与权限将来并入 OA，由登录人 `user_id`/`user_name` 确定（#12）。

---

## 十、与现有系统的复用与改造点

| 现有能力 | 复用方式 | 需要的改造 |
|---|---|---|
| 排班 | 分配算法直接读 `rehab_schedule` | 无；角色按「医生」口径统一 |
| 文书模板 | 评定单 / 记录单按 `sheet_code` 引用 | 无 |
| `rehab_form_session` | 评定阶段 / 记录周期各建一个会话 | 建议加 `biz_type, biz_id` 两列，显式关联业务单据（可选，可用 `stage` + `visit_no` 反查） |
| 多阶段 evaluation | 存量仍用 `sheet.stages`；新评定单用 `sheet.period_mode='assess_time'` + `period` 分三份记录 | 已实现：转换器识别三个评定时间勾选项，DB 唯一键加 `period`，前端按期别 Tab 独立加载 / 保存 / 提交 / 签名 |
| log 记录单 | 长嘱治疗记录单直接复用；临嘱不用 | 无 |
| 交接班签名 | 医生签名复用 `call_yangcheng_sign_serve` 同款 | 签名 msg 换成本业务标识；产出写 `rehab_sign_log` |
| 患者签名 | 移植 `gylmodules/temp/signature.py` | Pillow 依赖 + 字体外置配置；仅占位留痕 |
| `GYL_FEATURE_REHAB` | 新路由在同一开关下注册 | 无新 feature flag |
| 审计 | 写 `rehab_change_log` | 扩展 `action` 枚举，带操作人 |

---

## 十一、GitHub 同类项目经验借鉴（附诚实说明）

**说明**：检索到的同类项目多为教学 / 展示性质，星数参差，并非都是「生产级高星」。此处不堆砌星数，只提取**可迁移的设计模式**——这才是真正有价值的部分。

| 来源类型 | 可借鉴点 | 在本设计的落地 |
|---|---|---|
| AI 原生医院顶层设计（六层架构 / DDD 限界上下文） | 按限界上下文划分业务域，域间只通过明确接口通信；主数据（EMPI）统一治理，下游只引用 ID | 第四章模块清单；`rehab_visit` 作为主数据，各业务表只存 `patient_id/visit_no` |
| His / Clinic HIS（Celery + Redis 异步任务、多库分工） | 定时抓取与耗时任务独立于 Web 请求；只读源与业务主库分离 | 6.1 cron 入口 + `call_new_his_pg`；HIS 只读 |
| CliniCare360（CQRS 读写分离 + BullMQ 队列） | 高频读（待办、分配结果）与写分离；队列削峰 | 待办中心读表独立；分配结果预生成，页面只读 |
| CliniJoy AI（CP-SAT 约束优化 + 贪心后处理 + 公平性评分） | 两阶段分配：硬约束求解 + 软目标优化；用 Satisfaction Score 度量公平 | 6.4 评分算法一期落地，CP-SAT 二期可插拔 |
| 康复管理类系统（患者 / 治疗师 / 治疗计划 / 进度追踪四件套） | 领域对象划分与本项目高度一致，验证了模型合理性 | 第五章领域模型 |
| MediCore HCMS（数据库级 RBAC + 审计 + 状态约束触发） | 权限下沉、关键状态流转用约束 / 事务保证 | 沿用 `rehab_admin` + `rehab_change_log`；状态机显式校验 |
| FHIR CarePlan / Task（临床计划与任务的标准建模） | 「计划—活动—任务」三层结构、任务有来源与状态 | `care_plan → assessment/treatment → task` 映射；`task.type/source_id` |

**未采纳及原因**：微服务拆分（体量不匹配、分布式事务成本）、PostgreSQL 替换（沿用现有 MySQL 8）、下推数据库触发器做业务规则（降低可测试性，本项目坚持纯函数 + 测试）。

---

## 十二、分期落地路线

### Phase 0：规则确认与准备（评审期）
- 确认 A7、A10 细分、A13（中期天数）、A14（兜底默认组）；A1/A2/A3/A5/A8/A9/A11/A12 已确认。
- 输出：`rehab_special_item` 3 行种子、`rehab_assess_mapping` 13 份初始数据（ICD/科室关键词初稿联调）、建表脚本。

### Phase 1：医嘱抓取 + 治疗计划（可独立验收）
- `rehab_visit/order/care_plan/sync_state` 表 + 同步 cron + `/orders`/`/plans`/`/execution`；一医嘱一计划、长临分流。
- 验收：长嘱无结束时间可建计划、临嘱不建记录单、收费流水幂等导入、停止医嘱回填终止。

### Phase 2：评定单生成 + 选单（核心业务闭环）
- 评定规则（R4/R5/R6/R7/R8/R11）+ 映射护栏 + 新老数据流 + 19 份模板导入 + 签名；验收：D=6/7/14 分期、神经诊断不落骨病模板、新数据映射不到提示医生、历史多选一可复现随机、医生/患者签名留痕。

### Phase 3：分配 + 治疗记录 + 待办（端到端跑通）
- 分配算法 + 人工调整 + 未开始任务调换（R10）+ 长嘱滚动记录（R12）+ 待办中心 + 三个端页面；验收：已开始任务不可调换、每次治疗滚动加行、待办按角色派发与签名闭环。

### Phase 4：历次评估对比 + 增强
- **历次评估对比（R17，必做）**：`/rehab/comparison/*` 三接口 + `/rehab-comparison` 页面；按住院号跨就诊对齐量表、提取数值指标、输出趋势与 Δ；无新增表、只读。验收：同一患者多次住院的同类量表能按住院次数排出趋势，新/旧模板版本按 sheet_code 归一，草稿不计入。
- 增强（可选）：CP-SAT 全局优化、公平性看板、报表投影（`HANDOVER.md` 5.3 双轨方案）、移动端适配。

**每期都要求**：`pytest gylapi -q` 全绿、前端 `node --check`、新规则有纯函数单测、写操作有审计。

---

## 十三、风险与决策记录

| 风险 / 决策 | 说明 | 应对 |
|---|---|---|
| HIS 字段不确定 | 医嘱字段实际名称/格式未联调 | Phase 1 字段映射配置层，联调只改配置不改逻辑 |
| 频次自由文本 | 若 HIS 给「每日一次/每周三次」等文本 | 文本→次/天解析规则，失败进告警待办 |
| 特殊项目模糊匹配误判 | `item_name` 含关键词但非目标项目（如「言语吞咽协调训练」同含两词），或多选一细分词命中错 | 按 swallow→speech→cognitive 固定优先级取首个并写 `reason`；多选一仅预选，最终以医生人工确认为准；冲突进复核 |
| 项目名称不含关键词 | 项目改名后不含任一关键词 | 关键词配置化管理（管理端可增补，无需改代码）；新名进 `template_pick` 告警由医生/管理员补关键词，不自动建特殊评定单 |
| 长嘱无结束时间 | 结束时间可空、后续回填 | 状态机支持「进行中→停止→终止」，R16 |
| 中期触发近似 | 固定里程碑天数非真实中点 | A13 校准；可选医生补录 expected_D 备选方案 |
| 老数据强制映射离谱 | 神经诊断落骨病模板 | 大类护栏 + need_review + 审计 |
| 历史随机不可复现 | 每次回填结果不同 | 确定性 hash 取模（#13） |
| 「医生排班」歧义（A8） | 已确认按康复人员排班 | 角色统一按「医生」口径 |
| 评定单阶段未填完 | 患者提前出院 | 计划终止关闭未到期阶段待办，标 `closed_early` |
| 并发写入 | 4 worker 同时处理同一住院/计划 | 医嘱幂等键 + 计划唯一键 + DB 事务，不用进程内锁 |
| 记录滚动加行冲突 | 同一次治疗重复提交 | 幂等键 `(cycle_id, treat_date, staff_id)`；历史导入 `(visit_no, his_order_id, 发生日期, 计费人)` |
| 调换与改派并发（R10） | 同意同时管理员改派 | 状态变更 `WHERE status='pending'` 条件更新 + 事务；生效前复核任务仍属发起人 |
| 调换超时 | 发起后接收人当天未处理 | 18:00 自动 `expired`，保留原分配 |
| 签名业务原因 | 20002 用户暂未登录 | 交接班同款透出，不伪装成功 |
| 数据体积 | 记录按次累积、患者签名图片膨胀 | log 按计划分会话；签名图片外置存储/引用（后续） |

---

## 十四、评审 Checklist

请业务方在评审时确认：

- [ ] 待确认假设取值：A7（权重）、A10 细分（跨时段/超时点）、A13（中期天数默认 4 / 无执行判定 3 天）、A14（兜底默认大类）。已确认：A1/A2/A3/A5/A8/A9/A11/A12。
- [ ] 长嘱结束判定：停止医嘱回填 vs 连续无执行（默认 3 天）是否都启用。
- [ ] 历史 D 口径：`done_days`（有执行的不同日期数）vs 首末执行日期跨度（二选一）。
- [ ] `rehab_assess_mapping` 13 份 ICD 前缀 / 科室关键词初稿由病案/医务确认，确认大类护栏分组。
- [ ] 三类特殊项目关键词（吞咽/言语/认知）与 6 份评定单对应关系；不做编码白名单；确定性随机是否认可。
- [ ] 三端入口与权限并入 OA 的对接方式（`user_id`/`user_name` 传递通道）。
- [ ] 患者签名仅占位图片（非 CA 法律效力）是否可接受。
- [x] 患者标识映射（v2.1 已确认）：`patient_id`=住院号、`visit_no`=病人住院id、`visit_seq`=住院次数。
- [x] 历次评估对比口径（v2.1 已确认）：跨多次住院、按住院号聚合、按 sheet_code 对齐量表、取数值字段出趋势。
- [ ] 报表统计字段口径（可留 Phase 4）。

---

> 本稿为设计阶段产出，确认后进入分期开发；任何规则调整先更新本稿 R / A 编号，再改实现，保持文档与代码一致。
