# -*- coding: utf-8 -*-
import argparse
import os
import re
from decimal import Decimal

import time
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

import requests
from openai import OpenAI, RateLimitError, APIError
from functools import wraps

from gylmodules import global_config
from gylmodules.a_special import dip_static_data
from gylmodules.a_special.henan_v3_dip import DipEngine, build_patient
from gylmodules.utils.db_utils_new import DbUtil


# ---------- 配置 ----------
API_KEY = "sk-34e7c54119f847258d43f40bc24111bd"  # 替换为实际key
BASE_URL = "https://api.deepseek.com/"
MODEL = "deepseek-flash"  # 或 deepseek-chat
MAX_WORKERS = 10  # 并发线程数，根据API限制调整
MAX_RETRIES = 3  # 每个API请求最大重试次数
RETRY_DELAY = 2  # 初始重试延迟（秒），指数增长

# 每个线程独立的OpenAI客户端（线程安全）
client = OpenAI(api_key=API_KEY, base_url=BASE_URL,
                timeout=180,  # 单次请求 180s 上限，避免卡 600s 默认值
                max_retries=3,  # SDK 内置重试，能处理部分 SSL / 连接错误
                )

# 加载 3.0 dip入组规则
shoushu_type_path = f'/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/手术类别.xlsx' if global_config.run_in_local else "/home/gyl/手术类别.xlsx"
v3_rule_path = "/Users/gaoyanliang/nsyy/各个系统文档整理/ai-dip/河南省DIP3.0版分组目录（征求意见稿）.xlsx" if global_config.run_in_local else "/home/gyl/河南省DIP3.0版分组目录（征求意见稿）.xlsx"

engine = DipEngine(v3_rule_path)

shoushu_type_list = engine._excel_to_jsons(shoushu_type_path)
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



# 设置日志
# 设置日志同时输出到控制台和文件
log_file = "logs/processing_v3.log"  # 日志文件路径
log_dir = os.path.dirname(log_file)
# 如果目录不存在，则创建（包括父目录）
if not os.path.exists(log_dir):
    os.makedirs(log_dir)

# 创建控制台处理器（输出到终端）
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_format = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
console_handler.setFormatter(console_format)

# 获取根 logger，添加控制台 handler（先清空已有 handler，防止重复）
root_logger = logging.getLogger()
# 如果已有 handler 不想清除，可改为判断是否已存在 console_handler 但更干净的方式：先清空再添加
for h in root_logger.handlers[:]:
    root_logger.removeHandler(h)
root_logger.addHandler(console_handler)
root_logger.setLevel(logging.INFO)

logger = logging.getLogger(__name__)

# 全局锁
write_lock = Lock()

""" 打印AI 回答 """


def print_response_detail(res, haoshi):
    logger.debug(f"====== 本次AI回答情况 ======")
    logger.debug(f"本次请求ID： {res.id}")
    logger.debug(f"本次AI回答： {res.choices[0].message.content}")

    # 安全获取 usage 相关信息
    usage = getattr(res, 'usage', None)
    if usage:
        logger.info(f"本次输入消耗的 token 数： {getattr(usage, 'prompt_tokens', 'N/A')}")
        logger.info(f"本次输出消耗的 token 数： {getattr(usage, 'completion_tokens', 'N/A')}")
        logger.info(f"本次消耗的总 token 数： {getattr(usage, 'total_tokens', 'N/A')}")

        # 思考消耗的 token 数（部分模型支持）
        completion_details = getattr(usage, 'completion_tokens_details', None)
        if completion_details and hasattr(completion_details, 'reasoning_tokens'):
            reasoning_tokens = completion_details.reasoning_tokens
        else:
            reasoning_tokens = 'N/A (not supported)'
        logger.info(f"本次思考消耗的 token 数： {reasoning_tokens}")

        # 缓存命中 token 数
        cache_hit = getattr(usage, 'prompt_cache_hit_tokens', None)
        if cache_hit is None:
            cache_hit = 'N/A (not supported)'
        logger.info(f"从缓存中命中的 token 数： {cache_hit}")
    else:
        logger.info("本次 token 消耗信息： N/A (usage missing)")

    logger.info(f"本次回答总耗时： {haoshi} 秒")
    logger.debug(f"本次AI返回： {res.choices[0].message}")
    logger.debug('--' * 10)


