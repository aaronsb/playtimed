# playtimed

Screen time daemon with personality. Monitors gaming, enforces limits, communicates with humor.

Built for a dad who needs to help his son develop better computer habits - with transparency, humor, and an optional Clippy frontend.

## Quick Start

```bash
# Install from the AUR (or the [aaronsb] repo)
yay -S playtimed

# Add a user to monitor; they start on the school preset
sudo playtimed user add anders

# Adjust their schedule in a text editor
sudo playtimed windows edit anders

# Start the daemon
sudo systemctl enable --now playtimed

# Check status (user can run this)
playtimed status
```

## Schedules

A schedule is a set of windows that tile the week. Each window is `open` or `restricted`, and an open window can carry its own budget of gaming minutes:

```
mon-fri 0-16  restricted discord=5
mon-fri 16-20 open:120
mon-fri 20-22 open
mon-fri 22-24 restricted discord=5
```

`playtimed windows edit` opens this in your editor. [docs/schedule.md](docs/schedule.md) covers the syntax, presets, allowances, and export and import.

## Notifications

![Outside gaming hours notification](docs/media/notification-outside-hours.png)

## Features

- **Process monitoring** with CPU-based activity detection (idle launchers don't count)
- **Window schedules** - hours of the week split into open and restricted windows, each open window with an optional budget of its own
- **Allowances** - a restricted window can grant a few minutes per hour to named apps and sites, such as Discord
- **Browser domain tracking** - monitors Chrome and Firefox via window titles and session files
- **Browser policy generation** - writes Chrome and Firefox managed policy from the domains in the database, so a disallowed site is blocked at navigation time
- **SQLite storage** for patterns, limits, and metrics
- **KDE notifications** with personality messages
- **Termination audit** - tracks every enforcement action
- **Automatic retention** - events purge after 30 days, summaries kept forever
- **CLI** for status, schedules, pattern management, user limits

## How It Works

1. Daemon polls for gaming processes (Minecraft, Steam games, Proton)
2. Only counts time when CPU usage exceeds threshold (actually playing, not idle)
3. Sends friendly warnings at 30, 15 and 5 minutes left in a window's budget
4. Closes games when the budget runs out or a restricted window starts
5. Closes relaunch attempts

## CLI Reference

```bash
playtimed status [user]                          # Check remaining time
playtimed windows show [user]                    # View windows
playtimed windows edit <user>                    # Edit windows in $EDITOR
playtimed windows set <user> '<spec>'            # Replace windows from a spec
playtimed windows preset <user> school           # Apply a preset
playtimed schedule export [user]                 # JSON export
playtimed schedule import <file>                 # JSON import
playtimed audit [user]                           # Termination history
playtimed user add <name> [--windows '<spec>']   # Add monitored user
playtimed user list                              # Users and their current window
playtimed patterns allowance <id> <name>         # Attach a pattern to an allowance
playtimed patterns list                          # Show detection patterns
playtimed patterns add <regex> <name> <category> # Add pattern
playtimed discover list                          # Show discovered processes
playtimed discover disallow <id>                 # Block a process or domain
playtimed mode [normal|passthrough|strict]       # View or set enforcement mode
playtimed browser-policy [--sync]                # Show or write browser managed policy
playtimed maintenance                            # Cleanup old data
```

## Files

```
/etc/playtimed/                          # Config
/var/lib/playtimed/                      # SQLite database
/etc/opt/chrome/policies/managed/        # Generated Chrome policy (playtimed.json)
/etc/firefox/policies/                   # Generated Firefox policy (policies.json)
```

Installing from source with `scripts/install.sh` puts an isolated venv at
`/opt/playtimed/` instead; the AUR package installs into the system prefix.

## License

MIT
