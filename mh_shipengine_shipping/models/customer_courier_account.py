"""Customer courier accounts — a customer's own third-party carrier billing
account, used for "ship collect" (bill the customer's UPS / Purolator / Loomis
account instead of ours). First imported from the EBMS ARCUSTSE table.

The carrier is a fixed list (it was free text until 19.0.5.5.0; the
migration maps the old text onto it), so Print Collect Label finds the
account for the courier being labelled.
"""
from odoo import fields, models

COURIER_ACCOUNT_CARRIERS = [
    ("loomis", "Loomis Express"),
    ("purolator", "Purolator"),
    ("ups", "UPS"),
    ("canada_post", "Canada Post"),
    ("dhl", "DHL Express"),
    ("fedex", "FedEx"),
    ("gls", "GLS"),
    ("other", "Other"),
]


class MhShipEngineCourierAccount(models.Model):
    _name = "mh.shipengine.courier.account"
    _description = "Customer Courier Account (ship collect)"
    _order = "carrier, id"
    _rec_name = "account_number"

    partner_id = fields.Many2one(
        "res.partner",
        string="Customer",
        ondelete="cascade",
        index=True,
        required=True,
    )
    carrier = fields.Selection(COURIER_ACCOUNT_CARRIERS, string="Carrier")
    account_number = fields.Char(string="Account #")


class ResPartner(models.Model):
    _inherit = "res.partner"

    courier_account_ids = fields.One2many(
        "mh.shipengine.courier.account",
        "partner_id",
        string="Courier Accounts (Collect)",
    )
