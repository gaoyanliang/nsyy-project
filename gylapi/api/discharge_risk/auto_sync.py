"""discharge_risk 域自动同步任务（cron 入口，FastAPI 版）。

对应旧 ``gylmodules/discharge_risk/auto_sync.py``：从 HIS PG 拉取近两日
出院患者，解析评分后入库。SQL 逐字复制，仅做以下迁移适配：

- import 改为新服务包内路径；PG 查询走 ``gylapi.common.call_new_his_pg``
  （凭据由 ``GYL_HIS_PG_*`` 统一配置，默认关闭，未启用时明确报错）。
- 会话用 ``make_session`` 工厂创建独立 Session，用完即关；不再复用 flask.g。
- 日志走 ``gylapi.core.logging``；``__main__`` 中显式 ``configure_logging()``，
  因为 cron 以 ``python -m`` 直跑不经 ``create_app()``（与 shift_change task 同理）。
- 去掉旧脚本里 ``item["出院日期"] = '2026-11-30 00:00:00'`` 的硬编码覆盖：
  那是调试残留，会把真实出院日期改成固定值，导致评分/统计失真。

运行方式（项目根执行，禁止脚本直跑，相对导入需要包上下文）：
    python -m gylapi.api.discharge_risk.auto_sync

切流注意：若生产 crontab 仍在跑老脚本，必须先注释老行再启用本入口，
否则两个进程同时写库造成双写。本入口是否启用由运维/用户决定，代码只提供能力。
"""

from __future__ import annotations

from ...common import call_new_his_pg
from ...core.logging import configure_logging, get_logger
from .crud import import_many
from .database import make_session
from .service import parse_items

logger = get_logger("gylapi.discharge_risk.auto_sync")


