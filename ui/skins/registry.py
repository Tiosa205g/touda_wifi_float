"""皮肤注册与发现中心：管理内置皮肤与本地自定义图片皮肤"""

from pathlib import Path
from typing import Iterable, Optional
import tomllib

from src.logging_config import logger
from .aurora_skin import AuroraSkin
from .base import BaseFloatSkin
from .crystal_skin import CrystalSkin
from .custom_skin import CustomImageSkin
from .naiwa_skin import NaiwaSkin

DEFAULT_SKIN_ID = "crystal"
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


class SkinRegistry:
    """悬浮球皮肤注册表（单例式全局注册，支持运行时扫描自定义皮肤）"""

    def __init__(self):
        self._builtin: dict[str, BaseFloatSkin] = {}
        self._custom: dict[str, BaseFloatSkin] = {}
        self._last_scan_sig: Optional[tuple] = None
        self._register_builtins()
        self.reload_custom_skins()

    def _register_builtins(self):
        for skin in (CrystalSkin(), NaiwaSkin(), AuroraSkin()):
            self._builtin[skin.metadata.id] = skin

    def register(self, skin: BaseFloatSkin):
        """注册内置或扩展皮肤实例"""
        self._builtin[skin.metadata.id] = skin

    def _default_custom_dirs(self) -> list[Path]:
        cwd = Path.cwd()
        return [cwd / "res" / "skins", cwd / "config" / "skins"]

    @staticmethod
    def _compute_dirs_signature(dirs: list[Path]) -> tuple:
        """计算皮肤目录轻量级 mtime 签名，用于无变动时跳过磁盘扫描与缓存清理"""
        sig = []
        for root in dirs:
            try:
                st = root.stat()
            except OSError:
                sig.append((str(root), False, 0, ()))
                continue
            if not root.is_dir():
                sig.append((str(root), False, 0, ()))
                continue
            items = []
            try:
                for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    try:
                        est = entry.stat()
                        meta_mtime = 0
                        if entry.is_dir():
                            meta_f = entry / "skin.toml"
                            if meta_f.is_file():
                                meta_mtime = meta_f.stat().st_mtime_ns
                        items.append((entry.name, est.st_mtime_ns, meta_mtime))
                    except OSError:
                        continue
            except OSError:
                pass
            sig.append((str(root), True, st.st_mtime_ns, tuple(items)))
        return tuple(sig)

    def reload_custom_skins_if_changed(self, search_dirs: Optional[Iterable[Path | str]] = None) -> bool:
        """仅当皮肤目录 mtime 发生变化时重新扫描，避免高频右键清空纹理缓存"""
        dirs = [Path(d) for d in search_dirs] if search_dirs is not None else self._default_custom_dirs()
        sig = self._compute_dirs_signature(dirs)
        if sig == self._last_scan_sig:
            return False
        self.reload_custom_skins(dirs)
        return True

    def reload_custom_skins(self, search_dirs: Optional[Iterable[Path | str]] = None):
        """扫描本地皮肤目录加载自定义图片皮肤（尽量复用未修改图片的已缓存实例）"""
        prev_custom = dict(self._custom)
        self._custom.clear()
        dirs = [Path(d) for d in search_dirs] if search_dirs is not None else self._default_custom_dirs()
        self._last_scan_sig = self._compute_dirs_signature(dirs)

        for root in dirs:
            if not root.is_dir():
                continue
            try:
                entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue

            for entry in entries:
                if entry.is_file() and entry.suffix.lower() in _IMAGE_EXTS:
                    sid = f"custom:{entry.stem}"
                    self._register_custom_image(sid, entry.stem, str(entry), "", prev_custom)
                elif entry.is_dir():
                    self._load_dir_skin(entry, prev_custom)

    def _register_custom_image(
        self,
        sid: str,
        name: str,
        image_path: str,
        desc: str,
        prev_custom: dict[str, BaseFloatSkin],
    ):
        old = prev_custom.get(sid)
        if isinstance(old, CustomImageSkin) and old._image_path == image_path:
            try:
                cur_mtime = Path(image_path).stat().st_mtime_ns
            except OSError:
                cur_mtime = 0
            if cur_mtime == getattr(old, "_image_mtime", -1) and old.metadata.name == name:
                self._custom[sid] = old
                return
        self._custom[sid] = CustomImageSkin(sid, name, image_path, desc)

    def _load_dir_skin(self, folder: Path, prev_custom: Optional[dict[str, BaseFloatSkin]] = None):
        meta_file = folder / "skin.toml"
        name = folder.name
        desc = ""
        img_path: Optional[Path] = None

        if meta_file.is_file():
            try:
                data = tomllib.loads(meta_file.read_text(encoding="utf-8"))
                name = str(data.get("name") or name)
                desc = str(data.get("description") or "")
                img_rel = data.get("image")
                if img_rel:
                    candidate = folder / str(img_rel)
                    if candidate.is_file():
                        img_path = candidate
            except Exception as e:
                logger.warning(f"读取自定义皮肤配置失败 ({meta_file}): {e}")

        if img_path is None:
            for preferred in ("avatar", "cover", "skin", folder.name):
                for ext in _IMAGE_EXTS:
                    p = folder / f"{preferred}{ext}"
                    if p.is_file():
                        img_path = p
                        break
                if img_path is not None:
                    break

        if img_path is None:
            for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
                if p.is_file() and p.suffix.lower() in _IMAGE_EXTS:
                    img_path = p
                    break

        if img_path is not None:
            sid = f"custom:{folder.name}"
            self._register_custom_image(sid, name, str(img_path), desc, prev_custom or {})

    def list_skins(self) -> list[BaseFloatSkin]:
        """返回全部可用皮肤（内置优先，随后按顺序排列自定义皮肤）"""
        return list(self._builtin.values()) + list(self._custom.values())

    def get(self, skin_id: Optional[str]) -> BaseFloatSkin:
        """按 id 获取皮肤实例，未命中时安全回退到默认皮肤"""
        if skin_id:
            if skin_id in self._builtin:
                return self._builtin[skin_id]
            if skin_id in self._custom:
                return self._custom[skin_id]
        return self._builtin[DEFAULT_SKIN_ID]

    def release_unused_resources(self, active_skin_ids: Iterable[str]) -> int:
        """释放除 active_skin_ids 之外所有皮肤的解码帧/位图缓存，返回处理的皮肤数量"""
        keep = {str(s) for s in (active_skin_ids or ()) if s}
        released = 0
        for sid, skin in (*self._builtin.items(), *self._custom.items()):
            if sid in keep:
                continue
            fn = getattr(skin, "release_resources", None)
            if callable(fn):
                try:
                    fn()
                    released += 1
                except Exception:
                    pass
        return released


_registry = SkinRegistry()


def get_registry() -> SkinRegistry:
    return _registry


def list_skins() -> list[BaseFloatSkin]:
    return _registry.list_skins()


def get_skin(skin_id: Optional[str]) -> BaseFloatSkin:
    return _registry.get(skin_id)


def reload_custom_skins(search_dirs: Optional[Iterable[Path | str]] = None):
    _registry.reload_custom_skins(search_dirs)


def reload_custom_skins_if_changed(search_dirs: Optional[Iterable[Path | str]] = None) -> bool:
    return _registry.reload_custom_skins_if_changed(search_dirs)


def release_unused_skin_resources(active_skin_ids: Iterable[str]) -> int:
    return _registry.release_unused_resources(active_skin_ids)
