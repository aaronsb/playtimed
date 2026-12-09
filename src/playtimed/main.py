"""
playtimed - Claude-powered screen time daemon

A parental control daemon with personality.
"""

import argparse
import json
import logging
import os
import re
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import ClassVar

import psutil
import yaml

from .browser import BrowserMonitor
from .browser import policy as browser_policy
from .db import ActivityDB, get_connection
from .router import MessageContext, MessageRouter
from .windows import OPEN, RESTRICTED, resolve_mode, to_spec, window_for

# Default paths
DEFAULT_CONFIG = "/etc/playtimed/config.yaml"
DEFAULT_STATE_DIR = "/var/lib/playtimed"
DEFAULT_DB_PATH = "/var/lib/playtimed/playtimed.db"
USER_STATE_DIR = Path.home() / ".local/share/playtimed"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
log = logging.getLogger("playtimed")


# Terminal colors (disabled if not a tty)
class Colors:
    """ANSI color codes for terminal output."""
    _enabled = sys.stdout.isatty()

    RESET = '\033[0m' if _enabled else ''
    BOLD = '\033[1m' if _enabled else ''
    DIM = '\033[2m' if _enabled else ''

    RED = '\033[31m' if _enabled else ''
    GREEN = '\033[32m' if _enabled else ''
    YELLOW = '\033[33m' if _enabled else ''
    BLUE = '\033[34m' if _enabled else ''
    MAGENTA = '\033[35m' if _enabled else ''
    CYAN = '\033[36m' if _enabled else ''
    WHITE = '\033[37m' if _enabled else ''

    # Semantic colors
    @classmethod
    def ok(cls, text): return f"{cls.GREEN}{text}{cls.RESET}"
    @classmethod
    def warn(cls, text): return f"{cls.YELLOW}{text}{cls.RESET}"
    @classmethod
    def error(cls, text): return f"{cls.RED}{text}{cls.RESET}"
    @classmethod
    def info(cls, text): return f"{cls.CYAN}{text}{cls.RESET}"
    @classmethod
    def dim(cls, text): return f"{cls.DIM}{text}{cls.RESET}"
    @classmethod
    def bold(cls, text): return f"{cls.BOLD}{text}{cls.RESET}"
    @classmethod
    def header(cls, text): return f"{cls.BOLD}{cls.CYAN}{text}{cls.RESET}"


def print_table(headers: list[str], rows: list[list[str]], col_widths: list[int] | None = None):
    """Print a formatted table with headers."""
    if not col_widths:
        col_widths = [max(len(str(h)), max((len(str(r[i])) for r in rows), default=0)) + 2
                      for i, h in enumerate(headers)]

    # Header
    header_line = ''.join(f"{Colors.bold(h):<{w}}" for h, w in zip(headers, col_widths))
    print(header_line)
    print(Colors.dim('─' * sum(col_widths)))

    # Rows
    for row in rows:
        print(''.join(f"{c!s:<{w}}" for c, w in zip(row, col_widths)))


@dataclass
class AppSession:
    """Tracks a single app usage session."""
    app: str
    start: str
    end: str | None = None
    duration: int = 0  # seconds


@dataclass
class UserState:
    """Daily state for a monitored user."""
    date: str
    total_time: int = 0  # seconds
    gaming_time: int = 0  # seconds
    sessions: list = field(default_factory=list)
    warnings_sent: dict = field(default_factory=dict)
    last_updated: str = ""

    @classmethod
    def load(cls, path: Path) -> "UserState":
        """Load state from file, or create fresh if missing/stale."""
        today = date.today().isoformat()

        if path.exists():
            try:
                with open(path) as f:
                    data = json.load(f)
                if data.get("date") == today:
                    return cls(**data)
            except (json.JSONDecodeError, TypeError) as e:
                log.warning(f"Corrupted state file, starting fresh: {e}")

        return cls(date=today)

    def save(self, path: Path):
        """Persist state to file."""
        self.last_updated = datetime.now().isoformat()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w') as f:
            json.dump(asdict(self), f, indent=2)


@dataclass
class ProcessMatch:
    """A matched monitored process."""
    pid: int
    name: str
    category: str  # 'gaming', 'launcher'
    cmdline: str
    cpu_percent: float = 0.0
    session_id: int | None = None  # DB session tracking
    low_cpu_count: int = 0  # consecutive scans below CPU threshold (hysteresis)


class NotificationBackend:
    """Base class for notification backends."""

    def send(self, title: str, message: str, urgency: str = "normal"):
        raise NotImplementedError


