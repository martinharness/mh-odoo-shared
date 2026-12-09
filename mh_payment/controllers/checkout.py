import logging
from urllib.parse import urlencode

from markupsafe import Markup

from odoo import _, http
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

_logger = logging.getLogger(__name__)

# Browser-side problems are reported by the checkout page script; keep a note
# short so a misbehaving page cannot flood the chatter with huge bodies.
MH_CLIENT_ERROR_MAX_LEN = 500


class VeloxCheckoutController(http.Controller):

    def _redirect_payment_error(self, message):
        return request.redirect("/shop/payment?%s" % urlencode({"velox_error": message}))

    def _get_checkout_order(self):
        order = getattr(request, "cart", False)
        if not order and hasattr(request.website, "sale_get_order"):
            order = request.website.sale_get_order()

        if not order:
            raise UserError(_("No active website order was found."))
        if not order.order_line:
            raise UserError(_("Your cart is empty."))
        return order

    def _get_velox_provider(self, order):
        domain = [
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ]
        if order.company_id:
            domain.append(("company_id", "=", order.company_id.id))

        provider = request.env["payment.provider"].sudo().search(domain, limit=1)
        if not provider:
            provider = request.env["payment.provider"].sudo().search([
                ("code", "=", "velox"),
                ("state", "!=", "disabled"),
            ], limit=1)

        if not provider:
            raise UserError(_("Velox is not enabled."))
        provider._velox_ensure_configured()
        return provider

    def _get_velox_payment_term(self, provider, order):
        payment_terms = request.env["account.payment.term"].sudo()
        if "website_payment_provider_id" not in payment_terms._fields:
            return payment_terms

        domain = [("website_payment_provider_id", "=", provider.id)]
        if order.company_id:
            domain += ["|", ("company_id", "=", False), ("company_id", "=", order.company_id.id)]
        return payment_terms.search(domain, limit=1)

    def _get_selected_token(self, provider, token_id, partner):
        try:
            token_id = int(token_id or 0)
        except (TypeError, ValueError):
            token_id = 0

        if not token_id:
            raise ValidationError(_("Please select a saved Velox card."))

        token = request.env["payment.token"].sudo().search([
            ("id", "=", token_id),
            ("provider_id", "=", provider.id),
            ("partner_id", "=", partner.id),
            ("active", "=", True),
        ], limit=1)

        if not token:
            raise ValidationError(_("The selected Velox card was not found for your account."))

        if not token.provider_ref:
            raise ValidationError(_("The selected Velox card is missing its vault reference."))

        # Expired cards are hidden from the card list; this catches a stale page
        # or a hand-crafted post.
        if token._mh_velox_is_expired():
            raise ValidationError(_(
                "The saved card %(card)s expired in %(expiry)s and can no longer be used. "
                "Please choose Use a new card to add a current one.",
                card=token._mh_velox_card_summary(include_expiry=False),
                expiry=token.mh_card_expiry_display or "",
            ))

        return token

    def _create_token_from_checkout_card(self, provider, partner, post):
        collect_token = post.get("payment_token")
        if not collect_token:
            raise ValidationError(_("Please enter a card or select a saved card."))

        card_brand = post.get("card_brand") or "Card"
        card_last4 = post.get("card_last4") or ""
        expiry_month = post.get("expiry_month") or ""
        expiry_year = post.get("expiry_year") or ""

        vault_response = provider._velox_create_customer_vault(partner, collect_token)
        vault_id = provider._velox_extract_vault_id(vault_response)
        if not vault_id:
            raise UserError(_("Velox approved the request but did not return a Customer Vault ID."))

        details = provider._velox_extract_card_details(vault_response)
        card_brand = details.get("brand") or card_brand
        card_last4 = details.get("last4") or card_last4
        expiry_month = details.get("expiry_month") or expiry_month
        expiry_year = details.get("expiry_year") or expiry_year

        card_method = request.env.ref("payment.payment_method_card").sudo()
        token = request.env["payment.token"].sudo().create({
            "provider_id": provider.id,
            "payment_method_id": card_method.id,
            "partner_id": partner.id,
            "provider_ref": vault_id,
            "payment_details": card_last4 or vault_id,
            "velox_customer_vault_id": vault_id,
            "velox_card_brand": card_brand,
            "velox_card_last4": card_last4,
            "velox_expiry_month": expiry_month,
            "velox_expiry_year": expiry_year,
            "velox_billing_partner_id": partner.id,
        })
        return token

    # ------------------------------------------------------------------
    # Failed checkout -> chatter note
    # ------------------------------------------------------------------
    def _mh_checkout_card_label(self, mode, token, post):
        """Human description of the card the customer tried, without secrets."""
        if token:
            try:
                return token._mh_velox_display_name()
            except Exception:
                _logger.exception("Could not build the Velox card label for token %s", token.id)
        if mode == "new":
            brand = (post.get("card_brand") or "").strip()
            last4 = "".join(ch for ch in (post.get("card_last4") or "") if ch.isdigit())[-4:]
            if brand or last4:
                return _("New card: %(brand)s ending %(last4)s", brand=brand or _("card"), last4=last4 or "?")
            return _("New card")
        return _("Saved card")

    def _mh_order_placed_elsewhere(self, order_sudo):
        """The order this failed request was working on, if a parallel request
        (a double click on Place Order) has already confirmed it.

        The two requests race: the first confirms and commits, the second then
        trips over the first's rows (a duplicate follower, a serialization
        error) or finds the cart already gone. Read the state on a fresh cursor
        so the answer reflects what is committed, not this request's own
        (possibly aborted) transaction.
        """
        if order_sudo:
            candidates = [order_sudo.id]
        else:
            # The second click came in after the first had already cleared the
            # cart: fall back to the order the session just placed.
            last_id = request.session.get("sale_last_order_id")
            if not last_id:
                return False
            candidates = [last_id]
        try:
            with request.env.registry.cursor() as cr:
                cr.execute(
                    """SELECT id FROM sale_order
                        WHERE id IN %s AND state = 'sale'
                          AND write_date > (now() at time zone 'UTC') - interval '5 minutes'
                     ORDER BY write_date DESC LIMIT 1""",
                    (tuple(candidates),),
                )
                row = cr.fetchone()
        except Exception:
            _logger.exception("Could not check whether the checkout order was confirmed elsewhere")
            return False
        return row[0] if row else False

    def _mh_post_checkout_failure(self, order_sudo, error, mode, token, post, mark_failed):
        """Log a failed card checkout on the order so staff can see it.

        The customer only sees the red error on /shop/payment; without this the
        order looks like a plain abandoned cart. Best effort: a
        failure here must never change what the customer sees.
        """
        if not order_sudo or order_sudo.state not in ("draft", "sent"):
            return

        body = Markup(
            "<p><strong>Credit card checkout failed - order NOT placed.</strong></p>"
            "<ul><li>Reason: %s</li><li>Card: %s</li></ul>"
            "<p>The customer was shown this error on the payment page.</p>"
        ) % (str(error) or error.__class__.__name__, self._mh_checkout_card_label(mode, token, post))

        def _post():
            with request.env.cr.savepoint():
                if mark_failed:
                    order_sudo.write({"mh_velox_verification_state": "failed"})
                order_sudo.message_post(
                    body=body,
                    message_type="comment",
                    subtype_xmlid="mail.mt_note",
                )

        try:
            _post()
        except Exception:
            # A database error earlier in the request leaves the transaction
            # aborted; roll it back and log the note on a clean transaction.
            _logger.warning("Retrying checkout-failure note on %s after rollback", order_sudo.name)
            try:
                request.env.cr.rollback()
                order_sudo = order_sudo.browse(order_sudo.id)
                if order_sudo.state not in ("draft", "sent"):
                    return  # confirmed after all (by a parallel request)
                _post()
            except Exception:
                _logger.exception("Could not log the failed card checkout on order %s", order_sudo.id)

    @http.route(
        "/shop/velox/card_on_file/confirm",
        type="http",
        auth="user",
        website=True,
        methods=["POST"],
    )
    def velox_card_on_file_confirm(self, **post):
        token = False
        provider = False
        order_sudo = False
        mode = post.get("velox_payment_mode") or "existing"
        card_step = False

        try:
            order = self._get_checkout_order()
            order_sudo = order.sudo()

            if order_sudo.state not in ("draft", "sent"):
                raise UserError(_("This order is no longer editable."))

            provider = self._get_velox_provider(order_sudo)
            partner = order_sudo.partner_id.commercial_partner_id
            if not partner or partner.is_public:
                partner = request.env.user.partner_id.commercial_partner_id

            card_step = True

            if mode == "new":
                token = self._create_token_from_checkout_card(provider, partner, post)
            else:
                token = self._get_selected_token(provider, post.get("token_id"), partner)

            order_partner = order_sudo.partner_id.commercial_partner_id
            token_partner = token.partner_id.commercial_partner_id
            if order_partner and token_partner and order_partner != token_partner:
                raise ValidationError(_("The selected card does not belong to this order's customer."))

            # A card that already passed verification recently is trusted as-is.
            # Re-authorizing it for the same amount is what trips the processor's
            # duplicate-transaction check, and it costs an auth for no new
            # information — the real charge still happens at shipping.
            reverify = mode == "new" or provider._velox_token_needs_verification(token)

            if reverify:
                try:
                    provider._velox_verify_token_with_auth_and_void(
                        token,
                        order_reference="ODOO-SO-%s-VERIFY" % order_sudo.id,
                    )
                except Exception:
                    if mode == "new" and token:
                        _logger.exception("New checkout card verification failed; cleaning up vault/token")
                        try:
                            provider._velox_delete_customer_vault(token)
                        except Exception:
                            _logger.exception("Unable to delete Velox vault record after failed checkout verification")
                        token.with_context(skip_velox_vault_delete=True).write({"active": False})
                    raise
            else:
                _logger.info(
                    "Velox token %s was verified on %s; skipping the checkout re-authorization.",
                    token.id, token.velox_verified_at,
                )

            write_values = {
                "mh_velox_payment_token_id": token.id,
                "mh_velox_charge_at_shipping": True,
                "mh_velox_verification_state": "verified",
                "mh_velox_verification_transaction_id": token.velox_verification_transaction_id,
                "mh_velox_verification_void_transaction_id": token.velox_verification_void_transaction_id,
                "mh_velox_charge_state": "not_charged",
            }
            payment_term = self._get_velox_payment_term(provider, order_sudo)
            if payment_term:
                write_values["payment_term_id"] = payment_term.id
            order_sudo.write(write_values)

            if reverify:
                order_sudo.message_post(body=_(
                    "Velox card verified for charge at shipping: %s",
                    token._mh_velox_display_name(),
                ))
            else:
                verified_on = token.velox_verified_at
                order_sudo.message_post(body=_(
                    "Velox card selected for charge at shipping: %(card)s "
                    "(already verified on %(date)s, no new authorization placed).",
                    card=token._mh_velox_display_name(),
                    date=verified_on.strftime("%Y-%m-%d") if verified_on else "",
                ))

            if token.mh_card_expiry_status == "expiring":
                order_sudo.message_post(body=_(
                    "Heads up: this card expires %s. It should be replaced before the next order.",
                    token.mh_card_expiry_display or "",
                ))

            if hasattr(order_sudo, "_validate_order"):
                order_sudo._validate_order()
            else:
                order_sudo.action_confirm()

            request.session["sale_last_order_id"] = order_sudo.id
            if hasattr(request.website, "sale_reset"):
                request.website.sale_reset()
            else:
                request.session.pop("sale_order_id", None)

            return request.redirect("/shop/confirmation")

        except Exception as error:
            placed_id = self._mh_order_placed_elsewhere(order_sudo)
            if placed_id:
                # Double click: the other request placed the order. Show the
                # customer the confirmation, not a misleading error, and leave
                # no "NOT placed" note on an order that was placed.
                _logger.warning(
                    "Velox checkout: order %s was already confirmed by a parallel request (%s); "
                    "showing the confirmation", placed_id, error)
                request.env.cr.rollback()
                request.session["sale_last_order_id"] = placed_id
                try:
                    if hasattr(request.website, "sale_reset"):
                        request.website.sale_reset()
                    else:
                        request.session.pop("sale_order_id", None)
                except Exception:
                    request.session.pop("sale_order_id", None)
                return request.redirect("/shop/confirmation")
            _logger.exception("Velox charge-at-shipping checkout confirmation failed")
            self._mh_post_checkout_failure(order_sudo, error, mode, token, post, mark_failed=card_step)
            return self._redirect_payment_error(str(error))

    @http.route(
        "/shop/velox/checkout_error",
        type="jsonrpc",
        auth="user",
        website=True,
        methods=["POST"],
    )
    def velox_checkout_client_error(self, message=None, stage=None, mode=None, **kw):
        """Log a card problem the customer hit in the browser (Collect.js).

        Invalid card numbers, tokenization timeouts and card fields that never
        loaded are caught before anything reaches the server, so the order
        would otherwise show no trace of the attempt.
        """
        order = getattr(request, "cart", False)
        if not order and hasattr(request.website, "sale_get_order"):
            order = request.website.sale_get_order()
        if not order:
            return False
        order_sudo = order.sudo()
        if order_sudo.state not in ("draft", "sent"):
            return False

        message = str(message or "").strip()[:MH_CLIENT_ERROR_MAX_LEN] or _("(no message)")
        stage = str(stage or "").strip()[:60]
        mode_label = _("new card") if mode == "new" else _("saved card") if mode == "existing" else ""

        body = Markup(
            "<p><strong>Credit card problem at checkout - order NOT placed.</strong></p>"
            "<ul><li>Shown to customer: %s</li><li>Where: card form in the browser%s%s</li></ul>"
        ) % (
            message,
            Markup(" (%s)") % stage if stage else "",
            Markup(", %s") % mode_label if mode_label else "",
        )
        try:
            order_sudo.message_post(body=body, message_type="comment", subtype_xmlid="mail.mt_note")
        except Exception:
            _logger.exception("Could not log the browser card problem on order %s", order_sudo.id)
            return False
        return True
