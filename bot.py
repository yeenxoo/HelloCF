import json
import logging
import os
import time
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

import contests as cl
from contests import Contest

load_dotenv()
TOKEN = os.getenv("discord_token")
CLIST_USERNAME = os.getenv("clist_username")
CLIST_API_KEY = os.getenv("clist_api_key")

CONFIG_PATH = Path(os.getenv("config_path", "config.toml"))
DATA_DIR = Path(os.getenv("data_dir", "data"))
CACHE_FILE = DATA_DIR / "contests.json"
SENT_FILE = DATA_DIR / "sent.json"
GUILDS_FILE = DATA_DIR / "guilds.json"  # written by /init_setting

log = logging.getLogger("hellocf")

with CONFIG_PATH.open("rb") as f:
    CONFIG = tomllib.load(f)

OFFSETS = sorted((cl.parse_duration(s) for s in CONFIG["remind_before"]), reverse=True)
EXCLUDE: list[str] = CONFIG.get("exclude", [])
FETCH_MINUTES: int = CONFIG.get("fetch_interval_minutes", 60)
GRACE = 10 * 60  # a reminder later than this is skipped instead of sent
TAIPEI = ZoneInfo("Asia/Taipei")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception:
        log.exception("Could not read %s, starting empty", path)
        return default


def save_json(path: Path, data) -> None:
    # Write to a temp file and rename, so a crash never leaves a half-written file.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class HelloCF(discord.Client):
    def __init__(self):
        super().__init__(
            intents=discord.Intents.default(),
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
        )
        self.tree = app_commands.CommandTree(self)
        self.http_session: aiohttp.ClientSession | None = None
        self.contests: list[Contest] = []
        self.sent: set[str] = set()
        self.guild_settings: dict[str, dict] = {}  # guild id -> {"channel": id, "role": id | None}

    async def setup_hook(self):
        # Runs once per process (not on every reconnect like on_ready).
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.http_session = aiohttp.ClientSession()
        self.contests = [Contest(**d) for d in load_json(CACHE_FILE, [])]
        self.sent = set(load_json(SENT_FILE, []))
        self.guild_settings = load_json(GUILDS_FILE, {})
        log.info("Loaded %d cached contests, %d sent reminders, %d configured guilds",
                 len(self.contests), len(self.sent), len(self.guild_settings))

        self.tree.add_command(upcoming)
        self.tree.add_command(init_setting)
        synced = await self.tree.sync()
        log.info("Synced %d commands", len(synced))

        self.fetcher.change_interval(minutes=FETCH_MINUTES)
        self.fetcher.start()
        self.checker.start()

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()

    async def on_ready(self):
        log.info("Logged in as %s, in %d guilds", self.user, len(self.guilds))

    def visible_contests(self) -> list[Contest]:
        now = int(time.time())
        return [c for c in self.contests if c.start > now and not cl.is_excluded(c.name, EXCLUDE)]

    # ---------- loops ----------

    @tasks.loop(minutes=60)
    async def fetcher(self):
        try:
            new = await cl.fetch(self.http_session, CLIST_USERNAME, CLIST_API_KEY)
            self.contests = new
            save_json(CACHE_FILE, [c.to_dict() for c in new])
            log.info("Fetched %d contests from clist", len(new))
        except Exception as e:
            log.warning("clist fetch failed, keeping %d cached contests: %r", len(self.contests), e)

    @tasks.loop(minutes=1)
    async def checker(self):
        try:
            await self.check_reminders()
        except Exception:
            # Never let one bad minute stop the loop for good.
            log.exception("Reminder check failed")

    @checker.before_loop
    async def before_checker(self):
        await self.wait_until_ready()

    async def check_reminders(self):
        now = int(time.time())
        due = cl.due_reminders(self.visible_contests(), OFFSETS, self.sent, now, GRACE)
        for contest, offset, key in due:
            # Copy, so /init_setting changing the dict during an await is harmless.
            for g in list(self.guild_settings.values()):
                await self.send_reminder(g, contest, offset)
            self.sent.add(key)

        # Forget reminders of contests that started more than a day ago.
        before = len(self.sent)
        self.sent = {k for k in self.sent if int(k.split(":")[1]) > now - 86400}
        if due or len(self.sent) != before:
            save_json(SENT_FILE, sorted(self.sent))

    async def send_reminder(self, g: dict, c: Contest, offset: int):
        try:
            channel = self.get_channel(g["channel"]) or await self.fetch_channel(g["channel"])
            role = f"<@&{g['role']}> " if g.get("role") else ""
            await channel.send(f"{role}🔔 **{c.name}** starts <t:{c.start}:R>!")
            log.info("Sent %s reminder for %s to channel %s", cl.human_offset(offset), c.name, g["channel"])
        except Exception as e:
            # One broken channel must not block the other servers.
            log.warning("Could not send to channel %s: %r", g.get("channel"), e)


@app_commands.command(name="cf", description="Show upcoming contests")
async def upcoming(interaction: discord.Interaction):
    client: HelloCF = interaction.client  # type: ignore[assignment]
    embed = discord.Embed(title="📅 Upcoming Contests", color=0x5865F2)
    items = client.visible_contests()[:25]  # an embed holds at most 25 fields
    if not items:
        embed.description = "目前沒有即將到來的比賽，或者資料仍在載入中。"
    for c in items:
        tstr = datetime.fromtimestamp(c.start, tz=TAIPEI).strftime("%Y-%m-%d %H:%M")
        embed.add_field(name=c.name, value=f"{tstr}\n<t:{c.start}:R>", inline=False)
    await interaction.response.send_message(embed=embed)


@app_commands.command(name="init_setting", description="Set reminder channel and role")
@app_commands.describe(channel="Channel to send reminders to", role="Role to tag (leave empty to not tag anyone)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def init_setting(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    role: discord.Role | None = None,
):
    client: HelloCF = interaction.client  # type: ignore[assignment]
    client.guild_settings[str(interaction.guild_id)] = {
        "channel": channel.id,
        "role": role.id if role else None,
    }
    save_json(GUILDS_FILE, client.guild_settings)
    log.info("Guild %s set channel=%s role=%s", interaction.guild_id, channel.id, role and role.id)

    msg = "Setup complete!"
    me = interaction.guild.me
    if not channel.permissions_for(me).send_messages:
        msg += f"\n⚠️ 我在 {channel.mention} 沒有發言權限，提醒會發不出去。"
    if role and not role.mentionable and not channel.permissions_for(me).mention_everyone:
        msg += f"\n⚠️ {role.mention} 不允許被提及，提醒不會通知到人（到身分組設定開啟「允許任何人 @提及此身分組」）。"
    await interaction.response.send_message(msg, allowed_mentions=discord.AllowedMentions.none())


if __name__ == "__main__":
    missing = [k for k, v in {"discord_token": TOKEN, "clist_username": CLIST_USERNAME,
                              "clist_api_key": CLIST_API_KEY}.items() if not v]
    if missing:
        raise SystemExit(f".env 缺少：{', '.join(missing)}")
    discord.utils.setup_logging()
    HelloCF().run(TOKEN, log_handler=None)
