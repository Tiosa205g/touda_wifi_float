"""版本更新检查模块

支持大陆直连与代理（梯子）双环境多源容错：
1. GitHub Releases Atom Feed（github.com，不受 api.github.com 60次/小时 IP 限流影响，适配共享代理节点）
2. 国内 GitHub API 镜像（gh-proxy.com / ghfast.top，适配大陆直连用户）
3. jsDelivr 全球 CDN（data.jsdelivr.com + cdn.jsdelivr.net CHANGELOG，国内直连与海外代理均稳定可用）
4. GitHub Releases REST API（兜底源）
"""

from html import unescape as html_unescape
import queue
import re
import threading
import time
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
CHANGELOG_TMPLS = (
    JSDELIVR_CHANGELOG_TMPL,
    f"https://fastly.jsdelivr.net/gh/{GITHUB_REPO}@{{tag}}/CHANGELOG.md",
    f"https://gh-proxy.com/https://raw.githubusercontent.com/{GITHUB_REPO}/{{tag}}/CHANGELOG.md",
    f"https://raw.githubusercontent.com/{GITHUB_REPO}/{{tag}}/CHANGELOG.md",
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
_EMPTY_BODY_PLACEHOLDERS = frozenset({"no content", "no content."})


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


def _version_sort_key(version: str) -> tuple[int, ...]:
    """生成与 compare_versions 语义一致的版本排序键（去除尾部冗余 0）"""
    parts = list(parse_version(version))
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _response_text(resp: requests.Response) -> str:
    """按 UTF-8 安全解码响应文本，避免代理/镜像缺失 charset 时 requests 默认按 ISO-8859-1 产生乱码"""
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)) and raw:
        enc = (getattr(resp, "encoding", None) or "").strip().lower()
        if enc and enc not in ("iso-8859-1", "latin-1", "latin1", "ascii"):
            try:
                return raw.decode(enc, errors="replace")
            except LookupError:
                pass
        return raw.decode("utf-8", errors="replace")
    text = getattr(resp, "text", "")
    return text if isinstance(text, str) else ""


def _clean_release_body(body: str) -> str:
    """规范化更新说明文本，过滤 GitHub Atom 占位文案（如 'No content.'）"""
    if not body:
        return ""
    cleaned = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if cleaned.lower() in _EMPTY_BODY_PLACEHOLDERS:
        return ""
    return cleaned


def _norm_timeout(timeout, *, connect_cap: float = 3.5) -> tuple[float, float]:
    """将单值 timeout 规范为 (connect_timeout, read_timeout)，避免断网/黑洞下双倍等待。"""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    val = float(timeout)
    return (min(val, connect_cap), val)


