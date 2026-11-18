import logging

from gylmodules import global_config
from gylmodules.utils.db_utils import DbUtil
from datetime import datetime

logger = logging.getLogger(__name__)


def patient_registration(json_data):
    """
    登记急救患者信息
    :param json_data:
    :return:
    """
    operater = json_data.pop('operater', '')
    operater_id = json_data.pop('operater_id', '')
    if not operater or operater not in ['admin', '屈元韦', '孙瑞莲', '张晓丽', '张璐']:
        logger.info(f"操作用户不存在! 登记急救患者信息仅允许调度人员操作 {json_data}")
        raise Exception("操作用户不存在! 急救登记仅允许调度人员操作")

    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)

    # 增强字段清洗逻辑
    datetime_fields = ['laidiansj', 'paichesj']
    for field in datetime_fields:
        if field in json_data:
            value = json_data.get(field, '')
            # 检查是否为有效日期时间
            if not value or value == '' or 'NaN' in str(value):
                json_data.pop(field)

    json_data['create_at'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 使用参数化查询防止SQL注入
    columns = ','.join(json_data.keys())
    placeholders = ','.join(['%s'] * len(json_data))
    insert_sql = f"INSERT INTO nsyy_gyl.phs_patient_registration ({columns}) VALUES ({placeholders})"

    try:
        last_rowid = db.execute(sql=insert_sql, args=tuple(json_data.values()), need_commit=True)
    except Exception as e:
        del db
        logger.error(f"执行SQL: {insert_sql}")
        logger.error(f"参数: {json_data.values()}")
        raise Exception(f"急诊患者登记失败: {str(e)}")

    if last_rowid == -1:
        del db
        raise Exception("急诊患者登记失败")
    del db

    # insert_sql = f"INSERT INTO nsyy_gyl.phs_patient_registration ({','.join(json_data.keys())}) " \
    #              f"VALUES {str(tuple(json_data.values()))}"
    # last_rowid = db.execute(sql=insert_sql, need_commit=True)
    # if last_rowid == -1:
    #     del db
    #     raise Exception("急诊患者登记失败 sql = ", insert_sql)
    # del db


def delete_patient_registration(register_id):
    """
    登记急救患者信息
    :param register_id:
    :return:
    """
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)
    db.execute(f"UPDATE nsyy_gyl.phs_patient_registration SET status = 0 WHERE "
               f"register_id = {register_id} ", need_commit=True)
    del db


def update_patient_info(json_data, register_id):
    """
    更新急救患者信息
    :param json_data: 需要更新的字段及值的字典
    :param register_id: 患者的唯一 ID
    :return:
    """
    if 'laidiansj' in json_data and not json_data.get('laidiansj'):
        json_data.pop('laidiansj')
    if 'paichesj' in json_data and not json_data.get('paichesj'):
        json_data.pop('paichesj')
    if 'liyuansj' in json_data and not json_data.get('liyuansj'):
        json_data.pop('liyuansj')
    if 'hushishangchesj' in json_data and not json_data.get('hushishangchesj'):
        json_data.pop('hushishangchesj')
    if 'daoyuansj' in json_data and not json_data.get('daoyuansj'):
        json_data.pop('daoyuansj')
    if 'create_at' in json_data and not json_data.get('create_at'):
        json_data.pop('create_at')
    if 'update_at' in json_data and not json_data.get('update_at'):
        json_data.pop('update_at')
    if 'zk_time' in json_data and not json_data.get('zk_time'):
        json_data.pop('zk_time')
    if 'xindianjianhu' in json_data and not json_data.get('xindianjianhu'):
        json_data.pop('xindianjianhu')
    if 'enter_hospital' in json_data and not json_data.get('enter_hospital'):
        json_data.pop('enter_hospital')

    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)

    # 生成 SET 部分的 SQL 语句
    set_clause = ', '.join([f"{key} = %s" for key in json_data.keys()])

    # 构造 SQL 语句
    update_sql = f"UPDATE nsyy_gyl.phs_patient_registration SET {set_clause} WHERE register_id = %s"
    params = tuple(json_data.values()) + (register_id,)
    db.execute(update_sql, params, need_commit=True)
    del db


def query_patient_info(register_id, record_id):
    """
    查询急救患者信息
    :param register_id: 患者的唯一 ID
    :param record_id: 病历详情
    :return:
    """
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)

    if record_id:
        query_sql = f"SELECT * FROM nsyy_gyl.phs_record_data WHERE register_id = {int(register_id)} and record_id = {int(record_id)}"
    else:
        query_sql = f"SELECT * FROM nsyy_gyl.phs_patient_registration WHERE register_id = {int(register_id)}"

    data = db.query_all(query_sql)
    del db

    return data


