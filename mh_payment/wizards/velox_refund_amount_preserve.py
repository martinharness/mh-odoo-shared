from odoo import _, models


class VeloxChargeWizardRefundAmountPreserve(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _open_refund_confirmation(self, posting_option):
        """Keep a manually entered negative refund amount when opening confirmation."""
        self.ensure_one()
        self.posting_option = posting_option

        if not self.amount or self.currency_id.compare_amounts(self.amount, 0.0) >= 0:
            if self.invoice_id and self.invoice_id.move_type == "out_refund":
                self.amount = -abs(
                    self.invoice_id.amount_residual
                    or self.invoice_id.amount_total
                    or 0.0
                )
            elif self.sale_order_id and self.sale_order_id.currency_id.compare_amounts(
                self.sale_order_id.amount_total,
                0.0,
            ) < 0:
                self.amount = self.sale_order_id.amount_total

        confirmation = self.env["mh.velox.refund.confirm.wizard"].create({
            "charge_wizard_id": self.id,
        })
        return {
            "type": "ir.actions.act_window",
            "name": _("Confirm Velox Refund"),
            "res_model": "mh.velox.refund.confirm.wizard",
            "res_id": confirmation.id,
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "new",
        }
