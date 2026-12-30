"""Discord prefix commands for public DCInside game galleries."""

import asyncio
from dataclasses import dataclass
import logging
import os
import time
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
import discord
import httpx


WORKER_URL = "https://dcinside-proxy.volumes-comfort0e.workers.dev"
REQUEST_TIMEOUT = 8
RECHECK_SECONDS = 60
MAX_CACHE_AGE = 6 * 60 * 60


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

    @property
    def mobile_url(self) -> str:
        return f"https://m.dcinside.com/board/{self.board_id}"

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
    return _number(cell.get_text(strip=True)) if cell else 0


def _number(text: str) -> int:
    value = text.strip().replace(",", "")
    return int(value) if value.isdecimal() else 0


def _mobile_posts(soup: BeautifulSoup, gallery: Gallery) -> list[GalleryPost]:
    posts = []
    prefix = f"/board/{gallery.board_id}/"
    for link in soup.select("ul.gall-detail-lst > li a.lt[href]"):
        target = urlsplit(link["href"])
        if target.netloc not in ("", "m.dcinside.com") or not target.path.startswith(prefix):
            continue
        number = target.path.removeprefix(prefix)
        title = link.select_one(".subjectin")
        info = link.select("ul.ginfo > li")
        # Minor galleries prepend a subject. Both formats end in author, date, views, votes.
        if not number.isdecimal() or not title or not title.get_text(strip=True) or len(info) < 4:
            continue
        if any(item.get_text(strip=True) in {"공지", "설문", "AD"} for item in info[:-4]):
            continue
        writer, date, views_cell, votes_cell = info[-4:]
        views_text = views_cell.get_text(strip=True)
        votes_text = votes_cell.get_text(strip=True)
        if not views_text.startswith("조회") or not votes_text.startswith("추천"):
            continue
        views = _number(views_text.removeprefix("조회"))
        recommends = _number(votes_text.removeprefix("추천"))
        # The text outside the nickname span can contain an IP prefix.
        nickname = writer.select_one("span")
        posts.append(GalleryPost(
            title=title.get_text(strip=True),
            author=nickname.get_text(strip=True) if nickname else "익명",
            uid="",
            date=date.get_text(strip=True),
            views=views,
            recommends=recommends,
            score=views * 0.3 + recommends * 10,
            url=gallery.post_url(number),
        ))
    return posts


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
    return posts or _mobile_posts(soup, gallery)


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

    browser = "chrome_android" if url.startswith("https://m.dcinside.com/") else "chrome"
    return requests.get(url, impersonate=browser, timeout=REQUEST_TIMEOUT, proxy=proxy)


async def _fetch_page(client: httpx.AsyncClient, gallery: Gallery, page: int, proxy: str | None,
                      *, previous: str | None = None) -> tuple[list[GalleryPost], str | None]:
    url = f"{gallery.list_url}&page={page}"
    # Mobile and desktop have different page sizes. Stay on one listing for this ranking.
    sources = ["curl_cffi", "mobile", "httpx", "worker"]
    if proxy:
        sources.insert(0, "proxy")
    if previous == "mobile":
        sources = ["mobile"]
    elif previous:
        sources = [previous] + [source for source in sources if source not in (previous, "mobile")]
    for source in sources:
        try:
            if source in {"proxy", "curl_cffi"}:
                response = await asyncio.to_thread(_fetch_gallery, url, proxy if source == "proxy" else None)
            elif source == "mobile":
                response = await asyncio.to_thread(_fetch_gallery, f"{gallery.mobile_url}?page={page}", None)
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
            return [], None
        if response.status_code != 200:
            logging.warning("%s 갤러리 %s페이지 %s HTTP %s", gallery.name, page, source, response.status_code)
            continue
        posts = await asyncio.to_thread(_parse_posts_from_html, response.text, gallery)
        if posts:
            logging.info("%s 갤러리 %s페이지 %s 게시글 %s개", gallery.name, page, source, len(posts))
            return posts, source
        logging.warning("%s 갤러리 %s페이지 %s 응답에 게시글 없음", gallery.name, page, source)
    return [], None


async def crawl_gallery(gallery: Gallery, max_pages: int = 3) -> list[GalleryPost]:
    posts = []
    try:
        async with asyncio.timeout(30):
            proxy = await get_free_proxy() if os.getenv("USE_PROXY", "").lower() == "true" else None
            source = None
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
                for page in range(1, max_pages + 1):
                    if page > 1:
                        await asyncio.sleep(2)
                    batch, source = await _fetch_page(client, gallery, page, proxy, previous=source)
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


class GalleryRanking:
    """Share a short-lived result across aliases and collapse concurrent requests."""

    def __init__(self, gallery: Gallery):
        self.gallery = gallery
        self.lock = asyncio.Lock()
        self.next_check = 0.0
        self.updated = 0.0
        self.embed: discord.Embed | None = None

    async def get(self) -> discord.Embed | None:
        async with self.lock:
            if time.monotonic() >= self.next_check:
                try:
                    posts = await crawl_gallery(self.gallery)
                    if posts:
                        self.embed = format_gallery_embed(self.gallery, posts)
                        self.updated = time.monotonic()
                except Exception:
                    logging.exception("%s 갤러리 조회 오류", self.gallery.name)
                self.next_check = time.monotonic() + RECHECK_SECONDS

            age = time.monotonic() - self.updated
            if self.embed is None or age >= MAX_CACHE_AGE:
                return None
            if age < RECHECK_SECONDS:
                return self.embed
            cached = self.embed.copy()
            when = discord.utils.format_dt(cached.timestamp, style="R")
            cached.description = f"⚠️ 새로 불러오지 못해 {when} 저장한 순위입니다.\n{cached.description}"
            return cached


def register_gallery_command(bot, gallery: Gallery) -> None:
    ranking = GalleryRanking(gallery)

    @bot.command(name=gallery.command, aliases=list(gallery.aliases),
                 help=f"{gallery.name} 갤러리의 인기글 TOP 10을 확인합니다.")
    async def show_gallery(ctx):
        loading = await ctx.reply(f"🔍 {gallery.name} 갤러리에서 인기글을 찾고 있어요!")
        embed = await ranking.get()
        if embed:
            await loading.edit(content=None, embed=embed)
            return
        await loading.edit(content=(
            f"⚠️ {gallery.name} 갤러리 순위를 가져오지 못했어요. "
            f"[개념글 보기]({gallery.mobile_url}?recommend=1) · [전체 글 보기]({gallery.list_url})"
        ))
