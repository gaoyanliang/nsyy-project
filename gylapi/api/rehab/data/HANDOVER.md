# 康复系统交接文档

> 适用范围：康复排班 + 康复记录 + 康复主数据（`rehab` 模块全量）。
> 文档日期：2026-12-13。交接人 / 接收人：待填写。
> 代码基线：以当前工作区代码为准；当前分支 `312` 存在大量**未提交改动**，正式交接前必须先确认提交基线与线上版本一致（见第六章）。

---

## 一、系统速览

康复系统是 GYL（高压氧）项目下的一个业务模块，**不是独立服务**。它跑在 `gylapi`（FastAPI）进程里，通过开关 `GYL_FEATURE_REHAB` 控制路由是否注册；数据库、Redis、日志、鉴权、响应契约全部复用 `gylapi` 的公共底座。

| 入口 | 地址 | 说明 |
|---|---|---|
| 排班页面 | `GET /rehab-board` | 自包含 HTML，调 `/rehab/*` 接口 |
| 康复记录 | `GET /rehab-patient-history` | 历史患者记录 + 内嵌评估对比；不再从导航进入模板编辑 |
| 康复主数据 | `GET /rehab-clinical-admin` | 模板设计/填单/模板列表 + 业务主数据；旧 `/rehab-forms-board` 等同此页 |
| 排班接口 | `/rehab/*` | 前缀见 `../schedule/router.py` |
| 文书接口 | `/rehab/forms/*` | 前缀见 `../master/router.py`、`../record/router.py` |
| 指标看板 | `GET /dashboard` | 服务级，非康复专属 |

前置条件：

- 开关 `GYL_FEATURE_REHAB` 必须为 `true`（local/prod 配置文件当前均为 `true`），**改开关需重启服务**。
- `GYL_DB_ENABLED=true`，数据库用 `GYL_DB_*` 指向的库（本地 `nsyy_gyl`）。
- 三个建表脚本都必须执行过（均集中在 `../sql`、均可重复执行）：`rehab_schema.sql`（排班）、`rehab_forms_schema.sql`（文书）、`rehab_clinical_schema.sql`（临床业务）。
- 页面改动只需强刷浏览器（Ctrl+F5）；后端改动需重启 `gylapi`。

一句话记忆：**排班管「谁在什么半天上什么班」，文书管「一张纸长什么样、谁填了什么、历史怎么留痕」**。

---

## 二、设计思路

### 2.1 架构定位与硬边界

- 严格独立：康复系统属于 `gylapi`，与老 Flask `../../../../main.py`、门诊 `main_mz.py`（6094）完全隔离。不得迁移/复用门诊代码（`outpatient_queue/`、`shm_medical/`、`mz_*`），门诊系统当前暂不处理。
- 复用底座：DB 只走 `../../../core/db.py` 的 `Database`；响应走 `gylapi/api/legacy.py` 的 compact 契约；日志走 `core/logging.py`；鉴权走 `SecurityMiddleware`。
- 多 worker 安全：`gunicorn` 保持 **4 worker**，不改成单进程。所有规则常量用 `tuple / frozenset / MappingProxyType`（`config.py`），纯算法放 `schedule/service.py`，**禁止模块级可变 dict/list/set、lru_cache、进程内标志位**。需要互斥用 Redis/DB，不用 `threading.Lock`（除非进程级资源初始化）。
- 路由 I/O：同步 DB 的路由写普通 `def`（FastAPI 自动放线程池），不在 `async def` 里做同步 DB。

### 2.2 后端分层

| 层 | 排班 | 文书/主数据 | 职责 |
|---|---|---|---|
| 路由 | `rehab/schedule/router.py` | `rehab/master/router.py`、`rehab/record/router.py` | 参数解析、`confirm=true` 校验、管理员鉴权、异常转 code=50000、compact 响应 |
| 规则/算法 | `rehab/schedule/service.py`、`config.py`、`schedule/calendar_data.py` | `master/schema.py`、`master/converter.py` | 纯函数：排班规则、调休窗口、字段校验、docx 解析 |
| 存储 | `rehab/schedule/store.py` | `master/store.py`、`record/store.py` | 参数化 SQL、事务写入、审计日志、查询聚合 |
| 页面 | `static/rehab-schedule.html` | `static/rehab-forms.html` | 自包含 HTML/CSS/JS，同源调用接口 |

响应契约：成功 `{"code":20000,"data":...}`，失败 `{"code":50000,"res":"..."}`，HTTP 均 200；日期用 `YYYY-MM-DD`（不走旧 RFC 822）。所有写接口必须带 `confirm=true`，否则只演练不写库。

### 2.3 排班核心设计

- **半天粒度**：`AM`/`PM` 为最小单位；行政班为周一至周五 AM+PM、周六 AM（5.5 天）；节假日不排，补班日按工作日。
- **时间固定**：夏季 5–10 月 `08:30-12:00 / 14:30-18:00`，冬季 11–4 月 `08:00-11:30 / 14:00-17:30`，不逐年配置。
- **两部独立**：`12496` = 康复治疗一部，`12497` = 康复治疗二部，各自排班。
- **值班**：治疗师在周六 PM、周日与节假日每半天 2 人；评估师不上周末、节假日每半天 1 人。
- **兼岗去重**：同一自然人（同姓名+同科室）若同时有治疗师/评估师两条档案，行政班、值班、调休、年假一律落在 `staff_id` 最小的主档案，半天只排一次（否则调休休不完）。
- **调休**：值班 1 个半天产生 1 个半天额度；有效期为**次日起 1 个自然月**，且截断到当年 12/31，跨年清零；按笔记录，优先整天消费（AM+PM），只替换行政班格，不覆盖值班格；多笔按时间顺序消耗。
- **年假**：默认每人每年 5 天（10 个半天），可按人在 `rehab_staff.annual_leave_days` 配 0–30；历史数据按全年均匀分散到工作日，入职前/离职后不排，排在调休消费之后；不产生也不消耗调休。
- **日历**：`rehab_calendar` 只存例外日（节假日/补班），普通工作日与周末由 `weekday()` 推导；2025/2026 节假日内置在 `calendar_data.py`，新年只需补常量。
- **回填**：按日期区间重建（删 `generated` 排班、全部调休额度、日历例外后重插），`source=manual` 人工行保留且不被覆盖；默认演练，CLI 必须 `--write`、API 必须 `confirm=true` 才写库。
- **审计与权限**：所有写操作与业务数据同事务写 `rehab_change_log`；普通管理员可改业务数据，三位种子超级管理员（王辉 / 刘春敏 / 崔世阳）可增删管理员；特殊账号 `admin` 拥有全部权限。

