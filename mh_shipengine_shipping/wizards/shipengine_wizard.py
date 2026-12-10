import json
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class MhShipEngineWizardPackage(models.TransientModel):
    _name = "mh.shipengine.wizard.package"
    _description = "MH Shipping Package"
    _order = "sequence, id"

    wizard_id = fields.Many2one("mh.shipengine.wizard", required=True, ondelete="cascade")
    sequence = fields.Integer(default=10)
    name = fields.Char(string="Package", default="Package")
    length = fields.Float(required=True)
    width = fields.Float(required=True)
    height = fields.Float(required=True)
    weight = fields.Float(required=True)
    # Flagged True as soon as a user types an actual weight or dimension, so the
    # saved values survive the next ShipEngine open instead of being replaced by
    # the auto-estimate. Programmatic seeds pass mh_manual explicitly.
    mh_manual = fields.Boolean(default=False)
    has_active_label = fields.Boolean(related="wizard_id.has_active_label", readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if "mh_manual" not in vals and any(
                key in vals for key in ("weight", "length", "width", "height")
            ):
                vals["mh_manual"] = True
        return super().create(vals_list)

    def write(self, vals):
        if "mh_manual" not in vals and any(
            key in vals for key in ("weight", "length", "width", "height")
        ):
            vals["mh_manual"] = True
        return super().write(vals)


class MhShipEngineWizardRate(models.TransientModel):
    _name = "mh.shipengine.wizard.rate"
    _description = "MH Shipping Rate"
    _order = "amount, id"

    wizard_id = fields.Many2one("mh.shipengine.wizard", required=True, ondelete="cascade")

    carrier_code = fields.Char(string="Carrier")
    carrier_id = fields.Char(string="Carrier ID")
    carrier_friendly_name = fields.Char(string="Carrier Name")
    service_code = fields.Char(string="Service Code")
    service_name = fields.Char(string="Service")
    rate_id = fields.Char(string="Rate ID")
    package_type = fields.Char(string="Package Type")
    delivery_days = fields.Char(string="Delivery Days")
    estimated_delivery_date = fields.Char(string="Estimated Delivery")

    shipengine_amount = fields.Monetary(string="Carrier Rate")
    handling_charge = fields.Monetary(string="Handling")
    amount = fields.Monetary(string="Customer Charge")

    currency_id = fields.Many2one("res.currency", related="wizard_id.currency_id", readonly=True)
    message = fields.Char(string="Message")

    has_active_label = fields.Boolean(related="wizard_id.has_active_label", readonly=True)
    can_print_label = fields.Boolean(related="wizard_id.can_print_label", readonly=True)

    @api.onchange("shipengine_amount", "handling_charge")
    def _onchange_amounts(self):
        for line in self:
            line.amount = (line.shipengine_amount or 0.0) + (line.handling_charge or 0.0)


    def action_apply_to_order(self):
        self.ensure_one()

        warning = self.wizard_id._mh_shipengine_rate_change_warning_action(self, "apply")
        if warning:
            return warning

        self.wizard_id.sale_order_id._mh_shipengine_apply_rate_to_order(
            self.wizard_id._rate_payload(self)
        )
        return self.wizard_id._mh_shipengine_return_action()


    def action_print_label(self):
        self.ensure_one()

        warning = self.wizard_id._mh_shipengine_rate_change_warning_action(self, "print")
        if warning:
            return warning

        # Return the label-buy result (an auto-download of the stored PDF) rather
        # than navigating straight back, so the label downloads on creation.
        return self.wizard_id._print_label_from_rate(self, apply_to_order=False)


    def action_apply_and_print_label(self):
        self.ensure_one()

        warning = self.wizard_id._mh_shipengine_rate_change_warning_action(self, "apply_print")
        if warning:
            return warning

        return self.wizard_id._print_label_from_rate(self, apply_to_order=True)


class MhShipEngineWizard(models.TransientModel):
    _name = "mh.shipengine.wizard"
    _description = "MH Shipping"

    return_model = fields.Char(string="Return Model")
    return_res_id = fields.Integer(string="Return Record ID")

    customer_shipping_line_name = fields.Char(
        string="Current Shipping Line",
        compute="_compute_customer_shipping_line",
    )
    customer_shipping_line_source = fields.Char(
        string="Source",
        compute="_compute_customer_shipping_line",
    )
    customer_shipping_line_amount = fields.Monetary(
        string="Customer Shipping Charge",
        currency_field="currency_id",
        compute="_compute_customer_shipping_line",
    )
    customer_shipping_line_note = fields.Char(
        string="Note",
        compute="_compute_customer_shipping_line",
    )

    sale_order_id = fields.Many2one("sale.order", required=True, readonly=True)
    # The specific delivery this wizard creates a label for. Set when the wizard
    # is opened from a delivery; empty when opened from the sales order (quote),
    # where only rate-shopping / applying the charge is allowed - labels are
    # always created on the delivery so each delivery (a backorder included) gets
    # its own shipment.
    picking_id = fields.Many2one("stock.picking", string="Delivery", readonly=True)
    company_id = fields.Many2one(related="sale_order_id.company_id", readonly=True)
    currency_id = fields.Many2one(related="sale_order_id.currency_id", readonly=True)

    swap_address = fields.Boolean(
        string="Swap Ship From / To (inbound repair)",
        help="Reverse ship-from and ship-to so the label goes FROM the customer "
        "TO us - for customers sending items in for repair. Does not use a "
        "carrier return-label command (not every carrier supports it).",
    )

    handling_charge = fields.Monetary(
        string="Default Handling Charge",
        currency_field="currency_id",
        help="Optional charge added to the selected courier rate.",
    )

    package_line_ids = fields.One2many(
        "mh.shipengine.wizard.package",
        "wizard_id",
        string="Packages",
    )
    rate_line_ids = fields.One2many(
        "mh.shipengine.wizard.rate",
        "wizard_id",
        string="Available Rates",
    )
    error_message = fields.Text(readonly=True)

    delivery_name = fields.Char(compute="_compute_label_info")
    has_active_label = fields.Boolean(compute="_compute_label_info")
    can_print_label = fields.Boolean(compute="_compute_label_info")
    label_url = fields.Char(compute="_compute_label_info")
    label_id = fields.Char(compute="_compute_label_info")
    tracking_number = fields.Char(compute="_compute_label_info")
    label_notice = fields.Char(compute="_compute_label_info")

    label_carrier_service = fields.Char(compute="_compute_label_info")
    label_shipengine_amount = fields.Monetary(compute="_compute_label_info", currency_field="currency_id")
    label_handling_charge = fields.Monetary(compute="_compute_label_info", currency_field="currency_id")
    label_customer_charge = fields.Monetary(compute="_compute_label_info", currency_field="currency_id")

    # Default handling charge applied to a brand-new order, before the user has
    # set one of their own. System parameter
    # mh_shipengine_shipping.default_handling_charge (default 2.00).
    def _mh_float_param(self, key, default):
        value = self.env["ir.config_parameter"].sudo().get_param("mh_shipengine_shipping." + key)
        try:
            return float(value) if value not in (None, False, "") else default
        except (TypeError, ValueError):
            return default

    @property
    def MH_DEFAULT_HANDLING_CHARGE(self):
        return self._mh_float_param("default_handling_charge", 2.0)

    def _compute_display_name(self):
        # Show a clean "MH Shipping" breadcrumb node instead of the raw
        # "mh.shipengine.wizard,<id>" the transient model would otherwise render.
        for wizard in self:
            wizard.display_name = _("MH Shipping")

    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order = self.env["sale.order"].browse(self.env.context.get("default_sale_order_id"))
        if not order:
            return res

        # Default new orders to the standing handling charge; once the user
        # changes it, the value is saved on the order and reused here.
        res["handling_charge"] = order.mh_shipengine_handling_charge or self.MH_DEFAULT_HANDLING_CHARGE

        packages = []
        saved_packages = order.mh_shipengine_package_ids
        # Restore saved packages verbatim only when the user manually entered
        # weight/dimensions. Otherwise seed a fresh auto-estimated package so the
        # weight keeps tracking the order lines.
        if saved_packages and any(package.mh_manual for package in saved_packages):
            for package in saved_packages:
                packages.append((0, 0, {
                    "sequence": package.sequence,
                    "name": package.name,
                    "length": package.length,
                    "width": package.width,
                    "height": package.height,
                    "weight": package.weight,
                    "mh_manual": package.mh_manual,
                }))
        else:
            packages.append((0, 0, {
                "sequence": 10,
                "name": "Package 1",
                "length": 12.0,
                "width": 8.0,
                "height": 6.0,
                "weight": order._mh_shipengine_estimated_weight() or 1.0,
                "mh_manual": False,
            }))

        res["package_line_ids"] = packages
        return res

    def _mh_shipengine_ship_addresses(self):
        """The (ship_from, ship_to) pair, reversed when Swap Address is on.

        Normal: from the warehouse, to the customer. Swapped (inbound repair):
        from the customer, to the warehouse - so the customer can ship items in.
        """
        self.ensure_one()
        order = self.sale_order_id
        ship_from = order.warehouse_id.partner_id
        ship_to = order.partner_shipping_id
        if self.swap_address:
            ship_from, ship_to = ship_to, ship_from
        return ship_from, ship_to

    def _validate_ready(self):
        self.ensure_one()
        company = self.company_id

        if self.has_active_label:
            raise UserError(_("Void the existing label before getting new rates."))

        if not company.mh_shipengine_enabled:
            raise UserError(_("Tick 'Use MH Shipping' on the company (MH Shipping tab) first."))

        carriers = company.mh_shipengine_carrier_ids.filtered(lambda c: c.active and c.include_in_rate_shop)
        if not carriers:
            raise UserError(_("No courier is enabled for rate shopping (Company > MH Shipping)."))

        if not self.package_line_ids:
            raise UserError(_("Add at least one package."))

        for package in self.package_line_ids:
            if not package.length or not package.width or not package.height or not package.weight:
                raise UserError(_("Every package needs length, width, height, and weight."))

        ship_from, ship_to = self._mh_shipengine_ship_addresses()

        for label, partner in ((_("Ship From"), ship_from), (_("Ship To"), ship_to)):
            if not partner or not partner.street or not partner.city or not partner.zip or not partner.country_id:
                raise UserError(_("%s address is incomplete. Street, city, postal code, and country are required.") % label)

    def _package_payload(self):
        self.ensure_one()
        company = self.company_id
        return [
            {
                "weight": {
                    "value": package.weight,
                    "unit": company.mh_shipengine_weight_unit,
                },
                "dimensions": {
                    "unit": company.mh_shipengine_dimension_unit,
                    "length": package.length,
                    "width": package.width,
                    "height": package.height,
                },
                "label_messages": {
                    # The memo/description should be the sales order number,
                    # not the internal package name ("Package 1").
                    "reference1": self.sale_order_id.name or package.name,
                },
            }
            for package in self.package_line_ids
        ]

    def _build_rate_request(self):
        """Shipment request for the wizard's addresses and packages, in the shape
        the courier connections read. The same body is sent again when the
        label is bought, so rate and label match."""
        self.ensure_one()
        ship_from, ship_to = self._mh_shipengine_ship_addresses()
        return self.company_id._mh_shiptime_rate_request(ship_from, ship_to, self._package_payload())


    @api.depends("sale_order_id")
    def _compute_customer_shipping_line(self):
        for wizard in self:
            order = wizard.sale_order_id

            wizard.customer_shipping_line_name = False
            wizard.customer_shipping_line_source = False
            wizard.customer_shipping_line_amount = 0.0
            wizard.customer_shipping_line_note = "No customer shipping line has been selected yet."

            if not order:
                continue

            shipping_line = wizard._mh_shipengine_find_customer_shipping_line(order)
            if not shipping_line:
                continue

            display_name = shipping_line.name or shipping_line.product_id.display_name or "Shipping"
            amount = (shipping_line.price_unit or 0.0) * (shipping_line.product_uom_qty or 1.0)
            source = "Sales Order"

            invoice_line = wizard._mh_shipengine_find_invoice_shipping_line(order, shipping_line)
            if invoice_line:
                display_name = invoice_line.name or display_name
                amount = invoice_line.price_subtotal if "price_subtotal" in invoice_line._fields else amount
                move = invoice_line.move_id
                source = "Invoice %s" % (move.name or move.display_name or "")

            wizard.customer_shipping_line_name = display_name
            wizard.customer_shipping_line_source = source
            wizard.customer_shipping_line_amount = amount
            wizard.customer_shipping_line_note = False

    def _mh_shipengine_find_customer_shipping_line(self, order):
        SaleOrderLine = self.env["sale.order.line"]
        lines = order.order_line.filtered(lambda line: not line.display_type)
        candidates = SaleOrderLine.browse()

        def add_lines(found_lines):
            nonlocal candidates
            for line in found_lines:
                if line not in candidates:
                    candidates |= line

        if "mh_shipengine_shipping_line_id" in order._fields and order.mh_shipengine_shipping_line_id:
            add_lines(order.mh_shipengine_shipping_line_id)

        if "is_delivery" in SaleOrderLine._fields:
            add_lines(lines.filtered(lambda line: line.is_delivery))

        if order.carrier_id and order.carrier_id.product_id:
            add_lines(lines.filtered(lambda line: line.product_id == order.carrier_id.product_id))

        add_lines(lines.filtered(lambda line: line.product_id.default_code == "MH-SHIPENGINE-SHIPPING"))

        return candidates.filtered(lambda line: line.exists() and line.order_id == order)[:1]

    def _mh_shipengine_find_invoice_shipping_line(self, order, shipping_line):
        if "invoice_ids" not in order._fields or not shipping_line:
            return False

        invoices = order.invoice_ids.filtered(
            lambda move: move.state != "cancel" and move.move_type in ("out_invoice", "out_refund")
        )

        invoice_lines = invoices.mapped("invoice_line_ids").filtered(
            lambda line: "sale_line_ids" in line._fields and shipping_line in line.sale_line_ids
        )

        return invoice_lines[:1]

    def _mh_shipengine_rate_change_warning_action(self, rate, action_type):
        """Return a confirmation popup if the clicked rate changes the selected shipping service."""
        self.ensure_one()
        rate.ensure_one()

        if self.env.context.get("mh_skip_shipping_service_change_warning"):
            return False

        order = self.sale_order_id
        if not order:
            return False

        current_name = self.customer_shipping_line_name or ""
        if not current_name or current_name.lower() in ("shipping", "shipping - shipping"):
            return False

        rate_payload = self._rate_payload(rate)
        if hasattr(order, "_mh_shipengine_normalize_rate_payload"):
            rate_payload = order._mh_shipengine_normalize_rate_payload(rate_payload)

        if hasattr(order, "_mh_shipengine_shipping_line_name"):
            new_name = order._mh_shipengine_shipping_line_name(rate_payload)
        else:
            new_name = rate_payload.get("service_name") or rate_payload.get("service_code") or ""

        current_key = self._mh_shipengine_normalize_shipping_service_name(current_name)
        new_key = self._mh_shipengine_normalize_shipping_service_name(new_name)

        if not current_key or not new_key or current_key == new_key:
            return False

        action_labels = {
            "apply": "apply this rate",
            "print": "print this label",
            "apply_print": "apply this rate and print the label",
        }

        message = _(
            "The rate you selected uses a different shipping service than the current selected shipping line.\n\n"
            "Current selected shipping:\n%(current)s\n\n"
            "Selected rate:\n%(new)s\n\n"
            "Continue only if you intentionally want to %(action)s."
        ) % {
            "current": current_name,
            "new": new_name,
            "action": action_labels.get(action_type, "continue"),
        }

        return {
            "type": "ir.actions.act_window",
            "name": _("Confirm Shipping Service Change"),
            "res_model": "mh.shipengine.rate.change.confirm",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_wizard_id": self.id,
                "default_rate_line_id": rate.id,
                "default_action_type": action_type,
                "default_current_shipping_name": current_name,
                "default_new_shipping_name": new_name,
                "default_current_shipping_amount": self.customer_shipping_line_amount,
                "default_new_shipping_amount": rate.amount,
                "default_message": message,
            },
        }

    def _mh_shipengine_normalize_shipping_service_name(self, name):
        """Normalize display text so service comparisons are stable."""
        value = (name or "").strip().lower()

        for prefix in [
            "shipping - ",
            "shipping:",
            "[mh-shipengine-shipping] shipping",
            "loomis_express - ",
            "purolator_ca - ",
            "canada_post - ",
            "ups - ",
        ]:
            if value.startswith(prefix):
                value = value[len(prefix):].strip()

        value = value.replace("_", " ")
        value = re.sub(r"[^a-z0-9]+", " ", value).strip()
        return value

    def _mh_shipengine_return_action(self):
        """Return to the record that opened MH Shipping."""
        self.ensure_one()

        model = self.return_model
        res_id = self.return_res_id

        if model and res_id and model in self.env:
            record = self.env[model].browse(res_id).exists()
            if record:
                return {
                    "type": "ir.actions.act_window",
                    "name": record.display_name,
                    "res_model": model,
                    "view_mode": "form",
                    "res_id": record.id,
                    "target": "current",
                }

        # Fallback to the sale order/quotation.
        if self.sale_order_id:
            return {
                "type": "ir.actions.act_window",
                "name": self.sale_order_id.display_name,
                "res_model": "sale.order",
                "view_mode": "form",
                "res_id": self.sale_order_id.id,
                "target": "current",
            }

        return {"type": "ir.actions.act_window_close"}

    def _mh_shipengine_ensure_default_package_line(self):
        """Ensure the wizard opens with at least one useful package line."""
        for wizard in self:
            if wizard.package_line_ids:
                continue

            package_field = wizard._fields.get("package_line_ids")
            if not package_field:
                continue

            package_model = package_field.comodel_name
            inverse_name = package_field.inverse_name
            PackageLine = wizard.env[package_model]

            # First restore saved order packages, but only if the user manually
            # entered weight/dimensions. Auto-estimated packages are rebuilt so
            # the weight keeps tracking the current order lines.
            order = wizard.sale_order_id
            saved_packages = order.mh_shipengine_package_ids if order and "mh_shipengine_package_ids" in order._fields else False

            if saved_packages and any(saved.mh_manual for saved in saved_packages):
                for saved in saved_packages:
                    vals = {inverse_name: wizard.id}

                    for field_name in ["sequence", "name", "length", "width", "height", "weight", "mh_manual"]:
                        if field_name in PackageLine._fields and field_name in saved._fields:
                            vals[field_name] = saved[field_name]

                    PackageLine.create(vals)
                continue

            # Otherwise create the default first package.
            vals = {
                inverse_name: wizard.id,
            }

            if "sequence" in PackageLine._fields:
                vals["sequence"] = 10
            if "name" in PackageLine._fields:
                vals["name"] = "Package 1"
            if "length" in PackageLine._fields:
                vals["length"] = 5.0
            if "width" in PackageLine._fields:
                vals["width"] = 5.0
            if "height" in PackageLine._fields:
                vals["height"] = 5.0
            if "weight" in PackageLine._fields:
                vals["weight"] = wizard._mh_shipengine_default_package_weight()
            if "mh_manual" in PackageLine._fields:
                vals["mh_manual"] = False

            PackageLine.create(vals)

    def _mh_shipengine_default_package_weight(self):
        """Calculate the default package weight from non-shipping order lines."""
        self.ensure_one()

        order = self.sale_order_id
        if not order:
            return 1.0

        total_weight = 0.0

        for line in order.order_line:
            if line.display_type:
                continue

            if "is_delivery" in line._fields and line.is_delivery:
                continue

            product = line.product_id
            if not product:
                continue

            if product.default_code == "MH-SHIPENGINE-SHIPPING":
                continue

            if "type" in product._fields and product.type == "service":
                continue

            if "detailed_type" in product._fields and product.detailed_type == "service":
                continue

            # product_qty is the quantity in the product's reference UoM, so a
            # line sold as "100 ft" weighs 100 * per-foot weight. Using
            # product_uom_qty here undercounted anything sold in a pack UoM.
            total_weight += (product.weight or 0.0) * (line.product_qty or 0.0)

        # Carriers reject zero-weight packages. If product weights are missing, use 1.
        return round(total_weight, 3) if total_weight > 0 else 1.0

    def action_get_rates(self):
        self.ensure_one()
        self._validate_ready()

        # Persist the current packages (including any manually entered weight or
        # dimensions) as soon as the user rate-shops, so the values are not lost
        # if they close the wizard without applying a rate or printing a label.
        self._save_packages_to_order()

        self.rate_line_ids.unlink()
        self.error_message = False

        company = self.company_id
        body = self._build_rate_request()
        quotes, messages = company._mh_shiptime_get_quotes(body)

        if not quotes:
            self.error_message = "\n".join(messages) if messages else _("No courier returned a rate for this shipment.")
            # Return nothing so the form reloads in place (no extra breadcrumb).
            return False

        handling_charge = self.handling_charge or 0.0
        values = []

        service_records = company.mh_shipengine_service_ids
        service_filter_enabled = bool(service_records)

        allowed_service_pairs = set()
        for service in service_records.filtered(lambda s: s.active and s.include_in_rate_shop and s.carrier_id.active and s.carrier_id.include_in_rate_shop):
            allowed_service_pairs.add((service.carrier_id.shipengine_carrier_id or "", service.service_code or ""))
            allowed_service_pairs.add((service.carrier_code or "", service.service_code or ""))

        filtered_out_count = 0

        for quote in quotes:
            if service_filter_enabled and (
                (quote["carrier_id"], quote["service_code"]) not in allowed_service_pairs
                and (quote["carrier_code"], quote["service_code"]) not in allowed_service_pairs
            ):
                filtered_out_count += 1
                continue

            carrier_amount = quote["amount"]
            rate_currency = self.env["res.currency"].search([("name", "=", quote["currency"])], limit=1)
            if rate_currency and rate_currency != self.currency_id:
                carrier_amount = rate_currency._convert(
                    carrier_amount,
                    self.currency_id,
                    self.company_id,
                    fields.Date.context_today(self),
                )

            note = []
            if quote["cutoff_time"]:
                note.append(_("Cutoff %s") % quote["cutoff_time"])

            values.append((0, 0, {
                "carrier_code": quote["carrier_code"],
                "carrier_id": quote["carrier_id"],
                "carrier_friendly_name": quote["carrier_name"],
                "service_code": quote["service_code"],
                "service_name": quote["service_name"],
                "rate_id": quote["rate_id"],
                "package_type": "PACKAGE",
                "delivery_days": quote["delivery_days"],
                "estimated_delivery_date": "",
                "shipengine_amount": carrier_amount,
                "handling_charge": handling_charge,
                "amount": carrier_amount + handling_charge,
                "message": ", ".join(note),
            }))

        if not values and filtered_out_count:
            self.error_message = _(
                "%(count)s rate(s) came back, but none matched the enabled services. "
                "Go to Company > MH Shipping > Couriers and enable the services you want to show."
            ) % {"count": filtered_out_count}
            # Return nothing so the form reloads in place (no extra breadcrumb).
            return False

        self.write({"rate_line_ids": values})
        # Return nothing so the form reloads in place with the rates listed,
        # rather than re-navigating and adding a duplicate breadcrumb node.
        return False

    def _save_packages_to_order(self):
        self.ensure_one()
        Package = self.env["mh.shipengine.package"]
        self.sale_order_id.mh_shipengine_package_ids.unlink()

        for package in self.package_line_ids:
            Package.create({
                "sale_order_id": self.sale_order_id.id,
                "sequence": package.sequence,
                "name": package.name,
                "length": package.length,
                "width": package.width,
                "height": package.height,
                "weight": package.weight,
                "mh_manual": package.mh_manual,
            })

        # Persist the (possibly manually changed) handling charge so it defaults
        # back to the same value the next time the wizard is opened on this order.
        if self.sale_order_id.mh_shipengine_handling_charge != self.handling_charge:
            self.sale_order_id.mh_shipengine_handling_charge = self.handling_charge


    def _rate_payload(self, rate):
        """Build a normalized payload from the exact clicked rate row."""
        self.ensure_one()
        rate.ensure_one()

        def get(field_name, default=False):
            return getattr(rate, field_name, default) if field_name in rate._fields else default

        service_name = get("service_name") or get("service_type") or get("service_code") or ""
        carrier_name = get("carrier_friendly_name") or get("carrier_code") or ""

        return {
            "rate_id": get("rate_id"),
            "carrier_id": get("carrier_id"),
            "carrier_code": get("carrier_code"),
            "carrier_friendly_name": carrier_name,
            "service_code": get("service_code"),
            "service_name": service_name,
            "service_type": service_name,
            "shipengine_amount": get("shipengine_amount") or 0.0,
            "handling_charge": get("handling_charge") or 0.0,
            "amount": get("amount") or 0.0,
        }

    def _apply_rate_to_order(self, rate):
        self.ensure_one()

        if self.has_active_label:
            raise UserError(_("Void the existing label before changing the order charge."))

        self._save_packages_to_order()
        self.sale_order_id._mh_shipengine_apply_rate_to_order(self._rate_payload(rate))

        return self._reopen()

    def _compute_label_info(self):
        for wizard in self:
            order = wizard.sale_order_id
            picking = wizard.picking_id

            wizard.delivery_name = picking.display_name if picking else ""
            wizard.has_active_label = bool(picking and picking.mh_shipengine_label_id)
            wizard.can_print_label = bool(
                order
                and order.state in ("sale", "done")
                and picking
                and not picking.mh_shipengine_label_id
            )
            wizard.label_url = picking.mh_shipengine_label_url if picking else ""
            wizard.label_id = picking.mh_shipengine_label_id if picking else ""
            wizard.tracking_number = picking.mh_shipengine_tracking_number if picking else ""

            if picking and picking.mh_shipengine_service_name:
                wizard.label_carrier_service = "%s %s" % (
                    picking.mh_shipengine_carrier_code or "",
                    picking.mh_shipengine_service_name or "",
                )
            else:
                wizard.label_carrier_service = ""

            wizard.label_shipengine_amount = picking.mh_shipengine_quoted_rate if picking else 0.0
            wizard.label_handling_charge = picking.mh_shipengine_handling_charge if picking else 0.0
            wizard.label_customer_charge = picking.mh_shipengine_customer_charge if picking else 0.0

            if not picking:
                # Opened from the quotation / sales order: rate-shop and apply the
                # charge here; the label is created from the delivery order.
                wizard.label_notice = _(
                    "Rate-shop and apply the shipping charge here. Create the label "
                    "from the delivery order once it exists (each delivery gets its "
                    "own shipment)."
                )
            elif not order or order.state not in ("sale", "done"):
                wizard.label_notice = _("Confirm the sales order before creating a label.")
            elif picking.mh_shipengine_label_id:
                wizard.label_notice = _("A label already exists for delivery %s.") % picking.display_name
            else:
                wizard.label_notice = _("Ready to create one label for delivery %s.") % picking.display_name

    def action_open_existing_label(self):
        self.ensure_one()
        if not self.picking_id:
            raise UserError(_("Open the delivery order to manage its label."))
        return self.picking_id.action_mh_shipengine_download_label()

    def action_void_existing_label(self):
        self.ensure_one()
        if not self.picking_id:
            raise UserError(_("Open the delivery order to void its label."))
        self.picking_id.action_mh_shipengine_void_label()
        return self._reopen()

    def _print_label_from_rate(self, rate, apply_to_order=False):
        self.ensure_one()

        order = self.sale_order_id
        if order.state not in ("sale", "done"):
            raise UserError(_("Confirm the sales order before creating a label."))

        picking = self.picking_id
        if not picking:
            raise UserError(_(
                "Create the label from the delivery order. Open the delivery and "
                "use its MH Shipping button - labels are created per delivery."
            ))

        if picking.mh_shipengine_label_id:
            raise UserError(_(
                "A label already exists for this delivery. "
                "Open the existing label, or void it before creating a new one."
            ))

        if not rate.carrier_id or not rate.service_code:
            raise UserError(_("This rate has no carrier / service. Get Rates again first."))

        self._save_packages_to_order()

        company = self.company_id

        if apply_to_order:
            order._mh_shipengine_apply_rate_to_order(self._rate_payload(rate))

        # Re-send the same rate request the quote came from, plus the chosen
        # carrier / service. The courier connection prices it again and buys the label.
        label_data = company._mh_shiptime_create_shipment(
            self._build_rate_request(),
            rate.carrier_id,
            rate.service_code,
            ref1=order.name or "",
            ref2=picking.name or "",
        )

        picking._mh_shipengine_save_label_response(label_data, rate, wizard=self)

        if apply_to_order:
            picking.mh_shipengine_charge_applied = True

        # Auto-download the freshly created label AND land back on the delivery.
        # The wizard is a full breadcrumb view (not a dialog), so returning the
        # download action alone leaves the user parked on the wizard. A small
        # client action fires the download, then dispatches the delivery action.
        download_action = picking.action_mh_shipengine_download_label()
        next_action = self._mh_shipengine_return_action()
        # When an act_window is dispatched as a client action's "next" action the
        # web client skips its usual view_mode -> views normalization, so
        # _preprocessAction crashes on action.views.map(...). Build views here so
        # the act_window is self-sufficient no matter which dispatch path runs.
        if (
            isinstance(next_action, dict)
            and next_action.get("type") == "ir.actions.act_window"
            and not next_action.get("views")
        ):
            view_mode = next_action.get("view_mode") or "form"
            next_action["views"] = [
                (False, vm.strip()) for vm in view_mode.split(",") if vm.strip()
            ]
        return {
            "type": "ir.actions.client",
            "tag": "mh_shipengine_download_and_return",
            "params": {
                "download_url": download_action.get("url"),
                "download_new_window": download_action.get("target") == "new",
                "next_action": next_action,
            },
        }

    def action_back_to_order(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "sale.order",
            "res_id": self.sale_order_id.id,
            "view_mode": "form",
            "target": "current",
        }

    def _reopen(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("MH Shipping"),
            "res_model": "mh.shipengine.wizard",
            "view_mode": "form",
            "res_id": self.id,
            "target": "current",
        }


