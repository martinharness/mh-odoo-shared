"""Warn before charging a card when the customer already has credit on account.

A customer with an unused credit - money left over on an earlier payment, an
unused credit note, a deposit taken against a different order - can otherwise
be charged the full amount on their card while that credit sits unused. It
turns up most often where an earlier payment was more than the invoice it was
applied to, and the remainder was never noticed.

The Charge Velox Card window now shows a warning with the amount and where it
comes from. Opened from an invoice it also offers "Apply Credit to Invoice",
which applies the credit through Odoo's own outstanding-credits mechanism and
drops the amount to charge to what is left. It never blocks the charge: a
customer may want the credit kept for another order.

Deposits tagged to THIS order are left out - they are applied to its invoice
automatically when it posts (mh_order_deposit).

Imported last in ``wizards/__init__.py``.
"""

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class VeloxChargeWizardCreditWarning(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    mh_credit_amount = fields.Monetary(
        string="Customer Credit on Account",
        currency_field="currency_id",
        compute="_compute_mh_credit",
    )
    mh_credit_refs = fields.Char(
        string="Credit From",
        compute="_compute_mh_credit",
    )
    mh_amount_after_credit = fields.Monetary(
        string="Left to Charge After Credit",
        currency_field="currency_id",
        compute="_compute_mh_credit",
    )

    # ------------------------------------------------------------------
    # which credits count
    # ------------------------------------------------------------------
    def _mh_credit_own_orders(self):
        """The order(s) this charge is for; their own deposits are not 'spare'."""
        self.ensure_one()
        orders = self.sale_order_id
        if self.invoice_id:
            orders |= self.invoice_id.invoice_line_ids.sale_line_ids.order_id
        return orders

    def _mh_credit_lines(self):
        """Unreconciled receivable credit lines of the customer, oldest first."""
        self.ensure_one()
        partner = self.partner_id.commercial_partner_id
        if not partner:
            return self.env["account.move.line"]
        company = (self.invoice_id or self.sale_order_id).company_id or self.env.company
        lines = self.env["account.move.line"].sudo().search([
            ("partner_id", "child_of", partner.id),
            ("company_id", "=", company.id),
            ("account_id.account_type", "=", "asset_receivable"),
            ("parent_state", "=", "posted"),
            ("reconciled", "=", False),
            ("amount_residual", "<", 0),
        ], order="date, id")
        own = self._mh_credit_own_orders()
        if own and "amh_sale_order_id" in self.env["account.payment"]._fields:
            lines = lines.filtered(
                lambda line: not (line.payment_id and line.payment_id.amh_sale_order_id in own)
            )
        if self.invoice_id:
            lines = lines.filtered(lambda line: line.move_id != self.invoice_id)
        return lines

    @api.depends("partner_id", "invoice_id", "sale_order_id", "amount", "currency_id")
    def _compute_mh_credit(self):
        for wizard in self:
            lines = wizard._mh_credit_lines() if wizard.partner_id else wizard.env["account.move.line"]
            company_currency = (wizard.invoice_id or wizard.sale_order_id).company_id.currency_id \
                or wizard.env.company.currency_id
            credit = -sum(lines.mapped("amount_residual"))
            if wizard.currency_id and company_currency and wizard.currency_id != company_currency:
                credit = company_currency._convert(
                    credit, wizard.currency_id, wizard.env.company, fields.Date.context_today(wizard)
                )
            refs = []
            for line in lines[:4]:
                ref = line.payment_id.name if line.payment_id else line.move_id.name
                refs.append("%s (%.2f)" % (ref, -line.amount_residual))
            if len(lines) > 4:
                refs.append(_("+%s more") % (len(lines) - 4))
            wizard.mh_credit_amount = credit
            wizard.mh_credit_refs = ", ".join(refs)
            wizard.mh_amount_after_credit = max((wizard.amount or 0.0) - credit, 0.0)

    # ------------------------------------------------------------------
    # apply
    # ------------------------------------------------------------------
    def action_mh_apply_credit(self):
        """Apply the customer's credit to this invoice, then lower the charge."""
        self.ensure_one()
        invoice = self.invoice_id
        if not invoice:
            raise UserError(_("Credit can only be applied from an invoice."))
        if invoice.move_type not in ("out_invoice", "out_receipt"):
            raise UserError(_("Credit can only be applied to a customer invoice."))
        if invoice.state == "draft":
            invoice.action_post()
        if invoice.state != "posted":
            raise UserError(_("The invoice must be posted before credit can be applied."))

        wanted = set(self._mh_credit_lines().ids)
        widget = invoice.invoice_outstanding_credits_debits_widget or {}
        content = (widget.get("content") or []) if isinstance(widget, dict) else []
        applied_before = invoice.amount_residual
        for item in content:
            if invoice.currency_id.is_zero(invoice.amount_residual):
                break
            line_id = item.get("id")
            if line_id in wanted:
                invoice.js_assign_outstanding_line(line_id)

        applied = applied_before - invoice.amount_residual
        if invoice.currency_id.is_zero(applied):
            raise UserError(_(
                "Odoo could not apply the customer's credit to this invoice. "
                "Add it from the invoice's Outstanding credits panel instead."
            ))
        invoice.message_post(body=_(
            "Customer credit of %(amount).2f %(currency)s applied from the Charge Velox Card window.",
            amount=applied,
            currency=invoice.currency_id.name,
        ))

        if invoice.currency_id.is_zero(invoice.amount_residual):
            return self._return_to_record(invoice)

        self.amount = invoice.amount_residual
        return {
            "type": "ir.actions.act_window",
            "name": _("Charge Velox Card"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
            "context": dict(self.env.context),
        }
