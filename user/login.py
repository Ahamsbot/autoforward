"""Login / Logout screen and the Telegram account login (phone code, 2FA, session string)."""
import html
import re

from pyrogram.errors import (
    ApiIdInvalid, FloodWait, PasswordHashInvalid, PhoneCodeEmpty, PhoneCodeExpired,
    PhoneCodeInvalid, PhoneNumberBanned, PhoneNumberInvalid)

from converter.sessions import NeedPassword
from shared.input_prompts import ask
from utils.status import mark
from utils.ui import btn, kb, nav


async def session_screen(ctx, note=""):
    await ctx.router.converter.sessions.login_cancel(ctx.uid)
    has = bool(await ctx.repo.session_of(ctx.uid))
    rows = [[btn("📱 Login with phone number", "ao:ask:phone")], [btn("✏️ Paste session string", "ao:ask:session")]]
    if has:
        rows.append([btn("🗑 Remove session", "ao:sessdel")])
    await ctx.show("Account Session", f"{note}\n🔑 Saved: {mark(has)}\nThe account sends your posts to converter "
                   "bots and reads their replies (a bot cannot message another bot).", kb(*rows, nav("af")))


async def login_done(ctx, session: str, name: str):
    sessions = ctx.router.converter.sessions
    await sessions.drop(ctx.uid)  # replace a running one
    await ctx.repo.save_session(ctx.uid, session)
    await ctx.repo.clear_state(ctx.uid)
    await session_screen(ctx, f"✅ Logged in as {html.escape(name)}. Session saved.")


async def login_step(ctx, field: str, raw: str):
    """One step of the phone login. Returns an error text (same step is asked again) or None when handled."""
    sessions = ctx.router.converter.sessions
    try:
        if field == "phone":
            digits = re.sub(r"\D", "", raw)
            if not 7 <= len(digits) <= 15:
                return "Send the number with country code, like +919876543210."
            await sessions.login_start(ctx.uid, "+" + digits)
            return await ask(ctx, "code", "ao:sess")
        if field == "code":
            code = re.sub(r"\D", "", raw)
            if not 4 <= len(code) <= 8:
                return "Send the code you received, like 1 2 3 4 5."
            session, name = await sessions.login_code(ctx.uid, code)
        else:
            if not raw:
                return "Send your 2FA password."
            session, name = await sessions.login_password(ctx.uid, raw)
    except NeedPassword:
        return await ask(ctx, "password", "ao:sess")
    except PhoneNumberInvalid:
        return "That phone number is not valid."
    except PhoneNumberBanned:
        return "That number is banned by Telegram."
    except (PhoneCodeInvalid, PhoneCodeEmpty):
        return "Wrong code. Send it again."
    except PhoneCodeExpired:
        await sessions.login_cancel(ctx.uid)
        await ctx.repo.clear_state(ctx.uid)
        await session_screen(ctx, "⌛ The code expired. Start the login again.")
        return None
    except PasswordHashInvalid:
        return "Wrong password. Send it again."
    except FloodWait as e:
        return f"Too many attempts. Try again in {e.value} seconds."
    except ApiIdInvalid:
        return "API_ID / API_HASH in the server .env are wrong."
    except ValueError as e:
        await sessions.login_cancel(ctx.uid)
        await ctx.repo.clear_state(ctx.uid)
        await session_screen(ctx, f"❌ {html.escape(str(e))}")
        return None
    except Exception as e:
        await sessions.login_cancel(ctx.uid)
        return f"Login failed ({type(e).__name__}). Start again."
    return await login_done(ctx, session, name)


async def login_menu(ctx):
    has = bool(await ctx.repo.session_of(ctx.uid))
    status = "✅ Telegram account connected" if has else "⚠️ Telegram account not logged in"
    await ctx.show("Login / Logout", status, kb([btn("🔑 Account Login", "ao:sess", "SUCCESS"), btn("🚪 Logout", "lo", "DANGER")]))
