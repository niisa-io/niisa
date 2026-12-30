# Niisa Control: the server's own page

The Explorer is served by the niisa server, so it is gone exactly when the server is stopped, stuck or starting. **Niisa Control** is a small page that is always there: `niisa control` serves it on 127.0.0.1:8764 (with the Explorer's token; the link is in `~/.local/niisa/control.url`). It loads no models, so it starts at once.

- **Status:** running, stopped or starting; since when, which binary (and whether a newer build is installed), the models served and those that are not, the call running now and for how long, calls waiting, agents connected, CPU and memory.
- **Access control:** on (with the server admins) or off. When it is off, **Turn on** makes you server admin, as `niisa access on`; add the others in the Explorer's Access tab or with `niisa principal` and `niisa grant`.
- **Start, Stop, Restart, Force stop.** Stop waits for the call in progress. Force stop kills the server at once: committed work and open sandboxes are safe (they come back at the next start); the running call is lost.
- **Logs:** the server's events (filtered by level and text, calls and connections optional), its start-up output, the Desktop launcher's log and the page's own, live.
- **Start-up options**, kept in `~/.local/niisa/control.json`: the models folder, the Explorer's port, the page's port, the log level, automatic restart, safe mode, only and skip, and other serve options. The page edits them; Restart applies them.
- **It owns the server.** It starts it in a session of its own, and again if it stops without being asked to (at most three times in ten minutes; then it says so and leaves it). Once it is installed, the Claude Desktop launcher only starts the server when it is not running (`niisa control start`), and no longer replaces it when a newer build is installed: the page says so, and you restart when it suits you.

## Theme

The **Theme** choice in the header's menu (⋮, top right, with the Locale, Docs and this build's version) sets the colour theme of this page and of Niisa Explorer: Green (the default), Blue, Purple, Orange, Monochrome or Dark (dark greys with green accents). It is kept in `~/.local/niisa/theme`, applies at once, and an open Explorer window follows it (see [the Explorer](ui.md)).

## Locale

The **Locale** choice in the header sets how Niisa Explorer shows numbers and dates for everyone who has not chosen their own there (each person's choice is kept in their browser). Until it is set, it follows this computer's locale, or English (United States) when that one is not on the list; *None* shows every value exactly as stored, with no format. *This computer's* goes back to following the computer. It is kept in `~/.local/niisa/locale` next to the theme (`NIISA_LOCALE_FILE` moves it). Agents choose a locale per call, so this changes nothing they read.

## Commands

| Command | Does |
|---|---|
| `niisa control` (or `niisa control serve`) | Run the page on 127.0.0.1:8764, and start the server if it is not running |
| `niisa control start` | Start the server with the saved options and return (what the Claude Desktop launcher runs) |
| `niisa control install` | Start the page at login, and now (macOS: a LaunchAgent, `~/Library/LaunchAgents/io.niisa.control.plist`) |
| `niisa control uninstall` | Stop starting it at login |
| `niisa control config` | Print the saved options and the `niisa serve` options they give |

Without the page, `niisa start`, `niisa stop`, `niisa restart` and `niisa status` do the same from a terminal ([running.md](running.md)).

## Security

The page listens on 127.0.0.1 only and needs the same token as the Explorer, in its link (`~/.local/niisa/control.url`). It acts as server admin. On a remote machine, reach it through an SSH tunnel.
