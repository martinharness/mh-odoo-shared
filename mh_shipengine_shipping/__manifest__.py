{
    "name": "MH Shipping",
    "version": "19.0.5.7.0",
    "category": "Inventory/Delivery",
    "summary": "Rate shopping and labels straight from Purolator, Canada Post, Loomis, UPS and DHL Express",
    "description": "Rate shopping, labels, voids and website checkout rates straight from "
    "Purolator, Canada Post, Loomis, UPS and DHL Express (US and abroad) over their own connections (Company > Courier "
    "Connections), all couriers asked at the same time. Worked from one MH Shipping screen "
    "on the sales order and the delivery: every delivery with its label, tracking and "
    "billing, the customer's checkout choice, packages (SFH board weight included) and "
    "rates side by side; backorders can be labelled from the order and their charge "
    "lands on its own line. Canada Post and Loomis close the day with a manifest; a Loomis, Purolator or UPS label can book its own driver pickup (e.g. at the customer for an inbound label); UPS and "
    "Canada Post handle US / international customs; collect labels bill the customer's "
    "own Purolator, Loomis or UPS account, which website customers can enter at checkout (Freight Collect) - or they send a prepaid label. Also: the Account at HH checkout package "
    "choice, SFH order lines, the Shipping Label (4x6) report for IoT printers and the "
    "Rate Log. ShipTime was retired in Nov 2026; technical names keep the historical "
    "mh_shipengine prefix.",
    "author": "Aaron Martin Harness Ltd (shared as-is)",
    "license": "LGPL-3",
    "depends": [
        "sale",
        "sale_stock",
        "stock",
        "delivery",
        "website_sale",
    ],
    "data": [
        "security/ir.model.access.csv",
        "data/hh_package_website_form_data.xml",
        "data/freight_collect_data.xml",
        "data/mh_shipping_hold_email_template.xml",
        "data/report_shiptime_label.xml",
        "views/res_company_views.xml",
        "views/res_company_direct_views.xml",
        "views/delivery_carrier_views.xml",
        "views/sale_order_views.xml",
        "views/shipengine_rate_change_confirm_views.xml",
        "views/shipengine_wizard_views.xml",
        "views/shipengine_wizard_amh_views.xml",
        "views/shiptime_missing_rates_views.xml",
        "views/shiptime_no_signature_views.xml",
        "views/stock_picking_views.xml",
        "views/stock_picking_sale_order_button.xml",
        "views/account_move_views.xml",
        "views/website_sale_extra_info_templates.xml",
        "views/res_partner_views.xml",
        "views/shiptime_rate_log_views.xml",
        "views/purolator_direct_views.xml",
        "views/canada_post_direct_views.xml",
        "views/loomis_direct_views.xml",
        "views/ups_direct_views.xml",
        "views/dhl_direct_views.xml",
        "views/loomis_pickup_views.xml",
        "views/freight_collect_views.xml",
        "views/shiptime_retired_views.xml",
    ],
    "installable": True,
    "application": False,
    "assets": {
        "web.assets_frontend": [
            "mh_shipengine_shipping/static/src/js/checkout_delivery_sort.js",
            "mh_shipengine_shipping/static/src/js/checkout_rates_nonblocking.js",
            "mh_shipengine_shipping/static/src/js/checkout_no_rate_notice.js",
        ],
        "web.assets_backend": [
            "mh_shipengine_shipping/static/src/js/shipengine_wizard_enter.js",
            "mh_shipengine_shipping/static/src/js/shipengine_download_and_return.js",
            "mh_shipengine_shipping/static/src/scss/mh_shipping.scss",
        ],
    },
}
