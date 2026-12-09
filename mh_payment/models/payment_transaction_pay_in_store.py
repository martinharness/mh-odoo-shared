"""Mark Pay in Store website orders with a "Pay in Store" payment term.

A customer who picks Pay in Store at checkout gets a confirmed sales order
(website_sale_collect confirms on-site orders), but nothing on the order said
the money is still to be collected at pickup. The order's Payment Terms are set
to "Pay in Store", which shows on the sales order, its printout and the
invoice, and replaces the customer's usual term for that order only.

Which term: one whose "Website Payment Provider" is the Pay in Store provider
if there is one, otherwise the "Pay in Store" term this module ships.

Set when the transaction is processed (it lands in "pending"), before the
order is confirmed, so the confirmation email already shows the term.
"""

import logging

from odoo import models

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _apply_updates(self, payment_data):
        result = super()._apply_updates(payment_data)
        for tx in self.filtered(
            lambda t: t.provider_code == "custom"
            and t.provider_id.custom_mode == "on_site"
            and t.sale_order_ids
        ):
            term = tx._mh_pay_in_store_payment_term()
            if not term:
                continue
            orders = tx.sale_order_ids.sudo().filtered(
                lambda so: so.state in ("draft", "sent", "sale") and so.payment_term_id != term
            )
            if orders:
                orders.write({"payment_term_id": term.id})
        return result

    def _mh_pay_in_store_payment_term(self):
        self.ensure_one()
        Term = self.env["account.payment.term"].sudo()
        company = self.sale_order_ids[:1].company_id or self.provider_id.company_id
        company_domain = ["|", ("company_id", "=", False), ("company_id", "=", company.id)]
        if "website_payment_provider_id" in Term._fields:
            term = Term.search(
                [("website_payment_provider_id", "=", self.provider_id.id)] + company_domain, limit=1
            )
            if term:
                return term
        term = self.env.ref("mh_payment.payment_term_pay_in_store", raise_if_not_found=False)
        if term and term.sudo().active and term.sudo().company_id in (company, self.env["res.company"]):
            return term.sudo()
        return Term
