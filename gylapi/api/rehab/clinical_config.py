"""康复临床业务域固定规则常量与配置种子（Phase 0）。

设计基线：data/REHAB_SYSTEM_DESIGN.md v2.1。
所有常量均为不可变对象（tuple / frozenset / MappingProxyType）：gunicorn 4 worker
下每个 worker 持有相同副本，任何请求都不得修改这些对象。

注意：模板 sheet_code 由 docx 导入时按文件名生成（含哈希），无法在设计期写死。
故本配置的映射/特殊项目种子以**中文单据名（doc_name）为业务锚点**，导入模板后
由 importer 按 name 回填真实 sheet_code 到 DB。运行时算法一律读 DB 表中的
sheet_code，不直接依赖此处的 doc_name。
"""

from __future__ import annotations

from types import MappingProxyType

# ---- 患者标识（R17）----
PATIENT_ID_LABEL = "住院号"          # 跨多次入院稳定
VISIT_NO_LABEL = "病人住院id"        # 一次入院唯一
VISIT_SEQ_LABEL = "住院次数"         # 第几次入院

# ---- 医嘱类型 ----
ORDER_LONG = "long"    # 长嘱：结束时间可空，建记录单
ORDER_TEMP = "temp"    # 临嘱：一次性，不建记录单、仅评定单
ORDER_TYPES = (ORDER_LONG, ORDER_TEMP)

# ---- 特殊项目（R6/R11），doc_name 为中文单据名锚点 ----
SPECIAL_SSWALLOW = "swallow"
SPECIAL_SPEECH = "speech"
SPECIAL_COGNITIVE = "cognitive"
SPECIAL_TYPES = (SPECIAL_SSWALLOW, SPECIAL_SPEECH, SPECIAL_COGNITIVE)

# 命中关键词（item_name 模糊包含即命中，不用编码白名单）
SPECIAL_KEYWORDS = MappingProxyType({
    SPECIAL_SSWALLOW: "吞咽",
    SPECIAL_SPEECH: "言语",
    SPECIAL_COGNITIVE: "认知",
})
# 多词同时命中的固定优先级（越小越优先）
SPECIAL_PRIORITY = MappingProxyType({
    SPECIAL_SSWALLOW: 1,
    SPECIAL_SPEECH: 2,
    SPECIAL_COGNITIVE: 3,
})
# 候选模板（中文单据名锚点）：吞咽固定1、言语2选1、认知3选1
SPECIAL_CANDIDATES = MappingProxyType({
    SPECIAL_SSWALLOW: ("吞咽障碍康复评定单",),
    SPECIAL_SPEECH: ("构音障碍康复评定单", "失语症康复评定单（WAB）"),
    SPECIAL_COGNITIVE: ("MMSE康复评定单", "MOCA认知康复评定单", "Loewenstein认知功能康复评定单"),
})
# 名称细分词预选（命中则预选对应模板，仍不唯一时走历史随机/人工选）
SPECIAL_SUBKEYWORD_PICK = MappingProxyType({
    "构音": "构音障碍康复评定单",
    "WAB": "失语症康复评定单（WAB）",
    "失语": "失语症康复评定单（WAB）",
    "MMSE": "MMSE康复评定单",
    "MOCA": "MOCA认知康复评定单",
    "Loewenstein": "Loewenstein认知功能康复评定单",
})

# ---- 分期阈值（R4/R7/R8，A13 待校准，均可配置）----
ASSESS_DAYS_FOR_THREE_PHASE = 7      # D>=7 归三期（A2）
MID_ASSESS_DAYS = 4                  # 中期触发：执行天数阈值（默认 ceil(7/2)）
FINAL_IDLE_DAYS = 3                  # 连续无执行记录视为结束
# 期别排序仅用于历次对比（rehab_form_record.period）；阶段会话表已移除。
PHASE_RANK = MappingProxyType({"initial": 1, "mid": 2, "final": 3})

# ---- 大类护栏分组（R5，神经诊断绝不落骨病模板）----
GROUP_NEURO = "神经"
GROUP_ORTHO = "骨关节"
GROUP_CARDIO = "心肺"
GROUP_PAIN = "疼痛"
GROUP_OBGYN = "妇产"
GROUP_ONCOLOGY = "肿瘤"
GROUP_BURN = "烧伤"
CLINICAL_GROUPS = (
    GROUP_NEURO, GROUP_ORTHO, GROUP_CARDIO, GROUP_PAIN,
    GROUP_OBGYN, GROUP_ONCOLOGY, GROUP_BURN,
)
# ICD 首字母 → 大类（无其它线索时的兜底归类）
ICD_FIRST_LETTER_GROUP = MappingProxyType({
    "C": GROUP_ONCOLOGY, "I": GROUP_NEURO, "J": GROUP_CARDIO,
    "M": GROUP_ORTHO, "T": GROUP_BURN, "N": GROUP_OBGYN,
})
DEFAULT_FALLBACK_GROUP = GROUP_NEURO  # A14：完全无线索时老数据默认大类 + need_review

