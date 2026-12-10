"""Per-shipment ShipEngine shipping lines.

Historically the module kept exactly ONE ShipEngine shipping line per sales
order: applying a rate found that single line and overwrote its price/name, and
a dedup pass deleted or zeroed any second shipping line. That is wrong for a
split order. When an order is shipped in more than one delivery, each shipment
has its own freight cost, and under invoice-on-delivery the first shipment's
shipping is usually already invoiced by the time the second ships. Overwriting
the one line then does nothing useful: the invoiced line is fully billed
(invoice_policy="order", qty 1, qty_invoiced 1 -> qty_to_invoice 0), so the new
price is never invoiced, and the already-posted invoice line is untouched. The
second shipment's shipping was silently lost.

This file makes the shipping charge belong to the SHIPMENT rather than to the
order as a whole. A ``mh_shipengine_picking_id`` tag ties each shipping line to
the delivery it was created for. Applying a rate for a delivery reuses that
delivery's own uninvoiced shipping line (or adopts a still-untagged, uninvoiced
one - e.g. the website checkout line on the first delivery) and otherwise
CREATES a new billable line for the shipment. Invoiced lines and lines tied to a
different delivery are never reused, overwritten, deduped or renamed. The new
line carries qty_to_invoice=1, so it is billed on that shipment's own invoice.

Everything here is additive and takes effect purely through the model MRO: this
file is imported last (after every other class that touches these methods), so
these overrides sit at the top of the resolution order. The base methods'
internal calls to the finder / dedup / name-clean helpers resolve to the
overrides below, and the callers thread the target delivery in via context
without any edit to the large base files.
"""

from odoo import fields, models

# Internal reference(s) the ShipEngine shipping product may carry. "SE" is the
# current product (id 16); the long legacy code is still recognised so an old
# line is matched too.
_MH_SHIPPING_PRODUCT_CODES = ("SE", "MH-SHIPENGINE-SHIPPING")
_MH_TARGET_PICKING_CTX = "mh_shipengine_target_picking_id"


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    mh_shipengine_picking_id = fields.Many2one(
        "stock.picking",
        string="ShipEngine Shipment",
        copy=False,
        index=True,
        help="The delivery this ShipEngine shipping charge was created for. Lets "
        "each shipment of a split order carry its own billable shipping line, "
        "so a second delivery's shipping is a new line invoiced with that "
        "shipment instead of overwriting an already-invoiced one.",
    )


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_apply_charge_to_order(self):
        # Tell the order which delivery this after-the-fact charge belongs to, so
        # it lands on (or creates) this shipment's own shipping line.
        return super(
            StockPicking, self.with_context(**{_MH_TARGET_PICKING_CTX: self.id})
        ).action_mh_shipengine_apply_charge_to_order()


