"""Collections and indexes. Every user-owned document has owner_id; pipeline data also has org_id.

users          {_id: user_id, name, username, plan, plan_expires_at, logged_out, blocked, created_at}
sessions       {_id: user_id, session_string}                      (login module)
plans          {_id: "free"|"premium", name, price, days, limits:{orgs,sources,engines,destinations,daily}}
organisations  {owner_id, seq (0 = smart; 1.. advance, used in buttons), kind: "smart"|"advance", name, enabled, order,
                dest_on (Advance only: the Converter -> Destination switch; enabled is then Source -> Converter),
                options.dest_tag (forward tag ON for the last hop: source/engine -> destination),
                options:{... conv_bot, conv_key, conv_timeout, conv_retries, conv_settle}, created_at}
                A Smart org works source -> destination directly: no engines, no converter. Its queue items have
                payload.direct = True and point at the SOURCE posts (engine_chat_id / engine_msg_ids = source).
sources        {owner_id, org_id, chat_id, title, enabled, last_msg_id, engine_chat_id (engine this source feeds;
                None = first engine), backup_src + fwd_tag (channel is the Engine Backup of ANOTHER account;
                fwd_tag None = organisation setting), old: {slots:[{id, minute, count}], next_at, next_minute, ...}}
engines        {owner_id, org_id, chat_id, title, bot_username, enabled, eb_chat_id, eb_title, eb_on}
                Several engines per organisation; every engine has its own Engine Backup channel (eb_*).
destinations   {owner_id, org_id, chat_id, title, engine_chat_id (the engine that feeds it), order, priority, enabled}
schedules      {owner_id, org_id, destination_id, job, times:[minute_of_day, IST], minute, count,
                enabled, next_run_at, last_run_at}
batches        {owner_id, org_id, destination_id, queue_ids, done_ids, sent, status, attempts, retry_at}
queue          {owner_id, org_id, source_chat_id, source_msg_id, destination_id, status:
                pending|claimed|done|failed, priority, attempts, scheduled_at, claimed_at, payload}
settings       {owner_id (0 = global), org_id (None = user level), key, value}
filters        {owner_id, org_id, type, value, enabled}
processed      {org_id, hash, destination_id, created_at}          (duplicate tracking)
backup_queue   {owner_id, org_id, status, payload, attempts, created_at}
stats          {owner_id, org_id, day: "YYYY-MM-DD" (IST), forwarded}
payments       {user_id, status: pending|approved|rejected, created_at, decided_by}
conv_jobs      {owner_id, org_id, source_chat_id, msg_ids, send_ids, first_id, origin: new|old, backfill_id,
                priority (0 new, 1 old), status: pending|sending|done|failed|skipped, attempts, retry_at,
                keys (duplicate hashes), error, reply_ids, created_at}
backfills      {owner_id, org_id, source_chat_id, title, start_id, end_id|None, cursor, size, status:
                running|paused|done, scanned, queued, filtered, duplicate, empty_streak, created_at}
states         {_id: user_id, kind, step, nonce, answer, chat_id, msg_id, expires_at}
logs           {owner_id, action, detail, at}                      (auto-deleted after 30 days)
ui_msgs        {_id: "chat:msg", chat_id, msg_id, at}              (panels for auto cleanup; gone after 2 days)
"""
from pymongo import ASCENDING as A

# name: [(keys, options)]
INDEXES = {
    "organisations": [
        ([("owner_id", A), ("order", A)], {}),
        ([("owner_id", A), ("kind", A)], {"unique": True, "partialFilterExpression": {"kind": "smart"}}),
        ([("owner_id", A), ("seq", A)], {"unique": True, "partialFilterExpression": {"seq": {"$exists": True}}}),
    ],
    "conv_jobs": [
        ([("org_id", A), ("source_chat_id", A), ("first_id", A)], {"unique": True}),
        ([("status", A), ("retry_at", A)], {}),
        ([("org_id", A), ("status", A)], {}),
        ([("backfill_id", A), ("status", A)], {}),
        ([("org_id", A), ("source_chat_id", A), ("msg_ids", A)], {}),
    ],
    "backfills": [([("org_id", A), ("source_chat_id", A), ("status", A)], {}), ([("status", A)], {})],
    "sources": [([("org_id", A), ("chat_id", A)], {"unique": True}), ([("owner_id", A)], {})],
    "engines": [([("org_id", A), ("chat_id", A)], {"unique": True}), ([("owner_id", A)], {})],
    "destinations": [([("org_id", A), ("chat_id", A)], {"unique": True}),
                     ([("org_id", A), ("priority", A), ("order", A)], {}), ([("owner_id", A)], {})],
    "schedules": [([("enabled", A), ("next_run_at", A)], {}), ([("owner_id", A)], {})],
    "queue": [
        ([("org_id", A), ("source_chat_id", A), ("source_msg_id", A), ("destination_id", A)], {"unique": True}),
        ([("status", A), ("scheduled_at", A)], {}),
        ([("owner_id", A), ("status", A)], {}),
        ([("org_id", A), ("source_chat_id", A), ("payload.source_msg_ids", A)], {}),
        ([("org_id", A), ("status", A), ("priority", A), ("scheduled_at", A), ("source_msg_id", A)], {}),
        ([("backfill_id", A), ("status", A)], {}),
    ],
    "batches": [([("status", A), ("retry_at", A)], {}), ([("destination_id", A), ("status", A)], {})],
    "settings": [([("owner_id", A), ("org_id", A), ("key", A)], {"unique": True})],
    "filters": [([("org_id", A), ("type", A)], {})],
    "processed": [([("org_id", A), ("hash", A), ("destination_id", A)], {"unique": True})],
    "backup_queue": [
        ([("status", A), ("created_at", A)], {}),
        ([("org_id", A), ("status", A)], {}),
        ([("org_id", A), ("payload.engine_chat_id", A), ("payload.engine_msg_ids", A)], {}),
    ],
    "stats": [([("owner_id", A), ("org_id", A), ("day", A)], {"unique": True})],
    "payments": [([("user_id", A)], {"unique": True, "partialFilterExpression": {"status": "pending"}})],
    "states": [([("expires_at", A)], {})],
    "logs": [([("at", A)], {"expireAfterSeconds": 30 * 86400})],
    "ui_msgs": [([("chat_id", A), ("msg_id", A)], {}), ([("at", A)], {"expireAfterSeconds": 2 * 86400})],
}
COLLECTIONS = ("users", "sessions", "plans", "chats", *INDEXES)
