import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal

import redis

from gylmodules import global_config, global_tools

import logging
import uuid
import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
# 禁用安全警告（因为使用了 verify=False）
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


from gylmodules.utils.db_utils_new import DbUtil
from gylmodules.a_special import dip_static_data

logger = logging.getLogger(__name__)
pool = redis.ConnectionPool(host=global_config.REDIS_HOST, port=global_config.REDIS_PORT,
                            db=global_config.REDIS_DB, decode_responses=True, protocol=2)


# ===================================================================================================
# ========================================= 住院dip 患者查询 ==========================================
# ===================================================================================================


def query_unpage_patients():
    redis_client = redis.Redis(connection_pool=pool)
    if not redis_client.exists('dip_unpage_patients'):
        return []

    data = []
    for item in redis_client.hscan_iter('dip_unpage_patients'):
        data.append(json.loads(item[1]))

    return data

def query_today_update_dip_patients():
    redis_client = redis.Redis(connection_pool=pool)
    if not redis_client.exists('dip_today_update_patients'):
        return []

    data = []
    for item in redis_client.hscan_iter('dip_today_update_patients'):
        data.append(json.loads(item[1]))

    return data

def query_all_dip_patients():
    redis_client = redis.Redis(connection_pool=pool)
    if not redis_client.exists('dip_all_patients'):
        return []

    data = []
    for item in redis_client.hscan_iter('dip_all_patients'):
        data.append(json.loads(item[1]))

    return data


def get_dip(bingrenzyid):
    url = f"http://192.168.9.26:9081/punuo/ba/ast/get/res-info?glwybs={bingrenzyid}&userId=DBA&source=doctor"
    retry_times = 3
    while retry_times > 0:
        try:
            with requests.Session() as session:
                r = session.get(url, timeout=30)
                r.raise_for_status()
                data = r.json()
            if data and (data.get('code', 1) == 0 or data.get('message', '') == "success"):
                return data.get('data')
        except Exception as e:
            logger.error(f"请求失败 {e.__str__()}，重试次数：{retry_times}")
            time.sleep(0.5)
            pass
        retry_times -= 1
    return None


"""刷新患者DIP数据"""

def refresh_patient_dip_info(bingrenzyid):
    redis_client = redis.Redis(connection_pool=pool)
    # 尝试设置更新锁
    if not redis_client.set(f"patient_dip_update_lock", 2, ex=90, nx=True):
        raise Exception("正在刷新，请稍后重试")

    patient_info = redis_client.hget('dip_all_patients', bingrenzyid)
    if not patient_info:
        redis_client.delete('patient_dip_update_lock')
        raise Exception('未找到患者信息')
    patient_info = json.loads(patient_info)
    dip = get_dip(bingrenzyid)
    if dip:
        dip_drg = dip.get('dipDrg') or {}
        # dip 分组
        patient_info['groupName'] = "{} {}".format(dip_drg.get('dipRzmc') or '', dip_drg.get('dipRz') or '').strip()
        # dip 诊断
        patient_info['zhenduan'] = "{} {}".format(dip_drg.get('dipZdmc') or '', dip_drg.get('dipZd') or '').strip()
        # dip倍率
        patient_info['dipRatio'] = dip_drg.get('dipJsFybl') or ''
        # 总费用
        patient_info['totalCost'] = dip_drg.get('zfy') or ''
        # 盈亏
        patient_info['profitLoss'] = dip_drg.get('dipJsJyyg') or ''
        # 标准分值
        patient_info['score1'] = dip_drg.get('dipMlfz') or ''
        # 校正分值
        patient_info['score2'] = dip_drg.get('dipJsJzfz') or ''

    redis_client.hset('dip_all_patients', bingrenzyid, json.dumps(patient_info, ensure_ascii=False, default=str))
    # redis_client.hset('all_dip_patients', bingrenzyid, json.dumps(patient_info, ensure_ascii=False, default=str))
    redis_client.delete('patient_dip_update_lock')
    return patient_info


def query_all_dip_record():
    start_time = time.time()
    redis_client = redis.Redis(connection_pool=pool)

    # 尝试获取更新锁
    if not redis_client.set("dip_query_lock", 1, ex=20*60, nx=True):
        raise Exception("正在获取数据，大概需要10-20分钟，请稍后重试")

    try:
        # 1. 查询主列表（约2000条）
        sql = """select zb.bingrenzyid, zb.xingming, zb.dangqianksmc, zb.zhuyuanysxm, gz.dianhua,zb.ruyuanrq , zb.chuyuanrq,zb.zaiyuanzt, 
case when exists  (
	select 1 from df_yiliaogl.gy_maidianrz gm where
		gm.mokuai = '病案首页'
		and gm.chuangjiansj<= zb.ruyuanrq + interval '3 day'
		and gm.xingwei = '保存'
		and gm.shujulyid = zb.bingrenzyid 
		 ) then 1 else 0 end as shouyebz,
case when exists  (
	select 1 from df_yiliaogl.gy_maidianrz gm where
		gm.mokuai = '病案首页'
		and gm.chuangjiansj>=now() - interval '1 day'
		and gm.xingwei = '保存'
		and gm.shujulyid = zb.bingrenzyid 
		 ) then 1 else 0 end as  today_update,
	(select string_agg(zz.zhenduanmc || '-' || zz.icd10 , '、' order by shunxuhao) from df_jj_zhuyuan.zy_zhenduanzl zz
	where zz.zuofeibz = '0'
		and zz.zhenduanlb like '13%'
		and zz.bingrenzyid = zb.bingrenzyid) zhenduan
		from df_jj_zhuyuan.zy_bingrenxx zb
		left join df_zhushuju.gy_zhigongda gz on zb.zhuyuanysid=gz.zhigongid
        where
	(zb.zaiyuanzt = '0' or zb.yuchuyrq>=now()-interval '1 day') --在院或当前时间24小时内出院
	and zb.xingming not like '%测试%'
	and zb.dangqianksmc not like '%测试%'
	and zb.dangqianbqmc not like '%测试%'
	and zb.quxiaorybz = '0'
        """

        data_list = global_tools.call_new_his_pg(sql)
        if not data_list:
            return

        logger.info(f'dip 一共查询到 {len(data_list)} 条总在院记录')

        # 1. 更新 入院三天未修改病案首页 患者列表
        redis_client.delete('dip_unpage_patients')
        pipe = redis_client.pipeline()
        count = 0
        for item in data_list:
            if item.get('shouyebz') == 1:
                redis_client.hset('dip_unpage_patients', item.get('bingrenzyid'),
                                  json.dumps(item, ensure_ascii=False, default=str))
                count += 1
                # 每 100 条提交一次 pipeline，防止内存积压
                if count % 30 == 0:
                    pipe.execute()
                    pipe = redis_client.pipeline()
        if count % 30 != 0:
            pipe.execute()

        # 2. 从列表中 删除出院患者
        for item in data_list:
            if item.get('zaiyuanzt') != 0:
                redis_client.hdel('dip_all_patients', item.get('bingrenzyid'))

        # 清空 今日更新患者列表
        redis_client.delete('dip_today_update_patients')

        # 3. 定义单个患者的处理函数（纯数据处理，不含IO）
        def process_item(item):
            try:
                patient_id = item.get('bingrenzyid')
                if not patient_id:
                    return None

                # 如果诊断没有变化 不更新
                if item.get('today_update') == 0:
                    if redis_client.hexists('dip_all_patients', patient_id):
                        old_data = redis_client.hget('dip_all_patients', patient_id)
                        if old_data:
                            old_data = json.loads(old_data)
                            if item.get('zhenduan') == old_data.get('zhenduan'):
                                logger.info(f"患者 {patient_id} 的诊断没有变化，不更新")
                                return None

                dip = get_dip(patient_id)  # 此处为耗时操作，将被并发执行
                if dip:
                    dip_drg = dip.get('dipDrg') or {}
                    item['groupName'] = "{} {}".format(dip_drg.get('dipRzmc') or '', dip_drg.get('dipRz') or '').strip()
                    item['dip_zhenduan'] = "{} {}".format(dip_drg.get('dipZdmc') or '', dip_drg.get('dipZd') or '').strip()
                    item['dipRatio'] = dip_drg.get('dipJsFybl') or ''
                    item['totalCost'] = dip_drg.get('zfy') or ''
                    item['profitLoss'] = dip_drg.get('dipJsJyyg') or ''
                    item['score1'] = dip_drg.get('dipMlfz') or ''
                    item['score2'] = dip_drg.get('dipJsJzfz') or ''

                # 统一字段映射
                item['patientId'] = patient_id
                item['patientName'] = item.get('xingming', '')
                item['patientDept'] = item.get('dangqianksmc', '')
                item['zhuyuanysxm'] = item.get('zhuyuanysxm', '')
                item['ruyuanrq'] = item.get('ruyuanrq')
                item['zhenduan'] = item.get('zhenduan', '')
                item['zaiyuanzt'] = item.get('zaiyuanzt', 0)

                return item
            except Exception as e:
                logger.error(f"处理患者 {item.get('bingrenzyid')} 失败: {e}")
                return None

        # 3. 并发执行所有任务
        with ThreadPoolExecutor(max_workers=20) as executor:
            # 提交所有任务
            future_to_item = {executor.submit(process_item, item): item for item in data_list if item.get('zaiyuanzt') == 0}

            # 准备 Redis pipeline
            pipe = redis_client.pipeline()
            count = 0

            # 按完成顺序收集结果并批量写入 Redis
            for future in as_completed(future_to_item):
                result = future.result()
                if result:
                    key = result['bingrenzyid']
                    value = json.dumps(result, ensure_ascii=False, default=str)
                    pipe.hset('dip_all_patients', key, value)
                    if result.get('today_update', 0) == 1:
                        pipe.hset('dip_today_update_patients', key, value)
                    count += 1
                    # 每 100 条提交一次 pipeline，防止内存积压
                    if count % 100 == 0:
                        pipe.execute()
                        pipe = redis_client.pipeline()

            # 提交剩余未提交的命令
            if count % 100 != 0:
                pipe.execute()

        logger.info(f'dip 一共处理了 {count} 条有效记录, 总记录数 {len(data_list)}, 用时 {time.time() - start_time:.2f}秒')

    finally:
        # 无论成功或异常，务必释放锁
        redis_client.delete('dip_query_lock')




def ocr_try_variants(img_b64):
    """利用眼科医院的ocr识别工具进行解析（带重试机制）"""

    # 可配置参数
    max_retries = 3
    timeout = 10
    retry_delay = 1  # 重试间隔（秒）

    # 设置重试策略
    retry_strategy = Retry(
        total=max_retries,
        backoff_factor=retry_delay,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["POST"]
    )

    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    for attempt in range(1, max_retries + 1):
        try:
            payload = {"img_b64": img_b64}
            response = session.post(
                "http://192.168.190.252:8080/gyl/ehp/captcha",
                json=payload, timeout=timeout)
            response.raise_for_status()
            data = response.json()

            if data.get("code") == 20000:
                logger.debug(f"OCR 识别成功，第 {attempt} 次尝试")
                return data.get('data')
            else:
                logger.warning(
                    f"OCR 返回非成功码: code={data.get('code')}, "
                    f"msg={data.get('msg', 'N/A')}, 第 {attempt} 次尝试"
                )

        except requests.exceptions.Timeout:
            logger.error(f"OCR 请求超时，第 {attempt} 次尝试")
        except requests.exceptions.RequestException as e:
            logger.error(f"OCR 请求异常: {e}, 第 {attempt} 次尝试")
        except ValueError as e:
            logger.error(f"OCR 响应解析失败: {e}, 第 {attempt} 次尝试")

        # 最后一次不需要等待
        if attempt < max_retries:
            time.sleep(retry_delay * attempt)  # 指数退避

    session.close()
    raise Exception(f"OCR 识别失败，已重试 {max_retries} 次")


def safe_value(val, numeric=False):
    """安全处理参数值，避免空字符串传入数值字段"""
    if val is None:
        return None
    if numeric:
        # 数值类型：空字符串转为 None，否则保持原值（Decimal/float/int）
        if val == '':
            return None
        return val
    else:
        # 字符串类型：去除换行符并转为字符串
        return str(val).replace('\n', '').replace('\r', '')




# ===================================================================================================
# ========================================= 出院dip 患者清单查询 ==========================================
# ===================================================================================================



def handle_ai_dip(data):
    ai_dip_dict = {item.get('jiesuanid'): item for item in data}

    jiesuanids = ','.join([f"'{item}'" for item in ai_dip_dict.keys()])
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:
        patient_list = db.query_all(f"SELECT * FROM nsyy_gyl.dip_patient where 医保结算流水号 in ({jiesuanids})")

    for item in patient_list:
        jiesuanid = item.get('医保结算流水号')
        ai_dip_info = ai_dip_dict.get(jiesuanid)

        type = Decimal("4") if str(item.get('患者费别', '')).__contains__('居民') else Decimal("4.4")
        try:
            total_fee = Decimal(str(item.get('总费用', '0')))
        except:
            total_fee = Decimal("0")
        ai_sort = handle_recommendations(ai_dip_info.get('recommendations', []), total_fee, type, item.get('来源'))

        item['AI方案1DIP代码'] = ai_sort[0].get('dip_code') if len(ai_sort) > 0 else ''
        item['AI方案1DIP名称'] = ai_sort[0].get('dip_name') if len(ai_sort) > 0 else ''
        item['AI方案1DIP分值'] = ai_sort[0].get('score') if len(ai_sort) > 0 else ''
        item['AI方案1DIP倍率'] = ai_sort[0].get('dip_rate') if len(ai_sort) > 0 else ''
        item['AI方案1DIP盈亏'] = ai_sort[0].get('yk') if len(ai_sort) > 0 else ''
        item['AI方案1DIP入组类型'] = ai_sort[0].get('type') if len(ai_sort) > 0 else ''
        item['AI方案1DIP入组原因'] = ai_sort[0].get('reason') if len(ai_sort) > 0 else ''

        item['AI方案2DIP代码'] = ai_sort[1].get('dip_code') if len(ai_sort) > 1 else ''
        item['AI方案2DIP名称'] = ai_sort[1].get('dip_name') if len(ai_sort) > 1 else ''
        item['AI方案2DIP分值'] = ai_sort[1].get('score') if len(ai_sort) > 1 else ''
        item['AI方案2DIP倍率'] = ai_sort[1].get('dip_rate') if len(ai_sort) > 1 else ''
        item['AI方案2DIP盈亏'] = ai_sort[1].get('yk') if len(ai_sort) > 1 else ''
        item['AI方案2DIP入组类型'] = ai_sort[1].get('type') if len(ai_sort) > 1 else ''
        item['AI方案2DIP入组原因'] = ai_sort[1].get('reason') if len(ai_sort) > 1 else ''

        item['AI方案3DIP代码'] = ai_sort[2].get('dip_code') if len(ai_sort) > 2 else ''
        item['AI方案3DIP名称'] = ai_sort[2].get('dip_name') if len(ai_sort) > 2 else ''
        item['AI方案3DIP分值'] = ai_sort[2].get('score') if len(ai_sort) > 2 else ''
        item['AI方案3DIP倍率'] = ai_sort[2].get('dip_rate') if len(ai_sort) > 2 else ''
        item['AI方案3DIP盈亏'] = ai_sort[2].get('yk') if len(ai_sort) > 2 else ''
        item['AI方案3DIP入组类型'] = ai_sort[2].get('type') if len(ai_sort) > 2 else ''
        item['AI方案3DIP入组原因'] = ai_sort[2].get('reason') if len(ai_sort) > 2 else ''

        if len(ai_sort) > 0 and ai_sort[0].get('yk', 0) > Decimal(str(item.get('现DIP盈亏'))) :
            item['最终DIP代码'] = ai_sort[0].get('dip_code')
            item['最终DIP名称'] = ai_sort[0].get('dip_name')
            item['最终DIP分值'] = ai_sort[0].get('score')
            item['最终DIP倍率'] = ai_sort[0].get('dip_rate')
            item['最终DIP盈亏'] = ai_sort[0].get('yk')
            item['最终DIP来源'] = "AI方案一"
        else:
            good_rate = item.get('现DIP倍率')
            good_score = item.get('现DIP分值')
            good_group = item.get('现DIP代码')
            good_group_name = item.get('现DIP名称')
            good_jieyu = Decimal(str(item.get('现DIP盈亏')))
            good_source = "科室"
            item['最终DIP代码'] = item.get('现DIP代码')
            item['最终DIP名称'] = item.get('现DIP名称')
            item['最终DIP分值'] = item.get('现DIP分值')
            item['最终DIP倍率'] = item.get('现DIP倍率')
            item['最终DIP盈亏'] = item.get('现DIP盈亏')
            item['最终DIP来源'] = "科室"

        update_sql = """
            UPDATE nsyy_gyl.dip_patient  SET 
                `AI方案1DIP代码` = %s,
                `AI方案1DIP名称` = %s,
                `AI方案1DIP分值` = %s,
                `AI方案1DIP盈亏` = %s,
                `AI方案1DIP倍率` = %s,
                `AI方案1DIP入组类型` = %s,
                `AI方案1DIP入组原因` = %s,
                `AI方案2DIP代码` = %s,
                `AI方案2DIP名称` = %s,
                `AI方案2DIP分值` = %s,
                `AI方案2DIP盈亏` = %s,
                `AI方案2DIP倍率` = %s,
                `AI方案2DIP入组类型` = %s,
                `AI方案2DIP入组原因` = %s,
                `AI方案3DIP代码` = %s,
                `AI方案3DIP名称` = %s,
                `AI方案3DIP分值` = %s,
                `AI方案3DIP盈亏` = %s,
                `AI方案3DIP倍率` = %s,
                `AI方案3DIP入组类型` = %s,
                `AI方案3DIP入组原因` = %s,
                `最终DIP代码` = %s,
                `最终DIP名称` = %s,
                `最终DIP分值` = %s,
                `最终DIP倍率` = %s,
                `最终DIP盈亏` = %s,
                `最终DIP来源` = %s
            WHERE 医保结算流水号 = %s
        """

        args = (
            safe_value(item.get('AI方案1DIP代码'), numeric=False),
            safe_value(item.get('AI方案1DIP名称'), numeric=False),
            safe_value(item.get('AI方案1DIP分值'), numeric=True),
            safe_value(item.get('AI方案1DIP盈亏'), numeric=True),
            safe_value(item.get('AI方案1DIP倍率'), numeric=True),
            safe_value(item.get('AI方案1DIP入组类型'), numeric=False),
            safe_value(item.get('AI方案1DIP入组原因'), numeric=False),

            safe_value(item.get('AI方案2DIP代码'), numeric=False),
            safe_value(item.get('AI方案2DIP名称'), numeric=False),
            safe_value(item.get('AI方案2DIP分值'), numeric=True),
            safe_value(item.get('AI方案2DIP盈亏'), numeric=True),
            safe_value(item.get('AI方案2DIP倍率'), numeric=True),
            safe_value(item.get('AI方案2DIP入组类型'), numeric=False),
            safe_value(item.get('AI方案2DIP入组原因'), numeric=False),

            safe_value(item.get('AI方案3DIP代码'), numeric=False),
            safe_value(item.get('AI方案3DIP名称'), numeric=False),
            safe_value(item.get('AI方案3DIP分值'), numeric=True),
            safe_value(item.get('AI方案3DIP盈亏'), numeric=True),
            safe_value(item.get('AI方案3DIP倍率'), numeric=True),
            safe_value(item.get('AI方案3DIP入组类型'), numeric=False),
            safe_value(item.get('AI方案3DIP入组原因'), numeric=False),

            safe_value(item.get('最终DIP代码'), numeric=False),
            safe_value(item.get('最终DIP名称'), numeric=False),
            safe_value(item.get('最终DIP分值'), numeric=True),
            safe_value(item.get('最终DIP倍率'), numeric=True),
            safe_value(item.get('最终DIP盈亏'), numeric=True),
            safe_value(item.get('最终DIP来源'), numeric=False),
                item.get('医保结算流水号')
            )

        try:
            with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                        global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:
                db.execute(update_sql, args, need_commit=True)

            logger.debug(f"更新数据成功 {jiesuanid}")
        except Exception:
            logger.error(f"更新数据异常 {item}")


