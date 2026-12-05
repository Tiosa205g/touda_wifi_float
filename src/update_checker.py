"""版本更新检查模块

支持大陆直连与代理（梯子）双环境多源容错：
1. GitHub Releases Atom Feed（github.com，不受 api.github.com 60次/小时 IP 限流影响，适配共享代理节点）
2. 国内 GitHub API 镜像（gh-proxy.com / ghfast.top，适配大陆直连用户）
3. jsDelivr 全球 CDN（data.jsdelivr.com + cdn.jsdelivr.net CHANGELOG，国内直连与海外代理均稳定可用）
4. GitHub Releases REST API（兜底源）
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from html import unescape as html_unescape
import re
from typing import Callable, Optional
import xml.etree.ElementTree as ET

import requests

from src.logging_config import logger

# GitHub 仓库信息
GITHUB_REPO = "Tiosa205g/touda_wifi_float"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_ATOM = f"https://github.com/{GITHUB_REPO}/releases.atom"
JSDELIVR_PKG_API = f"https://data.jsdelivr.com/v1/packages/gh/{GITHUB_REPO}"
JSDELIVR_CHANGELOG_TMPL = (
    f"https://cdn.jsdelivr.net/gh/{GITHUB_REPO}@{{tag}}/CHANGELOG.md"
)
MIRROR_RELEASES_APIS = (
    f"https://gh-proxy.com/{RELEASES_API}",
    f"https://ghfast.top/{RELEASES_API}",
)

# 请求超时（秒）
REQUEST_TIMEOUT = 6
_HEADERS = {
    "User-Agent": "ToudaWiFiFloat/1.0",
}


def parse_version(version: str) -> tuple:
    """将版本字符串解析为可比较的数字元组

    支持格式: v1.4.7.1, 1.4.7.1, v2.0, 等
    非数字段会被忽略，缺失位补 0。
    """
    clean = version.lstrip("v").strip()
    parts = re.findall(r"\d+", clean)
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts)


def compare_versions(v_current: str, v_latest: str) -> int:
    """比较两个版本号

    Returns:
        -1: 当前版本更旧（需要更新）
         0: 版本相同
         1: 当前版本更新（理论上不应发生）
    """
    cur = parse_version(v_current)
    lat = parse_version(v_latest)

    max_len = max(len(cur), len(lat))
    cur = cur + (0,) * (max_len - len(cur))
    lat = lat + (0,) * (max_len - len(lat))

    if cur < lat:
        return -1
    if cur > lat:
        return 1
    return 0


class UpdateInfo:
    """版本更新信息"""

    def __init__(self, tag_name: str, html_url: str, body: str, published_at: str):
        self.tag_name = tag_name
        self.version = tag_name.lstrip("v")
        self.html_url = html_url
        self.body = body
        self.published_at = published_at

    def summary(self, max_length: int = 120) -> str:
        """获取更新说明的简短摘要"""
        if not self.body:
            return ""
        for line in self.body.split("\n"):
            line = line.strip().strip("#").strip()
            if line:
                if len(line) > max_length:
                    return line[:max_length] + "..."
                return line
        return ""


class UpdateCheckError(Exception):
    """检查更新时的网络或服务器错误"""


def _http_get(url: str, extra_headers: Optional[dict] = None, timeout: float = REQUEST_TIMEOUT) -> requests.Response:
    """发起 GET 请求；若系统代理配置为缺少依赖的 SOCKS 或不可用，自动回退直连再试一次"""
    headers = dict(_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    try:
        return requests.get(url, timeout=timeout, headers=headers)
    except (requests.exceptions.InvalidSchema, requests.exceptions.ProxyError) as e:
        logger.debug(f"代理请求失败({url})，尝试直连回退: {e}")
        return requests.get(
            url,
            timeout=timeout,
            headers=headers,
            proxies={"http": None, "https": None},
        )


def _html_to_markdown(raw_html: str) -> str:
    """将 GitHub Atom <content type="html"> 转为 UpdateDialog 支持的轻量 Markdown"""
    if not raw_html:
        return ""
    s = raw_html
    s = re.sub(r"<h([1-3])[^>]*>(.*?)</h\1>", lambda m: "\n" + "#" * int(m.group(1)) + " " + m.group(2) + "\n", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<strong[^>]*>(.*?)</strong>", r"**\1**", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<b[^>]*>(.*?)</b>", r"**\1**", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<code[^>]*>(.*?)</code>", r"`\1`", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<li[^>]*>(.*?)</li>", r"- \1\n", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</(?:p|ul|ol|div|pre)>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_unescape(s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _extract_changelog_section(changelog_md: str, tag_name: str) -> str:
    """从 CHANGELOG.md 中截取对应版本的更新说明段落"""
    if not changelog_md:
        return ""
    ver = tag_name.lstrip("v").strip()
    pattern = re.compile(
        rf"^##\s+\[?v?{re.escape(ver)}\]?[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    m = pattern.search(changelog_md)
    if m:
        return m.group(1).strip()
    return ""


def _fetch_from_github_atom(_current_version: str) -> tuple[str, str, str, str]:
    """从 GitHub releases.atom 获取最新版本（不走 api.github.com，绕开共享代理 IP 限流）"""
    resp = _http_get(
        RELEASES_ATOM,
        extra_headers={"Accept": "application/atom+xml, application/xml, text/xml"},
    )
    if resp.status_code != 200:
        raise UpdateCheckError(f"Atom 返回状态码 {resp.status_code}")

    root = ET.fromstring(resp.text)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = root.find("a:entry", ns)
    if entry is None:
        raise UpdateCheckError("Atom 中无发布记录")

    link_el = entry.find("a:link", ns)
    html_url = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
    id_el = entry.find("a:id", ns)
    id_text = (id_el.text or "").strip() if id_el is not None else ""

    tag_name = ""
    if "/releases/tag/" in html_url:
        tag_name = html_url.rsplit("/releases/tag/", 1)[-1].strip()
    elif "/" in id_text:
        tag_name = id_text.rsplit("/", 1)[-1].strip()
    if not tag_name:
        raise UpdateCheckError("Atom 中无法解析版本号")

    if not html_url:
        html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"

    content_el = entry.find("a:content", ns)
    body = _html_to_markdown(content_el.text if content_el is not None else "")
    updated_el = entry.find("a:updated", ns)
    published_at = (updated_el.text or "").strip() if updated_el is not None else ""
    return tag_name, html_url, body, published_at


def _parse_release_json(resp: requests.Response) -> tuple[str, str, str, str]:
    if resp.status_code != 200:
        raise UpdateCheckError(f"服务器返回状态码 {resp.status_code}")
    data = resp.json()
    tag_name = str(data.get("tag_name", "") or "").strip()
    if not tag_name:
        raise UpdateCheckError("响应中无 tag_name")
    html_url = data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
    body = data.get("body", "") or ""
    published_at = data.get("published_at", "") or ""
    return tag_name, html_url, body, published_at


def _fetch_from_github_api(_current_version: str) -> tuple[str, str, str, str]:
    resp = _http_get(
        RELEASES_API,
        extra_headers={"Accept": "application/vnd.github.v3+json"},
    )
    return _parse_release_json(resp)


def _fetch_from_mirror(_current_version: str) -> tuple[str, str, str, str]:
    last_err: Optional[Exception] = None
    for mirror_url in MIRROR_RELEASES_APIS:
        try:
            resp = _http_get(
                mirror_url,
                extra_headers={"Accept": "application/vnd.github.v3+json"},
                timeout=5,
            )
            return _parse_release_json(resp)
        except Exception as e:
            last_err = e
    raise UpdateCheckError(f"镜像源请求失败: {last_err}")


def _fetch_from_jsdelivr(current_version: str) -> tuple[str, str, str, str]:
    """通过 jsDelivr 全球 CDN 获取最新 Tag 并在发现新版本时补全 CHANGELOG"""
    resp = _http_get(JSDELIVR_PKG_API, timeout=5)
    if resp.status_code != 200:
        raise UpdateCheckError(f"jsDelivr 返回状态码 {resp.status_code}")
    data = resp.json()
    versions = data.get("versions") or []
    if not versions:
        raise UpdateCheckError("jsDelivr 响应中无版本信息")

    best_ver = max(
        (str(v.get("version", "") or "").strip() for v in versions if v.get("version")),
        key=parse_version,
        default="",
    )
    if not best_ver:
        raise UpdateCheckError("jsDelivr 中无有效版本号")

    tag_name = best_ver if best_ver.startswith("v") else f"v{best_ver}"
    html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
    body = ""

    if compare_versions(current_version, tag_name) < 0:
        try:
            cl_resp = _http_get(JSDELIVR_CHANGELOG_TMPL.format(tag=tag_name), timeout=4)
            if cl_resp.status_code == 200:
                body = _extract_changelog_section(cl_resp.text, tag_name)
        except Exception:
            pass

    return tag_name, html_url, body, ""


def _race_sources(
    sources: list[tuple[str, Callable[[str], tuple[str, str, str, str]]]],
    current_version: str,
) -> tuple[str, tuple[str, str, str, str]]:
    """并发竞速多个更新源：优先取首个实时源，jsDelivr 先到达时短暂等待实时源补充"""
    pool = ThreadPoolExecutor(max_workers=len(sources))
    fut_to_name = {pool.submit(fn, current_version): name for name, fn in sources}
    pending = set(fut_to_name.keys())
    jsdelivr_res: Optional[tuple[str, tuple[str, str, str, str]]] = None
    errors: list[str] = []

    try:
        while pending:
            # jsDelivr 已经拿到结果时，最多再等 0.8s 看 GitHub 实时源能否更快/更全到达
            wait_timeout = 0.8 if jsdelivr_res is not None else None
            done, pending = wait(pending, timeout=wait_timeout, return_when=FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                name = fut_to_name[fut]
                try:
                    res = fut.result()
                    if name == "jsdelivr":
                        jsdelivr_res = (name, res)
                    else:
                        return name, res
                except Exception as e:
                    errors.append(f"{name}: {e}")
        if jsdelivr_res is not None:
            return jsdelivr_res
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    raise UpdateCheckError("; ".join(errors) if errors else "所有更新源均不可达")


def check_for_update(current_version: str) -> Optional[UpdateInfo]:
    """多源并发检查最新版本，兼容大陆直连与代理（梯子）环境

    Args:
        current_version: 当前程序版本（如 "v1.4.8.0"）

    Returns:
        有新版本时返回 UpdateInfo，已是最新返回 None。
    """
    logger.info(f"检查更新: 当前版本 {current_version}")
    primary_sources = [
        ("github_atom", _fetch_from_github_atom),
        ("gh_mirror", _fetch_from_mirror),
        ("jsdelivr", _fetch_from_jsdelivr),
    ]
    try:
        source_name, (tag_name, html_url, body, published_at) = _race_sources(
            primary_sources, current_version
        )
    except Exception as primary_err:
        logger.debug(f"主并发更新源均失败，尝试 GitHub API 兜底: {primary_err}")
        try:
            source_name = "github_api"
            tag_name, html_url, body, published_at = _fetch_from_github_api(current_version)
        except requests.exceptions.RequestException as e:
            logger.warning(f"检查更新网络异常: {e}")
            raise UpdateCheckError(f"网络异常: {e}") from e
        except UpdateCheckError:
            raise
        except Exception as e:
            logger.warning(f"检查更新失败: {e}")
            raise UpdateCheckError(f"检查更新失败: {e}") from e

    logger.debug(f"检查更新命中源 [{source_name}]: latest={tag_name}")
    if compare_versions(current_version, tag_name) >= 0:
        logger.info(f"已是最新版本: {current_version}")
        return None

    info = UpdateInfo(
        tag_name=tag_name,
        html_url=html_url,
        body=body,
        published_at=published_at,
    )
    logger.info(f"发现新版本: {tag_name} (via {source_name})")
    return info
