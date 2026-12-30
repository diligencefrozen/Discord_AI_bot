"""Collect the public PUBG Mobile gallery listing for !모배갤."""

import asyncio
from dataclasses import dataclass
import logging
import os
from urllib.parse import parse_qs

from bs4 import BeautifulSoup
import httpx


GALLERY_URL = "https://gall.dcinside.com/mgallery/board/lists/?id=battlegroundmobile"
POST_URL = "https://gall.dcinside.com/mgallery/board/view/?id=battlegroundmobile&no="
WORKER_URL = "https://dcinside-proxy.volumes-comfort0e.workers.dev"
REQUEST_TIMEOUT = 8


@dataclass
class GalleryPost:
    title: str
    author: str
    uid: str
    date: str
    views: int
    recommends: int
    score: float
    url: str
    is_notice: bool = False


def _count(cell) -> int:
    value = cell.get_text(strip=True).replace(",", "") if cell else ""
    return int(value) if value.isdecimal() else 0


def _parse_posts_from_html(html: str) -> list[GalleryPost]:
    posts = []
    soup = BeautifulSoup(html, "html.parser")
    for row in soup.select("tr.ub-content, tr.us-post"):
        subject = row.select_one("td.gall_subject")
        if row.get("data-type") == "icon_notice" or (
            subject and subject.get_text(strip=True) in {"공지", "설문", "AD"}
        ):
            continue

        link = row.select_one("td.gall_tit a[href]:not(.reply_numbox)")
        if not link or not (title := link.get_text(strip=True)):
            continue
        # Page numbers and comment links can differ for the same post.
        query = parse_qs(link["href"].partition("?")[2])
        number = row.get("data-no") or query.get("no", [""])[0]
        if not number.isdecimal():
            continue

        writer = row.select_one("td.gall_writer")
        nickname = row.select_one(".nickname")
        author = nickname.get_text(strip=True) if nickname else ""
        uid = writer.get("data-uid") if writer else ""
        date_cell = row.select_one("td.gall_date")
        date = (date_cell.get("title") or date_cell.get_text(strip=True)) if date_cell else ""
        views = _count(row.select_one("td.gall_count"))
        recommends = _count(row.select_one("td.gall_recommend"))
        posts.append(GalleryPost(
            title=title,
            author=author or (writer and writer.get("data-nick")) or "익명",
            uid=uid or "",
            date=date,
            views=views,
            recommends=recommends,
            score=views * 0.3 + recommends * 10,
            url=POST_URL + number,
        ))
    return posts


async def get_free_proxy() -> str | None:
    """Keep the existing USE_PROXY opt-in bounded so direct requests can still run."""
    try:
        async with asyncio.timeout(5), httpx.AsyncClient() as client:
            response = await client.get(
                "http://pubproxy.com/api/proxy?limit=20&format=txt&type=http&level=anonymous"
            )
            response.raise_for_status()
            for address in response.text.splitlines()[:5]:
                if ":" not in address:
                    continue
                proxy = f"http://{address.strip()}"
                try:
                    async with httpx.AsyncClient(proxy=proxy, timeout=2) as check:
                        if (await check.get("http://httpbin.org/ip")).status_code == 200:
                            return proxy
                except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                    continue
    except (httpx.HTTPError, TimeoutError) as exc:
        logging.warning("모배갤 프록시 조회 실패: %s", exc)
    return None


def _fetch_gallery(url: str, proxy: str | None):
    # Let curl_cffi supply a consistent set of headers and compression codecs.
    from curl_cffi import requests

    return requests.get(url, impersonate="chrome", timeout=REQUEST_TIMEOUT, proxy=proxy)


async def _fetch_page(client: httpx.AsyncClient, page: int, proxy: str | None) -> list[GalleryPost]:
    url = f"{GALLERY_URL}&page={page}"
    sources = ["curl_cffi", "httpx", "worker"]
    if proxy:
        sources.insert(0, "proxy")
    for source in sources:
        try:
            if source in {"proxy", "curl_cffi"}:
                response = await asyncio.to_thread(_fetch_gallery, url, proxy if source == "proxy" else None)
            elif source == "httpx":
                response = await client.get(url)
            else:
                # Encode the entire target so &page stays inside the worker's url parameter.
                response = await client.get(WORKER_URL, params={"url": url})
        except Exception as exc:
            logging.warning("모배갤 %s페이지 %s 요청 실패: %s", page, source, exc)
            continue

        if response.status_code == 429:
            logging.warning("모배갤 요청 한도 도달, 수집 중단")
            return []
        if response.status_code != 200:
            logging.warning("모배갤 %s페이지 %s HTTP %s", page, source, response.status_code)
            continue
        posts = await asyncio.to_thread(_parse_posts_from_html, response.text)
        if posts:
            logging.info("모배갤 %s페이지 %s 게시글 %s개", page, source, len(posts))
            return posts
        logging.warning("모배갤 %s페이지 %s 응답에 게시글 없음", page, source)
    return []


async def crawl_pubg_mobile_gallery(max_pages: int = 3) -> list[GalleryPost]:
    posts = []
    try:
        async with asyncio.timeout(30):
            proxy = await get_free_proxy() if os.getenv("USE_PROXY", "").lower() == "true" else None
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
                for page in range(1, max_pages + 1):
                    if page > 1:
                        await asyncio.sleep(2)
                    batch = await _fetch_page(client, page, proxy)
                    if not batch:
                        break
                    posts.extend(batch)
    except TimeoutError:
        logging.warning("모배갤 조회 시간 초과, 수집한 게시글 %s개", len(posts))
    return posts
