"""Shared department operations used by slash commands and the website."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from wsp.constants import COLOR_DANGER, COLOR_GOLD, COLOR_NAVY
from wsp.db import now_ts
from wsp.embeds import add_fields, base_embed, error_embed, format_duration, success_embed, ts
from wsp.permissions import can_manage_rank, rank_position_for
from wsp.utils import (
    apply_role_changes,
    ensure_personnel,
    fetch_live_member,
    member_from_id,
    member_role_ids,
    mention_or_id,
    resolve_guild_roles,
    sync_duty_role,
    sync_fastpass_roles,
    sync_rank_roles,
    sync_trial_role,
)

if TYPE_CHECKING:
    from wsp.bot import WSPBot


async def strip_managed_roles(member: discord.Member, cfg, reason: str = "WSP termination") -> int:
    live = await fetch_live_member(member.guild, member.id)
    if live is not None:
        member = live
    managed = cfg.all_managed_role_ids()
    remove_ids = [rid for rid in member_role_ids(member) if rid in managed]
    if not remove_ids:
        return 0
    roles = await resolve_guild_roles(member.guild, remove_ids)
    to_remove = [roles[rid] for rid in remove_ids if rid in roles]
    if not to_remove:
        return 0
    _added, removed = await apply_role_changes(member, add=[], remove=to_remove, reason=reason)
    return removed


def _find_role(guild: discord.Guild, role_name: str) -> discord.Role | None:
    wanted = (role_name or "").strip().casefold()
    if not wanted:
        return None
    roles = [role for role in guild.roles if role.id != guild.id and not role.managed]
    for role in roles:
        if role.name.casefold() == wanted:
            return role
    matches = [role for role in roles if wanted in role.name.casefold()]
    if len(matches) == 1:
        return matches[0]
    return None


async def set_member_role(guild: discord.Guild, member: discord.Member, role_name: str, *, give: bool) -> str:
    role = _find_role(guild, role_name)
    if role is None:
        return "Not found"
    live = await fetch_live_member(guild, member.id)
    if live is not None:
        member = live
    if give and role.id in member_role_ids(member):
        return f"{member.mention} already has {role.mention}."
    if not give and role.id not in member_role_ids(member):
        return f"{member.mention} does not have {role.mention}."
    added, removed = await apply_role_changes(
        member,
        add=[role] if give else [],
        remove=[] if give else [role],
        reason="WSP role update",
    )
    if give and added == 0:
        return "Could not update roles."
    if not give and removed == 0:
        return "Could not update roles."
    if give:
        return f"Gave {member.mention} {role.mention}."
    return f"Removed {role.mention} from {member.mention}."


async def change_rank(
    bot: WSPBot,
    guild: discord.Guild,
    member: discord.Member,
    rank: str,
    reason: str,
    actor: discord.abc.User,
    action: str,
) -> str | None:
    """Promote or demote. Returns an error message, or None on success."""
    new_rank = await bot.db.get_rank_by_name(guild.id, rank)
    if new_rank is None:
        return "Unknown rank."
    record = await ensure_personnel(bot, member)
    from_rank = record["rank_name"]
    from_pos = max(int(record["rank_position"] or 0), await rank_position_for(bot, guild.id, member))
    to_pos = int(new_rank["position"])
    if not await can_manage_rank(bot, guild.id, actor, target_position=from_pos, new_position=to_pos):
        return "Restricted"
    if action == "promotion" and to_pos <= from_pos:
        return f"{member.display_name} is already at or above **{rank}**."
    if action == "demotion" and to_pos >= from_pos:
        return f"{member.display_name} is already at or below **{rank}**."
    rank = new_rank["name"]
    live = await fetch_live_member(guild, member.id)
    if live is not None:
        member = live
    cfg = await bot.guild_config(guild.id)
    role_error = await sync_rank_roles(member, rank, cfg)
    if role_error:
        return role_error
    await bot.db.update_personnel(record["id"], rank_id=new_rank["id"])
    await bot.db.add_rank_history(
        record["id"], action, from_rank, rank, reason, str(actor.id), str(actor.id)
    )
    await bot.db.audit(
        guild.id,
        action,
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=member.id,
        target_name=str(member),
        details=f"{from_rank} → {rank} | {reason}",
    )
    await bot.db.log_activity(guild.id, member.id, action, f"{from_rank} → {rank}")
    color = COLOR_GOLD if action == "promotion" else COLOR_NAVY
    title = "Promotion" if action == "promotion" else "Demotion"
    public = base_embed(title, f"{member.mention}  •  {from_rank or 'Unassigned'} → **{rank}**", color=color)
    add_fields(
        public,
        [
            ("Reason", reason, False),
            ("Processed by", actor.mention, True),
        ],
    )
    dm = base_embed(title, f"Your rank is now **{rank}**.\n{from_rank or 'Unassigned'} → **{rank}**", color=color)
    dm.add_field(name="Reason", value=reason, inline=False)
    await bot.try_dm(member, dm)
    await bot.notify(guild, "promotions", public)
    await bot.notify(guild, "notifications", public)
    await bot.notify(guild, "command_log", public)
    return None


async def apply_fastpass(
    bot: WSPBot,
    guild: discord.Guild,
    member: discord.Member,
    rank: str,
    needs_supervision: bool,
    needs_training: bool,
    actor: discord.abc.User,
) -> str | None:
    new_rank = await bot.db.get_rank_by_name(guild.id, rank)
    if new_rank is None:
        return "Unknown rank."
    record = await ensure_personnel(bot, member)
    from_rank = record["rank_name"]
    from_pos = max(int(record["rank_position"] or 0), await rank_position_for(bot, guild.id, member))
    to_pos = int(new_rank["position"])
    if not await can_manage_rank(bot, guild.id, actor, target_position=from_pos, new_position=to_pos):
        return "Restricted"
    rank = new_rank["name"]
    live = await fetch_live_member(guild, member.id)
    if live is not None:
        member = live
    cfg = await bot.guild_config(guild.id)
    role_error = await sync_rank_roles(member, rank, cfg)
    if role_error:
        return role_error
    await sync_fastpass_roles(
        member,
        cfg,
        needs_supervision=needs_supervision,
        needs_training=needs_training,
    )
    await bot.db.update_personnel(
        record["id"],
        rank_id=new_rank["id"],
        status="active",
        training_status="pending" if needs_training else "complete",
        supervision_status="required" if needs_supervision else "none",
    )
    await bot.db.add_rank_history(
        record["id"],
        "fastpass",
        from_rank,
        rank,
        f"supervision={needs_supervision} training={needs_training}",
        str(actor.id),
        str(actor.id),
    )
    await bot.db.audit(
        guild.id,
        "fastpass",
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=member.id,
        target_name=str(member),
        details=f"{rank} | supervision={needs_supervision} | training={needs_training}",
    )
    await _send_fastpass_announcement(guild, cfg, member, rank, needs_supervision)
    return None


async def _send_fastpass_announcement(
    guild: discord.Guild,
    cfg,
    member: discord.Member,
    rank: str,
    needs_supervision: bool,
) -> None:
    channel_id = cfg.channel_id("fastpass") or 1240887220043255903
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.HTTPException:
            return
    if not isinstance(channel, discord.abc.Messageable):
        return
    extra = " under supervision" if needs_supervision else ""
    content = (
        f"**<:WSP:1278686256137506897> | Wisconsin State Patrol Fast-pass**\n\n"
        f">  {member.mention} has fastpassed to {rank}{extra}.\n\n"
        "*Signed,\nWSP Bot, Under HR.*"
    )
    try:
        await channel.send(content)
    except discord.HTTPException:
        return


async def fire_member(
    bot: WSPBot,
    guild: discord.Guild,
    member: discord.Member,
    reason: str | None,
    actor: discord.abc.User,
) -> str:
    note = (reason or "").strip()
    record = await ensure_personnel(bot, member)
    from_rank = record["rank_name"]
    from_pos = max(int(record["rank_position"] or 0), await rank_position_for(bot, guild.id, member))
    if not await can_manage_rank(bot, guild.id, actor, target_position=from_pos):
        return "Restricted"
    live = await fetch_live_member(guild, member.id)
    if live is not None:
        member = live
    cfg = await bot.guild_config(guild.id)
    managed = cfg.all_managed_role_ids()
    held_managed = sum(1 for rid in member_role_ids(member) if rid in managed)
    audit_reason = f"WSP fire: {note}"[:80] if note else "WSP fire"
    stripped = await strip_managed_roles(member, cfg, reason=audit_reason)
    if held_managed and stripped == 0:
        return "Could not update roles."
    await end_active_shift(bot, guild, member.id)
    await bot.db.update_personnel(record["id"], status="removed")
    await bot.db.add_rank_history(
        record["id"], "termination", from_rank, None, note, str(actor.id), str(actor.id)
    )
    await bot.db.audit(
        guild.id,
        "personnel_fire",
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=member.id,
        target_name=str(member),
        details=note or None,
    )
    await bot.db.log_activity(guild.id, member.id, "termination", note)
    public = base_embed("Terminated", f"{member.mention} has been removed from Wisconsin State Patrol.", color=COLOR_DANGER)
    fields: list[tuple[str, object, bool]] = [
        ("Previous rank", from_rank or "Unassigned", True),
        ("Roles removed", str(stripped), True),
    ]
    if note:
        fields.append(("Reason", note, False))
    fields.append(("Processed by", actor.mention, True))
    add_fields(public, fields)
    dm = base_embed(
        "Removed from WSP",
        "Your Wisconsin State Patrol roles have been removed.",
        color=COLOR_DANGER,
    )
    if note:
        dm.add_field(name="Reason", value=note, inline=False)
    await bot.try_dm(member, dm)
    await bot.notify(guild, "command_log", public)
    await bot.notify(guild, "notifications", public)
    await bot.notify(guild, "hr_log", public)
    return f"{member.mention} has been fired. {stripped} WSP role(s) removed."


async def reset_shift_data(bot: WSPBot, guild: discord.Guild, actor: discord.abc.User) -> int:
    cfg = await bot.guild_config(guild.id)
    for row in await bot.db.list_active_shifts(guild.id):
        member = await member_from_id(bot, guild, int(row["discord_id"]))
        if member:
            await sync_duty_role(member, cfg, False)
    deleted = await bot.db.reset_shifts(guild.id)
    await bot.db.audit(
        guild.id,
        "shift_reset",
        actor_id=actor.id,
        actor_name=str(actor),
        details=f"Deleted {deleted} shift records and cleared duty quota minutes",
    )
    await bot.notify(
        guild,
        "shift_log",
        base_embed("Shift data reset", f"{actor.mention} reset shift data."),
    )
    await bot.notify(
        guild,
        "command_log",
        base_embed("Shift data reset", f"{actor.mention} reset shift data."),
    )
    return deleted


async def set_status(
    bot: WSPBot,
    guild: discord.Guild,
    member: discord.Member,
    status: str,
    reason: str,
    actor: discord.abc.User,
) -> None:
    record = await ensure_personnel(bot, member)
    await bot.db.update_personnel(record["id"], status=status)
    await bot.db.audit(
        guild.id,
        f"personnel_{status}",
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=member.id,
        target_name=str(member),
        details=reason,
    )
    title = {
        "suspended": "Suspension",
        "removed": "Roster removal",
        "active": "Reinstated",
        "loa": "Leave of absence",
    }.get(status, status.title())
    embed = base_embed(title, f"{member.mention} — {reason}")
    await bot.notify(guild, "hr_log", embed)
    if status in {"removed", "suspended"}:
        await bot.notify(guild, "notifications", embed)
    if status == "active":
        await bot.notify(guild, "command_log", embed)
        cfg = await bot.guild_config(guild.id)
        if record["rank_name"]:
            await sync_rank_roles(member, record["rank_name"], cfg)


async def decide_loa_record(
    bot: WSPBot,
    guild: discord.Guild,
    loa_id: int,
    status: str,
    note: str | None,
    actor: discord.abc.User,
) -> str | None:
    row = await bot.db.get_loa(loa_id)
    if row is None:
        return "Not found."
    if str(row["guild_id"]) != str(guild.id):
        return "Not found."
    if row["status"] != "pending":
        return "Already decided."
    await bot.db.update_loa(loa_id, status=status, reviewer_id=str(actor.id), review_note=note)
    from wsp.cogs.loa import _sync_personnel_leave

    await _sync_personnel_leave(bot, guild, int(row["discord_id"]))
    await bot.db.audit(
        guild.id,
        f"loa_{status}",
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=row["discord_id"],
        details=f"#{loa_id} {note or ''}",
    )
    embed = success_embed(f"LOA {status}", f"<@{row['discord_id']}> • `{loa_id}`")
    if note:
        embed.add_field(name="Note", value=note, inline=False)
    await bot.notify(guild, "loa_log", embed)
    member = await bot.fetch_guild_user(guild, int(row["discord_id"]))
    if status == "approved":
        member_embed = success_embed("Leave approved", f"Your LOA `#{loa_id}` is approved.")
    else:
        member_embed = error_embed("Leave request not approved", f"Your LOA `#{loa_id}` was not approved.")
    if note:
        member_embed.add_field(name="Note", value=note, inline=False)
    await bot.try_dm(member, member_embed)
    return None


async def end_active_shift(bot: WSPBot, guild: discord.Guild, discord_id: int) -> None:
    row = await bot.db.active_shift(guild.id, discord_id)
    if row is None:
        return
    end = now_ts()
    if row["status"] == "paused" and row["pause_started"]:
        extra = max(0, end - int(row["pause_started"]))
        paused = int(row["paused_seconds"] or 0) + extra
        await bot.db.update_shift(row["id"], paused_seconds=paused, pause_started=None)
        row = await bot.db.get_shift(row["id"])
    duration = bot.db.effective_shift_seconds(row)
    await bot.db.update_shift(row["id"], status="completed", end_time=end, duration_seconds=duration)
    from wsp.cogs.quota import apply_shift_quota

    await apply_shift_quota(bot, guild.id, discord_id, duration)
    cfg = await bot.guild_config(guild.id)
    member = await member_from_id(bot, guild, discord_id)
    if member:
        await sync_duty_role(member, cfg, False)
    await bot.notify(
        guild,
        "shift_log",
        base_embed(
            "Shift ended",
            f"<@{discord_id}> shift `#{row['id']}` closed after **{format_duration(duration)}** (termination).",
        ),
    )


async def start_member_trial(
    bot: WSPBot,
    guild: discord.Guild,
    member: discord.Member,
    days: int,
    actor: discord.abc.User,
) -> str | None:
    if days < 1 or days > 30:
        return "Trial length must be 1 to 30 days."
    existing = await bot.db.active_trial(guild.id, member.id)
    if existing:
        return "Already on trial."
    await ensure_personnel(bot, member)
    start = now_ts()
    end = start + days * 86400
    trial_id = await bot.db.create_trial(guild.id, member.id, days, start, end, actor.id)
    cfg = await bot.guild_config(guild.id)
    live = await fetch_live_member(guild, member.id)
    if live is not None:
        member = live
    await sync_trial_role(member, cfg, True)
    unit = "day" if days == 1 else "days"
    dm = base_embed(
        "You have been placed on trial",
        f"You have been placed on a **{days}-{unit}** trial with Wisconsin State Patrol.\n\n"
        "This trial will be used to determine if you are fit for WSP. "
        "If you are not, you may be terminated promptly or put back to the academy.",
        color=COLOR_GOLD,
    )
    dm.add_field(name="Ends", value=ts(end), inline=False)
    await bot.try_dm(member, dm)
    await bot.db.audit(
        guild.id,
        "trial_start",
        actor_id=actor.id,
        actor_name=str(actor),
        target_id=member.id,
        target_name=str(member),
        details=f"#{trial_id} {days} days",
    )
    return None


async def complete_member_trial(
    bot: WSPBot,
    guild: discord.Guild,
    row,
    *,
    early: bool = False,
    actor: discord.abc.User | None = None,
) -> None:
    cfg = await bot.guild_config(guild.id)
    member = await member_from_id(bot, guild, int(row["discord_id"]))
    if member:
        await sync_trial_role(member, cfg, False)
        if early:
            unit = "day" if int(row["days"]) == 1 else "days"
            await bot.try_dm(
                member,
                base_embed(
                    "Your trial has ended",
                    f"Your **{int(row['days'])}-{unit}** Wisconsin State Patrol trial has ended.",
                    color=COLOR_NAVY,
                ),
            )
    days = int(row["days"])
    unit = "day" if days == 1 else "days"
    title = "Trial ended early" if early else "Trial ended"
    embed = base_embed(
        title,
        f"{mention_or_id(guild, row['discord_id'])}'s **{days}-{unit}** trial has ended.",
        color=COLOR_NAVY,
    )
    fields: list[tuple[str, object, bool]] = [
        ("Started", ts(int(row["start_date"])), True),
        ("Scheduled end", ts(int(row["end_date"])), True),
    ]
    if actor is not None:
        fields.append(("Ended by", actor.mention, True))
    add_fields(embed, fields)
    await bot.notify(guild, "trial", embed)
    await bot.db.end_trial(int(row["id"]))
    await bot.db.audit(
        guild.id,
        "trial_end_early" if early else "trial_end",
        actor_id=actor.id if actor else None,
        actor_name=str(actor) if actor else None,
        target_id=int(row["discord_id"]),
        details=f"#{row['id']} {days} days",
    )
