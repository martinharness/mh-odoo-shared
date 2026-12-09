import logging

from markupsafe import Markup

from odoo import Command, _, models
from odoo.exceptions import ValidationError

from odoo.addons.payment import utils as payment_utils

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _get_specific_processing_values(self, processing_values):
        if self.provider_code != "velox":
            return super()._get_specific_processing_values(processing_values)

        return {
            "access_token": payment_utils.generate_access_token(
                processing_values["reference"], processing_values["partner_id"]
            ),
        }

    def _send_payment_request(self):
        """Charge a saved Velox card for payments made with a token.

        Odoo's standard token flow (e.g. a portal customer selecting a saved card
        on an invoice) calls this method through `_charge_with_token()`. The base
        implementation does nothing, which would leave the transaction in draft.
        """
        if self.provider_code != "velox":
            return super()._send_payment_request()

        if not self.token_id:
            raise ValidationError(_("No saved Velox card was found to charge."))

        document_names = self.sale_order_ids.mapped("name")
        if not document_names and "invoice_ids" in self._fields:
            document_names = self.invoice_ids.mapped("name")
        description = ", ".join(document_names) or self.reference

        try:
            response = self.provider_id._velox_sale_vault_card(
                self.token_id,
                self.amount,
                order_reference=self.reference,
                description=description,
            )
        except ValidationError:
            raise
        except Exception as error:
            # `_charge_with_token()` only catches ValidationError; normalize so the
            # transaction is set in error instead of raising a server error.
            raise ValidationError(str(error)) from error

        response.update({
            "reference": self.reference,
            "amount": self.amount,
            "currency_code": self.currency_id.name,
        })
        self._process("velox", response)

    def _post_process(self):
        """Confirm the sales order for approved credit-term providers.

        Core `payment_custom` always lands an offline transaction in `pending`, and
        core `sale._post_process()` only confirms a quotation for `authorized` or
        `done` transactions - a pending one is merely marked as sent and emailed.
        That is the right behaviour when we are waiting for the money (e-Transfer,
        Wire Transfer, PayPal), but wrong for customers on approved terms (Net 15,
        Net 20, Net 30, Due on Receipt, Customer Direct Payment...), whose orders
        should go straight to a sales order and be invoiced per their terms.

        Providers flagged with `mh_confirm_sale_order` therefore confirm their
        linked quotation here. The confirmation runs BEFORE `super()` on purpose:
        core then sees the order already in the `sale` state, which skips its
        `action_quotation_sent()` call and its "payment succeeded" email, so the
        customer receives exactly one email - the order confirmation. This mirrors
        how core `delivery` handles `cash_on_delivery` and `website_sale_collect`
        handles `on_site` pending transactions.

        Each confirmation runs in its own savepoint. If an order cannot be
        confirmed (missing lines, blocking product configuration, ...) the failure
        is logged and noted in the chatter, and the order simply stays a quotation
        for a salesperson to pick up, rather than breaking the customer's checkout.
        """
        for tx in self.filtered(
            lambda t: t.state == "pending"
            and t.operation != "validation"
            and t.provider_id.mh_confirm_sale_order
        ):
            quotations = tx.sale_order_ids.filtered(lambda so: so.state in ("draft", "sent"))
            if not quotations:
                continue
            try:
                with self.env.cr.savepoint():
                    quotations.sudo()._validate_order()
            except Exception:
                _logger.exception(
                    "mh_payment: could not confirm sales order(s) %s for pending "
                    "transaction %s on provider %s; leaving them as quotations.",
                    quotations.mapped("name"),
                    tx.reference,
                    tx.provider_id.name,
                )
                # The savepoint rolled back the partial confirmation; drop anything
                # the failed write left in the ORM cache before touching the orders.
                self.env.invalidate_all()
                for order in quotations:
                    order.sudo().message_post(body=_(
                        "This order could not be confirmed automatically after checkout with "
                        "%(provider)s. Please review and confirm it manually.",
                        provider=tx.provider_id.name,
                    ))

        return super()._post_process()

    def _invoice_sale_orders(self):
        """Down-payment invoice instead of final invoice for quote payments.

        Only runs when `sale.automatic_invoice` is enabled. The standard behavior
        creates the FINAL invoice at payment time for fully paid orders (forcing
        delivered-quantity products to ordered quantities). For payments made
        against sales orders (Velox card on the public quote link, or an offline
        e-Transfer transaction confirmed by accounting) we want the order to keep
        invoicing on delivered quantities after shipping, so we generate a
        down-payment invoice for the amount paid (100% of the quote) instead.
        The payment is then reconciled against the posted down-payment invoice,
        which stays linked to the open sales order.
        """
        order_txs = self.filtered(lambda tx: tx.sale_order_ids)
        for tx in order_txs:
            tx = tx.with_company(tx.company_id)

            confirmed_orders = tx.sale_order_ids.filtered(lambda so: so.state == "sale")
            if not confirmed_orders:
                continue

            invoices = confirmed_orders._generate_downpayment_invoices()

            # Setup access tokens in advance, like the standard flow, to avoid
            # serialization issues when the portal displays the documents.
            for invoice in invoices:
                invoice._portal_ensure_token()
            if invoices:
                tx.invoice_ids = [Command.set(invoices.ids)]

        return super(PaymentTransaction, self - order_txs)._invoice_sale_orders()

    def _extract_amount_data(self, payment_data):
        if self.provider_code != "velox":
            return super()._extract_amount_data(payment_data)

        try:
            amount = float(payment_data.get("amount") or self.amount)
        except (TypeError, ValueError):
            amount = self.amount

        return {
            "amount": amount,
            "currency_code": payment_data.get("currency_code") or self.currency_id.name,
        }

    def _mh_velox_log_decline(self, message, declined):
        """Note a declined / failed customer card payment on its order or invoice.

        Without this a declined Pay Now leaves only an errored transaction that
        nobody looks at, and the quotation looks untouched.
        """
        self.ensure_one()
        headline = (
            "Credit card DECLINED - nothing was charged."
            if declined else
            "Credit card payment failed - nothing was charged."
        )
        card = ""
        if self.token_id:
            try:
                card = self.token_id._mh_velox_display_name()
            except Exception:
                card = self.token_id.display_name or ""
        body = Markup(
            "<p><strong>%s</strong></p>"
            "<ul><li>Reason: %s</li><li>Amount attempted: %s %s</li>%s<li>Transaction: %s</li></ul>"
        ) % (
            headline,
            message or _("(no message from Velox)"),
            "%.2f" % (self.amount or 0.0),
            self.currency_id.name or "",
            Markup("<li>Card: %s</li>") % card if card else "",
            self.reference,
        )
        records = list(self.sale_order_ids)
        if "invoice_ids" in self._fields:
            records += list(self.invoice_ids)
        for record in records:
            try:
                with self.env.cr.savepoint():
                    record.sudo().message_post(
                        body=body,
                        message_type="comment",
                        subtype_xmlid="mail.mt_note",
                    )
            except Exception:
                _logger.exception("Could not log the Velox decline of %s on %s", self.reference, record)

    def _apply_updates(self, payment_data):
        if self.provider_code != "velox":
            return super()._apply_updates(payment_data)

        transaction_id = self.provider_id._velox_extract_transaction_id(payment_data)
        if transaction_id:
            self.provider_reference = transaction_id

        card_method = self.env.ref("payment.payment_method_card", raise_if_not_found=False)
        if card_method:
            self.payment_method_id = card_method

        status = str(payment_data.get("response", "")).strip()
        message = self.provider_id._velox_get_error_message(payment_data)
        if status == "1":
            self._set_done()
        elif status == "2":
            self._set_canceled(state_message=message)
            self._mh_velox_log_decline(message, declined=True)
        else:
            self._set_error(_("Velox payment failed: %s") % message)
            self._mh_velox_log_decline(message, declined=False)

    def _get_website_payment_term_for_provider(self, provider, company):
        payment_terms = self.env["account.payment.term"].sudo()
        if "website_payment_provider_id" not in payment_terms._fields:
            return payment_terms

        domain = [("website_payment_provider_id", "=", provider.id)]
        if company:
            domain += ["|", ("company_id", "=", False), ("company_id", "=", company.id)]
        return payment_terms.search(domain, limit=1)

    def _process_notification_data(self, notification_data):
        super()._process_notification_data(notification_data)
        for transaction in self:
            if not transaction.sale_order_ids:
                continue
            company = transaction.sale_order_ids[:1].company_id or transaction.provider_id.company_id
            payment_term = transaction._get_website_payment_term_for_provider(transaction.provider_id, company)
            if payment_term:
                transaction.sale_order_ids.write({"payment_term_id": payment_term.id})
