import json
import logging
from datetime import datetime, timedelta

import redis
from dateutil.relativedelta import relativedelta

from gylmodules import global_config, global_tools
from gylmodules.composite_appointment.appt_config import APPT_PROJECTS_KEY
from gylmodules.composite_appointment import ca_server
from gylmodules.utils.db_utils_new import DbUtil

from collections import defaultdict
from itertools import groupby

pool = redis.ConnectionPool(host=global_config.REDIS_HOST, port=global_config.REDIS_PORT,
                            db=global_config.REDIS_DB, decode_responses=True, protocol=2)

logger = logging.getLogger(__name__)


def data_list(query_by, online: int = 0):
    """
    查询数据列表
    :param query_by:
    :param online:
    :return:
    """
    if query_by == 'doctor':
        sql = 'select * from nsyy_gyl.appt_doctor' if online == 0 \
            else 'select * from nsyy_gyl.appt_doctor where his_status = 1'
    elif query_by == 'room':
        sql = 'select * from nsyy_gyl.appt_room'
    elif query_by == 'project':
        sql = 'select * from nsyy_gyl.appt_project where proj_type = 1'
    else:
        raise Exception('查询数据类型未知')
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        data = db.query_all(sql)

    return data


def query_doc_bynum_or_name(key):
    """
    住院挂号时，需要根据员工号或者医生姓名查询医生信息，这种方式查询出来的医生可直接挂号
    :param key:
    :return:
    """
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        query_sql = f"""select d.* from nsyy_gyl.appt_doctor d join nsyy_gyl.appt_schedules_doctor sd on d.id = sd.did 
                        where (d.name like '%{key}%' or d.emp_nub = '{key}') and d.his_status = 1 
                        and sd.shift_date = '{str(datetime.now().date())}' and sd.status = 1 """
        docl = db.query_all(query_sql)

    return docl


def get_schedule(start_date, end_date, query_by, pid, rid: int = 45):
    """
    查询排班列表（医生维度）
    :param start_date:
    :param end_date:
    :param query_by:
    :param pid:
    :param rid:
    :return:
    """
    if not rid:
        rid = 0
    if query_by == 'doctor':
        if pid:
            query_sql = f"""SELECT s.dsid, s.did, s.shift_date, s.shift_type, s.status, d.his_name 
                        FROM nsyy_gyl.appt_schedules_doctor s JOIN nsyy_gyl.appt_doctor d ON s.did = d.id 
                        WHERE s.shift_date BETWEEN '{start_date}' AND '{end_date}' and s.did in 
                        (select DISTINCT did from nsyy_gyl.appt_schedules where shift_date 
                        BETWEEN '{start_date}' AND '{end_date}' and pid = {int(pid)} )
                        ORDER BY d.his_name, s.shift_date"""
        else:
            query_sql = f"""SELECT s.dsid, s.did, s.shift_date, s.shift_type, s.status,
                             d.his_name FROM nsyy_gyl.appt_schedules_doctor s
                            JOIN nsyy_gyl.appt_doctor d ON s.did = d.id WHERE s.shift_date 
                            BETWEEN '{start_date}' AND '{end_date}' ORDER BY d.his_name, s.shift_date """
    else:
        pid_condition = f"AND s.pid = {int(pid)}" if pid else ""
        rid_condition = '' if rid == 0 else f" AND s.rid = {rid}"
        query_sql = f"""SELECT s.sid, s.shift_date, s.shift_type, s.rid, r.no, s.pid, p.proj_name, 
                    s.did, d.dept_name, d.name, d.his_name, d.career, s.status FROM nsyy_gyl.appt_schedules s
                    JOIN nsyy_gyl.appt_room r ON s.rid = r.id JOIN nsyy_gyl.appt_project p ON s.pid = p.id
                    JOIN nsyy_gyl.appt_doctor d ON s.did = d.id WHERE s.shift_date BETWEEN '{start_date}' 
                    AND '{end_date}' {pid_condition} {rid_condition} ORDER BY r.no, s.shift_date"""

    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        result = db.query_all(query_sql)

    group_by = 'his_name' if query_by == 'doctor' else 'no'
    ret_data = []
    # 按照医生进行分组
    for key, group in groupby(result, key=lambda x: x[group_by]):
        ret_data.append({"name": key, "list": list(group)})
    return ret_data