### 2.4 电子文书核心设计

- **模板不可变**：`rehab_form_template` 按 `sheet_code + version` 存 `schema_json`（纯数据：页 / 块 / 表格单元格 / 内嵌字段 / 动态行）。每次保存生成新 version，发布只影响新填单；历史记录按自己的 `form_version` 渲染，不随模板改版变化。
- **字段 key 稳定**：字段拖动、改标签都不换 key，所以填写值不会丢；值按 key 存 `values_json`。
- **会话与修订**：`rehab_form_session`（按患者/就诊/阶段）+ `rehab_form_record`（`revision` 递增、提交后只读）。评定时间分期单（`sheet.period_mode='assess_time'`，模板含「评定时间 □初期评定 □中期评定 □末期评定」）在同一患者会话下按 `period=initial/mid/final` 存**三份独立记录**，各自保存/提交/签名，保存时自动勾当前期、取消另两期；`period=''` 为普通单。存量多阶段模板（`sheet.stages`）仍共用一条记录、按阶段合并保存，不再用于新导入。
- **docx 转换**：只解析 `word/document.xml`，保留 `gridSpan/vMerge`、列宽、居中/加粗、软回车；`☐` 与下划线填空转成带稳定 key 的字段。神经/妇产/脊髓/帕金森的「初期/中期/末期康复评定」自动合并成一份多阶段评估单；心脏单拆成患者信息/康复评估/康复治疗。带「评定时间 □初期评定 □中期评定 □末期评定」三个勾选项的评定单只生成**一份模板**（`sheet.period_mode='assess_time'` + `period_fields`，`stages=[]`），不再拆块；填单页按期别 Tab 存三份独立单。未带这三勾选项的版式沿用旧逻辑：**单表三期**（骨科、疼痛等把三期写在同一张大表、用第 2/22/42 行标题分段）按阶段标题行拆成「共用表头 + initial/mid/final 三块」，写入 `sheet.stages`，字段 key 沿用原行号不重复；否则整表只认成「初期」，设计器阶段内容复制无其它阶段可选。已导入的旧模板需重新导入同一 docx 才生效。
- **计算字段**：`computed` 字段为只读显示，值由 `evalComputed()` 安全递归下降解析得到（不用 `eval`），支持 `+ - * / % ^ ()`、比较与逻辑运算、`sum avg min max count navg round abs floor ceil if`、字段 key 与 `{key}` 引用，可跨组件、跨行。Berg/Barthel/MMSE/Morse/GCS/FIM 预设自带总分字段。
- **列宽模型（借鉴 ProseMirror columnResizing）**：一张表只渲染**一个 `<table>` + 一个 `<colgroup>`**，全表共用一份 `block.cols_mm`（网格列宽，保留 3 位小数）。不再按 `rowSpan` 拆子表、不再用 `group_cols` 分段列宽——那正是「上下错位 / 调一处牵连多行」的根源。合并单元格（`colspan/rowspan`）只横跨若干网格列，自动跟随每列宽度，所有行的列边界天然对齐。
  - 拖标尺 ⋮ 或单元格右缘把手 = 调整**某条列边界**，只改变它左右相邻两列（`resizeColumn`，此消彼长），其它列与 A4 总宽完全不变。
  - 把手只在**真实列边界**渲染（`columnEdges()`：某边界只要在任意一行是「左格右缘 + 右格左缘」的分界就算真实），合并单元格内部不显示把手。
  - 属性面板可精确输入单列 mm（差额按比例分摊其它列）或整表列宽；「恢复导入宽度」取 cols_mm。标尺数字即列宽；拖边界到单列 `COL_MIN_MM=6mm` 会停住（一宽一窄、总宽不变），拖动提示明确标出「已到最小，可改拖另一侧」；拖拽计算用 `Number.isFinite` 判定，拖到 0 不再被 `||` 误当成缺省值回退导致"往左拉不动"。
  - **docx 遗留窄列自动规整（`normalizeGrid()`，渲染前执行）**：docx 转换常留下 5~8mm 的 padding 空列，使相邻行的「左/右」分界落在不同网格列（如 Fuglmeyer 行分界在第5列、Brunnstrom 行在第4列），竖线永远差一点、列宽怎么调都对不齐。规整把这些「无任何单元格完整占据」的纯窄列宽度并入左邻列，并同步重映射所有单元格 `c`/`colSpan`，让所有行共用同一套列边界。满足三条件才折叠：列宽 <12mm、首列以外的列、没有任何 `colSpan=1` 的单元格独立占据（避免误伤用户手动拖窄的独立列）。幂等，每表 `__grid_fixed` 标记只做一次；设计态在 `setSavedBaseline()` 前规整，不误报脏状态；填单/历史/预览态共用同一渲染入口同样受益，字段 key 不变所以填写值不丢失。
  - 旧数据的 `group_cols`/`col_mode` 字段由 schema 保留兼容但渲染忽略。经过窄列规整后，同一评估区内各行的「左/右」分界自动统一；若确有语义上需要不同分界的行，仍可用「向右合并/拆分单元格」手工调整。
