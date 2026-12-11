"""危急值时间轴修正工具。

第三方 ALERTDT 偶尔比本地接收时间超前，本地后续生成的时间点需要顺延到同一时间轴。
偏移通过 cv_info.received_dt 与 alertdt 现算，不再维护额外状态列；模块级不保存可变状态。
"""
import concurrent.futures
import logging
from datetime import datetime, timedelta

from gylmodules.critical_value import cv_config

logger = logging.getLogger(__name__)

# 进程级资源，仅用于推送提醒，不承载业务状态
_NOTIFY_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="cv-skew")

_DT_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
)


def parse_dt(value):
    """把 datetime / 常见字符串时间统一转成秒级精度的 naive datetime。解析失败返回 None。"""
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(microsecond=0)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(microsecond=0)
    except ValueError:
        logger.warning("危急值时间解析失败: %r", value)
        return None


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def raw_delta(record):
    """alertdt - received_dt，单位秒；正数表示第三方超前。无法计算返回 None。"""
    if not isinstance(record, dict):
        return None
    alert_dt = parse_dt(record.get('alertdt'))
    received_dt = parse_dt(record.get('received_dt'))
    if alert_dt is None or received_dt is None:
        return None
    return int((alert_dt - received_dt).total_seconds())


def shift_seconds(record):
    """实际用于顺延的秒数：只在第三方超前时生效，且不超过配置上限。"""
    if not cv_config.CV_TIME_SKEW_FIX_ENABLED:
        return 0
    delta = raw_delta(record)
    if delta is None or delta <= 0:
        return 0
    return min(delta, cv_config.CV_TIME_SKEW_MAX_SECONDS)


def virtual_now(record, now=None):
    """按危急值记录的时间轴返回虚拟当前时间。"""
    base = now if isinstance(now, datetime) else datetime.now()
    return base + timedelta(seconds=shift_seconds(record))


def clamp_to_record_start(record, dt):
    """兜底生成的时间不得早于记录时间轴起点（time 优先，回落 received_dt）。

    doctor_handle_cv 在医生未单独确认接收时会按“处理时间 - 10 秒”补一个接收时间；
    极端情况下该兜底值可能早于危急值创建时间，需夹到起点上。
    """
    if not isinstance(dt, datetime) or not isinstance(record, dict):
        return dt
    start = parse_dt(record.get('time')) or parse_dt(record.get('received_dt'))
    return max(dt, start) if start else dt


def compute_shift(alert_dt, received_dt):
    """创建阶段用：返回 (raw_delta, 实际顺延秒数)。"""
    if alert_dt is None or received_dt is None:
        return None, 0
    delta = int((alert_dt - received_dt).total_seconds())
    if not cv_config.CV_TIME_SKEW_FIX_ENABLED or delta <= 0:
        return delta, 0
    return delta, min(delta, cv_config.CV_TIME_SKEW_MAX_SECONDS)


def notify_skew(cv_id, cv_source, alert_dt, received_dt, delta, patient_name=''):
    """超过阈值推送微信提醒，按 cv_id + cv_source 在 Redis 中去重。异常不影响主流程。"""
    if not cv_config.CV_TIME_SKEW_FIX_ENABLED:
        return
    if delta is None or abs(delta) <= cv_config.CV_TIME_SKEW_WX_SECONDS:
        return

    key = cv_config.CV_TIME_SKEW_NOTICE_REDIS_KEY.format(f"{cv_id}_{cv_source}")
    should_send = True
    try:
        import redis
        from gylmodules import global_config
        client = redis.Redis(host=global_config.REDIS_HOST, port=global_config.REDIS_PORT,
                             db=global_config.REDIS_DB, decode_responses=True, protocol=2)
        should_send = bool(client.set(key, '1', nx=True, ex=86400))
    except Exception as exc:
        logger.warning("危急值时间偏差提醒去重失败，仍尝试推送: %s", exc)

    if not should_send:
        return

    direction = "第三方超前" if delta > 0 else "第三方滞后"
    capped = ""
    if delta > cv_config.CV_TIME_SKEW_MAX_SECONDS:
        capped = f"（顺延按上限 {cv_config.CV_TIME_SKEW_MAX_SECONDS} 秒）"
    elif delta > 0:
        capped = "（已顺延本地时间轴）"
    else:
        capped = "（未顺延）"

    msg = (f"[危急值时间异常] cv_id={cv_id} source={cv_source} 患者={patient_name or '未知'} "
           f"alertdt={fmt(alert_dt)} 本地接收={fmt(received_dt)} 偏移={delta:+d}秒 "
           f"{direction} {capped}")

    _NOTIFY_EXECUTOR.submit(_send_wx, msg)


def _send_wx(msg):
    try:
        from gylmodules import global_tools
        global_tools.send_to_wx(msg)
    except Exception as exc:
        logger.error("危急值时间偏差微信提醒失败: %s", exc)
