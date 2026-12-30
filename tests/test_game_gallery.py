from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands
import httpx

import game_gallery as gallery


BOARDS = {board.board_id: board for board in gallery.GALLERIES}
MOBILE = BOARDS["battlegroundmobile"]


LISTING = """
<table>
<tr class="ub-content us-post" data-no="99" data-type="icon_notice">
  <td class="gall_subject"><b>공지</b></td><td class="gall_tit"><a href="?no=99">공지</a></td>
</tr>
<tr class="ub-content"><td class="gall_subject">AD</td>
  <td class="gall_tit"><a href="?no=33">광고</a></td></tr>
<tr class="ub-content us-post" data-no="42">
  <td class="gall_subject">일반</td>
  <td class="gall_tit"><a href="/mgallery/board/view/?id=battlegroundmobile&amp;no=42&amp;page=1">테스트 글</a>
    <a class="reply_numbox" href="?no=42&amp;t=cv">[3]</a></td>
  <td class="gall_writer" data-uid="abc"><span class="nickname">작성자</span></td>
  <td class="gall_date" title="2026-12-30 12:00:00">12:00</td>
  <td class="gall_count">1,230</td><td class="gall_recommend">2</td>
</tr></table>
"""


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    def test_listing_excludes_pinned_posts_and_uses_stable_links(self):
        post, = gallery._parse_posts_from_html(LISTING, MOBILE)
        self.assertEqual(post.title, "테스트 글")
        self.assertEqual(post.url, MOBILE.post_url("42"))
        self.assertEqual((post.author, post.uid), ("작성자", "abc"))
        self.assertEqual(post.date, "2026-12-30 12:00:00")
        self.assertEqual((post.views, post.recommends, post.score), (1230, 2, 389.0))

    def test_regular_board_drops_notices_ads_and_other_galleries(self):
        html = """
        <table>
        <tr class="ub-content"><td class="gall_num">공지</td>
          <td class="gall_tit"><a href="?id=minecraft&amp;no=1">공지</a></td></tr>
        <tr class="ub-content"><td class="gall_num">AD</td>
          <td class="gall_tit"><a href="?no=2">광고</a></td></tr>
        <tr class="us-post"><td class="gall_num">3</td>
          <td class="gall_tit"><a href="/board/view/?id=minecraft&amp;no=3">건축</a></td></tr>
        </table>
        """
        post, = gallery._parse_posts_from_html(html + LISTING, BOARDS["minecraft"])
        self.assertEqual(post.title, "건축")
        self.assertEqual(post.url, "https://gall.dcinside.com/board/view/?id=minecraft&no=3")

    async def test_empty_html_and_403_fall_back_with_page_inside_worker_url(self):
        board = BOARDS["battlegrounds"]

        def respond(request):
            if request.url.host == "gall.dcinside.com":
                return httpx.Response(403)
            self.assertEqual(dict(request.url.params), {"url": board.list_url + "&page=2"})
            return httpx.Response(200, text=LISTING.replace("battlegroundmobile", board.board_id))

        challenge = httpx.Response(200, text="<html>Just a moment...</html>" * 100)
        with patch.object(gallery, "_fetch_gallery", return_value=challenge):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                posts = await gallery._fetch_page(client, board, 2, None)
        self.assertEqual(len(posts), 1)

    async def test_missing_curl_uses_httpx_and_accepts_short_valid_html(self):
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, text=LISTING)
        with patch.object(gallery, "_fetch_gallery", side_effect=ImportError):
            posts = await gallery._fetch_page(client, MOBILE, 1, None)
        self.assertEqual(len(posts), 1)
        client.get.assert_awaited_once_with(MOBILE.list_url + "&page=1")

    async def test_rate_limit_stops_requests_and_retains_earlier_pages(self):
        responses = [httpx.Response(200, text=LISTING), httpx.Response(429)]
        with (
            patch.dict(gallery.os.environ, USE_PROXY="false"),
            patch.object(gallery, "_fetch_gallery", side_effect=responses) as fetch,
            patch.object(gallery.asyncio, "sleep", new_callable=AsyncMock),
            patch.object(httpx.AsyncClient, "get") as fallback,
        ):
            posts = await gallery.crawl_gallery(MOBILE)
        self.assertEqual(len(posts), 1)
        self.assertEqual(fetch.call_count, 2)
        fallback.assert_not_awaited()

    async def test_all_commands_and_aliases_use_the_right_board(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.addAsyncCleanup(bot.close)
        for board in gallery.GALLERIES:
            gallery.register_gallery_command(bot, board)
        cases = (
            ("모배갤 모배 pubgm 배그모바일", "배틀그라운드 모바일", "mgallery/board", "battlegroundmobile"),
            ("옵치 오버워치", "오버워치 2", "mgallery/board", "overwatch2"),
            ("탈콥 타르코프", "타르코프", "mgallery/board", "eft"),
            ("배그 배틀그라운드", "배틀그라운드", "board", "battlegrounds"),
            ("gta 그타", "GTA 6", "mgallery/board", "gta6"),
            ("마크 마인크래프트", "마인크래프트", "board", "minecraft"),
        )
        for names, game, path, board_id in cases:
            with self.subTest(game=game), patch.object(gallery, "crawl_gallery") as crawl:
                base = f"https://gall.dcinside.com/{path}"
                url = f"{base}/lists/?id={board_id}"
                board = BOARDS[board_id]
                self.assertEqual(board.list_url, url)
                self.assertEqual(board.post_url("42"), f"{base}/view/?id={board_id}&no=42")
                command = bot.get_command(names.split()[0])
                for alias in names.split():
                    self.assertIs(bot.get_command(alias), command)
                ctx = SimpleNamespace(reply=AsyncMock())
                edit = ctx.reply.return_value.edit
                crawl.return_value = [gallery.GalleryPost("글", "익명", "", "", 1, 0, 0.3, board.post_url("42"))]
                await command.callback(ctx)
                crawl.assert_awaited_once_with(board)
                self.assertIn(game, ctx.reply.await_args.args[0])
                embed = edit.await_args.kwargs["embed"]
                self.assertEqual(embed.url, url)
                self.assertIn(game + " 갤러리", embed.title)
                self.assertIn(board.post_url("42"), embed.fields[0].value)
                crawl.return_value = []
                await command.callback(ctx)
                self.assertIn(url, edit.await_args.kwargs["content"])

    def test_ranking_uses_ten_distinct_posts(self):
        posts = [gallery.GalleryPost(f"글 {i}", "익명", "", "", i, 0, i * 0.3, MOBILE.post_url(str(i)))
                 for i in range(12)]
        fields = gallery.format_gallery_embed(MOBILE, posts + [posts[-1]]).fields
        self.assertEqual(len(fields), 10)
        self.assertTrue(fields[0].name.endswith("글 11"))
        self.assertTrue(fields[-1].name.endswith("글 2"))
