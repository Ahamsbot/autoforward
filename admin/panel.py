"""Admin panel menu."""
from utils.ui import btn, kb


async def admin_panel(ctx):
    if ctx.is_admin:
        await ctx.show("Admin Panel", "", kb([btn("💬 Batch Message", "cl", "PRIMARY"), btn("💾 Backup", "bk", "SUCCESS")],
                                            [btn("💎 Premium", "pa", "PRIMARY")]))
