from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class PayFactoRefundConfirmWizard(models.TransientModel):
    _name = "mh.payfacto.refund.confirm.wizard"
    _description = "Confirm PayFacto / 360 Terminal Refund"

    charge_wizard_id = fields.Many2one(
        "mh.payfacto.charge.wizard",
        string="Terminal Transaction",
        required=True,
        readonly=True,
        ondelete="cascade",
    )
    sale_order_id = fields.Many2one(
        related="charge_wizard_id.sale_order_id",
        string="Sales Order",
        readonly=True,
    )
    currency_id = fields.Many2one(
        related="charge_wizard_id.currency_id",
        readonly=True,
    )
    refund_amount = fields.Monetary(
        string="Refund Amount",
        currency_field="currency_id",
        compute="_compute_refund_amount",
        readonly=True,
    )
    refund_passcode = fields.Char(
        string="Refund Passcode",
        copy=False,
    )

    @api.depends("charge_wizard_id.amount")
    def _compute_refund_amount(self):
        for wizard in self:
            wizard.refund_amount = abs(wizard.charge_wizard_id.amount or 0.0)

    def action_confirm_refund(self):
        self.ensure_one()
        charge_wizard = self.charge_wizard_id.exists()
        if not charge_wizard:
            raise ValidationError(_("The terminal transaction wizard has expired. Reopen Charge Terminal and try again."))
        if not charge_wizard._is_negative_counter_sale():
            raise ValidationError(_("This confirmation is only valid for a negative counter-sale refund."))
        if not self.refund_passcode:
            raise ValidationError(_("Enter the refund passcode."))

        charge_wizard.refund_passcode = self.refund_passcode
        return charge_wizard._action_negative_counter_sale()


class PayFactoChargeWizardRefundConfirmation(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    is_negative_sale_order = fields.Boolean(
        string="Negative Sales Order",
        compute="_compute_is_negative_sale_order",
    )
    # Shown in place of `amount` when the sales order total is negative. The form
    # gives it the same visible label as `amount` so the wizard reads identically
    # either way; the field itself keeps a distinct label, because two fields on
    # one model sharing a label is what Odoo warns about at every module update.
    signed_sale_order_total = fields.Monetary(
        string="Sales Order Total (Signed)",
        related="sale_order_id.amount_total",
        currency_field="currency_id",
        readonly=True,
    )

    @api.depends("sale_order_id.amount_total", "sale_order_id.currency_id")
    def _compute_is_negative_sale_order(self):
        for wizard in self:
            order = wizard.sale_order_id
            wizard.is_negative_sale_order = bool(
                order
                and order.currency_id.compare_amounts(order.amount_total, 0.0) < 0
            )

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        sale_order_id = values.get("sale_order_id") or self.env.context.get("default_sale_order_id")
        sale_order = self.env["sale.order"].browse(sale_order_id).exists() if sale_order_id else self.env["sale.order"]
        if sale_order and sale_order.currency_id.compare_amounts(sale_order.amount_total, 0.0) < 0:
            values["amount"] = sale_order.amount_total
            values["posting_option"] = "counter_sale"
            values.setdefault("partner_id", sale_order.partner_id.commercial_partner_id.id)
            values.setdefault("currency_id", sale_order.currency_id.id)
        return values

    @api.model_create_multi
    def create(self, vals_list):
        for values in vals_list:
            sale_order_id = values.get("sale_order_id") or self.env.context.get("default_sale_order_id")
            sale_order = self.env["sale.order"].browse(sale_order_id).exists() if sale_order_id else self.env["sale.order"]
            if sale_order and sale_order.currency_id.compare_amounts(sale_order.amount_total, 0.0) < 0:
                values["amount"] = sale_order.amount_total
                values["posting_option"] = "counter_sale"
                values.setdefault("partner_id", sale_order.partner_id.commercial_partner_id.id)
                values.setdefault("currency_id", sale_order.currency_id.id)
        return super().create(vals_list)

    @api.onchange("sale_order_id")
    def _onchange_sale_order_refund_total(self):
        for wizard in self:
            order = wizard.sale_order_id
            if order and order.currency_id.compare_amounts(order.amount_total, 0.0) < 0:
                wizard.amount = order.amount_total
                wizard.posting_option = "counter_sale"

    def _open_refund_confirmation(self):
        self.ensure_one()
        if self.sale_order_id and self.sale_order_id.currency_id.compare_amounts(self.sale_order_id.amount_total, 0.0) < 0:
            self.amount = self.sale_order_id.amount_total
            self.posting_option = "counter_sale"

        confirmation = self.env["mh.payfacto.refund.confirm.wizard"].create({
            "charge_wizard_id": self.id,
        })
        return {
            "type": "ir.actions.act_window",
            "name": _("Confirm Terminal Refund"),
            "res_model": "mh.payfacto.refund.confirm.wizard",
            "res_id": confirmation.id,
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "new",
        }

    def action_pay_process(self):
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._open_refund_confirmation()
        return super().action_pay_process()

    def action_counter_sale_pay_deliver(self):
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._open_refund_confirmation()
        return super().action_counter_sale_pay_deliver()

    def action_counter_sale_refund(self):
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._open_refund_confirmation()
        return super().action_counter_sale_refund()
