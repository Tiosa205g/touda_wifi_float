import ast
import pluggy
import os
import sys
import importlib.util
from .config import CfgParse
from .logging_config import logger


class Api:
    """通过start返回给插件的类，可以调用已实例化的类"""
    def __init__(self,wifi,webvpn,version,cfg_dir,main_cfg,links_cfg,app=None,parent=None):
        self.wifi = wifi
        self.webvpn = webvpn
        self.cfg = CfgParse
        self.VERSION = version
        self.CFG_DIR = cfg_dir
        self.MAIN_CFG = main_cfg
        self.LINKS_CFG = links_cfg
        self.logger = logger
        self.app = app
        self.parent = parent
        self.pm = None

    def get_totp_code(self, query: str) -> dict | None:
        """跨插件安全取码接口（只读）：返回实时口令与剩余秒数，绝不暴露明文密钥。"""
        if self.pm is None:
            return None
        svc = self.pm.get_totp_service()
        if svc is None or not callable(getattr(svc, "get_code", None)):
            return None
        try:
            return svc.get_code(query)
        except Exception:
            logger.exception("调用跨插件 TOTP 取码服务失败")
            return None

    def list_totp_entries(self) -> list[dict]:
        """跨插件列出 TOTP 条目安全元数据（不含密钥）。"""
        if self.pm is None:
            return []
        svc = self.pm.get_totp_service()
        if svc is None or not callable(getattr(svc, "list_entries", None)):
            return []
        try:
            return list(svc.list_entries() or [])
        except Exception:
            logger.exception("列出 TOTP 条目元数据失败")
            return []

    def get_proxy_status(self):
        """查询当前已启用 WebVPN 代理插件的生效状态快照（ProxyEffectiveStatus | None）。"""
        if self.pm is None:
            return None
        return self.pm.get_proxy_status()

    def get_plugin(self, pid: str) -> object | None:
        """按插件 ID 获取当前已启用的插件实例（未启用或不存在返回 None）。"""
        if self.pm is None:
            return None
        return self.pm.get_plugin_object(pid)

    def get_sso_service(self) -> object | None:
        """跨插件获取只读/安全的 STU CAS SSO 同步服务对象（若无返回 None）。"""
        if self.pm is None:
            return None
        return self.pm.get_sso_service()

    def get_sso_status(self) -> dict | None:
        """跨插件查询当前 SSO 同步安全状态快照（不含明文密码或 Cookie）。"""
        svc = self.get_sso_service()
        fn = getattr(svc, "get_status", None) if svc is not None else None
        if not callable(fn):
            return None
        try:
            st = fn()
            return dict(st) if isinstance(st, dict) else None
        except Exception:
            logger.exception("获取 SSO 同步状态快照失败")
            return None

    def get_network_env(self) -> dict:
        """获取主程序当前网络环境（mode / on_campus / in_proxy_mode）。"""
        parent = self.parent
        fn = getattr(parent, "get_network_env", None)
        if callable(fn):
            try:
                env = fn()
                if isinstance(env, dict):
                    return env
            except Exception:
                pass
        return {"mode": "auto", "on_campus": True, "in_proxy_mode": False}
# 1. 定义钩子规范（插件需实现的接口）
hook = pluggy.HookspecMarker("toudawifi")