dip_muluku = ['A02.0-null', 'A03-null', 'A04.9-null', 'A08-null',
              'A09-44.1300x001', 'A09-44.1401', 'A09-45.1300x004', 'A09-45.2302', 'A09-45.2501', 'A09-null', 'A09-ZHBZ-ZLXSS', 'A09-ZHBZ-ZLXCZ', 'A15.0-33.2403', 'A15.1-33.2403', 'A15.3-33.2403', 'A15-32.0100x004', 'A15-33.2200x003', 'A15-33.2302', 'A15-33.2600x002', 'A15-ZHBZ-ZDXCZ', 'A15-null', 'A15-ZHBZ-ZLXSS', 'A16-32.0100x004', 'A16-33.2200x003', 'A16-33.2302', 'A16-33.2400x002', 'A16-33.2403', 'A16-33.2600x002', 'A16-34.0401', 'A16-34.9101', 'A16-34.9103', 'A16-ZHBZ-ZDXCZ', 'A16-null', 'A16-ZHBZ-ZLXSS', 'A16-ZHBZ-ZLXCZ', 'A17.0-03.3101', 'A17.0-null', 'A18.0-null', 'A18.1-null', 'A18.2-null', 'A18.3-null', 'A18.4-null', 'A18.8-null', 'A18-ZHBZ-ZDXCZ', 'A18-ZHBZ-ZLXSS', 'A18-ZHBZ-ZLXCZ', 'A23-ZHBZ-ZDXCZ', 'A23-null', 'A26-null', 'A31.0-null', 'A31-ZHBZ-ZDXCZ', 'A35.x-null', 'A37.0-null', 'A37.9-null', 'A38.x-null', 'A41.0-null', 'A41.5-null', 'A41.8-null', 'A41.9-03.3101', 'A41.9-33.2403', 'A41.9-96.0400', 'A41.9-96.0400,96.7201', 'A41.9-null', 'A41-39.9500', 'A41-39.9500x007', 'A41-41.3800x001', 'A41-93.9000', 'A41-93.9000x002', 'A41-96.7101', 'A41-96.7201', 'A41-null', 'A41-ZHBZ-ZDXCZ', 'A41-ZHBZ-ZLXSS', 'A41-ZHBZ-ZLXCZ', 'A46.x-null', 'A49.0-null', 'A49.1-null', 'A49.2-null', 'A49.3-null', 'A49.8-45.1600x001', 'A49.8-45.2302', 'A49.8-null', 'A49.9-null', 'A49-44.1300x001', 'A49-44.1300x001,45.2302', 'A49-44.1401', 'A49-45.1300x004', 'A49-ZHBZ-ZDXCZ', 'A49-ZHBZ-ZLXSS', 'A49-ZHBZ-ZLXCZ', 'A53-null', 'A63.0-71.3x04', 'A74.9-null', 'A79.9-null', 'A85-null', 'A86.x-03.3101', 'A86.x-null', 'A86-null', 'A87.9-03.3101', 'A87.9-null', 'A88-null', 'A93.8-null', 'B00-null', 'B01.2-null', 'B01.8-null', 'B01.9-null', 'B02.0-null', 'B02.2-null', 'B02.3-null', 'B02.7-null', 'B02.8-null', 'B02.9-null', 'B02-03.9102', 'B02-04.0200x007', 'B02-04.2x02', 'B02-04.2x05', 'B02-ZHBZ-ZDXCZ', 'B02-ZHBZ-ZLXSS', 'B02-ZHBZ-ZLXCZ', 'B08-null', 'B09-null', 'B16.9-null', 'B16-ZHBZ-ZDXCZ', 'B17.1-null', 'B17.2-null', 'B17.9-null', 'B18.1-45.2302', 'B18-ZHBZ-ZDXCZ', 'B18-null', 'B18-ZHBZ-ZLXSS', 'B18-ZHBZ-ZLXCZ', 'B19.9-null', 'B20.1-null', 'B20.7-null', 'B23.0-null', 'B24.x-null', 'B24-ZHBZ-ZDXCZ', 'B24-ZHBZ-ZLXSS', 'B24-ZHBZ-ZLXCZ', 'B25.8-null', 'B25.9-null', 'B27-41.3800x001', 'B27-null', 'B30-null', 'B34-67.1200x001', 'B34-67.2x00', 'B34-67.3201', 'B34-ZHBZ-ZDXCZ', 'B34-null', 'B34-ZHBZ-ZLXSS', 'B34-ZHBZ-ZLXCZ', 'B36.9-null', 'B37.1-null', 'B37-ZHBZ-ZDXCZ', 'B44.1-null', 'B44-33.2400x002', 'B44-33.2403', 'B44-ZHBZ-ZDXCZ', 'B44-ZHBZ-ZLXCZ', 'B48.5-null', 'B49.x-null', 'B49-22.2x01', 'B49-22.5300x004', 'B49-22.6002', 'B49-33.2302', 'B49-33.2400x002', 'B49-33.2403', 'B49-44.1300x001', 'B49-null', 'B49-ZHBZ-ZDXCZ', 'B49-ZHBZ-ZLXSS', 'B49-ZHBZ-ZLXCZ', 'B69-null', 'B90-null', 'B94.1-null', 'B94.8-null', 'B99-03.3101', 'B99-41.3800x001', 'B99-44.1300x001', 'B99-null', 'B99-ZHBZ-ZLXSS', 'B99-ZHBZ-ZLXCZ', 'C00-ZHBZ-ZLXSS', 'C02-25.2x00', 'C02-null', 'C02-ZHBZ-ZLXSS', 'C02-ZHBZ-ZLXCZ', 'C03-ZHBZ-ZDXCZ', 'C03-null', 'C03-ZHBZ-ZLXSS', 'C06.0-27.9901', 'C06-null', 'C06-ZHBZ-ZLXCZ', 'C07.x-26.2901', 'C07-26.3201', 'C07-null', 'C09-null', 'C10-null', 'C11-29.1203', 'C11-null', 'C11-ZHBZ-ZLXCZ', 'C13-null', 'C14-null', 'C15.1-42.4102', 'C15.1-42.4104', 'C15.9-42.3201', 'C15.9-99.2800x006', 'C15-42.3305', 'C15-42.4100', 'C15-42.4103', 'C15-42.8101', 'C15-44.1401', 'C15-45.1600x001', 'C15-92.2400x003', 'C15-92.2900x001', 'C15-99.2800x005', 'C15-99.2801', 'C15-ZHBZ-ZDXCZ', 'C15-null', 'C15-ZHBZ-ZLXSS', 'C15-ZHBZ-ZLXCZ', 'C16.0-43.5x00x007', 'C16.0-43.5x01', 'C16-43.4107', 'C16-43.5x00x003', 'C16-43.5x02', 'C16-43.5x03,40.5911', 'C16-43.6x02', 'C16-43.7x00x001', 'C16-43.7x03', 'C16-43.8201', 'C16-43.8901', 'C16-43.9900x003', 'C16-43.9900x004', 'C16-43.9901', 'C16-43.9905', 'C16-44.1401', 'C16-44.4403', 'C16-45.1600x001', 'C16-99.2801', 'C16-ZHBZ-ZDXCZ', 'C16-null', 'C16-ZHBZ-ZLXSS', 'C16-ZHBZ-ZLXCZ', 'C17.9-45.6208', 'C17-45.6201', 'C17-52.7x00', 'C17-ZHBZ-ZDXCZ', 'C17-null', 'C17-ZHBZ-ZLXSS', 'C17-ZHBZ-ZLXCZ', 'C18.0-45.2302', 'C18.7-45.7601', 'C18.9-44.1300x001,45.2302', 'C18.9-45.4100x002', 'C18.9-54.9101', 'C18-17.3101', 'C18-17.3300', 'C18-17.3300,45.9301', 'C18-17.3500', 'C18-17.3600', 'C18-17.3600x001', 'C18-17.3900x002', 'C18-45.2501', 'C18-45.4100x003', 'C18-45.7300x007', 'C18-45.7302', 'C18-45.7501', 'C18-45.7600x008', 'C18-99.2800x006', 'C18-ZHBZ-ZDXCZ', 'C18-null', 'C18-ZHBZ-ZLXSS', 'C18-ZHBZ-ZLXCZ', 'C19-null', 'C19-ZHBZ-ZLXSS', 'C20.x-45.2501', 'C20.x-48.2400x002', 'C20.x-48.2401', 'C20.x-48.3507', 'C20.x-99.2801', 'C20-17.3101', 'C20-46.1000', 'C20-46.1000x007', 'C20-48.3600x003', 'C20-48.5100', 'C20-48.6200', 'C20-48.6201', 'C20-48.6301', 'C20-48.6302', 'C20-48.6900x002', 'C20-48.6900x007', 'C20-48.6909', 'C20-99.2800x006', 'C20-ZHBZ-ZDXCZ', 'C20-null', 'C20-ZHBZ-ZLXSS', 'C20-ZHBZ-ZLXCZ', 'C21-null', 'C22-39.7903', 'C22-39.7903,50.9300', 'C22-50.1100x001', 'C22-50.1100x005', 'C22-50.2200', 'C22-50.2205', 'C22-50.2302', 'C22-50.2401', 'C22-50.2403', 'C22-50.2404', 'C22-50.3x05', 'C22-54.9101', 'C22-99.2501', 'C22-99.2505', 'C22-99.2800x005', 'C22-99.2800x006', 'C22-99.2801', 'C22-99.2801,99.2800x006', 'C22-ZHBZ-ZDXCZ', 'C22-null', 'C22-ZHBZ-ZLXSS', 'C22-ZHBZ-ZLXCZ', 'C23.x-50.2200', 'C23-51.2200', 'C23-51.2300', 'C23-null', 'C23-ZHBZ-ZLXCZ', 'C24.0-51.1000', 'C24-51.6901', 'C24-51.9800x012', 'C24-52.7x00', 'C24-54.9101', 'C24-ZHBZ-ZDXCZ', 'C24-null', 'C24-ZHBZ-ZLXSS', 'C24-ZHBZ-ZLXCZ', 'C25-52.1100x001', 'C25-52.7x00', 'C25-ZHBZ-ZDXCZ', 'C25-null', 'C25-ZHBZ-ZLXSS', 'C25-ZHBZ-ZLXCZ', 'C26-ZHBZ-ZDXCZ', 'C26-null', 'C26-ZHBZ-ZLXSS', 'C30-null', 'C31-null', 'C32-30.0911', 'C32-30.2909', 'C32-30.3x00', 'C32-ZHBZ-ZDXCZ', 'C32-null', 'C32-ZHBZ-ZLXSS', 'C32-ZHBZ-ZLXCZ', 'C34.1-33.2302', 'C34.3-33.2302', 'C34.9-99.6000', 'C34-31.4400x001', 'C34-32.2000x003', 'C34-32.2001', 'C34-32.2001,33.3903', 'C34-32.2003', 'C34-32.2400x001', 'C34-32.3001', 'C34-32.4100', 'C34-33.2200x003', 'C34-33.2301', 'C34-33.2400x001', 'C34-33.2400x002', 'C34-33.2403', 'C34-33.2600x001', 'C34-33.2600x001,99.2503', 'C34-33.2600x002', 'C34-33.2600x002,34.0401', 'C34-33.2600x002,99.2503', 'C34-33.2600x002,99.2503,99.2800x006', 'C34-33.2700x001', 'C34-33.2700x001,99.2503', 'C34-33.2702', 'C34-34.0401', 'C34-34.9101', 'C34-34.9103', 'C34-39.7902', 'C34-40.1101', 'C34-40.1102', 'C34-92.2400x003', 'C34-92.2900x001', 'C34-99.2800x005', 'C34-99.2800x006', 'C34-99.2801', 'C34-ZHBZ-ZDXCZ', 'C34-null', 'C34-ZHBZ-ZLXSS', 'C34-ZHBZ-ZLXCZ', 'C37-34.3x04', 'C37-null', 'C37-ZHBZ-ZLXCZ', 'C38-ZHBZ-ZDXCZ', 'C38-null', 'C38-ZHBZ-ZLXCZ', 'C40-null', 'C41-null', 'C41-ZHBZ-ZLXSS', 'C43-null', 'C43-ZHBZ-ZLXSS', 'C43-ZHBZ-ZLXCZ', 'C44.3-27.9900x005', 'C44-86.3x02', 'C44-86.4x01', 'C44-null', 'C44-ZHBZ-ZLXSS', 'C44-ZHBZ-ZLXCZ', 'C45-ZHBZ-ZDXCZ', 'C45-null', 'C45-ZHBZ-ZLXCZ', 'C48-54.4x02', 'C48-ZHBZ-ZDXCZ', 'C48-null', 'C48-ZHBZ-ZLXCZ', 'C49-83.3900x017', 'C49-null', 'C49-ZHBZ-ZLXSS', 'C49-ZHBZ-ZLXCZ', 'C50.4-40.1105', 'C50.4-85.2100x003', 'C50.8-85.2100x003', 'C50.9-40.1105', 'C50.9-85.1200x001', 'C50.9-92.2400x005', 'C50-85.1100x001', 'C50-85.1100x001,40.1103', 'C50-85.1100x001,86.0701', 'C50-85.1100x001,86.0701,99.2503', 'C50-85.1100x001,99.2503', 'C50-85.2101', 'C50-85.2300x001', 'C50-85.2301', 'C50-85.4100x001', 'C50-85.4100x001,40.1105', 'C50-85.4300x003', 'C50-85.4301', 'C50-85.4301,40.1105', 'C50-85.4301,85.1100x001', 'C50-85.4302', 'C50-85.4303', 'C50-85.4401', 'C50-85.4500', 'C50-85.4500x001', 'C50-85.4500x001,85.2101', 'C50-85.4500x001,99.2503', 'C50-86.0701', 'C50-92.2400x003', 'C50-99.2800x006', 'C50-ZHBZ-ZDXCZ', 'C50-null', 'C50-ZHBZ-ZLXSS', 'C50-ZHBZ-ZLXCZ', 'C51-null', 'C52-null', 'C53.9-67.1200x001,99.2503', 'C53.9-68.2500x001', 'C53.9-69.0901', 'C53.9-99.2800x006', 'C53-67.1200x001', 'C53-67.2x00', 'C53-68.4100,65.6300', 'C53-68.4100,66.5102', 'C53-68.4901', 'C53-68.6100x001', 'C53-68.6100x001,40.5912,54.5101,65.6300', 'C53-68.6900x001', 'C53-68.6900x001,40.5910,65.6100', 'C53-ZHBZ-ZDXCZ', 'C53-null', 'C53-ZHBZ-ZLXSS', 'C53-ZHBZ-ZLXCZ', 'C54.1-68.1200x001', 'C54-68.2915', 'C54-68.4100', 'C54-68.4100,40.5912,65.6300', 'C54-68.4102,40.5912,65.6300', 'C54-68.4901,65.6100', 'C54-68.4902', 'C54-68.6100x001', 'C54-68.6900x001', 'C54-69.0901', 'C54-69.0902', 'C54-ZHBZ-ZDXCZ', 'C54-null', 'C54-ZHBZ-ZLXSS', 'C54-ZHBZ-ZLXCZ', 'C55.x-68.4901', 'C55-null', 'C55-ZHBZ-ZLXCZ', 'C56.x-54.2100', 'C56.x-54.2400x006', 'C56.x-54.9105', 'C56.x-65.2501', 'C56.x-65.2901', 'C56-54.9101', 'C56-65.6100', 'C56-65.6100,68.4901', 'C56-65.6300', 'C56-68.4100', 'C56-68.4901,40.5910,54.4x00x007,65.6100', 'C56-99.2800x006', 'C56-ZHBZ-ZDXCZ', 'C56-null', 'C56-ZHBZ-ZLXSS', 'C56-ZHBZ-ZLXCZ', 'C57-null', 'C57-ZHBZ-ZLXSS', 'C57-ZHBZ-ZLXCZ', 'C60.9-64.3x01', 'C60-null', 'C61.x-60.1100x002', 'C61.x-60.1100x003', 'C61.x-60.1101', 'C61.x-60.2100x001', 'C61.x-60.2900x003', 'C61.x-60.2900x004', 'C61.x-60.2901', 'C61.x-60.2902', 'C61.x-60.5x02', 'C61.x-62.4100x004', 'C61-ZHBZ-ZDXCZ', 'C61-null', 'C61-ZHBZ-ZLXSS', 'C61-ZHBZ-ZLXCZ', 'C62.9-62.3x00', 'C62-null', 'C64.x-55.2300x001', 'C64.x-55.2301', 'C64.x-55.4x03', 'C64.x-55.5101', 'C64.x-55.5103', 'C64.x-55.5104', 'C64-null', 'C64-ZHBZ-ZLXCZ', 'C65.x-55.5104', 'C65-null', 'C66.x-55.5104', 'C66.x-56.3100', 'C66-null', 'C66-ZHBZ-ZLXCZ', 'C67-57.3200x001', 'C67-57.3300', 'C67-57.4900x001', 'C67-57.4900x001,59.8x03', 'C67-57.4900x001,99.2506', 'C67-57.4901', 'C67-57.4903', 'C67-57.6x00', 'C67-57.7103', 'C67-null', 'C67-ZHBZ-ZLXSS', 'C67-ZHBZ-ZLXCZ', 'C68-null', 'C68-ZHBZ-ZLXCZ', 'C71-01.5909', 'C71-01.5913', 'C71-99.2800x006', 'C71-ZHBZ-ZDXCZ', 'C71-null', 'C71-ZHBZ-ZLXSS', 'C71-ZHBZ-ZLXCZ', 'C73.x-06.1101', 'C73.x-06.9501', 'C73.x-92.2800', 'C73.x-92.2801', 'C73-06.2x00', 'C73-06.2x00,40.4100', 'C73-06.2x01', 'C73-06.2x02', 'C73-06.2x02,06.9501,40.3x00x002', 'C73-06.2x03', 'C73-06.2x04', 'C73-06.3100', 'C73-06.3102', 'C73-06.3900x003', 'C73-06.3900x004', 'C73-06.3900x013', 'C73-06.3901', 'C73-06.4x00', 'C73-06.4x00,40.4100', 'C73-06.4x00,40.4200', 'C73-06.4x02', 'C73-null', 'C73-ZHBZ-ZLXSS', 'C73-ZHBZ-ZLXCZ', 'C74-null', 'C76-27.9900x005', 'C76-ZHBZ-ZDXCZ', 'C76-null', 'C76-ZHBZ-ZLXSS', 'C76-ZHBZ-ZLXCZ', 'C77.1-99.2503', 'C77.1-99.2801', 'C77.2-99.2800x006', 'C77.2-99.2801', 'C77.9-99.2503', 'C77.9-99.2800x006', 'C77.9-99.2801', 'C77-40.1101', 'C77-40.1102', 'C77-40.1103', 'C77-40.2900x021', 'C77-40.5100', 'C77-ZHBZ-ZDXCZ', 'C77-null', 'C77-ZHBZ-ZLXSS', 'C77-ZHBZ-ZLXCZ', 'C78.2-99.2505', 'C78.2-99.2800x006', 'C78.6-99.2505', 'C78.6-99.2800x006', 'C78.7-99.2800x005', 'C78-33.2600x001', 'C78-33.2600x002', 'C78-34.0401', 'C78-34.9101', 'C78-34.9103', 'C78-39.7903', 'C78-50.1100x001', 'C78-50.1100x005', 'C78-50.2403', 'C78-54.9101', 'C78-54.9105', 'C78-ZHBZ-ZDXCZ', 'C78-null', 'C78-ZHBZ-ZLXSS', 'C78-ZHBZ-ZLXCZ', 'C79.3-92.2400x003', 'C79.3-99.2801', 'C79.5-92.2400x003', 'C79.8-99.2800x006', 'C79.9-99.2800x006', 'C79-03.3101', 'C79-34.2300', 'C79-34.4x01', 'C79-37.0x01', 'C79-54.9101', 'C79-ZHBZ-ZDXCZ', 'C79-null', 'C79-ZHBZ-ZLXSS', 'C79-ZHBZ-ZLXCZ', 'C80-ZHBZ-ZDXCZ', 'C80-null', 'C80-ZHBZ-ZLXSS', 'C80-ZHBZ-ZLXCZ', 'C81-null', 'C81-ZHBZ-ZLXCZ', 'C82-null', 'C82-ZHBZ-ZLXCZ', 'C83.3-99.2801', 'C83-03.3101', 'C83-40.1101', 'C83-41.3100', 'C83-41.3100,99.2503', 'C83-41.3800x001', 'C83-ZHBZ-ZDXCZ', 'C83-null', 'C83-ZHBZ-ZLXCZ', 'C84-null', 'C84-ZHBZ-ZLXCZ', 'C85.9-44.1300x001', 'C85.9-99.2800x006', 'C85-40.1101', 'C85-41.3100', 'C85-41.3800x001', 'C85-ZHBZ-ZDXCZ', 'C85-null', 'C85-ZHBZ-ZLXSS', 'C85-ZHBZ-ZLXCZ', 'C90.0-41.3800x001,99.2503', 'C90.0-99.2500x038', 'C90-41.0400', 'C90-41.3100', 'C90-41.3800x001', 'C90-null', 'C90-ZHBZ-ZLXCZ', 'C91.0-41.3800x001', 'C91.1-41.3800x001', 'C91-41.3100,41.3800x001', 'C91-ZHBZ-ZDXCZ', 'C91-null', 'C91-ZHBZ-ZLXCZ', 'C92.0-41.3100,41.3800x001,99.2503', 'C92.0-41.3800x001', 'C92.1-41.3800x001', 'C92.4-41.3800x001', 'C92-41.0400', 'C92-41.0500', 'C92-41.3100', 'C92-ZHBZ-ZDXCZ', 'C92-null', 'C92-ZHBZ-ZLXCZ', 'C93-41.3800x001', 'C93-null', 'C95-41.3100', 'C95-41.3800x001', 'C95-null', 'C95-ZHBZ-ZLXCZ', 'D00.1-42.3305', 'D00.1-null', 'D00.2-43.4107', 'D00.2-null', 'D00-ZHBZ-ZDXCZ', 'D00-ZHBZ-ZLXCZ', 'D01.2-null', 'D01.5-null', 'D01-45.4307', 'D02.2-null', 'D05-85.4300x003', 'D05-85.4301', 'D05-85.4302', 'D06-67.1200x001', 'D06-67.2x00', 'D06-67.2x00,67.6901', 'D06-67.3201', 'D06-67.3202', 'D06-67.3302', 'D06-68.4100', 'D06-68.4100,65.6300', 'D06-68.4100,66.5102', 'D06-68.4901', 'D06-null', 'D06-ZHBZ-ZLXSS', 'D07-null', 'D07-ZHBZ-ZLXSS', 'D10.1-25.1x01', 'D10.3-27.3101', 'D10.3-27.4904', 'D10.9-29.3905', 'D10-ZHBZ-ZLXSS', 'D11.0-04.0401', 'D11.0-26.2901', 'D11.0-26.3100x009', 'D11.0-26.3101', 'D11.7-26.2904', 'D11.7-26.3203', 'D11-ZHBZ-ZLXSS', 'D12.8-48.3602', 'D12-45.2302', 'D12-45.2501', 'D12-45.2501,44.1401', 'D12-45.4101', 'D12-45.4200x003', 'D12-45.4200x003,44.1401', 'D12-45.4201', 'D12-45.4300x008', 'D12-45.4300x009', 'D12-45.4300x009,45.4307', 'D12-45.4300x013', 'D12-45.4301', 'D12-45.4301,44.1300x001', 'D12-45.4302', 'D12-45.4302,43.4105', 'D12-45.4302,44.1300x001', 'D12-45.4302,44.1401', 'D12-45.4307', 'D12-45.4307,43.4105', 'D12-45.4307,44.1401', 'D12-45.4307,45.1300x004', 'D12-45.4307,45.4300x013', 'D12-47.0100', 'D12-48.3501', 'D12-48.3502', 'D12-48.3600x002', 'D12-48.3600x003', 'D12-48.3600x004', 'D12-49.3906', 'D12-ZHBZ-ZDXCZ', 'D12-null', 'D12-ZHBZ-ZLXSS', 'D12-ZHBZ-ZLXCZ', 'D13.1-43.8201', 'D13.4-50.2205', 'D13-42.3301', 'D13-42.3305', 'D13-42.3306', 'D13-43.4100x014', 'D13-43.4105', 'D13-43.4107', 'D13-43.4107,44.1301', 'D13-43.4108', 'D13-44.1300x001', 'D13-51.2300', 'D13-ZHBZ-ZDXCZ', 'D13-null', 'D13-ZHBZ-ZLXSS', 'D13-ZHBZ-ZLXCZ', 'D14.1-29.3905', 'D14.1-30.0900x021', 'D14.1-30.0900x039', 'D14.1-null', 'D14.3-null', 'D14-21.3104', 'D14-22.5300x004', 'D14-30.0903', 'D14-30.0905', 'D14-30.0911', 'D14-32.2001', 'D14-32.3001', 'D14-32.4100', 'D14-null', 'D14-ZHBZ-ZDXCZ', 'D14-ZHBZ-ZLXSS', 'D14-ZHBZ-ZLXCZ', 'D15-34.3x04', 'D16.1-77.6902', 'D16.2-77.6501', 'D16.2-77.6701', 'D16.4-01.6x00', 'D16-76.2x01', 'D16-null', 'D16-ZHBZ-ZLXSS', 'D17.0-null', 'D17.1-null', 'D17.2-null', 'D17.3-null', 'D17.9-null', 'D17-27.9900x005', 'D17-34.4x01', 'D17-54.3x01', 'D17-83.3200x001', 'D17-83.3200x007', 'D17-83.3200x009', 'D17-83.3200x012', 'D17-83.3900x017', 'D17-83.3904', 'D17-85.2100x003', 'D17-86.3x02', 'D17-86.3x03', 'D17-86.3x13', 'D17-86.8300x032', 'D17-ZHBZ-ZDXCZ', 'D17-ZHBZ-ZLXSS', 'D18.0-44.1300x001', 'D18-21.0300x004', 'D18-21.3104', 'D18-25.1x01', 'D18-38.6000x011', 'D18-38.6000x013', 'D18-38.6201', 'D18-39.7903', 'D18-40.2910', 'D18-50.2205', 'D18-50.2404', 'D18-50.2909', 'D18-83.3900x017', 'D18-86.3x02', 'D18-86.3x03', 'D18-86.3x15', 'D18-99.2904', 'D18-99.2905', 'D18-ZHBZ-ZDXCZ', 'D18-null', 'D18-ZHBZ-ZLXSS', 'D18-ZHBZ-ZLXCZ', 'D20-ZHBZ-ZLXSS', 'D21-82.2100', 'D21-83.3900x017', 'D21-null', 'D21-ZHBZ-ZLXSS', 'D22-27.9900x005', 'D22-86.3x02', 'D22-86.3x14', 'D22-null', 'D22-ZHBZ-ZLXSS', 'D23-08.2000x006', 'D23-18.2900x003', 'D23-18.2900x009', 'D23-27.9900x005', 'D23-54.3x01', 'D23-86.3x02', 'D23-86.3x03', 'D23-86.4x01', 'D23-null', 'D23-ZHBZ-ZLXSS', 'D24.x-85.1100x001', 'D24.x-85.1200x001', 'D24.x-85.2100x003', 'D24.x-85.2100x019', 'D24.x-85.2100x020', 'D24.x-85.2100x022', 'D24.x-85.2101', 'D24.x-85.2200', 'D24.x-85.2301', 'D24.x-null', 'D24-ZHBZ-ZLXSS', 'D25.0-null', 'D25.1-null', 'D25.9-null', 'D25-67.3203', 'D25-67.3902', 'D25-67.3905', 'D25-68.1200x001', 'D25-68.2500x001', 'D25-68.2901', 'D25-68.2901,65.2901', 'D25-68.2905', 'D25-68.2906', 'D25-68.2907', 'D25-68.2912', 'D25-68.2912,66.5102', 'D25-68.2912,66.6100x007', 'D25-68.2913', 'D25-68.2915', 'D25-68.2917', 'D25-68.3901', 'D25-68.4100', 'D25-68.4100,65.2501,66.5102', 'D25-68.4100,65.6300', 'D25-68.4901', 'D25-68.4901,65.6100', 'D25-68.4901,66.5100', 'D25-68.5100', 'D25-68.5901', 'D25-69.0901', 'D25-69.0902', 'D25-null', 'D25-ZHBZ-ZDXCZ', 'D25-ZHBZ-ZLXSS', 'D25-ZHBZ-ZLXCZ', 'D26.1-68.2915', 'D26.1-68.5100', 'D26-68.2901', 'D26-68.2912', 'D26-68.2913', 'D26-68.2917', 'D26-68.4100', 'D26-68.4100,65.6300', 'D26-68.4100,66.5102', 'D26-68.4901', 'D26-68.4901,66.5100', 'D26-ZHBZ-ZDXCZ', 'D26-null', 'D26-ZHBZ-ZLXSS', 'D26-ZHBZ-ZLXCZ', 'D27.x-null', 'D27-54.2100', 'D27-54.4x00x035', 'D27-65.2501', 'D27-65.2501,66.6100x007', 'D27-65.2501,68.2912', 'D27-65.2901', 'D27-65.3100', 'D27-65.4100', 'D27-65.4900x001', 'D27-65.6100', 'D27-65.6300', 'D27-ZHBZ-ZLXSS', 'D28-70.3301', 'D28-71.3x04', 'D28-null', 'D28-ZHBZ-ZLXSS', 'D29-ZHBZ-ZLXSS', 'D30.0-55.4x03', 'D30.3-57.4900x001', 'D30-ZHBZ-ZDXCZ', 'D30-ZHBZ-ZLXSS', 'D31-10.3101', 'D32.0-null', 'D32.9-null', 'D32-01.5106', 'D32-01.5901', 'D32-01.5909', 'D32-01.5918', 'D32-ZHBZ-ZDXCZ', 'D32-ZHBZ-ZLXSS', 'D33-01.5918', 'D33-03.4x03', 'D33-null', 'D33-ZHBZ-ZLXSS', 'D34.x-06.1101', 'D34.x-06.2x00', 'D34.x-06.2x02', 'D34.x-06.2x04', 'D34.x-06.3100', 'D34.x-06.3100x002', 'D34.x-06.3102', 'D34.x-06.3900x003', 'D34.x-06.3900x004', 'D34.x-06.3900x012', 'D34.x-06.3900x013', 'D34.x-06.3901', 'D34.x-06.4x00', 'D34.x-null', 'D34-ZHBZ-ZLXSS', 'D35.0-07.2102', 'D35.0-07.2201', 'D35.0-07.2902', 'D35.0-null', 'D35.1-06.8903', 'D35.2-07.6200x007', 'D35.2-07.6201', 'D35.2-07.6301', 'D35.2-null', 'D35-ZHBZ-ZLXSS', 'D36.7-27.9900x005', 'D36.7-34.4x01', 'D36.7-71.3x01', 'D36.7-82.2900x001', 'D36.7-83.32', 'D36.7-83.3200x001', 'D36.7-83.3200x007', 'D36.7-83.3200x009', 'D36.7-83.3200x012', 'D36.7-83.3900x017', 'D36.7-83.3902', 'D36.7-83.3904', 'D36.7-86.3x02', 'D36.7-86.3x03', 'D36.7-86.3x13', 'D36.7-null', 'D36.9-null', 'D36-ZHBZ-ZDXCZ', 'D36-ZHBZ-ZLXSS', 'D36-ZHBZ-ZLXCZ', 'D37.0-26.2901', 'D37.0-26.3100x009', 'D37.0-null', 'D37.1-43.4107', 'D37.1-43.4203', 'D37.1-43.8201', 'D37.1-43.8901', 'D37.1-null', 'D37.2-null', 'D37.3-47.0100', 'D37.4-44.1300x001', 'D37.4-45.2501', 'D37.4-45.4200x003', 'D37.4-45.4300x009', 'D37.4-45.4307', 'D37.4-null', 'D37.5-45.2501', 'D37.5-48.3600x003', 'D37.5-48.3600x004', 'D37.5-null', 'D37.6-null', 'D37.7-null', 'D37-null', 'D37-ZHBZ-ZDXCZ', 'D37-ZHBZ-ZLXSS', 'D37-ZHBZ-ZLXCZ', 'D38.1-null', 'D38.3-null', 'D38.4-null', 'D38.5-22.5300x004', 'D38-34.3x04', 'D38-ZHBZ-ZDXCZ', 'D38-ZHBZ-ZLXSS', 'D38-ZHBZ-ZLXCZ', 'D39.0-68.2912', 'D39.0-null', 'D39.1-65.6100', 'D39.1-68.4100', 'D39.1-null', 'D39-65.2501', 'D39-65.4100', 'D39-65.4900x001', 'D39-ZHBZ-ZDXCZ', 'D39-ZHBZ-ZLXSS', 'D39-ZHBZ-ZLXCZ', 'D40.0-null', 'D40-ZHBZ-ZLXSS', 'D41-57.4900x001', 'D41-57.4900x001,57.3200x001', 'D41-57.4901', 'D41-ZHBZ-ZDXCZ', 'D41-null', 'D41-ZHBZ-ZLXSS', 'D41-ZHBZ-ZLXCZ', 'D43-null', 'D43-ZHBZ-ZLXSS', 'D43-ZHBZ-ZLXCZ', 'D44.0-null', 'D44.1-null', 'D44-06.1101', 'D44-06.2x00', 'D44-06.2x02', 'D44-06.3100', 'D44-06.3102', 'D44-06.3900x003', 'D44-06.3900x004', 'D44-06.3900x012', 'D44-06.3900x013', 'D44-06.4x00', 'D44-07.2102', 'D44-null', 'D44-ZHBZ-ZLXSS', 'D45.x-41.3100', 'D45.x-null', 'D46.2-null', 'D46.4-null', 'D46.7-null', 'D46.9-41.3800x001', 'D46.9-null', 'D46-41.0500', 'D46-41.3100', 'D46-null', 'D46-ZHBZ-ZDXCZ', 'D46-ZHBZ-ZLXCZ', 'D47.1-null', 'D47.3-null', 'D47.4-null', 'D47.7-null', 'D47-41.3100', 'D47-41.3100,41.3800x001', 'D47-41.3800x001', 'D47-ZHBZ-ZLXCZ', 'D48.0-null', 'D48.1-83.3900x017', 'D48.3-null', 'D48.5-null', 'D48.6-null', 'D48.7-65.2501', 'D48.7-83.3900x017', 'D48.7-83.3904', 'D48.7-null', 'D48.9-null', 'D48-54.4x02', 'D48-83.3200x012', 'D48-85.1100x001', 'D48-85.1200x001', 'D48-85.2100x003', 'D48-85.2101', 'D48-85.2301', 'D48-86.3x02', 'D48-86.3x03', 'D48-null', 'D48-ZHBZ-ZDXCZ', 'D48-ZHBZ-ZLXSS', 'D48-ZHBZ-ZLXCZ', 'D50.9-45.2302', 'D50-41.3100', 'D50-41.3800x001', 'D50-44.1300x001', 'D50-ZHBZ-ZDXCZ', 'D50-null', 'D50-ZHBZ-ZLXSS', 'D50-ZHBZ-ZLXCZ', 'D51-null', 'D52-null', 'D53-41.3100', 'D53-41.3800x001', 'D53-44.1300x001', 'D53-null', 'D56-null', 'D58-null', 'D59.1-null', 'D59.5-null', 'D59.9-null', 'D59-ZHBZ-ZDXCZ', 'D60-null', 'D61.1-03.3101', 'D61.1-41.3100', 'D61.1-41.3800x001', 'D61.1-99.2800x005', 'D61.1-null', 'D61.2-null', 'D61.8-null', 'D61.9-41.3100', 'D61.9-41.3800x001', 'D61.9-null', 'D61-41.0500', 'D61-null', 'D61-ZHBZ-ZDXCZ', 'D61-ZHBZ-ZLXCZ', 'D62-null', 'D64.9-45.1300x004', 'D64.9-45.2501', 'D64.9-68.1200x001', 'D64.9-68.2912', 'D64.9-68.2915', 'D64.9-68.4100', 'D64.9-68.4901', 'D64.9-69.0902', 'D64.9-99.2800x006', 'D64-41.3100', 'D64-41.3100,41.3800x001', 'D64-41.3800x001', 'D64-44.1300x001', 'D64-69.0901', 'D64-ZHBZ-ZDXCZ', 'D64-null', 'D64-ZHBZ-ZLXSS', 'D64-ZHBZ-ZLXCZ', 'D65.x-null', 'D66.x-null', 'D67-null', 'D68.4-null', 'D68.6-null', 'D68.9-null', 'D68-null', 'D68-ZHBZ-ZDXCZ', 'D68-ZHBZ-ZLXCZ', 'D69.0-null', 'D69.2-null', 'D69.3-null', 'D69.4-null', 'D69.5-99.2503', 'D69.5-null', 'D69.6-44.1300x001', 'D69.6-99.2800x006', 'D69.6-null', 'D69-41.3100', 'D69-41.3800x001', 'D69-55.2300x001', 'D69-null', 'D69-ZHBZ-ZDXCZ', 'D69-ZHBZ-ZLXSS', 'D69-ZHBZ-ZLXCZ', 'D70.x-44.1300x001', 'D70.x-null', 'D70-41.3100', 'D70-41.3800x001', 'D70-null', 'D70-ZHBZ-ZDXCZ', 'D70-ZHBZ-ZLXSS', 'D70-ZHBZ-ZLXCZ', 'D72.1-null', 'D72.8-41.3800x001', 'D72.8-null', 'D73.1-null', 'D73.5-null', 'D73-39.7904', 'D73-ZHBZ-ZDXCZ', 'D73-ZHBZ-ZLXSS', 'D73-ZHBZ-ZLXCZ', 'D75-null', 'D76.1-null', 'D76-ZHBZ-ZDXCZ', 'D80-null', 'D84.9-null', 'D86.0-null', 'D86-ZHBZ-ZDXCZ', 'D86-ZHBZ-ZLXSS', 'D86-ZHBZ-ZLXCZ', 'E02-null', 'E03-ZHBZ-ZDXCZ', 'E03-null', 'E03-ZHBZ-ZLXSS', 'E03-ZHBZ-ZLXCZ', 'E04.9-06.9501', 'E04-06.1101', 'E04-06.2x00', 'E04-06.2x01', 'E04-06.2x02', 'E04-06.2x02,06.3900x004', 'E04-06.2x03', 'E04-06.2x04', 'E04-06.3100', 'E04-06.3100x002', 'E04-06.3102', 'E04-06.3900x003', 'E04-06.3900x004', 'E04-06.3900x004,06.3900x003', 'E04-06.3900x012', 'E04-06.3900x013', 'E04-06.3901', 'E04-06.4x00', 'E04-06.5100', 'E04-06.5101', 'E04-ZHBZ-ZDXCZ', 'E04-null', 'E04-ZHBZ-ZLXSS', 'E04-ZHBZ-ZLXCZ', 'E05-06.3900x013', 'E05-ZHBZ-ZDXCZ', 'E05-null', 'E05-ZHBZ-ZLXSS', 'E05-ZHBZ-ZLXCZ', 'E06-06.2x02', 'E06-ZHBZ-ZDXCZ', 'E06-null', 'E06-ZHBZ-ZLXSS', 'E07.8-null', 'E07.9-null', 'E07-06.1101', 'E07-06.2x02', 'E07-06.3100', 'E07-06.3102', 'E07-06.3102,06.1101', 'E07-06.3900x003', 'E07-06.3900x004', 'E07-06.4x00', 'E07-ZHBZ-ZLXSS', 'E10-14.7903', 'E10-86.0600x004', 'E10-ZHBZ-ZDXCZ', 'E10-null', 'E10-ZHBZ-ZLXSS', 'E10-ZHBZ-ZLXCZ', 'E11.3-13.5900x001', 'E11.3-13.7100x001', 'E11.3-14.2900x002', 'E11.3-14.7201', 'E11.5-39.5000x031', 'E11.9-41.3800x001', 'E11-13.4100x001', 'E11-13.4100x001,13.7100x001', 'E11-13.4100x001,13.7100x001,14.7903', 'E11-14.2402', 'E11-14.7401', 'E11-14.7401,13.7100x001,14.2402', 'E11-14.7401,14.2402,14.7903', 'E11-14.7903', 'E11-38.9501', 'E11-38.9502', 'E11-39.2700x001', 'E11-39.2700x001,39.9500', 'E11-39.9500', 'E11-39.9500x007', 'E11-44.1300x001', 'E11-44.1300x001,45.2302', 'E11-44.1401', 'E11-44.1401,45.2302', 'E11-45.1300x004', 'E11-45.2302', 'E11-54.9800', 'E11-55.2300x001', 'E11-86.0400x011', 'E11-86.0401', 'E11-86.0600x004', 'E11-86.0601', 'E11-86.2200x011', 'E11-86.2200x011,84.5501', 'E11-86.2200x011,86.0401', 'E11-86.2201', 'E11-86.2203', 'E11-88.5500', 'E11-ZHBZ-ZDXCZ', 'E11-null', 'E11-ZHBZ-ZLXSS', 'E11-ZHBZ-ZLXCZ', 'E13.1-null', 'E13.3-null', 'E13.4-null', 'E13.5-null', 'E13.6-null', 'E13.7-null', 'E13.8-null', 'E13.9-null', 'E14.0-null', 'E14.1-null', 'E14.2-null', 'E14.3-13.7100x001', 'E14.3-14.7401', 'E14.3-null', 'E14.4-null', 'E14.5-null', 'E14.6-null', 'E14.7-null', 'E14.8-null', 'E14.9-null', 'E14-14.2402', 'E14-14.7903', 'E14-14.7903,12.9101', 'E14-39.9500', 'E14-ZHBZ-ZDXCZ', 'E14-ZHBZ-ZLXSS', 'E14-ZHBZ-ZLXCZ', 'E15.x-null', 'E16.0-null', 'E16.1-null', 'E16.2-null', 'E16.8-null', 'E16-ZHBZ-ZDXCZ', 'E16-ZHBZ-ZLXSS', 'E16-ZHBZ-ZLXCZ', 'E20-null', 'E21-null', 'E21-ZHBZ-ZLXSS', 'E21-ZHBZ-ZLXCZ', 'E22-null', 'E23-null', 'E23-ZHBZ-ZLXCZ', 'E24-null', 'E26-null', 'E27-07.2102', 'E27-07.2201', 'E27-ZHBZ-ZDXCZ', 'E27-null', 'E27-ZHBZ-ZLXSS', 'E28-null', 'E30-null', 'E32-34.3x04', 'E34-null', 'E41-null', 'E43.x-null', 'E44-null', 'E46.x-null', 'E51.2-null', 'E53-null', 'E55-ZHBZ-ZDXCZ', 'E55-null', 'E55-ZHBZ-ZLXSS', 'E55-ZHBZ-ZLXCZ', 'E66.9-null', 'E66-43.8200', 'E66-43.8200,44.3801', 'E72.1-null', 'E72-ZHBZ-ZDXCZ', 'E72-ZHBZ-ZLXCZ', 'E74-null', 'E74-ZHBZ-ZLXCZ', 'E77.8-99.2503', 'E77-44.1300x001', 'E77-54.9101', 'E77-ZHBZ-ZDXCZ', 'E77-null', 'E77-ZHBZ-ZLXSS', 'E77-ZHBZ-ZLXCZ', 'E78.5-86.0600x004', 'E78-ZHBZ-ZDXCZ', 'E78-null', 'E78-ZHBZ-ZLXSS', 'E78-ZHBZ-ZLXCZ', 'E79-ZHBZ-ZDXCZ', 'E79-null', 'E79-ZHBZ-ZLXCZ', 'E80-null', 'E83.0-null', 'E83.3-null', 'E83.5-null', 'E83-null', 'E83-ZHBZ-ZDXCZ', 'E83-ZHBZ-ZLXCZ', 'E85.4-null', 'E86-null', 'E87.0-null', 'E87.1-null', 'E87.2-96.7101', 'E87.2-null', 'E87.3-null', 'E87.5-null', 'E87.6-null', 'E87.8-null', 'E87-44.1300x001', 'E87-null', 'E87-ZHBZ-ZDXCZ', 'E87-ZHBZ-ZLXSS', 'E87-ZHBZ-ZLXCZ', 'E88.8-null', 'E88.9-null', 'E88-13.4100x001,13.7100x001', 'E89-null', 'F01.1-null', 'F01.9-null', 'F03.x-null', 'F05.0-null', 'F05.1-null', 'F05.8-null', 'F05.9-null', 'F06-null', 'F06-ZHBZ-ZLXCZ', 'F07.1-null', 'F07.2-null', 'F07.8-null', 'F07.9-null', 'F07-null', 'F09-null', 'F09-ZHBZ-ZLXCZ', 'F10.0-null', 'F10.1-null', 'F10.2-null', 'F10.3-null', 'F10.4-null', 'F10.5-null', 'F10.7-null', 'F10.8-null', 'F10.9-null', 'F10-null', 'F10-ZHBZ-ZLXCZ', 'F13-null', 'F19.5-null', 'F19.8-null', 'F19.9-null', 'F20-94.2501', 'F20-94.2701', 'F20-94.2901', 'F20-null', 'F20-ZHBZ-ZLXCZ', 'F22-null', 'F23-null', 'F23-ZHBZ-ZLXCZ', 'F25-null', 'F25-ZHBZ-ZLXCZ', 'F28-null', 'F30.2-null', 'F30.9-null', 'F30-94.2701', 'F30-null', 'F31.0-null', 'F31.1-null', 'F31.2-null', 'F31.3-null', 'F31.4-null', 'F31.5-null', 'F31.6-null', 'F31.8-null', 'F31.9-null', 'F31-94.2701', 'F31-null', 'F31-ZHBZ-ZLXCZ', 'F32.0-null', 'F32.1-null', 'F32.2-null', 'F32.3-null', 'F32.8-null', 'F32.9-null', 'F32-94.2701', 'F32-94.2901', 'F32-null', 'F32-ZHBZ-ZLXCZ', 'F33.1-null', 'F33.2-null', 'F33.3-null', 'F33.9-null', 'F33-94.2701', 'F33-null', 'F33-ZHBZ-ZLXCZ', 'F39.x-null', 'F41.0-null', 'F41.1-null', 'F41.2-null', 'F41.3-null', 'F41.8-null', 'F41.9-null', 'F41-null', 'F41-ZHBZ-ZDXCZ', 'F41-ZHBZ-ZLXCZ', 'F42-null', 'F42-ZHBZ-ZLXCZ', 'F43.0-null', 'F43.1-null', 'F43.2-null', 'F43.8-null', 'F43-null', 'F43-ZHBZ-ZLXCZ', 'F44.4-null', 'F44.5-null', 'F44.8-null', 'F44.9-null', 'F44-null', 'F44-ZHBZ-ZLXCZ', 'F45-44.1300x001', 'F45-44.1300x001,45.2302', 'F45-88.5500', 'F45-ZHBZ-ZDXCZ', 'F45-null', 'F45-ZHBZ-ZLXCZ', 'F48-ZHBZ-ZDXCZ', 'F48-null', 'F50-null', 'F51-null', 'F51-ZHBZ-ZLXSS', 'F51-ZHBZ-ZLXCZ', 'F60.9-null', 'F60-null', 'F70-null', 'F70-ZHBZ-ZLXCZ', 'F71-null', 'F71-ZHBZ-ZLXCZ', 'F72-null', 'F72-ZHBZ-ZLXCZ', 'F73-null', 'F78-null', 'F78-ZHBZ-ZLXCZ', 'F79-94.2901', 'F79-null', 'F79-ZHBZ-ZLXCZ', 'F80-94.2901', 'F80-null', 'F80-ZHBZ-ZLXCZ', 'F81.8-null', 'F81.9-null', 'F84-94.2901', 'F84-null', 'F84-ZHBZ-ZLXCZ', 'F90-null', 'F90-ZHBZ-ZLXCZ', 'F93-null', 'F93-ZHBZ-ZLXCZ', 'F94.9-null', 'F95-null', 'F98-94.2901', 'F98-null', 'F99.x-null', 'F99-ZHBZ-ZLXCZ', 'G00-03.3101', 'G00-null', 'G03-null', 'G04.8-03.3101', 'G04.8-null', 'G04.9-03.3101', 'G04.9-null', 'G04-ZHBZ-ZLXCZ', 'G06.0-03.3101', 'G06.0-null', 'G06-ZHBZ-ZLXSS', 'G06-ZHBZ-ZLXCZ', 'G09.x-null', 'G11-null', 'G12.2-null', 'G12.9-null', 'G20.x-null', 'G20-ZHBZ-ZDXCZ', 'G20-ZHBZ-ZLXSS', 'G20-ZHBZ-ZLXCZ', 'G21-null', 'G23-null', 'G24.5-null', 'G24.9-null', 'G24-null', 'G24-ZHBZ-ZLXSS', 'G24-ZHBZ-ZLXCZ', 'G25-null', 'G30-null', 'G31.1-null', 'G31.2-null', 'G31.8-null', 'G31.9-null', 'G31-ZHBZ-ZDXCZ', 'G31-ZHBZ-ZLXCZ', 'G35-03.3101', 'G35-null', 'G36-03.3101', 'G36-null', 'G37-03.3101', 'G37-null', 'G40-03.3101', 'G40-ZHBZ-ZDXCZ', 'G40-null', 'G40-ZHBZ-ZLXSS', 'G40-ZHBZ-ZLXCZ', 'G41.0-null', 'G41.1-null', 'G41.8-null', 'G41.9-03.3101', 'G41.9-null', 'G41-96.7101', 'G41-ZHBZ-ZDXCZ', 'G41-ZHBZ-ZLXCZ', 'G43-03.3101', 'G43-ZHBZ-ZDXCZ', 'G43-null', 'G43-ZHBZ-ZLXCZ', 'G44-03.3101', 'G44-88.4101', 'G44-ZHBZ-ZDXCZ', 'G44-null', 'G44-ZHBZ-ZLXSS', 'G44-ZHBZ-ZLXCZ', 'G45.9-88.4201', 'G45-03.3101', 'G45-05.3100x006', 'G45-39.9008', 'G45-88.4100', 'G45-88.4101', 'G45-88.4101,88.5500', 'G45-88.5500', 'G45-93.9500', 'G45-94.2901', 'G45-ZHBZ-ZDXCZ', 'G45-null', 'G45-ZHBZ-ZLXSS', 'G45-ZHBZ-ZLXCZ', 'G47.3-21.6904', 'G47.3-21.8400x002', 'G47.3-22.5300x004', 'G47.9-05.3100x006', 'G47-21.5x00x004', 'G47-21.6903', 'G47-27.6902', 'G47-27.6906', 'G47-28.2x00x002', 'G47-28.2x03', 'G47-28.2x04', 'G47-28.3x01', 'G47-28.3x03', 'G47-28.6x00x001', 'G47-28.6x00x002', 'G47-28.6x00x005', 'G47-28.6x01', 'G47-28.6x02', 'G47-93.9000x002', 'G47-ZHBZ-ZDXCZ', 'G47-null', 'G47-ZHBZ-ZLXSS', 'G47-ZHBZ-ZLXCZ', 'G50.0-04.0200x005', 'G50.0-04.2x05', 'G50-04.0200x007', 'G50-04.0200x008', 'G50-04.0702', 'G50-04.4100x003', 'G50-04.4101', 'G50-04.4102', 'G50-null', 'G50-ZHBZ-ZLXSS', 'G50-ZHBZ-ZLXCZ', 'G51-04.4203', 'G51-04.4204', 'G51-04.4205', 'G51-ZHBZ-ZDXCZ', 'G51-null', 'G51-ZHBZ-ZLXSS', 'G51-ZHBZ-ZLXCZ', 'G52.1-null', 'G52.7-null', 'G52.8-null', 'G52.9-null', 'G52-ZHBZ-ZLXCZ', 'G54.8-04.2x05', 'G54-04.4900x042', 'G54-null', 'G54-ZHBZ-ZLXSS', 'G54-ZHBZ-ZLXCZ', 'G56-04.4300', 'G56-04.4900x042', 'G56-04.4900x043', 'G56-04.4907', 'G56-04.4908', 'G56-04.4908,04.6x00x014', 'G56-04.6x00x014', 'G56-null', 'G56-ZHBZ-ZLXSS', 'G56-ZHBZ-ZLXCZ', 'G57-null', 'G58-null', 'G58-ZHBZ-ZLXCZ', 'G60.8-null', 'G61.0-03.3101', 'G61.0-null', 'G62.8-null', 'G62.9-null', 'G62-03.3101', 'G62-ZHBZ-ZLXCZ', 'G70.0-null', 'G70.9-null', 'G71-null', 'G72.3-null', 'G80-null', 'G80-ZHBZ-ZLXCZ', 'G81.9-94.2901', 'G81-93.9500', 'G81-ZHBZ-ZDXCZ', 'G81-null', 'G81-ZHBZ-ZLXSS', 'G81-ZHBZ-ZLXCZ', 'G82.0-null', 'G82.1-null', 'G82.2-null', 'G82.3-null', 'G82.4-null', 'G82.5-null', 'G82-null', 'G82-ZHBZ-ZLXSS', 'G82-ZHBZ-ZLXCZ', 'G83-null', 'G83-ZHBZ-ZLXSS', 'G83-ZHBZ-ZLXCZ', 'G90-05.3100x006', 'G90-ZHBZ-ZDXCZ', 'G90-null', 'G91.0-03.3101', 'G91.0-null', 'G91.1-null', 'G91.8-null', 'G91.9-03.3101', 'G91.9-null', 'G91-02.3400x002', 'G91-02.3401', 'G91-02.3405', 'G91-ZHBZ-ZDXCZ', 'G91-ZHBZ-ZLXSS', 'G91-ZHBZ-ZLXCZ', 'G92.x-93.9500', 'G92.x-null', 'G92-ZHBZ-ZLXCZ', 'G93.0-null', 'G93.1-96.7101', 'G93.1-null', 'G93.2-03.3101', 'G93.2-null', 'G93.4-03.3101', 'G93.4-88.4101', 'G93.4-null', 'G93.5-96.7101', 'G93.5-null', 'G93.6-null', 'G93.8-03.3101', 'G93.8-null', 'G93.9-null', 'G93-01.5902', 'G93-93.9000x002', 'G93-96.7101', 'G93-96.7201', 'G93-null', 'G93-ZHBZ-ZDXCZ', 'G93-ZHBZ-ZLXSS', 'G93-ZHBZ-ZLXCZ', 'G95-03.4x03', 'G95-null', 'G95-ZHBZ-ZLXSS', 'G96-02.1208', 'G96-null', 'G97.8-null', 'H00.0-null', 'H00.1-08.2000x006', 'H00.1-08.2100', 'H01.0-null', 'H01.9-null', 'H02.4-08.3200x001', 'H02.9-08.2300x001', 'H02-08.2000x006', 'H02-08.2200x003', 'H02-08.2400x001', 'H02-08.3101', 'H02-08.3300x001', 'H02-08.3800', 'H02-08.4202', 'H02-08.4203', 'H02-08.4302', 'H02-08.4401', 'H02-08.4902', 'H02-null', 'H02-ZHBZ-ZLXSS', 'H02-ZHBZ-ZLXCZ', 'H04.0-null', 'H04.1-null', 'H04.3-null', 'H04.4-null', 'H04.5-null', 'H04-09.4401', 'H04-09.4403', 'H04-09.4404', 'H04-09.6x01', 'H04-09.7300x004', 'H04-09.8100', 'H04-09.8100x004', 'H04-ZHBZ-ZLXSS', 'H05-16.9200', 'H05-16.9300x003', 'H05-null', 'H05-ZHBZ-ZLXSS', 'H10.3-null', 'H10.9-null', 'H11.0-10.4401', 'H11.0-10.4903', 'H11.0-11.3200', 'H11.0-11.3201', 'H11.0-11.3203', 'H11.0-11.3900x001', 'H11.0-11.3901', 'H11.0-11.3901,10.5x01', 'H11.0-null', 'H11.2-10.5x01', 'H11.3-null', 'H11.4-10.3101', 'H11.9-10.3101', 'H11.9-10.3101,10.4903', 'H11.9-null', 'H11-null', 'H11-ZHBZ-ZLXSS', 'H15.0-null', 'H16-11.6400x002', 'H16-null', 'H16-ZHBZ-ZLXSS', 'H16-ZHBZ-ZLXCZ', 'H18-null', 'H18-ZHBZ-ZLXSS', 'H20.0-null', 'H20.1-null', 'H20.9-null', 'H20-10.9100', 'H20-14.7903', 'H21-null', 'H25.0-13.7000', 'H25.1-13.7000', 'H25.9-12.5900x001', 'H25.9-12.9101', 'H25.9-12.9903', 'H25.9-13.7000', 'H25-13.4100x001', 'H25-13.4100x001,11.3201,13.7100x001', 'H25-13.4100x001,11.3900x001,13.7100x001', 'H25-13.4100x001,12.5900x001,13.7100x001', 'H25-13.4100x001,12.6400x003,13.7100x001', 'H25-13.4100x001,13.7000', 'H25-13.4100x001,13.7100x001', 'H25-13.4100x001,13.7100x001,12.3500', 'H25-13.4100x001,13.7100x001,13.9003', 'H25-13.4100x001,13.7100x001,14.7903', 'H25-13.5900x001', 'H25-13.5900x001,13.7100x001', 'H25-13.7100x001', 'H25-13.7200x001', 'H25-14.7903', 'H25-null', 'H25-ZHBZ-ZLXSS', 'H26.2-12.6400x003', 'H26.2-12.9903', 'H26.2-13.7000', 'H26.9-13.7000', 'H26-13.4100x001', 'H26-13.4100x001,13.7100x001,12.5900x001', 'H26-13.4100x001,13.7100x001,13.9003', 'H26-13.4100x001,13.7100x001,14.6x02', 'H26-13.4100x001,13.7100x001,14.7903', 'H26-13.5900x001', 'H26-13.7100x001', 'H26-14.7903', 'H26-null', 'H26-ZHBZ-ZLXSS', 'H27.0-13.7200x001', 'H27.0-13.9000x009', 'H27.0-13.9002', 'H27.1-13.1902', 'H27.1-13.4100x001', 'H27.1-13.4100x001,13.7100x001,13.9003', 'H27.1-13.5900x001', 'H27.1-13.7100x001', 'H27.1-14.7100x001', 'H27.1-14.7401', 'H27.1-null', 'H27-ZHBZ-ZLXSS', 'H30-null', 'H31.8-14.7903', 'H33.0-12.8404', 'H33.0-12.8703', 'H33.0-13.4100x001', 'H33.0-14.2900x002', 'H33.0-14.4100', 'H33.0-14.4900x001', 'H33.0-14.5902', 'H33.0-14.5904', 'H33.0-null', 'H33.2-14.5400x001', 'H33.2-14.5902', 'H33.2-14.7501', 'H33.2-null', 'H33.5-14.5902', 'H33-12.8801', 'H33-14.7401', 'H33-14.7401,14.2900x002,14.5400x001,14.7501', 'H33-null', 'H33-ZHBZ-ZLXSS', 'H33-ZHBZ-ZLXCZ', 'H34-12.9101,14.7903', 'H34-14.2402', 'H34-14.7903', 'H34-null', 'H34-ZHBZ-ZLXCZ', 'H35.0-null', 'H35.3-12.9101', 'H35.3-13.4100x001', 'H35.3-13.7100x001', 'H35.3-14.2900x002', 'H35.3-14.2900x004', 'H35.3-null', 'H35.5-null', 'H35.6-null', 'H35.7-null', 'H35.8-null', 'H35.9-null', 'H35-14.7401', 'H35-14.7401,13.4100x001,13.7100x001,14.2900x002', 'H35-14.7401,14.2900x002,14.2402,13.4100x001,13.7100x001', 'H35-14.7401,14.3901', 'H35-14.7903', 'H35-14.7903,14.2402', 'H35-null', 'H35-ZHBZ-ZLXSS', 'H35-ZHBZ-ZLXCZ', 'H40.0-null', 'H40.1-null', 'H40.2-12.5200x001', 'H40.2-12.5900x001', 'H40.2-12.9903', 'H40.2-13.7000', 'H40.2-null', 'H40.4-null', 'H40.5-12.9903', 'H40.5-14.7100x001', 'H40.5-null', 'H40.9-12.5200x001', 'H40.9-null', 'H40-12.1101', 'H40-12.1403', 'H40-12.1404', 'H40-12.5400', 'H40-12.5900x001,13.4100x001,13.7100x001', 'H40-12.6400x003', 'H40-12.6400x003,12.1403,12.9101,12.9903', 'H40-12.6400x003,13.4100x001,13.7100x001', 'H40-12.6704', 'H40-12.7200', 'H40-12.9101', 'H40-13.4100x001', 'H40-14.7903', 'H40-null', 'H40-ZHBZ-ZLXSS', 'H43.1-13.4100x001', 'H43.1-13.7100x001', 'H43.1-14.2900x002', 'H43.1-14.7901', 'H43.1-14.7903', 'H43.1-null', 'H43.3-13.4100x001', 'H43.3-null', 'H43-14.2402', 'H43-14.7100x001', 'H43-14.7401', 'H43-14.7401,13.4100x001,13.7100x001,14.2402,14.2900x002', 'H43-14.7401,13.4100x001,13.7100x001,14.7903', 'H43-14.7401,14.2402,14.2900x002,14.7501,14.7903', 'H43-14.7401,14.2402,14.2900x002,14.7903', 'H43-14.7401,14.2900x002,13.4100x001,13.7100x001,14.7501', 'H43-14.7401,14.7903', 'H43-null', 'H43-ZHBZ-ZLXSS', 'H43-ZHBZ-ZLXCZ', 'H44.0-14.7401', 'H44.0-null', 'H44.1-null', 'H44.5-16.3900x001', 'H44-14.7903', 'H44-16.3100x001', 'H44-ZHBZ-ZLXSS', 'H46.x-null', 'H47.0-null', 'H47.1-null', 'H47.2-null', 'H47.3-null', 'H47-14.7903', 'H47-ZHBZ-ZLXSS', 'H49-null', 'H50.0-15.2200', 'H50.0-null', 'H50.1-10.4903', 'H50.1-null', 'H50.3-15.2200', 'H50.3-null', 'H50-15.1100', 'H50-15.2200,15.1100', 'H50-15.3x01', 'H50-15.4x01', 'H50-ZHBZ-ZLXSS', 'H52.7-null', 'H52-ZHBZ-ZLXSS', 'H53-null', 'H59-ZHBZ-ZLXSS', 'H60-18.0201', 'H60-18.2900x009', 'H60-null', 'H60-ZHBZ-ZLXSS', 'H61-18.0901', 'H61-18.2100x006', 'H61-18.2101', 'H61-18.2900x003', 'H61-18.2900x009', 'H61-null', 'H61-ZHBZ-ZLXSS', 'H65-20.0100x005', 'H65-20.0100x006', 'H65-20.0100x006,20.2301', 'H65-20.0901', 'H65-20.0902', 'H65-null', 'H65-ZHBZ-ZLXSS', 'H66.3-18.6x01', 'H66.3-19.2901', 'H66.3-19.3x00x002', 'H66.3-19.3x01', 'H66.9-19.2901', 'H66.9-19.3x00x002', 'H66.9-20.0100x006', 'H66-19.4x00x002', 'H66-19.4x00x004', 'H66-19.4x00x005', 'H66-19.4x00x005,18.3900x004', 'H66-19.4x01', 'H66-19.4x01,18.3900x004', 'H66-19.5200', 'H66-20.4901', 'H66-null', 'H66-ZHBZ-ZLXSS', 'H70-null', 'H70-ZHBZ-ZLXSS', 'H71.x-19.3x00x002', 'H71.x-19.3x01', 'H71.x-19.4x00x005', 'H71.x-19.4x01', 'H71.x-19.5200', 'H71.x-null', 'H71-20.4901', 'H72-19.4x00x004', 'H72-19.4x01', 'H72-null', 'H72-ZHBZ-ZLXSS', 'H73-null', 'H74-null', 'H74-ZHBZ-ZLXSS', 'H81-20.0902', 'H81-ZHBZ-ZDXCZ', 'H81-null', 'H81-ZHBZ-ZLXSS', 'H81-ZHBZ-ZLXCZ', 'H83-null', 'H90-20.0902', 'H90-20.9601', 'H90-null', 'H90-ZHBZ-ZLXSS', 'H90-ZHBZ-ZLXCZ', 'H91-20.0902', 'H91-93.9500', 'H91-null', 'H91-ZHBZ-ZLXSS', 'H91-ZHBZ-ZLXCZ', 'H93.1-93.9500', 'H93-20.0902', 'H93-20.5100x002', 'H93-null', 'H93-ZHBZ-ZLXSS', 'H93-ZHBZ-ZLXCZ', 'I00-null', 'I05-35.2401', 'I05-ZHBZ-ZDXCZ', 'I05-null', 'I07.1-null', 'I07.9-null', 'I07-ZHBZ-ZDXCZ', 'I07-ZHBZ-ZLXCZ', 'I08-35.2401', 'I08-ZHBZ-ZDXCZ', 'I08-null', 'I08-ZHBZ-ZLXCZ', 'I09-null', 'I10-06.1101', 'I10-ZHBZ-ZDXCZ', 'I10-null', 'I10-ZHBZ-ZLXSS', 'I10-ZHBZ-ZLXCZ', 'I11-88.5500', 'I11-null', 'I11-ZHBZ-ZLXCZ', 'I12-null', 'I15-null', 'I15-ZHBZ-ZLXSS', 'I15-ZHBZ-ZLXCZ', 'I20.0-36.1000x001', 'I20.0-36.9900x006', 'I20-00.2400x001', 'I20-00.6600x004', 'I20-00.6600x004,00.2400x001', 'I20-00.6601', 'I20-00.6601,00.2400x001', 'I20-00.6601,00.2400x001,00.6600x004', 'I20-00.6601,00.4100', 'I20-36.0601', 'I20-36.0601,00.2400x001,00.6600x004', 'I20-36.0601,00.6600x004,00.6601', 'I20-36.0700', 'I20-36.0700,00.2400x001', 'I20-36.0700,00.2400x001,00.6600x004', 'I20-36.0700,00.2400x001,00.6601', 'I20-36.0700,00.4600', 'I20-36.0700,00.6600x004,00.6601', 'I20-36.0700,00.6600x004,38.2400', 'I20-36.0700,00.6601', 'I20-36.0700x004', 'I20-36.0700x004,00.6600x004', 'I20-36.1100', 'I20-36.1200', 'I20-36.1300', 'I20-36.1300,36.1500', 'I20-36.1300,39.6100', 'I20-36.1400', 'I20-36.1400,36.1500', 'I20-36.1400,96.7101', 'I20-44.1401', 'I20-88.5500', 'I20-88.5500,00.5902', 'I20-88.5500,88.4100', 'I20-88.5500,88.4101', 'I20-88.5500,88.4901', 'I20-88.5600', 'I20-88.5600,00.2400x001', 'I20-88.5600,88.4101', 'I20-88.5701', 'I20-ZHBZ-ZDXCZ', 'I20-null', 'I20-ZHBZ-ZLXSS', 'I20-ZHBZ-ZLXCZ', 'I21.0-96.0400', 'I21.0-null', 'I21.1-null', 'I21.2-null', 'I21.3-null', 'I21.4-96.0400', 'I21.4-96.7101', 'I21.4-null', 'I21.9-96.0400,96.7101', 'I21.9-96.7101', 'I21.9-null', 'I21-00.2400x001', 'I21-00.6600x004', 'I21-00.6601', 'I21-00.6601,00.2400x001', 'I21-00.6601,00.4100', 'I21-17.5500x003', 'I21-36.0400', 'I21-36.0601', 'I21-36.0700', 'I21-36.0700,00.2400x001', 'I21-36.0700,00.2400x001,00.6600x004', 'I21-36.0700,00.4600', 'I21-36.0700,00.6600x004', 'I21-36.0700,00.6600x004,00.6601', 'I21-36.0700,00.6601', 'I21-37.6101', 'I21-39.6500', 'I21-88.5500', 'I21-88.5600', 'I21-88.5701', 'I21-93.9000x002', 'I21-ZHBZ-ZDXCZ', 'I21-ZHBZ-ZLXSS', 'I21-ZHBZ-ZLXCZ', 'I24-00.6600x004', 'I24-00.6601', 'I24-36.0601', 'I24-36.0700', 'I24-88.5500', 'I24-88.5600', 'I24-ZHBZ-ZDXCZ', 'I24-null', 'I24-ZHBZ-ZLXSS', 'I24-ZHBZ-ZLXCZ', 'I25.1-34.9101', 'I25.1-36.9900x006', 'I25.1-86.0600x004', 'I25.1-93.9500', 'I25.1-96.0400', 'I25.1-96.7101', 'I25-00.2400x001', 'I25-00.6600x004', 'I25-00.6601', 'I25-34.0401', 'I25-36.0601', 'I25-36.0700', 'I25-36.1300', 'I25-36.1400', 'I25-39.9500', 'I25-39.9500x007', 'I25-88.5000', 'I25-88.5500', 'I25-88.5600', 'I25-88.5701', 'I25-93.9000x002', 'I25-ZHBZ-ZDXCZ', 'I25-null', 'I25-ZHBZ-ZLXSS', 'I25-ZHBZ-ZLXCZ', 'I26.0-null', 'I26.9-88.4300', 'I26.9-88.5102', 'I26.9-96.7101', 'I26.9-null', 'I26-38.7x04', 'I26-38.7x04,88.4300,88.5102,99.1007', 'I26-38.7x04,88.5102', 'I26-ZHBZ-ZDXCZ', 'I26-ZHBZ-ZLXSS', 'I26-ZHBZ-ZLXCZ', 'I27.9-93.9000x002', 'I27-ZHBZ-ZDXCZ', 'I27-null', 'I27-ZHBZ-ZLXCZ', 'I30.9-null', 'I31-37.0x00x002', 'I31-37.0x01', 'I31-ZHBZ-ZDXCZ', 'I31-null', 'I31-ZHBZ-ZLXSS', 'I31-ZHBZ-ZLXCZ', 'I33.0-null', 'I34-35.1201', 'I34-35.2301', 'I34-35.2401', 'I34-88.5500', 'I34-ZHBZ-ZDXCZ', 'I34-null', 'I34-ZHBZ-ZLXSS', 'I34-ZHBZ-ZLXCZ', 'I35-35.0502', 'I35-35.2101', 'I35-35.2101,39.6100', 'I35-35.2101,39.6100,96.7101', 'I35-35.2201', 'I35-35.2201,39.6100', 'I35-38.4503', 'I35-88.5500', 'I35-ZHBZ-ZDXCZ', 'I35-null', 'I35-ZHBZ-ZLXSS', 'I35-ZHBZ-ZLXCZ', 'I36-null', 'I38-88.5500', 'I38-ZHBZ-ZDXCZ', 'I38-null', 'I40.0-39.6500', 'I40.0-null', 'I40.9-null', 'I40-null', 'I40-ZHBZ-ZLXCZ', 'I42-88.5500', 'I42-88.5600', 'I42-ZHBZ-ZDXCZ', 'I42-null', 'I42-ZHBZ-ZLXSS', 'I42-ZHBZ-ZLXCZ', 'I44.0-null', 'I44.1-null', 'I44.2-37.8001', 'I44.2-null', 'I44.3-null', 'I44.4-null', 'I44.6-null', 'I44-37.8000x001', 'I44-37.8101', 'I44-37.8301', 'I44-37.8301,88.5500', 'I44-37.8701', 'I44-ZHBZ-ZDXCZ', 'I44-ZHBZ-ZLXCZ', 'I45.1-null', 'I45.5-null', 'I45.6-null', 'I45.9-null', 'I45-37.3401', 'I45-37.8301', 'I45-ZHBZ-ZDXCZ', 'I45-ZHBZ-ZLXSS', 'I45-ZHBZ-ZLXCZ', 'I46.0-39.6500', 'I46.0-96.7101', 'I46.0-null', 'I46.1-39.6500', 'I46.1-99.6000', 'I46.1-null', 'I46.9-96.0400', 'I46.9-96.0400,96.7101', 'I46.9-96.7101', 'I46.9-99.6000', 'I46.9-null', 'I46-ZHBZ-ZDXCZ', 'I46-ZHBZ-ZLXCZ', 'I47.1-88.5600', 'I47.1-null', 'I47.2-99.6201', 'I47.2-null', 'I47.9-null', 'I47-37.3302', 'I47-37.3401', 'I47-88.5500', 'I47-ZHBZ-ZDXCZ', 'I47-ZHBZ-ZLXCZ', 'I48-37.3302', 'I48-37.3401,37.2600x001', 'I48-37.3401,37.9000x001', 'I48-37.9000x001', 'I48-88.5500', 'I48-88.5600', 'I48-99.6201', 'I48-ZHBZ-ZDXCZ', 'I48-null', 'I48-ZHBZ-ZLXSS', 'I48-ZHBZ-ZLXCZ', 'I49.3-37.2600x001', 'I49.5-37.8101', 'I49-37.3302', 'I49-37.3401', 'I49-37.8000x001', 'I49-37.8301', 'I49-37.8701', 'I49-88.5500', 'I49-88.5600', 'I49-ZHBZ-ZDXCZ', 'I49-null', 'I49-ZHBZ-ZLXSS', 'I49-ZHBZ-ZLXCZ', 'I50.0-36.0700', 'I50.0-99.6000', 'I50.1-00.6601', 'I50.1-36.0601', 'I50.1-93.9000', 'I50.1-99.6000', 'I50.9-00.2800', 'I50.9-00.6601', 'I50.9-93.9000', 'I50.9-96.0400,96.7101', 'I50.9-99.6000', 'I50-00.6600x004', 'I50-34.0401', 'I50-34.9101', 'I50-34.9103', 'I50-37.6101', 'I50-38.9501', 'I50-38.9502', 'I50-38.9502,39.9500x007', 'I50-39.6500', 'I50-39.9500', 'I50-39.9500x007', 'I50-39.9501', 'I50-54.9101', 'I50-54.9800', 'I50-88.5500', 'I50-88.5600', 'I50-88.5701', 'I50-93.9000x002', 'I50-93.9000x003', 'I50-96.0400', 'I50-96.7101', 'I50-96.7201', 'I50-ZHBZ-ZDXCZ', 'I50-null', 'I50-ZHBZ-ZLXSS', 'I50-ZHBZ-ZLXCZ', 'I51-88.5500', 'I51-ZHBZ-ZDXCZ', 'I51-null', 'I51-ZHBZ-ZLXSS', 'I51-ZHBZ-ZLXCZ', 'I60.0-null', 'I60.1-null', 'I60.2-39.5102', 'I60.2-null', 'I60.3-null', 'I60.4-null', 'I60.6-null', 'I60.7-88.4101', 'I60.7-96.0400,96.7101', 'I60.7-null', 'I60.8-88.4101', 'I60.8-null', 'I60.9-01.3900x009', 'I60.9-88.4101', 'I60.9-null', 'I60-03.3101', 'I60-39.5100x007', 'I60-39.5103', 'I60-39.5104', 'I60-39.5107', 'I60-39.7203', 'I60-39.7205', 'I60-39.7503', 'I60-88.4100', 'I60-96.7101', 'I60-96.7201', 'I60-ZHBZ-ZDXCZ', 'I60-ZHBZ-ZLXSS', 'I60-ZHBZ-ZLXCZ', 'I61.0-01.3104', 'I61.0-96.0400,96.7101', 'I61.0-96.7101', 'I61.0-null', 'I61.1-01.2413', 'I61.1-96.0400', 'I61.1-96.7101', 'I61.1-null', 'I61.2-96.0400', 'I61.2-null', 'I61.3-96.7101', 'I61.3-null', 'I61.4-96.0400,96.7101', 'I61.4-96.7101', 'I61.4-null', 'I61.5-null', 'I61.6-null', 'I61.8-01.3905', 'I61.8-96.0400', 'I61.8-96.0400,96.7101', 'I61.8-null', 'I61.9-96.0400', 'I61.9-96.7101', 'I61.9-null', 'I61-01.0900x006', 'I61-01.0900x007', 'I61-01.0900x009', 'I61-01.0901', 'I61-01.2408', 'I61-01.2409', 'I61-01.3900x009', 'I61-03.3101', 'I61-31.1x00x005', 'I61-88.4101', 'I61-96.7201', 'I61-null', 'I61-ZHBZ-ZDXCZ', 'I61-ZHBZ-ZLXSS', 'I61-ZHBZ-ZLXCZ', 'I62.0-01.2408', 'I62.0-null', 'I62.1-null', 'I62.9-null', 'I62-01.0900x004', 'I62-01.0900x006', 'I62-01.0901', 'I62-01.2409', 'I62-01.3104', 'I62-01.3105', 'I62-01.3108', 'I62-ZHBZ-ZDXCZ', 'I62-ZHBZ-ZLXSS', 'I62-ZHBZ-ZLXCZ', 'I63.5-39.9500', 'I63.5-93.9500', 'I63.5-96.0400', 'I63.5-96.7101,96.0400', 'I63.5-99.1000x010', 'I63.8-00.2800', 'I63.9-33.2403', 'I63.9-38.0201', 'I63.9-39.9500', 'I63.9-96.0400', 'I63-00.6101', 'I63-00.6102', 'I63-00.6200x005', 'I63-00.6200x009', 'I63-00.6201', 'I63-00.6300', 'I63-00.6301', 'I63-00.6400x009', 'I63-00.6400x013', 'I63-00.6500x008', 'I63-00.6500x014', 'I63-00.6501', 'I63-03.3101', 'I63-05.3100x006', 'I63-38.1200x003', 'I63-39.7400x002', 'I63-39.7401', 'I63-88.4101', 'I63-88.5500', 'I63-94.2901', 'I63-96.7101', 'I63-96.7201', 'I63-99.1005', 'I63-99.1008', 'I63-99.1008,88.4101', 'I63-99.1009', 'I63-99.6000', 'I63-ZHBZ-ZDXCZ', 'I63-null', 'I63-ZHBZ-ZLXSS', 'I63-ZHBZ-ZLXCZ', 'I64.x-99.1005', 'I64.x-null', 'I64-ZHBZ-ZLXCZ', 'I65.2-00.6200x009', 'I65.2-39.5900x006', 'I65.2-93.9500', 'I65-00.6101', 'I65-00.6102', 'I65-00.6301', 'I65-00.6400x009', 'I65-38.1200x003', 'I65-38.1200x003,88.4101', 'I65-88.4101', 'I65-ZHBZ-ZDXCZ', 'I65-null', 'I65-ZHBZ-ZLXSS', 'I65-ZHBZ-ZLXCZ', 'I66.2-93.9500', 'I66.9-93.9500', 'I66.9-99.1005', 'I66-00.6200x005', 'I66-88.4101', 'I66-ZHBZ-ZDXCZ', 'I66-null', 'I66-ZHBZ-ZLXSS', 'I66-ZHBZ-ZLXCZ', 'I67.1-00.6500x008', 'I67.1-39.5104', 'I67.6-03.3101', 'I67.8-03.3101', 'I67.8-94.2901', 'I67-03.3101', 'I67-39.2800x002', 'I67-39.2801', 'I67-39.2801,88.4101', 'I67-39.5100x007', 'I67-39.5103', 'I67-39.7203', 'I67-39.7205', 'I67-39.7205+39.7503', 'I67-39.7503', 'I67-88.4101', 'I67-ZHBZ-ZDXCZ', 'I67-null', 'I67-ZHBZ-ZLXSS', 'I67-ZHBZ-ZLXCZ', 'I69-null', 'I69-ZHBZ-ZDXCZ', 'I69-ZHBZ-ZLXSS', 'I69-ZHBZ-ZLXCZ', 'I70.1-88.4500', 'I70.2-38.0800x002', 'I70.2-39.5005', 'I70.2-39.7900x042', 'I70-39.5000x031', 'I70-39.5004', 'I70-84.1701', 'I70-86.2200x011', 'I70-86.2203', 'I70-88.4800x005', 'I70-88.5500', 'I70-ZHBZ-ZDXCZ', 'I70-null', 'I70-ZHBZ-ZLXSS', 'I70-ZHBZ-ZLXCZ', 'I71.0-39.7302', 'I71.0-null', 'I71.2-null', 'I71.3-null', 'I71.4-39.7101', 'I71.4-null', 'I71.9-null', 'I71-38.4500x013,39.6100', 'I71-38.4503', 'I71-38.4504', 'I71-39.7102', 'I71-39.7300x003', 'I71-39.7301', 'I71-39.7303', 'I71-ZHBZ-ZDXCZ', 'I71-ZHBZ-ZLXSS', 'I71-ZHBZ-ZLXCZ', 'I72.0-00.6500x008', 'I72.0-39.7203', 'I72.0-39.7503', 'I72.0-88.4101', 'I72.6-88.4101', 'I72-39.7205', 'I72-ZHBZ-ZDXCZ', 'I72-null', 'I72-ZHBZ-ZLXSS', 'I72-ZHBZ-ZLXCZ', 'I73.0-null', 'I73.1-null', 'I73.8-null', 'I73.9-null', 'I73-ZHBZ-ZLXSS', 'I74.0-null', 'I74.2-null', 'I74.3-39.7900x042', 'I74.3-88.4800x005', 'I74.3-null', 'I74.5-null', 'I74.8-39.9008', 'I74.8-null', 'I74-38.0302', 'I74-38.0801', 'I74-39.5000x031,88.4800x005', 'I74-ZHBZ-ZDXCZ', 'I74-ZHBZ-ZLXSS', 'I74-ZHBZ-ZLXCZ', 'I77.0-null', 'I77.1-39.5001', 'I77.1-88.4101', 'I77.1-null', 'I77.6-null', 'I77.8-null', 'I77-39.5000x025', 'I77-39.5000x032', 'I77-null', 'I77-ZHBZ-ZDXCZ', 'I77-ZHBZ-ZLXSS', 'I77-ZHBZ-ZLXCZ', 'I80.0-null', 'I80.2-38.0900x001', 'I80.2-39.5007', 'I80.2-39.7900x043', 'I80.2-88.6600x002', 'I80.2-null', 'I80.3-38.5900x010', 'I80.3-88.6600x002', 'I80.3-null', 'I80.9-null', 'I80-38.5901', 'I80-38.7x04', 'I80-38.7x04,39.4902', 'I80-38.7x04,39.5000x026', 'I80-38.7x04,39.7900x043', 'I80-38.7x04,88.6600x002', 'I80-38.7x04,99.1003', 'I80-39.4902', 'I80-88.5102', 'I80-ZHBZ-ZDXCZ', 'I80-ZHBZ-ZLXSS', 'I80-ZHBZ-ZLXCZ', 'I81.x-null', 'I82.0-null', 'I82.2-null', 'I82.8-null', 'I82.9-null', 'I82-39.5000x011,88.5102', 'I82-ZHBZ-ZDXCZ', 'I82-ZHBZ-ZLXSS', 'I83-38.5000', 'I83-38.5900x003', 'I83-38.5900x003,38.5900x005,39.9200', 'I83-38.5900x003,38.5903,39.9200', 'I83-38.5900x003,39.7900x072', 'I83-38.5900x003,39.9200', 'I83-38.5900x005', 'I83-38.5900x008', 'I83-38.5900x010', 'I83-38.5900x010,38.5900x005,39.9200', 'I83-38.5900x010,38.5903', 'I83-38.5900x010,39.9200,88.6600x002', 'I83-38.5901', 'I83-38.5901,39.7900x072', 'I83-38.5901,39.9200', 'I83-38.5901,88.6600x002', 'I83-38.5902', 'I83-38.5903', 'I83-39.7900x072', 'I83-39.9200', 'I83-39.9200,88.6600x002', 'I83-88.6600x002', 'I83-null', 'I83-ZHBZ-ZLXSS', 'I83-ZHBZ-ZLXCZ', 'I85-42.9100x002', 'I85-44.1300x001', 'I85-null', 'I85-ZHBZ-ZLXCZ', 'I86.1-null', 'I86.4-null', 'I86.8-null', 'I86-44.1300x001', 'I86-63.1x00x004', 'I86-63.1x00x005', 'I86-63.1x01', 'I86-63.1x03', 'I86-ZHBZ-ZDXCZ', 'I86-ZHBZ-ZLXSS', 'I86-ZHBZ-ZLXCZ', 'I87.1-38.7x04', 'I87.1-88.6600x002', 'I87.1-null', 'I87.2-39.7900x072', 'I87.2-88.6600x002', 'I87.2-null', 'I87.8-null', 'I87-38.5900x003,88.6600x002', 'I87-38.5900x005,39.9200', 'I87-38.5900x010', 'I87-39.5000x025', 'I87-39.5007,39.9000x011,88.6600x002', 'I87-ZHBZ-ZDXCZ', 'I87-ZHBZ-ZLXSS', 'I87-ZHBZ-ZLXCZ', 'I88.0-44.1300x001', 'I88-40.1101', 'I88-ZHBZ-ZDXCZ', 'I88-null', 'I88-ZHBZ-ZLXSS', 'I89.0-null', 'I89.1-null', 'I89.8-null', 'I95.1-null', 'I95.2-null', 'I95.9-null', 'I97.1-null', 'J00-null', 'J01-null', 'J02-null', 'J03-28.2x00x002', 'J03-28.2x03', 'J03-null', 'J03-ZHBZ-ZLXCZ', 'J04-null', 'J05-null', 'J06-ZHBZ-ZDXCZ', 'J06-null', 'J06-ZHBZ-ZLXSS', 'J06-ZHBZ-ZLXCZ', 'J10-null', 'J10-ZHBZ-ZLXCZ', 'J11-null', 'J12.9-33.2403', 'J12-ZHBZ-ZDXCZ', 'J12-null', 'J12-ZHBZ-ZLXCZ', 'J13-33.2403', 'J13-null', 'J14-null', 'J15.6-96.7201', 'J15.9-39.9500', 'J15.9-86.0600x004', 'J15.9-96.0400', 'J15.9-96.7201', 'J15-03.3101', 'J15-33.2200x003', 'J15-33.2302', 'J15-33.2400x001', 'J15-33.2400x002', 'J15-33.2400x002,33.2302', 'J15-33.2403', 'J15-33.2600x002', 'J15-34.0401', 'J15-34.9101', 'J15-34.9103', 'J15-41.3800x001', 'J15-93.9000', 'J15-93.9000x002', 'J15-93.9000x003', 'J15-96.7101', 'J15-ZHBZ-ZDXCZ', 'J15-null', 'J15-ZHBZ-ZLXSS', 'J15-ZHBZ-ZLXCZ', 'J16-null', 'J18.0-33.2302', 'J18.0-33.2403', 'J18.0-null', 'J18.1-33.2302', 'J18.1-33.2400x002', 'J18.1-33.2403', 'J18.1-null', 'J18.2-33.2403', 'J18.2-null', 'J18.8-33.2302', 'J18.8-33.2400x002', 'J18.8-33.2403', 'J18.8-null', 'J18.9-33.2302', 'J18.9-33.2302,33.2403', 'J18.9-33.2400x002', 'J18.9-33.2403', 'J18.9-33.2403,34.0401', 'J18.9-33.2403,93.9000x002', 'J18.9-33.2403,93.9000x003', 'J18.9-33.9903', 'J18.9-39.6500', 'J18.9-39.9500', 'J18.9-96.0400', 'J18.9-96.0400,33.2200x003,96.7201', 'J18.9-96.0400,33.2403', 'J18.9-96.0400,96.7201', 'J18.9-96.7101,33.2403', 'J18.9-99.6000', 'J18.9-null', 'J18-33.2200x003', 'J18-33.2405', 'J18-33.2600x001', 'J18-33.2600x002', 'J18-34.0401', 'J18-34.9101', 'J18-34.9103', 'J18-93.9000', 'J18-93.9000x002', 'J18-93.9000x003', 'J18-96.7101', 'J18-96.7201', 'J18-96.7201,33.2200x003', 'J18-96.7201,33.2403', 'J18-ZHBZ-ZDXCZ', 'J18-ZHBZ-ZLXSS', 'J18-ZHBZ-ZLXCZ', 'J20-ZHBZ-ZDXCZ', 'J20-null', 'J20-ZHBZ-ZLXCZ', 'J21-null', 'J22-ZHBZ-ZDXCZ', 'J22-null', 'J22-ZHBZ-ZLXCZ', 'J30.4-04.0205', 'J30-04.0300x013', 'J30-null', 'J30-ZHBZ-ZLXSS', 'J30-ZHBZ-ZLXCZ', 'J31.0-null', 'J31.1-null', 'J31.2-null', 'J31-21.5x00x004', 'J31-21.6900x009', 'J31-21.6903', 'J31-21.6904', 'J31-21.8400x002', 'J31-21.8700x008', 'J31-ZHBZ-ZDXCZ', 'J31-ZHBZ-ZLXSS', 'J32.9-21.5x00', 'J32.9-21.8400x003', 'J32.9-22.5102', 'J32.9-28.6x00x001', 'J32.9-28.6x01', 'J32-21.3102', 'J32-21.3104', 'J32-21.5x00x004', 'J32-21.6900x009', 'J32-21.6902', 'J32-21.6903', 'J32-21.6904', 'J32-21.8400x002', 'J32-21.8700x008', 'J32-22.2x01', 'J32-22.3900x002', 'J32-22.5300', 'J32-22.5300x004', 'J32-22.5300x004,21.3102', 'J32-22.5300x004,21.3102,21.6904', 'J32-22.5300x004,21.5x00x004', 'J32-22.5300x004,21.6904', 'J32-22.5300x004,21.8400x002', 'J32-22.5300x004,21.8700x008', 'J32-22.5300x004,22.6002', 'J32-22.5300x004,22.6201', 'J32-22.5301', 'J32-22.5301,21.8700x008', 'J32-22.6001', 'J32-22.6002', 'J32-22.6002,21.3102,21.6903', 'J32-22.6002,21.6904', 'J32-22.6002,21.8400x002,21.8700x008', 'J32-22.6201', 'J32-ZHBZ-ZDXCZ', 'J32-null', 'J32-ZHBZ-ZLXSS', 'J32-ZHBZ-ZLXCZ', 'J33.8-22.5300x004', 'J33.9-22.5300x004', 'J33.9-22.5301', 'J33.9-null', 'J33-21.3102', 'J33-21.3104', 'J33-22.6002', 'J33-null', 'J33-ZHBZ-ZLXSS', 'J34.0-null', 'J34.1-22.2x01', 'J34.1-null', 'J34.2-21.3200x008', 'J34.2-null', 'J34.3-null', 'J34.8-null', 'J34-21.3104', 'J34-21.3200x003', 'J34-21.5x00', 'J34-21.5x00x004', 'J34-21.5x01', 'J34-21.6903', 'J34-21.6904', 'J34-21.8400x002', 'J34-21.8400x003', 'J34-22.5300x004', 'J34-22.6002', 'J34-22.6201', 'J34-null', 'J34-ZHBZ-ZDXCZ', 'J34-ZHBZ-ZLXSS', 'J34-ZHBZ-ZLXCZ', 'J35.0-null', 'J35.1-null', 'J35.2-21.6904', 'J35.2-null', 'J35.3-27.6902', 'J35.3-null', 'J35.8-null', 'J35-28.2x00x002', 'J35-28.2x00x002,27.6902', 'J35-28.2x03', 'J35-28.2x03,27.6902', 'J35-28.2x04', 'J35-28.2x04,28.6x00x005', 'J35-28.3x01', 'J35-28.3x02', 'J35-28.3x03', 'J35-28.3x03,21.6903', 'J35-28.3x03,21.6904', 'J35-28.6x00x001', 'J35-28.6x00x001,21.6903', 'J35-28.6x00x001,21.6904', 'J35-28.6x00x002', 'J35-28.6x00x005', 'J35-28.6x01', 'J35-28.6x01,21.6903', 'J35-28.6x02', 'J35-28.9201', 'J35-ZHBZ-ZLXSS', 'J36-28.0x00x002', 'J36-28.0x02', 'J36-null', 'J37-30.0903', 'J37-null', 'J38.7-25.1x04', 'J38-29.3905', 'J38-30.0900x016', 'J38-30.0900x021', 'J38-30.0900x039', 'J38-30.0901', 'J38-30.0902', 'J38-30.0903', 'J38-30.0904', 'J38-30.0905', 'J38-30.0905,30.0903', 'J38-30.0906', 'J38-30.0911', 'J38-ZHBZ-ZDXCZ', 'J38-null', 'J38-ZHBZ-ZLXSS', 'J38-ZHBZ-ZLXCZ', 'J39.0-null', 'J39.2-28.2x03', 'J39.2-28.6x01', 'J39.2-null', 'J39.8-null', 'J39.9-null', 'J39-29.1202', 'J39-29.1203', 'J39-29.3900x001', 'J39-29.3901', 'J39-29.3905', 'J39-29.3908', 'J39-30.0911', 'J39-ZHBZ-ZDXCZ', 'J39-ZHBZ-ZLXSS', 'J39-ZHBZ-ZLXCZ', 'J40-ZHBZ-ZDXCZ', 'J40-null', 'J40-ZHBZ-ZLXCZ', 'J41.0-null', 'J42-33.2403', 'J42-34.0401', 'J42-93.9000x002', 'J42-ZHBZ-ZDXCZ', 'J42-null', 'J42-ZHBZ-ZLXSS', 'J42-ZHBZ-ZLXCZ', 'J43-32.2002', 'J43-34.0401', 'J43-ZHBZ-ZDXCZ', 'J43-null', 'J43-ZHBZ-ZLXSS', 'J43-ZHBZ-ZLXCZ', 'J44-33.2200x003', 'J44-33.2302', 'J44-33.2400x002', 'J44-33.2403', 'J44-34.0401', 'J44-34.9101', 'J44-34.9103', 'J44-93.9000', 'J44-93.9000x002', 'J44-93.9000x003', 'J44-96.0400', 'J44-96.0400,96.7201', 'J44-96.7101', 'J44-96.7201', 'J44-ZHBZ-ZDXCZ', 'J44-null', 'J44-ZHBZ-ZLXSS', 'J44-ZHBZ-ZLXCZ', 'J45-ZHBZ-ZDXCZ', 'J45-null', 'J45-ZHBZ-ZLXSS', 'J45-ZHBZ-ZLXCZ', 'J46.x-null', 'J47-32.4100', 'J47-33.2200x003', 'J47-33.2302', 'J47-33.2400x002', 'J47-33.2403', 'J47-39.7902', 'J47-93.9000x002', 'J47-ZHBZ-ZDXCZ', 'J47-null', 'J47-ZHBZ-ZLXSS', 'J47-ZHBZ-ZLXCZ', 'J62.8-null', 'J64-null', 'J67-null', 'J69.0-33.2403', 'J69.0-null', 'J69-96.7101', 'J69-ZHBZ-ZLXCZ', 'J70-null', 'J80.x-null', 'J80-ZHBZ-ZDXCZ', 'J80-ZHBZ-ZLXCZ', 'J81.x-null', 'J84.1-null', 'J84.8-null', 'J84.9-null', 'J84-33.2302', 'J84-33.2400x002', 'J84-33.2403', 'J84-33.2600x002', 'J84-93.9000x002', 'J84-93.9000x003', 'J84-null', 'J84-ZHBZ-ZDXCZ', 'J84-ZHBZ-ZLXSS', 'J84-ZHBZ-ZLXCZ', 'J85.1-32.4100', 'J85-33.2200x003', 'J85-33.2302', 'J85-33.2400x002', 'J85-33.2403', 'J85-33.2600x002', 'J85-34.0401', 'J85-34.9103', 'J85-ZHBZ-ZDXCZ', 'J85-null', 'J85-ZHBZ-ZLXSS', 'J85-ZHBZ-ZLXCZ', 'J86.0-null', 'J86.9-null', 'J86-34.0401', 'J86-34.0900x010', 'J86-34.9101', 'J86-34.9103', 'J86-null', 'J86-ZHBZ-ZDXCZ', 'J86-ZHBZ-ZLXSS', 'J86-ZHBZ-ZLXCZ', 'J90-34.0401', 'J90-34.9101', 'J90-null', 'J92.9-null', 'J93-32.2002', 'J93-32.2002,33.3903', 'J93-34.0401', 'J93-34.9102', 'J93-null', 'J93-ZHBZ-ZLXCZ', 'J94-33.2403', 'J94-34.0401', 'J94-34.9101', 'J94-34.9103', 'J94-ZHBZ-ZDXCZ', 'J94-null', 'J94-ZHBZ-ZLXSS', 'J94-ZHBZ-ZLXCZ', 'J95-null', 'J96.0-96.0400', 'J96.9-33.2302', 'J96.9-96.0400', 'J96.9-96.0400,33.2403,96.7101', 'J96.9-96.7201,33.2403', 'J96.9-99.6000', 'J96-33.2200x003', 'J96-33.2400x002', 'J96-33.2403', 'J96-34.0401', 'J96-34.9101', 'J96-34.9103', 'J96-93.9000', 'J96-93.9000x002', 'J96-93.9000x003', 'J96-96.7101', 'J96-96.7201', 'J96-ZHBZ-ZDXCZ', 'J96-null', 'J96-ZHBZ-ZLXSS', 'J96-ZHBZ-ZLXCZ', 'J98.0-null', 'J98.1-null', 'J98.2-null', 'J98.4-33.2301', 'J98.4-33.2302', 'J98.4-33.2400x002', 'J98.4-39.9500', 'J98.4-93.9000x003', 'J98.4-96.0400', 'J98.4-99.6000', 'J98.4-null', 'J98.5-null', 'J98.7-null', 'J98.8-null', 'J98.9-null', 'J98-31.1x00x005', 'J98-32.2001', 'J98-32.2003', 'J98-32.3001', 'J98-32.4100', 'J98-33.2200x003', 'J98-33.2400x001', 'J98-33.2403', 'J98-33.2405', 'J98-33.2600x001', 'J98-33.2600x002', 'J98-33.2700x001', 'J98-33.9903', 'J98-34.0401', 'J98-34.3x04', 'J98-34.9101', 'J98-34.9103', 'J98-39.9500x007', 'J98-93.9000', 'J98-93.9000x002', 'J98-96.7101', 'J98-96.7201', 'J98-null', 'J98-ZHBZ-ZDXCZ', 'J98-ZHBZ-ZLXSS', 'J98-ZHBZ-ZLXCZ', 'K00.1-23.1900x006', 'K00.1-23.1902', 'K01.1-null', 'K01-23.1900x003', 'K01-23.1900x006', 'K01-23.1902', 'K01-23.1902,23.7301', 'K04.0-null', 'K04.4-null', 'K04.7-null', 'K04.9-null', 'K04-ZHBZ-ZLXSS', 'K05-null', 'K05-ZHBZ-ZLXSS', 'K06-24.3100x003', 'K06-null', 'K07-null', 'K07-ZHBZ-ZLXSS', 'K08.3-23.1900x003', 'K08.8-null', 'K09.2-76.3902', 'K09-24.4x00x002', 'K09-76.0904', 'K09-76.2x01', 'K09-76.2x02', 'K09-76.2x04', 'K09-null', 'K09-ZHBZ-ZLXSS', 'K10.2-null', 'K10.9-null', 'K10-76.2x01', 'K10-76.2x02', 'K10-ZHBZ-ZLXSS', 'K11.9-27.4902', 'K11-26.2901', 'K11-26.2903', 'K11-26.2904', 'K11-26.2905', 'K11-26.3202', 'K11-26.3203', 'K11-null', 'K11-ZHBZ-ZLXSS', 'K12.2-27.0x01', 'K12.2-27.0x03', 'K12-23.1900x003', 'K12-23.1902', 'K12-27.0x10', 'K12-27.9201', 'K12-null', 'K12-ZHBZ-ZLXSS', 'K13.7-27.4906', 'K13-25.1x01', 'K13-27.4301', 'K13-null', 'K13-ZHBZ-ZLXSS', 'K14.0-null', 'K14.9-null', 'K14-25.1x01', 'K14-25.1x04', 'K14-ZHBZ-ZLXSS', 'K20.x-null', 'K20-44.1300x001', 'K20-44.1300x001,45.2302', 'K20-44.1401', 'K20-44.1401,45.2302', 'K20-45.1300x004', 'K20-ZHBZ-ZDXCZ', 'K20-ZHBZ-ZLXCZ', 'K21-44.1300x001', 'K21-44.1300x001,45.2302', 'K21-44.1401', 'K21-44.1401,45.2302', 'K21-45.1300x004', 'K21-45.1600x001', 'K21-ZHBZ-ZDXCZ', 'K21-null', 'K21-ZHBZ-ZLXSS', 'K21-ZHBZ-ZLXCZ', 'K22.0-null', 'K22.1-null', 'K22.2-null', 'K22.3-null', 'K22.6-null', 'K22.8-null', 'K22.9-null', 'K22-42.3304', 'K22-42.3305', 'K22-42.8100', 'K22-42.8101', 'K22-42.9200x006', 'K22-42.9200x007', 'K22-42.9202', 'K22-44.1300x001', 'K22-44.1401', 'K22-45.1300x004', 'K22-ZHBZ-ZDXCZ', 'K22-ZHBZ-ZLXSS', 'K22-ZHBZ-ZLXCZ', 'K25-44.1300x001', 'K25-44.1401', 'K25-44.4100x008', 'K25-44.4102', 'K25-44.4300x002', 'K25-45.1300x004', 'K25-45.1600x001', 'K25-ZHBZ-ZDXCZ', 'K25-null', 'K25-ZHBZ-ZLXSS', 'K25-ZHBZ-ZLXCZ', 'K26.0-null', 'K26.3-null', 'K26.4-null', 'K26.5-null', 'K26.7-null', 'K26.9-null', 'K26-44.1300x001', 'K26-44.1401', 'K26-44.4200x001', 'K26-44.4200x003', 'K26-45.1300x004', 'K26-45.2302', 'K26-ZHBZ-ZLXSS', 'K26-ZHBZ-ZLXCZ', 'K27.0-null', 'K27.4-null', 'K27.5-54.9101', 'K27.5-null', 'K27.9-null', 'K27-44.1300x001', 'K27-44.1401', 'K27-44.4102', 'K27-45.1300x004', 'K27-ZHBZ-ZDXCZ', 'K27-ZHBZ-ZLXSS', 'K27-ZHBZ-ZLXCZ', 'K28.4-44.1300x001', 'K28.4-null', 'K28.9-44.1300x001', 'K28.9-null', 'K28-ZHBZ-ZDXCZ', 'K29-43.4100x014', 'K29-43.4101', 'K29-44.1300x001', 'K29-44.1300x001,45.2302', 'K29-44.1300x001,45.2501', 'K29-44.1301', 'K29-44.1401', 'K29-44.1401,45.2302', 'K29-45.1300x004', 'K29-45.1300x004,45.2302', 'K29-45.1300x004,45.2501', 'K29-45.1600x001', 'K29-45.2302', 'K29-ZHBZ-ZDXCZ', 'K29-null', 'K29-ZHBZ-ZLXSS', 'K29-ZHBZ-ZLXCZ', 'K30-44.1300x001', 'K30-ZHBZ-ZDXCZ', 'K30-null', 'K31.1-null', 'K31.5-null', 'K31.6-null', 'K31.7-null', 'K31.8-44.4200x001', 'K31.8-null', 'K31.9-null', 'K31-43.4100x013', 'K31-43.4100x014', 'K31-43.4101', 'K31-43.4101,44.1300x001', 'K31-43.4105', 'K31-43.4105,43.4108', 'K31-43.4105,44.1300x001', 'K31-43.4105,44.1401', 'K31-43.4105,45.2302', 'K31-43.4105,45.4200x003', 'K31-43.4105,45.4201', 'K31-43.4105,48.3602', 'K31-43.4107', 'K31-43.4108', 'K31-43.4108,43.4101', 'K31-43.4108,45.2302', 'K31-44.1300x001', 'K31-44.1300x001,45.2302', 'K31-44.1301', 'K31-44.1401', 'K31-44.6901', 'K31-44.6902', 'K31-45.1300x004', 'K31-45.1600x001', 'K31-45.2302', 'K31-45.3005', 'K31-98.0301', 'K31-null', 'K31-ZHBZ-ZDXCZ', 'K31-ZHBZ-ZLXSS', 'K31-ZHBZ-ZLXCZ', 'K35.2-47.0100', 'K35.2-47.0901', 'K35.2-null', 'K35.3-45.2302', 'K35.3-47.0100', 'K35.3-47.0901', 'K35.3-47.2x00', 'K35.3-47.2x01', 'K35.3-null', 'K35.8-45.2302', 'K35.8-47.0100', 'K35.8-47.0901', 'K35.8-null', 'K35-ZHBZ-ZDXCZ', 'K35-ZHBZ-ZLXSS', 'K35-ZHBZ-ZLXCZ', 'K36-47.0100', 'K36-47.0901', 'K36-null', 'K37.x-47.0100', 'K37.x-47.0901', 'K37.x-null', 'K38-47.0100', 'K38-null', 'K40.2-17.1300x001', 'K40.2-17.2100x001', 'K40.2-17.2200x001', 'K40.2-17.2300x001', 'K40.2-17.2400x001', 'K40.2-17.2400x001,54.5101', 'K40.2-53.0204', 'K40.2-53.0501', 'K40.2-53.1000', 'K40.2-53.1200x001', 'K40.2-53.1201', 'K40.2-53.1202', 'K40.2-53.1203', 'K40.2-53.1401', 'K40.2-53.1501', 'K40.2-null', 'K40.3-17.1200x001', 'K40.3-53.0201', 'K40.3-53.0202', 'K40.3-53.0203', 'K40.3-53.0204', 'K40.3-53.0302', 'K40.3-53.0401', 'K40.3-null', 'K40.9-17.1100x001', 'K40.9-17.1200x001', 'K40.9-17.1300x001', 'K40.9-17.1300x002', 'K40.9-53.0001', 'K40.9-53.0002', 'K40.9-53.0100x001', 'K40.9-53.0101', 'K40.9-53.0102', 'K40.9-53.0201', 'K40.9-53.0202', 'K40.9-53.0203', 'K40.9-53.0204', 'K40.9-53.0301', 'K40.9-53.0302', 'K40.9-53.0401', 'K40.9-53.1200x001', 'K40.9-53.1203', 'K40.9-53.1601', 'K40.9-53.1701', 'K40.9-53.2100x001', 'K40.9-53.2101', 'K40.9-null', 'K40-null', 'K40-ZHBZ-ZDXCZ', 'K40-ZHBZ-ZLXSS', 'K40-ZHBZ-ZLXCZ', 'K41.9-null', 'K41-53.2100x001', 'K41-53.2101', 'K41-53.2901', 'K41-ZHBZ-ZLXSS', 'K42-53.4101', 'K42-53.4901', 'K43.0-null', 'K43.2-null', 'K43.6-null', 'K43-53.5100', 'K43-53.5901', 'K43-53.6101', 'K43-53.6302', 'K43-53.6900x002', 'K43-53.6901', 'K43-ZHBZ-ZLXSS', 'K44.9-null', 'K44-44.1300x001', 'K44-53.7100x001', 'K44-53.7101', 'K44-ZHBZ-ZLXSS', 'K45-ZHBZ-ZLXSS', 'K46-53.9x00x019', 'K46-ZHBZ-ZLXSS', 'K50.0-44.1300x001', 'K50-45.2302', 'K50-45.2501', 'K50-null', 'K51-00.1801', 'K51-45.2302', 'K51-45.2501', 'K51-99.2800x006', 'K51-ZHBZ-ZDXCZ', 'K51-null', 'K51-ZHBZ-ZLXCZ', 'K52.0-null', 'K52.1-null', 'K52.2-null', 'K52.8-null', 'K52.9-null', 'K52-44.1300x001', 'K52-44.1300x001,45.2501', 'K52-45.1300x004', 'K52-45.2302', 'K52-45.2501', 'K52-ZHBZ-ZDXCZ', 'K52-ZHBZ-ZLXSS', 'K52-ZHBZ-ZLXCZ', 'K55.0-null', 'K55.1-null', 'K55.9-44.1300x001', 'K55.9-null', 'K55-45.2302', 'K55-45.6201', 'K55-ZHBZ-ZLXSS', 'K55-ZHBZ-ZLXCZ', 'K56.0-null', 'K56.1-null', 'K56.2-null', 'K56.4-null', 'K56.5-null', 'K56.6-null', 'K56.7-null', 'K56-44.1300x001', 'K56-44.1401', 'K56-45.1300x004', 'K56-45.2302', 'K56-45.2501', 'K56-45.6201', 'K56-45.6201,54.5903', 'K56-46.1000', 'K56-46.8002', 'K56-46.9601', 'K56-46.9602', 'K56-54.1100', 'K56-54.5101', 'K56-54.5903', 'K56-54.9101', 'K56-null', 'K56-ZHBZ-ZDXCZ', 'K56-ZHBZ-ZLXSS', 'K56-ZHBZ-ZLXCZ', 'K57-44.1300x001', 'K57-45.2302', 'K57-ZHBZ-ZDXCZ', 'K57-null', 'K57-ZHBZ-ZLXSS', 'K57-ZHBZ-ZLXCZ', 'K58-44.1300x001', 'K58-45.1300x004', 'K58-45.2302', 'K58-null', 'K59.0-null', 'K59.1-null', 'K59.4-null', 'K59.9-null', 'K59-44.1300x001', 'K59-45.1300x004', 'K59-45.2302', 'K59-null', 'K59-ZHBZ-ZLXSS', 'K59-ZHBZ-ZLXCZ', 'K60.3-45.2302', 'K60.3-48.7302', 'K60.3-49.7903', 'K60-49.0100x004', 'K60-49.0400x009', 'K60-49.0401', 'K60-49.1100', 'K60-49.1200', 'K60-49.1200,48.9201', 'K60-49.1200,49.4600', 'K60-49.1200,49.7301', 'K60-49.3901', 'K60-49.3901,49.3906', 'K60-49.3901,49.3906,49.4600', 'K60-49.3901,49.4600', 'K60-49.5901', 'K60-49.5903', 'K60-49.7301', 'K60-49.7301,49.4600', 'K60-49.7302', 'K60-null', 'K60-ZHBZ-ZLXSS', 'K60-ZHBZ-ZLXCZ', 'K61.0-49.0400x009', 'K61-48.8101', 'K61-49.0100x004', 'K61-49.0100x004,49.4600', 'K61-49.0100x004,49.4900x002', 'K61-49.0101', 'K61-49.0400x008', 'K61-49.0400x008,48.3601', 'K61-49.0401', 'K61-49.1200', 'K61-null', 'K61-ZHBZ-ZLXSS', 'K62.1-null', 'K62.2-null', 'K62.3-48.6900x004', 'K62.3-48.9900', 'K62.3-null', 'K62.4-null', 'K62.5-null', 'K62.6-null', 'K62.7-null', 'K62.8-49.0400x008', 'K62.8-49.3901', 'K62.8-null', 'K62.9-null', 'K62-44.1300x001', 'K62-45.2302', 'K62-45.2501', 'K62-45.4200x003', 'K62-45.4200x003,44.1300x001', 'K62-45.4300x013', 'K62-45.4302', 'K62-45.4307', 'K62-48.3502', 'K62-48.3600x002', 'K62-48.3600x002,44.1300x001', 'K62-48.3600x004', 'K62-48.3600x004,44.1300x001', 'K62-48.3601', 'K62-48.3601,44.1300x001', 'K62-48.3602', 'K62-48.3602,44.1300x001', 'K62-48.3603', 'K62-48.4101', 'K62-48.4102', 'K62-48.4103', 'K62-48.4105', 'K62-48.7600x008', 'K62-48.7601', 'K62-48.7603', 'K62-48.7900x003', 'K62-49.3906', 'K62-49.3906,49.5903', 'K62-49.4600', 'K62-49.4900x003', 'K62-49.4901', 'K62-49.7903', 'K62-null', 'K62-ZHBZ-ZDXCZ', 'K62-ZHBZ-ZLXSS', 'K62-ZHBZ-ZLXCZ', 'K63.5-45.2301', 'K63.5-45.2700', 'K63-44.1300x001', 'K63-44.1401', 'K63-45.1300x004', 'K63-45.1600x001', 'K63-45.2302', 'K63-45.2302,44.1300x001', 'K63-45.2501', 'K63-45.2501,44.1300x001', 'K63-45.4101', 'K63-45.4200x003', 'K63-45.4200x003,43.4105', 'K63-45.4200x003,44.1401', 'K63-45.4200x003,45.2302,45.2501', 'K63-45.4200x003,45.4307', 'K63-45.4200x003,48.3602', 'K63-45.4200x003,48.3603', 'K63-45.4201', 'K63-45.4300x008', 'K63-45.4300x009', 'K63-45.4300x013', 'K63-45.4300x013,43.4105', 'K63-45.4300x013,44.1401', 'K63-45.4302', 'K63-45.4302,45.4307', 'K63-45.4307', 'K63-45.4307,43.4105', 'K63-45.4307,43.4108', 'K63-45.4307,44.1300x001', 'K63-45.4307,44.1401', 'K63-45.4307,45.1300x004', 'K63-45.4307,48.3603', 'K63-45.4900x003', 'K63-45.6201', 'K63-46.7901', 'K63-48.3600x004', 'K63-48.3601', 'K63-48.3602', 'K63-48.3603', 'K63-54.3x00x004', 'K63-ZHBZ-ZDXCZ', 'K63-null', 'K63-ZHBZ-ZLXSS', 'K63-ZHBZ-ZLXCZ', 'K64.8-49.4600,48.4105,49.3906', 'K64.8-49.7301', 'K64.8-49.7903', 'K64.8-null', 'K64.9-null', 'K64-45.2302', 'K64-48.3502', 'K64-48.4102', 'K64-48.4102,45.2302', 'K64-48.4103', 'K64-48.4105', 'K64-48.7401', 'K64-48.7600x008', 'K64-49.0300', 'K64-49.0400x008', 'K64-49.0400x009', 'K64-49.1200', 'K64-49.3901', 'K64-49.3906', 'K64-49.4200', 'K64-49.4500', 'K64-49.4500,48.4102', 'K64-49.4500x004', 'K64-49.4600', 'K64-49.4600,45.2302', 'K64-49.4600,45.2302,49.3906', 'K64-49.4600,49.3906', 'K64-49.4600,49.5901', 'K64-49.4600,49.5903', 'K64-49.4600,49.7903', 'K64-49.4601', 'K64-49.4701', 'K64-49.4900x002', 'K64-49.4900x002,45.2302', 'K64-49.4900x002,49.3906', 'K64-49.4900x002,49.3906,49.5903', 'K64-49.4900x002,49.5901', 'K64-49.4900x003', 'K64-49.4900x003,49.4600', 'K64-49.4901', 'K64-49.4901,45.2302', 'K64-49.4901,49.4600', 'K64-49.5901', 'K64-49.5902', 'K64-49.5903', 'K64-null', 'K64-ZHBZ-ZDXCZ', 'K64-ZHBZ-ZLXSS', 'K64-ZHBZ-ZLXCZ', 'K65.0-54.5100x005', 'K65.0-null', 'K65.8-null', 'K65.9-null', 'K65-47.0901', 'K65-54.9101', 'K65-54.9105', 'K65-null', 'K65-ZHBZ-ZDXCZ', 'K65-ZHBZ-ZLXSS', 'K65-ZHBZ-ZLXCZ', 'K66.0-54.5100x005', 'K66.0-54.5100x009', 'K66.0-null', 'K66.1-null', 'K66.8-null', 'K66.9-null', 'K66-54.5101', 'K66-ZHBZ-ZDXCZ', 'K66-ZHBZ-ZLXSS', 'K66-ZHBZ-ZLXCZ', 'K70.0-null', 'K70.1-null', 'K70.2-null', 'K70.3-54.9101', 'K70.3-null', 'K70.4-null', 'K70.9-null', 'K70-44.1300x001', 'K70-ZHBZ-ZLXCZ', 'K71.0-null', 'K71.1-null', 'K71.6-null', 'K71.9-null', 'K71-ZHBZ-ZDXCZ', 'K71-ZHBZ-ZLXCZ', 'K72.0-null', 'K72.1-null', 'K72.9-null', 'K72-44.1300x001', 'K72-50.9200x001', 'K72-54.9101', 'K72-54.9105', 'K72-null', 'K72-ZHBZ-ZDXCZ', 'K72-ZHBZ-ZLXSS', 'K72-ZHBZ-ZLXCZ', 'K73-null', 'K74.0-null', 'K74.1-null', 'K74.2-null', 'K74.3-null', 'K74.5-null', 'K74.6-41.5x00', 'K74.6-99.2800x006', 'K74.6-null', 'K74-34.0401', 'K74-34.9101', 'K74-34.9103', 'K74-39.7903', 'K74-39.7904', 'K74-42.3307', 'K74-42.3307,43.4100x020', 'K74-42.3308', 'K74-42.9100x002', 'K74-43.4100x020', 'K74-44.1300x001', 'K74-45.1300x004', 'K74-50.1100x001', 'K74-54.9101', 'K74-54.9101,54.9105', 'K74-54.9105', 'K74-null', 'K74-ZHBZ-ZDXCZ', 'K74-ZHBZ-ZLXSS', 'K74-ZHBZ-ZLXCZ', 'K75.0-null', 'K75.4-null', 'K75.8-null', 'K75.9-null', 'K75-50.1100x001', 'K75-50.9101', 'K75-50.9102', 'K75-ZHBZ-ZDXCZ', 'K75-ZHBZ-ZLXSS', 'K75-ZHBZ-ZLXCZ', 'K76.0-null', 'K76.1-null', 'K76.4-null', 'K76.6-null', 'K76.7-null', 'K76.8-51.2300', 'K76.8-null', 'K76.9-null', 'K76-39.7903', 'K76-44.1300x001', 'K76-45.1300x004', 'K76-50.0x03', 'K76-50.0x03,54.5101', 'K76-50.1100x001', 'K76-50.2205', 'K76-50.9103', 'K76-50.9402', 'K76-null', 'K76-ZHBZ-ZDXCZ', 'K76-ZHBZ-ZLXSS', 'K76-ZHBZ-ZLXCZ', 'K80.3-51.7203', 'K80.3-51.8200x002', 'K80.3-51.8400x001', 'K80.3-51.8700x003', 'K80.3-51.8800x009', 'K80.3-51.8806', 'K80.5-51.1102', 'K80-44.1300x001', 'K80-44.1300x001,45.2302', 'K80-44.1401', 'K80-51.0102', 'K80-51.0103', 'K80-51.0405', 'K80-51.0405,54.5101', 'K80-51.1000', 'K80-51.2200', 'K80-51.2300', 'K80-51.2300,44.1300x001', 'K80-51.2300,47.0100', 'K80-51.2300,50.0x03', 'K80-51.2300,51.8500x002', 'K80-51.2300,51.8701,51.8803', 'K80-51.2300,51.8803', 'K80-51.2300,54.5100x005', 'K80-51.2300,54.5101', 'K80-51.2300,54.5903', 'K80-51.4100x001', 'K80-51.4903,51.2200', 'K80-51.8500x002', 'K80-51.8503', 'K80-51.8503,51.1000', 'K80-51.8801', 'K80-51.8803', 'K80-51.8805', 'K80-51.9601', 'K80-51.9800x001', 'K80-51.9800x005', 'K80-54.5101', 'K80-ZHBZ-ZDXCZ', 'K80-null', 'K80-ZHBZ-ZLXSS', 'K80-ZHBZ-ZLXCZ', 'K81-44.1300x001', 'K81-44.1300x001,45.2302', 'K81-51.0102', 'K81-51.0103', 'K81-51.2200', 'K81-51.2300', 'K81-ZHBZ-ZDXCZ', 'K81-null', 'K81-ZHBZ-ZLXSS', 'K81-ZHBZ-ZLXCZ', 'K82-44.1300x001', 'K82-51.2300', 'K82-51.2300,54.5101', 'K82-ZHBZ-ZDXCZ', 'K82-null', 'K82-ZHBZ-ZLXSS', 'K82-ZHBZ-ZLXCZ', 'K83.0-51.2300', 'K83.1-51.2300', 'K83.1-51.8503', 'K83.8-51.2300', 'K83-44.1300x001', 'K83-44.1300x001,45.2302', 'K83-51.1000', 'K83-51.5900x001', 'K83-51.9800x001', 'K83-51.9800x009', 'K83-51.9800x012', 'K83-51.9800x013', 'K83-51.9804', 'K83-87.5101', 'K83-97.0501', 'K83-ZHBZ-ZDXCZ', 'K83-null', 'K83-ZHBZ-ZLXSS', 'K83-ZHBZ-ZLXCZ', 'K85.0-null', 'K85.1-null', 'K85.2-null', 'K85.8-54.9101', 'K85.8-null', 'K85.9-54.9101', 'K85.9-null', 'K85-44.1300x001', 'K85-51.1000', 'K85-51.2300', 'K85-51.2300,54.5101', 'K85-null', 'K85-ZHBZ-ZDXCZ', 'K85-ZHBZ-ZLXSS', 'K85-ZHBZ-ZLXCZ', 'K86-44.1300x001', 'K86-ZHBZ-ZDXCZ', 'K86-null', 'K86-ZHBZ-ZLXSS', 'K86-ZHBZ-ZLXCZ', 'K91.1-null', 'K91.2-null', 'K91.3-46.8504', 'K91.3-null', 'K91.4-null', 'K91.5-null', 'K91.8-null', 'K91-42.9200x006', 'K91-42.9202', 'K91-44.1300x001', 'K91-44.2200x003', 'K91-45.1300x004', 'K91-ZHBZ-ZDXCZ', 'K91-ZHBZ-ZLXSS', 'K91-ZHBZ-ZLXCZ', 'K92.0-null', 'K92.1-null', 'K92.2-39.9500', 'K92.2-44.4300x001', 'K92.2-45.4307', 'K92.2-96.0400', 'K92.2-99.6000', 'K92.2-null', 'K92.8-null', 'K92.9-45.4307', 'K92.9-null', 'K92-42.9100x002', 'K92-43.4105', 'K92-44.1300x001', 'K92-44.1401', 'K92-44.4300x002', 'K92-44.4400x005', 'K92-44.4403', 'K92-45.1300x004', 'K92-45.1600x001', 'K92-45.2302', 'K92-45.2501', 'K92-45.4304', 'K92-54.9101', 'K92-54.9105', 'K92-96.7101', 'K92-null', 'K92-ZHBZ-ZDXCZ', 'K92-ZHBZ-ZLXSS', 'K92-ZHBZ-ZLXCZ', 'L00.x-null', 'L01-null', 'L02-27.0x10', 'L02-34.0101', 'L02-54.0x00x001', 'L02-54.0x00x004', 'L02-54.0x00x013', 'L02-83.0904', 'L02-86.0400x011', 'L02-86.2200x011', 'L02-86.3x02', 'L02-null', 'L02-ZHBZ-ZLXSS', 'L03.0-86.2200x011', 'L03.0-null', 'L03.1-null', 'L03.2-null', 'L03.3-null', 'L03.8-null', 'L03.9-null', 'L03-86.0400x011', 'L03-86.2300x005', 'L03-86.2701', 'L03-ZHBZ-ZLXSS', 'L04-40.1101', 'L04-null', 'L04-ZHBZ-ZLXSS', 'L05.0-null', 'L05.9-null', 'L05-54.4x00x012', 'L05-86.2101', 'L05-86.2102', 'L05-ZHBZ-ZLXSS', 'L08.9-86.2201', 'L08-83.0904', 'L08-83.3900x017', 'L08-83.4501', 'L08-86.0400x011', 'L08-86.0401', 'L08-86.2200x011', 'L08-86.2200x011,86.0401', 'L08-86.3x02', 'L08-86.3x03', 'L08-ZHBZ-ZDXCZ', 'L08-null', 'L08-ZHBZ-ZLXSS', 'L08-ZHBZ-ZLXCZ', 'L10-null', 'L12.9-null', 'L13.0-null', 'L20-null', 'L23-null', 'L25-null', 'L26.x-null', 'L27-null', 'L28.2-null', 'L29-null', 'L30.2-null', 'L30.3-null', 'L30.8-null', 'L30.9-null', 'L30-ZHBZ-ZLXCZ', 'L40-null', 'L50-null', 'L51.2-null', 'L51.8-null', 'L51.9-null', 'L52.x-null', 'L53-null', 'L57.8-null', 'L72-20.5100x002', 'L72-27.9900x005', 'L72-34.4x01', 'L72-83.3900x017', 'L72-83.3904', 'L72-86.0400x011', 'L72-86.3x02', 'L72-86.3x03', 'L72-86.3x13', 'L72-86.4x01', 'L72-null', 'L72-ZHBZ-ZLXSS', 'L73-null', 'L82.x-86.3x02', 'L82-ZHBZ-ZLXSS', 'L85-86.3x02', 'L85-ZHBZ-ZLXSS', 'L89.1-null', 'L89.2-null', 'L89.3-null', 'L89.9-null', 'L89-86.0401', 'L89-86.2200x011', 'L89-86.2200x011,86.0401', 'L89-86.2203', 'L89-null', 'L89-ZHBZ-ZLXSS', 'L89-ZHBZ-ZLXCZ', 'L90.5-86.7400x031', 'L90.5-null', 'L90-86.3x01', 'L90-86.3x01,86.7400x031', 'L90-86.8401', 'L90-ZHBZ-ZLXSS', 'L92-ZHBZ-ZLXSS', 'L93-null', 'L95-null', 'L97.x-86.2200x011', 'L97.x-86.2200x011,86.0401', 'L97.x-null', 'L97-86.0401', 'L97-86.2203', 'L97-ZHBZ-ZLXSS', 'L98.4-86.2200x011', 'L98.4-86.2201', 'L98-null', 'L98-ZHBZ-ZLXSS', 'M00.9-null', 'M00-ZHBZ-ZLXSS', 'M00-ZHBZ-ZLXCZ', 'M05.1-null', 'M05.3-null', 'M05.8-null', 'M05.9-81.9201', 'M05.9-null', 'M05-ZHBZ-ZDXCZ', 'M05-ZHBZ-ZLXCZ', 'M06.0-null', 'M06.1-null', 'M06.8-null', 'M06.9-83.9105', 'M06.9-null', 'M06-41.3800x001', 'M06-81.5400', 'M06-81.9201', 'M06-ZHBZ-ZDXCZ', 'M06-ZHBZ-ZLXSS', 'M06-ZHBZ-ZLXCZ', 'M08-null', 'M10.9-86.3x03', 'M10-81.9201', 'M10-83.3900x017', 'M10-ZHBZ-ZDXCZ', 'M10-null', 'M10-ZHBZ-ZLXSS', 'M10-ZHBZ-ZLXCZ', 'M12.5-null', 'M12-ZHBZ-ZLXSS', 'M12-ZHBZ-ZLXCZ', 'M13.9-83.9105', 'M13-04.4900x042', 'M13-80.4601', 'M13-81.5400', 'M13-81.5400x004', 'M13-81.9201', 'M13-ZHBZ-ZDXCZ', 'M13-null', 'M13-ZHBZ-ZLXSS', 'M13-ZHBZ-ZLXCZ', 'M15.9-null', 'M16-81.5100', 'M16-null', 'M16-ZHBZ-ZLXSS', 'M16-ZHBZ-ZLXCZ', 'M17.9-80.4603', 'M17.9-81.4700x001', 'M17-00.8201', 'M17-04.2x02', 'M17-04.4900x042', 'M17-39.9700x001', 'M17-77.2700x003', 'M17-77.2702', 'M17-80.1601', 'M17-80.1604', 'M17-80.1604,80.2600', 'M17-80.2600', 'M17-80.4601', 'M17-80.6x06', 'M17-80.7600', 'M17-80.7601', 'M17-80.8602', 'M17-80.8602,81.4700x013', 'M17-81.4700x005', 'M17-81.4700x005,80.7601', 'M17-81.5400', 'M17-81.5400,80.4601,80.7600', 'M17-81.5400x004', 'M17-81.5400x005', 'M17-81.5400x007', 'M17-81.5400x008', 'M17-81.5401', 'M17-81.9101', 'M17-81.9201', 'M17-81.9201,04.4900x042', 'M17-83.9105', 'M17-ZHBZ-ZDXCZ', 'M17-null', 'M17-ZHBZ-ZLXSS', 'M17-ZHBZ-ZLXCZ', 'M19-81.5400', 'M19-81.9201', 'M19-83.9105', 'M19-null', 'M19-ZHBZ-ZLXSS', 'M19-ZHBZ-ZLXCZ', 'M20-77.2800x002', 'M20-ZHBZ-ZLXSS', 'M21-null', 'M21-ZHBZ-ZLXSS', 'M22-null', 'M22-ZHBZ-ZLXSS', 'M22-ZHBZ-ZLXCZ', 'M23-80.1601', 'M23-80.1604', 'M23-80.2600', 'M23-80.4601', 'M23-80.6x06', 'M23-80.7601', 'M23-80.8602', 'M23-81.4700x001', 'M23-81.4700x005', 'M23-81.4700x005,80.7601', 'M23-81.4700x013', 'M23-81.9201', 'M23-83.9105', 'M23-null', 'M23-ZHBZ-ZLXSS', 'M23-ZHBZ-ZLXCZ', 'M24.2-null', 'M24.3-null', 'M24.5-null', 'M24.6-null', 'M24.8-null', 'M24.9-null', 'M24-ZHBZ-ZLXSS', 'M24-ZHBZ-ZLXCZ', 'M25.0-null', 'M25.3-null', 'M25.4-null', 'M25.5-04.2x05', 'M25.5-80.4101', 'M25.5-80.4601', 'M25.5-null', 'M25.6-80.4601', 'M25.6-null', 'M25.8-null', 'M25.9-null', 'M25-04.4900x042', 'M25-80.8201', 'M25-80.8601', 'M25-81.9101', 'M25-81.9201', 'M25-83.3101', 'M25-83.3902', 'M25-83.9105', 'M25-null', 'M25-ZHBZ-ZDXCZ', 'M25-ZHBZ-ZLXSS', 'M25-ZHBZ-ZLXCZ', 'M30.3-null', 'M31.0-null', 'M31.7-null', 'M31.8-null', 'M31.9-null', 'M31-ZHBZ-ZLXCZ', 'M32-41.3800x001', 'M32-55.2300x001', 'M32-ZHBZ-ZDXCZ', 'M32-null', 'M32-ZHBZ-ZLXCZ', 'M33-null', 'M34-null', 'M35-27.2300', 'M35-41.3800x001', 'M35-ZHBZ-ZDXCZ', 'M35-null', 'M35-ZHBZ-ZLXCZ', 'M40-null', 'M41.9-81.0502', 'M41-null', 'M41-ZHBZ-ZLXSS', 'M41-ZHBZ-ZLXCZ', 'M43.0-03.0900x006', 'M43.0-78.5900x022', 'M43.0-81.0800x016', 'M43.0-81.0802', 'M43.0-84.8205', 'M43-79.8900x006', 'M43-80.5108', 'M43-81.0801', 'M43-81.0801,81.6200', 'M43-83.1900x018', 'M43-83.1903', 'M43-null', 'M43-ZHBZ-ZLXSS', 'M43-ZHBZ-ZLXCZ', 'M45.x-null', 'M45-ZHBZ-ZLXSS', 'M45-ZHBZ-ZLXCZ', 'M46-ZHBZ-ZDXCZ', 'M46-null', 'M46-ZHBZ-ZLXSS', 'M46-ZHBZ-ZLXCZ', 'M47.1-03.0900x010', 'M47.1-80.9903', 'M47-03.0900x003', 'M47-03.0900x005', 'M47-03.9102', 'M47-04.2x05', 'M47-04.4900x042', 'M47-05.3100x006', 'M47-80.5100x008', 'M47-80.5102', 'M47-80.5200', 'M47-80.5900x001', 'M47-81.0200x001', 'M47-81.9201', 'M47-83.9105', 'M47-ZHBZ-ZDXCZ', 'M47-null', 'M47-ZHBZ-ZLXSS', 'M47-ZHBZ-ZLXCZ', 'M48.0-03.0900x005', 'M48.0-03.0900x009', 'M48.0-03.0900x023', 'M48.0-03.0912', 'M48.0-03.6x02', 'M48.0-04.2x05', 'M48.0-80.5100x036', 'M48.0-80.5102', 'M48.0-80.5109', 'M48.0-81.0501', 'M48.0-null', 'M48.3-null', 'M48.8-null', 'M48.9-04.2x05', 'M48.9-null', 'M48-03.0900x003', 'M48-03.0900x004', 'M48-03.0900x006', 'M48-03.0900x007', 'M48-03.0900x010', 'M48-03.0900x026', 'M48-03.0913,80.5100x033,80.5900x001', 'M48-03.0914', 'M48-03.0914,03.6x02', 'M48-03.9102', 'M48-03.9200x001', 'M48-04.4900x042', 'M48-80.5100x013', 'M48-80.5100x033', 'M48-80.5100x035', 'M48-80.5100x038', 'M48-80.5107', 'M48-80.5108', 'M48-80.5110', 'M48-80.5111', 'M48-80.5900x001', 'M48-81.0701', 'M48-81.0800x016', 'M48-81.0801', 'M48-81.0801,81.6200', 'M48-81.0802', 'M48-81.6500', 'M48-81.9201', 'M48-83.9105', 'M48-null', 'M48-ZHBZ-ZDXCZ', 'M48-ZHBZ-ZLXSS', 'M48-ZHBZ-ZLXCZ', 'M50-03.9102', 'M50-04.2x05', 'M50-04.4900x042', 'M50-05.3100x006', 'M50-80.5100x008', 'M50-80.5102', 'M50-80.5200', 'M50-80.5900x001', 'M50-83.9105', 'M50-83.9105,03.9102', 'M50-ZHBZ-ZDXCZ', 'M50-null', 'M50-ZHBZ-ZLXSS', 'M50-ZHBZ-ZLXCZ', 'M51.1-04.2x02', 'M51-03.0900x006', 'M51-03.0900x010', 'M51-03.0900x026', 'M51-03.0904', 'M51-03.0914', 'M51-03.6x02', 'M51-03.9102', 'M51-03.9200x001', 'M51-04.2x05', 'M51-04.2x06', 'M51-04.4900x042', 'M51-80.5100x013', 'M51-80.5100x033', 'M51-80.5100x035', 'M51-80.5100x036', 'M51-80.5100x037', 'M51-80.5100x038', 'M51-80.5107', 'M51-80.5108', 'M51-80.5109', 'M51-80.5110', 'M51-80.5111', 'M51-80.5200', 'M51-80.5900x001', 'M51-81.0701', 'M51-81.0801', 'M51-81.6500', 'M51-81.9201', 'M51-83.9105', 'M51-ZHBZ-ZDXCZ', 'M51-null', 'M51-ZHBZ-ZLXSS', 'M51-ZHBZ-ZLXCZ', 'M53-83.9105', 'M53-null', 'M53-ZHBZ-ZLXSS', 'M53-ZHBZ-ZLXCZ', 'M54.5-04.2x05', 'M54-03.9102', 'M54-04.4900x042', 'M54-83.9105', 'M54-ZHBZ-ZDXCZ', 'M54-null', 'M54-ZHBZ-ZLXSS', 'M54-ZHBZ-ZLXCZ', 'M60.0-null', 'M60.8-83.9105', 'M60.8-null', 'M60.9-83.9105', 'M60.9-null', 'M60-ZHBZ-ZLXSS', 'M60-ZHBZ-ZLXCZ', 'M62-83.9105', 'M62-ZHBZ-ZDXCZ', 'M62-null', 'M62-ZHBZ-ZLXSS', 'M62-ZHBZ-ZLXCZ', 'M65-04.4900x042', 'M65-39.9700x001', 'M65-80.2600', 'M65-80.4601', 'M65-80.7601', 'M65-81.4700x005,80.7601', 'M65-81.9101', 'M65-81.9201', 'M65-82.0101', 'M65-82.3301', 'M65-82.9100x004', 'M65-83.0101', 'M65-83.0102', 'M65-83.3101', 'M65-83.9105', 'M65-null', 'M65-ZHBZ-ZLXSS', 'M65-ZHBZ-ZLXCZ', 'M66-ZHBZ-ZLXSS', 'M67-82.2101', 'M67-82.3501', 'M67-83.3100', 'M67-83.3101', 'M67-83.3900x017', 'M67-null', 'M67-ZHBZ-ZLXSS', 'M70-null', 'M71.2-80.8602', 'M71-80.7600', 'M71-83.3101', 'M71-83.3900x001', 'M71-83.3900x016', 'M71-83.3900x017', 'M71-83.3902', 'M71-null', 'M71-ZHBZ-ZLXSS', 'M72.9-83.3900x017', 'M72-null', 'M72-ZHBZ-ZLXSS', 'M72-ZHBZ-ZLXCZ', 'M75.0-04.2x05', 'M75.0-null', 'M75.1-null', 'M75.5-null', 'M75.8-null', 'M75.9-null', 'M75-04.4900x042', 'M75-80.4101', 'M75-80.4101,81.9201', 'M75-81.8300x006', 'M75-81.9201', 'M75-83.9105', 'M75-null', 'M75-ZHBZ-ZLXSS', 'M75-ZHBZ-ZLXCZ', 'M76-null', 'M77.3-77.6900x007', 'M77-null', 'M77-ZHBZ-ZLXSS', 'M79.0-null', 'M79.1-83.9105', 'M79.1-null', 'M79.2-null', 'M79.3-null', 'M79.5-null', 'M79.6-null', 'M79.7-null', 'M79.8-null', 'M79.9-null', 'M79-83.0903', 'M79-83.3900x017', 'M79-86.3x03', 'M79-ZHBZ-ZDXCZ', 'M79-ZHBZ-ZLXSS', 'M79-ZHBZ-ZLXCZ', 'M80-78.4904', 'M80-81.6500', 'M80-81.6600x001', 'M80-81.6600x002', 'M80-81.6600x003', 'M80-81.6601', 'M80-84.5501', 'M80-null', 'M80-ZHBZ-ZLXSS', 'M80-ZHBZ-ZLXCZ', 'M81.0-null', 'M81.8-null', 'M81.9-null', 'M81-81.6500', 'M81-81.6600x001', 'M81-ZHBZ-ZDXCZ', 'M81-ZHBZ-ZLXSS', 'M81-ZHBZ-ZLXCZ', 'M84.1-79.3200x011', 'M84.1-79.3500x016', 'M84-81.6500', 'M84-null', 'M84-ZHBZ-ZLXSS', 'M85-77.6900x058', 'M85-83.3900x016', 'M85-83.3900x017', 'M85-86.3x03', 'M85-null', 'M85-ZHBZ-ZLXSS', 'M86.6-null', 'M86.9-null', 'M86-86.2200x011', 'M86-ZHBZ-ZLXSS', 'M87.0-00.7600', 'M87.0-78.0500x001', 'M87.8-00.7600', 'M87-00.8500x001', 'M87-77.1500x006', 'M87-81.5100', 'M87-81.5100,00.7600', 'M87-ZHBZ-ZDXCZ', 'M87-null', 'M87-ZHBZ-ZLXSS', 'M87-ZHBZ-ZLXCZ', 'M89.0-null', 'M89.3-null', 'M89.8-83.9105', 'M89.8-null', 'M89.9-77.6701', 'M89.9-null', 'M89-77.6903', 'M89-ZHBZ-ZLXSS', 'M89-ZHBZ-ZLXCZ', 'M93-null', 'M94.0-null', 'M95.2-01.2507', 'M95.4-34.7400x005', 'M95-ZHBZ-ZLXSS', 'M96.6-null', 'M96.8-null', 'M96-00.7200x001', 'M96-79.3500x016', 'M96-79.3501', 'M96-ZHBZ-ZLXSS', 'M99-null', 'M99-ZHBZ-ZLXSS', 'M99-ZHBZ-ZLXCZ', 'N00-null', 'N02-55.2300x001', 'N02-null', 'N03-39.9500', 'N03-55.2300x001', 'N03-55.2301', 'N03-null', 'N03-ZHBZ-ZLXCZ', 'N04.9-55.9203', 'N04-00.1801', 'N04-55.2300x001', 'N04-55.2301', 'N04-ZHBZ-ZDXCZ', 'N04-null', 'N04-ZHBZ-ZLXCZ', 'N05-55.2300x001', 'N05-55.2301', 'N05-null', 'N05-ZHBZ-ZLXCZ', 'N10.x-null', 'N10-ZHBZ-ZDXCZ', 'N10-ZHBZ-ZLXCZ', 'N11-null', 'N12.x-null', 'N13.1-null', 'N13.2-56.9100', 'N13.2-59.8x01', 'N13.2-97.6205', 'N13.2-98.5104', 'N13.2-null', 'N13.3-null', 'N13.4-null', 'N13.5-null', 'N13.6-59.8x01', 'N13.6-59.8x04', 'N13.6-null', 'N13.8-null', 'N13-55.0300x003', 'N13-55.0300x005', 'N13-55.0302', 'N13-55.0401', 'N13-55.0401,59.8x04', 'N13-55.0402', 'N13-55.0403', 'N13-55.0404', 'N13-55.5103', 'N13-55.8702', 'N13-55.8703', 'N13-55.9201', 'N13-56.0x00x003', 'N13-56.0x00x005', 'N13-56.0x00x006', 'N13-56.0x00x007', 'N13-56.0x00x011', 'N13-56.0x00x012', 'N13-56.0x00x013', 'N13-56.0x02', 'N13-56.0x03', 'N13-56.0x04', 'N13-56.0x06', 'N13-56.0x06+59.8x03', 'N13-56.0x07', 'N13-56.2x04', 'N13-56.3100', 'N13-56.7402', 'N13-59.8x00x005', 'N13-59.8x03', 'N13-59.8x03,56.3100', 'N13-59.9900x002', 'N13-59.9901', 'N13-97.6204', 'N13-98.5101', 'N13-98.5103', 'N13-null', 'N13-ZHBZ-ZDXCZ', 'N13-ZHBZ-ZLXSS', 'N13-ZHBZ-ZLXCZ', 'N15.1-null', 'N15.9-null', 'N15-ZHBZ-ZDXCZ', 'N15-ZHBZ-ZLXSS', 'N15-ZHBZ-ZLXCZ', 'N17.8-null', 'N17.9-null', 'N17-38.9502', 'N17-39.9500', 'N17-39.9500x007', 'N17-55.2300x001', 'N17-ZHBZ-ZDXCZ', 'N17-ZHBZ-ZLXCZ', 'N18.2-null', 'N18.3-null', 'N18.4-null', 'N18.5-39.5000x021', 'N18.5-39.9500,34.0401', 'N18.5-39.9500,34.9101', 'N18.5-39.9500x007,39.9600x003', 'N18.5-54.9800x007', 'N18.5-97.8900x004', 'N18.5-null', 'N18.9-86.0600x004', 'N18.9-null', 'N18-34.9101', 'N18-38.9501', 'N18-38.9502', 'N18-38.9502,39.9500', 'N18-39.2700x001', 'N18-39.2700x001,38.9501', 'N18-39.2700x001,38.9501,39.9500', 'N18-39.4200x001', 'N18-39.5000x025', 'N18-39.5000x032', 'N18-39.9500', 'N18-39.9500,39.9600x003', 'N18-39.9500x007', 'N18-39.9500x007,38.9502', 'N18-39.9501', 'N18-39.9600x003', 'N18-41.3800x001', 'N18-54.9101', 'N18-54.9300x004', 'N18-54.9300x006', 'N18-54.9300x011', 'N18-54.9800', 'N18-54.9800x005', 'N18-54.9800x006', 'N18-54.9800x008', 'N18-55.2300x001', 'N18-null', 'N18-ZHBZ-ZDXCZ', 'N18-ZHBZ-ZLXSS', 'N18-ZHBZ-ZLXCZ', 'N19.x-null', 'N19-38.9501', 'N19-39.2700x001', 'N19-39.9500,39.9600x003', 'N19-39.9500x007', 'N19-55.5103', 'N19-null', 'N19-ZHBZ-ZDXCZ', 'N19-ZHBZ-ZLXSS', 'N19-ZHBZ-ZLXCZ', 'N20.0-59.8x04', 'N20-55.0302', 'N20-55.0401', 'N20-55.0402', 'N20-55.0403', 'N20-55.0404', 'N20-56.0x00x003', 'N20-56.0x00x005', 'N20-56.0x00x006', 'N20-56.0x00x007', 'N20-56.0x00x011', 'N20-56.0x00x012', 'N20-56.0x00x013', 'N20-56.0x02', 'N20-56.0x03', 'N20-56.0x03,59.8x01,59.8x03', 'N20-56.0x04', 'N20-56.0x06', 'N20-56.0x07', 'N20-56.3100', 'N20-59.8x03', 'N20-59.8x03,56.3100', 'N20-97.6204', 'N20-97.6205', 'N20-98.5101', 'N20-98.5103', 'N20-ZHBZ-ZDXCZ', 'N20-null', 'N20-ZHBZ-ZLXSS', 'N20-ZHBZ-ZLXCZ', 'N21.0-57.3200x001', 'N21-57.0x00x007', 'N21-57.0x00x009', 'N21-57.0x00x011', 'N21-57.0x00x012', 'N21-57.0x06', 'N21-57.0x07', 'N21-57.1902', 'N21-58.6x00x003', 'N21-null', 'N21-ZHBZ-ZLXSS', 'N23.x-null', 'N25-null', 'N26.x-null', 'N28.8-56.3100', 'N28.8-56.4103', 'N28-55.0105', 'N28-55.0106', 'N28-55.9206', 'N28-55.9601', 'N28-ZHBZ-ZDXCZ', 'N28-null', 'N28-ZHBZ-ZLXSS', 'N28-ZHBZ-ZLXCZ', 'N30.0-null', 'N30.2-null', 'N30.8-null', 'N30.9-null', 'N30-57.3200x001', 'N30-57.4900x001', 'N30-ZHBZ-ZDXCZ', 'N30-ZHBZ-ZLXCZ', 'N31.9-57.1800x001', 'N31-57.1700x001', 'N31-57.1701', 'N31-null', 'N32.8-57.3200x001', 'N32.8-null', 'N32.9-57.3200x001', 'N32.9-null', 'N32-57.4900x001', 'N32-57.4902', 'N32-ZHBZ-ZDXCZ', 'N32-ZHBZ-ZLXSS', 'N34-null', 'N35-57.3200x001', 'N35-58.3103', 'N35-58.3905', 'N35-58.5x00', 'N35-ZHBZ-ZDXCZ', 'N35-null', 'N35-ZHBZ-ZLXSS', 'N36.2-null', 'N36.8-null', 'N36.9-null', 'N36-58.3901', 'N36-58.3906', 'N36-ZHBZ-ZLXSS', 'N39.0-56.3100', 'N39.0-59.8x03', 'N39.0-86.0600x004', 'N39.0-null', 'N39.3-58.4902', 'N39.3-null', 'N39.4-null', 'N39.8-null', 'N39.9-null', 'N39-57.3200x001', 'N39-59.5x00', 'N39-59.5x01', 'N39-59.7903', 'N39-59.9900x002', 'N39-59.9901', 'N39-70.5001', 'N39-97.6204', 'N39-97.6205', 'N39-null', 'N39-ZHBZ-ZDXCZ', 'N39-ZHBZ-ZLXSS', 'N39-ZHBZ-ZLXCZ', 'N40.x-null', 'N40-57.1700x001', 'N40-57.1701', 'N40-57.1800x001', 'N40-57.2100', 'N40-57.3200x001', 'N40-57.4900x001', 'N40-60.1100x002', 'N40-60.1100x003', 'N40-60.1101', 'N40-60.2100x001', 'N40-60.2900x003', 'N40-60.2900x004', 'N40-60.2901', 'N40-60.2902', 'N40-null', 'N40-ZHBZ-ZDXCZ', 'N40-ZHBZ-ZLXSS', 'N40-ZHBZ-ZLXCZ', 'N41.0-null', 'N41.1-null', 'N41.3-null', 'N41.8-null', 'N41.9-null', 'N41-ZHBZ-ZDXCZ', 'N41-ZHBZ-ZLXSS', 'N42-ZHBZ-ZDXCZ', 'N42-null', 'N42-ZHBZ-ZLXSS', 'N43.3-null', 'N43-61.2x01', 'N43-61.2x02', 'N43-61.4900x002', 'N43-61.4901', 'N43-61.4904', 'N43-61.4905', 'N43-62.5x00,61.4904', 'N43-63.1x00x003', 'N43-63.1x02', 'N43-63.3x02', 'N43-null', 'N43-ZHBZ-ZLXSS', 'N44.x-61.0x00x003', 'N44.x-null', 'N44-62.3x00', 'N44-62.5x00', 'N44-62.5x02', 'N44-63.5201', 'N45-62.3x00', 'N45-63.4x00', 'N45-null', 'N45-ZHBZ-ZLXSS', 'N47-64.0x00', 'N47-64.9100x003', 'N47-null', 'N48-64.0x00', 'N48-64.2x01', 'N48-null', 'N48-ZHBZ-ZLXSS', 'N49-61.0x02', 'N49-null', 'N49-ZHBZ-ZLXSS', 'N50-61.3x03', 'N50-62.3x00', 'N50-63.2x00', 'N50-63.3x03', 'N50-null', 'N50-ZHBZ-ZLXSS', 'N60-85.1100x001', 'N60-85.1200x001', 'N60-85.2100x003', 'N60-85.2100x019', 'N60-85.2101', 'N60-85.2101,85.2100x003', 'N60-85.2200', 'N60-85.2301', 'N60-null', 'N60-ZHBZ-ZLXSS', 'N61.x-85.0x01', 'N61.x-null', 'N61-85.0x00x002', 'N61-85.0x02', 'N61-85.1100x001', 'N61-85.1200x001', 'N61-85.2100x003', 'N61-85.2101', 'N61-85.2200', 'N61-85.2301', 'N61-ZHBZ-ZLXSS', 'N62.x-null', 'N62-85.2100x003', 'N62-85.2101', 'N62-85.2301', 'N62-85.4100x001', 'N62-null', 'N62-ZHBZ-ZDXCZ', 'N62-ZHBZ-ZLXSS', 'N63.x-85.1100x001', 'N63.x-null', 'N63-85.2100x003', 'N63-85.2100x019', 'N63-85.2100x022', 'N63-85.2101', 'N63-85.2200', 'N63-85.2301', 'N63-null', 'N63-ZHBZ-ZLXSS', 'N64.5-null', 'N64.9-null', 'N64-85.2100x003', 'N70.1-66.6104', 'N70.1-66.7905', 'N70.9-65.2501', 'N70.9-65.4100', 'N70-66.4x02', 'N70-66.5102', 'N70-ZHBZ-ZDXCZ', 'N70-null', 'N70-ZHBZ-ZLXSS', 'N71.9-68.2913', 'N71-68.1200x001', 'N71-68.2915', 'N71-69.0901', 'N71-69.0902', 'N71-null', 'N72-67.1200x001', 'N72-67.2x00', 'N72-67.3201', 'N72-67.3202', 'N72-67.3904', 'N72-68.1200x001', 'N72-69.0901', 'N72-69.0902', 'N72-null', 'N72-ZHBZ-ZLXSS', 'N72-ZHBZ-ZLXCZ', 'N73.0-null', 'N73.1-null', 'N73.3-null', 'N73.4-null', 'N73.6-69.0902', 'N73.6-null', 'N73.8-null', 'N73.9-null', 'N73-54.5100x009', 'N73-67.1200x001', 'N73-68.1200x001', 'N73-68.2101', 'N73-69.0901', 'N73-ZHBZ-ZDXCZ', 'N73-ZHBZ-ZLXSS', 'N73-ZHBZ-ZLXCZ', 'N75-71.2200x001', 'N75-71.2200x002', 'N75-71.2400x001', 'N75-71.2400x003', 'N75-71.2900x002', 'N75-null', 'N76-71.0902', 'N76-71.3x04', 'N76-ZHBZ-ZDXCZ', 'N76-null', 'N76-ZHBZ-ZLXSS', 'N76-ZHBZ-ZLXCZ', 'N80.0-68.2906', 'N80.0-68.2913', 'N80.0-null', 'N80.1-54.5100x009', 'N80.1-null', 'N80.9-null', 'N80-54.3x01', 'N80-65.2501', 'N80-65.2501,66.6100x007', 'N80-65.2501,68.2912', 'N80-65.2901', 'N80-65.4100', 'N80-68.1200x001', 'N80-68.2500x001', 'N80-68.2912', 'N80-68.2915', 'N80-68.3901', 'N80-68.4100', 'N80-68.4100,65.2501,66.5102', 'N80-68.4100,65.6300', 'N80-68.4901', 'N80-68.4901,65.6100', 'N80-68.4901,66.5100', 'N80-68.5100,66.5102', 'N80-69.0901', 'N80-69.0902', 'N80-ZHBZ-ZDXCZ', 'N80-ZHBZ-ZLXSS', 'N80-ZHBZ-ZLXCZ', 'N81.2-68.4901', 'N81.2-69.2210', 'N81.2-70.7700x004', 'N81.8-71.7900x001', 'N81-68.4100', 'N81-68.4100,65.6300,70.5001', 'N81-68.5900x003', 'N81-68.5901', 'N81-69.2200x007', 'N81-69.2201', 'N81-69.2212', 'N81-70.5001', 'N81-70.5101', 'N81-70.5201', 'N81-71.7904', 'N81-ZHBZ-ZDXCZ', 'N81-null', 'N81-ZHBZ-ZLXSS', 'N81-ZHBZ-ZLXCZ', 'N82.3-null', 'N82-ZHBZ-ZLXSS', 'N83.1-65.7905', 'N83.2-65.3100', 'N83.2-65.5300', 'N83.8-54.5101', 'N83.8-66.6100x012', 'N83-54.2100', 'N83-65.0105', 'N83-65.2501', 'N83-65.2501,66.6100x007', 'N83-65.2503', 'N83-65.2900x011', 'N83-65.2901', 'N83-65.4100', 'N83-65.4900x001', 'N83-65.6300', 'N83-65.7900x008', 'N83-66.4x02', 'N83-66.6100x007', 'N83-66.6104', 'N83-68.4100,65.6300', 'N83-ZHBZ-ZDXCZ', 'N83-null', 'N83-ZHBZ-ZLXSS', 'N83-ZHBZ-ZLXCZ', 'N84.0-68.2101', 'N84.0-69.5901', 'N84.0-97.7102', 'N84.0-null', 'N84.1-null', 'N84-67.2x00', 'N84-67.3201', 'N84-67.3202', 'N84-67.3203', 'N84-67.3902', 'N84-67.3904', 'N84-68.1200x001', 'N84-68.1602', 'N84-68.2302', 'N84-68.2903', 'N84-68.2913', 'N84-68.2913,67.3203', 'N84-68.2915', 'N84-68.2915,67.3203', 'N84-68.2917', 'N84-68.4100,65.6300', 'N84-69.0901', 'N84-69.0902', 'N84-69.0902,97.7102', 'N84-70.3301', 'N84-ZHBZ-ZLXSS', 'N84-ZHBZ-ZLXCZ', 'N85.0-67.3203', 'N85.0-67.3902', 'N85.0-69.5901', 'N85.0-97.7102', 'N85-68.1200x001', 'N85-68.1602', 'N85-68.2101', 'N85-68.2302', 'N85-68.2913', 'N85-68.2915', 'N85-68.2917', 'N85-68.4100', 'N85-68.4901', 'N85-69.0901', 'N85-69.0902', 'N85-ZHBZ-ZDXCZ', 'N85-null', 'N85-ZHBZ-ZLXSS', 'N85-ZHBZ-ZLXCZ', 'N86.x-null', 'N87.1-68.4901', 'N87-67.1200x001', 'N87-67.2x00', 'N87-67.3201', 'N87-67.3202', 'N87-67.3302', 'N87-68.4100,65.6300', 'N87-null', 'N87-ZHBZ-ZLXSS', 'N88-67.2x00', 'N88-67.3201', 'N88-67.3202', 'N88-67.3203', 'N88-67.3902', 'N88-67.3904', 'N88-ZHBZ-ZDXCZ', 'N88-null', 'N88-ZHBZ-ZLXSS', 'N88-ZHBZ-ZLXCZ', 'N89.8-70.3301', 'N89.8-70.7100', 'N89.8-null', 'N89.9-null', 'N89-ZHBZ-ZLXSS', 'N90.4-null', 'N90.7-null', 'N90.8-null', 'N90.9-null', 'N90-71.0900x004', 'N90-71.3x04', 'N90-ZHBZ-ZLXSS', 'N91.2-null', 'N91-null', 'N92-68.1200x001', 'N92-69.0901', 'N92-69.0902', 'N92-null', 'N92-ZHBZ-ZLXSS', 'N92-ZHBZ-ZLXCZ', 'N93.9-68.2101', 'N93-67.3902', 'N93-68.1200x001', 'N93-68.1200x001,97.7101', 'N93-68.1602', 'N93-68.2302', 'N93-68.2913', 'N93-68.2915', 'N93-68.2917', 'N93-68.4100', 'N93-68.4901', 'N93-69.0901', 'N93-69.0901,97.7101', 'N93-69.0902', 'N93-69.0902,97.7102', 'N93-69.5901', 'N93-98.1600x002', 'N93-null', 'N93-ZHBZ-ZLXSS', 'N93-ZHBZ-ZLXCZ', 'N94-ZHBZ-ZDXCZ', 'N94-null', 'N94-ZHBZ-ZLXSS', 'N94-ZHBZ-ZLXCZ', 'N95.0-68.4100', 'N95.0-null', 'N95.1-null', 'N95.2-null', 'N95.8-null', 'N95-68.1200x001', 'N95-68.2915', 'N95-69.0901', 'N95-69.0902', 'N95-ZHBZ-ZLXSS', 'N99.8-null', 'N99-69.4903', 'N99-ZHBZ-ZLXSS', 'O00.1-66.0201', 'O00.1-null', 'O00.8-69.4900x005', 'O00.8-69.4903', 'O00.8-null', 'O00.9-null', 'O00-54.1100', 'O00-54.2100', 'O00-66.0100x006', 'O00-66.0103', 'O00-66.0103,65.2501', 'O00-66.0103,66.6100x007', 'O00-66.0203', 'O00-66.4x00', 'O00-66.4x02', 'O00-66.4x02,65.2501', 'O00-66.5102', 'O00-66.6104', 'O00-66.6200', 'O00-66.6200x003', 'O00-66.6200x004', 'O00-66.6201', 'O00-66.6201,65.2501', 'O00-66.6901', 'O00-66.6902', 'O00-68.1200x001', 'O00-68.2500x001', 'O00-69.0101', 'O00-69.5102', 'O00-69.5901', 'O00-74.3x00x018', 'O00-74.3x04', 'O00-74.3x06', 'O00-74.3x08', 'O00-99.2504', 'O00-99.2901', 'O00-ZHBZ-ZLXSS', 'O00-ZHBZ-ZLXCZ', 'O01-69.5102', 'O01-69.5901', 'O01-null', 'O01-ZHBZ-ZLXCZ', 'O02-69.0100x002', 'O02-69.0101', 'O02-69.0200x003', 'O02-69.0201', 'O02-69.5101', 'O02-69.5102', 'O02-69.5202', 'O02-69.5901', 'O02-null', 'O02-ZHBZ-ZLXCZ', 'O03-69.0200x003', 'O03-69.0201', 'O03-null', 'O03-ZHBZ-ZLXCZ', 'O04-69.0100x002', 'O04-69.0200x003', 'O04-69.0201', 'O04-69.5101', 'O04-69.5102', 'O04-69.5202', 'O04-75.0x02', 'O04-null', 'O08-68.1200x001', 'O08-68.2101', 'O08-null', 'O08-ZHBZ-ZLXSS', 'O08-ZHBZ-ZLXCZ', 'O10-null', 'O11-null', 'O13-null', 'O14-null', 'O20-null', 'O21-null', 'O21-ZHBZ-ZLXCZ', 'O23-null', 'O24-null', 'O26.6-null', 'O26.8-null', 'O26.9-null', 'O26-ZHBZ-ZLXCZ', 'O28-null', 'O30.0-null', 'O32-ZHBZ-ZLXSS', 'O34-65.2501', 'O34-67.5901', 'O34-null', 'O35-69.0200x003', 'O35-75.0x02', 'O35-null', 'O35-ZHBZ-ZLXCZ', 'O36-69.0200x003', 'O36-null', 'O36-ZHBZ-ZLXCZ', 'O41-null', 'O42-null', 'O44-null', 'O47-null', 'O60-null', 'O68.9-null', 'O72.1-75.6902', 'O72.1-null', 'O72.2-null', 'O72-ZHBZ-ZLXSS', 'O72-ZHBZ-ZLXCZ', 'O86-null', 'O90-null', 'O91-null', 'O98-null', 'O99-47.0901', 'O99-null', 'O99-ZHBZ-ZLXSS', 'O99-ZHBZ-ZLXCZ', 'P00-null', 'P01.5-null', 'P05-null', 'P07.101-93.9000', 'P07.102-96.7201', 'P07.1-93.9000x002', 'P07.1-96.7101', 'P07.300x021-93.9001', 'P07.3-93.9000x002', 'P07.3-96.7101', 'P07-03.3101', 'P07-38.9200', 'P07-93.9000', 'P07-93.9001', 'P07-96.0400', 'P07-null', 'P08.1-null', 'P20.0-null', 'P20.1-null', 'P20.9-null', 'P21.9-93.9000', 'P21-93.9001', 'P21-null', 'P21-ZHBZ-ZLXCZ', 'P22.0-93.9000', 'P22.0-93.9000,31.9400', 'P22.0-93.9000x002', 'P22.0-93.9000x002,96.0400', 'P22.0-93.9001', 'P22.0-93.9001,96.0400', 'P22.0-96.0400', 'P22.0-96.7101', 'P22.0-null', 'P22.1-null', 'P22.8-null', 'P22-null', 'P22-ZHBZ-ZLXCZ', 'P23-03.3101', 'P23-93.9000', 'P23-93.9000x002', 'P23-93.9001', 'P23-96.7101', 'P23-null', 'P23-ZHBZ-ZLXCZ', 'P24-93.9001', 'P24-null', 'P28.2-null', 'P28.5-93.9001', 'P28.5-96.7101', 'P28.5-null', 'P28.8-null', 'P28-null', 'P28-ZHBZ-ZLXCZ', 'P29.4-null', 'P36-03.3101', 'P36-null', 'P36-ZHBZ-ZLXCZ', 'P38-null', 'P39-null', 'P52-null', 'P54-null', 'P55.1-null', 'P55.9-null', 'P55-null', 'P57.9-null', 'P58-null', 'P59.0-null', 'P59.8-null', 'P59.9-null', 'P59-null', 'P61-null', 'P70-null', 'P74.0-null', 'P76-null', 'P77-null', 'P78.2-null', 'P78.3-null', 'P78.8-null', 'P78.9-null', 'P78-null', 'P81-null', 'P83-ZHBZ-ZLXSS', 'P90.x-null', 'P91-null', 'P92-null', 'P96-null', 'Q02-null', 'Q04.3-null', 'Q04.9-null', 'Q04-null', 'Q04-ZHBZ-ZLXCZ', 'Q10-ZHBZ-ZLXSS', 'Q12-13.4100x001', 'Q18.0-null', 'Q18.1-null', 'Q18-18.2100x006', 'Q18-29.2x00x001', 'Q18-29.5200x002', 'Q21.0-null', 'Q21.1-37.2100', 'Q21.1-null', 'Q21.8-null', 'Q21-35.5100x001', 'Q21-35.5200x001', 'Q21-35.5200x002', 'Q21-35.5201', 'Q21-35.5500x001', 'Q21-35.7100x009', 'Q21-35.7200x001', 'Q21-null', 'Q21-ZHBZ-ZDXCZ', 'Q21-ZHBZ-ZLXSS', 'Q21-ZHBZ-ZLXCZ', 'Q24-88.5500', 'Q24-ZHBZ-ZDXCZ', 'Q24-null', 'Q25.0-null', 'Q25-39.7800x008', 'Q25-null', 'Q27-39.9200', 'Q27-null', 'Q28.2-88.4101', 'Q28.2-null', 'Q28.3-88.4101', 'Q28.3-null', 'Q28-99.2904', 'Q28-ZHBZ-ZDXCZ', 'Q28-ZHBZ-ZLXSS', 'Q28-ZHBZ-ZLXCZ', 'Q33-null', 'Q38-25.9100x001', 'Q38-25.9900x001', 'Q43.1-null', 'Q43.8-null', 'Q43-ZHBZ-ZLXSS', 'Q44.6-null', 'Q44-ZHBZ-ZLXSS', 'Q51-68.2204', 'Q51-68.2206', 'Q52.3-70.1100', 'Q53-62.5x00', 'Q53-62.5x01', 'Q53-ZHBZ-ZLXSS', 'Q54-58.4901', 'Q55.6-null', 'Q55-64.4902', 'Q55-ZHBZ-ZLXSS', 'Q61.3-55.9206', 'Q61.3-null', 'Q61-55.0106', 'Q61-ZHBZ-ZLXCZ', 'Q62-null', 'Q62-ZHBZ-ZLXSS', 'Q64-ZHBZ-ZLXSS', 'Q65-81.5100', 'Q66-83.8500x003', 'Q66-null', 'Q66-ZHBZ-ZLXSS', 'Q67-34.7400x001', 'Q67-34.7400x010', 'Q67-34.7401', 'Q67-34.7402', 'Q67-ZHBZ-ZLXSS', 'Q68.0-null', 'Q68-ZHBZ-ZLXSS', 'Q69-84.0100x001', 'Q70-84.1102', 'Q70-86.8501', 'Q70-86.8502', 'Q74-null', 'Q74-ZHBZ-ZLXSS', 'Q76.4-null', 'Q78.4-77.6501', 'Q78.4-77.6701', 'Q78.4-null', 'Q78-ZHBZ-ZLXSS', 'Q79.2-null', 'Q79-53.4101', 'Q79-53.4201', 'Q79-53.4901', 'Q83-85.2401', 'Q85.0-null', 'Q85.1-null', 'Q85.9-null', 'Q85-32.2001', 'Q85-ZHBZ-ZLXSS', 'Q87-null', 'Q89.2-null', 'Q89-06.7x00', 'Q89-06.7x01', 'Q89-06.7x02', 'Q89-ZHBZ-ZLXSS', 'Q90-null', 'R00.0-null', 'R00.1-null', 'R00.2-null', 'R00.8-null', 'R00-88.5500', 'R00-ZHBZ-ZDXCZ', 'R00-ZHBZ-ZLXSS', 'R00-ZHBZ-ZLXCZ', 'R02.x-null', 'R03.0-null', 'R04.0-21.3103', 'R04.0-21.6903', 'R04.0-null', 'R04.2-null', 'R04.8-null', 'R04.9-null', 'R04-21.0300x003', 'R04-21.0300x004', 'R04-21.0302', 'R04-21.0400', 'R04-21.0905', 'R04-33.2200x003', 'R04-33.2302', 'R04-33.2403', 'R04-39.7902', 'R04-null', 'R04-ZHBZ-ZDXCZ', 'R04-ZHBZ-ZLXSS', 'R04-ZHBZ-ZLXCZ', 'R05.x-null', 'R05-ZHBZ-ZLXCZ', 'R06.5-27.6906', 'R06.5-28.6x01', 'R06-28.2x03', 'R06-28.3x03', 'R06-null', 'R06-ZHBZ-ZLXSS', 'R06-ZHBZ-ZLXCZ', 'R07-88.5500', 'R07-ZHBZ-ZDXCZ', 'R07-null', 'R09.0-null', 'R09.1-null', 'R09.2-null', 'R09.8-null', 'R09-88.5500', 'R09-ZHBZ-ZDXCZ', 'R09-ZHBZ-ZLXCZ', 'R10.0-null', 'R10.1-null', 'R10.2-null', 'R10.3-null', 'R10.4-null', 'R10-44.1300x001', 'R10-44.1401', 'R10-45.2302', 'R10-47.0100', 'R10-null', 'R10-ZHBZ-ZDXCZ', 'R10-ZHBZ-ZLXSS', 'R10-ZHBZ-ZLXCZ', 'R11.x-null', 'R11-44.1300x001', 'R11-ZHBZ-ZLXCZ', 'R13.x-null', 'R14.x-null', 'R14-44.1300x001', 'R17.0-null', 'R17.9-null', 'R17-null', 'R17-ZHBZ-ZDXCZ', 'R17-ZHBZ-ZLXCZ', 'R18.x-null', 'R18-54.9101', 'R18-54.9105', 'R18-ZHBZ-ZDXCZ', 'R18-ZHBZ-ZLXSS', 'R18-ZHBZ-ZLXCZ', 'R19-45.2302', 'R19-65.2501', 'R19-null', 'R19-ZHBZ-ZLXSS', 'R19-ZHBZ-ZLXCZ', 'R20-null', 'R21.x-null', 'R22-18.2101', 'R22-18.2900x003', 'R22-18.2901', 'R22-27.9900x005', 'R22-34.4x01', 'R22-54.3x01', 'R22-54.3x03', 'R22-54.4x00x012', 'R22-82.2900x001', 'R22-83.3101', 'R22-83.3200', 'R22-83.3200x001', 'R22-83.3200x009', 'R22-83.3200x012', 'R22-83.3900x017', 'R22-83.3904', 'R22-86.3x02', 'R22-86.3x03', 'R22-86.3x13', 'R22-86.4x01', 'R22-86.4x02', 'R22-ZHBZ-ZDXCZ', 'R22-null', 'R22-ZHBZ-ZLXSS', 'R23-null', 'R25-null', 'R26-null', 'R26-ZHBZ-ZLXCZ', 'R27-null', 'R27-ZHBZ-ZLXCZ', 'R29-null', 'R31.x-null', 'R31-57.3200x001', 'R31-ZHBZ-ZLXSS', 'R31-ZHBZ-ZLXCZ', 'R32-null', 'R33.x-null', 'R33-57.1700x001', 'R33-57.1701', 'R33-57.1800x001', 'R33-57.2100', 'R33-57.3200x001', 'R33-60.2900x004', 'R33-60.2901', 'R33-ZHBZ-ZDXCZ', 'R33-ZHBZ-ZLXSS', 'R33-ZHBZ-ZLXCZ', 'R35.x-null', 'R40.1-null', 'R40.2-96.0400', 'R40.2-null', 'R40-ZHBZ-ZDXCZ', 'R40-ZHBZ-ZLXCZ', 'R42-88.4101', 'R42-ZHBZ-ZDXCZ', 'R42-null', 'R42-ZHBZ-ZLXSS', 'R42-ZHBZ-ZLXCZ', 'R45.8-null', 'R46.2-null', 'R47-null', 'R47-ZHBZ-ZLXCZ', 'R49.0-null', 'R50.8-null', 'R50.9-null', 'R50-03.3101', 'R50-41.3800x001', 'R50-ZHBZ-ZDXCZ', 'R50-ZHBZ-ZLXCZ', 'R51-03.3101', 'R51-ZHBZ-ZDXCZ', 'R51-null', 'R51-ZHBZ-ZLXSS', 'R51-ZHBZ-ZLXCZ', 'R52.0-null', 'R52.1-null', 'R52.2-null', 'R52.9-null', 'R52-ZHBZ-ZLXSS', 'R52-ZHBZ-ZLXCZ', 'R53.x-null', 'R53-ZHBZ-ZDXCZ', 'R53-ZHBZ-ZLXCZ', 'R54.x-null', 'R55-88.5500', 'R55-ZHBZ-ZDXCZ', 'R55-null', 'R55-ZHBZ-ZLXCZ', 'R56-03.3101', 'R56-null', 'R57.0-96.0400', 'R57.0-96.0400,96.7101', 'R57.0-null', 'R57.1-null', 'R57.2-44.4102', 'R57.2-96.0400', 'R57.2-96.7101', 'R57.2-null', 'R57.8-null', 'R57.9-96.0400', 'R57.9-null', 'R57-39.6500', 'R57-39.9500', 'R57-39.9500x007', 'R57-96.7201', 'R57-null', 'R57-ZHBZ-ZDXCZ', 'R57-ZHBZ-ZLXSS', 'R57-ZHBZ-ZLXCZ', 'R58.x-null', 'R58-ZHBZ-ZLXSS', 'R58-ZHBZ-ZLXCZ', 'R59.0-null', 'R59.9-null', 'R59-40.1101', 'R59-40.1103', 'R59-40.2900x021', 'R59-ZHBZ-ZDXCZ', 'R59-ZHBZ-ZLXSS', 'R59-ZHBZ-ZLXCZ', 'R60-ZHBZ-ZDXCZ', 'R60-null', 'R61-05.0x01', 'R61-05.2904', 'R61-null', 'R61-ZHBZ-ZLXSS', 'R62-94.2901', 'R62-null', 'R62-ZHBZ-ZLXCZ', 'R63-null', 'R64.x-null', 'R64-ZHBZ-ZDXCZ', 'R64-ZHBZ-ZLXCZ', 'R68.8-41.3800x001', 'R68.8-99.2800x006', 'R68.8-null', 'R68-null', 'R68-ZHBZ-ZDXCZ', 'R68-ZHBZ-ZLXSS', 'R68-ZHBZ-ZLXCZ', 'R73-null', 'R74-null', 'R75.x-null', 'R77-ZHBZ-ZDXCZ', 'R77-null', 'R77-ZHBZ-ZLXCZ', 'R79-null', 'R79-ZHBZ-ZLXCZ', 'R80-null', 'R90.0-01.5918', 'R90-01.5901', 'R90-03.3101', 'R90-ZHBZ-ZDXCZ', 'R90-null', 'R90-ZHBZ-ZLXSS', 'R90-ZHBZ-ZLXCZ', 'R91.x-null', 'R91-32.2400x001', 'R91-32.2400x002', 'R91-33.2200x003', 'R91-33.2302', 'R91-33.2400x001', 'R91-33.2403', 'R91-33.2600x001', 'R91-33.2600x002', 'R91-33.2700x001', 'R91-33.2702', 'R91-34.0401', 'R91-34.9101', 'R91-34.9103', 'R91-null', 'R91-ZHBZ-ZDXCZ', 'R91-ZHBZ-ZLXSS', 'R91-ZHBZ-ZLXCZ', 'R93.2-null', 'R93.3-44.1301', 'R93.3-null', 'R93.4-57.3200x001', 'R93.4-null', 'R93.5-null', 'R93.8-68.4100', 'R93.8-null', 'R93-39.7903', 'R93-43.4107', 'R93-44.1300x001', 'R93-44.1401', 'R93-45.2302', 'R93-50.1100x001', 'R93-50.1100x005', 'R93-54.9101', 'R93-57.4900x001', 'R93-68.1200x001', 'R93-68.2913', 'R93-68.2915', 'R93-68.2917', 'R93-69.0901', 'R93-69.0902', 'R93-98.1600x002', 'R93-null', 'R93-ZHBZ-ZDXCZ', 'R93-ZHBZ-ZLXSS', 'R93-ZHBZ-ZLXCZ', 'R94-44.1300x001', 'R94-ZHBZ-ZDXCZ', 'R94-null', 'R94-ZHBZ-ZLXCZ', 'R96.0-null', 'R96-ZHBZ-ZLXCZ', 'R99.x-null', 'S00-86.5902', 'S00-null', 'S00-ZHBZ-ZLXSS', 'S00-ZHBZ-ZLXCZ', 'S01.5-24.3200x001', 'S01-08.8101', 'S01-08.8101', 'S01-18.2900x017', 'S01-27.4300x010', 'S01-27.5100', 'S01-83.6500x019', 'S01-86.2200x011', 'S01-86.2201', 'S01-86.5900x006', 'S01-86.5902', 'S01-null', 'S01-ZHBZ-ZLXSS', 'S01-ZHBZ-ZLXCZ', 'S02.0-null', 'S02.1-null', 'S02.2-null', 'S02.4-null', 'S02.6-null', 'S02.7-null', 'S02.8-null', 'S02.9-null', 'S02-21.7100', 'S02-21.7200x001', 'S02-21.8400x002,21.7100', 'S02-76.7201', 'S02-76.7401', 'S02-76.7602', 'S02-null', 'S02-ZHBZ-ZLXSS', 'S02-ZHBZ-ZLXCZ', 'S04-null', 'S05.3-10.6x00x001', 'S05.5-14.7401', 'S05.8-14.7401', 'S05-09.7301', 'S05-10.6x00x002', 'S05-11.5100', 'S05-16.8200', 'S05-null', 'S05-ZHBZ-ZLXSS', 'S05-ZHBZ-ZLXCZ', 'S06.0-null', 'S06.2-03.3101', 'S06.2-null', 'S06.3-null', 'S06.4-null', 'S06.5-01.3104', 'S06.5-03.3101', 'S06.5-null', 'S06.6-03.3101', 'S06.6-null', 'S06.7-03.3101', 'S06.7-96.7101', 'S06.7-null', 'S06.8-null', 'S06.9-null', 'S06-01.2400x013', 'S06-01.2408', 'S06-01.2409', 'S06-01.3108', 'S06-01.3900x009', 'S06-86.5900x006', 'S06-86.5902', 'S06-null', 'S06-ZHBZ-ZDXCZ', 'S06-ZHBZ-ZLXSS', 'S06-ZHBZ-ZLXCZ', 'S08-86.5902', 'S08-null', 'S08-ZHBZ-ZLXSS', 'S09.9-86.5900x006', 'S09-19.4x00x004', 'S09-86.5902', 'S09-null', 'S09-ZHBZ-ZLXSS', 'S10.9-null', 'S11-ZHBZ-ZLXSS', 'S12-03.5302', 'S12-null', 'S12-ZHBZ-ZLXSS', 'S13.1-null', 'S13.4-null', 'S13.6-null', 'S14.0-null', 'S14.1-03.0900x005', 'S14.1-80.5100x008', 'S14.1-80.5102', 'S14.1-null', 'S14.3-null', 'S14-03.0900x003', 'S14-81.0200x001', 'S14-ZHBZ-ZLXSS', 'S14-ZHBZ-ZLXCZ', 'S19.9-null', 'S20-null', 'S22.0-03.9102', 'S22.4-79.3900x049,34.0401', 'S22-03.5304', 'S22-03.5304,03.0900x010', 'S22-03.5304,78.0900x009', 'S22-34.0401', 'S22-78.4904', 'S22-79.3900x049', 'S22-79.3903', 'S22-81.6500', 'S22-81.6500,78.0900x009', 'S22-81.6500,78.0900x018', 'S22-81.6600x001', 'S22-81.6600x002', 'S22-81.6600x003', 'S22-81.6601', 'S22-84.5501', 'S22-84.8205', 'S22-ZHBZ-ZDXCZ', 'S22-null', 'S22-ZHBZ-ZLXSS', 'S22-ZHBZ-ZLXCZ', 'S24.1-null', 'S27-34.0401', 'S27-98.0201', 'S27-ZHBZ-ZDXCZ', 'S27-null', 'S27-ZHBZ-ZLXSS', 'S27-ZHBZ-ZLXCZ', 'S29-null', 'S29-ZHBZ-ZLXSS', 'S29-ZHBZ-ZLXCZ', 'S30-71.0900x004', 'S30-null', 'S30-ZHBZ-ZLXSS', 'S31-71.7101', 'S31-null', 'S31-ZHBZ-ZLXSS', 'S32.0-03.0900x010', 'S32.0-78.5900x022', 'S32.0-83.9105', 'S32-03.5300x001', 'S32-03.5301', 'S32-03.5305', 'S32-03.5305,03.0900x010', 'S32-03.5305,78.0900x010', 'S32-78.4904', 'S32-79.1903', 'S32-79.3900x025', 'S32-79.3900x037', 'S32-79.3900x043', 'S32-81.6500', 'S32-81.6600x001', 'S32-81.6600x002', 'S32-81.6601', 'S32-84.8205', 'S32-null', 'S32-ZHBZ-ZLXSS', 'S32-ZHBZ-ZLXCZ', 'S33.5-null', 'S33.7-null', 'S33-83.9105', 'S33-ZHBZ-ZLXSS', 'S33-ZHBZ-ZLXCZ', 'S34.1-null', 'S36.0-null', 'S36.1-null', 'S36-41.5x00', 'S36-41.5x01', 'S36-null', 'S36-ZHBZ-ZDXCZ', 'S36-ZHBZ-ZLXSS', 'S36-ZHBZ-ZLXCZ', 'S37.0-null', 'S37.3-null', 'S37-ZHBZ-ZDXCZ', 'S37-ZHBZ-ZLXSS', 'S39.0-null', 'S39.8-null', 'S39.9-null', 'S39-ZHBZ-ZLXSS', 'S39-ZHBZ-ZLXCZ', 'S40.0-null', 'S41-ZHBZ-ZLXSS', 'S42.0-null', 'S42.1-null', 'S42.2-81.8300x006', 'S42.2-null', 'S42.3-null', 'S42.4-null', 'S42-78.5100x016', 'S42-78.5102', 'S42-78.5200x005', 'S42-78.5200x006', 'S42-78.6103', 'S42-79.0100x001', 'S42-79.1100x002', 'S42-79.1100x004', 'S42-79.1100x005', 'S42-79.1900x006', 'S42-79.1900x009', 'S42-79.1902', 'S42-79.2101', 'S42-79.2901', 'S42-79.3100x004', 'S42-79.3100x005', 'S42-79.3100x005,78.0200x001', 'S42-79.3100x005,78.0200x002', 'S42-79.3100x005,81.8300x006', 'S42-79.3100x006', 'S42-79.3100x007', 'S42-79.3100x008', 'S42-79.3101', 'S42-79.3101,81.8300x006', 'S42-79.3900x040', 'S42-79.3900x041', 'S42-79.3900x042', 'S42-79.3900x044', 'S42-79.3900x051', 'S42-79.3902', 'S42-79.3904', 'S42-81.8101', 'S42-null', 'S42-ZHBZ-ZLXSS', 'S42-ZHBZ-ZLXCZ', 'S43.0-null', 'S43.1-null', 'S43.4-null', 'S43-79.7100', 'S43-79.8100x003', 'S43-79.8100x004', 'S43-79.8100x006', 'S43-null', 'S43-ZHBZ-ZLXSS', 'S46.0-80.2100', 'S46.0-80.7101', 'S46.0-null', 'S46.8-null', 'S46-80.4101', 'S46-80.4102', 'S46-81.8300x006', 'S46-81.8300x008', 'S46-81.8300x008,83.8800x014', 'S46-81.9201', 'S46-83.9105', 'S46-null', 'S46-ZHBZ-ZLXSS', 'S46-ZHBZ-ZLXCZ', 'S49.9-null', 'S49-null', 'S49-ZHBZ-ZLXSS', 'S50-null', 'S50-ZHBZ-ZLXSS', 'S51-86.5900x006', 'S51-null', 'S51-ZHBZ-ZLXSS', 'S52.1-79.1200x004', 'S52.5-79.1200x004', 'S52.6-79.1200x004', 'S52.8-79.1200x004', 'S52-78.1301', 'S52-79.0201', 'S52-79.1200x003', 'S52-79.1200x003,79.1200x004', 'S52-79.1200x007', 'S52-79.1201', 'S52-79.2201', 'S52-79.2202', 'S52-79.3200x001', 'S52-79.3200x001,79.3200x011', 'S52-79.3200x002', 'S52-79.3200x010', 'S52-79.3200x011', 'S52-79.3200x011,78.0300x005', 'S52-79.3200x012', 'S52-79.3200x013', 'S52-79.3200x014', 'S52-79.3201', 'S52-79.3202', 'S52-null', 'S52-ZHBZ-ZLXSS', 'S52-ZHBZ-ZLXCZ', 'S53-null', 'S53-ZHBZ-ZLXSS', 'S54.0-04.3x11', 'S54.2-04.7410', 'S54-ZHBZ-ZLXSS', 'S55.1-39.3113', 'S55-ZHBZ-ZLXSS', 'S56-ZHBZ-ZLXSS', 'S59.9-null', 'S60-null', 'S60-ZHBZ-ZLXSS', 'S61.0-04.3x13', 'S61.0-04.7408', 'S61.0-39.3100x018', 'S61.0-86.6905', 'S61.0-86.7400x026', 'S61.0-86.8901', 'S61.0-null', 'S61.1-null', 'S61.7-null', 'S61.8-null', 'S61.9-39.3100x010', 'S61.9-81.9300x007', 'S61.9-82.4500x001', 'S61.9-83.2900x001', 'S61.9-86.7400x026', 'S61.9-null', 'S61-82.3601', 'S61-82.4500x013', 'S61-82.4501', 'S61-83.2900x002', 'S61-83.6401', 'S61-83.8803', 'S61-86.2200x011', 'S61-86.2201', 'S61-86.2701', 'S61-86.5900x006', 'S61-86.7300x003', 'S61-86.8900x011', 'S61-null', 'S61-ZHBZ-ZLXSS', 'S61-ZHBZ-ZLXCZ', 'S62.6-86.2201', 'S62-78.5400x006', 'S62-78.5900x031', 'S62-79.1300x004', 'S62-79.1302', 'S62-79.1400x002', 'S62-79.2302', 'S62-79.3300x005', 'S62-79.3300x008', 'S62-79.3302', 'S62-79.3400x004', 'S62-79.3400x004,79.6400', 'S62-79.3400x005', 'S62-79.3401', 'S62-79.6400', 'S62-86.5900x006', 'S62-86.8900x011', 'S62-null', 'S62-ZHBZ-ZLXSS', 'S62-ZHBZ-ZLXCZ', 'S63.4-81.9300x007', 'S63-79.8401', 'S63-null', 'S63-ZHBZ-ZLXSS', 'S64.1-04.7412', 'S64.3-04.7408', 'S64.4-83.2900x001', 'S64.4-83.2900x002', 'S64-04.3x13', 'S64-04.7410', 'S64-null', 'S64-ZHBZ-ZLXSS', 'S65.5-04.3x13', 'S65.5-04.7408', 'S65-39.3100x018', 'S65-39.3113', 'S65-null', 'S65-ZHBZ-ZLXSS', 'S66.1-null', 'S66.3-null', 'S66-82.4400x002', 'S66-82.4500x001', 'S66-82.4500x013', 'S66-82.4501', 'S66-82.5301', 'S66-83.6401', 'S66-ZHBZ-ZLXSS', 'S67-null', 'S67-ZHBZ-ZLXSS', 'S68.1-04.3x13', 'S68.1-39.3100x018', 'S68.1-79.3400x004', 'S68.1-86.5900x006', 'S68.1-null', 'S68-84.2101', 'S68-84.2201', 'S68-84.3x00', 'S68-86.8900x011', 'S68-ZHBZ-ZLXSS', 'S69.9-83.2900x002', 'S69-86.8900x011', 'S69-null', 'S69-ZHBZ-ZLXSS', 'S70.0-null', 'S70.1-null', 'S70.9-null', 'S70-ZHBZ-ZLXSS', 'S71.1-null', 'S71-ZHBZ-ZLXSS', 'S72.0-00.7600', 'S72.0-00.7800', 'S72.0-00.8500x001', 'S72.0-00.8600x001', 'S72.0-78.0501', 'S72.0-78.5500x007', 'S72.0-79.1500x006', 'S72.0-79.1500x007', 'S72.0-79.1500x008', 'S72.0-79.2501', 'S72.0-79.3500x016', 'S72.0-79.3500x017', 'S72.0-79.3500x018', 'S72.0-79.3501', 'S72.0-80.7500', 'S72.0-81.5100', 'S72.0-81.5200x004', 'S72.0-81.5201', 'S72.0-null', 'S72.1-00.7400', 'S72.1-38.7x04', 'S72.1-78.0500x001', 'S72.1-78.5500x003', 'S72.1-78.5501', 'S72.1-79.0500x002', 'S72.1-79.1500x006', 'S72.1-79.1500x007', 'S72.1-79.1500x008', 'S72.1-79.2501', 'S72.1-79.3500x016', 'S72.1-79.3500x017', 'S72.1-79.3500x018', 'S72.1-79.3500x018,78.0500x002', 'S72.1-79.3500x019', 'S72.1-79.3500x020', 'S72.1-79.3501', 'S72.1-81.5100', 'S72.1-81.5200x004', 'S72.1-81.5201', 'S72.1-null', 'S72.2-79.1500x006', 'S72.2-79.3500x018', 'S72.2-null', 'S72.3-79.1500x006', 'S72.3-79.3500x016', 'S72.3-79.3500x018', 'S72.3-79.3501', 'S72.3-null', 'S72.4-79.3500x016', 'S72.4-79.3500x018', 'S72.4-79.3501', 'S72.4-null', 'S72.9-78.5500x003', 'S72.9-79.1500x006', 'S72.9-79.3500x016', 'S72.9-79.3500x017', 'S72.9-79.3500x018', 'S72.9-79.3501', 'S72.9-81.5201', 'S72.9-null', 'S72-null', 'S72-ZHBZ-ZDXCZ', 'S72-ZHBZ-ZLXSS', 'S72-ZHBZ-ZLXCZ', 'S73-null', 'S73-ZHBZ-ZLXSS', 'S76-81.9500x001', 'S76-null', 'S76-ZHBZ-ZLXSS', 'S79-null', 'S80-80.1603', 'S80-86.0400x011', 'S80-null', 'S80-ZHBZ-ZLXSS', 'S81.9-86.0401', 'S81-86.2200x011', 'S81-86.2201', 'S81-null', 'S81-ZHBZ-ZLXSS', 'S82.0-null', 'S82.1-78.0701', 'S82.1-null', 'S82.2-79.0601', 'S82.2-null', 'S82.3-null', 'S82.4-null', 'S82.5-null', 'S82.6-null', 'S82.8-null', 'S82-78.1701', 'S82-78.5600x002', 'S82-78.5601', 'S82-78.5700x005', 'S82-78.5700x012', 'S82-78.6601', 'S82-78.6701', 'S82-78.6705', 'S82-79.1600x004', 'S82-79.1600x006', 'S82-79.1600x008', 'S82-79.1600x012', 'S82-79.1600x013', 'S82-79.1601', 'S82-79.1603', 'S82-79.2601', 'S82-79.2603', 'S82-79.2900x004', 'S82-79.3600x008', 'S82-79.3600x009', 'S82-79.3600x009,81.9400x001', 'S82-79.3600x010', 'S82-79.3600x012', 'S82-79.3600x013', 'S82-79.3600x013,78.0700x004', 'S82-79.3600x014', 'S82-79.3600x015', 'S82-79.3600x016', 'S82-79.3600x017', 'S82-79.3601', 'S82-79.3601,79.3602', 'S82-79.3602', 'S82-79.3603', 'S82-79.3604', 'S82-79.3900x001', 'S82-79.3900x002', 'S82-79.3900x052', 'S82-null', 'S82-ZHBZ-ZLXSS', 'S82-ZHBZ-ZLXCZ', 'S83.0-null', 'S83.2-80.2600', 'S83.2-80.7601', 'S83.2-80.8602', 'S83.2-null', 'S83.4-null', 'S83.5-80.8602', 'S83.5-null', 'S83.6-null', 'S83.7-null', 'S83-80.6x06', 'S83-81.4501', 'S83-81.4503', 'S83-81.4503,81.4700x013', 'S83-81.4504', 'S83-81.4504,81.4700x005', 'S83-81.4504,81.4700x013', 'S83-81.4505', 'S83-81.4600x001', 'S83-81.4700x005', 'S83-81.4700x013', 'S83-81.9201', 'S83-81.9600x022', 'S83-81.9600x023', 'S83-ZHBZ-ZLXSS', 'S83-ZHBZ-ZLXCZ', 'S84-null', 'S84-ZHBZ-ZLXSS', 'S85-ZHBZ-ZLXSS', 'S86-83.6402', 'S86-83.8800x001', 'S86-null', 'S86-ZHBZ-ZLXSS', 'S87.8-null', 'S89.9-null', 'S90-null', 'S90-ZHBZ-ZLXSS', 'S91.3-86.5900x006', 'S91-83.2900x003', 'S91-86.2200x011', 'S91-86.2201', 'S91-null', 'S91-ZHBZ-ZLXSS', 'S92.0-79.0700x005', 'S92.0-null', 'S92.1-null', 'S92.2-null', 'S92.3-null', 'S92.4-null', 'S92.5-null', 'S92.7-null', 'S92.9-null', 'S92-78.5800x006', 'S92-78.5900x034', 'S92-78.6900x002', 'S92-79.1700x005', 'S92-79.1700x009', 'S92-79.1700x010', 'S92-79.1700x013', 'S92-79.1800x002', 'S92-79.2700x004', 'S92-79.2702', 'S92-79.3700x013', 'S92-79.3700x013,78.0000x003', 'S92-79.3700x013,78.0900x001', 'S92-79.3700x013,78.0900x014', 'S92-79.3700x014', 'S92-79.3700x015', 'S92-79.3700x017', 'S92-79.3700x018', 'S92-79.3700x019', 'S92-79.3700x021', 'S92-79.3700x031', 'S92-79.3702', 'S92-79.3800x004', 'S92-null', 'S92-ZHBZ-ZLXSS', 'S92-ZHBZ-ZLXCZ', 'S93-null', 'S93-ZHBZ-ZLXSS', 'S93-ZHBZ-ZLXCZ', 'S95.0-39.3105', 'S95-ZHBZ-ZLXSS', 'S96-83.6400x013', 'S96-83.6400x015', 'S96-null', 'S96-ZHBZ-ZLXSS', 'S97-null', 'S97-ZHBZ-ZLXSS', 'S98-ZHBZ-ZLXSS', 'S99.7-null', 'S99.8-null', 'S99.9-null', 'S99-ZHBZ-ZLXSS', 'T00-null', 'T00-ZHBZ-ZLXSS', 'T01-null', 'T01-ZHBZ-ZLXSS', 'T02.3-79.3600x013', 'T02-null', 'T02-ZHBZ-ZLXSS', 'T02-ZHBZ-ZLXCZ', 'T03-null', 'T06.5-null', 'T06-null', 'T06-ZHBZ-ZLXSS', 'T07.x-null', 'T07-ZHBZ-ZLXSS', 'T08.x-81.6500', 'T08.x-null', 'T08-ZHBZ-ZLXSS', 'T08-ZHBZ-ZLXCZ', 'T09.3-null', 'T09-ZHBZ-ZLXSS', 'T10.x-null', 'T11.0-null', 'T11.1-86.5900x006', 'T11.1-null', 'T11.9-null', 'T11-null', 'T11-ZHBZ-ZLXSS', 'T12.x-null', 'T12-ZHBZ-ZLXSS', 'T13.0-null', 'T13.1-83.6500x016', 'T13.1-86.0401', 'T13.1-86.2200x011', 'T13.1-86.2201', 'T13.1-86.5900x006', 'T13.1-null', 'T13.2-null', 'T13.5-null', 'T13.9-null', 'T13-null', 'T13-ZHBZ-ZLXSS', 'T14.0-86.0400x011', 'T14.0-86.5900x006', 'T14.0-null', 'T14.1-86.2200x011', 'T14.1-86.5900x006', 'T14.1-null', 'T14.2-null', 'T14.4-null', 'T14.6-83.6401', 'T14.6-null', 'T14.7-null', 'T14.9-null', 'T14-null', 'T14-ZHBZ-ZLXSS', 'T14-ZHBZ-ZLXCZ', 'T15.0-11.1x01', 'T15.0-98.2200x005', 'T15.0-null', 'T16-98.1100x001', 'T17-98.1201', 'T17-98.1503', 'T17-98.1504', 'T17-null', 'T18-44.1300x001', 'T18-98.0200x001', 'T18-98.0201', 'T18-98.0301', 'T18-null', 'T20.0-null', 'T20.2-null', 'T20.3-null', 'T20-86.2200x011', 'T21.0-null', 'T21.2-null', 'T21.3-null', 'T21-86.2200x011', 'T22.0-null', 'T22.2-null', 'T22.3-null', 'T22-86.2200x011', 'T23-null', 'T23-ZHBZ-ZLXSS', 'T24.0-null', 'T24.2-null', 'T24.3-86.6906', 'T24.3-null', 'T24-86.2200x011', 'T25.0-null', 'T25.2-null', 'T25.3-null', 'T25-86.2200x011', 'T26-null', 'T29.0-null', 'T29.2-null', 'T29.3-86.2200x011', 'T29.3-null', 'T29-ZHBZ-ZLXSS', 'T30.0-null', 'T30.2-null', 'T36-null', 'T39-null', 'T42.4-null', 'T42.6-null', 'T42.7-null', 'T42-ZHBZ-ZLXCZ', 'T43.2-null', 'T43.5-null', 'T43.9-null', 'T43-null', 'T43-ZHBZ-ZLXCZ', 'T45-null', 'T46-null', 'T48-null', 'T50.9-null', 'T50-39.9600x003', 'T50-ZHBZ-ZLXCZ', 'T51-null', 'T55.x-null', 'T58.x-null', 'T58-93.9500', 'T60.0-39.9600x003', 'T60.0-null', 'T60.1-null', 'T60.3-null', 'T60.4-null', 'T60.9-39.9600x003', 'T60.9-null', 'T60-null', 'T60-ZHBZ-ZLXCZ', 'T62-null', 'T62-ZHBZ-ZLXCZ', 'T63.0-null', 'T63.4-null', 'T63-ZHBZ-ZLXSS', 'T63-ZHBZ-ZLXCZ', 'T65-null', 'T67.0-null', 'T67.2-null', 'T67.3-null', 'T67.5-null', 'T67.9-null', 'T67-ZHBZ-ZLXCZ', 'T75.1-null', 'T75.4-null', 'T78.1-null', 'T78.2-null', 'T78.3-null', 'T78.4-null', 'T79.3-86.0401', 'T79.3-null', 'T79.4-null', 'T79.8-null', 'T79-86.2200x011', 'T79-null', 'T79-ZHBZ-ZLXSS', 'T79-ZHBZ-ZLXCZ', 'T80.2-null', 'T80-54.9800', 'T81.0-null', 'T81.2-null', 'T81.4-86.2200x011', 'T81.4-86.2200x011,86.0401', 'T81.4-null', 'T81.8-34.7101', 'T81.8-86.2200x011', 'T81.8-86.2200x011,86.0401', 'T81.8-86.2201', 'T81.8-null', 'T81-28.7x01', 'T81-null', 'T81-ZHBZ-ZLXSS', 'T81-ZHBZ-ZLXCZ', 'T82.7-null', 'T82.8-null', 'T82-39.2700x001', 'T82-39.5000x025', 'T82-39.5000x032', 'T83.0-null', 'T83.3-68.1200x001', 'T83.3-69.0902,97.7102', 'T83.3-97.7102', 'T83.5-97.6204', 'T83.5-null', 'T83-null', 'T83-ZHBZ-ZLXCZ', 'T84.0-null', 'T84.2-78.6501', 'T84.2-78.6601', 'T84.2-null', 'T84.5-null', 'T84.6-null', 'T84.8-null', 'T84-00.7000x001', 'T84-00.8000x001', 'T84-78.6103', 'T84-78.6201', 'T84-78.6301', 'T84-78.6701', 'T84-78.6705', 'T84-78.6900x002', 'T84-78.6907', 'T84-ZHBZ-ZLXSS', 'T84-ZHBZ-ZLXCZ', 'T85.2-14.7100x001', 'T85.2-14.7401', 'T85.7-null', 'T85.9-13.8x00x003', 'T85-13.8x00x003,13.9002,14.7401', 'T85-13.9001', 'T85-14.6x02', 'T85-54.9800', 'T85-null', 'T85-ZHBZ-ZLXSS', 'T85-ZHBZ-ZLXCZ', 'T86-null', 'T88.6-null', 'T88.7-null', 'T90-null', 'T91-null', 'T91-ZHBZ-ZLXSS', 'T92.1-79.3200x011', 'T92.6-86.8900x011', 'T92-null', 'T92-ZHBZ-ZLXSS', 'T93.1-81.5100', 'T93.1-81.5201', 'T93-null', 'T93-ZHBZ-ZLXSS', 'Z00.0-null', 'Z00.6-null', 'Z03-88.5500', 'Z03-ZHBZ-ZDXCZ', 'Z03-null', 'Z08.0-44.1401', 'Z08-41.3100,41.3800x001', 'Z08-41.3800x001', 'Z08-44.1300x001', 'Z08-44.1300x001,45.2302', 'Z08-45.1300x004', 'Z08-45.2302', 'Z08-57.3200x001', 'Z08-ZHBZ-ZDXCZ', 'Z08-null', 'Z08-ZHBZ-ZLXSS', 'Z08-ZHBZ-ZLXCZ', 'Z09-45.2302', 'Z09-88.4101', 'Z09-ZHBZ-ZDXCZ', 'Z09-null', 'Z09-ZHBZ-ZLXCZ', 'Z30.5-97.7102', 'Z42.0-null', 'Z42-02.0503', 'Z42-02.0600x003', 'Z42-ZHBZ-ZLXSS', 'Z43.2-45.6201', 'Z43.2-null', 'Z43.4-null', 'Z43.6-null', 'Z43-46.5100x002', 'Z43-46.5100x002,45.2302,54.5903', 'Z43-46.5200x006', 'Z43-51.1102', 'Z43-51.9809', 'Z43-56.3100', 'Z43-59.9900x002', 'Z43-97.5503', 'Z43-97.6204', 'Z43-97.6205', 'Z43-97.6402', 'Z43-null', 'Z43-ZHBZ-ZDXCZ', 'Z43-ZHBZ-ZLXSS', 'Z43-ZHBZ-ZLXCZ', 'Z45.0-null', 'Z45.2-86.0701', 'Z45.2-86.0701,99.2503', 'Z45.2-null', 'Z45-37.8701', 'Z45-39.4902', 'Z45-39.4902,88.6600x002', 'Z45-86.0500x008', 'Z45-88.5102', 'Z45-97.8902', 'Z45-ZHBZ-ZLXSS', 'Z45-ZHBZ-ZLXCZ', 'Z46.6-null', 'Z46-56.3100', 'Z46-59.8x03', 'Z46-59.9900x002', 'Z46-59.9901', 'Z46-59.9901,56.3100', 'Z46-97.6203', 'Z46-97.6204', 'Z46-97.6205', 'Z46-97.6205,57.3200x001', 'Z46-97.6402', 'Z46-ZHBZ-ZLXSS', 'Z47.0-null', 'Z47-76.9700', 'Z47-76.9701', 'Z47-78.6100x004', 'Z47-78.6101', 'Z47-78.6103', 'Z47-78.6103,80.4101', 'Z47-78.6105', 'Z47-78.6107', 'Z47-78.6201', 'Z47-78.6201,78.6303', 'Z47-78.6201,80.4201', 'Z47-78.6301', 'Z47-78.6301,78.6303', 'Z47-78.6303', 'Z47-78.6401', 'Z47-78.6403', 'Z47-78.6501', 'Z47-78.6501,78.6701', 'Z47-78.6600x002', 'Z47-78.6601', 'Z47-78.6601,80.4601', 'Z47-78.6701', 'Z47-78.6701,80.4601', 'Z47-78.6702', 'Z47-78.6703', 'Z47-78.6705', 'Z47-78.6705,80.4701', 'Z47-78.6801', 'Z47-78.6803', 'Z47-78.6900x002', 'Z47-78.6900x008', 'Z47-78.6900x010', 'Z47-78.6900x017', 'Z47-78.6901', 'Z47-78.6903', 'Z47-78.6905', 'Z47-78.6907', 'Z47-78.6907,78.6900x002', 'Z47-null', 'Z47-ZHBZ-ZLXSS', 'Z48.8-12.9101', 'Z48.8-null', 'Z48-14.6x02', 'Z48-14.6x02,12.9102', 'Z48-14.6x02,13.4100x001,13.7100x001', 'Z48-14.6x02,13.7200x001', 'Z48-14.6x02,14.2402', 'Z48-14.6x02,14.7903', 'Z49.1-null', 'Z49.2-null', 'Z49-38.9501', 'Z49-39.2700x001', 'Z49-39.2700x001,39.9500', 'Z49-39.9500', 'Z49-39.9500x007', 'Z49-54.9800', 'Z49-ZHBZ-ZLXSS', 'Z49-ZHBZ-ZLXCZ', 'Z50-null', 'Z50-ZHBZ-ZLXSS', 'Z50-ZHBZ-ZLXCZ', 'Z51.0-92.2100', 'Z51.0-92.2201', 'Z51.0-92.2400x002', 'Z51.0-92.2400x003', 'Z51.0-92.2400x004', 'Z51.0-92.2400x005', 'Z51.0-92.2400x006', 'Z51.0-92.2400x007', 'Z51.0-92.2700x002', 'Z51.0-92.2801', 'Z51.0-92.2900x001', 'Z51.0-92.2900x001,92.2900x003', 'Z51.0-92.2900x001,99.2503', 'Z51.0-92.2900x001,99.2800x006', 'Z51.0-92.2900x001,99.2801', 'Z51.0-92.2900x002', 'Z51.0-92.2900x003', 'Z51.0-92.3101', 'Z51.0-92.3201', 'Z51.0-92.3202', 'Z51.0-null', 'Z51.1-03.9202', 'Z51.1-34.9101', 'Z51.1-34.9103', 'Z51.1-39.7903', 'Z51.1-39.9200', 'Z51.1-44.1401', 'Z51.1-45.2302', 'Z51.1-50.1100x001', 'Z51.1-54.9105', 'Z51.1-57.3200x001', 'Z51.1-99.2500x036', 'Z51.1-99.2500x038', 'Z51.1-99.2502', 'Z51.1-99.2503', 'Z51.1-99.2503,41.3100', 'Z51.1-99.2503,86.0701', 'Z51.1-99.2503,99.2800x006', 'Z51.1-99.2503,99.2800x006,99.2801', 'Z51.1-99.2503,99.2801', 'Z51.1-99.2504', 'Z51.1-99.2505', 'Z51.1-99.2506', 'Z51.1-null', 'Z51.2-99.2503', 'Z51.2-99.2503,99.2801', 'Z51.2-null', 'Z51.5-03.3101', 'Z51.5-33.2600x002', 'Z51.5-34.0401', 'Z51.5-34.9101', 'Z51.5-34.9103', 'Z51.5-41.3800x001', 'Z51.5-44.1300x001', 'Z51.5-44.1300x001,45.2302', 'Z51.5-45.1300x004', 'Z51.5-45.2302', 'Z51.5-54.9101', 'Z51.5-54.9105', 'Z51.5-57.3200x001', 'Z51.5-86.0701', 'Z51.5-99.6000', 'Z51.5-null', 'Z51.8-03.3101', 'Z51.8-32.2400x001', 'Z51.8-33.2600x002', 'Z51.8-34.0401', 'Z51.8-34.9101', 'Z51.8-34.9103', 'Z51.8-39.7900x054', 'Z51.8-39.7902', 'Z51.8-39.7903', 'Z51.8-39.7903,99.2801', 'Z51.8-40.1101', 'Z51.8-41.3100', 'Z51.8-41.3800x001', 'Z51.8-44.1300x001', 'Z51.8-44.1300x001,45.2302', 'Z51.8-44.1401', 'Z51.8-45.2302', 'Z51.8-50.2302', 'Z51.8-50.2404', 'Z51.8-50.9300,39.7903,99.2502', 'Z51.8-54.9101', 'Z51.8-54.9105', 'Z51.8-54.9702', 'Z51.8-57.3200x001', 'Z51.8-68.2500x001', 'Z51.8-86.0701', 'Z51.8-92.2801', 'Z51.8-97.8903', 'Z51.8-99.2500x017', 'Z51.8-99.2501', 'Z51.8-99.2502', 'Z51.8-99.2505', 'Z51.8-99.2506', 'Z51.8-99.2800x005', 'Z51.8-99.2800x005,99.2800x006', 'Z51.8-99.2800x006', 'Z51.8-99.2801', 'Z51.8-99.2801,99.2800x006', 'Z51.8-null', 'Z51.9-34.0401', 'Z51.9-41.3800x001', 'Z51.9-44.1300x001', 'Z51.9-45.2302', 'Z51.9-54.9101', 'Z51.9-null', 'Z51-null', 'Z51-ZHBZ-ZDXCZ', 'Z51-ZHBZ-ZLXSS', 'Z51-ZHBZ-ZLXCZ']


