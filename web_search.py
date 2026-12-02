"""
Caeron Gateway - 轻量化联网搜索与网页正文提取模块（方案 A）
组合开源生态方案：
  1. 预留升级位：Tavily API（如配置 TAVILY_API_KEY 优先走）
  2. 开源主检索：ddgs / duckduckgo_search（如云端 venv 已安装）
  3. 零依赖兜底：纯 httpx 多引擎检索（DuckDuckGo HTML + Bing HTML 解析）
  4. 网页正文提纯：开源 Jina Reader（r.jina.ai）将显式 URL 转为干净 Markdown
"""

import asyncio
import base64
import html
import json
import logging
import os
import re
import socket
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx

logger = logging.getLogger("caeron.web_search")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

URL_PATTERN = re.compile(r"https?://[^\s<>\"'\]\)）}]+", re.IGNORECASE)


def _resolve_proxy_url() -> Optional[str]:
    """自动识别云端 HTTP 代理端口（如 xray 10809），不在线则回落直连。"""
    env_proxy = (os.getenv("WEB_SEARCH_PROXY") or "").strip()
    if env_proxy:
        return env_proxy
    for port in (10809, 7890, 7897):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.35):
                return f"http://127.0.0.1:{port}"
        except OSError:
            continue
    return None


def _is_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "1.14.59.116"):
            return False
        if host.startswith(("10.", "192.168.", "172.16.", "172.17.")):
            return False
        return True
    except Exception:
        return False


def extract_urls(text: str, limit: int = 2) -> List[str]:
    if not text:
        return []
    urls: List[str] = []
    seen = set()
    for match in URL_PATTERN.findall(text):
        clean = match.rstrip(".,;:!?。，；：！？")
        if clean not in seen and _is_public_url(clean):
            seen.add(clean)
            urls.append(clean)
            if len(urls) >= limit:
                break
    return urls


def _strip_tags(raw_html: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw_html)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def _decode_ddg_href(raw_href: str) -> str:
    href = html.unescape(raw_href).strip()
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        target = qs.get("uddg", [None])[0]
        if target:
            return unquote(target)
    return href


async def _fetch_jina_page(url: str, client: httpx.AsyncClient) -> Optional[Dict[str, str]]:
    """调用开源 Jina Reader 将网页正文提纯为干净 Markdown。"""
    try:
        reader_url = f"https://r.jina.ai/{url}"
        resp = await client.get(
            reader_url,
            headers={**DEFAULT_HEADERS, "Accept": "text/plain"},
            timeout=5.5,
        )
        if resp.status_code != 200 or not resp.text.strip():
            return None
        raw = resp.text.strip()
        title = url
        title_match = re.search(r"^Title:\s*(.+)$", raw, re.MULTILINE)
        if title_match:
            title = title_match.group(1).strip()[:80]
        body_clean = re.sub(r"^(Title|URL Source|Published Time):.*\n?", "", raw, flags=re.MULTILINE).strip()
        return {
            "title": title,
            "url": url,
            "content": body_clean[:2200],
        }
    except Exception as e:
        logger.debug(f"[WEB_SEARCH] Jina Reader 抓取失败 ({url}): {e}")
        return None


async def _search_tavily(query: str, max_results: int, proxy_url: Optional[str]) -> List[Dict[str, str]]:
    api_key = (os.getenv("TAVILY_API_KEY") or "").strip()
    if not api_key:
        return []
    try:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=6.0, follow_redirects=True) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": api_key,
                    "query": query,
                    "search_depth": "basic",
                    "max_results": max_results,
                },
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            out: List[Dict[str, str]] = []
            for item in data.get("results") or []:
                u = (item.get("url") or "").strip()
                t = (item.get("title") or u).strip()
                s = (item.get("content") or "").strip()
                if u:
                    out.append({"title": t, "url": u, "snippet": s[:320]})
            return out
    except Exception as e:
        logger.warning(f"[WEB_SEARCH] Tavily 请求失败，自动切换开源引擎: {e}")
        return []