def query_patient_list(key, start_date, end_date, page_number, page_size):
    """
    查询急救患者列表
    :param key:
    :param start_date:
    :param end_date:
    :return:
    """
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)

    condition_sql = f"a.create_at BETWEEN '{start_date}' AND '{end_date}' "
    if key:
        condition_sql = condition_sql + f"AND (a.patient_name LIKE '%{key}%' " \
                                        f"or a.yisheng LIKE '%{key}%' or a.hushi LIKE '%{key}%') "
    query_sql = f"""
            select a.*, case when b.register_id is null then 0 else 1 end as bingli1, 
            case when c.register_id is null then 0 else 1 end as bingli2 
            from nsyy_gyl.phs_patient_registration a 
            left join (select DISTINCT register_id from  nsyy_gyl.phs_record_data where record_id = 1) b on a.register_id = b.register_id
            left join (select DISTINCT register_id from  nsyy_gyl.phs_record_data where record_id = 2) c on a.register_id = c.register_id
            WHERE {condition_sql} and a.status = 1 order by a.create_at desc
            """
    data = db.query_all(query_sql)
    del db
    # 出诊类型 = 治愈 （都不需要写）  未入院患者（只需要写急救病历） 空车（都不需要写）
    for item in data:
        if item['bingli1'] == 0 and (item.get("chuzhen_type", 0) == 4 or item.get("enter_hospital") == 2):
            item['bingli1'] = 2
        if item['bingli2'] == 0 and (item.get("chuzhen_type", 0) == 4 or item.get("enter_hospital") in [0, 2]):
            item['bingli2'] = 2

    xindianjianhu_count, xindiantuz_done_count, xindiantu_not_done_count, xindiantu_done_local_count, \
        qiguan_dairu_count, qiguan_success_count, qiguan_fail_count, jingmai_dairu_count, jingmai_success_count, \
        jingmai_fail_count, xiongtong_count, cuzhong_count, chuangshang_count = 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0

    doctor_count = {
        '连明明': 0,
        '王朋': 0,
        '赵运海': 0,
        '赵森': 0,
        '姚毅君': 0,
        '庄中宛': 0,
        '易绍磊': 0,
        '胡梦丽': 0,
    }

    nurse_count = {
        '朱澳': 0,
        '王鹏耀': 0,
        '刘霖朋': 0,
        '华端阳': 0,
        '王梦芳': 0,
        '王丽': 0,
        '付贵资': 0,
        '王文森': 0,
        '王建华': 0,
        '常爽': 0,
        '赵杰': 0,
        '王玉坡': 0,
        '王莹': 0,
    }

    driver_count = {
        '王龙': 0,
        '王华南': 0,
        '宋迪': 0,
        '刘彦辉': 0,
        '夏勇': 0,
        '刘帆': 0,
        '闫江': 0,
    }

    diaodu_count = {
        '屈元韦': 0,
        '孙瑞莲': 0,
        '张晓丽': 0,
        '张璐': 0,
    }

    for item in data:
        xindianjianhu_count = xindianjianhu_count + 1 if item.get('xindianjianhu') == 1 else xindianjianhu_count
        xindiantuz_done_count = xindiantuz_done_count + 1 if item.get('xindiantuz') == '已做' else xindiantuz_done_count
        xindiantu_not_done_count = xindiantu_not_done_count + 1 if item.get(
            'xindiantuz') == '未做' else xindiantu_not_done_count
        xindiantu_done_local_count = xindiantu_done_local_count + 1 if item.get(
            'xindiantuz') == '当地已做' else xindiantu_done_local_count
        qiguan_dairu_count = qiguan_dairu_count + 1 if item.get('qiguanchaguan') == '带入' else qiguan_dairu_count
        qiguan_success_count = qiguan_success_count + 1 if item.get('qiguanchaguan') == '成功' else qiguan_success_count
        qiguan_fail_count = qiguan_fail_count + 1 if item.get('qiguanchaguan') == '失败' else qiguan_fail_count
        jingmai_dairu_count = jingmai_dairu_count + 1 if item.get('jingmaitd') == '带入' else jingmai_dairu_count
        jingmai_success_count = jingmai_success_count + 1 if item.get('jingmaitd') == '成功' else jingmai_success_count
        jingmai_fail_count = jingmai_fail_count + 1 if item.get('jingmaitd') == '失败' else jingmai_fail_count
        xiongtong_count = xiongtong_count + 1 if item.get('sandazx', '') and item.get('sandazx', '').__contains__(
            "胸痛") else xiongtong_count
        cuzhong_count = cuzhong_count + 1 if item.get('sandazx', '') and item.get('sandazx', '').__contains__(
            "卒中") else cuzhong_count
        chuangshang_count = chuangshang_count + 1 if item.get('sandazx', '') and item.get('sandazx', '').__contains__(
            "创伤") else chuangshang_count
        if item.get('yisheng'):
            yisheng = item.get('yisheng').replace(' ', '')
            yishengs = yisheng.split(',')
            for ys in yishengs:
                if ys not in doctor_count:
                    continue
                doctor_count[ys] = doctor_count[ys] + 1
        if item.get('hushi'):
            hushi = item.get('hushi').replace(' ', '')
            hushis = hushi.split(',')
            for hs in hushis:
                if hs not in nurse_count:
                    continue
                nurse_count[hs] = nurse_count[hs] + 1
        if item.get('siji'):
            siji = item.get('siji').replace(' ', '')
            sijis = siji.split(',')
            for sj in sijis:
                if sj not in driver_count:
                    continue
                driver_count[sj] = driver_count[sj] + 1
        if item.get('dispatch_personnel'):
            dp = item.get('dispatch_personnel').replace(' ', '')
            dps = dp.split(',')
            for sj in dps:
                if sj not in diaodu_count:
                    continue
                diaodu_count[sj] = diaodu_count[sj] + 1

    total = len(data)
    if page_number and page_size:
        start_index = (page_number - 1) * page_size
        end_index = start_index + page_size
        data = data[start_index:end_index]

    return {"list": data, "total": total, 'statistical_data': {
        "心电监护": xindianjianhu_count,
        "已做心电图": xindiantuz_done_count,
        "未做心电图": xindiantu_not_done_count,
        "当地已做心电图": xindiantu_done_local_count,
        "气管插管-带入": qiguan_dairu_count,
        "气管插管-成功": qiguan_success_count,
        "气管插管-失败": qiguan_fail_count,
        "静脉通道-带入": jingmai_dairu_count,
        "静脉通道-成功": jingmai_success_count,
        "静脉通道-失败": jingmai_fail_count,
        "静脉通道-建立": jingmai_fail_count + jingmai_dairu_count + jingmai_success_count,
        "胸痛中心": xiongtong_count,
        "卒中中心": cuzhong_count,
        "创伤中心": chuangshang_count,
        "医生工作量": doctor_count,
        "护士工作量": nurse_count,
        "司机工作量": driver_count,
        "调度人员工作量": diaodu_count,
    }}