def handle_recommendations(recommendations, total_fee, type_value, dept_source):
    results = []
    for item in recommendations:
        if not (item.get('dip_code') and item.get('dip_name')):
            continue

        if not is_number(item.get('dip_rate')) or not is_number(item.get('score')):
            continue

        if  item.get('dip_code').replace(" ", "").replace("\t", "").replace("\r", "").replace("\n", "") not in dip_muluku:
            continue

        ai_score = Decimal(str(item.get('score')))
        if ai_score == Decimal("0"):
            continue

        res = {
            "dip_code": item.get('dip_code'),
            "dip_name": item.get('dip_name'),
            "dip_rate": 0,
            "score": item.get('score'),
            "yk": 0,
            "type": item.get('type'),
            "reason": item.get('reason')
        }
        if item.get('dip_name').__contains__('床日病种') or item.get('dip_name').__contains__('康复病种'):
            res['yk'] = ai_score * type_value - total_fee
        else:
            ai_rate = total_fee / (ai_score * Decimal("5.72183"))
            res['dip_rate'] = ai_rate
            xishu = Decimal("1.1217")
            if dept_source.__contains__("南阳官庄工区南石康复医院"):
                xishu = Decimal("0.9513")
            elif dept_source.__contains__("南阳南石康复中医院有限公司"):
                xishu = Decimal("1.0620")
            else:
                xishu = Decimal("1.1217")

            # 三个医院 如果是基层病种 系数统一是 0.9579
            if item.get('type').replace(' ', '') == '基层病种':
                xishu = Decimal("0.9579")

            if ai_rate <= Decimal("0.5"):
                # (病例校正分值＝基准分值*倍率)*点值-总费用
                res['yk'] = ai_score * ai_rate * type_value - total_fee
            elif ai_rate > Decimal("0.5") and ai_rate <= Decimal("2"):
                # (病例校正分值＝基准分值*倍率)*1.1217-总费用
                res['yk'] = ai_score * xishu * type_value - total_fee
            elif ai_rate > Decimal("2"):
                # (病例校正分值＝基准分值*（倍率-2+1.1217）)*点值-总费用
                res['yk'] = ai_score * (ai_rate - Decimal("2") + xishu) * type_value - total_fee
            else:
                logger.error(f"2异常 {item}")
        results.append(res)

    results = sorted(results, key=lambda x: x['yk'], reverse=True)
    return results


