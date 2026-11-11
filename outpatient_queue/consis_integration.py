"""
摆药机（CONSIS）对接模块
- 打包 XML → 调用 WebService → 解析返回窗口号
依赖：pip install zeep
"""
import logging
import xml.etree.ElementTree as ET
import xml.sax.saxutils as saxutils
from datetime import datetime
from typing import List, Dict, Optional
from decimal import Decimal, ROUND_HALF_UP

from zeep import Client
from zeep.exceptions import Fault, TransportError

from gylmodules import global_tools, global_config

logger = logging.getLogger(__name__)

# ============ WebService 配置 ============
CONSIS_WSDL_URL = "http://192.168.3.61:8000/ConsisWebService/ServiceHis.svc?wsdl"   # ★ 请替换为实际地址
CONSIS_OPERATOR = "门诊取药签到机"                                  # 终端操作员
CONSIS_CLIENT_IP = "127.0.0.1"                             # 终端 IP（可空）

# ============ 允许推送的药房白名单 ============
# 只推门诊药房（Dispensary=245 / 药房来源=门诊药房）；
# 防保药房(363)、住院药房(A)(362) 等一律过滤
ALLOWED_DISPENSARIES = {'245'}
ALLOWED_DISPENSARY_NAMES = {'门诊药房'}

CONSIS_STRIP_TRAILING_ZERO = True  # True=去尾零（默认）；False=保留 6 位

# 全局单例（zeep Client 线程安全，可复用）
_client: Optional[Client] = None


def _get_client() -> Client:
    global _client
    if _client is None:
        _client = Client(CONSIS_WSDL_URL)
        logger.info(f"CONSIS WebService 客户端初始化完成: {CONSIS_WSDL_URL}")
    return _client


# ============ 格式化辅助 ============
"""XML 转义"""
def _esc(v) -> str:
    if v is None:
        return ""
    return saxutils.escape(str(v))


"""日期 → 'YYYY-MM-DD HH:MM:SS'"""
def _fmt_dt(v) -> str:
    if not v:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


"""数值 → 保留 digits 位小数"""

def _fmt_num(v, max_digits: int = 6) -> str:
    """
    数值 → 字符串，去掉多余尾随零：
      9.89000000000000  -> "9.89"
      17.00000000000000 -> "17"
      3.50000000000000  -> "3.5"
      61.616            -> "61.616"
      7.68502           -> "7.68502"
      None / ""         -> "0"
    超过 max_digits 位小数会先四舍五入，再清零。
    """
    if v is None or v == "":
        return "0" if CONSIS_STRIP_TRAILING_ZERO else "0." + "0" * max_digits
    try:
        if isinstance(v, Decimal):
            d = v
        elif isinstance(v, float):
            d = Decimal(str(v))
        else:
            d = Decimal(str(v).strip())
        if d.is_nan() or d.is_infinite():
            return "0" if CONSIS_STRIP_TRAILING_ZERO else "0." + "0" * max_digits
        q = Decimal(1).scaleb(-max_digits)
        d_q = d.quantize(q, rounding=ROUND_HALF_UP)
        if CONSIS_STRIP_TRAILING_ZERO:
            return format(d_q.normalize(), 'f')
        return format(d_q, 'f')
    except (ValueError, TypeError, ArithmeticError):
        return "0" if CONSIS_STRIP_TRAILING_ZERO else "0." + "0" * max_digits


def _fmt_int(v) -> str:
    if v is None or v == "":
        return "0"
    try:
        if isinstance(v, Decimal):
            return str(int(v))
        return str(int(Decimal(str(v).strip())))
    except (ValueError, TypeError, ArithmeticError):
        return "0"

"""两个字段任一命中即视为门诊药房，兼容只有其中一个字段的数据"""
def _is_allowed_dispensary(presc: Dict) -> bool:
    disp = str(presc.get('Dispensary') or '').strip()
    src = str(presc.get('药房来源') or '').strip()
    return disp in ALLOWED_DISPENSARIES or src in ALLOWED_DISPENSARY_NAMES