# ---- 13 份通用评定单映射种子（R5，doc_name 锚点，priority 越小越优先）----
# 字段：doc_name, clinical_group, icd_prefixes, diag_keywords, dept_keywords, priority
GENERAL_ASSESS_MAPPINGS = (
    ("神经康复评定单", GROUP_NEURO, "I60,I61,I62,I63,I64,I65,I66,I67,I69,G81", "脑梗,脑血管,偏瘫,脑卒中", "神内,神经内科", 100),
    ("帕金森病康复评定单", GROUP_NEURO, "G20", "帕金森", "", 10),
    ("脊髓损伤康复评定单", GROUP_NEURO, "G82,S14", "脊髓损伤,截瘫", "", 10),
    ("骨病康复评定单", GROUP_ORTHO, "M00,M01,M02,M10,M11,M12,M13,M14,M15,M16,M17,M18,M19,M20,M21,M22,M23,M24,M25,M30,M31,M32,M33,M34,M35,M36,M37,M38,M39,M40,M41,M42,M43,M44,M45,M46,M47,M48,M49,M50,M51,M52,M53,M54,M55,M56,M57,M58,M59,M60,M61,M62,M63,M64,M65,M66,M67,M68,M69,M70,M71,M72,M73,M74,M75,M76,M77,M78,M79,M80,M81,M82,M83,M84,M85,M86,M87,M88,M89,M90,M91,M92,M93,M94,M95,M96,M97,M98,M99", "骨折,骨关节,骨质,关节炎", "骨科,骨病", 100),
    ("膝关节置换康复评定单", GROUP_ORTHO, "Z47.8", "膝关节置换,膝置换", "骨科", 10),
    ("髋关节置换康复评定单", GROUP_ORTHO, "Z47.8", "髋关节置换,髋置换", "骨科", 10),
    ("心脏康复评定单", GROUP_CARDIO, "I20,I21,I22,I23,I24,I25,I50", "冠心病,心衰,心梗,心律失常", "心内,心血管", 100),
    ("肺功能康复评定单", GROUP_CARDIO, "J43,J44,J45,J46,J47,J48", "慢阻肺,肺功能,哮喘,肺气肿", "呼吸科", 100),
    ("疼痛康复评定单", GROUP_PAIN, "", "疼痛,慢性疼痛", "疼痛科", 100),
    ("妇产康复评定单", GROUP_OBGYN, "", "产后,妇科,产科", "妇产,妇科,产科", 100),
    ("盆底康复评定单", GROUP_OBGYN, "N39.3", "盆底,尿失禁,压力性尿失禁", "妇产", 10),
    ("肿瘤康复评定单", GROUP_ONCOLOGY, "C00,C01,C02,C03,C04,C05,C06,C07,C08,C09,C10,C11,C12,C13,C14,C15,C16,C17,C18,C19,C20,C21,C22,C23,C24,C25,C26,C27,C28,C29,C30,C31,C32,C33,C34,C35,C36,C37,C38,C39,C40,C41,C42,C43,C44,C45,C46,C47,C48,C49,C50,C51,C52,C53,C54,C55,C56,C57,C58,C59,C60,C61,C62,C63,C64,C65,C66,C67,C68,C69,C70,C71,C72,C73,C74,C75,C76,C77,C78,C79,C80,C81,C82,C83,C84,C85,C86,C87,C88,C89,C90,C91,C92,C93,C94,C95,C96,C97", "肿瘤,癌,恶性", "肿瘤科", 100),
    ("烧伤康复评定单", GROUP_BURN, "T20,T21,T22,T23,T24,T25,T26,T27,T28,T29,T30,T31,T32", "烧伤,烫伤,灼伤", "烧伤科", 100),
)

# 说明：特殊项目（吞咽/言语/认知）的关键词/优先级/候选模板即上面的 SPECIAL_KEYWORDS、
# SPECIAL_PRIORITY、SPECIAL_CANDIDATES 三个常量，判定直接用，不再有 rehab_special_item 表与种子。

# ---- 可对比字段类型（R17，仅数值型字段进趋势）----
COMPARABLE_FIELD_TYPES = frozenset({"number", "score", "computed"})