def auto_sync() -> None:
    sql = """
    select zb.bingrenzyid,
       zb.zhuyuanhao                                                                                    住院号,
       zb.zhuyuancs                                                                                     住院次数,
       zb.xingming                                                                                      姓名,
       zb.nianling                                                                                      年龄,
       to_char(zb.chushengrq,  'yyyy-mm-dd hh24:mi:ss') 出生日期,
       to_char(zb.ruyuanrq,  'yyyy-mm-dd hh24:mi:ss') 入院日期,
       to_char(zb.chuyuanrq,  'yyyy-mm-dd hh24:mi:ss') 出院日期,
       zbb.zhuyuants                                                                                    天数,
       zb.dangqianksmc                                                                                  出院科室,
       case when zb.dangqianksmc = '重症医学科' or zb.dangqianksmc ~ 'CU' then '是' else null end       ICU出院,
       case when zbb.liyuanfs = '4' then '非医嘱离院' when zbb.liyuanfs = '5' then '死亡' else null end 离院方式,
       (select '是'
        from df_his.df_bingli.ws_binglijl wb
             join df_bingli.ws_binglijlnr wb2 on wb.binglijlid = wb2.binglinrid
        where wb.zuofeibz = '0'
          and wb.wenshuzt = '2'
          and wb.bingrenzyid = zb.bingrenzyid
          and wb.binglimc = '拒绝或放弃医学治疗告知书'
        limit 1)                                                                                        放弃治疗病历,
       (select '是'
        from df_his.df_bingli.ws_binglijl wb
             join df_bingli.ws_binglijlnr wb2 on wb.binglijlid = wb2.binglinrid
        where wb.zuofeibz = '0'
          and wb.wenshuzt = '2'
          and wb.bingrenzyid = zb.bingrenzyid
          and wb.binglimc = '自动出院或转院告知书'
        limit 1)                                                                                        自动出院病历,
       (select '是'
        from df_his.df_bingli.ws_binglijl wb
             join df_bingli.ws_binglijlnr wb2 on wb.binglijlid = wb2.binglinrid
        where wb.zuofeibz = '0'
          -- and wb.wenshuzt = '2'
          and wb.bingrenzyid = zb.bingrenzyid
          and wb.binglimc in ('抢救记录', '门急诊抢救记录')
        limit 1)                                                                                        抢救记录病历,
       (select '是'
        from df_his.df_jj_zhuyuan.zy_chuangweibd zc
        where zc.zuofeibz = '0'
          and zc.biandongyy = '4' and zc.keshimc1 != zc.keshimc2 and zc.bingrenzyid=zb.bingrenzyid
        limit 1)                                                                                        转科,
       case when zb.bingqing in ('2', '3') then '是' else null end                                      入院病情危急,
       (select string_agg( zz.icd10 || '|' || zz.zhenduanmc || '|' || case
                                                                          when zz.zhuanguiqk = '3' then '未愈'
                                                                                                   else ''
                                                                      end,'、' order by zz.shunxuhao )
        from df_his.df_jj_zhuyuan.zy_zhenduanzl zz
        where zz.zuofeibz = '0'
          and zz.zhenduanlb like '19%'
          and zz.bingrenzyid = zb.bingrenzyid )                                                          诊断,
       case when zb.ruyuantj = '2' then '是' else null end                                              急诊入院,
       zj1.feiyonghj + coalesce( zj1.yingerfyhj,0 )                                                     住院费用,
       case when zb.hunyinmc = '丧偶' then '丧偶' else '' end                                             婚姻状况,
       zb.zhiyemc                                                                                       职业,
       zb.feiyongxzmc                                                                                   费用性质,
       (select '是'
        from df_lc_zhuyuan.yz_bingrenyz yb2
        where zb.bingrenzyid = yb2.bingrenzyid
          and yb2.yizhumc = '临床宣告死亡'
          and yb2.yizhuzt in (2, 3, 4)
        limit 1)                                                                                        死亡医嘱,
       (select '是'
        from df_bingli.ws_binglijl wb
        where zb.bingrenzyid = wb.bingrenzyid
          and wb.zuofeibz = 0
          and wb.wenshuzt = 2
          and wb.binglimc like '%死亡记录%'
        limit 1)                                                                                        死亡病例,
       (select string_agg( yb.yizhumc,'、' order by yb.kaishisj )
        from df_lc_zhuyuan.yz_bingrenyz yb
        where yb.bingrenzyid = zb.bingrenzyid
          and yb.yizhufl in ('11', '12')
          and yb.chuyuandybz = '1'
          and exists (select 1
                      from df_jj_zhuyuan.zy_feiyong1 zf1
                      where zf1.bingrenzyid = yb.bingrenzyid
                        and zf1.yizhuid = yb.yizhuid
                      having sum( zf1.jiesuanje ) > 0))                                                 出院带药,
       (select case when coalesce( v.cn2,0 ) <> 0 and coalesce( v.cn,0 ) = coalesce( v.cn2,0 ) then '是' else null end
        from (select count( 1 )                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            cn,
                     count( 1 ) filter ( where yb.yizhumc ~
                                               '对乙酰氨基酚|扑热息痛|布洛芬|双氯芬酸|塞来昔布|吗啡|硫酸吗啡|盐酸吗啡|可待因|磷酸可待因|芬太尼|羟考酮|氢吗啡酮|美沙酮|曲马多|地西泮|咪达唑仑|劳拉西泮|氯硝西泮|苯巴比妥|甲氧氯普胺|胃复安|氟哌啶醇|赛克利嗪|昂丹司琼|格拉司琼|多拉司琼|氢溴酸东莨菪碱|丁溴东莨菪碱|东莨菪碱|阿托品|格隆溴铵|多库酯钠|比沙可啶|乳果糖|番泻叶|洛哌丁胺|地塞米松|泼尼松|泼尼松龙|甲泼尼龙|阿米替林|加巴喷丁|普瑞巴林|氟西汀|西酞普兰|文拉法辛|醋酸甲地孕酮|甲地孕酮|左美丙嗪|氯丙嗪|褪黑素' ) cn2
              from df_lc_zhuyuan.yz_bingrenyz yb
              where yb.bingrenzyid = zb.bingrenzyid
                and yb.yizhufl in ('11', '12')
                and yb.chuyuandybz = '1'
                and exists (select 1
                            from df_jj_zhuyuan.zy_feiyong1 zf1
                            where zf1.bingrenzyid = yb.bingrenzyid
                              and zf1.yizhuid = yb.yizhuid
                            having sum( zf1.jiesuanje ) > 0)
              limit 1) v)                                                                               出院带药_是否姑息药品,
       (select string_agg( distinct CASE
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^C[0-9]{2}'               THEN '恶性肿瘤'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^D(0[0-9]|3[7-9]|4[0-8])' THEN '原位/交界性肿瘤'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^I50'
                                                                                                      THEN '心力衰竭（含I50.84终末期）'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^I11[.]?0'                THEN '高血压心脏病伴心衰'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^I13[.]?[02]'
                                                                                                      THEN '糖尿病/高血压心脏病伴心衰'
           -- WHEN UPPER(TRIM(zz2.icd10)) ~* '^I6[0-4]'                  THEN '脑血管病（出血/梗死）'
           -- WHEN UPPER(TRIM(zz2.icd10)) ~* '^I6[79]'                   THEN '其他脑血管病/后遗症'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^G46'                     THEN '脑血管病血管性综合征'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^J4[0-4]'                 THEN 'COPD及相关'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^J96'                     THEN '呼吸衰竭'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^J80'                     THEN '成人呼吸窘迫综合征'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^N1[789]'
                                                                                                      THEN '肾衰竭/终末期肾病/CKD'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^K7[0-7]'
                                                                                                      THEN '慢性肝病/肝硬化/肝衰竭'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^B2[0-4]'                 THEN '艾滋病'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^G30'                     THEN '阿尔茨海默病'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^F0[0-3]'                 THEN '痴呆'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^R54'                     THEN '衰老'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^G2[0-3]'                 THEN '帕金森病及相关'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^G3[5-7]'                 THEN '多发性硬化/脱髓鞘病'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^G12'
                                                                                                      THEN '脊髓性肌萎缩/运动神经元病'
                                        WHEN UPPER( TRIM( zz2.icd10 ) ) ~* '^Z51[.]?5'                THEN '姑息治疗'
                                                                                                      else ''
                                    END,'、' )
        from df_jj_zhuyuan.zy_zhenduanzl zz2
        where zb.bingrenzyid = zz2.bingrenzyid
          and zz2.zhenduanlb like '19%'
          and zz2.zuofeibz = '0')                                                                       终末期疾病
        ,
       (select '是'
        from df_bingli.ws_binglijl             wb
             left join df_bingli.ws_binglijlnr wb2
             on wb.binglijlid = wb2.binglijlid
        where wb.zuofeibz = '0'
          and wb.bingrenzyid = zb.bingrenzyid
          and wb.binglimc = '手术知情同意书'
          and array_to_string( xpath( '/doc/node[@name="同意或不同意"]//child::text()'
                                   ,wb2.wenjiannr::xml )
                  ,'' ) ~ '不同意|拒绝' limit 1)                                                                是否拒绝手术
        ,
       (select '是'
        from df_bingli.ws_binglijl             wb
             left join df_bingli.ws_binglijlnr wb2
             on wb.binglijlid = wb2.binglijlid
        where wb.zuofeibz = '0'
          and wb.bingrenzyid = zb.bingrenzyid
          and wb.mobanlx = 'ChuYuanJL'
          and wb2.wenjiannr ~ '自动离院|要求出院'
        limit 1)                                                                                        出院病历_患者要求出院
from df_jj_zhuyuan.zy_bingrenxx                zb
     left join df_jj_zhuyuan.zy_ba_bingrenfjxx zbb
     on zb.bingrenzyid = zbb.bingrenzyid
     left join df_jj_zhuyuan.zy_jiesuan1       zj1 on zb.bingrenzyid = zj1.bingrenzyid and zb.jiesuanxh = zj1.jiesuanxh
-- 两天内出院结算患者
where zb.chuyuanrq >= now( )::date - interval '2 days' order by zb.chuyuanrq desc
-- 查询在院患者  注意 需要修改数据库配置
-- where zb.zaiyuanzt = '0'
    """


    data = call_new_his_pg(sql)
    if not data:
        logger.info("no data found for auto_sync discharge risk")
        return

    parsed, failures = parse_items(data, start_row=1)
    if not parsed:
        logger.error("all rows failed validation on auto_sync")
    for item in failures:
        logger.warning("auto_sync row parse failure row=%s error=%s",
                       item.get("row"), item.get("error"))

    db = make_session()
    try:
        import_many(db, parsed)
        db.commit()
        logger.info("auto_sync imported and scored count=%s", len(parsed))
    except Exception:
        db.rollback()
        logger.exception("auto_sync failed")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    configure_logging()
    auto_sync()
