"""Discord prefix commands for public DCInside game galleries."""

import asyncio
from dataclasses import dataclass
import logging
import os
from urllib.parse import parse_qs

from bs4 import BeautifulSoup
import discord
import httpx


WORKER_URL = "https://dcinside-proxy.volumes-comfort0e.workers.dev"
REQUEST_TIMEOUT = 8


@dataclass(frozen=True)
class Gallery:
    name: str
    board_id: str
    command: str
    aliases: tuple[str, ...]
    color: int
    minor: bool = True
    thumbnail: str | None = None

    @property
    def board_url(self) -> str:
        path = "mgallery/board" if self.minor else "board"
        return f"https://gall.dcinside.com/{path}"

    @property
    def list_url(self) -> str:
        return f"{self.board_url}/lists/?id={self.board_id}"

    def post_url(self, number: str) -> str:
        return f"{self.board_url}/view/?id={self.board_id}&no={number}"


GALLERIES = (
    Gallery("배틀그라운드 모바일", "battlegroundmobile", "모배갤", ("모배", "pubgm", "배그모바일"),
            0xFF6B00, thumbnail="https://i.imgur.com/kJDrG0s.png"),
    Gallery("오버워치 2", "overwatch2", "옵치", ("오버워치",), 0xF99E1A),
    Gallery("타르코프", "eft", "탈콥", ("타르코프",), 0x9A8866),
    Gallery("배틀그라운드", "battlegrounds", "배그", ("배틀그라운드",), 0xEDAA00, minor=False),
    Gallery("GTA 6", "gta6", "gta", ("그타",), 0xD35EAC),
    Gallery("마인크래프트", "minecraft", "마크", ("마인크래프트",), 0x629E42, minor=False),
)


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


def _parse_posts_from_html(html: str, gallery: Gallery) -> list[GalleryPost]:
    posts = []
    soup = BeautifulSoup(html, "html.parser")
    for row in soup.select("tr.ub-content, tr.us-post"):
        # Regular boards mark notices and ads in the number column.
        subject = row.select_one("td.gall_subject") or row.select_one("td.gall_num")
        if row.get("data-type") == "icon_notice" or (
            subject and subject.get_text(strip=True) in {"공지", "설문", "AD"}
        ):
            continue

        link = row.select_one("td.gall_tit a[href]:not(.reply_numbox)")
        if not link or not (title := link.get_text(strip=True)):
            continue
        # Page numbers and comment links can differ for the same post.
        query = parse_qs(link["href"].partition("?")[2])
        if "id" in query and query["id"] != [gallery.board_id]:
            continue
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
            url=gallery.post_url(number),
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
        logging.warning("게임 갤러리 프록시 조회 실패: %s", exc)
    return None


def _fetch_gallery(url: str, proxy: str | None):
    # Let curl_cffi supply a consistent set of headers and compression codecs.
    from curl_cffi import requests

    return requests.get(url, impersonate="chrome", timeout=REQUEST_TIMEOUT, proxy=proxy)


async def _fetch_page(client: httpx.AsyncClient, gallery: Gallery, page: int, proxy: str | None) -> list[GalleryPost]:
    url = f"{gallery.list_url}&page={page}"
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
            logging.warning("%s 갤러리 %s페이지 %s 요청 실패: %s", gallery.name, page, source, exc)
            continue

        if response.status_code == 429:
            logging.warning("%s 갤러리 요청 한도 도달, 수집 중단", gallery.name)
            return []
        if response.status_code != 200:
            logging.warning("%s 갤러리 %s페이지 %s HTTP %s", gallery.name, page, source, response.status_code)
            continue
        posts = await asyncio.to_thread(_parse_posts_from_html, response.text, gallery)
        if posts:
            logging.info("%s 갤러리 %s페이지 %s 게시글 %s개", gallery.name, page, source, len(posts))
            return posts
        logging.warning("%s 갤러리 %s페이지 %s 응답에 게시글 없음", gallery.name, page, source)
    return []


async def crawl_gallery(gallery: Gallery, max_pages: int = 3) -> list[GalleryPost]:
    posts = []
    try:
        async with asyncio.timeout(30):
            proxy = await get_free_proxy() if os.getenv("USE_PROXY", "").lower() == "true" else None
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
                for page in range(1, max_pages + 1):
                    if page > 1:
                        await asyncio.sleep(2)
                    batch = await _fetch_page(client, gallery, page, proxy)
                    if not batch:
                        break
                    posts.extend(batch)
    except TimeoutError:
        logging.warning("%s 갤러리 조회 시간 초과, 수집한 게시글 %s개", gallery.name, len(posts))
    return posts


def format_gallery_embed(gallery: Gallery, posts: list[GalleryPost]) -> discord.Embed:
    unique = {}
    for post in posts:
        if post.url not in unique or post.score > unique[post.url].score:
            unique[post.url] = post
    top = sorted(unique.values(), key=lambda post: post.score, reverse=True)[:10]
    embed = discord.Embed(
        title=f"🎮 {gallery.name} 갤러리 - 인기글 TOP {len(top)}",
        description=f"최근 게시글 {len(unique):,}개 기준 · 조회수 × 0.3 + 추천수 × 10",
        color=gallery.color,
        timestamp=discord.utils.utcnow(),
        url=gallery.list_url,
    )
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
    for medal, post in zip(medals, top):
        title = post.title[:60] + "..." if len(post.title) > 60 else post.title
        user_id = f" `({post.uid})`" if post.uid else ""
        embed.add_field(
            name=f"{medal} {title}",
            value=(
                f"👤 **{post.author}**{user_id}\n"
                f"👁️ {post.views:,} | 👍 {post.recommends} | 🔥 점수: {post.score:.1f}\n"
                f"📅 {post.date}\n"
                f"[게시글 보기]({post.url})"
            ),
            inline=False,
        )
    embed.set_footer(text="💡 tbBOT3rd X Dcinside", icon_url="https://i.imgur.com/d1Ef9W8.jpeg")
    if gallery.thumbnail:
        embed.set_thumbnail(url=gallery.thumbnail)
    return embed


def register_gallery_command(bot, gallery: Gallery) -> None:
    @bot.command(name=gallery.command, aliases=list(gallery.aliases),
                 help=f"{gallery.name} 갤러리의 인기글 TOP 10을 확인합니다.")
    async def show_gallery(ctx):
        loading = await ctx.reply(f"🔍 {gallery.name} 갤러리에서 인기글을 찾고 있어요!")
        try:
            posts = await crawl_gallery(gallery)
            if posts:
                await loading.edit(content=None, embed=format_gallery_embed(gallery, posts))
                return
        except Exception:
            logging.exception("%s 갤러리 명령어 오류", gallery.name)
        await loading.edit(
            content=f"⚠️ 지금은 인기글을 불러올 수 없어요. [{gallery.name} 갤러리 바로가기]({gallery.list_url})"
        )
