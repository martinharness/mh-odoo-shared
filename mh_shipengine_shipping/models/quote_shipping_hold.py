from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    mh_hold_quote_for_shipping = fields.Boolean(
        string="Hold Quotation to add Shipping",
        default=True,
        help=(
            "When a website order is left as a quotation (pre-payment methods such as "
            "e-Transfer or PayPal) AND the customer chose a shipping option whose cost "
            "we still have to determine - a delivery method flagged 'Quote Shipping "
            "Later' (e.g. 'We determine and charge the best way') or 'Include Package "
            "from Harness Hardware' - do NOT email the customer a payable quotation. "
            "Instead send a short 'order received, quotation with shipping to follow' "
            "confirmation, so nobody pays before the shipping charge is added.\n\n"
            "Orders that already carry a real shipping amount (Loomis, UPS, Free Pickup "
            "in store, ...) are unaffected and receive their quotation as usual, and "
            "orders on approved terms still confirm straight to a sales order."
        ),
    )


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _mh_shipping_quote_pending(self):
        """True when this order's shipping cost still has to be determined.

        Two website choices leave the shipping charge open:

        * a delivery method flagged 'Quote Shipping Later' - the "We determine and
          charge the best way" / billed-later carriers, and
        * 'Include Package from Harness Hardware', which we pack and re-rate before
          a real shipping charge exists.

        Delivery methods with a known cost are NOT pending - a free pickup, Loomis,
        UPS, ... - so their quotation is sent as usual (leave 'Quote Shipping Later'
        off on those).
        """
        self.ensure_one()
        carrier = self.carrier_id
        if carrier and getattr(carrier, "mh_quote_shipping_later", False):
            return True
        if self._amh_get_hh_package_choice() == "yes":
            return True
        return False

    def _amh_get_hh_package_choice(self):
        """The 'Include Package from Harness Hardware' choice, tolerating absence."""
        self.ensure_one()
        if "mh_include_hh_package" in self._fields:
            return self.mh_include_hh_package
        return False

    def _mh_hold_quote_for_shipping(self):
        """True when the quotation should be held back so shipping can be added.

        Gated by the company switch (Hold Quotation to add Shipping) so the whole
        behaviour can be turned off in one place; only ever applies to orders whose
        shipping is still pending.
        """
        self.ensure_one()
        company = self.company_id or self.env.company
        return bool(
            getattr(company, "mh_hold_quote_for_shipping", False)
            and self._mh_shipping_quote_pending()
        )
