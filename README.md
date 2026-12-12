# GoldFlow FX — Live Economic News, Geopolitical & Orderflow Bot

Live monitoring bot for Forex Factory / TradingView High-Impact Economic News, Geopolitical/War Breaking Alerts, US Bank Holidays, and Daily Gold (XAUUSD) & DXY Orderflow/MSNR reports.

## Files
* `news_bot.py`: Main Live Monitoring Engine (Telegram, Discord, Voice TTS, Terminal Dashboard).
* `news_scraper.py`: TradingView & ForexFactory Calendar Scraper, US Bank Holiday Checker, and Geopolitical RSS Wire.
* `orderflow_analyzer.py`: Gold & DXY Daily MSNR / Orderflow Report Generator (Sinhala & English).
* `voice_engine.py`: Discord Live Voice TTS Engine (`edge-tts` + `gTTS` fallback).
* `post_news.py`: Interactive Custom Discord News & Chart Screenshot Poster.
* `config.json`: Telegram, Discord, and Trading configuration.
* `subscribers.json`: Saved Telegram subscriber/channel IDs.
* `run_bot.bat`: Double-click launcher for Windows.

## How to Run
Double-click `run_bot.bat` or run in terminal:
```bash
python news_bot.py
```

## Telegram Setup
1. Open `config.json` and ensure `"telegram": { "enabled": true, ... }`.
2. Set your `bot_token`, `chat_id`, and `goldflow_channel_id`.
3. Open your bot in Telegram and click **Start** (`/start`) so it can message your personal `chat_id`.
4. Add your bot as an **Administrator** (with **Post Messages** permission) in any target Telegram Channel.
5. Keep your tokens private; never commit `config.json` with live tokens to a public repository.
