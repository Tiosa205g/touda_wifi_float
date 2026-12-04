
import base64
import time
import pluggy
import requests
from bs4 import BeautifulSoup
from pathlib import Path
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl, QTimer
from PySide6.QtWidgets import QWidget, QVBoxLayout

from plugin_sdk import PluginSDK, PluginMenu
from src.touda import run_bg

PLUGIN_NAME = '汕大服务号插件'
PLUGIN_VERSION = '1.0.1'
PLUGIN_AUTHOR = 'tiosa'
PLUGIN_PATH = Path(__file__).parent

# 使用与主程序一致的标识
hook = pluggy.HookimplMarker("toudawifi") # 不能变动

class SDK(PluginSDK):
    """继承公共 PluginSDK，增加插件特有方法"""

    def get_sub(self) -> dict:
        return {'username': self.api.wifi.name, 'pwd': self.api.wifi.password}

    def get_current_account(self) -> dict:
        """返回当前配置的账号（{'name':xxx,'pwd':xxx}），不一定已登录"""
        main = self.api.cfg(self.api.MAIN_CFG)
        current = self.api.cfg(
            f"{self.api.CFG_DIR}\\account_{main.get('main','current_account',0)}.toml"
        )
        name = current.get('setting', 'name', '')
        password = base64.b64decode(
            current.get('setting', 'password', '').encode('utf-8')
        ).decode('utf-8')
        return {'name': name, 'pwd': password}