- **简单记录单（log 模式）**：像「器械训练评估记录表」「康复治疗记录单」这类固定表头 + 空白记录行的单子，导入时由 `docx_to_log()` 自动识别：`sheet.kind='log'`，结构为「基本信息表 + 一个 `repeat` 块（`log_date=true`，首列日期字段）」。基本信息按 docx 原始空格拆成独立可编辑字段（科室/姓名/性别/年龄/住院号各一个单行框，诊断/主要问题为多行框），填单编辑态显示为带边框输入框，预览/打印仍是 Word 下划线风格；已导入的旧结构需重新导入同一 docx 才会更新。直接存为已发布模板，重复导入同一 docx 只更新内容不升版（已自定义时另建版本）。**记录单已纳入模板列表统一管理**（方案①）：列表带「记录单」badge 与创建/编辑时间，可软删除/恢复/改名备注；「载入编辑」进设计器改字段（设计器识别 `kind=log` 后保存按钮变「保存新版本」、隐藏发布按钮、不做后端定时自动保存，避免刷版本），保存走 `POST /rehab/forms/log/structure`。导入简单记录表后先生成模板并载入设计器供校对（不再直接跳到在线填单）；填单侧仍只有「选单据 → 填记录 → 新增今日记录」。新增行自动填当天本地日期，行数据存在 `values_json`（key 带行序号）；`min_rows=3` 只作为首次打开时的默认行数，填单时点任意行「删」会删除该行并将其后行数据前移，可删到 0 行，显式行数存 `repeat块key#rows`；视图、打印、历史预览都按实际行数渲染。写接口 `/rehab/forms/log/import`（管理员 + confirm）；复杂评估单走原设计器/版本流程。
  - **结构自定义**：设计器工具栏「编辑记录列」或点击下方记录列的列名，可改上方基本信息字段名/类型、增删字段，改记录列名、增删列（首列日期不可删）；弹窗先「应用到设计稿」，再点「保存新版本」写入后端。填单页也保留「编辑表头与记录列」入口，直接保存为新版本。字段 key 恒定、改名称不丢值；保存走 `POST /rehab/forms/log/structure`（管理员 + confirm），**新建发布版本**（v2、v3…），旧版本与历史记录按各自 `form_version` 原样渲染。新版本打 `sheet.customized=true`，docx 重新导入时不再覆盖而是另建版本。`list_history` 按 `sheet_code` 过滤，改版前的历史单子仍可见。
- **单元格操作（借鉴 Tiptap 气泡菜单 / Handsontable 上下文操作）**：点选单元格后在其上方就近出现快捷条（合并右/下/所选、拆分、上下插行、删行、加列），右键同格可打开完整菜单（含复制/粘贴、改文字、居中）。所有入口统一走 `doAction()`，侧栏原按钮完整保留。按钮按当前选中状态实时置灰/可用（右侧或下方无格、非合并格等）；侧栏显示「当前行/列/跨格数」。合并后保持选中合并格，可连续操作；向下合并只移除被并入的那一格，不再连带删除下方整行的其它列内容（跨度不对齐时提示先拆分）。列宽把手命中区 8→12px，拖拽时有淡橙高亮；气泡条随画布滚动用 `requestAnimationFrame` 重定位，不触发整表重建。
- **软删除**：模板删除只置 `deleted=1`，列表与填单不可见但数据保留、可恢复；历史记录仍可查看；保存时不再复用已删除草稿。列表显示创建/编辑时间。
- **模板复制**：列表每行「复制」生成一份独立新单据——新 `sheet_code`（原前缀+`_cp随机码`）、所有字段 key 及其 `show_if/computed/bind` 引用前缀同步替换、名称加「（副本）」、落为 v1 草稿（可继续编辑后发布），原模板和历史记录完全不变；评估单/记录单都支持，已删除行无此按钮。走 `POST /rehab/forms/template/copy`（管理员 + confirm）。

### 2.5 前端设计

- 单文件自包含 HTML，无外部 CDN，便于内嵌 OA iframe 与离线部署。
- 样式分层：基础样式 + `doc-style`（A4 打印）+ `designer-enhance` + `motion-layer`（文书页）/ `rehab-motion-layer`（排班页）。新增视觉改动放独立层，便于整体回滚。
- 动效克制：只做 hover/按压微反馈，优先 `transform / background-color`；`prefers-reduced-motion` 与 `@media print` 关闭动画；电子病历高频录入以护眼、不卡顿为先。
- 性能约束：`renderDesigner()` 全量重建是主要卡顿来源，拖拽列宽、局部刷新计算值等路径不重建整表；不在大量图标/单元格上挂 `box-shadow/filter` 动画。
- 编辑器交互：字段库分组排序、收藏、评分预设可编辑（配置**存后端全科共享**，localStorage 仅离线缓存/降级）；计算规则用大弹框 + 左侧「阶段/块/行」层级树 + 搜索 + 多选 + 系数 + 实时公式预览；选中组件在画布橙色实线高亮，多选为橙色虚线。
- **属性面板重构**（借鉴 Syncfusion Form Builder / FcDesigner / VectorEngine Inspector）：顶部字段信息条（类型徽章 + 名称 + 可复制 key）+「显示/数据/联动」三个分面标签 + `<details>` 可折叠分组（基础/填写默认展开，外观默认收起）+ 危险操作独立红底区块（删除字段不与普通操作混排）+ 按字段类型动态显隐（选项仅 radio/select/checkbox、输入宽度仅文本类、图片位置仅 image）。切分面状态记在 `state.fieldFacet`，折叠状态由浏览器原生记住。所有原 class 名保留，`bindFieldForm` 绑定不变。
- **填单性能**：computed 字段索引按 schema 弱引用缓存（`computedFields()` + WeakMap），按键重算总分不再每次遍历整棵 blocks→rows→cells→parts 树；填单态 input/change 本就只做局部 `updateComputedDisplay()`，不重建整表。
- **权威量表满分校验**：`scoreRowParts()` 按各评分项选项数值上限/下限**自动求和**推导满分（Berg 56、Barthel 100、MMSE 30、GCS 3-15、FIM 18-126、Morse 110 等均由选项推导，不手写），写入字段 `score_min/score_max/score_hint`（后端 schema 显式保留）；填单总分超出范围时红字 + title 提示，不阻断填写。
- **通用表格体检** `validateAndFixTable()`（原 `normalizeGrid` 升级）：渲染前统一自检修复——非法 colSpan/rowSpan 钳制为 1、起点越界格移除、colSpan 超出右边界截断、docx 遗留窄列并入左邻并重映射列号；幂等（`__grid_fixed`），不误伤手动拖窄的独立列。
- **签名留痕**：`/rehab/forms/record/sign` 把已提交记录标记 `signed`，写 `signed_at/signed_by` 并同步 session 状态 + 审计；前端填单侧栏「标记已签名」入口。**仅状态留痕，CA 电子签名需另行对接**。

