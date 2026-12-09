import logging

from odoo import _
from odoo.exceptions import AccessError, MissingError
from odoo.http import request

from odoo.addons.sale.controllers.portal import CustomerPortal

_logger = logging.getLogger(__name__)


class VeloxSalePortal(CustomerPortal):

    def _mh_velox_quote_provider(self, order_sudo):
        """Return the Velox provider to offer on a quote/SO Pay screen, if usable."""
        domain = [
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ]
        if order_sudo.company_id:
            domain.append(("company_id", "=", order_sudo.company_id.id))

        provider = request.env["payment.provider"].sudo().search(domain, limit=1)
        if not provider:
            provider = request.env["payment.provider"].sudo().search([
                ("code", "=", "velox"),
                ("state", "!=", "disabled"),
            ], limit=1)

        if provider:
            try:
                provider._velox_ensure_configured()
            except Exception:
                _logger.exception("Velox is enabled but not configured for quote payment")
                return request.env["payment.provider"]
        return provider

    # Backwards-compatible alias: the resolver used to be public-quote only.
    def _mh_velox_public_quote_provider(self, order_sudo):
        return self._mh_velox_quote_provider(order_sudo)

    def _mh_public_quote_extra_providers(self, order_sudo):
        """Extra providers flagged for the public quote Pay Order modal.

        These providers (e.g. an Interac e-Transfer custom provider) do not need
        to be published on the website: the flag is the only opt-in, so they can
        stay hidden from the website checkout.
        """
        domain = [
            ("mh_show_on_public_quote", "=", True),
            ("state", "!=", "disabled"),
        ]
        if order_sudo.company_id:
            domain.append(("company_id", "=", order_sudo.company_id.id))
        return request.env["payment.provider"].sudo().search(domain)

    # ------------------------------------------------------------------
    # Pay the outstanding balance on a confirmed sales order
    # ------------------------------------------------------------------
    def _mh_order_balance_owing(self, order_sudo):
        """Balance still owing on an order (>= 0).

        Mirrors the "Balance Due" the Sales Order PDF prints:
        amount_total - deposits received (amh_deposit_total), less any card
        transaction that is authorized but not yet captured (it becomes a
        deposit once captured, so it must not be asked for twice). Floored at 0
        and rounded to the order currency.
        """
        deposits = 0.0
        if "amh_deposit_total" in order_sudo._fields:
            deposits = order_sudo.amh_deposit_total or 0.0
        authorized = sum(
            order_sudo.transaction_ids.filtered(lambda tx: tx.state == "authorized").mapped("amount")
        )
        balance = order_sudo.amount_total - deposits - authorized
        if order_sudo.currency_id.compare_amounts(balance, 0.0) <= 0:
            return 0.0
        return order_sudo.currency_id.round(balance)

    def _mh_order_payable_online(self, order_sudo):
        """Whether a confirmed sales order offers "Pay Now" on the portal /
        public share link, for logged-in and logged-out customers alike.

        Any confirmed order with a balance owing qualifies - with or without a
        deposit already taken - except:

        - once a customer invoice is posted: the customer pays the invoice
          (its own portal Pay Now), so the order stops asking for money;
        - a card-on-file order still waiting to be charged at shipping: the
          card is charged then, so the customer must not pay a second time.
        """
        if order_sudo.state != "sale":
            return False
        if order_sudo.invoice_ids.filtered(
            lambda m: m.move_type == "out_invoice" and m.state == "posted"
        ):
            return False
        if (
            "mh_velox_charge_at_shipping" in order_sudo._fields
            and order_sudo.mh_velox_charge_at_shipping
            and order_sudo.mh_velox_payment_token_id
            and order_sudo.mh_velox_charge_state != "charged"
        ):
            return False
        return self._mh_order_balance_owing(order_sudo) > 0

    def _mh_is_balance_pay(self, order_sudo, payment_amount):
        """True when a customer is paying the balance on a confirmed order.

        Covers both the order that was never paid (Net terms, Pay in Store,
        phone orders confirmed in the back office) and the "customer paid, then
        an item was added so the total went up" case.
        """
        return bool(payment_amount and self._mh_order_payable_online(order_sudo))

    def portal_order_page(
        self,
        order_id,
        report_type=None,
        access_token=None,
        message=False,
        download=False,
        payment_amount=None,
        amount_selection=None,
        **kw,
    ):
        """Default the pay amount to the balance owing on a confirmed order.

        Native Odoo already renders the "Pay Now" button + Pay Order modal
        whenever ``payment_amount`` is set and the order is not fully paid - it
        is the salesperson payment-link mechanism. We simply pre-fill that
        amount with the balance still owing (total - deposits) so a customer can
        pay a confirmed order themselves - from the portal or the emailed share
        link, logged in or not - without anyone generating a link. See
        ``_mh_order_payable_online`` for the cases left out.
        """
        if payment_amount is None and report_type not in ("html", "pdf", "text"):
            try:
                order_sudo = self._document_check_access(
                    "sale.order", order_id, access_token=access_token
                )
            except (AccessError, MissingError):
                order_sudo = None
            if order_sudo is not None and self._mh_order_payable_online(order_sudo):
                payment_amount = self._mh_order_balance_owing(order_sudo)
        return super().portal_order_page(
            order_id,
            report_type=report_type,
            access_token=access_token,
            message=message,
            download=download,
            payment_amount=payment_amount,
            amount_selection=amount_selection,
            **kw,
        )

    def _get_payment_values(self, order_sudo, is_down_payment=False, payment_amount=None, **kwargs):
        """Offer Velox payment on a quote / sales order.

        Public (share-link) visitors already got Velox here; this also gives a
        LOGGED-IN portal customer the same Velox option, with their saved cards
        - the quote/SO side had no Velox before, only the customer's net-terms
        provider. In addition, a confirmed order that still owes a balance
        offers Velox for that *balance* (charged as a deposit tagged to the
        order), which is the self-serve half of the back-office "Record
        Deposit" flow.
        """
        providers = request.env["payment.provider"].sudo()
        velox_provider = providers
        is_public = request.env.user._is_public()

        is_balance_pay = self._mh_is_balance_pay(order_sudo, payment_amount)

        if order_sudo._has_to_be_paid() or is_balance_pay:
            velox_provider = self._mh_velox_quote_provider(order_sudo)
            if is_public:
                # Public keeps its extra opt-in providers (e.g. e-Transfer).
                providers = velox_provider | self._mh_public_quote_extra_providers(order_sudo)
            else:
                providers = velox_provider

        force_velox = bool(providers)

        values = super()._get_payment_values(
            order_sudo,
            is_down_payment=False if force_velox else is_down_payment,
            # Keep the balance amount for a balance payment; the quote "pay in
            # full" path drops it (charges amount_total) as before.
            payment_amount=payment_amount if (is_balance_pay or not force_velox) else None,
            **kwargs,
        )
        # Drives both the compatible-providers exemption (keep Velox, skip the
        # net-terms narrowing) and the template's 'no prepayment - pay in full'.
        values["mh_velox_public_pay_order"] = force_velox
        if not force_velox:
            return values

        # A balance payment charges only what is still owed; a fresh quote pays
        # in full (unchanged behaviour).
        amount = self._mh_order_balance_owing(order_sudo) if is_balance_pay else order_sudo.amount_total
        partner_sudo = order_sudo.partner_id
        currency = order_sudo.currency_id
        availability_report = {}

        payment_methods = request.env["payment.method"].sudo()._get_compatible_payment_methods(
            providers.ids,
            partner_sudo.id,
            currency_id=currency.id,
            sale_order_id=order_sudo.id,
            report=availability_report,
        )
        if velox_provider and not any(pm.code == "card" for pm in payment_methods):
            payment_methods |= request.env.ref("payment.payment_method_card").sudo()

        # Saved cards only make sense for a logged-in customer; a public
        # share-link visitor enters a card each time.
        if is_public or not velox_provider:
            tokens_sudo = request.env["payment.token"].sudo()
        else:
            tokens_sudo = request.env["payment.token"].sudo().search([
                ("provider_id", "in", velox_provider.ids),
                ("partner_id", "child_of", partner_sudo.commercial_partner_id.id),
                ("active", "=", True),
            ])

        values.update({
            "amount": amount,
            # Keep payment_amount populated for a balance payment: it drives the
            # "Pay Now" button visibility and the modal's "Amount:" line.
            "payment_amount": payment_amount if is_balance_pay else None,
            "providers_sudo": providers,
            "payment_methods_sudo": payment_methods,
            "tokens_sudo": tokens_sudo,
            "availability_report": availability_report,
            "show_tokenize_input_mapping": {provider.id: False for provider in providers},
            "submit_button_label": (
                _("Pay by Credit Card") if len(providers) == 1 and velox_provider else _("Pay")
            ),
        })
        return values
