#!/usr/bin/env python3
"""
Sampoorna Agrotech Telegram Bot
================================
A simple bot for Daljinder and the Sampoorna Agrotech farm workers,
for use in the "Sampoorna agrotech" Telegram group (and in private chat).

What it does
------------
1. Track work     - workers /checkin and /checkout, log what they did,
                    and mark tasks done with /done.
2. Track location - workers share their location when they start work
                    (/location, or Telegram's "Share Location" button).
3. Assign tasks   - the admin assigns tasks with /assign; workers see
                    them with /mytasks and update their status.

All data is stored in a local SQLite file (sampoorna.db), created
automatically the first time the bot runs. No external database needed.

Setup: see README.md. In short, copy .env.example to .env, paste your
bot token and your Telegram user ID (ADMIN_ID) into .env, then run:
    pip install -r requirements.txt
    python bot.py

Requires python-telegram-bot v20+ (async Application API).
"""

import logging
import os
import sqlite3
import sys
from datetime import date, datetime

from dotenv import load_dotenv
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Configuration (read from the environment / .env file)
# ---------------------------------------------------------------------------

load_dotenv()  # reads .env in this folder, if present

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "sampoorna.db").strip() or "sampoorna.db"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def get_admin_id() -> int | None:
    """Return the admin's Telegram user ID, or None if not set/invalid."""
    try:
        return int(ADMIN_ID_RAW) if ADMIN_ID_RAW else None
    except ValueError:
        return None


ADMIN_ID = get_admin_id()

# The two Sampoorna Agrotech farm workers. The admin can assign tasks
# using these exact names, e.g. "/assign Rajiv ..." or
# "/assign Pandit ji ...", even before they first send /start.
# Their Telegram accounts are linked automatically when they register.
KNOWN_WORKERS = ["Rajiv", "Pandit ji"]


def is_admin(update: Update) -> bool:
    """True only for the Telegram user whose ID is set as ADMIN_ID."""
    user = update.effective_user
    return bool(user and ADMIN_ID is not None and user.id == ADMIN_ID)


