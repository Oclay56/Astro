from __future__ import annotations

import asyncio
from datetime import datetime
import io
import logging
import os
import re
import threading

import discord
from discord import app_commands
from dotenv import load_dotenv

from app.discord_bridge import (
    CommandResult,
    run_all_games,
    run_clear_cache,
    run_matchup_report,
    run_pull_player_stats,
    run_pull_rosters,
    run_pull_teams,
    run_streaks,
    run_update_all,
    run_update_streaks,
    start_web_server,
)
from app.discord_data import (
    GameDetail,
    GameSummary,
    PlayerCard,
    PlayerOption,
    TeamCard,
    TeamOption,
    build_game_detail,
    build_player_card_by_id,
    build_team_card_by_id,
    clear_data_caches,
    data_snapshot,
    get_all_game_summaries,
    get_matchup_summaries,
    get_streak_leaders,
    refresh_player_card_by_id,
    search_player_options,
    search_team_options,
)


load_dotenv()

BRAND_COLOR = 0x0F766E
SUCCESS_COLOR = 0x15803D
WARNING_COLOR = 0xD97706
ERROR_COLOR = 0xB91C1C
_ACTIVE_COMMANDS: set[str] = set()
_ACTIVE_COMMANDS_LOCK = threading.Lock()
logger = logging.getLogger(__name__)


class QuantumEdgeDiscordBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        await asyncio.to_thread(search_player_options, "", 25)
        await asyncio.to_thread(search_team_options, "", 25)
        guild_id = os.getenv("DISCORD_GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            # Prevent duplicate slash commands in the configured server by clearing
            # any old global registrations from earlier bot versions.
            existing_global = await self.tree.fetch_commands()
            if existing_global:
                self.tree.clear_commands(guild=None)
                await self.tree.sync()
                logger.info("Cleared %s legacy global Discord commands.", len(existing_global))
        else:
            await self.tree.sync()


bot = QuantumEdgeDiscordBot()


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "quantum-edge-output"


def _normalize_output(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _claim_active_command(command_key: str) -> bool:
    with _ACTIVE_COMMANDS_LOCK:
        if command_key in _ACTIVE_COMMANDS:
            return False
        _ACTIVE_COMMANDS.add(command_key)
        return True


def _release_active_command(command_key: str) -> None:
    with _ACTIVE_COMMANDS_LOCK:
        _ACTIVE_COMMANDS.discard(command_key)


def _shorten(text: str, limit: int = 900) -> str:
    normalized = _normalize_output(text)
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def _attachment_from_result(result: CommandResult) -> discord.File | None:
    output = _normalize_output(result.text)
    if not output:
        return None
    if len(output) <= 1400 and "```" not in output:
        return None
    buffer = io.BytesIO(output.encode("utf-8"))
    filename = f"{_slugify(result.title)}.txt"
    return discord.File(buffer, filename=filename)


def _build_embed(title: str, description: str, *, color: int = BRAND_COLOR) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="Quantum Edge Discord")
    return embed


def _format_stat_block(stats) -> str:
    return "\n".join(f"**{stat.label}:** {stat.value}" for stat in stats) or "No data available."


def _format_recent_games(card: PlayerCard) -> str:
    if not card.recent_games:
        return "No recent games found."
    return "\n".join(
        f"`{game.date}` vs **{game.opponent}** ({game.result})\n{game.summary}"
        for game in card.recent_games[:5]
    )


def _chunk_stat_lines(stats, max_lines: int = 18, max_chars: int = 950) -> list[str]:
    chunks: list[str] = []
    current_lines: list[str] = []
    current_length = 0

    for stat in stats:
        line = f"`{stat.label}`: {stat.value}"
        projected_length = current_length + len(line) + (1 if current_lines else 0)
        if current_lines and (len(current_lines) >= max_lines or projected_length > max_chars):
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_length = len(line)
        else:
            current_lines.append(line)
            current_length = projected_length

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks or ["No data available."]


def _format_report_summaries(summaries: list[GameSummary]) -> str:
    lines = []
    for index, summary in enumerate(summaries[:20], start=1):
        weak_label = ", ".join(summary.weak_pitchers) if summary.weak_pitchers else "None"
        lines.append(
            f"`{index:02d}` **{summary.matchup}**\n"
            f"{summary.start_time} | {summary.status}\n"
            f"Home: {summary.home_pitcher} | Away: {summary.away_pitcher}\n"
            f"Weak pitchers: {weak_label}"
        )
    return "\n\n".join(lines) if lines else "No games found."


def _build_player_embeds(card: PlayerCard) -> list[discord.Embed]:
    color = WARNING_COLOR if card.is_pitcher else BRAND_COLOR
    overview = _build_embed(card.name, card.summary, color=color)
    overview.add_field(name="Snapshot", value=_format_stat_block(card.stats), inline=False)
    embeds = [overview]

    stat_chunks = _chunk_stat_lines(card.full_stats)
    for index, chunk in enumerate(stat_chunks, start=1):
        stats_embed = _build_embed(
            f"{card.name} | Full Stats {index}/{len(stat_chunks)}",
            chunk,
            color=color,
        )
        embeds.append(stats_embed)

    recent = _build_embed(f"{card.name} | Recent Games", _format_recent_games(card), color=color)
    embeds.append(recent)
    return embeds


def _build_team_embed(card: TeamCard) -> discord.Embed:
    embed = _build_embed(card.name, card.summary, color=BRAND_COLOR)
    embed.add_field(name="Season Snapshot", value=_format_stat_block(card.stats), inline=False)
    embed.add_field(
        name="Top Hitters",
        value="\n".join(card.top_hitters[:5]) if card.top_hitters else "No hitter data available.",
        inline=False,
    )
    embed.add_field(
        name="Pitching Snapshot",
        value="\n".join(card.top_pitchers[:4]) if card.top_pitchers else "No pitcher data available.",
        inline=False,
    )
    return embed


def _build_report_embed(
    date_text: str,
    summaries: list[GameSummary],
    *,
    title_prefix: str,
    force_refresh: bool,
) -> discord.Embed:
    description = _format_report_summaries(summaries)
    embed = _build_embed(
        f"{title_prefix} | {date_text}",
        description,
        color=BRAND_COLOR if summaries else WARNING_COLOR,
    )
    embed.add_field(name="Games", value=str(len(summaries)), inline=True)
    embed.add_field(name="Source", value="Fresh API pull" if force_refresh else "Cached/API", inline=True)
    embed.add_field(
        name="Drill Down",
        value="Use the dropdown below to post a deeper game breakdown to this channel.",
        inline=False,
    )
    return embed


def _build_game_detail_embeds(detail: GameDetail) -> list[discord.Embed]:
    overview = _build_embed(
        detail.summary.matchup,
        f"{detail.summary.start_time} | {detail.summary.status}",
        color=WARNING_COLOR if detail.summary.weak_pitchers else BRAND_COLOR,
    )
    for pitcher in detail.pitchers:
        overview.add_field(
            name=f"{pitcher.team_name} Pitcher | {pitcher.status}",
            value=f"**{pitcher.pitcher_name}**\n{_format_stat_block(pitcher.stats)}",
            inline=False,
        )

    offense_embed = _build_embed(
        f"{detail.summary.matchup} | Offense Outlook",
        "Top local hitters against the probable pitchers.",
        color=BRAND_COLOR,
    )
    for offense in detail.offenses:
        value = f"{offense.outlook}\n{offense.roster_summary}"
        if offense.top_hitters:
            value += "\n\n" + "\n".join(offense.top_hitters[:5])
        offense_embed.add_field(
            name=f"{offense.team_name} vs {offense.opponent_pitcher}",
            value=value[:1024],
            inline=False,
        )

    return [overview, offense_embed]


async def _resolve_target_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None,
) -> discord.abc.Messageable:
    if channel is not None:
        return channel

    current_channel = interaction.channel
    if current_channel is not None and hasattr(current_channel, "send"):
        return current_channel

    default_channel_id = os.getenv("DISCORD_DEFAULT_CHANNEL_ID")
    if default_channel_id:
        resolved = bot.get_channel(int(default_channel_id))
        if resolved is None:
            resolved = await bot.fetch_channel(int(default_channel_id))
        if hasattr(resolved, "send"):
            return resolved

    raise RuntimeError(
        "No target channel is available. Provide a channel or set DISCORD_DEFAULT_CHANNEL_ID."
    )