### 2.6 数据安全约定

- 全量 SQL 参数化；写操作不重试、失败回滚抛 `DatabaseError`（前端转 code=50000）。
- 业务入参不脱敏（患者姓名/住院号照常写日志）；只有日志 formatter 对 password/token/secret/id_card/phone 置 `***`。
- 所有写操作留审计；模板软删除与恢复同样审计。

---

## 三、文件位置地图

### 3.1 代码与页面

| 路径 | 作用 |
|---|---|
| `../__init__.py` | 模块标识 |
| `../config.py` | 规则常量、科室编码、角色/班次类型、管理员与审计动作名 |
| `../calendar_data.py` | 2025/2026 国务院节假日与补班数据 |
| `../service.py` | 纯算法：`generate_schedule`、调休窗口 `credit_window`、额度消费 `plan_credit_consumption`、日期/人员校验 |
| `../store.py` | 排班数据读写、周视图聚合、单元格修改联动、拷贝上周、审计、`admin` 权限判断 |
| `../router.py` | 排班域全部 HTTP 接口 |
| `../importer.py` | 人员名单 CSV/JSON 归一化与 CLI 导入 |
| `../backfill.py` | 历史数据回填 CLI（默认演练，`--write` 才写库） |
| `../sql/rehab_schema.sql` | 排班域建表与存量库增量 ALTER |
| `staff_list.csv` | 人员名单（159 人：一部 94 / 二部 65，含入职日期与 HIS 账号） |
| `../README.md` | 调休/年假规则与回填验收口径（**部分统计数字已过时，以代码与本文为准**） |
| `../forms/converter.py` | docx → 模板草稿（拆单、多阶段合并、合并单元格与字段还原） |
| `../forms/schema.py` | 模板 schema 校验、字段类型白名单（含 `computed`）、`group_cols` 精度保留 |
| `../forms/store.py` | 模板/会话/记录存储、软删除与恢复、历史聚合、审计 |
| `../forms/router.py` | 电子文书域全部 HTTP 接口 |
| `../sql/rehab_forms_schema.sql` | 文书域建表与幂等 ALTER（软删除列、`updated_at`、`period` 列及含 `period` 的唯一键、`signed_at/signed_by`、`preset_pref`）（原 `forms/sql/`，已归拢） |
| `康复文书2026年12月` | 16 份 docx 原单（导入来源，可用 `GYL_REHAB_FORMS_DOCX_DIR` 覆盖目录） |
| `../../../static/rehab-schedule.html` | 排班页面（5 个内部 Tab） |
| `../../../static/rehab-forms.html` | 康复记录/康复主数据共用页（模板设计/填单/历史/模板列表/业务主数据 5 个内部 Tab） |
| `gylapi/static/rehab-clinical-admin.html` | 旧独立管理端页面，已合并入 `rehab-forms.html`，仅作回滚参考 |
| `../../../health.py` | 静态路由 `/rehab-board`、`/rehab-patient-history`、`/rehab-clinical-admin`、`/rehab-clinical-workbench` |
| `../../__init__.py` | `REHAB` 开关下注册两个 router |
| `../../../tests/test_rehab.py` | 排班域 45 个单测 |
| `../../../tests/test_rehab_forms.py` | 文书域 25 个单测 |
| `../../../../config/gyl.env.local` / `gyl.env.prod` | 环境配置（含 `GYL_FEATURE_REHAB=true`） |
| `../../../../deploy/start_gylapi.sh` / `stop_gylapi.sh` / `crontab.example` / `logrotate.conf` | 部署与运维脚本（gunicorn 保持 4 worker） |

### 3.2 数据表

| 表 | 用途 |
|---|---|
| `rehab_staff` | 人员名单（科室、岗位、入职/离职日期、HIS 账号、年假天数） |
| `rehab_calendar` | 日历例外日（节假日 / 补班） |
| `rehab_schedule` | 排班明细（日期 / 半天 / 人 / 班次类型 / 来源），唯一键 `(cal_date, slot, staff_id)` |
| `rehab_comp_credit` | 调休额度台账（产生半天、剩余半天、有效期） |
| `rehab_change_log` | 排班域写操作审计 |
| `rehab_admin` | 管理员名单与超级管理员标记 |
| `rehab_form_group` | 文书分组 |
| `rehab_form_template` | 模板版本（`sheet_code + version` 唯一，含软删除与时间戳） |
| `rehab_form_session` | 填单会话（患者 / 就诊 / 阶段 / 状态） |
| `rehab_form_record` | 填写记录（按 key 的值 JSON、模板版本、`period` 分期、revision、状态） |