# ---------- 辅助函数 ----------
""" 辅助函数：修剪历史，只保留最近 MAX_HISTORY_TURNS 轮（但始终保留第一条 system）"""


def trim_history(messages, max_turns: int = 1):
    """保留 system 消息 + 最近 max_turns 轮 user/assistant 对"""
    # 第一条是 system
    if not messages or messages[0]["role"] != "system":
        return messages
    system_msg = messages[0]
    # 剩下的对话对
    rest = messages[1:]
    # 每轮由 user + assistant 组成，所以切割时按 2 条消息为一个单位
    if len(rest) > max_turns * 2:
        rest = rest[-(max_turns * 2):]
    return [system_msg] + rest


"""装饰器：处理API限流和临时错误"""

def retry_on_rate_limit(max_retries=MAX_RETRIES, delay=RETRY_DELAY):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except RateLimitError as e:
                    wait = delay * (2 ** attempt)
                    logger.warning(f"Rate limit hit, retrying in {wait}s... (attempt {attempt + 1}/{max_retries})")
                    time.sleep(wait)
                except APIError as e:
                    if attempt < max_retries - 1:
                        wait = delay * (2 ** attempt)
                        logger.warning(f"API error: {e}, retrying in {wait}s...")
                        time.sleep(wait)
                    else:
                        raise
                except Exception as e:
                    logger.error(f"Unhandled error: {e}")
                    raise
            raise Exception(f"Failed after {max_retries} retries")

        return wrapper

    return decorator

# ---------- 核心API调用（改写为可重用，每个患者独立） ----------

def call_ai_for_patient(patient):
    """ 处理单个患者的全部问题，返回结果字典。  内部包含重试和对话历史管理。 """

    ques_info = "患者信息：" + str(patient) + """ 

        以上是患者信息，请根据相应的规则  判断医生给的主要诊断，其他诊断，主要手术操作，相关手术操作是否合理，
        如果合理，原样返回
        如果不合理，给出推荐的主要诊断，其他诊断，主要手术操作，相关手术操作。 
        
        诊断名称 诊断编码 需要以诊断列表中的为准
        手术操作名称 手术操作编码 需要以手术列表中的为准

        **输出要求（必须严格遵守）**：
        只输出一个 JSON 代码块（不是json列表），不要输出任何解释、前后缀文字。JSON 结构如下：
        ```
        {
            '中医主要诊断名称': '', # 如果没有中医主要诊断，则为空
            '中医主要诊断编码': '', # 如果没有中医主要诊断，则为空
            '西医主要诊断名称': '', # 如果没有西医主要诊断，则为空
            '西医主要诊断编码': '', # 如果没有西医主要诊断，则为空
            '其他诊断名称1': '', 
            '其他诊断编码1': '', 
            '其他诊断名称2': '', 
            '其他诊断编码3': '', 
            '其他诊断名称xx': '', 
            '其他诊断编码xx': '', 
            '主要手术操作名称': '', # 如果没有主要手术操作，则为空
            '主要手术操作编码': '', # 如果没有主要手术操作，则为空
            '相关手术操作名称1': '', # 如果没有相关手术操作，则为空
            '相关手术操作编码1': '', # 如果没有相关手术操作，则为空
            '相关手术操作名称xx': '', # 如果没有相关手术操作，则为空
            '相关手术操作编码xx': '', # 如果没有相关手术操作，则为空
            '编码/手术调整原因': '', # 如果编码/手术不合理需要调整 请注明调整原因
        }
        
        名称和编码不要出现 '无'/'NO_MATCH'/'无匹配' 
        """
    logger.debug(f"开始提问 {ques_info}")

    @retry_on_rate_limit()
    def ask_one():
        messages = [{"role": "system", "content": dip_static_data.static_system},
                    {"role": "user", "content": ques_info}]
        return client.chat.completions.create(model=MODEL, messages=messages)

    response = ''
    try:
        start = time.time()
        response = ask_one()
        print_response_detail(response, time.time() - start)

        ai_responses = extract_json_from_response(response.choices[0].message.content)
        if not ai_responses:
            logger.error("AI 返回内容无法解析为 JSON，原始内容：%s", response.choices[0].message.content)
        else:
            # 如果返回的是列表，则扩展；如果是单个字典，则追加
            if isinstance(ai_responses, dict):
                handle_ai_dip(patient, ai_responses)
            else:
                logger.warning("AI 返回内容是列表，但代码只处理单个字典，原始内容：%s", response.choices[0].message.content)
    except Exception as e:
        logger.error(f"ai 提问遇到异常， ai response {response}, 错误: {e}", exc_info=True)



