"""GYL 系统独立 FastAPI 服务包。

边界：本包只服务原 ``main.py`` / ``gylmodules`` 的迁移，
不导入、不复用、不修改 ``main_mz.py`` 及其相关系统。
"""

__version__ = "0.0.1-stage0"

# 统一配置文件（config/gyl.env.<env>，由 config/gyl.env.active 的 GYL_ENV 选中）必须最早注入 os.environ：所有 os.getenv 与
# pydantic-settings 读取点（flag / security / logging / health / dr / DB 等）
# 都在本包后续模块导入时执行，注入晚于它们就会读到隐式默认值。
# 环境变量优先，不覆盖部署侧/测试已设置的值。
from .core.env_file import load_config as _load_config  # noqa: E402

_load_config()
