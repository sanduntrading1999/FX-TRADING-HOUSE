# -*- coding: utf-8 -*-
import argparse
import html
import time
import json
import os
import requests
import threading
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from colorama import init, Fore, Style
from tabulate import tabulate
try:
    import discord
    from discord.ext import commands
    from discord import app_commands
except ImportError:
    discord = None
    commands = None
    app_commands = None

from news_scraper import ForexNewsScraper
from orderflow_analyzer import OrderflowMSNRAnalyzer
try:
    from voice_engine import DiscordVoiceManager
except ImportError:
    DiscordVoiceManager = None

init(autoreset=True)

class AllCurrencyAndGoldNewsBot:
    def __init__(self, config_path="config.json", subscribers_path="subscribers.json", state_path="bot_state.json", ci_mode=False):
        self.config_path = config_path
        self.subscribers_path = subscribers_path
        self.state_path = state_path
        self.ci_mode = ci_mode
        self._state_lock = threading.Lock()
        self.config = self.load_config(config_path)
        self.subscribers = self.load_subscribers()
        self.scraper = ForexNewsScraper()
        self.orderflow_analyzer = OrderflowMSNRAnalyzer()
        self.alerted_events = set()
        self.released_events = set()
        self._force_next_fetch = False
        self.last_update_id = 0
        self.last_daily_analysis_date = None
        self.last_daily_schedule_date = None
        self.last_holiday_alert_date = None
        
        # Discord Voice State
        self.voice_manager = None
        self.discord_loop = None
        
        self.executor = ThreadPoolExecutor(max_workers=50)
        self._has_saved_state = self.load_state() if self.ci_mode else False

        if not self.ci_mode:
            # Start Discord Interactive Bot if enabled
            if self.config.get("discord", {}).get("enabled", True):
                threading.Thread(target=self.start_discord_bot, daemon=True).start()

            # Start Telegram Subscriber Listener if enabled
            if self.config.get("telegram", {}).get("enabled", False):
                threading.Thread(target=self.listen_for_subscribers, daemon=True).start()
            
            if self.config.get("trading", {}).get("enable_breaking_war_news", True):
                threading.Thread(target=self.monitor_breaking_war_news, daemon=True).start()

            if self.config.get("trading", {}).get("enable_daily_orderflow_analysis", True):
                threading.Thread(target=self.monitor_daily_analysis, daemon=True).start()

            if self.config.get("trading", {}).get("enable_daily_news_schedule", True):
                threading.Thread(target=self.monitor_daily_schedule, daemon=True).start()

    @staticmethod
    def _env_bool(name, default=None):
        val = os.environ.get(name)
        if val is None or val.strip() == "":
            return default
        return val.strip().lower() in ("1", "true", "yes", "on")

    def load_config(self, path):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        else:
            cfg = {
                "discord": {
                    "enabled": False,
                    "bot_token": "",
                    "webhook_url": "",
                    "voice_enabled": False,
                    "voice_channel_id": "",
                    "auto_join_voice": False,
                    "voice_language": "en",
                    "voice_name_en": "en-US-AriaNeural",
                    "voice_name_si": "si-LK-SameeraNeural",
                    "bot_name": "Sandun Madusanka (Trader/Fundamental Trader)",
                    "avatar_url": "https://cdn.discordapp.com/avatars/1554164087225716882/b9f281dece62a511617dc918c5154d13.png"
                },
                "telegram": {"enabled": False, "bot_token": "", "chat_id": "", "goldflow_channel_id": ""},
                "trading": {
                    "target_currencies": ["USD"],
                    "min_impact": "Low",
                    "enable_breaking_war_news": True,
                    "enable_daily_orderflow_analysis": True,
                    "daily_analysis_utc_hour": 21,
                    "daily_analysis_utc_minute": 0,
                    "enable_daily_news_schedule": True,
                    "enable_us_holiday_alerts": True,
                    "daily_schedule_utc_hour": 0,
                    "daily_schedule_utc_minute": 0,
                    "pre_news_alert_minutes": [15, 5],
                    "breaking_news_poll_interval_seconds": 600,
                    "auto_poll_interval_seconds": 25,
                    "news_release_fast_poll_seconds": 4
                }
            }

        tg = cfg.setdefault("telegram", {})
        if os.environ.get("TELEGRAM_BOT_TOKEN"):
            tg["bot_token"] = os.environ["TELEGRAM_BOT_TOKEN"].strip()
            tg.setdefault("enabled", True)
            if self._env_bool("TELEGRAM_ENABLED") is None:
                tg["enabled"] = True
        if os.environ.get("TELEGRAM_CHAT_ID"):
            tg["chat_id"] = os.environ["TELEGRAM_CHAT_ID"].strip()
        if os.environ.get("TELEGRAM_CHANNEL_ID"):
            tg["goldflow_channel_id"] = os.environ["TELEGRAM_CHANNEL_ID"].strip()
        tg_enabled_env = self._env_bool("TELEGRAM_ENABLED")
        if tg_enabled_env is not None:
            tg["enabled"] = tg_enabled_env

        disc = cfg.setdefault("discord", {})
        if os.environ.get("DISCORD_WEBHOOK_URL"):
            disc["webhook_url"] = os.environ["DISCORD_WEBHOOK_URL"].strip()
            if self._env_bool("DISCORD_ENABLED") is None:
                disc["enabled"] = True
        if os.environ.get("DISCORD_BOT_TOKEN"):
            disc["bot_token"] = os.environ["DISCORD_BOT_TOKEN"].strip()
            if self._env_bool("DISCORD_ENABLED") is None:
                disc["enabled"] = True
        disc_enabled_env = self._env_bool("DISCORD_ENABLED")
        if disc_enabled_env is not None:
            disc["enabled"] = disc_enabled_env
        voice_enabled_env = self._env_bool("DISCORD_VOICE_ENABLED")
        if voice_enabled_env is not None:
            disc["voice_enabled"] = voice_enabled_env
        elif self.ci_mode:
            disc["voice_enabled"] = False

        return cfg

    def load_state(self):
        """Loads persisted deduplication & offset state for scheduled/CI runs."""
        if not os.path.exists(self.state_path):
            return False
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.last_update_id = int(state.get("last_update_id", 0))
            self.alerted_events = set(state.get("alerted_events", []))
            self.released_events = set(state.get("released_events", []))
            self.last_daily_analysis_date = state.get("last_daily_analysis_date")
            self.last_daily_schedule_date = state.get("last_daily_schedule_date")
            self.last_holiday_alert_date = state.get("last_holiday_alert_date")
            for sub in state.get("subscribers", []):
                self.subscribers.add(str(sub))
            for guid in state.get("seen_breaking_news", []):
                if len(self.scraper.seen_breaking_order) == self.scraper.seen_breaking_order.maxlen:
                    oldest = self.scraper.seen_breaking_order.popleft()
                    self.scraper.seen_breaking_news.discard(oldest)
                self.scraper.seen_breaking_news.add(guid)
                self.scraper.seen_breaking_order.append(guid)
            return True
        except Exception as e:
            print(Fore.YELLOW + f"[!] Could not load {self.state_path}: {e}")
            return False

    def save_state(self):
        """Persists deduplication & offset state so scheduled runs do not duplicate alerts."""
        try:
            state = {
                "last_update_id": self.last_update_id,
                "alerted_events": sorted(self.alerted_events)[-500:],
                "released_events": sorted(self.released_events)[-500:],
                "seen_breaking_news": list(self.scraper.seen_breaking_order),
                "last_daily_analysis_date": self.last_daily_analysis_date,
                "last_daily_schedule_date": self.last_daily_schedule_date,
                "last_holiday_alert_date": self.last_holiday_alert_date,
                "subscribers": sorted(self.subscribers),
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            print(Fore.YELLOW + f"[!] Could not save {self.state_path}: {e}")

    def load_subscribers(self):
        subs = set()
        tg_conf = self.config.get("telegram", {})
        primary_id = tg_conf.get("chat_id")
        channel_id = tg_conf.get("goldflow_channel_id")
        if primary_id:
            subs.add(str(primary_id))
        if channel_id:
            subs.add(str(channel_id))

        if os.path.exists(self.subscribers_path):
            try:
                with open(self.subscribers_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for s in data:
                        subs.add(str(s))
            except Exception:
                pass
        return subs

    def save_subscribers(self):
        try:
            with self._state_lock:
                subs_list = sorted(self.subscribers)
            with open(self.subscribers_path, "w", encoding="utf-8") as f:
                json.dump(subs_list, f, indent=2)
        except Exception as e:
            print(f"[!] Error saving subscribers: {e}")

    def announce_voice(self, text_en: str = None, text_si: str = None):
        """Asynchronously queues live Voice TTS speech to the Discord Voice Channel"""
        if not self.config.get("discord", {}).get("voice_enabled", True):
            return
        if self.voice_manager and self.discord_loop and self.discord_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self.voice_manager.queue_speech(text_en, text_si),
                self.discord_loop
            )

    def start_discord_bot(self):
        """Starts Discord Client with full Interactive Slash Commands, Prefix Commands, and Live Voice Room TTS"""
        if discord is None or commands is None or DiscordVoiceManager is None:
            print(Fore.YELLOW + "[*] discord.py is not installed; skipping Discord interactive client.")
            return
        token = self.config.get("discord", {}).get("bot_token", "").strip()
        if not token:
            print(Fore.YELLOW + "[*] Discord bot_token is not set in config.json. Webhook broadcasting active (Add bot_token to enable /commands and Voice Channel TTS).")
            return

        intents = discord.Intents.default()
        try:
            intents.message_content = True
        except Exception:
            pass

        client = commands.Bot(command_prefix=["!", "/"], intents=intents, help_command=None)
        self.voice_manager = DiscordVoiceManager(client, self.config)

        def build_embed(title, html_content, color=0x3498DB):
            clean_desc = self.html_to_discord(html_content)
            bot_name = self.config.get("discord", {}).get("bot_name", "GoldFlow FX News & Orderflow Bot")
            avatar_url = self.config.get("discord", {}).get("avatar_url", "https://cdn.discordapp.com/avatars/1554164087225716882/b9f281dece62a511617dc918c5154d13.png")
            embed = discord.Embed(
                title=title,
                description=clean_desc[:4000],
                color=color,
                timestamp=datetime.now(timezone.utc)
            )
            embed.set_author(name=bot_name, icon_url=avatar_url)
            embed.set_footer(text="🎯 Developer: Sandun Madusanka (Trader / Fundamental Trader)")
            return embed

        @client.event
        async def on_ready():
            print(Fore.GREEN + Style.BRIGHT + f"\n[+] Discord Bot Connected as {client.user} (ID: {client.user.id}) 🟢")
            try:
                synced = await client.tree.sync()
                print(Fore.GREEN + f"[+] Synced {len(synced)} Discord Application Slash Commands successfully.")
            except Exception as e:
                print(Fore.YELLOW + f"[!] Discord Slash Sync Notice: {e}")

            # Auto-join configured Discord Voice Channel
            vc_id = self.config.get("discord", {}).get("voice_channel_id")
            if vc_id and self.config.get("discord", {}).get("auto_join_voice", True):
                try:
                    chan = client.get_channel(int(vc_id))
                    if not chan:
                        chan = await client.fetch_channel(int(vc_id))
                    if chan and isinstance(chan, discord.VoiceChannel):
                        await self.voice_manager.join_channel(chan)
                except Exception as e:
                    print(Fore.YELLOW + f"[!] Discord Auto-join voice warning: {e}")

        # --- Slash Commands (/today, /week, /holiday, /gold, /analysis, /join, /leave, /speak, /help) ---
        @client.tree.command(name="today", description="Today's USD Fundamental News (Low/Med/High) & US Holiday schedule")
        async def slash_today(interaction: discord.Interaction):
            await interaction.response.defer()
            min_imp = self.config["trading"].get("min_impact", "Low")
            currs = self.config["trading"].get("target_currencies", ["USD"])
            msg = await asyncio.to_thread(self.scraper.get_daily_schedule_message, None, min_imp, currs)
            embed = build_embed("📅 TODAY'S USD FUNDAMENTAL NEWS SCHEDULE", msg, color=0x3498DB)
            await interaction.followup.send(embed=embed)

        @client.tree.command(name="week", description="Full Weekly USD Fundamental Calendar (Low/Med/High)")
        async def slash_week(interaction: discord.Interaction):
            await interaction.response.defer()
            min_imp = self.config["trading"].get("min_impact", "Low")
            currs = self.config["trading"].get("target_currencies", ["USD"])
            msg = await asyncio.to_thread(self.scraper.get_weekly_schedule_message, min_imp, currs)
            embed = build_embed("📅 WEEKLY USD FUNDAMENTAL NEWS CALENDAR", msg, color=0x3498DB)
            await interaction.followup.send(embed=embed)

        @client.tree.command(name="holiday", description="US Bank Holiday & Market Early Close Times")
        async def slash_holiday(interaction: discord.Interaction):
            await interaction.response.defer()
            msg = await asyncio.to_thread(self.scraper.get_us_bank_holiday_message)
            embed = build_embed("🏦 US BANK HOLIDAY & MARKET SCHEDULE", msg, color=0xF1C40F)
            await interaction.followup.send(embed=embed)

        @client.tree.command(name="gold", description="Gold (XAUUSD) & USD upcoming fundamental dates (Low/Med/High)")
        async def slash_gold(interaction: discord.Interaction):
            await interaction.response.defer()
            min_imp = self.config["trading"].get("min_impact", "Low")
            gold_sched = await asyncio.to_thread(self.scraper.get_weekly_schedule_message, min_imp, ["USD"])
            embed = build_embed("🏆 GOLD (XAUUSD) & USD UPCOMING DATES", gold_sched, color=0xF1C40F)
            await interaction.followup.send(embed=embed)

        @client.tree.command(name="analysis", description="Generate live Daily MSNR & Orderflow Report")
        async def slash_analysis(interaction: discord.Interaction):
            await interaction.response.defer()
            sh_rep, en_rep = await asyncio.to_thread(self.orderflow_analyzer.generate_daily_reports)
            if sh_rep and en_rep:
                embed_sh = build_embed("📊 DAILY MSNR / ORDERFLOW REPORT (SINHALA)", sh_rep, color=0xF1C40F)
                embed_en = build_embed("📊 DAILY MSNR / ORDERFLOW REPORT (ENGLISH)", en_rep, color=0x3498DB)
                await interaction.followup.send(embeds=[embed_sh, embed_en])
            else:
                await interaction.followup.send("⚠️ Could not generate daily report at this moment.")

        @client.tree.command(name="join", description="Join your current Discord Voice Channel (Live Voice Trading Room)")
        async def slash_join(interaction: discord.Interaction):
            if interaction.user.voice and interaction.user.voice.channel:
                channel = interaction.user.voice.channel
                await self.voice_manager.join_channel(channel)
                await interaction.response.send_message(f"🎙️ Connected to **{channel.name}**! Live Voice Announcements are now active.")
            else:
                await interaction.response.send_message("⚠️ Please connect to a Voice Channel first before using `/join`.", ephemeral=True)

        @client.tree.command(name="leave", description="Disconnect bot from Discord Voice Channel")
        async def slash_leave(interaction: discord.Interaction):
            await self.voice_manager.leave_channel()
            await interaction.response.send_message("👋 Disconnected from Voice Channel.")

        @client.tree.command(name="speak", description="Speak custom text in the Voice Channel (Test Voice TTS)")
        @app_commands.describe(text="The message to speak", lang="Language: en (English), si (Sinhala), both (Sinhala + English)")
        async def slash_speak(interaction: discord.Interaction, text: str, lang: str = "en"):
            if not self.voice_manager.voice_client or not self.voice_manager.voice_client.is_connected():
                await interaction.response.send_message("⚠️ Bot is not in any Voice Channel. Please join a voice channel and type `/join` first.", ephemeral=True)
                return
            await interaction.response.send_message(f"🗣️ Speaking in `{lang}`: *{text}*")
            await self.voice_manager.queue_speech(text if lang in ['en', 'both'] else None, text if lang in ['si', 'both'] else None, lang_pref=lang)

        @client.tree.command(name="help", description="Show all bot commands and usage guide")
        async def slash_help(interaction: discord.Interaction):
            help_text = (
                "**🤖 GoldFlow FX Discord Bot Commands:**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "📅 `/today` or `!today` - *Today's USD Fundamental News (Low/Med/High) & Holiday Schedule*\n"
                "🗓️ `/week` or `!week` - *Full Weekly USD Fundamental Calendar*\n"
                "🏦 `/holiday` or `!holiday` - *US Bank Holiday & Market Early Close Times*\n"
                "🏆 `/gold` or `!gold` - *Gold (XAUUSD) & USD Specific Events*\n"
                "📊 `/analysis` or `!analysis` - *Instant Live MSNR & Orderflow Report*\n"
                "🎙️ `/join` or `!join` - *Connect Bot to your Voice Channel*\n"
                "🔇 `/leave` or `!leave` - *Disconnect Bot from Voice Channel*\n"
                "🗣️ `/speak [text]` - *Speak test message in Voice Channel*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "💡 *Works with both Slash Commands (`/`) and Prefix (`!`)*"
            )
            embed = build_embed("🤖 GOLDFLOW FX BOT COMMANDS", help_text, color=0x2ECC71)
            await interaction.response.send_message(embed=embed)

        # --- Prefix Commands (!today, !week, !holiday, !gold, !analysis, !join, !leave, !speak, !help) ---
        @client.command(name="today", aliases=["schedule", "news"])
        async def cmd_today(ctx):
            min_imp = self.config["trading"].get("min_impact", "Low")
            currs = self.config["trading"].get("target_currencies", ["USD"])
            msg = await asyncio.to_thread(self.scraper.get_daily_schedule_message, None, min_imp, currs)
            embed = build_embed("📅 TODAY'S USD FUNDAMENTAL NEWS SCHEDULE", msg, color=0x3498DB)
            await ctx.send(embed=embed)

        @client.command(name="week", aliases=["calendar"])
        async def cmd_week(ctx):
            min_imp = self.config["trading"].get("min_impact", "Low")
            currs = self.config["trading"].get("target_currencies", ["USD"])
            msg = await asyncio.to_thread(self.scraper.get_weekly_schedule_message, min_imp, currs)
            embed = build_embed("📅 WEEKLY USD FUNDAMENTAL NEWS CALENDAR", msg, color=0x3498DB)
            await ctx.send(embed=embed)

        @client.command(name="holiday", aliases=["holidays", "us_holiday"])
        async def cmd_holiday(ctx):
            msg = await asyncio.to_thread(self.scraper.get_us_bank_holiday_message)
            embed = build_embed("🏦 US BANK HOLIDAY & MARKET SCHEDULE", msg, color=0xF1C40F)
            await ctx.send(embed=embed)

        @client.command(name="gold", aliases=["xau"])
        async def cmd_gold(ctx):
            min_imp = self.config["trading"].get("min_impact", "Low")
            gold_sched = await asyncio.to_thread(self.scraper.get_weekly_schedule_message, min_imp, ["USD"])
            embed = build_embed("🏆 GOLD (XAUUSD) & USD UPCOMING DATES", gold_sched, color=0xF1C40F)
            await ctx.send(embed=embed)

        @client.command(name="analysis", aliases=["msnr"])
        async def cmd_analysis(ctx):
            status_msg = await ctx.send("⏳ Generating fresh Daily MSNR & Orderflow Report...")
            sh_rep, en_rep = await asyncio.to_thread(self.orderflow_analyzer.generate_daily_reports)
            if sh_rep and en_rep:
                embed_sh = build_embed("📊 DAILY MSNR / ORDERFLOW REPORT (SINHALA)", sh_rep, color=0xF1C40F)
                embed_en = build_embed("📊 DAILY MSNR / ORDERFLOW REPORT (ENGLISH)", en_rep, color=0x3498DB)
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                await ctx.send(embeds=[embed_sh, embed_en])
            else:
                await status_msg.edit(content="⚠️ Could not generate daily report at this moment.")

        @client.command(name="join")
        async def cmd_join(ctx):
            if ctx.author.voice and ctx.author.voice.channel:
                channel = ctx.author.voice.channel
                await self.voice_manager.join_channel(channel)
                await ctx.send(f"🎙️ Connected to **{channel.name}**! Live Voice Announcements active.")
            else:
                await ctx.send("⚠️ Please connect to a Voice Channel first before using `!join`.")

        @client.command(name="leave")
        async def cmd_leave(ctx):
            await self.voice_manager.leave_channel()
            await ctx.send("👋 Disconnected from Voice Channel.")

        @client.command(name="speak")
        async def cmd_speak(ctx, *, text: str = ""):
            if not text:
                await ctx.send("⚠️ Usage: `!speak <your text>`")
                return
            if not self.voice_manager.voice_client or not self.voice_manager.voice_client.is_connected():
                await ctx.send("⚠️ Bot is not in a Voice Channel. Type `!join` first.")
                return
            await ctx.send(f"🗣️ Speaking: *{text}*")
            await self.voice_manager.queue_speech(text, text, lang_pref="both")

        @client.command(name="help", aliases=["start", "commands"])
        async def cmd_help(ctx):
            help_text = (
                "**🤖 GoldFlow FX Discord Bot Commands:**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "📅 `!today` or `/today` - *Today's USD Fundamental News (Low/Med/High) & Holiday Schedule*\n"
                "🗓️ `!week` or `/week` - *Full Weekly USD Fundamental Calendar*\n"
                "🏦 `!holiday` or `/holiday` - *US Bank Holiday & Market Early Close Times*\n"
                "🏆 `!gold` or `/gold` - *Gold (XAUUSD) & USD Specific Events*\n"
                "📊 `!analysis` or `/analysis` - *Instant Live MSNR & Orderflow Report*\n"
                "🎙️ `!join` or `/join` - *Connect Bot to your Voice Channel*\n"
                "🔇 `!leave` or `/leave` - *Disconnect Bot from Voice Channel*\n"
                "🗣️ `!speak [text]` - *Speak test message in Voice Channel*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "💡 *Works with both Slash Commands (`/`) and Prefix (`!`)*"
            )
            embed = build_embed("🤖 GOLDFLOW FX BOT COMMANDS", help_text, color=0x2ECC71)
            await ctx.send(embed=embed)

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.discord_loop = loop
        try:
            loop.run_until_complete(client.start(token))
        except Exception as e:
            print(Fore.RED + f"[!] Discord Bot error: {e}")

    def _poll_telegram_once(self, poll_timeout=10, last_err_log=0):
        token = self.config.get("telegram", {}).get("bot_token")
        if not token:
            return last_err_log
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            params = {
                "offset": self.last_update_id + 1,
                "timeout": poll_timeout,
                "allowed_updates": json.dumps(["message", "channel_post", "my_chat_member", "chat_member"])
            }
            resp = requests.get(url, params=params, timeout=poll_timeout + 5)
            if resp.status_code != 200:
                now_ts = time.time()
                if now_ts - last_err_log > 60:
                    print(Fore.YELLOW + f"[!] Telegram getUpdates warning ({resp.status_code}): {resp.text[:200]}")
                    last_err_log = now_ts
                return last_err_log

            data = resp.json()
            for update in data.get("result", []):
                self.last_update_id = update["update_id"]

                # Remove chat if bot was kicked or left
                my_member = update.get("my_chat_member")
                if my_member:
                    m_chat_id = str(my_member.get("chat", {}).get("id", ""))
                    new_status = my_member.get("new_chat_member", {}).get("status", "")
                    if m_chat_id and new_status in ("left", "kicked"):
                        with self._state_lock:
                            removed = m_chat_id in self.subscribers
                            self.subscribers.discard(m_chat_id)
                        if removed:
                            self.save_subscribers()
                            print(Fore.YELLOW + f"[-] Removed Telegram chat {m_chat_id} (bot {new_status}).")
                        continue

                message = (
                    update.get("message")
                    or update.get("channel_post")
                    or update.get("edited_channel_post")
                    or my_member
                    or update.get("chat_member")
                    or {}
                )
                migrate_to = message.get("migrate_to_chat_id")
                old_chat_id = str(message.get("chat", {}).get("id", ""))
                if migrate_to and old_chat_id:
                    new_chat_id = str(migrate_to)
                    with self._state_lock:
                        self.subscribers.discard(old_chat_id)
                        self.subscribers.add(new_chat_id)
                    self.save_subscribers()
                    print(Fore.YELLOW + f"[*] Migrated Telegram group {old_chat_id} -> {new_chat_id}.")
                    continue

                chat = message.get("chat", {})
                chat_id = str(chat.get("id", ""))
                raw_text = str(message.get("text", "")).strip()
                cmd = raw_text.split()[0].lower().split("@")[0] if raw_text.startswith("/") else ""

                if chat_id:
                    is_new = False
                    with self._state_lock:
                        if chat_id not in self.subscribers:
                            self.subscribers.add(chat_id)
                            is_new = True
                    if is_new:
                        self.save_subscribers()
                        print(Fore.GREEN + f"\n[+] New Subscriber/Channel Connected: ID {chat_id} ({chat.get('title', chat.get('username', 'User'))})")

                        welcome_msg = (
                            "👋 <b>Welcome to GoldFlow Fx News Bot!</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            "🏆 You are now subscribed to receive:\n"
                            "• <b>Live USD Fundamental News (Low, Medium &amp; High Impact)</b>\n"
                            "• <b>Daily &amp; Weekly USD News Dates &amp; Schedule Reports</b>\n"
                            "• <b>US Bank Holiday &amp; Market Close Time Alerts</b>\n"
                            "• <b>USD-Impacting Breaking War &amp; Geopolitical Alerts</b>\n"
                            "• <b>Daily Gold &amp; DXY MSNR/Orderflow Reports</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            "💬 <b>Available Commands:</b>\n"
                            "• /today - Today's USD News (Low/Med/High) &amp; Holiday status\n"
                            "• /holiday - US Bank Holiday &amp; Market Early Close Times\n"
                            "• /week - Full Weekly USD Calendar Schedule\n"
                            "• /gold - Gold &amp; USD Fundamental News Events\n"
                            "• /analysis - Instant Daily MSNR &amp; Orderflow Report"
                        )
                        self.executor.submit(self.send_telegram_to_chat, chat_id, welcome_msg)

                # Handle Interactive Commands
                if not chat_id or not cmd:
                    continue
                min_imp = self.config.get("trading", {}).get("min_impact", "Low")
                currs = self.config.get("trading", {}).get("target_currencies", ["USD"])
                if cmd in ("/today", "/schedule", "/news"):
                    sched_msg = self.scraper.get_daily_schedule_message(min_impact=min_imp, currencies=currs)
                    self.executor.submit(self.send_telegram_to_chat, chat_id, sched_msg)
                elif cmd in ("/holiday", "/holidays", "/us_holiday"):
                    hol_msg = self.scraper.get_us_bank_holiday_message()
                    self.executor.submit(self.send_telegram_to_chat, chat_id, hol_msg)
                elif cmd in ("/week", "/calendar"):
                    week_msg = self.scraper.get_weekly_schedule_message(min_impact=min_imp, currencies=currs)
                    self.executor.submit(self.send_telegram_to_chat, chat_id, week_msg)
                elif cmd in ("/gold", "/xau"):
                    gold_sched = self.scraper.get_weekly_schedule_message(min_impact=min_imp, currencies=["USD"])
                    gold_msg = (
                        "🏆 <b>GOLD (XAUUSD) &amp; USD UPCOMING FUNDAMENTAL DATES:</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n" + gold_sched
                    )
                    self.executor.submit(self.send_telegram_to_chat, chat_id, gold_msg)
                elif cmd in ("/analysis", "/msnr"):
                    self.executor.submit(self.send_telegram_to_chat, chat_id, "⏳ Generating fresh Daily MSNR & Orderflow Report...")
                    self.executor.submit(self.send_daily_analysis, chat_id)
                elif cmd in ("/help", "/start", "/commands"):
                    help_msg = (
                        "🤖 <b>GoldFlow FX Bot Commands Menu:</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "📅 /today - <i>Today's USD News (Low/Med/High) &amp; Holiday Status</i>\n"
                        "🏦 /holiday - <i>US Bank Holiday &amp; Market Early Close Times</i>\n"
                        "🗓️ /week - <i>Weekly USD Calendar Schedule</i>\n"
                        "🏆 /gold - <i>Gold &amp; USD Fundamental News Events</i>\n"
                        "📊 /analysis - <i>Generate Live MSNR &amp; Orderflow Report</i>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "🎯 <i>Automated Live Signal Powered by GoldFlow Fx News Bot</i>"
                    )
                    self.executor.submit(self.send_telegram_to_chat, chat_id, help_msg)
        except Exception as e:
            now_ts = time.time()
            if now_ts - last_err_log > 60:
                print(Fore.YELLOW + f"[!] Telegram listener notice: {e}")
                last_err_log = now_ts
        return last_err_log

    def listen_for_subscribers(self):
        token = self.config.get("telegram", {}).get("bot_token")
        if not token:
            return

        last_err_log = 0
        while True:
            last_err_log = self._poll_telegram_once(poll_timeout=10, last_err_log=last_err_log)
            time.sleep(2)

    def _process_breaking_war_news(self, baseline_only=False):
        breaking_items = self.scraper.fetch_breaking_war_and_geopolitics()
        if baseline_only:
            if breaking_items:
                print(Fore.CYAN + f"[*] Geopolitical Wire initialized ({len(breaking_items)} recent items baselined; monitoring for new breaking alerts).")
            return
        # Limit to top 2 critical alerts per cycle to prevent spam
        for item in breaking_items[:2]:
            source = item.get("source", "GLOBAL WIRE")
            title = item.get("title", "")
            link = item.get("link", "")
            time_slt = item.get("timestamp", "")

            print("\n" + Fore.RED + Style.BRIGHT + "=" * 68)
            print(Fore.RED + Style.BRIGHT + f"⚡ [{source}] BREAKING GEOPOLITICAL / WAR NEWS")
            print(Fore.WHITE + f"📰 Headline: {title}")
            print(Fore.YELLOW + f"⏰ Time: {time_slt}")
            print(Fore.RED + "=" * 68 + "\n")

            safe_source = html.escape(source, quote=False)
            safe_title = html.escape(title, quote=False)
            safe_link = html.escape(link, quote=True) if link else ""
            link_text = f'\n🔗 <a href="{safe_link}">Read Full Report on {safe_source}</a>' if safe_link else ""

            news_msg = (
                f"🚨 <b>BREAKING GEOPOLITICAL &amp; WAR NEWS (USD IMPACT) [{safe_source}]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📰 <b>Headline:</b> <b>{safe_title}</b>\n"
                f"⏰ <b>Time:</b> <code>{time_slt}</code>"
                f"{link_text}"
            )
            self.broadcast(news_msg, color=0xE74C3C)

            # Live Voice Announcement (English Female Voice)
            voice_en = f"Breaking geopolitical news alert from {source}: {title}"
            self.announce_voice(voice_en)

            time.sleep(1)

    def monitor_breaking_war_news(self):
        """Monitors real-time High-Impact Breaking War & Geopolitical headlines every 10 minutes (BBC, Al Jazeera, CNN, Reuters)"""
        first_run = True
        while True:
            try:
                self._process_breaking_war_news(baseline_only=first_run)
                first_run = False
            except Exception:
                pass

            poll_interval = self.config.get("trading", {}).get("breaking_news_poll_interval_seconds", 600)
            time.sleep(poll_interval)

    @staticmethod
    def html_to_discord(html_text):
        if not html_text:
            return ""
        import re
        text = html_text
        text = re.sub(r'<a\s+href="([^"]+)">([^<]+)</a>', r'[\2](\1)', text)
        text = re.sub(r'</?(b|strong)>', '**', text)
        text = re.sub(r'</?(i|em)>', '*', text)
        text = re.sub(r'</?code>', '`', text)
        text = re.sub(r'</?u>', '__', text)
        text = re.sub(r'<[^>]+>', '', text)
        return text.strip()

    def send_discord_webhook(self, message, color=None):
        disc_conf = self.config.get("discord", {})
        if not disc_conf.get("enabled", False):
            return
        
        webhook_url = disc_conf.get("webhook_url", "").strip()
        if not webhook_url or not webhook_url.startswith("http"):
            return

        bot_name = disc_conf.get("bot_name", "GoldFlow FX News & Orderflow Bot")
        avatar_url = disc_conf.get("avatar_url", "https://cdn.discordapp.com/avatars/1554164087225716882/b9f281dece62a511617dc918c5154d13.png")

        discord_text = self.html_to_discord(message)
        
        # Determine Embed Color
        if color is None:
            if "STRONG BUY" in message or "BUY" in message or "BULLISH" in message:
                color = 0x2ECC71 # Green
            elif "STRONG SELL" in message or "SELL" in message or "BEARISH" in message or "WAR" in message:
                color = 0xE74C3C # Red
            elif "HOLIDAY" in message or "GOLD" in message:
                color = 0xF1C40F # Gold / Yellow
            else:
                color = 0x3498DB # Blue / Default

        payload = {
            "username": bot_name,
            "avatar_url": avatar_url,
            "embeds": [
                {
                    "author": {
                        "name": bot_name,
                        "icon_url": avatar_url
                    },
                    "description": discord_text[:4000],
                    "color": color,
                    "footer": {
                        "text": "🎯 Developer: Sandun Madusanka (Trader / Fundamental Trader)"
                    },
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
            ]
        }

        try:
            requests.post(webhook_url, json=payload, timeout=5)
        except Exception as e:
            print(Fore.RED + f"[!] Discord Webhook Error: {e}")

    @staticmethod
    def _split_telegram_chunks(text, max_len=3950):
        if len(text) <= max_len:
            return [text]
        chunks = []
        current = []
        current_len = 0
        for line in text.splitlines(keepends=True):
            if current_len + len(line) > max_len and current:
                chunks.append("".join(current))
                current = [line]
                current_len = len(line)
            else:
                current.append(line)
                current_len += len(line)
        if current:
            chunks.append("".join(current))
        return chunks

    def send_telegram_to_chat(self, chat_id, message):
        token = self.config.get("telegram", {}).get("bot_token")
        if not token or not chat_id:
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        all_ok = True
        for chunk in self._split_telegram_chunks(message):
            payload = {
                "chat_id": str(chat_id),
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }
            try:
                resp = requests.post(url, json=payload, timeout=8)
                if resp.status_code == 429:
                    retry_after = 2
                    try:
                        retry_after = min(10, int(resp.json().get("parameters", {}).get("retry_after", 2)))
                    except Exception:
                        pass
                    time.sleep(retry_after)
                    resp = requests.post(url, json=payload, timeout=8)

                if resp.status_code == 400 and "can't parse entities" in resp.text.lower():
                    # Fallback to plain text if any HTML entity issue occurs
                    plain_payload = {
                        "chat_id": str(chat_id),
                        "text": self.html_to_discord(chunk),
                        "disable_web_page_preview": True
                    }
                    resp = requests.post(url, json=plain_payload, timeout=8)

                if resp.status_code != 200:
                    print(Fore.RED + f"[!] Telegram send error (chat {chat_id}): HTTP {resp.status_code} - {resp.text[:200]}")
                    all_ok = False
            except Exception as e:
                print(Fore.RED + f"[!] Telegram request failed (chat {chat_id}): {e}")
                all_ok = False
        return all_ok

    def broadcast(self, message, color=None):
        """Unified broadcast to Discord Webhook and Telegram Subscribers"""
        # 1. Broadcast to Discord
        if self.config.get("discord", {}).get("enabled", False):
            self.executor.submit(self.send_discord_webhook, message, color)

        # 2. Broadcast to Telegram
        tg_conf = self.config.get("telegram", {})
        if tg_conf.get("enabled", False):
            branded_msg = message + "\n━━━━━━━━━━━━━━━━━━━━\n🎯 <i>Developer: Sandun Madusanka (Trader / Fundamental Trader)</i>"
            with self._state_lock:
                recipients = list(self.subscribers)
            for cid in recipients:
                self.executor.submit(self.send_telegram_to_chat, cid, branded_msg)

    def broadcast_telegram(self, message):
        """Legacy alias redirecting to unified broadcast"""
        self.broadcast(message)

    def send_daily_analysis(self, target_chat_id=None):
        """Generates and sends Sinhala & English Daily Orderflow/MSNR Reports to Discord & Telegram"""
        try:
            sh_rep, en_rep = self.orderflow_analyzer.generate_daily_reports()
            if not sh_rep or not en_rep:
                print(Fore.RED + "[!] Could not generate daily reports (API data missing)")
                if target_chat_id:
                    self.send_telegram_to_chat(target_chat_id, "⚠️ Could not generate daily report right now (market API unavailable).")
                return

            if target_chat_id:
                self.send_telegram_to_chat(target_chat_id, sh_rep)
                time.sleep(0.8)
                self.send_telegram_to_chat(target_chat_id, en_rep)
                return

            print(Fore.GREEN + Style.BRIGHT + f"\n[+] Broadcasting Daily MSNR/Orderflow Report to Discord & Telegram...")

            # 1. Send to Discord
            if self.config.get("discord", {}).get("enabled", False):
                self.send_discord_webhook(sh_rep, color=0xF1C40F)
                time.sleep(1.2)
                self.send_discord_webhook(en_rep, color=0x3498DB)

            # 2. Send to Telegram
            if self.config.get("telegram", {}).get("enabled", False):
                with self._state_lock:
                    target_recipients = set(self.subscribers)
                goldflow_channel = self.config.get("telegram", {}).get("goldflow_channel_id")
                primary_admin = self.config.get("telegram", {}).get("chat_id")
                if goldflow_channel:
                    target_recipients.add(str(goldflow_channel))
                if primary_admin:
                    target_recipients.add(str(primary_admin))

                def _send_both_to_chat(chat_id):
                    self.send_telegram_to_chat(chat_id, sh_rep)
                    time.sleep(0.5)
                    self.send_telegram_to_chat(chat_id, en_rep)

                for cid in target_recipients:
                    self.executor.submit(_send_both_to_chat, cid)

            print(Fore.GREEN + "[+] Daily Reports successfully delivered!")
        except Exception as e:
            print(Fore.RED + f"[!] Error in send_daily_analysis: {e}")

    def send_us_bank_holiday_alert(self):
        """Generates and broadcasts US Bank Holiday Alert with Market Close Times to Discord & Telegram"""
        try:
            hol_info = self.scraper.check_us_bank_holiday()
            if hol_info.get("is_holiday"):
                hol_msg = self.scraper.get_us_bank_holiday_message()
                print(Fore.YELLOW + Style.BRIGHT + f"\n[+] Broadcasting US Bank Holiday Alert ({hol_info['holiday_name']}) to Discord & Telegram...")
                self.broadcast(hol_msg, color=0xF1C40F)
                print(Fore.GREEN + "[+] US Bank Holiday Alert successfully delivered!")
        except Exception as e:
            print(Fore.RED + f"[!] Error in send_us_bank_holiday_alert: {e}")

    def send_daily_schedule(self):
        """Generates and broadcasts Today's USD Fundamental News Schedule to Discord & Telegram"""
        try:
            min_imp = self.config.get("trading", {}).get("min_impact", "Low")
            currs = self.config.get("trading", {}).get("target_currencies", ["USD"])
            sched_msg = self.scraper.get_daily_schedule_message(min_impact=min_imp, currencies=currs)
            print(Fore.GREEN + Style.BRIGHT + "\n[+] Broadcasting Today's USD Fundamental News Schedule to Discord & Telegram...")
            self.broadcast(sched_msg, color=0x3498DB)
            
            # Voice announcement for daily schedule (English Female Voice)
            voice_en = "Good morning traders! Today's USD fundamental economic news schedule has been published."
            self.announce_voice(voice_en)
            
            print(Fore.GREEN + "[+] Daily Schedule successfully delivered!")

            # If today is a US Bank Holiday and holiday alerts are enabled, send the dedicated Holiday Schedule Alert
            if self.config.get("trading", {}).get("enable_us_holiday_alerts", True):
                hol_info = self.scraper.check_us_bank_holiday()
                if hol_info.get("is_holiday"):
                    time.sleep(2.0)
                    self.send_us_bank_holiday_alert()
        except Exception as e:
            print(Fore.RED + f"[!] Error in send_daily_schedule: {e}")

    def _check_daily_triggers(self, now_utc, catchup=False):
        today_str = now_utc.strftime("%Y-%m-%d")
        trading_cfg = self.config.get("trading", {})

        if trading_cfg.get("enable_daily_news_schedule", True):
            sched_h = trading_cfg.get("daily_schedule_utc_hour", 0)
            sched_m = trading_cfg.get("daily_schedule_utc_minute", 0)
            sched_due = (
                (now_utc.hour > sched_h or (now_utc.hour == sched_h and now_utc.minute >= sched_m))
                if catchup else
                (now_utc.hour == sched_h and now_utc.minute >= sched_m)
            )
            if sched_due and self.last_daily_schedule_date != today_str:
                self.last_daily_schedule_date = today_str
                self.send_daily_schedule()

        if trading_cfg.get("enable_daily_orderflow_analysis", True):
            ana_h = trading_cfg.get("daily_analysis_utc_hour", 21)
            ana_m = trading_cfg.get("daily_analysis_utc_minute", 0)
            ana_due = (
                (now_utc.hour > ana_h or (now_utc.hour == ana_h and now_utc.minute >= ana_m))
                if catchup else
                (now_utc.hour == ana_h and now_utc.minute >= ana_m)
            )
            if ana_due and self.last_daily_analysis_date != today_str:
                self.last_daily_analysis_date = today_str
                self.send_daily_analysis()

    def monitor_daily_schedule(self):
        """Monitors daily schedule broadcast time (default 00:00 UTC / 05:30 SLT) and triggers morning calendar"""
        while True:
            try:
                now_utc = datetime.now(timezone.utc)
                today_str = now_utc.strftime("%Y-%m-%d")
                
                target_h = self.config.get("trading", {}).get("daily_schedule_utc_hour", 0)
                target_m = self.config.get("trading", {}).get("daily_schedule_utc_minute", 0)
                
                if now_utc.hour == target_h and now_utc.minute >= target_m and self.last_daily_schedule_date != today_str:
                    self.last_daily_schedule_date = today_str
                    self.send_daily_schedule()
            except Exception:
                pass
            time.sleep(30)

    def monitor_daily_analysis(self):
        """Monitors daily close time (UTC) and triggers daily analysis report"""
        while True:
            try:
                now_utc = datetime.now(timezone.utc)
                today_str = now_utc.strftime("%Y-%m-%d")
                
                target_h = self.config.get("trading", {}).get("daily_analysis_utc_hour", 21)
                target_m = self.config.get("trading", {}).get("daily_analysis_utc_minute", 0)
                
                # Check if current UTC hour matches and hasn't run today
                if now_utc.hour == target_h and now_utc.minute >= target_m and self.last_daily_analysis_date != today_str:
                    self.last_daily_analysis_date = today_str
                    self.send_daily_analysis()
            except Exception:
                pass
            time.sleep(30)

    def banner(self):
        os.system("cls" if os.name == "nt" else "clear")
        currs = ", ".join(self.config.get("trading", {}).get("target_currencies", ["USD"]))
        min_imp = self.config.get("trading", {}).get("min_impact", "Low")
        impact_desc = "Low, Medium & High" if str(min_imp).lower() in ("low", "all") else ("Medium & High" if str(min_imp).lower() == "medium" else "High Only")
        print(Fore.YELLOW + "=" * 68)
        print(Fore.YELLOW + Style.BRIGHT + "   ⚡ LIVE USD FUNDAMENTAL & GEOPOLITICAL/WAR NEWS BOT ⚡")
        print(Fore.CYAN + f"   [{currs} ({impact_desc}) + USD-Impacting Geopolitical & War News]")
        print(Fore.YELLOW + "=" * 68)
        print(Fore.WHITE + f"[*] System Time (UTC)   : {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
        print(Fore.WHITE + f"[*] Monitored Currencies: {currs} (Impact: {impact_desc})")
        print(Fore.WHITE + f"[*] War/Breaking News   : " + Fore.GREEN + "ACTIVE (USD-Impact Geopolitical Wire 🟢)")
        print(Fore.WHITE + f"[*] Daily Gold/DXY MSNR : " + Fore.GREEN + "ACTIVE (NY Close Live MSNR/Orderflow 🟢)")
        print(Fore.WHITE + f"[*] Daily News Schedule : " + Fore.GREEN + "ACTIVE (Morning Calendar Dates Broadcast 🟢)")
        print(Fore.WHITE + f"[*] Discord Broadcast   : {'ENABLED 🟢' if self.config.get('discord', {}).get('enabled') else 'DISABLED ⚪'}")
        print(Fore.WHITE + f"[*] Discord Bot Commands: {'ONLINE 🟢' if self.config.get('discord', {}).get('bot_token') else 'WEBHOOK ONLY ⚪ (Add bot_token for /commands)'}")
        print(Fore.WHITE + f"[*] Discord Live Voice  : {'ENABLED 🎙️🟢' if self.config.get('discord', {}).get('voice_enabled') else 'DISABLED ⚪'}")
        tg_enabled = self.config.get('telegram', {}).get('enabled')
        with self._state_lock:
            sub_count = len(self.subscribers)
        print(Fore.WHITE + f"[*] Telegram Broadcast  : {'ENABLED 🟢' if tg_enabled else 'DISABLED ⚪'} ({sub_count} target chats)")
        print(Fore.YELLOW + "-" * 68 + "\n")

    def seed_existing_events(self):
        """Marks already-released events from earlier this week as seen so restarts do not spam old alerts."""
        try:
            now_utc = datetime.now(timezone.utc)
            min_impact = self.config["trading"].get("min_impact", "Low")
            currencies = self.config["trading"].get("target_currencies", ["USD"])
            events = self.scraper.get_upcoming_events(min_impact=min_impact, currencies=currencies)
            pre_mins = self.config["trading"].get("pre_news_alert_minutes", [15, 5])
            seeded_rel = 0
            for ev in events:
                ev_time = ev["datetime_utc"]
                mins_diff = (ev_time - now_utc).total_seconds() / 60.0
                title = ev.get("title", "")
                country = ev.get("country", "")
                actual = ev.get("actual", "")
                event_id = f"{country}_{title}_{ev_time.isoformat()}"
                if actual != "":
                    self.released_events.add(event_id)
                    seeded_rel += 1
                for pre_m in pre_mins:
                    if mins_diff <= pre_m - 3.0:
                        self.alerted_events.add(f"{event_id}_PRE_{pre_m}")
            if seeded_rel:
                print(Fore.CYAN + f"[*] Baselined {seeded_rel} already-released weekly events (no startup spam).")
        except Exception as e:
            print(Fore.YELLOW + f"[!] Startup baseline notice: {e}")

    def _process_calendar_events(self, events, now_utc, wide_window=False):
        table_data = []
        fast_poll_needed = False

        for ev in events:
            ev_time = ev["datetime_utc"]
            diff = (ev_time - now_utc).total_seconds()
            mins_diff = diff / 60.0
            title = ev.get("title", "")
            country = ev.get("country", "")
            impact = ev.get("impact", "")
            forecast = ev.get("forecast", "-")
            previous = ev.get("previous", "-")
            actual = ev.get("actual", "")
            event_id = f"{country}_{title}_{ev_time.isoformat()}"

            if actual != "":
                status_str = Fore.GREEN + f"RELEASED ({actual})"
            elif mins_diff < 0 and mins_diff > -10:
                status_str = Fore.RED + Style.BRIGHT + "RELEASING NOW ⚡"
                fast_poll_needed = True
            elif mins_diff <= 15:
                status_str = Fore.YELLOW + f"IN {int(mins_diff)} MINS ⚠️"
                if mins_diff <= 2:
                    fast_poll_needed = True
            else:
                hours = int(mins_diff // 60)
                rem_m = int(mins_diff % 60)
                status_str = Fore.WHITE + f"in {hours}h {rem_m}m"

            time_slt_table = ev.get("datetime_slt", ev_time).strftime("%a %I:%M%p SLT")
            table_data.append([country, impact, title[:26], time_slt_table, forecast, previous, status_str])

            safe_country = html.escape(str(country), quote=False)
            safe_title = html.escape(str(title), quote=False)
            safe_forecast = html.escape(str(forecast), quote=False)
            safe_previous = html.escape(str(previous), quote=False)
            safe_actual = html.escape(str(actual), quote=False)

            impact_badge = self.scraper._impact_badge(impact)
            impact_label = str(impact or "Fundamental").upper()

            # 1. Pre-News Warning Alert for USD (Text + Voice)
            for pre_m in self.config["trading"].get("pre_news_alert_minutes", [15, 5]):
                pre_key = f"{event_id}_PRE_{pre_m}"
                in_window = (0 <= mins_diff <= pre_m) if wide_window else (0 <= mins_diff <= pre_m and mins_diff > pre_m - 3.0)
                if in_window and pre_key not in self.alerted_events:
                    self.alerted_events.add(pre_key)
                    date_str = ev.get("datetime_slt", ev_time).strftime("%A, %d %b %Y")
                    time_slt_str = ev.get("datetime_slt", ev_time).strftime("%I:%M %p SLT")
                    time_utc_str = ev_time.strftime("%H:%M UTC")

                    msg = (
                        f"⚠️ <b>UPCOMING {impact_label}-IMPACT NEWS ({safe_country})</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"⚡ <b>Impact:</b> {impact_badge}\n"
                        f"📌 <b>Event:</b> {safe_title} ({safe_country})\n"
                        f"🗓️ <b>Date:</b> <b>{date_str}</b>\n"
                        f"⏰ <b>Release Time:</b> <b>{time_slt_str}</b> <i>({time_utc_str})</i> [in {max(1, int(round(mins_diff)))}m]\n"
                        f"📊 <b>Forecast:</b> <code>{safe_forecast}</code> | <b>Previous:</b> <code>{safe_previous}</code>"
                    )
                    print(Fore.MAGENTA + Style.BRIGHT + f"\n[!] Broadcasted Pre-News Alert for {country} [{impact}] ({pre_m}m before {title})")
                    pre_color = 0xE74C3C if impact_label == "HIGH" else (0xE67E22 if impact_label == "MEDIUM" else 0xF1C40F)
                    self.broadcast(msg, color=pre_color)

                    fc_phrase = f" Forecast is {forecast}." if forecast and forecast != "-" else ""
                    voice_en = f"Attention traders! {impact} impact {country} news: {title}, releasing in {pre_m} minutes.{fc_phrase}"
                    self.announce_voice(voice_en)

            # 2. News Release Instant Result Trigger for USD (Text + Voice)
            if actual != "" and event_id not in self.released_events:
                self.released_events.add(event_id)
                analysis = self.scraper.analyze_currency_impact(title, country, actual, forecast, previous)
                
                print("\n" + "=" * 68)
                print(Fore.YELLOW + Style.BRIGHT + f"⚡ {country} [{impact_label}] ECONOMIC NEWS RELEASED: {title}")
                print(f"📊 Actual: {actual} | Forecast: {forecast} | Previous: {previous}")
                print(Fore.CYAN + f"📈 Deviation : {analysis['deviation']}")
                print(Fore.WHITE + f"💵 USD Impact: {analysis['usd_bias']}")
                print(Fore.YELLOW + f"🏆 Gold Bias : {analysis['gold_bias']}")
                print("=" * 68 + "\n")

                safe_dev = html.escape(str(analysis['deviation']), quote=False)
                safe_usd_bias = html.escape(str(analysis['usd_bias']), quote=False)
                safe_gold_bias = html.escape(str(analysis['gold_bias']), quote=False)
                news_result_msg = (
                    f"⚡ <b>ECONOMIC NEWS RELEASE: {safe_title} ({safe_country})</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"⚡ <b>Impact:</b> {impact_badge}\n"
                    f"📊 <b>Actual:</b> <code>{safe_actual}</code>\n"
                    f"🎯 <b>Forecast:</b> <code>{safe_forecast}</code> (Prev: <code>{safe_previous}</code>)\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"📈 <b>Deviation:</b> <b>{safe_dev}</b>\n"
                    f"💵 <b>USD Impact:</b> <b>{safe_usd_bias}</b>\n"
                    f"🏆 <b>Gold (XAUUSD):</b> <b>{safe_gold_bias}</b>"
                )
                release_color = (
                    0x2ECC71 if "BUY BIAS" in analysis["gold_bias"]
                    else (0xE74C3C if "SELL BIAS" in analysis["gold_bias"] else 0x3498DB)
                )
                self.broadcast(news_result_msg, color=release_color)

                if "USD STRONG" in analysis["usd_bias"]:
                    bias_voice = "USD is Strong, Gold bias is Sell."
                elif "USD WEAK" in analysis["usd_bias"]:
                    bias_voice = "USD is Weak, Gold bias is Buy."
                else:
                    bias_voice = "USD and Gold impact is Neutral."
                voice_en = f"{impact} impact {country} economic news released: {title}. Actual is {actual}, Forecast was {forecast}. {bias_voice}"
                self.announce_voice(voice_en)

        return table_data, fast_poll_needed

    def run_once(self):
        """Runs one complete check cycle for GitHub Actions / cron jobs, persisting deduplication state."""
        now_utc = datetime.now(timezone.utc)
        print(Fore.CYAN + f"[*] Running GoldFlow FX single check cycle at {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}")

        if not self._has_saved_state:
            print(Fore.CYAN + "[*] First CI run detected: baselining existing weekly events & breaking news.")
            self.seed_existing_events()
            if self.config.get("trading", {}).get("enable_breaking_war_news", True):
                self._process_breaking_war_news(baseline_only=True)

        if self.config.get("telegram", {}).get("enabled", False):
            self._poll_telegram_once(poll_timeout=1)

        min_impact = self.config["trading"].get("min_impact", "Low")
        currencies = self.config["trading"].get("target_currencies", ["USD"])
        events = self.scraper.get_upcoming_events(
            min_impact=min_impact,
            currencies=currencies,
            force_refresh=True
        )
        table_data, _ = self._process_calendar_events(events, now_utc, wide_window=True)
        print(Fore.WHITE + f"[*] Checked {len(events)} USD calendar events ({len(table_data)} rendered).")

        if self._has_saved_state and self.config.get("trading", {}).get("enable_breaking_war_news", True):
            self._process_breaking_war_news(baseline_only=False)

        self._check_daily_triggers(now_utc, catchup=True)

        self.executor.shutdown(wait=True)
        self.save_state()
        print(Fore.GREEN + "[+] Check cycle completed and state saved.")

    def run(self):
        self.banner()
        self.seed_existing_events()
        print(Fore.YELLOW + "[*] Monitoring USD Fundamental News (Low/Med/High) & USD-Impacting War News...\n")

        while True:
            try:
                now_utc = datetime.now(timezone.utc)
                min_impact = self.config["trading"].get("min_impact", "Low")
                currencies = self.config["trading"].get("target_currencies", ["USD"])
                
                events = self.scraper.get_upcoming_events(
                    min_impact=min_impact,
                    currencies=currencies,
                    force_refresh=self._force_next_fetch
                )

                table_data, fast_poll_needed = self._process_calendar_events(events, now_utc, wide_window=False)

                # Render Table
                self.banner()
                if table_data:
                    headers = ["Currency", "Impact", "News Event", "Time (SLT)", "Forecast", "Previous", "Countdown"]
                    print(tabulate(table_data[:8], headers=headers, tablefmt="fancy_grid"))
                else:
                    print(Fore.GREEN + "[*] All filtered USD events for this week have completed.")
                    print(Fore.YELLOW + "[*] Live USD-Impacting War / Geopolitical Wire monitoring is active in background 🟢")

                self._force_next_fetch = fast_poll_needed
                if fast_poll_needed:
                    poll_sec = self.config["trading"].get("news_release_fast_poll_seconds", 4)
                    print(Fore.RED + Style.BRIGHT + f"\n⚡ NEWS WINDOW ACTIVE! Fast Polling every {poll_sec}s for instant result...")
                    time.sleep(poll_sec)
                else:
                    poll_sec = self.config["trading"].get("auto_poll_interval_seconds", 25)
                    print(Fore.WHITE + f"\n[*] Monitoring USD Fundamental News & USD-Impacting War News...")
                    time.sleep(poll_sec)

            except KeyboardInterrupt:
                print(Fore.YELLOW + "\n[!] Bot stopped by user. Goodbye!")
                break
            except Exception as e:
                print(Fore.RED + f"[!] Error in main loop: {e}")
                time.sleep(5)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="GoldFlow FX News & Orderflow Bot")
    parser.add_argument("--once", action="store_true", help="Run a single check cycle (for GitHub Actions / cron) and exit")
    args = parser.parse_args()

    once_mode = args.once or os.environ.get("BOT_RUN_ONCE", "").strip().lower() in ("1", "true", "yes")
    bot = AllCurrencyAndGoldNewsBot(ci_mode=once_mode)
    if once_mode:
        bot.run_once()
    else:
        bot.run()
