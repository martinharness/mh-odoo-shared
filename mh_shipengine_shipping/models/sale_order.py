from odoo import _, api, fields, models
from odoo.exceptions import UserError


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_shipengine_package_ids = fields.One2many(
        "mh.shipengine.package",
        "sale_order_id",
        string="ShipEngine Packages",
        copy=False,
    )

    mh_shipengine_shipping_line_id = fields.Many2one(
        "sale.order.line",
        string="ShipEngine Shipping Line",
        copy=False,
    )

    mh_shipengine_selected_rate_id = fields.Char(string="ShipEngine Rate ID", copy=False)
    mh_shipengine_selected_carrier_code = fields.Char(string="ShipEngine Carrier", copy=False)
    mh_shipengine_selected_carrier_id = fields.Char(string="ShipEngine Carrier ID", copy=False)
    mh_shipengine_selected_service_code = fields.Char(string="ShipEngine Service", copy=False)
    mh_shipengine_selected_service_name = fields.Char(string="ShipEngine Service Name", copy=False)

    mh_shipengine_selected_shipengine_amount = fields.Monetary(
        string="ShipEngine Quoted Rate",
        currency_field="currency_id",
        copy=False,
    )
    mh_shipengine_handling_charge = fields.Monetary(
        string="ShipEngine Handling Charge",
        currency_field="currency_id",
        copy=False,
    )
    mh_shipengine_selected_amount = fields.Monetary(
        string="ShipEngine Customer Charge",
        currency_field="currency_id",
        copy=False,
    )
    mh_shipengine_selected_rated_at = fields.Datetime(
        string="ShipEngine Rate Selected At",
        copy=False,
    )


    def action_mh_shipengine_open(self):
        self.ensure_one()

        wizard = self.env["mh.shipengine.wizard"].create({
            "sale_order_id": self.id,
            "return_model": "sale.order",
            "return_res_id": self.id,
        })

        wizard._mh_shipengine_ensure_default_package_line()

        return {
            "type": "ir.actions.act_window",
            "name": "ShipEngine",
            "res_model": "mh.shipengine.wizard",
            "view_mode": "form",
            "res_id": wizard.id,
            "target": "current",
        }

    def _mh_shipengine_estimated_weight(self):
        self.ensure_one()
        total = 0.0
        for line in self.order_line:
            if line.display_type or line == self.mh_shipengine_shipping_line_id:
                continue
            # product_qty is the quantity in the product's reference UoM, so a
            # line sold as "100 ft" contributes 100 * per-foot weight. Using
            # product_uom_qty undercounted anything sold in a pack UoM.
            total += (line.product_id.weight or 0.0) * line.product_qty
        return total

    def _mh_shipengine_get_or_create_shipping_product(self):
        Product = self.env["product.product"].sudo()
        Template = self.env["product.template"].sudo()

        product = Product.search([("default_code", "=", "MH-SHIPENGINE-SHIPPING")], limit=1)
        if product:
            return product

        vals = {
            "name": "Shipping",
            "sale_ok": True,
            "purchase_ok": False,
            "default_code": "MH-SHIPENGINE-SHIPPING",
        }

        if "type" in Template._fields:
            vals["type"] = "service"
        if "detailed_type" in Template._fields:
            vals["detailed_type"] = "service"
        if "invoice_policy" in Template._fields:
            vals["invoice_policy"] = "order"

        template = Template.create(vals)
        return template.product_variant_id



    def _mh_shipengine_apply_rate_to_order(self, rate_payload):
        """Apply the clicked ShipEngine rate without stale service names or duplicate delivery lines."""
        self.ensure_one()

        order = self
        rate_payload = order._mh_shipengine_normalize_rate_payload(rate_payload)

        product = order.company_id._mh_shipengine_get_or_create_shipping_product()
        SaleOrderLine = self.env["sale.order.line"]

        amount = float(rate_payload.get("amount") or 0.0)
        handling = float(rate_payload.get("handling_charge") or 0.0)
        shipengine_amount = float(rate_payload.get("shipengine_amount") or (amount - handling))

        # Save the selected ShipEngine rate on the order BEFORE calculating the line name.
        order_vals = {}

        field_values = {
            "mh_shipengine_selected_rate_id": rate_payload.get("rate_id"),
            "mh_shipengine_selected_carrier_code": rate_payload.get("carrier_code"),
            "mh_shipengine_selected_carrier_id": rate_payload.get("carrier_id"),
            "mh_shipengine_selected_service_code": rate_payload.get("service_code"),
            "mh_shipengine_selected_service_name": rate_payload.get("service_name"),
            "mh_shipengine_selected_shipengine_amount": shipengine_amount,
            "mh_shipengine_handling_charge": handling,
            "mh_shipengine_selected_amount": amount,
            "mh_shipengine_selected_rated_at": fields.Datetime.now(),
        }

        if rate_payload.get("odoo_delivery_carrier_id") and "carrier_id" in order._fields:
            field_values["carrier_id"] = rate_payload["odoo_delivery_carrier_id"]

        for field_name, value in field_values.items():
            if field_name in order._fields:
                order_vals[field_name] = value

        if order_vals:
            order.write(order_vals)

        line = order._mh_shipengine_find_shipping_line(product)

        line_vals = {
            "product_id": product.id,
            "name": order._mh_shipengine_shipping_line_name(rate_payload),
            "product_uom_qty": 1.0,
            "price_unit": amount,
        }

        if "product_uom_id" in SaleOrderLine._fields:
            line_vals["product_uom_id"] = product.uom_id.id
        elif "product_uom" in SaleOrderLine._fields:
            line_vals["product_uom"] = product.uom_id.id

        if "is_delivery" in SaleOrderLine._fields:
            line_vals["is_delivery"] = True

        if "tax_id" in SaleOrderLine._fields and product.taxes_id:
            taxes = product.taxes_id.filtered(
                lambda tax: not tax.company_id or tax.company_id == order.company_id
            )
            if order.fiscal_position_id:
                taxes = order.fiscal_position_id.map_tax(taxes)
            line_vals["tax_id"] = [(6, 0, taxes.ids)]

        if line:
            # Odoo blocks changing a line's product once the order is confirmed
            # (product_updatable is False). When we are re-shipping a confirmed
            # order whose shipping line still carries a website carrier product,
            # keep that product and just refresh the customer-facing name, price
            # and tax - otherwise the write raises "You cannot modify the product
            # of this order line". On draft orders the product is swapped as before.
            if (
                "product_id" in line_vals
                and line.product_id.id != product.id
                and not line.product_updatable
            ):
                line_vals.pop("product_id", None)
                line_vals.pop("product_uom_id", None)
                line_vals.pop("product_uom", None)
            line.write(line_vals)
        else:
            line_vals["order_id"] = order.id
            line = SaleOrderLine.create(line_vals)

        order._mh_shipengine_remove_duplicate_shipping_lines(line, product)

        if "mh_shipengine_shipping_line_id" in order._fields:
            order.write({"mh_shipengine_shipping_line_id": line.id})

        order._mh_shipengine_clean_existing_shipping_line_names()

        return line

    def _mh_shipengine_normalize_rate_payload(self, rate_payload):
        """Normalize a clicked ShipEngine rate and link it to the matching Odoo delivery method when possible."""
        self.ensure_one()

        payload = dict(rate_payload or {})

        carrier_code = (payload.get("carrier_code") or "").strip()
        carrier_account_id = (payload.get("carrier_id") or "").strip()
        service_code = (payload.get("service_code") or "").strip()
        service_name = (
            payload.get("service_name")
            or payload.get("service_type")
            or payload.get("service")
            or ""
        )

        service = self.env["mh.shipengine.service"].sudo()
        if service_code:
            services = self.env["mh.shipengine.service"].sudo().search([
                ("company_id", "=", self.company_id.id),
                ("service_code", "=", service_code),
            ])

            if carrier_account_id:
                matched = services.filtered(
                    lambda s: s.carrier_id.shipengine_carrier_id == carrier_account_id
                )
                service = matched[:1] or services[:1]
            elif carrier_code:
                matched = services.filtered(
                    lambda s: (s.carrier_code or "").lower() == carrier_code.lower()
                )
                service = matched[:1] or services[:1]
            else:
                service = services[:1]

        if service:
            carrier_code = carrier_code or service.carrier_code or ""
            carrier_account_id = carrier_account_id or service.carrier_id.shipengine_carrier_id or ""
            service_name = service_name or service.name or service.service_code or ""
            service_code = service_code or service.service_code or ""

            delivery_carrier = service.website_delivery_carrier_id
            if not delivery_carrier:
                delivery_carrier = self.env["delivery.carrier"].sudo().search([
                    ("delivery_type", "=", "mh_shipengine"),
                    ("mh_shipengine_service_id", "=", service.id),
                ], limit=1)

            if delivery_carrier:
                payload["odoo_delivery_carrier_id"] = delivery_carrier.id

        payload["carrier_code"] = carrier_code
        payload["carrier_id"] = carrier_account_id
        payload["service_code"] = service_code
        payload["service_name"] = service_name
        payload["service_type"] = service_name
        payload["display_service_name"] = self._mh_shipengine_clean_service_display_name(
            carrier_code=carrier_code,
            service_name=service_name,
            service_code=service_code,
        )

        return payload

    def _mh_shipengine_find_shipping_line(self, product):
        """Find an existing shipping/delivery line created by website checkout or our wizard."""
        self.ensure_one()

        SaleOrderLine = self.env["sale.order.line"]
        candidates = SaleOrderLine.browse()

        def add_lines(lines):
            nonlocal candidates
            for line in lines:
                if line not in candidates:
                    candidates |= line

        lines = self.order_line.filtered(lambda line: not line.display_type)

        if "mh_shipengine_shipping_line_id" in self._fields and self.mh_shipengine_shipping_line_id:
            add_lines(self.mh_shipengine_shipping_line_id)

        if "is_delivery" in SaleOrderLine._fields:
            add_lines(lines.filtered(lambda line: line.is_delivery))

        if self.carrier_id and self.carrier_id.product_id:
            add_lines(lines.filtered(lambda line: line.product_id == self.carrier_id.product_id))

        if product:
            add_lines(lines.filtered(lambda line: line.product_id == product))

        add_lines(lines.filtered(lambda line: line.product_id.default_code == "MH-SHIPENGINE-SHIPPING"))

        return candidates.filtered(lambda line: line.exists() and line.order_id == self)[:1]

    def _mh_shipengine_remove_duplicate_shipping_lines(self, keeper, product):
        """Remove duplicate ShipEngine / delivery lines after applying a rate."""
        self.ensure_one()

        SaleOrderLine = self.env["sale.order.line"]
        lines = self.order_line.filtered(lambda line: not line.display_type)
        duplicates = SaleOrderLine.browse()

        if "is_delivery" in SaleOrderLine._fields:
            duplicates |= lines.filtered(lambda line: line.is_delivery)

        if self.carrier_id and self.carrier_id.product_id:
            duplicates |= lines.filtered(lambda line: line.product_id == self.carrier_id.product_id)

        if product:
            duplicates |= lines.filtered(lambda line: line.product_id == product)

        duplicates |= lines.filtered(lambda line: line.product_id.default_code == "MH-SHIPENGINE-SHIPPING")
        duplicates = duplicates.filtered(lambda line: line != keeper)

        for line in duplicates:
            try:
                if "qty_invoiced" in line._fields and line.qty_invoiced:
                    line.write({
                        "price_unit": 0.0,
                        "name": (line.name or "") + "\nDuplicate shipping line zeroed by ShipEngine cleanup.",
                    })
                else:
                    line.unlink()
            except Exception:
                line.write({
                    "price_unit": 0.0,
                    "name": (line.name or "") + "\nDuplicate shipping line zeroed by ShipEngine cleanup.",
                })




    def _mh_shipengine_shipping_line_name(self, rate_payload=None):
        """Clean customer-facing ShipEngine shipping line description."""
        self.ensure_one()

        payload = dict(rate_payload or {})

        carrier_code = (
            payload.get("carrier_code")
            or getattr(self, "mh_shipengine_selected_carrier_code", "")
            or ""
        )
        service_name = (
            payload.get("display_service_name")
            or payload.get("service_name")
            or payload.get("service_type")
            or getattr(self, "mh_shipengine_selected_service_name", "")
            or ""
        )
        service_code = (
            payload.get("service_code")
            or getattr(self, "mh_shipengine_selected_service_code", "")
            or ""
        )

        # Only fall back to order.carrier_id when no clicked-rate payload was supplied.
        if not payload and self.carrier_id and self.carrier_id.delivery_type == "mh_shipengine":
            service = self.carrier_id.mh_shipengine_service_id
            if service:
                carrier_code = carrier_code or service.carrier_code or ""
                service_name = service_name or service.name or service.service_code or ""
                service_code = service_code or service.service_code or ""

        display_name = self._mh_shipengine_clean_service_display_name(
            carrier_code=carrier_code,
            service_name=service_name,
            service_code=service_code,
        )

        if not display_name or display_name.lower() == "shipping":
            return "Shipping"

        return "Shipping - %s" % display_name


    def _mh_shipengine_clean_service_display_name(self, carrier_code="", service_name="", service_code=""):
        """Make ShipEngine service names match the cleaned website checkout names."""
        carrier_code = (carrier_code or "").strip().lower()
        service_name = (service_name or service_code or "").strip()

        lowered = service_name.lower()
        for raw_prefix in [
            "loomis_express - ",
            "purolator_ca - ",
            "ups - ",
            "canada_post - ",
        ]:
            if lowered.startswith(raw_prefix):
                service_name = service_name[len(raw_prefix):].strip()
                lowered = service_name.lower()

        service_name = service_name.replace("_", " ").strip()

        # Avoid Shipping - Shipping when no real service name is available.
        if service_name.lower() == "shipping":
            service_name = ""

        if carrier_code == "canada_post":
            return "Canada Post - %s" % service_name if service_name else "Canada Post"

        return service_name


    def _mh_shipengine_shipping_order_lines(self):
        """Return all shipping/delivery lines that belong to ShipEngine."""
        self.ensure_one()

        SaleOrderLine = self.env["sale.order.line"]
        lines = self.order_line.filtered(lambda line: not line.display_type)
        shipping_lines = SaleOrderLine.browse()

        if "mh_shipengine_shipping_line_id" in self._fields and self.mh_shipengine_shipping_line_id:
            shipping_lines |= self.mh_shipengine_shipping_line_id

        if "is_delivery" in SaleOrderLine._fields:
            shipping_lines |= lines.filtered(lambda line: line.is_delivery)

        if (
            self.carrier_id
            and self.carrier_id.delivery_type == "mh_shipengine"
            and self.carrier_id.product_id
        ):
            shipping_lines |= lines.filtered(lambda line: line.product_id == self.carrier_id.product_id)

        shipping_lines |= lines.filtered(
            lambda line: line.product_id.default_code == "MH-SHIPENGINE-SHIPPING"
        )

        return shipping_lines.exists().filtered(lambda line: line.order_id == self)

    def _mh_shipengine_move_shipping_lines_to_bottom(self):
        """Keep the ShipEngine shipping line beneath the product lines, but always
        ABOVE Odoo's "Down Payments" section.

        Odoo appends the Down Payments section (and its down-payment lines) at the
        very bottom of the order. A ``line_section`` owns every line beneath it
        until the next section, so if the shipping line is pushed past that section
        it is treated as part of the down-payment block - which is exactly the bug
        we are fixing. The previous logic anchored on ``max`` of every non-display
        line; because a down-payment line is itself a non-display line with a high
        sequence, the shipping line was parked below it and swallowed into the
        section. We now anchor only on real product lines and cap the shipping line
        just above the down-payment block."""
        for order in self:
            shipping_lines = order._mh_shipengine_shipping_order_lines()
            if not shipping_lines:
                continue

            others = order.order_line - shipping_lines

            # Anchor on real product lines only: skip sections/notes (display_type)
            # and the down-payment lines Odoo appends at the bottom (is_downpayment).
            anchor_lines = others.filtered(
                lambda line: not line.display_type and not line.is_downpayment
            )
            max_sequence = max(anchor_lines.mapped("sequence") or [0])

            # Locate the top of the Down Payments block, if one is present. Odoo
            # flags both the section line and the down-payment lines with
            # is_downpayment=True and places the section immediately before its
            # lines, so the block starts at the lowest sequence among them.
            downpayment_lines = others.filtered(lambda line: line.is_downpayment)
            block_top_sequence = None
            if downpayment_lines:
                block_top_sequence = min(downpayment_lines.mapped("sequence") or [0])
                # Defensive: if a build ever leaves the section itself unflagged,
                # treat a section sitting directly above the first down-payment
                # line as the top of the block.
                ordered = others.sorted(lambda l: (l.sequence or 0, l.id))
                first_dp = min(
                    downpayment_lines, key=lambda l: (l.sequence or 0, l.id)
                )
                idx = list(ordered).index(first_dp)
                if idx > 0 and ordered[idx - 1].display_type == "line_section":
                    block_top_sequence = min(
                        block_top_sequence, ordered[idx - 1].sequence or 0
                    )

            ordered_shipping = shipping_lines.sorted(lambda l: (l.sequence or 0, l.id))
            count = len(ordered_shipping)
            for index, line in enumerate(ordered_shipping):
                target_sequence = max_sequence + 100 + index
                if block_top_sequence is not None:
                    # Keep every shipping line strictly above the down-payment
                    # block while preserving their relative order.
                    target_sequence = min(
                        target_sequence, block_top_sequence - (count - index)
                    )
                if line.sequence != target_sequence:
                    line.with_context(mh_skip_shipengine_line_name_clean=True).write({
                        "sequence": target_sequence,
                    })

    def _mh_shipengine_clean_existing_shipping_line_names(self):
        """Clean ShipEngine delivery line descriptions and keep them at the bottom."""
        for order in self:
            clean_name = order._mh_shipengine_shipping_line_name()
            shipping_lines = order._mh_shipengine_shipping_order_lines()

            for line in shipping_lines:
                vals = {}
                if clean_name and line.name != clean_name:
                    vals["name"] = clean_name

                if vals:
                    line.with_context(mh_skip_shipengine_line_name_clean=True).write(vals)

            order._mh_shipengine_move_shipping_lines_to_bottom()

    def _mh_shipengine_clean_service_display_name(self, carrier_code="", service_name="", service_code=""):
        """Remove raw carrier codes from customer-facing service text."""
        carrier_code = (carrier_code or "").strip().lower()
        service_name = (service_name or service_code or "").strip()

        # Strip common raw prefixes if they came from an old delivery method name.
        lowered = service_name.lower()
        for raw_prefix in [
            "loomis_express - ",
            "purolator_ca - ",
            "ups - ",
            "canada_post - ",
        ]:
            if lowered.startswith(raw_prefix):
                service_name = service_name[len(raw_prefix):].strip()
                lowered = service_name.lower()

        if carrier_code == "canada_post":
            return "Canada Post - %s" % service_name if service_name else "Canada Post"

        return service_name or service_code or "Shipping"

    def _mh_shipengine_clean_existing_shipping_line_names(self):
        """Clean ShipEngine delivery line descriptions already on the order."""
        SaleOrderLine = self.env["sale.order.line"]

        for order in self:
            clean_name = order._mh_shipengine_shipping_line_name()
            lines = order.order_line.filtered(lambda line: not line.display_type)

            shipping_lines = SaleOrderLine.browse()

            if "mh_shipengine_shipping_line_id" in order._fields and order.mh_shipengine_shipping_line_id:
                shipping_lines |= order.mh_shipengine_shipping_line_id

            if "is_delivery" in SaleOrderLine._fields:
                shipping_lines |= lines.filtered(lambda line: line.is_delivery)

            if order.carrier_id and order.carrier_id.delivery_type == "mh_shipengine" and order.carrier_id.product_id:
                shipping_lines |= lines.filtered(lambda line: line.product_id == order.carrier_id.product_id)

            shipping_lines |= lines.filtered(
                lambda line: line.product_id.default_code == "MH-SHIPENGINE-SHIPPING"
            )

            for line in shipping_lines.exists():
                if line.order_id == order and line.name != clean_name:
                    line.with_context(mh_skip_shipengine_line_name_clean=True).write({
                        "name": clean_name,
                    })

    def _mh_shipengine_get_delivery_for_label(self, raise_if_problem=True):
        self.ensure_one()

        pickings = self.picking_ids.filtered(
            lambda p: p.state != "cancel"
            and (not p.picking_type_id or p.picking_type_id.code == "outgoing")
        )

        if not pickings:
            if raise_if_problem:
                raise UserError(_("No delivery order exists yet. Confirm the sales order first."))
            return self.env["stock.picking"]

        if len(pickings) > 1:
            active_with_label = pickings.filtered(lambda p: p.mh_shipengine_label_id)
            if len(active_with_label) == 1:
                return active_with_label

            open_pickings = pickings.filtered(lambda p: p.state not in ("done", "cancel"))
            if len(open_pickings) == 1:
                return open_pickings

            # Otherwise the wizard cannot infer a single delivery to label (for
            # example several completed deliveries, none ShipEngine-labelled).
            # Rather than block the user, fall back to the most recently
            # completed delivery so a label can still be printed; if none are
            # completed yet, use the latest open one.
            done_pickings = pickings.filtered(lambda p: p.state == "done")
            if done_pickings:
                return done_pickings.sorted(
                    key=lambda p: (p.date_done or p.create_date, p.id)
                )[-1:]
            if open_pickings:
                return open_pickings.sorted(
                    key=lambda p: (p.scheduled_date or p.create_date, p.id)
                )[-1:]

            if raise_if_problem:
                raise UserError(_(
                    "This sales order has multiple delivery orders. "
                    "Open the correct delivery order before creating a label."
                ))
            return self.env["stock.picking"]

        return pickings[0]





class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        if not self.env.context.get("mh_skip_shipengine_line_name_clean"):
            lines._mh_shipengine_clean_line_names()
        return lines

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get("mh_skip_shipengine_line_name_clean"):
            self._mh_shipengine_clean_line_names()
        return res

    def _mh_shipengine_clean_line_names(self):
        orders = self.mapped("order_id").exists()

        for order in orders:
            # If the order uses ShipEngine, always keep its shipping line cleaned and at the bottom.
            is_shipengine_order = (
                order.carrier_id
                and order.carrier_id.delivery_type == "mh_shipengine"
            )

            has_shipengine_shipping_line = bool(order._mh_shipengine_shipping_order_lines())

            if is_shipengine_order or has_shipengine_shipping_line:
                order._mh_shipengine_clean_existing_shipping_line_names()
                # Always reposition after cleaning names so the shipping line is
                # parked above any Down Payments section. This is invoked here
                # explicitly (rather than relying on the clean-names helper) so the
                # ordering fix holds no matter which helper variant is active.
                order._mh_shipengine_move_shipping_lines_to_bottom()