def copy_schedule(source_date, target_date, pid, did, rid, copy_by: str = 'doctor',
                  fill_missing: bool = False):
    """
    复制排班，支持按周复制、按月复制。
    copy_schedule('2024-03-04', '2024-03-11')
    copy_schedule('2024-03', '2024-04')

    :param source_date: 源周期，'YYYY-MM-DD'（周）或 'YYYY-MM'（月）
    :param target_date: 目标周期，格式与 source_date 一致
    :param pid: 项目过滤（仅按诊室复制有效）
    :param did: 医生过滤
    :param rid: 诊室过滤（仅按诊室复制有效）
    :param copy_by: 'doctor' 按医生复制，其他值按诊室复制
    :param fill_missing: True=幂等补缺，仅插入目标周期缺失的排班，不因目标已有记录而报错
    :return: 实际写入条数
    """
    if len(source_date) != len(target_date):
        raise Exception("日期格式不正确", source_date, target_date)

    is_month = len(source_date) == 7
    is_week = len(source_date) == 10
    if not (is_month or is_week):
        raise Exception("日期格式不正确", source_date, target_date)

    try:
        if is_month:
            source_start = datetime.strptime(source_date, "%Y-%m").date()
            target_start = datetime.strptime(target_date, "%Y-%m").date()
            source_end = source_start + relativedelta(months=1) - timedelta(days=1)
            target_end = target_start + relativedelta(months=1)
            diff = (target_start.year - source_start.year) * 12 + (target_start.month - source_start.month)
            delta = relativedelta(months=diff)
        else:
            source_start = datetime.strptime(source_date, "%Y-%m-%d").date()
            target_start = datetime.strptime(target_date, "%Y-%m-%d").date()
            source_end = source_start + timedelta(days=6)
            target_end = target_start + timedelta(days=7)
            diff = (target_start - source_start).days
            delta = timedelta(days=diff)

        target_range_sql = f"shift_date >= '{target_start}' AND shift_date < '{target_end}'"

        by_doctor = copy_by == 'doctor'
        # 统一使用别名 s：医生表不含 rid/pid，避免手动复制时拼出无效列
        condition_sql = ""
        if did:
            condition_sql += f" AND s.did = {int(did)}"
        if not by_doctor:
            if rid:
                condition_sql += f" AND s.rid = {int(rid)}"
            if pid:
                condition_sql += f" AND s.pid = {int(pid)}"

        table_name = "nsyy_gyl.appt_schedules_doctor" if by_doctor else "nsyy_gyl.appt_schedules"

        with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                    global_config.DB_DATABASE_GYL) as db:
            # 严格模式：目标周期已有排班则拒绝，避免覆盖人工调整
            if not fill_missing:
                check_sql = f"SELECT 1 FROM {table_name} s WHERE {target_range_sql} {condition_sql} LIMIT 1"
                if db.query_all(check_sql, strict=True):
                    raise Exception("目标日期已有排班记录，请先删除")

            # 源排班：单表查询，不再跨表 LEFT JOIN（JOIN 会按历史排班行数放大结果集）
            if by_doctor:
                source_sql = f"""SELECT s.did, s.shift_date, s.shift_type, s.status
                                 FROM {table_name} s
                                 WHERE s.shift_date BETWEEN '{source_start}' AND '{source_end}' {condition_sql}"""
            else:
                source_sql = f"""SELECT s.did, s.rid, s.pid, s.shift_date, s.shift_type, s.status
                                 FROM {table_name} s
                                 WHERE s.shift_date BETWEEN '{source_start}' AND '{source_end}' {condition_sql}"""
            # strict=True：查询失败抛 DbError，避免把"查询失败"误当成"源周期无排班"
            source_schedules = db.query_all(source_sql, strict=True)
            if not source_schedules:
                logger.warning("复制排班：源周期无排班 %s ~ %s, copy_by=%s", source_start, source_end, copy_by)
                return 0

            # 补缺模式：读取目标周期已存在的键，只插入缺失部分
            existing_keys = set()
            if fill_missing:
                if by_doctor:
                    exist_sql = f"""SELECT s.did, s.shift_date, s.shift_type FROM {table_name} s
                                    WHERE {target_range_sql} {condition_sql}"""
                else:
                    exist_sql = f"""SELECT s.rid, s.shift_date, s.shift_type FROM {table_name} s
                                    WHERE {target_range_sql} {condition_sql}"""
                # strict=True：补缺判断依赖此结果，查询失败必须中断，否则会重复写入并空转自增
                existing = db.query_all(exist_sql, strict=True)
                existing_keys = {(r['did'] if by_doctor else r['rid'], r['shift_date'], r['shift_type'])
                                 for r in existing}

            new_schedules, seen = [], set()
            for s in source_schedules:
                new_date = s['shift_date'] + delta
                key = (s['did'] if by_doctor else s['rid'], new_date, s['shift_type'])
                if key in existing_keys or key in seen:
                    continue
                seen.add(key)
                if by_doctor:
                    new_schedules.append((s['did'], new_date, s['shift_type'], s['status']))
                else:
                    new_schedules.append((s['did'], s['rid'], s['pid'], new_date,
                                          s['shift_type'], s['status']))

            if not new_schedules:
                logger.info("复制排班：目标周期已完整 %s ~ %s, copy_by=%s", target_start, target_end, copy_by)
                return 0

            if by_doctor:
                insert_sql = """INSERT IGNORE INTO nsyy_gyl.appt_schedules_doctor
                                (did, shift_date, shift_type, status) VALUES (%s, %s, %s, %s)"""
            else:
                insert_sql = """INSERT IGNORE INTO nsyy_gyl.appt_schedules
                                (did, rid, pid, shift_date, shift_type, status) VALUES (%s, %s, %s, %s, %s, %s)"""
            result = db.execute_many(insert_sql, new_schedules, need_commit=True)
            if result == -1:
                raise Exception("写入排班失败")
            logger.info("复制排班完成 copy_by=%s, 源=%s~%s, 目标=%s~%s, 写入 %d 条",
                        copy_by, source_start, source_end, target_start, target_end, len(new_schedules))
            return len(new_schedules)
    except Exception as e:
        raise e


