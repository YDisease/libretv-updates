#!/usr/bin/env python3
"""LibreTV 云端片源自动优选脚本。

流程：
1. 读取当前 sources.json（作为保底候选）、公开候选订阅和手工候选；
2. 逐个探测 Apple CMS 接口：列表可用、关键词搜索可用、响应速度、最近内容占比、
   可播放地址占比、画质标识占比、目录规模；
3. 按指纹去掉同一后端镜像，按分数选出前 N 个源；
4. 生成与 LibreTV 1.4.3 CloudSourcesManager 完全兼容的 sources.json；
5. 结果不足 MIN_SOURCES 时拒绝覆盖旧文件，避免把可用清单覆盖坏。

仅依赖 Python 标准库，可直接在 GitHub Actions 中运行。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import ipaddress
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

DEFAULT_CANDIDATE_FEEDS = [
    "https://raw.githubusercontent.com/haojun19980728-prog/libretv-source-list/main/libretv-sources.json",
    "https://gist.githubusercontent.com/Shupian0510/2d02c1377bcec7c4cbb4abdc7cee0baa/raw/libretv-33-sources.json",
    "https://raw.githubusercontent.com/89170943hk/libretv-sources/main/sources.json",
    "https://raw.githubusercontent.com/ppza2/libretv-sources/main/sources.json",
    "https://raw.githubusercontent.com/BlinkMMM/libretv-sources/main/sources.json",
    "https://raw.githubusercontent.com/glg0755/libretv-sources/main/sources.json",
    "https://raw.githubusercontent.com/notoccupy2023-design/pingu-libretv-sources/main/libretv-sources.json",
    "https://raw.githubusercontent.com/leekale/libretv-sources/main/libretv-sources.json",
]
DEFAULT_LIMIT = 16
DEFAULT_MIN_SOURCES = 8
MAX_BODY_BYTES = 512 * 1024
MAX_FEED_BYTES = 1024 * 1024
DEFAULT_TIMEOUT = 12.0
# 用多个真实影片关键词验证“搜索接口真的按关键词返回相关结果”，
# 避免列表正常但搜索被忽略/返回默认列表的源混入清单。
SEARCH_KEYWORDS = ("爱", "哪吒", "庆余年", "流浪地球")
MIN_SEARCH_PASSES = 3
MAX_LIST_LATENCY = 8.0
MAX_SEARCH_LATENCY = 6.0
SIMILARITY_DEDUPE = 0.60
FORBIDDEN_NAME_RE = re.compile(r"丝袜|伦理|成人|色情|午夜|写真|福利|裸|性爱", re.I)
# 上游候选里有些站点 isAdult 标成 false，但列表/搜索实际混入成人内容；
# 探测时直接扫描样本片名，命中即淘汰，同时封禁已确认的域名。
ADULT_CONTENT_RE = re.compile(
    r"少萝|少蘿|嫩妹|做爱|做愛|狂操|大屌|肉棒|性欲|性慾|娇喘|嬌喘|无套|無套|内射|內射|"
    r"中出|迷奸|迷姦|强奸|強姦|輪流被|轮流被|約砲|约炮|國產AV|国产AV|AV女|成人视频|成人視頻|"
    r"色情|情色|亂倫|乱伦|調教|调教|偷拍|三级片|三級片|エロ|痴汉|痴漢|高潮喷|高潮噴|潮喷|潮噴|"
    r"自慰|口交|肛交|爆乳|巨乳|黑丝|黑絲|porn|xvideos|a片",
    re.I,
)
BLOCKED_HOST_SUFFIXES = (
    "heiapi.cc",
    "ddapi.cc",
    "fqzy.me",
    "155api.com",
)
# GitHub Actions 运行在海外网络，会误选“海外能访问、中国大陆打不开/503”的源。
# 这里只保留已在中国大陆网络实测可用且搜索正常的主流域名；同目录镜像域名全部保留用于冗余。
DEFAULT_ALLOWED_HOST_SUFFIXES = (
    "guangsuapi.com",
    "hongniuzy2.com",
    "hhzyapi.com",
    "huyaapi.com",
    "jyzyapi.com",
    "jinyingzy.com",
    "subocj.com",
    "ukuapi88.com",
    "bfzy2.tv",
    "mdzyapi.com",
    "moduapi.cc",
    "apibdzy.com",
    "changzhang.tv",
    "yhzy.cc",
    "mujiziyuan01.com",
    "mujiziyuan00.com",
    "mujiziyuan.com",
    "taopianapi.com",
    "360zyzz.com",
    "caiji.jjzyapi.com",
    "juliang.live",
    "dzzyapi.com",
    "xkykmovie.com",
    "huyazy.net",
    "jisuziyuan.com",
    "haohuazy.com",
    "lzizy8.com",
)
MIN_PLAYABLE_RATIO = 0.5
PLAYBACK_SAMPLE_SIZE = 3
PLAYBACK_TIMEOUT = 8.0
CHINA_TZ = dt.timezone(dt.timedelta(hours=8))
USER_AGENT = "LibreTV-SourceUpdater/2.0 (+https://github.com/YDisease/libretv-updates)"
QUALITY_RE = re.compile(r"4K|2160|蓝光|1080|超清|原画|高清|HDR|HD", re.I)
YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")


class CandidateError(ValueError):
    pass


@dataclass
class Candidate:
    name: str
    url: str
    is_adult: bool = False
    source: str = ""


@dataclass
class ProbeResult:
    name: str
    url: str
    ok: bool = False
    score: float = 0.0
    latency: float = 0.0
    total: int = 0
    listed: int = 0
    search_count: int = 0
    fresh_ratio: float = 0.0
    playable_ratio: float = 0.0
    quality_ratio: float = 0.0
    https: bool = False
    in_previous: bool = False
    previous_rank: int = 9999
    fingerprint: str = ""
    sample_names: list[str] = field(default_factory=list)
    search_pass: int = 0
    search_required: int = 0
    search_quality: float = 0.0
    search_latency: float = 0.0
    play_checked: int = 0
    play_ok: int = 0
    play_detail: str = ""
    playback_relaxed: bool = False
    error: str = ""


def allow_private_dns_for_local_proxy() -> bool:
    """仅用于本机代理环境测试；GitHub Actions 中默认保持严格公网校验。"""
    return os.environ.get("ALLOW_PRIVATE_DNS", "").strip().lower() in ("1", "true", "yes")


def now_china() -> dt.datetime:
    return dt.datetime.now(CHINA_TZ)


def clean_name(raw_name: Any, url: str) -> str:
    name = str(raw_name or "").strip()
    # 公开订阅常在名称前拼“81分|1039ms|HTTPS|画质未知] ”或“🎬”等前缀，展示时去掉。
    name = re.sub(r"^\d+\s*分\s*\|[^\]]*\]\s*", "", name)
    name = re.sub(r"^\[[^\]]*\]\s*", "", name)
    name = re.sub(r"\[[^\]]*(?:直连|重复|备用|镜像|推荐)[^\]]*\]", "", name)
    name = re.sub(r"[🎬🎥📺🔞✦★☆]", "", name)
    name = re.sub(r"^[^\w\u4e00-\u9fff]+", "", name)
    name = re.sub(r"\s+", " ", name).strip(" -_")
    if not name:
        name = urllib.parse.urlparse(url).hostname or "未命名源"
    return name[:40]


def normalize_url(raw_url: Any) -> str:
    raw = str(raw_url or "").strip()
    if not raw:
        raise CandidateError("空 URL")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise CandidateError("仅支持 http/https 公网 URL")
    if parsed.username or parsed.password:
        raise CandidateError("URL 不允许包含账号密码")
    if parsed.query or parsed.fragment:
        # LibreTV 会自行拼接 ?ac=videolist...，带查询参数的地址容易拼接错误。
        raise CandidateError("忽略带查询参数的候选 URL")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".local"):
        raise CandidateError("拒绝本机地址")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global and not allow_private_dns_for_local_proxy():
        raise CandidateError("拒绝内网/保留地址")
    port = parsed.port
    if port is not None and port not in (80, 443):
        raise CandidateError("仅允许 80/443 端口")
    path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", "", ""))


def is_blocked_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in BLOCKED_HOST_SUFFIXES)


def is_china_verified_host(url: str) -> bool:
    """只允许已在中国大陆网络实测可用的主流域名，避免海外 Runner 误选。"""
    if is_blocked_host(url):
        return False
    if os.environ.get("ALLOW_ALL_CANDIDATES", "").strip().lower() in ("1", "true", "yes"):
        return True
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in DEFAULT_ALLOWED_HOST_SUFFIXES)


def validate_public_url(url: str, allow_any_port: bool = False) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise CandidateError("非法的 http/https URL")
    if parsed.username or parsed.password:
        raise CandidateError("URL 不允许包含账号密码")
    if not allow_any_port and parsed.port is not None and parsed.port not in (80, 443):
        raise CandidateError("仅允许 80/443 端口")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".local"):
        raise CandidateError("拒绝本机地址")
    if allow_private_dns_for_local_proxy():
        return parsed
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CandidateError(f"域名解析失败: {host}") from exc
    if not infos:
        raise CandidateError(f"域名无解析结果: {host}")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if (
            not addr.is_global
            or addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            raise CandidateError("拒绝内网/保留地址")
    return parsed


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_url(absolute)
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def http_get_bytes(
    url: str,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_BODY_BYTES,
    allow_truncate: bool = False,
    allow_any_port: bool = False,
) -> tuple[bytes, str]:
    validate_public_url(url, allow_any_port=allow_any_port)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/plain,*/*",
        },
    )
    opener = urllib.request.build_opener(SafeRedirectHandler())
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        validate_public_url(final_url, allow_any_port=allow_any_port)
        if response.status < 200 or response.status >= 300:
            raise OSError(f"HTTP {response.status}")
        body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            if not allow_truncate:
                raise OSError("响应体过大")
            body = body[:max_bytes]
        return body, final_url


def fetch_json(url: str, timeout: float = DEFAULT_TIMEOUT, attempts: int = 2, max_bytes: int = MAX_BODY_BYTES) -> Any:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            body, _ = http_get_bytes(url, timeout=timeout, max_bytes=max_bytes)
            return json.loads(body.decode("utf-8-sig", "replace"))
        except Exception as exc:  # noqa: BLE001 - 需要汇总网络错误到候选结果
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.8)
    assert last_error is not None
    raise last_error


def build_cms_url(base_url: str, **params: Any) -> str:
    sep = "&" if "?" in base_url else "?"
    return base_url + sep + urllib.parse.urlencode(params)


def extract_sources(data: Any, source_label: str) -> list[Candidate]:
    """兼容 JSON 数组、{sources:[...]}、{key:{api,name}} 三种常见格式。"""
    items: list[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if isinstance(data.get("sources"), list):
            items = data["sources"]
        else:
            for key, value in data.items():
                if isinstance(value, dict):
                    merged = dict(value)
                    merged.setdefault("name", key)
                    items.append(merged)

    out: list[Candidate] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_url = item.get("url") or item.get("api")
        if not raw_url:
            continue
        try:
            url = normalize_url(raw_url)
        except CandidateError:
            continue
        name = clean_name(item.get("name"), url)
        if FORBIDDEN_NAME_RE.search(name):
            continue
        adult_raw = item.get("isAdult", False)
        is_adult = adult_raw is True or str(adult_raw).strip().lower() in ("1", "true", "yes")
        out.append(
            Candidate(
                name=name,
                url=url,
                is_adult=is_adult,
                source=source_label,
            )
        )
    return out


def load_previous(path: Path) -> list[Candidate]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        print(f"警告: 读取现有清单失败 {path}: {exc}", file=sys.stderr)
        return []
    return extract_sources(data, "现有 sources.json")


def load_config(path: Path) -> tuple[list[str], list[Candidate]]:
    feeds = list(DEFAULT_CANDIDATE_FEEDS)
    manual: list[Candidate] = []
    if not path.is_file():
        return feeds, manual
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        print(f"警告: 读取配置文件失败 {path}: {exc}", file=sys.stderr)
        return feeds, manual
    configured_feeds = data.get("candidate_feeds") if isinstance(data, dict) else None
    if isinstance(configured_feeds, list):
        feeds = [str(x).strip() for x in configured_feeds if str(x).strip()]
    manual = extract_sources(data.get("manual_sources", []) if isinstance(data, dict) else [], "config 手工候选")
    return feeds, manual


def collect_candidates(
    previous_path: Path,
    config_path: Path,
    extra_sources_path: Path | None,
    extra_feeds: Iterable[str],
) -> tuple[list[Candidate], list[str]]:
    candidates: list[Candidate] = []
    warnings: list[str] = []

    feeds, manual = load_config(config_path)
    for raw in extra_feeds:
        value = str(raw).strip()
        if value and value not in feeds:
            feeds.append(value)
    candidates.extend(manual)

    if extra_sources_path and extra_sources_path.is_file():
        try:
            extra_data = json.loads(extra_sources_path.read_text(encoding="utf-8-sig"))
            candidates.extend(extract_sources(extra_data, "手工候选"))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"读取手工候选失败: {exc}")

    for feed in feeds:
        try:
            validate_public_url(feed)
            data = fetch_json(feed, timeout=20.0, attempts=2, max_bytes=MAX_FEED_BYTES)
            feed_sources = extract_sources(data, "候选订阅")
            candidates.extend(feed_sources)
            print(f"候选订阅成功: {feed} -> {len(feed_sources)} 条")
        except Exception as exc:  # noqa: BLE001
            warning = f"候选订阅失败: {feed} ({type(exc).__name__}: {str(exc)[:100]})"
            warnings.append(warning)
            print("警告:", warning, file=sys.stderr)

    # 候选订阅的名称优先；现有清单最后加入，只补充订阅里没有的 URL。
    # 这样上游修复了名称（例如去掉截断的括号）后，下一次自动更新能跟着修正。
    candidates.extend(load_previous(previous_path))

    # URL 去重，保留第一次出现的名称。
    deduped: list[Candidate] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = candidate.url.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
    before_allowlist = len(deduped)
    deduped = [candidate for candidate in deduped if is_china_verified_host(candidate.url)]
    if not deduped:
        warnings.append("中国大陆已验证白名单未命中任何候选，保持现有清单不变")
    print(f"候选池白名单过滤: {before_allowlist} -> {len(deduped)}")
    return deduped, warnings


def parse_int(value: Any) -> int:
    try:
        return int(float(str(value).strip()))
    except Exception:  # noqa: BLE001
        return 0


def item_year(item: dict[str, Any]) -> int:
    for key in ("vod_year", "vod_pubdate", "vod_time"):
        value = item.get(key)
        if value is None:
            continue
        match = YEAR_RE.search(str(value))
        if match:
            year = int(match.group(1))
            if 1950 <= year <= 2100:
                return year
    return 0


def quality_label(item: dict[str, Any]) -> bool:
    text = f"{item.get('vod_remarks') or ''} {item.get('vod_name') or ''}"
    return bool(QUALITY_RE.search(text))


def relaxed_playback_enabled() -> bool:
    """GitHub Actions 海外 Runner 访问视频 CDN 常被 403/404 地域拦截。

    GitHub Actions 中自动启用保底模式：接口/搜索正常但海外无法实测播放时，
    不直接淘汰（白名单里的域名均已在中国大陆实测可用）。
    中国大陆本地运行默认仍严格实测播放。
    """
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    return os.environ.get("PLAYBACK_VERIFY_MODE", "").strip().lower() in ("lenient", "relaxed")


def extract_m3u8_urls(play_url: Any) -> list[str]:
    """从 Apple CMS 的 vod_play_url 中提取直链 .m3u8（排除网页地址）。"""
    text = html.unescape(str(play_url or ""))
    urls: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"https?://[^\s$#\"'<>]*?\.m3u8(?:\?[^\s$#\"'<>]*)?", text, re.I):
        url = match.group(0).strip().rstrip(".,;)")
        key = url.lower()
        if key in seen:
            continue
        seen.add(key)
        urls.append(url)
    return urls


def verify_m3u8_url(url: str, timeout: float = PLAYBACK_TIMEOUT) -> tuple[bool, str]:
    """实际请求 m3u8，确认返回的是 HLS 清单；主清单还会再拉取一个子清单验证。"""
    if is_blocked_host(url):
        return False, "域名已禁用"
    try:
        # 播放清单可能很长（几百 KB），只截取前 128KB 检查 #EXTM3U 即可；
        # 播放直链允许非标准端口（不少采集站 CDN 用 43333 等端口）。
        body, _ = http_get_bytes(
            url,
            timeout=timeout,
            max_bytes=128 * 1024,
            allow_truncate=True,
            allow_any_port=True,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}:{str(exc)[:60]}"
    text = body.decode("utf-8-sig", "ignore")
    stripped = text.lstrip()
    if "#EXTM3U" not in stripped[:512] and "#EXTINF" not in stripped[:4096]:
        return False, "返回内容不是 m3u8"
    variants: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ".m3u8" in line.lower():
            variant = urllib.parse.urljoin(url, line)
            if not is_blocked_host(variant):
                variants.append(variant)
    if variants:
        try:
            variant_body, _ = http_get_bytes(
                variants[0],
                timeout=timeout,
                max_bytes=128 * 1024,
                allow_truncate=True,
                allow_any_port=True,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"子清单失败:{type(exc).__name__}"
        variant_text = variant_body.decode("utf-8-sig", "ignore").lstrip()
        if "#EXTM3U" not in variant_text[:512] and "#EXTINF" not in variant_text[:4096]:
            return False, "子清单不是 m3u8"
        return True, "master+variant"
    return True, "media"


def probe_playback(items: list[dict[str, Any]]) -> tuple[int, int, str]:
    """抽样请求前几条影片的 m3u8，返回 (成功数, 抽样数, 明细)。"""
    targets: list[str] = []
    seen: set[str] = set()
    for item in items[:12]:
        urls = extract_m3u8_urls(item.get("vod_play_url"))
        if not urls:
            continue
        url = urls[0]
        if url.lower() in seen:
            continue
        seen.add(url.lower())
        targets.append(url)
        if len(targets) >= PLAYBACK_SAMPLE_SIZE:
            break
    if not targets:
        return 0, 0, "未找到直链 m3u8"
    ok = 0
    details: list[str] = []
    for url in targets:
        passed, detail = verify_m3u8_url(url, timeout=PLAYBACK_TIMEOUT)
        if passed:
            ok += 1
        details.append(("OK:" if passed else "FAIL:") + detail)
    return ok, len(targets), "; ".join(details)


def probe_source(candidate: Candidate, timeout: float, previous_rank: int | None) -> ProbeResult:
    result = ProbeResult(
        name=candidate.name,
        url=candidate.url,
        https=candidate.url.startswith("https://"),
        in_previous=previous_rank is not None,
        previous_rank=previous_rank if previous_rank is not None else 9999,
        search_required=len(SEARCH_KEYWORDS),
    )
    if candidate.is_adult:
        result.error = "候选标记为成人源，跳过"
        return result
    started = time.monotonic()
    try:
        list_data = fetch_json(build_cms_url(candidate.url, ac="videolist", pg=1), timeout=timeout, attempts=3)
        result.latency = round(time.monotonic() - started, 2)
        items = list_data.get("list") if isinstance(list_data, dict) else None
        if not isinstance(items, list) or len(items) < 5:
            result.error = "列表接口返回的有效影片少于 5 条"
            return result

        valid_items = [item for item in items if isinstance(item, dict)]
        if len(valid_items) < 5:
            result.error = "列表项格式无效"
            return result

        current_year = now_china().year
        fresh = 0
        quality = 0
        for item in valid_items:
            year = item_year(item)
            if year in (current_year, current_year - 1):
                fresh += 1
            if quality_label(item):
                quality += 1

        result.listed = len(valid_items)
        result.total = parse_int(list_data.get("total")) or len(valid_items)
        result.fresh_ratio = fresh / len(valid_items)
        result.quality_ratio = quality / len(valid_items)
        all_names = [str(item.get("vod_name") or "").strip() for item in valid_items]
        all_names = [name for name in all_names if name]
        result.sample_names = [name.lower() for name in all_names[:20]]
        result.fingerprint = "|".join(sorted(all_names[:10]))
        list_top_set = {name.lower() for name in all_names[:10]}

        adult_samples = [name for name in all_names[:20] if ADULT_CONTENT_RE.search(name)]
        if adult_samples:
            result.error = f"疑似成人内容（{adult_samples[0][:24]}），跳过"
            return result

        # 逐个验证真实关键词搜索：必须有名称相关的结果，且不能只是把默认列表原样返回。
        pass_count = 0
        relevant_ratios: list[float] = []
        search_latencies: list[float] = []
        failures: list[str] = []
        for keyword in SEARCH_KEYWORDS:
            search_started = time.monotonic()
            try:
                search_data = fetch_json(
                    build_cms_url(candidate.url, ac="videolist", wd=keyword),
                    timeout=timeout,
                    attempts=3,
                )
                search_latencies.append(time.monotonic() - search_started)
                search_items = search_data.get("list") if isinstance(search_data, dict) else None
                if not isinstance(search_items, list) or not search_items:
                    failures.append(f"{keyword}:无结果")
                    continue
                names = [str(item.get("vod_name") or "").strip() for item in search_items if isinstance(item, dict)]
                names = [name for name in names if name]
                if not names:
                    failures.append(f"{keyword}:结果无片名")
                    continue
                top_names = names[:10]
                top_set = {name.lower() for name in top_names}
                # 搜索接口被忽略时，通常会原样返回默认列表；与列表前 10 条高度重合则判失败。
                overlap = len(top_set & list_top_set)
                same_as_list = len(top_names) >= 5 and overlap >= max(5, int(math.ceil(len(top_names) * 0.8)))
                relevant = sum(1 for name in top_names if keyword in name)
                ratio = relevant / len(top_names)
                if same_as_list:
                    failures.append(f"{keyword}:忽略关键词")
                elif relevant < 1:
                    failures.append(f"{keyword}:结果不相关")
                else:
                    pass_count += 1
                    relevant_ratios.append(ratio)
            except Exception as exc:  # noqa: BLE001
                search_latencies.append(time.monotonic() - search_started)
                failures.append(f"{keyword}:{type(exc).__name__}")
        result.search_pass = pass_count
        result.search_quality = (
            sum(relevant_ratios) / len(SEARCH_KEYWORDS) if relevant_ratios else 0.0
        )
        result.search_latency = round(
            (sum(search_latencies) / len(search_latencies)) if search_latencies else 0.0, 2
        )
        if pass_count < MIN_SEARCH_PASSES:
            detail = "、".join(failures[:3])
            result.error = f"搜索可用性不足（{pass_count}/{len(SEARCH_KEYWORDS)}" + (f"；{detail}" if detail else "") + "）"
            return result
        if result.latency > MAX_LIST_LATENCY:
            result.error = f"列表响应过慢（{result.latency:.1f}s）"
            return result
        if result.search_latency > MAX_SEARCH_LATENCY:
            result.error = f"搜索响应过慢（{result.search_latency:.1f}s）"
            return result

        # 真实验证播放地址：网页播放页/空地址/失效 m3u8 都不算可播放。
        play_ok, play_checked, play_detail = probe_playback(valid_items)
        result.play_checked = play_checked
        result.play_ok = play_ok
        result.play_detail = play_detail
        result.playable_ratio = (play_ok / play_checked) if play_checked else 0.0
        if play_checked == 0:
            result.error = "未找到直链 m3u8 播放地址"
            return result
        play_ratio_for_score = result.playable_ratio
        if play_ok == 0 or result.playable_ratio < MIN_PLAYABLE_RATIO:
            if relaxed_playback_enabled():
                # 接口与搜索都通过；海外 Runner 的 CDN 403/404 多为地域限制，按中性分处理。
                result.playback_relaxed = True
                result.play_detail = (play_detail + "；海外播放检测受限，按保底通过")[:300]
                play_ratio_for_score = max(result.playable_ratio, 0.6)
            else:
                result.error = f"播放地址实测不可用（{play_ok}/{play_checked}；{play_detail}）"
                return result

        pass_rate = pass_count / len(SEARCH_KEYWORDS)
        avg_latency = max(result.latency, result.search_latency)
        speed_score = max(0.0, 1.0 - min(avg_latency, 10.0) / 10.0)
        catalog_score = min(1.0, math.log10(max(result.total, 10)) / 5.0)
        score = 12.0 if pass_count == len(SEARCH_KEYWORDS) else 9.0
        score += 18.0 * (0.5 * pass_rate + 0.5 * result.search_quality)
        score += 15.0 * result.fresh_ratio
        score += 25.0 * play_ratio_for_score
        score += 10.0 * result.quality_ratio
        score += 5.0 * catalog_score
        score += 10.0 * speed_score
        if result.https:
            score += 5.0
        result.score = round(min(100.0, score), 1)
        result.ok = True
        return result
    except Exception as exc:  # noqa: BLE001
        result.latency = round(time.monotonic() - started, 2)
        result.error = f"{type(exc).__name__}: {str(exc)[:100]}"
        return result


def site_key(url: str) -> str:
    """把同一站点的不同接口路径归为一组，避免同一后端重复占坑。"""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    parts = [part for part in host.split(".") if part]
    if len(parts) >= 3 and parts[-2] in {"com", "net", "org", "gov", "edu", "co"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def best_result(group: list[ProbeResult]) -> ProbeResult:
    # 始终以本次实测分数为主，旧清单身份只用于同分时兜底，避免“老源自动占坑”。
    return min(
        group,
        key=lambda r: (
            -r.score,
            r.previous_rank,
            not r.https,
            r.latency,
            r.name,
        ),
    )


def sample_similarity(a: ProbeResult, b: ProbeResult) -> float:
    sa = {name.strip().lower() for name in a.sample_names if name.strip()}
    sb = {name.strip().lower() for name in b.sample_names if name.strip()}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / max(1, len(sa | sb))


def choose_sources(results: list[ProbeResult], limit: int) -> list[ProbeResult]:
    ok_results = [r for r in results if r.ok]

    # 第一层：按内容指纹去重，同一后端的镜像只留一条。
    by_fingerprint: dict[str, list[ProbeResult]] = {}
    for result in ok_results:
        by_fingerprint.setdefault(result.fingerprint, []).append(result)
    fingerprint_best = [best_result(group) for group in by_fingerprint.values()]

    # 第二层：同一站点的不同接口路径只留一条。
    by_site: dict[str, list[ProbeResult]] = {}
    for result in fingerprint_best:
        by_site.setdefault(site_key(result.url), []).append(result)
    unique = [best_result(group) for group in by_site.values()]

    # 第三层：前 20 条片名高度重合的近似镜像只留分数最高的一条。
    unique.sort(key=lambda r: (-r.score, r.previous_rank, not r.https, r.latency, r.name))
    diverse: list[ProbeResult] = []
    for result in unique:
        if any(sample_similarity(result, kept) >= SIMILARITY_DEDUPE for kept in diverse):
            continue
        diverse.append(result)

    selected: list[ProbeResult] = []
    seen_names: set[str] = set()
    for result in diverse:
        name_key = result.name.lower()
        if name_key in seen_names:
            continue
        seen_names.add(name_key)
        selected.append(result)
        if len(selected) >= limit:
            break
    return selected


def build_output(selected: list[ProbeResult], previous: list[Candidate]) -> list[dict[str, Any]]:
    """以本次候选中的名称为准；上次清单中截断/过时的名称不会继续沿用。"""
    del previous
    output: list[dict[str, Any]] = []
    for result in selected:
        output.append(
            {
                "name": clean_name(result.name, result.url)[:40],
                "url": result.url,
                "isAdult": False,
            }
        )
    return output


def validate_output(output: list[dict[str, Any]]) -> None:
    if not output:
        raise ValueError("输出清单为空")
    seen: set[str] = set()
    for item in output:
        name = str(item.get("name", "")).strip()
        url = str(item.get("url", "")).strip()
        if not name or len(name) > 40:
            raise ValueError(f"片源名称不合法: {name!r}")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError(f"片源 URL 不合法: {url!r}")
        if url.lower() in seen:
            raise ValueError(f"片源 URL 重复: {url}")
        seen.add(url.lower())


def format_percent(value: float) -> str:
    return f"{value * 100:.0f}%"


def build_report(
    selected: list[ProbeResult],
    all_results: list[ProbeResult],
    candidates: list[Candidate],
    warnings: list[str],
    limit: int,
    min_sources: int,
) -> str:
    timestamp = now_china().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        "# LibreTV 片源自动优选报告",
        "",
        f"- 检查时间：{timestamp}",
        f"- 候选数量：{len(candidates)}",
        f"- 探测通过：{sum(1 for r in all_results if r.ok)}",
        f"- 最终选中：{len(selected)} / 上限 {limit}",
        f"- 最少要求：{min_sources}",
        "",
    ]
    if warnings:
        lines.extend(["## 候选订阅警告", ""])
        lines.extend(f"- {warning}" for warning in warnings)
        lines.append("")

    lines.extend(
        [
            "## 入选片源",
            "",
            "| 排名 | 名称 | 评分 | 延迟 | 目录量 | 搜索通过 | 搜索相关性 | 近两年占比 | 实测播放率 | 画质标识 | HTTPS |",
            "| --- | --- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | :---: |",
        ]
    )
    for index, result in enumerate(selected, 1):
        lines.append(
            f"| {index} | {result.name} | {result.score:.1f} | {result.latency:.1f}s | "
            f"{result.total} | {result.search_pass}/{result.search_required or len(SEARCH_KEYWORDS)} | "
            f"{format_percent(result.search_quality)} | {format_percent(result.fresh_ratio)} | "
            f"{format_percent(result.playable_ratio)}（{result.play_ok}/{result.play_checked}） | {format_percent(result.quality_ratio)} | "
            f"{'是' if result.https else '否'} |"
        )

    rejected = [r for r in all_results if not r.ok]
    if rejected:
        lines.extend(["", "## 未入选候选（按错误原因）", ""])
        for result in rejected[:15]:
            lines.append(f"- {result.name}：{result.error or '未通过'}")
        if len(rejected) > 15:
            lines.append(f"- 其余 {len(rejected) - 15} 条略")
    lines.extend(
        [
            "",
            "> 评分反映接口可用性、搜索能力、更新程度和播放链接完整性，不代表内容合法性或长期稳定性。",
            "",
        ]
    )
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="更新 LibreTV 云端片源清单")
    parser.add_argument("--previous", default="sources.json", help="现有 sources.json，作为保底候选")
    parser.add_argument("--output", default="sources.json", help="生成的新 sources.json")
    parser.add_argument("--config", default="config/candidate-feeds.json", help="候选订阅配置")
    parser.add_argument("--extra-sources", default="config/extra-sources.json", help="手工候选文件")
    parser.add_argument("--report", default="reports/source-report.md", help="Markdown 报告")
    parser.add_argument("--json-report", default="reports/source-report.json", help="JSON 报告")
    parser.add_argument("--limit", type=int, default=int(os.environ.get("MAX_SOURCES", DEFAULT_LIMIT)))
    parser.add_argument("--min-sources", type=int, default=int(os.environ.get("MIN_SOURCES", DEFAULT_MIN_SOURCES)))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    previous_path = Path(args.previous)
    output_path = Path(args.output)
    report_path = Path(args.report)
    json_report_path = Path(args.json_report)
    config_path = Path(args.config)
    extra_sources_path = Path(args.extra_sources) if args.extra_sources else None
    extra_feeds = [x for x in os.environ.get("EXTRA_CANDIDATE_FEEDS", "").split(",") if x.strip()]

    if args.limit < 1 or args.limit > 100:
        print("--limit 必须在 1-100 之间", file=sys.stderr)
        return 2
    if args.min_sources < 1 or args.min_sources > args.limit:
        print("--min-sources 必须在 1 到 limit 之间", file=sys.stderr)
        return 2

    previous = load_previous(previous_path)
    previous_ranks = {candidate.url.lower(): index for index, candidate in enumerate(previous)}
    candidates, warnings = collect_candidates(previous_path, config_path, extra_sources_path, extra_feeds)
    if not candidates:
        print("没有可用候选，保持现有 sources.json 不变", file=sys.stderr)
        return 2

    print(f"开始探测 {len(candidates)} 条候选（并发 {args.workers}）…")
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        results = list(
            executor.map(
                lambda c: probe_source(c, args.timeout, previous_ranks.get(c.url.lower())),
                candidates,
            )
        )

    selected = choose_sources(results, args.limit)
    report = build_report(selected, results, candidates, warnings, args.limit, args.min_sources)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    json_report_path.parent.mkdir(parents=True, exist_ok=True)
    json_report_path.write_text(
        json.dumps(
            {
                "generated_at": now_china().isoformat(),
                "candidate_count": len(candidates),
                "selected": [asdict(item) for item in selected],
                "results": [asdict(item) for item in results],
                "warnings": warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"探测完成：{sum(1 for r in results if r.ok)} 条通过，去重后选中 {len(selected)} 条")
    if len(selected) < args.min_sources:
        print(
            f"可用片源不足 {args.min_sources} 条（仅 {len(selected)} 条），拒绝覆盖现有清单。详见 {report_path}",
            file=sys.stderr,
        )
        return 2

    output = build_output(selected, previous)
    validate_output(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(output_path.name + ".tmp")
    tmp_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(output_path)
    print(f"已写入 {output_path}（{len(output)} 条）")
    return 0


if __name__ == "__main__":
    sys.exit(main())