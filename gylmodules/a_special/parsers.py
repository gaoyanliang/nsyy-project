
### 5. `parsers.py`（回写解析）

# parsers.py
import json
import re

def extract_json(text: str):
    """从 DeepSeek 返回中提取 JSON 代码块或裸 JSON"""
    if not text:
        return None
    # 优先匹配 ```json ... ```
    m = re.search(r'```(?:json)?\s*([\s\S]*?)```', text, re.IGNORECASE)
    raw = m.group(1).strip() if m else text.strip()
    # 尝试直接解析
    try:
        return json.loads(raw)
    except Exception:
        pass
    # 尝试截取第一个 [ 到最后一个 ]
    start, end = raw.find('['), raw.rfind(']')
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except Exception:
            return None
    return None


def parse_scenarios(text: str) -> list:
    """解析需求一回写"""
    data = extract_json(text)
    if not isinstance(data, list):
        raise ValueError('未找到有效的 JSON 数组，请检查回写内容是否完整')
    result = []
    for item in data:
        try:
            scenario_no = int(item['scenario_no'])
            tasks = item.get('tasks', [])
            if not isinstance(tasks, list) or len(tasks) == 0:
                raise ValueError(f'场景 {scenario_no} 没有护理任务')
            task_list = []
            for t in tasks:
                task_list.append({
                    'task_no': int(t['task_no']),
                    'task': str(t.get('task', '')).strip(),
                    'task_desc': str(t.get('task_desc', '')).strip(),
                })
            result.append({
                'scenario_no': scenario_no,
                'scenario': str(item.get('scenario', '')).strip(),
                'scenario_desc': str(item.get('scenario_desc', '')).strip(),
                'tasks': task_list,
            })
        except Exception as e:
            raise ValueError(f'第 {item.get("scenario_no", "?")} 个场景解析失败：{e}')
    if not result:
        raise ValueError('未解析到任何场景')
    return result


def parse_knowledge(text: str) -> dict:
    data = extract_json(text)

    # 兼容处理：支持字典（带scenario_no）或数组（不带）
    if isinstance(data, dict):
        scenario_no = data.get('scenario_no')
        tasks = data.get('tasks', [])
    elif isinstance(data, list):
        # 【新增】识别用户是否贴错了需求一的数据
        if len(data) > 0 and isinstance(data[0], dict) and 'scenario_no' in data[0] and 'scenario' in data[
            0] and 'knowledge_points' not in str(data):
            raise ValueError(
                '您粘贴的内容是【场景任务】的生成结果，请将其填入“步骤 1”中，或者点击“重新生成知识点”获取正确的格式。')

        scenario_no = None
        tasks = data
    else:
        raise ValueError('未找到有效的 JSON 数据，请检查回写内容是否完整')

    if not isinstance(tasks, list) or len(tasks) == 0:
        raise ValueError('没有解析到任何任务的数据')

    result = []
    for item in tasks:
        if 'task_no' not in item:
            raise ValueError('数据格式缺失 task_no，请确保粘贴的内容是生成知识点的返回结果。')

        task_no = int(item['task_no'])
        kps = item.get('knowledge_points', [])
        if not isinstance(kps, list) or len(kps) < 5:
            raise ValueError(f'任务 {task_no} 的知识点少于 5 个')

        kp_list = []
        for kp in kps:
            d = float(kp.get('difficulty', 0))
            if not (1 <= d <= 10):
                raise ValueError(f'任务 {task_no} 知识点难度 {d} 不在 1-10 范围内')
            kp_list.append({
                'kp_no': int(kp['kp_no']),
                'kp_content': str(kp.get('kp_content', '')).strip(),
                'difficulty': d,
                'reference': str(kp.get('reference', '')).strip(),
            })
        result.append({'task_no': task_no, 'knowledge_points': kp_list})

    return {
        'scenario_no': scenario_no,
        'tasks': result
    }





