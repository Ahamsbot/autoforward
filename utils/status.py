"""The status block shown above every menu."""
import html

from utils.card import tree
from utils.timefmt import fmt_dt, now_utc

LINE = "━━━━━━━━━━━━━━"


def mark(on: bool) -> str:
    return "✅" if on else "❌"


def next_line(slot) -> str:
    if not slot:
        return "Not scheduled"
    title, when, count = slot
    return f"{html.escape(title)} at {fmt_dt(when)} ({count} posts)"


def status_text(title: str, o: dict, body: str = "") -> str:
    running = [html.escape(x["name"]) for x in o["orgs"] if x["enabled"] or x.get("dest_on")]
    toggles = [f"  {mark(x['enabled'] or x.get('dest_on', False))} {html.escape(x['name'])}"
               + (f"  (① {mark(x['enabled'])} ② {mark(bool(x.get('dest_on')))})" if x.get("kind") == "advance" else "")
               for x in o["orgs"][:10]]
    rows = [
        f"⚙️ Running: {', '.join(running[:5]) or 'Nothing'}",
        "🔀 Pipelines:\n" + ("\n".join(toggles) or "  ❌ Smart Forwarding"),
        f"📦 Queue: {o['pending']} pending • {o['failed']} failed",
        f"⏭ Next: {next_line(o['next'])}",
        f"🕒 Updated: {fmt_dt(now_utc())}",
    ]
    text = f"✨ <b>{title}</b>\n\n" + tree(rows)
    return text + (f"\n\n{body}" if body else "")
