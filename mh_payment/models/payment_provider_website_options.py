from odoo import fields, models


def _is_pay_in_store(provider):
    """True for the website_sale_collect "Pay on site" provider (renamed Pay in Store)."""
    return provider.code == "custom" and provider.custom_mode == "on_site"


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    website_payment_term_id = fields.Many2one(
        "account.payment.term",
        string="Website Payment Term",
        check_company=True,
        domain="['|', ('company_id', '=', False), ('company_id', '=', company_id)]",
        help="Legacy field kept for upgrade compatibility. Configure the website provider on the payment term instead.",
    )

    def _get_default_payment_method_codes(self):
        self.ensure_one()
        codes = super()._get_default_payment_method_codes()
        if self.code == "custom" and self.custom_mode == "wire_transfer":
            codes.update({
                "interac_etransfer",
                "net_20",
                "net_30",
                "due_on_receipt",
            })
        return codes

    def _get_compatible_providers(
        self,
        company_id,
        partner_id,
        amount,
        currency_id=None,
        force_tokenization=False,
        is_express_checkout=False,
        is_validation=False,
        report=None,
        **kwargs
    ):
        providers = super()._get_compatible_providers(
            company_id,
            partner_id,
            amount,
            currency_id=currency_id,
            force_tokenization=force_tokenization,
            is_express_checkout=is_express_checkout,
            is_validation=is_validation,
            report=report,
            **kwargs
        )

        if kwargs.get("mh_velox_public_pay_order"):
            return providers

        # Pay in Store (website_sale_collect's on-site provider) is offered on top of
        # the customer's term option, and only when the order is Pick up in Store.
        # website_sale_collect applies the same pickup rule, but whether its override
        # runs before or after this one depends on module load order, so the rule is
        # repeated here rather than relied on.
        order = self.env["sale.order"].browse(kwargs.get("sale_order_id")).exists()
        is_pickup = bool(order) and order.carrier_id.delivery_type == "in_store"
        pay_in_store = providers.filtered(_is_pay_in_store)
        if not is_pickup:
            providers -= pay_in_store
            pay_in_store = self.env["payment.provider"]

        partner = self.env["res.partner"].browse(partner_id).exists()
        payment_term = partner.commercial_partner_id.property_payment_term_id if partner else False
        term_provider = payment_term.website_payment_provider_id if payment_term else self.env["payment.provider"]
        if term_provider:
            providers &= term_provider | pay_in_store
        return providers