def is_number(value):
    try:
        float(value)
        return True
    except (ValueError, TypeError):
        return False


def query_dept_patients(dept_names, start_date, end_date, comp_name):
    depts = ','.join([f"'{item}'" for item in dept_names])
    sql = f"""SELECT 住院医师, 住院号, 住院次数, 入院时间, 出院时间, 出院科室, 出院记录, 医保结算流水号, 
            医嘱, 年龄, 性别, 总费用, 患者费别, 手术, 手术记录, 病案诊断, 诊断, 现DIP代码, 来源  
            FROM nsyy_gyl.dip_patient where 出院科室 in ({depts}) and 来源 = '{comp_name}' and 
            出院时间 between '{start_date} 00:00:00' and '{end_date} 23:59:59' and 最终DIP代码 is null """
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:
        patient_list = db.query_all(sql)
    return patient_list


def ld_to_searchcol(l1=None, table_short='', d1=None):
    # table_short不包括. d1可以把list或字典（重命名）转换为搜索字符串
    if table_short:
        table_short += "."
    res, res1 = '', ''
    if l1:
        res = ", ".join([f"{table_short}{i}" for i in l1])
    if d1:
        res1 = ", ".join([f"{table_short}{i} as {d1[i]}" for i in d1])
    res = ', '.join(i for i in [res, res1] if i)
    return res

