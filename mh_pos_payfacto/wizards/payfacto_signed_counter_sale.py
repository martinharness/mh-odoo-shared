import json

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


# Change this before using the module. It is the only thing gating a refund
# through the terminal, so it must not stay at the shipped value.
_REFUND_PASSCODE = "000000"


class PayFactoSignedCounterSaleWizard(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    refund_passcode = fields.Char(
        string="Refund Passcode",
        copy=False,
        help="Required when Counter Sale: Pay & Deliver is processing a negative sales order.",
    )

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        sale_order_id = values.get("sale_order_id") or self.env.context.get("default_sale_order_id")
        if sale_order_id:
            sale_order = self.env["sale.order"].browse(sale_order_id)
            if sale_order.exists() and sale_order.currency_id.compare_amounts(sale_order.amount_total, 0.0) < 0:
                values["amount"] = sale_order.amount_total
                values["posting_option"] = "counter_sale"
                values.setdefault("note", _("Standalone counter-sale refund."))
        return values

    def _is_negative_counter_sale(self):
        self.ensure_one()
        if not self.sale_order_id:
            return False
        currency = self.sale_order_id.currency_id
        return (
            currency.compare_amounts(self.sale_order_id.amount_total, 0.0) < 0
            or currency.compare_amounts(self.amount, 0.0) < 0
        )

    def _validate_negative_counter_sale(self):
        self.ensure_one()
        sale_order = self.sale_order_id.sudo()
        if not sale_order:
            raise ValidationError(_("A sales order is required for a standalone terminal refund."))
        if sale_order.state == "cancel":
            raise ValidationError(_("A cancelled sales order cannot be refunded."))
        if (self.refund_passcode or "").strip() != _REFUND_PASSCODE:
            raise ValidationError(_("Incorrect refund passcode."))

        currency = sale_order.currency_id
        if currency.compare_amounts(sale_order.amount_total, 0.0) >= 0:
            raise ValidationError(_(
                "A standalone terminal refund requires a sales order with a negative total."
            ))
        if currency.compare_amounts(self.amount, 0.0) >= 0:
            raise ValidationError(_("Enter the refund amount as a negative value."))
        if currency.compare_amounts(abs(self.amount), abs(sale_order.amount_total)) != 0:
            raise ValidationError(_(
                "The terminal refund must match the sales order total: %(amount).2f %(currency)s.",
                amount=abs(sale_order.amount_total),
                currency=currency.name,
            ))

        lines = sale_order.order_line.filtered(
            lambda line: not line.display_type and not line.is_downpayment
        )
        if not lines:
            raise ValidationError(_("Add at least one refund line before processing the terminal refund."))

        stock_lines = lines.filtered(lambda line: line.product_id.type != "service")
        invalid_stock_lines = stock_lines.filtered(
            lambda line: line.product_uom_id.compare(line.product_uom_qty, 0.0) >= 0
        )
        if invalid_stock_lines:
            raise ValidationError(_(
                "Every physical product on a standalone refund must have a negative quantity. "
                "Correct these lines: %s",
                ", ".join(invalid_stock_lines.mapped("product_id.display_name")),
            ))

        positive_lines = lines.filtered(
            lambda line: currency.compare_amounts(line.price_subtotal, 0.0) > 0
        )
        if positive_lines:
            raise ValidationError(_(
                "Mixed sales and refunds are not supported by this counter-sale action. "
                "All line subtotals must be zero or negative."
            ))

        tracked_lines = stock_lines.filtered(lambda line: line.product_id.tracking != "none")
        if tracked_lines:
            raise ValidationError(_(
                "Tracked products must be returned manually so lot/serial numbers can be entered: %s",
                ", ".join(tracked_lines.mapped("product_id.display_name")),
            ))

        existing_documents = sale_order.invoice_ids.filtered(lambda move: move.state != "cancel")
        if existing_documents:
            raise ValidationError(_(
                "This negative sales order already has an invoice or credit note. "
                "Open that document instead of processing the refund again."
            ))
        if sale_order.mh_payfacto_charge_state == "refunded":
            raise ValidationError(_("This sales order is already marked as refunded."))

        return sale_order, lines, stock_lines

    def _refund_move(self, move):
        return (
            bool(getattr(move, "to_refund", False))
            or move.location_id.usage == "customer"
            or move.location_dest_id.usage == "customer"
        )

    def _refund_pickings(self, sale_order, states):
        pickings = sale_order.picking_ids.filtered(
            lambda picking: picking.state in states
            and any(self._refund_move(move) for move in picking.move_ids)
        )
        return pickings.sorted(
            key=lambda picking: (
                0 if any(move.location_id.usage == "customer" for move in picking.move_ids) else 1,
                picking.id,
            )
        )

    def _confirm_and_validate_negative_delivery(self, sale_order, stock_lines):
        self.ensure_one()
        if sale_order.state in ("draft", "sent"):
            sale_order.action_confirm()

        open_pickings = self._refund_pickings(
            sale_order,
            ("draft", "waiting", "confirmed", "partially_available", "assigned"),
        )
        done_pickings = self._refund_pickings(sale_order, ("done",))
        if stock_lines and not open_pickings and not done_pickings:
            raise UserError(_(
                "Odoo did not create a stock return for the negative product quantities. "
                "Review the product routes and quantities before retrying."
            ))

        validated_pickings = self.env["stock.picking"]
        for picking in open_pickings:
            picking = picking.sudo()
            if picking.state == "draft":
                picking.action_confirm()
            if picking.state in ("waiting", "confirmed", "partially_available"):
                try:
                    picking.action_assign()
                except UserError:
                    # Customer returns do not require stock reservation at the customer location.
                    pass

            moves = picking.move_ids.filtered(
                lambda move: move.state not in ("done", "cancel") and self._refund_move(move)
            )
            for move in moves:
                if move.product_id.tracking != "none":
                    raise UserError(_(
                        "Return %(transfer)s contains tracked product %(product)s. "
                        "Enter its lot/serial number manually.",
                        transfer=picking.name,
                        product=move.product_id.display_name,
                    ))
                if move.product_uom_qty:
                    move.quantity = abs(move.product_uom_qty)
                    if "picked" in move._fields:
                        move.picked = True

            result = picking.with_context(cancel_backorder=True).button_validate()
            if result is not True and picking.state != "done":
                raise UserError(_(
                    "Odoo returned a manual validation wizard for %(transfer)s. "
                    "Open the transfer and complete it manually.",
                    transfer=picking.name,
                ))
            validated_pickings |= picking

        for picking in validated_pickings:
            picking.message_post(body=_(
                "Counter Sale: Pay & Deliver auto-validated this negative-quantity return."
            ))
        return validated_pickings | done_pickings

    def _create_negative_credit_note(self, sale_order):
        self.ensure_one()
        credit_notes = sale_order.invoice_ids.filtered(
            lambda move: move.state != "cancel" and move.move_type == "out_refund"
        )
        if not credit_notes:
            credit_notes = sale_order._create_invoices(final=True)

        drafts = credit_notes.filtered(lambda move: move.state == "draft")
        if drafts:
            drafts.action_post()
        credit_notes = credit_notes.filtered(
            lambda move: move.state == "posted" and move.move_type == "out_refund"
        )
        if not credit_notes:
            raise UserError(_(
                "Odoo did not create a posted customer credit note from the negative sales order."
            ))

        residual = sum(credit_notes.mapped("amount_residual"))
        if sale_order.currency_id.compare_amounts(abs(self.amount), residual) > 0:
            raise UserError(_(
                "The credit note residual (%(residual).2f %(currency)s) is less than the terminal refund "
                "(%(refund).2f %(currency)s).",
                residual=residual,
                refund=abs(self.amount),
                currency=sale_order.currency_id.name,
            ))
        return credit_notes

    def _register_negative_credit_payment(self, credit_notes, transaction_id):
        self.ensure_one()
        signed_amount = self.amount
        try:
            self.amount = abs(signed_amount)
            self._register_invoice_payment(credit_notes, transaction_id)
        finally:
            self.amount = signed_amount

    def _record_standalone_refund(self, sale_order, credit_notes, transaction_id, auth_code, response):
        self.ensure_one()
        values = {
            "mh_payfacto_terminal_payment_method_id": self.payment_method_id.id,
            "mh_payfacto_charge_state": "refunded",
            "mh_payfacto_charge_transaction_id": transaction_id,
            "mh_payfacto_charge_auth_code": auth_code,
            "mh_payfacto_charge_amount": -abs(self.amount),
            "mh_payfacto_charged_at": fields.Datetime.now(),
            "mh_payfacto_latest_response": json.dumps(response or {}, sort_keys=True),
        }
        sale_order.write(values)
        if credit_notes:
            credit_notes.write(values)

        body = _(
            "Standalone PayFacto / 360 terminal refund approved.<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Transaction ID: %(transaction)s<br/>"
            "Auth code: %(auth)s",
            amount=abs(self.amount),
            currency=sale_order.currency_id.name,
            transaction=transaction_id or "",
            auth=auth_code or "",
        )
        sale_order.message_post(body=body)
        for credit_note in credit_notes:
            credit_note.message_post(body=body)

    def _manual_followup_notification(self, sale_order, error):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Terminal refund approved — manual follow-up required"),
                "message": str(error),
                "type": "warning",
                "sticky": True,
                "next": self._return_to_record(sale_order),
            },
        }

    def _action_negative_counter_sale(self):
        self.ensure_one()
        sale_order, _lines, stock_lines = self._validate_negative_counter_sale()
        self.posting_option = "counter_refund"

        payload, response = self._refund_terminal()
        if not self._is_approved(response):
            message = self._error_message(response)
            self._mark_charge_failed(message, response)
            raise UserError(_("PayFacto / 360 terminal refund failed: %s") % message)

        approved_amount = abs(self._approved_amount(response))
        transaction_id = self._extract_transaction_id(response, payload)
        auth_code = self._extract_auth_code(response)
        if sale_order.currency_id.compare_amounts(approved_amount, abs(self.amount)) != 0:
            self._record_standalone_refund(
                sale_order,
                self.env["account.move"],
                transaction_id,
                auth_code,
                response,
            )
            return self._manual_followup_notification(
                sale_order,
                _(
                    "The terminal approved %(approved).2f %(currency)s, but the sales order refund is "
                    "%(expected).2f %(currency)s. No stock or accounting documents were processed.",
                    approved=approved_amount,
                    expected=abs(self.amount),
                    currency=sale_order.currency_id.name,
                ),
            )

        credit_notes = self.env["account.move"]
        try:
            self._confirm_and_validate_negative_delivery(sale_order, stock_lines)
            credit_notes = self._create_negative_credit_note(sale_order)
            self._register_negative_credit_payment(credit_notes, transaction_id)
        except Exception as error:
            self._record_standalone_refund(
                sale_order,
                credit_notes,
                transaction_id,
                auth_code,
                response,
            )
            sale_order.message_post(body=_(
                "The terminal refund succeeded, but Odoo could not finish the stock/accounting workflow.<br/>"
                "Error: %s",
                error,
            ))
            return self._manual_followup_notification(sale_order, error)

        self._record_standalone_refund(
            sale_order,
            credit_notes,
            transaction_id,
            auth_code,
            response,
        )
        return self._return_to_record(credit_notes[:1])

    def action_pay_process(self):
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._action_negative_counter_sale()
        return super().action_pay_process()

    def action_counter_sale_pay_deliver(self):
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._action_negative_counter_sale()
        return super().action_counter_sale_pay_deliver()

    def action_counter_sale_refund(self):
        # Compatibility with already-loaded/cached versions of the older wizard view.
        self.ensure_one()
        if self._is_negative_counter_sale():
            return self._action_negative_counter_sale()
        return super().action_counter_sale_refund()
