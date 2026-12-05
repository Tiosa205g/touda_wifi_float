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

    def reload_custom_skins(self, search_dirs: Optional[Iterable[Path | str]] = None):
        """扫描本地皮肤目录加载自定义图片皮肤"""
        self._custom.clear()
        dirs = [Path(d) for d in search_dirs] if search_dirs is not None else self._default_custom_dirs()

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
                    self._custom[sid] = CustomImageSkin(sid, entry.stem, str(entry))
                elif entry.is_dir():
                    self._load_dir_skin(entry)

    def _load_dir_skin(self, folder: Path):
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
            self._custom[sid] = CustomImageSkin(sid, name, str(img_path), desc)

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


_registry = SkinRegistry()


def get_registry() -> SkinRegistry:
    return _registry


def list_skins() -> list[BaseFloatSkin]:
    return _registry.list_skins()


def get_skin(skin_id: Optional[str]) -> BaseFloatSkin:
    return _registry.get(skin_id)


def reload_custom_skins(search_dirs: Optional[Iterable[Path | str]] = None):
    _registry.reload_custom_skins(search_dirs)
