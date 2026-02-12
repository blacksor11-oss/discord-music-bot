import os
import asyncio
import random
import time
import logging
from collections import deque

import discord
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

# ================== CONFIG ==================

# 🔥 Cargar .env SOLO si existe (para entorno local)
if os.path.exists(".env"):
    load_dotenv()

# 🔥 Leer variable correctamente desde entorno (Railway compatible)
TOKEN = os.environ.get("DISCORD_TOKEN")

if not TOKEN:
    print("⚠️ ADVERTENCIA: DISCORD_TOKEN no encontrado en variables de entorno.")
    print("⚠️ Verifica Variables de Servicio en Railway.")
else:
    print("✅ DISCORD_TOKEN detectado correctamente.")

AUTO_DELETE_SECONDS = 10
AUTO_DISCONNECT_SECONDS = 30

logging.basicConfig(level=logging.INFO)
discord.utils.setup_logging(level=logging.ERROR)

# ================== FFMPEG ==================
FFMPEG_EXECUTABLE = os.environ.get("FFMPEG_PATH", "ffmpeg")
FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn"
}

# ================== YT-DLP ==================
YDL_OPTS = {
    "format": "bestaudio[ext=m4a]/bestaudio/best",
    "quiet": True,
    "ignoreerrors": True,
    "noplaylist": True,
    "js_runtimes": ["node"]
}

# ================== BOT ==================
intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

# ================== MULTI SERVER ==================
guild_data = {}

def reset_guild(guild_id):
    guild_data[guild_id] = {
        "queue": deque(),
        "history": deque(maxlen=4),
        "current": None,
        "voice": None,
        "panel": None,
        "radio_enabled": True,
        "start_time": 0,
        "progress_task": None,
        "preloading": False,
        "disconnect_task": None
    }

def get_data(guild_id):
    if guild_id not in guild_data:
        reset_guild(guild_id)
    return guild_data[guild_id]

# ================== UTIL ==================
def fmt(sec):
    m, s = divmod(int(sec), 60)
    return f"{m}:{s:02d}"

def bar(elapsed, total, size=18):
    if total <= 0:
        return "▬" * size
    filled = int(size * elapsed / total)
    return "█" * filled + "▬" * (size - filled)

async def send_temp(interaction, content=None):
    msg = await interaction.followup.send(content)
    await asyncio.sleep(AUTO_DELETE_SECONDS)
    try:
        await msg.delete()
    except:
        pass

# ================== AUTO DESCONECTAR ==================
async def auto_disconnect_check(guild_id):
    await asyncio.sleep(AUTO_DISCONNECT_SECONDS)

    data = get_data(guild_id)
    voice = data["voice"]

    if not voice or not voice.channel:
        return

    members = [m for m in voice.channel.members if not m.bot]

    if len(members) == 0:
        await full_cleanup(guild_id)

async def full_cleanup(guild_id):
    data = get_data(guild_id)

    if data["voice"]:
        try:
            if data["voice"].is_playing():
                data["voice"].stop()
            await data["voice"].disconnect(force=True)
        except:
            pass

    if data["panel"]:
        try:
            await data["panel"].delete()
        except:
            pass

    if data["progress_task"]:
        data["progress_task"].cancel()

    reset_guild(guild_id)

@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot:
        return

    guild_id = member.guild.id
    data = get_data(guild_id)

    voice = data["voice"]
    if not voice or not voice.channel:
        return

    if before.channel == voice.channel or after.channel == voice.channel:
        if data["disconnect_task"]:
            data["disconnect_task"].cancel()

        data["disconnect_task"] = asyncio.create_task(
            auto_disconnect_check(guild_id)
        )

# ================== FILTRO ==================
def valid_song(e, is_radio=False):
    if not e or e.get("is_live"):
        return False

    duration = e.get("duration")
    if not duration:
        return False

    if is_radio:
        if duration > 9000:
            return False
    else:
        if duration < 30 or duration > 900:
            return False

    blocked = ["entrevista","podcast","episodio","documental","noticias"]
    title = e.get("title","").lower()
    if any(word in title for word in blocked):
        return False

    return True

# ================== YOUTUBE ==================
async def extract(query):
    def run():
        with yt_dlp.YoutubeDL(YDL_OPTS) as y:
            return y.extract_info(query, download=False)
    try:
        return await asyncio.to_thread(run)
    except:
        return None

async def search_one(query, is_radio=False):
    info = await extract(f"ytsearch5:{query} music")

    if not info or not info.get("entries"):
        return None

    for e in info["entries"]:
        if valid_song(e, is_radio):
            return {
                "title": e.get("title"),
                "url": e.get("url"),
                "duration": e.get("duration"),
                "thumbnail": e.get("thumbnail")
            }
    return None