class PluginSpec:
    @hook
    def start(self,api)->bool:
        """插件加载时执行,插件返回true才能被认为正确加载"""
    @hook
    def get_name(self)->str:
        """获取插件名字"""
    @hook
    def get_description(self)->str:
        """获取插件描述,支持markdown"""
    @hook
    def get_menu(self)->list[dict]: # list[功能 - function]
        """获取插件的菜单信息,需要返回list[{'function':'功能名','object':callable函数}]"""
    @hook
    def on_setting(self):
        """当设置按钮被点击"""
    @hook
    def on_disable(self):
        """当插件被禁用时"""
    @hook
    def on_exit(self):
        """程序退出时调用"""
    @hook
    def get_traffic_stats(self) -> dict | None:
        """可选：向主程序提供插件实时流量统计快照（需支持在后台采集线程安全调用）"""
    @hook
    def get_guide_section(self, context: dict) -> dict | None:
        """可选：向主程序「新手引导」指定步骤内嵌额外配置区块。

        context 包含 parent、guide、config_dir、has_step_input、
        get_step_credentials、save_step_config、on_state_changed、on_height_changed 等回调。
        返回 dict（含 id/step/order/title/subtitle/icon/widget/collapsible/expanded/header_actions）
        或返回 None 表示不扩展。
        """
    @hook
    def get_totp_service(self) -> object | None:
        """可选：向主程序与其他插件提供只读 TOTP 取码与 WebVPN 密钥同步服务"""
    @hook
    def get_sso_service(self) -> object | None:
        """可选：向主程序与其他插件提供 STU CAS SSO 登录态安全同步服务"""
    @hook
    def get_parent_id(self) -> str | None:
        """可选：声明附属插件所属的主插件 ID（如 'WebVPN代理'）"""
    @hook
    def on_parent_state_changed(self, parent_id: str, enabled: bool):
        """可选：当所属主插件运行时启用或禁用时收到通知"""
    @hook
    def get_proxy_status(self) -> dict | None:
        """可选：向主程序与其他插件提供代理运行与接管状态快照"""
    @hook
    def on_network_env_changed(self, env: dict):
        """可选：当主程序网络环境（校内/校外/网络模式）变化时收到通知"""
    @hook
    def on_account_changed(self, account: dict):
        """可选：当主程序当前激活账号切换或凭据更新时收到通知（不含明文密码）"""
    @hook
    def control_proxy(self, action: str, value=None, on_done=None) -> bool:
        """可选：供主程序浮卡等快捷入口在主线程发起代理模式切换或开关控制"""
    @hook
    def get_popover_shortcuts(self) -> list[dict]:
        """可选：向主程序悬浮卡片底部右下角注册快捷入口与状态角标。

        每项格式：{'id': str, 'label': str, 'icon': FluentIconBase | None,
        'badge': str, 'tone': str, 'tooltip': str, 'callback': callable}。
        """


# ── 插件发现 ──

def _plugin_id(plugin_root: str, dir_path: str) -> str:
    """插件唯一标识 = 相对插件根目录的路径（正斜杠分隔）"""
    rel = os.path.relpath(dir_path, plugin_root)
    return rel.replace(os.sep, "/")


def _load_plugin_module(rec: dict) -> dict:
    """按需导入单个插件的 main.py，并填充 rec['module'] / rec['cls'] / rec['error']。"""
    main_py_path = rec['main_py']
    root = rec['dir']
    module_name = f"plugin_{root.replace(os.sep, '_')}"
    rec['error'] = None
    try:
        spec = importlib.util.spec_from_file_location(module_name, main_py_path)
        if not spec or not spec.loader:
            rec['error'] = '无效的插件文件'
            return rec
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        if not hasattr(module, "Plugin"):
            rec['error'] = '未找到 Plugin 类'
        elif not isinstance(module.Plugin, type):
            rec['error'] = 'Plugin 不是类'
        else:
            rec['module'] = module
            rec['cls'] = module.Plugin
            rec['deferred'] = False
            logger.info(f"已发现插件：{rec['id']}（来自 {main_py_path}）")
    except Exception as e:
        rec['error'] = f'导入失败: {e}'
        logger.info(f"加载插件失败 {main_py_path}：{str(e)}")
    return rec


def _peek_plugin_parent_id_static(rec: dict) -> str:
    """静态 AST 读取附属插件声明的 PARENT_PLUGIN_ID。"""
    try:
        src_text = open(rec['main_py'], 'r', encoding='utf-8').read()
        tree = ast.parse(src_text)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == 'PARENT_PLUGIN_ID':
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            return node.value.value.strip().replace(os.sep, '/')
    except Exception:
        pass
    return ''