async def _search_ddgs_pkg(query: str, max_results: int, proxy_url: Optional[str]) -> List[Dict[str, str]]:
    def _run_sync() -> List[Dict[str, str]]:
        ddgs_cls = None
        try:
            from ddgs import DDGS as _DDGS
            ddgs_cls = _DDGS
        except ImportError:
            try:
                from duckduckgo_search import DDGS as _DDGS
                ddgs_cls = _DDGS
            except ImportError:
                return []
        if ddgs_cls is None:
            return []
        items: List[Dict[str, str]] = []
        try:
            with ddgs_cls(proxy=proxy_url, timeout=6) as client:
                for row in client.text(query, max_results=max_results):
                    href = (row.get("href") or row.get("url") or "").strip()
                    title = (row.get("title") or href).strip()
                    body = (row.get("body") or row.get("snippet") or "").strip()
                    if href:
                        items.append({"title": title, "url": href, "snippet": body[:320]})
        except Exception as exc:
            logger.info(f"[WEB_SEARCH] ddgs 库检索回退: {exc}")
        return items

    return await asyncio.to_thread(_run_sync)


async def _search_ddg_html(query: str, max_results: int, client: httpx.AsyncClient) -> List[Dict[str, str]]:
    try:
        resp = await client.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query, "kl": "wt-wt"},
            headers={**DEFAULT_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
            timeout=5.5,
        )
        if resp.status_code != 200:
            return []
        raw_html = resp.text
        blocks = re.findall(
            r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>'
            r'[\s\S]{0,800}?<(?:a|div)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>([\s\S]*?)</(?:a|div)>',
            raw_html,
            re.IGNORECASE,
        )
        results: List[Dict[str, str]] = []
        seen = set()
        for href_raw, title_raw, snip_raw in blocks:
            href = _decode_ddg_href(href_raw)
            title = _strip_tags(title_raw)
            snippet = _strip_tags(snip_raw)
            if href and _is_public_url(href) and href not in seen:
                seen.add(href)
                results.append({"title": title or href, "url": href, "snippet": snippet[:320]})
                if len(results) >= max_results:
                    break
        return results
    except Exception as e:
        logger.debug(f"[WEB_SEARCH] DuckDuckGo HTML 回退失败: {e}")
        return []


async def _search_bing_html(query: str, max_results: int, client: httpx.AsyncClient) -> List[Dict[str, str]]:
    try:
        resp = await client.get(
            "https://cn.bing.com/search",
            params={"q": query},
            headers=DEFAULT_HEADERS,
            timeout=5.5,
        )
        if resp.status_code != 200:
            return []
        raw_html = resp.text
        algo_blocks = re.findall(r'<li[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>([\s\S]*?)</li>', raw_html, re.IGNORECASE)
        results: List[Dict[str, str]] = []
        seen = set()
        for block in algo_blocks:
            link_m = re.search(r'<h2[^>]*>[\s\S]*?<a[^>]*href="(https?://[^"]+)"[^>]*>([\s\S]*?)</a>', block, re.IGNORECASE)
            if not link_m:
                continue
            href = html.unescape(link_m.group(1)).strip()
            title = _strip_tags(link_m.group(2))
            snip_m = re.search(r'<p[^>]*>([\s\S]*?)</p>', block, re.IGNORECASE)
            snippet = _strip_tags(snip_m.group(1)) if snip_m else ""
            if href and _is_public_url(href) and href not in seen:
                seen.add(href)
                results.append({"title": title or href, "url": href, "snippet": snippet[:320]})
                if len(results) >= max_results:
                    break
        return results
    except Exception as e:
        logger.debug(f"[WEB_SEARCH] Bing HTML 回退失败: {e}")
        return []


async def _fetch_direct_page(url: str, client: httpx.AsyncClient) -> Optional[Dict[str, str]]:
    """直连读取网页正文（国内无代理环境下替代 r.jina.ai），提取干净文本。"""
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, timeout=3.5)
        if resp.status_code != 200 or not resp.text:
            return None
        raw = resp.text
        title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw, re.IGNORECASE)
        title = _strip_tags(title_m.group(1))[:80] if title_m else url
        cleaned = re.sub(
            r"<(script|style|noscript|svg|nav|footer|header|aside)[^>]*>[\s\S]*?</\1>",
            " ",
            raw,
            flags=re.IGNORECASE,
        )
        text = _strip_tags(cleaned)
        if len(text) < 40:
            return None
        return {"title": title or url, "url": url, "content": text[:1800]}
    except Exception as e:
        logger.debug(f"[WEB_SEARCH] 直连抓取失败 ({url}): {e}")
        return None


async def _fetch_page_smart(url: str, proxy_url: Optional[str]) -> Optional[Dict[str, str]]:
    """有代理时优先走 Jina Reader，无代理或失败时直接读取网页正文。"""
    if proxy_url:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=4.5, follow_redirects=True) as pc:
            page = await _fetch_jina_page(url, pc)
            if page:
                return page
    async with httpx.AsyncClient(timeout=3.5, follow_redirects=True) as dc:
        return await _fetch_direct_page(url, dc)