def create_schedule(did, rid, pid, shift_date, shift_type):
    """
    新增排班记录
    :param did:
    :param rid:
    :param pid:
    :param shift_date:
    :param shift_type:
    :return:
    """
    try:
        with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                    global_config.DB_DATABASE_GYL) as db:
            # 检查诊室占用
            query_sql = f"""SELECT 1 FROM nsyy_gyl.appt_schedules WHERE rid = {int(rid)} 
                            AND shift_date = '{shift_date}' AND shift_type = {int(shift_type)}"""
            if db.query_all(query_sql):
                raise Exception("该诊室此时段已被占用, 请在排班记录中进行更新")

            # 插入记录
            insert_sql = f"""INSERT INTO nsyy_gyl.appt_schedules (did, rid, pid, shift_date, shift_type)
                             VALUES ({int(did)}, {int(rid)}, {int(pid)}, '{shift_date}', {int(shift_type)})"""
            db.execute(insert_sql, need_commit=True)
    except Exception as e:
        raise Exception('新增排班记录异常', e)


def create_doctor_schedule(did, start_date, end_date):
    """
    新增医生排班记录
    :param did:
    :param start_date:
    :param end_date:
    :return:
    """
    try:
        # 将字符串转换为datetime对象
        start = datetime.strptime(start_date, '%Y-%m-%d')
        end = datetime.strptime(end_date, '%Y-%m-%d')

        doc_s_data = []
        current_date = start
        while current_date <= end:
            doc_s_data.append((int(did), current_date.strftime('%Y-%m-%d'), 1, 1))
            doc_s_data.append((int(did), current_date.strftime('%Y-%m-%d'), 2, 1))
            # 增加一天
            current_date += timedelta(days=1)

        # 只插入缺失记录：ON DUPLICATE KEY UPDATE 在重复键上仍会消耗自增值，
        # 用「先查已存在键」的方式避免自增空转（与 copy_schedule 补缺模式一致）
        with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                    global_config.DB_DATABASE_GYL) as db:
            exist = db.query_all(f"""
                SELECT shift_date, shift_type FROM nsyy_gyl.appt_schedules_doctor
                WHERE did = {int(did)} AND shift_date BETWEEN '{start_date}' AND '{end_date}'
            """, strict=True)
            # DB 返回 date 对象，需转成字符串再与 doc_s_data 的字符串日期比对
            existing_keys = {(r['shift_date'].strftime('%Y-%m-%d'), r['shift_type']) for r in exist}
            missing = [row for row in doc_s_data if (row[1], row[2]) not in existing_keys]

            if not missing:
                logger.info("新增医生排班：区间内已全部存在，跳过 did=%s %s~%s", did, start_date, end_date)
                return

            insert_sql = """INSERT INTO nsyy_gyl.appt_schedules_doctor
                            (did, shift_date, shift_type, status) VALUES (%s, %s, %s, %s)"""
            result = db.execute_many(insert_sql, missing, need_commit=True)
            if result == -1:
                raise Exception("新增医生排班写入失败")
    except Exception as e:
        raise Exception('新增医生排班记录异常', e)