# ============ 明细打包 ============
def _build_detail_xml(detail: Dict) -> str:
    return f"""
        <CONSIS_PRESC_DTLVW>
          <PRESC_NO>{_esc(detail.get('Presc_no'))}</PRESC_NO>
          <ITEM_NO>{_fmt_int(detail.get('Item_no'))}</ITEM_NO>
          <ADVICE_CODE>{_esc(detail.get('Advice_code'))}</ADVICE_CODE>
          <DRUG_CODE>{_esc(detail.get('Drug_code'))}</DRUG_CODE>
          <DRUG_SPEC>{_esc(detail.get('Drug_spec'))}</DRUG_SPEC>
          <DRUG_NAME>{_esc(detail.get('Drug_name'))}</DRUG_NAME>
          <FIRM_ID>{_esc(detail.get('Firm_id'))}</FIRM_ID>
          <FIRM_NAME>{_esc(detail.get('Firm_name'))}</FIRM_NAME>
          <PACKAGE_SPEC>{_esc(detail.get('Package_spec'))}</PACKAGE_SPEC>
          <PACKAGE_UNITS>{_esc(detail.get('Package_units'))}</PACKAGE_UNITS>
          <QUANTITY>{_fmt_num(detail.get('Quantity'))}</QUANTITY>
          <UNIT>{_fmt_num(detail.get('Quantity'))}{_esc(detail.get('Unit'))}</UNIT>
          <COSTS>{_fmt_num(detail.get('Costs'))}</COSTS>
          <PAYMENTS>{_fmt_num(detail.get('Payments'))}</PAYMENTS>
          <DOSAGE>{_fmt_num(detail.get('Dosage'))}</DOSAGE>
          <DOSAGE_UNITS>{_esc(detail.get('Dosage_units'))}</DOSAGE_UNITS>
          <ADMINISTRATION>{_esc(detail.get('Administration'))} {_esc(detail.get('frequency'))} 每次{_fmt_num(detail.get('Dosage')) if _fmt_num(detail.get('dose')).__contains__('.') else _fmt_num(detail.get('dose'))}{_esc(detail.get('Dosage_units')) if _fmt_num(detail.get('dose')).__contains__('.') else _esc(detail.get('dose_unit'))}</ADMINISTRATION>
          <FREQUENCY>{_esc(detail.get('frequency'))}</FREQUENCY>
          <ADDITIONUSAGE>{_esc(detail.get('Additionusage'))}</ADDITIONUSAGE>
          <RCPT_REMARK>{_esc(detail.get('Rcpt_remark'))}</RCPT_REMARK> 
        </CONSIS_PRESC_DTLVW>"""


