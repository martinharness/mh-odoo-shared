"""MH Shipping screen side of the website Freight Collect / prepaid label
methods (models/freight_collect.py): the customer's choice is shown on the
Customer Shipping card, and "Email Box Details" sends a prepaid-label
customer their box sizes and weights so they can book the label."""

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_CM_PER_UNIT = {"centimeter": 1.0, "inch": 2.54, "meter": 100.0, "millimeter": 0.1}
_KG_PER_UNIT = {"kilogram": 1.0, "pound": 0.45359237, "ounce": 0.028349523, "gram": 0.001}


class MhShipEngineWizardCollectInfo(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    mh_collect_note = fields.Char(compute="_compute_mh_collect_note", string="Customer Pays Shipping")
    mh_collect_prepaid = fields.Boolean(compute="_compute_mh_collect_note")

    @api.depends("sale_order_id")
    def _compute_mh_collect_note(self):
        for wizard in self:
            order = wizard.sale_order_id
            wizard.mh_collect_note = order._mh_collect_note() if order else ""
            wizard.mh_collect_prepaid = bool(order and order.mh_collect_mode == "prepaid_label")

    def _mh_box_lines(self):
        self.ensure_one()
        company = self.company_id or self.env.company
        dim_unit = company.mh_shipengine_dimension_unit or "inch"
        weight_unit = company.mh_shipengine_weight_unit or "pound"
        cm = _CM_PER_UNIT.get(dim_unit, 2.54)
        kg = _KG_PER_UNIT.get(weight_unit, 0.45359237)
        lines = []
        for index, package in enumerate(self.package_line_ids.sorted("sequence"), start=1):
            dims_cm = [package.length * cm, package.width * cm, package.height * cm]
            kilos = package.weight * kg
            lines.append(_("Box %(n)s: %(cm)s cm (%(inch)s in), %(kg).1f kg (%(lb).1f lb)") % {
                "n": index,
                "cm": " x ".join("%g" % round(d, 1) for d in dims_cm),
                "inch": " x ".join("%g" % round(d / 2.54, 1) for d in dims_cm),
                "kg": kilos,
                "lb": kilos / 0.45359237,
            })
        return lines

    def action_mh_email_box_details(self):
        """Email the customer the boxes and our address so they can book their
        own prepaid label; their reply (with the label) lands on the order."""
        self.ensure_one()
        order = self.sale_order_id
        if not order:
            raise UserError(_("Open this from a sales order."))
        boxes = self._mh_box_lines()
        if not boxes:
            raise UserError(_("Enter the packed boxes first."))
        self._save_packages_to_order()
        company = order.company_id
        sender = company.partner_id
        address = ", ".join(p for p in (sender.street, sender.street2, sender.city, sender.state_id.code,
                                        sender.zip, sender.country_id.name) if p)
        ship_to = order.partner_shipping_id or order.partner_id
        body = Markup(
            "<p>%s</p><ul>%s</ul><p>%s<br/><b>%s</b><br/>%s<br/>%s</p><p>%s</p>"
        ) % (
            _("Your order %s is packed and ready to ship:") % order.name,
            Markup("").join(Markup("<li>%s</li>") % escape(line) for line in boxes),
            _("Ship from:"), escape(company.name), escape(address), escape(sender.phone or ""),
            _("Please book your shipment to %s and reply to this email with the prepaid label (PDF). "
              "We ship as soon as it arrives.") % (ship_to.contact_address or ship_to.name or "").replace("\n", ", "),
        )
        order.message_post(
            body=body,
            subject=_("%s - box details for your prepaid label") % order.name,
            partner_ids=order.partner_id.ids,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        return self._reopen()
