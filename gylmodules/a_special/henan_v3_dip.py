# -*- coding: utf-8 -*-
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Dict, Optional, Any, Callable, Tuple
import pandas as pd

import tools

from gylmodules import global_config

# 规则更新：
# 匹配顺序： 先匹配基层病种， 如果不匹配基层病种，按 先期分组 > 并项规则核心病种 > 烧伤类 > 肿瘤类 > 基础规则 顺序寻找最新匹配的规则

# =========================
# 1. 工具函数
# =========================

v2_rule_path = f'/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/各科室患者DIP数据/脑病重症病区/2026年DIP病种目录库.xlsx' if global_config.run_in_local else "/home/gyl/2026年DIP病种目录库.xlsx"
shoushu_type_path = f'/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/手术类别.xlsx' if global_config.run_in_local else "/home/gyl/手术类别.xlsx"
v3_rule_path = "/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/河南省DIP3.0版分组目录（征求意见稿）.xlsx" if global_config.run_in_local else "/home/gyl/河南省DIP3.0版分组目录（征求意见稿）.xlsx"

"""标准化单元格内容"""
def norm(x) -> str:
    if x is None:
        return ""
    s = str(x)
    s = s.replace("\u3000", " ").replace("\xa0", " ")
    s = s.replace("\n", "").replace("\r", "")
    s = s.replace("｜", "|")
    s = re.sub(r"\s+", "", s)
    return s.strip()


"""在前 max_scan 行中查找同时包含所有关键字的表头行"""
def find_header(df: pd.DataFrame, keywords: List[str], max_scan=40) -> int:
    for i in range(min(max_scan, len(df))):
        row_text = "|".join(norm(v) for v in df.iloc[i].tolist())
        if all(k in row_text for k in keywords):
            return i
    raise ValueError(f"找不到表头: {keywords}")


"""
| 表示 OR。
空表达式返回 []，后续视为不限制。
"""
def split_or(expr: str) -> List[str]:
    expr = norm(expr)
    if not expr or expr in ("所有诊断", "所有手术", "所有诊断/所有手术"):
        return []
    return [x for x in expr.split("|") if x]


"""
+ 表示 AND。
"""
def split_and(term: str) -> List[str]:
    return [x for x in norm(term).split("+") if x]


_RANGE_RE = re.compile(r"([A-Z]\d{2})-([A-Z]\d{2})")
_CATEGORY_RE = re.compile(r"[A-Z]\d{2}")
_PROC_RE = re.compile(r"\d{2}\.\d+")
_PROC_STRICT_RE = re.compile(r"\d{2}\.[0-9x]+")

def _compile_matcher(r: str) -> Optional[Callable[[str], bool]]:
    """
    把归一化后的规则编码编译成匹配函数。r 已经是 norm 过的。

    匹配规则：
    1. 范围：C81-C86、C00-C75 等，匹配前 3 位。
    2. 诊断类目：D24、A40、P07 等，必须精确匹配，不能匹配 D24.0、D24.000。
    3. 手术编码：13.7100x001、86.3x03、85.2300x001 等，严格全等。
    4. 诊断具体编码：Z51.1、A09.0 等，必须精确匹配，不能前缀匹配。
    """
    if not r:
        return None

    # 范围：C81-C86、C00-C75
    m = _RANGE_RE.fullmatch(r)
    if m:
        start, end = m.group(1), m.group(2)

        def matcher(p: str, _s=start, _e=end) -> bool:
            p = norm(p)
            return bool(p) and _s <= p[:3] <= _e

        return matcher

    # 手术编码：数字开头且带点，可能含 x。严格全等，不再前缀匹配。
    # 例：13.7100x001 只匹配 13.7100x001，不匹配 13.7100。
    if _PROC_STRICT_RE.fullmatch(r):
        def matcher(p: str, _r=r) -> bool:
            return norm(p) == _r

        return matcher

    # 其他诊断编码（类目或具体编码）：前缀匹配
    def matcher(p: str, _r=r) -> bool:
        p = norm(p)
        return bool(p) and p.startswith(_r)

    return matcher


def _compile_expr(expr: str) -> Optional[Callable[[List[str]], bool]]:
    """
    编译表达式为函数：接收患者编码列表，返回 bool。
    返回 None 表示不限制（空表达式）。
    """
    or_terms = split_or(expr)
    if not or_terms:
        return None

    compiled_terms: List[Tuple[Callable[[str], bool], ...]] = []
    for term in or_terms:
        and_codes = split_and(term)
        matchers = tuple(
            m for m in (_compile_matcher(c) for c in and_codes) if m is not None
        )
        if matchers:
            compiled_terms.append(matchers)

    if not compiled_terms:
        return None

    compiled_terms_t = tuple(compiled_terms)

    def match(patient_codes: List[str]) -> bool:
        for and_matchers in compiled_terms_t:
            ok = True
            for m in and_matchers:
                hit = False
                for p in patient_codes:
                    if m(p):
                        hit = True
                        break
                if not hit:
                    ok = False
                    break
            if ok:
                return True
        return False

    return match


def code_match(patient_code: str, rule_code: str) -> bool:
    """
    单个编码匹配。
    支持：
    1. 精确匹配：A09.0
    2. 类目前缀：C02 匹配 C02.0、C02.1
    3. 范围：C00-C75
    4. 手术类目：44.1300x001 精确匹配 44.1300x001
    """
    p = norm(patient_code)
    r = norm(rule_code)

    if not p or not r:
        return False

    # 范围：C00-C75、C91-C95、C81-C86
    m = re.fullmatch(r"([A-Z]\d{2})-([A-Z]\d{2})", r)
    if m:
        start, end = m.group(1), m.group(2)
        return start <= p[:3] <= end

    # 诊断类目：D24、A40、P07。精确匹配，不能匹配 D24.0。
    if re.fullmatch(r"[A-Z]\d{2}", r):
        return p == r

    # 手术编码：严格全等
    if re.fullmatch(r"\d{2}\.[0-9x]+", r):
        return p == r

    # 诊断具体编码：允许患者编码带扩展，但不允许更短编码反向匹配
    return p == r


def match_expr(patient_codes: List[str], expr: str) -> bool:
    """
    表达式匹配：
    - expr 为空：不限制，返回 True
    - | 为 OR
    - + 为 AND
    """
    or_terms = split_or(expr)
    if not or_terms:
        return True

    for term in or_terms:
        and_codes = split_and(term)
        if not and_codes:
            continue

        ok = True
        for rc in and_codes:
            if not any(code_match(pc, rc) for pc in patient_codes):
                ok = False
                break
        if ok:
            return True

    return False

def exact_match(patient_code: str, rule_code: str) -> bool:
    """
    严格精确匹配：字符串完全相同（标准化后），不做前缀、不做类目、不做范围。
    用于“不纳入分组的主要诊断/主要手术操作”列表。
    """
    p = norm(patient_code)
    r = norm(rule_code)
    if not p or not r:
        return False
    return p == r

# =========================
# 2. 数据结构
# =========================