# ============ 主表打包 ============
def _build_mst_block(presc: Dict, details: List[Dict]) -> str:
    mst = f"""
    <CONSIS_PRESC_MSTVW>
      <PRESC_DATE>{_fmt_dt(presc.get('Presc_date'))}</PRESC_DATE>
      <PRESC_NO>{_esc(presc.get('Presc_no'))}</PRESC_NO>
      <DISPENSARY>{_esc(presc.get('Dispensary'))}</DISPENSARY>
      <PATIENT_ID>{_esc(presc.get('Patient_id'))}</PATIENT_ID>
      <PATIENT_NAME>{_esc(presc.get('Patient_name'))}</PATIENT_NAME>
      <INVOICE_NO>{_esc(presc.get('Invoice_no'))}</INVOICE_NO>
      <PATIENT_TYPE>{_esc(presc.get('Patient_type') or '00')}</PATIENT_TYPE>
      <DATE_OF_BIRTH>{_fmt_dt(presc.get('Date_of_birth'))}</DATE_OF_BIRTH>
      <SEX>{_esc(presc.get('Sex'))}</SEX>
      <PRESC_IDENTITY>{_esc(presc.get('Presc_identity') or '1')}</PRESC_IDENTITY>
      <CHARGE_TYPE>{_esc(presc.get('Charge_type'))}</CHARGE_TYPE>
      <PRESC_ATTR>{_esc(presc.get('Presc_attr'))}</PRESC_ATTR>
      <PRESC_INFO>{_esc(presc.get('Presc_info'))}</PRESC_INFO>
      <RCPT_INFO>{_esc(presc.get('Rcpt_info'))}</RCPT_INFO>
      <RCPT_REMARK>{_esc(presc.get('Rcpt_remark'))}</RCPT_REMARK>
      <REPETITION>{_fmt_int(presc.get('Repetition') or 1)}</REPETITION>
      <COSTS>{_fmt_num(presc.get('Costs'))}</COSTS>
      <PAYMENTS>{_fmt_num(presc.get('Payments'))}</PAYMENTS>
      <ORDERED_BY>{_esc(presc.get('Ordered_by'))}</ORDERED_BY>
      <ORDERED_BY_NAME>{_esc(presc.get('Ordered_by_name'))}</ORDERED_BY_NAME>
      <PRESCRIBED_BY>{_esc(presc.get('Prescribed_by'))}</PRESCRIBED_BY>
      <ENTERED_BY>{_esc(presc.get('Entered_by'))}</ENTERED_BY>
      <DISPENSE_PRI>{_fmt_int(presc.get('Dispense_pri') or 1)}</DISPENSE_PRI>
      """
    for d in details:
        mst += _build_detail_xml(d)
    mst += """ </CONSIS_PRESC_MSTVW>"""
    return mst


def build_consis_xml(prescriptions: List[Dict], details: List[Dict]) -> Optional[str]:
    """
    同一药房的多张处方 → 一个 CONSIS_PRESC_MSTVW（内含多个 CONSIS_PRESC_MST，一张处方一个）
    过滤：只推送处方级 shoufeibz=1 的处方；其明细再按明细级 shoufeibz=1 过滤
    """
    if not prescriptions:
        return None

    # 明细按处方号分组
    detail_by_presc: Dict[str, List[Dict]] = {}
    for d in details:
        detail_by_presc.setdefault(str(d.get('Presc_no')), []).append(d)

    # 只保留已收费处方，且该处方至少有一条已收费明细
    valid_prescs: List[tuple] = []
    for p in prescriptions:
        if int(p.get('shoufeibz') or 0) != 1:
            continue
        pno = str(p.get('Presc_no') or '')
        if not pno:
            continue
        all_d = detail_by_presc.get(pno, [])
        paid_d = [d for d in all_d if int(d.get('shoufeibz') or 0) == 1]
        if not paid_d:
            continue
        valid_prescs.append((p, paid_d))

    if not valid_prescs:
        return None

    # 按处方时间升序（摆药机按单据顺序处理）
    valid_prescs.sort(key=lambda x: str(x[0].get('Presc_date') or ''))

    # 一张处方一个 MST 块
    mst_blocks = ''.join(_build_mst_block(p, ds) for p, ds in valid_prescs)

    xml = f"""
<ROOT>
  <OPSYSTEM>HIS</OPSYSTEM>
  <OPWINID></OPWINID>
  <OPTYPE>201</OPTYPE>
  <OPIP>{CONSIS_CLIENT_IP}</OPIP>
  <OPMANNO>{CONSIS_OPERATOR}</OPMANNO>
  <OPMANNAME>签到机</OPMANNAME>
  
{mst_blocks}
  
</ROOT>"""
    return xml.strip()




