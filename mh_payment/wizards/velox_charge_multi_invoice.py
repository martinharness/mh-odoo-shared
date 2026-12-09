"""Charge several of one customer's invoices on a single Velox card.

The base charge wizard is single-invoice (it reads one ``active_id``). When the
"Charge Velox Card" action is run from the customer-invoice LIST with several
invoices ticked, this layer:

* gathers them into ``invoice_ids``,
* refuses a mix of customers or currencies - one card is one settlement,
* defaults the amount to the summed OPEN balance, and
* books ONE grouped Odoo payment reconciled across every selected invoice,

so the card is charged once for the combined total and each invoice is marked
paid. Everything else - the Velox sale call, approval handling, landing-account
routing, chatter - is the base wizard's, unchanged.

Imported BEFORE ``velox_charge_payment_routing`` so the routing layer still runs
first and its landing-account context reaches the grouped ``register.create``.
"""

import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class VeloxChargeWizardMultiInvoice(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    invoice_ids = fields.Many2many(
        "account.move",
        "mh_velox_charge_wizard_invoice_rel",
        "wizard_id",
        "move_id",
        string="Invoices",
        domain=[("move_type", "in", ("out_invoice", "out_receipt"))],
        help="Several of one customer's invoices charged together on one card, "
        "in a single transaction for their combined balance.",
    )

    # ------------------------------------------------------------------
    @api.model
    def _mh_context_invoices(self):
        """The customer invoices the list action selected, if any."""
        ctx = self.env.context
        if ctx.get("active_model") != "account.move":
            return self.env["account.move"]
        ids = list(ctx.get("active_ids") or [])
        if not ids and ctx.get("active_id"):
            ids = [ctx["active_id"]]
        invoices = self.env["account.move"].browse(ids).exists()
        return invoices.filtered(
            lambda move: move.move_type in ("out_invoice", "out_receipt")
        )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)

        invoices = self._mh_context_invoices()
        if len(invoices) <= 1:
            # Single selection (or launched from a SO / picking) - the base
            # wizard's own default_get already handled it.
            return res

        partners = invoices.mapped("partner_id.commercial_partner_id")
        if len(partners) > 1:
            raise UserError(
                _(
                    "Charge Velox Card works on one customer at a time. The "
                    "selection has %(count)s different customers:\n%(names)s",
                    count=len(partners),
                    names="\n".join("- %s" % p.display_name for p in partners),
                )
            )

        currencies = invoices.mapped("currency_id")
        if len(currencies) > 1:
            raise UserError(
                _(
                    "The selected invoices are in different currencies (%s). "
                    "Charge one currency at a time.",
                    ", ".join(currencies.mapped("name")),
                )
            )

        chargeable = invoices.filtered(
            lambda move: move.state in ("draft", "posted")
            and move.payment_state not in ("paid", "in_payment", "reversed")
        )
        if not chargeable:
            raise UserError(
                _("None of the selected invoices have an open balance to charge.")
            )

        # A draft invoice has no residual until it is posted; fall back to its
        # total so the wizard opens with the right amount (it is posted before
        # the charge in _prepare_invoice_payment_invoices anyway).
        amount = sum(
            (move.amount_residual if move.state == "posted" else move.amount_total)
            for move in chargeable
        )

        res["invoice_ids"] = [(6, 0, chargeable.ids)]
        res["invoice_id"] = chargeable[:1].id
        # A multi-invoice charge is purely an invoice payment - don't drag a
        # sale order / delivery into it (would set charge-at-shipping on one SO).
        res["sale_order_id"] = False
        res["picking_id"] = False
        res["partner_id"] = partners.id
        res["currency_id"] = currencies.id
        res["amount"] = amount
        res["posting_option"] = "pay_invoice"
        return res

    # ------------------------------------------------------------------
    def _mh_is_multi_invoice(self):
        self.ensure_one()
        return len(self.invoice_ids) > 1

    def _mh_multi_invoice_amount(self):
        self.ensure_one()
        return sum(
            (move.amount_residual if move.state == "posted" else move.amount_total)
            for move in self.invoice_ids
        )

    @api.onchange("posting_option")
    def _onchange_posting_option(self):
        # The base onchange fires on form load and resets the amount to the
        # FIRST invoice's residual; for a multi-invoice charge that silently
        # under-charges. Restore the combined open balance default_get computed.
        res = super()._onchange_posting_option()
        if self._mh_is_multi_invoice() and self.posting_option == "pay_invoice":
            self.currency_id = self.invoice_ids[:1].currency_id
            self.amount = self._mh_multi_invoice_amount()
        return res

    def _prepare_invoice_payment_invoices(self):
        self.ensure_one()
        if not self._mh_is_multi_invoice():
            return super()._prepare_invoice_payment_invoices()

        invoices = self.invoice_ids.sudo()
        if any(
            move.move_type not in ("out_invoice", "out_receipt") for move in invoices
        ):
            raise ValidationError(_("Only customer invoices can be paid with Velox."))

        settled = invoices.filtered(
            lambda move: move.payment_state in ("paid", "in_payment", "reversed")
        )
        if settled:
            raise ValidationError(
                _(
                    "These invoices are already paid, in payment, or reversed: %s",
                    ", ".join(settled.mapped("name")),
                )
            )

        self._post_invoices(invoices)

        open_invoices = self._get_open_posted_invoices(invoices)
        if not open_invoices:
            raise UserError(_("No open posted invoice balance was found."))

        self._ensure_amount_not_above_residual(open_invoices)
        return open_invoices

    def _register_invoice_payment(self, invoices, transaction_id):
        # Single-invoice / SO / down-payment: unchanged base behaviour (still
        # wrapped by the routing layer above us).
        if not self._mh_is_multi_invoice() or len(invoices) <= 1:
            return super()._register_invoice_payment(invoices, transaction_id)

        self.ensure_one()
        if not self.journal_id:
            raise ValidationError(_("Please select a payment journal."))

        invoices = self._get_open_posted_invoices(invoices)
        if not invoices:
            raise UserError(
                _("No open posted invoice was available for payment registration.")
            )

        # One grouped payment reconciled across every selected invoice, so the
        # single card charge settles them all. group_payment=True is what stops
        # Odoo splitting the selection into one payment per invoice. The routing
        # layer has already put the landing-account method line on the context,
        # which account.payment.register.create reads.
        try:
            register = (
                self.env["account.payment.register"]
                .with_context(
                    active_model="account.move",
                    active_ids=invoices.ids,
                )
                .create(
                    {
                        "amount": self.amount,
                        "journal_id": self.journal_id.id,
                        "payment_date": fields.Date.context_today(self),
                        "communication": "Velox %s" % (transaction_id or ""),
                        "group_payment": True,
                    }
                )
            )
            register.action_create_payments()
        except Exception as error:
            _logger.exception(
                "Unable to register grouped Velox payment across invoices"
            )
            raise UserError(
                _(
                    "Velox charge succeeded, but Odoo could not register the "
                    "grouped Accounting payment. Register/reconcile it manually. "
                    "Velox transaction ID: %(transaction)s. Original message: "
                    "%(message)s",
                    transaction=transaction_id or "",
                    message=error,
                )
            ) from error

    def _mark_charge_failed(self, message):
        res = super()._mark_charge_failed(message)
        # Base marks self.invoice_id; flag the rest of the batch too.
        if self.invoice_ids:
            body = _("Velox charge failed: %s") % message
            others = self.invoice_ids - self.invoice_id
            for invoice in others.sudo():
                invoice.write({"mh_velox_charge_state": "failed"})
                invoice.message_post(body=body)
        return res


class AccountMoveVeloxChargeSelected(models.Model):
    _inherit = "account.move"

    def action_mh_velox_charge_selected(self):
        """Open the Velox charge wizard for the selected customer invoices.

        Bound to the invoice list's Actions menu. One invoice behaves exactly
        like the per-invoice button; several of one customer's invoices are
        charged together on one card (see the wizard's default_get)."""
        invoices = self.filtered(
            lambda move: move.move_type in ("out_invoice", "out_receipt")
        )
        if not invoices:
            raise UserError(
                _("Select one or more customer invoices to charge a Velox card.")
            )
        return {
            "type": "ir.actions.act_window",
            "name": _("Charge Velox Card"),
            "res_model": "mh.velox.charge.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "active_model": "account.move",
                "active_ids": invoices.ids,
                "active_id": invoices[:1].id,
            },
        }
