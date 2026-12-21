"""Admins setup.

Who is an admin is decided ONLY here. The IDs come from ADMIN_IDS in .env (comma separated), read by
config.py into cfg.admin_ids. Admins get the Admin Panel (Premium, Backup / Restore, Batch Message),
unlimited plan limits and the approval requests.

To make someone an admin: add the Telegram user ID to ADMIN_IDS in .env and restart the bot.
"""


def is_admin(cfg, user_id: int) -> bool:
    return user_id in cfg.admin_ids


def admin_ids(cfg) -> tuple:
    return tuple(sorted(cfg.admin_ids))
