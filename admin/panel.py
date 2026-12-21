"""Admin panel menu."""
from admin import admins
from utils.ui import btn, kb


async def admin_panel(ctx):
    if ctx.is_admin:
        rows = [[btn("💬 Batch Message", "cl", "PRIMARY"), btn("💾 Backup", "bk", "SUCCESS")],
                [btn("💎 Premium", "pa", "PRIMARY")]]
        if admins.is_owner(ctx.uid):
            rows.append([btn("👮 Admins", "ad")])
        await ctx.show("Admin Panel", "", kb(*rows))