class Plugin:  # 类名固定为 Plugin，不能变动，否则无法识别
    # 登录态缓存有效期（秒）：主程序每次打开右键菜单都会重建插件菜单，
    # 缓存避免每次都同步请求网络（最多阻塞 timeout 秒）
    LOGIN_STATE_TTL = 180

    @hook
    def start(self,api) -> bool:
        """插件加载时执行,传api包含已实例化的wifi和webvpn类"""
        self.api = api
        self.sdk = SDK(self.api)
        self.session = requests.session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({'User-Agent':'Mozilla/5.0 (Linux; Android 14; ALP-AN00 Build/HONORALP-AN00T; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/138.0.7204.180 Mobile Safari/537.36 XWEB/1380267 MMWEBID/20250804 MMWEBID/6729 MicroMessenger/8.0.63.2920(0x28003F3C) WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64',
                                     'Content-Type':'application/x-www-form-urlencoded'})
        self._login_cache = {'name': None, 'ok': False, 'ts': 0.0}
        self._checking_login = False
        self._action_busy = False
        self._disabled = False
        QTimer.singleShot(2500, self._warmup_login_cache)
        return True # 返回true才会视为有效插件
    @hook
    def on_disable(self):
        self._disabled = True
        self.sdk.logger_info(f'{PLUGIN_NAME}禁用')
    @hook
    def get_name(self)->str:
        """获取插件名字"""
        return PLUGIN_NAME
    @hook
    def get_description(self)->str:
        """获取插件描述,支持markdown"""
        try:
            with open(PLUGIN_PATH/'readme.md',encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            self.sdk.logger_error(f'出错啦:{e}')
    @hook
    def get_menu(self)->list[dict]:
        """获取插件的菜单信息（仅读取缓存，过期时后台异步刷新，绝不阻塞右键菜单）"""
        menu = PluginMenu()
        acc = self.sdk.get_current_account()
        name = acc['name']
        pwd = acc['pwd']
        openid = self.get_encode_openid(name)
        if self._is_login_cached(name):
            url_card = f'http://wechat.stu.edu.cn/wechat/smartcard/index?openid={openid}'
            url_net = f'http://wechat.stu.edu.cn/wechat/stu_netms_service/stu_netms.aspx?openid={openid}'
            menu.add_funcs([
                {'function':'进入一卡通页面',
                 'object': (lambda *_, url=url_card: QDesktopServices.openUrl(QUrl(url)))},
                {'function':'进入网络服务页面',
                 'object': (lambda *_, url=url_net: QDesktopServices.openUrl(QUrl(url)))},
                {'function':'解绑',
                 'object': (lambda *_, name=name: self.unbind_wechat(name))}
            ])

        else:
            menu.add_func('绑定账号', lambda *_, name=name, pwd=pwd: self.auth_wechat(name,pwd))
        return menu.get_all()
    
    def get_encode_openid(self,name:str)->str:
        """获取base64编码后的用户名，并去除等号，用于伪造一个openid并确保安全问题"""
        if not name:
            self.sdk.logger_error('非法用户名')
            return ''
        return base64.urlsafe_b64encode(name.encode()).decode('utf-8').rstrip('=')

    def _warmup_login_cache(self):
        if self._disabled:
            return
        name = self.sdk.get_current_account().get('name', '')
        if name:
            self._refresh_login_async(name)

    def _notify_menu_refresh(self):
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, '_refresh_dynamic_menus', None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                pass

    def _is_login_cached(self, name: str) -> bool:
        """仅读内存缓存；缓存缺失或过期时异步触发刷新，避免阻塞菜单弹出"""
        now = time.time()
        same_user = (self._login_cache['name'] == name)
        if same_user and now - self._login_cache['ts'] < self.LOGIN_STATE_TTL:
            return self._login_cache['ok']
        if name:
            self._refresh_login_async(name)
        return self._login_cache['ok'] if same_user else False

    def _fetch_login_state(self, name: str) -> bool:
        open_id = self.get_encode_openid(name)
        r = self.session.get(
            url=f'http://wechat.stu.edu.cn/wechat/login/login?source_type=dorm_information&openid={open_id}',
            timeout=3,
        )
        return r.status_code == 200 and r.text.find('登录') == -1

    def _refresh_login_async(self, name: str):
        if self._checking_login or not name or self._disabled:
            return
        self._checking_login = True

        def job():
            return self._fetch_login_state(name)

        def on_done(result):
            self._checking_login = False
            if self._disabled:
                return
            ok = False if isinstance(result, Exception) else bool(result)
            if isinstance(result, Exception):
                self.sdk.logger_error(f'查询登录态失败: {result}')
            prev_name = self._login_cache['name']
            prev_ok = self._login_cache['ok']
            self._login_cache = {'name': name, 'ok': ok, 'ts': time.time()}
            if prev_name != name or prev_ok != ok:
                self._notify_menu_refresh()

        run_bg(job, '汕大服务号登录态查询', on_done)

    def is_login(self,name:str)->bool:
        """同步查询登录态（保留供外部调用）"""
        now = time.time()
        if (self._login_cache['name'] == name
                and now - self._login_cache['ts'] < self.LOGIN_STATE_TTL):
            return self._login_cache['ok']
        ok = False
        try:
            ok = self._fetch_login_state(name)
        except Exception as e:
            self.sdk.logger_error(f'查询登录态失败: {e}')
        self._login_cache = {'name': name, 'ok': ok, 'ts': time.time()}
        return ok

    def _invalidate_login_cache(self):
        """绑定/解绑后调用，让下次菜单构建重新查询登录态"""
        self._login_cache = {'name': None, 'ok': False, 'ts': 0.0}

    def auth_wechat(self,name:str,pwd:str):
        """使用伪造openid进行登录并绑定（后台执行）"""
        if self._action_busy:
            return
        self._action_busy = True
        open_id = self.get_encode_openid(name)

        def job():
            r = self.session.post(
                url='http://wechat.stu.edu.cn/wechat/login/login_verify',
                data={
                    'ldap_account': name,
                    'ldap_password': pwd,
                    'btn_ok': '登录',
                    'source_type': 'dorm_information',
                    'openid': open_id,
                },
                timeout=3,
            )
            return r.status_code == 200 and r.text.find('成功') != -1

        def on_done(result):
            self._action_busy = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f'绑定请求失败: {result}')
                self.sdk.show_message(PLUGIN_NAME, f'绑定失败: {result}')
                return
            if result:
                self._login_cache = {'name': name, 'ok': True, 'ts': time.time()}
                self._notify_menu_refresh()
                self.sdk.show_message(PLUGIN_NAME, '绑定成功')
            else:
                self._invalidate_login_cache()
                self.sdk.show_message(PLUGIN_NAME, '绑定失败，请检查账号或密码')

        run_bg(job, '汕大服务号绑定', on_done)

    def unbind_wechat(self,name:str):
        """将伪造openid取消绑定（后台执行）"""
        if self._action_busy:
            return
        self._action_busy = True
        open_id = self.get_encode_openid(name)

        def job():
            r = self.session.get(
                url=f'http://wechat.stu.edu.cn/wechat/ldap_openid_ok.aspx?openid={open_id}',
                timeout=3,
            )
            if r.status_code != 200:
                return False

            soup = BeautifulSoup(r.text, 'lxml')
            vs_el = soup.find('input', attrs={'type': 'hidden', 'name': '__VIEWSTATE'})
            ev_el = soup.find('input', attrs={'type': 'hidden', 'name': '__EVENTVALIDATION'})
            if vs_el is None or ev_el is None:
                return False
            __VIEWSTATE = vs_el.get('value', '')
            __EVENTVALIDATION = ev_el.get('value', '')

            r = self.session.post(
                url=f'http://wechat.stu.edu.cn/wechat/ldap_openid_ok.aspx?openid={open_id}',
                data={
                    '__VIEWSTATE': __VIEWSTATE,
                    '__EVENTVALIDATION': __EVENTVALIDATION,
                    'Btn_cancel_bind': '',
                },
                timeout=3,
            )
            return r.status_code == 200 and r.text.find('取消绑定成功') != -1

        def on_done(result):
            self._action_busy = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f'解绑请求失败: {result}')
                self.sdk.show_message(PLUGIN_NAME, f'解绑失败: {result}')
                return
            if result:
                self._login_cache = {'name': name, 'ok': False, 'ts': time.time()}
                self._notify_menu_refresh()
                self.sdk.show_message(PLUGIN_NAME, '取消绑定成功')
            else:
                self._invalidate_login_cache()
                self.sdk.show_message(PLUGIN_NAME, '解绑失败')

        run_bg(job, '汕大服务号解绑', on_done)