def ls_to_search(search_list, action=1, setl=0):
    # 支持list  str
    if setl:
        search_list = list(set(search_list))
    if search_list or type(search_list) != list:
        if type(search_list) == list:
            if action == 1:
                rs = "='%s'" % str(search_list[0]) if len(search_list) == 1 else 'in' + str(tuple(search_list))
            else:
                rs = "!='%s'" % str(search_list[0]) if len(search_list) == 1 else 'not in' + str(tuple(search_list))
        else:
            if action == 1:
                rs = "=" + "'%s'" % str(search_list)
            else:
                rs = "!=" + "'%s'" % str(search_list)
    else:
        rs = "='-1'"
    return rs


"""查询科室已完成dip分析的患者清单"""
def completed_dip_patients(jdata):
    jdata = jdata or {}

    # ---- 1. 统一取参 + 校验 ----
    dept_name = jdata.get('dept_name')
    start_d = jdata.get('start_d')
    end_d = jdata.get('end_d')
    comp_name = jdata.get('comp_name') or "南阳南石医院"

    dept_sql = ""
    if dept_name:
        dept_sql = f' and 出院科室 {ls_to_search(dept_name)}'

    needl = ['医保结算流水号', '年龄', '性别', '住院号', '住院次数', '总费用', '出院科室', '住院医师', '入院时间',
             '出院时间']
    needl = ['姓名', 'AI方案分析'] + needl
    for s in ['现', '最终', 'AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP代码", f"{s}DIP名称", f"{s}DIP分值",
                                                                        f"{s}DIP盈亏", f"{s}DIP倍率"]
    for s in ['AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP入组类型", f"{s}DIP入组原因"]
    needl += ['诊断', '病案诊断', '患者费别', '手术', '医嘱', '出院记录', '手术记录']  # , '入院记录'

    sql = f"select {ld_to_searchcol(needl)} from nsyy_gyl.dip_patient where " \
          f"出院时间 between '{start_d} 00:00:00' and '{end_d} 23:59:59' and 来源='{comp_name}' {dept_sql} and AI方案1DIP代码 is not null order by 出院时间 desc"

    count_sql = f"select count(*) from nsyy_gyl.dip_patient where " \
          f"出院时间 between '{start_d} 00:00:00' and '{end_d} 23:59:59' and 来源='{comp_name}' {dept_sql} and AI方案1DIP代码 is not null"

    if 'page_no' in jdata and 'no_on_page' in jdata:
        sql = sql + f" limit {jdata['no_on_page']} offset {(jdata['page_no'] - 1) * jdata['no_on_page']}"

    total = 0
    # with DbUtil("192.168.3.12", "gyl", "123456", "nsyy_gyl") as db:
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:

        # 分页查询数据
        patient_list = db.query_all(sql)

        if 'page_no' in jdata and 'no_on_page' in jdata:
            # 查询总数
            total = db.query_one(count_sql)
            total = total.get('count(*)')

    for i in patient_list:
        if i.get('出院记录'):
            parts = i['出院记录'].split('入院情况', 1)
            if len(parts) == 2:
                i['出院记录'] = '入院情况' + parts[1]
        if i['入院时间']:
            i['入院时间'] = i['入院时间'].strftime('%Y-%m-%d %H:%M:%S')
        if i['出院时间']:
            i['出院时间'] = i['出院时间'].strftime('%Y-%m-%d %H:%M:%S')

        # 计算结余变化（防止 None）
        i['结余变化'] = (i.get('最终DIP盈亏') or 0) - (i.get('现DIP盈亏') or 0)

    return {'code': 20000, 'patient_l': patient_list, 'total': total}



def query_uncompleted_patients(jdata):
    needl = ['医保结算流水号', '年龄', '性别', '住院号', '住院次数', '总费用', '出院科室', '住院医师', '入院时间',
             '出院时间']
    needl = ['姓名', 'AI方案分析'] + needl
    for s in ['现', '最终', 'AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP代码", f"{s}DIP名称", f"{s}DIP分值",
                                                                        f"{s}DIP盈亏", f"{s}DIP倍率"]
    for s in ['AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP入组类型", f"{s}DIP入组原因"]
    needl += ['诊断', '病案诊断', '患者费别', '手术', '医嘱', '出院记录', '手术记录']  # , '入院记录'

    count_sql = f"select count(*) from nsyy_gyl.dip_patient where is_completed = 0 and 来源='{jdata.get('comp_name', '南阳南石医院')}' "
    sql = f"select {ld_to_searchcol(needl)} from nsyy_gyl.dip_patient where is_completed = 0 and 来源='{jdata.get('comp_name', '南阳南石医院')}' "
    if jdata.get('start_d', '') and jdata.get('end_d', ''):
        sql = sql + f" and 出院时间 between '{jdata['start_d']} 00:00:00' and '{jdata['end_d']} 23:59:59'"
        count_sql = count_sql + f" and 出院时间 between '{jdata['start_d']} 00:00:00' and '{jdata['end_d']} 23:59:59'"
    if jdata.get('dept_name', ''):
        sql = sql + f" and 出院科室 {ls_to_search(jdata['dept_name'])}"
        count_sql = count_sql + f" and 出院科室 {ls_to_search(jdata['dept_name'])}"
    sql = sql + " order by 出院时间 desc"

    if 'page_no' in jdata and 'no_on_page' in jdata:
        sql = sql + f" limit {jdata['no_on_page']} offset {(jdata['page_no'] - 1) * jdata['no_on_page']}"

    total = 0
    # with DbUtil("192.168.3.12", "gyl", "123456", "nsyy_gyl") as db:
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                    global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:

        # 分页查询数据
        patient_list = db.query_all(sql)

        if 'page_no' in jdata and 'no_on_page' in jdata:
            # 查询总数
            total = db.query_one(count_sql)
            total = total.get('count(*)')

    for i in patient_list:
        if i.get('出院记录'):
            parts = i['出院记录'].split('入院情况', 1)
            if len(parts) == 2:
                i['出院记录'] = '入院情况' + parts[1]
        if i['入院时间']:
            i['入院时间'] = i['入院时间'].strftime('%Y-%m-%d %H:%M:%S')
        if i['出院时间']:
            i['出院时间'] = i['出院时间'].strftime('%Y-%m-%d %H:%M:%S')

        # 计算结余变化（防止 None）
        i['结余变化'] = (i.get('最终DIP盈亏') or 0) - (i.get('现DIP盈亏') or 0)

    return {'code': 20000, 'patient_l': patient_list, 'total': total}


def mark_completed(jdata):

    if not jdata.get('yibaoid', 0):
        raise Exception("医保结算流水号 不能为空")
    # with DbUtil("192.168.3.12", "gyl", "123456", "nsyy_gyl") as db:
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                        global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:
        db.execute(f"update nsyy_gyl.dip_patient set is_completed = {jdata.get('is_completed', 1)} where 医保结算流水号='{jdata['yibaoid']}'", need_commit=True)



def merge_medical_items(
    text: str,
    prefix=None,
    prefixes=("用药", "诊疗"),
    skip_names=("氯化钠注射液",),
    include_type=True,
):
    """
    合并医嘱/诊疗项目。

    :param text: 原始字符串，支持用“、”或换行分隔多项
    :param prefix: 兼容旧用法。传 "用药" 只合并用药；传 "诊疗" 只合并诊疗；
                   不传时默认自动识别 prefixes 中的类型
    :param prefixes: 需要识别的类型前缀，默认同时识别“用药”和“诊疗”
    :param skip_names: 名称中包含这些关键字的项目跳过，默认跳过氯化钠注射液
    :param include_type: 输出中是否包含“类型”字段
    :return: list[dict]
    """
    if not text:
        return ""  # 或者 return None，或者 return []
    import re
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP
    if prefix is not None:
        prefixes = (prefix,) if isinstance(prefix, str) else tuple(prefix)
    else:
        prefixes = tuple(prefixes)

    if not prefixes:
        return ''

    # 匹配：用药：xxx  或  诊疗：xxx
    type_pat = re.compile(
        r'^\s*(?P<type>' + '|'.join(map(re.escape, prefixes)) + r')[：:]\s*(?P<body>.+?)\s*$'
    )

    # 匹配：名称:数量单位 金额:金额
    # 例：阿托伐他汀钙片:15.00片 金额:2.27
    detail_pat = re.compile(
        r'^(?P<name>.+?)\s*[:：]\s*'
        r'(?P<num>\d+(?:\.\d+)?)\s*'
        r'(?P<unit>[^\d\s]+?)\s*'
        r'金额\s*[:：]\s*'
        r'(?P<amount>\d+(?:\.\d+)?)\s*$'
    )

    result = defaultdict(lambda: {"num": Decimal("0"), "amount": Decimal("0")})

    # 用“、”或换行拆项，便于 data1 + data2 一起处理
    for raw in re.split(r'[、\n]+', text):
        raw = raw.strip()
        if not raw:
            continue

        m = type_pat.match(raw)
        if not m:
            continue

        typ = m.group("type")
        body = m.group("body")

        d = detail_pat.match(body)
        if not d:
            continue

        name = d.group("name")
        name = name.strip().replace("*", "")
        name = re.sub(r'\s+', '', name)
        if not name:
            continue

        # 跳过溶媒等项目
        if any(s in name for s in skip_names):
            continue

        num = Decimal(d.group("num"))
        amount = Decimal(d.group("amount"))
        unit = d.group("unit").strip()

        key = (typ, name, unit)
        result[key]["num"] += num
        result[key]["amount"] += amount

    q = Decimal("0.01")
    output = []

    # 按 类型、名称、单位 排序输出
    for (typ, name, unit), val in sorted(
        result.items(),
        key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])
    ):
        item = {
            "名称": name,
            "总用量": float(val["num"].quantize(q, rounding=ROUND_HALF_UP)),
            "单位": unit,
            "总金额": float(val["amount"].quantize(q, rounding=ROUND_HALF_UP)),
        }
        if include_type:
            item = {"类型": typ, **item}
        output.append(item)

    output = [f"{item.get('名称')} {item.get('总用量')}{item.get('单位')} {item.get('总金额')}¥" for item in output]
    output = ';'.join(output)

    return output