# ---- 分值方向（R17 变化卡片）----
# 只做内置白名单默认：命中才标改善/需关注，**未命中一律 neutral**，绝不猜好坏，
# 避免把「痉挛评分下降」误标成恶化。sheet_code 由导入按文件名生成（含哈希），
# 设计期不可写死，故量表级按中文单据名关键词（小写）匹配；字段级按 key/label 精确匹配，
# 优先级高于量表默认。全部为不可变对象，请求期只读。
DIRECTION_HIGHER = "higher_better"   # 分数越高越好（功能/认知）
DIRECTION_LOWER = "lower_better"     # 分数越低越好（症状/严重程度）
DIRECTION_NEUTRAL = "neutral"        # 未配置或方向不适用
VALID_DIRECTIONS = frozenset({DIRECTION_HIGHER, DIRECTION_LOWER, DIRECTION_NEUTRAL})
DIRECTION_LABELS = MappingProxyType({
    DIRECTION_HIGHER: "高分越好",
    DIRECTION_LOWER: "低分越好",
    DIRECTION_NEUTRAL: "方向未配置",
})

# 量表级：单据名包含关键词即命中（不区分大小写）。仅列公认方向明确的量表。
SHEET_DIRECTION_SEEDS = MappingProxyType({
    "barthel": DIRECTION_HIGHER, "巴氏": DIRECTION_HIGHER, "日常生活能力": DIRECTION_HIGHER,
    "fim": DIRECTION_HIGHER, "功能独立性": DIRECTION_HIGHER,
    "moca": DIRECTION_HIGHER, "mmse": DIRECTION_HIGHER, "蒙特利尔": DIRECTION_HIGHER,
    "berg": DIRECTION_HIGHER, "fugl-meyer": DIRECTION_HIGHER, "fugl": DIRECTION_HIGHER,
    "holden": DIRECTION_HIGHER, "gcs": DIRECTION_HIGHER, "格拉斯哥": DIRECTION_HIGHER,
    "ashworth": DIRECTION_LOWER, "vas": DIRECTION_LOWER, "疼痛": DIRECTION_LOWER,
    "nihss": DIRECTION_LOWER, "rankin": DIRECTION_LOWER,
})
# 字段级：key 或 label 精确匹配（小写比较），覆盖量表默认。
FIELD_DIRECTION_SEEDS = MappingProxyType({
    "vas": DIRECTION_LOWER, "nrs": DIRECTION_LOWER, "nrs评分": DIRECTION_LOWER,
    "疼痛": DIRECTION_LOWER, "疼痛评分": DIRECTION_LOWER, "疼痛程度": DIRECTION_LOWER,
    "ashworth": DIRECTION_LOWER, "改良ashworth": DIRECTION_LOWER,
    "痉挛": DIRECTION_LOWER, "肌张力": DIRECTION_LOWER,
    "nihss": DIRECTION_LOWER, "mrs": DIRECTION_LOWER, "rankin": DIRECTION_LOWER,
    # 神经康复评估单 ADL（改良 Barthel）分项：分数越高独立性越好，升高即改善。
    # 标签来自模板单元格文字前缀，可能带尾部冒号，匹配时由 resolve_direction 去除。
    "改良bather指数": DIRECTION_HIGHER, "bather指数": DIRECTION_HIGHER,
    "barthel指数": DIRECTION_HIGHER, "改良barthel指数": DIRECTION_HIGHER,
    "修饰": DIRECTION_HIGHER, "穿衣": DIRECTION_HIGHER, "洗澡": DIRECTION_HIGHER,
    "进食": DIRECTION_HIGHER, "行走": DIRECTION_HIGHER, "转移": DIRECTION_HIGHER,
    "上下楼梯": DIRECTION_HIGHER, "使用厕所": DIRECTION_HIGHER,
    "控制大便": DIRECTION_HIGHER, "控制小便": DIRECTION_HIGHER,
})

# ---- 响应/审计 action 扩展 ----
ACTION_ORDER_SYNC = "order_sync"
ACTION_PLAN_CREATE = "plan_create"
ACTION_EXECUTION_IMPORT = "execution_import"
ACTION_EXECUTION_ADD = "execution_add"
ACTION_ASSESSMENT_CREATE = "assessment_create"
ACTION_ASSIGNMENT_UPSERT = "assignment_upsert"
ACTION_SWAP_REQUEST = "swap_request"
ACTION_SWAP_DECIDE = "swap_decide"
ACTION_TEMPLATE_PICK = "template_pick"
ACTION_SIGN_DOCTOR = "sign_doctor"
ACTION_SIGN_PATIENT = "sign_patient"
ACTION_TASK_CLOSE = "task_close"
