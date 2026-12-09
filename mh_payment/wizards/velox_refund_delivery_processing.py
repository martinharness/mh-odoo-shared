import logging

from odoo import _, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class VeloxChargeWizardRefundDeliveryProcessing(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _get_open_refund_pickings(self):
        """Return only open pickings that represent the negative-order return.

        Avoid automatically validating unrelated positive/outgoing deliveries on a
        mixed sale order. Incoming pickings and pickings linked to negative sale
        lines are considered refund pickings.
        """
        self.ensure_one()
        sale_order = self.sale_order_id.sudo()
        if not sale_order:
            return self.env["stock.picking"]

        open_pickings = sale_order.picking_ids.filtered(
            lambda picking: picking.state not in ("done", "cancel")
        )
        refund_pickings = open_pickings.filtered(
            lambda picking: picking.picking_type_code == "incoming"
            or any(
                move.sale_line_id
                and move.sale_line_id.product_uom_qty < 0
                for move in picking.move_ids
            )
        )

        if (
            self.picking_id
            and self.picking_id.sale_id == sale_order
            and self.picking_id.state not in ("done", "cancel")
        ):
            refund_pickings |= self.picking_id

        return refund_pickings.sorted("id")

    def _process_refund_pickings_before_credit_note(self):
        """Validate the negative-order return before creating its credit note.

        The gateway refund is still sent only after the stock return and credit
        note preparation succeed. Tracked products deliberately require manual
        processing so lot/serial information cannot be guessed.
        """
        self.ensure_one()
        pickings = self._get_open_refund_pickings()
        if not pickings:
            return pickings

        tracked_moves = pickings.move_ids.filtered(
            lambda move: move.state not in ("done", "cancel")
            and move.product_uom_qty
            and move.product_id.tracking != "none"
        )
        if tracked_moves:
            product_names = ", ".join(
                sorted(set(tracked_moves.mapped("product_id.display_name")))
            )
            raise UserError(_(
                "Velox Pay & Process cannot automatically receive tracked products. "
                "Open the return delivery and enter the required lot/serial numbers first for: %s. "
                "No Velox refund was sent.",
                product_names,
            ))

        processed_pickings = self.env["stock.picking"]
        for picking in pickings:
            picking = picking.sudo()
            if picking.state == "draft":
                picking.action_confirm()

            if (
                picking.picking_type_code == "outgoing"
                and picking.state in ("confirmed", "waiting", "partially_available")
            ):
                try:
                    picking.action_assign()
                except UserError:
                    _logger.info(
                        "Velox refund processing continued after reservation warning for %s",
                        picking.name,
                    )

            moves = picking.move_ids.filtered(
                lambda move: move.state not in ("done", "cancel")
            )
            for move in moves:
                quantity = abs(move.product_uom_qty)
                if not quantity:
                    continue
                if "quantity" in move._fields:
                    move.quantity = quantity
                elif "quantity_done" in move._fields:
                    move.quantity_done = quantity
                if "picked" in move._fields:
                    move.picked = True

            result = picking.with_context(
                cancel_backorder=True,
                skip_backorder=True,
            ).button_validate()
            if result is not True and picking.state != "done":
                raise UserError(_(
                    "Odoo could not automatically process return delivery %(delivery)s. "
                    "Open that delivery and validate it manually, then retry the Velox refund. "
                    "No Velox refund was sent.",
                    delivery=picking.name,
                ))

            picking.message_post(body=_(
                "Velox Pay & Process validated this return before preparing the customer credit note."
            ))
            processed_pickings |= picking

        return processed_pickings

    def _prepare_regular_sale_invoices(self):
        self.ensure_one()
        if not self._is_refund_operation() or not self.sale_order_id:
            return super()._prepare_regular_sale_invoices()

        sale_order = self.sale_order_id.sudo()
        credit_notes = sale_order.invoice_ids.filtered(
            lambda move: move.move_type == "out_refund"
            and move.state != "cancel"
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )

        if not credit_notes:
            self._process_refund_pickings_before_credit_note()
            try:
                # Odoo excludes negative qty_to_invoice lines unless final=True.
                # A negative Sales Order therefore needs final invoice creation to
                # produce the customer credit note after the return is processed.
                created_moves = sale_order._create_invoices(final=True)
            except Exception as error:
                raise UserError(_(
                    "Odoo could not create the customer credit note before refunding Velox. "
                    "Process the return/delivery first if required. Original message: %s",
                    error,
                )) from error
            credit_notes = created_moves.filtered(
                lambda move: move.move_type == "out_refund"
            )

        if not credit_notes:
            raise UserError(_(
                "The negative sales order did not create a customer credit note. "
                "No Velox refund was sent."
            ))

        self._post_invoices(credit_notes)
        open_credit_notes = self._get_open_posted_invoices(credit_notes)
        if not open_credit_notes:
            raise UserError(_(
                "No open posted credit-note balance was found after processing."
            ))
        self._ensure_amount_not_above_residual(open_credit_notes)
        return open_credit_notes