async def _send_channel_message(
    channel: discord.abc.Messageable,
    *,
    embed: discord.Embed | None = None,
    embeds: list[discord.Embed] | None = None,
    file: discord.File | None = None,
    view: discord.ui.View | None = None,
) -> discord.Message:
    return await channel.send(embed=embed, embeds=embeds, file=file, view=view)


async def _post_status_result(
    channel: discord.abc.Messageable,
    result: CommandResult,
    *,
    title: str,
    color: int = SUCCESS_COLOR,
    snapshot: dict[str, int] | None = None,
) -> discord.Message:
    excerpt = _shorten(result.text, limit=1000) or "Command completed."
    embed = _build_embed(title, excerpt, color=color)
    if snapshot:
        for label, value in snapshot.items():
            embed.add_field(name=label.replace("_", " ").title(), value=str(value), inline=True)
    attachment = _attachment_from_result(result)
    return await _send_channel_message(channel, embed=embed, file=attachment)


async def _post_player_card(channel: discord.abc.Messageable, card: PlayerCard) -> discord.Message:
    embeds = _build_player_embeds(card)
    return await _send_channel_message(channel, embeds=embeds, view=PlayerCardView(card.player_id))


async def _post_team_card(channel: discord.abc.Messageable, card: TeamCard) -> discord.Message:
    embed = _build_team_embed(card)
    return await _send_channel_message(channel, embed=embed)


async def _post_game_detail(channel: discord.abc.Messageable, detail: GameDetail) -> discord.Message:
    embeds = _build_game_detail_embeds(detail)
    return await _send_channel_message(channel, embeds=embeds)


async def _ack_post(interaction: discord.Interaction, target_channel: discord.abc.Messageable, label: str) -> None:
    mention = getattr(target_channel, "mention", "the selected channel")
    await interaction.followup.send(f"Posted **{label}** to {mention}.", ephemeral=True)


async def _send_ephemeral_error(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def _normalize_date(date_text: str | None) -> str:
    if not date_text:
        return datetime.now().strftime("%Y-%m-%d")
    datetime.strptime(date_text, "%Y-%m-%d")
    return date_text


async def _run_status_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None,
    runner,
    *,
    title: str,
    refresh_indexes: bool = False,
    snapshot_after: bool = False,
    command_key: str | None = None,
) -> None:
    claimed_command = False
    if command_key:
        claimed_command = _claim_active_command(command_key)
        if not claimed_command:
            await _send_ephemeral_error(
                interaction,
                f"`{title}` is already running. Wait for it to finish before starting it again.",
            )
            return

    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        target_channel = await _resolve_target_channel(interaction, channel)
        result = await asyncio.to_thread(runner)
        if refresh_indexes:
            clear_data_caches()
        snapshot = await asyncio.to_thread(data_snapshot) if snapshot_after else None
        await _post_status_result(target_channel, result, title=title, snapshot=snapshot)
        await _ack_post(interaction, target_channel, title)
    except Exception as exc:
        await interaction.followup.send(f"Command failed: {exc}", ephemeral=True)
    finally:
        if claimed_command and command_key:
            _release_active_command(command_key)


async def _post_streaks(interaction: discord.Interaction, channel: discord.TextChannel | None) -> None:
    if not _claim_active_command("streaks"):
        await _send_ephemeral_error(
            interaction,
            "`Streaks` is already running. Wait for it to finish before starting it again.",
        )
        return

    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        target_channel = await _resolve_target_channel(interaction, channel)
        result = await asyncio.to_thread(run_streaks)
        clear_data_caches()
        leaders = await asyncio.to_thread(get_streak_leaders, 10)
        if leaders:
            embed = _build_embed("Hit Streak Leaders", "Cached streaks of 2+ games.", color=BRAND_COLOR)
            embed.add_field(
                name="Current Leaders",
                value="\n".join(
                    f"**{entry.get('name', 'Unknown')}** | {entry.get('team', 'Unknown Team')} | {entry.get('streak', 0)} games"
                    for entry in leaders
                ),
                inline=False,
            )
            attachment = _attachment_from_result(result)
            await _send_channel_message(target_channel, embed=embed, file=attachment)
        else:
            await _post_status_result(target_channel, result, title="Streaks", color=WARNING_COLOR)
        await _ack_post(interaction, target_channel, "streaks")
    except Exception as exc:
        await interaction.followup.send(f"Streak command failed: {exc}", ephemeral=True)
    finally:
        _release_active_command("streaks")


