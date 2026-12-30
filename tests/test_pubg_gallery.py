import ast
import datetime
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands
import httpx

import pubg_gallery as gallery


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
        post, = gallery._parse_posts_from_html(LISTING)
        self.assertEqual(post.title, "테스트 글")
        self.assertEqual(post.url, gallery.POST_URL + "42")
        self.assertEqual((post.author, post.uid), ("작성자", "abc"))
        self.assertEqual(post.date, "2026-12-30 12:00:00")
        self.assertEqual((post.views, post.recommends, post.score), (1230, 2, 389.0))

    async def test_empty_html_and_403_fall_back_with_page_inside_worker_url(self):
        def respond(request):
            if request.url.host == "gall.dcinside.com":
                return httpx.Response(403)
            self.assertEqual(dict(request.url.params), {"url": gallery.GALLERY_URL + "&page=2"})
            return httpx.Response(200, text=LISTING)

        challenge = httpx.Response(200, text="<html>Just a moment...</html>" * 100)
        with patch.object(gallery, "_fetch_gallery", return_value=challenge):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                posts = await gallery._fetch_page(client, 2, None)
        self.assertEqual(len(posts), 1)

    async def test_missing_curl_uses_httpx_and_accepts_short_valid_html(self):
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, text=LISTING)
        with patch.object(gallery, "_fetch_gallery", side_effect=ImportError):
            posts = await gallery._fetch_page(client, 1, None)
        self.assertEqual(len(posts), 1)
        client.get.assert_awaited_once_with(gallery.GALLERY_URL + "&page=1")

    async def test_rate_limit_stops_requests_and_retains_earlier_pages(self):
        responses = [httpx.Response(200, text=LISTING), httpx.Response(429)]
        with (
            patch.dict(gallery.os.environ, USE_PROXY="false"),
            patch.object(gallery, "_fetch_gallery", side_effect=responses) as fetch,
            patch.object(gallery.asyncio, "sleep", new_callable=AsyncMock),
            patch.object(httpx.AsyncClient, "get") as fallback,
        ):
            posts = await gallery.crawl_pubg_mobile_gallery()
        self.assertEqual(len(posts), 1)
        self.assertEqual(fetch.call_count, 2)
        fallback.assert_not_awaited()

    async def test_alias_edits_loading_message_with_top_ten_or_gallery_link(self):
        # Register the real command without starting the gateway or loading bot state.
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.addAsyncCleanup(bot.close)
        crawl = AsyncMock()
        namespace = dict(bot=bot, discord=discord, datetime=datetime, logging=logging,
                         seoul_tz=datetime.timezone.utc, List=list, GalleryPost=gallery.GalleryPost,
                         GALLERY_URL=gallery.GALLERY_URL, crawl_pubg_mobile_gallery=crawl)
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text("utf-8"))
        names = {"format_pubg_gallery_embed", "pubg_mobile_gallery"}
        tree.body = [node for node in tree.body if getattr(node, "name", None) in names]
        exec(compile(tree, "main.py", "exec"), namespace)
        command = bot.get_command("모배")
        self.assertIs(command, bot.get_command("모배갤"))
        ctx = SimpleNamespace(author="test", reply=AsyncMock())
        edit = ctx.reply.return_value.edit
        posts = [gallery.GalleryPost(f"글 {i}", "익명", "", "", i, 0, i * 0.3, gallery.POST_URL + str(i))
                 for i in range(12)]
        crawl.return_value = posts + [posts[-1]]
        await command.callback(ctx)
        fields = edit.await_args.kwargs["embed"].fields
        self.assertEqual(len(fields), 10)
        self.assertTrue(fields[0].name.endswith("글 11"))
        self.assertTrue(fields[-1].name.endswith("글 2"))
        crawl.return_value = []
        await command.callback(ctx)
        self.assertIn(gallery.GALLERY_URL, edit.await_args.kwargs["content"])