async def search_only(query: str, max_results: int = 5) -> List[Dict[str, str]]:
    """供 Agent tool_call 与快搜共用的纯网页检索函数（返回标题、URL 与摘要）。"""
    clean_query = URL_PATTERN.sub("", (query or "")).strip()[:160]
    if not clean_query:
        return []
    proxy_url = _resolve_proxy_url()
    results = await _search_tavily(clean_query, max_results, proxy_url)
    if not results and proxy_url:
        results = await _search_ddgs_pkg(clean_query, max_results, proxy_url)
        if not results:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=4.5, follow_redirects=True) as pc:
                results = await _search_ddg_html(clean_query, max_results, pc)
    if not results:
        async with httpx.AsyncClient(timeout=4.5, follow_redirects=True) as dc:
            results = await _search_bing_html(clean_query, max_results, dc)
    return results


async def fetch_webpage_text(url: str, max_chars: int = 3200) -> Optional[Dict[str, str]]:
    """供 Agent 主动点开网页阅读的统一正文提取入口。"""
    clean_url = (url or "").strip()
    if not _is_public_url(clean_url):
        return None
    proxy_url = _resolve_proxy_url()
    page = await _fetch_page_smart(clean_url, proxy_url)
    if page and len(page.get("content", "")) > max_chars:
        page["content"] = page["content"][:max_chars]
    return page


async def _perform_web_search_inner(user_msg: str, max_results: int = 5) -> Dict[str, Any]:
    urls_in_msg = extract_urls(user_msg, limit=2)
    clean_query = URL_PATTERN.sub("", user_msg).strip()
    if len(clean_query) > 160:
        clean_query = clean_query[:160]

    results: List[Dict[str, str]] = []
    pages: List[Dict[str, str]] = []

    if clean_query:
        results = await search_only(clean_query, max_results=max_results)

    # 显式网址提取（独立超时保护，不拖垮搜索结果返回）
    if urls_in_msg:
        try:
            fetched = await asyncio.wait_for(
                asyncio.gather(*[fetch_webpage_text(u, max_chars=2200) for u in urls_in_msg]),
                timeout=4.5,
            )
            pages = [p for p in fetched if p]
        except Exception:
            pages = []

    # 无显式链接时，给首条结果顺带补充一段正文摘录（失败安全跳过）
    if not pages and results:
        try:
            first_page = await asyncio.wait_for(fetch_webpage_text(results[0]["url"], max_chars=1800), timeout=3.5)
            if first_page:
                pages.append(first_page)
        except Exception:
            pass

    sources: List[Dict[str, str]] = []
    seen_urls = set()
    for p in pages:
        u = p["url"]
        if u not in seen_urls:
            seen_urls.add(u)
            sources.append({"title": p["title"], "url": u})
    for r in results:
        u = r["url"]
        if u not in seen_urls:
            seen_urls.add(u)
            sources.append({"title": r["title"], "url": u})

    if not results and not pages:
        return {"results": [], "pages": [], "sources": [], "context": ""}

    cst_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    lines: List[str] = [
        f"【实时联网检索结果（北京时间 {cst_now}）】",
        "以下为刚刚为你检索到的公开网页资料，请结合这些实时信息准确、自然地回答用户；不要编造检索中未出现的数据：",
    ]
    if results:
        for idx, r in enumerate(results, 1):
            lines.append(f"[{idx}] {r['title']} ({r['url']})")
            if r.get("snippet"):
                lines.append(f"    摘要：{r['snippet']}")
    if pages:
        lines.append("\n【已抓取的网页正文摘录】")
        for p in pages:
            lines.append(f"--- {p['title']} ({p['url']}) ---\n{p['content']}")

    return {
        "results": results,
        "pages": pages,
        "sources": sources[:6],
        "context": "\n".join(lines),
    }


async def perform_web_search(user_msg: str, max_results: int = 5) -> Dict[str, Any]:
    """带全局超时保护的异步联网检索入口，任何失败都不会影响主对话转发。"""
    try:
        return await asyncio.wait_for(_perform_web_search_inner(user_msg, max_results=max_results), timeout=9.5)
    except Exception as e:
        logger.warning(f"[WEB_SEARCH] 本次联网检索超时或异常，已安全跳过: {e}")
        return {"results": [], "pages": [], "sources": [], "context": ""}


def encode_sources_header(sources: List[Dict[str, str]]) -> str:
    if not sources:
        return ""
    try:
        raw = json.dumps(sources[:6], ensure_ascii=False).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        return ""