> `rehab_batch` 已删除：名单一次性维护，回填幂等改按日期区间重建。
> 报表用的 `rehab_form_report` / `rehab_form_report_item` **尚未建表**，方案与前提见 5.3。

### 3.3 接口清单

排班域（`../router.py`，前缀 `/rehab`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/staff` | 人员列表 |
| POST | `/staff/import` | 批量导入名单 |
| POST | `/staff/update` / `/staff/delete` | 人员增删改（管理员） |
| GET | `/calendar` | 日历例外日 |
| GET | `/schedule` | 排班明细查询（日期/科室/岗位/姓名筛选） |
| GET | `/schedule/week` | 周视图数据（人员纵列 × 7 天 × AM/PM） |
| POST | `/schedule/cell` | 改班次/人员/日期/时段，联动调休（管理员 + confirm） |
| POST | `/schedule/copy` | 拷贝上周排班（管理员 + confirm） |
| GET | `/comp-credits` | 调休额度台账 |
| GET | `/batches` | 兼容旧字段的批次占位 |
| GET | `/admins` | 管理员列表 |
| POST | `/admin/add` / `/admin/delete` | 管理员增删（仅超级管理员） |
| GET | `/change-log` | 操作审计查询 |
| POST | `/schedule/generate` | 按规则生成排班（演练/写入） |
| POST | `/history/backfill` | 历史数据回填（confirm 才写） |

文书域（`../master/router.py` + `../record/router.py`，前缀 `/rehab/forms`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/bootstrap` | 模板列表 + 可导入 docx 列表（`include_deleted` 可带已删除） |
| GET | `/template` | 取模板（历史版本按 `template_id`，可带已删除） |
| POST | `/template/save` / `/template/update` | 保存新版本 / 改名备注（管理员） |
| POST | `/template/publish` | 发布版本（管理员 + confirm） |
| POST | `/template/delete` / `/template/restore` | 软删除 / 恢复（管理员 + confirm） |
| GET | `/import/list` / POST `/import` | 原单列表 / docx 转草稿（管理员，返回 `log` 标记是否为简单记录表） |
| POST | `/log/import` | 简单记录表直接生成记录单（管理员 + confirm；未自定义时更新内容不升版本，已自定义时另建版本） |
| POST | `/log/structure` | 自定义记录单表头/记录列，新建发布版本（管理员 + confirm） |
| GET | `/session` / POST `/session/create` | 会话查询与新建 |
| GET | `/history` | 历史单子（`patient_id` 留空看全部，填则按患者） |
| GET | `/record` | 取填写记录 |
| POST | `/record/save` / `/record/submit` | 保存 / 提交（confirm） |

---

## 四、目前实现的功能

### 4.1 排班

- 周视图：按日期区间查询，支持科室 / 岗位 / 类型 / 姓名筛选与统计卡片；上一周 / 下一周 / 本周切换；一键「拷贝上周」。
- 单元格编辑：改班次（行政班 / 值班 / 调休 / 年假）、改人员、改日期时段；新增/改成值班会重建调休额度并安排消费，删除值班回收额度并恢复行政班，删除调休格退回来源额度；全部同事务 + 审计。
- 人员名单：按科室/岗位/关键字筛选，页面新增、编辑、删除（含 HIS 账号、入职/离职日期、年假天数）；CLI 批量导入 CSV/JSON（别名归一化、前导 0 保留、入职日期必填）。
- 值班与调休：按人/按日查看值班分布与调休额度台账，支持按年度/类别筛选；调休有效期按自然月、跨年清零；兼岗按自然人只记一次。
- 操作记录：按时间、动作、操作人、关键字查询审计日志。
- 管理员管理：超级管理员增删管理员，普通管理员维护业务数据。
- 历史回填：2025–2026（含 2027-01-03 收尾）已回填，演练与写入分离，`manual` 行保留；本地库验收约 12.4 万条排班、1058 笔调休（消费率 100%）、129 个自然人均有值班。

### 4.2 电子文书

