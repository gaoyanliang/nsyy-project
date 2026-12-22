"""国务院办公厅节假日数据（2025 / 2026 / 2027）。

数据来源：
- 2025：国务院办公厅《关于2025年部分节假日安排的通知》（2024-11-12）
  https://politics.people.com.cn/BIG5/n1/2024/1112/c1001-40359662.html
- 2026：国务院办公厅《关于2026年部分节假日安排的通知》国办发明电〔2025〕7号
  （2025-11-04）https://www.gov.cn/zhengce/content/202511/content_7047090.htm
- 2027：由 gylapi.api.rehab.schedule.sync_calendar 从 holiday-cn 同步（国务院公告），
  2026-12-19 写回；后续年度可用同工具更新，命令见 rehab/README.md。

只保存官方公布的放假区间与调休上班日；放假区间包含落在其中的周六、周日，
判定时 holiday 优先于 weekend。数据为不可变 tuple，运行期不修改。
"""

from __future__ import annotations

from datetime import date, timedelta
from types import MappingProxyType

# (节假日名称, 起始日期, 结束日期)，起止均包含。
_HOLIDAY_RANGES: MappingProxyType[int, tuple[tuple[str, str, str], ...]] = MappingProxyType({
    2025: (
        ("元旦", "2025-01-01", "2025-01-01"),
        ("春节", "2025-01-28", "2025-02-04"),
        ("清明节", "2025-04-04", "2025-04-06"),
        ("劳动节", "2025-05-01", "2025-05-05"),
        ("端午节", "2025-05-31", "2025-06-02"),
        ("国庆节、中秋节", "2025-10-01", "2025-10-08"),
    ),
    2026: (
        ("元旦", "2026-01-01", "2026-01-03"),
        ("春节", "2026-02-15", "2026-02-23"),
        ("清明节", "2026-04-04", "2026-04-06"),
        ("劳动节", "2026-05-01", "2026-05-05"),
        ("端午节", "2026-06-19", "2026-06-21"),
        ("中秋节", "2026-09-25", "2026-09-27"),
        ("国庆节", "2026-10-01", "2026-10-07"),
    ),
    2027: (
        ("元旦", "2027-01-01", "2027-01-03"),
        ("春节", "2027-02-05", "2027-02-13"),
        ("清明节", "2027-04-03", "2027-04-05"),
        ("劳动节", "2027-05-01", "2027-05-05"),
        ("端午节", "2027-06-09", "2027-06-09"),
        ("中秋节", "2027-09-15", "2027-09-15"),
        ("国庆节", "2027-10-01", "2027-10-07"),
    ),
})

_MAKEUP_WORKDAYS: MappingProxyType[int, tuple[str, ...]] = MappingProxyType({
    2025: (
        "2025-01-26",
        "2025-02-08",
        "2025-04-27",
        "2025-09-28",
        "2025-10-11",
    ),
    2026: (
        "2026-01-04",
        "2026-02-14",
        "2026-02-28",
        "2026-05-09",
        "2026-09-20",
        "2026-10-10",
    ),
    2027: (
        "2027-01-31",
        "2027-02-14",
        "2027-05-08",
        "2027-09-26",
        "2027-10-09",
    ),
})


def holiday_days(year: int) -> tuple[tuple[date, str], ...]:
    """返回该年全部放假日 (日期, 节日名称)，未收录年份返回空元组。"""
    ranges = _HOLIDAY_RANGES.get(year, ())
    result: list[tuple[date, str]] = []
    for name, start_text, end_text in ranges:
        current = date.fromisoformat(start_text)
        last = date.fromisoformat(end_text)
        while current <= last:
            result.append((current, name))
            current += timedelta(days=1)
    return tuple(result)


def makeup_workdays(year: int) -> tuple[date, ...]:
    """返回该年调休上班日，未收录年份返回空元组。"""
    return tuple(date.fromisoformat(text) for text in _MAKEUP_WORKDAYS.get(year, ()))


def holiday_map(years: tuple[int, ...]) -> MappingProxyType[date, str]:
    """按年份集合构造日期 -> 节日名称的只读映射。"""
    data: dict[date, str] = {}
    for year in years:
        for day, name in holiday_days(year):
            data[day] = name
    return MappingProxyType(data)


def makeup_set(years: tuple[int, ...]) -> frozenset[date]:
    """按年份集合构造调休上班日集合。"""
    result: set[date] = set()
    for year in years:
        result.update(makeup_workdays(year))
    return frozenset(result)
