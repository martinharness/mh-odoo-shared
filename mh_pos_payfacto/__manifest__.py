{
    "name": "AMH POS PayFacto / 360 Payments Terminal",
    "version": "19.0.1.8.0",
    "category": "Sales/Point of Sale",
    "summary": "Connect Odoo POS and backend sales/invoices to a PayFacto/360 Payments semi-integrated terminal",
    "author": "Aaron Martin Harness Ltd",
    "license": "LGPL-3",
    "depends": ["account", "point_of_sale", "sale_stock"],
    "data": [
        "security/ir.model.access.csv",
        "views/pos_payment_method_views.xml",
        "views/res_config_settings_views.xml",
        "views/payfacto_charge_wizard_views.xml",
        "views/payfacto_charge_selected_invoices.xml",
        "views/payfacto_refund_confirm_wizard_views.xml",
        "views/payfacto_sale_order_views.xml",
        "views/payfacto_account_move_views.xml",
        "views/payfacto_account_payment_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "mh_pos_payfacto/static/src/backend/pos_payment_provider_cards_payfacto.xml",
            "mh_pos_payfacto/static/src/backend/pos_payment_provider_cards_payfacto.js",
        ],
        "point_of_sale._assets_pos": [
            "mh_pos_payfacto/static/src/app/utils/payment/payment_payfacto.js",
        ],
    },
    "installable": True,
    "application": False,
}