def update_schedule(sid, new_rid, new_did, new_pid):
    """
    更新排班记录
    :param sid:
    :param new_rid:
    :param new_did:
    :param new_pid:
    :return:
    """
    try:
        with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                    global_config.DB_DATABASE_GYL) as db:

            # 获取原记录信息
            query_sql = f"""SELECT * FROM nsyy_gyl.appt_schedules WHERE sid = {int(sid)}"""
            original = db.query_one(query_sql)
            if not original:
                raise Exception("排班记录不存在")

            # 如果修改的是当天的排班，医生修改时校验医生是否有排班权限
            if original.get('shift_date').strftime("%Y-%m-%d") == datetime.now().strftime("%Y-%m-%d") \
                    and int(new_did) != int(original.get('did')):
                q_sql = f"""select d.id from nsyy_gyl.appt_doctor d join nsyy_gyl.appt_schedules_doctor ds on ds.did = d.id 
                             where d.id = {new_did} and d.his_status = 1 and ds.status = 1 
                             and ds.shift_date = '{datetime.now().strftime("%Y-%m-%d")}' """
                allow_scheduling = db.query_all(q_sql)
                if not allow_scheduling:
                    raise Exception("该医生今天没有排班权限")

            # 检查新时间冲突, 仅当修改房间的时候需要检查冲突
            if new_rid:
                shift_date = original.get('shift_date').strftime("%Y-%m-%d")
                query_sql = f"""SELECT 1 FROM nsyy_gyl.appt_schedules WHERE rid = {int(new_rid)} 
                AND shift_date = '{shift_date}' AND shift_type = {original.get('shift_type')} AND sid != {sid}"""
                if db.query_all(query_sql):
                    raise Exception("新时段已被占用, 如需修改请更新排班记录")

            # 更新记录
            update_sql = f"""UPDATE nsyy_gyl.appt_schedules SET rid = {int(new_rid)}, did = {int(new_did)}, 
                             pid = {int(new_pid)} WHERE sid = {int(sid)}"""

            db.execute(update_sql, need_commit=True)

        ca_server.push_patient('', 'z' + str(new_rid))
        ca_server.push_patient('', 'y' + str(new_rid))

        pid_list = []
        if new_pid:
            pid_list.append(new_pid)
        if new_pid and new_pid != int(original.get('pid')):
            pid_list.append(original.get('pid'))
        global_tools.start_thread(update_cache_schedule, (pid_list,))
    except Exception as e:
        raise Exception('更新排班记录异常', e)


def update_doctor_schedule(dsid, new_status):
    """
    更新排班记录
    :param sid:
    :param new_status:
    :return:
    """
    try:
        with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                    global_config.DB_DATABASE_GYL) as db:
            # 更新记录
            update_sql = f"""UPDATE nsyy_gyl.appt_schedules_doctor SET status = {int(new_status)} 
            WHERE dsid = {int(dsid)}"""
            db.execute(update_sql, need_commit=True)

            query_sql = f"select pid from nsyy_gyl.appt_schedules where did in " \
                        f"(select did from nsyy_gyl.appt_schedules_doctor where dsid = {int(dsid)}) group by pid"
            pid_list = db.query_all(query_sql)

        if not pid_list:
            return

        pid_list = [p.get('pid') for p in pid_list]
        global_tools.start_thread(update_cache_schedule, (pid_list,))
    except Exception as e:
        raise Exception('更新医生排班记录异常', e)


def query_today_dept_for_appointment():
    """
    查询当天可预约的科室列表
    :return:
    """
    start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        query_sql = f"""SELECT distinct d.dept_id DeptID, d.dept_name DeptName, d.farther_dept_id FartherDeptID, 
        d.farther_dept_name FartherDeptName  FROM nsyy_gyl.appt_schedules s join nsyy_gyl.appt_schedules_doctor ds 
        on ds.did = s.did and ds.shift_date = s.shift_date and ds.shift_type = s.shift_type 
        join nsyy_gyl.appt_doctor d on s.did = d.id 
        WHERE s.shift_date = '{datetime.now().date()}' and d.his_status = 1 and ds.status = 1 """
        dept_list = db.query_all(query_sql)

    for d in dept_list:
        d['DeptID'] = str(d['DeptID'])

    return {
        "Count": len(dept_list),
        "ErrorMsg": "",
        "Intime": start_time,
        "Outtime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ResultCode": 0,
        "ReturnQty": len(dept_list),
        "TransCode": "4002",
        "List": {"Item": dept_list}
    }