def format_medical_text(text: str) -> str:
    if not text:
        return text
    # 1. 定义需要换行的关键词（可根据实际文本增减）
    keywords = [
        "过敏史", "入院时间",
        "记录时间", "主诉", "主 诉", "现病史", "既往史",
        "个人史", "月经史", "婚育史", "家族史", "体格检查", "专科检查", "体格检查",

        "入院情况", "入院诊断", "诊疗经过", "入院后检查", "出院诊断", "出院情况", "出院医嘱"
    ]

    # 2. 拼接正则表达式：匹配关键词 + 可选空格 + 全角/半角冒号
    # 例子：(主诉|现病史|...)\s*[:：]
    pattern = r'(' + '|'.join(keywords) + r')\s*[:：]?'

    import re
    # 3. 替换：在前面加上 \n\n（两个回车作为段落分隔）
    # \1 表示保留匹配到的关键词本身
    formatted_text = re.sub(pattern, r'\n\n\1：', text)

    # 4. 清理多余的空行（如果原文已有换行，防止出现连续3个以上的换行）
    formatted_text = re.sub(r'\n{3,}', '\n\n', formatted_text)

    # 5. 去掉首尾多余的换行
    return formatted_text.strip()



def doc_patient_list(jdata):
    needl = ['医保结算流水号', '年龄', '性别', '住院号', '住院次数', '总费用', '出院科室', '住院医师', '入院时间',
             '出院时间']
    needl = ['姓名', 'AI方案分析'] + needl
    for s in ['现', '最终', 'AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP代码", f"{s}DIP名称", f"{s}DIP分值",
                                                                        f"{s}DIP盈亏", f"{s}DIP倍率"]
    for s in ['AI方案1', 'AI方案2', 'AI方案3']: needl += [f"{s}DIP入组类型", f"{s}DIP入组原因"]
    needl += ['诊断', '病案诊断', '患者费别', '手术', '入院记录', '治疗医嘱', '用药医嘱', '检查', '检验', '出院记录', '手术记录', '冲突类型', '医生反馈', 'v3入组', 'v3入组信息']  # , '入院记录'

    count_sql = f"select count(*) from nsyy_gyl.dip_patient where 来源='{jdata.get('comp_name', '南阳南石医院')}' "
    sql = f"select {ld_to_searchcol(needl)} from nsyy_gyl.dip_patient where 来源='{jdata.get('comp_name', '南阳南石医院')}' "
    if jdata.get('start_d', '') and jdata.get('end_d', ''):
        sql = sql + f" and 出院时间 between '{jdata['start_d']} 00:00:00' and '{jdata['end_d']} 23:59:59'"
        count_sql = count_sql + f" and 出院时间 between '{jdata['start_d']} 00:00:00' and '{jdata['end_d']} 23:59:59'"

    if jdata.get('dept_name', ''):
        sql = sql + f" and 出院科室 {ls_to_search(jdata['dept_name'])}"
        count_sql = count_sql + f" and 出院科室 {ls_to_search(jdata['dept_name'])}"
    else:
        if jdata.get('doc_name', ''):
            sql = sql + f" and 住院医师 {ls_to_search(jdata['doc_name'])}"
            count_sql = count_sql + f" and 住院医师 {ls_to_search(jdata['doc_name'])}"

    if jdata.get('key', ''):
        sql = sql + f" and 姓名 like '%{jdata.get('key', '')}%' "
        count_sql = count_sql + f" and 姓名 like  '%{jdata.get('key', '')}%' "

    sql = sql + " order by 出院时间 desc"

    if 'page_no' in jdata and 'no_on_page' in jdata:
        sql = sql + f" limit {jdata['no_on_page']} offset {(jdata['page_no'] - 1) * jdata['no_on_page']}"

    total = 0
    # with DbUtil("192.168.3.12", "gyl", "123456", "nsyy_gyl") as db:
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                    global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:

        # 分页查询数据
        patient_list = db.query_all(sql)
        if 'page_no' in jdata and 'no_on_page' in jdata:
            # 查询总数
            total = db.query_one(count_sql)
            total = total.get('count(*)')

    for i in patient_list:
        if i.get('出院记录'):
            parts = i['出院记录'].split('入院情况', 1)
            if len(parts) == 2:
                i['出院记录'] = '入院情况' + parts[1]
        if i['入院时间']:
            i['入院时间'] = i['入院时间'].strftime('%Y-%m-%d %H:%M:%S')
        if i['出院时间']:
            i['出院时间'] = i['出院时间'].strftime('%Y-%m-%d %H:%M:%S')

        # 计算结余变化（防止 None）
        i['结余变化'] = (i.get('最终DIP盈亏') or 0) - (i.get('现DIP盈亏') or 0)

        if i['最终DIP代码'] == i['现DIP代码'] or i['冲突类型']:
            i['processed'] = 1
        else:
            i['processed'] = 0

        # 处理v3入组信息
        if i['v3入组信息']:
            i['v3入组信息'] = json.loads(i['v3入组信息'])
            i['v3入组信息'].update(dip_static_data.henan_v3_rule_map.get(i['v3入组'], {}))

        # 合并用药和治疗
        i['用药医嘱'] = merge_medical_items(i['用药医嘱'])
        i['治疗医嘱'] = merge_medical_items(i['治疗医嘱'])
        i['入院记录'] = format_medical_text(i['入院记录'])
        i['出院记录'] = format_medical_text(i['出院记录'])

    return {'code': 20000, 'patient_l': patient_list, 'total': total}


