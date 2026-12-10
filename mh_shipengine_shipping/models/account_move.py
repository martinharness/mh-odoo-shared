from markupsafe import Markup, escape

from odoo import _, api, fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    mh_shipengine_delivery_ids = fields.Many2many(
        "stock.picking",
        string="Shipment Deliveries",
        compute="_compute_mh_shipengine_deliveries",
        help="The outgoing deliveries that actually shipped the lines on this "
        "invoice (invoiced line -> sale line -> stock move -> delivery), so the "
        "tracking shown matches what is invoiced. A backorder invoice therefore "
        "shows only its own delivery, not an earlier shipment.",
    )
    mh_shipengine_tracking_ids = fields.Many2many(
        "mh.shipengine.tracking",
        string="ShipEngine Tracking",
        compute="_compute_mh_shipengine_deliveries",
        help="Tracking numbers of the deliveries that shipped this invoice's lines.",
    )
    mh_shipengine_tracking_email = fields.Html(
        string="Shipment Tracking (email)",
        compute="_compute_mh_shipengine_tracking_email",
        sanitize=False,
        help="A ready-to-drop tracking paragraph for the invoice email; empty "
        "until the order's deliveries carry a tracking number.",
    )

    @api.depends(
        "invoice_line_ids.sale_line_ids.move_ids.picking_id.state",
        "invoice_line_ids.sale_line_ids.mh_shipengine_picking_id",
    )
    def _compute_mh_shipengine_deliveries(self):
        for move in self:
            sale_lines = move.invoice_line_ids.sale_line_ids
            pickings = self.env["stock.picking"]

            # Precise scope: the ShipEngine shipping line(s) billed on THIS
            # invoice are tagged with the exact shipment they were created for
            # (mh_shipengine_picking_id). Use that when present, so an invoice
            # shows only its own shipment's tracking - not a later shipment of
            # the same order line, which the move-based fallback below picks up
            # because one order line's moves span every delivery it shipped in.
            tagged = self.env["stock.picking"]
            if sale_lines and "mh_shipengine_picking_id" in sale_lines._fields:
                tagged = sale_lines.mapped("mh_shipengine_picking_id")
            tagged = tagged.filtered(
                lambda picking: picking.picking_type_id.code == "outgoing"
                and picking.state not in ("draft", "cancel")
            )

            if tagged:
                pickings = tagged
            elif sale_lines and "move_ids" in sale_lines._fields:
                pickings = sale_lines.move_ids.picking_id.filtered(
                    lambda picking: picking.picking_type_id.code == "outgoing"
                    and picking.state not in ("draft", "cancel")
                )
            move.mh_shipengine_delivery_ids = pickings
            move.mh_shipengine_tracking_ids = pickings.mh_shipengine_tracking_ids

    def _mh_shipengine_is_pickup(self):
        """True when this invoice's order is a store pickup (no shipment).

        Detected from the source order's delivery method or a pickup line: the
        "Pick up in store" carrier uses the [PICKUP] product, so match either the
        carrier's product code, a pickup-named carrier, or a PICKUP order line.
        """
        self.ensure_one()
        orders = self.invoice_line_ids.sale_line_ids.order_id
        for order in orders:
            carrier = order.carrier_id if "carrier_id" in order._fields else False
            if carrier:
                product = carrier.product_id
                if product and product.default_code == "PICKUP":
                    return True
                name = (carrier.name or "").lower()
                if "pick up" in name or "pickup" in name:
                    return True
            if any(
                line.product_id and line.product_id.default_code == "PICKUP"
                for line in order.order_line
            ):
                return True
        return False

    @api.depends(
        "mh_shipengine_tracking_ids",
        "mh_shipengine_delivery_ids",
        "invoice_line_ids.sale_line_ids.order_id.carrier_id",
    )
    def _compute_mh_shipengine_tracking_email(self):
        for move in self:
            # A store-pickup order has no shipment to track: tell the customer it
            # is ready for pickup instead of leaving the line empty. Inline text
            # (no wrapping block) so the template can place it inside the body
            # flow, above the sign-off, rather than after the signature.
            if move._mh_shipengine_is_pickup():
                move.mh_shipengine_tracking_email = Markup("%s") % _(
                    "Your order is ready for pickup."
                )
                continue

            parcels = []
            seen = set()

            # Prefer the per-tracking-number rows (multi-parcel), then any
            # delivery that has no rows yet (historical / single tracking).
            for row in move.mh_shipengine_tracking_ids:
                reference = row.tracking_number or ""
                if not reference or reference in seen:
                    continue
                seen.add(reference)
                url = row.tracking_url or row.picking_id.mh_shipengine_tracking_url or ""
                if url:
                    parcels.append(Markup('<a href="%s">%s</a>') % (url, reference))
                else:
                    parcels.append(escape(reference))

            for picking in move.mh_shipengine_delivery_ids:
                if picking.mh_shipengine_tracking_ids:
                    continue
                reference = (
                    picking.mh_shipengine_tracking_number
                    or picking.carrier_tracking_ref
                    or ""
                )
                if not reference or reference in seen:
                    continue
                seen.add(reference)
                url = picking.mh_shipengine_tracking_url or ""
                if url:
                    parcels.append(Markup('<a href="%s">%s</a>') % (url, reference))
                else:
                    parcels.append(escape(reference))

            if parcels:
                # Inline text (no wrapping block) so the template can drop it
                # into the body flow above the sign-off.
                label = _("Your order has shipped. Track it here:")
                move.mh_shipengine_tracking_email = Markup("%s %s") % (
                    label,
                    Markup(", ").join(parcels),
                )
            else:
                move.mh_shipengine_tracking_email = False
