"""康复医嘱抓取 cron 入口。

运行方式（任选其一）：
    python -m gylapi.api.rehab.record.sync_job     # 推荐（cron 用这个）
    python gylapi/api/rehab/record/sync_job.py     # 直接执行 / IDE 右键运行

只从 HIS PG 读取康复医嘱（全程只读，凭据走 GYL_HIS_PG_*），不允许通过前端或 CSV 写入。
增量游标 rehab_order_update_time：
  - 首次（无游标）用 now() - 5 分钟起步；
  - 之后用 ``xiugaisj > 游标``，抓完整批入库成功后推进到本批最大 xiugaisj；
  - 失败不推进，下次从旧游标重抓，服务中断期间的变更不会丢。
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

if __package__ in (None, ""):
    # 直接执行/IDE 右键时没有包上下文：补齐项目根到 sys.path，并回填包名，
    # 使下面的相对导入与 ``python -m gylapi.api.rehab.record.sync_job`` 行为一致。
    _PROJECT_ROOT = Path(__file__).resolve().parents[4]
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))
    __package__ = "gylapi.api.rehab.record"

from ....common import call_new_his_pg
from ....core.db import configure_database, db, shutdown_database
from ....core.logging import configure_logging, get_logger
from ....core.redis import RedisUnavailable, redis_client
from .. import config as rehab_cfg
from .service import sync_orders
from .store import ClinicalStore

logger = get_logger("gylapi.rehab.clinical.sync")

SYNC_KEY = "rehab_order_update_time"
# 医嘱同步的操作人：cron 未传时记「系统」，手动同步由接口传当前登录人。
DEFAULT_OPERATOR = "系统"

# 医嘱同步全局互斥锁（Redis SET NX EX + Lua token 释放）：
# 同一时间只允许一个同步任务运行（cron 与手动「同步 HIS 医嘱」共用同一把锁），
# 避免并发读旧游标、并发写 rehab_sync_state 导致游标回退或重复处理同一批医嘱。
SYNC_LOCK_KEY = "gyl:rehab:order_sync:lock"
SYNC_LOCK_TTL_SECONDS = 300
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class SyncAlreadyRunning(RuntimeError):
    """已有另一个医嘱同步任务在运行（Redis 全局锁未获取到）。"""

# 首次抓取（无游标）的回看窗口：服务刚启动时补抓最近 5 分钟的变更。
INITIAL_LOOKBACK_MINUTES = 5

# 固定白名单：康复执行科室 + 康复医嘱项目（HIS 侧配置，随 SQL 一起版本化）。
ZHIXINGKS_WHITELIST = ("67202", "51323", "93043")
YIZHUXMID_WHITELIST = (
    "135264", "135265", "137416", "157200", "1621", "168237", "182407", "182415",
    "182425", "182464", "182487", "182499", "190905", "1991", "200634", "217620",
    "217623", "217624", "217625", "217626", "217628", "217629", "217764", "217767",
    "217768", "217771", "217772", "217775", "217776", "217798", "217799", "217800",
    "217802", "217804", "217805", "217806", "217807", "217808", "217812", "217813",
    "217814", "217815", "217816", "217837", "217839", "217840", "217842", "217844",
    "217845", "217846", "217848", "217849", "217850", "217851", "217854", "217857",
    "217858", "217859", "217882", "217883", "217884", "217885", "217886", "217889",
    "217890", "217892", "217894", "217896", "217917", "217966", "217979", "217998",
    "218037", "218040", "218041", "218057", "218058", "218065", "218066", "218067",
    "2400", "2412", "2413", "2418", "2421", "2422", "2425", "2430", "2494", "28433",
    "28439", "28440", "28442", "28443", "28444", "28446", "28450", "28451", "28453",
    "28455", "28456", "28457", "28463", "28469", "28471", "28472", "28473", "28474",
    "30168", "30474", "4679533", "4679659", "4679667", "4679668", "4679684", "4679698",
    "4679708", "4679711", "4679715", "4679734", "4679736", "4679739", "4679754",
    "4679755", "4679756", "4679768", "4679780", "4679790", "4679796", "4679806",
    "4679827", "4679828", "4679831", "4679832", "4679833", "4679836", "4679837",
    "4679840", "4679841", "4679843", "4679845", "4679846", "4679848", "4679849",
    "4679851", "4679853", "4679855", "4679861", "4679903", "4679919", "4679925",
    "4679926", "4679938", "4679967", "4679978", "4679985", "4679994", "4680017",
    "4680018", "4680020", "4680028", "4681574", "4681576", "4681578", "4681580",
    "4681583", "4681585", "4681623", "4681625", "4681627", "4681629", "4681631",
    "4681634", "4681636", "4684494", "4684495", "4684496", "4684497", "4684498",
    "4684499", "4684500", "4684501", "4684502", "4684504", "4684505", "4684506",
    "4684507", "4684508", "4685656", "53654", "57854", "58322", "58974", "73208",
    "82655", "83355",
)


def _in_list(values: Sequence[str]) -> str:
    return ",".join("'" + str(v).replace("'", "") + "'" for v in values)








# HIS 康复医嘱抓取 SQL：医院侧固定口径，增量条件用 %s（xiugaisj 游标）占位。
HIS_ORDER_SQL = (
"select yb.bingrenzyid 病人住院ID, zb.zhuyuanhao 住院号, zb.nianling 年龄, zb.xingbiemc 性别, zb.dangqiancwbm 床号, "
    "yb.xiugaisj 修改时间, zb.zhuyuancs 住院次数, yb.bingrenxm 病人姓名, yb.yizhuid 医嘱ID, yb.yizhuxmid   医嘱项目ID, "
    "yb.yizhumc 医嘱名称, gp.pincimc 频次, case yb.changqilsbz when 1 then '长嘱'  "
    "when 2 then '临嘱' else null end as 医嘱标志, "
    "yb.kaishisj 医嘱开始执行时间, yb.jieshusj 医嘱结束时间, "
    "case yb.yizhuzt when 1 then '未确认' when 2 then '已确认' when 3 then '已执行' "
                    "when 4 then '已停止' when 5 then '已撤销' else null end as 医嘱状态, "
    "zb.dangqianksid 病人科室id, zb.dangqianksmc 病人科室, zb.dangqianbqmc 病人病区, zb.dangqianbqid 病人病区id, "
    "yb.kaizhuksmc 开单科室, yb.zhixingksmc 执行科室, "
	"(select string_agg( zz.zhenduanmc || '(' || zz.icd10 || ')' , '、' "
              "order by  zz.shunxuhao)  "
              "from df_jj_zhuyuan.zy_zhenduanzl zz "
              "where zz.bingrenzyid=zb.bingrenzyid and  zz.zhenduanlb like '13%' and zz.zuofeibz = '0' "
              "group by zz.bingrenzyid ) 入院诊断, zb.ruyuanrq 入院日期 "
    "from df_lc_zhuyuan.yz_bingrenyz yb "
    "join df_jj_zhuyuan.zy_bingrenxx zb on yb.bingrenzyid=zb.bingrenzyid "
     "left join df_zhushuju.gy_pinci gp on yb.pinci =gp.pinciid "

    "where yb.xiugaisj __OP__ %s "
    "and yb.yizhuzt not in (-1,0,1) "
    "and yb.zhixingks in (" + _in_list(ZHIXINGKS_WHITELIST) + ") "
    "and yb.yizhuxmid in (" + _in_list(YIZHUXMID_WHITELIST) + ") "

)


def build_order_sql(cursor: str | None) -> tuple[str, tuple[Any, ...]]:
    """按游标拼增量 SQL：无游标用 now()-5min 起步，有游标用严格大于。

    ``>`` 能避免同一批 ``xiugaisj`` 相等时的重复抓取；单次查询无分页截断，
    且入库成功后才推进游标，服务中断恢复后仍能从旧游标补抓。
    """
    text = str(cursor or "").strip()
    if text:
        return HIS_ORDER_SQL.replace("__OP__", ">"), (text,)
    start = (datetime.now() - timedelta(minutes=INITIAL_LOOKBACK_MINUTES)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    return HIS_ORDER_SQL.replace("__OP__", ">="), (start,)


def _parse_cursor(raw: Any) -> str:
    """归一化 xiugaisj 游标值为 'YYYY-MM-DD HH:MM:SS' 字符串；无法解析返回空串。"""
    if raw is None:
        return ""
    if isinstance(raw, datetime):
        return raw.strftime("%Y-%m-%d %H:%M:%S")
    return str(raw).strip().replace("T", " ").split(".")[0]


def _max_cursor(rows: Sequence[Mapping[str, Any]], field_names: Sequence[str]) -> str:
    """取本批结果里最大的修改时间作为新游标；无可用值返回空串。"""
    best = ""
    for row in rows:
        value = ""
        for name in field_names:
            if row.get(name):
                value = _parse_cursor(row.get(name))
                break
        if value and value > best:
            best = value
    return best


def fetch_his_orders(cursor: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """从 HIS PG 抓取一批康复医嘱，返回 (原始行列表, 本批最大 xiugaisj)。"""
    sql, args = build_order_sql(cursor)
    rows = call_new_his_pg(sql, args)
    return rows, _max_cursor(rows, ("修改时间", "xiugaisj"))


def run_sync(
    rows: Sequence[Mapping[str, Any]], *, operator: str = DEFAULT_OPERATOR,
    cursor: str = "",
) -> dict[str, Any]:
    """统一同步入口：整批入库成功后推进游标；失败不推进，下次从旧游标重抓。"""
    store = ClinicalStore(db)
    stats = sync_orders(store, rows, operator=operator)
    logger.info(
        "医嘱同步完成（rehab.record.sync_job.run_sync）共=%s条 新增医嘱=%s 更新医嘱=%s 计划=%s 游标=%s",
        stats.get("rows"), stats.get("orders_new"), stats.get("orders_updated"),
        stats.get("plans_new"), cursor or "-",
    )
    return stats


def _acquire_sync_lock() -> str | None:
    """获取医嘱同步全局锁，成功返回本次 token；锁被占用返回 None。

    Redis 未配置/不可用时直接抛 RedisUnavailable（不静默放行，否则并发会把游标写乱）；
    锁已被占用返回 None，由调用方抛 SyncAlreadyRunning。
    """
    token = f"{os.getpid()}:{uuid.uuid4().hex}"
    try:
        ok = redis_client.raw.set(SYNC_LOCK_KEY, token, nx=True, ex=SYNC_LOCK_TTL_SECONDS)
    except RedisUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - Redis 异常统一转为不可用
        raise RedisUnavailable(f"医嘱同步锁获取失败: {type(exc).__name__}") from exc
    return token if ok else None


def _release_sync_lock(token: str) -> None:
    try:
        redis_client.raw.eval(_RELEASE_LOCK_LUA, 1, SYNC_LOCK_KEY, token)
    except Exception as exc:  # noqa: BLE001 - 释放失败只告警，锁会随 TTL 过期
        logger.warning(
            "医嘱同步锁释放失败（rehab.record.sync_job._release_sync_lock）异常=%s: %s",
            type(exc).__name__, exc,
        )


def sync_from_his(*, operator: str = DEFAULT_OPERATOR) -> dict[str, Any]:
    """一次完整抓取：读游标 → 查 HIS → 入库 → 成功后推进游标；顺带刷新待办到期状态。

    全程持有 Redis 全局锁 ``gyl:rehab:order_sync:lock``：同一时间只能有一个同步任务运行，
    手动同步与 cron 同时触发时后到者直接抛出 SyncAlreadyRunning，不重复抓取。
    """
    token = _acquire_sync_lock()
    if token is None:
        raise SyncAlreadyRunning("医嘱同步正在进行中，请稍后重试")
    try:
        return _sync_from_his_locked(operator=operator)
    finally:
        _release_sync_lock(token)


def _sync_from_his_locked(*, operator: str = DEFAULT_OPERATOR) -> dict[str, Any]:
    store = ClinicalStore(db)
    old_cursor = store.get_sync_state(SYNC_KEY)
    rows, new_cursor = fetch_his_orders(old_cursor)
    if rows:
        stats = run_sync(rows, operator=operator, cursor=new_cursor)
        if new_cursor and new_cursor > old_cursor:
            store.set_sync_state(SYNC_KEY, new_cursor)
            stats["cursor"] = new_cursor
    else:
        logger.info(
            "医嘱同步无事可做（rehab.record.sync_job.sync_from_his）游标=%s",
            old_cursor or "-",
        )
        stats = {"rows": 0, "orders_new": 0, "orders_updated": 0, "visits": 0, "plans_new": 0}
    # 每次定时刷新：超过约定时间未完成的待办（含下次治疗提醒）转 overdue。
    try:
        stats["tasks_overdue"] = store.mark_overdue_tasks()
    except Exception as exc:  # noqa: BLE001 - 到期标记失败不影响医嘱抓取结果
        logger.warning(
            "待办到期标记失败（rehab.record.sync_job.sync_from_his）异常=%s: %s",
            type(exc).__name__, exc,
        )
    return stats


def main(mode: str = "his", source: str = "") -> dict[str, Any]:
    """cron 主入口；只允许 his 模式，不再支持 CSV/手工喂数。"""
    configure_logging()
    configure_database()
    try:
        if str(mode or "his").strip().lower() != "his":
            raise ValueError("医嘱同步只能从 HIS 抓取（mode=his）")
        if source:
            raise ValueError("不再支持本地文件导入，请通过定时同步从 HIS 抓取")
        return sync_from_his()
    finally:
        shutdown_database()


if __name__ == "__main__":
    try:
        main(mode=sys.argv[1] if len(sys.argv) > 1 else "his")
    except Exception as exc:  # noqa: BLE001 - cron 日志留真实原因后以非零码退出
        logger.error(
            "医嘱定时同步失败（rehab.record.sync_job.main）异常=%s: %s",
            type(exc).__name__, exc, exc_info=True,
        )
        raise
