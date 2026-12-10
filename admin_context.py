"""Opt-in guild menus. Never replace unrelated guild or global commands."""
import logging

import discord
from discord import app_commands

from admin_service import ADMIN_SERVICE, HistoryView, _guard, send_member_actions


async def manage_member(interaction: discord.Interaction, member: discord.Member):
    if await _guard(interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await send_member_actions(interaction, member.id)


async def member_history(interaction: discord.Interaction, member: discord.Member):
    if await _guard(interaction):
        await HistoryView(interaction, ADMIN_SERVICE, member.id).show(interaction)


async def manage_author(interaction: discord.Interaction, message: discord.Message):
    if await _guard(interaction) and message.guild == interaction.guild and message.channel.id == interaction.channel_id:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await send_member_actions(interaction, message.author.id)


async def register_context_menus(bot, raw, mode):
    if not raw.strip() or bot.application_id != getattr(bot.user, "id", None):
        return
    ids = raw.split(",")
    if not all(s.isascii() and s.isdecimal() and len(s) <= 20 and 0 < int(s) < 2**64 for s in ids):
        logging.warning("event=admin_context result=invalid_config")
        return
    for guild_id in set(map(int, ids)):
        guild = bot.get_guild(guild_id)
        if not guild:
            continue
        menus = []
        for name, callback in (("멤버 관리", manage_member), ("관리 내역", member_history), ("작성자 관리", manage_author)):
            menu = app_commands.ContextMenu(name=name, callback=callback)
            menu.default_permissions = discord.Permissions.none()
            menus.append(menu)
        expected = {(m.name, m.type) for m in menus}
        try:
            local = bot.tree.get_commands(guild=guild)
            if local:
                continue
            remote = await bot.tree.fetch_commands(guild=guild)
            if any(c.application_id != bot.application_id or (c.name, c.type) not in expected for c in remote):
                logging.info("event=admin_context result=unmanaged_commands guild_id=%s", guild.id)
                continue
            for menu in menus:
                bot.tree.add_command(menu, guild=guild)
            if mode in ("auto", "1") and (mode == "1" or len(remote) != len(menus)
                    or any(c.default_member_permissions != discord.Permissions.none() for c in remote)):
                await bot.tree.sync(guild=guild)
        except Exception as error:
            logging.warning("event=admin_context result=failed guild_id=%s error_type=%s", guild.id, type(error).__name__)
