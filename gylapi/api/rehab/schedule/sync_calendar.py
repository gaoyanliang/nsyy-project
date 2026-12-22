"""国务院节假日数据同步工具（数据源：NateScarlet/holiday-cn）。

holiday-cn 由 GitHub Actions 每日抓取国务院公告，数据有变化自动发版，覆盖
2007 年起全部年份；本工具把它的年度 JSON 转换成 rehab 域 calendar_data.py
的常量格式（放假区间 + 调休补班日），供排班算法使用。

设计原则（与 rehab 域运行时约束一致）：
- 运行时零网络依赖：本脚本只做「离线更新常量文件」，不在服务进程里联网；
  医院内网机器可用 --file 读取摆渡进来的 JSON，同样能同步。
- 数据不可变：写回的是模块级不可变常量源码，改完需重启服务才生效（与静态
  HTML 缓存一致），不会在运行时被请求修改。
- 默认演练：不写任何文件；必须显式 --write 才写回，且写前自动备份原文件。
- 失败即报错：数据缺失/校验不过直接抛错，不用空数据覆盖已有常量。

用法：
    # 有外网的运维机：拉取指定年份（可多年）
    python -m gylapi.api.rehab.schedule.sync_calendar --fetch --years 2027
    # 内网机器：读取摆渡进来的 holiday-cn JSON（单文件/多文件/目录）
    python -m gylapi.api.rehab.schedule.sync_calendar --file /data/2027.json
    python -m gylapi.api.rehab.schedule.sync_calendar --file-dir /data/holiday-cn
    # 确认演练输出无误后写回常量文件
    python -m gylapi.api.rehab.schedule.sync_calendar --fetch --years 2027 --write

数据源与格式约定：
    https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{年}.json
    days[].isOffDay=true  -> 放假日（含落在其中的周末），连续同节日名合并成区间
    days[].isOffDay=false -> 调休补班日
    holiday-cn 的年份按国务院文件标题年份划分，12 月日期可能归入下一年文件；
    本工具按日期实际年份重新归属，因此会同时读取目标年的前后各一年。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

RAW_URL = (
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json"
)
_CALENDAR_FILE = Path(__file__).with_name("calendar_data.py")
_BACKUP_DIR = Path(__file__).resolve().parents[4] / ".workbuddy" / "backup" / "calendar"


class SyncError(RuntimeError):
    """节假日同步失败（抓取、解析或校验不通过）。"""


def _fetch_year(year: int, url_template: str = RAW_URL, timeout: int = 20) -> dict[str, Any]:
    url = url_template.format(year=year)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read()
    except Exception as exc:  # noqa: BLE001 - 网络错误统一转成同步错误
        raise SyncError(f"拉取 {url} 失败: {exc}") from exc
    return _parse_json(raw, source=url)


def _parse_json(raw: bytes | str, source: str = "") -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise SyncError(f"解析 {source or 'JSON'} 失败: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("days"), list):
        raise SyncError(f"{source or 'JSON'} 结构不对：缺少 days 数组")
    return data


def _load_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise SyncError(f"文件不存在: {path}")
    try:
        return _parse_json(path.read_text(encoding="utf-8"), source=str(path))
    except OSError as exc:
        raise SyncError(f"读取 {path} 失败: {exc}") from exc


def _collect(raw_by_year: dict[int, dict[str, Any]], target_year: int) -> dict[str, Any]:
    """按日期实际年份归集目标年的放假区间与补班日。

    holiday-cn 的年份按文件标题划分，12 月日期可能记在下一年文件里；这里把
    前后各一年的 days 都摊开，按 date 的实际年份筛选，避免跨年漏配。
    """
    off_by_name: dict[str, set[date]] = defaultdict(set)
    makeup: set[date] = set()
    papers: list[str] = []
    for y in sorted(raw_by_year):
        for paper in raw_by_year[y].get("papers") or []:
            if paper not in papers:
                papers.append(paper)
        for row in raw_by_year[y]["days"]:
            try:
                day = date.fromisoformat(str(row["date"])[:10])
            except (KeyError, ValueError) as exc:
                raise SyncError(f"日期格式错误: {row!r}") from exc
            if day.year != target_year:
                continue
            if row.get("isOffDay") is True:
                off_by_name[str(row.get("name") or "节假日")].add(day)
            elif row.get("isOffDay") is False:
                makeup.add(day)

    ranges = []
    for name, days in off_by_name.items():
        ordered = sorted(days)
        seg_start = seg_end = ordered[0]
        for cur in ordered[1:]:
            if cur == seg_end + timedelta(days=1):
                seg_end = cur
            else:
                ranges.append((name, seg_start.isoformat(), seg_end.isoformat()))
                seg_start = seg_end = cur
        ranges.append((name, seg_start.isoformat(), seg_end.isoformat()))
    ranges.sort(key=lambda r: r[1])
    return {"year": target_year, "ranges": tuple(ranges),
            "makeup": tuple(sorted(d.isoformat() for d in makeup)),
            "papers": tuple(papers)}


def validate(year_data: dict[str, Any], *, strict: bool = True) -> list[str]:
    """校验单年数据，返回警告列表；严重问题在 strict 时抛错。"""
    warnings: list[str] = []
    year = int(year_data["year"])
    ranges = year_data["ranges"]
    makeup = {date.fromisoformat(d) for d in year_data["makeup"]}
    # 有的年份国庆+中秋合并（如 2025 只有 6 个区间），故下限设 6。
    if len(ranges) < 6:
        msg = f"{year} 年只有 {len(ranges)} 个放假区间（正常应 >=6），可能数据未公布"
        if strict:
            raise SyncError(msg)
        warnings.append(msg)
    names = {name for name, _, _ in ranges}
    for must in ("元旦", "春节", "劳动节", "国庆节"):
        if not any(must in n for n in names):
            msg = f"{year} 年缺少「{must}」放假区间，可能数据不完整"
            if strict:
                raise SyncError(msg)
            warnings.append(msg)

    off_days: set[date] = set()
    for name, start_text, end_text in ranges:
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
        if start > end:
            raise SyncError(f"{year} 年区间起止颠倒: {name} {start_text}~{end_text}")
        if start.year != year or end.year != year:
            raise SyncError(f"{year} 年区间跨年: {name} {start_text}~{end_text}")
        span = {start + timedelta(days=i) for i in range((end - start).days + 1)}
        overlap = off_days & span
        if overlap:
            raise SyncError(f"{year} 年放假区间重叠: {sorted(overlap)} ({name})")
        off_days |= span

    bad_makeup = sorted(makeup & off_days)
    if bad_makeup:
        raise SyncError(f"{year} 年补班日落在放假日内: {bad_makeup}")
    return warnings


def _existing_years(current: str) -> dict[int, dict[str, Any]]:
    """从现有源码解析出所有年份的数据，作为未同步年份的保留基线。"""
    ns: dict[str, Any] = {}
    # 只执行常量定义两行（到第二个 }) 为止），不导入模块、不触发副作用。
    m = re.search(r"\A(?:.*?\n)*?_HOLIDAY_RANGES:.*?^\}\)\n\n_MAKEUP_WORKDAYS:.*?^\}\)",
                  current, re.S | re.M)
    if not m:
        raise SyncError("calendar_data.py 结构不符合预期，无法解析现有常量")
    try:
        exec(m.group(0), ns)  # noqa: S102 - 仅执行本仓库受控的常量字面量
    except Exception as exc:  # noqa: BLE001
        raise SyncError(f"解析现有常量失败: {exc}") from exc
    ranges = ns.get("_HOLIDAY_RANGES") or {}
    makeup = ns.get("_MAKEUP_WORKDAYS") or {}
    result: dict[int, dict[str, Any]] = {}
    for year in set(ranges) | set(makeup):
        rs = tuple((name, s, e) for name, s, e in (ranges.get(year) or ()))
        mk = tuple(sorted(str(d) for d in (makeup.get(year) or ())))
        result[int(year)] = {"year": int(year), "ranges": rs, "makeup": mk, "papers": ()}
    return result


def render_block(years_data: dict[int, dict[str, Any]]) -> str:
    """生成两个常量块的源码文本（保持 calendar_data.py 现有风格）。"""
    lines = ["_HOLIDAY_RANGES: MappingProxyType[int, tuple[tuple[str, str, str], ...]] = MappingProxyType({"]
    for year in sorted(years_data):
        lines.append(f"    {year}: (")
        for name, start, end in years_data[year]["ranges"]:
            lines.append(f'        ("{name}", "{start}", "{end}"),')
        lines.append("    ),")
    lines.append("})")
    lines.append("")
    lines.append("_MAKEUP_WORKDAYS: MappingProxyType[int, tuple[str, ...]] = MappingProxyType({")
    for year in sorted(years_data):
        makeup = years_data[year]["makeup"]
        if makeup:
            lines.append(f"    {year}: (")
            for d in makeup:
                lines.append(f'        "{d}",')
            lines.append("    ),")
    lines.append("})")
    return "\n".join(lines)


def build_new_source(current: str, years_data: dict[int, dict[str, Any]]) -> str:
    """把新常量块替换进 calendar_data.py 源码，保留函数与其余结构。

    只覆盖本次同步的年份，其余年份沿用现有常量，避免部分同步误删历史数据。
    """
    merged = _existing_years(current)
    merged.update(years_data)  # 目标年份用新数据覆盖
    block = render_block(merged)
    pattern = re.compile(
        r"_HOLIDAY_RANGES:.*?^\}\)"          # 第一个常量块（到顶格的 }) 结束
        r"\n\n"
        r"_MAKEUP_WORKDAYS:.*?^\}\)",        # 第二个常量块
        re.S | re.M,
    )
    if not pattern.search(current):
        raise SyncError("calendar_data.py 结构不符合预期，找不到常量块，拒绝写入")
    return pattern.sub(block, current, count=1)


def _source_years(years: list[int]) -> list[int]:
    """目标年 + 前后各一年（应对 12 月日期归入下一年文件的情况）。"""
    result: set[int] = set()
    for y in years:
        result.update((y - 1, y, y + 1))
    return sorted(result)


def run(
    years: list[int],
    *,
    fetch: bool,
    url_template: str,
    files: list[Path],
    file_dir: Path | None,
    write: bool,
    strict: bool,
) -> dict[str, Any]:
    if not years:
        raise SyncError("请用 --years 指定至少一个年份")
    source_years = _source_years(years)

    raw_by_year: dict[int, dict[str, Any]] = {}
    if fetch:
        for y in source_years:
            try:
                raw_by_year[y] = _fetch_year(y, url_template)
            except SyncError as exc:
                # 前后兜底年份拉取失败可降级：目标年数据本身通常完整
                if y in years:
                    raise
                print(f"[warn] 兜底年份 {y} 拉取失败（已忽略）: {exc}", file=sys.stderr)
    for path in files:
        data = _load_json_file(path)
        y = int(data.get("year") or 0)
        if not y:
            raise SyncError(f"{path} 缺少 year 字段")
        raw_by_year[y] = data
    if file_dir is not None:
        if not file_dir.is_dir():
            raise SyncError(f"目录不存在: {file_dir}")
        for path in sorted(file_dir.glob("*.json")):
            data = _load_json_file(path)
            y = int(data.get("year") or 0)
            if y:
                raw_by_year[y] = data
    if not raw_by_year:
        raise SyncError("没有任何数据源，请用 --fetch 或 --file/--file-dir")

    years_data: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    for y in years:
        if y not in raw_by_year:
            raise SyncError(f"目标年 {y} 数据缺失")
        years_data[y] = _collect(raw_by_year, y)
        warnings.extend(validate(years_data[y], strict=strict))

    current = _CALENDAR_FILE.read_text(encoding="utf-8")
    new_source = build_new_source(current, years_data)

    result: dict[str, Any] = {
        "years": years,
        "warnings": warnings,
        "changed": new_source != current,
        "written": False,
        "backup": "",
    }
    if not result["changed"]:
        print("数据与现有常量一致，无需更新。")
        return result

    if not write:
        print("=== 演练模式（未写回，加 --write 生效）===")
        for y in years:
            d = years_data[y]
            print(f"\n{y} 年放假区间 {len(d['ranges'])} 个 / 补班日 {len(d['makeup'])} 个：")
            for name, start, end in d["ranges"]:
                print(f"  {name}: {start} ~ {end}")
            print(f"  补班: {', '.join(d['makeup']) or '无'}")
        return result

    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = _BACKUP_DIR / f"calendar_data.py.bak"
    backup.write_text(current, encoding="utf-8")
    _CALENDAR_FILE.write_text(new_source, encoding="utf-8")
    result["written"] = True
    result["backup"] = str(backup)
    print(f"已写回 {_CALENDAR_FILE}（备份: {backup}）。重启服务后生效。")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步国务院节假日数据到 calendar_data.py")
    parser.add_argument("--years", default="", help="目标年份，逗号分隔，如 2027 或 2026,2027")
    parser.add_argument("--fetch", action="store_true", help="从 holiday-cn 联网拉取")
    parser.add_argument("--url", default=RAW_URL, help=f"JSON 地址模板（默认 {RAW_URL}）")
    parser.add_argument("--file", action="append", default=[], help="本地 holiday-cn JSON 文件，可重复")
    parser.add_argument("--file-dir", default="", help="本地 JSON 目录（读取其中全部 *.json）")
    parser.add_argument("--write", action="store_true", help="写回 calendar_data.py（默认演练）")
    parser.add_argument("--no-strict", action="store_true", help="假期数量不足时只告警不报错")
    args = parser.parse_args(argv)

    years = [int(x) for x in args.years.split(",") if x.strip()]
    try:
        run(
            years,
            fetch=args.fetch,
            url_template=args.url,
            files=[Path(p) for p in args.file],
            file_dir=Path(args.file_dir) if args.file_dir else None,
            write=args.write,
            strict=not args.no_strict,
        )
    except SyncError as exc:
        print(f"同步失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
