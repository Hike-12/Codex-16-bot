import asyncio
import logging
import math
import os
import re
from dataclasses import replace
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
from weakref import WeakValueDictionary

import aiohttp
import discord
import imageio_ffmpeg
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from state import Intro, State, format_countdown


ROOT = Path(__file__).resolve().parent
SOUNDS = ROOT / "sounds"
STATE_PATH = ROOT / "data" / "state.json"
AUDIO_DEMUXERS = {".mp3": "mp3", ".wav": "wav", ".m4a": "mov,aac"}
LOG = logging.getLogger(__name__)


def sound_path(filename: str) -> Path:
    if not filename or re.search(r'[/\\:*?"<>|\x00-\x1f]', filename):
        raise ValueError("Enter a filename directly inside sounds/.")
    path = SOUNDS / filename
    if path.suffix.lower() not in AUDIO_DEMUXERS:
        raise ValueError("Choose an .mp3, .wav, or .m4a file.")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Sound file is missing from sounds/: {filename}")
    return path


async def save_attachment(attachment: discord.Attachment) -> Path:
    original = Path(attachment.filename)
    extension = original.suffix.lower()
    if extension not in AUDIO_DEMUXERS:
        raise ValueError("Choose an .mp3, .wav, or .m4a attachment.")
    stem = re.sub(r"[^a-zA-Z0-9_-]", "_", original.stem)[:60]
    destination = SOUNDS / f"{uuid4().hex}-{stem}{extension}"
    SOUNDS.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=SOUNDS, delete=False) as file:
        temporary = Path(file.name)
        try:
            timeout = aiohttp.ClientTimeout(total=120)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(attachment.url) as response:
                    response.raise_for_status()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        file.write(chunk)
                        if file.tell() > attachment.size:
                            raise ValueError("The attachment download was larger than expected.")
            if not attachment.size or file.tell() != attachment.size:
                raise ValueError("The attachment download was empty or incomplete.")
            file.close()
            temporary.replace(destination)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)
    return destination


def voice_channel(member: discord.Member) -> discord.VoiceChannel | None:
    voice = member.voice
    return voice.channel if voice and isinstance(voice.channel, discord.VoiceChannel) else None


def server_install_url(application_id: int) -> str:
    permissions = discord.Permissions(view_channel=True, connect=True, speak=True)
    url = discord.utils.oauth_url(
        application_id, permissions=permissions, scopes=("bot", "applications.commands")
    )
    return url + "&integration_type=0"


class IntroAudio(discord.FFmpegOpusAudio):
    def __init__(self, path: Path, executable: str, volume: float):
        self.has_audio = False
        self.completed = False
        demuxers = AUDIO_DEMUXERS[path.suffix.lower()]
        super().__init__(
            str(path),
            executable=executable,
            bitrate=64,
            before_options=f"-loglevel error -protocol_whitelist file -format_whitelist {demuxers}",
            options=f"-threads 1 -filter_threads 1 -xerror -af volume={volume}",
        )

    def read(self) -> bytes:
        packet = super().read()
        if packet:
            self.has_audio = True
        else:
            self.completed = self.has_audio
        return packet


class PlaybackUnavailable(Exception):
    """A voice state that prevents this intro from being heard."""


async def defer_reply(interaction: discord.Interaction):
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except aiohttp.ClientConnectorError:
        # The connection failed before Discord received the acknowledgement.
        await asyncio.sleep(0.25)
        await interaction.response.defer(ephemeral=True, thinking=True)


class AdminTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        application = self.client.application
        owner_id = None
        if application is not None:
            owner_id = application.team.owner_id if application.team else application.owner.id
        if interaction.guild is not None and (
            interaction.permissions.administrator or interaction.user.id == owner_id
        ):
            return True
        await interaction.response.send_message(
            "Only a server administrator or the bot owner can use this command in a server.",
            ephemeral=True,
        )
        return False

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        original = getattr(error, "original", error)
        if isinstance(original, (aiohttp.ClientConnectionError, TimeoutError)):
            LOG.warning("Lost connection while responding to a slash command: %s", original)
            return
        if isinstance(original, discord.NotFound) and original.code == 10062:
            LOG.warning("Discord's slash command acknowledgement expired. Run the command again.")
            return

        LOG.error("Slash command failed", exc_info=original)
        message = (
            "I couldn't save the settings. Check that the data directory is writable."
            if isinstance(original, OSError)
            else "The command failed. Check the bot logs for details."
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except (aiohttp.ClientError, discord.HTTPException, TimeoutError) as reply_error:
            LOG.warning("Could not send the slash command error reply: %s", reply_error)


class IntroBot(commands.Bot):
    def __init__(self, state: State, guild_id: int | None):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=intents,
            member_cache_flags=discord.MemberCacheFlags.none(),
            max_messages=None,
            allowed_mentions=discord.AllowedMentions.none(),
            tree_cls=AdminTree,
        )
        self.state = state
        self.guild_id = guild_id
        self.guild_locks = WeakValueDictionary[int, asyncio.Lock]()
        self.user_locks = WeakValueDictionary[int, asyncio.Lock]()
        self.ffmpeg: str | None = None

    async def setup_hook(self):
        guild = discord.Object(id=self.guild_id) if self.guild_id else None
        if guild:
            self.tree.copy_global_to(guild=guild)
        try:
            synced = await self.tree.sync(guild=guild)
        except discord.HTTPException:
            LOG.exception("Slash command sync failed. Check the guild ID and app installation.")
        else:
            LOG.info("Synced %d slash commands %s", len(synced), f"to guild {guild.id}" if guild else "globally")

    async def on_ready(self):
        LOG.info("Connected as %s", self.user)
        if not self.guilds and self.application_id is not None:
            LOG.warning("The bot is in zero servers. Install it in a server: %s", server_install_url(self.application_id))

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ):
        if member.bot or before.channel == after.channel or not isinstance(after.channel, discord.VoiceChannel):
            return
        settings = self.state.settings
        intro = settings.users.get(str(member.id))
        if not settings.autoplay or intro is None or not intro.enabled:
            return
        if intro.remaining_seconds(settings.cooldown_days, datetime.now(UTC)):
            return
        await self.play_intro(member, joined_channel=after.channel)

    async def play_intro(
        self,
        member: discord.Member,
        *,
        caller: discord.Member | None = None,
        joined_channel: discord.VoiceChannel | None = None,
        reset_cooldown: bool = False,
    ) -> str | None:
        guild_lock = self.guild_locks.setdefault(member.guild.id, asyncio.Lock())
        user_lock = self.user_locks.setdefault(member.id, asyncio.Lock())
        async with guild_lock, user_lock:
            settings = self.state.settings
            intro = settings.users.get(str(member.id))
            channel = voice_channel(member)
            if joined_channel is not None:
                if (
                    channel != joined_channel
                    or not settings.autoplay
                    or intro is None
                    or not intro.enabled
                    or intro.remaining_seconds(settings.cooldown_days, datetime.now(UTC))
                ):
                    return None
            elif caller is not None:
                channel = channel or voice_channel(caller)

            if intro is None:
                return "That user has no assigned intro sound."
            if channel is None:
                return "Join a voice channel, or choose a user who is in one."

            try:
                path = sound_path(intro.filename)
            except ValueError as error:
                LOG.warning("Intro for user %s: %s", member.id, error)
                return str(error)

            try:
                await self.play_clip(channel, path, settings.volume)
            except PlaybackUnavailable as error:
                LOG.warning("Intro could not play in guild %s: %s", member.guild.id, error)
                return str(error)
            except Exception:
                LOG.exception("Intro playback failed in guild %s", member.guild.id)
                return "Playback failed. Check the bot's Connect and Speak permissions and the bot logs."

            if joined_channel is not None or reset_cooldown:
                latest = self.state.settings.users[str(member.id)]
                try:
                    self.state.set_intro(
                        member.id, replace(latest, last_played_at=datetime.now(UTC).isoformat())
                    )
                except OSError:
                    LOG.exception("Could not save cooldown for user %s", member.id)
                    return "The intro played, but I couldn't save the cooldown."
            return f"Played **{discord.utils.escape_markdown(path.name)}** for {member.mention}."

    async def play_clip(self, channel: discord.VoiceChannel, path: Path, volume: float):
        if self.ffmpeg is None:
            self.ffmpeg = await asyncio.to_thread(imageio_ffmpeg.get_ffmpeg_exe)
        voice = channel.guild.voice_client
        if voice is not None:
            await voice.disconnect(force=True)
        voice = await channel.connect(timeout=15, reconnect=False, self_mute=False, self_deaf=False)
        try:
            bot_member = channel.guild.me
            voice_state = bot_member.voice if bot_member is not None else None
            if voice_state is not None and voice_state.mute:
                raise PlaybackUnavailable("I'm server-muted in that voice channel. A moderator needs to unmute me.")

            try:
                async with asyncio.timeout(10):
                    while voice.voice_privacy_code is None:
                        if not voice.is_connected():
                            raise PlaybackUnavailable("Discord disconnected me before voice was ready. Try /play again.")
                        await asyncio.sleep(0.05)
            except TimeoutError:
                raise PlaybackUnavailable("Discord voice encryption didn't finish. Try /play again.") from None

            source = IntroAudio(path, self.ffmpeg, volume)
            loop = asyncio.get_running_loop()
            finished = loop.create_future()

            def finish(error: Exception | None):
                if not finished.done():
                    finished.set_result(error)

            def after(error: Exception | None):
                loop.call_soon_threadsafe(finish, error)

            try:
                voice.play(source, after=after)
            except Exception:
                source.cleanup()
                raise
            error = await finished
            if error is not None:
                raise error
            if not source.completed or not voice.is_connected():
                raise discord.ClientException("Playback ended before the audio stream completed")
        finally:
            try:
                await voice.disconnect(force=True)
            except (discord.DiscordException, OSError):
                LOG.exception("Could not disconnect from guild %s", channel.guild.id)