def query_record_list():
    """
    查询急救表单模版列表
    :return:
    """
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)
    data = db.query_all("select * from nsyy_gyl.phs_record")
    del db
    return data


def query_patient_record_list(register_id):
    """
    查询当前患者创建的急救表单列表
    :return:
    """
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)
    data = db.query_all(f"select DISTINCT r.id, r.record_name, r.record_type from nsyy_gyl.phs_record r "
                        f"join nsyy_gyl.phs_record_data rd on r.id = rd.record_id where rd.register_id = {register_id}")
    del db
    return data


def create_patient_record(register_id, record_id, record_data):
    """
    创建患者表单
    :param register_id:
    :param record_id:
    :param record_data:
    :return:
    """
    # logger.warning(f"创建患者表单: {register_id}, {record_id}, {record_data}")
    db = DbUtil(global_config.DB_HOST, global_config.DB_USERNAME, global_config.DB_PASSWORD,
                global_config.DB_DATABASE_GYL)

    register_record = db.query_one(f"select * from nsyy_gyl.phs_patient_registration where register_id = {register_id}")
    if not register_record:
        del db
        raise Exception("未找到该患者的登记信息")
    values = []
    update_condition = []
    for item in record_data:
        if item.get('field_name') == 'patient_name' and item.get('field_value'):
            update_condition.append(f"patient_name = '{item.get('field_value')}'")
        if item.get('field_name') == 'patient_sex' and item.get('field_value'):
            update_condition.append(f"patient_sex = '{item.get('field_value')}'")
        if item.get('field_name') == 'patient_age' and item.get('field_value'):
            update_condition.append(f"patient_age = '{item.get('field_value')}'")

        if int(record_id) == 2 and item.get('field_name') in ['temperature', 'anjiahuansuan',
                                                              'pulse', 'respiration', 'blood_pressure'] \
                and item.get('field_value'):
            update_condition.append(f"{item.get('field_name')} = '{item.get('field_value')}'")

        # 心电图 颈椎固定 骨盆带固定 心电监护
        if int(record_id) == 2 and item.get('field_name') == 'treatments' and item.get('field_value'):
            value = item.get('field_value')
            xindiantu = '未做'
            if value.__contains__('心电图'):
                xindiantu = '已做'
            if value.__contains__('心电图-当地已做'):
                xindiantu = '当地已做'
            update_condition.append(f"xindiantu = '{xindiantu}'")
            if value.__contains__('颈椎固定'):
                update_condition.append(f"jingzhui = 1")
            if value.__contains__('骨盆带固定'):
                update_condition.append(f"gupendai = 1")
            if value.__contains__('心电监护'):
                update_condition.append(f"xindianjianhu = 1")

            # 方法1：使用split和isdigit检查
            parts = [p.strip() for p in value.split(',')]
            last_part = parts[-1]
            if last_part.replace('.', '', 1).isdigit():  # 允许小数
                update_condition.append(f"xuetang = '{last_part}'")
        # 病情分级
        if int(record_id) == 2 and item.get('field_name') == 'condition' and item.get('field_value'):
            condition_mapping = {"III级": 3, "IV级": 4, "II级": 2, "I级": 1}
            update_condition.append(f"bingqing_level = {condition_mapping.get(item.get('field_value'), 0)}")
        # 静脉通道
        if int(record_id) == 2 and item.get('field_name') == 'venous_treatment' and item.get('field_value'):
            da = item.get('field_value')
            value_list = da.split(",")
            results = ''
            for value in value_list:
                if "外周静脉留置针-" in value:
                    _, _, suffix = value.partition("-")
                    results = results + suffix
                if "中心静脉导管" in value or "PICC" in value:
                    results = results + "带入"
                if "头皮针" in value:
                    results = results + "头皮针"
            if (da.__contains__("中心静脉导管") or da.__contains__("PICC")) and not results.__contains__("带入"):
                results = results + "带入"
            update_condition.append(f"jingmaitd = '{results}'")
        # 气管插管
        if int(record_id) == 2 and item.get('field_name') == 'oxygen_method' and item.get('field_value'):
            value_list = item.get('field_value').split(",")
            results = ''
            for value in value_list:
                if "气管插管-" in value:
                    _, _, suffix = value.partition("-")
                    results = results + suffix
            update_condition.append(f"qiguanchaguan = '{results}'")
        # 三大中心
        if int(record_id) == 2 and item.get('field_name') == 'major_centers' and item.get('field_value'):
            value = item.get('field_value', '')
            update_condition.append(f"sandazx = '{value}'")
        # 初步诊断 和 到院时间以第一个写的为准
        if int(record_id) in [1, 2] and item.get('field_name') == 'preliminary_diagnosis' and item.get('field_value'):
            db.execute(f"UPDATE nsyy_gyl.phs_record_data SET field_value = '{item.get('field_value')}' "
                       f"WHERE register_id = {register_id} and record_id in (1, 2) "
                       f"and field_name = 'preliminary_diagnosis'", need_commit=True)
            # if int(record_id) == 1:
            #     update_condition.append(f"chubuzd = '{item.get('field_value')}'")
            # if not register_record.get('chubuzd', '') and int(record_id) == 2:
            #     update_condition.append(f"chubuzd = '{item.get('field_value')}'")
            update_condition.append(f"chubuzd = '{item.get('field_value')}'")

        # 到院时间
        if ((int(record_id) == 2 and item.get('field_name') == 'time') or
            (int(record_id) == 1 and item.get('field_name') == 'return_time')) and item.get('field_value'):
            db.execute(f"UPDATE nsyy_gyl.phs_record_data SET field_value = '{item.get('field_value')}' "
                       f"WHERE register_id = {register_id} and record_id = 1 and field_name = 'return_time'",
                       need_commit=True)
            db.execute(f"UPDATE nsyy_gyl.phs_record_data SET field_value = '{item.get('field_value')}' "
                       f"WHERE register_id = {register_id} and record_id = 2 and field_name = 'time'",
                       need_commit=True)
            update_condition.append(f"daoyuansj = '{item.get('field_value')}'")

        if register_record.get('daoyuansj') and ((int(record_id) == 2 and item.get('field_name') == 'time') or
                                                 (int(record_id) == 1 and item.get(
                                                     'field_name') == 'return_time')) and not item.get('field_value'):
            item['field_value'] = register_record.get('daoyuansj').strftime('%Y-%m-%d %H:%M:%S')

        values.append(
            (int(register_id), int(record_id), item.get('field_name'), item.get('field_value'), item.get('field_type')))

    if update_condition:
        update_sql = f"UPDATE nsyy_gyl.phs_patient_registration SET {','.join(update_condition)} WHERE register_id = {register_id}"
        db.execute(update_sql, need_commit=True)

    insert_sql = """INSERT INTO nsyy_gyl.phs_record_data (register_id, record_id, field_name, field_value, field_type)
            VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE field_value = VALUES(field_value), 
            field_type = VALUES(field_type)"""
    last_row = db.execute_many(insert_sql, args=values, need_commit=True)
    if last_row == -1:
        del db
        raise Exception("急救表单入库失败! ", insert_sql)
    del db
