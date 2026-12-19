# Desc: 配置文件解析模块
import os
import tempfile
import threading
import time
import tomlkit
from tomlkit.exceptions import NonExistentKey


class CfgParse:
    # 类级缓存与分级锁：
    # - _meta_lock（别名 _lock）：仅保护内存缓存与修订号，严禁在持锁期间做磁盘 I/O / fsync；
    # - _file_locks：按文件维度的 I/O 锁，写/刷盘某个文件不会阻塞其它文件的读写。
    _cache = {}
    _revs = {}
    _global_rev = 0
    _MAX_CACHE = 32  # 最多缓存 32 个文件，防止插件/临时路径无限增长
    _meta_lock = threading.RLock()
    _lock = _meta_lock
    _file_locks: dict[str, threading.RLock] = {}

    def __init__(self, path: str):
        # 规范化绝对路径；Windows 路径大小写不敏感，缓存键使用 normcase 统一命中
        self.path = os.path.abspath(path)
        self._cache_key = os.path.normcase(self.path)
        self._ensure_cache()

    @classmethod
    def _get_file_lock(cls, key: str) -> threading.RLock:
        with cls._meta_lock:
            fl = cls._file_locks.get(key)
            if fl is None:
                fl = threading.RLock()
                cls._file_locks[key] = fl
            return fl

    @classmethod
    def _bump_rev(cls, key: str | None = None) -> int:
        cls._global_rev += 1
        if key is not None:
            cls._revs[key] = cls._global_rev
        return cls._global_rev

    def _load_doc_from_disk(self):
        with open(self.path, 'r', encoding='utf-8') as f:
            return tomlkit.load(f)

    def _store_cache(self, doc):
        with self._meta_lock:
            if self._cache_key not in self._cache and len(self._cache) >= self._MAX_CACHE:
                self._cache.clear()
                self._revs.clear()
            self._cache[self._cache_key] = doc
            self._bump_rev(self._cache_key)

    def _ensure_cache(self):
        """缓存未命中时从磁盘加载（不持有 _meta_lock 做磁盘 I/O）"""
        with self._meta_lock:
            if self._cache_key in self._cache:
                return
        with self._get_file_lock(self._cache_key):
            with self._meta_lock:
                if self._cache_key in self._cache:
                    return
            doc = self._load_doc_from_disk()
            self._store_cache(doc)

    def _atomic_write_text(self, content: str, fsync: bool = True):
        """原子写入配置文件：同目录写临时文件后 os.replace，避免崩溃导致文件截断损坏"""
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".cfg_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(content)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            for attempt in range(4):
                try:
                    os.replace(tmp_path, self.path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.015 * (attempt + 1))
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    @classmethod
    def clear_cache(cls):
        """清空所有缓存（在程序退出或测试时调用）"""
        with cls._meta_lock:
            cls._cache.clear()
            cls._revs.clear()
            cls._bump_rev()

    @classmethod
    def invalidate(cls, path: str):
        """移除指定文件的缓存条目（例如删除账号文件后调用）"""
        key = os.path.normcase(os.path.abspath(path))
        with cls._meta_lock:
            cls._cache.pop(key, None)
            cls._revs.pop(key, None)
            cls._bump_rev()

    def get_revision(self) -> int:
        """返回当前配置文件的内存缓存修订号（O(1) 整数查询，用于轻量变更检测）"""
        with self._meta_lock:
            if self._cache_key in self._cache:
                return self._revs.get(self._cache_key, 0)
        self._ensure_cache()
        with self._meta_lock:
            return self._revs.get(self._cache_key, 0)

    def reload(self):
        """强制从磁盘重载并更新缓存"""
        with self._get_file_lock(self._cache_key):
            doc = self._load_doc_from_disk()
            self._store_cache(doc)

    def get_all(self):
        """获取所有配置项的独立副本（避免调用方原地修改污染内存缓存）"""
        with self._meta_lock:
            cached = self._cache.get(self._cache_key)
            if cached is not None:
                return tomlkit.parse(tomlkit.dumps(cached))
        self._ensure_cache()
        with self._meta_lock:
            return tomlkit.parse(tomlkit.dumps(self._cache[self._cache_key]))

    def set_all(self, cfg):
        """写入全部配置项，同步更新缓存"""
        content = tomlkit.dumps(cfg)
        doc = tomlkit.parse(content)
        with self._get_file_lock(self._cache_key):
            self._atomic_write_text(content)
            self._store_cache(doc)

    def get(self, section: str, option: str, default=None):
        """
        Args:
            section : 配置文件的节名
            option  : 配置文件的项名
            default : 默认值
        """
        with self._meta_lock:
            cached = self._cache.get(self._cache_key)
            if cached is not None:
                try:
                    return cached[section][option]
                except (NonExistentKey, KeyError):
                    return default
        self._ensure_cache()
        with self._meta_lock:
            try:
                return self._cache[self._cache_key][section][option]
            except (NonExistentKey, KeyError):
                return default

    def _clone_or_load_doc(self, reload_first: bool):
        if reload_first:
            return self._load_doc_from_disk()
        with self._meta_lock:
            cached = self._cache.get(self._cache_key)
            if cached is not None:
                return tomlkit.parse(tomlkit.dumps(cached))
        return self._load_doc_from_disk()

    def write(self, section: str, option: str, value, reload_first: bool = True, fsync: bool = True):
        """写入单个配置项

        Args:
            section: 配置文件的节名
            option: 配置文件的项名
            value: 要写入的值
            reload_first: 写入前是否从磁盘重载（默认 True 以防外部修改冲突）。
                          纯写入高频场景（如保存窗口坐标）可设为 False 以减少 I/O。
            fsync: 是否强制刷盘（默认 True；高频 UI 坐标保存可设为 False 以降低主线程抖动）。
        """
        with self._get_file_lock(self._cache_key):
            doc = self._clone_or_load_doc(reload_first)
            if section not in doc:
                doc[section] = {option: value}
            else:
                doc[section][option] = value
            self._atomic_write_text(tomlkit.dumps(doc), fsync=fsync)
            self._store_cache(doc)

    def write_many(self, updates: dict[str, dict], reload_first: bool = True, fsync: bool = True):
        """批量写入多个配置节/项，仅执行一次序列化与原子替换"""
        if not updates:
            return
        with self._get_file_lock(self._cache_key):
            doc = self._clone_or_load_doc(reload_first)
            for section, items in updates.items():
                if not isinstance(items, dict):
                    continue
                if section not in doc:
                    doc[section] = dict(items)
                else:
                    for option, value in items.items():
                        doc[section][option] = value
            self._atomic_write_text(tomlkit.dumps(doc), fsync=fsync)
            self._store_cache(doc)
