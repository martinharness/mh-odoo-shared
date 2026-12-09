import json
import logging
import time
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class PayFactoChargeWizard(models.TransientModel):
    _name = "mh.payfacto.charge.wizard"
    _description = "Charge PayFacto / 360 Payments Terminal"

    posting_option = fields.Selection(
        [
            ("pay_process", "Pay & Process"),
            ("counter_sale", "Counter Sale: Pay & Deliver"),
            ("counter_refund", "Counter Sale: Refund"),
            ("down_payment", "Down Payment"),
            ("pay_invoice", "Pay Invoice"),
        ],
        string="Posting Option",
        required=True,
        default="pay_process",
    )
    sale_order_id = fields.Many2one("sale.order", string="Sale Order", readonly=True)
    invoice_id = fields.Many2one(
        "account.move",
        string="Invoice",
        readonly=True,
        domain=[("move_type", "in", ("out_invoice", "out_receipt"))],
    )
    partner_id = fields.Many2one("res.partner", string="Customer", required=True)
    payment_method_id = fields.Many2one(
        "pos.payment.method",
        string="Terminal Payment Method",
        required=True,
        domain=[("use_payment_terminal", "=", "payfacto")],
    )
    terminal_id = fields.Char(string="Terminal ID", related="payment_method_id.payfacto_terminal_id", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Currency", required=True)
    amount = fields.Monetary(
        string="Amount to Charge / Refund",
        currency_field="currency_id",
        required=True,
    )
    journal_id = fields.Many2one(
        "account.journal",
        string="Payment Journal",
        domain=[("type", "in", ("bank", "cash"))],
        help="Journal used to register/reconcile the Accounting payment after the terminal approves the charge or refund.",
    )
    register_payment = fields.Boolean(
        string="Register Odoo Payment",
        default=True,
        readonly=True,
        help="Guard rail: this remains enabled so the terminal charge/refund is represented in Accounting.",
    )
    note = fields.Text(
        string="Note",
        default="Charge the PayFacto / 360 Payments terminal from the backend.",
    )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)

        active_model = self.env.context.get("active_model")
        active_id = self.env.context.get("active_id")

        sale_order = self.env["sale.order"]
        invoice = self.env["account.move"]

        if active_model == "sale.order" and active_id:
            sale_order = self.env["sale.order"].browse(active_id)
        elif active_model == "account.move" and active_id:
            invoice = self.env["account.move"].browse(active_id)
            sale_order = invoice.invoice_line_ids.sale_line_ids.order_id[:1]

        if res.get("sale_order_id") and not sale_order:
            sale_order = self.env["sale.order"].browse(res["sale_order_id"])
        if res.get("invoice_id") and not invoice:
            invoice = self.env["account.move"].browse(res["invoice_id"])
            sale_order = invoice.invoice_line_ids.sale_line_ids.order_id[:1]

        if invoice:
            partner = invoice.partner_id.commercial_partner_id
            currency = invoice.currency_id
            amount = invoice.amount_residual or invoice.amount_total or 0.0
            posting_option = "pay_invoice"
        elif sale_order:
            partner = sale_order.partner_id.commercial_partner_id
            currency = sale_order.currency_id
            amount = self._get_sale_order_balance_amount(sale_order)
            if currency.compare_amounts(amount, 0.0) <= 0:
                amount = self._get_sale_order_refund_amount(sale_order)
            posting_option = "pay_process"
        else:
            partner = self.env.user.partner_id.commercial_partner_id
            currency = self.env.company.currency_id
            amount = 0.0
            posting_option = "pay_process"

        payment_method = self.env["pos.payment.method"].search([
            ("use_payment_terminal", "=", "payfacto"),
            ("active", "=", True),
        ], limit=1)

        if sale_order:
            res.setdefault("sale_order_id", sale_order.id)
        if invoice:
            res.setdefault("invoice_id", invoice.id)
        if partner:
            res.setdefault("partner_id", partner.id)
        if currency:
            res.setdefault("currency_id", currency.id)
        if payment_method:
            res.setdefault("payment_method_id", payment_method.id)
            if payment_method.journal_id:
                res.setdefault("journal_id", payment_method.journal_id.id)

        res.setdefault("amount", amount or 0.0)
        # Force the posting option: the field's own default ("pay_process")
        # already populated res, so setdefault would be a no-op here and an
        # invoice-opened wizard would stay in Pay & Process mode - which then
        # pulls the amount from the first source sale order (a penny off on an
        # invoice built from more than one order) instead of the invoice balance.
        res["posting_option"] = posting_option
        res.setdefault("register_payment", True)

        return res

    @api.model
    def _get_sale_order_balance_amount(self, sale_order):
        """Return the practical SO balance after posted paid/in-payment invoices/down payments."""
        sale_order = sale_order.sudo()
        currency = sale_order.currency_id

        invoices = sale_order.invoice_ids.filtered(
            lambda move: move.state != "cancel"
            and move.move_type in ("out_invoice", "out_receipt", "out_refund")
        )

        open_invoices = invoices.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt")
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )
        open_residual = sum(open_invoices.mapped("amount_residual"))
        if currency.compare_amounts(open_residual, 0.0) > 0:
            return open_residual

        paid_or_in_payment_invoices = invoices.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt")
            and move.payment_state in ("paid", "in_payment")
        )

        paid_amount = 0.0
        for invoice in paid_or_in_payment_invoices:
            paid_amount += invoice.amount_total

        balance = sale_order.amount_total - paid_amount
        if currency.compare_amounts(balance, 0.0) <= 0:
            return 0.0
        return balance

    @api.model
    def _get_sale_order_refund_amount(self, sale_order):
        invoice = self._get_latest_refundable_invoice_for_sale_order(sale_order)
        return invoice.amount_total if invoice else 0.0

    @api.model
    def _get_latest_refundable_invoice_for_sale_order(self, sale_order):
        sale_order = sale_order.sudo()
        invoices = sale_order.invoice_ids.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt")
            and move.amount_total > 0
        )
        preferred = invoices.filtered(lambda move: move.payment_state in ("paid", "in_payment", "partial"))
        return (preferred or invoices).sorted("id", reverse=True)[:1]

    @api.onchange("payment_method_id")
    def _onchange_payment_method_id(self):
        for wizard in self:
            if wizard.payment_method_id and wizard.payment_method_id.journal_id:
                wizard.journal_id = wizard.payment_method_id.journal_id

    @api.onchange("posting_option")
    def _onchange_posting_option(self):
        for wizard in self:
            if wizard.posting_option == "pay_invoice" and wizard.invoice_id:
                wizard.amount = (
                    wizard.invoice_id.amount_residual
                    or wizard.invoice_id.amount_total
                    or 0.0
                )
                wizard.currency_id = wizard.invoice_id.currency_id
            elif wizard.posting_option == "counter_refund":
                source_invoice = wizard._get_refund_source_invoice(raise_if_missing=False)
                if source_invoice:
                    wizard.amount = source_invoice.amount_total
                    wizard.currency_id = source_invoice.currency_id
            elif wizard.sale_order_id and wizard.posting_option in ("pay_process", "counter_sale", "down_payment"):
                wizard.currency_id = wizard.sale_order_id.currency_id
                if wizard.posting_option in ("pay_process", "counter_sale"):
                    wizard.amount = self._get_sale_order_balance_amount(wizard.sale_order_id)

    def _ensure_guard_rail_state(self):
        self.ensure_one()

        if not self.register_payment:
            raise ValidationError(_(
                "Register Odoo Payment must stay enabled. "
                "This guard rail prevents a terminal charge/refund without an Accounting payment."
            ))

        if self.amount <= 0:
            raise ValidationError(_("The charge/refund amount must be greater than zero."))

        if not self.payment_method_id or self.payment_method_id.use_payment_terminal != "payfacto":
            raise ValidationError(_("Please select a PayFacto / 360 Payments terminal payment method."))

        if not self.journal_id:
            raise ValidationError(_("Please select a payment journal."))

        if self.posting_option in ("pay_process", "counter_sale", "counter_refund", "down_payment") and not self.sale_order_id and not self.invoice_id:
            raise ValidationError(_("A sale order or invoice is required for this terminal action."))

        if self.posting_option == "pay_invoice" and not self.invoice_id:
            raise ValidationError(_("An invoice is required for Pay Invoice."))

    def _get_open_posted_invoices(self, invoices):
        return invoices.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt", "out_refund")
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )

    def _post_invoices(self, invoices):
        draft_invoices = invoices.filtered(lambda move: move.state == "draft")
        if draft_invoices:
            draft_invoices.action_post()
        return invoices

    def _ensure_amount_not_above_residual(self, invoices):
        self.ensure_one()
        residual = sum(invoices.mapped("amount_residual"))
        currency = self.currency_id or invoices[:1].currency_id
        if currency and currency.compare_amounts(self.amount, residual) > 0:
            raise ValidationError(_(
                "The charge amount (%(amount).2f %(currency)s) is greater than the open invoice balance "
                "(%(residual).2f %(currency)s).",
                amount=self.amount,
                residual=residual,
                currency=currency.name,
            ))

    def _prepare_invoice_payment_invoices(self):
        self.ensure_one()

        invoice = self.invoice_id.sudo()
        if invoice.move_type not in ("out_invoice", "out_receipt"):
            raise ValidationError(_("Only customer invoices can be paid with a terminal charge."))

        if invoice.payment_state in ("paid", "in_payment", "reversed"):
            raise ValidationError(_("This invoice is already paid, in payment, or reversed."))

        self._post_invoices(invoice)

        invoices = self._get_open_posted_invoices(invoice)
        if not invoices:
            raise UserError(_("No open posted invoice balance was found."))

        self._ensure_amount_not_above_residual(invoices)
        return invoices

    def _prepare_regular_sale_invoices(self):
        self.ensure_one()

        sale_order = self.sale_order_id.sudo()

        invoices = sale_order.invoice_ids.filtered(
            lambda move: move.move_type in ("out_invoice", "out_receipt")
            and move.state != "cancel"
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )

        if not invoices:
            try:
                invoices = sale_order._create_invoices()
            except Exception as error:
                raise UserError(_(
                    "Odoo could not create the regular invoice before charging the terminal. "
                    "Validate the delivery first, or use the Down Payment option. "
                    "Original message: %s",
                    error,
                )) from error

        if not invoices:
            raise UserError(_(
                "Odoo did not create an invoice. Validate the delivery first, or use the Down Payment option."
            ))

        self._post_invoices(invoices)

        open_invoices = self._get_open_posted_invoices(invoices)
        if not open_invoices:
            raise UserError(_("No open posted invoice balance was found after invoice processing."))

        self._ensure_amount_not_above_residual(open_invoices)
        return open_invoices

    def _get_sale_down_payment_wizard_model(self):
        try:
            return self.env["sale.advance.payment.inv"]
        except KeyError as error:
            raise UserError(_("The standard sale down-payment wizard is not available.")) from error

    def _prepare_down_payment_invoice(self):
        self.ensure_one()

        sale_order = self.sale_order_id.sudo()
        before_invoices = sale_order.invoice_ids

        AdvanceWizard = self._get_sale_down_payment_wizard_model().with_context(
            active_model="sale.order",
            active_id=sale_order.id,
            active_ids=sale_order.ids,
        )

        wizard_fields = AdvanceWizard.fields_get()
        values = {}

        if "advance_payment_method" in wizard_fields:
            values["advance_payment_method"] = "fixed"
        if "fixed_amount" in wizard_fields:
            values["fixed_amount"] = self.amount
        elif "amount" in wizard_fields:
            values["amount"] = self.amount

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
                "Odoo could not create the down-payment invoice before charging the terminal. "
                "Please check the Sales down-payment configuration. Original message: %s",
                error,
            )) from error

        new_invoices = sale_order.invoice_ids - before_invoices
        if not new_invoices:
            new_invoices = self.env["account.move"].search([
                ("invoice_origin", "=", sale_order.name),
                ("move_type", "in", ("out_invoice", "out_receipt")),
                ("state", "!=", "cancel"),
            ], order="id desc", limit=1)

        if not new_invoices:
            raise UserError(_("Odoo did not create a down-payment invoice."))

        self._post_invoices(new_invoices)

        open_invoices = self._get_open_posted_invoices(new_invoices)
        if not open_invoices:
            raise UserError(_("No open down-payment invoice balance was found after posting."))

        self._ensure_amount_not_above_residual(open_invoices)
        return open_invoices

    def _prepare_accounting_documents(self):
        self.ensure_one()

        if self.posting_option == "pay_invoice":
            return self._prepare_invoice_payment_invoices()
        if self.posting_option == "pay_process":
            return self._prepare_regular_sale_invoices()
        if self.posting_option == "down_payment":
            return self._prepare_down_payment_invoice()

        raise ValidationError(_("Unsupported posting option: %s") % self.posting_option)

    def _register_invoice_payment(self, invoices, transaction_id):
        self.ensure_one()

        if not self.journal_id:
            raise ValidationError(_("Please select a payment journal."))

        invoices = self._get_open_posted_invoices(invoices)
        if not invoices:
            raise UserError(_("No open posted invoice was available for payment registration."))

        try:
            register = self.env["account.payment.register"].with_context(
                active_model="account.move",
                active_ids=invoices.ids,
            ).create({
                "amount": self.amount,
                "journal_id": self.journal_id.id,
                "payment_date": fields.Date.context_today(self),
                "communication": "PayFacto / 360 %s" % (transaction_id or ""),
            })
            register.action_create_payments()
        except Exception as error:
            _logger.exception("Unable to register PayFacto / 360 terminal payment against invoice")
            raise UserError(_(
                "The terminal transaction succeeded, but Odoo could not automatically register the Accounting payment. "
                "Please register/reconcile it manually. Terminal transaction ID: %(transaction)s. "
                "Original message: %(message)s",
                transaction=transaction_id or "",
                message=error,
            )) from error

    def _transaction_payload(self, command):
        self.ensure_one()
        order_reference = "ODOO-PAYFACTO-%s-%s" % (
            command.upper().replace("_", "-"),
            uuid4().hex[:10],
        )
        source_name = self.invoice_id.name or self.sale_order_id.name or order_reference
        return {
            "command": command,
            "reference": order_reference,
            "invoice_number": source_name,
            "order_uuid": self.sale_order_id.name or "",
            "payment_uuid": order_reference,
            "amount": abs(self.amount),
            "currency": self.currency_id.name,
            "partner": self.partner_id.display_name,
            "requested_at": fields.Datetime.now().isoformat(),
            "note": self.note or "",
        }

    def _charge_payload(self):
        return self._transaction_payload("Sale")

    def _refund_payload(self):
        return self._transaction_payload("Refund")

    def _is_final_response(self, response):
        if not response or response.get("ResultFinal") is None:
            return True
        return str(response.get("ResultFinal")).lower() not in ("false", "0", "no")

    def _is_approved(self, response):
        result = str(
            response.get("ResultCode")
            or response.get("Status")
            or response.get("status")
            or response.get("result")
            or ""
        ).strip().lower()
        return response.get("approved") is True or result in ("approved", "success", "ok", "0", "00", "a") or result.startswith("approved")

    def _error_message(self, response):
        return (
            response.get("Message")
            or response.get("ErrorMessage")
            or response.get("ResponseText")
            or response.get("raw")
            or _("The PayFacto / 360 Payments terminal did not approve the transaction.")
        )

    def _parse_amount(self, value):
        if value in (None, False, ""):
            return False
        try:
            clean_value = str(value).replace("$", "").replace(",", "").strip()
            return float(Decimal(clean_value))
        except (InvalidOperation, ValueError):
            return False

    def _approved_amount(self, response):
        for key in ("Amount", "AmountString", "ApprovedAmount", "AuthorizedAmount", "approved_amount"):
            amount = self._parse_amount(response.get(key))
            if amount:
                return amount
        return self.amount

    def _extract_transaction_id(self, response, payload):
        for key in ("TransactionID", "TransactionId", "transaction_id", "TransID", "PNRef", "RefID"):
            if response.get(key):
                return str(response.get(key))
        return payload.get("reference") or ""

    def _extract_auth_code(self, response):
        for key in ("AuthCode", "AuthorizationCode", "auth_code"):
            if response.get(key):
                return str(response.get(key))
        return ""

    def _poll_final_response(self, payload, response):
        self.ensure_one()
        final_response = response or {}
        timeout = max(self.payment_method_id.sudo().payfacto_timeout or 180, 30)
        started_at = time.monotonic()

        while not self._is_final_response(final_response) and time.monotonic() - started_at < timeout:
            time.sleep(5)
            final_response = self.payment_method_id.sudo().proxy_payfacto_check_status(payload)

        return final_response

    def _charge_terminal(self):
        self.ensure_one()
        payload = self._charge_payload()
        payment_method = self.payment_method_id.sudo()

        try:
            response = payment_method.proxy_payfacto_sale(payload)
        except Exception as error:
            _logger.exception("PayFacto / 360 terminal sale request failed; trying status check before giving up")
            try:
                time.sleep(5)
                status_response = payment_method.proxy_payfacto_check_status(payload)
                if status_response and self._is_approved(status_response):
                    return payload, status_response
            except Exception:
                _logger.exception("PayFacto / 360 status check after failed sale request also failed")
            raise error

        return payload, self._poll_final_response(payload, response)

    def _refund_terminal(self):
        self.ensure_one()
        payload = self._refund_payload()
        payment_method = self.payment_method_id.sudo()

        try:
            response = payment_method.proxy_payfacto_refund(payload)
        except Exception as error:
            _logger.exception("PayFacto / 360 terminal refund request failed; trying status check before giving up")
            try:
                time.sleep(5)
                status_response = payment_method.proxy_payfacto_check_status(payload)
                if status_response and self._is_approved(status_response):
                    return payload, status_response
            except Exception:
                _logger.exception("PayFacto / 360 refund status check after failed refund request also failed")
            raise error

        return payload, self._poll_final_response(payload, response)

    def _get_counter_sale_pickings(self):
        self.ensure_one()
        return self.sale_order_id.sudo().picking_ids.filtered(
            lambda picking: picking.picking_type_code == "outgoing" and picking.state not in ("done", "cancel")
        ).sorted("id")

    def _ensure_counter_sale_delivery_possible(self):
        self.ensure_one()
        if not self.sale_order_id:
            raise ValidationError(_("A sale order is required for Counter Sale: Pay & Deliver."))

        pickings = self._get_counter_sale_pickings()
        if not pickings:
            raise UserError(_(
                "No open outgoing delivery was found for this sale order. "
                "Use Pay & Process for non-stock/service-only orders, or check whether the delivery is already done."
            ))

        tracked_moves = pickings.move_ids.filtered(
            lambda move: move.state not in ("done", "cancel")
            and move.product_uom_qty
            and move.product_id.tracking != "none"
        )
        if tracked_moves:
            product_names = ", ".join(sorted(set(tracked_moves.mapped("product_id.display_name"))))
            raise UserError(_(
                "Counter Sale: Pay & Deliver cannot force-deliver tracked products. "
                "Open the delivery and enter the required lot/serial numbers manually for: %s",
                product_names,
            ))

        return pickings

    def _force_validate_counter_sale_delivery(self):
        self.ensure_one()
        pickings = self._ensure_counter_sale_delivery_possible()
        validated_pickings = self.env["stock.picking"]

        for picking in pickings:
            picking = picking.sudo()
            if picking.state == "draft":
                picking.action_confirm()

            try:
                if picking.state in ("confirmed", "waiting", "partially_available"):
                    picking.action_assign()
            except UserError:
                _logger.info("Counter sale force delivery continued after reservation warning for %s", picking.name)

            moves = picking.move_ids.filtered(lambda move: move.state not in ("done", "cancel"))
            for move in moves:
                if move.product_id.tracking != "none":
                    raise UserError(_(
                        "Counter Sale: Pay & Deliver cannot force-deliver tracked product %s. "
                        "Open the delivery and enter lot/serial numbers manually.",
                        move.product_id.display_name,
                    ))
                if move.product_uom_qty:
                    move.quantity = move.product_uom_qty
                    if "picked" in move._fields:
                        move.picked = True

            result = picking.with_context(cancel_backorder=True).button_validate()
            if result is not True and picking.state != "done":
                raise UserError(_(
                    "Odoo could not automatically validate delivery %(delivery)s. "
                    "It returned a manual wizard/action instead. Open the delivery and validate it manually.",
                    delivery=picking.name,
                ))

            validated_pickings |= picking

        if validated_pickings:
            body = _(
                "Counter Sale: Pay & Deliver force-validated this delivery after terminal payment approval."
            )
            for picking in validated_pickings:
                picking.message_post(body=body)

        return validated_pickings

    def _get_sale_order_for_refund(self, source_invoice=False):
        self.ensure_one()
        if self.sale_order_id:
            return self.sale_order_id.sudo()
        if source_invoice:
            return source_invoice.invoice_line_ids.sale_line_ids.order_id[:1].sudo()
        return self.env["sale.order"]

    def _get_refund_source_invoice(self, raise_if_missing=True):
        self.ensure_one()
        source_invoice = self.env["account.move"]
        if self.invoice_id and self.invoice_id.move_type in ("out_invoice", "out_receipt"):
            source_invoice = self.invoice_id.sudo()
        elif self.sale_order_id:
            source_invoice = self._get_latest_refundable_invoice_for_sale_order(self.sale_order_id)

        if source_invoice and source_invoice.state == "posted" and source_invoice.move_type in ("out_invoice", "out_receipt"):
            return source_invoice

        if raise_if_missing:
            raise UserError(_(
                "No posted customer invoice was found to refund. Create/post the original invoice first."
            ))
        return self.env["account.move"]

    def _ensure_refund_possible(self, source_invoice):
        self.ensure_one()
        self._ensure_guard_rail_state()
        if not source_invoice:
            raise UserError(_("No posted customer invoice was found to refund."))
        if self.amount <= 0:
            self.amount = source_invoice.amount_total
        if source_invoice.currency_id.compare_amounts(self.amount, source_invoice.amount_total):
            raise UserError(_(
                "Counter Sale: Refund currently supports full-invoice refunds only. "
                "Set the refund amount to %(amount).2f %(currency)s.",
                amount=source_invoice.amount_total,
                currency=source_invoice.currency_id.name,
            ))
        self.currency_id = source_invoice.currency_id
        self.partner_id = source_invoice.partner_id.commercial_partner_id

    def _get_refund_done_pickings(self, source_invoice):
        sale_order = self._get_sale_order_for_refund(source_invoice)
        if not sale_order:
            return self.env["stock.picking"]
        return sale_order.picking_ids.filtered(
            lambda picking: picking.picking_type_code == "outgoing" and picking.state == "done"
        ).sorted("id")

    def _ensure_refund_stock_return_possible(self, source_invoice):
        self.ensure_one()
        pickings = self._get_refund_done_pickings(source_invoice)
        tracked_moves = pickings.move_ids.filtered(
            lambda move: move.state == "done" and move.product_uom_qty and move.product_id.tracking != "none"
        )
        if tracked_moves:
            product_names = ", ".join(sorted(set(tracked_moves.mapped("product_id.display_name"))))
            raise UserError(_(
                "Counter Sale: Refund cannot auto-return tracked products. "
                "Open the delivery and create the return manually for: %s",
                product_names,
            ))
        return pickings

    def _force_validate_counter_sale_return(self, source_invoice):
        self.ensure_one()
        pickings = self._ensure_refund_stock_return_possible(source_invoice)
        if not pickings:
            return self.env["stock.picking"]
        try:
            ReturnWizard = self.env["stock.return.picking"]
        except KeyError:
            return self.env["stock.picking"]

        returned_pickings = self.env["stock.picking"]
        for picking in pickings:
            wizard = ReturnWizard.with_context(
                active_model="stock.picking",
                active_id=picking.id,
                active_ids=picking.ids,
            ).create({"picking_id": picking.id})
            action = wizard.action_create_returns_all()
            return_picking = self.env["stock.picking"].browse(action.get("res_id"))
            if not return_picking:
                continue

            for move in return_picking.move_ids.filtered(lambda move: move.state not in ("done", "cancel")):
                if move.product_id.tracking != "none":
                    raise UserError(_(
                        "Counter Sale: Refund cannot auto-return tracked product %s. "
                        "Open the return and enter lot/serial numbers manually.",
                        move.product_id.display_name,
                    ))
                if move.product_uom_qty:
                    move.quantity = move.product_uom_qty
                    if "picked" in move._fields:
                        move.picked = True

            result = return_picking.with_context(cancel_backorder=True).button_validate()
            if result is not True and return_picking.state != "done":
                raise UserError(_(
                    "Odoo could not automatically validate return %(return_picking)s. "
                    "It returned a manual wizard/action instead. Open the return and validate it manually.",
                    return_picking=return_picking.name,
                ))
            return_picking.message_post(body=_(
                "Counter Sale: Refund force-validated this return after terminal refund approval."
            ))
            returned_pickings |= return_picking
        return returned_pickings

    def _create_full_refund_credit_note(self, source_invoice):
        self.ensure_one()
        Reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move",
            active_id=source_invoice.id,
            active_ids=source_invoice.ids,
        )
        reversal = Reversal.create({
            "reason": self.note or _("Counter Sale terminal refund"),
            "date": fields.Date.context_today(self),
            "journal_id": source_invoice.journal_id.id,
        })
        action = reversal.refund_moves()
        credit_note = reversal.new_move_ids
        if not credit_note and action.get("res_id"):
            credit_note = self.env["account.move"].browse(action["res_id"])
        if not credit_note:
            raise UserError(_("Odoo did not create a credit note for the refund."))
        credit_note = credit_note[:1].sudo()
        if credit_note.state == "draft":
            credit_note.action_post()
        return credit_note

    def _payfacto_charge_vals(self, transaction_id, auth_code, response, refund=False):
        """Terminal charge/refund field values, without chatter.

        Used to copy the charge details onto a record created during processing
        (the invoice or credit note) once the approved charge has already been
        recorded and committed, so the record carries the transaction/auth the
        receipt prints without posting a second approval note.
        """
        self.ensure_one()
        return {
            "mh_payfacto_terminal_payment_method_id": self.payment_method_id.id,
            "mh_payfacto_charge_state": "refunded" if refund else "charged",
            "mh_payfacto_charge_transaction_id": transaction_id,
            "mh_payfacto_charge_auth_code": auth_code,
            "mh_payfacto_charge_amount": (-abs(self.amount)) if refund else self.amount,
            "mh_payfacto_charged_at": fields.Datetime.now(),
            "mh_payfacto_latest_response": json.dumps(response or {}, sort_keys=True),
        }

    def _mark_records_charged(self, invoices, transaction_id, auth_code, response):
        self.ensure_one()

        sale_order = self.sale_order_id.sudo()
        response_json = json.dumps(response or {}, sort_keys=True)
        payment_method = self.payment_method_id.sudo()

        charge_vals = {
            "mh_payfacto_terminal_payment_method_id": payment_method.id,
            "mh_payfacto_charge_state": "charged",
            "mh_payfacto_charge_transaction_id": transaction_id,
            "mh_payfacto_charge_auth_code": auth_code,
            "mh_payfacto_charge_amount": self.amount,
            "mh_payfacto_charged_at": fields.Datetime.now(),
            "mh_payfacto_latest_response": response_json,
        }

        if sale_order:
            sale_order.write(charge_vals)

        if invoices:
            invoices.sudo().write(charge_vals)

        body = _(
            "PayFacto / 360 terminal charge approved.<br/>"
            "Posting option: %(option)s<br/>"
            "Terminal payment method: %(method)s<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Transaction ID: %(transaction)s<br/>"
            "Auth code: %(auth)s",
            option=dict(self._fields["posting_option"].selection).get(self.posting_option, self.posting_option),
            method=payment_method.display_name,
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
            auth=auth_code or "",
        )

        if sale_order:
            sale_order.message_post(body=body)
        for invoice in invoices:
            invoice.message_post(body=body)

    def _mark_records_refunded(self, source_invoice, credit_note, transaction_id, auth_code, response):
        self.ensure_one()
        sale_order = self._get_sale_order_for_refund(source_invoice)
        response_json = json.dumps(response or {}, sort_keys=True)
        payment_method = self.payment_method_id.sudo()
        refund_vals = {
            "mh_payfacto_terminal_payment_method_id": payment_method.id,
            "mh_payfacto_charge_state": "refunded",
            "mh_payfacto_charge_transaction_id": transaction_id,
            "mh_payfacto_charge_auth_code": auth_code,
            "mh_payfacto_charge_amount": -abs(self.amount),
            "mh_payfacto_charged_at": fields.Datetime.now(),
            "mh_payfacto_latest_response": response_json,
        }
        if sale_order:
            sale_order.write(refund_vals)
        (source_invoice | credit_note).sudo().write(refund_vals)

        body = _(
            "PayFacto / 360 terminal refund approved and posted successfully.<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Transaction ID: %(transaction)s<br/>"
            "Auth code: %(auth)s",
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
            auth=auth_code or "",
        )
        if sale_order:
            sale_order.message_post(body=body)
        source_invoice.message_post(body=body)
        credit_note.message_post(body=body)

    def _mark_charge_failed(self, message, response=None):
        self.ensure_one()
        body = _("PayFacto / 360 terminal charge/refund failed: %s") % message
        vals = {
            "mh_payfacto_charge_state": "failed",
        }
        if response:
            vals["mh_payfacto_latest_response"] = json.dumps(response, sort_keys=True)

        if self.sale_order_id:
            self.sale_order_id.sudo().write(vals)
            self.sale_order_id.message_post(body=body)
        if self.invoice_id:
            self.invoice_id.sudo().write(vals)
            self.invoice_id.message_post(body=body)

    def _return_to_record(self, record):
        record.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": record.display_name,
            "res_model": record._name,
            "res_id": record.id,
            "view_mode": "form",
            "target": "current",
        }

    def _action_charge_with_option(self, posting_option):
        self.ensure_one()
        self.posting_option = posting_option
        if posting_option == "counter_sale":
            return self._action_counter_sale_pay_deliver()
        if posting_option == "counter_refund":
            return self._action_counter_sale_refund()

        self._ensure_guard_rail_state()

        invoices = self._prepare_accounting_documents()

        try:
            payload, response = self._charge_terminal()
        except Exception as error:
            # The request errored and Odoo could not confirm the result: the card
            # MAY still have been charged. Persist a clear warning and commit it
            # (so the raise does not roll it away) instead of silently recording a
            # clean failure that invites a double charge.
            self._mark_charge_failed(_(
                "Terminal request errored and the result could not be confirmed. "
                "The card MAY have been charged - verify on the terminal/batch "
                "before retrying, to avoid a double charge. Details: %s"
            ) % error)
            self.env.cr.commit()
            raise

        if not self._is_approved(response):
            message = self._error_message(response)
            self._mark_charge_failed(message, response)
            self.env.cr.commit()
            raise UserError(_("PayFacto / 360 terminal charge failed: %s") % message)

        approved_amount = self._approved_amount(response)
        if self.currency_id.compare_amounts(approved_amount, self.amount):
            self.amount = approved_amount

        transaction_id = self._extract_transaction_id(response, payload)
        auth_code = self._extract_auth_code(response)

        # The card has now been charged. Record that and COMMIT it before doing
        # anything that can fail: a later error rolls the whole request back, and
        # without this commit it would roll the charge record away too - leaving
        # an approved charge with no trace in Odoo, which then has to be found and
        # reconciled by hand.
        self._mark_records_charged(invoices, transaction_id, auth_code, response)
        self.env.cr.commit()

        # Register the accounting payment. If this fails the charge is already
        # safely recorded above; _register_invoice_payment raises a clear message
        # carrying the terminal transaction id for manual registration.
        self._register_invoice_payment(invoices, transaction_id)

        if posting_option == "down_payment":
            return self._return_to_record(self.sale_order_id)

        if invoices:
            return self._return_to_record(invoices[:1])

        if self.invoice_id:
            return self._return_to_record(self.invoice_id)

        return self._return_to_record(self.sale_order_id)

    def _action_counter_sale_pay_deliver(self):
        self.ensure_one()
        self.posting_option = "counter_sale"
        self._ensure_guard_rail_state()
        self._ensure_counter_sale_delivery_possible()

        invoices = self.env["account.move"]
        try:
            payload, response = self._charge_terminal()
        except Exception as error:
            self._mark_charge_failed(_(
                "Terminal request errored and the result could not be confirmed. "
                "The card MAY have been charged - verify on the terminal/batch "
                "before retrying, to avoid a double charge. Details: %s"
            ) % error)
            self.env.cr.commit()
            raise

        if not self._is_approved(response):
            message = self._error_message(response)
            self._mark_charge_failed(message, response)
            self.env.cr.commit()
            raise UserError(_("PayFacto / 360 terminal charge failed: %s") % message)

        approved_amount = self._approved_amount(response)
        if self.currency_id.compare_amounts(approved_amount, self.amount):
            self.amount = approved_amount

        transaction_id = self._extract_transaction_id(response, payload)
        auth_code = self._extract_auth_code(response)

        # Card charged. Record the approval on the sale order and COMMIT before
        # the delivery / invoice / payment steps, so a failure in any of those
        # cannot roll the approved charge back and lose it. (invoices is still
        # empty here; the invoice is created below and marked on success.)
        self._mark_records_charged(invoices, transaction_id, auth_code, response)
        self.env.cr.commit()

        try:
            self._force_validate_counter_sale_delivery()
            invoices = self._prepare_regular_sale_invoices()
            self._register_invoice_payment(invoices, transaction_id)
        except Exception as error:
            self.sale_order_id.message_post(body=_(
                "PayFacto / 360 terminal charge was approved, but Odoo could not complete the Counter Sale "
                "processing automatically.<br/>The charge is recorded on this order - please review "
                "delivery/invoice/payment manually.<br/>Transaction ID: %(transaction)s<br/>Error: %(error)s",
                transaction=transaction_id or "",
                error=error,
            ))
            self.env.cr.commit()
            raise

        # Processing succeeded: copy the charge details onto the invoice(s) too
        # (the receipt reads them); the approval was already noted on the order.
        if invoices:
            invoices.sudo().write(self._payfacto_charge_vals(transaction_id, auth_code, response))

        if invoices:
            return self._return_to_record(invoices[:1])
        return self._return_to_record(self.sale_order_id)

    def _action_counter_sale_refund(self):
        self.ensure_one()
        self.posting_option = "counter_refund"
        source_invoice = self._get_refund_source_invoice()
        if not self.amount:
            self.amount = source_invoice.amount_total
        self._ensure_refund_possible(source_invoice)
        self._ensure_refund_stock_return_possible(source_invoice)

        credit_note = self.env["account.move"]
        try:
            payload, response = self._refund_terminal()
        except Exception as error:
            self._mark_charge_failed(_(
                "Terminal refund request errored and the result could not be confirmed. "
                "The card MAY have been refunded - verify on the terminal/batch "
                "before retrying, to avoid a double refund. Details: %s"
            ) % error)
            self.env.cr.commit()
            raise

        if not self._is_approved(response):
            message = self._error_message(response)
            self._mark_charge_failed(message, response)
            self.env.cr.commit()
            raise UserError(_("PayFacto / 360 terminal refund failed: %s") % message)

        approved_amount = self._approved_amount(response)
        if self.currency_id.compare_amounts(approved_amount, self.amount):
            self.amount = approved_amount

        transaction_id = self._extract_transaction_id(response, payload)
        auth_code = self._extract_auth_code(response)

        # Refund approved on the terminal. Record it on the source invoice (and
        # order) and COMMIT before the return / credit-note / payment steps, so a
        # failure in any of those cannot roll the approved refund back and lose it.
        refund_vals = self._payfacto_charge_vals(transaction_id, auth_code, response, refund=True)
        refund_sale_order = self._get_sale_order_for_refund(source_invoice)
        (source_invoice | refund_sale_order).sudo().write(refund_vals)
        source_invoice.message_post(body=_(
            "PayFacto / 360 terminal refund approved.<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Transaction ID: %(transaction)s<br/>"
            "Auth code: %(auth)s",
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
            auth=auth_code or "",
        ))
        self.env.cr.commit()

        try:
            self._force_validate_counter_sale_return(source_invoice)
            credit_note = self._create_full_refund_credit_note(source_invoice)
            self._register_invoice_payment(credit_note, transaction_id)
        except Exception as error:
            target = refund_sale_order or source_invoice
            target.message_post(body=_(
                "PayFacto / 360 terminal refund was approved, but Odoo could not complete the refund "
                "processing automatically.<br/>The refund is recorded on the source invoice - please review "
                "return/credit note/payment manually.<br/>Transaction ID: %(transaction)s<br/>Error: %(error)s",
                transaction=transaction_id or "",
                error=error,
            ))
            self.env.cr.commit()
            raise

        # Processing succeeded: copy the refund details onto the credit note too.
        if credit_note:
            credit_note.sudo().write(refund_vals)
        return self._return_to_record(credit_note)

    def action_pay_process(self):
        if self.sale_order_id and not self.invoice_id:
            return self._action_charge_with_option("counter_sale")
        return self._action_charge_with_option("pay_process")

    def action_counter_sale_pay_deliver(self):
        return self._action_charge_with_option("counter_sale")

    def action_counter_sale_refund(self):
        return self._action_charge_with_option("counter_refund")

    def action_down_payment(self):
        return self._action_charge_with_option("down_payment")

    def action_pay_invoice(self):
        return self._action_charge_with_option("pay_invoice")

    def action_charge(self):
        return self._action_charge_with_option(self.posting_option)
