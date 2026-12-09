"""pre_hospital_system（院前急救）域配置与常量。

对应老 ``gylmodules/pre_hospital_system`` 中的硬编码名单：
- ``phs_server.py:18`` 的登记操作人白名单；
- ``phs_server.py:174-216`` 的医生/护士/司机/调度人员工作量统计名单；
- ``phs_config.py:2`` 的车牌列表。

这些是业务规则而非凭据，外置为**不可变**常量，避免多 worker 下各持一份
可变副本；统计时按需在函数内新建 dict，顺序与老实现保持一致。
"""

from __future__ import annotations

# 急救登记仅允许调度人员操作（旧 patient_registration 内联判断）。
REGISTRATION_OPERATORS: frozenset[str] = frozenset({
    "admin", "屈元韦", "孙瑞莲", "张晓丽", "张璐",
})

# query_patient_list 统计工作量的人员名单（顺序即旧响应中 dict 的键顺序）。
DOCTOR_NAMES: tuple[str, ...] = (
    "连明明", "王朋", "赵运海", "赵森", "姚毅君", "庄中宛", "易绍磊", "胡梦丽",
)
NURSE_NAMES: tuple[str, ...] = (
    "朱澳", "王鹏耀", "刘霖朋", "华端阳", "王梦芳", "王丽", "付贵资",
    "王文森", "王建华", "常爽", "赵杰", "王玉坡", "王莹",
)
DRIVER_NAMES: tuple[str, ...] = (
    "王龙", "王华南", "宋迪", "刘彦辉", "夏勇", "刘帆", "闫江",
)
DISPATCH_NAMES: tuple[str, ...] = (
    "屈元韦", "孙瑞莲", "张晓丽", "张璐",
)

# 急救车辆车牌白名单（旧 phs_config.car_no_list）。
CAR_NO_LIST: tuple[str, ...] = (
    "豫RAD120", "豫R7Y120", "豫RJw120", "豫RHw120", "豫RDS6005", "豫RINE20",
)
