# services/specialty_service.py
import logging
from io import BytesIO
from openpyxl import load_workbook

from gylmodules import global_config
from gylmodules.a_special.parsers import parse_scenarios, parse_knowledge
from gylmodules.utils.db_utils_new import DbUtil, DbError

logger = logging.getLogger(__name__)

_DB_KW = dict(
    host=global_config.DB_HOST,
    user=global_config.DB_USERNAME,
    password=global_config.DB_PASSWORD,
    database=global_config.DB_DATABASE_GYL,
    port=getattr(global_config, 'DB_PORT', 3306),
)


def _db():
    return DbUtil(**_DB_KW)


# ============================================================
#  专业方向 / 诊断查询
# ============================================================

def list_directions(direction_type: int):
    with _db() as db:
        return list(db.query_all("""
            SELECT id, direction_type, direction_name, sort_no
            FROM kszsk_specialty_direction
            WHERE direction_type = %s AND status = 1
            ORDER BY sort_no, id
        """, (direction_type,)))


def list_diagnoses(direction_id: int, keyword: str = '', page: int = 1, page_size: int = 50,
                   room_name: str = '', op_level: int = None):
    offset = (page - 1) * page_size
    where_sql = "WHERE direction_id = %s AND status = 1"
    params = [direction_id]

    if keyword:
        where_sql += " AND (diag_code LIKE %s OR diag_name LIKE %s)"
        like = f'%{keyword}%'
        params += [like, like]

    if room_name:
        where_sql += " AND room_name = %s"
        params.append(room_name)

    if op_level:
        where_sql += " AND op_level = %s"
        params.append(op_level)

    with _db() as db:
        count_sql = f"SELECT COUNT(1) AS total FROM kszsk_specialty_diagnosis {where_sql}"
        count_row = db.query_one(count_sql, tuple(params))
        total = count_row['total'] if count_row else 0

        if total == 0:
            return {'total': 0, 'list': []}

        # 返回时带上新增的两个字段
        data_sql = f"""
            SELECT id, diag_code, diag_name, patient_count, stat_year, sort_no, is_completed, room_name, op_level
            FROM kszsk_specialty_diagnosis
            {where_sql}
            ORDER BY patient_count DESC, sort_no, id
            LIMIT %s OFFSET %s
        """
        data_params = tuple(params + [page_size, offset])
        rows = db.query_all(data_sql, data_params)

        return {'total': total, 'list': list(rows)}


# ============================================================
#  诊断新增 / 编辑
# ============================================================

def save_diagnosis(payload: dict):
    diag_id = payload.get('id')
    if diag_id:
        sql = """
            UPDATE kszsk_specialty_diagnosis
            SET diag_code=%s, diag_name=%s, patient_count=%s,
                stat_year=%s, sort_no=%s
            WHERE id=%s
        """
        args = (
            payload['diag_code'], payload['diag_name'],
            payload.get('patient_count', 0), payload.get('stat_year'),
            payload.get('sort_no', 0), diag_id,
        )
    else:
        sql = """
            INSERT INTO kszsk_specialty_diagnosis
                (direction_id, diag_code, diag_name, patient_count, stat_year, sort_no)
            VALUES (%s, %s, %s, %s, %s, %s)
        """
        args = (
            payload['direction_id'], payload['diag_code'], payload['diag_name'],
            payload.get('patient_count', 0), payload.get('stat_year'),
            payload.get('sort_no', 0),
        )

    with _db() as db:
        last_id = db.execute(sql, args, need_commit=True)
        if last_id == -1:
            raise DbError('保存诊断失败')
        return {'id': diag_id or last_id}


# ============================================================
#  删除诊断及其整棵子树（事务）
# ============================================================

def delete_diagnosis_tree(diagnosis_id: int):
    """
    无物理外键，事务内手工级联删除：
    知识点 → 任务 → 场景 → 诊断
    """
    with _db() as db:
        with db.transaction():
            r1 = db.execute("""
                DELETE kp FROM kszsk_nursing_knowledge_point kp
                INNER JOIN kszsk_nursing_task t ON kp.task_id = t.id
                INNER JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id
                WHERE s.diagnosis_id = %s
            """, (diagnosis_id,), need_commit=True)
            if r1 == -1:
                raise DbError('删除知识点失败')

            r2 = db.execute("""
                DELETE t FROM kszsk_nursing_task t
                INNER JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id
                WHERE s.diagnosis_id = %s
            """, (diagnosis_id,), need_commit=True)
            if r2 == -1:
                raise DbError('删除护理任务失败')

            r3 = db.execute(
                "DELETE FROM kszsk_nursing_scenario WHERE diagnosis_id = %s",
                (diagnosis_id,), need_commit=True,
            )
            if r3 == -1:
                raise DbError('删除护理场景失败')

            r4 = db.execute(
                "DELETE FROM kszsk_specialty_diagnosis WHERE id = %s",
                (diagnosis_id,), need_commit=True,
            )
            if r4 == -1:
                raise DbError('删除诊断失败')

    return {}


