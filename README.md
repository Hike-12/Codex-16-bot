# Discord Intro Theme Bot

The bot plays a member's assigned intro when they join or move into a regular voice channel. Automatic playback starts enabled, with a seven-day cooldown per Discord user and 50% volume. The toggle, volume, mappings, and cooldowns apply across every server where this bot instance is installed. Settings and UTC playback timestamps are saved in `data/state.json`.

## Run locally

1. Create an app in the [Discord Developer Portal](https://discord.com/developers/applications) and obtain its bot token. Under **Installation → Guild Install**, add the `bot` and `applications.commands` scopes and select **View Channel**, **Connect**, and **Speak**. Open the install link, choose **Add to Server**, and verify that the bot appears in the server's member list. The bot uses the standard guild and voice-state intents.
2. Set `DISCORD_TOKEN` in `.env`. Use `.env.example` as a template if you don't have an existing `.env`. To register commands immediately in one server, enable Discord's Developer Mode, copy the server ID, and set it as `GUILD_ID`.
3. With Python 3.11 or newer, create the virtual environment, install dependencies, and start the bot.

   **Windows (PowerShell)**

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe bot.py
   ```

   **Linux or macOS**

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python bot.py
   ```

4. Run `/config sound` with an MP3, WAV, or M4A attachment, or place the file in `sounds/` and pass its filename. Test with `/play` while you or the selected member is in voice.

The bot syncs commands at startup and logs the result. With `GUILD_ID` set, it syncs to that server. With the variable blank, it syncs globally and Discord may take longer to show the commands. If command definitions change, restart to sync the updated definitions.

`imageio-ffmpeg` supplies the executable through its platform wheel on supported systems. The bot gives Discord.py that executable path and streams Opus in small chunks, so supported installs need neither system-wide FFmpeg nor a separate system Opus library.

## Slash commands

Commands work in a server and require a server administrator or the Discord application owner. Replies are private.

| Command | What it does |
| --- | --- |
| `/toggle` | Flip automatic playback on or off for the bot. |
| `/play [user] [reset_cooldown]` | Play the selected member's intro, or your own when omitted. The bot uses the member's current voice channel first and falls back to yours. Manual plays bypass automatic settings and preserve the timer by default. Set `reset_cooldown` to true to restart the timer after playback. |
| `/countdown` | List all configured users, their files, and their remaining cooldowns. Partial minutes round up. |
| `/config cooldown days` | Set the global cooldown in whole days. Use zero for immediate eligibility. |
| `/config clear-cooldown member` | Clear one member's timer so their intro is ready on their next eligible voice join. |
| `/config sound member [filename] [attachment]` | Provide one existing filename or upload. Reassigning a clip preserves the countdown and enabled state. |
| `/config volume level` | Set the global volume between 0.1 and 1.0. |
| `/config user member enabled` | Enable or disable automatic playback for that member. |
| `/status` | Show the automatic playback toggle, cooldown, volume, and Discord gateway latency. |

## Deploy on HYEHOST

1. Create a HYEHOST Bot Hosting service with a Python runtime (3.11 or newer). Upload the project or use Git deployment. Add any local clips you want to bring over to the service's `sounds/` directory.
2. Set `DISCORD_TOKEN` and optionally `GUILD_ID` in the service's environment-variable settings. Install dependencies from `requirements.txt` with `python -m pip install -r requirements.txt` and set the startup command to `python bot.py`.
3. Keep `data/` and `sounds/` writable and persistent across restarts and deployments. Run one bot process per state directory.
4. Start the service and check its logs for the command sync result. Run `/status` and test `/play` in a voice channel. Discord voice requires outbound UDP from the container in addition to the bot's HTTPS and WebSocket connections.

See the [HYEHOST Python bot hosting guide](https://hyehost.org/blog/host-discord-bot-24-7-node-python-vps) for the managed hosting workflow.