def register_commands(bot: IntroBot):
    config = app_commands.Group(name="config", description="Configure intro playback", guild_only=True)

    @bot.tree.command(description="Turn automatic intro playback on or off")
    @app_commands.guild_only()
    async def toggle(interaction: discord.Interaction):
        enabled = not bot.state.settings.autoplay
        bot.state.update(autoplay=enabled)
        await interaction.response.send_message(f"Automatic playback is **{'on' if enabled else 'off'}**.", ephemeral=True)

    @bot.tree.command(description="Play an assigned intro immediately")
    @app_commands.guild_only()
    @app_commands.describe(user="Defaults to you", reset_cooldown="Restart the user's cooldown after playback")
    async def play(
        interaction: discord.Interaction, user: discord.Member | None = None, reset_cooldown: bool = False
    ):
        guild = bot.get_guild(interaction.guild_id) if interaction.guild_id is not None else None
        if guild is None:
            url = server_install_url(interaction.application_id)
            await interaction.response.send_message(
                f"[Add this bot to the server]({url}) so it can see and join your voice channel.",
                ephemeral=True,
            )
            return
        if guild.unavailable:
            await interaction.response.send_message(
                "Discord is reconnecting this server. Try /play again in a moment.", ephemeral=True
            )
            return
        await defer_reply(interaction)
        result = await bot.play_intro(user or interaction.user, caller=interaction.user, reset_cooldown=reset_cooldown)
        await interaction.followup.send(result, ephemeral=True)

    @bot.tree.command(description="Show every assigned intro and its remaining cooldown")
    @app_commands.guild_only()
    async def countdown(interaction: discord.Interaction):
        settings = bot.state.settings
        now = datetime.now(UTC)
        if not settings.users:
            await interaction.response.send_message(
                embed=discord.Embed(title="Intro cooldowns", description="No intro sounds are assigned."),
                ephemeral=True,
            )
            return

        rows = iter(settings.users.items())
        while batch := list(islice(rows, 6)):
            embed = discord.Embed(title="Intro cooldowns", color=discord.Color.blurple())
            lines = []
            for user_id, intro in batch:
                timer = format_countdown(intro.remaining_seconds(settings.cooldown_days, now))
                filename = discord.utils.escape_markdown(intro.filename)[:550]
                disabled = " · Auto-play disabled" if not intro.enabled else ""
                lines.append(f"<@{user_id}> · {filename}\n**{timer}**{disabled}")
            embed.description = "\n\n".join(lines)
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(description="Show the global playback settings and gateway latency")
    @app_commands.guild_only()
    async def status(interaction: discord.Interaction):
        settings = bot.state.settings
        latency = f"{bot.latency * 1000:.0f} ms" if math.isfinite(bot.latency) else "Unavailable"
        embed = discord.Embed(title="Intro bot status", color=discord.Color.blurple())
        embed.add_field(name="Automatic playback", value="On" if settings.autoplay else "Off")
        embed.add_field(name="Cooldown", value=f"{settings.cooldown_days} days")
        embed.add_field(name="Volume", value=f"{settings.volume:.0%}")
        embed.add_field(name="Gateway latency", value=latency)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @config.command(description="Set the global cooldown in days")
    async def cooldown(interaction: discord.Interaction, days: app_commands.Range[int, 0]):
        bot.state.update(cooldown_days=days)
        await interaction.response.send_message(f"Global cooldown set to **{days} days**.", ephemeral=True)

    @config.command(name="clear-cooldown", description="Make one member's intro ready for their next voice join")
    async def clear_cooldown(interaction: discord.Interaction, member: discord.Member):
        await defer_reply(interaction)
        user_lock = bot.user_locks.setdefault(member.id, asyncio.Lock())
        async with user_lock:
            intro = bot.state.settings.users.get(str(member.id))
            if intro is not None and intro.last_played_at is not None:
                bot.state.set_intro(member.id, replace(intro, last_played_at=None))

        message = (
            f"Cleared the intro cooldown for {member.mention}."
            if intro is not None
            else "That member has no assigned intro sound."
        )
        await interaction.followup.send(message, ephemeral=True)

    @config.command(description="Set the global playback volume")
    async def volume(interaction: discord.Interaction, level: app_commands.Range[float, 0.1, 1.0]):
        bot.state.update(volume=level)
        await interaction.response.send_message(f"Volume set to **{level:.0%}**.", ephemeral=True)

    @config.command(description="Enable or disable automatic playback for a mapped user")
    async def user(interaction: discord.Interaction, member: discord.Member, enabled: bool):
        intro = bot.state.settings.users.get(str(member.id))
        if intro is None:
            await interaction.response.send_message("Assign a sound with /config sound first.", ephemeral=True)
            return
        bot.state.set_intro(member.id, replace(intro, enabled=enabled))
        await interaction.response.send_message(
            f"Automatic playback {'enabled' if enabled else 'disabled'} for {member.mention}.", ephemeral=True
        )

    @config.command(description="Assign an uploaded or existing MP3, WAV, or M4A file")
    async def sound(
        interaction: discord.Interaction,
        member: discord.Member,
        filename: str | None = None,
        attachment: discord.Attachment | None = None,
    ):
        if member.bot or (filename is None) == (attachment is None):
            await interaction.response.send_message(
                "Choose a non-bot member and provide exactly one filename or attachment.", ephemeral=True
            )
            return
        await defer_reply(interaction)
        try:
            path = await save_attachment(attachment) if attachment is not None else sound_path(filename)
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        except (aiohttp.ClientError, TimeoutError, OSError):
            LOG.exception("Could not download attachment")
            await interaction.followup.send("The upload could not be saved. Check the bot logs.", ephemeral=True)
            return

        previous = bot.state.settings.users.get(str(member.id))
        intro = replace(previous, filename=path.name) if previous else Intro(path.name)
        try:
            bot.state.set_intro(member.id, intro)
        except OSError:
            if attachment is not None:
                try:
                    path.unlink()
                except OSError:
                    LOG.exception("Could not remove unassigned upload %s", path.name)
            raise
        await interaction.followup.send(
            f"Assigned **{discord.utils.escape_markdown(path.name)}** to {member.mention}.", ephemeral=True
        )

    bot.tree.add_command(config)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(ROOT / ".env")
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        LOG.error("DISCORD_TOKEN is missing. Set it in .env or the process environment.")
        return 1

    try:
        raw_guild_id = os.getenv("GUILD_ID", "").strip()
        guild_id = int(raw_guild_id) if raw_guild_id else None
        if guild_id is not None and not 0 < guild_id < 2**64:
            raise ValueError
    except ValueError:
        LOG.error("GUILD_ID must be a positive Discord server ID or blank.")
        return 1

    try:
        state = State(STATE_PATH)
    except (OSError, ValueError, TypeError, AttributeError):
        LOG.exception("Could not load %s. Fix the file and restart.", STATE_PATH)
        return 1

    bot = IntroBot(state, guild_id)
    register_commands(bot)
    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        LOG.error("Discord rejected DISCORD_TOKEN. Check the bot token and restart.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
