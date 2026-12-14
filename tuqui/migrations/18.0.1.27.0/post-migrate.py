from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    # The domain report cron was noupdate, so dropping its XML leaves the record behind.
    env = api.Environment(cr, SUPERUSER_ID, {})
    cron = env.ref("tuqui.ir_cron_tuqui_report_frame_origins", raise_if_not_found=False)
    if cron:
        # Unlinking a cron leaves its parent server action (_inherits) in place.
        action = cron.ir_actions_server_id
        cron.unlink()
        action.unlink()
    env["ir.config_parameter"].search(
        [("key", "in", ("tuqui.extra_embed_origins", "tuqui.platform_embed_origins"))]
    ).unlink()
    cr.execute("ALTER TABLE tuqui_oauth_client DROP COLUMN IF EXISTS reported_embed_origins")