def _peek_plugin_meta_static(rec: dict) -> tuple[str, str]:
    """静态 AST 读取禁用插件名称与 readme.md 简介，避免导入未启用插件的模块与依赖。"""
    name = rec['id']
    desc = ''
    try:
        src_text = open(rec['main_py'], 'r', encoding='utf-8').read()
        tree = ast.parse(src_text)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == 'PLUGIN_NAME':
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            name = node.value.value.strip() or name
    except Exception:
        pass
    for fname in ('readme.md', 'README.md'):
        p = os.path.join(rec['dir'], fname)
        if os.path.isfile(p):
            try:
                desc = open(p, 'r', encoding='utf-8').read()
                break
            except Exception:
                pass
    return name, desc


def discover_plugins(plugin_root: str, skip_import_ids: set[str] | None = None) -> list[dict]:
    """
    递归遍历插件根目录下的所有子目录，导入其中的 main.py。

    当 skip_import_ids 提供时，集合内的已禁用插件跳过 exec_module（标记 deferred=True），
    减少未启用插件带来的启动耗时与内存占用；启用时再按需动态导入。
    """
    abs_root = os.path.abspath(plugin_root)
    if abs_root not in sys.path:
        sys.path.insert(0, abs_root)

    skip_set = set(skip_import_ids) if skip_import_ids else set()
    records = []
    for root, dirs, files in os.walk(plugin_root):
        if "main.py" not in files:
            continue
        main_py_path = os.path.join(root, "main.py")
        pid = _plugin_id(plugin_root, root)
        rec = {
            'id': pid,
            'dir': root,
            'main_py': main_py_path,
            'module': None,
            'cls': None,
            'error': None,
            'deferred': False,
        }
        if pid in skip_set:
            rec['deferred'] = True
            records.append(rec)
            continue
        _load_plugin_module(rec)
        records.append(rec)
    return records


