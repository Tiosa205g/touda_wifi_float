"""TOTP 验证器插件：多账号动态口令管理、Windows DPAPI 透明加密、二维码导入导出与主程序 WebVPN 双向联动。"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Optional

import pluggy
import shiboken6
import tomlkit
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FluentIcon as FIF,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    SearchLineEdit,
    StrongBodyLabel,
    TransparentPushButton,
)

from plugin_sdk import PluginMenu, PluginSDK
from src.touda import run_bg
from src.totp_utils import (
    ClipboardGuard,
    TotpClockSync,
    TotpEntryData,
    build_otpauth_uri,
    decrypt_backup_payload,
    dpapi_decrypt,
    dpapi_encrypt,
    encrypt_backup_payload,
    generate_totp,
    get_totp_now,
    is_expiring_soon,
    ms_until_next_second,
    normalize_algorithm,
    normalize_secret,
    render_qr_qpixmap,
    run_totp_import_dialog,
)
from ui.components.frameless_dialog import FramelessDialog, _theme_colors, show_toast
from ui.components.settings_cards import FormFieldRow, StatusPill, theme_palette

PLUGIN_NAME = "TOTP验证器"
PLUGIN_VERSION = "1.0.0"
PLUGIN_AUTHOR = "tiosa"
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / "config.toml"

hook = pluggy.HookimplMarker("toudawifi")

_DEFAULT_CFG = {
    "general": {
        "auto_clear_clipboard_sec": 30,
        "expiring_threshold_sec": 3,
        "show_pinned_in_menu": True,
        "max_menu_entries": 6,
        "auto_time_sync": True,
    }
}


def _ensure_config() -> dict:
    data = {}
    if PLUGIN_CFG.exists():
        try:
            with open(PLUGIN_CFG, "r", encoding="utf-8") as f:
                data = tomlkit.load(f)
        except Exception:
            data = {}
    changed = False
    if "general" not in data or not isinstance(data["general"], dict):
        data["general"] = {}
        changed = True
    gen = data["general"]
    # 兼容旧配置键 show_in_float_menu
    if "show_pinned_in_menu" not in gen and "show_in_float_menu" in gen:
        gen["show_pinned_in_menu"] = bool(gen["show_in_float_menu"])
        changed = True
    for k, v in _DEFAULT_CFG["general"].items():
        if k not in gen:
            gen[k] = v
            changed = True
    if changed or not PLUGIN_CFG.exists():
        try:
            PLUGIN_CFG.parent.mkdir(parents=True, exist_ok=True)
            with open(PLUGIN_CFG, "w", encoding="utf-8") as f:
                tomlkit.dump(data, f)
        except Exception:
            pass
    return data


def _format_code_display(code: str) -> str:
    s = str(code or "")
    if len(s) == 6:
        return f"{s[:3]} {s[3:]}"
    if len(s) == 8:
        return f"{s[:4]} {s[4:]}"
    return s


# =========================================================================
# DPAPI 加密保险库
# =========================================================================


class TotpVault:
    """线程安全的本地 TOTP 保险库（config/totp/vault.json，密钥经 Windows DPAPI 加密）。"""

    VERSION = 1

    def __init__(self, vault_path: str | Path):
        self.path = Path(vault_path)
        self._lock = threading.RLock()
        self._entries: list[dict] = []
        self.load()

    def load(self):
        with self._lock:
            self._entries = []
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                return
            items = raw.get("entries") if isinstance(raw, dict) else None
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                secret_enc = str(item.get("secret_enc") or "").strip()
                secret_plain = ""
                unreadable = False
                if secret_enc:
                    try:
                        secret_plain = normalize_secret(dpapi_decrypt(secret_enc))
                    except Exception:
                        unreadable = True
                elif item.get("secret"):
                    try:
                        secret_plain = normalize_secret(str(item["secret"]))
                    except Exception:
                        unreadable = True
                else:
                    unreadable = True

                self._entries.append(
                    {
                        "id": str(item.get("id") or uuid.uuid4().hex),
                        "name": str(item.get("name") or "未命名令牌").strip() or "未命名令牌",
                        "issuer": str(item.get("issuer") or "").strip(),
                        "account": str(item.get("account") or "").strip(),
                        "group": str(item.get("group") or "默认").strip() or "默认",
                        "secret_enc": secret_enc,
                        "_secret": secret_plain,
                        "_unreadable": unreadable,
                        "digits": 8 if int(item.get("digits") or 6) == 8 else 6,
                        "period": max(10, int(item.get("period") or 30)),
                        "algorithm": normalize_algorithm(str(item.get("algorithm") or "SHA1")),
                        "pinned": bool(item.get("pinned", False)),
                        "is_webvpn_link": bool(item.get("is_webvpn_link", False)),
                        "created_at": int(item.get("created_at") or time.time()),
                        "updated_at": int(item.get("updated_at") or time.time()),
                    }
                )

    def save(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = []
            for e in self._entries:
                enc = e.get("secret_enc") or ""
                if not e.get("_unreadable") and e.get("_secret"):
                    if not enc or not enc.startswith(("dpapi:", "b64:")):
                        enc = dpapi_encrypt(e["_secret"])
                        e["secret_enc"] = enc
                serialized.append(
                    {
                        "id": e["id"],
                        "name": e["name"],
                        "issuer": e["issuer"],
                        "account": e["account"],
                        "group": e["group"],
                        "secret_enc": enc,
                        "digits": e["digits"],
                        "period": e["period"],
                        "algorithm": e["algorithm"],
                        "pinned": bool(e["pinned"]),
                        "is_webvpn_link": bool(e["is_webvpn_link"]),
                        "created_at": int(e["created_at"]),
                        "updated_at": int(e["updated_at"]),
                    }
                )
            payload = {"version": self.VERSION, "entries": serialized}
            tmp_path = self.path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.path)

    def list_all(self) -> list[dict]:
        with self._lock:
            ordered = sorted(
                self._entries,
                key=lambda x: (
                    0 if x.get("is_webvpn_link") else 1,
                    0 if x.get("pinned") else 1,
                    x.get("group", ""),
                    x.get("name", "").lower(),
                ),
            )
            return [dict(e) for e in ordered]

    def list_safe_metadata(self) -> list[dict]:
        """返回不含任何密钥的安全元数据列表（供跨插件服务使用）。"""
        safe = []
        for e in self.list_all():
            if e.get("_unreadable"):
                continue
            safe.append(
                {
                    "id": e["id"],
                    "name": e["name"],
                    "issuer": e["issuer"],
                    "account": e["account"],
                    "group": e["group"],
                    "digits": e["digits"],
                    "period": e["period"],
                    "algorithm": e["algorithm"],
                    "pinned": e["pinned"],
                    "is_webvpn_link": e["is_webvpn_link"],
                }
            )
        return safe

    def get_by_id(self, entry_id: str) -> Optional[dict]:
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id:
                    return dict(e)
            return None

    def get_webvpn_entry(self) -> Optional[dict]:
        with self._lock:
            for e in self._entries:
                if e.get("is_webvpn_link"):
                    return dict(e)
            return None

    def list_groups(self) -> list[str]:
        with self._lock:
            groups = sorted({e.get("group") or "默认" for e in self._entries})
            return groups

    def add_entry(
        self,
        *,
        name: str,
        secret: str,
        issuer: str = "",
        account: str = "",
        group: str = "默认",
        digits: int = 6,
        period: int = 30,
        algorithm: str = "SHA1",
        pinned: bool = False,
        is_webvpn_link: bool = False,
        _save: bool = True,
    ) -> dict:
        norm_secret = normalize_secret(secret)
        now = int(time.time())
        with self._lock:
            if is_webvpn_link:
                for old in self._entries:
                    old["is_webvpn_link"] = False
            entry = {
                "id": uuid.uuid4().hex,
                "name": (name or issuer or account or "未命名令牌").strip(),
                "issuer": (issuer or "").strip(),
                "account": (account or "").strip(),
                "group": (group or "默认").strip() or "默认",
                "secret_enc": dpapi_encrypt(norm_secret),
                "_secret": norm_secret,
                "_unreadable": False,
                "digits": 8 if int(digits or 6) == 8 else 6,
                "period": max(10, int(period or 30)),
                "algorithm": normalize_algorithm(algorithm),
                "pinned": bool(pinned),
                "is_webvpn_link": bool(is_webvpn_link),
                "created_at": now,
                "updated_at": now,
            }
            self._entries.append(entry)
            if _save:
                self.save()
            return dict(entry)

    def update_entry(
        self,
        entry_id: str,
        *,
        name: Optional[str] = None,
        secret: Optional[str] = None,
        issuer: Optional[str] = None,
        account: Optional[str] = None,
        group: Optional[str] = None,
        digits: Optional[int] = None,
        period: Optional[int] = None,
        algorithm: Optional[str] = None,
        pinned: Optional[bool] = None,
        is_webvpn_link: Optional[bool] = None,
    ) -> Optional[dict]:
        with self._lock:
            target = next((e for e in self._entries if e["id"] == entry_id), None)
            if target is None:
                return None
            if is_webvpn_link is True:
                for old in self._entries:
                    old["is_webvpn_link"] = False
                target["is_webvpn_link"] = True
            elif is_webvpn_link is False:
                target["is_webvpn_link"] = False

            if name is not None:
                target["name"] = name.strip() or target["name"]
            if issuer is not None:
                target["issuer"] = issuer.strip()
            if account is not None:
                target["account"] = account.strip()
            if group is not None:
                target["group"] = group.strip() or "默认"
            if digits is not None:
                target["digits"] = 8 if int(digits) == 8 else 6
            if period is not None:
                target["period"] = max(10, int(period))
            if algorithm is not None:
                target["algorithm"] = normalize_algorithm(algorithm)
            if pinned is not None:
                target["pinned"] = bool(pinned)
            if secret is not None and secret.strip():
                norm_secret = normalize_secret(secret)
                target["_secret"] = norm_secret
                target["secret_enc"] = dpapi_encrypt(norm_secret)
                target["_unreadable"] = False
            target["updated_at"] = int(time.time())
            self.save()
            return dict(target)

    def delete_entry(self, entry_id: str) -> bool:
        with self._lock:
            before = len(self._entries)
            self._entries = [e for e in self._entries if e["id"] != entry_id]
            if len(self._entries) != before:
                self.save()
                return True
            return False

    def sync_from_webvpn(self, account: str, key: str) -> Optional[dict]:
        """从主程序 [webvpn] 同步数盾密钥（自动修复损坏的旧 DPAPI 绑定条目）。"""
        raw_key = str(key or "").strip()
        if not raw_key:
            return None
        try:
            norm_secret = normalize_secret(raw_key)
        except ValueError:
            return None

        acc = str(account or "").strip()
        with self._lock:
            linked = next((e for e in self._entries if e.get("is_webvpn_link")), None)
            if linked is not None:
                changed = (
                    linked.get("_unreadable")
                    or linked.get("_secret") != norm_secret
                    or (acc and linked.get("account") != acc)
                )
                if changed:
                    linked["_secret"] = norm_secret
                    linked["secret_enc"] = dpapi_encrypt(norm_secret)
                    linked["_unreadable"] = False
                    if acc:
                        linked["account"] = acc
                    linked["updated_at"] = int(time.time())
                    self.save()
                return dict(linked)

            return self.add_entry(
                name="汕大 WebVPN",
                secret=norm_secret,
                issuer="STU WebVPN",
                account=acc,
                group="校园",
                digits=6,
                period=30,
                algorithm="SHA1",
                pinned=True,
                is_webvpn_link=True,
            )

    def find_entry(self, query: str) -> Optional[dict]:
        """按 id / webvpn 别名 / 精确名称 / 忽略大小写子串查找可读条目。"""
        q = str(query or "").strip()
        if not q:
            return None
        q_low = q.lower()
        with self._lock:
            readable = [e for e in self._entries if not e.get("_unreadable") and e.get("_secret")]
            if q_low in ("webvpn", "stu_webvpn", "shudun", "数盾"):
                for e in readable:
                    if e.get("is_webvpn_link"):
                        return dict(e)
            for e in readable:
                if e["id"] == q or e["name"].lower() == q_low:
                    return dict(e)
            for e in readable:
                hay = f"{e['name']} {e['issuer']} {e['account']} {e['group']}".lower()
                if q_low in hay:
                    return dict(e)
            return None

    def export_plain_entries(self) -> list[dict]:
        """导出用于加密备份的明文字典列表（仅在用户输入备份密码导出时调用）。"""
        out = []
        for e in self.list_all():
            if e.get("_unreadable") or not e.get("_secret"):
                continue
            out.append(
                {
                    "name": e["name"],
                    "issuer": e["issuer"],
                    "account": e["account"],
                    "group": e["group"],
                    "secret": e["_secret"],
                    "digits": e["digits"],
                    "period": e["period"],
                    "algorithm": e["algorithm"],
                    "pinned": e["pinned"],
                    "is_webvpn_link": e["is_webvpn_link"],
                }
            )
        return out

    def import_plain_entries(self, items: list[dict]) -> int:
        """从解密后的备份或 URI 列表去重导入，返回新增条数。"""
        added = 0
        with self._lock:
            existing_secrets = {
                (e.get("_secret"), e.get("name", "").lower())
                for e in self._entries
                if not e.get("_unreadable")
            }
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_sec = str(item.get("secret") or "").strip()
                if not raw_sec:
                    continue
                try:
                    norm_sec = normalize_secret(raw_sec)
                except ValueError:
                    continue
                name = str(item.get("name") or item.get("issuer") or item.get("account") or "导入令牌").strip()
                if (norm_sec, name.lower()) in existing_secrets:
                    continue
                self.add_entry(
                    name=name,
                    secret=norm_sec,
                    issuer=str(item.get("issuer") or ""),
                    account=str(item.get("account") or ""),
                    group=str(item.get("group") or "默认"),
                    digits=int(item.get("digits") or 6),
                    period=int(item.get("period") or 30),
                    algorithm=str(item.get("algorithm") or "SHA1"),
                    pinned=bool(item.get("pinned", False)),
                    is_webvpn_link=False,
                    _save=False,
                )
                existing_secrets.add((norm_sec, name.lower()))
                added += 1
            if added > 0:
                self.save()
        return added


# =========================================================================
# 跨插件只读服务
# =========================================================================


class TotpReadOnlyService:
    """向主程序和其他插件暴露的安全只读 TOTP 服务（绝不暴露明文 Base32 密钥）。"""

    def __init__(self, plugin: "Plugin"):
        self._plugin = plugin

    def list_entries(self) -> list[dict]:
        return self._plugin.vault.list_safe_metadata()

    def get_code(self, query: str) -> Optional[dict]:
        entry = self._plugin.vault.find_entry(query)
        if entry is None:
            return None
        try:
            code, remaining, period = generate_totp(
                entry["_secret"],
                digits=entry["digits"],
                period=entry["period"],
                algorithm=entry["algorithm"],
            )
        except Exception:
            return None
        return {
            "id": entry["id"],
            "name": entry["name"],
            "issuer": entry["issuer"],
            "account": entry["account"],
            "code": code,
            "remaining": remaining,
            "period": period,
            "expiring_soon": is_expiring_soon(remaining, self._plugin.expiring_threshold_sec),
        }

    def sync_from_webvpn(self, name: str, key: str):
        self._plugin.sync_from_webvpn(name, key)

    def import_for_webvpn(self, parent=None) -> Optional[dict]:
        """供 WebVPN 设置页/新手引导调用的导入入口：解析后自动同步入库并绑定为 WebVPN 条目。"""
        items = run_totp_import_dialog(parent=parent, webvpn_mode=True)
        if not items:
            return None
        first = items[0]
        self._plugin.sync_from_webvpn(first.account or "", first.secret)
        return {
            "secret": first.secret,
            "account": first.account,
            "issuer": first.issuer,
            "name": first.name,
        }


# =========================================================================
# 编辑条目 / 展示二维码 / 备份密码弹窗
# =========================================================================


class _EntryEditDialog(FramelessDialog):
    def __init__(self, entry: Optional[dict] = None, parent=None):
        super().__init__(parent)
        self._editing = entry is not None
        title = "编辑 TOTP 条目" if self._editing else "手动添加 TOTP 条目"
        self.setWindowTitle(title)
        self._title_label.setText(title)

        body = QWidget(self._outer)
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self.ed_name = LineEdit(body)
        self.ed_name.setPlaceholderText("如：GitHub / 汕大 WebVPN")
        self.ed_issuer = LineEdit(body)
        self.ed_issuer.setPlaceholderText("签发方（可选），如 GitHub")
        self.ed_account = LineEdit(body)
        self.ed_account.setPlaceholderText("账号/邮箱（可选）")
        self.ed_group = LineEdit(body)
        self.ed_group.setPlaceholderText("分组，如 校园 / 开发 / 个人")
        self.ed_secret = PasswordLineEdit(body)
        self.ed_secret.setPlaceholderText(
            "留空保持原密钥不变" if self._editing else "请输入 Base32 密钥，如 JBSWY3DPEHPK3PXP"
        )

        self.cmb_digits = ComboBox(body)
        self.cmb_digits.addItem("6 位（标准）", userData=6)
        self.cmb_digits.addItem("8 位", userData=8)

        self.cmb_period = ComboBox(body)
        self.cmb_period.addItem("30 秒（标准）", userData=30)
        self.cmb_period.addItem("60 秒", userData=60)

        self.cmb_alg = ComboBox(body)
        for alg in ("SHA1", "SHA256", "SHA512"):
            self.cmb_alg.addItem(alg, userData=alg)

        self.chk_pinned = CheckBox("置顶并显示在悬浮球插件菜单中", body)
        self.chk_webvpn = CheckBox("同步为主程序 WebVPN 数盾密钥", body)

        lay.addWidget(FormFieldRow("名称", self.ed_name, 78, parent=body))
        lay.addWidget(FormFieldRow("签发方", self.ed_issuer, 78, parent=body))
        lay.addWidget(FormFieldRow("账号", self.ed_account, 78, parent=body))
        lay.addWidget(FormFieldRow("分组", self.ed_group, 78, parent=body))
        lay.addWidget(FormFieldRow("密钥", self.ed_secret, 78, parent=body))

        adv_row = QHBoxLayout()
        adv_row.setSpacing(8)
        adv_row.addWidget(self.cmb_digits)
        adv_row.addWidget(self.cmb_period)
        adv_row.addWidget(self.cmb_alg)
        lay.addLayout(adv_row)
        lay.addWidget(self.chk_pinned)
        lay.addWidget(self.chk_webvpn)

        if entry is not None:
            self.ed_name.setText(entry.get("name", ""))
            self.ed_issuer.setText(entry.get("issuer", ""))
            self.ed_account.setText(entry.get("account", ""))
            self.ed_group.setText(entry.get("group", "默认"))
            self.cmb_digits.setCurrentIndex(1 if entry.get("digits") == 8 else 0)
            entry_period = max(10, int(entry.get("period") or 30))
            p_idx = self.cmb_period.findData(entry_period)
            if p_idx < 0:
                self.cmb_period.addItem(f"{entry_period} 秒（自定义）", userData=entry_period)
                p_idx = self.cmb_period.count() - 1
            self.cmb_period.setCurrentIndex(p_idx)
            alg_idx = {"SHA1": 0, "SHA256": 1, "SHA512": 2}.get(entry.get("algorithm", "SHA1"), 0)
            self.cmb_alg.setCurrentIndex(alg_idx)
            self.chk_pinned.setChecked(bool(entry.get("pinned", False)))
            self.chk_webvpn.setChecked(bool(entry.get("is_webvpn_link", False)))
        else:
            self.ed_group.setText("默认")

        self.add_content(body, 1)
        btn_cancel = PushButton("取消", self._outer)
        btn_cancel.clicked.connect(self.reject)
        btn_ok = PrimaryPushButton(FIF.SAVE, "保存", self._outer)
        btn_ok.clicked.connect(self._on_ok)
        self.add_buttons(btn_cancel, btn_ok)
        self.fit_initial_size(460, 420, min_w=420, min_h=360, parent=parent)
        self.disable_auto_default()
        self.result_data: Optional[dict] = None

    def _on_theme_changed(self):
        for row in self.findChildren(FormFieldRow):
            row.refresh_theme()

    def _on_ok(self):
        name = self.ed_name.text().strip()
        secret = self.ed_secret.text().strip()
        if not name:
            show_toast("warning", "缺少名称", "请输入令牌名称", parent=self)
            return
        if not self._editing and not secret:
            show_toast("warning", "缺少密钥", "请输入有效的 Base32 密钥", parent=self)
            return
        if secret:
            try:
                secret = normalize_secret(secret)
            except ValueError as e:
                show_toast("error", "密钥无效", str(e), parent=self)
                return
        self.result_data = {
            "name": name,
            "issuer": self.ed_issuer.text().strip(),
            "account": self.ed_account.text().strip(),
            "group": self.ed_group.text().strip() or "默认",
            "secret": secret,
            "digits": int(self.cmb_digits.currentData() or 6),
            "period": int(self.cmb_period.currentData() or 30),
            "algorithm": str(self.cmb_alg.currentData() or "SHA1"),
            "pinned": self.chk_pinned.isChecked(),
            "is_webvpn_link": self.chk_webvpn.isChecked(),
        }
        self.accept()


class _QrExportDialog(FramelessDialog):
    """展示单条 TOTP 的二维码，供手机验证器扫码回迁。"""

    def __init__(self, entry: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"导出二维码 - {entry['name']}")
        self._title_label.setText(f"手机扫码导入 · {entry['name']}")

        body = QWidget(self._outer)
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.setAlignment(Qt.AlignCenter)

        uri = build_otpauth_uri(
            name=entry["name"],
            secret=entry["_secret"],
            issuer=entry.get("issuer", ""),
            account=entry.get("account", ""),
            digits=entry.get("digits", 6),
            period=entry.get("period", 30),
            algorithm=entry.get("algorithm", "SHA1"),
        )
        pm = render_qr_qpixmap(uri, scale=6, border=4)
        lbl_qr = QLabel(body)
        lbl_qr.setAlignment(Qt.AlignCenter)
        lbl_qr.setPixmap(pm)
        lbl_qr.setStyleSheet("background: white; padding: 10px; border-radius: 10px;")
        lay.addWidget(lbl_qr, 0, Qt.AlignCenter)

        tip = CaptionLabel("使用手机验证器（如 Google Authenticator / Microsoft Authenticator / 数盾）扫描上方二维码", body)
        tip.setWordWrap(True)
        tip.setAlignment(Qt.AlignCenter)
        lay.addWidget(tip)

        self.add_content(body, 1)
        btn_copy = PushButton(FIF.COPY, "复制 otpauth 链接", self._outer)
        btn_copy.clicked.connect(lambda: self._copy_uri(uri))
        btn_close = PrimaryPushButton("关闭", self._outer)
        btn_close.clicked.connect(self.accept)
        self.add_buttons(btn_copy, btn_close)
        self.fit_initial_size(380, 420, min_w=340, min_h=360, parent=parent)
        self.disable_auto_default()

    def _copy_uri(self, uri: str):
        ClipboardGuard.copy_code(uri, clear_after_sec=30)
        show_toast("success", "已复制链接", "otpauth:// 链接已复制（30 秒后自动清理）", parent=self)


class _PassphraseDialog(FramelessDialog):
    def __init__(self, title: str, prompt: str, confirm_mode: bool = False, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._title_label.setText(title)
        self._confirm_mode = confirm_mode
        self.passphrase: str = ""

        body = QWidget(self._outer)
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        lbl = CaptionLabel(prompt, body)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)

        self.ed_pwd = PasswordLineEdit(body)
        self.ed_pwd.setPlaceholderText("请输入至少 4 位备份口令")
        lay.addWidget(FormFieldRow("备份口令", self.ed_pwd, 76, parent=body))

        self.ed_pwd2: Optional[PasswordLineEdit] = None
        if confirm_mode:
            self.ed_pwd2 = PasswordLineEdit(body)
            self.ed_pwd2.setPlaceholderText("请再次输入确认")
            lay.addWidget(FormFieldRow("确认口令", self.ed_pwd2, 76, parent=body))

        self.add_content(body, 1)
        btn_cancel = PushButton("取消", self._outer)
        btn_cancel.clicked.connect(self.reject)
        btn_ok = PrimaryPushButton(FIF.ACCEPT, "确定", self._outer)
        btn_ok.clicked.connect(self._on_ok)
        self.add_buttons(btn_cancel, btn_ok)
        self.fit_initial_size(420, 240 if confirm_mode else 200, min_w=380, min_h=180, parent=parent)
        self.disable_auto_default()

    def _on_theme_changed(self):
        for row in self.findChildren(FormFieldRow):
            row.refresh_theme()

    def _on_ok(self):
        pwd = self.ed_pwd.text()
        if len(pwd) < 4:
            show_toast("warning", "口令过短", "备份口令至少需要 4 位字符", parent=self)
            return
        if self._confirm_mode and self.ed_pwd2 is not None and pwd != self.ed_pwd2.text():
            show_toast("warning", "两次输入不一致", "请重新核对确认口令", parent=self)
            return
        self.passphrase = pwd
        self.accept()


# =========================================================================
# 单个令牌卡片
# =========================================================================


class _TotpEntryCard(CardWidget):
    def __init__(self, entry: dict, dialog: "TotpManagerDialog", parent=None):
        super().__init__(parent)
        self.entry = entry
        self._dialog = dialog
        self._build_ui()
        self.refresh_code()

    def _build_ui(self):
        _, text_color, sec_color, _ = _theme_colors()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)

        info_col = QVBoxLayout()
        info_col.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        lbl_name = StrongBodyLabel(self.entry["name"], self)
        title_row.addWidget(lbl_name)

        grp_pill = StatusPill(self.entry.get("group") or "默认", "muted", self)
        title_row.addWidget(grp_pill)
        if self.entry.get("is_webvpn_link"):
            vpn_pill = StatusPill("WebVPN 联动", "info", self)
            title_row.addWidget(vpn_pill)
        if self.entry.get("pinned"):
            pin_pill = StatusPill("置顶", "success", self)
            title_row.addWidget(pin_pill)
        title_row.addStretch(1)
        info_col.addLayout(title_row)

        sub_parts = [p for p in (self.entry.get("issuer"), self.entry.get("account")) if p]
        sub_txt = " · ".join(sub_parts) if sub_parts else f"{self.entry['digits']}位 / {self.entry['period']}s"
        lbl_sub = CaptionLabel(sub_txt, self)
        lbl_sub.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._lbl_sub = lbl_sub
        info_col.addWidget(lbl_sub)
        top.addLayout(info_col, 1)

        code_col = QVBoxLayout()
        code_col.setSpacing(2)
        code_col.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_code = QLabel("------", self)
        font = QFont("Consolas", 18, QFont.Weight.Bold)
        self.lbl_code.setFont(font)
        self.lbl_code.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_code.setStyleSheet(f"color: {text_color}; background: transparent;")
        self.lbl_remain = CaptionLabel("--s", self)
        self.lbl_remain.setAlignment(Qt.AlignRight)
        self.lbl_remain.setStyleSheet(f"color: {sec_color}; background: transparent;")
        code_col.addWidget(self.lbl_code)
        code_col.addWidget(self.lbl_remain)
        top.addLayout(code_col)
        outer.addLayout(top)

        self.progress = ProgressBar(self)
        self.progress.setUseAni(False)
        self.progress.setRange(0, 100)
        self.progress.setFixedHeight(3)
        outer.addWidget(self.progress)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_copy = PrimaryPushButton(FIF.COPY, "复制口令", self)
        self.btn_copy.setFixedHeight(28)
        self.btn_copy.clicked.connect(lambda: self._dialog.copy_entry(self.entry["id"]))

        btn_qr = TransparentPushButton(FIF.QRCODE, "二维码", self)
        btn_qr.setFixedHeight(28)
        btn_qr.clicked.connect(lambda: self._dialog.show_qr(self.entry["id"]))

        btn_pin = TransparentPushButton(FIF.PIN, "取消置顶" if self.entry.get("pinned") else "置顶", self)
        btn_pin.setFixedHeight(28)
        btn_pin.clicked.connect(lambda: self._dialog.toggle_pin(self.entry["id"]))

        btn_edit = TransparentPushButton(FIF.EDIT, "编辑", self)
        btn_edit.setFixedHeight(28)
        btn_edit.clicked.connect(lambda: self._dialog.edit_entry(self.entry["id"]))

        btn_del = TransparentPushButton(FIF.DELETE, "删除", self)
        btn_del.setFixedHeight(28)
        btn_del.clicked.connect(lambda: self._dialog.delete_entry(self.entry["id"]))

        if self.entry.get("_unreadable"):
            self.btn_copy.setEnabled(False)
            btn_qr.setEnabled(False)

        btn_row.addWidget(self.btn_copy)
        btn_row.addWidget(btn_qr)
        btn_row.addWidget(btn_pin)
        btn_row.addWidget(btn_edit)
        btn_row.addWidget(btn_del)
        btn_row.addStretch(1)
        outer.addLayout(btn_row)

    def refresh_code(self, now: Optional[float] = None):
        if self.entry.get("_unreadable") or not self.entry.get("_secret"):
            self.lbl_code.setText("无法解密")
            self.lbl_remain.setText("请编辑重填或重新导入")
            self.progress.setValue(0)
            return
        try:
            t = get_totp_now() if now is None else float(now)
            code, remain, period = generate_totp(
                self.entry["_secret"],
                digits=self.entry["digits"],
                period=self.entry["period"],
                algorithm=self.entry["algorithm"],
                at_time=t,
            )
            self.lbl_code.setText(_format_code_display(code))
            expiring = is_expiring_soon(remain, self._dialog.plugin.expiring_threshold_sec)
            if expiring:
                self.lbl_remain.setText(f"即将刷新 ({remain}s)")
                self.lbl_remain.setStyleSheet(
                    f"color: {theme_palette()['warning_fg']}; background: transparent; font-weight: 600;"
                )
            else:
                _, _, sec_color, _ = _theme_colors()
                self.lbl_remain.setText(f"剩余 {remain}s")
                self.lbl_remain.setStyleSheet(f"color: {sec_color}; background: transparent;")
            self.progress.setValue(int(round(remain * 100.0 / max(1, period))))
        except Exception:
            self.lbl_code.setText("密钥错误")
            self.lbl_remain.setText("请检查 Base32 格式")
            self.progress.setValue(0)

    def refresh_theme(self):
        _, text_color, sec_color, _ = _theme_colors()
        if getattr(self, "_lbl_sub", None) is not None:
            self._lbl_sub.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self.lbl_code.setStyleSheet(f"color: {text_color}; background: transparent;")
        self.refresh_code()


# =========================================================================
# 主管理面板
# =========================================================================


class TotpManagerDialog(FramelessDialog):
    """Fluent 风格 TOTP 验证器主管理窗口。"""

    _clock_synced_sig = Signal(dict)

    def __init__(self, plugin: "Plugin", parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._cards: list[_TotpEntryCard] = []
        self._manual_resync_pending = False
        self._last_clock_badge_key: Optional[tuple] = None
        self._clock_listener_registered = False
        self._closed = False
        self._backup_busy = False
        self._clock_synced_sig.connect(self._on_clock_synced_ui, Qt.QueuedConnection)

        self.setWindowTitle(f"{PLUGIN_NAME} - 动态口令管理")
        self._title_label.setText(f"{PLUGIN_NAME} · 动态口令管理")

        body = QWidget(self._outer)
        body.setStyleSheet("background: transparent;")
        vbox = QVBoxLayout(body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(10)

        # 顶部工具栏：搜索 + 分组 + 操作按钮
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.search_edit = SearchLineEdit(body)
        self.search_edit.setPlaceholderText("搜索名称、签发方、账号或分组…")
        self.search_edit.textChanged.connect(self.rebuild_list)

        self.cmb_group = ComboBox(body)
        self.cmb_group.setFixedWidth(130)
        self.cmb_group.currentIndexChanged.connect(self.rebuild_list)

        btn_import = PrimaryPushButton(FIF.QRCODE, "扫码/链接导入", body)
        btn_import.clicked.connect(self.import_from_qr_or_uri)
        btn_add = PushButton(FIF.ADD, "手动添加", body)
        btn_add.clicked.connect(self.add_manual)

        top_row.addWidget(self.search_edit, 1)
        top_row.addWidget(self.cmb_group)
        top_row.addWidget(btn_import)
        top_row.addWidget(btn_add)
        vbox.addLayout(top_row)

        # 时钟校准状态栏
        clock_row = QHBoxLayout()
        clock_row.setSpacing(8)
        self.clock_pill = StatusPill("正在检查时钟校准…", "muted", body)
        self.btn_resync = TransparentPushButton(FIF.SYNC, "重新校准", body)
        self.btn_resync.setFixedHeight(26)
        self.btn_resync.clicked.connect(self._on_resync_clicked)
        clock_row.addWidget(self.clock_pill)
        clock_row.addStretch(1)
        clock_row.addWidget(self.btn_resync)
        vbox.addLayout(clock_row)

        # 卡片滚动区
        self.scroll = QScrollArea(body)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        try:
            self.scroll.viewport().setStyleSheet("background: transparent;")
        except Exception:
            pass

        self.list_container = QWidget(self.scroll)
        self.list_container.setStyleSheet("background: transparent;")
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 6, 0)
        self.list_layout.setSpacing(8)
        self.scroll.setWidget(self.list_container)
        vbox.addWidget(self.scroll, 1)

        self.add_content(body, 1)

        btn_export_bak = PushButton(FIF.SAVE, "加密备份导出", self._outer)
        btn_export_bak.clicked.connect(self.export_encrypted_backup)
        btn_import_bak = PushButton(FIF.FOLDER, "导入加密备份", self._outer)
        btn_import_bak.clicked.connect(self.import_encrypted_backup)
        btn_cfg = PushButton(FIF.SETTING, "参数配置", self._outer)
        btn_cfg.clicked.connect(self._open_config_dialog)
        btn_close = PrimaryPushButton("关闭", self._outer)
        btn_close.setFixedWidth(92)
        btn_close.clicked.connect(self.accept)
        self.add_buttons(btn_export_bak, btn_import_bak, btn_cfg, btn_close)
        self.fit_initial_size(720, 600, min_w=580, min_h=440, parent=parent)
        self.disable_auto_default()

        self._tick_timer = QTimer(self)
        self._tick_timer.setSingleShot(True)
        self._tick_timer.setTimerType(Qt.PreciseTimer)
        self._tick_timer.timeout.connect(self._on_tick)

        self._refresh_clock_banner()
        self._reload_groups()
        self.rebuild_list()

    def _on_theme_changed(self):
        for card in getattr(self, "_cards", ()):
            if hasattr(card, "refresh_theme"):
                try:
                    card.refresh_theme()
                except RuntimeError:
                    pass
        if getattr(self, "clock_pill", None) is not None:
            try:
                self.clock_pill.refresh_theme()
            except RuntimeError:
                pass

    def _clock_listener(self, status: dict):
        if not shiboken6.isValid(self):
            return
        try:
            self._clock_synced_sig.emit(status)
        except RuntimeError:
            pass

    def _register_clock_listener(self):
        if not self._clock_listener_registered:
            TotpClockSync.add_listener(self._clock_listener)
            self._clock_listener_registered = True

    def _unregister_clock_listener(self):
        if self._clock_listener_registered:
            TotpClockSync.remove_listener(self._clock_listener)
            self._clock_listener_registered = False

    @staticmethod
    def _format_clock_status(status: dict) -> tuple[str, str, str]:
        if not status.get("enabled", True):
            return (
                "使用本机时钟（未开启网络校准）",
                "muted",
                "可在「参数配置」中开启 auto_time_sync 以自动补偿本机时钟偏差",
            )
        if status.get("syncing"):
            return ("正在校准网络时间…", "muted", "正在向 NTP/HTTP 服务器查询标准 UTC 时间")
        if status.get("synced"):
            offset = float(status.get("offset_sec", 0.0) or 0.0)
            source = str(status.get("source") or "网络时间")
            abs_off = abs(offset)
            direction = "慢" if offset > 0 else "快"
            if abs_off < 1.0:
                return (
                    "时钟已校准 · 偏差 < 1s",
                    "success",
                    f"来源：{source}（本机偏差 {offset:+.2f}s）",
                )
            if abs_off < 3.0:
                return (
                    f"已自动校准 · 本机{direction} {abs_off:.1f}s",
                    "info",
                    f"来源：{source}，TOTP 口令与倒计时已自动按标准 UTC 修正",
                )
            return (
                f"已自动校准 · 本机{direction} {abs_off:.1f}s（建议同步系统时间）",
                "warning",
                f"来源：{source}，TOTP 已自动补偿偏差；建议同时在 Windows 设置中开启自动同步时间",
            )
        err = str(status.get("error") or "")
        if err:
            return (
                "使用本机时钟（网络校时失败）",
                "warning",
                f"校时失败：{err}，点击右侧「重新校准」可重试",
            )
        return ("等待网络校时…", "muted", "打开窗口或点击「重新校准」将自动与标准时间对齐")

    def _refresh_clock_banner(self, status: Optional[dict] = None):
        st = status if status is not None else TotpClockSync.get_status()
        text, kind, tip = self._format_clock_status(st)
        key = (text, kind, tip, bool(st.get("syncing")))
        if key != self._last_clock_badge_key:
            self._last_clock_badge_key = key
            self.clock_pill.set_state(text, kind)
            self.clock_pill.setToolTip(tip)
            self.btn_resync.setEnabled(not bool(st.get("syncing")))

    def _on_resync_clicked(self):
        if not self.plugin.auto_time_sync:
            show_toast(
                "warning",
                "未开启网络校准",
                "请先在「参数配置」中开启 auto_time_sync",
                parent=self,
            )
            return
        self._manual_resync_pending = True
        self.btn_resync.setEnabled(False)
        self._last_clock_badge_key = None
        self.clock_pill.set_state("正在校准网络时间…", "muted")
        TotpClockSync.sync_async(force=True)

    def _on_clock_synced_ui(self, status: dict):
        if not shiboken6.isValid(self):
            return
        self._refresh_clock_banner(status)
        if self.isVisible():
            self._on_tick()
        if self._manual_resync_pending and not status.get("syncing"):
            self._manual_resync_pending = False
            if status.get("synced"):
                offset = float(status.get("offset_sec", 0.0) or 0.0)
                source = str(status.get("source") or "网络时间")
                if abs(offset) < 1.0:
                    msg = f"已通过 {source} 校准：本机时钟准确（偏差 {offset:+.2f}s）"
                else:
                    direction = "慢" if offset > 0 else "快"
                    msg = f"已通过 {source} 校准：本机时钟{direction} {abs(offset):.1f}s，TOTP 口令已自动修正"
                show_toast("success", "时钟校准完成", msg, duration=2800, parent=self)
            else:
                err = str(status.get("error") or "无法连接校时服务器")
                show_toast("warning", "时钟校准失败", f"{err}，当前继续使用本机时钟", duration=2800, parent=self)

    def _schedule_next_tick(self, now: Optional[float] = None):
        if not self.isVisible():
            return
        self._tick_timer.start(ms_until_next_second(now))

    def showEvent(self, event):
        super().showEvent(event)
        self._register_clock_listener()
        if TotpClockSync.is_enabled() and not TotpClockSync.is_synced():
            TotpClockSync.sync_async()
        self._on_tick()

    def hideEvent(self, event):
        if self._tick_timer.isActive():
            self._tick_timer.stop()
        self._unregister_clock_listener()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._closed = True
        self._tick_timer.stop()
        self._unregister_clock_listener()
        super().closeEvent(event)

    def accept(self):
        self._closed = True
        self._tick_timer.stop()
        self._unregister_clock_listener()
        super().accept()

    def reject(self):
        self._closed = True
        self._tick_timer.stop()
        self._unregister_clock_listener()
        super().reject()

    def _on_tick(self):
        now = get_totp_now()
        for card in self._cards:
            try:
                card.refresh_code(now=now)
            except RuntimeError:
                pass
        self._refresh_clock_banner()
        self._schedule_next_tick(now)

    def _reload_groups(self):
        cur = self.cmb_group.currentData() if self.cmb_group.count() else ""
        self.cmb_group.blockSignals(True)
        self.cmb_group.clear()
        self.cmb_group.addItem("全部分组", userData="")
        for g in self.plugin.vault.list_groups():
            self.cmb_group.addItem(g, userData=g)
        idx = self.cmb_group.findData(cur)
        self.cmb_group.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmb_group.blockSignals(False)

    def rebuild_list(self):
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._cards.clear()

        kw = self.search_edit.text().strip().lower()
        grp = str(self.cmb_group.currentData() or "")
        entries = self.plugin.vault.list_all()
        filtered = []
        for e in entries:
            if grp and (e.get("group") or "默认") != grp:
                continue
            if kw:
                hay = f"{e['name']} {e['issuer']} {e['account']} {e['group']}".lower()
                if kw not in hay:
                    continue
            filtered.append(e)

        if not filtered:
            empty = CaptionLabel("暂无匹配的 TOTP 令牌，点击上方「扫码/链接导入」或「手动添加」开始使用。", self.list_container)
            empty.setAlignment(Qt.AlignCenter)
            empty.setContentsMargins(0, 40, 0, 40)
            self.list_layout.addWidget(empty)
        else:
            for e in filtered:
                card = _TotpEntryCard(e, self, parent=self.list_container)
                self._cards.append(card)
                self.list_layout.addWidget(card)
        self.list_layout.addStretch(1)

    def copy_entry(self, entry_id: str):
        ok, msg, expiring = self.plugin.copy_entry_code(entry_id)
        if not ok:
            show_toast("warning", "复制失败", msg, parent=self)
        elif expiring:
            show_toast("warning", "口令即将过期", msg, duration=3000, parent=self)
        else:
            show_toast("success", "已复制动态口令", msg, duration=2000, parent=self)

    def show_qr(self, entry_id: str):
        entry = self.plugin.vault.get_by_id(entry_id)
        if not entry or entry.get("_unreadable"):
            show_toast("warning", "无法生成二维码", "该条目密钥不可读取", parent=self)
            return
        dlg = _QrExportDialog(entry, parent=self)
        dlg.exec()

    def toggle_pin(self, entry_id: str):
        entry = self.plugin.vault.get_by_id(entry_id)
        if not entry:
            return
        self.plugin.vault.update_entry(entry_id, pinned=not entry.get("pinned", False))
        self.plugin.notify_menu_changed()
        self.rebuild_list()

    def add_manual(self):
        dlg = _EntryEditDialog(None, parent=self)
        if dlg.exec() and dlg.result_data:
            d = dlg.result_data
            created = self.plugin.vault.add_entry(**d)
            if created.get("is_webvpn_link"):
                self.plugin.push_to_webvpn(created["_secret"], created.get("account", ""))
            self.plugin.notify_menu_changed()
            self._reload_groups()
            self.rebuild_list()
            show_toast("success", "已添加令牌", f"已保存 {created['name']}", parent=self)

    def edit_entry(self, entry_id: str):
        entry = self.plugin.vault.get_by_id(entry_id)
        if not entry:
            return
        dlg = _EntryEditDialog(entry, parent=self)
        if dlg.exec() and dlg.result_data:
            d = dlg.result_data
            updated = self.plugin.vault.update_entry(
                entry_id,
                name=d["name"],
                issuer=d["issuer"],
                account=d["account"],
                group=d["group"],
                secret=d["secret"] or None,
                digits=d["digits"],
                period=d["period"],
                algorithm=d["algorithm"],
                pinned=d["pinned"],
                is_webvpn_link=d["is_webvpn_link"],
            )
            if updated and updated.get("is_webvpn_link") and updated.get("_secret"):
                self.plugin.push_to_webvpn(updated["_secret"], updated.get("account", ""))
            self.plugin.notify_menu_changed()
            self._reload_groups()
            self.rebuild_list()
            show_toast("success", "已更新令牌", f"已保存 {d['name']}", parent=self)

    def delete_entry(self, entry_id: str):
        entry = self.plugin.vault.get_by_id(entry_id)
        if not entry:
            return
        extra = "\n（该条目与主程序 WebVPN 联动，删除后仅解除插件内条目，不会清空主程序原有 WebVPN 配置）" if entry.get("is_webvpn_link") else ""
        if not FramelessDialog.show_confirm("删除令牌", f"确定删除「{entry['name']}」？{extra}", self, ok_text="删除", tone="danger"):
            return
        self.plugin.vault.delete_entry(entry_id)
        self.plugin.notify_menu_changed()
        self._reload_groups()
        self.rebuild_list()
        show_toast("info", "已删除", f"已移除 {entry['name']}", parent=self)

    def import_from_qr_or_uri(self):
        items = run_totp_import_dialog(parent=self, webvpn_mode=False)
        if not items:
            return
        payload = [
            {
                "name": it.name,
                "issuer": it.issuer,
                "account": it.account,
                "group": "默认",
                "secret": it.secret,
                "digits": it.digits,
                "period": it.period,
                "algorithm": it.algorithm,
            }
            for it in items
        ]
        added = self.plugin.vault.import_plain_entries(payload)
        self.plugin.notify_menu_changed()
        self._reload_groups()
        self.rebuild_list()
        show_toast("success", "导入完成", f"共识别 {len(items)} 条，新增 {added} 条令牌", parent=self)

    def export_encrypted_backup(self):
        if getattr(self, "_backup_busy", False):
            return
        entries = self.plugin.vault.export_plain_entries()
        if not entries:
            show_toast("warning", "无可导出条目", "当前保险库为空或无可读取条目", parent=self)
            return
        pwd_dlg = _PassphraseDialog(
            "设置加密备份口令",
            "备份文件将使用 PBKDF2-SHA256 + HMAC 完整性校验加密，跨电脑恢复时需输入同一口令。",
            confirm_mode=True,
            parent=self,
        )
        if not pwd_dlg.exec():
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "保存 TOTP 加密备份", "touda_totp_backup.json", "JSON 加密备份 (*.json)"
        )
        if not path:
            return
        passphrase = pwd_dlg.passphrase
        self._backup_busy = True
        show_toast("info", "正在加密导出", "正在后台加密备份文件…", duration=1500, parent=self)

        def _job():
            enc_payload = encrypt_backup_payload(entries, passphrase)
            Path(path).write_text(json.dumps(enc_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return len(entries)

        def _done(res):
            self._backup_busy = False
            if getattr(self, "_closed", False) or not shiboken6.isValid(self):
                return
            if isinstance(res, Exception):
                show_toast("error", "导出失败", str(res), parent=self)
                return
            show_toast("success", "备份成功", f"已加密导出 {res} 条令牌至 {path}", parent=self)

        run_bg(_job, "totp_export_backup", _done, log_level=None)

    def import_encrypted_backup(self):
        if getattr(self, "_backup_busy", False):
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 TOTP 加密备份文件", "", "JSON 加密备份 (*.json);;所有文件 (*.*)"
        )
        if not path:
            return
        self._backup_busy = True

        def _read_job():
            return json.loads(Path(path).read_text(encoding="utf-8"))

        def _on_read(raw):
            self._backup_busy = False
            if getattr(self, "_closed", False) or not shiboken6.isValid(self):
                return
            if isinstance(raw, Exception):
                show_toast("error", "读取失败", f"无法解析 JSON 文件: {raw}", parent=self)
                return
            pwd_dlg = _PassphraseDialog("输入备份解密口令", "请输入导出该备份文件时设置的口令：", confirm_mode=False, parent=self)
            if not pwd_dlg.exec():
                return
            passphrase = pwd_dlg.passphrase
            self._backup_busy = True
            show_toast("info", "正在解密恢复", "正在后台校验并解密备份文件…", duration=1500, parent=self)

            def _decrypt_job():
                return decrypt_backup_payload(raw, passphrase)

            def _on_decrypted(entries):
                self._backup_busy = False
                if getattr(self, "_closed", False) or not shiboken6.isValid(self):
                    return
                if isinstance(entries, Exception):
                    show_toast("error", "解密失败", str(entries), parent=self)
                    return
                added = self.plugin.vault.import_plain_entries(entries)
                self.plugin.notify_menu_changed()
                self._reload_groups()
                self.rebuild_list()
                show_toast("success", "恢复完成", f"备份包含 {len(entries)} 条，新增导入 {added} 条令牌", parent=self)

            run_bg(_decrypt_job, "totp_decrypt_backup", _on_decrypted, log_level=None)

        run_bg(_read_job, "totp_read_backup", _on_read, log_level=None)

    def _open_config_dialog(self):
        from ui.components.plugin_config_dialog import PluginConfigDialog

        dlg = PluginConfigDialog(
            PLUGIN_NAME,
            str(PLUGIN_CFG),
            on_saved=self.plugin.apply_settings,
            parent=self,
        )
        dlg.exec()


# =========================================================================
# 插件主体
# =========================================================================


class Plugin:
    @hook
    def start(self, api) -> bool:
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self._dialog: Optional[TotpManagerDialog] = None
        self._reload_cfg()
        TotpClockSync.set_enabled(self.auto_time_sync)
        if self.auto_time_sync:
            TotpClockSync.sync_async()

        vault_path = Path(api.CFG_DIR) / "totp" / "vault.json"
        self.vault = TotpVault(vault_path)
        self._service = TotpReadOnlyService(self)

        # 启动时从主程序 WebVPN 同步数盾密钥（不反向覆盖为空）
        wv = getattr(api, "webvpn", None)
        if wv is not None:
            wv_key = str(getattr(wv, "key", "") or "").strip()
            wv_name = str(getattr(wv, "name", "") or "").strip()
            if wv_key:
                self.vault.sync_from_webvpn(wv_name, wv_key)

        self.sdk.logger_info("插件已加载")
        return True

    def _reload_cfg(self):
        data = _ensure_config()
        gen = data.get("general") or {}
        self.auto_clear_clipboard_sec = max(0, int(gen.get("auto_clear_clipboard_sec", 30) or 0))
        self.expiring_threshold_sec = max(1, int(gen.get("expiring_threshold_sec", 3) or 3))
        self.show_pinned_in_menu = bool(gen.get("show_pinned_in_menu", True))
        self.max_menu_entries = max(1, min(20, int(gen.get("max_menu_entries", 6) or 6)))
        self.auto_time_sync = bool(gen.get("auto_time_sync", True))

    def apply_settings(self):
        self._reload_cfg()
        TotpClockSync.set_enabled(self.auto_time_sync)
        if self.auto_time_sync:
            TotpClockSync.sync_async()
        if self._dialog is not None:
            try:
                if self._dialog.isVisible():
                    self._dialog._refresh_clock_banner()
                    self._dialog._on_tick()
            except RuntimeError:
                self._dialog = None
        self.notify_menu_changed()

    def notify_menu_changed(self):
        api = getattr(self, "api", None)
        parent = getattr(api, "parent", None)
        fn = getattr(parent, "_refresh_dynamic_menus", None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                pass
        pm = getattr(api, "pm", None)
        if pm is not None and callable(getattr(pm, "notify_popover_shortcuts_changed", None)):
            try:
                pm.notify_popover_shortcuts_changed()
            except Exception:
                pass

    def sync_from_webvpn(self, name: str, key: str):
        """主程序保存 WebVPN 密钥后同步到保险库绑定条目。"""
        updated = self.vault.sync_from_webvpn(name, key)
        if updated is not None:
            self.notify_menu_changed()
            if self._dialog is not None:
                try:
                    if self._dialog.isVisible():
                        self._dialog._reload_groups()
                        self._dialog.rebuild_list()
                except RuntimeError:
                    self._dialog = None

    def push_to_webvpn(self, secret: str, account: str = ""):
        """插件内修改 WebVPN 绑定条目后，回写主程序 main.toml 并热更新 api.webvpn。"""
        try:
            norm = normalize_secret(secret)
        except ValueError:
            return
        try:
            main_cfg = self.api.cfg(self.api.MAIN_CFG)
            updates = {"key": norm}
            if account and not str(main_cfg.get("webvpn", "name", "") or "").strip():
                updates["name"] = account
            main_cfg.write_many({"webvpn": updates})
        except Exception as e:
            self.sdk.logger_error(f"回写 main.toml WebVPN 密钥失败: {e}")

        wv = getattr(self.api, "webvpn", None)
        if wv is not None:
            try:
                cur_name = getattr(wv, "name", "") or account
                cur_pwd = getattr(wv, "password", "")
                wv.update_config(cur_name, cur_pwd, norm)
                self.sdk.logger_info("已将 TOTP 绑定密钥同步至主程序 WebVPN")
            except Exception as e:
                self.sdk.logger_error(f"热更新 api.webvpn 密钥失败: {e}")

    def copy_entry_code(self, entry_id: str) -> tuple[bool, str, bool]:
        """生成并复制指定条目的实时口令，返回 (ok, message, is_expiring_soon)。"""
        entry = self.vault.get_by_id(entry_id)
        if entry is None or entry.get("_unreadable") or not entry.get("_secret"):
            return False, "该条目不存在或密钥无法解密", False
        try:
            code, remain, _period = generate_totp(
                entry["_secret"],
                digits=entry["digits"],
                period=entry["period"],
                algorithm=entry["algorithm"],
            )
        except Exception as e:
            return False, f"生成口令失败: {e}", False

        ClipboardGuard.copy_code(
            code,
            clear_after_sec=self.auto_clear_clipboard_sec,
            app=getattr(self.api, "app", None),
        )
        expiring = is_expiring_soon(remain, self.expiring_threshold_sec)
        clear_hint = f"，{self.auto_clear_clipboard_sec}s 后自动清理" if self.auto_clear_clipboard_sec > 0 else ""
        if expiring:
            msg = f"{entry['name']} 口令 {code} 已复制（仅剩 {remain}s 即将刷新{clear_hint}）"
        else:
            msg = f"{entry['name']} 口令 {code} 已复制（剩余 {remain}s{clear_hint}）"
        self.sdk.logger_info(msg)
        return True, msg, expiring

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            return (PLUGIN_PATH / "readme.md").read_text(encoding="utf-8")
        except Exception:
            return "多账号 TOTP 动态口令验证器，支持 DPAPI 加密、二维码导入导出与主程序 WebVPN 双向联动。"

    @hook
    def get_menu(self) -> list[dict]:
        """返回稳定标签菜单项（不含实时变动口令，避免触发右键菜单频繁重建）。"""
        menu = PluginMenu()
        menu.add_func("打开 TOTP 验证器", self.on_setting)
        menu.add_func("导入二维码 / 链接…", self._menu_quick_import)

        if self.show_pinned_in_menu:
            candidates = [
                e for e in self.vault.list_all()
                if not e.get("_unreadable") and (e.get("pinned") or e.get("is_webvpn_link"))
            ]
            for e in candidates[: self.max_menu_entries]:
                eid = e["id"]
                menu.add_func(
                    f"复制：{e['name']}",
                    lambda *_, _id=eid: self.copy_entry_code(_id),
                )
        return menu.get_all()

    @hook
    def get_popover_shortcuts(self) -> list[dict]:
        """向主程序悬浮卡片底部注册 TOTP 验证器入口（仅展示安全元数据，绝不含密钥或口令）。"""
        tip_lines = ["打开 TOTP 验证器"]
        vault = getattr(self, "vault", None)
        entries = vault.list_all() if vault is not None else []
        readable = [e for e in entries if not e.get("_unreadable")]
        unreadable_cnt = len(entries) - len(readable)

        if readable:
            wv_tag = "（含 WebVPN 绑定）" if any(e.get("is_webvpn_link") for e in readable) else ""
            tip_lines.append(f"· 已管理 {len(readable)} 个动态口令账号{wv_tag}")
            pinned_names = [
                str(e.get("name") or "").strip()
                for e in readable
                if e.get("pinned") and str(e.get("name") or "").strip()
            ]
            if pinned_names:
                shown = "、".join(pinned_names[:3])
                if len(pinned_names) > 3:
                    shown += f" 等 {len(pinned_names)} 项"
                tip_lines.append(f"· 置顶令牌：{shown}")
            if unreadable_cnt > 0:
                tip_lines.append(f"· 注意：{unreadable_cnt} 条旧环境条目无法解密")
        elif unreadable_cnt > 0:
            tip_lines.append(f"· 检测到 {unreadable_cnt} 条无法解密的条目，点击查看详情")
        else:
            tip_lines.append("· 暂无令牌，点击可扫码导入或手动添加")

        clock_st = TotpClockSync.get_status()
        if not clock_st.get("enabled", True):
            tip_lines.append("· 时钟校准：使用本机时钟")
        elif clock_st.get("synced"):
            offset = float(clock_st.get("offset_sec", 0.0) or 0.0)
            if abs(offset) < 1.0:
                tip_lines.append("· 时钟校准：已校准（偏差 < 1s）")
            else:
                direction = "慢" if offset > 0 else "快"
                tip_lines.append(f"· 时钟校准：已自动修正（本机{direction} {abs(offset):.1f}s）")
        elif clock_st.get("error"):
            tip_lines.append("· 时钟校准：网络校时失败，暂用本机时钟")

        return [
            {
                "id": "totp_authenticator",
                "label": "TOTP 验证器",
                "icon": FIF.FINGERPRINT,
                "badge": "",
                "tone": "default",
                "tooltip": "\n".join(tip_lines),
                "callback": lambda: self.on_setting(),
            }
        ]

    def _menu_quick_import(self, *_):
        items = run_totp_import_dialog(parent=None, webvpn_mode=False)
        if not items:
            return
        payload = [
            {
                "name": it.name,
                "issuer": it.issuer,
                "account": it.account,
                "group": "默认",
                "secret": it.secret,
                "digits": it.digits,
                "period": it.period,
                "algorithm": it.algorithm,
            }
            for it in items
        ]
        added = self.vault.import_plain_entries(payload)
        self.notify_menu_changed()
        self.sdk.logger_info(f"快捷导入完成：识别 {len(items)} 条，新增 {added} 条")

    @hook
    def on_setting(self, *_):
        existing = getattr(self, "_dialog", None)
        if existing is not None:
            try:
                if existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._dialog = None

        dlg = TotpManagerDialog(self, parent=None)
        self._dialog = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, "_dialog", None) is d:
                inst._dialog = None

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    @hook
    def get_totp_service(self) -> TotpReadOnlyService:
        return self._service

    @hook
    def on_disable(self):
        if self._dialog is not None:
            try:
                self._dialog.close()
            except Exception:
                pass
            self._dialog = None
        self.sdk.logger_info("插件已禁用")

    @hook
    def on_exit(self):
        if self._dialog is not None:
            try:
                self._dialog.close()
            except Exception:
                pass
            self._dialog = None
