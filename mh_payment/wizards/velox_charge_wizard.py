import logging
from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class VeloxChargeWizard(models.TransientModel):
    _name = "mh.velox.charge.wizard"
    _description = "Charge Velox Card"

    posting_option = fields.Selection(
        [
            ("pay_process", "Pay & Process"),
            ("down_payment", "Down Payment"),
            ("pay_invoice", "Pay Invoice"),
        ],
        string="Posting Option",
        required=True,
        default="pay_process",
    )
    sale_order_id = fields.Many2one("sale.order", string="Sale Order", readonly=True)
    picking_id = fields.Many2one("stock.picking", string="Delivery", readonly=True)
    invoice_id = fields.Many2one(
        "account.move",
        string="Invoice",
        readonly=True,
        domain=[("move_type", "in", ("out_invoice", "out_receipt"))],
    )
    partner_id = fields.Many2one("res.partner", string="Customer", required=True)
    provider_id = fields.Many2one(
        "payment.provider",
        string="Velox Provider",
        required=True,
        domain=[("code", "=", "velox")],
    )
    token_id = fields.Many2one(
        "payment.token",
        string="Card to Charge",
        required=True,
        domain="[('provider_id', '=', provider_id), ('partner_id', 'child_of', partner_id), ('active', '=', True)]",
    )
    card_display = fields.Char(string="Selected Card", compute="_compute_card_display")
    currency_id = fields.Many2one("res.currency", string="Currency", required=True)
    amount = fields.Monetary(
        string="Amount to Charge",
        currency_field="currency_id",
        required=True,
    )
    journal_id = fields.Many2one(
        "account.journal",
        string="Payment Journal",
        domain=[("type", "in", ("bank", "cash"))],
    )
    register_payment = fields.Boolean(
        string="Register Odoo Payment",
        default=True,
        readonly=True,
        help="Guard rail: this remains enabled so the Velox charge is represented in Accounting.",
    )
    note = fields.Text(string="Note", default="Charge selected Velox card.")

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)

        active_model = self.env.context.get("active_model")
        active_id = self.env.context.get("active_id")

        sale_order = self.env["sale.order"]
        picking = self.env["stock.picking"]
        invoice = self.env["account.move"]

        if active_model == "sale.order" and active_id:
            sale_order = self.env["sale.order"].browse(active_id)
        elif active_model == "stock.picking" and active_id:
            picking = self.env["stock.picking"].browse(active_id)
            sale_order = picking.sale_id
        elif active_model == "account.move" and active_id:
            invoice = self.env["account.move"].browse(active_id)
            sale_order = invoice.invoice_line_ids.sale_line_ids.order_id[:1]

        if res.get("sale_order_id") and not sale_order:
            sale_order = self.env["sale.order"].browse(res["sale_order_id"])
        if res.get("picking_id") and not picking:
            picking = self.env["stock.picking"].browse(res["picking_id"])
        if res.get("invoice_id") and not invoice:
            invoice = self.env["account.move"].browse(res["invoice_id"])
            sale_order = invoice.invoice_line_ids.sale_line_ids.order_id[:1]

        if invoice:
            partner = invoice.partner_id.commercial_partner_id
            currency = invoice.currency_id
            # A draft invoice has no residual yet; fall back to its total so an
            # invoice-opened wizard defaults to the invoice's own balance.
            amount = invoice.amount_residual or invoice.amount_total or 0.0
            posting_option = "pay_invoice"
        elif sale_order:
            partner = sale_order.partner_id.commercial_partner_id
            currency = sale_order.currency_id
            amount = self._get_sale_order_balance_amount(sale_order)
            posting_option = "pay_process"
        else:
            partner = self.env.user.partner_id.commercial_partner_id
            currency = self.env.company.currency_id
            amount = 0.0
            posting_option = "pay_process"

        token = self.env["payment.token"]
        if sale_order and sale_order.mh_velox_payment_token_id:
            token = sale_order.mh_velox_payment_token_id
        elif invoice and invoice.mh_velox_payment_token_id:
            token = invoice.mh_velox_payment_token_id
        else:
            provider = self.env["payment.provider"].search([
                ("code", "=", "velox"),
                ("state", "!=", "disabled"),
            ], limit=1)
            if provider and partner:
                token = self.env["payment.token"].search([
                    ("provider_id", "=", provider.id),
                    ("partner_id", "=", partner.id),
                    ("active", "=", True),
                ], limit=1)

        provider = token.provider_id if token else self.env["payment.provider"].search([
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ], limit=1)

        if sale_order:
            res.setdefault("sale_order_id", sale_order.id)
        if picking:
            res.setdefault("picking_id", picking.id)
        if invoice:
            res.setdefault("invoice_id", invoice.id)
        if partner:
            res.setdefault("partner_id", partner.id)
        if provider:
            res.setdefault("provider_id", provider.id)
            if provider.journal_id:
                res.setdefault("journal_id", provider.journal_id.id)
        if token:
            res.setdefault("token_id", token.id)
        if currency:
            res.setdefault("currency_id", currency.id)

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

    @api.depends("token_id", "token_id.velox_card_brand", "token_id.velox_card_last4")
    def _compute_card_display(self):
        for wizard in self:
            wizard.card_display = wizard.token_id._mh_velox_display_name() if wizard.token_id else False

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
            elif wizard.sale_order_id and wizard.posting_option in ("pay_process", "down_payment"):
                wizard.currency_id = wizard.sale_order_id.currency_id
                if wizard.posting_option == "pay_process":
                    wizard.amount = self._get_sale_order_balance_amount(wizard.sale_order_id)

    def _ensure_guard_rail_state(self):
        self.ensure_one()

        if not self.register_payment:
            raise ValidationError(_(
                "Register Odoo Payment must stay enabled. "
                "This guard rail prevents a Velox charge without an Accounting payment."
            ))

        if self.amount <= 0:
            raise ValidationError(_("The charge amount must be greater than zero."))

        if not self.token_id.provider_ref:
            raise ValidationError(_("The selected card does not have a Velox vault reference."))

        if self.token_id.provider_id != self.provider_id:
            raise ValidationError(_("The selected card does not belong to the selected Velox provider."))

        if self.posting_option in ("pay_process", "down_payment") and not self.sale_order_id:
            raise ValidationError(_("A sale order is required for Pay & Process or Down Payment."))

        if self.posting_option == "pay_invoice" and not self.invoice_id:
            raise ValidationError(_("An invoice is required for Pay Invoice."))

        self.provider_id._velox_ensure_configured()

    def _get_open_posted_invoices(self, invoices):
        return invoices.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt")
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
            raise ValidationError(_("Only customer invoices can be paid with Velox."))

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
                    "Odoo could not create the regular invoice before charging Velox. "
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
                "Odoo could not create the down-payment invoice before charging Velox. "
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
                "communication": "Velox %s" % (transaction_id or ""),
            })
            register.action_create_payments()
        except Exception as error:
            _logger.exception("Unable to register Velox payment against invoice")
            raise UserError(_(
                "Velox charge succeeded, but Odoo could not automatically register the Accounting payment. "
                "Please register/reconcile it manually. Velox transaction ID: %(transaction)s. "
                "Original message: %(message)s",
                transaction=transaction_id or "",
                message=error,
            )) from error

    def _mark_records_charged(self, invoices, transaction_id):
        self.ensure_one()

        token = self.token_id.sudo()
        sale_order = self.sale_order_id.sudo()
        picking = self.picking_id.sudo()

        charge_vals = {
            "mh_velox_payment_token_id": token.id,
            "mh_velox_charge_state": "charged",
            "mh_velox_charge_transaction_id": transaction_id,
            "mh_velox_charge_amount": self.amount,
            "mh_velox_charged_at": fields.Datetime.now(),
        }

        if sale_order:
            sale_order.write(dict(charge_vals, mh_velox_charge_at_shipping=True))

        if invoices:
            invoices.sudo().write(dict(charge_vals))

        body = _(
            "Velox card charged successfully.<br/>"
            "Posting option: %(option)s<br/>"
            "Card: %(card)s<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Velox transaction ID: %(transaction)s",
            option=dict(self._fields["posting_option"].selection).get(self.posting_option, self.posting_option),
            card=token._mh_velox_display_name(),
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
        )

        if sale_order:
            sale_order.message_post(body=body)
        if picking:
            picking.message_post(body=body)
        for invoice in invoices:
            invoice.message_post(body=body)

    def _mark_charge_failed(self, message):
        self.ensure_one()
        body = _("Velox charge failed: %s") % message
        vals = {"mh_velox_charge_state": "failed"}

        if self.sale_order_id:
            self.sale_order_id.sudo().write(vals)
            self.sale_order_id.message_post(body=body)
        if self.invoice_id:
            self.invoice_id.sudo().write(vals)
            self.invoice_id.message_post(body=body)
        if self.picking_id:
            self.picking_id.sudo().message_post(body=body)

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
        self._ensure_guard_rail_state()

        invoices = self._prepare_accounting_documents()

        order_reference = "ODOO-VELOX-%s-%s" % (
            self.posting_option.upper().replace("_", "-"),
            uuid4().hex[:10],
        )
        description = self.invoice_id.name or self.sale_order_id.name or order_reference

        response = self.provider_id.sudo()._velox_sale_vault_card(
            self.token_id.sudo(),
            amount=self.amount,
            order_reference=order_reference,
            description=description,
        )

        transaction_id = self.provider_id._velox_extract_transaction_id(response)

        if not self.provider_id._velox_is_approved(response):
            message = self.provider_id._velox_get_error_message(response)
            self._mark_charge_failed(message)
            # Persist the failure before the raise rolls the request back, so a
            # declined charge still leaves a trace on the record.
            self.env.cr.commit()
            raise UserError(_("Velox charge failed: %s") % message)

        # The card has now been charged. Record that and COMMIT it before doing
        # anything that can fail: a later error (e.g. payment registration)
        # rolls the whole request back, and without this commit it would roll
        # the charge record back too - leaving an approved charge with no trace
        # in Odoo, which then has to be found and reconciled by hand.
        self._mark_records_charged(invoices, transaction_id)
        self.env.cr.commit()

        # Register the accounting payment. If this fails the charge is already
        # safely recorded above; _register_invoice_payment raises a clear
        # message carrying the Velox transaction id for manual registration.
        self._register_invoice_payment(invoices, transaction_id)

        if posting_option == "down_payment":
            return self._return_to_record(self.sale_order_id)

        if invoices:
            return self._return_to_record(invoices[:1])

        if self.invoice_id:
            return self._return_to_record(self.invoice_id)

        return self._return_to_record(self.sale_order_id)

    def action_pay_process(self):
        return self._action_charge_with_option("pay_process")

    def action_down_payment(self):
        return self._action_charge_with_option("down_payment")

    def action_pay_invoice(self):
        return self._action_charge_with_option("pay_invoice")

    def action_charge(self):
        """Backward-compatible fallback if an old view/button still calls action_charge."""
        return self._action_charge_with_option(self.posting_option)
