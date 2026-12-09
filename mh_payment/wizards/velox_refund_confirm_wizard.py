from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class VeloxRefundConfirmWizard(models.TransientModel):
    _name = "mh.velox.refund.confirm.wizard"
    _description = "Confirm Velox Refund"

    charge_wizard_id = fields.Many2one(
        "mh.velox.charge.wizard",
        string="Velox Transaction",
        required=True,
        readonly=True,
        ondelete="cascade",
    )
    sale_order_id = fields.Many2one(
        related="charge_wizard_id.sale_order_id",
        string="Sales Order",
        readonly=True,
    )
    invoice_id = fields.Many2one(
        related="charge_wizard_id.invoice_id",
        string="Credit Note",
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
    posting_option = fields.Selection(
        related="charge_wizard_id.posting_option",
        string="Selected Action",
        readonly=True,
    )
    refund_confirmation = fields.Char(
        string="Type REFUND to Confirm",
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
            raise ValidationError(_(
                "The Velox transaction wizard has expired. Reopen Charge Velox Card and try again."
            ))
        if not charge_wizard._is_refund_operation():
            raise ValidationError(_("This confirmation is only valid for a Velox refund."))
        if (self.refund_confirmation or "").strip() != "REFUND":
            raise ValidationError(_("Type REFUND exactly to confirm the customer refund."))
        return charge_wizard._action_refund_with_option(charge_wizard.posting_option)


class VeloxChargeWizardRefundSupport(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    invoice_id = fields.Many2one(
        "account.move",
        string="Invoice / Credit Note",
        readonly=True,
        domain=[("move_type", "in", ("out_invoice", "out_receipt", "out_refund"))],
    )
    amount = fields.Monetary(
        string="Amount to Charge / Refund",
        currency_field="currency_id",
        required=True,
    )

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        sale_order_id = values.get("sale_order_id") or self.env.context.get("default_sale_order_id")
        invoice_id = values.get("invoice_id") or self.env.context.get("default_invoice_id")
        sale_order = self.env["sale.order"].browse(sale_order_id).exists() if sale_order_id else self.env["sale.order"]
        invoice = self.env["account.move"].browse(invoice_id).exists() if invoice_id else self.env["account.move"]

        if invoice and invoice.move_type == "out_refund":
            values["amount"] = -abs(invoice.amount_residual or invoice.amount_total or 0.0)
            values["posting_option"] = "pay_invoice"
            values["note"] = _("Refund selected Velox card.")
        elif sale_order and sale_order.currency_id.compare_amounts(sale_order.amount_total, 0.0) < 0:
            values["amount"] = sale_order.amount_total
            values["posting_option"] = "pay_process"
            values["note"] = _("Refund selected Velox card.")
        return values

    @api.model_create_multi
    def create(self, vals_list):
        for values in vals_list:
            sale_order_id = values.get("sale_order_id") or self.env.context.get("default_sale_order_id")
            invoice_id = values.get("invoice_id") or self.env.context.get("default_invoice_id")
            sale_order = self.env["sale.order"].browse(sale_order_id).exists() if sale_order_id else self.env["sale.order"]
            invoice = self.env["account.move"].browse(invoice_id).exists() if invoice_id else self.env["account.move"]
            if invoice and invoice.move_type == "out_refund":
                values["amount"] = -abs(invoice.amount_residual or invoice.amount_total or 0.0)
                values["posting_option"] = "pay_invoice"
            elif sale_order and sale_order.currency_id.compare_amounts(sale_order.amount_total, 0.0) < 0:
                values["amount"] = sale_order.amount_total
                values.setdefault("posting_option", "pay_process")
                values.setdefault("partner_id", sale_order.partner_id.commercial_partner_id.id)
                values.setdefault("currency_id", sale_order.currency_id.id)
        return super().create(vals_list)

    @api.onchange("sale_order_id", "invoice_id")
    def _onchange_refund_source(self):
        for wizard in self:
            if wizard.invoice_id and wizard.invoice_id.move_type == "out_refund":
                wizard.amount = -abs(wizard.invoice_id.amount_residual or wizard.invoice_id.amount_total or 0.0)
                wizard.currency_id = wizard.invoice_id.currency_id
            elif wizard.sale_order_id and wizard.sale_order_id.currency_id.compare_amounts(
                wizard.sale_order_id.amount_total, 0.0
            ) < 0:
                wizard.amount = wizard.sale_order_id.amount_total
                wizard.currency_id = wizard.sale_order_id.currency_id

    @api.onchange("posting_option")
    def _onchange_posting_option(self):
        result = super()._onchange_posting_option()
        for wizard in self:
            if wizard.invoice_id and wizard.invoice_id.move_type == "out_refund":
                wizard.amount = -abs(wizard.invoice_id.amount_residual or wizard.invoice_id.amount_total or 0.0)
                wizard.currency_id = wizard.invoice_id.currency_id
            elif wizard.sale_order_id and wizard.sale_order_id.currency_id.compare_amounts(
                wizard.sale_order_id.amount_total, 0.0
            ) < 0:
                wizard.amount = wizard.sale_order_id.amount_total
                wizard.currency_id = wizard.sale_order_id.currency_id
        return result

    def _is_refund_operation(self):
        self.ensure_one()
        if self.invoice_id and self.invoice_id.move_type == "out_refund":
            return True
        if self.sale_order_id and self.sale_order_id.currency_id.compare_amounts(
            self.sale_order_id.amount_total, 0.0
        ) < 0:
            return True
        return self.currency_id.compare_amounts(self.amount, 0.0) < 0

    def _ensure_guard_rail_state(self):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._ensure_guard_rail_state()

        if not self.register_payment:
            raise ValidationError(_(
                "Register Odoo Payment must stay enabled. This guard rail prevents a Velox refund without an Accounting payment."
            ))
        if self.currency_id.compare_amounts(self.amount, 0.0) >= 0:
            raise ValidationError(_("The refund amount must be negative."))
        if not self.token_id.provider_ref:
            raise ValidationError(_("The selected card does not have a Velox vault reference."))
        if self.token_id.provider_id != self.provider_id:
            raise ValidationError(_("The selected card does not belong to the selected Velox provider."))
        if not self.journal_id:
            raise ValidationError(_("Please select a payment journal."))
        if self.posting_option in ("pay_process", "down_payment") and not self.sale_order_id:
            raise ValidationError(_("A sale order is required for Pay & Process or Down Payment."))
        if self.posting_option == "pay_invoice" and not self.invoice_id:
            raise ValidationError(_("A credit note is required for Pay Invoice."))
        self.provider_id._velox_ensure_configured()

    def _get_open_posted_invoices(self, invoices):
        return invoices.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt", "out_refund")
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )

    def _ensure_amount_not_above_residual(self, invoices):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._ensure_amount_not_above_residual(invoices)
        residual = sum(invoices.mapped("amount_residual"))
        refund_amount = abs(self.amount)
        currency = self.currency_id or invoices[:1].currency_id
        if currency and currency.compare_amounts(refund_amount, residual) > 0:
            raise ValidationError(_(
                "The refund amount (%(amount).2f %(currency)s) is greater than the open credit-note balance "
                "(%(residual).2f %(currency)s).",
                amount=refund_amount,
                residual=residual,
                currency=currency.name,
            ))

    def _prepare_invoice_payment_invoices(self):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._prepare_invoice_payment_invoices()
        credit_note = self.invoice_id.sudo()
        if credit_note.move_type != "out_refund":
            raise ValidationError(_("A customer credit note is required for a Velox refund."))
        self._post_invoices(credit_note)
        open_credit_notes = self._get_open_posted_invoices(credit_note)
        if not open_credit_notes:
            raise UserError(_("No open posted credit-note balance was found."))
        self._ensure_amount_not_above_residual(open_credit_notes)
        return open_credit_notes

    def _prepare_regular_sale_invoices(self):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._prepare_regular_sale_invoices()

        sale_order = self.sale_order_id.sudo()
        credit_notes = sale_order.invoice_ids.filtered(
            lambda move: move.move_type == "out_refund"
            and move.state != "cancel"
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )
        if not credit_notes:
            try:
                created_moves = sale_order._create_invoices()
            except Exception as error:
                raise UserError(_(
                    "Odoo could not create the customer credit note before refunding Velox. "
                    "Process the return/delivery first if required. Original message: %s",
                    error,
                )) from error
            credit_notes = created_moves.filtered(lambda move: move.move_type == "out_refund")

        if not credit_notes:
            raise UserError(_(
                "The negative sales order did not create a customer credit note. No Velox refund was sent."
            ))
        self._post_invoices(credit_notes)
        open_credit_notes = self._get_open_posted_invoices(credit_notes)
        if not open_credit_notes:
            raise UserError(_("No open posted credit-note balance was found after processing."))
        self._ensure_amount_not_above_residual(open_credit_notes)
        return open_credit_notes

    def _prepare_down_payment_invoice(self):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._prepare_down_payment_invoice()

        sale_order = self.sale_order_id.sudo()
        before_invoices = sale_order.invoice_ids
        AdvanceWizard = self._get_sale_down_payment_wizard_model().with_context(
            active_model="sale.order",
            active_id=sale_order.id,
            active_ids=sale_order.ids,
        )
        wizard_fields = AdvanceWizard.fields_get()
        values = {"advance_payment_method": "fixed"}
        if "fixed_amount" in wizard_fields:
            values["fixed_amount"] = abs(self.amount)
        elif "amount" in wizard_fields:
            values["amount"] = abs(self.amount)

        try:
            wizard = AdvanceWizard.create(values)
            for method_name in ("create_invoices", "action_create_invoices", "_create_invoices"):
                if hasattr(wizard, method_name):
                    getattr(wizard, method_name)()
                    break
            else:
                raise UserError(_("No compatible down-payment creation method was found."))
        except Exception as error:
            raise UserError(_(
                "Odoo could not create the refund down-payment credit note. No Velox refund was sent. "
                "Original message: %s",
                error,
            )) from error

        new_moves = sale_order.invoice_ids - before_invoices
        credit_notes = new_moves.filtered(lambda move: move.move_type == "out_refund")
        if not credit_notes:
            raise UserError(_(
                "The negative down-payment action did not create a customer credit note. "
                "No Velox refund was sent; use Pay & Process instead."
            ))
        self._post_invoices(credit_notes)
        open_credit_notes = self._get_open_posted_invoices(credit_notes)
        self._ensure_amount_not_above_residual(open_credit_notes)
        return open_credit_notes

    def _register_invoice_payment(self, invoices, transaction_id):
        self.ensure_one()
        if not self._is_refund_operation():
            return super()._register_invoice_payment(invoices, transaction_id)
        invoices = self._get_open_posted_invoices(invoices)
        if not invoices:
            raise UserError(_("No open posted credit note was available for payment registration."))
        try:
            register = self.env["account.payment.register"].with_context(
                active_model="account.move",
                active_ids=invoices.ids,
            ).create({
                "amount": abs(self.amount),
                "journal_id": self.journal_id.id,
                "payment_date": fields.Date.context_today(self),
                "communication": "Velox refund %s" % (transaction_id or ""),
            })
            register.action_create_payments()
        except Exception as error:
            raise UserError(_(
                "Velox refund succeeded, but Odoo could not register the outbound Accounting payment. "
                "Please register/reconcile it manually. Velox transaction ID: %(transaction)s. "
                "Original message: %(message)s",
                transaction=transaction_id or "",
                message=error,
            )) from error

    def _find_refund_source_transaction_id(self):
        self.ensure_one()
        refund_amount = abs(self.amount)
        token = self.token_id

        direct_records = self.invoice_id | self.sale_order_id.invoice_ids
        direct_invoice = direct_records.filtered(
            lambda move: move.mh_velox_charge_state == "charged"
            and move.mh_velox_charge_transaction_id
            and move.mh_velox_charge_amount >= refund_amount
        ).sorted("id", reverse=True)[:1]
        if direct_invoice:
            return direct_invoice.mh_velox_charge_transaction_id

        invoice_domain = [
            ("partner_id", "child_of", self.partner_id.commercial_partner_id.id),
            ("move_type", "in", ("out_invoice", "out_receipt")),
            ("state", "=", "posted"),
            ("mh_velox_charge_state", "=", "charged"),
            ("mh_velox_charge_transaction_id", "!=", False),
            ("mh_velox_charge_amount", ">=", refund_amount),
        ]
        if token:
            invoice_domain.append(("mh_velox_payment_token_id", "=", token.id))
        source_invoice = self.env["account.move"].sudo().search(
            invoice_domain,
            order="mh_velox_charged_at desc, id desc",
            limit=1,
        )
        if source_invoice:
            return source_invoice.mh_velox_charge_transaction_id

        order_domain = [
            ("partner_id", "child_of", self.partner_id.commercial_partner_id.id),
            ("mh_velox_charge_state", "=", "charged"),
            ("mh_velox_charge_transaction_id", "!=", False),
            ("mh_velox_charge_amount", ">=", refund_amount),
        ]
        if token:
            order_domain.append(("mh_velox_payment_token_id", "=", token.id))
        source_order = self.env["sale.order"].sudo().search(
            order_domain,
            order="mh_velox_charged_at desc, id desc",
            limit=1,
        )
        return source_order.mh_velox_charge_transaction_id if source_order else ""

    def _submit_velox_refund(self, order_reference, description):
        self.ensure_one()
        source_transaction_id = self._find_refund_source_transaction_id()
        if source_transaction_id:
            response = self.provider_id.sudo()._velox_refund_transaction(
                source_transaction_id,
                amount=abs(self.amount),
                order_reference=order_reference,
                description=description,
            )
            return response, "refund", source_transaction_id

        response = self.provider_id.sudo()._velox_credit_vault_card(
            self.token_id.sudo(),
            amount=abs(self.amount),
            order_reference=order_reference,
            description=description,
        )
        return response, "credit", ""

    def _mark_records_refunded(self, credit_notes, transaction_id, refund_mode, source_transaction_id):
        self.ensure_one()
        token = self.token_id.sudo()
        sale_order = self.sale_order_id.sudo()
        picking = self.picking_id.sudo()
        refund_vals = {
            "mh_velox_payment_token_id": token.id,
            "mh_velox_charge_state": "refunded",
            "mh_velox_charge_transaction_id": transaction_id,
            "mh_velox_charge_amount": -abs(self.amount),
            "mh_velox_charged_at": fields.Datetime.now(),
        }
        if sale_order:
            sale_order.write(refund_vals)
        if credit_notes:
            credit_notes.sudo().write(refund_vals)

        body = _(
            "Velox refund approved and posted successfully.<br/>"
            "Selected action: %(option)s<br/>"
            "Card: %(card)s<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Gateway operation: %(mode)s<br/>"
            "Source transaction ID: %(source)s<br/>"
            "Velox refund transaction ID: %(transaction)s",
            option=dict(self._fields["posting_option"].selection).get(self.posting_option, self.posting_option),
            card=token._mh_velox_display_name(),
            amount=abs(self.amount),
            currency=self.currency_id.name,
            mode=refund_mode,
            source=source_transaction_id or _("Standalone card credit"),
            transaction=transaction_id or "",
        )
        if sale_order:
            sale_order.message_post(body=body)
        if picking:
            picking.message_post(body=body)
        for credit_note in credit_notes:
            credit_note.message_post(body=body)

    def _mark_refund_failed(self, message):
        self.ensure_one()
        body = _("Velox refund failed: %s") % message
        vals = {"mh_velox_charge_state": "failed"}
        if self.sale_order_id:
            self.sale_order_id.sudo().write(vals)
            self.sale_order_id.message_post(body=body)
        if self.invoice_id:
            self.invoice_id.sudo().write(vals)
            self.invoice_id.message_post(body=body)
        if self.picking_id:
            self.picking_id.sudo().message_post(body=body)

    def _open_refund_confirmation(self, posting_option):
        self.ensure_one()
        self.posting_option = posting_option
        if self.invoice_id and self.invoice_id.move_type == "out_refund":
            self.amount = -abs(self.invoice_id.amount_residual or self.invoice_id.amount_total or 0.0)
        elif self.sale_order_id and self.sale_order_id.currency_id.compare_amounts(
            self.sale_order_id.amount_total, 0.0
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

    def _action_refund_with_option(self, posting_option):
        self.ensure_one()
        self.posting_option = posting_option
        self._ensure_guard_rail_state()
        credit_notes = self._prepare_accounting_documents()

        order_reference = "ODOO-VELOX-REFUND-%s-%s" % (
            posting_option.upper().replace("_", "-"),
            uuid4().hex[:10],
        )
        description = self.invoice_id.name or self.sale_order_id.name or order_reference

        try:
            response, refund_mode, source_transaction_id = self._submit_velox_refund(
                order_reference,
                description,
            )
        except Exception as error:
            self._mark_refund_failed(str(error))
            raise

        transaction_id = self.provider_id._velox_extract_transaction_id(response)
        if not self.provider_id._velox_is_approved(response):
            message = self.provider_id._velox_get_error_message(response)
            self._mark_refund_failed(message)
            raise UserError(_("Velox refund failed: %s") % message)

        try:
            self._register_invoice_payment(credit_notes, transaction_id)
        except Exception:
            self._mark_records_refunded(
                credit_notes,
                transaction_id,
                refund_mode,
                source_transaction_id,
            )
            raise

        self._mark_records_refunded(
            credit_notes,
            transaction_id,
            refund_mode,
            source_transaction_id,
        )

        if posting_option == "down_payment":
            return self._return_to_record(self.sale_order_id)
        if credit_notes:
            return self._return_to_record(credit_notes[:1])
        return self._return_to_record(self.sale_order_id or self.invoice_id)

    def action_pay_process(self):
        self.ensure_one()
        if self._is_refund_operation():
            return self._open_refund_confirmation("pay_process")
        return super().action_pay_process()

    def action_down_payment(self):
        self.ensure_one()
        if self._is_refund_operation():
            return self._open_refund_confirmation("down_payment")
        return super().action_down_payment()

    def action_pay_invoice(self):
        self.ensure_one()
        if self._is_refund_operation():
            return self._open_refund_confirmation("pay_invoice")
        return super().action_pay_invoice()

    def action_charge(self):
        self.ensure_one()
        if self._is_refund_operation():
            return self._open_refund_confirmation(self.posting_option)
        return super().action_charge()