class KDENotification(NotificationBackend):
    """KDE/freedesktop notifications via notify-send."""

    def __init__(self, user: str):
        self.user = user

    def send(self, title: str, message: str, urgency: str = "normal"):
        import subprocess

        # Get user's display environment
        env = self._get_user_env()
        if not env:
            log.warning(f"Could not get display env for {self.user}")
            return

        cmd = [
            "sudo", "-u", self.user,
            "notify-send",
            "--urgency", urgency,
            "--app-name", "Claude",
            "--icon", "dialog-information",
            title,
            message
        ]

        try:
            subprocess.run(cmd, env=env, timeout=5, capture_output=True, check=False)
            log.debug(f"Sent notification: {title}")
        except subprocess.TimeoutExpired:
            log.warning("Notification send timed out")
        except Exception as e:
            log.error(f"Failed to send notification: {e}")

    def _get_user_env(self) -> dict | None:
        """Get environment variables needed for GUI from user's session."""
        env = os.environ.copy()

        # Find user's session
        for proc in psutil.process_iter(['pid', 'username', 'environ']):
            try:
                if proc.info['username'] == self.user:
                    penv = proc.info.get('environ') or {}
                    if 'DISPLAY' in penv or 'WAYLAND_DISPLAY' in penv:
                        env.update({
                            k: v for k, v in penv.items()
                            if k in ('DISPLAY', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR')
                        })
                        return env
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        return env


class MessageTemplates:
    """Claude personality message templates."""

    GREET: ClassVar[list[str]] = [
        ("Good {time_of_day}, {name}. I'm Claude - your dad asked me to help out around here. "
        "You have {total_remaining} of screen time today, including {gaming_remaining} for games. "
        "What are we doing today?"),
    ]

    GAME_START: ClassVar[list[str]] = [
        ("Ah, {app}! Good choice. Your gaming timer starts now. "
        "You have {gaming_remaining} of gaming time left. Have fun!"),

        "{app}! Starting your timer. {gaming_remaining} remaining today. Enjoy!",
    ]

    WARNING_30: ClassVar[list[str]] = [
        ("Hey! 30 minutes of gaming time left for today. "
        "Might want to start thinking about a good stopping point."),
    ]

    WARNING_10: ClassVar[list[str]] = [
        ("10 minutes of gaming time left. I'll need to close {app} soon. "
        "Wrap up what you're doing!"),
    ]

    WARNING_5: ClassVar[list[str]] = [
        "5 minutes! {app} closes in 5 minutes. Seriously, save now.",
    ]

    WARNING_1: ClassVar[list[str]] = [
        ("One minute left. {app} is closing in 60 seconds. "
        "I really hope you saved."),
    ]

    TIME_UP: ClassVar[list[str]] = [
        ("That's your gaming time for today. {app} will close in 30 seconds. "
        "You still have {total_remaining} of screen time for other stuff. "
        "Need help with homework? I'm actually pretty good at that."),
    ]

    BLOCKED: ClassVar[list[str]] = [
        ("Nice try! Gaming time is done for today. "
        "See you tomorrow. Maybe go outside? I hear the graphics are incredible."),

        ("Still no. Gaming's done for today. "
        "Your dad says hi, by the way."),
    ]

    KILLED: ClassVar[list[str]] = [
        ("Time's up. {app} has been closed. "
        "You did good today - see you tomorrow!"),
    ]

    @classmethod
    def get(cls, key: str, **kwargs) -> str:
        """Get a formatted message."""
        import random
        templates = getattr(cls, key.upper(), ["Message not found."])
        template = random.choice(templates)
        return template.format(**kwargs)


def require_root(command: str):
    """Exit with error if not running as root."""
    if os.geteuid() != 0:
        print(f"Error: '{command}' requires root privileges.", file=sys.stderr)
        print(f"Try: sudo playtimed {command}", file=sys.stderr)
        sys.exit(1)


def rank_patterns(gaming_patterns: list[dict],
                  launcher_patterns: list[dict]) -> list[dict]:
    """Order gaming and launcher patterns into one match list.

    Priority is *specificity* first, category second:

    1. A pattern scoped to a user outranks a global one whatever its category.
    2. Within the same scope, gaming outranks launcher, so a game misfiled as
       a launcher still counts (see 844373a).

    Matching every gaming pattern ahead of every launcher pattern instead let
    the global ``\\.exe$`` catch-all swallow Wine helpers already classified as
    launchers -- explorer.exe and friends were tracked as "Proton Game", one
    session apiece, burying the real game in the session log.

    The sort is stable, so the database's own ordering survives within a tier.
    """
    return sorted(
        gaming_patterns + launcher_patterns,
        key=lambda p: (0 if p.get("owner") else 1,
                       0 if p.get("category") == "gaming" else 1)
    )


# Pattern states strict mode lets run unchallenged. 'active' is a reviewed
# pattern under time enforcement; 'ignored' is an explicit whitelist. A
# 'discovered' pattern is an unreviewed sighting the admin has not ruled on,
# which under a whitelist policy means it does not get to run.
STRICT_ADMITTED_STATES = frozenset({'active', 'ignored'})


def strict_admits(state: str) -> bool:
    """Whether strict mode admits a process matching a pattern in this state."""
    return state in STRICT_ADMITTED_STATES


def format_duration(seconds: int) -> str:
    """Format seconds as human-readable duration."""
    if seconds < 60:
        return f"{seconds} seconds"

    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"

    hours = minutes // 60
    mins = minutes % 60
    if mins == 0:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{hours}h {mins}m"


class ClaudeDaemon:
    """Main daemon class."""

    # Critical system processes to never kill (not games, would break the system)
    SYSTEM_PROCESSES: ClassVar[set[str]] = {
        'systemd', 'dbus-daemon', 'pipewire', 'pulseaudio', 'wireplumber',
        'kwin', 'kwin_wayland', 'kwin_x11', 'plasmashell', 'kded5', 'kded6',
        'Xorg', 'Xwayland', 'gnome-shell', 'mutter',
        'sddm', 'gdm', 'gdm-session', 'lightdm', 'login', 'agetty',
        'sudo', 'su', 'ssh', 'sshd', 'notify-send', 'dbus-launch',
        'polkitd', 'upowerd', 'thermald', 'acpid',
    }

    # Shell processes - not games
    SHELL_PROCESSES: ClassVar[set[str]] = {
        'bash', 'zsh', 'fish', 'sh', 'dash', 'csh', 'tcsh'}

    def __init__(self, config_path: str):
        self.config = self._load_config(config_path)
        self.running = True
        self.state: dict[str, UserState] = {}
        self.active_games: dict[str, dict[int, ProcessMatch]] = {}  # user -> {pid -> match}
        self.notifiers: dict[str, NotificationBackend] = {}

        # Discovery tracking: {(user, proc_name): {'samples': [...], 'first_seen': time}}
        self.discovery_candidates: dict[tuple[str, str], dict] = {}

        # Strict mode pending kills: {pid: {'name': str, 'warned_at': time, 'user': str}}
        self.strict_pending: dict[int, dict] = {}

        # Allowances spent this hour (ADR-005):
        # {(user, allowance): {'warned_at': time, 'hour': (date, hour), 'killed': bool}}
        self.allowance_pending: dict[tuple[str, str], dict] = {}

        # Domains the browser policy withholds by allowance, as of its last write.
        self.withheld_domains: frozenset = frozenset()

        # Browser monitors per user: {user: BrowserMonitor}
        self.browser_monitors: dict[str, BrowserMonitor] = {}

        # Our own PID (never kill ourselves!)
        self.our_pid = os.getpid()

        # Initialize database
        db_path = self.config.get("daemon", {}).get("db_path", DEFAULT_DB_PATH)
        self.db = ActivityDB(db_path)
        log.info(f"Database initialized at {db_path}")

        # Initialize message router
        self.router = MessageRouter(self.db)

        # Load configs
        self.discovery_config = self.db.get_discovery_config()
        self.daemon_config = self.db.get_daemon_config()
        self.mode = self.daemon_config['mode']
        log.info(f"Daemon mode: {self.mode}")

        # Set up signal handlers
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGHUP, self._handle_reload)  # Reload config on SIGHUP

        # Monitored users (reloaded periodically)
        self.users: list[str] = []

    def _is_excluded_process(self, proc_name: str, cmdline: str, pid: int) -> bool:
        """Check if a process should never be monitored/killed."""
        # Never kill ourselves (by PID - unforgeable)
        if pid == self.our_pid:
            return True

        # Never kill our parent (the Python interpreter running us)
        try:
            if psutil.Process(pid).ppid() == self.our_pid:
                return True
        except psutil.NoSuchProcess:
            pass

        # System processes - these would break the system
        if proc_name in self.SYSTEM_PROCESSES:
            return True

        # Shell processes - not games
        if proc_name in self.SHELL_PROCESSES:
            return True

        # Check if it's ACTUALLY playtimed (not just named playtimed)
        # Must be Python running playtimed.main, not a renamed binary
        if 'playtimed' in proc_name.lower():
            # Verify it's really us: Python + playtimed.main in cmdline
            if 'python' in cmdline.lower() and 'playtimed.main' in cmdline:
                return True
            # If something is just named "playtimed" but isn't Python running our module,
            # it's suspicious - DO NOT exclude it (could be renamed game)
            log.warning(f"Process {proc_name} (PID {pid}) claims to be playtimed "
                        f"but doesn't look legitimate: {cmdline[:100]}")
            return False

        return False

    def _handle_reload(self, signum, frame):
        """Handle SIGHUP - reload all config."""
        log.info("Received SIGHUP, reloading configuration...")
        self._reload_config()

    def _reload_config(self):
        """Reload daemon config from database (users, discovery, stored mode).

        The running mode is not assigned here. Under ADR-004 it belongs to the
        window covering the current hour, and `daemon_config['mode']` is the
        override that feeds into that decision rather than the answer. Assigning
        it directly would move the daemon to the stored mode for the rest of
        this reload — announcing the change and writing a browser policy for it
        — before the schedule moved it back on the same poll.
        """
        self.daemon_config = self.db.get_daemon_config()
        self.discovery_config = self.db.get_discovery_config()

        # Reload user list
        old_users = set(self.users)
        self.users = self.db.get_all_monitored_users()
        new_users = set(self.users)

        # Log user changes
        added = new_users - old_users
        removed = old_users - new_users
        if added:
            log.info(f"Added users: {', '.join(added)}")
        if removed:
            log.info(f"Removed users: {', '.join(removed)}")

        # Users must be current before the schedule can be read from them.
        self._apply_scheduled_mode()

        # Browser rules are enforced by the browser, so they have to be
        # rewritten whenever the state they derive from changes (ADR-003).
        # A mode change already synced; this covers pattern edits.
        self._sync_browser_policy()

    def _sync_browser_policy(self):
        """Regenerate browser managed-policy files from the database."""
        try:
            withheld = self._withheld_domains()
            # Recorded before the write so a failure does not re-trigger every
            # poll; the periodic reload retries the write regardless.
            self.withheld_domains = withheld
            for action in browser_policy.sync(self.db, self.mode, withheld):
                log.info("Browser policy: %s", action)
        except Exception as e:
            log.warning("Browser policy sync failed: %s", e)

    def _withheld_domains(self) -> frozenset:
        """Domains whose allowance is spent or ungranted this hour (ADR-005)."""
        if self.mode != 'strict':
            return frozenset()
        return browser_policy.withheld_domains(self.db)

    def _apply_allowance_policy(self):
        """Rewrite the browser policy when an allowance runs out or renews.

        The browser enforces domain rules, so a spent allowance has to reach
        it as a policy change. Checked every poll because the thing that
        changes it is either the clock or the spend.
        """
        withheld = self._withheld_domains()
        if withheld == self.withheld_domains:
            return
        log.info("Allowance withholds %s (was %s)",
                 ', '.join(sorted(withheld)) or 'nothing',
                 ', '.join(sorted(self.withheld_domains)) or 'nothing')
        self._sync_browser_policy()

    def _load_config(self, path: str) -> dict:
        """Load configuration from YAML file."""
        config_path = Path(path)
        if not config_path.exists():
            log.warning(f"Config not found at {path}, using defaults")
            return self._default_config()

        with open(config_path) as f:
            return yaml.safe_load(f)

    def _default_config(self) -> dict:
        """Return default configuration."""
        return {
            "daemon": {
                "poll_interval": 30,
                "state_dir": str(USER_STATE_DIR),
                "reset_hour": 4,
            },
            "users": {},
            "processes": {
                "gaming": [
                    {"pattern": r"java.*minecraft", "name": "Minecraft"},
                    {"pattern": r"minecraft-launcher", "name": "Minecraft"},
                    {"pattern": r"steam", "name": "Steam"},
                    {"pattern": r"\.exe$", "name": "Windows Game"},
                ]
            }
        }

    def _handle_signal(self, signum, frame):
        """Handle shutdown signals."""
        log.info(f"Received signal {signum}, shutting down...")
        self.running = False

    def _get_state_path(self, user: str) -> Path:
        """Get state file path for user."""
        state_dir = Path(self.config["daemon"].get("state_dir", DEFAULT_STATE_DIR))
        return state_dir / f"{user}.json"

    def _load_user_state(self, user: str) -> UserState:
        """Load or create state for user."""
        if user not in self.state:
            path = self._get_state_path(user)
            self.state[user] = UserState.load(path)
        return self.state[user]

    def _save_user_state(self, user: str):
        """Save state for user."""
        if user in self.state:
            path = self._get_state_path(user)
            self.state[user].save(path)

    def _get_notifier(self, user: str) -> NotificationBackend:
        """Get notification backend for user."""
        if user not in self.notifiers:
            self.notifiers[user] = KDENotification(user)
        return self.notifiers[user]

    def _get_user_uid(self, user: str) -> int | None:
        """Get UID for a username."""
        import pwd
        try:
            return pwd.getpwnam(user).pw_uid
        except KeyError:
            log.warning(f"User {user} not found in passwd")
            return None

    def _get_browser_monitor(self, user: str) -> BrowserMonitor | None:
        """Get or create browser monitor for user."""
        if user not in self.browser_monitors:
            uid = self._get_user_uid(user)
            if uid is None:
                return None
            # Every read the scan makes fails quietly at debug level, so a home
            # the daemon cannot enter would leave browsers unwatched unnoticed.
            home = os.path.expanduser(f"~{user}")
            if not os.access(home, os.R_OK | os.X_OK):
                log.warning(f"Cannot read {home}: browser tabs for {user} will not "
                            f"be seen (the unit needs CAP_DAC_READ_SEARCH)")
            self.browser_monitors[user] = BrowserMonitor(self.db, user, uid)
        return self.browser_monitors[user]

    def _match_process_to_pattern(self, proc_name: str, cmdline: str,
                                     patterns: list[dict]) -> dict | None:
        """Try to match a process against a list of patterns."""
        for pdef in patterns:
            pattern = pdef.get("pattern", "")
            try:
                if re.search(pattern, cmdline, re.IGNORECASE) or \
                   re.search(pattern, proc_name, re.IGNORECASE):
                    return pdef
            except re.error:
                log.warning(f"Invalid regex pattern: {pattern}")
        return None

    def _find_gaming_processes(self, user: str) -> list[ProcessMatch]:
        """Find running processes matching active gaming patterns.

        Uses hysteresis: CPU threshold gates initial detection, but once a
        game PID is tracked it stays active until the process actually exits.
        This prevents flickering when games idle briefly between CPU bursts.
        """
        matches = []
        prev_games = self.active_games.get(user, {})

        launcher_patterns = self.db.get_patterns(category="launcher", owner=user)
        gaming_patterns = self.db.get_patterns(category="gaming", owner=user)
        ranked_patterns = rank_patterns(gaming_patterns, launcher_patterns)

        for proc in psutil.process_iter(['pid', 'name', 'username', 'cmdline']):
            try:
                if proc.info['username'] != user:
                    continue

                cmdline = ' '.join(proc.info.get('cmdline') or [])
                proc_name = proc.info.get('name', '')

                # Most specific pattern wins; its category decides what happens
                pdef = self._match_process_to_pattern(proc_name, cmdline, ranked_patterns)

                if pdef and pdef.get("category") == "launcher":
                    # Launchers are detected but never tick the clock
                    try:
                        cpu = proc.cpu_percent(interval=0.1)
                    except psutil.NoSuchProcess:
                        continue
                    if cpu >= 25:
                        pid = proc.info['pid']
                        log.warning(f"Launcher-classified process {proc_name} (PID {pid}) "
                                    f"at {cpu:.0f}% CPU — possible misclassification")
                        self._check_discovery(user, proc_name, cmdline, pid, cpu)
                    continue
                if pdef:
                    pid = proc.info['pid']
                    already_tracked = pid in prev_games

                    try:
                        cpu = proc.cpu_percent(interval=0.1)
                    except psutil.NoSuchProcess:
                        continue

                    cpu_threshold = pdef.get("cpu_threshold", 5.0)
                    above_threshold = cpu >= cpu_threshold

                    # Hysteresis: once tracked, stay tracked for a cooldown
                    # period (3 scans ~90s) to prevent flicker exploits
                    if above_threshold or already_tracked:
                        match = ProcessMatch(
                            pid=pid,
                            name=pdef.get("name", proc_name),
                            category="gaming",
                            cmdline=cmdline[:100],
                            cpu_percent=cpu
                        )
                        # Preserve session_id from previous tracking
                        if already_tracked:
                            prev = prev_games[pid]
                            if prev.session_id:
                                match.session_id = prev.session_id
                            # Track consecutive low-CPU scans
                            if above_threshold:
                                match.low_cpu_count = 0
                            else:
                                match.low_cpu_count = prev.low_cpu_count + 1
                                if match.low_cpu_count >= 3:
                                    # Cooldown expired — drop this PID
                                    continue
                        matches.append(match)

                        # Track stats for this pattern
                        self.db.record_pid_seen(pdef['id'], pid)

            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        return matches

    def _scan_all_processes(self, user: str):
        """Scan all processes for a user, handling all pattern states and discovery."""
        poll_interval = self.config["daemon"].get("poll_interval", 30)
        grace_seconds = self.daemon_config.get('strict_grace_seconds', 30)

        # Get ALL patterns (all states) for matching
        all_patterns = self.db.get_patterns(enabled_only=True, include_all_states=True, owner=user)

        # Track which PIDs are still running (for strict mode cleanup)
        seen_pids = set()

        # Allowances only ration a restricted window (ADR-005). Sightings are
        # collected across processes and domains and charged once per poll,
        # since Discord is several processes and possibly a tab as well.
        window = self._current_window(user)
        rationed = (window is not None and window.mode == RESTRICTED
                    and self.mode != 'passthrough')
        seen_allowances: dict[str, dict] = {}

        for proc in psutil.process_iter(['pid', 'name', 'username', 'cmdline']):
            try:
                if proc.info['username'] != user:
                    continue

                cmdline = ' '.join(proc.info.get('cmdline') or [])
                proc_name = proc.info.get('name', '')
                pid = proc.info['pid']

                # Skip excluded processes (ourselves, system processes)
                if self._is_excluded_process(proc_name, cmdline, pid):
                    continue

                seen_pids.add(pid)

                try:
                    cpu = proc.cpu_percent(interval=0.1)
                except psutil.NoSuchProcess:
                    continue

                # Try to match against known patterns
                matched_pattern = self._match_process_to_pattern(proc_name, cmdline, all_patterns)

                if matched_pattern:
                    state = matched_pattern.get('monitor_state', 'active')
                    pattern_id = matched_pattern['id']

                    # Record stats for ANY matched pattern
                    self.db.record_pid_seen(pattern_id, pid)
                    if cpu >= matched_pattern.get('cpu_threshold', 5.0):
                        self.db.add_runtime(pattern_id, poll_interval)

                    # Auto-discover specific games from catchall patterns (.exe$)
                    if (matched_pattern.get('owner') is None and
                            matched_pattern.get('pattern') == r'\.exe$' and
                            proc_name.lower().endswith('.exe')):
                        self._discover_from_catchall(
                            user, proc_name, cmdline, pid,
                            matched_pattern)

                    # High-CPU launcher is suspicious — flag for discovery
                    if matched_pattern.get('category') == 'launcher' and cpu >= 25:
                        log.warning(f"Launcher-classified process {proc_name} (PID {pid}) "
                                    f"at {cpu:.0f}% CPU — possible misclassification")
                        self._check_discovery(user, proc_name, cmdline, pid, cpu)

                    # Handle disallowed processes (unless passthrough mode)
                    if state == 'disallowed' and self.mode != 'passthrough':
                        log.info(f"Killing disallowed process: {proc_name} (PID {pid})")
                        self._kill_process(ProcessMatch(
                            pid=pid, name=proc_name, category="disallowed",
                            cmdline=cmdline[:100], cpu_percent=cpu
                        ), user, notify=False)
                        self.router.blocked_launch(user, proc_name)

                    # Remove from strict pending if it's a known pattern (active/ignored)
                    if pid in self.strict_pending and strict_admits(state):
                        del self.strict_pending[pid]

                    if rationed and matched_pattern.get('allowance') and strict_admits(state):
                        sighting = seen_allowances.setdefault(
                            matched_pattern['allowance'],
                            {'label': matched_pattern['name'], 'procs': []})
                        sighting['procs'].append(ProcessMatch(
                            pid=pid, name=proc_name, category="allowance",
                            cmdline=cmdline[:100], cpu_percent=cpu))

                    # Matching a pattern is not the same as being admitted. A
                    # 'discovered' match takes the same warn-then-kill path as a
                    # process with no pattern at all. 'disallowed' is already
                    # terminated above.
                    if (self.mode == 'strict'
                            and state != 'disallowed'
                            and not strict_admits(state)
                            and cpu >= self.discovery_config.get('cpu_threshold', 25)):
                        self._handle_strict_unknown(user, proc_name, cmdline, pid,
                                                    cpu, grace_seconds)

                else:
                    # No pattern match
                    if self.mode == 'strict' and cpu >= self.discovery_config.get('cpu_threshold', 25):
                        # Strict mode: unknown high-CPU process - warn then kill
                        self._handle_strict_unknown(user, proc_name, cmdline, pid, cpu, grace_seconds)
                    else:
                        # Normal/passthrough: check if this should be discovered
                        self._check_discovery(user, proc_name, cmdline, pid, cpu)

            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        # Clean up strict_pending for processes that are no longer running
        dead_pids = [pid for pid in self.strict_pending if pid not in seen_pids]
        for pid in dead_pids:
            del self.strict_pending[pid]

        # Browser domain scanning
        browser_monitor = self._get_browser_monitor(user)
        if browser_monitor:
            try:
                browser_domains = browser_monitor.scan()
                for domain, info in browser_domains.items():
                    pattern = info.get('pattern')
                    if pattern:
                        # Track runtime for all browser domains (like process patterns)
                        self.db.add_runtime(pattern['id'], poll_interval)

                        if rationed and pattern.get('allowance'):
                            seen_allowances.setdefault(
                                pattern['allowance'],
                                {'label': pattern['name'], 'procs': []})

                        # Notify about newly discovered domains
                        if info.get('is_new'):
                            self.router.discovery(user, domain)
            except Exception as e:
                log.debug(f"Browser scan failed for {user}: {e}")

        if rationed:
            self._meter_allowances(user, window, seen_allowances,
                                   poll_interval, grace_seconds)

    def _meter_allowances(self, user: str, window, seen: dict,
                          poll_interval: int, grace_seconds: int,
                          now: datetime | None = None):
        """Charge this poll against each allowance seen, and enforce the spent ones.

        Presence is what is metered, whatever the CPU: what the ration admits
        is the same thing the kill removes. A spent allowance gets one warning
        and a grace period; anything still present after that is closed, and
        a relaunch within the same hour is closed on sight. The ration renews
        with the clock hour, which is also when pending entries are forgotten.
        """
        now = now or datetime.now()
        bucket = (now.date().isoformat(), now.hour)
        for key in [k for k, v in self.allowance_pending.items() if v['hour'] != bucket]:
            del self.allowance_pending[key]

        for name, sighting in seen.items():
            label, procs = sighting['label'], sighting['procs']
            grant = window.allowance(name)

            if grant is None:
                # Carrying an allowance this window does not grant means the
                # window shuts it out, the same as any other unadmitted thing.
                for proc in procs:
                    log.info(f"Closing {proc.name} (PID {proc.pid}): "
                             f"allowance {name!r} not granted {window.label()}")
                    self.db.log_event(user, "blocked_allowance", app=proc.name,
                                      pid=proc.pid, details=f"{name}: not granted")
                    self._kill_process(proc, user, notify=False)
                if procs:
                    self.router.blocked_launch(user, label)
                continue

            used = self.db.add_allowance_use(user, name, poll_interval, now)
            if used < grant * 60:
                continue

            key = (user, name)
            pending = self.allowance_pending.get(key)
            if pending is None:
                self.allowance_pending[key] = {
                    'warned_at': now.timestamp(), 'hour': bucket, 'killed': False,
                    'warned_pids': {p.pid for p in procs}}
                log.info(f"Allowance {name!r} spent for {user} "
                         f"({used}s of {grant} min this hour) - closing in {grace_seconds}s")
                self.db.log_event(user, "allowance_expired", app=label,
                                  details=f"{name}: {grant} min/hr")
                self.router.allowance_expired(user, label, grant, grace_seconds)
                continue

            if not pending['killed'] and now.timestamp() - pending['warned_at'] < grace_seconds:
                continue

            for proc in procs:
                log.info(f"Closing {proc.name} (PID {proc.pid}): allowance {name!r} spent")
                self.db.log_event(user, "blocked_allowance", app=proc.name,
                                  pid=proc.pid, details=f"{name}: {grant} min/hr spent")
                self._kill_process(proc, user, notify=False)
            # The warning already announced the close of what was running then.
            # Anything launched since gets told why it went.
            if any(p.pid not in pending['warned_pids'] for p in procs):
                self.router.allowance_blocked(user, label, grant)
            pending['killed'] = True

    def _handle_strict_unknown(self, user: str, proc_name: str, cmdline: str,
                                pid: int, cpu: float, grace_seconds: int):
        """Handle unknown processes in strict mode - warn then kill after grace period."""
        now = time.time()

        if pid not in self.strict_pending:
            # First time seeing this - warn and start countdown
            self.strict_pending[pid] = {
                'name': proc_name,
                'warned_at': now,
                'user': user,
                'cmdline': cmdline,
            }
            log.warning(f"[STRICT] Unknown process {proc_name} (PID {pid}) - warning sent, "
                        f"will terminate in {grace_seconds}s")
            # Send warning via router (uses 'blocked_launch' intention for unknown apps)
            ctx = MessageContext(user=user, process=proc_name, grace_seconds=grace_seconds)
            self.router.send('strict_warning', ctx)
            # Also discover it so admin can review
            self._check_discovery(user, proc_name, cmdline, pid, cpu)
        else:
            # Already warned - check if grace period expired
            warned_at = self.strict_pending[pid]['warned_at']
            elapsed = now - warned_at

            if elapsed >= grace_seconds:
                log.info(f"[STRICT] Grace period expired for {proc_name} (PID {pid}) - terminating")
                self._kill_process(ProcessMatch(
                    pid=pid, name=proc_name, category="unknown",
                    cmdline=cmdline[:100], cpu_percent=cpu
                ), user, notify=False)
                self.router.enforcement(user, proc_name)
                del self.strict_pending[pid]

    def _check_discovery(self, user: str, proc_name: str, cmdline: str, pid: int, cpu: float):
        """Check if an unmatched process should be flagged for discovery."""
        if not self.discovery_config.get('enabled', True):
            return

        cpu_threshold = self.discovery_config.get('cpu_threshold', 25)
        sample_window = self.discovery_config.get('sample_window_seconds', 30)
        min_samples = self.discovery_config.get('min_samples', 3)

        if cpu < cpu_threshold:
            return

        key = (user, proc_name)
        now = time.time()

        if key not in self.discovery_candidates:
            self.discovery_candidates[key] = {
                'samples': [],
                'first_seen': now,
                'cmdline': cmdline,
                'pid': pid
            }

        candidate = self.discovery_candidates[key]
        candidate['samples'].append({'time': now, 'cpu': cpu})

        # Remove old samples outside the window
        candidate['samples'] = [
            s for s in candidate['samples']
            if now - s['time'] <= sample_window
        ]

        # Check if we have enough samples to flag
        if len(candidate['samples']) >= min_samples:
            # Check if already in database
            existing = self.db.get_pattern_by_name_and_owner(proc_name, user)
            if existing:
                # Already known (maybe ignored), just update stats
                self.db.record_pid_seen(existing['id'], pid)
                del self.discovery_candidates[key]
                return

            # New discovery!
            avg_cpu = sum(s['cpu'] for s in candidate['samples']) / len(candidate['samples'])
            log.info(f"Discovered new process: {proc_name} (avg CPU: {avg_cpu:.1f}%) for {user}")

            # Create pattern using process name as the regex
            pattern_id = self.db.discover_pattern(
                pattern=re.escape(proc_name),
                name=proc_name,
                owner=user,
                cmdline=cmdline[:200],
                cpu_threshold=5.0
            )

            # Record the PID
            self.db.record_pid_seen(pattern_id, pid)

            # Notify the user via router
            self.router.discovery(user, proc_name)

            # Clean up
            del self.discovery_candidates[key]

    def _discover_from_catchall(self, user: str, proc_name: str, cmdline: str,
                                pid: int, catchall_pattern: dict):
        """Auto-discover a specific game from a catchall pattern like .exe$.

        Similar to browser domain detection — the catchall is the "container"
        and individual exe names are discovered within it.
        """
        # Check if we already have a specific pattern for this exe
        existing = self.db.get_pattern_by_name_and_owner(proc_name, user)
        if existing:
            return

        # Clean up display name: "FalloutNV.exe" -> "FalloutNV"
        display_name = proc_name
        if display_name.lower().endswith('.exe'):
            display_name = display_name[:-4]

        # Create a specific pattern that matches this exact exe
        pattern_regex = re.escape(proc_name)
        category = catchall_pattern.get('category', 'gaming')
        cpu_threshold = catchall_pattern.get('cpu_threshold', 10.0)

        pattern_id = self.db.discover_pattern(
            pattern=pattern_regex,
            name=display_name,
            owner=user,
            cmdline=cmdline[:200],
            cpu_threshold=cpu_threshold,
            category=category,
            state='active',
        )

        self.db.record_pid_seen(pattern_id, pid)
        log.info(f"Auto-discovered Proton game: {display_name} ({proc_name}) for {user}")

    def _current_window(self, user: str):
        """The window governing this user right now, or None if unscheduled."""
        now = datetime.now()
        return window_for(self.db.get_windows(user), now.weekday(), now.hour)

    def _apply_scheduled_mode(self):
        """Move the daemon to the mode the current window asks for (ADR-004).

        Evaluated every poll rather than on reload, because the thing that
        changes it is the clock. A transition regenerates the browser policy
        through the same path SIGHUP uses.
        """
        current = [self._current_window(user) for user in self.users]
        target = resolve_mode(current, self.daemon_config.get('mode', 'normal'))

        if target == self.mode:
            return

        log.info(f"Mode changed: {self.mode} -> {target} (schedule)")
        self.mode = target
        self.router.mode_change(target)
        self._sync_browser_policy()

    def _is_allowed_time(self, user: str) -> tuple[bool, str]:
        """Whether the current window permits anything beyond the always-open floor."""
        window = self._current_window(user)

        if window is None:
            return True, ""
        if window.mode == OPEN:
            return True, ""

        opens = self._next_open_window(user)
        when = f", opens at {opens}" if opens else ""
        now = datetime.now()
        return False, f"Not allowed at this time ({now.strftime('%a %H:00')}{when})"

    def _next_open_window(self, user: str) -> str | None:
        """Label of the next open window today, for the 'come back at' message."""
        now = datetime.now()
        windows = self.db.get_windows(user)
        upcoming = sorted(
            (w for w in windows
             if w.applies_on(now.weekday())
             and w.mode == OPEN
             and w.start_hour > now.hour),
            key=lambda w: w.start_hour)
        return upcoming[0].label().split('-')[0] if upcoming else None

    def _kill_process(self, proc: ProcessMatch, user: str, notify: bool = True,
                       reason: str = "KILLED"):
        """Terminate a process and its children gracefully, then forcefully.

        In passthrough mode, this is a no-op (just logs).
        """
        # Passthrough mode - don't actually kill anything
        if self.mode == 'passthrough':
            log.info(f"[PASSTHROUGH] Would kill {proc.name} (PID {proc.pid}) but mode is passthrough")
            return

        notifier = self._get_notifier(user)

        try:
            p = psutil.Process(proc.pid)

            # Get children BEFORE killing parent (they might get orphaned)
            children = []
            try:
                children = p.children(recursive=True)
            except psutil.NoSuchProcess:
                pass

            # SIGTERM to main process first
            log.info(f"Sending SIGTERM to {proc.name} (PID {proc.pid})")
            p.terminate()

            # Also terminate children
            for child in children:
                try:
                    if not self._is_excluded_process(child.name(), ' '.join(child.cmdline() or []), child.pid):
                        log.info(f"Sending SIGTERM to child {child.name()} (PID {child.pid})")
                        child.terminate()
                except psutil.NoSuchProcess:
                    pass

            # Wait for graceful exit
            try:
                p.wait(timeout=10)
                log.info(f"{proc.name} exited gracefully")
            except psutil.TimeoutExpired:
                # SIGKILL the main process
                log.info(f"Sending SIGKILL to {proc.name} (PID {proc.pid})")
                try:
                    p.kill()
                except psutil.NoSuchProcess:
                    pass

            # SIGKILL any remaining children
            for child in children:
                try:
                    if child.is_running():
                        log.info(f"Sending SIGKILL to child {child.name()} (PID {child.pid})")
                        child.kill()
                except psutil.NoSuchProcess:
                    pass

            # Log the termination event
            self.db.log_event(user, "terminated", app=proc.name,
                              pid=proc.pid, details=reason)

            if notify:
                notifier.send("🎮 Time's Up",
                             MessageTemplates.get(reason, app=proc.name))

        except psutil.NoSuchProcess:
            log.debug(f"Process {proc.pid} already gone")
        except psutil.AccessDenied:
            log.error(f"Access denied killing PID {proc.pid}")

    def _process_user(self, user: str):
        """Process monitoring for a single user using state machine approach."""
        # Check if user is enabled in DB
        limits = self.db.get_user_limits(user)
        if not limits or not limits.get('enabled', 1):
            return

        poll_interval = self.config["daemon"].get("poll_interval", 30)
        now = datetime.now()
        now_iso = now.isoformat()

        # Run full process scan (discovery, stats, disallowed termination)
        self._scan_all_processes(user)

        # Load state from database (or create if new day)
        db_state = self.db.get_user_state(user)
        was_gaming_active = db_state['gaming_active'] if db_state else 0
        last_poll_at = db_state.get('last_poll_at') if db_state else None

        # Find gaming processes
        current_games = self._find_gaming_processes(user)
        prev_games = self.active_games.get(user, {})
        gaming_active = 1 if current_games else 0

        # Track which PIDs we're seeing
        current_pids = {g.pid for g in current_games}
        prev_pids = set(prev_games.keys())

        # Calculate elapsed time using timestamps (not poll interval)
        elapsed_seconds = 0
        if last_poll_at and was_gaming_active:
            try:
                last_poll_time = datetime.fromisoformat(last_poll_at)
                elapsed_seconds = (now - last_poll_time).total_seconds()
                # Cap elapsed time to handle suspend/resume
                max_elapsed = poll_interval * 2
                if elapsed_seconds > max_elapsed:
                    log.debug(f"Large gap detected ({elapsed_seconds:.0f}s), capping at {max_elapsed}s")
                    elapsed_seconds = max_elapsed
            except (ValueError, TypeError):
                elapsed_seconds = poll_interval

        # Get current time usage
        total_used, gaming_used = self.db.get_time_used_today(user)

        # Add elapsed time if was gaming
        if elapsed_seconds > 0 and was_gaming_active:
            gaming_used += int(elapsed_seconds)
            total_used += int(elapsed_seconds)

        # Remaining time comes from the current window, not the day (ADR-004).
        # An uncapped window has no budget to exhaust, so nothing here can end it;
        # only its closing boundary can.
        window = self._current_window(user)
        gaming_capped = window is not None and window.is_capped
        window_limit_mins = window.budget_minutes if gaming_capped else 0

        if gaming_capped:
            consumed = self.db.get_window_consumption(user, window)
            if elapsed_seconds > 0 and was_gaming_active:
                consumed += int(elapsed_seconds)
            gaming_remaining = max(0, window_limit_mins * 60 - consumed)
        else:
            gaming_remaining = 0
        gaming_remaining_mins = gaming_remaining // 60

        # Check time restrictions
        allowed, outside_reason = self._is_allowed_time(user)

        # Get warning flags
        warned_30 = db_state.get('warned_30', 0) if db_state else 0
        warned_15 = db_state.get('warned_15', 0) if db_state else 0
        warned_5 = db_state.get('warned_5', 0) if db_state else 0

        # Track kills this cycle for daily summary
        kills_this_cycle = 0

        # Process new game starts
        for game in current_games:
            if game.pid not in prev_pids:
                log.info(f"Detected new game: {game.name} (PID {game.pid}) for {user}")

                # Log to database
                self.db.log_event(user, "game_detected", app=game.name,
                                  category="gaming", pid=game.pid)

                if not allowed:
                    opens_at = self._next_open_window(user) or "tomorrow"
                    self.router.outside_hours(user, opens_at)
                    self.db.log_event(user, "blocked_schedule", app=game.name,
                                      details=outside_reason, pid=game.pid)
                    self._kill_process(game, user, notify=False)
                    kills_this_cycle += 1
                    continue

                if gaming_remaining <= 0:
                    self.router.blocked_launch(user, game.name)
                    self.db.log_event(user, "blocked_quota", app=game.name, pid=game.pid)
                    self._kill_process(game, user, notify=False)
                    kills_this_cycle += 1
                    continue

                # Allowed - start session tracking
                session_id = self.db.start_session(user, game.name, "gaming", game.pid)
                game.session_id = session_id
                self.db.increment_session_count(user)
                self.db.log_event(user, "game_start", app=game.name, pid=game.pid)

                # Send notification via router
                self.router.process_started(user, game.name, gaming_remaining_mins)

        # A game running when a restricted window begins passed its launch
        # check while the window was open, so the loop above never sees it
        # again. The boundary ends it, after the grace a spent budget gets.
        carried = [g for g in current_games if g.pid in prev_pids]
        if not allowed and carried:
            opens_at = self._next_open_window(user) or "tomorrow"
            self.router.outside_hours(user, opens_at)
            grace_seconds = self.daemon_config.get('strict_grace_seconds', 30)
            self.router.grace_period(user, grace_seconds)
            time.sleep(grace_seconds)

            for game in carried:
                if game.session_id:
                    self.db.end_session(session_id=game.session_id, reason="enforced")
                    log.info(f"Session ended (window closed): {game.name} "
                             f"(PID {game.pid}) for {user}")
                self.db.log_event(user, "blocked_schedule", app=game.name,
                                  details=outside_reason, pid=game.pid)
                self._kill_process(game, user, notify=False)
                self.router.enforcement(user, game.name)
                kills_this_cycle += 1
            current_games = [g for g in current_games if g.pid not in prev_pids]

        # Detect ended games and close their sessions
        ended_pids = prev_pids - current_pids
        for ended_pid in ended_pids:
            ended_game = prev_games[ended_pid]
            if ended_game.session_id:
                self.db.end_session(session_id=ended_game.session_id, reason="natural")
                log.info(f"Session ended (natural): {ended_game.name} (PID {ended_pid}) for {user}")
            self.db.log_event(user, "game_end", app=ended_game.name, pid=ended_pid)

        # Update active games
        self.active_games[user] = {g.pid: g for g in current_games}

        # Send warnings if gaming (flags prevent duplicates)
        today_gaming_limit_mins = window_limit_mins
        if gaming_active and gaming_capped and gaming_remaining > 0:
            if gaming_remaining_mins <= 30 and not warned_30:
                self.router.time_warning(user, 30, today_gaming_limit_mins)
                warned_30 = 1

            if gaming_remaining_mins <= 15 and not warned_15:
                self.router.time_warning(user, 15, today_gaming_limit_mins)
                warned_15 = 1

            if gaming_remaining_mins <= 5 and not warned_5:
                self.router.time_warning(user, 5, today_gaming_limit_mins)
                warned_5 = 1

        # Enforce the window budget. An uncapped window never reaches this.
        if gaming_active and gaming_capped and gaming_remaining <= 0:
            self.router.time_expired(user, today_gaming_limit_mins)

            # Grace period (in-line for now, could be state-based)
            grace_seconds = self.daemon_config.get('strict_grace_seconds', 30)
            self.router.grace_period(user, grace_seconds)
            time.sleep(grace_seconds)

            for game in current_games:
                if game.session_id:
                    self.db.end_session(session_id=game.session_id, reason="enforced")
                    log.info(f"Session ended (enforced): {game.name} (PID {game.pid}) for {user}")
                self._kill_process(game, user, notify=False)
                self.router.enforcement(user, game.name)
                kills_this_cycle += 1

        # Update database state
        self.db.update_daily_summary(user,
                                      gaming_seconds=int(elapsed_seconds) if was_gaming_active else 0,
                                      total_seconds=int(elapsed_seconds) if was_gaming_active else 0,
                                      enforcements=kills_this_cycle)
        self.db.update_hourly_activity(user,
                                        gaming_seconds=int(elapsed_seconds) if was_gaming_active else 0,
                                        total_seconds=int(elapsed_seconds) if was_gaming_active else 0)

        self.db.update_user_state(user,
                                   gaming_active=gaming_active,
                                   gaming_time=gaming_used,
                                   last_poll_at=now_iso,
                                   warned_30=warned_30,
                                   warned_15=warned_15,
                                   warned_5=warned_5)

    def _reconcile_open_sessions(self):
        """Close sessions left open by a previous run.

        Active sessions are held in memory only, so anything still running when
        the daemon exits uncleanly (crash, reboot, SIGKILL) leaves a row with no
        end_time. Those processes are re-detected on the next poll and get fresh
        sessions, so the stale rows would otherwise stay open forever.

        Each is closed at the last time the daemon is known to have polled on
        that date — the tightest defensible bound on when it was still observed
        running. Crediting them up to *now* would invent hours or days of
        playtime that never happened.
        """
        open_sessions = self.db.get_open_sessions()
        if not open_sessions:
            return

        for s in open_sessions:
            day = s['start_time'][:10]
            bound = self.db.get_last_poll_at(s['user'], day)
            if not bound or bound < s['start_time']:
                bound = s['start_time']
            self.db.close_session(s['id'], bound, "orphaned", duration_known=False)

        log.info(f"Reconciled {len(open_sessions)} session(s) left open by a previous run")

    def run(self):
        """Main daemon loop."""
        log.info("playtimed starting up")

        # Seed default patterns if database is empty
        self.db.seed_default_patterns()

        # Run maintenance on startup
        log.info("Running database maintenance...")
        maint = self.db.maintenance(events_days=30, sessions_days=90)
        self.db.cleanup_seen_pids(days=7)  # Clean old PID records
        log.info(f"Maintenance complete: deleted {maint['deleted']}, "
                 f"DB size: {maint['after']['file_size_mb']:.2f} MB")

        self._reconcile_open_sessions()

        poll_interval = self.config["daemon"].get("poll_interval", 30)

        # Initial user load
        self.users = self.db.get_all_monitored_users()
        if not self.users:
            self.users = list(self.config.get("users", {}).keys())

        if not self.users:
            log.warning("No users configured, nothing to monitor")
        else:
            log.info(f"Monitoring users: {', '.join(self.users)}")

        # Users must be loaded before the schedule can be consulted; this also
        # writes the browser policy for the window the daemon is starting in.
        self._apply_scheduled_mode()
        self._sync_browser_policy()

        loop_count = 0
        while self.running:
            # Reload config every 10 loops (mode, users, discovery settings)
            loop_count += 1
            if loop_count % 10 == 0:
                self._reload_config()

            # The schedule can change the mode between reloads, so it is
            # evaluated every poll rather than every tenth (ADR-004).
            self._apply_scheduled_mode()

            for user in self.users:
                try:
                    self._process_user(user)
                except Exception:
                    log.exception("Error processing user %s", user)

            try:
                self._apply_allowance_policy()
            except Exception:
                log.exception("Error applying allowance policy")

            time.sleep(poll_interval)

        # Save all state on exit
        for user in self.users:
            self._save_user_state(user)

        # Close sessions still open so they don't leak into the next run.
        # We know these were alive as of right now, so "now" is the accurate end.
        now_iso = datetime.now().isoformat()
        closed = self.db.get_open_sessions()
        for s in closed:
            self.db.close_session(s['id'], now_iso, "shutdown")
        if closed:
            log.info(f"Closed {len(closed)} active session(s) on shutdown")

        log.info("playtimed shutdown complete")


