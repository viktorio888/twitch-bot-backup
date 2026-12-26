# Twitch AI Context Chat Bot

An autonomous, multi-account AI chat assistant for Twitch powered by Groq LLMs (`qwen/qwen3.8-27b`, `openai/gpt-oss-120b`). Designed to participate naturally in live stream chats with distinct personas, persistent channel memory, inter-process coordination, and per-account SOCKS5 proxy isolation.

## Key Features

- **Multi-Account Persona System:** Runs multiple isolated Twitch accounts concurrently (`multi_runner.py`), each with a unique personality role (e.g., *joker*, *analyst*, *skeptic*), custom typing speed delays, and distinct Twitch emote palettes.
- **Per-Account SOCKS5 Proxy Support:** Routes each bot process through its own dedicated SOCKS5 proxy (configured via `accounts.json`) with automatic health checks and seamless fallback to the host IP.
- **Groq API Key Pool & Model Fallback:** Automatically rotates across multiple Groq API keys (`groq_api_keys`) and falls back through prioritized models upon rate limits (`429`), recovering to the primary model once quotas reset.
- **Inter-Process Relay & Anti-Looping:** Uses file-locked state synchronization (`/tmp/twitch_group_sync.json`) to coordinate turn-taking, enforce natural cooldowns, prevent bots from replying to or echoing one another, and automatically reassign the leader role if an account is banned or restricted.
- **Persistent Multi-Channel Memory:** Automatically learns channel-specific slang (with time decay), active regulars, viewer personality notes, stream lore/facts, and high-engagement reply examples stored per channel under `channels/<channel_name>/`.
- **Smart Stream & Chat Monitoring:** Quietly monitors stream online/offline status via a single elected leader process without log spam, validates follower-only/sub-only/verified chat restrictions per account token, and suspends activity automatically when a channel goes offline.

## Project Structure

```text
twitch-chatter/
├── bot.py              # Core TwitchIO bot client, prompt builder, memory & relay logic
├── multi_runner.py     # Process supervisor launching isolated bot workers per account
├── services.py         # Groq API pool rotation, Twitch Helix API helpers, memory I/O
├── proxy_manager.py    # Proxy resolution and health check utilities
├── config.py           # Timing constants, regex filters, and environment configuration
├── add_fact.py         # CLI helper to add permanent manual lore facts per channel
├── requirements.txt    # Python dependencies
├── accounts.json       # (Ignored in Git) Bot credentials, roles, and SOCKS5 proxies
├── secrets.json        # (Ignored in Git) Twitch App credentials and Groq API keys
└── channels/           # Per-channel persistent memory and bot style profiles
```

## Installation

1. **Clone the repository and set up a virtual environment:**
   ```bash
   git clone https://github.com
   cd twitch-bot-backup
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   pip install aiohttp-socks python-socks
   ```

2. **Configure `secrets.json`:**
   ```json
   {
     "twitch_client_id": "YOUR_TWITCH_APP_CLIENT_ID",
     "twitch_client_secret": "YOUR_TWITCH_APP_CLIENT_SECRET",
     "groq_api_keys": [
       "gsk_YOUR_PRIMARY_GROQ_KEY",
       "gsk_YOUR_SECONDARY_GROQ_KEY"
     ]
   }
   ```

3. **Configure `accounts.json`:**
   ```json
   [
     {
       "nick": "bot_account_1",
       "access_token": "oauth:YOUR_TOKEN_1",
       "refresh_token": "YOUR_REFRESH_TOKEN_1",
       "role": "joker"
     },
     {
       "nick": "bot_account_2",
       "access_token": "oauth:YOUR_TOKEN_2",
       "refresh_token": "YOUR_REFRESH_TOKEN_2",
       "role": "analyst",
       "proxy": "socks5://user:pass@ip:port"
     }
   ]
   ```

## Usage

- **Run manually:**
  ```bash
  ./venv/bin/python multi_runner.py
  ```

- **Run as a 24/7 systemd service:**
  ```bash
  sudo systemctl enable --now twitchbot
  sudo journalctl -u twitchbot -f
  ```

## Security Notice

Ensure `secrets.json`, `tokens.json`, and `accounts.json` are listed in `.gitignore` before pushing changes so API keys, OAuth tokens, and proxy credentials remain private.