"""查询余额"""

def query_balance():
    """
    查询余额。
    任何网络/解析异常都按"有余额"处理，绝不阻断主流程。
    连续失败 3 次才认定为余额不足（保守策略）。
    """
    headers = {'Accept': 'application/json', 'Authorization': f'Bearer {API_KEY}'}
    last_exc = None
    for attempt in range(3):
        try:
            response = requests.get("https://api.deepseek.com/user/balance", headers=headers,
                timeout=10,                      # ← 必须加，否则会永久 hang
            )
            logger.info(f"查询余额结果：{response.text[:200]}")
            data = response.json()
            balance = Decimal(str(data['balance_infos'][0]['total_balance']))
            logger.info(f"当前余额: {balance}")
            return balance >= Decimal('1')

        except (requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last_exc = e
            wait = 2 * (attempt + 1)
            logger.warning(f"余额查询网络异常(第 {attempt+1}/3 次)，{wait}s 后重试: {e}")
            time.sleep(wait)

        except Exception as e:
            # 解析异常 / 接口结构变化，不阻断，按有余额处理
            logger.warning(f"余额查询未知异常，按有余额继续: {e}")
            return True

    logger.warning(f"余额查询连续 3 次失败，按有余额继续处理。最后一次错误: {last_exc}")
    return True

def extract_json_from_response(response_text: str):
    """
    从 AI 响应中提取 JSON 内容
    支持 ```json ... ``` 或直接的 JSON 文本
    返回解析后的 JSON 对象（列表或字典）
    """
    # 去除可能的 Markdown 标记
    text = response_text.strip()
    # 尝试提取 ```json ... ``` 中的内容
    json_match = re.search(r'```json\s*([\s\S]*?)\s*```', text)
    if json_match:
        text = json_match.group(1)

    # 尝试解析 JSON
    try:
        # 先尝试直接解析
        return json.loads(text)
    except json.JSONDecodeError:
        # 如果失败，尝试修复常见问题（如单引号替换为双引号）
        try:
            # 将 Python 风格的字典/列表转为 JSON（单引号 -> 双引号）
            fixed = text.replace("'", '"')
            return json.loads(fixed)
        except json.JSONDecodeError:
            # 如果还是失败，记录原始内容并返回 None
            logger.error(f"无法解析 JSON: {text[:200]}...")
            return None

"""根据医生的诊断和操作 给出V3 入组"""
def handle_dip(patient):
    v3_patient = build_patient(patient)
    res = engine.assign(v3_patient, stop_at_first=True)

    matches = res["matches"]
    v3_group_info = {
        "主要诊断": v3_patient.main_diag,
        "其他诊断": "|".join(v3_patient.other_diags),
        "主要手术": v3_patient.main_proc,
        "其他手术": "|".join(v3_patient.related_procs),
        "过滤后主手术": res["filtered_main_proc"],
        "警告": "; ".join(res["warnings"]),
        "诊断": patient['诊断'],
        "手术": patient['手术']
    }

    if not matches:
        main_diag = v3_group_info.get('主要诊断', '').replace(' ', '')
        main_proc = v3_group_info.get('主要手术', '')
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

        v3_group_info['入组状态'] = "综合组"
        v3_group_info['3.0入组'] = group
        v3_group_info['规则类型'] = ''
        v3_group_info['2026参考分值'] = engine.score_for2026.get(group_key, "0")

    else:
        # 每个匹配规则展开一行
        for i, m in enumerate(matches):
            v3_group_info['入组状态'] = "已入组"
            v3_group_info['规则类型'] = m["sheet"]
            v3_group_info['3.0入组'] = f'{m["分类"]} {m["序号"]}'
            v3_group_info['2026参考分值'] = m["2026参考分值"]
            break  # 只取第一个匹配规则，其余忽略

    # 根据  2026参考分值 计算 倍率和 校正分值
    xishu = Decimal("1.1217")
    if '基层病种' in (v3_group_info.get('规则类型') or '').replace(' ', ''):
        xishu = Decimal("0.9579")
    if v3_group_info["2026参考分值"] != "0":
        score = Decimal(str(v3_group_info.get('2026参考分值', 0)))
        total_fee = Decimal(str(patient.get('总费用', 0)))
        rate = total_fee / (score * Decimal("5.72183"))

        type_value = Decimal("4") if str(patient.get('患者费别', '')).__contains__('居民') else Decimal("4.4")
        if rate <= Decimal("0.5"):
            # (病例校正分值＝基准分值*倍率)*点值-总费用
            v3_group_info["2026参考校正分值"] = score * rate
            v3_group_info["2026参考盈亏"] = score * rate * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        elif rate > Decimal("0.5") and rate <= Decimal("2"):
            # (病例校正分值＝基准分值*倍率)*1.1217-总费用
            v3_group_info["2026参考校正分值"] = score * rate
            v3_group_info["2026参考盈亏"] = score * xishu * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        elif rate > Decimal("2"):
            # (病例校正分值＝基准分值*（倍率-2+1.1217）)*点值-总费用
            v3_group_info["2026参考校正分值"] = score * (rate - Decimal("2") + xishu)
            v3_group_info["2026参考盈亏"] = score * (rate - Decimal("2") + xishu) * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        else:
            v3_group_info["2026参考校正分值"] = ''
            v3_group_info["2026参考盈亏"] = "计算异常"
        v3_group_info["2026参考倍率"] = rate
        v3_group_info["2026参考倍率"] = v3_group_info["2026参考倍率"].__str__()
    else:
        v3_group_info["2026参考倍率"] = ''
        v3_group_info["2026参考校正分值"] = ''
        v3_group_info["2026参考盈亏"] = ''

    return v3_group_info


"""根据患者的情况由ai给出推荐诊断和操作 然后给出 v3 入组"""
def handle_ai_dip(patient, data):
    doctor_v3_group_info = handle_dip(patient)

    ai_zhenduan = []
    if data.get("中医主要诊断名称") and data.get("西医主要诊断名称"):
        ai_zhenduan.append(f"中医主要诊断：{data.get("中医主要诊断名称")}({data.get("中医主要诊断编码")})")
        ai_zhenduan.append(f"西医主要诊断：{data.get("西医主要诊断名称")}({data.get("西医主要诊断编码")})")
    elif data.get("中医主要诊断名称"):
        ai_zhenduan.append(f"主要诊断：{data.get("中医主要诊断名称")}({data.get("中医主要诊断编码")})")
    else:
        ai_zhenduan.append(f"主要诊断：{data.get("西医主要诊断名称")}({data.get("西医主要诊断编码")})")
    for i in range(1, 20):
        if data.get(f"其他诊断名称{i}") and data.get(f"其他诊断编码{i}"):
            ai_zhenduan.append(f"其他诊断：{data.get(f'其他诊断名称{i}')}({data.get(f'其他诊断编码{i}')})")

    ai_shoushu = []
    if data.get("主要手术操作名称") and data.get("主要手术操作编码"):
        ai_shoushu.append(f"主要手术：{data.get('主要手术操作名称')}({data.get('主要手术操作编码')})")
    for i in range(1, 20):
        if data.get(f"其他手术操作名称{i}") and data.get(f"其他手术操作编码{i}"):
            ai_shoushu.append(f"其他手术：{data.get(f'其他手术操作名称{i}')}({data.get(f'其他手术操作编码{i}')})")

    # 将诊断和手术替换为 ai调整过的
    patient['诊断'] = '、'.join(ai_zhenduan)
    patient['病案诊断'] = '、'.join(ai_zhenduan)
    patient['手术'] = '、'.join(ai_shoushu)

    v3_ai_patient = build_patient(patient)
    res = engine.assign(v3_ai_patient, stop_at_first=True)
    matches = res["matches"]
    v3_group_info = {
        "主要诊断": v3_ai_patient.main_diag,
        "其他诊断": "|".join(v3_ai_patient.other_diags),
        "主要手术": v3_ai_patient.main_proc,
        "其他手术": "|".join(v3_ai_patient.related_procs),
        "过滤后主手术": res["filtered_main_proc"],
        "警告": "; ".join(res["warnings"]),
        "ai诊断": patient['诊断'],
        "ai手术": patient['手术'],
        "编码/手术调整原因": data.get('编码/手术调整原因', ''),

    }

    if not matches:
        main_diag = v3_group_info.get('主要诊断', '').replace(' ', '')
        main_proc = v3_group_info.get('主要手术', '')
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

        v3_group_info['入组状态'] = "综合组"
        v3_group_info['3.0入组'] = group
        v3_group_info['规则类型'] = ''
        v3_group_info['2026参考分值'] = engine.score_for2026.get(group_key, "0")

    else:
        # 每个匹配规则展开一行
        for i, m in enumerate(matches):
            v3_group_info['入组状态'] = "已入组"
            v3_group_info['规则类型'] = m["sheet"]
            v3_group_info['3.0入组'] = f'{m["分类"]} {m["序号"]}'
            v3_group_info['2026参考分值'] = m["2026参考分值"]
            break  # 只取第一个匹配规则，其余忽略

    # 根据  2026参考分值 计算 倍率和 校正分值
    xishu = Decimal("1.1217")
    if '基层病种' in (v3_group_info.get('规则类型') or '').replace(' ', ''):
        xishu = Decimal("0.9579")
    if v3_group_info["2026参考分值"] != "0":
        score = Decimal(str(v3_group_info.get('2026参考分值', 0)))
        total_fee = Decimal(str(patient.get('总费用', 0)))
        rate = total_fee / (score * Decimal("5.72183"))

        type_value = Decimal("4") if str(patient.get('患者费别', '')).__contains__('居民') else Decimal("4.4")
        if rate <= Decimal("0.5"):
            # (病例校正分值＝基准分值*倍率)*点值-总费用
            v3_group_info["2026参考校正分值"] = score * rate
            v3_group_info["2026参考盈亏"] = score * rate * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        elif rate > Decimal("0.5") and rate <= Decimal("2"):
            # (病例校正分值＝基准分值*倍率)*1.1217-总费用
            v3_group_info["2026参考校正分值"] = score * rate
            v3_group_info["2026参考盈亏"] = score * xishu * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        elif rate > Decimal("2"):
            # (病例校正分值＝基准分值*（倍率-2+1.1217）)*点值-总费用
            v3_group_info["2026参考校正分值"] = score * (rate - Decimal("2") + xishu)
            v3_group_info["2026参考盈亏"] = score * (rate - Decimal("2") + xishu) * type_value - total_fee
            v3_group_info["2026参考校正分值"] = v3_group_info["2026参考校正分值"].__str__()
            v3_group_info["2026参考盈亏"] = v3_group_info["2026参考盈亏"].__str__()
        else:
            v3_group_info["2026参考校正分值"] = ''
            v3_group_info["2026参考盈亏"] = "计算异常"
        v3_group_info["2026参考倍率"] = rate
        v3_group_info["2026参考倍率"] = v3_group_info["2026参考倍率"].__str__()
    else:
        v3_group_info["2026参考倍率"] = ''
        v3_group_info["2026参考校正分值"] = ''
        v3_group_info["2026参考盈亏"] = ''


    v3_group_info['doctor_v3_group_info'] = doctor_v3_group_info
    logger.info(f"患者 {patient.get('医保结算流水号')} 处理完成 {v3_group_info}")

    update_sql = f"""UPDATE nsyy_gyl.dip_patient SET v3入组 = '{v3_group_info.get("3.0入组")}', 
            v3入组信息 = '{json.dumps(v3_group_info, default=str, ensure_ascii=False)}' where `医保结算流水号` = '{patient.get("医保结算流水号")}' """
    try:
        with DbUtil(host=CONFIG['host'], user=CONFIG['user'], password=CONFIG['password'],
                    database=CONFIG['database']) as db:
            db.execute(update_sql, need_commit=True)

        logger.debug(f"更新数据成功 {patient.get("医保结算流水号")}")
    except Exception:
        logger.error(f"更新数据异常 {item}")


# ----------------------------------------------------------------------------------------------------
# --------------------------------------- 主处理函数（并行） --------------------------------------------
# ----------------------------------------------------------------------------------------------------

def clean_text(x) -> str:
    """清理单元格文本，保留原始内容，去掉换行和首尾空格"""
    if x is None:
        return ""
    return str(x).replace("\n", "").replace("\r", "").strip()


def process_all_patients(patient_list, max_workers=MAX_WORKERS):
    """ 使用线程池执行 并行处理多个患者"""
    if not patient_list:
        return

    # 并发数应该由 max_workers 限制,而不是把线程数砍到一半
    worker_count = min(len(patient_list), max_workers)
    total = len(patient_list)
    done = 0

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        #  if clean_text(p.get('诊断')) and clean_text(p.get('病案诊断')) and clean_text(p.get('手术'))
        future_map = {executor.submit(call_ai_for_patient, p): p for p in patient_list}
        for future in as_completed(future_map):
            p = future_map[future]
            done += 1
            try:
                future.result()
            except Exception as e:
                logger.error(f"[{done}/{total}] 患者 {p.get('医保结算流水号')} 处理异常: {e}", exc_info=True)



# ==================== 命令行参数 ====================
def parse_args():
    parser = argparse.ArgumentParser(description="医院DIP数据AI处理系统")
    parser.add_argument("--source", choices=["ns", "yt", "kf"], default="ns", help="数据来源")
    return parser.parse_args()

source_dict = {
    'ns': '南阳南石医院',
    'yt': '南阳官庄工区南石康复医院',
    'kf': '南阳南石康复中医院有限公司'
}


CONFIG = {
    "source": "ns",
    "host": "127.0.0.1",
    "port": 3306,
    "user": "gyl",
    "password": '123456',
    "database": 'nsyy_gyl',
    "batch_min": 10,
    "batch_max": 20
}
# CONFIG = {
#     "source": "ns",
#     "host": "192.168.3.12",
#     "port": 3306,
#     "user": "gyl",
#     "password": '123456',
#     "database": 'nsyy_gyl',
#     "batch_min": 10,
#     "batch_max": 20
# }

if __name__ == "__main__":
    # query_balance()

    # 更新全局配置
    args = parse_args()
    CONFIG.update({
        "source": args.source,
    })

    # 创建文件处理器（输出到文件）
    new_log_file = f"/Users/gaoyanliang/nsyy/nsyy-project/gylmodules/a_special/logs/processing_{CONFIG['source']}_v3.log" if global_config.run_in_local else f"/home/gyl/312/gylmodules/a_special/logs/processing_{CONFIG['source']}_v3.log"
    file_handler = logging.FileHandler(new_log_file, encoding='utf-8')
    file_handler.setLevel(logging.INFO)
    file_format = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    file_handler.setFormatter(file_format)

    # 如果之前可能已有 file handler（如多次运行），先移除旧的
    root_logger = logging.getLogger()
    for h in root_logger.handlers[:]:
        if isinstance(h, logging.FileHandler):
            h.close()
            root_logger.removeHandler(h)
    root_logger.addHandler(file_handler)

    with DbUtil(host=CONFIG['host'], user=CONFIG['user'], password=CONFIG['password'],
                database=CONFIG['database']) as db:
        sql = f"""SELECT 出院记录, 医保结算流水号, 医嘱, 年龄, 性别, 总费用, 患者费别, 手术, 手术记录, 病案诊断, 诊断,
                            检查, 检验, 治疗医嘱, 用药医嘱 FROM nsyy_gyl.dip_patient
                            where 来源 = '{source_dict[CONFIG['source']]}' and v3入组 is null 
                            and 出院时间 >= '2026-11-29 00:00:00'"""
        patient_list = db.query_all(sql)

    if not patient_list:
        logger.info("没有需要处理的dip数据")
    else:
        logger.info(f"共有 {len(patient_list)} 条数据需要处理")
        # 余额查询永远不应该阻断整体流程
        try:
            has_balance = query_balance()
        except BaseException as e:
            logger.error(f"余额检查异常，跳过检查继续: {e}", exc_info=True)
            has_balance = True

        if not has_balance:
            logger.warning(f"deepseek 余额不足，跳过处理")
        else:
            try:
                process_all_patients(patient_list)
                logger.info(f"===== 3.0 入组处理结束 =====")
            except BaseException as e:
                logger.error(f"3.0入组处理失败", exc_info=True)