- 模板设计：从 docx 导入草稿；左侧字段库（控件 / 结构 / 康复评分分组，可搜索、收藏、预设可编辑）；拖字段入格、跨格移动、多选、合并/拆分单元格、增删行列、改文字/对齐/加粗、换行符任意位置插入、撤销/重做、本地草稿自动保存。单元格操作可在选中处就地快捷条或右键菜单完成，按钮按上下文置灰，合并后保持选中；左侧「操作」页仍保留完整按钮集与当前位置提示。
- 属性面板：信息条 + 显示/数据/联动三分面 + 可折叠分组；字段类型/选项/HIS 绑定/显示条件/计算规则、隐藏字段名、右侧间隔、输入宽度（`100%` / `200px`）、图片位置；单元格文字、对齐、整表列宽（均分、恢复导入宽度）；危险操作独立区块。
- 评分预设：FIM/Barthel/Berg/MMSE/Morse/GCS 等可点击整段插入，自带总分自动计算 + 满分校验（超出范围提示）；Berg 两列自动对齐、满分 56。预设覆盖/收藏存后端全科共享。
- 计算规则：大弹框树形选字段（阶段 → 块 → 行）、搜索、多选、系数、函数与常量、实时公式预览；安全解析、跨组件跨行、只局部刷新计算值。
- 列宽：整表唯一标尺（带每列 mm 数值）+ 单元格右缘把手两种入口；拖一条边界只调相邻两列，其它列与总宽不变；把手只在真实列边界出现，合并单元格内部没有；拖动不重建整表；docx 遗留窄列在渲染前自动规整，各行「左/右」分界严格对齐。
- 模板列表：创建/编辑时间、状态与字段数、备注编辑、软删除与恢复、按 `sheet_code+form_version` 查看历史。
- 在线填单：新建/选择会话、按患者与阶段载入模板、字段填写（文本/多行/数值/日期/单选/复选/图片上传）、保存草稿、提交、打印；全局与按患者筛选的「历史单子」入口，可只读预览历史版本。
- 预览与打印：A4 纵向 210×297mm 按页边距渲染，所见即所得；打印关闭动画。
- 多阶段评估单：初期/中期/末期切换编辑，同条记录合并保存，打印同页呈现。
- **整段/整块复制（通用）**：设计器「操作」栏两种入口——「按阶段段名」把某段的全部表格块追加到其它段末尾，「按表格块」任选源块追加到指定块之后/文末；复制统一走 `源片段 → 深拷贝 → 克隆阶段重生成全部字段 key（含 show_if/computed/bind 引用改写）→ 追加到目标`，**保留目标原有内容**（不再替换），可撤销。段名不再写死 initial/mid/final：可在面板增删段名、点段名改名（同步所有块）、在单元格属性「所属段名」给任意块指定段（中文字段名也可），留空即表头/公共块不参与段复制。借鉴 BlockNote/Plate/ProseMirror 的 duplicate/insertBlocks 与"克隆阶段重生成 id"经验；字段 key 一次性重建而非插入后去重兜底，避免重复节点出现在原件之前时误改原 key。后端 `stage`/`stages` 本就是自由字符串、无需改表。**可视化与选行**：选择复制源/目标后画布实时高亮——源块蓝色实线框+「复制源」角标、目标块绿色虚线框+「追加目标」角标，阶段模式高亮整段全部块，切到「按表格块」会滚动定位到源块；「按表格块」模式列出源块所有行（默认全选，可全选/清空），勾选的行的画布单元格加淡蓝底，复制时只生成含选中行的新块（行号重映射），repeat 块仍整块复制。面板内也写清了「阶段=给块贴的分组标签」「表格块=一张独立表格」的定义。**浮层生命周期**：复制高亮只在"正在选择复制参数"期间存在，点画布/侧栏、切 tab、复制完成、载入模板、撤销/重做、预览、Escape 都会清除；单元格快捷条同理，焦点转到侧栏（含复制面板）即挂起，滚动/resize/重绘不会让它复活，点回画布单元格才恢复。**点空白取消选中**：点画布内非单元格区域（标题、列宽标尺、提示文字等）走 `clearCellSelection()`，清空 `selected`/多选、收起行工具条与快捷条；空白处连点安全，点单元格可立即重新选中。
- 简单记录单：导入 docx 自动识别为记录单，填单页按日期追加记录行（自动填当天日期）；记录单也在模板列表可见、可用设计器编辑（保存即新版本），打印与历史预览显示当时全部记录行。

### 4.3 工程能力

- 域开关 `GYL_FEATURE_REHAB` 控制注册；compact 响应契约；写接口 `confirm=true` + 管理员鉴权。
- 全量 SQL 参数化、纯算法无模块级可变状态、事务写入 + 审计。
- 测试：`test_rehab.py` 45 例、`test_rehab_forms.py` 25 例；最近一次全量 `pytest gylapi -q` **292 passed**，前端 `node --check` 与多组 jsdom/静态冒烟通过。

---

## 五、计划实现的功能

### 5.1 有明确依据的后续计划

| 功能 | 依据与现状 |
|---|---|
| PDF 底图 + 透明字段层 overlay | `../../../../README.md`「当前边界」明确尚未实现；`schema.py` 已有 `BLOCK_OVERLAY` 类型、前端已有「叠加图片」渲染分支，但转换器不生成底图、设计器未做上传与定位。目标是让含图形/复杂排版的原单（物理治疗、针灸、MOCA、心脏）高保真还原。 |
| 权威评分公式接入 | **已实现（大部分）**：`scoreRowParts()` 按选项上限自动推导满分，覆盖 Berg/Barthel/MMSE/GCS/FIM/Morse/VAS/Holden，超出范围提示。仍待接入的权威量表：WAB AQ 等需专门加权算法的量表（通用 `sum` 规则无法表达其计分）。 |
| OA 嵌入自动带操作人 | `config.py`、`router.py`、`rehab-schedule.html` 均留有注释：当前靠页面下拉/接口 `operator` 入参，将来 OA 嵌入后由 iframe URL 或请求头传 `user_name`，无需改表结构。 |
| 图片存储改造 | 当前图片压缩成 JPEG dataURL（最长边 1000px）存 `values_json`，量大时记录膨胀。建议改为文件/对象存储，库里只存引用。 |

### 5.2 建议评估（尚无排期，需业务确认）

- ~~评分预设配置的团队共享~~ **已实现**：预设覆盖/收藏走 `/rehab/forms/preset/pref` 存 `rehab_form_preset_pref`（全科共享），localStorage 降级。
- ~~电子签名~~ **签名状态留痕已实现**：`/rehab/forms/record/sign` + 前端「标记已签名」。CA 电子签名对接仍待业务确认签署时机/范围。
- 历史版本填写值迁移：当前版本升级不迁移旧记录的值；若业务要求"改版后旧单也能继续填"，需定义迁移规则。
- 排班规则配置化：节假日常量内置，新年需补 `calendar_data.py`；可改为年度配置导入。
- 统计与导出：按人/科室的值班、调休、年假汇总导出；文书按患者/时间范围批量导出。**文书统计报表的存储与查询方案已确定，见 5.3；统计字段尚未定，暂未实现。**
- 移动端适配：目前页面按桌面录入设计，手机端仅保证不崩、不保证高效录入。

### 5.3 文书统计报表方案（方案已定，未实现；待业务确认字段）

> 状态：**只记录方案，代码与表结构均未改动**。用户暂未决定统计哪些数据；确认第 1 步的三项输入后再动手。
> **数据库选型：沿用现有 MySQL 8，不引入 PostgreSQL**。下文提到的 PostgreSQL 项目（central2pg、formancy.ai）只作方法论参考，不是选型建议；所有 DDL、索引与查询均为 MySQL 语法。