@dataclass
class Rule:
    sheet: str
    # 类型
    rule_type: str
    # 分类
    category: str = ""
    # 序号
    seq: str = ""
    # 名称
    name: str = ""

    # 主要诊断表达式
    main_diag_expr: str = ""
    main_diag_name: str = ""
    # 其他诊断表达式
    other_diag_expr: str = ""
    other_diag_name: str = ""
    # 主要手术表达式
    main_proc_expr: str = ""
    main_proc_name: str = ""
    # 相关手术表达式
    related_proc_expr: str = ""
    related_proc_name: str = ""
    # 所有手术表达式
    all_proc_expr: str = ""
    all_proc_name: str = ""

    # 年龄表达式
    age_expr: str = ""
    # 体重表达式
    weight_expr: str = ""
    # 说明
    desc: str = ""

    # 结核类：是否耐药 DR1/DR0
    drug_resistance: str = ""
    drug_resistance_desc: str = ""

    match_all_diag: bool = False
    match_all_proc: bool = False

    score_for2026: str = '0'

    # 预编译匹配器
    _md_match: Any = field(default=None, repr=False, compare=False)
    _od_match: Any = field(default=None, repr=False, compare=False)
    _mp_match: Any = field(default=None, repr=False, compare=False)
    _rp_match: Any = field(default=None, repr=False, compare=False)
    _ap_match: Any = field(default=None, repr=False, compare=False)

    # 在 self.rules 中的原始索引（用于候选规则排序）
    _order_idx: int = field(default=0, repr=False, compare=False)


@dataclass
class Patient:
    main_diag: str
    other_diags: List[str] = field(default_factory=list)
    main_proc: str = ""
    related_procs: List[str] = field(default_factory=list)

    age_days: Optional[int] = None
    birth_weight: Optional[float] = None

    _all_diags: list = field(default=None, init=False, repr=False, compare=False)
    _raw_all_procs: list = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self):
        self._all_diags = [self.main_diag] + list(self.other_diags or [])
        procs = []
        if self.main_proc:
            procs.append(self.main_proc)
        procs.extend(self.related_procs or [])
        self._raw_all_procs = procs

    @property
    def all_diags(self):
        return self._all_diags

    @property
    def raw_all_procs(self):
        return self._raw_all_procs

# =========================
# 3. DIP 规则引擎
# =========================

# 匹配优先级：数值越小越先匹配
RULE_ORDER = {
    "grassroot":    0,   # 基层病种（最优先）
    "pre_all":      1,   # 先期分组-先期手术
    "pre_newborn":  1,   # 先期分组-新生儿
    "bingxiang":    2,   # 并项规则核心病种
    "burn":         3,   # 烧伤类
    "tumor":        4,   # 肿瘤类
    "tuberculosis": 5,   # 结核类病种
    "basic":        6,   # 基础规则
}