def _get_user_status_row(db, user: str) -> dict:
    """Status for one user, measured against the window in force right now.

    A window is the unit a budget belongs to (ADR-004), so "used" and
    "remaining" are counted inside the current window and reset at its
    boundary. Total time for the day is reported alongside but caps nothing.
    """
    now = datetime.now()
    window = window_for(db.get_windows(user), now.weekday(), now.hour)
    total_used, _ = db.get_time_used_today(user)

    used = limit = 0
    if window is None:
        state, label = 'unscheduled', '-'
    else:
        label = window.label()
        if window.mode == RESTRICTED:
            state = 'restricted'
        else:
            state = 'open'
            used = db.get_window_consumption(user, window)
            limit = (window.budget_minutes or 0) * 60

    remaining = max(0, limit - used) if limit else 0
    pct = int(used / limit * 100) if limit else 0

    allowances = []
    if window is not None and window.mode == RESTRICTED:
        for name, minutes in window.allowances:
            spent = db.get_allowance_use(user, name, now)
            allowances.append({
                'name': name,
                'minutes': minutes,
                'left': max(0, minutes * 60 - spent),
            })

    return {
        'user': user,
        'window': label,
        'state': state,
        'capped': bool(limit),
        'used': format_duration(used),
        'remaining': format_duration(remaining) if limit else 'uncapped',
        'pct': pct,
        'total_used': format_duration(total_used),
        'allowances': allowances,
    }