class MhShipEngineWizardRate(models.TransientModel):
    _inherit = "mh.shipengine.wizard.rate"

    def action_apply_to_order(self):
        picking = self.wizard_id.picking_id
        return super(
            MhShipEngineWizardRate,
            self.with_context(**{_MH_TARGET_PICKING_CTX: picking.id or False}),
        ).action_apply_to_order()


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _apply_rate_to_order(self, rate):
        return super(
            MhShipEngineWizard,
            self.with_context(**{_MH_TARGET_PICKING_CTX: self.picking_id.id or False}),
        )._apply_rate_to_order(rate)

    def _print_label_from_rate(self, rate, apply_to_order=False):
        return super(
            MhShipEngineWizard,
            self.with_context(**{_MH_TARGET_PICKING_CTX: self.picking_id.id or False}),
        )._print_label_from_rate(rate, apply_to_order=apply_to_order)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _mh_shipengine_target_picking(self):
        """The delivery a rate is being applied for, from the caller's context."""
        self.ensure_one()
        pid = self.env.context.get(_MH_TARGET_PICKING_CTX)
        if pid:
            return self.env["stock.picking"].browse(pid).exists()
        return self.env["stock.picking"]

    def _mh_shipengine_line_is_shipping(self, line, product=False):
        """Whether a sale line is a ShipEngine/delivery shipping line."""
        self.ensure_one()
        if line.display_type:
            return False
        if "is_delivery" in line._fields and line.is_delivery:
            return True
        if product and line.product_id == product:
            return True
        if line.product_id.default_code in _MH_SHIPPING_PRODUCT_CODES:
            return True
        if (
            self.carrier_id
            and self.carrier_id.product_id
            and line.product_id == self.carrier_id.product_id
        ):
            return True
        return False

    def _mh_shipengine_shipping_candidate_lines(self, product=False):
        self.ensure_one()
        return self.order_line.filtered(
            lambda line: self._mh_shipengine_line_is_shipping(line, product)
        )

    @staticmethod
    def _mh_shipengine_line_invoiced(line):
        return bool("qty_invoiced" in line._fields and line.qty_invoiced)

    # ------------------------------------------------------------------
    # picking-aware find / dedup (called by the base apply via the MRO)
    # ------------------------------------------------------------------
    def _mh_shipengine_find_shipping_line(self, product):
        """Return the shipping line to reuse for the shipment being rated, or an
        empty recordset so the base creates a fresh one.

        Reuse only a line that belongs to THIS shipment and is not yet invoiced,
        or a still-untagged, uninvoiced line (the website/quote line the first
        delivery adopts). An invoiced line, or a line tied to another delivery,
        is never reused - that is what forces a new billable line per shipment.
        """
        self.ensure_one()

        picking = self._mh_shipengine_target_picking()
        reusable = self._mh_shipengine_shipping_candidate_lines(product).filtered(
            lambda line: not self._mh_shipengine_line_invoiced(line)
        )

        if picking:
            same = reusable.filtered(lambda line: line.mh_shipengine_picking_id == picking)
            if same:
                return same[:1]
            untagged = reusable.filtered(lambda line: not line.mh_shipengine_picking_id)
            if untagged:
                return untagged[:1]
            # A line exists but only for other shipments / invoiced: make a new one.
            return self.env["sale.order.line"]

        # No specific shipment (applied from the quotation/order): keep the old
        # single-line behaviour - reuse an untagged uninvoiced line, else any
        # uninvoiced one, else create a new line.
        untagged = reusable.filtered(lambda line: not line.mh_shipengine_picking_id)
        if untagged:
            return untagged[:1]
        return reusable[:1]

    def _mh_shipengine_remove_duplicate_shipping_lines(self, keeper, product):
        """Remove only genuine duplicates for the SAME shipment as the keeper.

        Never touch an invoiced line or a line tied to a different delivery - the
        whole point is that each shipment keeps its own line.
        """
        self.ensure_one()

        keeper_picking = keeper.mh_shipengine_picking_id if keeper else keeper
        duplicates = (
            self._mh_shipengine_shipping_candidate_lines(product) - keeper
        ).filtered(
            lambda line: not self._mh_shipengine_line_invoiced(line)
            and line.mh_shipengine_picking_id == keeper_picking
        )

        for line in duplicates:
            try:
                line.unlink()
            except Exception:  # noqa: BLE001
                line.with_context(mh_skip_shipengine_line_name_clean=True).write(
                    {"price_unit": 0.0}
                )

    def _mh_shipengine_apply_rate_to_order(self, rate_payload):
        """Apply the rate as before, then tag the resulting line to the shipment."""
        line = super()._mh_shipengine_apply_rate_to_order(rate_payload)

        picking = self._mh_shipengine_target_picking()
        if (
            picking
            and line
            and "mh_shipengine_picking_id" in line._fields
            and not line.mh_shipengine_picking_id
            and not self._mh_shipengine_line_invoiced(line)
        ):
            line.with_context(mh_skip_shipengine_line_name_clean=True).write(
                {"mh_shipengine_picking_id": picking.id}
            )

        return line

    # ------------------------------------------------------------------
    # name cleaning (runs on every line create/write via the base hook)
    # ------------------------------------------------------------------
    def _mh_shipengine_clean_existing_shipping_line_names(self):
        """Clean only the current, untagged, uninvoiced shipping line's name.

        Each per-shipment line already gets its own carrier/service name when the
        rate is applied; leave those - and any invoiced line - alone rather than
        homogenising every shipping line to the order's latest selected service.
        """
        for order in self:
            clean_name = order._mh_shipengine_shipping_line_name()
            if not clean_name:
                continue
            for line in order._mh_shipengine_shipping_candidate_lines():
                if line.mh_shipengine_picking_id:
                    continue
                if order._mh_shipengine_line_invoiced(line):
                    continue
                if line.name != clean_name:
                    line.with_context(mh_skip_shipengine_line_name_clean=True).write(
                        {"name": clean_name}
                    )