# 3. 初始化插件管理器并加载所有插件
class Manager:
    def __init__(self,wifi,webvpn,version,cfg_dir,main_cfg,links_cfg,app=None,parent=None):
        self.api = Api(wifi,webvpn,version,cfg_dir,main_cfg,links_cfg,app,parent)
        self.api.pm = self
        # 创建插件管理器并注册钩子规范
        self.pm = pluggy.PluginManager("toudawifi")
        self.pm.add_hookspecs(PluginSpec)

        self._main_cfg = main_cfg
        # id -> 发现记录（含未启动/禁用/失败的插件）
        self._registry: dict[str, dict] = {}
        # 运行中的插件（保持旧字段兼容：name/description/object）
        self.plugins: list[dict] = []
        # 用户禁用的插件元数据（未 start，仅用于界面展示）
        self._disabled_meta: dict[str, dict] = {}
        # 加载/启动失败的插件及原因
        self._errors: dict[str, str] = {}
        # id -> 声明的父插件 id（附属插件）
        self._parent_ids: dict[str, str] = {}

        disabled_ids = self._load_disabled_ids()
        discovered = discover_plugins("./plugins", skip_import_ids=disabled_ids)
        for rec in discovered:
            self._parent_ids[rec['id']] = self._probe_parent_id(rec)
        # 确保主插件先于其附属插件启动，保持同层发现顺序不变
        discovered.sort(key=lambda r: 1 if self._parent_ids.get(r['id']) else 0)

        # 加载 plugins 目录下所有子目录中的 main.py 插件（已禁用插件跳过模块执行，按需懒加载）
        for rec in discovered:
            pid = rec['id']
            self._registry[pid] = rec
            if pid in disabled_ids:
                # 用户禁用：不导入模块、不 start，仅静态探测展示名称与简介
                name, desc = self._probe_meta(rec)
                self._disabled_meta[pid] = {'name': name, 'description': desc}
                logger.info(f'插件已被禁用，跳过加载：{pid}')
                continue
            if rec['cls'] is None:
                # 导入失败：记录错误，界面可显示
                self._errors[pid] = rec['error'] or '未知错误'
                continue
            ok, err = self._start_plugin(pid)
            if not ok:
                self._errors[pid] = err

        logger.info(f'已加载的有效插件列表:{self.plugins}')

    # ── 内部：启动/探测 ──

    def _ensure_parent_ids(self) -> dict[str, str]:
        parent_ids = getattr(self, '_parent_ids', None)
        if parent_ids is None:
            parent_ids = {}
            self._parent_ids = parent_ids
        return parent_ids

    def _probe_parent_id(self, rec: dict, instance=None) -> str:
        """获取插件声明的父插件 ID（优先运行实例钩子，其次模块常量，最后静态 AST）。"""
        if instance is not None and callable(getattr(instance, 'get_parent_id', None)):
            try:
                val = instance.get_parent_id()
                if isinstance(val, str) and val.strip():
                    return val.strip().replace(os.sep, '/')
            except Exception:
                pass
        mod = rec.get('module')
        if mod is not None:
            raw = getattr(mod, 'PARENT_PLUGIN_ID', None)
            if isinstance(raw, str) and raw.strip():
                return raw.strip().replace(os.sep, '/')
        return _peek_plugin_parent_id_static(rec)

    def _probe_meta(self, rec: dict) -> tuple:
        """未启动的插件探测名称与简介（延迟导入态优先静态读取，避免加载模块）"""
        if rec.get('cls') is None:
            return _peek_plugin_meta_static(rec)
        name, desc = rec['id'], ''
        try:
            inst = rec['cls']()
            try:
                name = inst.get_name() or rec['id']
            except Exception:
                pass
            try:
                desc = inst.get_description() or ''
            except Exception:
                pass
        except Exception:
            pass
        return name, desc

    def _ensure_plugin_loaded(self, pid: str) -> tuple[bool, str]:
        """若插件处于延迟跳过导入态，则在启用前动态导入其 main.py。"""
        rec = self._registry.get(pid)
        if not rec:
            return False, '插件不存在'
        if rec.get('cls') is not None:
            return True, ''
        if rec.get('deferred'):
            _load_plugin_module(rec)
        if rec.get('cls') is None:
            return False, rec.get('error') or '插件导入失败'
        return True, ''

    def _start_plugin(self, pid: str) -> tuple:
        """实例化并启动插件，成功后注册进 pluggy。返回 (ok, error_msg)"""
        ok_load, load_err = self._ensure_plugin_loaded(pid)
        if not ok_load:
            return False, load_err
        rec = self._registry.get(pid)
        if not rec or rec['cls'] is None:
            return False, '插件不存在或导入失败'
        try:
            instance = rec['cls']()
        except Exception as e:
            logger.exception(f'插件 {pid} 实例化失败')
            return False, f'实例化失败: {e}'
        try:
            ok = instance.start(self.api)
        except Exception as e:
            logger.exception(f'插件 {pid} 的 start 方法异常')
            return False, f'启动异常: {e}'
        if not ok:
            # start 返回 False → 释放插件自身资源（保持与旧逻辑一致）
            try:
                if callable(getattr(instance, 'on_disable', None)):
                    instance.on_disable()
            except Exception:
                logger.exception(f'插件 {pid} 的 on_disable 异常')
            return False, '插件启动失败（start 返回 False）'
        try:
            name = instance.get_name()
            description = instance.get_description()
        except Exception:
            logger.exception(f'插件 {instance} 的 get_name/get_description 异常，使用兜底名称')
            name, description = pid, ''
        self._ensure_parent_ids()[pid] = self._probe_parent_id(rec, instance=instance)
        try:
            self.pm.register(instance)
        except Exception:
            logger.exception(f'插件 {pid} 注册到 pluggy 失败')
            try:
                if callable(getattr(instance, 'on_disable', None)):
                    instance.on_disable()
            except Exception:
                pass
            return False, '插件注册失败'
        self.plugins.append({
            'id': pid,
            'name': name,
            'description': description,
            'object': instance,
        })
        return True, ''

    # ── 禁用状态持久化（config/main.toml [plugins] disabled） ──

    def _load_disabled_ids(self) -> set:
        try:
            cfg = CfgParse(self._main_cfg)
            raw = cfg.get('plugins', 'disabled', [])
            return {str(x) for x in (raw or [])}
        except Exception:
            logger.exception('读取插件禁用列表失败')
            return set()

    def _persist_disabled_ids(self):
        try:
            cfg = CfgParse(self._main_cfg)
            cfg.write('plugins', 'disabled', sorted(self._disabled_meta.keys()))
        except Exception:
            logger.exception('保存插件禁用列表失败')

    # ── 供设置界面使用 ──

    def get_plugin_entries(self) -> list[dict]:
        """返回管理界面用的插件清单（主插件紧跟其附属插件排序）。

        每条：{id, name, description, dir, state, error, object,
              has_setting, has_config, parent_id, parent_name,
              parent_state, is_subplugin}
        state: 'enabled' | 'disabled' | 'error'
        """
        running = {p['id']: p for p in self.plugins}
        raw_by_id: dict[str, dict] = {}
        order: list[str] = []
        for pid, rec in self._registry.items():
            if pid in running:
                p = running[pid]
                state, obj = 'enabled', p['object']
                name, desc = p['name'], p['description']
            elif pid in self._disabled_meta:
                state, obj = 'disabled', None
                name, desc = self._disabled_meta[pid]['name'], self._disabled_meta[pid]['description']
            else:
                state, obj = 'error', None
                if rec['cls'] is not None:
                    name, desc = self._probe_meta(rec)
                else:
                    name, desc = pid, ''
            parent_id = self._ensure_parent_ids().get(pid) or self._probe_parent_id(rec, instance=obj)
            raw_by_id[pid] = {
                'id': pid,
                'name': name or pid,
                'description': desc or '',
                'dir': rec['dir'],
                'state': state,
                'error': self._errors.get(pid, ''),
                'object': obj,
                'has_setting': obj is not None and self.is_valid_func(obj, 'on_setting'),
                'has_config': os.path.exists(os.path.join(rec['dir'], 'config.toml')),
                'parent_id': parent_id or '',
                'parent_name': '',
                'parent_state': '',
                'is_subplugin': False,
            }
            order.append(pid)

        children_by_parent: dict[str, list[str]] = {}
        roots: list[str] = []
        for pid in order:
            entry = raw_by_id[pid]
            parent_id = entry['parent_id']
            if parent_id and parent_id != pid and parent_id in raw_by_id:
                parent_entry = raw_by_id[parent_id]
                entry['is_subplugin'] = True
                entry['parent_name'] = parent_entry['name']
                entry['parent_state'] = parent_entry['state']
                children_by_parent.setdefault(parent_id, []).append(pid)
            else:
                roots.append(pid)

        entries: list[dict] = []
        visited: set[str] = set()

        def _append_tree(node_id: str):
            if node_id in visited or node_id not in raw_by_id:
                return
            visited.add(node_id)
            entries.append(raw_by_id[node_id])
            for child_id in children_by_parent.get(node_id, ()):
                _append_tree(child_id)

        for rid in roots:
            _append_tree(rid)
        for pid in order:
            _append_tree(pid)
        return entries

    def get_config_path(self, pid: str):
        """返回插件 config.toml 路径（不存在返回 None）"""
        rec = self._registry.get(pid)
        if not rec:
            return None
        path = os.path.join(rec['dir'], 'config.toml')
        return path if os.path.exists(path) else None

    def set_plugin_enabled(self, pid: str, enabled: bool) -> tuple:
        """运行时启用/禁用插件（立即生效）。返回 (ok, message)"""
        running = next((p for p in self.plugins if p['id'] == pid), None)
        if enabled:
            if running is not None:
                return True, '插件已处于启用状态'
            ok, err = self._start_plugin(pid)
            if not ok:
                self._errors[pid] = err
                return False, err
            # 启动成功：移出禁用集合/错误集合
            self._disabled_meta.pop(pid, None)
            self._errors.pop(pid, None)
            self._persist_disabled_ids()
            self._notify_children_parent_state(pid, True)
            self._notify_menus_changed()
            self._notify_plugins_changed()
            return True, ''
        # 禁用
        if running is None:
            # 未在运行（禁用/失败态）：仅记录禁用，跳过下次启动
            rec = self._registry.get(pid)
            name, desc = (pid, '')
            if rec and rec['cls'] is not None:
                name, desc = self._probe_meta(rec)
            self._disabled_meta[pid] = {'name': name, 'description': desc}
            self._errors.pop(pid, None)
            self._persist_disabled_ids()
            self._notify_children_parent_state(pid, False)
            return True, ''
        obj = running['object']
        try:
            if callable(getattr(obj, 'on_disable', None)):
                obj.on_disable()
        except Exception:
            logger.exception(f'插件 {pid} 的 on_disable 异常')
        try:
            self.pm.unregister(obj)
        except Exception:
            logger.exception(f'插件 {pid} 从 pluggy 注销失败')
        self.plugins.remove(running)
        self._disabled_meta[pid] = {
            'name': running['name'],
            'description': running['description'],
        }
        self._persist_disabled_ids()
        self._notify_children_parent_state(pid, False)
        self._notify_menus_changed()
        self._notify_plugins_changed()
        return True, ''

    def _notify_children_parent_state(self, parent_id: str, enabled: bool):
        """主插件启用或禁用后，通知所有运行中的附属插件切换工作/待机状态。"""
        parent_ids = self._ensure_parent_ids()
        for plg in list(self.plugins):
            child_id = plg.get('id') or ''
            if parent_ids.get(child_id) != parent_id:
                continue
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'on_parent_state_changed'):
                try:
                    obj.on_parent_state_changed(parent_id, bool(enabled))
                except Exception:
                    logger.exception(f'通知附属插件 {child_id} 主插件状态变更失败')

    def get_plugin_object(self, pid: str) -> object | None:
        """返回指定 ID 的运行中插件实例（未启用或不存在返回 None）。"""
        for plg in list(self.plugins):
            if plg.get('id') == pid:
                return plg.get('object')
        return None

    def open_plg_setting_by_id(self, pid: str) -> tuple:
        """打开指定插件的设置界面（on_setting）。返回 (ok, message)"""
        running = next((p for p in self.plugins if p['id'] == pid), None)
        if running is None:
            return False, '插件未启用，无法打开其设置界面'
        return self._call_on_setting(running['object'])

    def _call_on_setting(self, plg) -> tuple:
        try:
            plg.on_setting()
            return True, ''
        except Exception as e:
            logger.exception(f'插件 {plg} 的 on_setting 异常')
            return False, f'打开设置失败: {e}'

    def _notify_menus_changed(self):
        """启用/禁用后通知悬浮球刷新右键菜单"""
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, '_refresh_dynamic_menus', None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                logger.exception('刷新右键菜单失败')

    def _notify_plugins_changed(self):
        """启用/禁用后通知宿主刷新插件联动状态（如实时流量监控）"""
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, 'on_plugins_changed', None)
        if callable(fn):
            try:
                fn()
            except Exception:
                logger.exception('通知插件状态变更失败')

    def get_traffic_providers(self) -> list[tuple[str, object]]:
        """返回当前已启用且支持 get_traffic_stats 的插件快照（线程安全拷贝）"""
        providers: list[tuple[str, object]] = []
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'get_traffic_stats'):
                providers.append((plg.get('name') or plg.get('id') or 'plugin', obj))
        return providers

    def get_guide_providers(self) -> list[dict]:
        """返回当前已启用且支持 get_guide_section 的插件快照。

        每项包含 {'id': pid, 'name': name, 'object': instance}。
        """
        providers: list[dict] = []
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'get_guide_section'):
                providers.append({
                    'id': plg.get('id') or '',
                    'name': plg.get('name') or plg.get('id') or 'plugin',
                    'object': obj,
                })
        return providers

    def get_totp_service(self) -> object | None:
        """返回当前已启用的 TOTP 只读服务对象（若无返回 None）。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'get_totp_service'):
                try:
                    svc = obj.get_totp_service()
                    if svc is not None:
                        return svc
                except Exception:
                    logger.exception(f"获取插件 {plg.get('name', '?')} 的 TOTP 服务失败")
        return None

    def get_sso_service(self) -> object | None:
        """返回当前已启用的 STU CAS SSO 同步服务对象（若无返回 None）。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'get_sso_service'):
                try:
                    svc = obj.get_sso_service()
                    if svc is not None:
                        return svc
                except Exception:
                    logger.exception(f"获取插件 {plg.get('name', '?')} 的 SSO 服务失败")
        return None

    def get_proxy_status(self):
        """返回当前已启用代理插件的 ProxyEffectiveStatus 快照（若无返回 None）。"""
        from src.network_mode import ProxyEffectiveStatus

        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'get_proxy_status'):
                try:
                    raw = obj.get_proxy_status()
                    st = ProxyEffectiveStatus.from_dict(raw)
                    if st is not None:
                        return st
                except Exception:
                    logger.debug(f"获取插件 {plg.get('name', '?')} 代理状态失败", exc_info=True)
        return None

    def get_proxy_panel_state(self) -> dict | None:
        """返回供悬浮面板即时同步的非阻塞代理控制态快照（无实现时返回 None）。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is None:
                continue
            if self.is_valid_func(obj, 'get_cached_proxy_panel_state'):
                try:
                    raw = obj.get_cached_proxy_panel_state()
                    if isinstance(raw, dict):
                        return raw
                except Exception:
                    logger.debug(f"获取插件 {plg.get('name', '?')} 面板代理状态失败", exc_info=True)
            if self.is_valid_func(obj, 'get_proxy_status'):
                try:
                    raw = obj.get_proxy_status()
                    if isinstance(raw, dict):
                        running = bool(raw.get('daemon_running'))
                        proxy_running = bool(raw.get('proxy_running')) and running
                        tun_running = bool(raw.get('tun_running')) and running
                        clash_bridge = bool(raw.get('clash_bridge_active')) and running
                        return {
                            'enabled': True,
                            'running': running,
                            'active': bool(proxy_running or tun_running or clash_bridge),
                            'mode': str(raw.get('mode') or '') if running else '',
                            'mode_label': str(raw.get('mode_label') or ('运行中' if running else '未运行')),
                            'proxy_running': proxy_running,
                            'system_proxy_active': bool(raw.get('system_proxy_active')) and proxy_running,
                            'system_proxy_occupied': bool(raw.get('system_proxy_occupied')),
                            'system_proxy_external': str(raw.get('system_proxy_external') or ''),
                            'tun_enabled': bool(raw.get('tun_enabled', tun_running)) and running,
                            'tun_running': tun_running,
                            'clash_bridge_active': clash_bridge,
                            'tun_standby_for_clash': bool(raw.get('tun_standby_for_clash')) and running and (not tun_running),
                            'direct_passthrough': bool(raw.get('direct_passthrough', True)) if running else False,
                        }
                except Exception:
                    logger.debug(f"获取插件 {plg.get('name', '?')} 代理状态兜底失败", exc_info=True)
        return None

    def has_proxy_controller(self) -> bool:
        """当前是否已启用支持浮卡快捷控制的代理插件。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'control_proxy'):
                return True
        return False

    def control_proxy(self, action: str, value=None, on_done=None) -> bool:
        """向当前已启用且支持快捷控制的代理插件派发控制动作。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'control_proxy'):
                try:
                    return bool(obj.control_proxy(action, value=value, on_done=on_done))
                except Exception:
                    logger.exception(f"调用插件 {plg.get('name', '?')} control_proxy({action}) 失败")
                    if callable(on_done):
                        try:
                            on_done(False, '代理控制调用异常')
                        except Exception:
                            pass
                    return False
        return False

    def get_popover_shortcuts(self) -> list[dict]:
        """聚合当前已启用插件向悬浮卡片注册的快捷入口列表（单项异常隔离）。"""
        items: list[dict] = []
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is None or not self.is_valid_func(obj, 'get_popover_shortcuts'):
                continue
            try:
                raw_list = obj.get_popover_shortcuts() or []
            except Exception:
                logger.exception(f"获取插件 {plg.get('name', '?')} 浮卡快捷入口失败")
                continue
            for raw in raw_list:
                if not isinstance(raw, dict):
                    continue
                cb = raw.get('callback')
                if not callable(cb):
                    continue
                label = str(raw.get('label') or '').strip()
                if not label:
                    continue
                tone = str(raw.get('tone') or 'default').strip().lower()
                if tone not in ('default', 'accent', 'warning', 'success'):
                    tone = 'default'
                items.append({
                    'id': str(raw.get('id') or label),
                    'label': label,
                    'icon': raw.get('icon'),
                    'badge': str(raw.get('badge') or '').strip(),
                    'tone': tone,
                    'tooltip': str(raw.get('tooltip') or label),
                    'callback': cb,
                })
        return items

    def notify_popover_shortcuts_changed(self):
        """插件快捷入口或未读/余额摘要变更后通知主程序刷新浮卡快捷条。"""
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, 'refresh_popover_shortcuts', None)
        if callable(fn):
            try:
                fn()
            except Exception:
                logger.exception('刷新浮卡快捷入口失败')

    def notify_webvpn_key_changed(self, name: str, key: str):
        """主程序保存 WebVPN 密钥后通知 TOTP 插件同步绑定条目。"""
        svc = self.get_totp_service()
        fn = getattr(svc, 'sync_from_webvpn', None) if svc is not None else None
        if callable(fn):
            try:
                fn(name, key)
            except Exception:
                logger.exception("通知 TOTP 插件同步 WebVPN 密钥失败")

    def notify_network_env_changed(self, env: dict):
        """网络环境（校内/校外/网络模式）变化时广播通知支持该钩子的插件。"""
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'on_network_env_changed'):
                try:
                    obj.on_network_env_changed(dict(env))
                except Exception:
                    logger.exception(f"通知插件 {plg.get('name', '?')} 网络环境变化失败")

    def notify_account_changed(self, account: dict | None = None):
        """当前激活账号切换或凭据更新时广播通知支持该钩子的插件。"""
        payload = dict(account or {})
        for plg in list(self.plugins):
            obj = plg.get('object')
            if obj is not None and self.is_valid_func(obj, 'on_account_changed'):
                try:
                    obj.on_account_changed(dict(payload))
                except Exception:
                    logger.exception(f"通知插件 {plg.get('name', '?')} 账号切换失败")

    def shutdown(self):
        """程序退出时调用所有插件的 on_exit 钩子，释放插件持有的资源"""
        for plg in self.plugins:
            obj = plg["object"]
            if callable(getattr(obj, "on_exit", None)):
                try:
                    obj.on_exit()
                except Exception:
                    logger.exception(f"插件 {plg.get('name', '?')} on_exit 异常")

    def open_plg_setting(self, plg):
        self._call_on_setting(plg)

    def is_valid_func(self,plg,func_name:str)->bool:
        return callable(getattr(plg,func_name,None))


# if __name__ == "__main__":
#     pm = Manager(None,None) # 测试
#     first_plg = pm.plugins[0]