def _progress_bar(pct: int, width: int = 10) -> str:
    """Create a colored progress bar."""
    filled = int(width * pct / 100)
    empty = width - filled

    # Color based on usage
    if pct >= 90:
        color = Colors.RED
    elif pct >= 70:
        color = Colors.YELLOW
    else:
        color = Colors.GREEN

    bar = f"{color}{'█' * filled}{Colors.RESET}{Colors.DIM}{'░' * empty}{Colors.RESET}"
    return f"[{bar}]"


def cmd_status(args):
    """Show status for user(s)."""
    user = getattr(args, 'user', None)
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)

    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        print("Try: sudo playtimed status", file=sys.stderr)
        sys.exit(1)

    if user:
        users = [user]
    else:
        users = db.get_all_monitored_users()
        if not users:
            print("No monitored users configured.")
            print(f"Add users with: {Colors.info('sudo playtimed user add <username>')}")
            return

    print(Colors.header("📊 Screen Time Status") + f" - {date.today().isoformat()}")
    print()
    print(f"{Colors.bold('User'):<20} {Colors.bold('Window'):<14} "
          f"{Colors.bold('Rule'):<12} {Colors.bold('Used'):<12} {'Progress':<14}")
    print(Colors.dim("─" * 76))

    rows = [_get_user_status_row(db, u) for u in users]

    for row in rows:
        if row['state'] == 'restricted':
            rule = Colors.warn('IXL only')
            bar, pct_str = '', ''
        elif not row['capped']:
            rule = Colors.ok('uncapped')
            bar, pct_str = '', ''
        else:
            rule = 'capped'
            pct = row['pct']
            bar = _progress_bar(pct)
            pct_str = (Colors.error(f"{pct:>3}%") if pct >= 90
                       else Colors.warn(f"{pct:>3}%") if pct >= 70
                       else f"{pct:>3}%")

        print(f"{Colors.bold(row['user']):<20} {row['window']:<14} "
              f"{rule:<12} {row['used']:<12} {bar} {pct_str}")

    print()
    print(Colors.dim("This window:"))
    for row in rows:
        if row['state'] == 'restricted':
            print(f"  {row['user']}: {row['window']} — restricted to the "
                  f"always-allowed sites")
            for a in row['allowances']:
                left = (Colors.ok(format_duration(a['left'])) if a['left']
                        else Colors.warn('nothing'))
                print(f"      {a['name']}: {left} left of {a['minutes']} min this hour")
        elif not row['capped']:
            print(f"  {row['user']}: {row['window']} — {Colors.ok('no time cap')}")
        else:
            print(f"  {row['user']}: {row['window']} — "
                  f"{Colors.ok(row['remaining'])} remaining")