def doc_feedback(jdata):
    if not jdata.get('conflict_type'):
        raise Exception("冲突类型 不能为空")

    update_sql = f""" UPDATE nsyy_gyl.dip_patient  SET  `冲突类型` = '{jdata.get("conflict_type")}', `医生反馈` = '{jdata.get("remark")}' where `医保结算流水号` = '{jdata.get("id")}'  """
    # with DbUtil("192.168.3.12", "gyl", "123456", "nsyy_gyl") as db:
    with DbUtil(global_config.DB_HOST, global_config.DB_USERNAME,
                global_config.DB_PASSWORD, global_config.DB_DATABASE_GYL) as db:
        db.execute(update_sql, need_commit=True)


def query_his_binglis(zhuyuanh, zhuyuancs):
    # 根据住院号 住院次数查询his 病历列表
    sql = f"""
            select zb.bingrenzyid    病人住院ID, zb.zhuyuanhao      住院号, zb.zhuyuancs      住院次数,
                   wb.binglimc       病历名称,
                   case when wb.fuleimblx = 'ChuYuanJLFL' then '出院记录'
                       when wb.fuleimblx = 'RuYuanJLFL'  then '入院记录'
                                                         else null
                   end               病历类型,
                   wb.wenjianid_html 病历文件ID from df_jj_zhuyuan.zy_bingrenxx zb
                 join df_bingli.ws_binglijl wb on zb.bingrenzyid = wb.bingrenzyid
            where wb.zuofeibz = '0'
              and wb.wenshuzt = '2'
              and wb.fuleimblx in ('ChuYuanJLFL', 'RuYuanJLFL')
            and zb.zhuyuanhao = '{zhuyuanh}' and zb.zhuyuancs = {zhuyuancs} """
    return global_tools.call_new_his_pg(sql)