def _http_get(
    url: str,
    extra_headers: Optional[dict] = None,
    timeout: float | tuple[float, float] = REQUEST_TIMEOUT,
) -> requests.Response:
    """发起 GET 请求；若系统代理配置为缺少依赖的 SOCKS 或代理链路异常，自动回退直连再试一次"""
    norm_timeout = _norm_timeout(timeout, connect_cap=3.5)
    headers = dict(_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    try:
        return requests.get(url, timeout=norm_timeout, headers=headers)
    except (requests.exceptions.InvalidSchema, requests.exceptions.ProxyError) as e:
        logger.debug(f"代理请求失败({url})，尝试直连回退: {e}")
        return requests.get(
            url,
            timeout=norm_timeout,
            headers=headers,
            proxies={"http": None, "https": None},
        )
    except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
        try:
            has_proxy = bool(requests.utils.get_environ_proxies(url))
        except Exception:
            has_proxy = False
        if has_proxy:
            logger.debug(f"经代理请求异常({url})，尝试直连回退: {e}")
            return requests.get(
                url,
                timeout=norm_timeout,
                headers=headers,
                proxies={"http": None, "https": None},
            )
        raise


def _html_to_markdown(raw_html: str) -> str:
    """将 GitHub Atom <content type="html"> 转为 UpdateDialog 支持的轻量 Markdown"""
    if not raw_html:
        return ""
    s = raw_html
    s = re.sub(r"<h([1-4])[^>]*>(.*?)</h\1>", lambda m: "\n" + "#" * int(m.group(1)) + " " + m.group(2) + "\n", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<strong[^>]*>(.*?)</strong>", r"**\1**", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<b[^>]*>(.*?)</b>", r"**\1**", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<code[^>]*>(.*?)</code>", r"`\1`", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(
        r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
        r"[\2](\1)",
        s,
        flags=re.DOTALL | re.IGNORECASE,
    )
    s = re.sub(r"<li[^>]*>(.*?)</li>", r"- \1\n", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</(?:p|ul|ol|div|pre|blockquote)>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_unescape(s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return _clean_release_body(s)


def _extract_changelog_section(changelog_md: str, tag_name: str) -> str:
    """从 CHANGELOG.md 中截取对应版本的更新说明段落"""
    if not changelog_md:
        return ""
    text = changelog_md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    ver = tag_name.lstrip("vV").strip()
    if not ver:
        return ""

    pattern = re.compile(
        rf"^##\s+\[?v?{re.escape(ver)}\]?(?=\s|$|[^\d.])[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    m = pattern.search(text)
    if m:
        return _clean_release_body(m.group(1))

    # 兜底：按语义版本号匹配（兼容 v1.5.0 与 v1.5.0.0 等尾零差异或标题附加格式）
    heading_re = re.compile(r"^##\s+([^\n]+)\n", re.MULTILINE)
    matches = list(heading_re.finditer(text))
    for idx, hm in enumerate(matches):
        heading = hm.group(1)
        ver_m = re.search(r"v?\d+(?:\.\d+)+", heading, re.IGNORECASE)
        if ver_m and compare_versions(ver_m.group(0), tag_name) == 0:
            start = hm.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            return _clean_release_body(text[start:end])
    return ""


def _fetch_changelog_for_ref(ref: str, tag_name: str, timeout: float = 4.0) -> str:
    """并发尝试多个 CDN/镜像拉取指定 Git ref 下的 CHANGELOG.md 并截取目标版本说明"""
    urls = [tmpl.format(tag=ref) for tmpl in CHANGELOG_TMPLS]

    def _one(url: str) -> str:
        resp = _http_get(url, timeout=timeout)
        if resp.status_code != 200:
            raise UpdateCheckError(f"CHANGELOG 状态码 {resp.status_code}")
        sec = _extract_changelog_section(_response_text(resp), tag_name)
        if not sec:
            raise UpdateCheckError("CHANGELOG 未匹配到对应版本段落")
        return sec

    out_q: queue.Queue = queue.Queue()
    remaining = len(urls)

    def _run_one(url: str):
        try:
            out_q.put((True, _one(url)))
        except Exception as e:
            out_q.put((False, e))

    for u in urls:
        threading.Thread(
            target=_run_one,
            args=(u,),
            name="update_changelog_fetch",
            daemon=True,
        ).start()

    while remaining > 0:
        ok, payload = out_q.get()
        remaining -= 1
        if ok and payload:
            return payload
    return ""


def _fetch_changelog_body(tag_name: str) -> str:
    """多源补全指定版本的更新说明（先按 tag 拉取，若 CDN 尚未同步再兜底 main 分支）"""
    if not tag_name:
        return ""
    body = _fetch_changelog_for_ref(tag_name, tag_name, timeout=4.0)
    if body:
        return body
    return _fetch_changelog_for_ref("main", tag_name, timeout=4.0)


def _extract_atom_content(content_el: Optional[ET.Element]) -> str:
    """提取 Atom <content> 节点文本（兼容转义 HTML 与内嵌 XHTML 子节点）"""
    if content_el is None:
        return ""
    if len(content_el) > 0:
        parts = [content_el.text or ""]
        for child in content_el:
            parts.append(ET.tostring(child, encoding="unicode"))
        return "".join(parts)
    return content_el.text or ""


def _fetch_from_github_atom(_current_version: str) -> tuple[str, str, str, str]:
    """从 GitHub releases.atom 获取最新版本（不走 api.github.com，绕开共享代理 IP 限流）"""
    resp = _http_get(
        RELEASES_ATOM,
        extra_headers={"Accept": "application/atom+xml, application/xml, text/xml"},
    )
    if resp.status_code != 200:
        raise UpdateCheckError(f"Atom 返回状态码 {resp.status_code}")

    root = ET.fromstring(_response_text(resp))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = root.findall("a:entry", ns)
    if not entries:
        raise UpdateCheckError("Atom 中无发布记录")

    parsed: list[tuple[str, str, str, str]] = []
    for entry in entries:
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
            continue

        if not html_url:
            html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"

        content_el = entry.find("a:content", ns)
        body = _html_to_markdown(_extract_atom_content(content_el))
        updated_el = entry.find("a:updated", ns)
        published_at = (updated_el.text or "").strip() if updated_el is not None else ""
        parsed.append((tag_name, html_url, body, published_at))

    if not parsed:
        raise UpdateCheckError("Atom 中无法解析版本号")

    return max(parsed, key=lambda item: (_version_sort_key(item[0]), 1 if item[2] else 0))


def _parse_release_json(resp: requests.Response) -> tuple[str, str, str, str]:
    if resp.status_code != 200:
        raise UpdateCheckError(f"服务器返回状态码 {resp.status_code}")
    data = resp.json()
    tag_name = str(data.get("tag_name", "") or "").strip()
    if not tag_name:
        raise UpdateCheckError("响应中无 tag_name")
    html_url = data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
    body = _clean_release_body(str(data.get("body", "") or ""))
    published_at = str(data.get("published_at", "") or "")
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
        key=_version_sort_key,
        default="",
    )
    if not best_ver:
        raise UpdateCheckError("jsDelivr 中无有效版本号")

    tag_name = best_ver if best_ver.startswith("v") else f"v{best_ver}"
    html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
    body = ""

    if compare_versions(current_version, tag_name) < 0:
        body = _fetch_changelog_body(tag_name)

    return tag_name, html_url, body, ""


_SOURCE_PRIORITY = {
    "github_atom": 3,
    "github_api": 2,
    "gh_mirror": 2,
    "jsdelivr": 1,
}


def _pick_best_result(
    results: list[tuple[str, tuple[str, str, str, str]]]
) -> tuple[str, tuple[str, str, str, str]]:
    """从多个更新源结果中选出版本号最新且含更新说明的最佳记录，同版本可跨源合并正文"""
    win_name, win_res = max(
        results,
        key=lambda item: (
            _version_sort_key(item[1][0]),
            1 if item[1][2] else 0,
            _SOURCE_PRIORITY.get(item[0], 0),
        ),
    )
    win_tag, win_url, win_body, win_pub = win_res
    if not win_body:
        for _, (other_tag, _, other_body, other_pub) in results:
            if other_body and compare_versions(other_tag, win_tag) == 0:
                win_body = other_body
                if not win_pub and other_pub:
                    win_pub = other_pub
                break
    return win_name, (win_tag, win_url, win_body, win_pub)


def _race_sources(
    sources: list[tuple[str, Callable[[str], tuple[str, str, str, str]]]],
    current_version: str,
) -> tuple[str, tuple[str, str, str, str]]:
    """并发竞速多个更新源：兼顾响应速度、避免镜像缓存滞后，并尽量保留完整更新说明"""
    out_q: queue.Queue = queue.Queue()
    remaining = len(sources)
    results: list[tuple[str, tuple[str, str, str, str]]] = []
    errors: list[str] = []
    grace_deadline: Optional[float] = None

    def _run_source(name: str, fn: Callable[[str], tuple[str, str, str, str]]):
        try:
            res = fn(current_version)
            out_q.put((name, True, res))
        except Exception as e:
            out_q.put((name, False, e))

    for name, fn in sources:
        threading.Thread(
            target=_run_source,
            args=(name, fn),
            name=f"update_src_{name}",
            daemon=True,
        ).start()

    while remaining > 0:
        wait_timeout = (
            None if grace_deadline is None else max(0.0, grace_deadline - time.monotonic())
        )
        if wait_timeout is not None and wait_timeout <= 0.0:
            break
        try:
            name, ok, payload = out_q.get(timeout=wait_timeout)
        except queue.Empty:
            break
        remaining -= 1

        if ok:
            tag_name, html_url, body, published_at = payload
            cleaned_body = _clean_release_body(body)
            results.append((name, (tag_name, html_url, cleaned_body, published_at)))
        else:
            errors.append(f"{name}: {payload}")

        if results:
            best_name, best_res = _pick_best_result(results)
            best_tag, _, best_body, _ = best_res
            has_update = compare_versions(current_version, best_tag) < 0
            atom_done = any(n == "github_atom" for n, _ in results)
            # 权威 GitHub Atom 已完成且已有完整结果时直接返回，无需继续等待慢源
            if atom_done and (not has_update or bool(best_body)):
                return best_name, best_res
            if remaining > 0 and grace_deadline is None:
                # 镜像/CDN 先到达或当前结果缺少更新说明时，短暂等待其他源补充更新版本或正文
                if has_update and not best_body:
                    grace = 1.5
                elif not has_update:
                    grace = 1.2
                else:
                    grace = 0.8
                grace_deadline = time.monotonic() + grace

    if results:
        return _pick_best_result(results)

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

    body = _clean_release_body(body)
    if not body:
        logger.info(f"更新源 [{source_name}] 未返回 {tag_name} 的更新说明，尝试从 CHANGELOG 补全")
        body = _fetch_changelog_body(tag_name)

    info = UpdateInfo(
        tag_name=tag_name,
        html_url=html_url,
        body=body,
        published_at=published_at,
    )
    logger.info(f"发现新版本: {tag_name} (via {source_name}, body_len={len(body)})")
    return info