class MhShipEngineRateChangeConfirm(models.TransientModel):
    _name = "mh.shipengine.rate.change.confirm"
    _description = "Confirm Shipping Service Change"

    wizard_id = fields.Many2one(
        "mh.shipengine.wizard",
        required=True,
        ondelete="cascade",
    )
    rate_line_id = fields.Many2one(
        "mh.shipengine.wizard.rate",
        required=True,
        ondelete="cascade",
    )
    action_type = fields.Selection(
        [
            ("apply", "Apply"),
            ("print", "Print Label"),
            ("apply_print", "Apply & Print"),
        ],
        required=True,
    )
    currency_id = fields.Many2one(
        "res.currency",
        related="wizard_id.currency_id",
        readonly=True,
    )
    current_shipping_name = fields.Char(readonly=True)
    new_shipping_name = fields.Char(readonly=True)
    current_shipping_amount = fields.Monetary(
        currency_field="currency_id",
        readonly=True,
    )
    new_shipping_amount = fields.Monetary(
        currency_field="currency_id",
        readonly=True,
    )
    message = fields.Text(readonly=True)


    def action_continue(self):
        self.ensure_one()

        rate = self.rate_line_id.exists()
        if not rate:
            return {"type": "ir.actions.act_window_close"}

        rate = rate.with_context(mh_skip_shipping_service_change_warning=True)

        if self.action_type == "apply":
            return rate.action_apply_to_order()
        if self.action_type == "print":
            return rate.action_print_label()
        if self.action_type == "apply_print":
            return rate.action_apply_and_print_label()

        return {"type": "ir.actions.act_window_close"}

    def action_cancel(self):
        return {"type": "ir.actions.act_window_close"}