async def radio_song():
    genres = [
        "pop hits","rock classics","latin hits",
        "reggaeton","lofi beats","electronic mix"
    ]
    for _ in range(5):
        s = await search_one(random.choice(genres), is_radio=True)
        if s:
            s["requested_by"] = "Radio"
            return s
    return None

# ================== PLAYER ==================
async def play_next(guild_id):
    data = get_data(guild_id)
    voice = data["voice"]

    if not voice or not voice.is_connected():
        return

    if data["queue"]:
        next_song = data["queue"].popleft()
    elif data["radio_enabled"]:
        next_song = await radio_song()
        if not next_song:
            return
    else:
        return

    data["current"] = next_song
    data["start_time"] = time.time()
    data["preloading"] = False

    source = discord.FFmpegPCMAudio(
        next_song["url"],
        executable=FFMPEG_EXECUTABLE,
        **FFMPEG_OPTS
    )

    def after_playing(error):
        data["history"].append(next_song["title"])
        asyncio.run_coroutine_threadsafe(play_next(guild_id), bot.loop)

    voice.play(source, after=after_playing)

    if data["panel"]:
        await update_panel(guild_id)

    if not data["progress_task"]:
        data["progress_task"] = asyncio.create_task(progress_loop(guild_id))

async def progress_loop(guild_id):
    data = get_data(guild_id)

    while data["voice"] and data["voice"].is_playing():
        await update_panel(guild_id)

        if data["current"]:
            elapsed = int(time.time() - data["start_time"])
            total = data["current"]["duration"]
            remaining = total - elapsed

            if remaining <= 8 and remaining > 0 and not data["preloading"]:
                data["preloading"] = True
                try:
                    data["voice"].stop()
                except:
                    pass
                break

        await asyncio.sleep(1)

    data["progress_task"] = None

# ================== EMBED ==================
def build_embed(guild_id):
    data = get_data(guild_id)

    embed = discord.Embed(
        title="🎧 REPRODUCTOR MUSICAL",
        description=data["current"]["title"] if data["current"] else "Sin reproducción",
        color=discord.Color.from_rgb(40, 120, 255)
    )

    if data["current"]:
        embed.set_image(url=data["current"]["thumbnail"])

        elapsed = int(time.time() - data["start_time"])
        total = data["current"]["duration"]

        embed.add_field(
            name="⏱ Progreso",
            value=f"{bar(elapsed, total)}\n{fmt(elapsed)} / {fmt(total)}",
            inline=False
        )

    embed.add_field(
        name="📻 Radio",
        value="🟢 ON" if data["radio_enabled"] else "🔴 OFF",
        inline=True
    )

    embed.add_field(
        name="📜 Historial",
        value="\n".join(data["history"]) if data["history"] else "Sin historial",
        inline=False
    )

    return embed

async def update_panel(guild_id):
    data = get_data(guild_id)
    if data["panel"]:
        await data["panel"].edit(embed=build_embed(guild_id), view=MusicPanel())

# ================== PANEL ==================
class MusicPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="➕ Agregar", style=discord.ButtonStyle.green)
    async def add(self, interaction, _):
        await interaction.response.send_modal(AddSongModal())

# ================== MODAL ==================
class AddSongModal(discord.ui.Modal, title="Agregar música"):
    link = discord.ui.TextInput(label="Buscar canción", required=True)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)

        guild_id = interaction.guild.id
        data = get_data(guild_id)

        song = await search_one(str(self.link))
        if not song:
            await send_temp(interaction, "❌ No se encontró música válida.")
            return

        song["requested_by"] = interaction.user.name
        data["queue"].append(song)

        if not data["voice"].is_playing():
            await play_next(guild_id)

        await send_temp(interaction, f"✅ Agregada: {song['title']}")

# ================== COMANDOS ==================
@bot.tree.command(name="nqgui", description="Abrir reproductor")
async def nqgui(interaction):
    await interaction.response.defer()

    guild_id = interaction.guild.id
    data = get_data(guild_id)

    if interaction.user.voice:
        if not data["voice"] or not data["voice"].is_connected():
            data["voice"] = await interaction.user.voice.channel.connect()

    data["panel"] = await interaction.channel.send(
        embed=build_embed(guild_id),
        view=MusicPanel()
    )

    if not data["voice"].is_playing():
        await play_next(guild_id)

@bot.tree.command(name="salir", description="Desconectar bot y limpiar todo")
async def salir(interaction):
    await interaction.response.defer()
    await full_cleanup(interaction.guild.id)
    await send_temp(interaction, "👋 Bot desconectado y reiniciado.")

# ================== READY ==================
@bot.event
async def on_ready():
    print(f"✅ Bot conectado como {bot.user}")
    await bot.tree.sync()

# 🔥 Ejecutar solo si hay TOKEN
if TOKEN:
    bot.run(TOKEN)
else:
    print("❌ No se puede iniciar el bot sin DISCORD_TOKEN.")
