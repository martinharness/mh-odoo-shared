from markupsafe import Markup

from odoo import _, api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def action_mh_confirm_record_payment(self):
        """Open the Record Deposit wizard for this quotation or sales order."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Record Deposit"),
            "res_model": "mh.sale.confirm.payment",
            "view_mode": "form",
            "target": "new",
            "context": {"default_sale_order_id": self.id},
        }

    mh_quote_payment_provider_id = fields.Many2one(
        "payment.provider",
        string="Quotation Payment Provider",
        compute="_compute_mh_quote_payment",
        help=(
            "Website payment provider linked to this order's payment term. Used to tailor the "
            "quotation email to the customer's chosen offline payment method (e-Transfer / PayPal)."
        ),
    )
    mh_quote_pay_kind = fields.Selection(
        selection=[
            ("etransfer", "e-Transfer"),
            ("paypal", "PayPal"),
            ("other", "Other"),
        ],
        string="Quotation Payment Kind",
        compute="_compute_mh_quote_payment",
    )
    mh_paypal_me_url = fields.Char(
        string="PayPal.Me Link",
        compute="_compute_mh_quote_payment",
    )
    mh_quote_subject_word = fields.Char(
        string="Quotation Email Subject Word",
        compute="_compute_mh_quote_subject_word",
    )

    def _mh_quote_provider(self):
        """Resolve the website payment provider that applies to this order.

        The customer's payment term drives the offline website payment option they
        are offered, and web checkout writes the matching term back onto the order
        (see ``payment.transaction._process_notification_data``). A salesperson
        preparing a quotation sets the same term by hand. So the term is the single
        signal that works for both web and internal orders. As a fallback (for an
        order that carries a transaction but no mapped term) the provider of the
        most recent live transaction is used.
        """
        self.ensure_one()
        provider = self.env["payment.provider"]
        term = self.payment_term_id
        if term and term.website_payment_provider_id:
            provider = term.website_payment_provider_id
        if not provider and self.transaction_ids:
            txs = self.transaction_ids.sorted("id")
            preferred = txs.filtered(lambda t: t.state in ("pending", "authorized", "done"))
            tx = preferred[-1:] or txs[-1:]
            provider = tx.provider_id
        return provider

    @api.depends(
        "payment_term_id",
        "payment_term_id.website_payment_provider_id",
        "payment_term_id.website_payment_provider_id.mh_etransfer_email",
        "payment_term_id.website_payment_provider_id.mh_paypal_me_username",
        "transaction_ids.state",
        "amount_total",
        "currency_id",
    )
    def _compute_mh_quote_payment(self):
        for order in self:
            provider = order._mh_quote_provider()
            kind = "other"
            paypal_url = False
            if provider:
                if provider.mh_paypal_me_username:
                    kind = "paypal"
                    username = (provider.mh_paypal_me_username or "").strip().strip("/")
                    if username:
                        amount = "%.2f" % (order.amount_total or 0.0)
                        suffix = (provider.mh_paypal_me_currency or "").strip()
                        paypal_url = "https://paypal.me/%s/%s%s" % (username, amount, suffix)
                elif provider.mh_etransfer_email:
                    kind = "etransfer"
            order.mh_quote_payment_provider_id = provider
            order.mh_quote_pay_kind = kind
            order.mh_paypal_me_url = paypal_url

    @api.depends("state", "mh_quote_pay_kind")
    def _compute_mh_quote_subject_word(self):
        for order in self:
            word = "Order"
            if order.state in ("draft", "sent"):
                if order.mh_quote_pay_kind == "etransfer":
                    word = "Quotation - Pay by e-Transfer"
                elif order.mh_quote_pay_kind == "paypal":
                    word = "Quotation - Pay by PayPal"
                else:
                    word = "Quotation"
            order.mh_quote_subject_word = word

    # ------------------------------------------------------------------
    # web checkout: send the right quotation email, not the generic notice
    # ------------------------------------------------------------------
    def _send_order_notification_mail(self, mail_template, allow_deferred_sending=True):
        """Replace the generic web "payment initiated" mail for a quotation order.

        On website checkout, Odoo emails the customer
        ``sale.mail_template_sale_payment_executed`` for a pending offline order that
        stays a quotation (e-Transfer / PayPal). That plain notice is not what the
        customer needs, so for those quotation orders we instead:

        * when the shipping charge still has to be determined and the company holds the
          quote (``sale.order._mh_hold_quote_for_shipping`` from mh_shipengine_shipping),
          email the short 'order received, quotation with shipping to follow' note and
          keep the order a Quotation - see ``_mh_post_shipping_hold_notice``; or
        * otherwise send the term-tailored quotation email
          (``sale.email_template_edi_sale`` - the same one a salesperson gets from Send
          by Email), which carries the e-Transfer / PayPal payment instructions.

        Every other notification (order confirmation, a confirmed order's payment
        receipt, ...) is left exactly as core sends it: this only fires for the
        payment-executed template on an order that is still a quotation.
        """
        self.ensure_one()
        pay_exec = self.env.ref(
            "sale.mail_template_sale_payment_executed", raise_if_not_found=False
        )
        if (
            mail_template
            and pay_exec
            and mail_template.id == pay_exec.id
            and self.state in ("draft", "sent")
        ):
            if hasattr(self, "_mh_hold_quote_for_shipping") and self._mh_hold_quote_for_shipping():
                return self._mh_post_shipping_hold_notice()
            replacement = self.env.ref("sale.email_template_edi_sale", raise_if_not_found=False)
            if replacement:
                mail_template = replacement
        return super()._send_order_notification_mail(
            mail_template, allow_deferred_sending=allow_deferred_sending
        )

    def _mh_post_shipping_hold_notice(self):
        """Held-for-shipping order: email the 'quotation to follow' note, stay a Quotation.

        The customer gets the short heads-up email rather than a payable quotation, and
        the order is kept in the Quotation state - NOT marked 'Quotation Sent' - so the
        orders that still need a shipping charge calculated stay easy to filter. No
        'View Quotation' portal button is sent, because this is not yet a payable
        quotation.

        The note is delivered with the template's own ``send_mail`` (addressed to the
        template ``partner_to`` - the customer - and queued as a mail.mail the mail cron
        sends), NOT as a chatter comment: on the web checkout path a comment's recipients
        were not being notified, so the email never reached the customer. ``send_mail``
        with no email layout also keeps the body clean (no portal button). The same body
        is then logged in the chatter with ``_message_log`` - an internal note that
        notifies no one - so staff can see what was sent WITHOUT the customer being
        emailed a second time (a chatter comment or mt_note would notify the follower
        customer and double up the email).
        """
        self.ensure_one()
        hold_template = self.env.ref(
            "mh_shipengine_shipping.mh_email_template_shipping_hold",
            raise_if_not_found=False,
        )
        if hold_template:
            mail_id = hold_template.send_mail(
                self.id,
                force_send=False,
                email_layout_xmlid=False,
            )
            # Log the note in the chatter for staff, reusing the body already rendered
            # for the email. ``_message_log`` writes an internal note and notifies no
            # one, so the customer is not emailed twice.
            #
            # ``_message_log`` (like ``message_post``) treats a plain ``str`` body as
            # plain TEXT and escapes it - only a ``markupsafe.Markup`` is rendered as
            # HTML. ``mail.body_html`` reads back as a plain str, so without wrapping it
            # the note showed the raw email markup (&lt;div&gt;...) in the chatter.
            mail = self.env["mail.mail"].browse(mail_id).exists()
            body_html = mail.body_html if mail else False
            self._message_log(
                body=Markup(body_html) if body_html
                else _("Order received - quotation with shipping to follow (emailed to the customer)."),
            )
        if self.state == "sent":
            # Core marks a paid-offline quotation 'sent' before this notification; revert
            # it so the held order stays a plain Quotation for filtering.
            self.write({"state": "draft"})
        return True
