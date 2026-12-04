# Desc: 配置文件解析模块
import os
import tempfile
import threading
import tomlkit
from tomlkit.exceptions import NonExistentKey


class CfgParse:
    # 类级缓存与可重入锁：保护同路径共享缓存与磁盘读写，避免跨线程竞态
    _cache = {}
    _MAX_CACHE = 32  # 最多缓存 32 个文件，防止插件/临时路径无限增长
    _lock = threading.RLock()

    def __init__(self, path: str):
        # 规范化绝对路径；Windows 路径大小写不敏感，缓存键使用 normcase 统一命中
        self.path = os.path.abspath(path)
        self._cache_key = os.path.normcase(self.path)
        self._ensure_cache()

    def _ensure_cache(self):
        """缓存未命中时从磁盘加载，超出上限时淘汰缓存"""
        with self._lock:
            if self._cache_key not in self._cache:
                # 淘汰机制：超出上限时清空缓存（安全简单，config 文件数量通常 < 10）
                if len(self._cache) >= self._MAX_CACHE:
                    self._cache.clear()
                with open(self.path, 'r', encoding='utf-8') as f:
                    self._cache[self._cache_key] = tomlkit.load(f)

    def _atomic_write_text(self, content: str):
        """原子写入配置文件：同目录写临时文件后 os.replace，避免崩溃导致文件截断损坏"""
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".cfg_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    @classmethod
    def clear_cache(cls):
        """清空所有缓存（在程序退出或测试时调用）"""
        with cls._lock:
            cls._cache.clear()

    @classmethod
    def invalidate(cls, path: str):
        """移除指定文件的缓存条目（例如删除账号文件后调用）"""
        key = os.path.normcase(os.path.abspath(path))
        with cls._lock:
            cls._cache.pop(key, None)

    def reload(self):
        """强制从磁盘重载并更新缓存"""
        with self._lock:
            with open(self.path, 'r', encoding='utf-8') as f:
                self._cache[self._cache_key] = tomlkit.load(f)

    def get_all(self):
        """获取所有配置项的独立副本（避免调用方原地修改污染内存缓存）"""
        with self._lock:
            self._ensure_cache()
            return tomlkit.parse(tomlkit.dumps(self._cache[self._cache_key]))

    def set_all(self, cfg):
        """写入全部配置项，同步更新缓存"""
        with self._lock:
            content = tomlkit.dumps(cfg)
            self._atomic_write_text(content)
            self._cache[self._cache_key] = tomlkit.parse(content)

    def get(self, section: str, option: str, default=None):
        """
        Args:
            section : 配置文件的节名
            option  : 配置文件的项名
            default : 默认值
        """
        with self._lock:
            self._ensure_cache()
            try:
                return self._cache[self._cache_key][section][option]
            except (NonExistentKey, KeyError):
                return default

    def write(self, section: str, option: str, value, reload_first: bool = True):
        """写入单个配置项

        Args:
            section: 配置文件的节名
            option: 配置文件的项名
            value: 要写入的值
            reload_first: 写入前是否从磁盘重载（默认 True 以防外部修改冲突）。
                          纯写入高频场景（如保存窗口坐标）可设为 False 以减少 I/O。
        """
        with self._lock:
            if reload_first:
                self.reload()
            else:
                self._ensure_cache()
            doc = self._cache[self._cache_key]
            if section not in doc:
                doc[section] = {option: value}
            else:
                doc[section][option] = value
            self._atomic_write_text(tomlkit.dumps(doc))