# ---------------------------------------------------------------------------
# Database (SQLite, created automatically)
# ---------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create the tables if they do not exist yet."""
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workers (
                telegram_id   INTEGER PRIMARY KEY,
                name          TEXT NOT NULL,
                username      TEXT,
                registered_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checkins (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id   INTEGER NOT NULL,
                work_date     TEXT NOT NULL,          -- YYYY-MM-DD
                checkin_at    TEXT,
                checkout_at   TEXT,
                checkin_note  TEXT,
                checkout_note TEXT,
                latitude      REAL,
                longitude     REAL
            );

            CREATE TABLE IF NOT EXISTS locations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                latitude    REAL NOT NULL,
                longitude   REAL NOT NULL,
                recorded_at TEXT NOT NULL,
                note        TEXT
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                assigned_to_id INTEGER,               -- NULL until worker registers
                assigned_label TEXT NOT NULL,         -- name/username admin typed
                task_text      TEXT NOT NULL,
                status         TEXT NOT NULL DEFAULT 'open',  -- open | done
                created_by     INTEGER,
                created_at     TEXT NOT NULL,
                completed_at   TEXT
            );
            """
        )


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def today_str() -> str:
    return date.today().isoformat()


def fmt_time(iso_value: str | None) -> str:
    """'2026-12-05T08:30:00' -> '08:30'. Empty value -> '—'."""
    if not iso_value:
        return "—"
    try:
        return datetime.fromisoformat(iso_value).strftime("%H:%M")
    except ValueError:
        return iso_value


def display_name(user) -> str:
    return (user.full_name or user.first_name or "Worker").strip()


def register_worker(user) -> str:
    """Save/refresh this worker. Returns their display name."""
    name = display_name(user)
    username = (user.username or "").lstrip("@") or None
    with db() as conn:
        conn.execute(
            """
            INSERT INTO workers (telegram_id, name, username, registered_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                name = excluded.name, username = excluded.username
            """,
            (user.id, name, username, now_iso()),
        )
        # Link any tasks the admin assigned by this name/username
        # before the worker had registered.
        labels = {name.lower()}
        if username:
            labels.add(username.lower())
        if user.first_name:
            labels.add(user.first_name.strip().lower())
        # Link known-worker names: a worker registering as "Rajiv ..."
        # picks up tasks assigned to "Rajiv"; "Pandit ..." picks up
        # tasks assigned to "Pandit ji" (and vice versa).
        for known in KNOWN_WORKERS:
            known_first = known.split()[0].lower()
            if name.lower() == known.lower() or (
                user.first_name
                and user.first_name.strip().lower() == known_first
            ):
                labels.add(known.lower())
        for label in labels:
            conn.execute(
                "UPDATE tasks SET assigned_to_id = ? "
                "WHERE assigned_to_id IS NULL AND lower(assigned_label) = ?",
                (user.id, label),
            )
    return name


HELP_TEXT = """🌱 *Sampoorna Agrotech Bot*

*For workers:*
/checkin — start work for the day
  Example: `/checkin Watering the tomato field`
/checkout — finish work for the day
  Example: `/checkout Watered tomatoes, fixed drip line`
/mytasks — see tasks given to you
/done <number> — mark a task done. Example: `/done 3`
/location — share where you are now
/status — your check-in/out and tasks for today

*For the admin only:*
/assign <worker> <task> — give a task to Rajiv or Pandit ji
  Examples: `/assign Rajiv Water the tomato field`
            `/assign Pandit ji Check the drip lines`
/tasks — see all open tasks

Tip: after /checkin, tap 📎 → Location → "Share My Current Location"
so your check-in location is saved."""


# ---------------------------------------------------------------------------
# Worker commands
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Welcome message; registers the worker by their Telegram name."""
    user = update.effective_user
    if user is None or update.message is None:
        return
    name = register_worker(user)
    await update.message.reply_text(
        f"Namaste {name}! 🙏 You are registered with Sampoorna Agrotech.\n\n"
        + HELP_TEXT,
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")


async def checkin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/checkin [note] — check in for today."""
    user, message = update.effective_user, update.message
    if user is None or message is None:
        return
    name = register_worker(user)
    note = " ".join(context.args).strip() or None
    today = today_str()

    with db() as conn:
        row = conn.execute(
            "SELECT * FROM checkins WHERE telegram_id = ? AND work_date = ? "
            "ORDER BY id DESC LIMIT 1",
            (user.id, today),
        ).fetchone()
        if row and row["checkin_at"] and not row["checkout_at"]:
            await message.reply_text(
                f"{name}, you already checked in today at "
                f"{fmt_time(row['checkin_at'])}. "
                "Use /checkout when you finish work."
            )
            return
        conn.execute(
            "INSERT INTO checkins "
            "(telegram_id, work_date, checkin_at, checkin_note) VALUES (?, ?, ?, ?)",
            (user.id, today, now_iso(), note),
        )

    text = f"✅ {name} checked in at {fmt_time(now_iso())}."
    if note:
        text += f"\nWork: {note}"
    text += (
        "\n\n📍 Please share your location now: tap 📎 → Location → "
        '"Share My Current Location", or send /location.'
    )
    await message.reply_text(text)


async def checkout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/checkout [what work was done] — check out for today."""
    user, message = update.effective_user, update.message
    if user is None or message is None:
        return
    name = register_worker(user)
    note = " ".join(context.args).strip() or None
    today = today_str()

    with db() as conn:
        row = conn.execute(
            "SELECT * FROM checkins WHERE telegram_id = ? AND work_date = ? "
            "AND checkout_at IS NULL ORDER BY id DESC LIMIT 1",
            (user.id, today),
        ).fetchone()
        if row is None:
            await message.reply_text(
                f"{name}, I don't see a check-in for today. "
                "Please send /checkin first."
            )
            return
        conn.execute(
            "UPDATE checkins SET checkout_at = ?, checkout_note = ? WHERE id = ?",
            (now_iso(), note, row["id"]),
        )
        checkin_at = row["checkin_at"]

    text = (
        f"🏁 {name} checked out at {fmt_time(now_iso())} "
        f"(checked in at {fmt_time(checkin_at)})."
    )
    if note:
        text += f"\nWork done: {note}"
    else:
        text += "\nTip: next time add what you did, e.g. /checkout Watered the field"
    await message.reply_text(text)


async def mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/mytasks — list my open tasks (and recently finished ones)."""
    user, message = update.effective_user, update.message
    if user is None or message is None:
        return
    name = register_worker(user)  # also links tasks assigned by name
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE assigned_to_id = ? "
            "ORDER BY status = 'done', id",
            (user.id,),
        ).fetchall()

    open_rows = [r for r in rows if r["status"] == "open"]
    done_rows = [r for r in rows if r["status"] == "done"]
    if not rows:
        await message.reply_text(f"{name}, you have no tasks right now. 🎉")
        return
    lines = [f"📋 Tasks for {name}:"]
    if open_rows:
        lines.append("\nTo do:")
        lines += [f"  {r['id']}. {r['task_text']}" for r in open_rows]
        lines.append("\nWhen finished, send /done <number>, e.g. "
                     f"/done {open_rows[0]['id']}")
    else:
        lines.append("\nNothing pending. 🎉")
    if done_rows:
        lines.append("\nDone:")
        lines += [f"  ✅ {r['id']}. {r['task_text']}" for r in done_rows[-5:]]
    await message.reply_text("\n".join(lines))


async def done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/done <task number> — mark one of my tasks done."""
    user, message = update.effective_user, update.message
    if user is None or message is None:
        return
    name = register_worker(user)
    if not context.args or not context.args[0].isdigit():
        await message.reply_text(
            "Please give the task number, e.g. /done 3\n"
            "Send /mytasks to see your task numbers."
        )
        return
    task_id = int(context.args[0])

    with db() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            await message.reply_text(f"Task {task_id} was not found.")
            return
        if row["assigned_to_id"] != user.id and not is_admin(update):
            await message.reply_text(
                f"Task {task_id} is assigned to {row['assigned_label']}, "
                "so only they (or the admin) can mark it done."
            )
            return
        if row["status"] == "done":
            await message.reply_text(f"Task {task_id} is already done. ✅")
            return
        conn.execute(
            "UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ?",
            (now_iso(), task_id),
        )
    await message.reply_text(
        f"✅ Done, {name}! Task {task_id}: {row['task_text']}"
    )


async def location_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/location — ask the worker to share their current location."""
    if update.message is None:
        return
    # A "share location" button works in a private chat with the bot.
    # In the group, workers use 📎 → Location instead (explained below).
    button = KeyboardButton("📍 Share my location", request_location=True)
    keyboard = ReplyKeyboardMarkup(
        [[button]], resize_keyboard=True, one_time_keyboard=True
    )
    await update.message.reply_text(
        "📍 Please share where you are now.\n"
        "• In a private chat with me: tap the button below.\n"
        "• In the group: tap 📎 → Location → "
        '"Share My Current Location" (or "Share Live Location").\n'
        "Your location will be saved as your check-in location for today.",
        reply_markup=keyboard,
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save any location a worker shares (current or live location)."""
    user, message = update.effective_user, update.message
    if user is None or message is None or message.location is None:
        return
    name = register_worker(user)
    lat, lon = message.location.latitude, message.location.longitude
    today = today_str()

    with db() as conn:
        conn.execute(
            "INSERT INTO locations "
            "(telegram_id, latitude, longitude, recorded_at, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (user.id, lat, lon, now_iso(), "check-in location"),
        )
        # Attach it to today's open check-in, if there is one.
        row = conn.execute(
            "SELECT id FROM checkins WHERE telegram_id = ? AND work_date = ? "
            "AND checkout_at IS NULL ORDER BY id DESC LIMIT 1",
            (user.id, today),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE checkins SET latitude = ?, longitude = ? WHERE id = ?",
                (lat, lon, row["id"]),
            )

    maps_link = f"https://maps.google.com/?q={lat},{lon}"
    await message.reply_text(
        f"📍 Location saved for {name} at {fmt_time(now_iso())}.\n{maps_link}"
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/status — my check-in/out times and tasks for today."""
    user, message = update.effective_user, update.message
    if user is None or message is None:
        return
    name = register_worker(user)
    today = today_str()

    with db() as conn:
        checkin_row = conn.execute(
            "SELECT * FROM checkins WHERE telegram_id = ? AND work_date = ? "
            "ORDER BY id DESC LIMIT 1",
            (user.id, today),
        ).fetchone()
        task_rows = conn.execute(
            "SELECT * FROM tasks WHERE assigned_to_id = ? ORDER BY id",
            (user.id,),
        ).fetchall()
        last_loc = conn.execute(
            "SELECT * FROM locations WHERE telegram_id = ? "
            "AND date(recorded_at) = ? ORDER BY id DESC LIMIT 1",
            (user.id, today),
        ).fetchone()

    lines = [f"📊 Today ({today}) — {name}"]
    if checkin_row:
        lines.append(f"Checked in:  {fmt_time(checkin_row['checkin_at'])}")
        lines.append(f"Checked out: {fmt_time(checkin_row['checkout_at'])}")
        if checkin_row["checkin_note"]:
            lines.append(f"Check-in note: {checkin_row['checkin_note']}")
        if checkin_row["checkout_note"]:
            lines.append(f"Work done: {checkin_row['checkout_note']}")
    else:
        lines.append("Not checked in yet today. Send /checkin to start.")

    if last_loc:
        lines.append(
            f"Last location: {fmt_time(last_loc['recorded_at'])} — "
            f"https://maps.google.com/?q="
            f"{last_loc['latitude']},{last_loc['longitude']}"
        )

    open_tasks = [r for r in task_rows if r["status"] == "open"]
    done_today = [
        r for r in task_rows
        if r["status"] == "done" and (r["completed_at"] or "")[:10] == today
    ]
    lines.append(f"\nTasks done today: {len(done_today)}")
    lines += [f"  ✅ {r['id']}. {r['task_text']}" for r in done_today]
    lines.append(f"Tasks pending: {len(open_tasks)}")
    lines += [f"  {r['id']}. {r['task_text']}" for r in open_tasks]
    await message.reply_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Admin-only commands (ADMIN_ID in .env)
# ---------------------------------------------------------------------------

async def _admin_only(update: Update) -> bool:
    """Reply and return False if the sender is not the admin."""
    if is_admin(update):
        return True
    if update.message:
        if ADMIN_ID is None:
            await update.message.reply_text(
                "⚠️ ADMIN_ID is not set in the .env file, so admin "
                "commands are turned off. See README.md."
            )
        else:
            await update.message.reply_text(
                "Sorry, this command is only for the admin (Daljinder)."
            )
    return False


def parse_assign(text: str):
    """
    Split "/assign ..." text into (worker_label, worker_id_or_None, task).

    Matches, longest name first:
      1. the known workers ("Rajiv", "Pandit ji") — "Pandit ji" is two
         words, so it must be tried before single-word names;
      2. registered workers, by full name or Telegram username;
      3. otherwise the first word is taken as the worker's name.
    Returns None if there is no task text.
    """
    text = text.strip()
    if not text:
        return None
    lowered = text.lower()

    with db() as conn:
        registered = conn.execute("SELECT * FROM workers").fetchall()

    # Candidates: (name to match, label to store, telegram_id or None)
    candidates = []
    for known in KNOWN_WORKERS:
        match = next(
            (w for w in registered
             if w["name"].lower() == known.lower()
             or w["name"].split()[0].lower() == known.split()[0].lower()),
            None,
        )
        candidates.append((known, known, match["telegram_id"] if match else None))
    for w in registered:
        candidates.append((w["name"], w["name"], w["telegram_id"]))
        if w["username"]:
            candidates.append((w["username"], w["name"], w["telegram_id"]))
            candidates.append(("@" + w["username"], w["name"], w["telegram_id"]))

    for match_name, label, worker_id in sorted(
        candidates, key=lambda c: len(c[0]), reverse=True
    ):
        prefix = match_name.lower()
        if lowered == prefix:
            return None  # worker named, but no task given
        if lowered.startswith(prefix + " "):
            task_text = text[len(match_name):].strip(" :-")
            return (label, worker_id, task_text) if task_text else None

    parts = text.split(None, 1)
    if len(parts) < 2:
        return None
    return parts[0].lstrip("@"), None, parts[1].strip()


async def assign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/assign <worker> <task> — admin only. E.g. /assign Pandit ji ..."""
    if update.message is None or not await _admin_only(update):
        return
    parsed = parse_assign(" ".join(context.args))
    if parsed is None:
        await update.message.reply_text(
            "Please write the worker and the task, for example:\n"
            "/assign Rajiv Water the tomato field\n"
            "/assign Pandit ji Check the drip lines"
        )
        return
    label, worker_id, task_text = parsed

    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO tasks "
            "(assigned_to_id, assigned_label, task_text, status, "
            " created_by, created_at) VALUES (?, ?, ?, 'open', ?, ?)",
            (worker_id, label, task_text, update.effective_user.id, now_iso()),
        )
        task_id = cursor.lastrowid

    text = f"📌 Task {task_id} assigned to {label}:\n{task_text}"
    if worker_id is None:
        text += (
            f"\n\n({label} has not sent /start to the bot yet — the task "
            "will appear in their /mytasks as soon as they do.)"
        )
    await update.message.reply_text(text)


async def tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tasks — admin only: all open tasks, grouped by worker."""
    if update.message is None or not await _admin_only(update):
        return
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'open' "
            "ORDER BY assigned_label, id"
        ).fetchall()
        workers = {
            w["telegram_id"]: w["name"]
            for w in conn.execute("SELECT * FROM workers").fetchall()
        }

    if not rows:
        await update.message.reply_text(
            "🎉 No open tasks. Rajiv and Pandit ji are all caught up."
        )
        return

    lines = ["📋 All open tasks:"]
    current = None
    for r in rows:
        # Show Rajiv / Pandit ji by name; fall back to the registered
        # name, then to whatever label the admin typed.
        shown = r["assigned_label"]
        if shown not in KNOWN_WORKERS and r["assigned_to_id"] in workers:
            shown = workers[r["assigned_to_id"]]
        if shown != current:
            lines.append(f"\n👤 {shown}:")
            current = shown
        lines.append(f"  {r['id']}. {r['task_text']}  (open)")
    await update.message.reply_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        sys.exit(
            "ERROR: TELEGRAM_BOT_TOKEN is missing.\n"
            "Copy .env.example to .env and paste the token @BotFather "
            "gave you into .env, like this:\n"
            "    TELEGRAM_BOT_TOKEN=123456789:your-token-here\n"
            "See README.md for step-by-step instructions."
        )
    if ADMIN_ID is None:
        logger.warning(
            "ADMIN_ID is not set in .env — /assign and /tasks will be "
            "turned off until you set it to your Telegram user ID."
        )

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("checkin", checkin))
    app.add_handler(CommandHandler("checkout", checkout))
    app.add_handler(CommandHandler("mytasks", mytasks))
    app.add_handler(CommandHandler("done", done))
    app.add_handler(CommandHandler("location", location_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("assign", assign))
    app.add_handler(CommandHandler("tasks", tasks))
    # Any shared location (current or live) is saved automatically.
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))

    logger.info("Sampoorna Agrotech bot is running. Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