def query_today_doctor_for_appointment(dept_id):
    """
    查询当天可预约的科室医生列表
    :param dept_id:
    :return:
    """
    condition_sql = f"and d.dept_id = {dept_id}" if dept_id else ""
    start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        query_sql = f"""SELECT d.*, s.shift_type FROM nsyy_gyl.appt_schedules s 
        join nsyy_gyl.appt_doctor d on s.did = d.id join nsyy_gyl.appt_schedules_doctor ds 
        on ds.did = s.did and ds.shift_date = s.shift_date and ds.shift_type = s.shift_type 
        WHERE s.shift_date = '{datetime.now().date()}' and d.his_status = 1 {condition_sql} and ds.status = 1"""
        doctor_list = db.query_all(query_sql)

    today_doc = []
    for doc in doctor_list:
        shift_type = doc.get('shift_type')
        today_doc.append({
            "RigsterType": "1",  # 1 普通 2 急诊 3 专科 4 专家
            "AsRowid": doc.get('appointment_id'),
            "EnSerNumList": "1",  # 含义待定
            "IsTime": "2",  # 含义待定
            "ShangXiaWBz": "0" if shift_type == 1 else "1",
            "BegTime": "08:00:00" if shift_type == 1 else "14:30:00",
            "EndTime": "12:00:00" if shift_type == 1 else "18:00:00",
            "HBTime": "上午" if shift_type == 1 else "下午",
            "DepID": doc.get('dept_id'),
            "DepName": doc.get('dept_name'),
            "FartherDepID": doc.get('farther_dept_id'),
            "FartherDepName": doc.get('farther_dept_name'),
            "MarkDesc": doc.get('his_name'),
            "MarkId": doc.get('no'),
            "Price": str(doc.get('fee')),
            "RegCount": 100,
            "SessionType": doc.get('career'),
            "Sex": doc.get('sex'),
            "UCount": doc.get('u_count'),
            "VisitID": doc.get('visit_id'),
            "shouFeiXmMc": doc.get('shoufei_xm')
        })

    return {
        "Count": len(today_doc),
        "ErrorMsg": "",
        "Intime": start_time,
        "Outtime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ResultCode": 0,
        "ReturnQty": len(today_doc),
        "TransCode": "4003",
        "List": {"Item": today_doc}
    }


def update_cache_schedule(pid_list):
    if not pid_list:
        return
    redis_client = redis.Redis(connection_pool=pool)
    for pid in pid_list:
        proj = json.loads(redis_client.hget(APPT_PROJECTS_KEY, str(pid)))
        ca_server.cache_proj_7day_schedule(proj)
    ca_server.cache_capacity()


def query_proj_info(proj_type: int):
    """
    查询科室信息 & 科室医生列表（合并查询，优化 Redis & 数据库性能）
    :param proj_type: 项目类型
    :return: 过滤后的项目信息（含医生）
    """
    data = []
    proj_list = []
    redis_client = redis.Redis(connection_pool=pool)
    proj_list = [json.loads(proj[1]) for proj in redis_client.hscan_iter(APPT_PROJECTS_KEY)]
    if not proj_list:
        return []

    # 获取所有项目 ID，批量查询医生数据
    project_ids = list(proj["id"] for proj in proj_list if int(proj["proj_type"]) == proj_type)
    ids_str = ",".join(map(str, project_ids))
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL) as db:
        docs = db.query_all(f"""
            SELECT d.*, s.pid FROM nsyy_gyl.appt_doctor d JOIN nsyy_gyl.appt_schedules s ON d.id = s.did
            WHERE s.pid IN ({ids_str}) AND d.his_status = 1 GROUP BY d.id, s.pid
        """)

    doctor_map = defaultdict(list)
    for row in docs:
        project_id = row["pid"]
        doctor_map[project_id].append(row)

    # 组织数据结构
    for proj in proj_list:
        if int(proj["proj_type"]) != proj_type:
            continue
        proj_id = proj["id"]
        proj["proj_doctors"] = doctor_map.get(proj_id, [])
        data.append(proj)

    return data
