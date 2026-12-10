from urllib.parse import urlencode

from odoo import http
from odoo.http import request

from odoo.addons.website_sale.controllers.main import WebsiteSale


class MHFreightCollectCheckout(WebsiteSale):

    @http.route()
    def extra_info(self, **post):
        order = request.cart
        if order:
            order.sudo()._mh_collect_prefill()
        return super().extra_info(**post)

    @http.route()
    def shop_payment(self, **post):
        order = request.cart
        if order:
            order_sudo = order.sudo()
            order_sudo._mh_collect_prefill()
            if order_sudo._mh_collect_missing():
                if request.website.viewref("website_sale.extra_info").active:
                    return request.redirect("/shop/extra_info?" + urlencode({"collect_required": "1"}))
            else:
                order_sudo._mh_collect_save_account()
        return super().shop_payment(**post)
