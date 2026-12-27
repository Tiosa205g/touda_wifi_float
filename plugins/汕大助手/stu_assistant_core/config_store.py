"""汕大助手统一配置存取与旧插件配置自动迁移。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.config import CfgParse
from . import PLUGIN_CFG, PLUGIN_PATH

VALID_MODULES = ("oa", "mail", "service", "power", "jw", "mystu")
DEFAULT_MODULE = "oa"
LAST_MODULE_PREF = "last"
VALID_DEFAULT_MODULE_PREFS = (*VALID_MODULES, LAST_MODULE_PREF)


def cfg_obj(cfg_path: Path | None = None) -> CfgParse:
    path = Path(cfg_path) if cfg_path is not None else PLUGIN_CFG
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return CfgParse(str(path))


def load_cfg(cfg_path: Path | None = None) -> dict:
    try:
        return cfg_obj(cfg_path).get_all()
    except Exception:
        return {}


def save_cfg(data: dict, cfg_path: Path | None = None):
    cfg_obj(cfg_path).set_all(data)


def get_cfg(section: str, option: str, default: Any = None, cfg_path: Path | None = None):
    try:
        return cfg_obj(cfg_path).get(section, option, default)
    except Exception:
        return default


def set_cfg(section: str, option: str, value: Any, cfg_path: Path | None = None, *, fsync: bool = True):
    cfg_obj(cfg_path).write(section, option, value, reload_first=False, fsync=fsync)


def set_cfg_many(updates: dict[str, dict], cfg_path: Path | None = None, *, fsync: bool = True):
    cfg_obj(cfg_path).write_many(updates, reload_first=False, fsync=fsync)


def get_win_size(
    key: str,
    default_w: int,
    default_h: int,
    min_w: int = 460,
    min_h: int = 360,
    cfg_path: Path | None = None,
) -> tuple[int, int]:
    try:
        w = int(get_cfg("window", f"{key}_w", default_w, cfg_path=cfg_path) or default_w)
        h = int(get_cfg("window", f"{key}_h", default_h, cfg_path=cfg_path) or default_h)
        if w >= min_w and h >= min_h:
            return w, h
    except Exception:
        pass
    return default_w, default_h


def save_win_size(key: str, w: int, h: int, cfg_path: Path | None = None):
    try:
        if w >= 400 and h >= 320:
            set_cfg_many(
                {"window": {f"{key}_w": int(w), f"{key}_h": int(h)}},
                cfg_path=cfg_path,
                fsync=False,
            )
    except Exception:
        pass


def migrate_legacy_configs(
    plugins_root: Path | None = None,
    target_cfg: Path | None = None,
) -> bool:
    """一次性将旧版 OA查看 / 邮箱 插件的 config.toml 无损迁移至汕大助手 config.toml。"""
    root = Path(plugins_root) if plugins_root is not None else PLUGIN_PATH.parent
    dst_path = Path(target_cfg) if target_cfg is not None else PLUGIN_CFG

    cur = load_cfg(dst_path)
    if (cur.get("meta") or {}).get("migrated"):
        return False

    oa_legacy = root / "OA查看" / "config.toml"
    mail_legacy = root / "邮箱" / "config.toml"

    changed = False
    merged: dict[str, dict] = {
        k: dict(v) for k, v in cur.items() if isinstance(v, dict)
    }

    if oa_legacy.is_file():
        try:
            oa_data = CfgParse(str(oa_legacy)).get_all()
            oa_notice = oa_data.get("notice") or {}
            if isinstance(oa_notice, dict) and oa_notice:
                oa_sec = merged.setdefault("oa", {})
                for k, v in oa_notice.items():
                    if k not in oa_sec:
                        oa_sec[k] = v
                        changed = True
            oa_notify = oa_data.get("notify") or {}
            if isinstance(oa_notify, dict) and oa_notify.get("log_json"):
                notify_sec = merged.setdefault("notify", {})
                if "oa_log_json" not in notify_sec:
                    notify_sec["oa_log_json"] = oa_notify["log_json"]
                    changed = True
            oa_win = oa_data.get("window") or {}
            if isinstance(oa_win, dict):
                win_sec = merged.setdefault("window", {})
                for k in ("detail_w", "detail_h"):
                    if k in oa_win and k not in win_sec:
                        win_sec[k] = oa_win[k]
                        changed = True
        except Exception:
            pass

    if mail_legacy.is_file():
        try:
            mail_data = CfgParse(str(mail_legacy)).get_all()
            mail_sec_old = mail_data.get("mail") or {}
            if isinstance(mail_sec_old, dict) and mail_sec_old:
                mail_sec = merged.setdefault("mail", {})
                for k, v in mail_sec_old.items():
                    if k not in mail_sec:
                        mail_sec[k] = v
                        changed = True
            mail_notify = mail_data.get("notify") or {}
            if isinstance(mail_notify, dict) and mail_notify.get("log_json"):
                notify_sec = merged.setdefault("notify", {})
                if "mail_log_json" not in notify_sec:
                    notify_sec["mail_log_json"] = mail_notify["log_json"]
                    changed = True
            mail_win = mail_data.get("window") or {}
            if isinstance(mail_win, dict):
                win_sec = merged.setdefault("window", {})
                for k in ("inbox_split_left", "compose_w", "compose_h"):
                    if k in mail_win and k not in win_sec:
                        win_sec[k] = mail_win[k]
                        changed = True
        except Exception:
            pass

    meta_sec = merged.setdefault("meta", {})
    meta_sec["migrated"] = True
    save_cfg(merged, dst_path)
    return changed


def load_json_list(section: str, option: str, cfg_path: Path | None = None) -> list:
    try:
        raw = str(get_cfg(section, option, "[]", cfg_path=cfg_path) or "[]")
        val = json.loads(raw)
        return list(val) if isinstance(val, list) else []
    except Exception:
        return []


def save_json_list(
    section: str,
    option: str,
    items: list,
    max_len: int | None = None,
    cfg_path: Path | None = None,
    *,
    fsync: bool = True,
):
    data = list(items)
    if max_len is not None and max_len > 0:
        data = data[-max_len:]
    set_cfg(section, option, json.dumps(data, ensure_ascii=False), cfg_path=cfg_path, fsync=fsync)


def get_default_module_pref(cfg_path: Path | None = None) -> str:
    raw = str(get_cfg("panel", "default_module", DEFAULT_MODULE, cfg_path=cfg_path) or "").strip().lower()
    return raw if raw in VALID_DEFAULT_MODULE_PREFS else DEFAULT_MODULE


def set_default_module_pref(module_key: str, cfg_path: Path | None = None, *, fsync: bool = True):
    key = str(module_key or "").strip().lower()
    if key not in VALID_DEFAULT_MODULE_PREFS:
        key = DEFAULT_MODULE
    set_cfg("panel", "default_module", key, cfg_path=cfg_path, fsync=fsync)


def get_last_module(cfg_path: Path | None = None) -> str:
    raw = str(get_cfg("panel", "last_module", DEFAULT_MODULE, cfg_path=cfg_path) or "").strip().lower()
    return raw if raw in VALID_MODULES else DEFAULT_MODULE


def save_last_module(module_key: str, cfg_path: Path | None = None):
    key = str(module_key or "").strip().lower()
    if key not in VALID_MODULES:
        return
    try:
        set_cfg("panel", "last_module", key, cfg_path=cfg_path, fsync=False)
    except Exception:
        pass


def resolve_startup_module(cfg_path: Path | None = None) -> str:
    pref = get_default_module_pref(cfg_path=cfg_path)
    if pref == LAST_MODULE_PREF:
        return get_last_module(cfg_path=cfg_path)
    return pref
