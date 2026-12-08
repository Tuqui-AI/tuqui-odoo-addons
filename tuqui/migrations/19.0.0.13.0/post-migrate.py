def migrate(cr, version):
    if not version:
        # Fresh install: the field default applies.
        return
    # Upgrade path: existing OAuth clients keep write access (prior behaviour).
    cr.execute("UPDATE tuqui_oauth_client SET read_only = false")