**现状与瓶颈**：填写值全部压在 `rehab_form_record.values_json`（MySQL JSON 列）。现有索引只有主键、`(session_id, template_id, period, revision)` 唯一键、`(template_id, revision)` 和 session 表 `(patient_id, visit_no)`，**没有任何建在字段值上的索引**。按患者/单据取回整张单子很快；按字段值筛选、分组、聚合只能全表扫 + Python `json.loads`。字段 key 含点号（如 `10_ebd740ca_s1.info1.诊断.1`），SQL 里要用 `values_json ->> '$."10_ebd740ca_s1.info1.诊断.1"'` 整体加双引号；记录单动态行是 `d1#0`、`t1#1` 这类带行号 key，统计「某天做了几次治疗」还得遍历 JSON 所有 key。另外草稿保存是原地 UPDATE、提交后再保存会 INSERT 新 revision，不固定口径会把草稿和修订重复计入。

**目标结构：双轨（写入轨不动，读取轨另建）**

| 轨 | 内容 | 原则 |
|---|---|---|
| 写入轨 | `rehab_form_record.values_json` 保持唯一真相源，保存/提交/历史/打印逻辑完全不动 | 业务零改动；报表失败不影响填单 |
| 读取轨 | `rehab_form_report` 报表宽表 + `rehab_form_report_item` 动态行子表，真实列 + B-Tree 索引 | 只摊平标记字段；可从 JSON 全量回放重建 |

- **`rehab_form_report`**（与「每个会话+单据的最新已提交版本」1:1）：`record_id`(PK)、`session_id`、`patient_id`、`visit_no`、`sheet_code`、`template_id`、`status`、`revision`、`submitted_at`，加从 schema 标记生成的指标列，如 `f_diagnosis VARCHAR(255)`、`f_berg_total DECIMAL(5,2)`、`f_therapist VARCHAR(64)`。索引按报表习惯：`(sheet_code, submitted_at)`、`(patient_id, submitted_at)`、`(f_diagnosis)`、`(f_therapist, submitted_at)`。
- **`rehab_form_report_item`**（动态行一行一条）：`id`、`record_id`、`row_no`、`item_date`、`f_plan`、`f_effect`、`f_therapist`；索引 `(item_date)`、`(record_id, row_no)`。解决 JSON 索引搞不定的逐行统计。
- **字段标记 `reportable: true`**：加在模板 schema 的字段上，建列/索引脚本只认这个标记，不给整个 JSON 所有字段建索引（避免写入放大）；新增统计字段不用手写 ALTER。

**增量投影脚本**（`../../../../deploy` 下独立 Python 脚本，沿用普通用户 crontab、Redis 锁、统一 `cd /opt/gyl/current` + `GYL_CONFIG_DIR` 约定，每 5 分钟一次）：
1. 常规 cron **只做增量，不扫全量**：只投影 `status IN ('submitted','signed')` 且每个 `(session_id, template_id)` 最新 revision 的记录；草稿不进报表表。每次扫全量 JSON 等于回到最初的性能瓶颈。
2. 增量游标用 **`updated_at`，不是 `submitted_at`**：`submit_record()` 写 `submitted_at`，但 `sign_record()` 只 UPDATE `status/signed_at`，用 `submitted_at` 会漏掉签名后的状态变化；`updated_at` 由 MySQL `ON UPDATE CURRENT_TIMESTAMP` 自动维护，能同时捕获提交、签名和新 revision。游标存独立表 `rehab_form_report_cursor`（不能从报表表取 `MAX(updated_at)`，否则某批全是草稿时游标推不动），每批 `LIMIT` 控制；查询带 5 分钟重叠窗口防边界漏单；成功才推进游标，失败下次重跑。
3. 读 schema 的 `reportable` 标记，`information_schema` 判空后幂等 `ALTER TABLE ... ADD COLUMN`（central2pg 做法）。
4. 幂等写入：宽表 `INSERT ... ON DUPLICATE KEY UPDATE`（按 `record_id`），子表按 `(record_id, row_no)` 唯一键同事务先删后插，重复跑不会重复计数。
5. **`--rebuild` 才做全量**：清空报表表并重置游标后从头重建，仅用于首次上线/历史回填、新增或调整 `reportable` 字段、报表数据损坏；口径与增量一致。
6. 延迟几分钟医院报表可接受；若将来要求强一致，再改为同事务双写或 outbox + projector。

**过渡手段（可先做、业务代码零改动）**：给最急的 3~5 个固定字段加 `VIRTUAL` 生成列 + 二级索引，报表 SQL 写法不变也能命中索引：
```sql
ALTER TABLE rehab_form_record
  ADD COLUMN f_diag VARCHAR(255)
    GENERATED ALWAYS AS (values_json ->> '$."10_ebd740ca_s1.info1.诊断.1"') VIRTUAL,
  ADD INDEX idx_f_diag (f_diag);
```
`VIRTUAL` 加列只改元数据（instant）、不占行空间，值只在索引记录里物化；官方 EXPLAIN 示例证明 `WHERE JSON_EXTRACT(...)` 会自动命中对应索引。局限：只对固定字段有效，动态行无效；字段 key 变了要同步改生成列。

**同样适用于评估单**：值都落在 `values_json`，投影机制与单据类型无关，但评估单有几点特殊：① 单份字段可达数百个（1 号神经康复单初/中/末期各 200+ 字段），只投影标了 `reportable` 的少数指标；② 实测多阶段字段 key 已用 `_s1/_s2/_s3` 前缀天然隔离（如 `1_fd72a7ae_s1.r6c1.清醒.1`），报表列名仍要带阶段前缀（如 `f_initial_berg_total`）避免同名覆盖；③ `computed` 总分由 `recalcComputed()` 写回 `values_json` 一并保存，可直接投影成数值列，不必在报表 SQL 里重算；④ 勾选类字段是布尔 key（如诊断类型），需要投影脚本映射成列（或走 EAV 子表）；⑤ 多阶段共用一条记录，若按阶段统计要先判断该阶段是否实际填写。评估单通常没有动态行，只用宽表即可；含治疗记录的 sheet 才需要 `report_item` 子表。