# ============ 调用 WebService ============
def call_consis(xml: str) -> Dict:
    """
    调用 HisTransData
    返回: {'success': bool, 'window': '窗口号', 'msg': '...', 'raw': xml}
    """
    try:
        client = _get_client()
        raw_result = client.service.HisTransData(xml)
        return _parse_response(raw_result)
    except (Fault, TransportError) as e:
        logger.error(f"CONSIS 调用异常: {e}")
        return {'success': False, 'window': None, 'msg': f"网络/服务异常: {e}", 'raw': None}
    except Exception as e:
        logger.error(f"CONSIS 调用未知异常: {e}")
        return {'success': False, 'window': None, 'msg': str(e), 'raw': None}


def _parse_response(xml_str: str) -> Dict:
    if not xml_str:
        return {'success': False, 'window': None, 'msg': '空响应', 'raw': None}
    try:
        root = ET.fromstring(xml_str)
        retcode = (root.findtext('RETCODE') or '').strip()
        retval = (root.findtext('RETVAL') or '').strip()
        retmsg = (root.findtext('RETMSG') or '').strip()
        if retcode == '1':
            return {'success': True, 'window': retval, 'msg': retmsg or '成功', 'raw': xml_str}
        return {'success': False, 'window': None, 'msg': retmsg or f'RETCODE={retcode}', 'raw': xml_str}
    except Exception as e:
        return {'success': False, 'window': None, 'msg': f'响应解析失败: {e}', 'raw': xml_str}


# ============ 业务入口：按药房分组发送 ============

def push_patient_prescriptions(prescriptions: List[Dict], details: List[Dict]) -> Dict:
    """
    传入某患者全部处方主表 + 明细，内部按药房分组逐一发送

    返回:
      {
        'success': bool,          # 是否全部药房发送成功
        'results': [
          {'dispensary': '245', 'success': True, 'window': '3', 'msg': '成功'},
          {'dispensary': '363', 'success': False, 'window': None, 'msg': '...'},
          {'dispensary': '245', 'skipped': True, 'msg': '无已收费药品'},
        ]
      }
    """

    # print("[CONSIS] 推送处方开始")
    # print(f"[CONSIS] 推送处方主信息，总数量={len(prescriptions)}")
    # for item in prescriptions:
    #     print(f"[CONSIS] {item}")
    # print(f"[CONSIS] 推送处方明细，总数量={len(details)}")
    # for item in details:
    #     print(f"[CONSIS] {item}")

    if global_config.run_in_local:
        return {'success': True, 'results': [], 'msg': '运行在本地，跳过推送'}

    if not prescriptions:
        return {'success': True, 'results': [], 'msg': '无处方数据'}

    detail_by_presc: Dict[str, List[Dict]] = {}
    for d in details:
        # 过滤掉未缴费的药品
        if d.get('shoufeibz') != 1:
            continue
        detail_by_presc.setdefault(str(d.get('Presc_no')), []).append(d)

    # ① 只保留门诊药房处方，其余（防保 363 / 住院 362 ...）过滤
    allowed_prescs: List[Dict] = []
    for p in prescriptions:
        pno = str(p.get('Presc_no') or '')
        if not pno or pno not in detail_by_presc:
            continue
        if not _is_allowed_dispensary(p):
            logger.debug(
                f"跳过非门诊药房处方 {pno}："
                f"Dispensary={p.get('Dispensary')} 药房来源={p.get('药房来源')}"
            )
            continue
        allowed_prescs.append(p)

    if not allowed_prescs:
        logger.info("本次无门诊药房处方，跳过推送")
        return {'success': True, 'results': [], 'msg': '无门诊药房处方'}

    # ② 按药房分组（现在是 245，将来若增加门诊药房代码也能正确分开）
    groups: Dict[str, List[Dict]] = {}
    for p in allowed_prescs:
        groups.setdefault(p.get('Dispensary'), []).append(p)

    results = []
    for disp, group_prescs in groups.items():
        group_details: List[Dict] = []
        for p in group_prescs:
            group_details.extend(detail_by_presc[str(p['Presc_no'])])

        xml = build_consis_xml(group_prescs, group_details)
        if not xml:
            results.append({'dispensary': disp, 'skipped': True, 'msg': '无已收费处方'})
            continue

        logger.info(
            f"[CONSIS] 推送药房 {disp}：处方 {len(group_prescs)} 张，明细 {len(group_details)} 条"
        )
        logger.info('------------------------------')
        logger.info(xml)

        # print(f"[CONSIS] 推送药房 {disp}：处方 {len(group_prescs)} 张，明细 {len(group_details)} 条")
        # print(xml)

        ret = call_consis(xml)

        logger.info(f"[CONSIS] 推送药房 {disp} 结果：{ret}")
        ret['dispensary'] = disp
        results.append(ret)

    all_ok = all(r.get('success') or r.get('skipped') for r in results)
    return {'success': all_ok, 'results': results}


