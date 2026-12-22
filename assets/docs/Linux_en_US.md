# Local client on Linux

On Linux, the assistant runs the PC version of Honkai: Star Rail through a third-party launcher you already have, then takes screenshots and sends keyboard and mouse input over X11. It does not read or write the game process, and it does not download, update or configure the game or Wine. The launcher still does that.

## Requirements

- **Launcher**: [the-honkers-railway-launcher](https://github.com/an-anime-team/the-honkers-railway-launcher) is used by default. Install the game in the launcher, start it manually and log in once first.
- **gamescope**: gives the game a fixed 1920×1080 picture and its own keyboard and mouse, so you can keep using the computer while tasks run.
- **xclip** (optional): writes redemption codes to the game's clipboard.
- **The in-game text language must be Simplified Chinese.** Turn off overlays such as MangoHud.

On Arch Linux, `sudo pacman -S gamescope xclip` installs the last two. The assistant currently has to be run from source on Linux; see the [project README](/README_EN.md).

## 本地客户端

1. Open Settings → Run mode and choose the local client.
2. For another launcher, enter a command that starts the game directly in "Launch command". When empty, the-honkers-railway-launcher is used, the same as running `the-honkers-railway-launcher --run-game`.
3. Choose the "Game window" you want:

| Option | Effect |
| --- | --- |
| Run in a gamescope window | Default. The game is shown in a normal window that other windows may cover |
| Run without a window | The game is not shown and runs entirely in the background. Check that the game starts correctly in a window first |
| Do not use gamescope | The game is shown directly on the desktop, must stay in the foreground during tasks and must be 1920×1080 |

You can also edit the configuration file:

```yaml
control_backend: local
linux_launch_command: ""
linux_gamescope_mode: window
```

Launcher updates and prompts appear in the gamescope window. Deal with them, then run the task again. Launcher output is saved as `linux_game.log` in the log folder.

### When the launcher does not start the game by itself

With `--run-game`, the launcher starts the game directly only if nothing needs your attention. It stays on its own window when the game has an update or a pre-download, or when its compatibility patch has not been verified for your game version. The assistant reports this in the log and keeps waiting, so you can click Launch in the launcher window.

`the-honkers-railway-launcher --just-run-game` skips this for pre-downloads and unverified patches. During a pre-download it also skips the check even if the patch is marked broken or unsafe. A patch that does not suit the game version may get your account banned, so only use it as the launch command if you accept that risk.

## Limitations

- **Supported**: Trailblaze Power, Daily Training, rewards, Echo of War, Divergent Universe, Currency Wars, Memory of Chaos, Pure Fiction, Apocalyptic Shadow and redemption codes.
- **Not supported yet**: field farming, Simulated Universe, Unknowable Domain, the kitchen event, touch mode, auto dialogue, account rotation, and updating the game through the official launcher.
- **Lowering graphics, changing the resolution, and presetting auto battle and double speed** rely on the Windows registry and have no effect on Linux. Auto battle detection during combat still works.

## Troubleshooting

| Message | What to do |
| --- | --- |
| No launcher was found | Install the-honkers-railway-launcher, or enter another launcher's command in "Launch command" |
| Screenshots are black | The game is using gamescope's Vulkan layer. Close the game and let the assistant start it, or set `ENABLE_GAMESCOPE_WSI=0` for the game in the launcher |
| The desktop did not bring the game to the front | Only happens without gamescope. Click the game window, or switch to gamescope |
| Recognition fails or clicks land in the wrong place | Check that the game is in Simplified Chinese, has no overlays and is 16:9 |
