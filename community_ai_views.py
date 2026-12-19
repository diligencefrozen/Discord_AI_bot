"""Discord presentation for monthly issues, member cards and explicit confirmation."""
from datetime import date

import discord

from community_ai import KST, unsafe

NO_PINGS = discord.AllowedMentions.none()


def plain(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))


def issue_key(period):
    year, month = period.split("-")
    return f"도리일보 · {year}년 {int(month)}월호"


def newspaper(guild_name, period, stats, ai):
    """Render one edition per server. Only the local masthead uses its name."""
    month = int(period[-2:])
    lines = []
    if stats.days:
        peak = min(stats.days, key=lambda day: (-stats.days[day], day))
        busiest = date.fromisoformat(peak)
        weekday = "월화수목금토일"[busiest.weekday()]
        day = f"{month}월 {busiest.day}일 {weekday}요일"
        count = stats.days[peak]
        if len(stats.days) == 1:
            headline = f"{day}, 대화방에 남은 하루의 기록"
        elif count > 1:
            headline = f"{day}, 하루에만 메시지 {count:,}개"
        else:
            headline = f"한 줄씩 모인 {month}월의 대화"
        if len(stats.members) >= 3:
            lines.append(f"{len(stats.members):,}명이 {len(stats.days)}일 동안 메시지 {stats.total:,}개를 주고받았어요.")
        else:
            lines.append(f"대화가 오간 날은 {len(stats.days)}일, 메시지는 모두 {stats.total:,}개였어요.")
        if ai and len(stats.days) > 1:
            lines.append(f"가장 북적인 {day}엔 {count:,}개가 오갔어요.")
        if stats.laughs or stats.questions:
            details = []
            if stats.laughs:
                details.append(f"웃음이 묻어난 글 {stats.laughs:,}개")
            if stats.questions:
                details.append(f"물음표가 붙은 글 {stats.questions:,}개")
            lines.append(" · ".join(details))
    else:
        headline = f"{month}월, 잠시 쉬어 간 대화방"
        lines.append("다음 호의 첫 소식은 어떤 이야기일까요?")

    embed = discord.Embed(title=plain(ai["headline"] if ai else headline), color=0x283B59)
    embed.set_author(name=f"📰 도리일보  |  {plain(guild_name)[:220]}")
    if ai:
        for story in ai["stories"]:
            embed.add_field(name=plain(story["title"]), value=plain(story["summary"]), inline=False)
        if ai["keywords"]:
            embed.add_field(name="이달의 화제", value=" · ".join(map(plain, ai["keywords"])), inline=False)
    if stats.total:
        embed.add_field(name="숫자로 본 한 달", value="\n".join(lines), inline=False)
    else:
        embed.description = lines[0]
    if ai:
        embed.add_field(name="✍️ 편집장의 한마디", value=plain(ai["editor_note"]), inline=False)
    embed.set_footer(text=("도리봇 AI 기자\n" if ai else "") + issue_key(period))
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
