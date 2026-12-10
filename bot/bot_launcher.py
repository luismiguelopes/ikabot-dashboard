#! /usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Deterministic launcher for the empire bot.

The container used to auto-start empireFunction by replaying interactive menu
keystrokes (``21 7 1 ... 21 7 3``). That is fragile: the numbers are screen
positions, so any upstream image that reorders the menus makes the navigation
land on the wrong entry and crash startup.

This launcher instead:
  1. logs in via the stock Session() (same code the menu uses),
  2. spawns empireFunction *by reference* as a background process (no menu
     indices involved, so a menu reorder can never break it),
  3. drops into the normal ikabot menu on PID 1, so ``docker attach ikabot``
     still gives the full interactive menu exactly as before.

Usage:  python3 bot_launcher.py <email> <password>
"""
import json
import multiprocessing
import os
import random
import signal
import sys
import threading
import time

# Custom modules (empireFunction and its siblings) live here.
_FUNCTION_DIR = "/ikabot/ikabot/function"
if _FUNCTION_DIR not in sys.path:
    sys.path.insert(0, _FUNCTION_DIR)

# Set once a real shutdown (SIGTERM from `docker stop`/restart) is under way, so the
# supervisor thread stops respawning the worker while the container is going down.
_shutting_down = threading.Event()

# Respawn backoff (seconds). A one-off game-side session rotation recovers on the first
# entry; a persistent failure (e.g. the login service is down) backs off so we never hammer
# the login flow — respawning in a tight loop would be both useless and an anti-detection
# risk. The ladder resets once a worker has stayed up past _HEALTHY_UPTIME.
_RESPAWN_BACKOFFS = [15, 30, 60, 120, 300, 600]
_HEALTHY_UPTIME = 600

# Expired game session (the game sent us to the lobby, e.g. the player logged in from a
# browser). A respawned worker would carry the same dead cookies, so the container restarts
# instead and logs in afresh. It first waits a while, longer each time it happens again
# within _EXPIRED_MEMORY_SECS, so that a player who is on the game is not thrown out by the
# bot logging straight back in. The longest wait stays under the healthcheck's 30 min
# (BOT_OFFLINE_SECS), or autoheal would restart the container first.
_SESSION_EXPIRED_EXIT = 75
_SESSION_EXPIRED_WAITS = [(300, 600), (600, 900), (900, 1200), (1200, 1500)]
_EXPIRED_MEMORY_SECS = 3 * 3600
_EXPIRED_STATE_PATH = "/tmp/ikalogs/session_expired.json"

# Surgical overrides: (module, overrides source, fatal-if-it-fails).
# We inject our function definitions into the *live* stock module namespaces
# instead of shadowing whole files with mounted copies. Shadowing froze a stock
# file at one version, so any symbol the upstream later added to it went missing
# and broke imports (e.g. 7.6.0's splitCargoBetweenFleets). Overriding only the
# functions we tune keeps every other stock symbol live and additive upstream
# changes can no longer break us.
#   planRoutes  -> anti-detection human delays; CRITICAL, must apply (fatal).
#   loadCustomModule -> our Add/Remove menu; menu-only, off the boot path (best-effort).
_OVERRIDES = [
    ("ikabot.helpers.planRoutes", "/ikabot/planroutes_overrides.py", True),
    ("ikabot.function.loadCustomModule", "/ikabot/loadcustommodule_overrides.py", False),
]


def _apply_surgical_patches():
    """Inject our overrides into the live stock modules. Must run BEFORE importing
    command_line/empireFunction so every `from <module> import <fn>` binds ours."""
    import importlib
    import traceback
    for mod_name, src_path, fatal in _OVERRIDES:
        try:
            mod = importlib.import_module(mod_name)
            with open(src_path) as f:
                exec(compile(f.read(), src_path, "exec"), mod.__dict__)
        except Exception:
            if fatal:
                raise
            sys.stderr.write(
                "[bot_launcher] AVISO: override nao-critico falhou (%s); a continuar.\n"
                % mod_name
            )
            traceback.print_exc()


def _has_saved_session(email):
    """True if ikabot has a saved session file for THIS email. With a saved session the
    login reuses the cookies and never asks for the password. Only this email's file
    counts: a session saved for another account must not make us drop the password."""
    email = str(email or "").strip()
    if not email:
        return False
    try:
        from ikabot.helpers.sessionStorage import find_user_file_for_email
    except Exception:
        find_user_file_for_email = None
    if find_user_file_for_email is not None:
        return bool(find_user_file_for_email(email)[0])
    # Older ikabot without sessionStorage: same match rule (the file's "email" field,
    # else the file name), restricted to this email.
    import json
    users_dir = os.path.expanduser("~/.ikabot/users")
    if not os.path.isdir(users_dir):
        return False
    for name in os.listdir(users_dir):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(users_dir, name), encoding="utf-8") as fh:
                stored = json.load(fh).get("email")
        except Exception:
            stored = None
        if str(stored or name[: -len(".json")]).strip().lower() == email.lower():
            return True
    return False


def _parse_world(value):
    """IKABOT_WORLD -> (number, name). A positive integer is the position in ikabot's
    "With which account do you want to log in?" list; any other non-empty text is a
    world name (e.g. "Alpha"), matched without case. Unset, empty or "0" -> (None, None)."""
    value = str(value or "").strip()
    if not value:
        return None, None
    if value.isdigit():
        return (int(value), None) if int(value) >= 1 else (None, None)
    return None, value


def _queue_world_choice(queue, world, has_saved_session):
    """Answer the world prompt for lobbies with several worlds when IKABOT_WORLD is a
    number (1-based, as listed by ikabot).

    The queue holds [email, password]. With a saved session the password is never
    popped, so it would be read as the world number and crash the login
    (TypeError: str - int). Drop it in that case, then queue the world number.
    Does nothing when IKABOT_WORLD is unset, "0" or a world name (a name is answered
    by _world_reader instead).
    """
    number, _ = _parse_world(world)
    if number is None:
        return queue
    if has_saved_session and len(queue) >= 2:
        queue.pop(1)
    queue.append(number)
    return queue


def _lobby_worlds(accounts, servers):
    """(name, language) of each world in the order ikabot lists them at the world
    prompt (unblocked accounts, each mapped to its server through accountGroup)."""
    worlds = []
    for account in [a for a in (accounts or []) if a.get("blocked") is False]:
        match = [(srv.get("name"), srv.get("language")) for srv in (servers or [])
                 if srv.get("accountGroup") == account.get("accountGroup")]
        name, language = match[0] if match else ("", "")
        worlds.append((str(name or ""), str(language or "")))
    return worlds


def _world_positions(worlds, name):
    """1-based positions of the worlds called `name` (case-insensitive). The same world
    name exists in several communities, so there can be more than one."""
    wanted = str(name).strip().lower()
    return [i for i, (world, _) in enumerate(worlds, start=1)
            if world.strip().lower() == wanted]


def _world_choices(worlds, positions=None):
    """"1 = Alpha (pt), 2 = Gamma (br)": what to put in IKABOT_WORLD, for the error texts."""
    picked = positions or range(1, len(worlds) + 1)
    return ", ".join(
        "{} = {}{}".format(i, worlds[i - 1][0] or "?",
                           " ({})".format(worlds[i - 1][1]) if worlds[i - 1][1] else "")
        for i in picked) or "?"


# A wrong IKABOT_WORLD is not fixed by trying again. Exiting at once lets Docker's
# restart policy log in again within a minute, forever; waiting first keeps it to a
# handful of logins an hour (the autoheal sidecar may restart the container earlier,
# once the heartbeat goes stale).
_CONFIG_ERROR_WAIT = 3600


def _stop_on_config_error(message):
    """Log a world configuration error, wait, then exit (never returns)."""
    from empire_utils import lm, logger
    logger.error(message)
    logger.error(lm("launcher_config_error_wait", mins=_CONFIG_ERROR_WAIT // 60))
    time.sleep(_CONFIG_ERROR_WAIT)
    sys.exit(message)


def _world_reader(original_read, world):
    """Wrap ikabot's read() for the duration of Session() to answer the world prompt
    (read(min=1, max=N), no other argument), which only appears on lobbies with more
    than one world. Any other read() goes to the original.

    - IKABOT_WORLD is a number: queued by _queue_world_choice; the original read pops it.
    - IKABOT_WORLD is a name: answered with its position. The accounts and servers come
      from the caller's locals (the stock login), so it follows the lobby's own order.
      A name not in the list, or in it more than once, stops the bot.
    - IKABOT_WORLD is unset: stops the bot with the list of worlds. Nobody can answer
      the prompt in a container, and with a saved session the queued password would be
      read as the world number (TypeError: str - int).
    """
    number, name = _parse_world(world)

    def _read(*args, **kwargs):
        if args or set(kwargs) != {"min", "max"} or kwargs.get("min") != 1:
            return original_read(*args, **kwargs)
        if number is not None:
            return original_read(*args, **kwargs)
        from empire_utils import lm
        caller = sys._getframe(1).f_locals
        worlds = _lobby_worlds(caller.get("accounts"), caller.get("servers"))
        if name is None:
            _stop_on_config_error(lm("launcher_world_not_set",
                                     available=_world_choices(worlds)))
        positions = [i for i in _world_positions(worlds, name) if i <= kwargs["max"]]
        if not positions:
            _stop_on_config_error(lm("launcher_world_not_found", world=name,
                                     available=_world_choices(worlds)))
        if len(positions) > 1:
            _stop_on_config_error(lm("launcher_world_ambiguous", world=name,
                                     matches=_world_choices(worlds, positions)))
        return positions[0]
    return _read


def _world_mismatch(session, world):
    """Error text if IKABOT_WORLD names a world and the session is logged in to another
    one, else None. A number cannot be checked (it is only a list position)."""
    _, name = _parse_world(world)
    if name is None:
        return None
    actual = str(getattr(session, "word", "") or "").strip()
    if actual.lower() == name.lower():
        return None
    from empire_utils import lm
    return lm("launcher_world_mismatch", expected=name, actual=actual or "?")


def _patch_session_close(session_cls):
    """Stock ikabot closes the whole application when the session expires: the worker sends
    SIGTERM to its parent. Our parent is PID 1, which ignores SIGTERM inside a container, and
    our SIGTERM handler reads it as a shutdown, so the supervisor stopped and PID 1 stayed up
    with no worker until autoheal restarted the container (~36 min). The worker now just
    exits with _SESSION_EXPIRED_EXIT and the supervisor decides. Returns False when the stock
    method is gone (renamed upstream), so the caller can warn."""
    if not hasattr(session_cls, "_Session__closeIkabot"):
        return False

    def _close(self):
        os._exit(_SESSION_EXPIRED_EXIT)

    session_cls._Session__closeIkabot = _close
    return True


def _session_expired_wait(now, history):
    """Seconds to wait before restarting after an expired session. `history` lists earlier
    expiry times; the ones within _EXPIRED_MEMORY_SECS make the wait longer."""
    recent = [t for t in history if now - t < _EXPIRED_MEMORY_SECS]
    low, high = _SESSION_EXPIRED_WAITS[min(len(recent), len(_SESSION_EXPIRED_WAITS) - 1)]
    return random.randint(low, high)


def _load_expired_history(path=_EXPIRED_STATE_PATH):
    try:
        with open(path) as f:
            return [int(t) for t in json.load(f).get("at", [])]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _save_expired_history(history, now, path=_EXPIRED_STATE_PATH):
    keep = [t for t in history if now - t < _EXPIRED_MEMORY_SECS] + [int(now)]
    try:
        from empire_utils import atomic_write_json
        atomic_write_json(path, {"at": keep})
    except Exception:
        pass


def _restart_after_expired_session():
    """Wait (unless shutting down), then end PID 1 so Docker restarts the container and the
    launcher logs in again. Returns only when a shutdown arrived during the wait."""
    from empire_utils import lm, logger
    now = time.time()
    history = _load_expired_history()
    wait = _session_expired_wait(now, history)
    _save_expired_history(history, now)
    try:
        logger.error(lm("supervisor_session_expired", minutes=max(1, wait // 60)))
    except Exception:
        pass
    try:
        from telegram_notifier import notify_session_expired
        notify_session_expired(max(1, wait // 60))
    except Exception:
        pass
    if _shutting_down.wait(wait):
        return
    try:
        logger.info(lm("supervisor_restarting_container"))
    except Exception:
        pass
    os._exit(_SESSION_EXPIRED_EXIT)


def _register_worker(session, process):
    """Best-effort: list the worker in the process table so it shows up in the menu,
    just like a menu-launched task. Never fatal."""
    try:
        from ikabot.helpers.process import updateProcessList
        process_list = updateProcessList(session)
        process_list.append({
            "pid": process.pid,
            "action": "empireFunction",
            "date": time.time(),
            "status": "started",
        })
        updateProcessList(session, programprocesslist=process_list)
    except Exception:
        pass


def _spawn_worker(session, config, empireFunction):
    """Fork empireFunction as a background process under the same (session, event,
    stdin_fd, predetermined_input) contract the menu uses. Returns (process, event).

    On a respawn the child is a fresh fork of PID 1, so it gets PID 1's logged-in
    session; its first game request re-validates the cookie and, if the game rotated
    the session, re-logs in from the persisted ~/.ikabot cookie — i.e. a rotation is
    now recovered in-process instead of taking the whole container down."""
    event = multiprocessing.Event()
    config.has_params = len(config.predetermined_input) > 0
    process = multiprocessing.Process(
        target=empireFunction,
        args=(session, event, sys.stdin.fileno(), config.predetermined_input),
        name="empireFunction",
    )
    process.start()
    _register_worker(session, process)
    return process, event


def _supervise(session, config, empireFunction, holder):
    """Respawn the worker whenever it dies, unless we're shutting down.

    The worker loop only ever exits abnormally (session rotation → sys.exit, or an
    unhandled error); it never returns on its own. Before this, such a death left PID 1
    alive but idle and recovery waited on the healthcheck + autoheal restarting the whole
    container (~36 min, and it dropped `docker attach`). Here we join the dead worker and
    fork a fresh one within seconds. The container healthcheck/autoheal stays as the
    backstop for the case this can't cover (PID 1 itself wedging)."""
    from empire_utils import lm, logger
    backoff_idx = 0
    spawn_time = time.time()
    while True:
        holder[0].join()
        if _shutting_down.is_set():
            return
        if holder[0].exitcode == _SESSION_EXPIRED_EXIT:
            _restart_after_expired_session()
            return
        uptime = time.time() - spawn_time
        if uptime > _HEALTHY_UPTIME:   # ran healthily → treat as a fresh incident
            backoff_idx = 0
        wait = _RESPAWN_BACKOFFS[min(backoff_idx, len(_RESPAWN_BACKOFFS) - 1)]
        try:
            logger.error(lm("supervisor_worker_exited", code=holder[0].exitcode,
                            uptime=int(uptime), wait=wait))
        except Exception:
            pass
        if _shutting_down.wait(wait):
            return
        try:
            holder[0], _ = _spawn_worker(session, config, empireFunction)
            spawn_time = time.time()
            backoff_idx += 1
            try:
                logger.info(lm("supervisor_worker_respawned", pid=holder[0].pid))
            except Exception:
                pass
        except Exception:
            # Spawn itself failed — back off further and retry; never die (that would strand
            # the empire with no worker and no supervisor).
            backoff_idx += 1


