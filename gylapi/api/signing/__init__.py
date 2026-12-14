"""内联签名服务（替代独立部署的 192.168.3.45:8087）。

从 ``main_yc.py`` / ``sign.py`` 迁移全部签名相关能力，按新架构约束重写：

- 无 Flask 依赖；路由层为 FastAPI ``APIRouter``，业务层为纯函数。
- 所有地址、凭据、回调外置到 ``GYL_SIGNING_*`` 配置，源码不含密钥。
- ``flask_cache``（进程内缓存）改 Redis，多 worker 共享、带 TTL 自动过期。
- 外部调用统一超时 + SSL 校验开关（老实现 ``verify=False`` 默认关闭校验）。
- 失败抛 :class:`SigningError`，不返回字符串伪装成功（老实现用返回类型判断成败）。
- 保留老服务响应契约 ``{'code': ..., 'data'|'res': ...}``，供存量调用方无缝切换。

不迁移：``/updater``（客户端升级包分发）、``/receive``、``/receiver``（PDF 纯接收）。
"""
