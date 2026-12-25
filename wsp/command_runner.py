"""Run registered slash commands on behalf of a member who asked in chat.

The command's own permission checks run against that member, so chat can never do
more than typing the slash command would.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord
from discord import app_commands

from wsp.constants import COLOR_DANGER, LEVEL_LABELS
from wsp.permissions import InsufficientPermission

if TYPE_CHECKING:
    from wsp.bot import WSPBot

log = logging.getLogger("wsp.command_runner")

OptionType = discord.AppCommandOptionType
MemberLookup = Callable[[Any], Awaitable[discord.Member]]


class CommandInputError(Exception):
    """The request could not be carried out as asked. The text is safe to show."""


def embed_text(embed: discord.Embed | None) -> str:
    if embed is None:
        return ""
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(part for part in parts if part)[:3000]


class _ChatResponse:
    """Stands in for an interaction response that was already deferred."""

    def __init__(self, owner: "ChatInteraction") -> None:
        self._owner = owner

    def is_done(self) -> bool:
        return True

    async def defer(self, **_kwargs: Any) -> None:
        return None

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        await self._owner.deliver(content, **kwargs)

    async def send_modal(self, _modal: discord.ui.Modal) -> None:
        raise CommandInputError("That command opens a form, so it has to be run as a slash command.")


class _ChatFollowup:
    def __init__(self, owner: "ChatInteraction") -> None:
        self._owner = owner

    async def send(self, content: str | None = None, **kwargs: Any) -> None:
        await self._owner.deliver(content, **kwargs)


class ChatInteraction:
    """The parts of discord.Interaction the bot's slash commands use, backed by a channel."""

    def __init__(self, bot: WSPBot, message: discord.Message, command: app_commands.Command) -> None:
        self.client = bot
        self.guild = message.guild
        self.guild_id = message.guild.id if message.guild else None
        self.user = message.author
        self.channel = message.channel
        self.channel_id = message.channel.id
        self.created_at = message.created_at
        self.command = command
        self.message = None
        self.type = discord.InteractionType.application_command
        self.response = _ChatResponse(self)
        self.followup = _ChatFollowup(self)
        self.output: list[str] = []
        self.failed = False

    async def edit_original_response(self, *, content: str | None = None, **kwargs: Any) -> None:
        await self.deliver(content, **kwargs)

    async def deliver(self, content: str | None = None, **kwargs: Any) -> None:
        embeds = list(kwargs.get("embeds") or [])
        if kwargs.get("embed") is not None:
            embeds.append(kwargs["embed"])
        self.output.extend(text for text in (content or "", *(embed_text(item) for item in embeds)) if text)
        if embeds and all(item.colour is not None and item.colour.value == COLOR_DANGER for item in embeds):
            # Errors are explained in the reply instead of posted as a separate card.
            self.failed = True
            return
        payload: dict[str, Any] = {"allowed_mentions": discord.AllowedMentions.none()}
        if content:
            payload["content"] = content
        if embeds:
            payload["embeds"] = embeds
        if kwargs.get("view") is not None:
            payload["view"] = kwargs["view"]
        await self.channel.send(**payload)


def available_commands(bot: WSPBot, exclude: frozenset[str]) -> dict[str, app_commands.Command]:
    return {
        command.qualified_name: command
        for command in bot.tree.walk_commands()
        if isinstance(command, app_commands.Command) and command.qualified_name not in exclude
    }


def describe_commands(found: dict[str, app_commands.Command]) -> str:
    lines = []
    for name, command in sorted(found.items()):
        options = ", ".join(
            f"{param.name}:{param.type.name}{'' if param.required else ' (optional)'}" for param in command.parameters
        )
        lines.append(f"- {name}: {command.description}" + (f" Options: {options}" if options else ""))
    return "\n".join(lines)


async def _convert(guild: discord.Guild, param: app_commands.Parameter, raw: Any, find_member: MemberLookup) -> Any:
    text = str(raw).strip()
    if param.type is OptionType.user:
        return await find_member(text)
    if param.type is OptionType.boolean:
        if text.lower() in {"true", "yes", "1", "on"}:
            return True
        if text.lower() in {"false", "no", "0", "off"}:
            return False
        raise CommandInputError(f"{param.name} must be true or false.")
    if param.type is OptionType.integer:
        try:
            value = int(float(text))
        except (ValueError, OverflowError):
            raise CommandInputError(f"{param.name} must be a whole number.") from None
        if param.min_value is not None and value < param.min_value:
            raise CommandInputError(f"{param.name} must be at least {param.min_value}.")
        if param.max_value is not None and value > param.max_value:
            raise CommandInputError(f"{param.name} must be at most {param.max_value}.")
        return value
    if param.type is OptionType.channel:
        digits = text.removeprefix("<#").removesuffix(">")
        channel = guild.get_channel(int(digits)) if digits.isdecimal() else None
        if channel is None:
            channel = discord.utils.get(guild.text_channels, name=text.lstrip("#"))
        if channel is None:
            raise CommandInputError(f"No channel matches {text}.")
        return channel
    if param.type is OptionType.string:
        return text
    raise CommandInputError(f"The {param.name} option can only be used from the slash command.")


async def run_command(
    bot: WSPBot,
    message: discord.Message,
    command: app_commands.Command,
    arguments: dict[str, Any],
    find_member: MemberLookup,
) -> str:
    """Run a slash command as the message author and describe what happened."""
    assert message.guild is not None
    interaction: Any = ChatInteraction(bot, message, command)
    try:
        for check in command.checks:
            if not await discord.utils.maybe_coroutine(check, interaction):
                return "Restricted: they do not have permission for this command."
    except InsufficientPermission as exc:
        return f"Restricted: this needs {LEVEL_LABELS[exc.required]} or above."
    except app_commands.CommandOnCooldown as exc:
        return f"Failed: this command is on cooldown for {int(exc.retry_after) + 1} more seconds."
    except app_commands.CheckFailure:
        return "Restricted: they do not have permission for this command."

    params = {param.name: param for param in command.parameters}
    unknown = [name for name in arguments if name not in params]
    if unknown:
        raise CommandInputError(f"Unknown option: {', '.join(unknown)}. Options are: {', '.join(params) or 'none'}.")
    values: dict[str, Any] = {}
    for name, param in params.items():
        raw = arguments.get(name)
        if raw is None or str(raw).strip() == "":
            if param.required:
                raise CommandInputError(f"Missing the {name} option.")
            continue
        values[name] = await _convert(message.guild, param, raw, find_member)

    await bot.db.audit(
        message.guild.id,
        "command",
        actor_id=message.author.id,
        actor_name=str(message.author),
        details=f"/{command.qualified_name} (assistant)",
    )
    callback: Any = command.callback
    if command.binding is not None:
        await callback(command.binding, interaction, **values)
    else:
        await callback(interaction, **values)
    output = "\n".join(interaction.output)[:3000]
    if interaction.failed and output == "Restricted":
        return "Restricted: they do not have permission for this."
    if interaction.failed:
        return f"Failed: {output}"
    if not output:
        return "Failed: the command did not return anything."
    return f"The command ran and its result is already posted in the channel:\n{output}"
