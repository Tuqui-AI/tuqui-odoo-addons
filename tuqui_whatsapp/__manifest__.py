{
    "name": "Tuqui Companion - WhatsApp",
    "version": "19.0.0.4.0",
    "category": "Productivity",
    "summary": (
        "An AI agent answers your customers on a WhatsApp number of your Odoo. Choose the agent in Tuqui, with no "
        "automation rules to write: it replies in the same chat, and steps aside for a while when someone on your team replies. "
        "Requires the free Tuqui Companion module, Odoo's WhatsApp app (Enterprise) and a paid Tuqui plan. "
        "For Odoo.sh and On-Premise."
    ),
    "author": "Tuqui-AI",
    "website": "https://tuqui.com",
    "license": "LGPL-3",
    "images": ["static/description/portada.png"],
    "depends": [
        "tuqui",
        "whatsapp",
    ],
    "data": [
        "security/ir.model.access.csv",
        "data/res_partner_data.xml",
        "views/whatsapp_account_views.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": False,
}
