"""Discord presentation for monthly issues, member cards and explicit confirmation."""
import discord

from community_ai import KST, unsafe

NO_PINGS = discord.AllowedMentions.none()


def plain(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))


def issue_key(period):
    return f"도리일보 · {period}"


def newspaper(period, start, end, stats, ai, samples, channels):
    year, mon = period.split("-")
    title = f"📰 도리일보 | {year}년 {mon}월호"
    headline = ai["headline"] if ai else ("조용했던 한 달" if not stats.total else "숫자로 보는 이번 달")
    embed = discord.Embed(title=title, description=plain(headline), color=0x283B59)
    lines = [f"적격 메시지 {stats.total:,}개 · 활동일 {len(stats.days)}일"]
    if len(stats.members) >= 3:
        lines.append(f"활동 회원 {len(stats.members)}명")
    if stats.days:
        peak = min(stats.days, key=lambda d: (-stats.days[d], d))
        lines.append(f"가장 활발했던 날 {peak}")
    embed.add_field(name="📊 지정 공개 채널 활동", value="\n".join(lines), inline=False)
    if ai:
        stories = [f"**{plain(s['title'])}** — {plain(s['summary'])}" for s in ai["stories"]]
        if stories:
            # Individual fields also bound the length after Markdown escaping.
            for i, story in enumerate(stories, 1):
                embed.add_field(name=f"이달의 이야기 {i}", value=story, inline=False)
        if ai["keywords"]:
            embed.add_field(name="🏷️ 화제의 키워드", value=" · ".join(map(plain, ai["keywords"])), inline=False)
        embed.add_field(name="✍️ 편집장의 한마디", value=plain(ai["editor_note"]), inline=False)
    embed.set_footer(text=(f"{start:%Y-%m-%d} 이상 ~ {end:%Y-%m-%d} 미만 KST · 공개 채널 {channels}개 조회 완료\n"
                           f"AI 입력 표본 {samples}개 · " + ("AI 요약에는 오류가 있을 수 있어요." if ai else "통계 전용 월간호")
                           + f"\n{issue_key(period)}"))
    return embed


def profile_card(target, start, end, stats, ai, samples, show_hours):
    name = target.display_name
    embed = discord.Embed(title="🔎 도리봇 AI 회원 분석", color=0x5865F2,
                          description=plain(name[:80]) if not unsafe(name) else "대상 회원")
    embed.set_thumbnail(url=target.display_avatar.url)
    if ai:
        embed.add_field(name=plain(ai["title"]), value=" · ".join(map(plain, ai["tags"])) or "대화 스타일", inline=False)
    n = stats.total
    lines = [f"적격 메시지 {n:,}개 · 활동일 {len(stats.days)}일 · 평균 길이 {stats.length/n:.1f}자",
             f"질문형 {stats.questions/n:.0%} · 웃음 표현 {stats.laughs/n:.0%}"]
    if show_hours:
        peak = max(stats.hours.values())
        lines.append("최다 시간대(KST) " + " · ".join(f"{i*6:02}~{(i+1)*6:02}시"
                     for i in sorted(stats.hours) if stats.hours[i] == peak))
    embed.add_field(name="📊 대화 활동 기록", value="\n".join(lines), inline=False)
    if ai:
        if ai["observations"]:
            embed.add_field(name="💬 대화 스타일", value="\n".join("• " + plain(s) for s in ai["observations"]), inline=False)
        embed.add_field(name="✨ 도리봇의 한마디", value=plain(ai["comment"]), inline=False)
    embed.set_footer(text=(f"{start.astimezone(KST):%Y-%m-%d %H:%M} ~ {end.astimezone(KST):%Y-%m-%d %H:%M} KST"
                           f" · 지정 공개 채널 조회 완료 · AI 입력 표본 {samples}개\n"
                           + ("표본에 근거한 오락용 분석이며 오류가 있을 수 있어요." if ai else "AI 총평 미생성 · 통계만 표시")))
    return embed


class Confirm(discord.ui.View):
    def __init__(self, owner):
        super().__init__(timeout=60)
        self.owner = owner
        self.accepted = False

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner:
            return True
        await interaction.response.send_message("요청한 본인만 확인할 수 있어요.", ephemeral=True, allowed_mentions=NO_PINGS)
        return False

    @discord.ui.button(label="확인", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await interaction.response.edit_message(view=None)
        self.accepted = True
        self.stop()


async def confirmation(ctx, message):
    view = Confirm(ctx.author.id)
    sent = await ctx.reply(message, view=view, mention_author=False, allowed_mentions=NO_PINGS)
    if await view.wait():
        try:
            await sent.edit(content="확인 시간이 지나 요청을 종료했어요.", view=None, allowed_mentions=NO_PINGS)
        except discord.HTTPException:
            pass
    return view.accepted
