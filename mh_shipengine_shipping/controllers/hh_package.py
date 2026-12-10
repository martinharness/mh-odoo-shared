import logging
from urllib.parse import urlencode

from odoo import http
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

from odoo.addons.website_sale.controllers.main import WebsiteSale


_logger = logging.getLogger(__name__)


class MHShipEngineHHPackageCheckout(WebsiteSale):

    @http.route()
    def extra_info(self, **post):
        order = request.cart
        if order:
            order.sudo()._mh_prepare_hh_package_checkout()
        return super().extra_info(**post)

    @http.route()
    def shop_payment(self, **post):
        order = request.cart
        if order:
            order_sudo = order.sudo()
            order_sudo._mh_prepare_hh_package_checkout()

            extra_step_active = request.website.viewref("website_sale.extra_info").active
            if (
                extra_step_active
                and order_sudo._mh_hh_package_is_eligible()
                and not order_sudo.mh_include_hh_package
            ):
                return request.redirect(
                    "/shop/extra_info?" + urlencode({"hh_package_required": "1"})
                )

            try:
                order_sudo._mh_sync_hh_package_line()
            except (UserError, ValidationError) as error:
                _logger.warning(
                    "Harness Hardware package checkout validation failed for order %s: %s",
                    order_sudo.id,
                    error,
                )
                if extra_step_active:
                    return request.redirect(
                        "/shop/extra_info?"
                        + urlencode({"hh_package_error": str(error)})
                    )
                raise

        return super().shop_payment(**post)
