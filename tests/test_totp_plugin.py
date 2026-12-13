"""TOTP 插件与共享工具单元测试：URI/Google 迁移码解析、二维码编解码、DPAPI、加密备份、双向同步与只读服务。"""

import base64
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import quote

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QRect, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QAbstractButton, QApplication, QDialog, QMainWindow, QWidget

from src.config import CfgParse
from src.totp_utils import (
    ClipboardGuard,
    ScreenCaptureOverlay,
    build_otpauth_uri,
    decode_qr_from_qimage,
    decrypt_backup_payload,
    dpapi_decrypt,
    dpapi_encrypt,
    encrypt_backup_payload,
    generate_totp,
    normalize_secret,
    parse_google_migration_uri,
    parse_import_text,
    parse_otpauth_uri,
    render_qr_qpixmap,
    run_totp_import_dialog,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))


def _load_totp_module():
    path = PLUGINS_DIR / "TOTP验证器" / "main.py"
    spec = importlib.util.spec_from_file_location("test_totp_plugin_mod", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


totp_mod = _load_totp_module()


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _pb_int(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def test_otpauth_uri_roundtrip_and_totp_generation():
    secret = "JBSWY3DPEHPK3PXP"
    uri = build_otpauth_uri(
        name="GitHub",
        secret=secret,
        issuer="GitHub",
        account="alice@example.com",
        digits=6,
        period=30,
        algorithm="SHA1",
    )
    parsed = parse_otpauth_uri(uri)
    assert parsed is not None
    assert parsed.secret == secret
    assert parsed.issuer == "GitHub"
    assert parsed.account == "alice@example.com"
    assert parsed.digits == 6
    assert parsed.period == 30
    assert parsed.algorithm == "SHA1"

    code, remain, period = generate_totp(secret, at_time=59)
    assert len(code) == 6 and code.isdigit()
    assert remain == 1 and period == 30
    assert normalize_secret("jbsw-y3dp ehpk 3pxp") == secret


def test_google_migration_protobuf_decoder():
    sec1 = base64.b32decode("JBSWY3DPEHPK3PXP")
    sec2 = base64.b32decode("GEZDGNBVGY3TQOJQ")
    otp1 = (
        _pb_bytes(1, sec1)
        + _pb_bytes(2, b"STU:24sanzhang")
        + _pb_bytes(3, b"STU")
        + _pb_int(4, 1)  # SHA1
        + _pb_int(5, 1)  # 6 digits
        + _pb_int(6, 2)  # TOTP
    )
    otp2 = (
        _pb_bytes(1, sec2)
        + _pb_bytes(2, b"alice@github.com")
        + _pb_bytes(3, b"GitHub")
        + _pb_int(4, 2)  # SHA256
        + _pb_int(5, 2)  # 8 digits
        + _pb_int(6, 2)  # TOTP
    )
    hotp_skip = (
        _pb_bytes(1, sec1)
        + _pb_bytes(2, b"hotp-item")
        + _pb_int(6, 1)  # HOTP -> should be skipped
    )
    payload = _pb_bytes(1, otp1) + _pb_bytes(1, otp2) + _pb_bytes(1, hotp_skip)
    uri = "otpauth-migration://offline?data=" + quote(base64.b64encode(payload).decode("ascii"))

    entries = parse_google_migration_uri(uri)
    assert len(entries) == 2
    assert entries[0].secret == "JBSWY3DPEHPK3PXP"
    assert entries[0].issuer == "STU"
    assert entries[0].account == "24sanzhang"
    assert entries[0].digits == 6 and entries[0].algorithm == "SHA1"
    assert entries[1].secret == "GEZDGNBVGY3TQOJQ"
    assert entries[1].digits == 8 and entries[1].algorithm == "SHA256"

    # parse_import_text 也能识别迁移码与纯密钥
    mixed = parse_import_text(f"{uri}\nJBSWY3DPEHPK3PXP\n")
    assert len(mixed) == 3


def test_qr_render_and_decode_roundtrip_without_pil_or_numpy(qapp):
    uri = "otpauth://totp/STU:24sanzhang?secret=JBSWY3DPEHPK3PXP&issuer=STU"
    pm = render_qr_qpixmap(uri, scale=6, border=4)
    assert not pm.isNull()
    decoded = decode_qr_from_qimage(pm.toImage())
    assert uri in decoded


def test_encrypted_backup_roundtrip_and_tamper_rejection():
    entries = [
        {"name": "汕大 WebVPN", "secret": "JBSWY3DPEHPK3PXP", "issuer": "STU", "account": "24test", "digits": 6, "period": 30}
    ]
    enc = encrypt_backup_payload(entries, "StrongPass123!")
    assert enc["format"] == "touda-totp-backup"
    assert decrypt_backup_payload(enc, "StrongPass123!") == entries

    with pytest.raises(ValueError):
        decrypt_backup_payload(enc, "WrongPass")

    tampered = dict(enc)
    ct = bytearray(base64.b64decode(tampered["ciphertext"]))
    ct[0] ^= 0xFF
    tampered["ciphertext"] = base64.b64encode(bytes(ct)).decode("ascii")
    with pytest.raises(ValueError):
        decrypt_backup_payload(tampered, "StrongPass123!")


def test_dpapi_roundtrip_and_corrupted_blob():
    enc = dpapi_encrypt("JBSWY3DPEHPK3PXP")
    assert enc.startswith(("dpapi:", "b64:"))
    assert dpapi_decrypt(enc) == "JBSWY3DPEHPK3PXP"

    with pytest.raises(ValueError):
        dpapi_decrypt("dpapi:not-valid-dpapi-blob!!!")


def test_vault_self_healing_webvpn_sync_and_readonly_service(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        main_toml = tmp / "main.toml"
        main_toml.write_text('[webvpn]\nname = "24sanzhang"\nkey = "JBSWY3DPEHPK3PXP"\n', encoding="utf-8")

        # 预先写入一个损坏的旧 DPAPI WebVPN 绑定条目，验证插件启动自愈不崩溃
        vault_file = tmp / "totp" / "vault.json"
        vault_file.parent.mkdir(parents=True, exist_ok=True)
        vault_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "entries": [
                        {
                            "id": "legacy-webvpn",
                            "name": "汕大 WebVPN",
                            "issuer": "STU WebVPN",
                            "account": "24sanzhang",
                            "group": "校园",
                            "secret_enc": "dpapi:AAAA",
                            "digits": 6,
                            "period": 30,
                            "algorithm": "SHA1",
                            "pinned": True,
                            "is_webvpn_link": True,
                            "created_at": 1700000000,
                            "updated_at": 1700000000,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        fake_wv = MagicMock()
        fake_wv.name = "24sanzhang"
        fake_wv.password = "pwd"
        fake_wv.key = "JBSWY3DPEHPK3PXP"

        class FakeAPI:
            wifi = None
            webvpn = fake_wv
            cfg = CfgParse
            VERSION = "test"
            CFG_DIR = str(tmp)
            MAIN_CFG = str(main_toml)
            LINKS_CFG = str(tmp / "links.toml")
            logger = MagicMock()
            app = qapp
            parent = None

        plg = totp_mod.Plugin()
        assert plg.start(FakeAPI()) is True

        # 只读服务应成功取码且绝不泄露任何密钥字段
        svc = plg.get_totp_service()
        res = svc.get_code("webvpn")
        assert res is not None
        assert len(res["code"]) == 6 and res["code"].isdigit()
        for forbidden in ("secret", "_secret", "secret_enc"):
            assert forbidden not in res
        for meta in svc.list_entries():
            for forbidden in ("secret", "_secret", "secret_enc"):
                assert forbidden not in meta

        # 反向同步：插件内修改绑定密钥应回写 main.toml 并热更新 webvpn
        plg.push_to_webvpn("GEZDGNBVGY3TQOJQ", "24sanzhang")
        assert CfgParse(str(main_toml)).get("webvpn", "key") == "GEZDGNBVGY3TQOJQ"
        fake_wv.update_config.assert_called_with("24sanzhang", "pwd", "GEZDGNBVGY3TQOJQ")

        # 菜单标题必须稳定（不包含 6 位实时口令）
        menu = plg.get_menu()
        labels = [m["function"] for m in menu]
        assert "打开 TOTP 验证器" in labels
        assert any(lbl == "复制：汕大 WebVPN" for lbl in labels)
        assert not any(res["code"] in lbl for lbl in labels)

        # 离屏构建管理面板无异常
        dlg = totp_mod.TotpManagerDialog(plg)
        dlg.rebuild_list()
        dlg.close()
        plg.on_disable()


def test_clipboard_guard_clears_only_when_unchanged(qapp):
    cb = qapp.clipboard()
    ClipboardGuard.copy_code("654321", clear_after_sec=60, app=qapp)
    assert cb.text() == "654321"

    # 若用户复制了其他内容，超时回调不得误清
    cb.setText("user_other_text")
    ClipboardGuard._on_timeout()
    assert cb.text() == "user_other_text"

    # 若剪贴板仍为该口令，超时回调应清空
    ClipboardGuard.copy_code("112233", clear_after_sec=60, app=qapp)
    ClipboardGuard._on_timeout()
    assert cb.text() == ""
    ClipboardGuard.cancel()


def test_screen_capture_overlay_modal_and_hidpi_crop(qapp):
    ov = ScreenCaptureOverlay(parent=None)
    assert isinstance(ov, QDialog)
    assert ov.windowModality() == Qt.ApplicationModal
    assert not ov.testAttribute(Qt.WA_DeleteOnClose)

    # 模拟 2x 高 DPI 截屏缓冲，验证 _to_pixmap_rect 按物理像素精确换算
    pm = QPixmap(200, 100)
    pm.setDevicePixelRatio(2.0)
    pm.fill(QColor(0, 0, 0))
    painter = QPainter(pm)
    painter.fillRect(QRect(50, 25, 40, 20), QColor(255, 0, 0))
    painter.end()
    ov._full_pixmap = pm

    phys = ov._to_pixmap_rect(QRect(50, 25, 40, 20))
    assert phys == QRect(100, 50, 80, 40)
    cropped = pm.copy(phys).toImage()
    assert cropped.pixelColor(10, 10).getRgb()[:3] == (255, 0, 0)
    ov.close()


def test_run_totp_import_dialog_screen_capture_from_modal_and_mainwindow(qapp):
    from ui.components.frameless_dialog import FramelessDialog

    uri = "otpauth://totp/STU:24sanzhang?secret=JBSWY3DPEHPK3PXP&issuer=STU"
    qr_img = render_qr_qpixmap(uri, scale=6, border=4).toImage()

    class _FakeAcceptOverlay(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setWindowModality(Qt.ApplicationModal)
            self.captured_image = qr_img

        def exec(self):
            return QDialog.Accepted

    class _FakeCancelOverlay(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setWindowModality(Qt.ApplicationModal)
            self.captured_image = None

        def exec(self):
            return QDialog.Rejected

    # 1. 从模态 FramelessDialog（模拟 TotpManagerDialog.exec()）启动扫码导入：不崩溃、不误删 dlg、成功识别二维码
    outer = FramelessDialog()
    captured_entries = []
    cb_errors: list[BaseException] = []

    def _find_screen_btn(dlg_widget):
        for btn in dlg_widget.findChildren(QAbstractButton):
            if btn.text() == "屏幕框选扫码":
                return btn
        return None

    def _trigger_import():
        def _click_screen():
            try:
                active = QApplication.activeModalWidget()
                assert isinstance(active, FramelessDialog) and active is not outer
                btn = _find_screen_btn(active)
                assert btn is not None
                btn.click()
            except BaseException as exc:
                cb_errors.append(exc)
                active = QApplication.activeModalWidget()
                if isinstance(active, QDialog):
                    active.reject()

        QTimer.singleShot(40, _click_screen)
        try:
            with patch("src.totp_utils.ScreenCaptureOverlay", _FakeAcceptOverlay):
                res = run_totp_import_dialog(parent=outer, webvpn_mode=False)
                captured_entries.extend(res)
            assert shiboken6.isValid(outer)
            assert outer.windowOpacity() == pytest.approx(1.0)
        except BaseException as exc:
            cb_errors.append(exc)
        finally:
            if shiboken6.isValid(outer):
                outer.accept()

    QTimer.singleShot(30, _trigger_import)
    outer.exec()
    assert not cb_errors, f"modal capture callback error: {cb_errors[0]!r}"
    assert len(captured_entries) == 1
    assert captured_entries[0].secret == "JBSWY3DPEHPK3PXP"

    # 2. 从非模态 QMainWindow（模拟 SettingsWindow）启动扫码并取消：恢复窗口可见与 dlg 透明度且保持有效
    mw = QMainWindow()
    child = QWidget(mw)
    mw.setCentralWidget(child)
    mw.show()
    qapp.processEvents()

    import_dlg_ref = []
    cancel_errors: list[BaseException] = []

    def _click_screen_then_close():
        try:
            active = QApplication.activeModalWidget()
            assert isinstance(active, FramelessDialog)
            import_dlg_ref.append(active)
            btn = _find_screen_btn(active)
            assert btn is not None
            btn.click()
        except BaseException as exc:
            cancel_errors.append(exc)
            active = QApplication.activeModalWidget()
            if isinstance(active, QDialog):
                active.reject()
            return

        def _verify_restored_and_reject():
            try:
                dlg_obj = import_dlg_ref[0]
                assert shiboken6.isValid(dlg_obj)
                assert dlg_obj.windowOpacity() == pytest.approx(1.0)
                assert mw.isVisible()
            except BaseException as exc:
                cancel_errors.append(exc)
            finally:
                dlg_obj = import_dlg_ref[0]
                if shiboken6.isValid(dlg_obj):
                    dlg_obj.reject()

        QTimer.singleShot(320, _verify_restored_and_reject)

    QTimer.singleShot(40, _click_screen_then_close)
    with patch("src.totp_utils.ScreenCaptureOverlay", _FakeCancelOverlay):
        res_cancel = run_totp_import_dialog(parent=child, webvpn_mode=True)
    assert not cancel_errors, f"cancel capture callback error: {cancel_errors[0]!r}"
    assert res_cancel == []
    assert mw.isVisible()
    mw.close()
