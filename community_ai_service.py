"""Prefix command handlers and single-replica monthly publishing lifecycle."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re

import discord

from ai_providers import AIProviderError
from bot_ui import is_admin_authorized
from community_ai import (KST, NEWS_PROMPT, PROFILE_PROMPT, collect, digest, month, next_schedule,
                          parse_output, payload, public_channel, scheduled)
from community_ai_store import Unavailable
from community_ai_views import NO_PINGS, confirmation, issue_key, newspaper, profile_card

LOG = logging.getLogger(__name__)
MENTION = re.compile(r"<@!?(\d{1,20})>")
USAGE = "지정 채널에서 !분석 @회원처럼 실제 회원 한 명을 멘션해 주세요."
NEWS_HELP = "!신문 상태 · !신문 진행 [YYYY-MM] · !신문 미리보기 [YYYY-MM] · !신문 발행 [YYYY-MM]"
CHANGED = "메시지나 채널 상태가 바뀌어 작업을 중단했어요."
NEWS_NOTICE = ("도리일보는 별도 동의 없이 지정된 공개 대화방에서 오간 대화를 기사로 써요. "
               "개인정보를 가린 대화 일부를 Google Gemini에 보내요.")


def now():
    return datetime.now(KST)


def news_sample_shortfall(samples):
    if len(samples) < 10:
        return f"기사에 쓸 대화가 {10 - len(samples)}개 더 필요해요."
    if max(Counter(s.author for s in samples).values()) > len(samples) * 0.8:
        return "한 회원의 대화가 표본의 80%를 넘어요."
    return None


def news_counts(stats, samples):
    return f"집계한 메시지 {stats.total:,}개 · 활동일 {len(stats.days)}일 · 기사 표본 {len(samples)}개"


def failure(error):
    if isinstance(error, Unavailable):
        return error.code, str(error)
    if isinstance(error, discord.Forbidden):
        return "forbidden", "Discord 접근 권한을 확인해 주세요."
    if isinstance(error, discord.NotFound):
        return "not_found", "회원, 채널 또는 메시지를 더 이상 확인할 수 없어요."
    if isinstance(error, TimeoutError):
        return "timeout", "조회 또는 전송 시간이 초과되었어요."
    if isinstance(error, discord.HTTPException):
        return "discord_http", "Discord 요청을 완료하지 못했어요."
    return "internal", "작업을 완료하지 못했어요. 운영자에게 알려 주세요."


async def reply(ctx, content=None, **kwargs):
    return await ctx.reply(content, mention_author=False, allowed_mentions=NO_PINGS, **kwargs)


@dataclass(eq=False)
class Job:
    guild: int
    channels: set
    key: tuple
    invalid: bool = False
    preview: bool = False
    stage: str = ""
    details: str = ""

    def check(self):
        if self.invalid:
            raise Unavailable("changed", CHANGED)


class CommunityAI:
    def __init__(self, bot, config, store, generate, metric, forbidden):
        self.bot = bot
        self.config = config
        self.store = store
        self.generate = generate
        self.metric = metric
        self.forbidden = forbidden
        self.jobs = set()
        self.generating = False
        self.history_slots = asyncio.Semaphore(2)
        self.news_lock = asyncio.Lock()
        self.scheduler = None
        self.retained = None

    def channels(self, guild, scope):
        cfg = self.config.guilds.get(getattr(guild, "id", None))
        if not cfg or not getattr(self.config, scope) or not (cfg.news if scope == "news" else cfg.profiles):
            raise Unavailable("disabled", "이 서버에서 해당 AI 기능을 사용할 수 없어요.")
        return cfg

    def routes(self, guild, cfg, actor, dest):
        if guild.unavailable or not self.bot.is_ready():
            raise Unavailable("guild_unavailable", "서버 연결을 확인한 후 다시 시도해 주세요.")
        channels = [public_channel(guild, i, actor, self.forbidden) for i in cfg.sources]
        out = public_channel(guild, dest, actor, self.forbidden, output=True) if dest is not None else None
        return channels, out

    async def history(self, channels, start, end, *, target=None, granted_at=None):
        async with asyncio.timeout(self.config.history_timeout), self.history_slots:
            return await collect(channels, start, end, self.config, target=target, granted_at=granted_at)

    @contextmanager
    def job(self, guild, cfg, dest, key):
        if any(j.guild == guild.id and j.key == key for j in self.jobs):
            raise Unavailable("busy", "같은 요청을 처리 중이에요.")
        job = Job(guild.id, set(cfg.sources), key)
        if dest is not None:
            job.channels.add(dest)
        self.jobs.add(job)
        try:
            yield job
        finally:
            self.jobs.discard(job)

    def invalidate(self, guild=None, channel=None):
        for job in self.jobs:
            if (guild is None or job.guild == guild) and (channel is None or channel in job.channels):
                job.invalid = True

    async def validate(self, job, guild, cfg, actor, dest, samples, *, verify, granted_at=None):
        job.check()
        sources, _ = self.routes(guild, cfg, actor, dest)
        if verify:
            by_id = {channel.id: channel for channel in sources}
            async with asyncio.timeout(self.config.history_timeout), self.history_slots:
                for index, sample in enumerate(samples):
                    job.check()
                    if job.key[0] == "news":
                        job.stage = f"게재 전 대화 검증 중 ({index}/{len(samples)}개 완료)"
                    current = await by_id[sample.channel].fetch_message(sample.message)
                    if (current.author.id != sample.author or digest(current.content) != sample.revision
                            or current.id != sample.message):
                        raise Unavailable("changed", CHANGED)
        target = job.key[1] if job.key[0] == "profile" else None
        if target is not None:
            member = await guild.fetch_member(target)
            if member.bot or member.guild.id != guild.id:
                raise Unavailable("invalid_member", USAGE)
        if actor:
            actor = await guild.fetch_member(actor.id)
            if job.key[0] in ("news", "readiness"):
                self.admin(actor, guild)
        # Repeat after the final await. Discord objects/consents may have changed during verification.
        _, out = self.routes(guild, cfg, actor, dest)
        if target is not None and self.store.profile_grant(guild.id, target) != granted_at:
            raise Unavailable("changed", "회원 분석 동의가 바뀌어 분석을 중단했어요.")
        job.check()
        return out

    async def summary(self, encoded, profile, actor):
        self.generating = True
        try:
            async with asyncio.timeout(self.config.generation_timeout):
                raw = await self.generate(encoded, system_prompt=PROFILE_PROMPT if profile else NEWS_PROMPT,
                                          max_tokens=800 if profile else 1200,
                                          requester_id=actor.id if actor else None)
            return parse_output(raw, profile)
        except (ValueError, RecursionError):
            self.metric("community_ai_invalid_response")
        except (AIProviderError, TimeoutError) as error:
            reason = getattr(error, "code", None)
            if reason not in {"authentication", "quota", "timeout", "model_unavailable", "network", "server",
                              "minute_limit", "user_cooldown", "daily_limit", "blocked", "configuration"}:
                reason = "timeout" if isinstance(error, TimeoutError) else "provider"
            LOG.info("event=community_ai_generation_failed reason=%s", reason)
            self.metric("community_ai_generation_failed")
        finally:
            self.generating = False
        return None

    def idle_ai(self):
        if self.generating:
            raise Unavailable("busy", "다른 AI 리포트를 생성 중이에요. 잠시 후 시도해 주세요.")

    def maintenance(self):
        today = now().date()
        if self.retained != today:
            self.store.retain(now().timestamp())
            self.retained = today

    async def profile(self, ctx, raw):
        guild, actor = ctx.guild, ctx.author
        cfg = self.channels(guild, "profile")
        dest = ctx.channel.id
        if dest not in cfg.profiles:
            raise Unavailable("wrong_channel", USAGE)
        channels, _ = self.routes(guild, cfg, actor, dest)
        end = now()
        match = MENTION.fullmatch(raw.strip())
        mentions = ctx.message.mentions
        if not match or len(mentions) != 1 or int(match[1]) != mentions[0].id or mentions[0].bot:
            self.store.gate(guild.id, [("lookup_request", actor.id, 60)], end.timestamp())
            raise Unavailable("invalid_mention", USAGE)
        target = mentions[0].id
        self.maintenance()
        with self.job(guild, cfg, dest, ("profile", target)) as job:
            self.store.gate(guild.id, [("lookup_request", actor.id, 60), ("lookup_target", target, 60),
                                       ("requester", actor.id, self.config.requester),
                                       ("target", target, self.config.target)], end.timestamp())
            granted_at = self.store.profile_grant(guild.id, target)
            if granted_at is None:
                raise Unavailable("consent_denied", "해당 회원이 직접 !AI동의 분석을 입력해 주세요. 봇을 재시작하면 다시 동의해야 해요.")
            member = await guild.fetch_member(target)
            if member.guild.id != guild.id or member.bot:
                raise Unavailable("invalid_member", USAGE)
            start = max(end - timedelta(days=self.config.days), datetime.fromtimestamp(granted_at, KST))
            async with ctx.typing():
                stats = await self.history(channels, start, end, target=target, granted_at=granted_at)
                encoded, samples = payload(stats, f"{start:%Y-%m-%d}~{end:%Y-%m-%d}", True)
                await self.validate(job, guild, cfg, actor, dest, samples, granted_at=granted_at, verify=False)
                if len(samples) < 8 or len(stats.days) < 2:
                    self.store.finish_lookup(guild.id, actor.id, target, now().timestamp())
                    self.metric("community_profile_insufficient")
                    await reply(ctx, f"아직 분석할 대화가 충분하지 않아요 (적격 메시지 {stats.total}개 / 활동일 {len(stats.days)}일).")
                    return
                self.idle_ai()
                self.store.daily_attempt(guild.id, now().date().isoformat(), now().timestamp(), self.config.daily)
                try:
                    ai = await self.summary(encoded, True, actor)
                    await self.validate(job, guild, cfg, actor, dest, samples, granted_at=granted_at, verify=True)
                finally:
                    self.store.finish_lookup(guild.id, actor.id, target, now().timestamp())
                card = profile_card(member, start, end, stats, ai, len(samples), self.config.show_hours)
                sent = await reply(ctx, embed=card)
                try:
                    job.check()
                    self.store.record_post(guild.id, target, actor.id, dest, sent.id, now().timestamp(), bool(ai))
                except Exception:
                    await sent.delete()
                    raise
                self.metric("community_profile_success" if ai else "community_profile_stats_only")

    async def consent(self, ctx, raw, enable):
        guild = ctx.guild
        scope = raw.strip()
        if guild and scope == "신문":
            cfg = self.config.guilds.get(guild.id)
            if not (cfg and cfg.news and self.config.news):
                await reply(ctx, "이 서버의 도리일보는 꺼져 있어요.")
                return
            await reply(ctx, NEWS_NOTICE + "\n회원 분석 동의와는 별개예요.")
            return
        if not guild or scope not in ("분석", "전체"):
            raise Unavailable("usage", "서버에서 !AI동의 분석 또는 !AI철회 분석을 입력해 주세요.")
        if enable:
            cfg = self.channels(guild, "profile")
            if ctx.channel.id not in {*cfg.sources, *cfg.profiles}:
                raise Unavailable("disabled", "지정된 공개 대화방에서 동의해 주세요.")
            public_channel(guild, ctx.channel.id, ctx.author, self.forbidden, output=True)
            notice = ("**회원 분석 동의**\n동의한 뒤 지정된 공개 대화방에 쓴 글만 분석해요. "
                      "대화 일부를 Google Gemini에 보내기 전에 개인정보를 가리지만, 일부가 남을 수 있어요.\n"
                      f"다른 회원도 내 카드를 요청할 수 있어요. 최근 {self.config.days}일 이내의 분석 결과와 "
                      "프로필 사진을 지정 채널에 공개해요.\n"
                      "봇을 재시작하면 동의가 풀려요. 언제든 !AI철회 분석으로 철회할 수 있어요. "
                      "동의하려면 60초 안에 확인해 주세요.")
            if not await confirmation(ctx, notice):
                return
            public_channel(guild, ctx.channel.id, ctx.author, self.forbidden, output=True)
        self.store.set_profile_consent(guild.id, ctx.author.id, now().timestamp(), enable)
        if enable:
            await reply(ctx, "회원 분석에 동의했어요. 봇을 재시작하면 다시 동의해 주세요.")
            return
        for job in self.jobs:
            if job.guild == guild.id and job.key == ("profile", ctx.author.id):
                job.invalid = True
        remaining = 0
        for channel_id, message_id in self.store.posts(guild.id, ctx.author.id):
            try:
                channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
                if channel.guild.id != guild.id:
                    raise Unavailable("channel_access", CHANGED)
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                pass
            except (discord.HTTPException, TimeoutError, Unavailable):
                remaining += 1
                continue
            self.store.forget_post(guild.id, ctx.author.id, channel_id, message_id)
        notice = "회원 분석 동의를 철회했어요."
        if remaining:
            notice += f" 최근 카드 {remaining}개의 삭제 여부를 확인하지 못했어요."
        await reply(ctx, notice + " 남아 있는 카드는 운영자에게 삭제를 요청해 주세요. "
                    "이미 보낸 대화나 캡처는 회수할 수 없어요.")

    @staticmethod
    def admin(actor, guild):
        if not guild or not is_admin_authorized(actor, guild):
            raise Unavailable("admin_only", "서버 소유자 또는 등록된 파딱만 신문을 운영할 수 있어요.")

    def news_destinations(self, guild, actor):
        """Keep Discord's channel order. Only configured sources are read for articles."""
        destinations = []
        for channel in guild.text_channels:
            try:
                public_channel(guild, channel.id, actor, self.forbidden, output=True)
            except Unavailable:
                continue
            destinations.append(channel.id)
        return tuple(destinations)

    async def existing_issue(self, channel, period):
        # Also recognize the footer used before the multi-channel rollout.
        keys = {issue_key(period), f"도리일보 · {period}"}
        async with asyncio.timeout(self.config.history_timeout), self.history_slots:
            async for message in channel.history(limit=200):
                if message.author.id != self.bot.user.id:
                    continue
                for embed in message.embeds:
                    if (embed.footer.text or "").split("\n")[-1] in keys:
                        return message.id
        return None

    async def prepare_issue(self, job, guild, cfg, actor, period):
        start, end = month(now(), period)
        channels, _ = self.routes(guild, cfg, actor, None)
        job.stage = "대화 집계 중"
        stats = await self.history(channels, start, end)
        encoded, samples = payload(stats, period, False)
        job.stage = "기사 작성 조건 확인 중"
        job.details = news_counts(stats, samples)
        await self.validate(job, guild, cfg, actor, None, samples, verify=False)
        ai, used = None, []
        if not news_sample_shortfall(samples):
            self.idle_ai()
            if job.preview or self.store.use_news_ai(guild.id, period):
                used = samples
                job.stage = "AI 기사 작성 중"
                ai = await self.summary(encoded, False, actor)
        job.stage = "게재 전 확인 중"
        edition = "AI 기사" if ai else ("통계판" if stats.total else "조용한 달")
        job.details += f" · {edition}"
        await self.validate(job, guild, cfg, actor, None, used, verify=True)
        return newspaper(guild.name, period, stats, ai), bool(ai)

    async def pending_channels(self, job, guild, actor, period):
        row = self.store.news(guild.id, period)
        pending = []
        for index, cid in enumerate(row["destinations"]):
            job.check()
            job.stage = f"기존 게시물 확인 중 ({index}/{len(row['destinations'])}곳 완료)"
            if cid in row["messages"] or cid in row["uncertain"]:
                continue
            try:
                channel = public_channel(guild, cid, actor, self.forbidden, output=True)
                existing = await self.existing_issue(channel, period)
            except (Unavailable, discord.HTTPException, OSError):
                self.metric("community_news_channel_held")
                continue
            if existing is None:
                pending.append(cid)
            else:
                self.store.delivery(guild.id, period, cid, existing)
        job.check()
        return pending

    async def send_issue(self, job, guild, cfg, actor, period, pending, embed):
        for cid in pending:
            job.check()
            if actor:
                self.admin(actor, guild)
            self.routes(guild, cfg, actor, None)
            try:
                channel = public_channel(guild, cid, actor, self.forbidden, output=True)
                nonce = digest(f"{guild.id}:{period}:{cid}").hex()[:24]
                sent = await channel.send(embed=embed, allowed_mentions=NO_PINGS, nonce=nonce)
            except (Unavailable, discord.Forbidden, discord.NotFound):
                self.metric("community_news_channel_held")
                continue
            except (discord.HTTPException, OSError):
                # A timeout may have occurred after Discord accepted this copy.
                self.store.delivery(guild.id, period, cid, None)
                self.metric("community_news_channel_uncertain")
                continue
            if job.invalid:
                await sent.delete()
                job.check()
            self.store.delivery(guild.id, period, cid, sent.id)

    async def publish(self, guild, period, actor=None, preview=False, *, confirmed=None):
        cfg = self.channels(guild, "news")
        if actor:
            self.admin(actor, guild)
        with self.job(guild, cfg, None, ("news", period)) as job:
            job.preview = preview
            async with self.news_lock:
                job.check()
                destinations = () if preview else self.news_destinations(guild, actor)
                if confirmed is not None and confirmed != destinations:
                    raise Unavailable("changed", "대화방 목록이 바뀌었어요. 다시 확인해 주세요.")
                self.store.reserve_news(guild.id, period, destinations, now().timestamp(),
                                        preview=preview, manual=actor is not None)
                if preview:
                    embed, _ = await self.prepare_issue(job, guild, cfg, actor, period)
                    job.stage = "미리보기 DM 전송 중"
                    sent = await actor.send(embed=embed, allowed_mentions=NO_PINGS)
                    if job.invalid:
                        await sent.delete()
                        job.check()
                    return
                state = "reserved"
                try:
                    self.routes(guild, cfg, actor, None)
                    if not destinations:
                        raise Unavailable("channel_send", "신문을 올릴 수 있는 공개 대화방이 없어요.")
                    pending = await self.pending_channels(job, guild, actor, period)
                    if pending:
                        embed, has_ai = await self.prepare_issue(job, guild, cfg, actor, period)
                        self.store.transition(guild.id, period, state, "sending", now().timestamp())
                        state = "sending"
                        await self.send_issue(job, guild, cfg, actor, period, pending, embed)
                except Exception as error:
                    self.store.transition(guild.id, period, state, "held", now().timestamp(), error=failure(error)[0])
                    raise
                row = self.store.news(guild.id, period)
                missing = set(destinations) - row["messages"].keys()
                if not missing:
                    status = "published"
                elif missing <= row["uncertain"]:
                    status = "uncertain"
                else:
                    status = "partial" if row["messages"] else "held"
                self.store.transition(guild.id, period, state, status, now().timestamp())
                if status != "published":
                    self.metric("community_news_" + status)
                elif pending:
                    self.metric("community_news_published")
                    if not has_ai:
                        self.metric("community_news_stats_only")
                elif actor:
                    raise Unavailable("duplicate", "이미 모든 대화방에 발행된 호예요.")
                return self.store.news(guild.id, period)

    @staticmethod
    def issue_status(row):
        labels = {"reserved": "준비 중", "sending": "배달 중", "published": "발행 완료",
                  "held": "발행 보류", "partial": "일부 발행", "uncertain": "전송 확인 필요"}
        targets = set(row["destinations"])
        count = len(targets.intersection(row["messages"]))
        label = labels[row["status"]]
        text = f"{issue_key(row['period'])} · {label}"
        if targets:
            text += f" · {count}/{len(targets)}곳"
        uncertain = len(targets & row["uncertain"])
        if uncertain and row["status"] != "uncertain":
            text += f" · 전송 확인 필요 {uncertain}곳"
        if row["status"] == "partial":
            text += f"\n미발행분은 !신문 발행 {row['period']} 명령으로 다시 보낼 수 있어요."
        return text

    def active_news(self, gid, period=None):
        jobs = [j for j in self.jobs if j.guild == gid and j.key[0] == "news"
                and (period is None or j.key[1] == period)]
        # Only one job can hold news_lock. Show it ahead of queued issues.
        lines = []
        for job in sorted(jobs, key=lambda j: (not j.stage, j.key[1]))[:5]:
            title = issue_key(job.key[1]) + (" 미리보기" if job.preview else "")
            row = None if job.preview else self.store.news(gid, job.key[1])
            if job.invalid:
                lines.append(f"{title} · 변경 감지로 중단 중")
            elif row and row["status"] == "sending":
                lines.append(self.issue_status(row))
            else:
                lines.append(f"{title} · {job.stage or '작업 순서 대기 중'}")
            if job.details:
                lines.append(job.details)
        if len(jobs) > 5:
            lines.append(f"그 외 {len(jobs) - 5}건 대기 중")
        return "\n".join(lines)

    async def news_readiness(self, ctx, cfg, at, period):
        guild, actor = ctx.guild, ctx.author
        if period == at.strftime("%Y-%m"):
            start, end = month(at)[1], at
        else:
            try:
                start, end = month(at, period)
            except Unavailable:
                raise Unavailable("invalid_month", "이번 달이나 이전 달을 YYYY-MM 형식으로 입력해 주세요.") from None
        row = self.store.news(guild.id, period)
        if row and row["status"] not in ("held", "partial"):
            return self.issue_status(row)

        channels, _ = self.routes(guild, cfg, actor, None)
        if not self.news_destinations(guild, actor):
            raise Unavailable("channel_send", "신문을 올릴 수 있는 공개 대화방이 없어요.")
        # A read-only check must never reserve the issue or block its scheduled publication.
        with self.job(guild, cfg, None, ("readiness",)) as job:
            async with ctx.typing():
                stats = await self.history(channels, start, end)
                _, samples = payload(stats, period, False)
                await self.validate(job, guild, cfg, actor, None, samples, verify=False)
        live = self.active_news(guild.id, period)
        if live:
            return live
        row = self.store.news(guild.id, period)
        if row and row["status"] not in ("held", "partial"):
            return self.issue_status(row)
        reason = news_sample_shortfall(samples)
        if not stats.total:
            outlook = "집계할 대화가 없어 ‘조용한 달’로 발행할 수 있어요."
        elif row and row["ai_attempts"]:
            outlook = "이미 AI 작성을 시도해 재발행 시 통계판을 보내요."
        elif reason:
            outlook = f"지금은 통계판을 만들 수 있어요. {reason}"
        else:
            outlook = "AI 기사 작성 조건을 충족했어요. AI 작성에 실패하면 통계판을 보내요."
        return (f"{issue_key(period)} · {at:%m/%d %H:%M} 기준 (한국 시간)\n"
                f"{news_counts(stats, samples)}\n{outlook}\n실제 발행 때 대화를 다시 집계해요.")

    def news_schedule(self, gid, at):
        previous = month(at)[0].strftime("%Y-%m")
        due = next_schedule(at, self.config, activated=self.store.activated_at(gid),
                            processed=self.store.news(gid, previous) is not None)
        return month(due)[0].strftime("%Y-%m"), due

    async def news_status(self, ctx, cfg, args):
        gid, at = ctx.guild.id, now()
        upcoming, due = self.news_schedule(gid, at)
        period = args[1] if len(args) == 2 else None
        live = self.active_news(gid, period)
        if live:
            status = live
        elif args[0] == "진행":
            status = await self.news_readiness(ctx, cfg, at, period or upcoming)
            # Publication can start or finish while the read-only check is scanning.
            at = now()
            upcoming, due = self.news_schedule(gid, at)
        else:
            row = self.store.news(gid)
            status = self.issue_status(row) if row else ""
        schedule = "정기 발행 순서 대기 중" if due <= at else "정기 발행 예정"
        destinations = len(self.news_destinations(ctx.guild, ctx.author))
        lines = [status] if status else []
        title = "" if status.startswith(issue_key(upcoming)) else f"{issue_key(upcoming)} · "
        lines.append(f"{title}{schedule} {due:%Y-%m-%d %H:%M} (한국 시간)")
        lines.append(f"집계할 대화방 {len(cfg.sources)}곳 · 발행 가능한 공개 대화방 {destinations}곳")
        if args[0] == "상태":
            if not live:
                lines.append("정기 발행 시각부터 대화를 집계해요. `!신문 진행`으로 지금 미리 확인할 수 있어요.")
            lines.extend([NEWS_NOTICE, "봇을 재시작하면 발행 기록이 초기화돼요."])
        await reply(ctx, "📰 " + "\n".join(lines))

    async def news_command(self, ctx, raw):
        guild, actor = ctx.guild, ctx.author
        self.admin(actor, guild)
        args = raw.split()
        if not args:
            await reply(ctx, NEWS_HELP)
            return
        cfg = self.config.guilds.get(guild.id)
        query = args == ["상태"] or (args[0] == "진행" and len(args) <= 2)
        if query and not (cfg and cfg.news and self.config.news):
            await reply(ctx, "이 서버의 도리일보는 꺼져 있어요.")
            return
        cfg = self.channels(guild, "news")
        if query:
            await self.news_status(ctx, cfg, args)
            return
        if len(args) > 2 or args[0] not in ("미리보기", "발행"):
            raise Unavailable("usage", NEWS_HELP)
        start, _ = month(now(), args[1] if len(args) == 2 else None)
        period = start.strftime("%Y-%m")
        self.routes(guild, cfg, actor, None)
        if args[0] == "미리보기":
            await self.publish(guild, period, await guild.fetch_member(actor.id), preview=True)
            await reply(ctx, "미리보기를 DM으로 보냈어요.")
            return
        row = self.store.news(guild.id, period)
        if row and row["status"] not in ("held", "partial"):
            raise Unavailable("duplicate", "이미 처리된 호예요. !신문 상태를 확인해 주세요.")
        destinations = self.news_destinations(guild, actor)
        if not destinations:
            raise Unavailable("channel_send", "신문을 올릴 수 있는 공개 대화방이 없어요.")
        if not await confirmation(ctx, f"{issue_key(period)}를 이 서버의 공개 대화방 {len(destinations)}곳에 "
                                  "차례로 올릴까요? 이미 올린 곳은 건너뛰어요. (60초)"):
            return
        result = await self.publish(guild, period, await guild.fetch_member(actor.id), confirmed=destinations)
        await reply(ctx, self.issue_status(result))

    async def tick(self):
        self.maintenance()
        if not self.config.news:
            return
        for gid, cfg in self.config.guilds.items():
            guild = self.bot.get_guild(gid)
            if not guild or not cfg.news:
                continue
            try:
                at = now()
                activated = self.store.activate(gid, at.timestamp())
                period = month(at)[0].strftime("%Y-%m")
                if scheduled(at, activated, self.config) and not self.store.news(gid, period):
                    await self.publish(guild, period)
            except Exception as error:
                LOG.warning("event=community_news_held reason=%s", failure(error)[0])
                self.metric("community_news_held")

    async def loop(self):
        while True:
            await self.bot.wait_until_ready()
            await self.tick()
            await asyncio.sleep(600)

    def start(self):
        if (self.config.news or self.config.profile) and self.config.guilds and (not self.scheduler or self.scheduler.done()):
            self.scheduler = asyncio.create_task(self.loop())

    async def close(self):
        self.invalidate()
        if self.scheduler:
            self.scheduler.cancel()
            with suppress(asyncio.CancelledError):
                await self.scheduler
            self.scheduler = None

    async def dispatch(self, ctx, handler, *args):
        try:
            await handler(ctx, *args)
        except Exception as error:
            code, message = failure(error)
            LOG.info("event=community_command_stopped reason=%s", code)
            self.metric({"consent_denied": "community_profile_consent_denied",
                         "quota_denied": "community_ai_quota_denied"}.get(code, "community_command_stopped"))
            await reply(ctx, message)


