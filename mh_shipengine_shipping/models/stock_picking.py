import base64
import json
import requests

from odoo import _, fields, models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    _inherit = "stock.picking"

    mh_shipengine_currency_id = fields.Many2one(
        "res.currency",
        string="Currency",
        copy=False,
        default=lambda self: self.env.company.currency_id,
    )

    mh_shipengine_label_url = fields.Char(string="Label URL", copy=False)
    mh_shipengine_label_attachment_id = fields.Many2one(
        "ir.attachment",
        string="Label PDF",
        copy=False,
        help="The label PDF stored in Odoo, so it downloads instantly.",
    )
    mh_shipengine_label_id = fields.Char(string="Label ID", copy=False, index=True)
    mh_shipengine_shipment_id = fields.Char(string="Shipment ID", copy=False)
    mh_shipengine_tracking_number = fields.Char(string="Tracking Number", copy=False)
    mh_shipengine_tracking_url = fields.Char(string="Label Tracking URL", copy=False)
    mh_shipengine_tracking_ids = fields.One2many(
        "mh.shipengine.tracking",
        "picking_id",
        string="Tracking Numbers",
        copy=False,
    )

    mh_shipengine_carrier_code = fields.Char(string="Label Courier", copy=False)
    mh_shipengine_carrier_id = fields.Char(string="Carrier ID", copy=False)
    mh_shipengine_service_code = fields.Char(string="Service Code", copy=False)
    mh_shipengine_service_name = fields.Char(string="Service", copy=False)
    mh_shipengine_rate_id = fields.Char(string="Rate ID", copy=False)

    mh_shipengine_quoted_rate = fields.Monetary(
        string="Quoted Rate",
        currency_field="mh_shipengine_currency_id",
        copy=False,
    )
    mh_shipengine_handling_charge = fields.Monetary(
        string="Handling Charge",
        currency_field="mh_shipengine_currency_id",
        copy=False,
    )
    mh_shipengine_customer_charge = fields.Monetary(
        string="Customer Charge",
        currency_field="mh_shipengine_currency_id",
        copy=False,
    )
    mh_shipengine_charge_applied = fields.Boolean(
        string="Shipping Charge Applied",
        copy=False,
        help="Set once the label's charge has been pushed onto the sales order.",
    )

    mh_shipengine_label_created_at = fields.Datetime(string="Label Created", copy=False)
    mh_shipengine_label_raw_response = fields.Text(string="Label Raw Response", copy=False)

    # A "return label" is one created with the screen's Swap Ship From / To
    # option: the label runs FROM the customer TO us.
    mh_shipengine_label_swapped = fields.Boolean(
        string="Inbound Label",
        copy=False,
        help="True when the active label was created with Swap Ship From / To - "
        "a return label the customer ships back to us.",
    )

    def action_mh_shipengine_open(self):
        self.ensure_one()

        if not self.sale_id:
            return False

        wizard = self.env["mh.shipengine.wizard"].create({
            "sale_order_id": self.sale_id.id,
            "picking_id": self.id,
            "return_model": "stock.picking",
            "return_res_id": self.id,
        })

        wizard._mh_shipengine_ensure_default_package_line()

        return {
            "type": "ir.actions.act_window",
            "name": "MH Shipping",
            "res_model": "mh.shipengine.wizard",
            "view_mode": "form",
            "res_id": wizard.id,
            "target": "current",
        }

    def action_mh_shipengine_open_label(self):
        self.ensure_one()
        if self.mh_shipengine_label_attachment_id:
            return self.action_mh_shipengine_download_label()
        if not self.mh_shipengine_label_url:
            raise UserError(_("No label URL is saved on this delivery."))
        return {
            "type": "ir.actions.act_url",
            "url": self.mh_shipengine_label_url,
            "target": "new",
        }

    def action_mh_shipengine_download_label(self):
        self.ensure_one()
        if self.mh_shipengine_label_attachment_id:
            return {
                "type": "ir.actions.act_url",
                "url": "/web/content/%s?download=true" % self.mh_shipengine_label_attachment_id.id,
                "target": "self",
            }
        if self.mh_shipengine_label_url:
            return {
                "type": "ir.actions.act_url",
                "url": self.mh_shipengine_label_url,
                "target": "new",
            }
        raise UserError(_("No label is saved on this delivery."))

    def action_mh_shipengine_open_tracking(self):
        self.ensure_one()
        if not self.mh_shipengine_tracking_url:
            raise UserError(_("No tracking URL is saved on this delivery."))
        return {
            "type": "ir.actions.act_url",
            "url": self.mh_shipengine_tracking_url,
            "target": "new",
        }

    def action_mh_shipengine_apply_charge_to_order(self):
        """Push a bought label's charge onto the sales order after the fact.

        Plain "Print Label" buys the label without applying the shipping charge
        to the order. If a user prints without applying (or mis-clicks), this
        button applies the stored charge so they need not void and redo it.
        """
        self.ensure_one()

        if not self.mh_shipengine_label_id:
            raise UserError(_("Create a label first, then apply its charge."))
        if not self.sale_id:
            raise UserError(_("This delivery has no sales order to charge."))

        order = self.sale_id
        rate_payload = {
            "rate_id": self.mh_shipengine_rate_id,
            "carrier_id": self.mh_shipengine_carrier_id,
            "carrier_code": self.mh_shipengine_carrier_code,
            "service_code": self.mh_shipengine_service_code,
            "service_name": self.mh_shipengine_service_name,
            "service_type": self.mh_shipengine_service_name,
            "shipengine_amount": self.mh_shipengine_quoted_rate,
            "handling_charge": self.mh_shipengine_handling_charge,
            "amount": self.mh_shipengine_customer_charge,
        }
        order._mh_shipengine_apply_rate_to_order(rate_payload)
        self.mh_shipengine_charge_applied = True

        if hasattr(self, "message_post"):
            self.message_post(body=_(
                "Shipping charge applied to %(order)s: %(amount).2f",
            ) % {
                "order": order.name,
                "amount": self.mh_shipengine_customer_charge or 0.0,
            })

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Shipping Charge Applied"),
                "message": _("The shipping charge was applied to %s.") % order.name,
                "type": "success",
                "sticky": False,
            },
        }

    def action_mh_shipengine_void_label(self):
        self.ensure_one()

        if not self.mh_shipengine_label_id:
            raise UserError(_("No active label exists on this delivery."))

        company = self.company_id
        label_id = self.mh_shipengine_label_id
        tracking_number = self.mh_shipengine_tracking_number or ""

        ship_id = self.mh_shipengine_shipment_id or label_id
        if str(ship_id).isdigit():
            data = company._mh_shiptime_cancel_shipment(ship_id)
        else:
            # A very old ShipEngine "se-..." label: clear it here and void it
            # with the carrier directly.
            data = {
                "legacy_label": True,
                "note": "Cleared in Odoo only. Void this label with the carrier.",
            }

        self.mh_shipengine_tracking_ids.unlink()
        attachment = self.mh_shipengine_label_attachment_id
        if attachment:
            attachment.unlink()

        values = {
            "mh_shipengine_label_url": False,
            "mh_shipengine_label_attachment_id": False,
            "mh_shipengine_label_id": False,
            "mh_shipengine_shipment_id": False,
            "mh_shipengine_tracking_number": False,
            "mh_shipengine_tracking_url": False,
            "mh_shipengine_label_created_at": False,
            "mh_shipengine_charge_applied": False,
            "mh_shipengine_label_swapped": False,
            "mh_shipengine_label_raw_response": json.dumps({
                "voided_label_id": label_id,
                "voided_tracking_number": tracking_number,
                "void_response": data,
            }, indent=2, sort_keys=True),
        }

        if "carrier_tracking_ref" in self._fields:
            values["carrier_tracking_ref"] = False

        self.write(values)

        if hasattr(self, "message_post"):
            self.message_post(
                body=_(
                    "Label voided.<br/>"
                    "Label ID: %(label_id)s<br/>"
                    "Tracking: %(tracking)s"
                ) % {
                    "label_id": label_id,
                    "tracking": tracking_number,
                }
            )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Label Voided"),
                "message": _("The label was voided. You can now create a new label."),
                "type": "success",
                "sticky": False,
            },
        }

    # ------------------------------------------------------------------
    # label response -> stored fields + tracking rows + label PDF
    # ------------------------------------------------------------------
    def _mh_shipengine_fetch_label_attachment(self, label_url=False):
        """Store the label PDF on the picking: the courier connection's PDF
        first, then the label URL as a fallback. Returns the attachment or an empty recordset;
        a fetch failure is soft - the shipment id and URL are still stored, so
        the label can be fetched again later.
        """
        self.ensure_one()
        Attachment = self.env["ir.attachment"]
        content = b""
        try:
            content = self.company_id._mh_shiptime_label_pdf(self.mh_shipengine_shipment_id)
        except Exception:  # noqa: BLE001
            content = b""
        if not content and label_url:
            try:
                response = requests.get(label_url, timeout=60)
                if response.status_code == 200 and response.content[:4] == b"%PDF":
                    content = response.content
            except Exception:  # noqa: BLE001
                content = b""
        if not content:
            return Attachment
        return Attachment.create({
            "name": "Shipping Label - %s.pdf" % (self.name or "label"),
            "type": "binary",
            "datas": base64.b64encode(content),
            "res_model": "stock.picking",
            "res_id": self.id,
            "mimetype": "application/pdf",
        })

    def _mh_shipengine_format_package(self, dimensions, weight):
        """Human 'pill' text for a parcel's dimensions and weight."""
        company = self.company_id
        dim_unit = company.mh_shipengine_dimension_unit or ""
        weight_unit = company.mh_shipengine_weight_unit or ""

        def trim(value):
            try:
                value = float(value)
            except (TypeError, ValueError):
                return None
            return ("%g" % round(value, 2)) if value else ("%g" % value)

        dims_display = ""
        if dimensions:
            parts = [trim(dimensions.get(k)) for k in ("length", "width", "height")]
            if all(part is not None for part in parts):
                dims_display = " x ".join(parts)
                if dim_unit:
                    dims_display = "%s %s" % (dims_display, dim_unit)

        weight_display = ""
        weight_value = trim(weight.get("value")) if weight else None
        if weight_value is not None:
            weight_display = weight_value
            unit = (weight.get("unit") if weight else "") or weight_unit
            if unit:
                weight_display = "%s %s" % (weight_display, unit)

        return dims_display, weight_display

    def _mh_shipengine_build_tracking_rows(self, label_data, rate, wizard=False):
        """Create one mh.shipengine.tracking row per tracking number.

        The label response has ``trackingNumbers`` (one per parcel for multi-parcel
        carriers like Canada Post). Dimensions / weight come from the wizard's
        package lines by position.
        """
        self.ensure_one()
        Tracking = self.env["mh.shipengine.tracking"]
        self.mh_shipengine_tracking_ids.unlink()

        attachment = self.mh_shipengine_label_attachment_id
        created_at = self.mh_shipengine_label_created_at or fields.Datetime.now()
        eta = getattr(rate, "delivery_days", "") or ""
        if eta and "day" not in eta.lower():
            eta = _("%s business day(s)") % eta
        service_name = getattr(rate, "service_name", "") or getattr(rate, "service_code", "") or ""
        carrier_code = getattr(rate, "carrier_code", "") or ""
        total_cost = getattr(rate, "amount", 0.0) or 0.0
        tracking_url = label_data.get("carrierTrackingUrl") or self.mh_shipengine_tracking_url or ""

        wizard_packages = list(wizard.package_line_ids) if wizard and wizard.package_line_ids else []
        weight_unit = self.company_id.mh_shipengine_weight_unit

        tracking_numbers = [t for t in (label_data.get("trackingNumbers") or []) if t]
        sequence = 10
        for index, tracking_number in enumerate(tracking_numbers):
            dimensions = weight = False
            if index < len(wizard_packages):
                wp = wizard_packages[index]
                dimensions = {"length": wp.length, "width": wp.width, "height": wp.height}
                weight = {"value": wp.weight, "unit": weight_unit}
            dims_display, weight_display = self._mh_shipengine_format_package(dimensions, weight)
            Tracking.create({
                "picking_id": self.id,
                "sequence": sequence,
                "tracking_number": tracking_number,
                "tracking_url": tracking_url,
                "carrier_code": carrier_code,
                "service_name": service_name,
                "date_created": created_at,
                "estimated_delivery_date": eta,
                "total_cost": total_cost,
                "dimensions_display": dims_display,
                "weight_display": weight_display,
                "label_url": self.mh_shipengine_label_url,
                "label_attachment_id": attachment.id if attachment else False,
            })
            sequence += 10

    def _mh_shipengine_save_label_response(self, label_data, rate, wizard=False):
        """Store a label response (dict from the courier connection) on the delivery."""
        self.ensure_one()

        ship_id = str(label_data.get("shipId") or "")
        tracking_numbers = [t for t in (label_data.get("trackingNumbers") or []) if t]
        tracking_number = tracking_numbers[0] if tracking_numbers else ""
        label_url = label_data.get("labelUrl") or False

        values = {
            "mh_shipengine_currency_id": rate.currency_id.id,
            "mh_shipengine_label_url": label_url,
            # The shipId is both the "label" and the "shipment": it is
            # what voids and re-downloads are keyed on.
            "mh_shipengine_label_id": ship_id,
            "mh_shipengine_shipment_id": ship_id,
            "mh_shipengine_tracking_number": tracking_number,
            "mh_shipengine_tracking_url": label_data.get("carrierTrackingUrl") or False,
            "mh_shipengine_carrier_code": rate.carrier_code,
            "mh_shipengine_carrier_id": rate.carrier_id,
            "mh_shipengine_service_code": rate.service_code,
            "mh_shipengine_service_name": rate.service_name,
            "mh_shipengine_rate_id": rate.rate_id,
            "mh_shipengine_quoted_rate": rate.shipengine_amount,
            "mh_shipengine_handling_charge": rate.handling_charge,
            "mh_shipengine_customer_charge": rate.amount,
            "mh_shipengine_label_created_at": fields.Datetime.now(),
            # A label made with Swap Ship From / To is a return label.
            "mh_shipengine_label_swapped": bool(wizard and wizard.swap_address),
            "mh_shipengine_label_raw_response": json.dumps(label_data, indent=2, sort_keys=True),
        }

        if "carrier_tracking_ref" in self._fields:
            values["carrier_tracking_ref"] = ",".join(tracking_numbers) or False

        self.write(values)

        # Fetch and store the label PDF so it downloads instantly.
        attachment = self._mh_shipengine_fetch_label_attachment(label_url)
        if attachment:
            self.mh_shipengine_label_attachment_id = attachment.id

        # Build the per-tracking-number rows for the Shipping tab / report.
        self._mh_shipengine_build_tracking_rows(label_data, rate, wizard=wizard)

        if hasattr(self, "message_post"):
            self.message_post(
                body=_(
                    "Label created.<br/>"
                    "Service: %(service)s<br/>"
                    "Carrier rate: %(rate).2f<br/>"
                    "Handling: %(handling).2f<br/>"
                    "Customer charge: %(charge).2f<br/>"
                    "Tracking: %(tracking)s<br/>"
                    "Shipment: %(ship_id)s"
                ) % {
                    "service": rate.service_name or rate.service_code or "",
                    "rate": rate.shipengine_amount or 0.0,
                    "handling": rate.handling_charge or 0.0,
                    "charge": rate.amount or 0.0,
                    "tracking": ", ".join(tracking_numbers),
                    "ship_id": ship_id,
                }
            )

        return label_url


class StockPickingSaleOrderButton(models.Model):
    _inherit = "stock.picking"

    def action_open_sale_order(self):
        self.ensure_one()

        if not self.sale_id:
            return False

        return {
            "type": "ir.actions.act_window",
            "name": _("Sales Order"),
            "res_model": "sale.order",
            "view_mode": "form",
            "res_id": self.sale_id.id,
            "target": "current",
        }
