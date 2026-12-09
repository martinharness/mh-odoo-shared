from odoo import models


class VeloxChargeWizardRefundSourceGuard(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _find_refund_source_transaction_id(self):
        """Use only a directly linked original Velox transaction.

        Never choose an arbitrary recent transaction for the same customer/card.
        If no direct source can be identified, the refund workflow falls back to
        a standalone credit to the explicitly selected Customer Vault card.
        """
        self.ensure_one()
        refund_amount = abs(self.amount)
        token = self.token_id

        if (
            self.invoice_id
            and self.invoice_id.mh_velox_charge_state == "charged"
            and self.invoice_id.mh_velox_charge_transaction_id
            and self.invoice_id.mh_velox_charge_amount >= refund_amount
        ):
            return self.invoice_id.mh_velox_charge_transaction_id

        if (
            self.sale_order_id
            and self.sale_order_id.mh_velox_charge_state == "charged"
            and self.sale_order_id.mh_velox_charge_transaction_id
            and self.sale_order_id.mh_velox_charge_amount >= refund_amount
        ):
            return self.sale_order_id.mh_velox_charge_transaction_id

        origin_names = []
        if self.sale_order_id and self.sale_order_id.origin:
            origin_names = [
                name.strip()
                for name in self.sale_order_id.origin.split(",")
                if name.strip()
            ]

        if origin_names:
            order_domain = [
                ("name", "in", origin_names),
                ("partner_id", "child_of", self.partner_id.commercial_partner_id.id),
                ("mh_velox_charge_state", "=", "charged"),
                ("mh_velox_charge_transaction_id", "!=", False),
                ("mh_velox_charge_amount", ">=", refund_amount),
            ]
            if token:
                order_domain.append(("mh_velox_payment_token_id", "=", token.id))
            source_order = self.env["sale.order"].sudo().search(
                order_domain,
                order="id desc",
                limit=1,
            )
            if source_order:
                return source_order.mh_velox_charge_transaction_id

        return ""
