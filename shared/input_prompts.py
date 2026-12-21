"""Prompts and the 'Input Needed' screen used by the Advance flows."""
import re

from utils.ui import btn, kb, nav


WAIT = 300


NAME = re.compile(r"[^<>&\n]{1,40}")


PROMPTS = {
    "name": "Send a name for the organisation (max 40 characters, no < > &).",
    "rename": "Send the new name (max 40 characters, no < > &).",
    "cvbot": "Send the converter bot @username.\nOpen that bot once with your account and press Start.",
    "phone": "Send your Telegram <b>phone number</b> with country code, like <code>+919876543210</code>.\n"
             "I delete your message after reading it.",
    "code": "Telegram sent a <b>login code</b> to your Telegram app (or SMS).\n"
            "Send it with <b>spaces or dashes</b> between the digits, like <code>1 2 3 4 5</code>. "
            "If you send it plainly Telegram may block the login.",
    "password": "Two-step verification is on. Send your Telegram <b>2FA password</b>. "
                "I delete your message after reading it.",
    "session": "Send the <b>session string</b> of your Telegram account (Pyrogram/Kurigram format). "
               "I delete your message after reading it.\n⚠️ It gives full access to that account. "
               "It is stored unencrypted in your database.",
    "bf_start": "Send the <b>start</b> link or message ID of the first old post to convert.",
    "bf_end": "Send the <b>end</b> link or message ID of the last old post (a range from start to end).\n"
              "Or choose: <b>Till latest</b> = up to the newest post now, <b>Continue</b> = from the start post "
              "to the newest, and then keep taking every new post that arrives.",
}


async def ask(ctx, field: str, back: str, **extra):
    await ctx.set_state(WAIT, kind="adv", field=field, **extra)
    rows = []
    if field == "bf_start":
        rows.append([btn("⏮ From the very beginning", "ao:bfbeg")])
    if field == "bf_end":
        rows.append([btn("⏭ Till latest post", "ao:bflat"), btn("♾ Continue (new posts too)", "ao:bfcont")])
    await ctx.show("Input Needed", PROMPTS[field], kb(*rows, [btn("❌ Cancel", back)], nav()))