def _install_shutdown_handler():
    """On SIGTERM (docker stop/restart) mark shutdown so the supervisor stops respawning,
    then let the default disposition terminate PID 1 as usual."""
    def _handle(signum, frame):
        _shutting_down.set()
        try:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        except Exception:
            pass
    try:
        signal.signal(signal.SIGTERM, _handle)
    except Exception:
        pass


def _run():
    import ikabot.config as config

    # Relocate the stock ikabot log (RotatingFileHandler) off container-local /tmp onto the
    # persistent ikalogs volume BEFORE helpers.logging reads the path at import time. The stock
    # log is where session rotation / re-login / request retries are recorded; on /tmp it was
    # wiped by the very autoheal restart that followed a worker death, so those outages could
    # not be root-caused from it afterwards. On the shared volume it survives the restart.
    try:
        config.LOGS_DIRECTORY_FILE = "/tmp/ikalogs/ikabot_stock.log"
    except Exception:
        pass

    # Apply our surgical patches before anything imports the stock modules.
    _apply_surgical_patches()

    from ikabot.web.session import Session
    from ikabot.command_line import menu, init
    if not _patch_session_close(Session):
        sys.stderr.write("[bot_launcher] AVISO: Session.__closeIkabot nao existe; "
                         "sessao expirada volta a depender do autoheal.\n")
    from empireFunction import empireFunction

    # Same startup housekeeping as command_line.init(): chdir HOME, ensure the
    # ika cookie file exists.
    init()

    # Credentials -> predetermined_input (email, then password), ints where possible, so
    # Session() can pop them exactly as it does from the normal command line.
    # Prefer the environment (IKABOT_EMAIL / IKABOT_PASSWORD, already injected via the
    # compose env_file) over argv: passing the password as an argument left it in the
    # process argv — visible in `ps`, /proc/<pid>/cmdline and `docker inspect .Args` to
    # anything that could see the process. argv is still honoured as a fallback for manual
    # or legacy runs. (docker inspect .Config.Env still shows the env value; argv was the
    # broader, more casually-readable exposure this removes.)
    creds = sys.argv[1:]
    if not creds:
        creds = [v for v in (os.environ.get("IKABOT_EMAIL"), os.environ.get("IKABOT_PASSWORD")) if v]
    config.has_params = len(creds) > 0
    for arg in creds:
        try:
            config.predetermined_input.append(int(arg))
        except ValueError:
            config.predetermined_input.append(arg)

    # Multi-world lobbies: answer the world prompt from IKABOT_WORLD (see helpers). The
    # saved-session check uses the email that actually logs in (argv or environment).
    world = os.environ.get("IKABOT_WORLD")
    _queue_world_choice(
        config.predetermined_input,
        world,
        _has_saved_session(creds[0] if creds else ""),
    )

    # Logs in; pops the email and (on a fresh login) the password from
    # predetermined_input. The world prompt is answered by wrapping read().
    import ikabot.web.session as session_module
    original_read = session_module.read
    session_module.read = _world_reader(original_read, world)
    try:
        session = Session()
    finally:
        session_module.read = original_read

    # Make sure we are on the world IKABOT_WORLD asked for before anything runs.
    from empire_utils import lm, logger
    mismatch = _world_mismatch(session, world)
    if mismatch:
        _stop_on_config_error(mismatch)
    try:
        logger.info(lm("launcher_logged_in_world", world=getattr(session, "word", "?"),
                       server=getattr(session, "servidor", "?")))
    except Exception:
        pass

    # Drain any leftover predetermined_input before handing off. We only ever
    # supply email+password for login, so nothing legitimate remains afterwards.
    # This matters because the login flow does not always pop the password: once
    # a session is cached (~/.ikabot/users/<email>.json, persists across a plain
    # docker restart), Session() reuses the cookies and leaves the password in
    # the queue. A leftover would otherwise be popped by the first menu read()
    # below and misfire a random menu action. Draining makes the menu fully
    # interactive again and keeps us immune to login-flow pop-count changes.
    while len(config.predetermined_input):
        config.predetermined_input.pop()

    # Spawn empireFunction the same way the menu would (multiprocessing.Process
    # with the (session, event, stdin_fd, predetermined_input) contract), but
    # targeting the function directly instead of walking the menu by number.
    process, event = _spawn_worker(session, config, empireFunction)

    # empireFunction calls event.set() immediately, so this returns as soon as
    # the worker is up.
    event.wait()

    # Supervise the worker from a daemon thread: if it dies (session rotation →
    # sys.exit, or an unhandled error) respawn it within seconds instead of leaving
    # the empire idle until autoheal restarts the whole container (~36 min, and it
    # dropped docker attach). `holder` lets the thread swap in each new process.
    _install_shutdown_handler()
    holder = [process]
    threading.Thread(
        target=_supervise,
        args=(session, config, empireFunction, holder),
        name="worker-supervisor",
        daemon=True,
    ).start()

    # predetermined_input is empty now -> the menu is fully interactive over the
    # tty (docker attach). Same PID-1 menu the container has always exposed.
    try:
        menu(session, checkUpdate=False)
    finally:
        _shutting_down.set()
        try:
            session.logout()
        except Exception:
            pass


def main():
    import ikabot.config as config
    manager = multiprocessing.Manager()
    config.predetermined_input = manager.list()
    try:
        _run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        multiprocessing.freeze_support()
    main()