def cmd_mode(args):
    """View or set daemon mode."""
    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        print("Try: sudo playtimed mode", file=sys.stderr)
        sys.exit(1)

    if args.set_mode:
        require_root(f"mode {args.set_mode}")
        try:
            db.set_daemon_mode(args.set_mode)
            print(f"Mode set to: {Colors.bold(args.set_mode)}")
            print(Colors.dim("Daemon will pick up change within ~5 minutes, or restart it."))
            # Mode decides whether browser rules are an allowlist or a
            # blocklist, so the generated policy changes with it (ADR-003).
            _resync_browser_policy(db)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        config = db.get_daemon_config()
        mode = config['mode']
        grace = config['strict_grace_seconds']

        mode_descriptions = {
            'normal': 'Monitor and enforce limits for known gaming patterns',
            'passthrough': 'Monitor only - no enforcement, no blocking',
            'strict': f'Whitelist only - unknown apps terminated after {grace}s warning',
        }

        print(Colors.header("Daemon Mode"))
        print()

        for m, desc in mode_descriptions.items():
            if m == mode:
                print(f"  {Colors.ok('●')} {Colors.bold(m):<14} {desc}")
            else:
                print(f"  {Colors.dim('○')} {m:<14} {Colors.dim(desc)}")

        print()
        print(f"Set mode: {Colors.info('sudo playtimed mode <normal|passthrough|strict>')}")


def cmd_maintenance(args):
    """Run database maintenance."""
    require_root("maintenance")

    db = ActivityDB(args.db)

    print("Running maintenance...")
    result = db.maintenance(
        events_days=args.events_days,
        sessions_days=args.sessions_days
    )

    print("\nBefore:")
    print(f"  Size: {result['before']['file_size_mb']:.2f} MB")
    print(f"  Events: {result['before']['events_count']}")
    print(f"  Sessions: {result['before']['sessions_count']}")

    print("\nDeleted:")
    for table, count in result['deleted'].items():
        print(f"  {table}: {count} rows")

    print("\nAfter:")
    print(f"  Size: {result['after']['file_size_mb']:.2f} MB")
    print(f"  Events: {result['after']['events_count']}")
    print(f"  Sessions: {result['after']['sessions_count']}")


def cmd_history(args):
    """Show daily screen time history."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = getattr(args, 'user', None)
    days = getattr(args, 'days', 7) or 7

    if user:
        users = [user]
    else:
        users = db.get_all_monitored_users()
        if not users:
            print("No monitored users configured.")
            return

    for u in users:
        summaries = db.get_history(u, days)
        if not summaries:
            print(f"No history for {u}")
            continue

        daily_limits = db.get_daily_limits(u)

        print(Colors.header(f"Screen Time History: {u}") + f" (last {days} days)")
        print()

        headers = ["Date", "Day", "Gaming", "Total", "Sessions", "Warns", "Kills"]
        rows = []
        for s in summaries:
            day = datetime.fromisoformat(s['date']) if s.get('date') else None
            day_name = day.strftime("%a") if day else ""
            gaming_mins = s.get('gaming_time', 0) // 60

            # Each row is coloured against that day's own limit — weekends and
            # weekdays have different budgets, so a single flat number would
            # mark every weekday row red.
            day_limit = daily_limits[day.weekday()] if day else 0
            gaming_str = format_duration(s.get('gaming_time', 0))
            if day_limit and gaming_mins > day_limit:
                gaming_str = Colors.error(gaming_str)
            elif day_limit and gaming_mins > day_limit * 0.8:
                gaming_str = Colors.warn(gaming_str)

            # The daemon records warnings as three separate flags; the
            # warnings_sent counter is never incremented.
            warns = sum(1 for f in ('warned_30', 'warned_15', 'warned_5') if s.get(f))

            rows.append([
                s['date'],
                day_name,
                gaming_str,
                format_duration(s.get('total_time', 0)),
                str(s.get('session_count', 0)),
                str(warns),
                str(s.get('enforcements', 0)),
            ])

        print_table(headers, rows)
        print()


def cmd_audit(args):
    """Show process termination history."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = getattr(args, 'user', None)
    days = getattr(args, 'days', 30) or 30

    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()

    with get_connection(db.db_path) as conn:
        if user:
            rows = conn.execute("""
                SELECT timestamp, user, app, details, pid
                FROM events WHERE event_type = 'terminated'
                AND user = ?
                AND timestamp >= ?
                ORDER BY timestamp DESC
            """, (user, cutoff)).fetchall()
        else:
            rows = conn.execute("""
                SELECT timestamp, user, app, details, pid
                FROM events WHERE event_type = 'terminated'
                AND timestamp >= ?
                ORDER BY timestamp DESC
            """, (cutoff,)).fetchall()

    if not rows:
        print(f"No terminations in the last {days} days.")
        return

    print(Colors.header("Termination Audit") + f" (last {days} days)")
    print()

    headers = ["Time", "User", "App", "Reason", "PID"]
    table_rows = []
    for r in rows:
        ts = r['timestamp'][:16].replace('T', ' ')
        table_rows.append([
            ts,
            r['user'],
            r['app'] or '?',
            r['details'] or '?',
            str(r['pid'] or ''),
        ])

    print_table(headers, table_rows)
    print(f"\n  Total: {Colors.bold(str(len(rows)))} terminations")


def cmd_sessions(args):
    """Show individual game sessions."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = args.user
    if not user:
        users = db.get_all_monitored_users()
        user = users[0] if users else None
    if not user:
        print("No monitored users configured.")
        return

    day = getattr(args, 'date', None)
    days = getattr(args, 'days', None)

    if day:
        sessions = db.get_sessions_for_day(user, day)
        label = day
    elif days:
        sessions = db.get_sessions_range(user, days)
        label = f"last {days} days"
    else:
        sessions = db.get_sessions_for_day(user)
        label = "today"

    if not sessions:
        print(f"No sessions for {user} ({label})")
        return

    print(Colors.header(f"Sessions: {user}") + f" ({label})")
    print()

    headers = ["Date", "App", "Start", "Duration", "End"]
    rows = []
    for s in sessions:
        start = s.get('start_time', '')
        # Parse ISO timestamp to extract date and HH:MM
        try:
            st = datetime.fromisoformat(start)
            start_time = st.strftime("%H:%M")
            start_date = st.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            start_time = start
            start_date = ""

        # Three distinct states: still running (no end recorded), closed with a
        # measured duration, or closed at a bound we can't attribute a duration
        # to (orphaned by an unclean daemon exit).
        duration = s.get('duration')
        if duration:
            dur_str = format_duration(duration)
        elif s.get('end_time'):
            dur_str = Colors.dim("unknown")
        else:
            dur_str = Colors.dim("running")

        reason = s.get('end_reason', '')
        reason_map = {'natural': Colors.ok('exit'), 'enforced': Colors.error('killed'),
                      'shutdown': Colors.dim('daemon stop'), 'orphaned': Colors.warn('orphaned'),
                      'unknown': Colors.dim('?')}
        reason_str = reason_map.get(reason, Colors.dim(reason or '-'))

        rows.append([start_date, s.get('app', '?'), start_time, dur_str, reason_str])

    print_table(headers, rows)
    print()


def cmd_report(args):
    """Show weekly summary report."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = getattr(args, 'user', None)
    days = getattr(args, 'days', 7) or 7

    if user:
        users = [user]
    else:
        users = db.get_all_monitored_users()
        if not users:
            print("No monitored users configured.")
            return

    for u in users:
        summaries = db.get_history(u, days)
        top_apps = db.get_top_apps(u, days)

        if not summaries:
            print(f"No data for {u}")
            continue

        total_gaming = sum(s.get('gaming_time', 0) for s in summaries)
        total_screen = sum(s.get('total_time', 0) for s in summaries)
        total_sessions = sum(s.get('session_count', 0) for s in summaries)
        total_enforcements = sum(s.get('enforcements', 0) for s in summaries)
        active_days = len([s for s in summaries if s.get('gaming_time', 0) > 0])
        avg_gaming = total_gaming // active_days if active_days else 0

        print(Colors.header(f"Report: {u}") + f" (last {days} days)")
        print()
        print(f"  Total gaming:     {Colors.bold(format_duration(total_gaming))}")
        print(f"  Total screen:     {format_duration(total_screen)}")
        print(f"  Active days:      {active_days}/{len(summaries)}")
        print(f"  Avg gaming/day:   {format_duration(avg_gaming)}")
        print(f"  Sessions:         {total_sessions}")
        if total_enforcements:
            print(f"  Enforcements:     {Colors.error(str(total_enforcements))}")
        print()

        if top_apps:
            print(f"  {Colors.bold('Top Apps:')}")
            for app in top_apps:
                dur = format_duration(app['total_duration']) if app['total_duration'] else '?'
                print(f"    {app['app']:<25} {app['session_count']:>3} sessions  {dur:>10}")
            print()


def cmd_heatmap(args):
    """Show activity heatmap by day and hour."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = getattr(args, 'user', None)
    days = getattr(args, 'days', 7) or 7

    if user:
        users = [user]
    else:
        users = db.get_all_monitored_users()
        if not users:
            print("No monitored users configured.")
            return

    # Intensity blocks and colors
    def heat_cell(minutes):
        if minutes == 0:
            return Colors.dim(" · ")
        elif minutes <= 15:
            return Colors.GREEN + "░░░" + Colors.RESET
        elif minutes <= 30:
            return Colors.YELLOW + "▒▒▒" + Colors.RESET
        elif minutes <= 45:
            return Colors.RED + "▓▓▓" + Colors.RESET
        else:
            return Colors.RED + Colors.BOLD + "███" + Colors.RESET

    for u in users:
        hourly = db.get_hourly_activity(u, days)
        if not hourly:
            print(f"No hourly data for {u} (data starts collecting after upgrade)")
            continue

        # Build grid: {date_str: {hour: gaming_seconds}}
        grid = {}
        for row in hourly:
            d = row['date']
            if d not in grid:
                grid[d] = {}
            grid[d][row['hour']] = row['gaming_seconds']

        # Sort dates
        sorted_dates = sorted(grid.keys())
        day_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

        print(Colors.header(f"Heatmap: {u}") + f" (last {days} days)")
        print()

        # Header row
        header = "       "
        for h in range(24):
            header += f"{h:02d}  "
        print(Colors.dim(header))

        # Top border
        print("       ┌" + "───┬" * 23 + "───┐")

        # Data rows
        for i, d in enumerate(sorted_dates):
            dt = date.fromisoformat(d)
            day_label = day_names[dt.weekday()]
            row_str = f"  {day_label}  │"
            for h in range(24):
                secs = grid[d].get(h, 0)
                mins = secs // 60
                row_str += heat_cell(mins) + "│"
            print(row_str)

            if i < len(sorted_dates) - 1:
                print("       ├" + "───┼" * 23 + "───┤")
            else:
                print("       └" + "───┴" * 23 + "───┘")

        print()
        print(f"  {Colors.dim(' · ')} 0m  "
              f"{Colors.GREEN}░░░{Colors.RESET} 1-15m  "
              f"{Colors.YELLOW}▒▒▒{Colors.RESET} 16-30m  "
              f"{Colors.RED}▓▓▓{Colors.RESET} 31-45m  "
              f"{Colors.RED}{Colors.BOLD}███{Colors.RESET} 46-60m")
        print()



def _open_db_or_exit(db_path: str, hint: str):
    try:
        return ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        print(f"Try: sudo playtimed {hint}", file=sys.stderr)
        sys.exit(1)


def cmd_windows(args):
    """Show the window schedule for a user (ADR-004)."""
    from .windows import DAY_NAMES, describe, to_spec

    db = _open_db_or_exit(getattr(args, 'db', DEFAULT_DB_PATH), "windows")

    user = getattr(args, 'user', None) or getattr(args, 'username', None)
    users = [user] if user else db.get_all_monitored_users()
    if not users:
        print("No monitored users configured.")
        return

    now = datetime.now()

    for u in users:
        windows = db.get_windows(u)
        print(Colors.header(f"🗓  Windows for {u}"))
        if not windows:
            print(Colors.warn("  none set — every hour is unscheduled"))
            print()
            continue

        seen = set()
        for day in range(7):
            todays = tuple(sorted(
                (w for w in windows if w.applies_on(day)),
                key=lambda w: w.start_hour))
            if todays in seen:
                continue
            seen.add(todays)

            same = [d for d in range(7)
                    if tuple(sorted((w for w in windows if w.applies_on(d)),
                                    key=lambda w: w.start_hour)) == todays]
            print(f"  {Colors.bold(', '.join(DAY_NAMES[d] for d in same))}")
            for w, line in zip(todays, describe(windows, day), strict=True):
                # A window spanning several day groups is listed in each;
                # mark it only in the group that holds today.
                current = now.weekday() in same and w.covers(now.weekday(), now.hour)
                marker = Colors.ok('  ← now') if current else ''
                print(f"    {line}{marker}")

        print()
        print(Colors.dim(f"  spec: {to_spec(windows)}"))
        print()


def cmd_windows_set(args):
    """Replace a user's windows from a spec string."""
    from .windows import ScheduleError, parse_spec, to_spec

    require_root("windows set")
    db = _open_db_or_exit(getattr(args, 'db', DEFAULT_DB_PATH), "windows set")

    spec = ' '.join(args.spec)
    try:
        windows = parse_spec(spec)
        db.set_windows(args.username, windows)
    except ScheduleError as e:
        print(Colors.error(f"Invalid schedule: {e}"), file=sys.stderr)
        sys.exit(1)

    print(Colors.ok(f"Set {len(windows)} windows for {args.username}"))
    print(Colors.dim(f"  {to_spec(windows)}"))
    print()
    print("The daemon picks this up on its next poll.")
    print(Colors.dim("Browser rules follow the window; run "
                     "'playtimed browser-policy --sync' to write them now."))


