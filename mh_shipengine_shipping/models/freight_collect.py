"""Website "Freight Collect" and "Send us a prepaid label" delivery methods.

Two $0 delivery methods for customers who pay their own shipping:

* Freight Collect (mh_collect_mode 'account'): at checkout (the Extra Info
  step) the customer picks Loomis, Purolator or UPS and enters their
  account number. It is kept on the order and saved to the customer's
  Courier Accounts tab, so Print Collect Label on the MH Shipping screen
  bills that account.
* Send us a prepaid label (mh_collect_mode 'prepaid_label'): for customers
  who book their own label (Freightcom and the like). Once the order is
  packed, "Email Box Details" on the MH Shipping screen sends them the
  box sizes and weights and asks them to reply with the label.

The two methods are created once, published, by data/freight_collect_data.xml
(never re-created after that), and can be renamed or unpublished like any
other delivery method. Checkout shows them as "Your account" / "Your label"
instead of "Free" (controllers/checkout.py).
"""

from odoo import _, api, fields, models

from .customer_courier_account import COURIER_ACCOUNT_CARRIERS

COLLECT_MODES = [
    ("account", "Freight Collect (customer's courier account)"),
    ("prepaid_label", "Customer sends a prepaid label"),
]
COLLECT_COURIERS = [c for c in COURIER_ACCOUNT_CARRIERS if c[0] in ("loomis", "purolator", "ups")]


class DeliveryCarrierCollect(models.Model):
    _inherit = "delivery.carrier"

    mh_collect_mode = fields.Selection(
        COLLECT_MODES, string="Customer Pays Shipping",
        help="Freight Collect: the website asks for the customer's courier and account number. "
        "Prepaid label: the customer books and sends us their own label.")

    @api.model
    def _mh_ensure_collect_carriers(self):
        """Create the two website methods once (called from data)."""
        template = self.sudo().search([("delivery_type", "=", "fixed"), ("product_id", "!=", False)], limit=1)
        if not template:
            return False
        specs = [
            ("account", 4, _("Freight Collect - bill my courier account"), _("Your account"),
             _("We ship on your own Loomis, Purolator or UPS account. You will be asked for the "
               "courier and your account number on the next step.")),
            ("prepaid_label", 5, _("I will send a prepaid shipping label"), _("Your label"),
             _("Book your own shipping (e.g. Freightcom). Once your order is packed we email you "
               "the box sizes and weights; reply with your prepaid label and we ship it.")),
        ]
        for mode, sequence, name, label, description in specs:
            if self.sudo().with_context(active_test=False).search([("mh_collect_mode", "=", mode)], limit=1):
                continue
            values = {
                "name": name,
                "delivery_type": "fixed",
                "fixed_price": 0.0,
                "product_id": template.product_id.id,
                "mh_collect_mode": mode,
                "sequence": sequence,
                "is_published": True,
            }
            if "mh_quote_shipping_later_label" in self._fields:
                values["mh_quote_shipping_later_label"] = label
            if "carrier_description" in self._fields:
                values["carrier_description"] = description
            self.sudo().create(values)
        return True


class SaleOrderCollect(models.Model):
    _inherit = "sale.order"

    mh_collect_mode = fields.Selection(related="carrier_id.mh_collect_mode", string="Customer Pays Shipping")
    mh_collect_courier = fields.Selection(COLLECT_COURIERS, string="Collect Courier", copy=False)
    mh_collect_account = fields.Char(string="Collect Account #", copy=False)

    def write(self, vals):
        if vals.get("mh_collect_account"):
            vals = dict(vals, mh_collect_account=str(vals["mh_collect_account"]).strip().upper()[:30])
        return super().write(vals)

    def _mh_collect_prefill(self):
        """Fill the courier / account from the customer's Courier Accounts."""
        for order in self:
            if order.mh_collect_mode != "account" or order.mh_collect_account:
                continue
            partner = order.partner_shipping_id or order.partner_id
            accounts = self.env["mh.shipengine.courier.account"].sudo().search([
                ("partner_id", "in", (partner | partner.commercial_partner_id | order.partner_id.commercial_partner_id).ids),
                ("carrier", "in", [c[0] for c in COLLECT_COURIERS]),
                ("account_number", "!=", False),
            ], limit=1)
            if accounts:
                order.sudo().write({"mh_collect_courier": accounts.carrier,
                                    "mh_collect_account": accounts.account_number})

    def _mh_collect_missing(self):
        self.ensure_one()
        return self.mh_collect_mode == "account" and not (self.mh_collect_courier and self.mh_collect_account)

    def _mh_collect_save_account(self):
        """Save the entered account on the customer's Courier Accounts tab."""
        Account = self.env["mh.shipengine.courier.account"].sudo()
        for order in self:
            if order.mh_collect_mode != "account" or not (order.mh_collect_courier and order.mh_collect_account):
                continue
            partner = order.partner_id.commercial_partner_id
            number = order.mh_collect_account.strip().upper()
            existing = Account.search([("partner_id", "in", (partner | order.partner_id).ids),
                                       ("carrier", "=", order.mh_collect_courier)])
            if any((a.account_number or "").strip().upper() == number for a in existing):
                continue
            Account.create({"partner_id": partner.id, "carrier": order.mh_collect_courier,
                            "account_number": number})
            order.message_post(body=_("Freight Collect: %(c)s account %(n)s saved on %(p)s's Courier Accounts.") % {
                "c": dict(COLLECT_COURIERS).get(order.mh_collect_courier), "n": number, "p": partner.name})

    def _mh_collect_note(self):
        self.ensure_one()
        if self.mh_collect_mode == "account":
            if self.mh_collect_account:
                return _("Freight Collect on the customer's %(c)s account %(n)s - use Print Collect Label.") % {
                    "c": dict(COLLECT_COURIERS).get(self.mh_collect_courier, ""), "n": self.mh_collect_account}
            return _("Freight Collect - the customer gave no account number yet.")
        if self.mh_collect_mode == "prepaid_label":
            return _("The customer sends a prepaid label - pack, then Email Box Details.")
        return ""