async def _present_player_lookup(
    interaction: discord.Interaction,
    player_name: str,
    channel: discord.TextChannel | None,
) -> None:
    matches = await asyncio.to_thread(search_player_options, player_name, 25)
    if not matches:
        await _send_ephemeral_error(
            interaction,
            f"No player matched `{player_name}`. Run `/pull-rosters` first if your local data is empty.",
        )
        return

    normalized = player_name.lower().strip()
    exact_matches = [match for match in matches if match.name.lower() == normalized]
    if len(exact_matches) == 1 or len(matches) == 1:
        await interaction.response.defer(thinking=True, ephemeral=True)
        target_channel = await _resolve_target_channel(interaction, channel)
        card = await asyncio.to_thread(build_player_card_by_id, (exact_matches[0] if exact_matches else matches[0]).player_id)
        await _post_player_card(target_channel, card)
        await _ack_post(interaction, target_channel, card.name)
        return

    view = PlayerChoiceView(matches, channel)
    await interaction.response.send_message(
        f"Multiple players matched `{player_name}`. Choose one below.",
        view=view,
        ephemeral=True,
    )


async def _present_team_lookup(
    interaction: discord.Interaction,
    team_name: str,
    channel: discord.TextChannel | None,
) -> None:
    matches = await asyncio.to_thread(search_team_options, team_name, 25)
    if not matches:
        await _send_ephemeral_error(
            interaction,
            f"No team matched `{team_name}`. Run `/pull-teams` first if your local data is empty.",
        )
        return

    normalized = team_name.lower().strip()
    exact_matches = [match for match in matches if match.name.lower() == normalized]
    if len(exact_matches) == 1 or len(matches) == 1:
        await interaction.response.defer(thinking=True, ephemeral=True)
        target_channel = await _resolve_target_channel(interaction, channel)
        card = await asyncio.to_thread(build_team_card_by_id, (exact_matches[0] if exact_matches else matches[0]).team_id)
        await _post_team_card(target_channel, card)
        await _ack_post(interaction, target_channel, card.name)
        return

    view = TeamChoiceView(matches, channel)
    await interaction.response.send_message(
        f"Multiple teams matched `{team_name}`. Choose one below.",
        view=view,
        ephemeral=True,
    )


async def _present_report_summary(
    interaction: discord.Interaction,
    *,
    date_text: str,
    channel: discord.TextChannel | None,
    weak_only: bool,
    force_refresh: bool,
    game_number: int | None,
) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        target_channel = await _resolve_target_channel(interaction, channel)
        loader = get_matchup_summaries if weak_only else get_all_game_summaries
        summaries = await asyncio.to_thread(loader, date_text, force_refresh)
        if not summaries:
            await interaction.followup.send(f"No games found for {date_text}.", ephemeral=True)
            return

        if game_number is not None:
            if game_number < 1 or game_number > len(summaries):
                await interaction.followup.send(
                    f"Game number must be between 1 and {len(summaries)} for {date_text}.",
                    ephemeral=True,
                )
                return
            detail = await asyncio.to_thread(build_game_detail, date_text, summaries[game_number - 1].game_pk, force_refresh)
            await _post_game_detail(target_channel, detail)
            await _ack_post(interaction, target_channel, detail.summary.matchup)
            return

        title_prefix = "Weak Pitcher Matchups" if weak_only else "All Games"
        embed = _build_report_embed(date_text, summaries, title_prefix=title_prefix, force_refresh=force_refresh)
        view = ReportView(date_text, summaries, weak_only=weak_only, force_refresh=force_refresh)
        await _send_channel_message(target_channel, embed=embed, view=view)
        await _ack_post(interaction, target_channel, f"{title_prefix} {date_text}")
    except Exception as exc:
        await interaction.followup.send(f"Report failed: {exc}", ephemeral=True)