class DipEngine:
    def __init__(self, xlsx_path: str):
        self.path = xlsx_path
        # 入组规则
        self.rules: List[Rule] = []
        # 诊断排除列表
        self.diag_exclude: set = set()  # 改 set
        # 手术排除列表
        self.proc_exclude: Dict[str, List[Optional[Callable]]] = {}  # 改 dict
        self.sheet_names = pd.ExcelFile(xlsx_path).sheet_names
        # 2026 年入组分值
        self.score_for2026 = {}
        self.code_map: Dict[str, List[Optional[str]]] = {}  # 改 dict

        # 结核耐药诊断列表
        self.tb_resistant_diags: set = set()

        # 规则分桶
        self.rule_buckets: Dict[str, List[Rule]] = {}
        self.wildcard_rules: List[Rule] = []

        self._load_all()


    # ---------- sheet 定位与读取 ----------

    def _sheet_by_keywords_optional(self, *keywords):
        """可选查找 sheet，找不到返回 None，不抛异常。"""
        for s in self.sheet_names:
            if all(k in s for k in keywords):
                return s
        return None

    def _resolve_sheet(self, *keywords, fallback_idx=None, header_keywords=None):
        """
        查找 sheet：
        1. 先按关键字匹配 sheet 名称；
        2. 匹配不到时，若提供 fallback_idx，按索引取 sheet，
           但提供 header_keywords 时校验表头，不匹配视为未找到；
        3. 都失败返回 None。
        """
        for s in self.sheet_names:
            if all(k in s for k in keywords):
                return s

        if fallback_idx is not None and fallback_idx < len(self.sheet_names):
            s = self.sheet_names[fallback_idx]
            if header_keywords:
                try:
                    df = self._read(s)
                    find_header(df, header_keywords)
                    return s
                except Exception:
                    return None
            return s

        return None

    def _sheet_by_keywords(self, *keywords, fallback_idx=None):
        for s in self.sheet_names:
            if all(k in s for k in keywords):
                return s
        if fallback_idx is not None:
            return self.sheet_names[fallback_idx]
        raise ValueError(f"找不到 sheet: {keywords}")

    def _read(self, sheet_name):
        df = pd.read_excel(self.path, sheet_name=sheet_name, header=None, dtype=str)
        df = df.fillna("")
        mask = df.apply(lambda r: any(norm(v) for v in r.tolist()), axis=1)
        return df[mask].reset_index(drop=True)

    # ---------- 总加载 ----------

    def _load_all(self):
        self._load_score_for2026()
        self._load_code_map()
        self._load_pre()
        self._load_bingxiang()
        self._load_burn()
        self._load_tumor()
        self._load_tb_resistant()
        self._load_tuberculosis()
        self._load_basic()
        self._load_exclude_diag()
        self._load_exclude_proc()
        self._load_grassroot()

        # 按匹配优先级重排，稳定排序保证同类型内部保持原 Excel 顺序
        self.rules.sort(key=lambda r: RULE_ORDER.get(r.rule_type, 99))

        # 编译 + 建桶
        self._compile_all_rules()


    def _compile_all_rules(self):
        for idx, rule in enumerate(self.rules):
            rule._order_idx = idx
            rule._md_match = _compile_expr(rule.main_diag_expr)
            rule._od_match = _compile_expr(rule.other_diag_expr)
            rule._mp_match = _compile_expr(rule.main_proc_expr)
            rule._rp_match = _compile_expr(rule.related_proc_expr)
            rule._ap_match = _compile_expr(rule.all_proc_expr)

        self._build_rule_buckets()

    def _build_rule_buckets(self):
        from collections import defaultdict
        buckets: Dict[str, List[Rule]] = defaultdict(list)
        wildcard_rules: List[Rule] = []

        for rule in self.rules:
            expr = rule.main_diag_expr
            if not expr:
                wildcard_rules.append(rule)
                continue
            keys = self._expr_bucket_keys(expr)
            if not keys:
                wildcard_rules.append(rule)
            else:
                for k in keys:
                    buckets[k].append(rule)

        self.rule_buckets = dict(buckets)
        self.wildcard_rules = wildcard_rules

    @staticmethod
    def _expr_bucket_keys(expr: str) -> set:
        """从诊断表达式中提取所有可能的 3 字符前缀（类目）。"""
        keys = set()
        for term in split_or(expr):
            for and_code in split_and(term):
                code = norm(and_code)
                if not code:
                    continue
                m = _RANGE_RE.fullmatch(code)
                if m:
                    s_letter, s_num = m.group(1)[0], int(m.group(1)[1:])
                    e_letter, e_num = m.group(2)[0], int(m.group(2)[1:])
                    for lo in range(ord(s_letter), ord(e_letter) + 1):
                        L = chr(lo)
                        lo_n = s_num if L == s_letter else 0
                        hi_n = e_num if L == e_letter else 99
                        for n in range(lo_n, hi_n + 1):
                            keys.add(f"{L}{n:02d}")
                else:
                    keys.add(code[:3])
        return keys

    # ---------- 加载2026年入组分值 ----------

    def _excel_to_jsons(self, file_path, sheet_num: int = 0, header_line: int = 1, keys: list = None):
        """
        :param file_path: Excel 文件路径
        :param sheet_num: 工作表索引，从0开始
        :param header_line: 表头所在行号（从1开始）
        :param keys: 需要提取的列名列表，若为 None 则提取所有列
        :return: JSON 字符串列表
        """
        import openpyxl
        wbook = openpyxl.load_workbook(file_path, data_only=True)
        sheet = wbook[wbook.sheetnames[sheet_num]]

        # 读取所有表头
        headers = [cell.value for cell in sheet[header_line]]

        # 如果指定了 keys，则只保留这些列；否则保留所有列
        if keys is not None:
            # 仅保留在 keys 中出现的列名（按 keys 的顺序保留，便于排序）
            # 如果某个 key 不在 headers 中，此处会被忽略（也可主动抛出异常）
            valid_keys = [k for k in keys if k in headers]
            # 构建列索引映射：列名 -> 列索引（0-based）
            col_indices = {name: idx for idx, name in enumerate(headers) if name in valid_keys}
            # 为了后续 zip 顺序一致，按 valid_keys 顺序取出列值
            # 由于 iter_rows 按列顺序返回，我们需要按索引提取，但更简单的是直接用行字典过滤
        else:
            valid_keys = headers

        results = []
        for row in sheet.iter_rows(min_row=header_line + 1, values_only=True):  # 从表头下一行开始
            # 将整行与所有表头组合成字典
            full_dict = dict(zip(headers, row))
            # 如果指定了 keys，则过滤字典
            if keys is not None:
                row_dict = {k: full_dict[k] for k in valid_keys if k in full_dict}
            else:
                row_dict = full_dict

            # 如果需要写入文件，需要将row_dict转为JSON字符串
            # row_json = json.dumps(row_dict, ensure_ascii=False, default=str)
            results.append(row_dict)

        return results

    def _load_score_for2026(self):
        muluku = self._excel_to_jsons(v2_rule_path, keys=['诊断编码', '手术操作编码', '分值'])

        for item in muluku:
            zhenduan = item.get('诊断编码', '')
            if not zhenduan:
                continue
            zhenduan = zhenduan.replace(' ', '')
            fenzhi = str(item.get('分值', '0'))
            shoushu = str(item.get('手术操作编码', ''))

            if not shoushu:
                shoushu = []
            else:
                shoushu = shoushu.replace(' ', '').replace('，', ',')
                shoushu = shoushu.split(',')

            if not shoushu:
                self.score_for2026[zhenduan] = fenzhi
            else:
                for item in shoushu:
                    self.score_for2026[f"{zhenduan}{item}"] = fenzhi

        print(f"加载2026年入组分值：{len(self.score_for2026)}")

    def _load_code_map(self):
        shoushu_list = self._excel_to_jsons(shoushu_type_path)

        for item in shoushu_list:
            icd9 = item['icd9'] if item.get('icd9') else ''
            icd9 = icd9.replace(' ', '')
            guojiaybssbm = item['guojiaybssbm'] if item.get('guojiaybssbm') else ''
            if guojiaybssbm:
                guojiaybssbm = guojiaybssbm.replace(' ', '')
                self.code_map.setdefault(icd9, []).append(guojiaybssbm)
                self.code_map.setdefault(guojiaybssbm, []).append(icd9)

            else:
                self.code_map.setdefault(icd9, []).append(icd9)

        print(f"加载icd9 和 国家医保编码映射关系：{len(self.code_map)}")

    def rule_score_map(self, rule: Rule):
        main_diag = rule.main_diag_expr
        if not main_diag:
            return rule
        main_diag = main_diag.replace(' ', '')
        main_diag = main_diag.split('|')
        main_proc = rule.main_proc_expr
        main_proc = main_proc.replace(' ', '')
        main_proc = main_proc.split('|')
        count = 0
        score = Decimal("0")
        for diag in main_diag:
            for proc in main_proc:
                if not proc:
                    proc = "None"
                if proc.__contains__('+'):
                    proc = proc.split('+')
                    temp_score = Decimal("0")
                    for p in proc:
                        if f"{diag}{p}" not in self.score_for2026:
                            break
                        temp_score += Decimal(self.score_for2026[f"{diag}{p}"])
                    if temp_score > 0:
                        count += 1
                        score += temp_score / len(proc)

                elif f"{diag}{proc}" in self.score_for2026:
                    count += 1
                    score += Decimal(self.score_for2026[f"{diag}{proc}"])
                else:
                    if diag and f"{diag[:3]}{proc}" in self.score_for2026:
                        count += 1
                        score += Decimal(self.score_for2026[f"{diag[:3]}{proc}"])
        if count > 0:
            rule.score_for2026 = str((score / count).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP))
        return rule

    # ---------- sheet0 先期分组 ----------

    def _load_pre(self):
        s = self._resolve_sheet(
            "先期分组",
            fallback_idx=0,
            header_keywords=["分类", "序号", "分组名称", "主要手术操作编码"],
        )
        if not s:
            print("未找到先期分组 sheet，跳过")
            return

        df = self._read(s)
        h1 = find_header(df, ["分类", "序号", "分组名称", "主要手术操作编码"])

        try:
            h2 = find_header(df, ["天龄", "出生体重"])
        except ValueError:
            h2 = len(df)

        # 1-15：先期手术规则
        for i in range(h1 + 1, h2):
            row = df.iloc[i].tolist()
            if len(row) < 6:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            name = norm(row[2])
            diag = norm(row[3])
            diag_name = norm(row[4])
            proc = norm(row[5])
            proc_name = norm(row[6])
            desc = norm(row[7]) if len(row) > 7 else ""
            score_for2026 = norm(row[8]) if len(row) > 8 else "0"

            rule = Rule(
                sheet=s,
                rule_type="pre_all",
                category=norm(row[0]),
                seq=seq,
                name=name,
                main_diag_expr="" if diag == "所有诊断" else diag,
                main_diag_name=diag_name,
                score_for2026=score_for2026,
                desc=desc,
            )

            # 说明中明确“不限定主要手术操作 / 手术操作中包含 / 须同时包含”时，用所有手术匹配
            if (
                "不限定为主要手术操作" in desc
                or "手术操作中包含" in desc
                or "须同时包含" in desc
            ):
                rule.match_all_proc = True
                rule.all_proc_expr = proc
            else:
                rule.main_proc_expr = proc
            rule.main_proc_name = proc_name

            self.rules.append(rule)

        # 16-19：新生儿 P07 + 天龄 + 出生体重
        for i in range(h2 + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 7:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            rule = Rule(
                sheet=s,
                rule_type="pre_newborn",
                category=norm(row[0]),
                seq=seq,
                name=norm(row[2]),
                main_diag_expr=norm(row[3]),
                main_diag_name=norm(row[4]),
                age_expr=norm(row[5]),
                weight_expr=norm(row[6]),
                match_all_diag=True,
                score_for2026=norm(row[8]) if len(row) > 8 else "0",
            )
            self.rules.append(rule)

        print(f"加载先期分组规则：{len(self.rules)}")
        # for rule in self.rules:
        #     print(rule)

    # ---------- sheet1 并项规则核心病种 ----------

    def _load_bingxiang(self):
        s = self._resolve_sheet(
            "并项规则",
            fallback_idx=1,
            header_keywords=["主要诊断编码", "主要手术操作编码", "相关手术操作编码"],
        )
        if not s:
            print("未找到并项规则 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "主要手术操作编码", "相关手术操作编码"])

        before = len(self.rules)
        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 7:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            self.rules.append(self.rule_score_map(Rule(
                sheet=s,
                rule_type="bingxiang",
                category=norm(row[0]),
                seq=seq,
                name=norm(row[3]),
                main_diag_expr=norm(row[2]),
                main_diag_name=norm(row[3]),
                main_proc_expr=norm(row[4]),
                main_proc_name=norm(row[5]),
                related_proc_expr=norm(row[6]),
                related_proc_name=norm(row[7]),
            )))
        print(f"加载并项规则核心病种：{len(self.rules) - before} 条")

    # ---------- sheet2 烧伤类 ----------

    def _load_burn(self):
        s = self._resolve_sheet(
            "烧伤",
            fallback_idx=2,
            header_keywords=["主要诊断编码", "其他诊断编码", "主要手术操作编码"],
        )
        if not s:
            print("未找到烧伤类 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "其他诊断编码", "主要手术操作编码"])

        before = len(self.rules)
        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 9:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            self.rules.append(self.rule_score_map(Rule(
                sheet=s,
                rule_type="burn",
                category=norm(row[0]),
                seq=seq,
                name=norm(row[3]),
                main_diag_expr=norm(row[2]),
                main_diag_name=norm(row[3]),
                other_diag_expr=norm(row[4]),
                other_diag_name=norm(row[5]),
                main_proc_expr=norm(row[6]),
                main_proc_name=norm(row[7]),
                related_proc_expr=norm(row[8]),
                related_proc_name=norm(row[9]),
            )))
        print(f"加载烧伤类：{len(self.rules) - before} 条")

    # ---------- sheet3 肿瘤类 ----------

    def _load_tumor(self):
        s = self._resolve_sheet(
            "肿瘤",
            fallback_idx=3,
            header_keywords=["主要诊断编码", "其他诊断编码", "手术操作"],
        )
        if not s:
            print("未找到肿瘤类 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "其他诊断编码", "手术操作"])

        before = len(self.rules)
        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 7:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            self.rules.append(self.rule_score_map(Rule(
                sheet=s,
                rule_type="tumor",
                category=norm(row[0]),
                seq=seq,
                name=norm(row[3]),
                main_diag_expr=norm(row[2]),
                main_diag_name=norm(row[3]),
                other_diag_expr=norm(row[4]),
                other_diag_name=norm(row[5]),
                all_proc_expr=norm(row[6]),
                all_proc_name=norm(row[7]),
            )))
        print(f"加载肿瘤类：{len(self.rules) - before} 条")

    # ---------- sheet3 结核类 ----------

    def _load_tb_resistant(self):
        """加载附表—结核耐药诊断列表。河南版有，全国版没有时跳过。"""
        s = self._sheet_by_keywords_optional("结核耐药诊断")
        if not s:
            print("未找到附表—结核耐药诊断，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码"])

        before = len(self.tb_resistant_diags)

        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            code = norm(row[0]) if row else ""
            if code:
                self.tb_resistant_diags.add(code)

        print(f"加载结核耐药诊断：{len(self.tb_resistant_diags) - before}")

    def _load_tuberculosis(self):
        """加载三、诊断辅助细分-结核类病种。河南版有，全国版没有时跳过。"""
        s = self._sheet_by_keywords_optional("结核类病种")
        if not s:
            print("未找到结核类病种 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "主要手术操作编码", "是否耐药"])

        before = len(self.rules)

        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 7:
                continue

            seq = norm(row[0])
            if not seq:
                continue

            rule = Rule(
                sheet=s,
                rule_type="tuberculosis",
                category=norm(row[1]),
                seq=seq,
                name=norm(row[3]),
                main_diag_expr=norm(row[2]),
                main_diag_name=norm(row[3]),
                main_proc_expr=norm(row[4]),
                main_proc_name=norm(row[5]),
                drug_resistance=norm(row[6]),
                drug_resistance_desc=norm(row[7]) if len(row) > 7 else "",
            )

            self.rules.append(self.rule_score_map(rule))

        print(f"加载结核类病种：{len(self.rules) - before} 条")


    # ---------- sheet4 基础规则 ----------

    def _load_basic(self):
        s = self._resolve_sheet(
            "基础规则",
            fallback_idx=4,
            header_keywords=["主要诊断编码", "主要手术操作编码"],
        )
        if not s:
            print("未找到基础规则 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "主要手术操作编码"])

        before = len(self.rules)
        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 5:
                continue

            seq = norm(row[1])
            if not seq:
                continue

            self.rules.append(self.rule_score_map(Rule(
                sheet=s,
                rule_type="basic",
                category=norm(row[0]),
                seq=seq,
                name=norm(row[3]),
                main_diag_expr=norm(row[2]),
                main_diag_name=norm(row[3]),
                main_proc_expr=norm(row[4]),
                main_proc_name=norm(row[5]),
            )))
        print(f"加载基础规则：{len(self.rules) - before} 条")

    # ---------- sheet5 不纳入分组的主要诊断 ----------

    def _load_exclude_diag(self):
        s = self._resolve_sheet(
            "不纳入分组的主要诊断",
            fallback_idx=5,
            header_keywords=["主要诊断编码"],
        )
        if not s:
            print("未找到不纳入分组的主要诊断 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码"])

        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            code = norm(row[0]) if row else ""
            if code:
                self.diag_exclude.add(code)
        print(f"加载不纳入分组的主要诊断：{len(self.diag_exclude)}")

    # ---------- sheet6 不纳入分组的主要手术 ----------

    def _extract_allowed_diag(self, desc: str) -> str:
        """
        从说明中提取“可作为主要手术操作”的允许诊断范围。
        例如：
        A00-A09|C15-C26|D01|<br>D12|D13|D37|I85|K20-K93作为主要诊断，可作为主要手术操作
        """
        desc = norm(desc)
        if "可作为主要手术操作" not in desc:
            return ""

        # 兼容“作为主要诊断”“作为主诊断”
        for sep in ("作为主要诊断", "作为主诊断"):
            if sep in desc:
                s = desc.split(sep)[0]
                break
        else:
            return ""

        s = s.replace("<br>", "|").replace("<BR>", "|")
        s = re.sub(r"\|+", "|", s)  # 合并连续 |
        return norm(s).strip("|")

    def _load_exclude_proc(self):
        s = self._resolve_sheet(
            "不纳入分组的主要手术操作",
            fallback_idx=6,
            header_keywords=["主要手术操作编码"],
        )
        if s:
            df = self._read(s)
            h = find_header(df, ["主要手术操作编码"])
            tmp_set = set()

            for i in range(h + 1, len(df)):
                row = df.iloc[i].tolist()
                if len(row) < 1:
                    continue

                code = norm(row[0])
                if not code:
                    continue

                desc = norm(row[2]) if len(row) > 2 else ""
                allowed_expr = self._extract_allowed_diag(desc)
                allowed_matcher = _compile_expr(allowed_expr) if allowed_expr else None
                self.proc_exclude.setdefault(code, []).append(allowed_matcher)
                if code in self.code_map:
                    tmp_set.add(code)
                    for item in set(self.code_map[code]):
                        tmp_set.add(item)
                        self.proc_exclude.setdefault(item, []).append(allowed_matcher)

        else:
            print("未找到不纳入分组的主要手术操作 sheet，跳过")
            tmp_set = set()

        # 添加 2.0版排除操作
        proc_exclude_2_0 = ['88.1300', '49.4100', '99.1700', '17.98212', '93.3902', '99.0701', '71.0900x006', '96.5900x001', '88.9000x001', '88.9303', '90.5900', '00.3101', '99.1502', '88.3800x038', '89.1900x001', '99.8100x001', '89.1100', '31.2900x001', '17.927A0', '17.98121', '49.2900', '99.1501', '38.9900x002', '93.4406', '93.9401', '38.2500', '99.8200x002', '99.2000x001', '38.9304', '87.0400x001', '93.3506', '88.9201', '96.0800x005', '96.3500x001', '88.7101', '00.3500x001', '78.8900', '22.0200', '97.0101', '89.3903', '49.3905', '88.9402', '88.9700x006', '17.91360', '17.98422', '87.6400x001', '86.1900', '98.2600x001', '96.3300', '09.4100', '94.0800x002', '17.91140', '38.9800x001', '17.92300', '96.4400', '87.6401', '88.3800x002', '17.98211', '97.3700x001', '57.9500', '78.8100', '96.3400x001', '59.9400', '95.0102', '89.6500x002', '17.91330', '21.3107', '91.8900', '93.9601', '96.5200x002', '94.3901', '87.4101', '29.1100x002', '97.8900x005', '96.3904', '78.8900x002', '17.91160', '89.4101', '17.95150', '89.1400', '29.0x00x006', '89.3904', '17.98320', '96.5201', '17.92720', '99.8300x004', '91.9900', '38.9302', '27.4300x011', '11.9900x004', '93.1900x001', '99.2902', '00.1700', '09.4100x001', '99.1600x003', '88.9401', '96.0800x004', '88.7200x004', '85.2000x002', '99.8500x001', '89.3702', '39.9801', '31.4200x001', '09.4300', '89.3701', '97.2301', '57.9400', '99.0301', '31.4201', '49.2100', '17.98220', '17.971B0', '93.3910', '89.3801', '17.91210', '45.2900', '89.0900', '17.95710', '88.3800x004', '21.3201', '38.9303', '96.5300', '17.97140', '51.1000', '16.2100x001', '89.5001', '87.0302', '88.9101', '99.2100', '96.5100', '17.927E0', '96.2900', '90.7900', '00.6800x001', '21.2100', '00.6900x001', '10.3300x002', '96.0700x001', '11.9900x003', '38.9301', '17.98410', '17.91370', '99.2200x001', '38.9700x002', '17.91270', '93.3908', '93.8301', '93.9800', '89.3400', '00.1101', '88.7700x006', '89.3901', '88.9301', '83.9502', '06.1900', '88.0100x001', '20.9400', '20.3901', '93.5401', '17.91320', '96.3902', '17.98611', '90.4900', '95.4601', '99.0500', '31.4200x003', '17.92500', '87.6900x001', '88.7202', '38.9900x501', '93.3503', '93.3502', '17.91240', '93.3500x008', '87.0301', '89.5400', '86.2800x012', '20.7200', '93.3906', '18.1100', '87.3100x001', '87.0300x001', '22.0102', '86.0100x002', '55.2900', '99.8301', '17.92210', '31.4202', '89.4301', '17.92400', '93.4400x003', '56.3900', '90.9900', '17.92280', '96.5601', '17.92740', '14.7201', '96.0900', '96.0800x001', '89.5200', '93.3909', '97.1600x002', '87.4103', '88.7300x003', '38.9800x801', '87.6200x001', '88.9100x003', '88.4000', '96.0800x006', '95.4102', '95.1100']
        for code in proc_exclude_2_0:
            code = norm(code)
            if not code:
                continue
            self.proc_exclude.setdefault(code, []).append(None)
            if code in self.code_map:
                tmp_set.add(code)
                for item in set(self.code_map[code]):
                    tmp_set.add(item)
                    self.proc_exclude.setdefault(item, []).append(None)
        print(f"加载不纳入分组的主要手术操作：{len(self.proc_exclude)}")
        print(list(tmp_set))

    # ---------- sheet7 基层病种 ----------

    def _load_grassroot(self):
        s = self._resolve_sheet(
            "基层病种",
            fallback_idx=7,
            header_keywords=["主要诊断编码", "主要手术操作编码"],
        )
        if not s:
            print("未找到基层病种 sheet，跳过")
            return

        df = self._read(s)
        h = find_header(df, ["主要诊断编码", "主要手术操作编码"])

        before = len(self.rules)
        for i in range(h + 1, len(df)):
            row = df.iloc[i].tolist()
            if len(row) < 4:
                continue

            seq = norm(row[0])
            if not seq:
                continue

            self.rules.append(self.rule_score_map(Rule(
                sheet=s,
                rule_type="grassroot",
                seq=seq,
                name=norm(row[2]),
                main_diag_expr=norm(row[1]),
                main_diag_name=norm(row[2]),
                main_proc_expr=norm(row[3]),
                main_proc_name=norm(row[4]),
            )))
        print(f"加载基层病种：{len(self.rules) - before} 条")

    # ---------- 条件匹配 ----------

    def _match_age(self, age_days, expr):
        expr = norm(expr)
        if not expr:
            return True
        if age_days is None:
            return False

        m = re.search(r"<(\d+)", expr)
        if m:
            return int(age_days) < int(m.group(1))

        m = re.search(r"(\d+)-(\d+)", expr)
        if m:
            return int(m.group(1)) <= int(age_days) <= int(m.group(2))

        return True

    def _match_weight(self, weight, expr):
        expr = norm(expr).replace("出生体重", "").replace("克", "")
        if not expr:
            return True
        if weight is None:
            return False

        m = re.search(r"(\d+)-(\d+)", expr)
        if m:
            return int(m.group(1)) <= int(weight) <= int(m.group(2))

        m = re.search(r"<(\d+)", expr)
        if m:
            return int(weight) < int(m.group(1))

        return True

    def _is_proc_excluded(self, proc_code: str, main_diag: str) -> bool:
        """判断主手术是否属于不纳入分组的主要手术操作（编码精确匹配）"""
        if not proc_code:
            return False
        proc_code = norm(proc_code)
        matchers = self.proc_exclude.get(proc_code)
        if not matchers:
            return False
        for m in matchers:
            if m is not None and m([main_diag]):
                return False
        return True

    def _match_tb_resistance(self, rule: Rule, patient: Patient) -> bool:
        """
        结核类耐药匹配：
        - DR1：耐药
        - DR0：非耐药
        根据“是否耐药说明”判断需要检查：
          1. 主要诊断是否含附表耐药拓展码
          2. 其他诊断是否含 U84.300
        """
        flag = norm(rule.drug_resistance).upper()
        if not flag:
            return True

        desc = norm(rule.drug_resistance_desc)

        main_code = norm(patient.main_diag)
        main_res = False
        if main_code:
            for code in self.tb_resistant_diags:
                if main_code == code or main_code.startswith(code):
                    main_res = True
                    break

        other_res = any(
            norm(d).startswith("U84.300")
            for d in (patient.other_diags or [])
        )

        need_main = (
            "主要诊断含耐药拓展码" in desc
            or "主要诊断有耐药拓展码" in desc
        )
        need_other = (
            "其他诊断包含U84.300" in desc
            or "其他诊断含U84.300" in desc
        )

        # 说明里没写清楚时，兜底：DR1 任意耐药，DR0 全部非耐药
        if not need_main and not need_other:
            is_res = main_res or other_res
            if flag == "DR1":
                return is_res
            if flag == "DR0":
                return not is_res
            return True

        if flag == "DR1":
            conds = []
            if need_main:
                conds.append(main_res)
            if need_other:
                conds.append(other_res)
            return any(conds)

        if flag == "DR0":
            if need_main and main_res:
                return False
            if need_other and other_res:
                return False
            return True

        return True

    def _match_rule(self, rule, patient, filtered_main_proc, all_procs_for_match):
        # 先期新生儿
        if rule.rule_type == "pre_newborn":
            if rule._md_match and not rule._md_match(patient.all_diags):
                return False
            if not self._match_age(patient.age_days, rule.age_expr):
                return False
            if not self._match_weight(patient.birth_weight, rule.weight_expr):
                return False
            return True

        # 主诊断
        if rule._md_match:
            codes = patient.all_diags if rule.match_all_diag else [patient.main_diag]
            if not rule._md_match(codes):
                return False

        # 其他诊断
        if rule._od_match and not rule._od_match(patient.other_diags):
            return False

        # 肿瘤类：所有手术不区分主/相关
        if rule.rule_type == "tumor":
            if rule._ap_match and not rule._ap_match(all_procs_for_match):
                return False
            return True

        # 特殊处理：烧伤类、基础规则、基层病种，若规则未指定主要手术，则仅匹配无主手术患者
        if rule.rule_type in ("burn", "basic", "grassroot", "tuberculosis") and not rule.main_proc_expr:
            if filtered_main_proc:
                return False
            # 无主手术，跳过主手术匹配检查，继续检查相关手术
        else:
            # 先期分组“不限定主要手术操作”
            if rule.match_all_proc:
                if rule._ap_match and not rule._ap_match(all_procs_for_match):
                    return False
            else:
                if rule._mp_match:
                    if not filtered_main_proc:
                        return False
                    if not rule._mp_match([filtered_main_proc]):
                        return False

        # 相关手术
        if rule._rp_match and not rule._rp_match(patient.related_procs):
            return False

        # 结核类耐药判断
        if rule.rule_type == "tuberculosis":
            if not self._match_tb_resistance(rule, patient):
                return False

        return True

    # ---------- 入组入口 ----------

    def assign(self, patient: Patient, strict_diag_exclude=False, stop_at_first=False):
        warnings = []
        all_diags = patient.all_diags

        # 1. 不纳入分组的主要诊断检查（精确匹配，set O(1)）
        if patient.main_diag and patient.main_diag in self.diag_exclude:
            warnings.append(
                f"主要诊断 {patient.main_diag} 在不纳入分组主要诊断列表中，不能作为入组依据"
            )
            if strict_diag_exclude:
                return {
                    "selected": None,
                    "matches": [],
                    "warnings": warnings,
                    "filtered_main_proc": patient.main_proc,
                    "all_procs_for_match": patient.raw_all_procs,
                }

        # 2. 不纳入分组的主要手术过滤（dict O(1)）
        filtered_main_proc = patient.main_proc
        if patient.main_proc and self._is_proc_excluded(patient.main_proc, patient.main_diag):
            warnings.append(
                f"主要手术 {patient.main_proc} 在不纳入分组主要手术列表中，已过滤"
            )
            filtered_main_proc = ""

        # 3. 用于匹配的所有手术
        if filtered_main_proc == patient.main_proc:
            all_procs_for_match = patient.raw_all_procs
        else:
            all_procs_for_match = []
            if filtered_main_proc:
                all_procs_for_match.append(filtered_main_proc)
            all_procs_for_match.extend(patient.related_procs or [])

        # 4. 按主诊断前缀取候选规则
        diag_prefixes = {d[:3] for d in all_diags if d}

        candidate_rules: List[Rule] = []
        seen = set()
        buckets = self.rule_buckets
        for p in diag_prefixes:
            b = buckets.get(p)
            if b:
                for r in b:
                    rid = id(r)
                    if rid not in seen:
                        seen.add(rid)
                        candidate_rules.append(r)
        for r in self.wildcard_rules:
            rid = id(r)
            if rid not in seen:
                seen.add(rid)
                candidate_rules.append(r)

        if len(candidate_rules) > 1:
            candidate_rules.sort(key=lambda r: r._order_idx)

        # 5. 依次匹配  self.rules 顺序匹配；已按 基层 > 先期 > 并项 > 烧伤 > 肿瘤 > 基础 排好序
        matches: List[Rule] = []
        for rule in candidate_rules:
            if self._match_rule(rule, patient, filtered_main_proc, all_procs_for_match):
                matches.append(rule)
                if stop_at_first:
                    break

        selected = matches[0] if matches else None

        return {
            "selected": self._rule_to_dict(selected) if selected else None,
            "matches": [self._rule_to_dict(r) for r in matches],
            "warnings": warnings,
            "filtered_main_proc": filtered_main_proc,
            "all_procs_for_match": all_procs_for_match,
        }

    @staticmethod
    def _rule_to_dict(rule: Rule):
        return {
            "sheet": rule.sheet,
            "类型": rule.rule_type,
            "分类": rule.category,
            "序号": rule.seq,
            "名称": rule.name,
            "主要诊断编码": rule.main_diag_expr,
            "主要诊断名称": rule.main_diag_name,
            "其他诊断编码": rule.other_diag_expr,
            "其他诊断名称": rule.other_diag_name,
            "主要手术操作编码": rule.main_proc_expr,
            "主要手术操作名称": rule.main_proc_name,
            "相关手术操作编码": rule.related_proc_expr,
            "相关手术操作名称": rule.related_proc_name,
            "全部手术": rule.all_proc_expr,
            "全部手术名称": rule.all_proc_name,
            "是否耐药": rule.drug_resistance,
            "是否耐药说明": rule.drug_resistance_desc,
            "2026参考分值": rule.score_for2026,
        }

# =========================
# 5. 患者列表批量入组
# =========================

def clean_text(x) -> str:
    """清理单元格文本，保留原始内容，去掉换行和首尾空格"""
    if x is None:
        return ""
    return str(x).replace("\n", "").replace("\r", "").strip()


# 诊断段落标签（注意中医也要捕获，以便跳过）
DIAG_LABEL_RE = re.compile(r'(西医主要诊断|中医主要诊断|主要诊断|其他诊断)[:：]')
# 括号内的 ICD-10 编码：以字母+两位数字开头，后面可跟 .xxx
CODE_IN_PAREN_RE = re.compile(r'[（(]([A-Z]\d{2}[.\dA-Za-z]*)[)）]')
# 手术编码：两位数字 + 小数点开头（如 51.8503、55.0400x005、93.3510）
PROC_CODE_IN_PAREN_RE = re.compile(r'[（(](\d{2}\.[\dA-Za-z]+)[)）]')


def parse_diag_field(text: str):
    """
    解析诊断字段。
    返回：(主要诊断列表, 其他诊断列表)
    """
    text = clean_text(text)
    main, other = [], []
    if not text:
        return main, other

    # 按标签切分：parts = [前缀, 标签1, 内容1, 标签2, 内容2, ...]
    parts = DIAG_LABEL_RE.split(text)

    for i in range(1, len(parts) - 1, 2):
        typ = parts[i]
        content = parts[i + 1]

        # 从段落内容中提取符合 ICD-10 格式的编码（忽略"过熟期"、"中危"等修饰）
        codes = CODE_IN_PAREN_RE.findall(content)
        if not codes:
            continue
        code = codes[0].strip()

        # 中医主要诊断不参与 DIP 匹配
        if typ == '中医主要诊断':
            continue
        if typ in ('主要诊断', '西医主要诊断'):
            main.append(code)
        else:
            other.append(code)

    # 容错：完全没有标签前缀时，提取所有括号中的编码，第一个作为主诊断
    if not main and not other:
        codes = CODE_IN_PAREN_RE.findall(text)
        if codes:
            main = [codes[0]]
            other = codes[1:]

    return main, other

def parse_proc_field(text: str):
    """
    解析手术字段。
    手术之间用顿号"、"分隔，每项形如 "名称(修饰)(编码)"。
    只提取符合手术编码格式（数字.数字...）的括号内容，
    忽略 "(EST)"、"(II期)"、"(再次住院)" 等修饰词。
    第一个为主要手术，其余为其他手术。
    """
    text = clean_text(text)
    if not text:
        return "", []

    parts = [p.strip() for p in re.split(r"[、]", text) if p.strip()]
    codes, warnings = [], []
    for p in parts:
        m = PROC_CODE_IN_PAREN_RE.search(p)
        if m:
            codes.append(m.group(1).strip())
        else:
            warnings.append(f"无法从手术项提取编码：{p}")

    if not codes:
        return "", []

    return codes[0], codes[1:]


# def build_patient(row: pd.Series) -> Patient:
def build_patient(row) -> Patient:
    """
    从患者列表的一行中构建 Patient 对象。
    诊断和病案诊断合并去重，优先使用病案诊断的主要诊断。
    """
    diag_raw = clean_text(row.get("诊断", ""))
    case_diag_raw = clean_text(row.get("病案诊断", ""))
    proc_raw = clean_text(row.get("手术", ""))

    diag_main, diag_other = parse_diag_field(diag_raw)
    case_main, case_other = parse_diag_field(case_diag_raw)

    # 优先病案诊断的主要诊断；合并所有主要诊断，第一个作为主诊断，其余归入其他诊断
    all_main = case_main + diag_main
    if all_main:
        main_diag = all_main[0]
        extra_main = all_main[1:]
    else:
        main_diag = ""
        extra_main = []

    # 合并其他诊断，去重，并排除主诊断
    other_all = diag_other + case_other + extra_main
    seen = set()
    other_diags = []
    for c in other_all:
        if c and c != main_diag and c not in seen:
            seen.add(c)
            other_diags.append(c)

    main_proc, other_procs = parse_proc_field(proc_raw)

    return Patient(
        main_diag=main_diag,
        other_diags=other_diags,
        main_proc=main_proc,
        related_procs=other_procs,
    )

# # 需要从原表保留的字段，按需增删
# KEEP_COLS = ["医保结算流水号", "姓名", "年龄", "性别", "住院号", "住院次数", "患者费别", "总费用", "出院科室", "住院医师",
#              "现DIP代码", "现DIP名称", "现DIP盈亏", "现DIP分值", "现DIP倍率", "诊断", "病案诊断", "手术"]
KEEP_COLS = ['dip大类','保险分类','险种','出院科室','标杆分值','区域均费','dip标杆倍率','预估分值','追加分值','倍率情况','预估点值','预估dip支付金额','有效收入（预估-药-耗）','预估DIP盈亏','结帐金额','统筹基金','个人负担总金额','预估报销盈亏','居民大病','职工大额','医疗救助','公务员补助','dip诊断名称','病种种类','基层病种','dip入组情况','dip诊断编码','dip操作编码','dip操作名称','住院号','住院次数','姓名','性别','年龄','入院日期','出院日期','住院天数','住院医师','编目日期','编目员姓名','费别','医保区域','经办机构','险种','疾病信息','结算费用','统筹基金1','基金支付总额1','个人负担总金额1','实际报销比例','病人结帐时间','医保结算时间','药品费用','材料费用','检验检查费用','治疗费用','手术费用','麻醉费用','杂费（护理输血其他等）','结算机构','医疗类别','就诊流水号','支付顺序号','年份','年度','医保分类','康复类','诊断名称','床日分类','低保','诊断','病案诊断','手术']




if __name__ == "__main__":
    # ========== 修改为你的实际路径 ==========
    # patient_path = "5-9月出院患者列表.xlsx"
    # output_path = ("5-9月出院患者3.0版DIP入组结果-20261027.xlsx")
    patient_path = "/Users/gaoyanliang/Downloads/1-10月模拟特病单议病例.xlsx"
    output_path = ("/Users/gaoyanliang/Downloads/1-10月模拟特病单议病例-3-0入组.xlsx")
    # 1. 加载 3.0 规则
    start_time = time.time()
    engine = DipEngine(v3_rule_path)
    print(f"规则表加载完成，耗时：{time.time() - start_time} 秒")
    start_time = time.time()

    all_rules = []
    for item in engine.rules:
        all_rules.append(item)

    # print(all_rules)
    tools.jsons_to_excel_pandas(all_rules, "3.0入组分值.xlsx")


    shoushu_type_list = engine._excel_to_jsons("/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/手术类别.xlsx")
    shoushu = {}

    for item in shoushu_type_list:
        icd9 = item['icd9'] if item.get('icd9') else ''
        icd9 = icd9.replace(' ', '')
        guojiaybssbm = item['guojiaybssbm'] if item.get('guojiaybssbm') else ''
        if guojiaybssbm:
            shoushu[icd9] = item['分类']
            shoushu[guojiaybssbm] = item['分类']
        else:
            shoushu[icd9] = item['分类']

    # 读取患者列表，sheet 名按你的实际文件修改，你提供的数据里是 sql
    df = pd.read_excel(patient_path, dtype=str).fillna("")
    df.columns = [str(c).strip() for c in df.columns]
    print(f"患者列表读取完成，共 {len(df)} 行，耗时：{time.time() - start_time} 秒")
    start_time = time.time()

    # 校验 KEEP_COLS 是否都存在于原表
    missing = [c for c in KEEP_COLS if c not in df.columns]
    if missing:
        raise ValueError(f"原表中缺少字段：{missing}")

    rows = []

    for idx, row in df.iterrows():
        # if row['医保结算流水号'] not in ids:
        #     continue
        # 过滤脏数据：诊断、病案诊断、手术全空则跳过
        if not any(clean_text(row.get(c, "")) for c in ["诊断", "病案诊断", "手术"]):
            continue

        patient = build_patient(row)
        res = engine.assign(patient, stop_at_first=True)
        matches = res["matches"]

        # 每条输出行都共有的基础字段
        base = {c: row.get(c, "") for c in KEEP_COLS}
        base.update({
            "主要诊断": patient.main_diag,
            "其他诊断": "|".join(patient.other_diags),
            "主要手术": patient.main_proc,
            "其他手术": "|".join(patient.related_procs),
            "过滤后主手术": res["filtered_main_proc"],
            "警告": "; ".join(res["warnings"]),
        })

        if not matches:
            main_diag = base.get('主要诊断', '').replace(' ', '')
            main_proc = base.get('主要手术', '')
            group = '保守治疗'
            group_key = f"{main_diag[:3]}None"
            if main_proc and main_proc in shoushu:
                if shoushu[main_proc] == '治疗操作':
                    group = '治疗性操作'
                    group_key = f"{main_diag[:3]}ZHBZ-ZLXCZ"
                elif shoushu[main_proc] == '诊断操作':
                    group = '诊断性操作'
                    group_key = f"{main_diag[:3]}ZHBZ-ZDXCZ"
                else:
                    group = '手术性操作'
                    group_key = f"{main_diag[:3]}ZHBZ-ZLXSS"

            # 未入组也输出一行
            rows.append({
                **base,
                "入组状态": "综合组",
                "规则类型": "",
                "3.0入组": group,
                # "规则名称": "",
                "病种主要诊断编码": "",
                "病种主要诊断名称": "",
                "病种其他诊断编码": "",
                "病种其他诊断名称": "",
                "病种主要手术操作编码": "",
                "病种主要手术操作名称": "",
                "病种相关手术操作编码": "",
                "病种相关手术操作名称": "",
                "是否耐药": '',
                "是否耐药说明": '',
                "2026参考分值": engine.score_for2026.get(group_key, "0"),
            })
        else:
            # 每个匹配规则展开一行
            for i, m in enumerate(matches):
                rows.append({
                    **base,
                    "入组状态": "已入组",
                    "规则类型": m["sheet"],
                    "3.0入组": f'{m["分类"]} {m["序号"]}',
                    # "规则名称": m["名称"],
                    "病种主要诊断编码": m["主要诊断编码"],
                    "病种主要诊断名称": m["主要诊断名称"],
                    "病种其他诊断编码": m["其他诊断编码"],
                    "病种其他诊断名称": m["其他诊断名称"],
                    "病种主要手术操作编码": m["全部手术"] if m['类型'] == 'tumor' else m["主要手术操作编码"],
                    "病种主要手术操作名称": m["全部手术名称"] if m['类型'] == 'tumor' else m["主要手术操作名称"],
                    "病种相关手术操作编码": m["相关手术操作编码"],
                    "病种相关手术操作名称": m["相关手术操作名称"],
                    "是否耐药": m.get("是否耐药", ""),
                    "是否耐药说明": m.get("是否耐药说明", ""),
                    "2026参考分值": m["2026参考分值"],
                })
                break  # 只取第一个匹配规则，其余忽略

    print(f"共 {len(rows)} 行， {rows[0]}")
    # 根据  2026参考分值 计算 倍率和 校正分值
    for row in rows:
        xishu = Decimal("1.1217")
        if row.get('规则类型').replace(' ', '').__contains__('基层病种'):
            xishu = Decimal("0.9579")
        if row.get('现DIP分值') and row.get('现DIP倍率'):
            row['现DIP校正分值'] = ''
            score = Decimal(str(row.get('现DIP分值', 0)))
            if Decimal(str(row.get('现DIP倍率', 0))) <= Decimal("0.5"):
                # (病例校正分值＝基准分值*倍率)*点值-总费用
                row["现DIP校正分值"] = score * Decimal(str(row.get('现DIP倍率', 0)))
            elif Decimal(str(row.get('现DIP倍率', 0))) > Decimal("0.5") and Decimal(str(row.get('现DIP倍率', 0))) <= Decimal("2"):
                # (病例校正分值＝基准分值*倍率)*1.1217-总费用
                row["现DIP校正分值"] = score * Decimal(str(row.get('现DIP倍率', 0)))
            elif Decimal(str(row.get('现DIP倍率', 0))) > Decimal("2"):
                # (病例校正分值＝基准分值*（倍率-2+1.1217）)*点值-总费用
                row["现DIP校正分值"] = score * (Decimal(str(row.get('现DIP倍率', 0))) - Decimal("2") + xishu)
            else:
                row["现DIP校正分值"] = ''
        else:
            row['现DIP校正分值'] = ''
        if row["2026参考分值"] != "0":
            score = Decimal(str(row.get('2026参考分值', 0)))
            total_fee = Decimal(str(row.get('总费用', 0)))
            rate = total_fee / (score * Decimal("5.72183"))

            type_value = Decimal("4") if str(row.get('患者费别', '')).__contains__('居民') else Decimal("4.4")
            if rate <= Decimal("0.5"):
                # (病例校正分值＝基准分值*倍率)*点值-总费用
                row["2026参考校正分值"] = score * rate
                row["2026参考盈亏"] = score * rate * type_value - total_fee
            elif rate > Decimal("0.5") and rate <= Decimal("2"):
                # (病例校正分值＝基准分值*倍率)*1.1217-总费用
                row["2026参考校正分值"] = score * rate
                row["2026参考盈亏"] = score * xishu * type_value - total_fee
            elif rate > Decimal("2"):
                # (病例校正分值＝基准分值*（倍率-2+1.1217）)*点值-总费用
                row["2026参考校正分值"] = score * (rate - Decimal("2") + xishu)
                row["2026参考盈亏"] = score * (rate - Decimal("2") + xishu) * type_value - total_fee
            else:
                row["2026参考校正分值"] = ''
                row["2026参考盈亏"] = "计算异常"
            row["2026参考倍率"] = rate

        else:
            row["2026参考倍率"] = ''
            row["2026参考校正分值"] = ''
            row["2026参考盈亏"] = ''

    # 最终输出的列顺序，按需增删
    OUTPUT_COLS = [
        'dip大类', '保险分类', '险种', '出院科室', '标杆分值', '区域均费', 'dip标杆倍率', '预估分值', '追加分值',
        '倍率情况', '预估点值', '预估dip支付金额', '有效收入（预估-药-耗）', '预估DIP盈亏', '结帐金额', '统筹基金',
        '个人负担总金额', '预估报销盈亏', '居民大病', '职工大额', '医疗救助', '公务员补助', 'dip诊断名称', '病种种类',
        '基层病种', 'dip入组情况', 'dip诊断编码', 'dip操作编码', 'dip操作名称', '住院号', '住院次数', '姓名', '性别',
        '年龄', '入院日期', '出院日期', '住院天数', '住院医师', '编目日期', '编目员姓名', '费别', '医保区域',
        '经办机构', '险种', '疾病信息', '结算费用', '统筹基金1', '基金支付总额1', '个人负担总金额1', '实际报销比例',
        '病人结帐时间', '医保结算时间', '药品费用', '材料费用', '检验检查费用', '治疗费用', '手术费用', '麻醉费用',
        '杂费（护理输血其他等）', '结算机构', '医疗类别', '就诊流水号', '支付顺序号', '年份', '年度', '医保分类',
        '康复类', '诊断名称', '床日分类', '低保', '诊断', '病案诊断', '手术',


        "主要诊断",
        "其他诊断",
        "主要手术",
        "其他手术",
        "3.0入组",
        # "2026参考分值",
        # "2026参考倍率",
        # "2026参考校正分值",
        # "2026参考盈亏",
        "规则类型",
        # "规则名称",
        "过滤后主手术",
        "警告",
        "入组状态",
        "是否耐药",
        "是否耐药说明",
        "病种主要诊断编码",
        "病种主要诊断名称",
        "病种其他诊断编码",
        "病种其他诊断名称",
        "病种主要手术操作编码",
        "病种主要手术操作名称",
        "病种相关手术操作编码",
        "病种相关手术操作名称",
    ]

    print(f"开始批量入组，共 {len(rows)} 行， {rows[0]}")
    out_df = pd.DataFrame(rows)
    # 防止列表里有列名但 rows 里没有，先补空列
    for c in OUTPUT_COLS:
        if c not in out_df.columns:
            out_df[c] = ""

    # 按指定顺序重排；其余未列出的列会被丢弃
    out_df = out_df[OUTPUT_COLS]
    out_df.to_excel(output_path, index=False)


    # out_df = pd.DataFrame(rows)
    # out_df.to_excel(output_path, index=False)
    print(f"批量入组完成，共 {len(out_df)} 行，结果已写入：{output_path}")
    print(f"入组耗时：{time.time() - start_time} 秒")