**统计口径（固定在投影脚本里，不靠报表 SQL 临时指定）**：只统计已提交/已签名；每个 `(session_id, template_id)` 只取最新 revision；草稿与修订不重复计入。

**落地顺序**：① 业务确认统计字段清单、分组维度（患者/科室/时间段/治疗师）、当前记录量与增长速度 → ② VIRTUAL 生成列过渡，消掉全表扫 → ③ 报表宽表 + 动态行子表 + 增量投影 cron，`--rebuild` 回填历史 → ④ 字段口径变更走 `reportable` 标记 + 自动加列 + 重建。

**不采用及原因**：MongoDB/ClickHouse（运维代价远大于收益）；给所有字段建索引（写入放大）；LimeSurvey 一单一表（模板频繁改版不适合动态 ALTER）；JSON_TABLE 常驻报表（逐行展开、内部无索引）；MySQL 多值索引（不能覆盖索引、不支持范围扫描/排序，只适合成员判断）。参考来源：MySQL 官方 VIRTUAL 生成列 + 二级索引、formancy.ai ADR 0024（只索引标记字段）、central2pg / ODK Central（自动加列、增量游标、repeat 子表）、everruns reporting（outbox / projector / backfill）、LimeSurvey 一单一表。

---

## 六、接手须知（重要）

### 6.1 先确认代码基线

当前工作区在 `312` 分支，**大量文件处于未提交修改状态**（含康复模块、配置、部署脚本、签名与交接班等）。交接前务必：

1. 和交接人确认哪些改动是线上已有、哪些是待上线；不要在没有基线的情况下直接提交或部署。
2. 后端有改动必须重启 `gylapi`；前端改动强刷浏览器（Ctrl+F5）。
3. 路由快照变更需要 `GYL_UPDATE_SNAPSHOTS=1`（`tests/routes_snapshot.json`）。

### 6.2 常用命令

```bash
# 全量单测
python -m pytest gylapi -q

# 人员名单导入（先由表格工具导出 UTF-8 CSV）
GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python -m gylapi.api.rehab.schedule.importer --file <csv 路径>

# 历史回填：先演练，确认统计后再写入
GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python -m gylapi.api.rehab.schedule.backfill --start 2025-01-01 --end 2027-01-03
GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python -m gylapi.api.rehab.schedule.backfill --write --start 2025-01-01 --end 2027-01-03
```

手工调试用普通 Python 配 `GYL_CONFIG_FILE`，**不要用 pytest**（`tests/conftest.py` 的 autouse fixture 会屏蔽 `GYL_*` 配置）。

### 6.3 容易踩的坑

- **旧模板不会自动变新样式**：Berg 两列对齐、自动总分等，已保存的旧模板需删掉相关内容重新插入预设或重新导入 docx 并发布新版本；历史记录仍按旧 `form_version` 渲染。列宽例外：新模型直接读 `cols_mm` 单表渲染，旧模板的 `group_cols`/`col_mode` 被忽略；列宽会按 `cols_mm` 重新归一，可能与之前分段宽度略有不同，可在标尺/属性面板重新调整；docx 遗留窄列（如神经评定单的 6mm 列）会在渲染/保存时自动规整并入相邻列，历史记录也按规整后结构显示（字段 key 不变，历史填写值不丢失）。
- **已软删除草稿不能再复用**：保存时已修复该问题；若发布报「模板不存在」，先查该 `sheet_code` 是否有 `deleted=1` 的草稿，恢复或新建版本。
- **规则常量改了要回填**：调休窗口、值班人数、假期的算法改动会影响新增排班，历史数据需评估是否重跑回填。
- **开关与配置**：`GYL_FEATURE_REHAB` / DB / 凭据变更都需重启；页面元素定位依赖 id/class/data 钩子，改前端时保留这些钩子以免冒烟与交互失效。
- **不要动门诊**：`../../../../main.py`（GYL/Flask）与 `main_mz.py`（门诊/FastAPI）完全独立，门诊系统暂不处理。
- **不要改 gunicorn worker 数**：保持 4 worker；内存态共享问题已通过无状态设计规避。

### 6.4 上线前置清单

1. 目标库执行两个建表脚本（含幂等 ALTER）。
2. 确认 `GYL_FEATURE_REHAB=true`、`GYL_DB_ENABLED=true`，重启服务。
3. 首次部署需导入人员名单并回填历史数据（先演练核对）。
4. 验证：`/rehab-board` 五个 Tab 出数、`/rehab-clinical-admin` 模板编辑与业务主数据 Tab 出数、`/rehab-patient-history` 历史患者出数、模板可导入/保存/发布、填单可保存/提交、审计有记录。
5. 前端强刷缓存；确认打印预览仍是 A4 且无动画残留。

---

## 七、验收检查表

接手人可按此逐项确认：

- [ ] 代码基线已确认（提交记录与线上版本对应）
- [ ] `pytest gylapi -q` 全绿，前端脚本语法检查通过
- [ ] 两个页面能打开，接口返回 `code=20000`
- [ ] 排班周视图能改班次并联动调休，操作记录留痕
- [ ] 人员名单可增删改，管理员权限分层正确
- [ ] docx 可导入为草稿，设计器可保存、预览、发布
- [ ] 在线填单可保存/提交，历史单子可查看与只读预览
- [ ] 计算字段自动求和正确（含 Berg 满分 56）
- [ ] 各行列宽独立调整后总宽仍对齐、打印正常
- [ ] 前端改动已强刷缓存验证，后端改动已重启验证