class PlayerChoiceSelect(discord.ui.Select):
    def __init__(self, options: list[PlayerOption], target_channel: discord.TextChannel | None):
        self.target_channel = target_channel
        select_options = [
            discord.SelectOption(
                label=option.name[:100],
                value=str(option.player_id),
                description=f"{option.team_name} | {option.position}"[:100],
            )
            for option in options[:25]
        ]
        super().__init__(placeholder="Choose a player", min_values=1, max_values=1, options=select_options)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        target_channel = await _resolve_target_channel(interaction, self.target_channel)
        card = await asyncio.to_thread(build_player_card_by_id, int(self.values[0]))
        await _post_player_card(target_channel, card)
        await _ack_post(interaction, target_channel, card.name)
        self.view.stop()


class PlayerChoiceView(discord.ui.View):
    def __init__(self, options: list[PlayerOption], target_channel: discord.TextChannel | None):
        super().__init__(timeout=300)
        self.add_item(PlayerChoiceSelect(options, target_channel))


class PlayerCardView(discord.ui.View):
    def __init__(self, player_id: int):
        super().__init__(timeout=600)
        self.player_id = player_id

    @discord.ui.button(label="Refresh Player Stats", style=discord.ButtonStyle.primary)
    async def refresh_player_stats(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        command_key = f"pull-player-stats:{self.player_id}"
        if not _claim_active_command(command_key):
            await _send_ephemeral_error(
                interaction,
                "That player's stats are already being refreshed. Wait for it to finish before starting it again.",
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            card = await asyncio.to_thread(refresh_player_card_by_id, self.player_id)
            await interaction.message.edit(embeds=_build_player_embeds(card), view=PlayerCardView(card.player_id))
            await interaction.followup.send(f"Refreshed **{card.name}**.", ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"Player stats refresh failed: {exc}", ephemeral=True)
        finally:
            _release_active_command(command_key)


class TeamChoiceSelect(discord.ui.Select):
    def __init__(self, options: list[TeamOption], target_channel: discord.TextChannel | None):
        self.target_channel = target_channel
        select_options = [
            discord.SelectOption(
                label=option.name[:100],
                value=str(option.team_id),
                description=f"{option.abbreviation} | Season {option.season or 'N/A'}"[:100],
            )
            for option in options[:25]
        ]
        super().__init__(placeholder="Choose a team", min_values=1, max_values=1, options=select_options)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        target_channel = await _resolve_target_channel(interaction, self.target_channel)
        card = await asyncio.to_thread(build_team_card_by_id, int(self.values[0]))
        await _post_team_card(target_channel, card)
        await _ack_post(interaction, target_channel, card.name)
        self.view.stop()


class TeamChoiceView(discord.ui.View):
    def __init__(self, options: list[TeamOption], target_channel: discord.TextChannel | None):
        super().__init__(timeout=300)
        self.add_item(TeamChoiceSelect(options, target_channel))


class PlayerLookupModal(discord.ui.Modal, title="Find Player"):
    player_name = discord.ui.TextInput(label="Player name", placeholder="Aaron Judge", required=True)

    def __init__(self, target_channel: discord.TextChannel | None):
        super().__init__()
        self.target_channel = target_channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _present_player_lookup(interaction, self.player_name.value.strip(), self.target_channel)


class TeamLookupModal(discord.ui.Modal, title="Find Team"):
    team_name = discord.ui.TextInput(label="Team name", placeholder="Yankees", required=True)

    def __init__(self, target_channel: discord.TextChannel | None):
        super().__init__()
        self.target_channel = target_channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _present_team_lookup(interaction, self.team_name.value.strip(), self.target_channel)


class ReportGameSelect(discord.ui.Select):
    def __init__(self, date_text: str, summaries: list[GameSummary], force_refresh: bool):
        self.date_text = date_text
        self.force_refresh = force_refresh
        options = []
        for index, summary in enumerate(summaries[:25], start=1):
            description = f"{summary.start_time} | Weak: {', '.join(summary.weak_pitchers) if summary.weak_pitchers else 'None'}"
            options.append(
                discord.SelectOption(
                    label=f"{index}. {summary.matchup}"[:100],
                    value=str(summary.game_pk),
                    description=description[:100],
                )
            )
        super().__init__(placeholder="Choose a game to post a detailed breakdown", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        detail = await asyncio.to_thread(build_game_detail, self.date_text, int(self.values[0]), self.force_refresh)
        await _post_game_detail(interaction.channel, detail)
        await interaction.followup.send(f"Posted **{detail.summary.matchup}**.", ephemeral=True)


class ReportView(discord.ui.View):
    def __init__(self, date_text: str, summaries: list[GameSummary], *, weak_only: bool, force_refresh: bool):
        super().__init__(timeout=600)
        self.date_text = date_text
        self.summaries = summaries
        self.weak_only = weak_only
        self.force_refresh = force_refresh
        if summaries:
            self.add_item(ReportGameSelect(date_text, summaries, force_refresh))

    @discord.ui.button(label="Post Full Text", style=discord.ButtonStyle.secondary)
    async def post_full_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        if self.weak_only:
            result = await asyncio.to_thread(
                run_matchup_report,
                self.date_text,
                None,
                self.force_refresh,
                "all",
            )
        else:
            result = await asyncio.to_thread(run_all_games, self.date_text, None, "back")
        await _post_status_result(interaction.channel, result, title=f"Console Report | {self.date_text}", color=BRAND_COLOR)
        await interaction.followup.send("Posted the console report to this channel.", ephemeral=True)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary)
    async def refresh_report(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        loader = get_matchup_summaries if self.weak_only else get_all_game_summaries
        fresh_summaries = await asyncio.to_thread(loader, self.date_text, True)
        title_prefix = "Weak Pitcher Matchups" if self.weak_only else "All Games"
        embed = _build_report_embed(self.date_text, fresh_summaries, title_prefix=title_prefix, force_refresh=True)
        await interaction.message.edit(embed=embed, view=ReportView(self.date_text, fresh_summaries, weak_only=self.weak_only, force_refresh=True))
        await interaction.followup.send("Refreshed the report summary.", ephemeral=True)


async def player_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    try:
        options = await asyncio.to_thread(search_player_options, current, 25)
        return [
            app_commands.Choice(
                name=f"{option.name} | {option.team_name} | {option.position}"[:100],
                value=str(option.player_id),
            )
            for option in options
        ]
    except Exception:
        logger.exception("Player autocomplete failed for query %r", current)
        return []


async def team_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    try:
        options = await asyncio.to_thread(search_team_options, current, 25)
        return [
            app_commands.Choice(
                name=f"{option.name} | {option.abbreviation}"[:100],
                value=str(option.team_id),
            )
            for option in options
        ]
    except Exception:
        logger.exception("Team autocomplete failed for query %r", current)
        return []


@bot.tree.command(name="serve", description="Launch the Quantum Edge web server.")
@app_commands.describe(
    host="Host to bind the web server to. Use 127.0.0.1 for local-only access.",
    port="Port for the web server.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
async def serve_command(
    interaction: discord.Interaction,
    host: str = "127.0.0.1",
    port: app_commands.Range[int, 1, 65535] = 8000,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        lambda: start_web_server(host=host, port=port),
        title="Web Server",
        command_key="serve",
    )


@bot.tree.command(name="pull-teams", description="Sync the MLB team list into data/teams.json.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def pull_teams_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_pull_teams,
        title="Pull Teams",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="pull-teams",
    )


@bot.tree.command(name="pull-rosters", description="Sync full rosters for every saved team.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def pull_rosters_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_pull_rosters,
        title="Pull Rosters",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="pull-rosters",
    )


@bot.tree.command(name="pull-player-stats", description="Sync advanced stats for every player in saved rosters.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def pull_player_stats_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_pull_player_stats,
        title="Pull Player Stats",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="pull-player-stats",
    )


@bot.tree.command(name="view-team", description="Show team info, season stats, and top local roster lines.")
@app_commands.describe(
    team_name="Enter a team name. Autocomplete is enabled.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
@app_commands.autocomplete(team_name=team_name_autocomplete)
async def view_team_command(
    interaction: discord.Interaction,
    team_name: str,
    channel: discord.TextChannel | None = None,
) -> None:
    try:
        team_name = team_name.strip()
        if not team_name:
            await _send_ephemeral_error(interaction, "Team name is required.")
            return
        if team_name.isdigit():
            await interaction.response.defer(thinking=True, ephemeral=True)
            target_channel = await _resolve_target_channel(interaction, channel)
            card = await asyncio.to_thread(build_team_card_by_id, int(team_name))
            await _post_team_card(target_channel, card)
            await _ack_post(interaction, target_channel, card.name)
            return
        await _present_team_lookup(interaction, team_name, channel)
    except Exception as exc:
        await _send_ephemeral_error(interaction, f"Team lookup failed: {exc}")


@bot.tree.command(name="view-player", description="Show one player's stats plus recent game logs.")
@app_commands.describe(
    player_name="Enter a player name. Autocomplete is enabled.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
@app_commands.autocomplete(player_name=player_name_autocomplete)
async def view_player_command(
    interaction: discord.Interaction,
    player_name: str,
    channel: discord.TextChannel | None = None,
) -> None:
    try:
        player_name = player_name.strip()
        if not player_name:
            await _send_ephemeral_error(interaction, "Player name is required.")
            return
        if player_name.isdigit():
            await interaction.response.defer(thinking=True, ephemeral=True)
            target_channel = await _resolve_target_channel(interaction, channel)
            card = await asyncio.to_thread(build_player_card_by_id, int(player_name))
            await _post_player_card(target_channel, card)
            await _ack_post(interaction, target_channel, card.name)
            return
        await _present_player_lookup(interaction, player_name, channel)
    except Exception as exc:
        await _send_ephemeral_error(interaction, f"Player lookup failed: {exc}")


@bot.tree.command(name="update-all", description="Run the full team, roster, and player sync sequence.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def update_all_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_update_all,
        title="Update All",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="update-all",
    )


@bot.tree.command(name="streaks", description="Post current hit streak leaders from the local cache.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def streaks_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _post_streaks(interaction, channel)


@bot.tree.command(name="matchup_report", description="Post a weak-pitcher matchup summary with interactive drill-down.")
@app_commands.describe(
    date="Date in YYYY-MM-DD format. Defaults to today.",
    game_number="Optional game number from the summary list.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
async def matchup_report_command(
    interaction: discord.Interaction,
    date: str | None = None,
    game_number: int | None = None,
    channel: discord.TextChannel | None = None,
) -> None:
    try:
        await _present_report_summary(
            interaction,
            date_text=_normalize_date(date),
            channel=channel,
            weak_only=True,
            force_refresh=False,
            game_number=game_number,
        )
    except ValueError:
        await _send_ephemeral_error(interaction, "Date must be in YYYY-MM-DD format.")


@bot.tree.command(name="clear_cache", description="Clear all cached matchup report data.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def clear_cache_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_clear_cache,
        title="Clear Cache",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="clear-cache",
    )


@bot.tree.command(name="refresh_report", description="Bypass cache and post a fresh weak-pitcher summary.")
@app_commands.describe(
    date="Date in YYYY-MM-DD format. Defaults to today.",
    game_number="Optional game number from the summary list.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
async def refresh_report_command(
    interaction: discord.Interaction,
    date: str | None = None,
    game_number: int | None = None,
    channel: discord.TextChannel | None = None,
) -> None:
    try:
        await _present_report_summary(
            interaction,
            date_text=_normalize_date(date),
            channel=channel,
            weak_only=True,
            force_refresh=True,
            game_number=game_number,
        )
    except ValueError:
        await _send_ephemeral_error(interaction, "Date must be in YYYY-MM-DD format.")


@bot.tree.command(name="all-games", description="Post the daily game board with interactive drill-down.")
@app_commands.describe(
    date="Date in YYYY-MM-DD format. Defaults to today.",
    game_number="Optional game number from the summary list.",
    channel="Channel to post the result into. Defaults to the current channel.",
)
async def all_games_command(
    interaction: discord.Interaction,
    date: str | None = None,
    game_number: int | None = None,
    channel: discord.TextChannel | None = None,
) -> None:
    try:
        await _present_report_summary(
            interaction,
            date_text=_normalize_date(date),
            channel=channel,
            weak_only=False,
            force_refresh=False,
            game_number=game_number,
        )
    except ValueError:
        await _send_ephemeral_error(interaction, "Date must be in YYYY-MM-DD format.")


@bot.tree.command(name="update-streaks", description="Refresh hit streak data for all cached players.")
@app_commands.describe(channel="Channel to post the result into. Defaults to the current channel.")
async def update_streaks_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await _run_status_command(
        interaction,
        channel,
        run_update_streaks,
        title="Update Streaks",
        refresh_indexes=True,
        snapshot_after=True,
        command_key="update-streaks",
    )


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is not set. Add it to your environment or .env file.")

    bot.run(token)


if __name__ == "__main__":
    main()