def register(bot, service):
    @bot.command(name="분석")
    async def profile(ctx, *, member=""):
        await service.dispatch(ctx, service.profile, member)

    @bot.command(name="신문")
    async def news(ctx, *, action=""):
        await service.dispatch(ctx, service.news_command, action)

    @bot.command(name="AI동의")
    async def consent(ctx, *, scope=""):
        await service.dispatch(ctx, service.consent, scope, True)

    @bot.command(name="AI철회")
    async def withdraw(ctx, *, scope=""):
        await service.dispatch(ctx, service.consent, scope, False)

    # Independent listeners keep the existing moderation/deletion event handlers intact.
    async def raw(event):
        if event.guild_id:
            service.invalidate(event.guild_id, event.channel_id)

    async def channel_change(*args):
        ch = args[-1]
        service.invalidate(ch.guild.id)

    async def disconnect():
        service.invalidate()

    async def guild_change(*args):
        service.invalidate(args[-1].id)

    for event in ("on_raw_message_edit", "on_raw_message_delete", "on_raw_bulk_message_delete"):
        bot.add_listener(raw, event)
    for event in ("on_guild_channel_update", "on_guild_channel_delete", "on_guild_role_update",
                  "on_guild_role_create", "on_guild_role_delete"):
        bot.add_listener(channel_change, event)
    for event in ("on_guild_update", "on_guild_remove", "on_guild_unavailable"):
        bot.add_listener(guild_change, event)
    bot.add_listener(disconnect, "on_disconnect")