# 查询处方主表sql

def query_prescriptions(patient_id):
    sql_presc = f"""
    with hz_ori as (select chufangid,yizhubh ,
    case when exists
           (
               select 1
               from df_jj_menzhen.mz_feiyong2 mf
               where z.yizhubh=mf.yizhubh
               group by mf.yizhubh
               having sum(mf.jiesuanje*coalesce(mf.chufangts,1))>0
           )
           then 1 else 0 end as shoufeibz
    from(
    select distinct chufangid,yizhubh 
    from(
    select mc.chufangid,
               my.yizhubh,
               sum(my.shuliang) 
        from df_lc_menzhen.mz_chufang mc
        join df_lc_menzhen.zj_jiuzhenxx zj on mc.jiuzhenid =zj.jiuzhenid and  zj.xingming not like '%测试%'
        join df_bingrenzsy.gy_bingrenxx gb on zj.bingrenid=gb.bingrenid 
        and  (gb.shenfenzh='{patient_id}' or zj.jiuzhenkh='{patient_id}' or gb.yibaokh='{patient_id}')
        join df_lc_menzhen.mz_yizhu my on mc.chufangid=my.chufangid
        where 	 (	(mc.fayaobz=0 and mc.shoufeibz <>0) 
    	 	or 
    	 	(mc.fayaobz=0 and mc.shoufeibz = 0 and current_timestamp - mc.kaidanrq <=interval '3 day')
    	 	) 
        group by mc.chufangid,my.yizhubh having sum(my.shuliang)>0
        )v
        )z
        ),
    hz as
    (
        select distinct
               mc.jiuzhenkh,
               gb.bingrenid,
               gb.shenfenzh,
               gb.yibaokh,
               gb.chushengrq,
               gb.xingbiemc,
               mc.chufangid,z.shoufeibz
        from df_lc_menzhen.mz_chufang mc
        join hz_ori z on mc.chufangid =z.chufangid
        join df_bingrenzsy.gy_bingrenxx gb on mc.bingrenid=gb.bingrenid 
    	and  (gb.shenfenzh='{patient_id}' or mc.jiuzhenkh='{patient_id}' or gb.yibaokh='{patient_id}')
    ),
    fy as
    (
        select my.chufangid,
               sum(gy.danjia*coalesce(mc.chufangts,1)*my.shuliang) as yfje
        from df_lc_menzhen.mz_yizhu my
        join hz on my.chufangid=hz.chufangid
        join df_lc_menzhen.mz_chufang mc on my.chufangid=mc.chufangid
        left join df_yaokufang.gy_yaopinjg gy on my.jiageid=gy.jiageid and gy.chandijglx='DANJIA1' and gy.zuofeibz=0
        group by my.chufangid
    ),
    fy1 as
    (
        select my.chufangid,
               sum(mf.jiesuanje*coalesce(mf.chufangts,1)) as sfje
        from df_lc_menzhen.mz_yizhu my
        join hz on my.chufangid=hz.chufangid
        join df_lc_menzhen.mz_chufang mc on my.chufangid=mc.chufangid
        left join df_jj_menzhen.mz_feiyong2 mf on my.yizhuid=mf.yizhubh
        group by my.chufangid
    )
    select * from 
    (
    select
           mc.kaidanrq::varchar "Presc_date",
           mc.chufangid "Presc_no",
           mc.zhixingks "Dispensary",
           mc.jiuzhenkh "Patient_id",
           mc.bingrenxm "Patient_name",
           null "Invoice_no",
           null "Patient_type",
           hz.chushengrq::varchar "Date_of_birth",
           hz.xingbiemc "Sex",
           null "Presc_identity",
           mc.feiyongxzmc "Charge_type",
           null "Presc_attr",
           null "Presc_info",
           mc.guidingbzzd "Rcpt_info",
           mc.beizhu "Rcpt_remark",
           mc.chufangts "Repetition",
           fy.yfje "Costs",
           fy1.sfje "Payments",
           mc.kaidanks "Ordered_by",
           mc.kaidanksmc "Ordered_by_name",
           mc.kaidanysxm "Prescribed_by",
           null "Entered_by",
           1 "Dispense_pri",
           gz.zuzhimc 药房来源,
           hz.shoufeibz
    from df_lc_menzhen.mz_chufang mc
    join hz on mc.chufangid=hz.chufangid
    left join fy on fy.chufangid=mc.chufangid
    left join fy1 on fy1.chufangid=mc.chufangid
    left join df_zhushuju.gy_zuzhidy gz on mc.zhixingks=gz.zuzhiid 
    )v where  current_timestamp-v."Presc_date"::timestamp<=interval ' 3 day'
    """

    return global_tools.call_new_his_pg(sql_presc)