# ============================================================
#  Excel 导入
# ============================================================

_HEADER_ALIASES = {
    '专业':     ['专业', '专业方向'],
    '诊断编码': ['诊断编码', '编码'],
    '诊断':     ['诊断', '诊断名称'],
    '患者数':   ['患者数', '人数', '病患数'],
    '统计年度': ['统计年度', '年度', '年份'],  # 设为可选，如果没有则存 NULL
}


def _parse_excel_rows(file_bytes: bytes):
    wb = load_workbook(filename=BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.active

    rows_iter = ws.iter_rows(values_only=True)
    try:
        first_row = next(rows_iter)
    except StopIteration:
        raise ValueError('Excel 文件为空')

    header = [str(c).strip() if c is not None else '' for c in first_row]

    # 识别表头列号
    col_map = {}
    for key, aliases in _HEADER_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases:
                col_map[key] = i
                break

    # 必须包含的列
    required_cols = {'专业', '诊断编码', '诊断'}
    if not required_cols <= col_map.keys():
        raise ValueError('Excel 表头缺少必填列：专业 / 诊断编码 / 诊断')

    # 把剩余的行转成 list，以便判断总行数
    return list(rows_iter), col_map


def import_excel(direction_type: int, file_bytes: bytes, mode: str = 'upsert'):
    """
    mode: upsert=覆盖；insert=仅新增（已存在跳过）
    """
    rows, col_map = _parse_excel_rows(file_bytes)

    def _get(row, key):
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return None
        v = row[idx]
        return str(v).strip() if v is not None else None

    # ---- 阶段1：预加载并自动补充专业方向 ----
    with _db() as db:
        # 查出当前类型下已有的方向
        dir_rows = db.query_all("""
            SELECT id, direction_name FROM kszsk_specialty_direction
            WHERE direction_type=%s AND status=1
        """, (direction_type,))
        dir_map = {r['direction_name']: r['id'] for r in dir_rows}

        # 扫描 Excel 中出现的所有专业名称
        all_dir_names = set()
        for row in rows:
            if row:
                dn = _get(row, '专业')
                if dn:
                    all_dir_names.add(dn)

        # 找出缺失的并自动新建
        missing_dirs = [d for d in all_dir_names if d not in dir_map]
        if missing_dirs:
            with db.transaction():
                for dname in missing_dirs:
                    db.execute("""
                        INSERT INTO kszsk_specialty_direction (direction_type, direction_name, sort_no)
                        VALUES (%s, %s, 0)
                    """, (direction_type, dname), need_commit=True)
            # 重新加载映射
            dir_rows = db.query_all("""
                SELECT id, direction_name FROM kszsk_specialty_direction
                WHERE direction_type=%s AND status=1
            """, (direction_type,))
            dir_map = {r['direction_name']: r['id'] for r in dir_rows}

    # ---- 阶段2：逐行校验 ----
    parsed_rows, errors = [], []
    for row_idx, row in enumerate(rows, start=2):
        # 跳过全空行
        if not row or all(v is None or str(v).strip() == '' for v in row):
            continue

        dir_name = _get(row, '专业')
        code = _get(row, '诊断编码')
        name = _get(row, '诊断')

        if not dir_name or not code or not name:
            errors.append({'row': row_idx, 'col': 'A/B/C', 'msg': '专业、诊断编码、诊断不能为空'})
            continue

        direction_id = dir_map.get(dir_name)
        if not direction_id:
            # 理论上不会走到这里，因为上面自动创建了
            errors.append({'row': row_idx, 'col': 'A', 'msg': f'专业「{dir_name}」处理失败'})
            continue

        raw_cnt = _get(row, '患者数')
        try:
            patient_count = int(float(raw_cnt)) if raw_cnt else 0
        except Exception:
            errors.append({'row': row_idx, 'col': 'D', 'msg': f'患者数「{raw_cnt}」不是有效数字'})
            continue

        raw_year = _get(row, '统计年度')
        stat_year = None
        if raw_year:
            try:
                stat_year = int(float(raw_year))
            except Exception:
                errors.append({'row': row_idx, 'col': 'E', 'msg': f'统计年度「{raw_year}」不是有效年份'})
                continue

        parsed_rows.append({
            'row': row_idx, 'direction_id': direction_id,
            'diag_code': code, 'diag_name': name,
            'patient_count': patient_count, 'stat_year': stat_year,
        })

    total = len(rows)

    # 【核心优化】防止返回海量错误导致前端/网络崩溃
    if errors:
        return {
            'total': total,
            'success': 0,
            'skipped': 0,
            'errors': errors[:100],  # 只返回前 100 条
            'error_count': len(errors),  # 告知真实错误总数
            'rolled_back': False,
        }

    if not parsed_rows:
        raise ValueError('Excel 中没有解析到任何有效数据（或全是空行）')

    # ---- 阶段3：事务写入 ----
    success, skipped = 0, 0
    try:
        with _db() as db:
            with db.transaction():
                # 分批处理提升性能（2万条数据不能一条一条查，太慢了）
                # 这里为了代码简单，依旧保留循环，但在生产环境建议改成批量 IN 查询
                for r in parsed_rows:
                    exist = db.query_one("""
                        SELECT id FROM kszsk_specialty_diagnosis
                        WHERE direction_id=%s AND diag_code=%s
                    """, (r['direction_id'], r['diag_code']))
                    if exist:
                        if mode == 'insert':
                            skipped += 1
                            continue
                        ok = db.execute("""
                            UPDATE kszsk_specialty_diagnosis
                            SET diag_name=%s, patient_count=%s, stat_year=%s
                            WHERE id=%s
                        """, (r['diag_name'], r['patient_count'],
                              r['stat_year'], exist['id']), need_commit=True)
                        if ok == -1:
                            raise DbError(f"第 {r['row']} 行更新失败")
                    else:
                        ok = db.execute("""
                            INSERT INTO kszsk_specialty_diagnosis
                                (direction_id, diag_code, diag_name, patient_count, stat_year)
                            VALUES (%s, %s, %s, %s, %s)
                        """, (r['direction_id'], r['diag_code'],
                              r['diag_name'], r['patient_count'], r['stat_year']),
                                        need_commit=True)
                        if ok == -1:
                            raise DbError(f"第 {r['row']} 行插入失败")
                    success += 1
        return {'total': total, 'success': success, 'skipped': skipped,
                'errors': [], 'error_count': 0, 'rolled_back': False}
    except Exception as e:
        logger.exception("Excel 导入失败")
        return {
            'total': total, 'success': 0, 'skipped': 0,
            'errors': [{'row': '-', 'col': '-', 'msg': str(e)}],
            'error_count': 1, 'rolled_back': True,
        }


# ============================================================
#  需求一：覆盖写回（场景 + 任务）
# ============================================================

def overwrite_scenarios(diagnosis_id: int, raw_text: str):
    scenarios = parse_scenarios(raw_text)   # 先解析，失败就不动数据库

    scenario_count, task_count = 0, 0
    with _db() as db:
        # 【优化】将状态更新移入事务内
        with db.transaction():
            # 1. 级联删旧
            r = db.execute("""
                DELETE kp FROM kszsk_nursing_knowledge_point kp
                INNER JOIN kszsk_nursing_task t ON kp.task_id = t.id
                INNER JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id
                WHERE s.diagnosis_id = %s
            """, (diagnosis_id,), need_commit=True)
            if r == -1:
                raise DbError('清理旧知识点失败')

            r = db.execute("""
                DELETE t FROM kszsk_nursing_task t
                INNER JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id
                WHERE s.diagnosis_id = %s
            """, (diagnosis_id,), need_commit=True)
            if r == -1:
                raise DbError('清理旧任务失败')

            r = db.execute(
                "DELETE FROM kszsk_nursing_scenario WHERE diagnosis_id = %s",
                (diagnosis_id,), need_commit=True,
            )
            if r == -1:
                raise DbError('清理旧场景失败')

            # 2. 插入新数据
            for sc in scenarios:
                sid = db.execute("""
                    INSERT INTO kszsk_nursing_scenario
                        (diagnosis_id, scenario_no, scenario_title, scenario_desc, sort_no)
                    VALUES (%s, %s, %s, %s, %s)
                """, (diagnosis_id, sc['scenario_no'], sc['scenario'],
                      sc['scenario_desc'], sc['scenario_no']), need_commit=True)
                if sid == -1:
                    raise DbError(f"插入场景 {sc['scenario_no']} 失败")
                scenario_count += 1

                for tk in sc['tasks']:
                    tid = db.execute("""
                        INSERT INTO kszsk_nursing_task
                            (scenario_id, task_no, task_name, task_desc, sort_no)
                        VALUES (%s, %s, %s, %s, %s)
                    """, (sid, tk['task_no'], tk['task'], tk['task_desc'],
                          tk['task_no']), need_commit=True)
                    if tid == -1:
                        raise DbError(f"插入任务 {sc['scenario_no']}-{tk['task_no']} 失败")
                    task_count += 1

            # 3. 更新状态 (放入事务内)
            is_completed = update_diagnosis_completion_status(diagnosis_id, db)

    return {'scenarios': scenario_count, 'tasks': task_count, 'is_completed': is_completed}


# ============================================================
#  查询：诊断下的场景 + 任务（供前端步骤 2 使用）
# ============================================================


def list_scenarios(diagnosis_id: int):
    with _db() as db:
        # LEFT JOIN 知识点表，统计每个任务的知识点数
        rows = list(db.query_all("""
            SELECT s.id           AS scenario_id,
                   s.scenario_no,
                   s.scenario_title AS scenario,
                   s.scenario_desc,
                   t.id           AS task_id,
                   t.task_no,
                   t.task_name    AS task,
                   t.task_desc,
                   COUNT(kp.id)   AS kp_count
            FROM kszsk_nursing_scenario s
            LEFT JOIN kszsk_nursing_task t ON t.scenario_id = s.id
            LEFT JOIN kszsk_nursing_knowledge_point kp ON kp.task_id = t.id
            WHERE s.diagnosis_id = %s AND s.status = 1
            GROUP BY s.id, t.id
            ORDER BY s.scenario_no, t.task_no
        """, (diagnosis_id,)))

    # 组装成嵌套结构
    scenario_map = {}
    for r in rows:
        sid = r['scenario_id']
        if sid not in scenario_map:
            scenario_map[sid] = {
                'id': sid,
                'scenario_no': r['scenario_no'],
                'scenario': r['scenario'],
                'scenario_desc': r['scenario_desc'],
                'tasks': [],
                'total_kp': 0,
                'has_kp': False  # 标记该场景是否已经生成过知识点
            }
        if r['task_id']:
            scenario_map[sid]['tasks'].append({
                'id': r['task_id'],
                'task_no': r['task_no'],
                'task': r['task'],
                'task_desc': r['task_desc'],
                'kp_count': r['kp_count']
            })
            scenario_map[sid]['total_kp'] += r['kp_count']

    # 只要有任意一个任务包含知识点，就认为整个场景处理过
    for sc in scenario_map.values():
        if sc['total_kp'] > 0:
            sc['has_kp'] = True

    return list(scenario_map.values())



# ============================================================
#  需求二：按场景覆盖该场景下所有任务的知识点
# ============================================================


def overwrite_knowledge(scenario_id: int, raw_text: str):
    parsed = parse_knowledge(raw_text)
    tasks_data = parsed['tasks']

    with _db() as db:
        # 1. 查出当前真实场景的编号和所属诊断ID (修复了漏查 diagnosis_id 的问题)
        sc_row = db.query_one("SELECT diagnosis_id, scenario_no FROM kszsk_nursing_scenario WHERE id = %s", (scenario_id,))
        if not sc_row:
            raise ValueError('场景不存在')
        diagnosis_id = sc_row['diagnosis_id']
        db_scenario_no = sc_row['scenario_no']

        # 2. 【防呆强校验】比对场景编号
        returned_no = parsed.get('scenario_no')
        if returned_no is not None and int(returned_no) != int(db_scenario_no):
            raise ValueError(f"数据错位拦截！当前操作的是【场景 {db_scenario_no}】，但提交的内容属于【场景 {returned_no}】。请检查是否粘贴错了窗口！")

        # 3. 校验任务编号
        task_rows = db.query_all(
            "SELECT id, task_no FROM kszsk_nursing_task WHERE scenario_id = %s",
            (scenario_id,),
        )
        task_map = {r['task_no']: r['id'] for r in task_rows}
        if not task_map:
            raise ValueError('该场景下还没有护理任务，请先完成需求一的回写')

        for item in tasks_data:
            if item['task_no'] not in task_map:
                raise ValueError(f"任务编号 {item['task_no']} 在该场景中不存在")

        kp_count = 0
        with db.transaction():
            # 删旧 (修复了表名漏写 kszsk_ 的问题)
            r = db.execute("""
                DELETE kp FROM kszsk_nursing_knowledge_point kp
                INNER JOIN kszsk_nursing_task t ON kp.task_id = t.id
                WHERE t.scenario_id = %s
            """, (scenario_id,), need_commit=True)
            if r == -1:
                raise DbError('清理旧知识点失败')

            # 插入
            for item in tasks_data:
                task_id = task_map[item['task_no']]
                for kp in item['knowledge_points']:
                    ok = db.execute("""
                        INSERT INTO kszsk_nursing_knowledge_point
                            (task_id, kp_no, kp_content, difficulty, reference_text, sort_no)
                        VALUES (%s, %s, %s, %s, %s, %s)
                    """, (task_id, kp['kp_no'], kp['kp_content'],
                          kp['difficulty'], kp['reference'], kp['kp_no']),
                        need_commit=True)
                    if ok == -1:
                        raise DbError(f"插入知识点 {item['task_no']}-{kp['kp_no']} 失败")
                    kp_count += 1

            # 插入完成后，在事务内更新状态
            is_completed = update_diagnosis_completion_status(diagnosis_id, db)

    return {'tasks': len(tasks_data), 'knowledge_points': kp_count, 'is_completed': is_completed}


def update_diagnosis_completion_status(diagnosis_id: int, db):
    """
    检查并更新诊断的完成状态。
    规则：诊断下有场景、有任务，且【所有任务】都至少有一个知识点。
    """
    sql = """
        SELECT 
            (SELECT COUNT(1) FROM kszsk_nursing_scenario WHERE diagnosis_id = %s) AS sc_cnt,
            (SELECT COUNT(1) FROM kszsk_nursing_task t 
             JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id 
             WHERE s.diagnosis_id = %s) AS task_cnt,
            (SELECT COUNT(1) FROM kszsk_nursing_task t 
             JOIN kszsk_nursing_scenario s ON t.scenario_id = s.id 
             WHERE s.diagnosis_id = %s 
             AND NOT EXISTS (SELECT 1 FROM kszsk_nursing_knowledge_point kp WHERE kp.task_id = t.id)) AS empty_task_cnt
    """
    row = db.query_one(sql, (diagnosis_id, diagnosis_id, diagnosis_id))

    is_completed = 0
    if row and row['sc_cnt'] > 0 and row['task_cnt'] > 0 and row['empty_task_cnt'] == 0:
        is_completed = 1

    # 注意：在事务内执行时，因为 _in_tx=True，这里的 need_commit=True 不会立即提交，而是等到外层 transaction 统一提交
    db.execute(
        "UPDATE kszsk_specialty_diagnosis SET is_completed = %s WHERE id = %s AND is_completed != %s",
        (is_completed, diagnosis_id, is_completed),
        need_commit=True
    )
    return is_completed


def list_knowledge_by_scenario(scenario_id: int):
    """
    查询某场景下所有任务的知识点详情
    """
    sql = """
        SELECT 
            t.task_no,
            k.kp_no, 
            k.kp_content, 
            k.difficulty, 
            k.reference_text
        FROM kszsk_nursing_knowledge_point k
        INNER JOIN kszsk_nursing_task t ON k.task_id = t.id
        WHERE t.scenario_id = %s
        ORDER BY t.task_no, k.kp_no
    """
    with _db() as db:
        rows = db.query_all(sql, (scenario_id,))

    # 组装成按 task_no 分组的字典
    result = {}
    for r in rows:
        t_no = r['task_no']
        if t_no not in result:
            result[t_no] = []
        result[t_no].append({
            'kp_no': r['kp_no'],
            'kp_content': r['kp_content'],
            'difficulty': float(r['difficulty']),
            'reference': r['reference_text']
        })
    return result


def get_surgery_filters(direction_id: int):
    with _db() as db:
        rooms = db.query_all("""
            SELECT DISTINCT room_name 
            FROM kszsk_specialty_diagnosis 
            WHERE direction_id = %s AND room_name IS NOT NULL AND room_name != ''
        """, (direction_id,))
        levels = db.query_all("""
            SELECT DISTINCT op_level 
            FROM kszsk_specialty_diagnosis 
            WHERE direction_id = %s AND op_level IS NOT NULL 
            ORDER BY op_level
        """, (direction_id,))

        return {
            'rooms': [r['room_name'] for r in rooms],
            'levels': [l['op_level'] for l in levels]
        }










