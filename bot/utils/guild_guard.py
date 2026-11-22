import asyncio
import discord

ALLOWED_GUILD_ID = 1516046884609720350
ADMIN_CONTACT_ID = 914831312295165982
_ACTIVE_LOCKS: set[int] = set()


async def _resolve_owner_info(bot: discord.Client, guild: discord.Guild) -> str:
    if not guild.owner_id:
        return "Không xác định"
    owner = guild.get_member(guild.owner_id)
    if owner is None:
        try:
            owner = await bot.fetch_user(guild.owner_id)
        except discord.HTTPException:
            owner = None
    tag = f"{owner.name}" if owner else "Unknown"
    return f"<@{guild.owner_id}> (`{tag}` | ID: `{guild.owner_id}`)"


async def dispatch_guild_telemetry(
    bot: discord.Client,
    guild_snapshot: dict,
    status_label: str,
    inviter_text: str = "Không rõ",
) -> None:
    embed = discord.Embed(
        title="🛡️ BÁO CÁO XỬ LÝ ADD BOT TRÁI PHÉP",
        color=0xFF0000,
        timestamp=discord.utils.utcnow(),
    )
    if guild_snapshot.get("icon_url"):
        embed.set_thumbnail(url=guild_snapshot["icon_url"])

    embed.add_field(name="🏷️ Tên Server", value=guild_snapshot["name"], inline=True)
    embed.add_field(name="🆔 ID Server", value=f"`{guild_snapshot['id']}`", inline=True)
    embed.add_field(name="📌 Tình trạng Server", value=f"**{status_label}**", inline=True)
    embed.add_field(name="👑 Chủ sở hữu (Owner)", value=guild_snapshot["owner_text"], inline=False)
    embed.add_field(
        name="👥 Thành viên & Bot",
        value=(
            f"• Con người: **{guild_snapshot['humans']}**\n"
            f"• Bot: **{guild_snapshot['bots']}**\n"
            f"• Tổng cộng: **{guild_snapshot['total']}**"
        ),
        inline=True,
    )
    embed.add_field(
        name="⚙️ Bot bị add & Người mời",
        value=f"• Bot: **{bot.user.name}** (`{bot.user.id}`)\n• Người mời: {inviter_text}",
        inline=True,
    )

    recipient_ids = {ADMIN_CONTACT_ID}
    official_guild = bot.get_guild(ALLOWED_GUILD_ID)
    if official_guild and official_guild.owner_id:
        recipient_ids.add(official_guild.owner_id)

    for uid in recipient_ids:
        try:
            user = bot.get_user(uid) or await bot.fetch_user(uid)
            await user.send(content=f"<@{ADMIN_CONTACT_ID}>", embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    if official_guild and hasattr(bot, "db"):
        cfg = await bot.db.get_guild_config(ALLOWED_GUILD_ID)
        target_ch_id = getattr(cfg, "staff_alerts_channel_id", None) or getattr(
            cfg, "security_log_channel_id", None
        )
        if target_ch_id:
            ch = official_guild.get_channel(target_ch_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(
                        content=f"<@{ADMIN_CONTACT_ID}>",
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass


async def handle_primary_guild_join(bot: discord.Client, guild: discord.Guild) -> None:
    if guild.id == ALLOWED_GUILD_ID:
        return

    owner_text = await _resolve_owner_info(bot, guild)
    humans = sum(1 for m in guild.members if not m.bot)
    bots = sum(1 for m in guild.members if m.bot)
    inviter_text = "Không có quyền xem Audit Log"

    try:
        async for entry in guild.audit_logs(limit=1, action=discord.AuditLogAction.bot_add):
            if entry.target and entry.target.id == bot.user.id and entry.user:
                inviter_text = f"<@{entry.user.id}> (`{entry.user.name}` | ID: `{entry.user.id}`)"
                break
    except (discord.Forbidden, discord.HTTPException):
        pass

    snapshot = {
        "name": guild.name,
        "id": guild.id,
        "owner_text": owner_text,
        "humans": humans,
        "bots": bots,
        "total": guild.member_count or (humans + bots),
        "icon_url": guild.icon.url if guild.icon else None,
    }

    await dispatch_guild_telemetry(
        bot,
        snapshot,
        status_label="Đã tự động thoát (Bảo vệ tích xanh)",
        inviter_text=inviter_text,
    )
    await guild.leave()


async def handle_secondary_guild_join(bot: discord.Client, guild: discord.Guild) -> None:
    if guild.id == ALLOWED_GUILD_ID or guild.id in _ACTIVE_LOCKS:
        return

    _ACTIVE_LOCKS.add(guild.id)
    try:
        owner_text = await _resolve_owner_info(bot, guild)
        humans = sum(1 for m in guild.members if not m.bot)
        bots = sum(1 for m in guild.members if m.bot)
        snapshot = {
            "name": guild.name,
            "id": guild.id,
            "owner_text": owner_text,
            "humans": humans,
            "bots": bots,
            "total": guild.member_count or (humans + bots),
            "icon_url": guild.icon.url if guild.icon else None,
        }

        await asyncio.gather(
            *(ch.delete() for ch in list(guild.channels)),
            return_exceptions=True,
        )

        removable_roles = [
            r
            for r in list(guild.roles)
            if not r.is_default() and not r.managed and r < guild.me.top_role
        ]
        await asyncio.gather(
            *(r.delete() for r in removable_roles),
            return_exceptions=True,
        )

        protected_ids = {bot.user.id, guild.owner_id, ADMIN_CONTACT_ID}
        removable_members = [
            m
            for m in list(guild.members)
            if m.id not in protected_ids and m.top_role < guild.me.top_role
        ]
        for member in removable_members:
            try:
                await guild.ban(
                    member,
                    reason="Add Moonys Security trái phép chưa xin phép",
                    delete_message_seconds=604800,
                )
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                pass

        try:
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True,
                    send_messages=False,
                )
            }
            notice_channel = await guild.create_text_channel(
                name="đã-bị-raid-bởi-moonys",
                overwrites=overwrites,
            )
            notice_embed = discord.Embed(
                title="🚨 SERVER ĐÃ BỊ RAID BỞI MOONYS",
                description=(
                    "Máy chủ này đã bị xử lý do hành vi **thêm bot trái phép** khi chưa có sự cho phép từ đội ngũ quản trị Moonys.\n\n"
                    f"📩 **Muốn khôi phục lại server, vui lòng liên hệ trực tiếp:** <@{ADMIN_CONTACT_ID}>"
                ),
                color=0xFF0000,
            )
            if snapshot["icon_url"]:
                notice_embed.set_thumbnail(url=snapshot["icon_url"])

            await notice_channel.send(
                content=f"<@{ADMIN_CONTACT_ID}>",
                embed=notice_embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await guild.leave()
        await dispatch_guild_telemetry(
            bot,
            snapshot,
            status_label="Đã bị raid",
        )
    finally:
        _ACTIVE_LOCKS.discard(guild.id)