# 查询处方详情sql

def query_prescription_details(patient_id):
    sql_detail = f"""	
    with 
    hz_ori as 
    (
    select chufangid,yizhubh ,
    case when exists
           (
               select 1
               from df_jj_menzhen.mz_feiyong2 mf
               where z.yizhubh=mf.yizhubh
               group by mf.yizhubh
               having sum(mf.jiesuanje*coalesce(mf.chufangts,1))>0
           )
           then 1 else 0 end as shoufeibz
    from(
    select distinct chufangid,yizhubh 
    from(
    select mc.chufangid,
               my.yizhubh,
               sum(my.shuliang) 
        from df_lc_menzhen.mz_chufang mc
        join df_lc_menzhen.zj_jiuzhenxx zj on mc.jiuzhenid =zj.jiuzhenid and  zj.xingming not like '%测试%'
        join df_bingrenzsy.gy_bingrenxx gb on zj.bingrenid=gb.bingrenid 
        and  (gb.shenfenzh='{patient_id}' or zj.jiuzhenkh='{patient_id}' or gb.yibaokh='{patient_id}')
        join df_lc_menzhen.mz_yizhu my on mc.chufangid=my.chufangid
        where 	 (	(mc.fayaobz=0 and mc.shoufeibz <>0 and current_timestamp - mc.kaidanrq <=interval '3 day') 
            or 
            (mc.fayaobz=0 and mc.shoufeibz = 0 and current_timestamp - mc.kaidanrq <=interval '3 day')
            ) 
        group by mc.chufangid,my.yizhubh having sum(my.shuliang)>0
        )v
        )z
        ),
    hz as
    (
        select distinct
        z.yizhubh,
               mc.jiuzhenkh,
               gb.bingrenid,
               gb.shenfenzh,
               gb.yibaokh,
               gb.chushengrq,
               gb.xingbiemc,
               mc.chufangid,z.shoufeibz
        from df_lc_menzhen.mz_chufang mc
        join hz_ori z on mc.chufangid =z.chufangid
        join df_bingrenzsy.gy_bingrenxx gb on mc.bingrenid=gb.bingrenid 
        and  (gb.shenfenzh='{patient_id}' or mc.jiuzhenkh='{patient_id}' or gb.yibaokh='{patient_id}')
    ),
    fy as
    (
        select my.chufangid,my.yizhubh,my.shunxuhao,my.jiageid,my.yaopingg,my.yaopinmc,my.shuliangdw,my.yicijl,my.yicijldw,my.yishengzt,my.beizhu,gp.pincimc,gy1.yaopingg as gg1,
        gy1.baozhuangdw,my.geiyaofsmc,hz.shoufeibz,
        case when my.yicijldw=my.zuixiaodw then my.yicijl
        when my.yicijldw=my.tijidw then coalesce(my.yicijl/my.tiji, my.zuixiaodwjl::numeric)
        else coalesce(my.yicijl / my.jiliang, my.zuixiaodwjl::numeric) end as dose,
        my.zuixiaodw as dose_unit,
        sum(my.shuliang*coalesce(mc.chufangts,1)) as sl,
               sum(gy.danjia*coalesce(mc.chufangts,1)*my.shuliang) as yfje
        from df_lc_menzhen.mz_yizhu my
        join hz on my.chufangid=hz.chufangid and hz.yizhubh=my.yizhubh
        join df_lc_menzhen.mz_chufang mc on my.chufangid=mc.chufangid
        left join df_yaokufang.gy_yaopinmccd gy1 on my.jiageid=gy1.jiageid and gy1.zuofeibz=0
        left join df_zhushuju.gy_pinci gp on my.pinci=gp.pinciid
        left join df_yaokufang.gy_yaopinjg gy on my.jiageid=gy.jiageid and gy.chandijglx='DANJIA1' and gy.zuofeibz=0
        group by my.chufangid,my.yizhubh,my.shunxuhao,my.jiageid,my.yaopingg,my.yaopinmc,my.shuliangdw,my.yicijl,my.yicijldw,my.yishengzt,my.beizhu,gp.pincimc,gy1.yaopingg,
        gy1.baozhuangdw,my.geiyaofsmc,hz.shoufeibz, case when my.yicijldw=my.zuixiaodw then my.yicijl
        when my.yicijldw=my.tijidw then coalesce(my.yicijl / my.tiji, my.zuixiaodwjl::numeric)
        else coalesce(my.yicijl / my.jiliang, my.zuixiaodwjl::numeric) end  ,
        my.zuixiaodw 
    ),
    fy1 as
    (
        select my.chufangid,my.yizhubh,sum(mf.shuliang*coalesce(mf.chufangts,1)) as sl,
               sum(mf.jiesuanje*coalesce(mf.chufangts,1)) as sfje
        from df_lc_menzhen.mz_yizhu my
        join hz on my.chufangid=hz.chufangid and hz.yizhubh=my.yizhubh
        join df_lc_menzhen.mz_chufang mc on my.chufangid=mc.chufangid
        left join df_jj_menzhen.mz_feiyong2 mf on my.yizhuid=mf.yizhubh
        group by my.chufangid,my.yizhubh
    )
    select 
    fy.chufangid "Presc_no",
    fy.shunxuhao "Item_no",
    fy.yizhubh "Advice_code",
    fy.jiageid "Drug_code",
    fy.yaopingg "Drug_spec",
    fy.yaopinmc "Drug_name",
    null "Firm_id",
    null "Firm_name",
    fy.gg1 "Package_spec",
    fy.baozhuangdw "Package_units",
    coalesce(fy1.sl,fy.sl )"Quantity",
    fy.shuliangdw "Unit",
    fy.yfje "Costs",
    fy1.sfje "Payments",
    fy.yicijl "Dosage",
    fy.yicijldw "Dosage_units",
    fy.geiyaofsmc "Administration",
    fy.pincimc "frequency",
    fy.yishengzt "Additionusage",
    fy.beizhu "Rcpt_remark",
    fy.shoufeibz,
    fy.dose,fy.dose_unit
    from fy
    left join fy1 on fy.chufangid=fy1.chufangid and fy.yizhubh = fy1.yizhubh
    """

    return global_tools.call_new_his_pg(sql_detail)


# push_patient_prescriptions(query_prescriptions(''), query_prescription_details(''))



