def cmd_windows_preset(args):
    """Apply a named window preset."""
    from .windows import PRESETS, to_spec

    require_root("windows preset")
    db = _open_db_or_exit(getattr(args, 'db', DEFAULT_DB_PATH), "windows preset")

    if args.preset not in PRESETS:
        print(Colors.error(f"Unknown preset {args.preset!r}; "
                           f"known: {', '.join(PRESETS)}"), file=sys.stderr)
        sys.exit(1)

    windows = PRESETS[args.preset]()
    db.set_windows(args.username, windows)
    print(Colors.ok(f"Applied preset {args.preset!r} to {args.username}"))
    print(Colors.dim(f"  {to_spec(windows)}"))


def _is_account(name: str) -> bool:
    """Whether this machine has a login by this name to monitor."""
    import pwd
    try:
        pwd.getpwnam(name)
    except KeyError:
        return False
    return True


def _editor_command() -> list[str] | None:
    """The editor to open: $VISUAL, then $EDITOR, then whatever is installed."""
    import shlex
    import shutil

    for var in ('VISUAL', 'EDITOR'):
        value = os.environ.get(var, '').strip()
        if value:
            try:
                return shlex.split(value)
            except ValueError as e:
                print(Colors.error(f"Cannot read ${var} ({value!r}): {e}"), file=sys.stderr)
                return None
    for name in ('nano', 'vim', 'vi'):
        if shutil.which(name):
            return [name]
    print(Colors.error("No editor found. Set EDITOR, or use 'playtimed windows set'."),
          file=sys.stderr)
    return None


def _run_editor(text: str) -> str | None:
    """Open text in the editor and return what was saved, or None if it failed."""
    import subprocess
    import tempfile

    command = _editor_command()
    if command is None:
        return None
    with tempfile.NamedTemporaryFile('w', prefix='playtimed-windows-',
                                     suffix='.txt', delete=False) as f:
        f.write(text)
        path = f.name
    try:
        result = subprocess.run([*command, path], check=False)
        if result.returncode != 0:
            return None
        return Path(path).read_text()
    except OSError as e:
        print(Colors.error(f"Cannot run {command[0]}: {e}"), file=sys.stderr)
        return None
    finally:
        os.unlink(path)


def edit_windows(db, user: str, run_editor=_run_editor) -> bool:
    """Edit a user's windows as text until they parse, then store them.

    A refused edit reopens with the reason at the top. Leaving a refused file
    unchanged gives up rather than looping, so quitting the editor always
    ends the session. Returns whether anything was stored.
    """
    from .windows import (
        ScheduleError,
        editor_text,
        parse_spec,
        spec_from_editor_text,
        with_editor_error,
    )

    current = db.get_windows(user)
    text = editor_text(user, current)
    while True:
        edited = run_editor(text)
        if edited is None:
            print("The editor did not finish; nothing changed.")
            return False
        spec = spec_from_editor_text(edited)
        if spec is None:
            print("No windows in the file; nothing changed.")
            return False
        try:
            windows = parse_spec(spec)
        except ScheduleError as e:
            if edited == text:
                print(Colors.error(f"Invalid schedule: {e}"), file=sys.stderr)
                print("Nothing changed.", file=sys.stderr)
                return False
            text = with_editor_error(edited, str(e))
            continue
        if to_spec(windows) == to_spec(current):
            print("No changes.")
            return False
        db.set_windows(user, windows)
        print(Colors.ok(f"Set {len(windows)} windows for {user}"))
        print(Colors.dim(f"  {to_spec(windows)}"))
        print("The daemon picks this up on its next poll.")
        return True


def cmd_windows_edit(args):
    """Open a user's windows in a text editor."""
    require_root("windows edit")
    db = _open_db_or_exit(getattr(args, 'db', DEFAULT_DB_PATH), "windows edit")

    if not db.get_user_limits(args.username):
        print(Colors.error(f"No user '{args.username}'. "
                           f"Add one with 'playtimed user add {args.username}'."),
              file=sys.stderr)
        sys.exit(1)
    edit_windows(db, args.username)


def cmd_schedule(args):
    """Show the schedule. Windows are what enforcement reads (ADR-004)."""
    cmd_windows(args)


def _legacy_schedule_removed(action: str):
    """Refuse an edit to the grid that no longer drives anything.

    The grid and `daily_limits` still exist so a downgrade finds its
    configuration, but nothing reads them. Editing them would produce a
    schedule that displays one thing and enforces another, which is the
    drift ADR-003 was written to avoid.
    """
    print(Colors.error(f"'schedule {action}' no longer changes what is enforced."),
          file=sys.stderr)
    print(file=sys.stderr)
    print("Schedules are windows now (ADR-004). Use:", file=sys.stderr)
    print(Colors.info("  playtimed windows edit <user>"), file=sys.stderr)
    print(Colors.info("  playtimed windows set <user> "
                      "'mon-fri 0-15 restricted; mon-fri 15-18 open:60'"),
          file=sys.stderr)
    print(Colors.info("  playtimed windows preset <user> school"), file=sys.stderr)
    print(Colors.info("  playtimed windows show <user>"), file=sys.stderr)
    sys.exit(1)


def cmd_schedule_export(args):
    """Export schedules as JSON for backup or transfer."""
    db_path = getattr(args, 'db', DEFAULT_DB_PATH)
    try:
        db = ActivityDB(db_path)
    except Exception:
        print(f"Error: Cannot access database at {db_path}", file=sys.stderr)
        sys.exit(1)

    user = getattr(args, 'username', None)
    if user:
        users = [user]
    else:
        users = db.get_all_monitored_users()

    data = {}
    for u in users:
        limits = db.get_user_limits(u)
        if not limits:
            continue
        data[u] = {"windows": to_spec(db.get_windows(u))}

    print(json.dumps(data, indent=2))