def query_his_bingli_detail(bingli_id):
    url = f"http://192.168.8.37:8015/api/oss/file/downloadFileContent?objectId={bingli_id}"
    token = query_his_token()
    if not token:
        raise Exception("HIS 病历调用失败, 登录异常, 请稍后重试")
    headers = {
        "Authorization": f"{token}",  # ⭐ 关键在这里：Bearer + 空格 + token
        "Content-Type": "application/json;charset=UTF-8",
    }
    retry_strategy = Retry(
        total=3,
        backoff_factor=1,  # 重试等待时间（1s, 2s, 4s...）
        status_forcelist=[500, 502, 503, 504],  # 哪些状态码触发重试
        allowed_methods=["POST"]  # 允许重试的 HTTP 方法
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)

    # 4. 发起请求 (使用 with 语句自动关闭 session)
    with requests.Session() as session:
        # 将重试策略挂载到 http 和 https
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        response = session.post(url, headers=headers, json={}, verify=False,
                                timeout=10  # 必须加 timeout，否则重试机制可能永久卡死
                                )

        resp_json = response.json()
        if resp_json.get("returnCode") == 1:
            returnData = resp_json.get("returnData", '')
            return {'code': 20000, 'data': returnData}

        raise Exception("HIS 病历调用失败,请稍后重试")



def dan_dian_login(max_retries: int = 3, timeout: int = 10):
    """
    单点登录请求方法，带重试机制

    :param username: 用户名
    :param password: 密码
    :param host: 目标服务器 IP
    :param port: 目标服务器端口
    :param mac_address: MAC 地址
    :param max_retries: 最大重试次数（默认3次）
    :param timeout: 请求超时时间（秒）
    :return: 包含状态码、响应文本等信息的字典
    """

    url = "http://192.168.8.37:8015/api/winbff-jichufw/Login/danDianDl"

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Content-Type": "application/json;charset=UTF-8",

        # 自定义请求头（保持原样）
        "CaiDanId": "",
        "DangQianYhId": "",
        "KeHuDuanBb": "2.0.0",
        "MAC": "00-01-6C-06-A6-29, 00-01-6C-06-A6-29",
        "Origin": "http://192.168.8.37:8015",
        "Pragma": "no-cache",
        "Referer": "http://192.168.8.37:8015/login?redirect=%2F",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/158.0.0.0 Safari/537.36",
        "YuanQuId": "",
        "computerName": "web",
        "ip": "127.0.0.1",
        "tenantId": "0",
        "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/158.0.0.0 Safari/537.36",
        "yingYongId": "070101"
    }

    # ✅ 随机生成 requestID（32 位）
    request_id = uuid.uuid4().hex
    # 2. 构造请求参数与 Headers
    params = {
        "networkList": '{"mac":"00-01-6C-06-A6-29","ip":"127.0.0.1","computerName":"web"}',
        "yongHuId": "DBA",
        "password": "nsyy@xxk",
        "requestID": request_id
    }


    # 3. 配置重试策略
    # 针对连接错误、超时、以及 5xx 状态码进行重试
    retry_strategy = Retry(
        total=max_retries,
        backoff_factor=1,  # 重试等待时间（1s, 2s, 4s...）
        status_forcelist=[500, 502, 503, 504],  # 哪些状态码触发重试
        allowed_methods=["POST"]  # 允许重试的 HTTP 方法
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)

    # 4. 发起请求 (使用 with 语句自动关闭 session)
    with requests.Session() as session:
        # 将重试策略挂载到 http 和 https
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        response = session.post(url, params=params, headers=headers,
                                json={}, verify=False, timeout=timeout  # 必须加 timeout，否则重试机制可能永久卡死
                                )

        resp_json = response.json()
        if resp_json.get("returnCode") == 1:
            token_info = resp_json.get("returnData", {}).get("accessToken", {})
            access_token = token_info.get("accessToken")
            return access_token

        return None


def query_his_token():
    redis_client = redis.Redis(connection_pool=pool)
    if redis_client.exists('dip_his_token'):
        return redis_client.get('dip_his_token')

    access_token = dan_dian_login()
    if not access_token:
        logger.error("单点登录获取 his token 失败")
        raise Exception("获取 his token 失败, 请重试")

    # 尝试设置键，只有当键不存在时才设置成功.  ex=600 表示过期时间 120 秒（2 分钟），nx=True 表示不存在时才设置
    redis_client.set("dip_his_token", access_token, ex=60*60*3, nx=True)

    return access_token



if __name__ == "__main__":
    start_time = time.time()

    # unmedical_page_list()
    # query_medical_page_update_record()
    query_all_dip_record()
    # print(get_dip('7091320'))

    print(datetime.now(), "dip 数据查询耗时", time.time() - start_time)
