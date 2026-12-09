"""Tag online quote/checkout payments as order deposits.

When a customer pays a public quote link (or checks out on the website) with a
Velox card, the transaction creates a real customer payment - not a down-payment
invoice - because AMH keeps ``sale.automatic_invoice`` off. That payment simply
was not linked back to its sales order, so it never appeared on the order's
Deposits smart button the way a deposit taken in the back office does.

Stamping ``amh_sale_order_id`` on the payment here unifies the online flow with
the back-office deposit workflow (see ``mh_order_deposit``). The
``account.move._post`` hook then reconciles the tagged payment to the final
invoice exactly like any other order deposit. This is purely additive: it never
changes how the payment posts, captures or reconciles.
"""

from odoo import models


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _create_payment(self, **extra_create_values):
        payment = super()._create_payment(**extra_create_values)
        order = self.sale_order_ids[:1]
        if payment and order and "amh_sale_order_id" in payment._fields:
            for pay in payment:
                if not pay.amh_sale_order_id:
                    pay.amh_sale_order_id = order.id
        return payment