def cmd_schedule_import(args):
    """Apply windows from a file `schedule export` wrote.

    Every entry is parsed before any is stored, so a file with one bad entry
    changes nothing. A user the file names is added if this machine has the
    account but does not monitor it yet.
    """
    from .windows import ScheduleError, parse_spec

    require_root("schedule import")
    db = _open_db_or_exit(getattr(args, 'db', DEFAULT_DB_PATH), "schedule import")

    try:
        data = json.loads(Path(args.file).read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(Colors.error(f"Cannot read {args.file}: {e}"), file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict) or not data:
        print(Colors.error(f"{args.file} holds no users"), file=sys.stderr)
        sys.exit(1)

    parsed, problems = {}, []
    for user, entry in data.items():
        spec = entry.get('windows') if isinstance(entry, dict) else None
        if not isinstance(spec, str):
            problems.append(f"{user}: no 'windows' spec (a grid export from "
                            f"0.5 or earlier cannot be imported)")
            continue
        if not spec.strip():
            problems.append(f"{user}: the 'windows' spec is empty")
            continue
        if not _is_account(user):
            # Any monitored user's restricted window makes the whole machine
            # strict, so a name with no login here would lock everyone else.
            problems.append(f"{user}: no such account on this machine")
            continue
        try:
            parsed[user] = parse_spec(spec)
        except ScheduleError as e:
            problems.append(f"{user}: {e}")

    if problems:
        print(Colors.error("Nothing imported:"), file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        sys.exit(1)

    for user, windows in parsed.items():
        if not db.get_user_limits(user):
            db.set_user_limits(user)
        db.set_windows(user, windows)
        print(Colors.ok(f"Set {len(windows)} windows for {user}"))


def format_runtime(seconds: int) -> str:
    """Format runtime as human-readable."""
    if seconds < 60:
        return f"{seconds}s"
    elif seconds < 3600:
        return f"{seconds // 60}m"
    else:
        hours = seconds // 3600
        mins = (seconds % 3600) // 60
        return f"{hours}h{mins}m" if mins else f"{hours}h"


def cmd_patterns(args):
    """List or manage process patterns."""
    if args.action in ("add", "disable", "enable", "delete"):
        require_root(f"patterns {args.action}")
    if args.action == "allowance" and (args.name or args.clear):
        require_root("patterns allowance")
    if args.action == "note" and hasattr(args, 'text') and args.text:
        require_root("patterns note")

    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        print(f"Try: sudo playtimed patterns {args.action}", file=sys.stderr)
        sys.exit(1)

    if args.action == "list":
        # Show all patterns with full state info
        patterns = db.get_all_patterns()
        if not patterns:
            print("No patterns configured.")
            return

        print(Colors.header("Patterns"))
        print()
        print(f"{Colors.bold('ID'):<6} {Colors.bold('Type'):<16} {Colors.bold('State'):<12} {Colors.bold('Category'):<12} {Colors.bold('Owner'):<10} {Colors.bold('Name'):<20} {Colors.bold('Runtime'):<10}")
        print(Colors.dim("─" * 95))

        state_colors = {
            'active': Colors.GREEN,
            'discovered': Colors.YELLOW,
            'ignored': Colors.DIM,
            'disallowed': Colors.RED,
        }

        for p in patterns:
            state = p.get('monitor_state', 'active')
            category = p.get('category') or '-'
            owner = p.get('owner') or '*'
            runtime = format_runtime(p.get('total_runtime_seconds', 0))
            enabled = "" if p['enabled'] else Colors.dim(" (off)")

            # Format pattern type
            pattern_type = p.get('pattern_type', 'process')
            browser = p.get('browser')
            if pattern_type == 'browser_domain' and browser:
                type_str = f"browser:{browser}"
            else:
                type_str = pattern_type

            state_color = state_colors.get(state, '')
            state_str = f"{state_color}{state}{Colors.RESET}"

            allowance = Colors.dim(f" [{p['allowance']}]") if p.get('allowance') else ""
            print(f"{p['id']:<6} {type_str:<16} {state_str:<12} {category:<12} {owner:<10} {p['name']:<20} {runtime:<10}{enabled}{allowance}")

        print()
        print(Colors.dim("Pattern details: playtimed patterns show <id>"))

    elif args.action == "add":
        pattern_id = db.add_pattern(
            pattern=args.pattern,
            name=args.name,
            category=args.category,
            cpu_threshold=args.cpu_threshold or 5.0,
            notes=args.notes
        )
        print(f"Added pattern {pattern_id}: {args.name}")

    elif args.action == "disable":
        db.update_pattern(args.id, enabled=0)
        print(f"Disabled pattern {args.id}")

    elif args.action == "enable":
        db.update_pattern(args.id, enabled=1)
        print(f"Enabled pattern {args.id}")

    elif args.action == "delete":
        db.delete_pattern(args.id)
        print(f"Deleted pattern {args.id}")

    elif args.action == "allowance":
        from .windows import ALLOWANCE_NAME_RE

        pattern = db.get_pattern_by_id(args.id)
        if not pattern:
            print(f"Pattern {args.id} not found.", file=sys.stderr)
            sys.exit(1)

        if args.clear:
            db.set_pattern_allowance(args.id, None)
            print(f"Pattern {args.id} ({pattern['name']}) no longer draws on an allowance")
        elif not args.name:
            current = pattern.get('allowance')
            print(f"Pattern {args.id} ({pattern['name']}) draws on: "
                  f"{current or Colors.dim('no allowance')}")
            return
        else:
            name = args.name.lower()
            if not ALLOWANCE_NAME_RE.match(name):
                print(Colors.error(f"Allowance name {args.name!r} must be lowercase "
                                   "letters, digits, '_' or '-'"), file=sys.stderr)
                sys.exit(1)
            if (pattern.get('category') or '').lower() == 'gaming':
                # A restricted window closes games before any ration is read,
                # and a gaming domain never enters the allowlist (ADR-003).
                print(Colors.error(f"Pattern {args.id} ({pattern['name']}) is a gaming "
                                   "pattern; a restricted window shuts games out before "
                                   "an allowance could admit one"), file=sys.stderr)
                sys.exit(1)
            db.set_pattern_allowance(args.id, name)
            print(f"Pattern {args.id} ({pattern['name']}) draws on allowance {name!r}")
            print(Colors.dim(f"  Grant it in a restricted window: "
                             f"playtimed windows set <user> '... restricted {name}=5'"))
        _resync_browser_policy(db, args.id)

    elif args.action == "note":
        pattern = db.get_pattern_by_id(args.id)
        if not pattern:
            print(f"Pattern {args.id} not found.", file=sys.stderr)
            sys.exit(1)

        if args.text:
            # Set notes
            db.set_pattern_notes(args.id, args.text)
            print(f"Set notes on pattern {args.id} ({pattern['name']})")
        else:
            # View pattern details including notes
            pattern_type = pattern.get('pattern_type', 'process')
            browser = pattern.get('browser')
            type_str = f"browser:{browser}" if pattern_type == 'browser_domain' and browser else pattern_type

            print(f"{Colors.bold('Pattern')} #{pattern['id']}: {pattern['name']}")
            print(f"  {Colors.dim('Type:')}     {type_str}")
            print(f"  {Colors.dim('Pattern:')}  {pattern['pattern']}")
            print(f"  {Colors.dim('State:')}    {pattern['monitor_state']}")
            print(f"  {Colors.dim('Category:')} {pattern.get('category') or '-'}")
            print(f"  {Colors.dim('Owner:')}    {pattern.get('owner') or '*'}")
            if pattern.get('allowance'):
                print(f"  {Colors.dim('Allowance:')} {pattern['allowance']}")
            if pattern_type == 'process':
                print(f"  {Colors.dim('CPU:')}      {pattern['cpu_threshold']}%")
                print(f"  {Colors.dim('Runs:')}     {pattern.get('unique_pid_count', 0)}")
            print(f"  {Colors.dim('Runtime:')}  {format_runtime(pattern.get('total_runtime_seconds', 0))}")
            if pattern.get('discovered_cmdline'):
                print(f"  {Colors.dim('Cmdline:')}  {pattern['discovered_cmdline']}")
            print()
            if pattern.get('notes'):
                print(f"{Colors.bold('Notes:')}")
                print(pattern['notes'])
            else:
                print(Colors.dim("No notes set."))


def _resync_browser_policy(db, pattern_id: int | None = None):
    """Rewrite browser policy files after a change that could affect them.

    Skipped for process patterns, which the daemon enforces directly, and for
    a non-root caller, who has nothing to write with.
    """
    if pattern_id is not None:
        pattern = db.get_pattern_by_id(pattern_id)
        if not pattern or pattern.get('pattern_type') != 'browser_domain':
            return

    if os.geteuid() != 0:
        print(Colors.dim("Not root - browser policy not updated."))
        return

    actions = browser_policy.sync(db)
    for action in actions:
        print(Colors.dim(f"  {action}"))
    if any(a.startswith('wrote') for a in actions):
        print(Colors.dim("Chrome applies this on its next launch or policy refresh."))


def cmd_discover(args):
    """Manage process discovery."""
    if args.action in ("promote", "ignore", "disallow", "config"):
        require_root(f"discover {args.action}")

    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        print(f"Try: sudo playtimed discover {args.action}", file=sys.stderr)
        sys.exit(1)

    if args.action == "list":
        # Show discovered patterns awaiting review
        discovered = db.get_patterns_by_state('discovered')
        if not discovered:
            print(Colors.info("No discovered patterns awaiting review."))
            print("\nRun the daemon to discover high-CPU processes and browser domains automatically.")
            return

        print(Colors.header("👀 Discovered") + " (awaiting review)")
        print()
        print(f"{Colors.bold('ID'):<6} {Colors.bold('Type'):<16} {Colors.bold('Owner'):<10} {Colors.bold('Name'):<25} {Colors.bold('Runtime'):<10} {Colors.bold('Last Seen'):<20}")
        print(Colors.dim("─" * 90))

        for p in discovered:
            owner = p.get('owner') or '*'
            runtime = format_runtime(p.get('total_runtime_seconds', 0))
            last_seen = p.get('last_seen', '')[:16].replace('T', ' ') if p.get('last_seen') else '-'

            # Format pattern type
            pattern_type = p.get('pattern_type', 'process')
            browser = p.get('browser')
            if pattern_type == 'browser_domain' and browser:
                type_str = f"browser:{browser}"
            else:
                type_str = pattern_type

            print(f"{Colors.warn(p['id']):<6} {type_str:<16} {owner:<10} {Colors.bold(p['name']):<25} {runtime:<10} {Colors.dim(last_seen):<20}")

        print()
        print(Colors.dim("Actions:"))
        print(f"  {Colors.ok('promote')} <id> gaming      - Monitor as gaming (counts against limit)")
        print(f"  {Colors.ok('promote')} <id> educational - Track as educational (IXL, etc.)")
        print(f"  {Colors.dim('ignore')} <id>            - Ignore (not tracked)")
        print(f"  {Colors.error('disallow')} <id>         - Block (terminate on sight)")

    elif args.action == "promote":
        name = getattr(args, 'name', None)
        db.set_pattern_state(args.id, 'active', category=args.category, name=name)
        msg = f"Promoted pattern {args.id} to active monitoring (category: {args.category})"
        if name:
            msg += f" as '{name}'"
        print(msg)
        _resync_browser_policy(db, args.id)

    elif args.action == "ignore":
        db.set_pattern_state(args.id, 'ignored')
        print(f"Marked pattern {args.id} as ignored")
        _resync_browser_policy(db, args.id)

    elif args.action == "disallow":
        pattern = db.get_pattern_by_id(args.id)
        db.set_pattern_state(args.id, 'disallowed')
        if pattern and pattern.get('pattern_type') == 'browser_domain':
            print(f"Marked domain {args.id} as disallowed (blocked by browser policy)")
        else:
            print(f"Marked pattern {args.id} as disallowed (will be terminated on detection)")
        _resync_browser_policy(db, args.id)

    elif args.action == "config":
        if args.key and args.value:
            db.set_discovery_config(args.key, args.value)
            print(f"Set {args.key} = {args.value}")
        else:
            config = db.get_discovery_config()
            print("Discovery configuration:")
            print(f"  enabled:              {config['enabled']}")
            print(f"  cpu_threshold:        {config['cpu_threshold']}%")
            print(f"  sample_window_seconds: {config['sample_window_seconds']}")
            print(f"  min_samples:          {config['min_samples']}")


def cmd_browser_policy(args):
    """Show or write the browser managed-policy files."""
    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        sys.exit(1)

    mode = db.get_effective_mode()
    stored = db.get_daemon_mode()
    patterns = db.get_browser_patterns(include_all_states=True)
    withheld = browser_policy.withheld_domains(db) if mode == 'strict' else frozenset()
    permitted, blocked = browser_policy.partition_domains(patterns, withheld)
    plans = browser_policy.plan_policies(mode, patterns, withheld=withheld)

    print(Colors.header("Browser Policy"))
    print()
    origin = "" if mode == stored else Colors.dim(f"  (this hour's window; stored override is {stored})")
    print(f"  Mode:      {Colors.bold(mode)}{origin}")
    print(f"  Permitted: {', '.join(permitted) if permitted else Colors.dim('none')}")
    print(f"  Blocked:   {', '.join(blocked) if blocked else Colors.dim('none')}")
    if withheld:
        print(f"  Withheld:  {', '.join(sorted(withheld))}"
              + Colors.dim("  (allowance spent or not granted this hour)"))
    print()

    if not plans:
        print(Colors.dim("  No browser with a managed-policy directory was found."))
        return

    for plan in plans:
        label = Colors.error('remove') if plan.removes else Colors.ok('write')
        print(f"  {label} {plan.path}")
        if not plan.removes:
            for line in plan.render().rstrip().splitlines():
                print(Colors.dim(f"      {line}"))
    print()

    if not args.sync:
        print(f"Apply with: {Colors.info('sudo playtimed browser-policy --sync')}")
        return

    require_root("browser-policy --sync")
    for action in browser_policy.apply_plans(plans):
        print(f"  {action}")
    print()
    print(Colors.dim("Chrome applies this on its next launch or policy refresh."))


def cmd_message(args):
    """Manage and test message templates."""
    if args.action == "add":
        require_root("message add")

    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        sys.exit(1)

    if args.action == "list":
        templates = db.get_all_templates()
        if not templates:
            print("No templates found.")
            return

        # Group by intention
        by_intention = {}
        for t in templates:
            intention = t['intention']
            if intention not in by_intention:
                by_intention[intention] = []
            by_intention[intention].append(t)

        print(Colors.header("Message Templates"))
        print()

        for intention in sorted(by_intention.keys()):
            variants = by_intention[intention]
            enabled_count = sum(1 for v in variants if v['enabled'])
            print(f"{Colors.bold(intention)} ({enabled_count}/{len(variants)} enabled)")
            for v in variants:
                status = Colors.ok("●") if v['enabled'] else Colors.dim("○")
                urgency = v['urgency']
                urgency_color = Colors.RED if urgency == 'critical' else Colors.YELLOW if urgency == 'normal' else Colors.DIM
                print(f"  {status} [{v['id']}] {v['title']} "
                      f"{urgency_color}{urgency}{Colors.RESET}")
                print(f"      {Colors.dim(v['body'][:60])}{'...' if len(v['body']) > 60 else ''}")
            print()

    elif args.action == "test":
        # Send a test notification for the given intention
        router = MessageRouter(db)
        ctx = MessageContext(
            user=args.user or "test_user",
            process=args.process or "TestGame",
            time_left=args.time_left or 30,
            time_used=60,
            time_limit=120,
            grace_seconds=30,
            mode="normal",
        )
        notification_id, backend = router.send(args.intention, ctx)
        print(f"Sent '{args.intention}' notification via {backend} (id: {notification_id})")

        # Show what was sent
        recent = db.get_recent_messages(limit=1)
        if recent:
            msg = recent[0]
            print(f"\n{Colors.bold('Title:')} {msg['rendered_title']}")
            print(f"{Colors.bold('Body:')} {msg['rendered_body']}")

    elif args.action == "add":
        template_id = db.add_template(
            intention=args.intention,
            title=args.title,
            body=args.body,
            icon=args.icon or 'dialog-information',
            urgency=args.urgency or 'normal',
        )
        print(f"Added template {template_id} for intention '{args.intention}'")


def cmd_user(args):
    """Manage monitored users. Their schedules are windows (ADR-004)."""
    from .windows import PRESETS, ScheduleError, describe, parse_spec, window_for

    if args.action in ("add", "edit", "disable", "enable"):
        require_root(f"user {args.action}")

    try:
        db = ActivityDB(args.db)
    except Exception:
        print(f"Error: Cannot access database at {args.db}", file=sys.stderr)
        print(f"Try: sudo playtimed user {args.action}", file=sys.stderr)
        sys.exit(1)

    if args.action == "list":
        users = db.list_users()
        if not users:
            print("No users configured. Add one with 'playtimed user add <name>'.")
            return
        now = datetime.now()
        for user, enabled in users:
            state = Colors.ok('monitored') if enabled else Colors.dim('disabled')
            windows = db.get_windows(user)
            current = window_for(windows, now.weekday(), now.hour)
            if current is None:
                detail = Colors.warn('no window this hour')
            else:
                detail = 'now ' + ' '.join(describe([current], now.weekday())[0].split())
            print(f"{Colors.bold(user):<20} {state}  {detail}")
        print()
        print(Colors.dim("Full schedule: playtimed windows show <user>"))

    elif args.action == "add":
        legacy = [flag for flag, value in (
            ('--gaming-limit', args.gaming_limit),
            ('--daily-total', args.daily_total),
            ('--weekday-start', args.weekday_start),
            ('--weekday-end', args.weekday_end),
            ('--weekend-start', args.weekend_start),
            ('--weekend-end', args.weekend_end),
        ) if value is not None]
        if legacy:
            verb = 'changes' if len(legacy) == 1 else 'change'
            print(Colors.error(f"{', '.join(legacy)} no longer {verb} what is enforced."),
                  file=sys.stderr)
            print("Give the schedule as windows instead:", file=sys.stderr)
            print(Colors.info(f"  playtimed user add {args.username} "
                              "--windows 'mon-fri 16-21 open:120; sat-sun 9-22 open:360'"),
                  file=sys.stderr)
            print(Colors.info(f"  playtimed user add {args.username} --preset school"),
                  file=sys.stderr)
            sys.exit(1)

        if not _is_account(args.username):
            print(Colors.error(f"No account '{args.username}' on this machine."),
                  file=sys.stderr)
            sys.exit(1)
        try:
            windows = parse_spec(args.windows) if args.windows is not None else None
        except ScheduleError as e:
            print(Colors.error(f"Invalid schedule: {e}"), file=sys.stderr)
            sys.exit(1)
        if windows is not None and not args.windows.strip():
            print(Colors.error("--windows is empty"), file=sys.stderr)
            sys.exit(1)

        existed = db.get_user_limits(args.username) is not None
        if not existed:
            db.set_user_limits(args.username)
        if windows is None and (args.preset or not db.get_windows(args.username)):
            windows = PRESETS[args.preset or 'school']()
        if windows is not None:
            db.set_windows(args.username, windows)

        if not existed:
            print(f"Added {args.username}")
        elif windows is not None:
            print(f"Replaced {args.username}'s windows")
        else:
            print(f"{args.username} is already monitored; windows unchanged")
        print()
        args.user = args.username
        cmd_windows(args)
        print(f"Change it with 'playtimed windows edit {args.username}'.")

    elif args.action == "edit":
        if not db.get_user_limits(args.username):
            print(f"No user '{args.username}'. Use 'user add' first.", file=sys.stderr)
            sys.exit(1)
        edit_windows(db, args.username)

    elif args.action == "disable":
        db.set_user_limits(args.username, enabled=0)
        print(f"Disabled monitoring for {args.username}")

    elif args.action == "enable":
        db.set_user_limits(args.username, enabled=1)
        print(f"Enabled monitoring for {args.username}")


def main():
    examples = """
Examples:
  # First-time setup: add a user on the school preset
  playtimed user add anders

  # Or give the schedule as windows: '<days> <start>-<end> <mode>[:budget]'
  playtimed user add anders --windows 'mon-fri 16-21 open:120; sat-sun 9-22 open:360'

  # Change the schedule in a text editor
  playtimed windows edit anders

  # Check current status
  playtimed status

  # Add a game pattern to monitor
  playtimed patterns add "factorio" "Factorio" gaming --cpu-threshold 10

  # List ALL patterns (active, discovered, ignored, disallowed)
  playtimed patterns list

  # Review discovered high-CPU applications
  playtimed discover list

  # Promote a discovered app to gaming monitoring
  playtimed discover promote 5 gaming

  # Ignore a discovered app (e.g., it's not a game)
  playtimed discover ignore 6

  # Block an app entirely (terminates on detection)
  playtimed discover disallow 7

  # View/adjust discovery settings
  playtimed discover config
  playtimed discover config cpu_threshold 30

  # Run the daemon (usually via systemd)
  playtimed run

  # View pattern details / set notes on a pattern
  playtimed patterns note 5
  playtimed patterns note 5 "This is Minecraft Java edition"
"""
    parser = argparse.ArgumentParser(
        description="Claude-powered screen time daemon",
        epilog=examples,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Path to database")
    subparsers = parser.add_subparsers(dest="command")

    # Run daemon
    run_parser = subparsers.add_parser("run", help="Run the daemon")
    run_parser.add_argument("-c", "--config", default=DEFAULT_CONFIG,
                           help="Path to config file")

    # Status command
    status_parser = subparsers.add_parser("status", help="Show screen time status")
    status_parser.add_argument("user", nargs="?", help="User to check (default: current)")

    # Maintenance command
    maint_parser = subparsers.add_parser("maintenance", help="Run database maintenance")
    maint_parser.add_argument("--events-days", type=int, default=30,
                              help="Keep events for this many days")
    maint_parser.add_argument("--sessions-days", type=int, default=90,
                              help="Keep sessions for this many days")

    # History command
    history_parser = subparsers.add_parser("history", help="Show daily screen time history")
    history_parser.add_argument("user", nargs="?", help="User to check (default: all)")
    history_parser.add_argument("--days", type=int, default=7, help="Number of days (default: 7)")

    # Sessions command
    sessions_parser = subparsers.add_parser("sessions", help="Show individual game sessions")
    sessions_parser.add_argument("user", nargs="?", help="User to check")
    sessions_parser.add_argument("--date", help="Specific date (YYYY-MM-DD)")
    sessions_parser.add_argument("--days", type=int, help="Last N days")

    # Audit command
    audit_parser = subparsers.add_parser("audit", help="Show process termination history")
    audit_parser.add_argument("user", nargs="?", help="User to check (default: all)")
    audit_parser.add_argument("--days", type=int, default=30, help="Number of days (default: 30)")

    # Report command
    report_parser = subparsers.add_parser("report", help="Show weekly summary report")
    report_parser.add_argument("user", nargs="?", help="User to check (default: all)")
    report_parser.add_argument("--days", type=int, default=7, help="Number of days (default: 7)")

    # Heatmap command
    heatmap_parser = subparsers.add_parser("heatmap", help="Show activity heatmap by day/hour")
    heatmap_parser.add_argument("user", nargs="?", help="User to check (default: all)")
    heatmap_parser.add_argument("--days", type=int, default=7, help="Number of days (default: 7)")

    # Schedule command
    schedule_parser = subparsers.add_parser(
        "schedule", help="Show, export or import window schedules")
    schedule_sub = schedule_parser.add_subparsers(dest="action")

    for name in ("show", "view"):
        schedule_show = schedule_sub.add_parser(name, help="Show windows")
        schedule_show.add_argument("user", nargs="?", help="User (default: all)")

    schedule_set = schedule_sub.add_parser(
        "set", help="Removed: the grid syntax. Use 'windows set'")
    schedule_set.add_argument("username", help="Username")
    schedule_set.add_argument("spec", nargs="+", help=argparse.SUPPRESS)

    schedule_edit = schedule_sub.add_parser(
        "edit", help="Edit windows in a text editor (same as 'windows edit')")
    schedule_edit.add_argument("username", help="Username")

    schedule_export = schedule_sub.add_parser("export", help="Export windows as JSON")
    schedule_export.add_argument("username", nargs="?", help="User (default: all)")

    schedule_import = schedule_sub.add_parser(
        "import", help="Apply windows from a JSON file 'schedule export' wrote")
    schedule_import.add_argument("file", help="JSON file to import")

    # Window schedule command (ADR-004)
    windows_parser = subparsers.add_parser(
        "windows", help="View or set window schedules")
    windows_sub = windows_parser.add_subparsers(dest="action")

    windows_show = windows_sub.add_parser("show", help="Show windows (default)")
    windows_show.add_argument("user", nargs="?", help="User (default: all)")

    windows_set = windows_sub.add_parser("set", help="Replace a user's windows")
    windows_set.add_argument("username", help="Username")
    windows_set.add_argument(
        "spec", nargs="+",
        help="'<days> <start>-<end> <mode>[:budget][/all] [<name>=<minutes>...]', "
             "semicolon-separated. A restricted window may grant allowances of "
             "minutes per hour to patterns carrying that name. "
             "Example: 'mon-fri 0-15 restricted discord=5; mon-fri 15-18 open:60'")

    windows_edit = windows_sub.add_parser(
        "edit", help="Edit a user's windows in a text editor ($EDITOR)")
    windows_edit.add_argument("username", help="Username")

    windows_preset = windows_sub.add_parser("preset", help="Apply a named preset")
    windows_preset.add_argument("username", help="Username")
    windows_preset.add_argument("preset", choices=["school"], help="Preset name")

    # Mode command
    mode_parser = subparsers.add_parser("mode", help="View or set daemon mode")
    mode_parser.add_argument("set_mode", nargs="?", choices=["normal", "passthrough", "strict"],
                             help="Mode to set (normal, passthrough, strict)")

    # Browser policy
    policy_parser = subparsers.add_parser(
        "browser-policy", help="Show or write browser managed-policy files")
    policy_parser.add_argument("--sync", action="store_true",
                               help="Write the policy files (requires root)")

    # Pattern management
    pattern_parser = subparsers.add_parser("patterns", help="Manage process patterns")
    pattern_sub = pattern_parser.add_subparsers(dest="action")

    pattern_sub.add_parser("list", help="List all patterns")

    add_pat = pattern_sub.add_parser("add", help="Add a pattern")
    add_pat.add_argument("pattern", help="Regex pattern")
    add_pat.add_argument("name", help="Display name")
    add_pat.add_argument("category", choices=["gaming", "launcher", "productive", "educational", "creative"])
    add_pat.add_argument("--cpu-threshold", type=float, help="Min CPU%% to count")
    add_pat.add_argument("--notes", help="Notes about this pattern")

    dis_pat = pattern_sub.add_parser("disable", help="Disable a pattern")
    dis_pat.add_argument("id", type=int, help="Pattern ID")

    en_pat = pattern_sub.add_parser("enable", help="Enable a pattern")
    en_pat.add_argument("id", type=int, help="Pattern ID")

    del_pat = pattern_sub.add_parser("delete", help="Delete a pattern")
    del_pat.add_argument("id", type=int, help="Pattern ID")

    allow_pat = pattern_sub.add_parser(
        "allowance", help="Attach a pattern to a named allowance (ADR-005)")
    allow_pat.add_argument("id", type=int, help="Pattern ID")
    allow_pat.add_argument("name", nargs="?", help="Allowance name (omit to view)")
    allow_pat.add_argument("--clear", action="store_true", help="Detach the pattern")

    note_pat = pattern_sub.add_parser("note", help="View or set notes on a pattern")
    note_pat.add_argument("id", type=int, help="Pattern ID")
    note_pat.add_argument("text", nargs="?", help="Note text (omit to view)")

    # Discovery management
    discover_parser = subparsers.add_parser("discover", help="Manage process discovery")
    discover_sub = discover_parser.add_subparsers(dest="action")

    discover_sub.add_parser("list", help="List discovered processes awaiting review")

    promote_disc = discover_sub.add_parser("promote", help="Promote to active monitoring")
    promote_disc.add_argument("id", type=int, help="Pattern ID")
    promote_disc.add_argument("category", choices=["gaming", "launcher", "productive", "educational", "creative"],
                              help="Category for monitoring")
    promote_disc.add_argument("--name", help="Display name (e.g., 'YouTube' instead of 'youtube.com')")

    ignore_disc = discover_sub.add_parser("ignore", help="Mark as ignored")
    ignore_disc.add_argument("id", type=int, help="Pattern ID")

    disallow_disc = discover_sub.add_parser("disallow", help="Mark as disallowed (terminate on sight)")
    disallow_disc.add_argument("id", type=int, help="Pattern ID")

    config_disc = discover_sub.add_parser("config", help="View/set discovery configuration")
    config_disc.add_argument("key", nargs="?", help="Config key to set")
    config_disc.add_argument("value", nargs="?", help="Value to set")

    # Message management
    message_parser = subparsers.add_parser("message", help="Manage message templates")
    message_sub = message_parser.add_subparsers(dest="action")

    message_sub.add_parser("list", help="List all message templates")

    test_msg = message_sub.add_parser("test", help="Send a test notification")
    test_msg.add_argument("intention", help="Message intention to test (e.g., process_start, time_warning_30)")
    test_msg.add_argument("--user", help="Test user name (default: test_user)")
    test_msg.add_argument("--process", help="Test process name (default: TestGame)")
    test_msg.add_argument("--time-left", type=int, help="Test time left in minutes (default: 30)")

    add_msg = message_sub.add_parser("add", help="Add a custom template")
    add_msg.add_argument("intention", help="Message intention")
    add_msg.add_argument("title", help="Notification title (supports {var} placeholders)")
    add_msg.add_argument("body", help="Notification body (supports {var} placeholders)")
    add_msg.add_argument("--icon", help="Icon name (default: dialog-information)")
    add_msg.add_argument("--urgency", choices=["low", "normal", "critical"], help="Urgency level (default: normal)")

    # User management
    user_parser = subparsers.add_parser("user", help="Manage monitored users")
    user_sub = user_parser.add_subparsers(dest="action")

    user_sub.add_parser("list", help="List monitored users")

    add_user = user_sub.add_parser(
        "add", help="Add a user to monitor, or replace an existing user's windows",
        description="Add a user to monitor. A new user starts on the school preset "
                    "unless --windows or --preset says otherwise; an existing user "
                    "keeps their windows unless one of them is given.")
    add_user.add_argument("username", help="Username to monitor")
    schedule_choice = add_user.add_mutually_exclusive_group()
    schedule_choice.add_argument(
        "--windows", metavar="SPEC",
        help="Window spec, as 'windows set' takes it")
    schedule_choice.add_argument(
        "--preset", choices=["school"], help="Start from a named preset")
    # Flags from the grid schedule, kept so using one explains its replacement
    # instead of failing as an unknown argument.
    for flag, kind in (("--daily-total", int), ("--gaming-limit", int),
                       ("--weekday-start", str), ("--weekday-end", str),
                       ("--weekend-start", str), ("--weekend-end", str)):
        add_user.add_argument(flag, type=kind, help=argparse.SUPPRESS)

    edit_user = user_sub.add_parser(
        "edit", help="Edit a user's windows in a text editor (same as 'windows edit')")
    edit_user.add_argument("username", help="Username")

    dis_user = user_sub.add_parser("disable", help="Disable user monitoring")
    dis_user.add_argument("username", help="Username")

    en_user = user_sub.add_parser("enable", help="Enable user monitoring")
    en_user.add_argument("username", help="Username")

    args = parser.parse_args()

    if args.command == "run":
        require_root("run")
        daemon = ClaudeDaemon(args.config)
        daemon.run()
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "history":
        cmd_history(args)
    elif args.command == "sessions":
        cmd_sessions(args)
    elif args.command == "audit":
        cmd_audit(args)
    elif args.command == "report":
        cmd_report(args)
    elif args.command == "heatmap":
        cmd_heatmap(args)
    elif args.command == "schedule":
        action = getattr(args, 'action', None)
        if action == "set":
            _legacy_schedule_removed(action)
        elif action == "edit":
            cmd_windows_edit(args)
        elif action == "import":
            cmd_schedule_import(args)
        elif action == "export":
            cmd_schedule_export(args)
        else:
            cmd_schedule(args)
    elif args.command == "windows":
        action = getattr(args, 'action', None)
        if action == "set":
            cmd_windows_set(args)
        elif action == "edit":
            cmd_windows_edit(args)
        elif action == "preset":
            cmd_windows_preset(args)
        else:
            cmd_windows(args)
    elif args.command == "maintenance":
        cmd_maintenance(args)
    elif args.command == "mode":
        cmd_mode(args)
    elif args.command == "browser-policy":
        cmd_browser_policy(args)

    elif args.command == "patterns":
        if args.action:
            cmd_patterns(args)
        else:
            pattern_parser.print_help()
    elif args.command == "discover":
        if args.action:
            cmd_discover(args)
        else:
            discover_parser.print_help()
    elif args.command == "user":
        if args.action:
            cmd_user(args)
        else:
            user_parser.print_help()
    elif args.command == "message":
        if args.action:
            cmd_message(args)
        else:
            message_parser.print_help()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
