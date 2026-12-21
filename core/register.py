"""Wires every feature module to the router. Add a new feature module to FEATURES and it is live."""
from admin import admins, backup_restore, premium
from advance import engine_backup, routes as advance_routes
from core.guard import Router
from shared import batch_message, destinations, media_fx, old_schedule, sf_routes
from user import logout, panel

# order = the order the buttons / typed inputs are registered
FEATURES = (panel, advance_routes, backup_restore, sf_routes, media_fx, destinations, engine_backup,
            batch_message, premium, logout, old_schedule, admins)


def register_all(bot, repo, cfg, scheduler, media, converter, backup, engine_backup_svc=None) -> None:
    router = Router(bot, repo, cfg)
    router.media = media
    router.converter = converter
    router.backup = backup
    router.engine_backup = engine_backup_svc
    for module in FEATURES:
        module.register(router, scheduler)
    router.install()
