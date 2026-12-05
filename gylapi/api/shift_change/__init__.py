"""shift_change（交接班）域。

- ``server.py`` / ``task.py`` 使用 ``gylapi.core.db.db`` 全局单例；
- 通用工具（HIS PG / 签名客户端等）在 ``gylapi.common``，配置与 Redis 适配在
  ``gylapi.core``；cron 入口自行初始化/关闭 DB 连接池；
- ``router.py`` 注册全部 17 个接口（含签名与调度任务）。
"""
