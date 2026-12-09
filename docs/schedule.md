# Schedules

A user's schedule is a set of **windows**. Each window covers a range of hours on a set of days and carries a mode: `open` or `restricted`. An open window may carry a budget, the minutes of gaming allowed inside that window each day. A restricted window may grant allowances, a few minutes per clock hour for named apps such as Discord.

The windows tile the week. Every hour of every day falls in exactly one window, and an hour you leave out becomes restricted.

## What each mode enforces

| Window | What runs |
|---|---|
| `restricted` | No games: one already running when the window starts gets a warning and closes after the grace period. An app playtimed doesn't know that uses noticeable CPU (25% by default) gets the same treatment, while a light one keeps running. Browsers reach only allowed sites. Patterns carrying a granted allowance run for that many minutes per hour |
| `open` | Anything. Gaming time counts against the budget if the window has one |
| `open:120` | Anything, with 120 minutes of gaming inside this window each day. Games close when it runs out |
| `open:120/all` | Anything, with 120 minutes of all tracked activity inside this window each day |

The budget belongs to its window. A 60-minute afternoon window and an uncapped evening window are independent: what is left of the afternoon does not follow into the evening.

## View

```
$ playtimed windows show anders
🗓  Windows for anders
  mon, tue, wed, thu, fri
    12am-4pm     restricted, discord 5 min/hr
    4pm-8pm      open, 120 min gaming
    8pm-10pm     open, uncapped  ← now
    10pm-12am    restricted, discord 5 min/hr
  sat, sun
    12am-1pm     restricted
    1pm-11pm     open, 360 min gaming
    11pm-12am    restricted

  spec: sat-sun 0-13 restricted; sat-sun 13-23 open:360; ...
```

`playtimed windows` and `playtimed schedule` on their own show everyone. `playtimed status` shows the current window and what is left of its budget.

## The spec

Every command that sets windows takes the same text, one clause per window:

```
<days> <start>-<end> <mode>[:<budget>][/all] [<name>=<minutes>...]
```

| Part | Values |
|---|---|
| days | `mon-fri`, `sat,sun`, `wed`, `mon,wed-fri`, `all` |
| hours | 24-hour clock, 0 to 24, end exclusive: `22-24` runs to midnight |
| mode | `open` or `restricted` |
| budget | minutes, on an open window only |
| `/all` | the budget counts all tracked activity, not only gaming |
| `name=N` | on a restricted window, an allowance of N minutes per clock hour (1 to 60) |

Separate clauses with `;` on the command line, or put one per line in the editor. A spec whose windows overlap is refused, and nothing changes.

## Edit in a text editor

```bash
sudo playtimed windows edit anders
```

This opens the windows one per line in `$VISUAL` or `$EDITOR`. Without either it opens nano, vim or vi, whichever is installed first. The top of the file repeats the syntax above as comments.

- Save and quit to apply. The daemon picks the change up on its next poll.
- If the edit doesn't parse, the editor reopens with the reason at the top. Fix it, or quit without saving to give up.
- Quit without saving, or delete every window, to cancel.

`playtimed schedule edit` and `playtimed user edit` open the same editor.

## Set from the command line

```bash
sudo playtimed windows set anders \
  'mon-fri 0-16 restricted discord=5; mon-fri 16-20 open:120; mon-fri 20-22 open;
   mon-fri 22-24 restricted discord=5; sat-sun 0-13 restricted; sat-sun 13-23 open:360'
```

The whole set is replaced in one step. The hours `sat-sun 23-24` are left out, so they become restricted.

To change one day, split it out of its range. This opens Tuesday until midnight and leaves the other weekdays alone:

```
mon,wed-fri 22-24 restricted discord=5; tue 22-24 open
```

## Presets

```bash
sudo playtimed windows preset anders school
```

`school` restricts weekdays until 3pm, opens 3–6pm with 60 minutes of gaming, opens 6–10pm uncapped and restricts after 10pm. On weekends it opens 8am–6pm with 360 minutes, then 6–11pm uncapped. A new user starts on it unless `user add` is given `--windows` or `--preset`.

## Allowances

A restricted window can let named apps run for a few minutes each hour. The window grants the ration by name, and a pattern draws on it by carrying the same name. Patterns that share a name share the minutes.

```bash
sudo playtimed windows set anders 'mon-fri 0-16 restricted discord=5; ...'
sudo playtimed patterns allowance 86 discord      # the Discord process
sudo playtimed patterns allowance 13 discord      # discord.com
```

When the ration is spent, everything carrying it closes after the grace period. It comes back when the next clock hour starts.

## Export and import

```bash
playtimed schedule export > windows.json          # all users
playtimed schedule export anders > anders.json    # one user
sudo playtimed schedule import windows.json
```

```json
{
  "anders": {
    "windows": "sat-sun 0-13 restricted; sat-sun 13-23 open:360; ..."
  }
}
```

Import parses every entry before it stores any. If one entry fails, nothing is imported. A user named in the file is added if this machine has that login and doesn't monitor it yet. A name with no login here is refused, because a monitored user's restricted window makes the whole machine strict. A grid export from 0.5 or earlier has no `windows` key and is refused.

## Storage

Windows live in the `schedule_windows` table, one row per window. The 0.5 grid columns, `user_limits.schedule`, `daily_limits` and `daily_total`, are still in the database so a downgrade finds its configuration. Enforcement doesn't read them. `playtimed history` still colours each day against `daily_limits`. The commands that wrote them now refuse or point at their replacement.

## References

- ADR-004: why schedules are windows, and why a budget belongs to its window.
- ADR-005: allowances.
